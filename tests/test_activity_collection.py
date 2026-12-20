"""Compare the CLI and queued collection with isolated SQLite and synthetic HTTP."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.parse
import urllib.request

from tests.activity_fixture import activity_frame, activity_page, activity_record, bootstrap_page
from tests.library_fixture import create_library
from tests.session_fixture import Response, netscape_cookie
from yt_library import cli, core, my_activity
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config
from yt_library.plugin_transport import PluginMyActivitySession
from yt_library.workers import account


STAMP = 1_785_376_234_140_162
FIRST = "abcdefghijk"
SECOND = "12345678901"
ACTIVITY = "https://myactivity.google.com"


def watch(token: str, *, video: str = FIRST, delta: int = 0, title: str = "Track") -> list:
    return activity_record(STAMP + delta, token, title, "Watched", "https://www.youtube.com/watch?v=" + video)


def subscription(token: str, *, channel: str = "UCsource", delta: int = 0, title: str = "Artist") -> list:
    return activity_record(STAMP + delta, token, title, "Subscribed to", "https://www.youtube.com/channel/" + channel)


def first_page(*rows: list) -> Response:
    return Response(bootstrap_page(*rows), ACTIVITY)


def continuation(*rows: list, token: str = "") -> Response:
    return Response(activity_frame(list(rows), token), ACTIVITY)


def collection() -> list[Response]:
    return [
        first_page(watch("first"), watch("other", video=SECOND), subscription("sub")),
        continuation(
            watch("again", title="Updated"), watch("repeat", delta=1), subscription("also", title="New"),
            subscription("second-sub", channel="UCother"), subscription("latest", delta=2),
        ),
    ]


class ActivityCollectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_file = create_library(self.root / "amber")
        self.config = load_config(self.config_file)
        self.paths = LibraryPaths.from_config(self.config)
        self.conn = self.enterContext(closing(core.connect(self.paths.database)))
        self.cookie = self.paths.my_activity_cookies
        self.cookie.write_bytes(netscape_cookie("myactivity.google.com"))
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        self.enterContext(patch("urllib.request.build_opener", return_value=self.opener))
        self.enterContext(patch("yt_library.request_pacing.pace_outbound_request"))
        self.enterContext(patch.object(cli, "configure_request_pacing"))

    def command(self, *args: str) -> str:
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["--config", str(self.config_file), "collect-my-activity", *args]), 0)
        return output.getvalue()

    def sync(self) -> dict:
        with self.conn:
            core.enqueue_account_sync_task(self.conn)
        key = self.conn.execute("SELECT queue_id FROM worker_queue WHERE worker_type='account'").fetchone()[0]
        return account.run_optional_account_sync(self.paths.database, self.config, "UTC", key)

    def evidence(self, database: Path) -> list[list[tuple]]:
        with closing(core.connect(database)) as conn:
            return [
                [tuple(row) for row in conn.execute(query)]
                for query in (
                    "SELECT event_id,video_id,watched_at,observed_title FROM my_activity_watch_events ORDER BY rowid",
                    "SELECT event_id,channel_id,subscribed_at,observed_title FROM my_activity_subscription_events ORDER BY rowid",
                    "SELECT event_id,video_id,watched_at,watch_date,source_type FROM history_events "
                    "WHERE my_activity_event_id IS NOT NULL ORDER BY rowid",
                )
            ]

    def test_plugin_rejects_invalid_continuations_before_the_consumer_sees_them(self) -> None:
        for reply, expected in (
            (continuation(watch("a")), "no new activity"),
            (continuation(watch("b", delta=3), token="opaque-continuation"), "loop"),
            (continuation(token="later"), "empty non-terminal"),
        ):
            with self.subTest(expected=expected), PluginMyActivitySession(self.cookie, "") as session:
                self.opener.open.side_effect = [first_page(watch("a")), reply]
                pages = session.youtube_watch_pages()
                self.assertFalse(next(pages)["complete"])
                with self.assertRaisesRegex(my_activity.MyActivityError, expected):
                    next(pages)
                self.assertTrue(reply.closed)
                self.assertEqual(list(pages), [])
        self.assertEqual(self.opener.open.call_count, 6)

    def test_plugin_checks_for_page_size_only_when_following_a_continuation(self) -> None:
        page = bootstrap_page(watch("first")).replace(",100,null,[]", "")
        self.opener.open.return_value = Response(page, ACTIVITY)
        with PluginMyActivitySession(self.cookie, "") as session:
            pages = session.youtube_watch_pages()
            self.assertFalse(next(pages)["complete"])
            with self.assertRaisesRegex(my_activity.MyActivityError, "page-size"):
                next(pages)
        self.opener.open.assert_called_once()

    def test_plugin_uses_its_own_page_size_and_stops_without_an_extra_request(self) -> None:
        replies = [
            first_page(watch("a")),
            continuation(watch("a"), watch("a", delta=1), token="later"),
            continuation(watch("later", delta=2)),
        ]
        self.opener.open.side_effect = replies
        with PluginMyActivitySession(self.cookie, "") as session:
            pages = session.youtube_watch_pages()
            self.opener.open.assert_not_called()
            first = next(pages)
            self.assertEqual(self.opener.open.call_count, 1)
            second = next(pages)
            self.assertEqual(second["activityRecords"], 2)
            self.assertNotEqual(first["events"][0]["event_id"], second["events"][0]["event_id"])
            self.assertEqual(first["events"][0]["event_id"], second["events"][1]["event_id"])
            self.assertFalse(second["complete"])
            pages.close()
        self.assertEqual(self.opener.open.call_count, 2)
        self.assertFalse(replies[2].closed)
        replies[2].close()
        request = self.opener.open.call_args.args[0]
        body = urllib.parse.parse_qs(request.data.decode())
        rpc = json.loads(body["f.req"][0])[0][0]
        self.assertEqual(json.loads(rpc[1])[1:3], ["opaque-continuation", 1000])

    def test_subscription_only_progress_and_terminal_empty_are_visible_to_plugins(self) -> None:
        self.opener.open.side_effect = [
            first_page(), continuation(subscription("sub"), token="last"), continuation(),
        ]
        with PluginMyActivitySession(self.cookie, "") as session:
            self.assertEqual(list(session.youtube_watch_pages()), [
                {"complete": False, "events": [], "activityRecords": 0},
                {"complete": False, "events": [], "activityRecords": 1},
                {"complete": True, "events": [], "activityRecords": 0},
            ])

    def test_worker_and_command_normalize_the_same_overlapping_pages(self) -> None:
        target = self.root / "cli.sqlite3"
        replies = collection() + collection()
        self.opener.open.side_effect = replies
        with (
            patch.object(cli, "migrate_database", wraps=core.migrate_database) as migrate,
            patch.object(core, "migrate_database", side_effect=AssertionError("Duplicate migration")),
        ):
            report = self.command("--db", str(target))
        migrate.assert_called_once_with(target)
        self.assertIn("3 new exact watch events and 3 new subscription events", report)
        self.assertIn("2 page(s) contained 8 activity records", report)
        self.assertIn("first collection", report)
        self.assertIn("Reached the end", report)
        with closing(core.connect(target)) as conn:
            self.assertEqual(core.worker_queue_count(conn), 0)
            self.assertEqual(core.cookie_auth_statuses(conn)["google"]["status"], "unknown")
        self.assertFalse(self.sync()["source_failed"])
        self.assertTrue(all(r.closed for r in replies))
        self.assertEqual(self.opener.open.call_count, 4)
        cli_evidence = self.evidence(target)
        self.assertEqual(self.evidence(self.paths.database), cli_evidence)
        watches, subscriptions, history = cli_evidence
        self.assertEqual(len(history), 3)
        self.assertEqual({row[3] for row in history}, {"2026-07-30"})
        for rows in watches, subscriptions:
            self.assertEqual(rows, sorted(rows, key=lambda row: (row[2], row[0]), reverse=True))
        self.assertEqual([r[3] for r in watches if r[1] == FIRST], ["Track", "Updated"])
        self.assertIn("New", [row[3] for row in subscriptions])
        self.assertEqual(core.cookie_auth_statuses(self.conn)["google"]["status"], "valid")
        self.assertEqual(sorted(row["video_id"] for row in core.worker_queue_rows(self.conn)), sorted([FIRST, SECOND]))

    def test_command_saved_page_overlap_gap_and_bounded_fetch(self) -> None:
        source = self.root / "activity.html"
        source.write_text(activity_page(subscription("first")), encoding="utf-8")
        report = self.command("--html", str(source), "--max-pages", "1")
        self.assertIn("0 new exact watch events and 1 new subscription", report)
        self.assertIn("first collection", report)
        self.assertIn("Older activity remains", report)
        self.opener.open.assert_not_called()
        self.opener.open.side_effect = [first_page(subscription("new-token")), first_page(watch("fresh"))]
        replay = self.command("--max-pages", "1")
        self.assertIn("1 overlapping events", replay)
        self.assertNotIn("collection gap", replay)
        newer = self.command("--max-pages", "1")
        self.assertIn("collection gap", newer)
        self.assertEqual(self.opener.open.call_count, 2)
        self.assertEqual([len(rows) for rows in self.evidence(self.paths.database)], [1, 1, 1])

    def test_saved_page_input_errors_are_command_errors(self) -> None:
        source = self.root / "locked.html"
        source.touch()
        read = Path.read_text

        def locked(path: Path, *args, **kwargs) -> str:
            if path == source:
                raise PermissionError("cannot read saved page")
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", new=locked), self.assertRaisesRegex(SystemExit, "cannot read saved page"):
            self.command("--html", str(source), "--max-pages", "1")
        self.opener.open.assert_not_called()

    def test_command_input_errors_do_not_persist_partial_results(self) -> None:
        source = self.root / "saved.html"
        other = activity_record(STAMP, "other", "Query", "Searched for", "https://example.test")
        for args, body, error in (
            (("--max-pages", "0"), "", "at least 1"),
            (("--html", str(source)), "", "only --max-pages 1"),
            (("--html", str(source), "--max-pages", "1"), None, "file not found"),
            (("--html", str(source), "--max-pages", "1"), "malformed", "bootstrap payload"),
            (("--html", str(source), "--max-pages", "1"), activity_page(other), "no relevant"),
        ):
            if body is None:
                source.unlink(missing_ok=True)
            else:
                source.write_text(body, encoding="utf-8")
            with self.subTest(error=error), self.assertRaisesRegex(SystemExit, error):
                self.command(*args)
        self.opener.open.assert_not_called()
        self.opener.open.side_effect = [first_page(watch("lost")), TimeoutError("offline")]
        with self.assertRaisesRegex(SystemExit, "continuation"):
            self.command()
        self.assertEqual(self.evidence(self.paths.database), [[], [], []])

    def test_bounded_continuation_uses_token_and_charset_without_mutating_session(self) -> None:
        first = first_page(watch("first"))
        frame = json.dumps([[watch("second", delta=-1, title="Café")], "later"], ensure_ascii=False)
        second = Response(json.dumps([["wrb.fr", "rpc-id", frame]], ensure_ascii=False).encode("latin-1"), ACTIVITY)
        second.headers.replace_header("Content-Type", "application/json; charset=iso-8859-1")
        self.opener.open.side_effect = [first, second]
        pages = my_activity.fetch_my_activity_pages(self.cookie, max_pages=2, timeout=3.5)
        self.assertEqual([p.continuation_token for p in pages], ["opaque-continuation", "later"])
        self.assertEqual(pages[1].events[0].title, "Café")
        sent = self.opener.open.call_args_list
        self.assertEqual([call.kwargs["timeout"] for call in sent], [3.5, 3.5])
        self.assertEqual(sent[0].args[0].get_method(), "GET")
        post = sent[1].args[0]
        self.assertEqual(post.get_method(), "POST")
        self.assertEqual(post.get_header("Origin"), ACTIVITY)
        fields = urllib.parse.parse_qs(post.data.decode())
        rpc = json.loads(fields["f.req"][0])[0][0]
        self.assertEqual(json.loads(rpc[1])[1:3], ["opaque-continuation", 100])
        self.assertTrue(first.closed and second.closed)

    def test_bootstrap_and_continuation_failures_never_rotate_or_commit(self) -> None:
        before = self.cookie.read_bytes()
        error = urllib.error.HTTPError(ACTIVITY, 503, "unavailable", {}, None)
        self.addCleanup(error.close)
        for responses, expected in (
            ([TimeoutError("offline")], "Could not fetch"),
            ([Response("redirect", "https://accounts.google.com/")], "sign-in"),
            ([first_page(watch("a")), error], "HTTP 503"),
            ([first_page(watch("b")), continuation(watch("b"))], "no new activity"),
            ([first_page(watch("b")), continuation(token="unexpected")], "empty non-terminal"),
            ([first_page(watch("b")), Response("not an envelope", ACTIVITY)], "no history data"),
        ):
            self.opener.open.side_effect = responses
            with self.subTest(error=expected), self.assertRaisesRegex(my_activity.MyActivityError, expected):
                my_activity.fetch_my_activity_pages(self.cookie, max_pages=3)
            self.assertEqual(self.cookie.read_bytes(), before)
            self.assertTrue(all(r.closed for r in responses if isinstance(r, Response)))
        self.assertEqual(self.evidence(self.paths.database), [[], [], []])


class ActivityReaderImportTests(unittest.TestCase):
    def test_parsing_a_saved_page_is_independent_of_cli_and_storage(self) -> None:
        code = """
import sys
from yt_library import my_activity
from tests.activity_fixture import activity_page, activity_record
row = activity_record(1785376234140162, 'one', 'Video', 'Watched', 'https://youtu.be/abcdefghijk')
assert len(my_activity.parse_saved_activity_page(activity_page(row)).events) == 1
for name in ('cli', 'core', 'database', 'server', 'workers', 'plugins'):
    assert 'yt_library.' + name not in sys.modules, name
"""
        subprocess.run([sys.executable, "-B", "-c", code], check=True, timeout=15)
