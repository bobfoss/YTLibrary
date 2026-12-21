"""Exercise the host worker lifecycle without a listener or network requests."""

from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from yt_library import core, plugins
from yt_library.config import load_config, save_config


class LocalTask(StatePlugin):
    worker_processes = [{"id": "check", "name": "Check", "service": "local"}]

    def __init__(self) -> None:
        self.run_worker = Mock(return_value={"processed": 1})

    def plan_worker(self, process, context, params):
        yield {"task_id": "item", "subject_id": "item", "title": "Pending", "payload": {"source": "test"}}


class PluginJobTests(unittest.TestCase):
    def setUp(self) -> None:
        path = create_library(Path(self.enterContext(tempfile.TemporaryDirectory())) / "amber")
        cfg = load_config(path)
        cfg.update(plugins={"example": True, "other": True})
        save_config(cfg)
        self.provider = LocalTask()
        self.provider.worker_processes = Mock(return_value=LocalTask.worker_processes)
        self.other = LocalTask()
        self.other.plugin_id, self.other.browser_page = "other", None
        self.service = OfflineService(path, entry_points=(entry(self.provider), entry(self.other)))
        self.addCleanup(self.service.shutdown)
        self.manager = self.service.plugin_manager
        self.conn = self.enterContext(closing(core.connect(self.service.database)))
        with self.conn:
            self.manager.enqueue_process(self.conn, "example", "check", {}, manual=True)
        self.row = dict(self.conn.execute("SELECT * FROM worker_queue").fetchone())
        self.worker = plugins.PluginTaskWorker()
        self.provider.worker_processes.reset_mock()

    def start(self) -> dict:
        return self.worker.start(self.service.database, self.manager, self.row)

    def finish(self, run_id: str) -> dict:
        self.worker._thread.join(5)
        self.assertFalse(self.worker.is_alive())
        self.assertFalse(self.worker.is_running())
        result = dict(self.conn.execute("SELECT * FROM plugin_worker_runs WHERE run_id=?", (run_id,)).fetchone())
        self.assertTrue(result["finished_at"])
        return result

    def test_second_launch_cannot_change_inflight_task_or_run_and_stop_allows_retry(self) -> None:
        entered, release = threading.Event(), threading.Event()

        def hold(process, task, runtime):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("fixture did not resume")
            raise RuntimeError("provider unwinding after cancellation")

        self.provider.run_worker.side_effect = hold
        first = self.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertTrue(self.worker.is_running())
            another = self.start()
            self.assertFalse(another["started"])
            self.assertEqual(another["run_id"], first["run_id"])
            self.assertEqual(self.provider.run_worker.call_count, 1)
            self.worker.stop()
            self.assertTrue(self.worker.is_alive())
            self.assertFalse(self.worker.is_running())
        finally:
            release.set()
            interrupted = self.finish(first["run_id"])
        self.assertEqual((interrupted["status"], interrupted["outcome"]), ("interrupted", "cancelled"))
        self.assertEqual(dict(self.conn.execute("SELECT * FROM worker_queue").fetchone()), self.row)
        self.provider.run_worker.side_effect = None
        retry = self.start()
        self.assertNotEqual(retry["run_id"], first["run_id"])
        result = self.finish(retry["run_id"])
        self.assertEqual((result["status"], result["processed"]), ("complete", 1))
        self.assertEqual(result["queue_id"], self.row["queue_id"])
        self.assertFalse(core.worker_queue_count(self.conn))

    def test_invalid_payload_with_legacy_subject_is_consumed_as_a_terminal_failure(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE worker_queue SET payload_json='bad', plugin_subject_id='', video_id=''")
        self.row = dict(self.conn.execute("SELECT * FROM worker_queue").fetchone())
        run = self.finish(self.start()["run_id"])
        self.provider.run_worker.assert_not_called()
        self.assertEqual((run["status"], run["outcome"], run["failed"]), ("error", "worker_error", 1))
        self.assertEqual(run["subject_id"], "item")
        self.assertIn("invalid JSON", run["message"])
        self.assertFalse(core.worker_queue_count(self.conn))
        event = self.conn.execute("SELECT level, message FROM plugin_worker_log WHERE run_id=?", (run["run_id"],)).fetchone()
        self.assertEqual(tuple(event), ("error", run["message"]))

    def test_missing_provider_or_process_never_calls_the_installed_provider(self) -> None:
        for provider, process, error in (
            ("absent", "check", RuntimeError), ("example", "missing", LookupError),
        ):
            with self.subTest(provider=provider, process=process):
                runtime = plugins.PluginWorkerRuntime(
                    self.service.database, run_id="inactive", queue_id=self.row["queue_id"],
                    plugin_id=provider, worker_id=process, subject_id="item", stop_event=threading.Event(),
                )
                with self.assertRaisesRegex(error, f"{provider}/{process}"):
                    self.manager.run_worker(provider, process, {}, runtime)
                self.assertFalse(runtime.stop_requested())
        self.provider.run_worker.assert_not_called()
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertFalse(self.conn.execute("SELECT COUNT(*) FROM plugin_worker_runs").fetchone()[0])

    def test_declaration_failure_preserves_jobs_and_does_not_block_other_providers(self) -> None:
        with self.conn:
            self.manager.enqueue_process(self.conn, "other", "check", {}, manual=True)
        self.provider.worker_processes.side_effect = OSError("cannot load settings")
        statuses = {record["id"]: record for record in self.manager.statuses()}
        self.assertEqual(statuses["example"]["state"], "error")
        self.assertEqual(statuses["other"]["state"], "ready")
        self.assertEqual(set(self.manager.process_definitions()), {("other", "check")})
        before = list(self.conn.execute("SELECT * FROM plugin_worker_log ORDER BY rowid"))
        result = self.start()
        self.assertFalse(result["started"])
        self.assertIn("cannot load settings", result["message"])
        with self.service.request("/api/admin/plugins/example/processes/check/enqueue", method="POST") as response:
            self.assertEqual(response.status, 400)
            self.assertIn(b"cannot load settings", response.read())
        self.assertEqual(core.worker_queue_count(self.conn), 2)
        self.assertEqual(list(self.conn.execute("SELECT * FROM plugin_worker_log ORDER BY rowid")), before)
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM plugin_worker_runs").fetchone()[0], 0)

        self.dispatch()
        self.other.run_worker.assert_called_once()
        self.provider.run_worker.assert_not_called()
        self.assertEqual(dict(self.conn.execute("SELECT * FROM worker_queue").fetchone()), self.row)
        self.provider.worker_processes.side_effect = None
        self.assertEqual(self.manager.statuses()[0]["state"], "ready")
        self.dispatch()
        self.provider.run_worker.assert_called_once()
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT plugin_id, status FROM plugin_worker_runs ORDER BY rowid"
        )], [("other", "complete"), ("example", "complete")])

    def dispatch(self) -> None:
        p = self.service.paths
        dispatcher = self.service.dispatcher
        dispatcher._plugin_manager = self.manager
        dispatcher._run(self.service.database, p.youtube_cookies, p.video_thumbnail_dir, "UTC",
                        p.archivarix_cookies, p.archivarix_thumbnail_dir, config=self.service.config)

    def test_selected_service_is_the_one_used_at_launch(self) -> None:
        self.provider.worker_processes.side_effect = lambda: (
            [dict(LocalTask.worker_processes[0], service="youtube")]
            if self.provider.worker_processes.call_count == 1 else []
        )
        self.dispatch()
        self.provider.run_worker.assert_called_once()
        self.assertEqual(self.provider.run_worker.call_args.args[-1]._service, "youtube")
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertNotIn(("example", "check"), self.manager.process_definitions())

    def test_direct_start_validates_once_before_creating_a_run(self) -> None:
        self.provider.worker_processes.return_value = []
        self.assertFalse(self.start()["started"])
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.provider.worker_processes.reset_mock()
        self.provider.worker_processes.side_effect = [LocalTask.worker_processes, AssertionError("second lookup")]
        self.assertEqual(self.finish(self.start()["run_id"])["status"], "complete")
        self.provider.worker_processes.assert_called_once()

    def test_provider_stop_defers_only_that_job_and_counts_only_terminal_work(self) -> None:
        with self.conn:
            self.manager.enqueue_process(self.conn, "other", "check", {}, manual=True)
        self.provider.run_worker.side_effect = [plugins.PluginWorkerStopped("temporary stop"), {"processed": 1}]
        self.dispatch()
        self.other.run_worker.assert_called_once()
        self.provider.run_worker.assert_called_once()
        self.assertEqual(self.service.dispatcher.stats(1)["completed_count"], 1)
        self.assertEqual(dict(self.conn.execute("SELECT * FROM worker_queue").fetchone()), self.row)
        first = self.conn.execute(
            "SELECT status, outcome FROM plugin_worker_runs WHERE plugin_id='example'"
        ).fetchone()
        self.assertEqual(tuple(first), ("interrupted", "cancelled"))
        self.dispatch()
        self.assertEqual(self.provider.run_worker.call_count, 2)
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT status FROM plugin_worker_runs WHERE plugin_id='example' ORDER BY rowid"
        )], ["interrupted", "complete"])

    def run_task(self, result=None, *, failure=None) -> dict:
        with self.conn:
            self.manager.enqueue_process(self.conn, "example", "check", {}, manual=True)
        self.row = dict(self.conn.execute("SELECT * FROM worker_queue").fetchone())
        self.provider.run_worker.return_value = result
        self.provider.run_worker.side_effect = failure
        return self.finish(self.start()["run_id"])

    def test_worker_result_defaults_and_terminal_error_contract(self) -> None:
        for result, expected in (
            (None, ("complete", "complete", 1, 0, 0, 0)),
            ({"outcome": " FOUND ", "processed": "bad", "found": "2", "failed": -3, "skipped": None},
             ("complete", "found", 1, 2, 0, 0)),
            ([], ("error", "worker_error", 1, 0, 1, 0)),
            ({"outcome": "invalid outcome"}, ("error", "worker_error", 1, 0, 1, 0)),
        ):
            with self.subTest(result=result):
                run = self.run_task(result)
                self.assertEqual(tuple(run[k] for k in (
                    "status", "outcome", "processed", "found", "failed", "skipped",
                )), expected)
                self.assertFalse(core.worker_queue_count(self.conn))

    def test_malformed_counts_outcomes_and_diagnostics_cannot_strand_running_jobs(self) -> None:
        for result in ({"processed": 2**63}, {"outcome": "a" * 81}):
            with self.subTest(result=result):
                run = self.run_task(result)
                self.assertEqual((run["status"], run["outcome"], run["failed"]), ("error", "worker_error", 1))
                self.assertFalse(core.worker_queue_count(self.conn))
        run = self.run_task({"processed": 2**63 - 1, "outcome": "a" * 80, "message": "ok\ud800"})
        self.assertEqual((run["status"], run["outcome"], run["processed"]), ("complete", "a" * 80, 2**63 - 1))
        self.assertIn("ok", run["message"])
        run = self.run_task(failure=ValueError("bad\ud800"))
        self.assertEqual(run["status"], "error")
        self.assertIn("bad", run["message"])
        self.assertFalse(core.worker_queue_count(self.conn))
        run = self.run_task(failure=plugins.PluginWorkerStopped("stopped\ud800"))
        self.assertEqual((run["status"], run["outcome"]), ("interrupted", "cancelled"))
        self.assertIn("stopped", run["message"])
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM plugin_worker_runs WHERE status='running' OR finished_at IS NULL"
        ).fetchone()[0], 0)

    def test_completion_and_consumption_are_visible_together(self) -> None:
        finish = plugins.WorkerRunRecorder.finish
        observations = []

        def observe(recorder, run_id, **changes):
            finish(recorder, run_id, **changes)
            with closing(core.connect(self.service.database)) as reader:
                observations.append(tuple(reader.execute(
                    """SELECT status, finished_at,
                              (SELECT COUNT(*) FROM worker_queue WHERE queue_id = r.queue_id),
                              (SELECT COUNT(*) FROM plugin_worker_log WHERE run_id = r.run_id)
                       FROM plugin_worker_runs r WHERE run_id=?""", (run_id,),
                ).fetchone()))

        with patch.object(plugins.WorkerRunRecorder, "finish", observe):
            for failure, expected in ((None, "complete"), (RuntimeError("provider failure"), "error")):
                run = self.run_task(failure=failure)
                self.assertEqual(run["status"], expected)
                self.assertFalse(core.worker_queue_count(self.conn))
                self.assertEqual(self.conn.execute(
                    "SELECT COUNT(*) FROM plugin_worker_log WHERE run_id=?", (run["run_id"],)
                ).fetchone()[0], int(failure is not None))
        self.assertEqual(observations, [("running", None, 1, 0)] * 2)

    def test_failed_terminal_write_rolls_back_consumption_event_and_error_log(self) -> None:
        self.provider.run_worker.side_effect = ValueError("provider failure")
        with self.conn:
            self.conn.execute("""
                CREATE TRIGGER reject_finish BEFORE UPDATE ON plugin_worker_runs
                WHEN NEW.status = 'error'
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
            """)
        cursor = core.worker_queue_event_cursor(self.conn)
        run = self.finish(self.start()["run_id"])
        self.assertEqual(dict(self.conn.execute("SELECT * FROM worker_queue").fetchone()), self.row)
        self.assertEqual(core.worker_queue_event_cursor(self.conn), cursor)
        self.assertIsNone(self.conn.execute(
            "SELECT * FROM plugin_worker_log WHERE run_id=?", (run["run_id"],)
        ).fetchone())
        self.assertEqual(run["status"], "interrupted")
        self.assertIn("synthetic write failure", run["message"])
        self.assertEqual(self.run_task()["status"], "complete")
        self.assertEqual(core.worker_queue_count(self.conn), 0)

    def test_history_lookup_rejects_malformed_worker_identity(self) -> None:
        context = plugins.PluginPlanningContext(self.conn, "example")
        with self.assertRaisesRegex(ValueError, "Invalid plugin worker ID"):
            context.latest_worker_outcomes("x" * 81)
        self.assertEqual(context.latest_worker_outcomes("x" * 80), {})

    def test_bad_stored_objects_do_not_reach_worker(self) -> None:
        for payload in ("[]", "false", "null", '{"x":NaN}', '{"x":1e999}', '{"v":"' + "x" * 65_536 + '"}'):
            with self.subTest(payload=payload[:25]):
                with self.conn:
                    self.manager.enqueue_process(self.conn, "example", "check", {}, manual=True)
                    self.conn.execute("UPDATE worker_queue SET payload_json=?", (payload,))
                self.row = dict(self.conn.execute("SELECT * FROM worker_queue").fetchone())
                run = self.finish(self.start()["run_id"])
                self.assertEqual((run["status"], run["outcome"]), ("error", "worker_error"))
                self.assertFalse(core.worker_queue_count(self.conn))
        self.provider.run_worker.assert_not_called()
