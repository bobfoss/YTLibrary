"""Offline dispatch to direct and video-discovered channel metadata."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import CHANNEL, VIDEO, create_library
from yt_library import core, workers
from yt_library.request_pacing import QueueRateLimitStop
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config

DISCOVERED = "UCnewchannel12345678901"
PROXY = "socks5://127.0.0.1:1080"


class ChannelJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = load_config(create_library(self.root / "amber"))
        self.paths = LibraryPaths.from_config(self.settings)
        self.conn = self.enterContext(closing(core.connect(self.paths.database)))
        self.worker = workers.MetadataWorker()
        self.youtube = self.enterContext(patch.object(workers.metadata, "load_cookie_opener"))
        self.archive = self.enterContext(patch.object(core, "load_cookie_opener"))
        self.anonymous = self.enterContext(patch.object(core, "network_opener"))
        self.page = self.enterContext(patch.object(core, "request_text", return_value='{"LOGGED_IN":true}'))
        self.lookup = self.enterContext(patch.object(core, "archivarix_lookup_channel", return_value={}))
        self.cache = self.enterContext(patch.object(core, "cache_channel_thumbnail", return_value=""))
        self.watch = self.enterContext(patch.object(workers.metadata, "fetch_watch_metadata", return_value={
            "video_id": VIDEO, "title": "New observation", "channel_id": DISCOVERED, "channel": "Watch title",
        }))
        self.enterContext(patch.object(workers.diagnostics, "probe_youtube_authentication_ytdlp", return_value="fixture"))

    def enqueue(self, *items: str) -> None:
        with self.conn:
            for priority, item in enumerate(items):
                if item == VIDEO:
                    core.enqueue_metadata_item(self.conn, video_id=VIDEO, priority=priority)
                else:
                    core.enqueue_metadata_item(self.conn, channel_id=item, metadata_source="channel", priority=priority)

    def run_jobs(self, run_id: str = "metadata", limit: int = 0, delay: float = 0) -> tuple:
        self.worker._run(run_id, self.paths.database, self.paths.youtube_cookies, self.paths.video_thumbnail_dir,
                         delay, limit, False, 30, True, proxy_url=PROXY)
        return tuple(self.conn.execute(
            "SELECT status, processed, found, failed FROM metadata_worker_runs WHERE run_id=?", (run_id,),
        ).fetchone())

    def test_no_channel_reference_and_existing_channel_skip_the_page(self) -> None:
        for values in ({}, {"channel_id": CHANNEL}):
            self.assertEqual(core.fetch_new_channel_metadata_if_needed(
                self.conn, object(), self.paths.video_thumbnail_dir, values,
            ), ({}, "", ""))
        self.page.assert_not_called()
        self.lookup.assert_not_called()

    def test_missing_channel_fields_can_be_recovered_without_changing_youtube_status(self) -> None:
        self.lookup.return_value = {"channelTitle": "Recovered title", "channelStatus": "deleted"}
        self.page.return_value = (
            '{"LOGGED_IN":true}<script>var ytInitialData = {"metadata":{"channelMetadataRenderer":'
            '{"title":"Canonical","externalId":"UCexample"}}};</script>'
        )
        metadata = core.fetch_channel_metadata(object(), CHANNEL, self.paths.video_thumbnail_dir)
        self.assertEqual(metadata["channel"], "Canonical")
        self.assertTrue(metadata["channel_status_observed"])
        self.assertEqual(metadata["channel_status"], "")
        self.assertEqual(metadata["channel_status_reason"], "")
        self.lookup.assert_called_once()

    def test_fallback_timeout_preserves_channel_and_skips_if_authentication_required(self) -> None:
        self.lookup.side_effect = TimeoutError()
        self.page.return_value = '{"LOGGED_IN":false}'
        metadata = core.fetch_channel_metadata(object(), CHANNEL, self.paths.video_thumbnail_dir)
        self.assertEqual(metadata["requested_channel_reference"], CHANNEL)
        self.assertEqual(metadata["channel_subscribed"], "")
        with self.assertRaises(core.YouTubeAuthenticationError):
            core.fetch_channel_metadata(object(), CHANNEL, self.paths.video_thumbnail_dir, require_authenticated=True)
        self.lookup.assert_called_once()

    def test_failed_new_channel_preserves_watch_identity_and_consumes_the_video_job(self) -> None:
        self.enqueue(VIDEO)
        self.page.side_effect = TimeoutError("channel timeout")
        self.assertEqual(self.run_jobs(), ("complete", 1, 1, 0))
        self.assertEqual(tuple(self.conn.execute(
            "SELECT title, fetch_status, fetch_error FROM channels WHERE channel_id=?", (DISCOVERED,),
        ).fetchone()), ("Watch title", "error", "channel timeout"))
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertEqual(self.conn.execute("SELECT title FROM videos WHERE video_id=?", (VIDEO,)).fetchone()[0],
                         "New observation")
        self.lookup.assert_not_called()

    def test_missing_channel_metadata_has_the_same_status_on_both_paths(self) -> None:
        self.enqueue(CHANNEL, VIDEO)
        with (patch.object(workers.metadata, "fetch_channel_metadata", return_value={"channel_id": CHANNEL}),
              patch.object(core, "fetch_channel_metadata", return_value={"channel_id": DISCOVERED})):
            self.assertEqual(self.run_jobs(), ("complete", 2, 2, 0))
        self.assertCountEqual([row[0] for row in self.conn.execute(
            "SELECT video_id FROM metadata_worker_log WHERE level='channel' AND message LIKE 'no_metadata:%'",
        )], [CHANNEL, DISCOVERED])

    def test_stop_before_first_item_preserves_all_jobs(self) -> None:
        self.enqueue(CHANNEL, VIDEO)
        self.worker._stop.set()
        self.assertEqual(self.run_jobs(), ("stopped", 0, 0, 0))
        self.assertEqual(core.worker_queue_count(self.conn), 2)
        self.youtube.assert_not_called()

    def test_stop_after_an_item_preserves_only_remaining_jobs(self) -> None:
        self.enqueue(CHANNEL, VIDEO)
        self.page.side_effect = lambda *_: self.worker._stop.set() or '{"LOGGED_IN":true}'
        self.assertEqual(self.run_jobs(), ("stopped", 1, 1, 0))
        self.assertEqual([r["video_id"] for r in core.metadata_queue_rows(self.conn)], [VIDEO])
        self.watch.assert_not_called()

    def test_limit_delay_and_summary_leave_next_job_available(self) -> None:
        self.enqueue(CHANNEL, VIDEO)
        self.assertEqual([r["video_id"] for r in core.metadata_queue_rows(self.conn, limit=1, offset=1)], [VIDEO])
        with patch.object(self.worker._stop, "wait") as pause:
            self.assertEqual(self.run_jobs(limit=1, delay=0.25), ("complete", 1, 1, 0))
            pause.assert_called_once_with(0.25)
        self.assertEqual([r["video_id"] for r in core.metadata_queue_rows(self.conn)], [VIDEO])
        messages = [r[0] for r in self.conn.execute("SELECT message FROM metadata_worker_log ORDER BY id")]
        self.assertEqual((messages[0], messages[-1]), ("Queued 2 metadata items", "Worker complete: 1 processed"))

    def test_rate_limit_during_optional_channel_fallback_keeps_the_video_job(self) -> None:
        self.enqueue(VIDEO)
        self.lookup.side_effect = QueueRateLimitStop("Rate limited")
        self.assertEqual(self.run_jobs(), ("stopped", 0, 0, 0))
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertIn("Queue stopped", self.conn.execute(
            "SELECT message FROM metadata_worker_log WHERE level='queue warn' ORDER BY id DESC LIMIT 1",
        ).fetchone()[0])

    def test_authentication_failure_does_not_commit_partial_video_and_logs_the_failing_subject(self) -> None:
        before = list(self.conn.execute("SELECT * FROM videos"))
        self.page.side_effect = core.YouTubeAuthenticationError("YouTube session rejected")
        for name, item, expected in (("direct", CHANNEL, CHANNEL), ("discovered", VIDEO, DISCOVERED)):
            with self.subTest(name=name):
                self.enqueue(item)
                self.assertEqual(self.run_jobs(name), ("error", 0, 0, 0))
                self.assertIn("session rejected", self.worker.blocked_reason())
                self.assertEqual(list(self.conn.execute("SELECT * FROM videos")), before)
                self.assertEqual(core.worker_queue_count(self.conn), 1)
                self.assertEqual(self.conn.execute(
                    "SELECT video_id FROM metadata_worker_log WHERE level='debug' AND run_id=?", (name,),
                ).fetchone()[0], expected)
                self.assertTrue(core.external_service_block(self.conn, "youtube")["blocked"])
                self.lookup.assert_not_called()
                with self.conn:
                    core.clear_external_service_block(self.conn, "youtube")
                    core.remove_worker_queue_entry(self.conn, core.metadata_queue_rows(self.conn)[0]["queue_id"])

    def test_dispatch_binds_both_channel_paths_to_the_selected_library(self) -> None:
        cobalt = load_config(create_library(self.root / "cobalt", alternate=True))
        cobalt.update(archivarix_cookies=str(self.root / "custom" / "archive.txt"))
        for settings in (self.settings, cobalt):
            paths = LibraryPaths.from_config(settings)
            with self.subTest(library=paths.database.parent.name), closing(core.connect(paths.database)) as conn:
                with conn:
                    core.enqueue_metadata_item(conn, channel_id=CHANNEL, metadata_source="channel")
                    core.enqueue_metadata_item(conn, video_id=VIDEO)
                self.archive.reset_mock()
                self.youtube.reset_mock()
                self.lookup.reset_mock()
                self.lookup.return_value = {"channelTitle": "Archived", "channelDescription": paths.database.parent.name}
                dispatcher = workers.WorkerQueueDispatcher()
                config = dict(settings, dispatch_mode="throttle", youtube_max_in_flight=1, use_proxy=True, proxy=PROXY)
                with patch.object(workers.dispatcher, "probe_socks5_proxy", return_value=(True, "")):
                    self.assertTrue(dispatcher.start(*paths.worker_args(config))["started"])
                    try:
                        dispatcher.join(timeout=5)
                        self.assertFalse(dispatcher.is_alive())
                    finally:
                        dispatcher.shutdown()
                self.assertEqual(core.worker_queue_count(conn), 0)
                self.assertEqual([c.args for c in self.youtube.call_args_list], [(paths.youtube_cookies, PROXY)] * 2)
                self.assertEqual([c.args for c in self.archive.call_args_list], [(paths.archivarix_cookies, PROXY)] * 2)
                self.assertCountEqual([c.args for c in self.lookup.call_args_list], [
                    (CHANNEL, self.archive.return_value), (DISCOVERED, self.archive.return_value),
                ])
                self.assertEqual([r[0] for r in conn.execute("SELECT description FROM channels ORDER BY channel_id")],
                                 [paths.database.parent.name] * 2)
                self.anonymous.assert_not_called()
        self.assertEqual([r[0] for r in self.conn.execute("SELECT DISTINCT description FROM channels")], ["amber"])

    def test_without_an_archive_path_fallback_is_anonymous_and_still_uses_the_proxy(self) -> None:
        self.enqueue(CHANNEL, VIDEO)
        self.assertEqual(self.run_jobs(), ("complete", 2, 2, 0))
        self.archive.assert_not_called()
        self.assertEqual([c.args for c in self.anonymous.call_args_list], [(PROXY,)] * 2)
        self.assertEqual([c.args[1] for c in self.lookup.call_args_list], [self.anonymous.return_value] * 2)

    def test_stop_during_watch_commits_the_video_but_does_not_start_optional_fetch(self) -> None:
        self.enqueue(VIDEO, CHANNEL)

        def stop(*args, **kwargs):
            self.worker._stop.set()
            return self.watch.return_value

        self.watch.side_effect = stop
        self.assertEqual(self.run_jobs(), ("stopped", 1, 1, 0))
        self.assertEqual([r["channel_id"] for r in core.metadata_queue_rows(self.conn)], [CHANNEL])
        self.assertEqual(self.conn.execute("SELECT title FROM videos WHERE video_id=?", (VIDEO,)).fetchone()[0],
                         "New observation")
        self.page.assert_not_called()
        self.lookup.assert_not_called()

    def test_stop_during_delay_preserves_remaining_jobs(self) -> None:
        self.enqueue(CHANNEL, VIDEO)
        with patch.object(self.worker._stop, "wait", side_effect=lambda _: self.worker._stop.set()):
            self.assertEqual(self.run_jobs(delay=0.25), ("stopped", 1, 1, 0))
        self.assertEqual([r["video_id"] for r in core.metadata_queue_rows(self.conn)], [VIDEO])
        self.watch.assert_not_called()
