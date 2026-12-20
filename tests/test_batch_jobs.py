"""History batch boundaries and optional-source failures without account access."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import VIDEO, create_library
from yt_library import core, workers
from yt_library.network import ProxyUnavailableError
from yt_library.request_pacing import QueueRateLimitStop
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config


class BatchTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = load_config(create_library(root / "library"))
        self.paths = LibraryPaths.from_config(self.config)
        self.db = self.enterContext(closing(core.connect(self.paths.database)))
        self.worker = workers.LiveHistoryWorker()
        self.fetch = self.enterContext(patch.object(workers.history, "fetch_youtube_history_web"))
        self.enterContext(patch.object(workers.diagnostics, "probe_youtube_authentication_ytdlp", return_value="fixture"))
        self.enterContext(patch.object(workers.history, "HISTORY_BATCH_SIZE", 2))
        self.enterContext(patch.object(workers.history, "RECENT_HISTORY_BATCH_SIZE", 3))
        self.enterContext(patch.object(workers.history, "HISTORY_BATCH_DELAY_SECONDS", 0))

    def run_history(self, run_id: str = "test", mode: str = "verify"):
        with self.db:
            core.enqueue_history_task(self.db, mode)
        self.worker._run(run_id, self.paths.database, self.paths.youtube_cookies, mode, "UTC")
        return self.db.execute("SELECT * FROM live_history_worker_runs WHERE run_id=?", (run_id,)).fetchone()

    def pending(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM worker_queue WHERE worker_type='history'").fetchone()[0]

    def test_verify_reads_until_empty_page_and_retains_existing_progress(self) -> None:
        self.paths.youtube_cookies.touch()
        self.fetch.side_effect = [[{"video_id": "example0002", "watch_date": "2026-07-02"},
                                   {"video_id": VIDEO, "watch_date": "2026-07-01"}], []]
        result = self.run_history()
        self.assertEqual((result["status"], result["processed"], result["last_video_id"]), ("complete", 2, VIDEO))
        self.assertEqual([c.kwargs["start"] for c in self.fetch.call_args_list], [1, 3])
        self.assertEqual(core.cookie_auth_statuses(self.db)["youtube"]["status"], "valid")
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.db.execute(
            "SELECT watch_progress_percent FROM history_events WHERE event_id='earlier'"
        ).fetchone()[0], 40)
        self.assertTrue(self.db.execute(
            "SELECT 1 FROM live_history_worker_log WHERE message LIKE '%40% retained%' AND video_id=?", (VIDEO,),
        ).fetchone())

    def test_recent_stops_after_matching_complete_days_even_in_a_full_batch(self) -> None:
        with self.db:
            self.db.execute("UPDATE history_events SET youtube_ordinal=2 WHERE event_id='earlier'")
            self.db.execute("""
                INSERT INTO history_events(event_id,video_id,watch_date,time_precision,source_type,youtube_ordinal)
                VALUES ('yesterday','example0002','2026-07-02','date_only','youtube',1)
            """)
        self.fetch.side_effect = [[{"video_id": "example0002", "watch_date": "2026-07-02"},
                                   {"video_id": VIDEO, "watch_date": "2026-07-01"},
                                   {"video_id": VIDEO, "watch_date": "2026-06-30"}]]
        run = self.run_history(mode="recent")
        self.assertEqual(run["status"], "complete")
        self.assertIn("2 matching complete days", run["message"])
        self.fetch.assert_called_once()
        self.assertEqual(self.pending(), 0)

    def test_recent_tail_and_empty_history_finish_cleanly(self) -> None:
        self.fetch.return_value = []
        run = self.run_history(mode="recent")
        self.assertEqual((run["status"], run["processed"]), ("complete", 0))
        self.assertEqual(self.pending(), 0)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM history_events WHERE event_id='earlier'").fetchone())

    def test_stop_before_or_between_pages_keeps_history_work(self) -> None:
        self.worker._stop.set()
        self.assertEqual(self.run_history("early")["status"], "stopped")
        self.fetch.assert_not_called()
        self.worker._stop.clear()

        def interrupt(*args, **kwargs):
            self.worker._stop.set()
            raise core.FeedStopped

        self.fetch.side_effect = interrupt
        self.assertEqual(self.run_history("page")["status"], "stopped")
        self.assertEqual(self.pending(), 1)

    def test_stop_at_batch_boundary_preserves_completed_batch_and_pending_job(self) -> None:
        for index, interrupted in enumerate((True, False)):
            def stop(_seconds):
                self.worker._stop.set()
                return interrupted

            self.worker._stop.clear()
            self.fetch.side_effect = [[{"video_id": "example0002", "watch_date": "2026-07-02"},
                                       {"video_id": VIDEO, "watch_date": "2026-07-01"}]]
            with patch.object(self.worker._stop, "wait", side_effect=stop):
                run = self.run_history(str(index))
            self.assertEqual((run["status"], run["processed"]), ("stopped", 2))
            self.assertIn("stopped: 2 fetched", run["message"])
            self.assertEqual(self.pending(), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM history_events WHERE video_id='example0002'").fetchone()[0], 1)

    def test_failure_diagnostics_and_rate_limit_retain_job(self) -> None:
        for name, failure, status in (
            ("rate_limit", QueueRateLimitStop("429"), "stopped"),
            ("timeout", TimeoutError("offline"), "error"),
            ("expired", core.YouTubeAuthenticationError("session expired", status="expired"), "error"),
            ("proxy", ProxyUnavailableError("unreachable"), "blocked"),
            ("proxy-again", ProxyUnavailableError("unreachable"), "blocked"),
        ):
            with self.subTest(name=name):
                self.fetch.side_effect = failure
                run = self.run_history(name)
                self.assertEqual(run["status"], status)
                self.assertEqual(self.pending(), 1)
        for name in ("expired", "timeout"):
            self.assertTrue(self.db.execute(
                "SELECT 1 FROM live_history_worker_log WHERE run_id=? AND level='debug'", (name,),
            ).fetchone())
        self.assertTrue(core.external_service_block(self.db, "proxy")["blocked"])

    def test_account_rate_limit_retains_the_job(self) -> None:
        self.paths.my_activity_cookies.touch()
        with self.db:
            core.enqueue_account_sync_task(self.db)
        job_id = core.worker_queue_rows(self.db)[0]["queue_id"]
        with patch.object(workers.account, "fetch_my_activity_pages", side_effect=QueueRateLimitStop("429")):
            result = workers.account.run_optional_account_sync(self.paths.database, self.config, "UTC", job_id)
        self.assertEqual(result, {"completed": False, "source_failed": True})
        self.assertEqual(core.worker_queue_rows(self.db)[0]["queue_id"], job_id)

    def test_unreadable_recovery_delay_uses_zero_without_losing_thumbnail_intent(self) -> None:
        options = workers.recovery.placeholder_recovery_options({"task_type": "thumbnail", "payload_json": '{"delay_seconds":"bad"}'})
        self.assertEqual(options["delay_seconds"], 0)
        self.assertTrue(options["no_api"])
