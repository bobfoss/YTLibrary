"""Settings changes must validate before writing or reconfiguring the service."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from yt_library import server
from yt_library.config import load_config


class SettingWrites(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = create_library(root / "fixture")
        self.service = OfflineService(self.path)
        self.addCleanup(self.service.shutdown)

    def post(self, route: str, expected: int = 200, **params) -> dict:
        before = self.path.read_bytes()
        url = "/api/" + route + "?" + urlencode(params)
        with self.service.request(url, method="POST") as response:
            self.assertEqual(response.status, expected, route)
            result = json.load(response)
            if expected == 200:
                self.assertTrue(result["ok"])
            else:
                self.assertIn("error", result)
                self.assertEqual(self.path.read_bytes(), before)
            return result

    def test_plugin_preferences_are_atomic_namespaced_and_survive_reload(self) -> None:
        path = "settings/plugin-page-preferences"
        def save(plugin, value):
            self.assertEqual(self.post(path, plugin_id=plugin, preferences=json.dumps(value))["preferences"], value)

        save("first", {"period": "week", "label": "Été"})
        save("second", {"list": "oldest"})
        for key, raw in [
            ("bad id", "{}"), ("first", "[]"), ("first", "null"), ("first", "bad"),
            ("first", '{"bad key":"x"}'), ("first", '{"value":1}'), ("first", " " * 10000 + "{}"),
            ("first", r'{"value":"\ud800"}'), ("first", "[" * 1200 + "]" * 1200),
        ]:
            self.post(path, 400, plugin_id=key, preferences=raw)
        expected = {"first": {"period": "week", "label": "Été"}, "second": {"list": "oldest"}}
        self.assertEqual(self.service.config["plugin_page_preferences"], expected)
        self.assertEqual(load_config(self.path)["plugin_page_preferences"], expected)
        save("first", {})
        self.assertEqual(load_config(self.path)["plugin_page_preferences"], {**expected, "first": {}})

    def test_invalid_admin_flags_never_turn_off_active_options_or_change_siblings(self) -> None:
        self.post("admin/advanced", enabled="yes")
        self.post("admin/settings", youtube_data_api_enabled="on", hide_empty_filters="1")
        for key in ("use_proxy", "youtube_data_api_enabled", "hide_empty_filters"):
            self.post("admin/settings", 400, **{key: "typo", "week_start": "monday"})
        self.post("admin/advanced", 400, enabled="")
        self.post("admin/advanced", 400)
        self.post("admin/archivarix-auto-retry", 400, enabled="maybe")
        self.assertTrue(self.service.config["admin_advanced"])
        self.assertTrue(self.service.config["youtube_data_api_enabled"])
        self.assertTrue(self.service.config["hide_empty_filters"])
        self.service.request_restart.assert_not_called()
        self.post("admin/advanced", enabled="off")
        self.post("admin/settings", youtube_data_api_enabled="false", hide_empty_filters="no")
        self.assertFalse(load_config(self.path)["admin_advanced"])
        self.assertFalse(self.service.config["youtube_data_api_enabled"])
        self.assertFalse(self.service.config["hide_empty_filters"])

    def test_invalid_inputs_have_no_side_effects_and_schedule_off_keeps_times(self) -> None:
        for route, params in (
            ("settings/page-size", {"value": "none"}),
            ("settings/partial-completion-minimum", {"value": "invalid"}),
            ("settings/filter-preference", {"key": "completion.partial_below_minimum", "enabled": "?"}),
            ("admin/settings", {"display_timezone": "invalid/timezone"}), ("admin/settings", {}),
        ):
            self.post(route, 400, **params)
        self.post("admin/update-schedule", frequency="daily", at="03:15")
        self.post("admin/update-schedule", frequency="hourly", minute="12")
        self.post("admin/update-schedule", frequency="off")
        cfg = load_config(self.path)
        self.assertEqual((cfg["update_time"], cfg["update_hour_minute"], cfg["update_frequency"]),
                         ("03:15", 12, "off"))

    def test_invalid_dispatch_settings_leave_saved_values_and_runtime_untouched(self) -> None:
        args = dict(dispatch_mode="delay", job_dispatch_delay_seconds=1, request_delay_min_seconds=2,
                    request_delay_max_seconds=3, youtube_max_in_flight=3, archivarix_max_in_flight=1)
        with patch.object(self.service.dispatcher, "update_dispatch_settings") as dispatch, \
                patch.object(server, "configure_request_pacing") as pacing:
            for key, invalid in [
                ("dispatch_mode", "bad"), ("job_dispatch_delay_seconds", "NaN"),
                ("request_delay_min_seconds", -1), ("request_delay_max_seconds", "Infinity"),
                ("request_delay_min_seconds", 5), ("youtube_max_in_flight", 101),
                ("archivarix_max_in_flight", 0), ("job_dispatch_delay_seconds", "many"),
            ]:
                self.post("admin/dispatch-settings", 400, **{**args, key: invalid})
            dispatch.assert_not_called()
            pacing.assert_not_called()
