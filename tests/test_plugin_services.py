from __future__ import annotations

from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
import json
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

from yt_library.plugin_transport import PluginMyActivitySession, PluginYoutubeBrowseSession, _SameOriginRedirect
from yt_library import core
from yt_library.plugins import PluginManager, PluginWorkerRuntime, PluginWorkerStopped, PluginYoutubeSession
from tests.support import migrated_connection
from tests.test_plugins import FakeEntryPoint, FakePlugin


class PluginServiceTests(unittest.TestCase):
    def test_unbound_context_does_not_fall_back_to_checkout_sessions(self) -> None:
        plugin = FakePlugin()
        manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}},
                                entry_points=[FakeEntryPoint(lambda: plugin)])
        self.addCleanup(manager.shutdown)
        for method, args in (
            ("youtube_video_session", ("abcdefghijk",)),
            ("youtube_browse_session", ()),
            ("my_activity_session", ()),
            ("youtube_account_identity", ()),
        ):
            with self.subTest(method=method), self.assertRaisesRegex(RuntimeError, "unavailable"):
                getattr(plugin.context, method)(*args)

    def test_session_factories_receive_only_their_bound_paths_and_proxy(self) -> None:
        plugin = FakePlugin()
        youtube, activity = Path("youtube.txt"), Path("activity.txt")
        with (
            patch("yt_library.plugin_transport.PluginYoutubeBrowseSession") as browse,
            patch("yt_library.plugin_transport.PluginMyActivitySession") as history,
            patch("yt_library.plugin_transport.open_youtube_session") as video,
        ):
            manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}},
                                    entry_points=[FakeEntryPoint(lambda: plugin)],
                                    youtube_cookie_file=youtube, my_activity_cookie_file=activity,
                                    proxy_url="configured-proxy")
            self.addCleanup(manager.shutdown)
            for factory in (browse, history, video):
                factory.assert_not_called()
            context = plugin.context
            self.assertIs(context.youtube_browse_session("https://music.youtube.com"), browse.return_value)
            self.assertIs(context.my_activity_session(), history.return_value)
            self.assertIs(context.youtube_video_session("abcdefghijk"), video.return_value)
            browse.assert_called_once_with(youtube, "configured-proxy", "https://music.youtube.com")
            history.assert_called_once_with(activity, "configured-proxy")
            video.assert_called_once_with(youtube, "configured-proxy", "abcdefghijk")

    def test_authentication_failure_during_a_worker_holds_just_its_library_and_unwinds_context(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "host.db"
            migrated_connection(path).close()
            plugin = FakePlugin()
            factory = Mock(side_effect=core.YouTubeAuthenticationError("synthetic signed-out page"))
            manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}}, db_path=path,
                                    entry_points=[FakeEntryPoint(lambda: plugin)], youtube_session_factory=factory)
            self.addCleanup(manager.shutdown)
            plugin.run_worker = lambda *_: plugin.context.youtube_video_session("abcdefghijk")
            stopped = threading.Event()
            runtime = PluginWorkerRuntime(path, run_id="a", queue_id=1, plugin_id="subtitles",
                                          worker_id="fetch", subject_id="item", stop_event=stopped)
            with self.assertRaisesRegex(PluginWorkerStopped, "synthetic signed-out"):
                manager.run_worker("subtitles", "fetch", {}, runtime)
            self.assertTrue(stopped.is_set())
            self.assertTrue(core.admin_runtime_status(path)["youtubeBlock"]["blocked"])
            stopped.clear()
            with self.assertRaises(core.YouTubeAuthenticationError):
                plugin.context.youtube_video_session("abcdefghijk")
            self.assertFalse(stopped.is_set())

    def test_filter_metadata_projection_uses_canonical_status_and_current_membership(self):
        from yt_library.plugins import _library_videos_by_id
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            conn = migrated_connection(path)
            conn.execute("INSERT INTO videos(video_id,availability,reaction,is_playable) VALUES ('abcdefghijk','subscriber_only','LIKE',0)")
            conn.execute("INSERT INTO playlists(playlist_id,title) VALUES ('PLtest','Test')")
            conn.execute("INSERT INTO playlist_items(playlist_id,position,video_id) VALUES ('PLtest',0,'abcdefghijk')")
            conn.commit()
            result = _library_videos_by_id(path, ("abcdefghijk",))[0]
            self.assertEqual(result["availability_category"], "members_only")
            self.assertEqual(result["reaction"], "LIKE")
            self.assertEqual(result["playlist_member"], 1)
            conn.execute("DELETE FROM playlist_items")
            conn.commit()
            self.assertEqual(_library_videos_by_id(path, ("abcdefghijk",))[0]["playlist_member"], 0)
            conn.close()

    def test_browse_transport_rejects_other_origins_and_cross_origin_redirects(self):
        for origin in ("https://example.com", "http://music.youtube.com", "https://music.youtube.com@evil.test"):
            with self.assertRaises(ValueError):
                PluginYoutubeBrowseSession(Path("unused"), "", origin)
        with self.assertRaises(RuntimeError):
            _SameOriginRedirect().redirect_request(urllib.request.Request("https://music.youtube.com/", headers={"Authorization": "secret"}),
                                                   None, 302, "redirect", {}, "https://example.com/")

    def test_browse_transport_owns_auth_context_limits_and_client_headers(self):
        session = object.__new__(PluginYoutubeBrowseSession)
        session._origin = "https://music.youtube.com"
        session._lock = threading.Lock()
        session._jar = Mock()
        session._config = {"INNERTUBE_CONTEXT_CLIENT_NAME": 67, "SESSION_INDEX": 2, "DELEGATED_SESSION_ID": "brand"}
        session._context = {"client": {"clientVersion": "test", "clientName": "WEB_REMIX"}}
        session._read = Mock(return_value=b'{"contents":{}}')
        with patch("yt_library.core.sapisid_auth_header", return_value="private"):
            session.browse(browse_id="example")
            request = session._read.call_args.args[0]
            self.assertEqual(request.get_header("Origin"), "https://music.youtube.com")
            self.assertEqual(request.get_header("X-youtube-client-name"), "67")
            self.assertEqual(request.get_header("X-goog-authuser"), "2")
            self.assertEqual(request.get_header("X-goog-pageid"), "brand")
            self.assertEqual(json.loads(request.data)["context"], session._context)
            for kwargs in ({}, {"browse_id": "one", "continuation": "two"}, {"continuation": "x" * 65536}):
                with self.assertRaises(ValueError):
                    session.browse(**kwargs)
            session._read.return_value = b'{"responseContext":{"loggedOut":true}}'
            with self.assertRaisesRegex(RuntimeError, "signed out"):
                session.browse(browse_id="example")

    def test_activity_watch_projection_paginates_without_exposing_session_secrets(self):
        from tests.activity_fixture import bootstrap_page, activity_record
        session = object.__new__(PluginMyActivitySession)
        bootstrap = bootstrap_page(activity_record(1_785_376_234_140_162, "token", "Song", "Watched", "https://music.youtube.com/watch?v=abcdefghijk"))
        terminal = json.dumps([["wrb.fr", "rpc-id", json.dumps([None, None]), None]])
        session.request_text = Mock(side_effect=[bootstrap, terminal])
        pages = list(session.youtube_watch_pages())
        self.assertEqual(len(pages), 2)
        self.assertTrue(pages[-1]["complete"])
        self.assertEqual(pages[0]["events"][0]["url"], "https://music.youtube.com/watch?v=abcdefghijk")
        self.assertNotIn("xsrf-token", json.dumps(pages))
        self.assertNotIn("session-id", json.dumps(pages))

    def test_account_identity_is_host_owned_lazy_and_exposed_to_plugins(self):
        plugin = FakePlugin()
        identity = Mock(return_value={"channel_id": "UC" + "a" * 22, "checked_at": "2026-10-03T00:00:00Z"})
        manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}},
                                entry_points=[FakeEntryPoint(lambda: plugin)], youtube_account_identity=identity)
        self.addCleanup(manager.shutdown)
        identity.assert_not_called()
        self.assertEqual(plugin.context.youtube_account_identity()["channel_id"], "UC" + "a" * 22)
        identity.assert_called_once_with()

    def test_discovery_adds_real_identity_without_watch_and_preserves_known_video(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            conn = migrated_connection(path)
            conn.close()
            runtime = PluginWorkerRuntime(path, run_id="run", queue_id=1, plugin_id="sample", worker_id="fetch", subject_id="item", stop_event=threading.Event())
            self.assertEqual(runtime.discover_videos([{"video_id": "abcdefghijk", "title": "Original title"}]), 1)
            self.assertEqual(runtime.discover_videos([{"video_id": "abcdefghijk", "title": "Replacement"}]), 0)
            conn = migrated_connection(path)
            self.assertEqual(conn.execute("SELECT title FROM videos").fetchone()[0], "Original title")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM history_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM worker_queue").fetchone()[0], 1)
            conn.close()
            with self.assertRaises(ValueError):
                runtime.discover_videos([{"video_id": "https://example.com"}])

    def test_video_discovery_checks_the_batch_before_committing_any_rows(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "library.sqlite3"
        conn = self.enterContext(closing(migrated_connection(path)))
        runtime = PluginWorkerRuntime(
            path, run_id="run", queue_id=1, plugin_id="sample", worker_id="fetch",
            subject_id="item", stop_event=threading.Event(),
        )
        row = {"video_id": "abcdefghijk", "title": "x" * 2001}

        def too_many():
            for _ in range(1001):
                yield row
            self.fail("Discovery consumed input beyond the size check")

        with self.assertRaisesRegex(ValueError, "At most 1000"):
            runtime.discover_videos(too_many())
        with self.assertRaisesRegex(ValueError, "valid YouTube IDs"):
            runtime.discover_videos([row, {"video_id": "bad"}])
        with patch.object(core, "enqueue_metadata_item", side_effect=RuntimeError("queue unavailable")):
            with self.assertRaisesRegex(RuntimeError, "queue unavailable"):
                runtime.discover_videos([row])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM worker_queue").fetchone()[0], 0)
        self.assertEqual(runtime.discover_videos(row for _ in range(1000)), 1)
        self.assertEqual(conn.execute("SELECT title FROM videos").fetchone()[0], "x" * 2000)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM worker_queue").fetchone()[0], 1)

    def test_discovery_captures_each_id_and_title_before_locking_the_library(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "library.sqlite3"
        observer = self.enterContext(closing(migrated_connection(path)))
        observer.execute("PRAGMA busy_timeout=0")
        runtime = PluginWorkerRuntime(
            path, run_id="run", queue_id=1, plugin_id="sample", worker_id="fetch",
            subject_id="item", stop_event=threading.Event(),
        )
        with patch("yt_library.plugins.connect", side_effect=AssertionError("Unexpected database open")):
            self.assertEqual(runtime.discover_videos([]), 0)
            with self.assertRaisesRegex(ValueError, "valid YouTube IDs"):
                runtime.discover_videos(["not a mapping"])

        class Title:
            def __str__(self) -> str:
                with observer:
                    observer.execute("BEGIN IMMEDIATE")
                return "First"

        def reused_record():
            item = {"video_id": "abcdefghijk", "title": Title()}
            yield item
            item.update(video_id="12345678901", title="Second")
            yield item
            yield {"video_id": "abcdefghijk", "title": "Duplicate"}

        self.assertEqual(runtime.discover_videos(reused_record()), 2)
        self.assertEqual(dict(observer.execute("SELECT video_id,title FROM videos")), {
            "abcdefghijk": "First", "12345678901": "Second",
        })
        self.assertEqual(observer.execute("SELECT COUNT(*) FROM worker_queue").fetchone()[0], 2)

    def test_concurrent_discovery_queues_only_the_first_insert(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "library.sqlite3"
        observer = self.enterContext(closing(migrated_connection(path)))

        def worker(plugin_id: str) -> PluginWorkerRuntime:
            return PluginWorkerRuntime(
                path, run_id="run", queue_id=1, plugin_id=plugin_id, worker_id="fetch",
                subject_id="item", stop_event=threading.Event(),
            )

        first, second = worker("first"), worker("second")
        candidate = {"video_id": "abcdefghijk", "title": "First"}
        duplicate = dict(candidate, title="Second")
        attempts = []

        def compete(sql: str) -> None:
            if attempts or not sql.strip().startswith("SELECT"):
                return
            try:
                attempts.append(second.discover_videos([duplicate]))
            except sqlite3.OperationalError as exc:
                attempts.append(exc.sqlite_errorname)

        def connect(database: Path) -> sqlite3.Connection:
            db = core.connect(database)
            db.execute("PRAGMA busy_timeout=0")
            if not connections:
                db.set_trace_callback(compete)
            connections.append(db)
            return db

        connections = []
        with patch("yt_library.plugins.connect", side_effect=connect):
            self.assertEqual(first.discover_videos([candidate]), 1)
        self.assertEqual(attempts, ["SQLITE_BUSY"])
        self.assertEqual(second.discover_videos([duplicate]), 0)
        self.assertEqual(observer.execute("SELECT title FROM videos").fetchone()[0], "First")
        self.assertEqual(observer.execute("SELECT COUNT(*) FROM worker_queue").fetchone()[0], 1)

    def test_highlighted_session_factory_and_same_plugin_followup(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            conn = migrated_connection(path)
            conn.close()
            plugin = FakePlugin()
            factory = Mock()
            manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}}, db_path=path,
                                    entry_points=[FakeEntryPoint(lambda: plugin)], youtube_session_factory=factory)
            plugin.context.youtube_video_session("abcdefghijk", comment_id="opaque.reply")
            factory.assert_called_once_with("abcdefghijk", comment_id="opaque.reply")
            runtime = PluginWorkerRuntime(path, run_id="run", queue_id=1, plugin_id="subtitles", worker_id="fetch", subject_id="item", stop_event=threading.Event())
            runtime._manager = manager
            with patch.object(manager, "enqueue_process", return_value={"queued": 1}) as enqueue:
                self.assertEqual(runtime.enqueue_process("fetch", {"video_id": ["abcdefghijk"]}), {"queued": 1})
            self.assertEqual(enqueue.call_args.args[1:3], ("subtitles", "fetch"))
            self.assertFalse(enqueue.call_args.kwargs["manual"])

    def test_google_transport_rejects_foreign_origins_and_mutating_paths(self):
        with patch("yt_library.plugin_transport._my_activity_opener", return_value=Mock()):
            session = PluginMyActivitySession(Path("cookies.txt"), "")
        for path in ("https://example.com/page", "//example.com/page", "/delete", "/product/\\example.com"):
            with self.assertRaises(ValueError):
                session.request_text(path)
        with self.assertRaises(ValueError):
            session.request_text("/page", {"delete": "all"})

    def test_next_transport_checks_authentication(self):
        session = PluginYoutubeSession(video_id="abcdefghijk", initial_data={}, opener=Mock(), cookie_jar=Mock(),
                                       api_key="public", client_version="1", client_context={"client": {}}, referer="https://www.youtube.com/watch?v=abcdefghijk")
        with patch("yt_library.core.request_youtubei_json", return_value={"responseContext": {"mainAppWebResponseContext": {"loggedOut": True}}}):
            with self.assertRaisesRegex(RuntimeError, "signed out"):
                session.request_json("next", {"continuation": "token"})


if __name__ == "__main__":
    unittest.main()
