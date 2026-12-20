"""Bounded scheduler cycles: no threads, sockets, wall-clock sleeps or provider lookups."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import create_library
from yt_library import plugin_installation, server
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config


class SchedulerTests(unittest.TestCase):
    def test_retry_requires_a_known_limit_from_an_earlier_utc_day(self) -> None:
        now = datetime(2026, 7, 10, 0, 1, tzinfo=timezone.utc)
        block = {"blocked": True, "reason_code": "rate_limited"}
        for timestamp, due in (("invalid", False), ("2026-07-09T23:59:00", True),
                               ("2026-07-09T18:00:00-07:00", False)):
            with self.subTest(timestamp=timestamp), patch.object(server, "datetime", datetime):
                self.assertEqual(server.archivarix_auto_retry_due({**block, "blocked_at": timestamp}, now), due)

    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = load_config(create_library(root / "scheduler"))
        self.config.update(update_frequency="hourly", archivarix_auto_retry=True)
        self.scheduler = server.UpdateScheduler(server.WorkerQueueDispatcher())
        self.args = (LibraryPaths.from_config(self.config), self.config)
        self.thread = self.enterContext(patch.object(server.threading, "Thread"))
        self.scheduler.start(*self.args)
        self.addCleanup(self.scheduler.stop)
        self.broadcast = self.enterContext(patch.object(server, "enqueue_recent_broadcast_retries"))
        self.retry = self.enterContext(patch.object(server, "retry_archivarix_queue"))
        self.plan = self.enterContext(patch.object(server, "enqueue_library_update"))
        self.plan.return_value = {"queue": {"inserted": 3}, "dispatcher": {"started": True}}
        self.clock = self.enterContext(patch.object(server, "datetime", wraps=datetime))
        self.clock.now.return_value = datetime(2026, 7, 10, 12, tzinfo=timezone.utc)

    def tick(self, *, due: bool = True) -> Mock:
        self.scheduler._next_run_at = datetime(2026, 7, 10, 11 if due else 13, tzinfo=timezone.utc)
        with (
            patch.object(self.scheduler._stop, "is_set", side_effect=[False, True]),
            patch.object(self.scheduler._stop, "wait", side_effect=AssertionError("unexpected pause")),
            patch.object(self.scheduler._wake, "wait") as wait,
        ):
            self.scheduler._run()
        return wait

    def test_rescheduling_does_not_launch_a_second_thread(self) -> None:
        self.thread.return_value.is_alive.return_value = True
        self.scheduler.start(*self.args)
        self.thread.assert_called_once()
        self.assertTrue(self.scheduler._wake.is_set())
        self.scheduler.schedule_changed({**self.config, "update_frequency": "off"})
        self.assertIsNone(self.scheduler._next_run_at)
        self.assertEqual(self.scheduler.status({})["nextRunAt"], "")
        self.assertTrue(self.scheduler.status(self.config)["nextRunAt"])

    def test_stop_is_idempotent_before_first_start(self) -> None:
        idle = server.UpdateScheduler(server.WorkerQueueDispatcher())
        idle.stop()
        idle.stop()
        self.assertTrue(idle._stop.is_set())
        self.assertTrue(idle._wake.is_set())

    def test_maintenance_pauses_all_planning_and_retries(self) -> None:
        checkout = self.args[0].config_file.parent.parent
        installer = plugin_installation.Installer(checkout)
        operation = {"id": "a" * 32}
        installer.transition(operation, "prepared", "paused")
        with (
            patch.object(plugin_installation, "ROOT", checkout),
            patch.object(self.scheduler._stop, "is_set", side_effect=[False, True]),
            patch.object(self.scheduler._stop, "wait") as wait,
        ):
            self.scheduler._run()
        wait.assert_called_once_with(1)
        self.plan.assert_not_called()
        self.retry.assert_not_called()
        self.broadcast.assert_not_called()
        installer.transition(operation, "verifying", "ready")
        plugin_installation.Installer(self.args[0].config_file.parent).transition(operation, "armed", "unrelated")
        with patch.object(plugin_installation, "ROOT", checkout):
            self.tick()
        self.plan.assert_called_once()

    def test_retry_once_per_utc_date_even_if_update_is_not_due(self) -> None:
        for _ in range(2):
            self.tick(due=False).assert_called_once_with(60)
        self.retry.assert_called_once_with(*self.args, queue_dispatcher=self.scheduler.dispatcher, plugin_manager=None, automatic=True)
        self.clock.now.return_value = datetime(2026, 7, 11, tzinfo=timezone.utc)
        self.config["update_frequency"] = "off"
        self.tick().assert_called_once_with(60)
        self.assertEqual(self.retry.call_count, 2)
        self.plan.assert_not_called()

    def test_failed_retry_can_run_again_and_records_proxy_cause(self) -> None:
        self.retry.side_effect = [server.ProxyUnavailableError("offline"), None]
        self.tick(due=False)
        self.assertEqual(self.scheduler.status(self.config)["lastError"], "offline")
        self.assertEqual(self.scheduler.status(self.config)["lastErrorKind"], "proxy")
        self.scheduler.clear_resolved_start_error()
        self.assertEqual(self.scheduler.status(self.config)["lastError"], "")
        self.tick(due=False)
        self.assertEqual(self.retry.call_count, 2)

    def test_update_failure_preserves_non_proxy_error_without_claiming_success(self) -> None:
        self.plan.side_effect = RuntimeError("cannot plan")
        self.tick().assert_not_called()
        self.scheduler.clear_resolved_start_error(resume_holds=True)
        status = self.scheduler.status(self.config)
        self.assertEqual(status["lastError"], "cannot plan")
        self.assertEqual(status["lastErrorKind"], "update")
        self.assertEqual(status["lastResult"], {})
        self.assertTrue(status["nextRunAt"])
        self.plan.side_effect = None
        self.tick()
        self.assertEqual(self.scheduler.status(self.config)["lastError"], "")

    def test_failed_optional_retry_does_not_hide_blocked_dispatch_or_queued_count(self) -> None:
        self.broadcast.side_effect = RuntimeError("provider unavailable")
        self.plan.return_value["dispatcher"] = {"blocked": True, "message": "check proxy settings"}
        with self.assertLogs(server.__name__, level="ERROR") as messages:
            self.tick()
        self.assertIn("provider unavailable", messages.output[0])
        status = self.scheduler.status(self.config)
        self.assertEqual(status["lastError"], "check proxy settings")
        self.assertEqual(status["lastErrorKind"], "update")
        self.scheduler.clear_resolved_start_error()
        self.assertEqual(self.scheduler.status(self.config), status)
        self.assertEqual(status["lastResult"]["inserted"], 3)
        self.assertEqual(status["lastResult"]["source"], "scheduled")

    def test_next_scheduled_update_distinguishes_already_running_from_a_refusal(self) -> None:
        self.plan.return_value["dispatcher"] = {
            "started": False, "blocked": True, "blocked_by": "maintenance", "message": "paused",
        }
        self.tick()
        self.assertEqual(self.scheduler.status(self.config)["lastErrorKind"], "maintenance")
        self.plan.return_value = {
            "queue": {"inserted": 0, "already_queued": 3},
            "dispatcher": {"started": False, "message": "Worker queue dispatcher already running"},
        }
        self.tick()
        status = self.scheduler.status(self.config)
        self.assertEqual((status["lastErrorKind"], status["lastError"]), ("", ""))
        self.assertEqual(status["lastResult"]["alreadyQueued"], 3)
        self.assertTrue(status["nextRunAt"])
