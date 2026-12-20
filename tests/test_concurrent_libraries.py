"""Keep two live schedulers, dispatchers and plugin stores independent without network I/O."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.library_fixture import VIDEO, create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from yt_library import core, plugin_installation
from yt_library.application.check_storage import storage_conflicts
from yt_library.application.paths import BOUND_QUEUE_START, LIBRARY_ID_HEADER
from yt_library.config import load_config, save_config


class LocalWorker(StatePlugin):
    worker_processes = [{"id": "sample", "name": "Sample", "service": "local"}]

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.stopped = threading.Event()

    def plan_worker(self, process, context, params):
        video = next(row for row in context.library_videos() if row["video_id"] == VIDEO)
        yield {"task_id": VIDEO, "video_id": VIDEO, "payload": {"title": video["title"]}}

    def run_worker(self, process, task, runtime):
        self.entered.set()
        if not self.release.wait(20):
            raise TimeoutError("fixture never released")
        if not runtime.stop_requested():
            video, = self.context.library_videos([task["video_id"]])
            self.mark(f"{task['payload']['title']}:{video['reaction']}")
        return {"processed": 1}

    def shutdown(self) -> None:
        self.stopped.set()


class ConcurrentLibraryTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(plugin_installation, "ROOT", root))
        configs = []
        for name in ("amber", "cobalt"):
            config = load_config(create_library(root / name, alternate=name == "cobalt"))
            config.update(plugins={"example": True}, job_dispatch_delay_seconds=0)
            save_config(config)
            configs.append(config)
        self.assertEqual(storage_conflicts(configs), [])
        self.amber, self.cobalt = [self.launch(Path(c["_config_path"])) for c in configs]

    def launch(self, path: Path) -> tuple[OfflineService, LocalWorker]:
        plugin = LocalWorker()
        service = OfflineService(path, entry_points=(entry(plugin),))
        self.addCleanup(service.shutdown)
        self.addCleanup(plugin.release.set)
        self.assertEqual(service.plugins.statuses()[0]["state"], "ready")
        service.start()
        return service, plugin

    def api(
        self, service: OfflineService, path: str, method: str = "GET",
        *, body: dict | None = None, source: OfflineService | None = None, status: int = 200,
    ) -> dict:
        headers = {LIBRARY_ID_HEADER: (source or service).library_id}
        with service.request(path, method=method, body=json.dumps(body).encode() if body else b"", **headers) as response:
            data = json.load(response)
            self.assertEqual(response.status, status, (path, data))
            return data

    def start_work(self, service: OfflineService, label: str, page_size: int, ready: threading.Barrier) -> None:
        ready.wait(5)
        self.api(service, f"/api/annotations/video/{VIDEO}", "PUT", body={"note": label, "tags": [label]})
        self.api(service, f"/api/settings/page-size?value={page_size}", "POST")
        cache = service.paths.video_thumbnail_dir
        cache.mkdir(exist_ok=True)
        (cache / "same.png").write_bytes(label.encode())
        started = self.api(service, "/api/admin/plugins/example/processes/sample/enqueue", "POST")
        self.assertTrue(started["dispatcher"]["started"], started)

    def verify(self, service: OfflineService, label: str, size: int, runs: list[str]) -> None:
        self.assertEqual(load_config(service.paths.config_file)["page_size"], size)
        detail = self.api(service, f"/api/videos/{VIDEO}")
        self.assertEqual((detail["note"], detail["tags"]), (label, [label]))
        with service.request("/video_thumbs/same.png?_ytl=" + service.library_id) as response:
            self.assertEqual(response.read(), label.encode())
        with closing(core.connect(service.database)) as conn:
            actual = conn.execute("SELECT queue_id, status FROM plugin_worker_runs ORDER BY rowid").fetchall()
            self.assertEqual([tuple(row) for row in actual], [(1, state) for state in runs])
            self.assertEqual(core.worker_queue_count(conn), int(runs[-1] != "complete"))
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_restart_retry_and_hold_during_sibling_work(self) -> None:
        amber, first = self.amber
        cobalt, other = self.cobalt
        ready = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(self.start_work, amber, "First", 50, ready)
            b = pool.submit(self.start_work, cobalt, "Second", 250, ready)
            a.result(timeout=8)
            b.result(timeout=8)
        for service, plugin in self.amber, self.cobalt:
            self.assertTrue(plugin.entered.wait(5))
            status = self.api(service, "/api/admin/runtime/status")
            self.assertTrue(status["workerQueueRunning"])
            self.assertEqual(status["workerQueueCount"], 1)
            self.assertEqual(status["service"]["libraryId"], service.library_id)
        self.assertNotEqual(first.database, other.database)
        self.api(cobalt, "/api/admin/queue/stop", "POST", source=amber, status=409)
        self.assertTrue(self.api(amber, "/api/admin/queue/stop", "POST")["dispatcher"]["stopping"])
        first.release.set()
        amber.shutdown()
        self.assertTrue(first.stopped.is_set())
        self.assertFalse(other.stopped.is_set())
        with closing(core.connect(amber.database)) as conn, conn:
            core.record_cookie_auth_status(conn, "youtube", "rejected")
        replacement, retry = self.launch(amber.paths.config_file)
        self.assertEqual(replacement.library_id, amber.library_id)
        self.verify(replacement, "First", 50, ["interrupted"])
        refused = self.api(replacement, BOUND_QUEUE_START, "POST", source=amber)
        self.assertEqual(refused["dispatcher"]["blocked_by"], "youtube")
        self.assertFalse(retry.entered.is_set())
        sibling = self.api(cobalt, "/api/admin/runtime/status")
        self.assertTrue(sibling["workerQueueRunning"])
        self.assertFalse(sibling["youtubeBlock"]["blocked"])
        resumed = self.api(replacement, "/api/admin/queue/resume", "POST")
        self.assertTrue(resumed["dispatcher"]["started"])
        self.assertTrue(retry.entered.wait(5))
        retry.release.set()
        replacement.dispatcher.join(timeout=5)
        self.assertFalse(replacement.dispatcher.is_alive())
        self.verify(replacement, "First", 50, ["interrupted", "complete"])
        self.assertEqual(self.api(replacement, "/api/plugins")["plugins"][0]["pluginStatus"]["label"],
                         "Amber session:LIKE")
        self.assertEqual(other.status()["label"], "")
        other.release.set()
        cobalt.dispatcher.join(timeout=5)
        self.assertFalse(cobalt.dispatcher.is_alive())
        self.verify(cobalt, "Second", 250, ["complete"])
        self.assertEqual(other.status()["label"], "Cobalt session:DISLIKE")
        replacement.shutdown()
        reloaded, _ = self.launch(amber.paths.config_file)
        self.assertEqual(self.api(reloaded, "/api/plugins")["plugins"][0]["pluginStatus"]["label"],
                         "Amber session:LIKE")
        self.verify(reloaded, "First", 50, ["interrupted", "complete"])
