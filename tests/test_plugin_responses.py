"""Check optional providers at the actual HTTP response boundary."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from yt_library.config import load_config, save_config


class PluginResponseTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = load_config(create_library(root / "library"))
        config["plugins"] = {"example": True, "sibling": True, "disabled": False, "broken": True}
        self.plugin = StatePlugin()
        self.plugin.browser_assets = [{"path": "panel.js", "type": "script"}]
        self.plugin.handle_browser_asset = Mock()
        other = StatePlugin()
        other.plugin_id, other.browser_page = "sibling", None
        broken = StatePlugin()
        broken.plugin_id, broken.browser_page = "broken", None
        broken.start = Mock(side_effect=ValueError("bad\ud800"))
        self.host = OfflineService(save_config(config), entry_points=(entry(self.plugin), entry(other), entry(broken)))
        self.addCleanup(self.host.plugins.shutdown)

    def api(self, path: str, status: int = 200, *, post: dict | None = None):
        kwargs = {} if post is None else {"method": "POST", "body": json.dumps(post).encode()}
        with self.host.request("/api/" + path, **kwargs) as response:
            self.assertEqual(response.status, status, path)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return json.load(response, parse_constant=lambda value: self.fail(f"Non-JSON value {value}"))

    def test_status_errors_are_local_and_recover_on_the_next_poll(self) -> None:
        self.plugin.status = Mock()
        for label, status in (
            ("not a mapping", []), ("unsupported value", {"opaque": object()}),
            ("nonfinite", {"count": float("nan")}), ("not UTF-8", {"text": "\ud800"}),
            ("invalid metric", {"adminMetrics": [{"id": "total", "label": "Total", "value": True}]}),
        ):
            self.plugin.status.return_value = status
            for route in ("plugins", "bootstrap", "admin/status?queue_limit=0&include_logs=0"):
                with self.subTest(label=label, route=route):
                    records = {p["id"]: p for p in self.api(route)["plugins"]}
                    self.assertEqual(records["sibling"]["state"], "ready")
                    self.assertEqual(records["disabled"]["state"], "disabled")
                    self.assertEqual(records["broken"]["state"], "error")
                    self.assertIn("ValueError", records["broken"]["message"])
                    failed = records["example"]
                    self.assertEqual(failed["state"], "error")
                    self.assertIn("Status failed", failed["message"])
                    if label == "not a mapping":
                        self.assertIn("must be a JSON object", failed["message"])
                    self.assertNotIn("pluginStatus", failed)
                    self.assertNotIn("adminMetrics", failed)
        self.plugin.status.return_value = {"state": "ready", "info": ["rêve", None, False]}
        recovered = next(p for p in self.api("plugins")["plugins"] if p["id"] == "example")
        self.assertEqual(recovered["state"], "ready")
        self.assertEqual(recovered["pluginStatus"], self.plugin.status.return_value)
        self.assertNotIn("message", recovered)

    def test_invalid_response_does_not_retry_get_mutation_or_setting_save(self) -> None:
        self.plugin.handle_api = Mock(return_value=(200, {"items": {1, 2}}))
        self.plugin.handle_api_request = Mock(return_value=(201, [float("inf")]))
        self.plugin.admin_select_settings = Mock(return_value=[{
            "id": "mode", "label": "Mode", "value": "one", "options": [{"label": "One", "value": "one"}],
        }])
        self.plugin.save_admin_select_setting = Mock(return_value="\ud800")
        for path, post, handler in (
            ("items", None, self.plugin.handle_api),
            ("messages", {"name": "one"}, self.plugin.handle_api_request),
            ("admin-settings", {"id": "mode", "value": "one"}, self.plugin.save_admin_select_setting),
        ):
            with self.subTest(path=path):
                self.assertIn("error", self.api(f"plugins/example/{path}", 503, post=post))
                handler.assert_called_once()
        self.plugin.handle_api.return_value = (200, ["recovered", 0, False, None])
        self.plugin.handle_api_request.return_value = (201, {"saved": True})
        self.assertEqual(self.api("plugins/example/items"), ["recovered", 0, False, None])
        self.assertEqual(self.api("plugins/example/messages", 201, post={}), {"saved": True})

    def test_unavailable_unknown_and_failed_routes_remain_distinct(self) -> None:
        for plugin, status in (("disabled", 503), ("absent", 404)):
            self.assertIn("error", self.api(f"plugins/{plugin}/items", status))
        self.assertIn("error", self.api("plugins/example/update", 405, post={}))
        self.plugin.handle_api = Mock(return_value=None)
        self.assertIn("error", self.api("plugins/example/missing", 404))
        self.plugin.handle_api.return_value = (700, None)
        self.assertIn("invalid HTTP status", self.api("plugins/example/status", 503)["message"])
        self.plugin.handle_api.side_effect = RuntimeError("temporary\ud800")
        self.assertIn("temporary", self.api("plugins/example/status", 503)["message"])

    def test_invalid_request_bodies_never_reach_the_plugin(self) -> None:
        self.plugin.handle_api_request = Mock()
        for path, body, headers, status in (
            ("example", b"{}", {}, 404),
            ("example/save", b"{}", {"Content-Type": "text/plain"}, 415),
            ("example/save", b"{}", {"Content-Type": "application/jsonp"}, 415),
            ("example/save", b"{}", {"Content-Length": "bad"}, 413),
            ("example/save", b"", {}, 413),
            ("example/save", b"x" * 65_537, {}, 413),
            ("example/save", b"\xff", {}, 400),
            ("example/save", b"not json", {}, 400),
            ("example/save", b'{"score": NaN}', {}, 400),
            ("example/save", b'{"score": 1e999}', {}, 400),
            ("example/save", b'{"value": "\x5cud800"}', {}, 400),
            ("example/save", b"[" * 3_000 + b"]" * 3_000, {}, 400),
            ("example/save", b"[]", {}, 400),
        ):
            with self.subTest(body=body[:20], headers=headers, path=path):
                with self.host.request("/api/plugins/" + path, method="POST", body=body, **headers) as response:
                    self.assertEqual(response.status, status)
                    self.assertIn("error", json.load(response))
        self.plugin.handle_api_request.assert_not_called()
        self.plugin.handle_api_request.return_value = (200, {"ok": True})
        with self.host.request("/api/plugins/example/save", method="POST", body=b"{}" + b" " * 65_534,
                               **{"Content-Type": "Application/JSON; charset=UTF-8"}) as response:
            self.assertEqual(response.status, 200)
        self.plugin.handle_api_request.assert_called_once_with("POST", "save", {}, {})

    def test_rejected_setting_never_calls_the_save_handler(self) -> None:
        self.plugin.save_admin_select_setting = Mock()
        self.assertIn("error", self.api("plugins/example/admin-settings", 404, post={"id": "absent"}))
        self.plugin.save_admin_select_setting.assert_not_called()

    def test_one_status_is_independent_of_a_subsequent_provider_change(self) -> None:
        data = {"items": ["first"]}
        self.plugin.status = Mock(return_value=data)
        observed = next(p for p in self.host.plugins.statuses() if p["id"] == "example")
        data["items"].append("second")
        self.assertEqual(observed["pluginStatus"], {"items": ["first"]})
        self.plugin.status.side_effect = ValueError("bad\ud800")
        status = next(p for p in self.api("plugins")["plugins"] if p["id"] == "example")
        self.assertEqual(status["state"], "error")
        self.assertIn("ValueError", status["message"])

    def test_browser_assets_distinguish_missing_disabled_invalid_and_success(self) -> None:
        get = self.plugin.handle_browser_asset
        for plugin, path, expected in (("absent", "panel.js", 404), ("disabled", "panel.js", 503),
                                       ("example", "other.js", 404)):
            with self.host.request(f"/plugins/{plugin}/assets/{path}") as response:
                self.assertEqual(response.status, expected)
                self.assertIn("error", json.load(response))
        get.assert_not_called()
        get.side_effect = [None, ("text/javascript", 5), ValueError("bad\ud800"),
                           ("text/javascript", b"hello"), ("text/javascript", "café")]
        for expected in (None, None, None, b"hello", "café".encode()):
            with self.host.request("/plugins/example/assets/panel.js") as response:
                self.assertEqual(response.headers["Cache-Control"], "no-cache")
                if expected is None:
                    self.assertEqual(response.status, 503)
                    self.assertIn("error", json.load(response))
                else:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["Content-Type"], "text/javascript")
                    self.assertEqual(response.read(), expected)
        self.assertEqual(get.call_count, 5)
