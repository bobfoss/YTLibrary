"""Hosted plugin state with synthetic providers and isolated configuration roots."""

from contextlib import chdir, closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from yt_library import plugin_storage
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config, save_config
from yt_library.plugin_installation import Installer
from yt_library.plugins import PLUGIN_API_VERSION, PluginManager


class StatePlugin:
    plugin_id = "example"
    plugin_api_version = PLUGIN_API_VERSION
    browser_page = {"label": "Report", "path": "/reports"}

    def start(self, context) -> None:
        self.context = context
        self.path = context.resolve_path(context.plugin_config["config"])
        own = json.loads(self.path.read_text(encoding="utf-8"))
        self.database = self.path.parent / own.get("database", "state.sqlite3")
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS markers(id TEXT PRIMARY KEY, label TEXT)")

    def mark(self, label: str) -> None:
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("INSERT INTO markers VALUES('same', ?)", (label,))

    def status(self) -> dict:
        with closing(sqlite3.connect(self.database)) as conn:
            row = conn.execute("SELECT label FROM markers WHERE id='same'").fetchone()
        return {"state": "ready", "label": row[0] if row else ""}

    def shutdown(self) -> None:
        pass


def entry(plugin: StatePlugin) -> SimpleNamespace:
    return SimpleNamespace(name=plugin.plugin_id, load=Mock(return_value=lambda: plugin))


class PluginStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))

    def library(self, name: str, settings: dict | bool, data_dir: str = "plugin-data") -> Path:
        folder = self.root / name
        folder.mkdir()
        config = load_config(folder / "yt_library.config.json")
        config.update(plugins={"example": settings}, plugin_data_directory=data_dir)
        return save_config(config)

    def activate(self, path: Path) -> tuple[PluginManager, StatePlugin]:
        plugin = StatePlugin()
        config = load_config(path)
        original = deepcopy(config)
        manager = PluginManager(config, entry_points=[entry(plugin)])
        self.addCleanup(manager.shutdown)
        self.assertEqual(config, original)
        self.assertEqual(manager.statuses()[0]["state"], "ready", manager.statuses())
        self.assertTrue(manager.has_browser_collection("/reports"))
        self.assertEqual(plugin.context.plugin_id, "example")
        return manager, plugin

    def test_explicit_config_and_plugin_database_overrides_survive_reload(self) -> None:
        for name, relative in (("amber", True), ("cobalt", False)):
            directory = self.root / (name + " sidecar")
            directory.mkdir()
            path = directory / "custom.json"
            database = self.root / (name + ".sqlite3")
            content = json.dumps({"database": str(database) if relative else "other.sqlite3"})
            path.write_text(content, encoding="utf-8")
            override = f"../{directory.name}/custom.json" if relative else str(path)
            host = self.library(name, {"enabled": True, "config": override, "opaque": "own"})
            for first in (True, False):
                manager, plugin = self.activate(host)
                self.assertEqual(plugin.path.resolve(), path)
                self.assertEqual(plugin.database.resolve(), database if relative else directory / "other.sqlite3")
                self.assertEqual(plugin.context.plugin_config["config"], override)
                self.assertEqual(plugin.context.plugin_config["opaque"], "own")
                if first:
                    plugin.mark(name)
                self.assertEqual(manager.statuses()[0]["pluginStatus"]["label"], name)
                manager.shutdown()
                self.assertEqual(path.read_text(encoding="utf-8"), content)
                self.assertFalse((host.parent / "plugin-data").exists())

    def test_rejected_providers_do_not_start_or_create_state(self) -> None:
        host = self.library("amber", True)
        config = load_config(host)
        self.assertEqual(PluginManager({}, entry_points=[]).statuses(), [])
        for reason, changes in (
            ("identity", {"plugin_id": "wrong"}),
            ("playlist_groups", {"capabilities": {"playlist_groups"}}),
            ("channel_groups", {"capabilities": {"channel_groups"}}),
            ("api", {"plugin_api_version": -1}),
            ("feature", {"required_host_features": {"missing_v1"}}),
            ("duplicate", {}),
            ("missing", {}),
            ("disabled", {}),
        ):
            with self.subTest(reason=reason):
                plugin = StatePlugin()
                plugin.start = Mock()
                ep = entry(plugin)
                vars(plugin).update(changes)
                config["plugins"]["example"]["enabled"] = reason != "disabled"
                points = {"missing": [], "duplicate": [ep, ep]}.get(reason, [ep])
                manager = PluginManager(config, entry_points=points)
                expected = {"missing": "missing", "disabled": "disabled", "api": "incompatible",
                            "feature": "incompatible"}.get(reason, "error")
                self.assertEqual(manager.statuses()[0]["state"], expected)
                manager.shutdown()
                plugin.start.assert_not_called()
                self.assertFalse((host.parent / "plugin-data").exists())

    def test_bad_config_does_not_try_another_directory_or_break_other_providers(self) -> None:
        host = self.library("amber", {"enabled": True, "config": "bad.json"})
        bad = host.parent / "bad.json"
        bad.write_text("not JSON", encoding="utf-8")
        config = load_config(host)
        config["plugins"]["other"] = {"enabled": True, "config": "good.json"}
        (host.parent / "good.json").write_text("{}", encoding="utf-8")
        good = StatePlugin()
        good.plugin_id = "other"
        good.shutdown = Mock(side_effect=RuntimeError("shutdown failed"))
        manager = PluginManager(config, entry_points=[entry(StatePlugin()), entry(good)])
        self.assertEqual([s["state"] for s in manager.statuses()], ["error", "ready"])
        manager.shutdown()
        good.shutdown.assert_called_once_with()
        self.assertEqual(bad.read_text(encoding="utf-8"), "not JSON")
        self.assertFalse((host.parent / "plugin-data").exists())

    def test_implicit_configs_are_library_local_across_reloads_and_cwd_changes(self) -> None:
        amber = self.library("amber", True)
        cobalt = self.library("cobalt", {"enabled": True, "config": "   "}, "custom storage")
        outer = self.root / "absolute"
        indigo = self.library("indigo", {"enabled": True}, str(outer))
        cases = (
            (amber, amber.parent / "plugin-data"),
            (cobalt, cobalt.parent / "custom storage"),
            (indigo, outer),
        )
        for host, data in cases:
            before = host.read_bytes()
            manager, plugin = self.activate(host)
            self.assertEqual(plugin.path, data / "example" / "config.json")
            self.assertEqual(plugin.path.read_text(encoding="utf-8").strip(), "{}")
            plugin.mark(host.parent.name)
            manager.shutdown()
            self.assertEqual(host.read_bytes(), before)
        with chdir(indigo.parent):
            for host, data in reversed(cases):
                manager, plugin = self.activate(host)
                self.assertEqual(plugin.path, data / "example" / "config.json")
                self.assertEqual(manager.statuses()[0]["pluginStatus"]["label"], host.parent.name)
        self.assertFalse((self.root / "plugin-data").exists())
        self.assertFalse((cobalt.parent / "plugin-data").exists())
        self.assertFalse((indigo.parent / "plugin-data").exists())

    def test_blank_data_root_matches_the_directory_protected_by_the_server(self) -> None:
        for name, value in (("empty", ""), ("spaces", "   ")):
            host = self.library(name, True, value)
            paths = LibraryPaths.from_config(load_config(host))
            self.assertEqual(paths.plugin_data_directory, host.parent / "plugin-data")
            manager, plugin = self.activate(host)
            self.assertEqual(plugin.path, paths.plugin_data_directory / "example/config.json")
            manager.shutdown()

    def test_unusable_default_never_falls_back_to_another_root(self) -> None:
        host = self.library("amber", True, "broken")
        (host.parent / "broken").write_text("not a directory", encoding="utf-8")
        plugin = StatePlugin()
        plugin.start = Mock()
        manager = PluginManager(load_config(host), entry_points=[entry(plugin)])
        self.addCleanup(manager.shutdown)
        self.assertEqual(manager.statuses()[0]["state"], "error")
        plugin.start.assert_not_called()
        self.assertFalse((host.parent / "plugin-data").exists())
        self.assertFalse((self.root / "plugin-data").exists())

    def test_managed_toggle_of_manual_install_pins_the_same_state(self) -> None:
        host = self.library("amber", True, "custom")
        manager, plugin = self.activate(host)
        plugin.mark("kept")
        manager.shutdown()
        installer = Installer(host.parent)
        for enabled in (False, True):
            previous = load_config(host)["plugins"]["example"]
            installer.configure({
                "plugin_id": "example", "plugin": {"name": "Example"}, "previous_config": previous,
            }, enabled=enabled)
            self.assertEqual(load_config(host)["plugins"]["example"]["config"], str(plugin.path))
        manager, reloaded = self.activate(host)
        self.assertEqual(reloaded.database, plugin.database)
        self.assertEqual(manager.statuses()[0]["pluginStatus"]["label"], "kept")

    def test_first_writer_wins_and_publish_failure_leaves_no_temporary_file(self) -> None:
        target = self.root / "state/config.json"
        plugin_storage.atomic_json(target, {"database": "own.db"}, create_only=True)
        before = target.read_bytes()
        plugin_storage.atomic_json(target, {"database": "reset.db"}, create_only=True)
        self.assertEqual(target.read_bytes(), before)
        with self.assertRaises(OSError):
            plugin_storage.atomic_json(target.parent, {}, create_only=True)
        with self.assertRaises(TypeError):
            plugin_storage.atomic_json(target, {"bad": object()}, create_only=True)
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(list(self.root.rglob(".write-*")))

    def test_existing_implicit_config_is_opaque_even_on_plugin_failure(self) -> None:
        host = self.library("amber", True)
        path = host.parent / "plugin-data/example/config.json"
        path.parent.mkdir(parents=True)
        for content in ('{"database":"local.db","owner":"Amber"}', 'not JSON'):
            path.write_text(content, encoding="utf-8")
            plugin = StatePlugin()
            manager = PluginManager(load_config(host), entry_points=[entry(plugin)])
            self.addCleanup(manager.shutdown)
            if content.startswith("{"):
                self.assertEqual(plugin.database, path.parent / "local.db")
            else:
                self.assertEqual(manager.statuses()[0]["state"], "error")
            self.assertEqual(path.read_text(encoding="utf-8"), content)
            self.assertFalse((path.parent / "state.sqlite3").exists())
