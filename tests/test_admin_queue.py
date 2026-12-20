"""Admin queue actions use real isolated request handling and SQLite transactions."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from yt_library import core
from yt_library.database import connect


class AdminQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = OfflineService(create_library(self.root / "amber"))
        self.addCleanup(self.service.shutdown)
        self.database = self.service.database
        self.conn = self.enterContext(closing(connect(self.database)))
        self.start = self.enterContext(patch.object(self.service.dispatcher, "start", return_value={"started": True}))

    def post(self, path: str, status: int = 200, **headers) -> dict:
        with self.service.request("/api/admin/" + path, method="POST", **headers) as response:
            payload = json.load(response)
            self.assertEqual(response.status, status, (path, payload))
            return payload

    def rows(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute("SELECT * FROM worker_queue ORDER BY queue_id")]

    def manual(self) -> None:
        with self.conn:
            core.enqueue_metadata_item(self.conn, video_id="manual00001", metadata_source="provided",
                                       current_title="Manual", priority=0, manual=True)

    def test_metadata_start_reserves_empty_decision_until_queue_and_events_commit(self) -> None:
        self.conn.execute("PRAGMA busy_timeout=0")
        observations = []
        count = core.metadata_queue_count

        def competing_insert(conn, metadata_kind="all"):
            current = count(conn, metadata_kind)
            if not observations:
                try:
                    self.manual()
                except sqlite3.OperationalError as exc:
                    self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    observations.append("waiting")
                else:
                    observations.append("committed")
            return current

        self.start.side_effect = lambda *_: {"started": True, "observed": len(self.rows())}
        with patch.object(core, "metadata_queue_count", side_effect=competing_insert):
            result = self.post("metadata/start?kind=video")
        self.assertEqual(observations, ["waiting"])
        self.assertEqual(result["queue"], {"cleared": 0, "inserted": 3})
        self.assertEqual(result["dispatcher"]["observed"], 3)
        self.manual()
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(self.rows()[-1]["manual"], 1)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT operation FROM worker_queue_events")], ["upsert"] * 4)

    def test_metadata_scope_preserves_manual_tasks_and_reuses_pending_work_even_with_force(self) -> None:
        self.manual()
        original = self.rows()
        for kind in ("all", "VIDEO"):
            result = self.post(f"metadata/start?kind={kind}&force=1")
            self.assertEqual(result["queue"], {"queued": 1, "cleared": 0, "inserted": 0})
            self.assertEqual(self.rows(), original)
        channels = self.post("metadata/start?kind=channel&force=true")
        self.assertEqual(channels["queue"], {"cleared": 0, "inserted": 1})
        self.assertEqual(self.rows()[:1], original)
        self.assertEqual(self.rows()[1]["task_type"], "channel")
        self.assertEqual(self.post("metadata/start")["queue"]["queued"], 2)
        self.assertEqual(self.start.call_count, 4)

    def test_invalid_metadata_and_backfill_kinds_do_not_enqueue_or_start(self) -> None:
        for path in ("metadata/start?kind=other", "feature-backfill/start?kind=invalid"):
            with self.subTest(path=path):
                self.assertIn("kind", self.post(path, 400)["error"])
        self.start.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_batch_plans_keep_candidate_reads_and_queue_counts_in_one_transaction(self) -> None:
        plans = (
            core.enqueue_initialization_tasks,
            core.enqueue_update_tasks,
            core.rebuild_library_queue,
            core.enqueue_all_playlist_scan_items,
            core.enqueue_all_playlist_metadata_scan_items,
            lambda conn: core.enqueue_playlist_metadata_targets(conn, "PLexample"),
            lambda conn: core.enqueue_feature_backfill(conn, "video_visibility"),
            core.enqueue_metadata_if_empty,
        )
        with closing(connect(self.database)) as planner:
            self.conn.execute("PRAGMA busy_timeout=0")
            for plan in plans:
                with self.subTest(plan=plan):
                    writes = []

                    def competing_write(statement):
                        if not writes and statement.lstrip().upper().startswith(("SELECT", "WITH")):
                            try:
                                self.manual()
                            except sqlite3.OperationalError as exc:
                                writes.append(exc.sqlite_errorcode)
                            else:
                                writes.append("committed")

                    planner.set_trace_callback(competing_write)
                    try:
                        plan(planner)
                        self.assertGreater(core.worker_queue_count(planner), 0)
                        self.assertEqual(writes, [sqlite3.SQLITE_BUSY])
                    finally:
                        planner.set_trace_callback(None)
                        planner.rollback()
                    self.assertEqual(self.rows(), [])
                    self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM worker_queue_events").fetchone()[0], 0)

    def test_late_metadata_failure_rolls_back_work_and_does_not_dispatch(self) -> None:
        with self.conn:
            self.conn.execute("""
                CREATE TRIGGER fail_queue BEFORE INSERT ON worker_queue
                WHEN (SELECT COUNT(*) FROM worker_queue) > 0
                BEGIN SELECT RAISE(ABORT, 'second insert failed'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second insert"):
            self.post("metadata/start")
        self.start.assert_not_called()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM worker_queue_events").fetchone()[0], 0)
        with self.conn:
            self.conn.execute("DROP TRIGGER fail_queue")
        self.assertEqual(self.post("metadata/start")["queue"]["inserted"], 4)

    def test_batch_inside_existing_transaction_preserves_callers_rollback(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.conn:
                self.conn.execute("INSERT INTO playlists(playlist_id, title) VALUES ('LL', 'Stale title')")
                result = core.enqueue_all_playlist_scan_items(self.conn, force=True)
                self.assertEqual(result, {"cleared": 0, "inserted": 2, "queued": 2})
                self.assertEqual(self.rows()[0]["current_title"], "Liked videos")
                self.assertEqual(core.enqueue_metadata_if_empty(self.conn)["inserted"], 4)
                raise RuntimeError("rollback")
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.conn.execute("SELECT 1 FROM playlists WHERE playlist_id='LL'").fetchone())

    def test_invalid_direct_plans_and_missing_identity_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Metadata kind"):
            core.metadata_queue_count(self.conn, "other")
        with self.assertRaisesRegex(ValueError, "video ID or channel ID"):
            core.enqueue_metadata_item(self.conn, video_id=" ")
        with self.assertRaisesRegex(ValueError, "feature backfill kind"):
            core.feature_backfill_candidate_rows(self.conn, "other")
        self.assertEqual(self.rows(), [])

    def test_queue_clear_counts_only_direct_deletions_including_when_already_empty(self) -> None:
        self.manual()
        with self.conn:
            core.enqueue_metadata_item(self.conn, video_id="automatic01")
            core.enqueue_account_sync_task(self.conn)
            self.assertEqual(core.clear_automatic_worker_queue_type(self.conn, " metadata "), 1)
            self.assertEqual(core.clear_automatic_worker_queue_type(self.conn, "metadata"), 0)
            self.assertEqual([r["worker_type"] for r in self.rows()], ["metadata", "account"])
        self.assertEqual(self.post("queue/clear"), {"ok": True, "cleared": 2})
        self.assertEqual(self.post("queue/clear"), {"ok": True, "cleared": 0})
        self.assertEqual(self.rows(), [])
        self.start.assert_not_called()
