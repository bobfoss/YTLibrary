"""Exercise the installation boundary with disposable packages, requests and libraries."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import plugin_installation as installation, server


class MaintenanceRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.service = OfflineService(create_library(self.root / "library"))
        self.addCleanup(self.service.plugins.shutdown)
        self.installer = self.service.installer = installation.Installer(self.root)
        self.enterContext(patch.object(self.installer, "supported", return_value=True))
        self.launch = self.enterContext(patch.object(self.installer, "launch"))
        self.refresh = self.enterContext(patch.object(self.installer, "refresh"))

    def state(self, state: str) -> None:
        self.installer.transition({"id": "a" * 32}, state, "test")

    def test_other_environment_is_not_controller_managed(self) -> None:
        self.assertFalse(installation.Installer(self.root).supported())

    def package(self, payload: object, status: int) -> None:
        headers = {
            "Origin": f"http://127.0.0.1:{self.service.config['port']}",
            "X-YT-Library-Admin": "1", "X-YT-Library-Token": self.installer.token,
        }
        with self.service.request("/api/admin/plugin-packages", method="POST",
                                  body=json.dumps(payload).encode(), **headers) as response:
            self.assertEqual(response.status, status)
            self.assertIn("ok" if status == 202 else "error", json.load(response))

    def test_reconnect_only_for_pending_operations_and_refresh_only_when_idle(self) -> None:
        self.package([], 409)
        self.package({"action": "recover"}, 409)
        self.package({"action": "refresh"}, 202)
        self.state("prepared")
        self.package({"action": "refresh"}, 409)
        self.package({"action": "recover"}, 202)
        self.launch.assert_called_once_with(self.installer.operation())
        self.refresh.assert_called_once_with(self.service.config)
        self.state("succeeded")
        self.package({"action": "recover"}, 409)
        self.launch.assert_called_once()

    def test_reads_stop_restart_and_reconnect_remain_available_during_pause(self) -> None:
        self.state("armed")
        self.service.request_restart = Mock(return_value=True)
        with self.service.request(f"/api/videos/{VIDEO}") as response:
            self.assertEqual(json.load(response)["note"], "Amber note 0:12")
        with patch.object(self.service.dispatcher, "request_stop", return_value={}) as stop:
            for path in ("queue/stop", "service/restart"):
                with self.service.request("/api/admin/" + path, method="POST") as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.load(response)["ok"])
            stop.assert_called_once()
        self.service.request_restart.assert_called_once()
        self.package({"action": "recover"}, 202)
        self.launch.assert_called_once()

    def test_paused_admin_reads_keep_status_paging_and_stream_routes(self) -> None:
        self.state("prepared")
        for path, field, expected in (
            ("status?queue_limit=bad", "workerQueueCount", 0),
            ("queue?type=worker&limit=invalid&offset=invalid", "limit", 20),
            ("queue?type=worker&limit=3&include_total=no", "limit", 3),
            ("logs?source=all&level=all&limit=5", "limit", 5),
        ):
            with self.service.request("/api/admin/" + path) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)[field], expected)
        for path in ("queue?type=bad", "logs?limit=bad", "logs?level=bad"):
            with self.service.request("/api/admin/" + path) as response:
                self.assertEqual(response.status, 400)
        for path, method in (("queue", "stream_worker_queue_events"), ("logs", "stream_worker_log_events")):
            def reply(handler) -> None:
                handler.send_json({"stream": path})

            with patch.object(server.LibraryHandler, method, reply):
                with self.service.request(f"/api/admin/{path}/events") as response:
                    self.assertEqual(json.load(response)["stream"], path)

    def test_package_status_displays_pending_maintenance_and_contains_catalog_failure(self) -> None:
        self.state("armed")
        with (
            patch.object(self.installer, "catalog", return_value={"plugins": []}),
            patch.object(installation.packages, "installed_inventory", return_value=[]),
            self.service.request("/api/admin/plugin-packages") as response,
        ):
            data = json.load(response)
            self.assertEqual(data["operation"]["state"], "armed")
            self.assertTrue(data["busy"])
        with self.service.request("/api/admin/plugin-packages") as response:
            self.assertEqual(response.status, 503)
            self.assertNotIn(str(self.root), json.load(response)["error"])

    def test_nonpaused_bad_routes_and_missing_plugin_are_not_maintenance_errors(self) -> None:
        for verb, path in (("POST", "/api/plugins/fake/test"), ("DELETE", "/other"), ("PUT", "/other")):
            with self.service.request(path, method=verb, body=b"{}") as response:
                self.assertEqual(response.status, 404)

    def test_http_pause_tracks_installer_phases_not_entire_operation(self) -> None:
        original = self.service.paths.config_file.read_bytes()
        for state in ("prepared", "armed", "applying"):
            self.state(state)
            for verb, path in (("POST", "/api/settings/timezone?value=Europe/Paris"),
                               ("DELETE", "/api/settings/timezone"), ("POST", "/api/plugins/fake/test")):
                with self.subTest(state=state, verb=verb, path=path):
                    with self.service.request(path, method=verb, body=b"{}") as response:
                        self.assertEqual(response.status, 409)
                        self.assertIn("maintenance", json.load(response)["error"])
        self.assertEqual(self.service.paths.config_file.read_bytes(), original)
        for state in ("queued", "preparing", "verifying", "succeeded", "failed"):
            self.state(state)
            with self.service.request("/api/settings/timezone", method="DELETE") as response:
                self.assertEqual(response.status, 200)

    def test_pause_rejects_notes_and_tags_before_writes_and_accepts_retry(self) -> None:
        path = f"/api/annotations/video/{VIDEO}"
        body = b'{"note":"retry needle","tags":["New"]}'
        for state in ("prepared", "armed", "applying"):
            self.state(state)
            with self.service.request(path, method="PUT", body=body) as response:
                self.assertEqual(response.status, 409)
                self.assertIn("try again", json.load(response)["error"])
            with self.service.request(f"/api/videos/{VIDEO}") as response:
                video = json.load(response)
                self.assertEqual((video["note"], video["tags"]), ("Amber note 0:12", ["Amber"]))
        self.state("verifying")
        with self.service.request(path, method="PUT", body=body) as response:
            self.assertEqual(response.status, 200)
        with self.service.request(f"/api/videos/{VIDEO}") as response:
            video = json.load(response)
            self.assertEqual((video["note"], video["tags"]), ("retry needle", ["New"]))

    def test_non_controller_cannot_refresh_recover_or_request_install(self) -> None:
        self.state("armed")
        before = self.installer.operation_path.read_bytes()
        with patch.object(self.installer, "supported", return_value=False):
            self.package({"action": "recover"}, 409)
            self.package({"action": "install"}, 409)
            self.assertEqual(before, self.installer.operation_path.read_bytes())
            self.state("succeeded")
            self.package({"action": "refresh"}, 409)
        self.launch.assert_not_called()
        self.refresh.assert_not_called()


class AssetRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(server, "ROOT", self.root))
        self.service = OfflineService(create_library(self.root / "library"))
        self.addCleanup(self.service.plugins.shutdown)

    def asset(self, path: str, expected: bytes | None = None, content_type: str = "") -> None:
        for verb in ("GET", "HEAD"):
            with self.subTest(method=verb, path=path), self.service.request(path, method=verb) as response:
                self.assertEqual(response.status, 404 if expected is None else 200)
                body = response.read()
                if expected is not None:
                    self.assertEqual(response.getheader("Content-Type"), content_type)
                    self.assertEqual(int(response.getheader("Content-Length")), len(expected))
                    self.assertEqual(body, expected if verb == "GET" else b"")
                else:
                    self.assertNotIn(b"not public", body)

    def test_serve_cached_images_and_keep_conditional_requests(self) -> None:
        self.enterContext(patch("mimetypes.guess_type", return_value=(None, None)))
        for name, content_type in (
            ("thumbs/PLexample.png", "image/png"),
            ("video_thumbs/example0001.jpg", "image/jpeg"),
            ("archivarix_thumbs/example0001.webp", "image/webp"),
            ("archivarix_thumbs/UCexample_channel.jpg", "image/jpeg"),
            ("video_thumbs/alternate.JPEG", "image/jpeg"),
            ("thumbs/alternate.gif", "image/gif"),
            ("video_thumbs/alternate.avif", "image/avif"),
        ):
            target = self.root / "library" / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(name.encode())
            self.asset("/" + name + "?revision=1", name.encode(), content_type)
            self.asset("/library/" + name, name.encode(), content_type)
        with self.service.request("/thumbs/PLexample.png") as response:
            modified = response.getheader("Last-Modified")
        with self.service.request("/thumbs/PLexample.png", **{"If-Modified-Since": modified}) as response:
            self.assertEqual(response.status, 304)

    def test_no_checkout_fallback_or_directory_indexes(self) -> None:
        for name in (".plugin-manager/operation.json", "library/plugin-data/example/config.json",
                     "yt_library.config.json", "app.py", "private.jpg", "api/admin/unknown",
                     "video_thumbs/other.txt", "video_thumbs/subdir/private.jpg", "thumbs/page.html"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"not public")
            self.asset("/" + name)
        for path in ("/library/yt_library.sqlite3", "/library/", "/video_thumbs/", "/thumbs",
                     "/video_thumbs/missing.jpg", "/thumbs/%2e%2e/private.jpg", "/video_thumbs/a%5Cb.jpg",
                     "/video_thumbs/..%2fprivate.jpg", "/.plugin-manager/", "/library/plugin-data/"):
            self.asset(path)

    def test_explicit_cache_under_private_roots_is_not_served(self) -> None:
        for name in (".plugin-manager/wheels", "library/plugin-data/example"):
            path = self.root / name
            path.mkdir(parents=True)
            (path / "hidden.jpg").write_bytes(b"not public")
            self.service.paths = replace(self.service.paths, thumbnail_dir=path)
            self.asset(f"/{name}/hidden.jpg")
