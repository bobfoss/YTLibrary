"""Admin queue actions use real isolated request handling and SQLite transactions."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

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

    def test_bad_numbers_are_rejected_before_planning_or_dispatch_even_when_work_is_pending(self) -> None:
        self.manual()
        before = self.rows()
        for path, name, values in (
            ("metadata/start?stale_days=", "stale_days", ("none", "900000", "9999999999")),
            ("feature-backfill/start?kind=video_visibility&limit=", "limit", ("no", str(2**63))),
            ("queue/remove?queue_id=", "queue_id", ("", "0", "bad", str(2**63), str(-2**63 - 1))),
        ):
            for value in values:
                with self.subTest(path=path, value=value):
                    self.assertIn(name, self.post(path + value, 400)["error"])
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM worker_queue_events").fetchone()[0], 1)
        self.start.assert_not_called()

    def test_blank_and_negative_staleness_retain_default_and_zero_day_meaning(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE videos SET fetched_at = ?, fetch_status = 'ok'", (core.utc_days_ago(1),))
        for value in ("", "30"):
            result = self.post("metadata/start?kind=video&stale_days=" + value)
            self.assertEqual(result["queue"], {"cleared": 0, "inserted": 0})
        self.assertEqual(self.post("metadata/start?kind=video&stale_days=-1")["queue"]["inserted"], 3)
        self.assertEqual(len(self.rows()), 3)

    def test_backfill_cap_and_repeat_stats_and_removing_one_job(self) -> None:
        path = "feature-backfill/start?kind=video_visibility&limit="
        first = self.post(path + "1")["queue"]
        self.assertEqual((first["selected"], first["inserted"], first["already_queued"]), (1, 1, 0))
        queue_id = self.rows()[0]["queue_id"]
        for value in ("", "-1", str(2**63 - 1)):
            stats = self.post(path + value)["queue"]
            self.assertEqual(stats["selected"], 3)
            self.assertEqual(stats["inserted"], 2 if value == "" else 0)
            self.assertEqual(stats["already_queued"], 3 - stats["inserted"])
        prior = self.rows()
        for key in (-1, 2**63 - 1):
            self.assertEqual(self.post(f"queue/remove?queue_id={key}"), {"ok": False, "removed": False})
        self.assertEqual(self.post(f"queue/remove?queue_id={queue_id}"), {"ok": True, "removed": True})
        self.assertEqual(self.post(f"queue/remove?queue_id={queue_id}"), {"ok": False, "removed": False})
        self.assertEqual(self.rows(), prior[1:])
        self.assertEqual(self.start.call_count, 4)

    def test_manual_recovery_retry_clears_only_its_hold_and_retains_jobs(self) -> None:
        self.manual()
        before = self.rows()
        with self.conn:
            for name in ("archivarix", "youtube"):
                core.set_external_service_block(self.conn, name, "hold", "wait")
        for cleared in (True, False):
            result = self.post("archivarix/retry")
            self.assertTrue(result["retried"])
            self.assertIs(result["cleared"], cleared)
            self.assertFalse(core.external_service_block(self.conn, "archivarix")["blocked"])
            self.assertTrue(core.external_service_block(self.conn, "youtube")["blocked"])
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.start.call_count, 2)

    def test_manual_playlists_verify_and_reconcile_use_distinct_plans(self) -> None:
        self.assertEqual(self.post("playlists/start")["queue"]["inserted"], 3)
        self.assertEqual(
            [(r["task_type"], r["playlist_id"]) for r in self.rows()],
            [("discover", ""), ("scan", "LL"), ("scan", "PLexample")],
        )
        self.assertTrue(json.loads(self.rows()[2]["payload_json"])["date_collection_manual"])
        self.assertEqual(self.post("playlists/start?metadata_only=yes")["queue"]["mode"], "metadata_only")
        self.assertTrue(json.loads(self.rows()[2]["payload_json"])["metadata_only"])
        self.post("live-history/verify")
        self.assertEqual([r["subject_key"] for r in self.rows()[-2:]], ["history:verify", "account:sync"])
        before = self.rows()
        for path in ("history/reconcile", "playlists/reconcile"):
            self.assertTrue(self.post(path)["ok"])
            self.assertEqual(self.rows(), before)
        self.assertEqual(self.start.call_count, 3)

    def test_invalid_target_and_unknown_action_do_not_dispatch(self) -> None:
        self.assertIn("error", self.post("queue/add-target?target=", 400))
        with self.service.request("/api/admin/unknown-action", method="POST") as response:
            self.assertEqual(response.status, 404)
        self.start.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_plugin_state_uses_package_coordinator_or_preserves_legacy_noop_and_missing(self) -> None:
        path = "plugins/example/enabled?enabled=1"
        self.service.installer = Mock()
        self.service.installer.maintenance.return_value = False
        self.assertIn("package management", self.post(path, 409)["error"])
        self.service.installer = None
        self.assertIn("not configured", self.post(path, 404)["error"])
        self.service.config["plugins"] = {"example": {"enabled": True, "name": "Remembered"}}
        result = self.post(path)
        self.assertTrue(result["enabled"])
        self.assertFalse(result["restartScheduled"])
        self.service.request_restart.assert_not_called()
        self.service.request_restart.side_effect = None
        self.service.request_restart.return_value = True
        result = self.post("plugins/example/enabled?enabled=0")
        self.assertTrue(result["restartScheduled"])
        self.service.request_restart.assert_called_once_with()
        config = json.loads(self.service.paths.config_file.read_text(encoding="utf-8"))
        self.assertEqual(config["plugins"]["example"], {"enabled": False, "name": "Remembered"})
        self.start.assert_not_called()

    def test_removed_plugin_cannot_be_recreated_by_a_stale_legacy_toggle(self) -> None:
        self.service.config["plugins"] = {"example": {"enabled": True}}

        def statuses():
            self.service.config_store.update(lambda config: config["plugins"].pop("example"))
            return [{"id": "example", "name": "Old name"}]

        with patch.object(self.service.plugins, "statuses", side_effect=statuses):
            result = self.post("plugins/example/enabled?enabled=0", 404)
        self.assertIn("not configured", result["error"])
        self.assertNotIn("example", self.service.config["plugins"])
        config = json.loads(self.service.paths.config_file.read_text(encoding="utf-8"))
        self.assertNotIn("example", config["plugins"])
        self.service.request_restart.assert_not_called()
        self.start.assert_not_called()
