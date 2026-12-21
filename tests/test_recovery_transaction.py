"""The recovery worker owns the complete database write, including queue consumption."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import VIDEO, create_library
from yt_library import core, workers
from yt_library.network import ProxyUnavailableError
from yt_library.request_pacing import QueueRateLimitStop
from yt_library.config import config_path, load_config


class RecoveryTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = config_path(load_config(create_library(self.root / "library")), "database")
        self.conn = self.enterContext(closing(core.connect(self.database)))
        self.enterContext(patch.object(workers.recovery, "archivarix_session_status", return_value=core.SessionCheck("valid")))
        self.opener = self.enterContext(patch.object(workers.recovery, "load_cookie_opener", return_value=object()))
        self.recover = self.enterContext(patch.object(workers.recovery, "recover_archivarix_video"))

    def run_worker(self, run_id: str, worker: workers.PlaceholderRecoveryWorker | None = None) -> sqlite3.Row:
        (worker or workers.PlaceholderRecoveryWorker())._run(
            run_id, self.database, self.root / "cookies", self.root / "thumbs", retry_backoff_seconds=0,
        )
        return self.conn.execute(
            "SELECT * FROM placeholder_recovery_worker_runs WHERE run_id=?", (run_id,),
        ).fetchone()

    def queue(self, task_type: str = "recover") -> None:
        with self.conn:
            self.assertTrue(core.enqueue_placeholder_recovery_item(
                self.conn, video_id=VIDEO, manual=True, task_type=task_type,
            ))

    def test_empty_and_interrupted_attempts_never_publish_a_result(self) -> None:
        self.assertEqual(self.run_worker("empty")["total"], 0)
        self.queue()
        stopped = workers.PlaceholderRecoveryWorker()
        stopped._stop.set()
        self.assertEqual(self.run_worker("stopped", stopped)["status"], "stopped")
        self.recover.assert_not_called()
        retry = workers.PlaceholderRecoveryWorker()
        self.recover.side_effect = TimeoutError("timed out")
        with patch.object(retry._stop, "wait", return_value=True):
            self.assertEqual(self.run_worker("timeout", retry)["status"], "stopped")
        self.recover.side_effect = QueueRateLimitStop("HTTP 429")
        self.assertEqual(self.run_worker("rate")["status"], "stopped")
        self.recover.side_effect = RuntimeError("malformed provider response")
        self.assertEqual(self.run_worker("failure")["status"], "error")
        self.opener.side_effect = ProxyUnavailableError("offline")
        self.assertEqual(self.run_worker("proxy")["status"], "blocked")
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertIsNone(self.conn.execute("SELECT searched_at FROM video_recovery").fetchone()[0])

    def test_manual_thumbnail_and_not_found_outcomes_keep_prior_media_evidence(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE video_recovery SET media_available=1")
        for outcome in ("thumbnail_only", "thumbnail_missing", "not_found"):
            self.queue("recover" if outcome == "not_found" else "thumbnail")
            self.recover.return_value = (None, "", "", outcome, "")
            row = self.run_worker(outcome)
            self.assertEqual((row["status"], row["recovery_status"]), ("complete", outcome))
            self.assertEqual(self.recover.call_args.kwargs["no_api"], outcome != "not_found")
            self.assertEqual(core.worker_queue_count(self.conn), 0)
            self.assertEqual(self.conn.execute("SELECT media_available FROM video_recovery").fetchone()[0], 1)

    def test_unrecognized_lookup_result_is_not_committed_or_acknowledged(self) -> None:
        self.queue()
        self.recover.return_value = (None, "", "", "unexpected", "")
        self.assertEqual(self.run_worker("unknown")["status"], "error")
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertIsNone(self.conn.execute("SELECT searched_at FROM video_recovery").fetchone()[0])

    def test_unaddressed_result_cannot_acknowledge_unrelated_work(self) -> None:
        self.queue()
        # Zero is the worker's no-specific-job sentinel. Exercise its acknowledgement
        # guard with a detached result, without manufacturing an invalid persisted ID.
        detached = dict(core.placeholder_worker_queue_rows(self.conn)[0], queue_id=0)
        for task, result in (("thumbnail", "error"), ("recover", "not_found")):
            self.recover.return_value = (None, "", "", result, "")
            with patch.object(workers.recovery, "placeholder_worker_queue_rows", return_value=[dict(detached, task_type=task)]):
                self.assertEqual(self.run_worker(task)["status"], "complete")
            self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_failed_archive_write_rolls_back_identity_and_preserves_job_for_retry(self) -> None:
        self.queue()
        with self.conn:
            self.conn.execute("""CREATE TRIGGER reject_recovery BEFORE UPDATE ON video_recovery
                                 BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        old = self.conn.execute("SELECT * FROM videos WHERE video_id=?", (VIDEO,)).fetchone()
        payload = {"status": "DELETED_FULL_META", "channelExternalId": "UCnew",
                   "description": "Complete", "videoFileUrl": "media"}
        self.recover.return_value = (payload, "", "", "found", "")
        failure = self.run_worker("failed")
        self.assertEqual(failure["status"], "error")
        self.assertIn("injected failure", failure["message"])
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertEqual(self.conn.execute("SELECT media_available FROM video_recovery").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT * FROM videos WHERE video_id=?", (VIDEO,)).fetchone(), old)
        self.assertFalse(self.conn.execute("SELECT 1 FROM channels WHERE channel_id='UCnew'").fetchone())
        with self.conn:
            self.conn.execute("DROP TRIGGER reject_recovery")
        self.assertEqual(self.run_worker("retry")["status"], "complete")
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertEqual(self.conn.execute("SELECT media_available FROM video_recovery").fetchone()[0], 1)
        row = self.conn.execute("SELECT * FROM videos WHERE video_id=?", (VIDEO,)).fetchone()
        self.assertEqual((row["description"], row["note"]), ("Complete", old["note"]))
