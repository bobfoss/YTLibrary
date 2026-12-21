"""Offline supervisory transitions: no Windows services, real children, or external I/O."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from scripts import service_runtime as runtime
from scripts import windows_service_host as service


class RuntimeStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def command(self, *args) -> dict:
        out = StringIO()
        with (
            patch.object(sys, "path", list(sys.path)),
            patch.object(sys, "argv", ["helper", "--log-directory", str(self.root), *args]),
            redirect_stdout(out), self.assertRaises(SystemExit) as exit_code,
        ):
            runpy.run_path(runtime.__file__, run_name="__main__")
        self.assertEqual(exit_code.exception.code, 0)
        return json.loads(out.getvalue())

    def test_target_command_only_exposes_the_local_controller_contract(self) -> None:
        config = self.root / "yt_library.config.json"
        database = self.root / "α & beta" / "library #1.db"
        config.write_text(json.dumps({"database": str(database), "host": "[::]", "port": 19000,
                                     "youtube_cookies": "do-not-print"}), encoding="utf-8")
        self.assertEqual(self.command("target", "--config", str(config)), {
            "DatabasePath": str(database), "BaseUrl": "http://127.0.0.1:19000", "Port": 19000,
            "LibraryId": runtime.ServiceTarget.load(config).library_id,
            "LibraryHeader": "X-YT-Library-Id", "BoundQueueStart": "/api/admin/queue/start-bound",
        })
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_controller_commands_record_intent_separately_from_manifests(self) -> None:
        intent = self.command("queue-intent", "running", "--library-id", "amber", "--source", "controller")
        self.assertEqual(intent["libraryId"], "amber")
        self.assertIs(intent["queueShouldRun"], True)
        initial = self.command("prepare", "--mode", "direct")
        self.assertEqual(self.command("update"), initial)
        updated = self.command(
            "update", "--launcher-pid", "123", "--service-pid", "456", "--healthy",
            "--exit-code", "75", "--stopped", "--stop-reason", "application-restart",
        )
        self.assertEqual(updated["runId"], initial["runId"])
        self.assertEqual((updated["launcherPid"], updated["servicePid"]), (123, 456))
        self.assertTrue(updated["healthyAt"] and updated["stoppedAt"])
        self.assertEqual(updated["exitCode"], 75)
        self.assertEqual(updated["stopReason"], "application-restart")
        self.assertNotEqual(self.command("prepare")["runId"], updated["runId"])
        self.assertEqual(runtime.queue_intent(self.root), intent)
        self.assertFalse(self.command("queue-intent", "stopped", "--library-id", "amber")["queueShouldRun"])

    def test_count_never_creates_or_migrates_a_missing_queue(self) -> None:
        database = self.root / "queue #1.db"
        count = ("queue-count", "--database", str(database))
        self.assertEqual(self.command(*count), {"count": 0})
        self.assertFalse(database.exists())
        db = sqlite3.connect(database)
        try:
            self.assertEqual(self.command(*count), {"count": 0})
            db.execute("CREATE TABLE worker_queue(id INTEGER)")
            with db:
                db.execute("INSERT INTO worker_queue VALUES (10), (20)")
            self.assertEqual(self.command(*count), {"count": 2})
        finally:
            db.close()

    def test_archive_orphaned_streams_handles_corrupt_and_colliding_runs(self) -> None:
        log = self.root / "service.stdout.log"
        log.write_text("orphan", encoding="utf-8")
        manifest = self.root / "service-run.json"
        manifest.write_text("[1]", encoding="utf-8")
        archived = runtime.archive_current_run(self.root, reason="early-exit")
        self.assertEqual((archived / log.name).read_text(encoding="utf-8"), "orphan")
        record = json.loads((archived / manifest.name).read_text(encoding="utf-8"))
        self.assertTrue(record["runId"] and record["startedAt"])
        manifest.write_text(json.dumps(record), encoding="utf-8")
        second = runtime.archive_current_run(self.root, reason="again")
        self.assertNotEqual(archived, second)
        self.assertTrue(second.name.startswith(archived.name + "-"))
        self.assertIn("abc", runtime._archive_name({"startedAt": "bad", "runId": "abc"}))
        manifest.write_text("invalid", encoding="utf-8")
        self.assertEqual(runtime.update_manifest(self.root, servicePid=2)["mode"], "unknown")

    def test_ignores_disappearing_streams_and_refuses_out_of_root_pruning(self) -> None:
        old = self.root / "archive" / "2024a"
        old.mkdir(parents=True)
        (old / "sub").mkdir()
        stream = old / "stream"
        stream.write_bytes(b"fixture")
        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(Path, "stat", side_effect=FileNotFoundError("moved")),
            patch.object(Path, "rglob", return_value=[stream]),
        ):
            self.assertEqual(runtime._directory_size(old), 0)
        resolve = Path.resolve
        with patch.object(Path, "resolve", lambda path: self.root if path == old else resolve(path)):
            with self.assertRaisesRegex(RuntimeError, "outside archive"):
                runtime.prune_archives(self.root, keep_runs=0)
        self.assertEqual(stream.read_bytes(), b"fixture")


class SupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = service.HostConfiguration(self.root, "Fixture")
        self.logs = self.config.log_directory
        self.host = service.WindowsServiceHost(self.config)
        self.target = runtime.ServiceTarget.load(self.root / "yt_library.config.json")
        self.request = self.enterContext(patch.object(service, "_request_json"))
        self.launch = self.enterContext(patch.object(service.subprocess, "Popen"))
        self.finish = self.enterContext(patch.object(service.subprocess, "run"))
        self.exit = self.enterContext(patch.object(service.os, "_exit", side_effect=SystemExit))
        self.api = self.enterContext(patch.object(service.ctypes, "WinDLL", create=True)).return_value
        self.enterContext(patch.object(service.ctypes, "get_last_error", return_value=7, create=True))
        self.status = {"service": {"pid": 4321, "libraryId": self.target.library_id}, "workerQueueRunning": False}
        self.process = self.launch.return_value
        self.process.pid = 1234

    def test_startup_and_shutdown_control_uses_pending_checkpoints(self) -> None:
        self.api.RegisterServiceCtrlHandlerExW.return_value = 111
        states = []

        def report(handle, pointer):
            item = pointer._obj
            states.append((handle, item.dwCurrentState, item.dwCheckPoint, item.dwControlsAccepted))
            return True

        self.api.SetServiceStatus.side_effect = report
        with patch.object(self.host, "_run_supervisor") as run:
            self.host._service_main(0, None)
        run.assert_called_once_with()
        self.host._report_status(service.SERVICE_RUNNING)
        self.host._control_handler(999, 0, 0, 0)
        self.assertFalse(self.host.stop_event.is_set())
        for control, reason in ((service.SERVICE_CONTROL_STOP, "service-stop"),
                                (service.SERVICE_CONTROL_SHUTDOWN, "system-shutdown")):
            self.assertEqual(self.host._control_handler(control, 0, 0, 0), service.NO_ERROR)
            self.assertEqual(self.host.stop_reason, reason)
            self.assertTrue(self.host.stop_event.is_set())
        self.assertEqual(states, [
            (111, service.SERVICE_START_PENDING, 1, 0),
            (111, service.SERVICE_RUNNING, 0, service.SERVICE_ACCEPT_STOP | service.SERVICE_ACCEPT_SHUTDOWN),
            (111, service.SERVICE_STOP_PENDING, 1, 0),
            (111, service.SERVICE_STOP_PENDING, 2, 0),
        ])

    def test_startup_failures_are_logged_and_crash_is_reported_to_supervision(self) -> None:
        self.api.RegisterServiceCtrlHandlerExW.return_value = 0
        self.host._service_main(0, None)
        self.api.SetServiceStatus.assert_not_called()
        self.api.RegisterServiceCtrlHandlerExW.return_value = 7
        self.api.SetServiceStatus.return_value = False
        with patch.object(self.host, "_run_supervisor", side_effect=RuntimeError("fixture")), self.assertRaises(SystemExit):
            self.host._service_main(0, None)
        self.exit.assert_called_once_with(1)
        log = (self.logs / "service-host.log").read_text(encoding="utf-8")
        for text in ("RegisterServiceCtrlHandlerExW failed", "SetServiceStatus failed", "Service host failed"):
            self.assertIn(text, log)

    def test_host_log_rotates_at_limit(self) -> None:
        self.logs.mkdir(parents=True)
        (self.logs / "service-host.log").write_bytes(b"x" * (512 * 1024))
        self.host._host_log("INFO", "started")
        self.assertEqual((self.logs / "service-host.previous.log").stat().st_size, 512 * 1024)
        self.assertIn("started", (self.logs / "service-host.log").read_text(encoding="utf-8"))

    def test_health_skips_a_running_queue_and_handles_blocked_resume(self) -> None:
        self.process.poll.return_value = None
        self.request.side_effect = [None, dict(self.status, workerQueueRunning=True)]
        with patch.object(self.host.stop_event, "wait") as wait:
            self.assertTrue(self.host._wait_for_health(self.process, target=self.target, desired_queue_running=True))
        wait.assert_called_once_with(0.5)
        self.assertTrue(all(c.args[0].endswith("/status") for c in self.request.call_args_list))
        self.assertEqual(runtime.update_manifest(self.logs)["servicePid"], 4321)
        self.request.side_effect = [self.status, dict(self.status, dispatcher={"blocked": True, "message": "fixture hold"})]
        self.assertTrue(self.host._wait_for_health(self.process, target=self.target, desired_queue_running=True))
        self.assertEqual(self.request.call_args.kwargs["method"], "POST")
        self.assertIn("fixture hold", (self.logs / "service-host.log").read_text(encoding="utf-8"))
        self.request.side_effect = [self.status, None]
        self.assertTrue(self.host._wait_for_health(self.process, target=self.target, desired_queue_running=True))

    def test_health_wait_stops_on_child_exit_or_shutdown(self) -> None:
        self.process.poll.return_value = 3
        self.assertFalse(self.host._wait_for_health(self.process, target=self.target, desired_queue_running=False))
        self.host.stop_event.set()
        self.assertFalse(self.host._wait_for_health(self.process, target=self.target, desired_queue_running=False))
        self.request.assert_not_called()

    def test_other_listener_cannot_claim_a_child_or_supply_queue_state(self) -> None:
        self.process.poll.side_effect = [None, 2, 2]
        self.request.return_value = dict(self.status, service={"libraryId": "other"}, workerQueueRunning=True)
        with patch.object(self.host.stop_event, "wait"):
            self.assertFalse(self.host._wait_for_health(self.process, target=self.target, desired_queue_running=True))
        self.host._remember_runtime_state(self.target)
        self.assertFalse(runtime.queue_intent(self.logs))
        self.host._stop_child(self.process, target=self.target, preserve_queue_intent=True)
        self.assertFalse(runtime.queue_intent(self.logs)["queueShouldRun"])
        self.assertTrue(all(c.args[0].endswith("/status") for c in self.request.call_args_list))

    def test_only_matching_positive_intent_restarts_the_queue(self) -> None:
        self.install_fixture()
        self.logs.mkdir(parents=True)
        path = self.logs / "service-queue-intent.json"
        for identity, value, expected in (
            (None, True, False), ("another", True, False), (self.target.library_id, "false", False),
            (self.target.library_id, False, False), (self.target.library_id, True, True),
        ):
            with self.subTest(identity=identity, value=value):
                path.write_text(json.dumps({"libraryId": identity, "queueShouldRun": value}), encoding="utf-8")
                self.process.poll.side_effect = [None, 75, 75]
                self.request.reset_mock()
                self.request.side_effect = [self.status, dict(self.status, dispatcher={"blocked": False})]
                self.host._run_child_once()
                self.assertEqual(self.request.call_count, 2 if expected else 1)
                if expected:
                    self.assertTrue(self.request.call_args.args[0].endswith("/queue/start-bound"))
                    self.assertEqual(self.request.call_args.kwargs["library_id"], self.target.library_id)

    def test_monitor_records_changes_not_polling_or_queue_drain(self) -> None:
        self.request.side_effect = [
            None, dict(self.status, workerQueueStopping=True), dict(self.status, workerQueueRunning=True),
            dict(self.status, workerQueueRunning=True), dict(self.status, proxyBlock={"blocked": True}), self.status,
        ]
        for _ in range(2):
            self.host._remember_runtime_state(self.target)
        self.assertFalse(runtime.queue_intent(self.logs))
        self.host._remember_runtime_state(self.target)
        saved = runtime.queue_intent(self.logs)
        self.assertTrue(saved["queueShouldRun"])
        for _ in range(2):
            self.host._remember_runtime_state(self.target)
            self.assertEqual(runtime.queue_intent(self.logs), saved)
        self.host._remember_runtime_state(self.target)
        self.assertFalse(runtime.queue_intent(self.logs)["queueShouldRun"])

    def test_shutdown_retains_queue_intent_but_explicit_stop_clears_it(self) -> None:
        self.process.poll.return_value = 0
        self.request.side_effect = [dict(self.status, workerQueueRunning=True), {}, self.status]
        self.host._stop_child(self.process, target=self.target, preserve_queue_intent=True)
        self.assertTrue(runtime.queue_intent(self.logs)["queueShouldRun"])
        self.assertTrue(self.request.call_args.args[0].endswith("/queue/stop"))
        self.assertEqual(self.request.call_args.kwargs["library_id"], self.target.library_id)
        self.host._stop_child(self.process, target=self.target, preserve_queue_intent=False)
        self.assertFalse(runtime.queue_intent(self.logs)["queueShouldRun"])
        self.finish.assert_not_called()

    def test_shutdown_checks_for_a_pause_since_the_last_monitor_poll(self) -> None:
        self.process.poll.return_value = 0
        for status, expected in (
            (self.status, False), (dict(self.status, workerQueueStopping=True), False),
            (dict(self.status, proxyBlock={"blocked": True}), True), (None, True),
            (dict(self.status, workerQueueRunning="false"), True),
        ):
            with self.subTest(status=status):
                runtime.write_queue_intent(self.logs, True, library_id=self.target.library_id, source="earlier")
                self.request.return_value = status
                self.host._stop_child(self.process, target=self.target, preserve_queue_intent=True)
                self.assertIs(runtime.queue_requested(self.logs, self.target.library_id), expected)

    def test_unhealthy_stop_uses_only_its_own_child_and_records_timeout(self) -> None:
        self.request.return_value = None
        self.process.poll.return_value = None
        self.process.wait.side_effect = subprocess.TimeoutExpired("fixture", 10)
        self.host._stop_child(self.process, target=self.target, preserve_queue_intent=True)
        self.assertIn(str(self.process.pid), self.finish.call_args.args[0])
        self.assertIn("did not exit", (self.logs / "service-host.log").read_text(encoding="utf-8"))

    def install_fixture(self) -> None:
        self.config.venv_python.parent.mkdir(parents=True, exist_ok=True)
        self.config.venv_python.touch()
        self.config.manager_script.touch()

    def test_launch_refuses_missing_runtime_and_manager(self) -> None:
        with self.assertRaisesRegex(FileNotFoundError, "venv Python"):
            self.host._run_child_once()
        self.config.venv_python.parent.mkdir(parents=True)
        self.config.venv_python.touch()
        with self.assertRaisesRegex(FileNotFoundError, "manager"):
            self.host._run_child_once()
        self.launch.assert_not_called()

    def test_child_restart_records_the_right_launcher_and_exit_reason(self) -> None:
        self.install_fixture()
        self.request.return_value = self.status
        self.process.poll.side_effect = [None, None, 75, 75]
        with patch.object(self.host.stop_event, "wait", return_value=False):
            code, _ = self.host._run_child_once()
        self.assertEqual(code, 75)
        self.assertEqual(self.launch.call_args.args[0], self.config.child_command)
        self.assertEqual(self.launch.call_args.kwargs["cwd"], str(self.root))
        self.assertEqual(self.launch.call_args.kwargs["env"][service.SERVICE_ENVIRONMENT_KEY], "1")
        self.assertEqual(self.request.call_count, 2)
        manifest = runtime.update_manifest(self.logs)
        self.assertEqual(manifest["stopReason"], "application-restart")
        self.assertEqual((manifest["launcherPid"], manifest["servicePid"]), (1234, 4321))
        self.finish.assert_not_called()

    def test_child_keeps_its_listener_until_replaced(self) -> None:
        self.install_fixture()
        config = self.root / "yt_library.config.json"
        config.write_text('{"port":18765}', encoding="utf-8")

        def respond(url, **_options):
            config.write_text('{"port":18766,"database":"replacement.db"}', encoding="utf-8")
            return self.status

        self.request.side_effect = respond
        with patch.object(self.host.stop_event, "wait", return_value=False):
            for port in (18765, 18766):
                self.status["service"]["libraryId"] = runtime.ServiceTarget.load(config).library_id
                self.process.poll.side_effect = [None, None, 75, 75]
                self.request.reset_mock()
                self.host._run_child_once()
                self.assertEqual([c.args[0] for c in self.request.call_args_list],
                                 [f"http://127.0.0.1:{port}/api/admin/runtime/status"] * 2)

    def test_unhealthy_child_is_replaced_and_early_stop_preserves_shutdown_intent(self) -> None:
        self.install_fixture()
        self.process.poll.side_effect = [None, 3, 3]
        with (
            patch.object(self.host, "_wait_for_health", return_value=False),
            patch.object(self.host, "_stop_child") as stop,
        ):
            self.assertEqual(self.host._run_child_once()[0], 3)
            stop.assert_called_once_with(self.process, target=self.target, preserve_queue_intent=True)
            self.assertEqual(runtime.update_manifest(self.logs)["stopReason"], "unexpected-child-exit")
            self.host.stop_reason = "service-stop"
            self.host.stop_event.set()
            self.process.poll.side_effect = None
            self.process.poll.return_value = None
            self.process.wait.return_value = 0
            self.assertEqual(self.host._run_child_once()[0], 0)
            stop.assert_called_with(self.process, target=self.target, preserve_queue_intent=False)
            self.process.wait.assert_called_once_with(timeout=5)

    def test_supervisor_backoff_resets_on_request_and_stable_runs(self) -> None:
        with (
            patch.object(self.host, "_run_child_once", side_effect=[
                (1, 1), (1, 1), (75, 1), (1, 1), (1, 400),
            ]),
            patch.object(self.host.stop_event, "wait", side_effect=[False, False, False, True]) as wait,
        ):
            self.host._run_supervisor()
        self.assertEqual(wait.call_args_list, [call(5), call(10), call(5), call(5)])

        def shutdown():
            self.host.stop_event.set()
            return 0, 30

        with patch.object(self.host, "_run_child_once", side_effect=shutdown), patch.object(self.host.stop_event, "wait") as wait:
            self.host._run_supervisor()
            self.host._run_supervisor()  # A stop was already requested before entry.
        wait.assert_not_called()

    def test_dispatcher_requires_windows_and_service_control_manager(self) -> None:
        with patch.object(service.os, "name", "posix"), self.assertRaisesRegex(RuntimeError, "Windows"):
            self.host.run_dispatcher()
        with patch.object(service.os, "name", "nt"):
            self.api.StartServiceCtrlDispatcherW.return_value = False
            with (
                patch.object(service.ctypes, "get_last_error", return_value=1063),
                self.assertRaisesRegex(RuntimeError, "Service Control Manager"),
            ):
                self.host.run_dispatcher()
            with (
                patch.object(service.ctypes, "WinError", return_value=OSError("fixture"), create=True),
                self.assertRaisesRegex(OSError, "fixture"),
            ):
                self.host.run_dispatcher()
            self.api.StartServiceCtrlDispatcherW.return_value = True
            self.host.run_dispatcher()

    def test_cli_uses_selected_checkout_without_starting_a_real_service(self) -> None:
        with patch.object(service.WindowsServiceHost, "run_dispatcher", autospec=True) as run:
            self.assertEqual(service.main(["--repo-root", str(self.root), "--service-name", "Fixture"]), 0)
        self.assertEqual(run.call_args.args[0].config, self.config)

    def test_direct_script_import_path_and_entry_point(self) -> None:
        with (
            patch.object(sys, "argv", ["host", "--repo-root", str(self.root)]),
            patch.dict(sys.modules, {"service_runtime": runtime}),
        ):
            if sys.platform == "win32":
                with self.assertRaises(SystemExit) as exit_code:
                    runpy.run_path(service.__file__, run_name="__main__")
                self.assertEqual(exit_code.exception.code, 0)
                self.api.StartServiceCtrlDispatcherW.assert_called_once()
            else:
                with self.assertRaisesRegex(RuntimeError, "Windows"):
                    runpy.run_path(service.__file__, run_name="__main__")


class HostTransportTests(unittest.TestCase):
    def test_status_transport_handles_empty_invalid_and_valid_responses(self) -> None:
        with patch.object(service.urllib.request, "urlopen", side_effect=[
            TimeoutError("timeout"), BytesIO(b"[]"), BytesIO(b"invalid"), BytesIO(b'{"ok":true}'),
        ]) as send:
            url = "http://127.0.0.1:18766/api/admin/runtime/status"
            for _ in range(3):
                self.assertIsNone(service._request_json(url, library_id="amber"))
            self.assertEqual(service._request_json(url, method="POST", timeout=1, library_id="amber"), {"ok": True})
        self.assertEqual(send.call_args.args[0].get_header("X-yt-library-id"), "amber")
        self.assertEqual(send.call_args.args[0].method, "POST")
        self.assertEqual(send.call_args.kwargs["timeout"], 1)

    def test_bad_config_cannot_redirect_a_supervisor_to_an_unrelated_default_listener(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "yt_library.config.json"
            for text in ("not json", "[]", '{"port":"wrong"}'):
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    runtime.ServiceTarget.load(path)
            path.write_text('{"host":null,"port":""}', encoding="utf-8")
            self.assertEqual(runtime.ServiceTarget.load(path).base_url, "http://127.0.0.1:8765")
