from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from yt_library.plugins import PluginManager, _browser_collection, _browser_page
from tests.test_plugins import FakePlugin, FakeEntryPoint
from yt_library.server import LibraryHandler


class BrowserCollectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = PluginManager({"plugins": {}}, entry_points=[])
        self.plugin = SimpleNamespace(browser_collection={"label": "Example records"}, status=lambda: {})
        self.record = SimpleNamespace(plugin_id="example", configured={"enabled": True},
                                      instance=self.plugin, state="loaded", message="")
        self.manager._records["example"] = self.record

    def test_collection_metadata_and_routes_require_enabled_loaded_plugin(self) -> None:
        self.assertEqual(self.manager.statuses()[0]["browserCollection"],
                         {"path": "/example", "label": "Example records"})
        self.assertTrue(self.manager.has_browser_collection("/example"))
        self.assertTrue(self.manager.has_browser_collection("/example/"))
        for path in ("/missing", "/example/details", "/api", "/../example"):
            self.assertFalse(self.manager.has_browser_collection(path))
        self.record.configured["enabled"] = False
        self.assertFalse(self.manager.has_browser_collection("/example"))
        self.record.configured["enabled"] = True
        self.record.state = "error"
        self.assertFalse(self.manager.has_browser_collection("/example"))

    def test_collection_cannot_claim_host_routes_or_omit_label(self) -> None:
        for plugin_id in ("videos", "api", "admin", "search", "history"):
            with self.assertRaises(ValueError):
                _browser_collection(plugin_id, self.plugin)
        self.plugin.browser_collection = {}
        with self.assertRaises(ValueError):
            _browser_collection("example", self.plugin)
        self.assertIsNone(_browser_collection("example", object()))

    def test_plugin_can_declare_its_own_sidebar_section(self) -> None:
        self.plugin.browser_collection = {"label": "Records", "section": "Custom section"}
        self.assertEqual(_browser_collection("example", self.plugin),
                         {"path": "/example", "label": "Records", "section": "Custom section"})
        for section in ("", " " * 4, "x" * 81):
            self.plugin.browser_collection["section"] = section
            with self.assertRaises(ValueError):
                _browser_collection("example", self.plugin)

    def test_direct_collection_page_load_uses_shell_and_disabled_route_is_absent(self) -> None:
        handler = object.__new__(LibraryHandler)
        handler.plugin_manager = self.manager
        handler.render_page = Mock(return_value=b"shell")
        handler._send_bytes = Mock()
        self.assertTrue(handler._handle_page_get("/example"))
        handler._send_bytes.assert_called_once_with(b"shell", "text/html; charset=utf-8", cache_control="no-store")
        self.record.configured["enabled"] = False
        self.assertFalse(handler._handle_page_get("/example"))

    def test_collection_can_claim_only_one_enabled_item_segment(self) -> None:
        self.plugin.browser_collection["item_details"] = True
        self.assertTrue(self.manager.statuses()[0]["browserCollection"]["itemDetails"])
        handler = object.__new__(LibraryHandler)
        handler.plugin_manager = self.manager
        handler.render_page = Mock(return_value=b"shell")
        handler._send_bytes = Mock()
        self.assertTrue(handler._handle_page_get("/example/-item_123/"))
        for path in ("/example/a/b", "/example/..", "/example/a%2Fb", "/other/a"):
            self.assertFalse(handler._handle_page_get(path))
        self.record.configured["enabled"] = False
        self.assertFalse(handler._handle_page_get("/example/-item_123"))

    def test_shell_uses_declared_labels_for_new_collections_items_and_custom_pages(self) -> None:
        handler = object.__new__(LibraryHandler)
        handler.library_id = "fixture"
        handler.plugin_manager = self.manager
        handler.display_timezone_name = Mock(return_value="UTC")
        handler.layout_settings = Mock(return_value={})
        handler._send_bytes = Mock()
        self.plugin.status = Mock(side_effect=AssertionError("Shell should not fetch plugin data"))
        self.plugin.browser_collection = {"label": "New <records> & notes", "item_details": True}
        for path in ("/example", "/example/item", "/reports"):
            with self.subTest(path=path):
                if path == "/reports":
                    del self.plugin.browser_collection
                    self.plugin.browser_page = {"label": "Reports", "path": path}
                label = "Reports" if path == "/reports" else "New &lt;records&gt; &amp; notes"
                self.assertTrue(handler._handle_page_get(path))
                shell = handler._send_bytes.call_args.args[0].decode()
                self.assertIn('"libraryId": "fixture"', shell)
                self.assertIn(f"<title>YT Library - {label}</title>", shell)
                self.assertIn(f'<h2 id="view-title" class="title">{label}</h2>', shell)
        self.plugin.status.assert_not_called()

    def test_renamed_page_serves_only_its_declared_route(self) -> None:
        del self.plugin.browser_collection
        self.plugin.browser_page = {"label": "Example", "path": "/reports"}
        self.assertTrue(self.manager.has_browser_collection("/reports/"))
        self.assertFalse(self.manager.has_browser_collection("/example"))
        handler = object.__new__(LibraryHandler)
        handler.plugin_manager = self.manager
        handler.render_page = Mock(return_value=b"shell")
        handler._send_bytes = Mock()
        self.assertTrue(handler._handle_page_get("/reports"))
        self.assertFalse(handler._handle_page_get("/example/"))
        handler._send_bytes.assert_called_once_with(b"shell", "text/html; charset=utf-8", cache_control="no-store")
        self.record.configured["enabled"] = False
        self.assertFalse(self.manager.has_browser_collection("/reports"))

    def test_page_alias_cannot_claim_host_or_nonlocal_routes(self) -> None:
        for path in ("/search", "/admin", "/api", "https://example.org", "//example.org", "/example/nested", "/../example", "/reports?x=1", "/reports\r\nLocation:x"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _browser_page("example", SimpleNamespace(browser_page={"label": "Example", "path": path}))

    def test_page_alias_cannot_claim_another_configured_plugin(self) -> None:
        plugin = FakePlugin()
        plugin.browser_page = {"label": "Example", "path": "/other"}
        manager = PluginManager({"plugins": {"subtitles": {"enabled": True}, "other": {"enabled": False}}},
                                entry_points=[FakeEntryPoint(lambda: plugin)])
        self.assertEqual(manager.statuses()[0]["state"], "error")
        self.assertIn("conflicts", manager.statuses()[0]["message"])
        self.assertFalse(manager.has_browser_collection("/other"))

    def test_page_alias_cannot_claim_an_existing_page_alias(self) -> None:
        del self.plugin.browser_collection
        self.plugin.browser_page = {"label": "Example", "path": "/reports"}
        plugin = FakePlugin()
        plugin.browser_page = {"label": "Second", "path": "/reports"}
        record = SimpleNamespace(plugin_id="subtitles", configured={"enabled": True}, state="pending", instance=None)
        self.manager._load_plugin(record, FakeEntryPoint(lambda: plugin))
        self.assertEqual(record.state, "error")
        self.assertIn("already in use", record.message)
