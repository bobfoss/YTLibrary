"""Exercise feed acquisition and its write boundary without contacting YouTube."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.library_fixture import PLAYLIST, VIDEO, create_library
from tests.session_fixture import netscape_cookie
from yt_library import core, workers
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config


def continuation(token: str) -> dict:
    return {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": token}}}}


def playlist(playlist_id: str) -> dict:
    return {"lockupViewModel": {"contentId": playlist_id, "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST"}}


def clip(clip_id: str, *, action: str = "") -> dict:
    return {"gridVideoRenderer": {
        "videoId": VIDEO,
        "title": {"simpleText": clip_id},
        "menu": {"text": {"simpleText": action}},
        "viewCountText": {"simpleText": "No views"},
        "clipConfig": {"postId": clip_id, "startTimeMs": "40", "endTimeMs": "120"},
    }}


def history(*video_ids: str) -> dict:
    return {"itemSectionRenderer": {
        "header": {"itemSectionHeaderRenderer": {"title": {"simpleText": "Today"}}},
        "contents": [{"lockupViewModel": {"contentId": video}} for video in video_ids],
    }}


class FeedTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = LibraryPaths.from_config(load_config(create_library(root / "amber")))
        self.db = self.enterContext(closing(core.connect(self.paths.database)))
        self.cookie = self.paths.youtube_cookies
        self.html = self.enterContext(patch.object(core, "request_text"))
        self.html.return_value = "ytcfg.set(" + json.dumps({
            "LOGGED_IN": True, "INNERTUBE_API_KEY": "fixture", "INNERTUBE_CLIENT_VERSION": "1",
        }) + ");"
        self.api = self.enterContext(patch.object(core, "request_youtubei_json"))
        self.enterContext(patch.object(core.urllib.request, "build_opener"))

    def run_discovery(self, run_id: str = "discovery") -> None:
        with self.db:
            core.enqueue_playlist_discovery_item(self.db)
        workers.PlaylistScanWorker()._run(
            run_id, self.paths.database, self.cookie, delay=0, limit=1, force=False, record_summary=False,
        )

    def snapshot(self) -> dict:
        return {
            table: self.db.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid").fetchall()
            for table in ("playlists", "playlist_items", "playlist_tombstones", "playlist_scans", "videos", "history_events")
        }

    def test_complete_discovery_across_pages_deduplicates_before_reconciling(self) -> None:
        self.api.side_effect = [
            {"contents": [playlist("PLnew"), continuation("a")]},
            {"contents": [playlist("PLnew"), {"lockupViewModel": {"contentType": "VIDEO", "contentId": VIDEO}},
                          playlist("LL"), continuation("b")]},
            {"contents": [playlist(PLAYLIST)]},
        ]
        self.run_discovery()
        self.assertEqual([call.args[3].get("continuation") for call in self.api.call_args_list], [None, "a", "b"])
        self.assertEqual(self.api.call_args_list[0].args[3]["browseId"], "FEplaylist_aggregation")
        self.assertEqual({r[0] for r in self.db.execute("SELECT playlist_id FROM playlists")}, {PLAYLIST, "PLnew"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM playlist_tombstones").fetchone()[0], 0)
        self.assertCountEqual([r["playlist_id"] for r in core.playlist_scan_queue_rows(self.db)], [PLAYLIST, "PLnew"])

    def test_complete_discovery_can_remove_an_absent_owned_playlist(self) -> None:
        self.api.return_value = {"contents": [playlist("PLnew")]}
        self.run_discovery()
        self.assertEqual(self.db.execute("SELECT playlist_id FROM playlist_tombstones").fetchone()[0], PLAYLIST)
        self.assertEqual([r[0] for r in self.db.execute("SELECT playlist_id FROM playlists")], ["PLnew"])

    def test_no_membership_change_on_empty_filtered_feed_or_failed_continuation(self) -> None:
        original = self.snapshot()
        for name, pages in (
            ("system-only", [{"contents": [playlist("LL")]}]),
            ("timeout", [{"contents": [playlist("PLnew"), continuation("next")]}, TimeoutError()]),
        ):
            with self.subTest(name=name):
                self.api.side_effect = pages
                self.run_discovery(name)
                self.assertEqual(self.snapshot(), original)
                self.assertEqual(core.worker_queue_count(self.db), 0)
                self.assertEqual(self.db.execute(
                    "SELECT failed FROM playlist_scan_worker_runs WHERE run_id=?", (name,),
                ).fetchone()[0], 1)

    def test_rejected_session_and_missing_client_configuration_never_fetch_pages(self) -> None:
        self.html.return_value = '{"LOGGED_IN":false}'
        with self.assertRaises(core.YouTubeAuthenticationError):
            core.fetch_current_youtube_playlists(self.cookie)
        self.html.return_value = '{"LOGGED_IN":true}'
        with self.assertRaisesRegex(RuntimeError, "configuration"):
            core.fetch_current_youtube_playlists(self.cookie)
        self.api.assert_not_called()

    def test_cli_custom_feed_adds_without_pruning_and_respects_system_flag(self) -> None:
        self.api.return_value = {"contents": [playlist("PLnew"), playlist("LL")]}
        for include in (False, True):
            with self.subTest(include=include), redirect_stdout(StringIO()):
                core.discover_current_playlists(SimpleNamespace(
                    db=self.paths.database, thumbs=self.paths.thumbnail_dir, cookies=self.cookie,
                    browse_id="custom", include_system=include,
                ))
                self.assertEqual(self.api.call_args.args[3]["browseId"], "custom")
                ids = {r[0] for r in self.db.execute("SELECT playlist_id FROM playlists")}
                self.assertEqual(ids, {PLAYLIST, "PLnew", "LL"} if include else {PLAYLIST, "PLnew"})

    def test_history_requests_only_enough_pages_and_preserves_occurrences(self) -> None:
        self.api.side_effect = [
            {"contents": [history("first", "second"), continuation("a")]},
            {"contents": [history("second", "last"), continuation("b")]},
        ]
        rows = core.fetch_youtube_history_web(self.cookie, limit=2, start=2, timezone_name="Invalid/Name")
        self.assertEqual([row["video_id"] for row in rows], ["second", "second"])
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.api.call_args.args[3]["continuation"], "a")
        self.assertEqual(self.api.call_args.args[3]["context"]["client"]["timeZone"], "UTC")

    def test_history_stops_at_a_real_last_page_or_rejects_a_signed_out_page(self) -> None:
        self.api.return_value = {"contents": [history(VIDEO)]}
        rows = core.fetch_youtube_history_web(self.cookie)
        self.assertEqual([row["video_id"] for row in rows], [VIDEO])
        self.html.return_value = "Keep track of what you watch"
        with self.assertRaises(core.YouTubeAuthenticationError):
            core.fetch_youtube_history_web(self.cookie)
        self.html.return_value = ""
        with self.assertRaisesRegex(RuntimeError, "configuration"):
            core.fetch_youtube_history_web(self.cookie)
        self.api.assert_called_once()

    def test_cli_preserves_explicit_owner_metadata_and_does_not_reconcile(self) -> None:
        record = {"playlist_id": "PLnew", "owner_channel_id": "UCexample", "owner_thumbnail_url": "owner",
                  "thumbnail_url": "", "title": "Example", "url": "playlist"}
        with (
            patch.object(core, "fetch_current_youtube_playlists", return_value=(object(), [record])),
            patch.object(core, "cache_channel_thumbnail", return_value="image.jpg") as cache,
            redirect_stdout(StringIO()),
        ):
            core.discover_current_playlists(SimpleNamespace(
                db=self.paths.database, thumbs=self.paths.thumbnail_dir, cookies=self.cookie,
                browse_id="custom", include_system=False, paths=self.paths,
            ))
        self.assertEqual(cache.call_args.args[1:3], ("UCexample", "owner"))
        self.assertEqual(cache.call_args.args[3], self.paths.video_thumbnail_dir)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM playlists").fetchone()[0], 2)

    def test_member_continuation_prefers_valid_executor_or_view_model_and_ignores_noise(self) -> None:
        self.assertEqual(core.playlist_continuation_token({
            "continuationItemRenderer": {"continuationEndpoint": {
                "commandExecutorCommand": {"commands": [None, {}, {"continuationCommand": {"token": "preferred"}}]},
                "continuationCommand": {"token": "fallback"},
            }},
        }), "preferred")
        self.assertEqual(core.playlist_continuation_token({
            "continuationItemViewModel": {"continuationCommand": {
                "innertubeCommand": {"continuationCommand": {"token": "new"}},
            }},
        }), "new")
        self.assertEqual(core.playlist_continuation_token({"contents": [
            {"continuationItemViewModel": {}}, {"continuationItemRenderer": {}}, continuation("simple"),
        ]}), "simple")
        self.assertEqual(core.playlist_continuation_token({"contents": []}), "")
        self.assertEqual(core.playlist_continuation_token({
            "continuationItemViewModel": {"continuationCommand": {"innertubeCommand": None}},
            "continuationItemRenderer": {"continuationEndpoint": {
                "commandExecutorCommand": {"commands": [None, {}, {"continuationCommand": {"token": " "}}]},
                "continuationCommand": {"token": "fallback"},
            }},
        }), "fallback")

    def test_invalid_continuation_cannot_remove_playlists_or_enqueue_partial_records(self) -> None:
        original = self.snapshot()
        for name, last in (
            ("cycle", {"contents": [playlist("PLsecond"), continuation("again")]}),
            ("broken-marker", {"contents": [playlist("PLsecond"), continuation("")]}),
            ("no-body", None),
            ("shell", {"responseContext": {"loggedOut": False}}),
            ("no-members", {"contents": []}),
            ("missing-id", {"contents": [playlist("PLtwo"), playlist("")]}),
            ("blank-id", {"contents": [playlist("PLtwo"), playlist(" ")]}),
            ("null-endpoint", {"contents": [playlist("PLtwo"), {"continuationItemRenderer": {"continuationEndpoint": None}}]}),
            ("error", {"error": {"message": "opaque"}, "contents": [playlist("PLsecond")]}),
            ("wrong-type", {"contents": [{"lockupViewModel": {"contentId": "not-playlist"}}]}),
        ):
            with self.subTest(case=name):
                self.api.side_effect = [{"contents": [playlist("PLone"), continuation("again")]}, last]
                self.run_discovery(name)
                self.assertEqual(self.snapshot(), original)
                self.assertEqual(core.worker_queue_count(self.db), 0)
                row = self.db.execute("SELECT failed, found FROM playlist_scan_worker_runs WHERE run_id=?", (name,)).fetchone()
                self.assertEqual(tuple(row), (1, 0))
                error = self.db.execute(
                    "SELECT message FROM playlist_scan_worker_log WHERE level='error' AND run_id=?", (name,),
                ).fetchone()[0]
                self.assertIn("Playlist discovery failed", error)
                self.assertNotIn("opaque", error)

    def test_explicit_signout_on_a_later_page_blocks_and_retains_discovery(self) -> None:
        original = self.snapshot()
        self.api.side_effect = [{"contents": [playlist("PLnew"), continuation("a")]},
                                {"responseContext": {"mainAppWebResponseContext": {"loggedOut": True}}}]
        self.run_discovery()
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertTrue(core.external_service_block(self.db, "youtube")["blocked"])
        self.assertEqual(self.db.execute("SELECT status FROM playlist_scan_worker_runs").fetchone()[0], "blocked")

    def test_cli_cycle_aborts_before_caching_or_saving(self) -> None:
        original = self.snapshot()
        self.api.side_effect = [{"contents": [playlist("PLone"), continuation(token)]} for token in ("a", "b", "a")]
        with patch.object(core, "cache_thumbnail", return_value="") as cache, self.assertRaisesRegex(RuntimeError, "repeated"):
            core.discover_current_playlists(SimpleNamespace(
                db=self.paths.database, thumbs=self.paths.thumbnail_dir, cookies=self.cookie,
                browse_id="custom", include_system=True,
            ))
        cache.assert_not_called()
        self.assertEqual(self.snapshot(), original)

    def test_modern_continuation_does_not_end_discovery_early(self) -> None:
        self.api.side_effect = [
            {"contents": [playlist("PLnew"), {"continuationItemViewModel": {"continuationCommand": {
                "innertubeCommand": {"continuationCommand": {"token": "next"}},
            }}}]},
            {"contents": [playlist(PLAYLIST)]},
        ]
        self.run_discovery()
        self.assertEqual([r[0] for r in self.db.execute("SELECT playlist_id FROM playlist_tombstones")], [])
        self.assertEqual(self.api.call_args.args[3]["continuation"], "next")

    def test_history_partial_batch_cannot_become_a_complete_scan(self) -> None:
        original = self.snapshot()
        for mode, final in (("verify", {"contents": [history("late"), continuation("a")]}),
                            ("recent", {"responseContext": {}})):
            with self.subTest(mode=mode):
                with self.db:
                    core.enqueue_history_task(self.db, mode)
                self.api.side_effect = [{"contents": [history("unrelated"), continuation("a")]}, final]
                workers.LiveHistoryWorker()._run(mode, self.paths.database, self.cookie, mode, "UTC")
                self.assertEqual(self.snapshot(), original)
                self.assertEqual(self.db.execute(
                    "SELECT status FROM live_history_worker_runs WHERE run_id=?", (mode,),
                ).fetchone()[0], "error")
                self.assertTrue(self.db.execute(
                    "SELECT 1 FROM worker_queue WHERE worker_type='history' AND task_type=?", (mode,),
                ).fetchone())

    def test_ambiguous_or_invalid_markers_abort_before_following_any_token(self) -> None:
        for other in (continuation("b"), continuation(" "), {"continuationItemRenderer": None}):
            with self.subTest(other=other):
                self.api.reset_mock()
                self.api.side_effect = [{"contents": [playlist("PLnew"), continuation("a"), other]},
                                        {"contents": [playlist(PLAYLIST)]}]
                with self.assertRaisesRegex(RuntimeError, "continuation"):
                    core.fetch_current_youtube_playlists(self.cookie)
                self.api.assert_called_once()

    def test_failed_discovery_can_retry_from_start_with_redundant_markers(self) -> None:
        self.api.side_effect = [
            {"contents": [playlist("PLmissing"), continuation("a")]},
            {"contents": [playlist("PLmissing"), continuation("a")]},
            {"contents": [playlist("PLnew"), continuation("a"), continuation("a")]},
            {"contents": [playlist(PLAYLIST)]},
        ]
        self.run_discovery("failed")
        self.run_discovery("retry")
        self.assertEqual([call.args[3].get("continuation") for call in self.api.call_args_list], [None, "a", None, "a"])
        self.assertEqual({r[0] for r in self.db.execute("SELECT playlist_id FROM playlists")}, {PLAYLIST, "PLnew"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM playlist_tombstones").fetchone()[0], 0)

    def test_stop_during_discovery_preserves_queue(self) -> None:
        worker = workers.PlaylistScanWorker()
        original = self.snapshot()
        with self.db:
            core.enqueue_playlist_discovery_item(self.db)

        def stop(*args):
            worker._stop.set()
            return {"contents": [playlist("PLnew"), continuation("next")]} if more else {"contents": [playlist("PLnew")]}

        for run_id, more in (("interrupted", True), ("last", False)):
            with self.subTest(more=more):
                worker._stop.clear()
                self.api.reset_mock()
                self.api.side_effect = stop
                worker._run(run_id, self.paths.database, self.cookie, delay=0, limit=1, force=False, record_summary=False)
                self.api.assert_called_once()
                self.assertEqual(self.snapshot(), original)
                self.assertEqual(core.worker_queue_count(self.db), 1)
                self.assertEqual(self.db.execute(
                    "SELECT status FROM playlist_scan_worker_runs WHERE run_id=?", (run_id,),
                ).fetchone()[0], "stopped")

    def test_stop_during_history_fetch_skips_reconciliation_even_on_the_last_page(self) -> None:
        worker = workers.LiveHistoryWorker()
        original = self.snapshot()
        with self.db:
            core.enqueue_history_task(self.db, "verify")

        def stop(*args):
            worker._stop.set()
            return {"contents": [history("different")]}

        self.api.side_effect = stop
        worker._run("stop", self.paths.database, self.cookie, "verify", "UTC")
        self.api.assert_called_once()
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertEqual(self.db.execute("SELECT status FROM live_history_worker_runs").fetchone()[0], "stopped")

    def test_history_distinguishes_empty_first_request_from_a_disappearing_prefix(self) -> None:
        self.api.return_value = {"contents": []}
        self.assertEqual(core.fetch_youtube_history_web(self.cookie), [])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            core.fetch_youtube_history_web(self.cookie, start=2)
        self.api.return_value = {"contents": [history(VIDEO)]}
        self.assertEqual(core.fetch_youtube_history_web(self.cookie, start=2), [])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            core.fetch_youtube_history_web(self.cookie, start=3)

    def test_session_probe_and_history_fetch_share_explicit_signout_signals(self) -> None:
        self.cookie.write_bytes(netscape_cookie("youtube.com"))
        base = self.html.return_value
        for page in (
            base.replace("true", "false"), "Watch history isn't viewable when signed out",
            "Keep track of what you watch",
        ):
            with self.subTest(page=page):
                self.html.return_value = page
                check = core.youtube_session_status(self.cookie, verify_remote=True)
                self.assertEqual(check.status, "rejected")
                self.assertIn("player_status=missing", check.diagnostics)
                with self.assertRaises(core.YouTubeAuthenticationError):
                    core.fetch_youtube_history_web(self.cookie)
        self.api.assert_not_called()
        self.html.return_value = base + " ServiceLogin"
        self.api.return_value = {"contents": [history(VIDEO)]}
        self.assertEqual(core.youtube_session_status(self.cookie, verify_remote=True), core.SessionCheck("valid"))
        self.assertEqual(core.fetch_youtube_history_web(self.cookie)[0]["video_id"], VIDEO)

    def test_clips_can_finish_on_the_embedded_page_without_a_browse_configuration(self) -> None:
        self.html.return_value = '{"LOGGED_IN":true}; var ytInitialData = ' + json.dumps({
            "contents": [clip("one", action="Delete clip"), {"gridVideoRenderer": {}}, clip(""), clip("two")],
        }) + ";"
        opener, rows = core.fetch_current_youtube_clips(self.cookie)
        self.assertIs(opener, self.html.call_args.args[0])
        self.assertEqual(self.html.call_args.args[1], "https://www.youtube.com/feed/clips")
        self.api.assert_not_called()
        self.assertEqual([(r["clip_id"], r["ownership"], r["view_count"]) for r in rows],
                         [("one", "mine", 0), ("two", "unknown", 0)])
        self.assertEqual((rows[0]["start_ms"], rows[0]["end_ms"]), (40, 120))

    def test_clips_fall_back_to_browse_and_keep_first_occurrence_in_feed_order(self) -> None:
        self.api.side_effect = [
            {"contents": [clip("one", action="Report"), continuation("a")]},
            {"contents": [clip("one"), clip("two"), continuation("b")]},
            {"contents": [clip("three")]},
        ]
        opener, rows = core.fetch_current_youtube_clips(self.cookie)
        self.assertEqual([(r["clip_id"], r["ownership"]) for r in rows],
                         [("one", "others"), ("two", "unknown"), ("three", "unknown")])
        calls = [call.args for call in self.api.call_args_list]
        self.assertEqual(calls[0][3]["browseId"], "FEclips")
        self.assertEqual([args[3].get("continuation") for args in calls], [None, "a", "b"])
        for args in calls:
            self.assertIs(args[0], opener)
            self.assertIs(args[1], calls[0][1])
            self.assertEqual(args[3]["context"], {"client": {"clientName": "WEB", "clientVersion": "1", "visitorData": ""}})
            self.assertEqual((args[2], args[4], args[5]), ("fixture", "https://www.youtube.com/feed/clips", "1"))

    def test_embedded_clip_page_continues_without_a_second_first_request(self) -> None:
        self.html.return_value += "var ytInitialData = " + json.dumps({
            "contents": [clip("one"), continuation("more")],
        }) + ";"
        self.api.return_value = {"contents": [clip("two")]}
        _, rows = core.fetch_current_youtube_clips(self.cookie)
        self.assertEqual([r["clip_id"] for r in rows], ["one", "two"])
        self.api.assert_called_once()
        self.assertEqual(self.api.call_args.args[3]["continuation"], "more")

    def test_clip_feed_needs_a_signed_in_page_and_a_data_source(self) -> None:
        self.html.return_value = '{"LOGGED_IN":false}'
        with self.assertRaises(core.YouTubeAuthenticationError):
            core.fetch_current_youtube_clips(self.cookie)
        self.html.return_value = '{"LOGGED_IN":true}'
        with self.assertRaisesRegex(RuntimeError, "clips"):
            core.fetch_current_youtube_clips(self.cookie)
        self.api.assert_not_called()

    def test_empty_clip_list_and_duplicate_only_page_are_not_corruption(self) -> None:
        self.api.side_effect = [
            {"contents": []},
            {"contents": [clip("one"), continuation("a")]},
            {"contents": [clip("one"), continuation("b")]},
            {"contents": [clip("two")]},
        ]
        self.assertEqual(core.fetch_current_youtube_clips(self.cookie)[1], [])
        _, rows = core.fetch_current_youtube_clips(self.cookie)
        self.assertEqual([r["clip_id"] for r in rows], ["one", "two"])

    def test_modern_clip_continuation_needs_api_configuration(self) -> None:
        initial = self.html.return_value
        first = {"contents": [clip("one"), {"continuationItemViewModel": {
            "continuationCommand": {"innertubeCommand": {"continuationCommand": {"token": "more"}}},
        }}]}
        self.html.return_value = initial + "var ytInitialData = " + json.dumps(first) + ";"
        self.api.return_value = {"contents": [clip("two")]}
        _, rows = core.fetch_current_youtube_clips(self.cookie)
        self.assertEqual([r["clip_id"] for r in rows], ["one", "two"])
        self.assertEqual(self.api.call_args.args[3]["continuation"], "more")
        self.html.return_value = '{"LOGGED_IN":true};var ytInitialData = ' + json.dumps(first) + ";"
        with self.assertRaisesRegex(RuntimeError, "configuration"):
            core.fetch_current_youtube_clips(self.cookie)
        self.api.assert_called_once()

    def run_clip_discovery(self, worker: workers.ClipWorker) -> int:
        with self.db:
            core.enqueue_clip_item(self.db, clip_id="", task_type="discover", mode="all")
        row = dict(core.worker_queue_rows(self.db)[0])
        worker._run("clips", self.paths.database, self.cookie, row, "")
        return row["queue_id"]

    def test_failed_clip_pages_cannot_publish_partial_results_or_followups(self) -> None:
        before = self.db.execute("SELECT * FROM clips").fetchall()
        first = {"contents": [clip("one"), continuation("next")]}
        for page in (
            {"contents": [clip("two"), continuation("next")]},
            {"contents": [clip("two"), continuation("a"), continuation("b")]},
            {"contents": [clip("two"), continuation("")]},
            {"contents": [clip("two")], "error": {"message": "bad feed"}},
            {"responseContext": {"loggedOut": False}},
            None,
        ):
            with self.subTest(page=page):
                self.api.side_effect = [first, page]
                self.run_clip_discovery(workers.ClipWorker())
                self.assertEqual(self.db.execute("SELECT * FROM clips").fetchall(), before)
                self.assertEqual(core.worker_queue_count(self.db), 0)
        self.api.side_effect = [first, {"contents": [clip("two")]}]
        self.run_clip_discovery(workers.ClipWorker())
        self.assertEqual([row["clip_id"] for row in core.worker_queue_rows(self.db)], ["one", "two"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM clips").fetchone()[0], 3)

    def test_signout_retains_clip_discovery_without_partial_rows(self) -> None:
        before = self.db.execute("SELECT * FROM clips").fetchall()
        self.api.side_effect = [{"contents": [clip("one"), continuation("next")]},
                                {"responseContext": {"loggedOut": True}}]
        queue_id = self.run_clip_discovery(workers.ClipWorker())
        self.assertEqual(self.db.execute("SELECT * FROM clips").fetchall(), before)
        self.assertTrue(core.external_service_block(self.db, "youtube")["blocked"])
        self.assertEqual([r["queue_id"] for r in core.worker_queue_rows(self.db)], [queue_id])

    def test_interrupted_request_preserves_pending_clip_discovery(self) -> None:
        worker = workers.ClipWorker()

        def cancel(*args):
            worker._stop.set()
            raise TimeoutError("interrupted")

        self.api.side_effect = cancel
        queue_id = self.run_clip_discovery(worker)
        self.assertEqual([r["queue_id"] for r in core.worker_queue_rows(self.db)], [queue_id])

    def test_stop_before_between_or_during_final_clip_pages_keeps_pending_discovery(self) -> None:
        worker = workers.ClipWorker()
        before = self.db.execute("SELECT * FROM clips").fetchall()
        worker._stop.set()
        queue_id = self.run_clip_discovery(worker)
        self.html.assert_not_called()

        def cancel(*args):
            worker._stop.set()
            return {"contents": [clip("one"), *markers]}

        for markers in ([continuation("next")], []):
            with self.subTest(markers=markers):
                worker._stop.clear()
                self.api.reset_mock()
                self.api.side_effect = cancel
                self.run_clip_discovery(worker)
                self.api.assert_called_once()
                self.assertEqual(self.db.execute("SELECT * FROM clips").fetchall(), before)
                self.assertEqual([r["queue_id"] for r in core.worker_queue_rows(self.db)], [queue_id])
                self.assertFalse(worker.blocked_reason())
