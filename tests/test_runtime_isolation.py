"""Drive two independent runtime threads through the same queue and subject IDs."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.library_fixture import VIDEO, create_library
from tests.test_library_routes import OfflineService
from yt_library import core, workers
from yt_library.plugins import PluginTaskWorker


class RuntimeIsolationTests(unittest.TestCase):
    def service(self, name: str, kind: str) -> OfflineService:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service = OfflineService(create_library(root / name))
        self.addCleanup(service.plugins.shutdown)
        service.config.update(dispatch_mode="throttle", youtube_max_in_flight=1)
        with closing(core.connect(service.database)) as conn, conn:
            conn.execute(
                """INSERT INTO worker_queue(subject_key,worker_type,task_type,source_key,video_id,
                   priority,created_at,updated_at) VALUES('fixture',?,'fetch','fixture',?,1,?,?)""",
                (kind, VIDEO, core.utc_now(), core.utc_now()),
            )
        return service

    def api(self, service: OfflineService, action: str = "", status: int = 200) -> dict:
        path = "queue/" + action if action else "status?include_logs=0&queue_limit=0"
        with service.request("/api/admin/" + path, method="POST" if action else "GET") as response:
            self.assertEqual(response.status, status)
            return json.load(response)

    def test_stop_drain_and_restart_are_local_to_one_library(self) -> None:
        for kind, worker, prefix in (
            ("playlist", workers.PlaylistScanWorker, "playlistScan"),
            ("history", workers.LiveHistoryWorker, "liveHistory"),
            ("metadata", workers.MetadataWorker, "metadata"),
            ("clip", workers.ClipWorker, ""),
            ("placeholder", workers.PlaceholderRecoveryWorker, ""),
            ("plugin", PluginTaskWorker, ""),
        ):
            with self.subTest(kind=kind):
                self.exercise_stop(kind, worker, prefix)

    def exercise_stop(self, kind: str, worker_class: type, prefix: str) -> None:
        a, b = self.service("amber", kind), self.service("cobalt", kind)
        entered = {s.database: threading.Event() for s in (a, b)}
        release = {s.database: threading.Event() for s in (a, b)}
        jobs = {}
        if kind == "plugin":
            definition = {"service": "local", "maxInFlight": 1}
            for s in (a, b):
                self.enterContext(patch.object(s.plugins, "process_definitions",
                                               return_value={("fixture", "fetch"): definition}))
                self.enterContext(patch.object(s.plugins, "process_definition", return_value=definition))

        def hold(job, *args):
            db = args[0] if kind == "plugin" else args[1]
            jobs[db] = job
            entered[db].set()
            if release[db].wait(8) and not job._stop.is_set():
                with closing(core.connect(db)) as conn, conn:
                    core.remove_worker_queue_entry(conn, 1)

        with patch.object(worker_class, "_run", hold):
            try:
                for s in (a, b):
                    self.assertTrue(self.api(s, "start")["dispatcher"]["started"])
                    self.assertTrue(entered[s.database].wait(2))
                    if prefix:
                        self.assertTrue(self.api(s)[prefix + "Running"])
                self.assertIsNot(jobs[a.database], jobs[b.database])
                stop = self.api(a, "stop")
                self.assertTrue(stop["dispatcher"]["stopping"])
                self.assertTrue(jobs[a.database]._stop.wait(2))
                self.assertFalse(jobs[b.database]._stop.is_set())
                self.assertTrue(self.api(a)["workerQueueStopping"])
                self.assertTrue(self.api(b)["workerQueueRunning"])
                if prefix:
                    self.assertTrue(self.api(a)[prefix + "Stopping"])
                    self.assertTrue(self.api(b)[prefix + "Running"])
                for action in ("clear", "rebuild"):
                    self.api(a, action, status=409)
                self.assertFalse(self.api(a, "start")["dispatcher"]["started"])
            finally:
                for event in release.values():
                    event.set()
                for s in (a, b):
                    s.dispatcher.join(timeout=5)
                    self.assertFalse(s.dispatcher.is_alive())
            self.assertEqual(self.api(a)["workerQueueCount"], 1)
            self.assertEqual(self.api(b)["workerQueueCount"], 0)
            self.assertTrue(self.api(a, "start")["dispatcher"]["started"])
            a.dispatcher.join(timeout=5)
            self.assertFalse(a.dispatcher.is_alive())
            self.assertEqual(self.api(a)["workerQueueCount"], 0)

    def test_shutdown_rejects_a_start_still_in_preflight(self) -> None:
        service = self.service("amber", "clip")
        service.config.update(use_proxy=True, proxy="socks5h://127.0.0.1:1081")
        checking, release = threading.Event(), threading.Event()
        result = {}

        def check_proxy(_url):
            checking.set()
            release.wait(5)
            return True, ""

        def launch():
            result.update(service.dispatcher.start(*service.paths.worker_args(service.config)))

        with patch.object(workers.dispatcher, "probe_socks5_proxy", side_effect=check_proxy):
            thread = threading.Thread(target=launch)
            thread.start()
            try:
                self.assertTrue(checking.wait(2))
                service.shutdown()
            finally:
                release.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["blocked_by"], "maintenance")
        self.assertFalse(service.dispatcher.is_alive())
        self.assertEqual(core.admin_runtime_status(service.database)["workerQueueCount"], 1)

    def test_shutdown_joins_workers_before_plugin_teardown(self) -> None:
        service = self.service("amber", "metadata")
        entered, stopping, release = threading.Event(), threading.Event(), threading.Event()
        order = []

        def hold(job, *args):
            entered.set()
            if job._stop.wait(4):
                stopping.set()
            release.wait(5)
            order.append("worker")

        with (
            patch.object(workers.MetadataWorker, "_run", hold),
            patch.object(service.plugins, "shutdown", side_effect=lambda: order.append("plugins")),
        ):
            self.assertTrue(self.api(service, "start")["dispatcher"]["started"])
            self.assertTrue(entered.wait(2))
            thread = threading.Thread(target=service.shutdown)
            thread.start()
            try:
                self.assertTrue(stopping.wait(2))
                self.assertEqual(order, [])
                self.assertTrue(service.dispatcher.is_stopping())
                self.assertEqual(service.dispatcher.stats(1)["youtube_in_flight"], 1)
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(order, ["worker", "plugins"])
            self.assertEqual(service.dispatcher.stats(1)["youtube_in_flight"], 0)
