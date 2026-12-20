"""Exercise the host worker lifecycle without a listener or network requests."""

from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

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
