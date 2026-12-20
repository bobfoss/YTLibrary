"""Route old documents to another synthetic library without touching a real service."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import server
from yt_library.application.paths import LIBRARY_ID_HEADER


class DocumentBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.amber = OfflineService(create_library(root / "a"))
        self.cobalt = OfflineService(create_library(root / "b", alternate=True))
        for service in (self.amber, self.cobalt):
            self.addCleanup(service.plugins.shutdown)
        self.source = self.amber.paths.routing_id()
        self.current = self.cobalt.paths.routing_id()

    def test_all_documents_embed_their_own_opaque_routing_identity(self) -> None:
        for service in (self.amber, self.cobalt):
            for route in ("/", "/admin", "/history", f"/videos/{VIDEO}"):
                with self.subTest(route=route), service.request(route) as response:
                    page = response.read().decode()
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    self.assertIn(f'"libraryId": "{service.paths.routing_id()}"', page)
                    self.assertNotIn(str(service.database.parent), page)
                    self.assertLess(page.index("YT_LIBRARY_CONFIG="), page.index('src="/library-client.js"'))
                    self.assertLess(page.index('src="/library-client.js"'), page.index('src="/timezone.js"'))

    def test_write_methods_require_one_header_before_all_dispatch_including_maintenance(self) -> None:
        for method, route in (
            ("POST", "/api/admin/queue/start"), ("POST", "/api/admin/queue/stop"),
            ("POST", "/api/admin/service/restart"), ("POST", "/api/admin/plugin-packages"),
            ("POST", "/api/admin/cookies/youtube"), ("POST", "/api/plugins/demo/save"),
            ("PUT", f"/api/annotations/video/{VIDEO}"), ("DELETE", "/api/settings/timezone"),
        ):
            with self.subTest(route=route), patch.object(server.LibraryHandler, "do_" + method, autospec=True) as call:
                call.side_effect = lambda handler: handler.send_json({"ok": True})
                for suffix, headers in (
                    ("", {}), ("?_ytl=" + self.current, {}), ("", {LIBRARY_ID_HEADER: ""}),
                    ("", {LIBRARY_ID_HEADER: self.current, LIBRARY_ID_HEADER.lower(): self.current}),
                    ("", {LIBRARY_ID_HEADER: self.current, LIBRARY_ID_HEADER.lower(): self.source}),
                ):
                    with self.cobalt.raw_request(route + suffix, method=method, body=b"{}", **headers) as response:
                        self.assertEqual(response.status, 409)
                        self.assertEqual(response.getheader("X-YT-Library-Changed"), "1")
                        self.assertEqual(response.getheader("Cache-Control"), "no-store")
                        self.assertTrue(response.will_close)
                call.assert_not_called()
                with self.cobalt.raw_request(route, method=method, **{LIBRARY_ID_HEADER.lower(): self.current}) as ok:
                    self.assertEqual(ok.status, 200)
                call.assert_called_once()

    def test_replacement_rejects_before_dispatch_including_maintenance_exceptions(self) -> None:
        for method, route in (
            ("GET", "/api/bootstrap"), ("GET", "/api/plugins/demo/load"),
            ("POST", "/api/admin/service/restart"), ("POST", "/api/admin/queue/stop"),
            ("POST", "/api/admin/plugin-packages"), ("POST", "/api/admin/cookies/youtube"),
            ("POST", "/api/settings/timezone?timezone=UTC"), ("POST", "/api/plugins/demo/save"),
            ("PUT", f"/api/annotations/video/{VIDEO}"), ("DELETE", "/api/settings/timezone"),
        ):
            with self.subTest(method=method, route=route), patch.object(server.LibraryHandler, "do_" + method) as call:
                with self.cobalt.request(
                    route, method=method, body=b'{"note":"wrong"}', **{LIBRARY_ID_HEADER: self.source},
                ) as response:
                    self.assertEqual(response.status, 409)
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    self.assertEqual(response.getheader("X-YT-Library-Changed"), "1")
                    self.assertIn("reload", json.load(response)["error"].lower())
                call.assert_not_called()

    def test_edits_match_the_original_library_or_leave_the_replacement_untouched(self) -> None:
        route = f"/api/annotations/video/{VIDEO}"
        headers = {LIBRARY_ID_HEADER: self.source}
        for service, status, note in (
            (self.amber, 200, "new"), (self.cobalt, 409, "Cobalt note 0:12"),
        ):
            with service.request(route, method="PUT", body=b'{"note":"new","tags":[]}', **headers) as response:
                self.assertEqual(response.status, status)
            with service.request(f"/api/videos/{VIDEO}") as response:
                self.assertEqual(json.load(response)["note"], note)

    def test_bound_streams_and_assets_refuse_another_target_but_allow_the_original(self) -> None:
        for route in ("/api/admin/queue/events", "/api/admin/logs/events", "/plugins/demo/assets/a.js?v=4"):
            separator = "&" if "?" in route else "?"
            with self.subTest(route=route), patch.object(server.LibraryHandler, "do_GET", autospec=True) as get:
                get.side_effect = lambda handler: handler.send_json({"ok": True})
                for identity, status in ((self.source, 409), (self.current, 200), ("", 409)):
                    with self.cobalt.request(f"{route}{separator}_ytl={identity}") as response:
                        self.assertEqual(response.status, status)
                get.assert_called_once()

    def test_lazy_images_and_head_use_the_same_guard_before_conditional_cache_reads(self) -> None:
        directory = self.cobalt.paths.video_thumbnail_dir
        directory.mkdir(exist_ok=True)
        (directory / "test.jpg").write_bytes(b"cobalt")
        for method in ("GET", "HEAD"):
            route = "/video_thumbs/test.jpg?_ytl="
            with self.cobalt.request(route + self.source, method=method) as response:
                self.assertEqual(response.status, 409)
                if method == "HEAD":
                    self.assertEqual(response.read(), b"")
            with self.cobalt.request(route + self.current, method=method) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"cobalt" if method == "GET" else b"")

    def test_ambiguous_targets_never_allow_one_matching_value_to_hide_a_mismatch(self) -> None:
        for suffix, headers in (
            ("", {LIBRARY_ID_HEADER: ""}),
            ("", {LIBRARY_ID_HEADER: self.current, LIBRARY_ID_HEADER.lower(): self.source}),
            ("?_ytl=" + self.source, {LIBRARY_ID_HEADER: self.current}),
            (f"?_ytl={self.current}&_ytl={self.source}", {}),
        ):
            with self.cobalt.request("/video_thumbs/test.jpg" + suffix, **headers) as response:
                self.assertEqual(response.status, 409)

    def test_malformed_http_still_uses_standard_parser_response(self) -> None:
        with self.cobalt.request("/bad path") as response:
            self.assertEqual(response.status, 400)

    def test_rejected_edit_closes_a_persistent_connection_with_an_unread_body(self) -> None:
        headers = {LIBRARY_ID_HEADER: self.source, "Connection": "keep-alive"}
        with self.cobalt.request("/api/plugins/demo/save", method="POST", body=b'{"value":1}', **headers) as response:
            self.assertEqual(response.status, 409)
            self.assertTrue(response.will_close)
