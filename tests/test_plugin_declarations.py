"""Host declaration rules: fake providers only, no installed packages or private databases."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.test_plugins import FakeEntryPoint, FakePlugin
from yt_library import plugins


PROCESS = {"id": "load", "name": "Load"}
ACTION = {"id": "select"}
INPUT = {"name": "item"}
METRIC = {"id": "items", "label": "Items", "value": 0}
OPTION = {"value": "quiet", "label": "Quiet"}
SETTING = {"id": "mode", "label": "Mode", "options": [OPTION], "value": "quiet"}


class DeclarationTests(unittest.TestCase):
    def manage(self, *providers) -> plugins.PluginManager:
        config = {"plugins": {p.plugin_id: {"enabled": True} for p in providers}}
        entries = []
        for provider in providers:
            ep = FakeEntryPoint(lambda provider=provider: provider)
            ep.name = provider.plugin_id
            entries.append(ep)
        manager = plugins.PluginManager(config, entry_points=entries)
        self.addCleanup(manager.shutdown)
        return manager

    def test_entry_point_discovery_selects_only_host_group(self) -> None:
        config = {"plugins": {"subtitles": {"enabled": True}}}
        group = plugins.PLUGIN_ENTRY_POINT_GROUP
        matching = FakeEntryPoint(FakePlugin)
        current = SimpleNamespace(select=Mock(return_value=[matching]))
        ignored = FakeEntryPoint(FakePlugin)
        for installed in (current, {group: [matching], "unrelated": [ignored]}):
            with patch.object(plugins.importlib_metadata, "entry_points", return_value=installed):
                manager = plugins.PluginManager(config)
                self.addCleanup(manager.shutdown)
                self.assertEqual(manager.statuses()[0]["state"], "ready")
        current.select.assert_called_once_with(group=group)
        self.assertEqual((matching.load_count, ignored.load_count), (2, 0))

    def rejected(self, expected: str, **changes) -> None:
        provider = FakePlugin()
        for name, value in changes.items():
            setattr(provider, name, value)
        manager = self.manage(provider)
        result, = manager.statuses()
        self.assertEqual(result["state"], "error", changes)
        self.assertIn(expected, result["message"])
        self.assertIsNone(provider.context)
        self.assertFalse(manager.process_definitions())

    def test_rejected_assets_features_and_collections_never_start(self) -> None:
        for changes, expected in (
            ({"browser_assets": ["item"]}, "assets must be objects"),
            ({"browser_assets": [{"type": "script", "path": "foo/../a.js"}]}, "Invalid plugin browser asset"),
            ({"browser_assets": [{"type": "image", "path": "a.js"}]}, "Invalid plugin browser asset"),
            ({"handle_browser_asset": None}, "require handle_browser_asset"),
            ({"browser_collection": {"label": "Items", "item_details": 1}}, "must be boolean"),
            ({"required_host_features": "bad"}, "must be an iterable"),
            ({"required_host_features": ["UPPER"]}, "Invalid required host feature"),
        ):
            with self.subTest(expected=expected):
                self.rejected(expected, **changes)

    def test_rejected_workers_never_reach_the_queue(self) -> None:
        for processes, expected in (
            ("load", "iterable of objects"), ([False], "must be objects"),
            ([dict(PROCESS, id="Not valid")], "Invalid plugin worker process ID"),
            ([PROCESS, PROCESS], "Duplicate plugin worker process"),
            ([dict(PROCESS, name=" ")], "requires a name"),
            ([dict(PROCESS, service="unlisted")], "Invalid service"),
            ([dict(PROCESS, admin_surface="invalid")], "Invalid admin surface"),
            ([dict(PROCESS, hooks=1)], "hooks must be iterable"),
            ([dict(PROCESS, hooks=["No"])], "Invalid plugin lifecycle hook"),
        ):
            with self.subTest(processes=processes):
                self.rejected(expected, worker_processes=processes)
        for method in ("plan_worker", "run_worker"):
            self.rejected("require " + method, **{method: None})

    def test_rejected_actions_and_inputs_do_not_expose_partial_controls(self) -> None:
        for actions, expected in (
            ("go", "actions must be iterable"), ([True], "actions must be objects"),
            ([{}], "Invalid plugin admin action ID"),
            ([ACTION, ACTION], "Duplicate plugin admin action ID"),
            ([{"id": "default"}], "Duplicate plugin admin action ID"),
            ([dict(ACTION, placement="other")], "Invalid plugin admin placement"),
            ([dict(ACTION, surface="none")], "Invalid plugin admin action surface"),
            ([dict(ACTION, inputs={})], "inputs must be iterable"),
            ([dict(ACTION, inputs=[True])], "inputs must be objects"),
            ([dict(ACTION, inputs=[{}])], "Invalid plugin admin input name"),
            ([dict(ACTION, inputs=[INPUT, INPUT])], "Duplicate plugin admin input name"),
        ):
            with self.subTest(actions=actions):
                self.rejected(expected, worker_processes=[dict(PROCESS, adminSurface="basic", admin_actions=actions)])

    def test_admin_validation_rejects_invalid_metrics_and_recovers(self) -> None:
        provider = FakePlugin()
        provider.status = Mock()
        manager = self.manage(provider)
        for metrics, expected in (
            ("bad", "an iterable"), ([METRIC] * 13, "at most 12"), ([None], "must be objects"),
            ([{}], "Invalid plugin admin metric ID"), ([METRIC, METRIC], "Duplicate plugin admin metric"),
            ([dict(METRIC, label=" ")], "requires a label"),
            ([dict(METRIC, format="size")], "Invalid plugin admin metric format"),
            ([dict(METRIC, value=False)], "nonnegative integer"),
        ):
            with self.subTest(metrics=metrics):
                provider.status.return_value = {"adminMetrics": metrics}
                result, = manager.statuses()
                self.assertEqual(result["state"], "error")
                self.assertIn(expected, result["message"])
                self.assertNotIn("adminMetrics", result)
        provider.status.return_value = {"adminMetrics": [METRIC]}
        result, = manager.statuses()
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["adminMetrics"], [dict(METRIC, description="", format="integer")])

    def test_invalid_select_settings_hide_controls_and_prevent_writes(self) -> None:
        provider = FakePlugin()
        provider.save_admin_select_setting = Mock()
        provider.admin_select_settings = Mock()
        manager = self.manage(provider)
        for settings, expected in (
            ([SETTING] * 13, "Too many"), ([SETTING, SETTING], "duplicate plugin setting ID"),
            ([dict(SETTING, options=[])], "number of plugin setting options"),
            ([dict(SETTING, options=[OPTION] * 257)], "number of plugin setting options"),
            ([dict(SETTING, options=[OPTION, OPTION])], "Invalid options"),
            ([dict(SETTING, value="loud")], "Invalid options"),
        ):
            with self.subTest(expected=expected):
                provider.admin_select_settings.return_value = settings
                result, = manager.statuses()
                self.assertEqual(result["state"], "error")
                self.assertIn(expected, result["message"])
                self.assertNotIn("adminSelectSettings", result)
                status, error = manager.handle_api("subtitles", "POST", "admin-settings", {},
                                                   {"id": "mode", "value": "quiet"})
                self.assertEqual(status, 503, error)
        provider.save_admin_select_setting.assert_not_called()

    def test_dynamic_declarations_keep_current_capacity_and_input_bounds(self) -> None:
        provider = FakePlugin()
        inputs = [dict(INPUT, maxLength=9999), {"name": "second", "max_length": -1},
                  {"name": "third", "maxLength": "bad"}]
        first = dict(PROCESS, max_in_flight=400, hooks=["video_scan", "video_scan"],
                     admin_actions=[dict(ACTION, inputs=inputs), {"id": "other"}])
        second = {"id": "second", "name": "Second", "maxInFlight": "bad", "hooks": "library_update"}
        provider.worker_processes = lambda: iter([first, second])
        manager = self.manage(provider)
        a, b = manager.statuses()[0]["workerProcesses"]
        self.assertEqual((a["maxInFlight"], b["maxInFlight"]), (100, 1))
        self.assertEqual((a["hooks"], b["hooks"]), (["video_scan"], ["library_update"]))
        self.assertEqual([i["maxLength"] for i in a["adminActions"][0]["inputs"]], [2000, 1, 500])
        self.assertEqual(a["adminActions"][1]["inputs"], [])
        first["max_in_flight"] = 3
        self.assertEqual(manager.process_definition("subtitles", "load")["maxInFlight"], 3)
        self.assertEqual(manager.process_definitions()[("subtitles", "load")]["maxInFlight"], 3)
        self.assertEqual(manager.statuses()[0]["workerProcesses"][0]["maxInFlight"], 3)

    def test_one_shot_declarations_survive_activation_status_and_all_consumers(self) -> None:
        provider = FakePlugin()
        provider.required_host_features = iter(["library_video_lookup_v1"])
        provider.capabilities = iter(FakePlugin.capabilities)
        provider.browser_assets = iter(FakePlugin.browser_assets)
        process = dict(PROCESS, hooks=iter(["video_scan"]), admin_actions=iter([
            dict(ACTION, inputs=iter([INPUT])),
        ]))
        provider.worker_processes = iter([process])
        manager = self.manage(provider)
        for _ in range(2):
            status, = manager.statuses()
            self.assertEqual(status["state"], "ready")
            self.assertEqual(status["requiredHostFeatures"], ["library_video_lookup_v1"])
            self.assertEqual(status["capabilities"], sorted(FakePlugin.capabilities))
            self.assertEqual(status["browserAssets"], list(FakePlugin.browser_assets))
            self.assertEqual(manager.handle_browser_asset("subtitles", "browser.js")[0], 200)
            self.assertTrue(manager.project_playlist_groups()["groups"])
            self.assertTrue(manager.project_channel_groups()["groups"])
            definition = manager.process_definition("subtitles", "load")
            self.assertEqual(definition, manager.process_definitions()[("subtitles", "load")])
            self.assertEqual(definition["hooks"], ["video_scan"])
            self.assertEqual(definition["adminActions"][0]["inputs"][0]["name"], "item")
            self.assertEqual(status["workerProcesses"][0]["adminActions"], definition["adminActions"])
            definition["hooks"].clear()
            definition["adminActions"][0]["inputs"].clear()
            status["browserAssets"].clear()
            manager.process_definitions()[("subtitles", "load")]["adminActions"].clear()

    def test_identifiers_cannot_alias_their_eighty_character_prefix(self) -> None:
        prefix = "a" * 80
        long_id = prefix + "x"
        for process, expected in (
            (dict(PROCESS, id=long_id), "worker process ID"),
            (dict(PROCESS, hooks=[long_id]), "lifecycle hook"),
            (dict(PROCESS, admin_actions=[{"id": long_id}]), "admin action ID"),
            (dict(PROCESS, admin_actions=[dict(ACTION, inputs=[{"name": long_id}])]), "admin input name"),
        ):
            with self.subTest(expected=expected):
                self.rejected(expected, worker_processes=[process])
        provider = FakePlugin()
        provider.worker_processes = [dict(PROCESS, id=prefix, hooks=[prefix])]
        provider.status = Mock(return_value={"adminMetrics": [dict(METRIC, id=long_id)]})
        manager = self.manage(provider)
        self.assertEqual(manager.process_definition("subtitles", prefix)["hooks"], [prefix])
        self.assertIn("metric ID", manager.statuses()[0]["message"])
        provider.status.return_value = {"adminMetrics": [dict(METRIC, id=prefix)]}
        provider.save_admin_select_setting = Mock()
        for declaration in (
            dict(SETTING, id=long_id),
            dict(SETTING, options=[OPTION, dict(OPTION, value=long_id)]),
        ):
            with self.subTest(declaration=declaration):
                provider.admin_select_settings = Mock(return_value=[declaration])
                self.assertEqual(manager.statuses()[0]["state"], "error")
                status, _ = manager.handle_api("subtitles", "POST", "admin-settings", {}, {
                    "id": declaration["id"][:80], "value": "quiet" if declaration["id"] == long_id else prefix,
                })
                self.assertEqual(status, 503)
        provider.save_admin_select_setting.assert_not_called()
        provider.admin_select_settings = Mock(return_value=[dict(SETTING, id=prefix)])
        self.assertEqual(manager.statuses()[0]["state"], "ready")

    def test_admin_limits_do_not_exhaust_a_provider_past_the_first_excess_item(self) -> None:
        def bounded(item, count):
            yield from [item] * (count + 1)
            raise AssertionError("read beyond declared limit")

        provider = FakePlugin()
        manager = self.manage(provider)
        provider.status = Mock(return_value={"adminMetrics": bounded(METRIC, 12)})
        self.assertIn("at most 12", manager.statuses()[0]["message"])
        provider.status.return_value = {}
        provider.admin_select_settings = Mock(return_value=bounded(SETTING, 12))
        self.assertIn("Too many plugin settings", manager.statuses()[0]["message"])
        provider.admin_select_settings.return_value = [dict(SETTING, options=bounded(OPTION, 256))]
        self.assertIn("number of plugin setting options", manager.statuses()[0]["message"])
