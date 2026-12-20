from __future__ import annotations

from copy import deepcopy
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_plugin_packages
from yt_library import plugin_installation as installation, plugin_packages as packages, server
from yt_library.config import load_config


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_plugin_packages.PluginPackageTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        (self.root / "plugins").mkdir()
        installation.atomic_json(self.root / "plugins/catalog.json", self.fixture.catalog)
        self.installer = installation.Installer(self.root)
        self.inventory = self.enterContext(patch.object(packages, "installed_inventory", return_value=[]))
        self.environment = self.enterContext(patch.object(packages, "environment_snapshot", return_value=[]))
        self.enterContext(patch.object(self.installer, "supported", return_value=True))
        self.launch = self.enterContext(patch.object(self.installer, "launch"))
        self.payload = {"action": "install", "plugin_id": "example", "version": "1.2.3", "expected_version": ""}

    def prepared(self, action="install"):
        op = {**self.payload, "action": action, "id": "a" * 32, "plugin": self.fixture.plugin,
              "previous_config": None, "stage": "a" * 32 + "/stage", "environment": [], "rollback": None}
        stage = self.installer.directory / op["stage"] / "wheels"
        stage.mkdir(parents=True)
        shutil.copyfile(self.fixture.wheel, stage / self.fixture.wheel.name)
        op["plan"] = {"wheel": self.fixture.wheel.name, "release": self.fixture.release,
                      "config_template": {"database": "example.sqlite3"},
                      "dependency_plan": [{"filename": self.fixture.wheel.name,
                                           "sha256": packages.sha256(self.fixture.wheel)}]}
        self.installer.transition(op, "armed", "ready")
        return op

    def test_begin_rejects_overlap_and_stale_selection(self):
        self.installer.begin(self.payload)
        self.launch.assert_called_once()
        with self.assertRaisesRegex(packages.PackageError, "active"):
            self.installer.begin(self.payload)
        op = self.installer.operation()
        self.installer.transition(op, "failed", "test")
        with self.assertRaisesRegex(packages.PackageError, "version changed"):
            self.installer.begin({**self.payload, "expected_version": "9"})

    def test_rejected_selections_do_not_record_or_launch_maintenance(self):
        installed = {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}
        for inventory, changed, refusal in (
            ([], {"plugin_id": "other"}, "Unknown"),
            ([], {"version": "1.2.4"}, "not approved"),
            ([], {"action": "enable"}, "not installed"),
            ([installed], {"expected_version": "1.2.3"}, "already installed"),
        ):
            with self.subTest(refusal=refusal):
                self.inventory.return_value = inventory
                with self.assertRaisesRegex(packages.PackageError, refusal):
                    self.installer.begin({**self.payload, **changed})
                self.launch.assert_not_called()
                self.assertIsNone(self.installer.operation())

    def test_health_check_verifies_selected_version_and_runtime_without_proxy(self):
        op = self.prepared()
        installed = {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}
        active = {"id": "example", "enabled": True, "state": "ready"}
        disabled = {"id": "example", "enabled": False, "state": "disabled"}
        url = "http://test.invalid/"
        with self.assertRaisesRegex(packages.PackageError, "ready"):
            self.installer.verify(op["id"], url)
        for action, inventory, runtime, failure in (
            ("remove", [installed], [], "still installed"),
            ("remove", [], [], ""),
            ("install", [{**installed, "version": "1.0"}], [disabled], "version differs"),
            ("install", [installed], [disabled], ""),
            ("update", [installed], [active], ""),
            ("disable", [installed], [active], "remains enabled"),
            ("disable", [installed], [disabled], ""),
            ("enable", [installed], [active], ""),
            ("enable", [installed], [], "startup failed"),
            ("enable", [installed], [disabled], "startup failed"),
            ("enable", [installed], [{**active, "state": "error"}], "startup failed"),
        ):
            with self.subTest(action=action, failure=failure), patch.object(installation.urllib.request, "build_opener") as new:
                self.inventory.return_value = inventory
                op.update(action=action, expected_version="1.0" if action == "update" else "1.2.3",
                          version="1.2.3" if action in {"update", "install"} else "")
                self.installer.transition(op, "verifying", "checking", desired_enabled=action in {"enable", "update"})
                opened = new.return_value.open
                opened.return_value = io.BytesIO(json.dumps({"plugins": runtime}).encode())
                if failure:
                    with self.assertRaisesRegex(packages.PackageError, failure):
                        self.installer.verify(op["id"], url)
                else:
                    self.installer.verify(op["id"], url)
                    self.assertEqual(new.call_args.args[0].proxies, {})
                    opened.assert_called_once_with(url + "api/admin/status?include_logs=0&queue_limit=0", timeout=30)

    def test_development_update_remove_protected_enable_allowed(self):
        self.inventory.return_value = [{"id": "example", "distribution": "yt-example", "version": "1.0", "protected": True}]
        for action in ("remove", "update"):
            with self.assertRaisesRegex(packages.PackageError, "cannot be replaced"):
                self.installer.begin({**self.payload, "action": action, "expected_version": "1.0"})
        self.installer.begin({**self.payload, "action": "disable", "expected_version": "1.0"})

    def test_begin_rejects_extra_fields_and_unknown_actions(self):
        for payload in ({**self.payload, "url": "https://evil"}, {**self.payload, "action": "pip"}):
            with self.assertRaises(ValueError):
                self.installer.begin(payload)
        self.launch.assert_not_called()

    def test_development_reason_is_not_overwritten_by_missing_rollback(self):
        self.inventory.return_value = [{"id": "example", "distribution": "yt-example", "version": "1.0", "protected": True}]
        plugin = self.installer.view({"plugins": {}}, [])["plugins"][0]
        self.assertIn("Development", plugin["reason"])
        self.assertFalse(plugin["can_update"])
        self.assertFalse(plugin["can_remove"])

    def test_package_view_preserves_explicit_config_across_inventory_states(self):
        config = {"plugins": {"example": {"enabled": True, "config": "../shared/custom.json"}}}
        package = {"id": "example", "distribution": "yt-example", "version": "1.0", "protected": False}
        for supported, inventory, released, reason in (
            (False, [], True, "requires Windows"),
            (True, [package, package], True, "Conflicting"),
            (True, [], False, "No published package"),
            (True, [package], True, "rollback"),
        ):
            catalog = deepcopy(self.fixture.catalog)
            if not released:
                catalog["plugins"][0]["releases"] = []
            self.inventory.return_value = inventory
            with (
                self.subTest(reason=reason),
                patch.object(self.installer, "supported", return_value=supported),
                patch.object(self.installer, "catalog", return_value=catalog),
            ):
                plugin = self.installer.view(config, [])["plugins"][0]
                self.assertIn(reason, plugin["reason"])
                self.assertEqual(plugin["config_path"], "../shared/custom.json")
                self.assertFalse((self.root / "plugin-data").exists())

    def test_inventory_only_previews_the_library_path_and_contains_invalid_settings(self):
        config = load_config(self.root / "yt_library.config.json")
        config.update(plugin_data_directory="custom", plugins={"example": {"enabled": False}})
        plugin = self.installer.view(config, [])["plugins"][0]
        self.assertEqual(Path(plugin["config_path"]), self.root / "custom/example/config.json")
        config["plugins"]["example"]["config"] = {"not": "a path"}
        plugin = self.installer.view(config, [])["plugins"][0]
        self.assertEqual(plugin["config_path"], "")
        self.assertIn("file path", plugin["reason"])
        self.assertFalse((self.root / "custom").exists())

    def test_bootstrap_installs_offline_disabled_and_does_not_replay(self):
        self.prepared()
        with patch.object(self.installer, "pip") as pip:
            self.installer.bootstrap()
            self.installer.bootstrap()
        pip.assert_called_once()
        self.assertIn("--require-hashes", pip.call_args.args[0])
        self.assertEqual(self.installer.operation()["state"], "verifying")
        config = load_config(self.root / "yt_library.config.json")
        self.assertFalse(config["plugins"]["example"]["enabled"])
        path = Path(config["plugins"]["example"]["config"])
        self.assertTrue(path.is_relative_to(self.root / "plugin-data"))
        self.assertEqual(packages.read_json(path), {"database": "example.sqlite3"})

    def test_custom_root_is_used_once_and_reinstall_keeps_config_and_data(self):
        path = self.root / "yt_library.config.json"
        data = self.root / "custom state"
        installation.atomic_json(path, {"plugin_data_directory": str(data)})
        op = self.prepared()
        self.installer.configure(op, enabled=False)
        own = data / "example" / "config.json"
        self.assertEqual(packages.read_json(own), {"database": "example.sqlite3"})
        own.write_text('{"database":"custom.db","option":5}', encoding="utf-8")
        db = own.parent / "custom.db"
        db.write_bytes(b"opaque")
        for action, enabled in (("enable", True), ("update", True), ("remove", False), ("install", False)):
            prior = load_config(path)["plugins"]["example"]
            self.installer.configure({**op, "action": action, "previous_config": prior}, enabled=enabled)
            entry = load_config(path)["plugins"]["example"]
            self.assertEqual(entry["enabled"], enabled)
            self.assertEqual(Path(entry["config"]), own)
            self.assertEqual(own.read_text(encoding="utf-8"), '{"database":"custom.db","option":5}')
            self.assertEqual(db.read_bytes(), b"opaque")
        self.assertFalse((self.root / "plugin-data").exists())

    def test_restore_without_prior_entry_leaves_existing_plugin_files_alone(self):
        op = self.prepared()
        self.installer.configure(op, enabled=False)
        self.installer.configure(op, enabled=False, restore=True)
        config = load_config(self.root / "yt_library.config.json")
        self.assertNotIn("example", config["plugins"])
        self.assertEqual(packages.read_json(self.root / "plugin-data/example/config.json"),
                         {"database": "example.sqlite3"})

    def test_tampering_or_stale_environment_prevents_install(self):
        op = self.prepared()
        wheel = self.installer.directory / op["stage"] / "wheels" / self.fixture.wheel.name
        wheel.write_bytes(b"bad")
        with patch.object(self.installer, "pip") as pip:
            self.installer.bootstrap()
        pip.assert_not_called()
        self.assertEqual(self.installer.operation()["state"], "failed")

    def test_interrupted_apply_disables_without_reexecuting_pip(self):
        op = self.prepared()
        self.installer.transition(op, "applying", "interrupted")
        with patch.object(self.installer, "pip") as pip:
            self.installer.bootstrap()
        pip.assert_not_called()
        self.assertEqual(self.installer.operation()["state"], "failed")
        self.assertFalse(load_config(self.root / "yt_library.config.json")["plugins"]["example"]["enabled"])

    def test_failed_install_removes_new_code_but_preserves_config(self):
        self.prepared()
        with patch.object(self.installer, "pip", side_effect=[ValueError("failed"), None]) as pip:
            self.installer.bootstrap()
        self.assertEqual(pip.call_count, 2)
        self.assertEqual(pip.call_args.args[0], ["uninstall", "--yes", "yt-example"])
        self.assertTrue((self.root / "plugin-data/example/config.json").exists())

    def test_update_failure_rolls_back_prior_wheel_before_activation(self):
        op = self.prepared("update")
        op.update(expected_version="1.2.3", rollback=self.fixture.release,
                  previous_config={"config": str(self.root / "custom/config.json"), "enabled": True})
        shutil.copyfile(self.fixture.wheel, self.installer.directory / op["stage"] / self.fixture.wheel.name)
        self.inventory.return_value = [{"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}]
        self.installer.transition(op, "armed", "ready")
        with patch.object(self.installer, "pip", side_effect=[ValueError("failed"), None]) as pip:
            self.installer.bootstrap()
        self.assertIn("--force-reinstall", pip.call_args.args[0])
        self.assertIn("Prior package restored", self.installer.operation()["message"])
        self.assertTrue(load_config(self.root / "yt_library.config.json")["plugins"]["example"]["enabled"])

    def test_changed_environment_or_dependency_hash_refuses_to_apply(self):
        op = self.prepared()
        with patch.object(self.installer, "pip") as pip:
            self.environment.return_value = ["changed"]
            self.installer.bootstrap()
            self.assertEqual(self.installer.operation()["state"], "failed")
            self.assertFalse((self.root / "yt_library.config.json").exists())
            self.environment.return_value = []
            op["plan"]["dependency_plan"][0]["sha256"] = "0" * 64
            self.installer.transition(op, "armed", "ready")
            self.installer.bootstrap()
            self.assertEqual(self.installer.operation()["state"], "failed")
            self.assertFalse(load_config(self.root / "yt_library.config.json")["plugins"]["example"]["enabled"])
        pip.assert_not_called()

    def test_enable_then_disable_updates_settings_without_replacing_code(self):
        op = self.prepared("enable")
        op["expected_version"] = "1.2.3"
        self.inventory.return_value = [
            {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": True}
        ]
        with patch.object(self.installer, "pip") as pip:
            for action in ("enable", "disable"):
                op["action"] = action
                self.installer.transition(op, "armed", "ready")
                self.installer.bootstrap()
                self.assertEqual(self.installer.operation()["state"], "verifying")
                op["previous_config"] = load_config(self.root / "yt_library.config.json")["plugins"]["example"]
                self.assertEqual(op["previous_config"]["enabled"], action == "enable")
        pip.assert_not_called()

    def test_failed_replacement_and_recovery_leave_plugin_disabled(self):
        op = self.prepared("update")
        op.update(expected_version="1.2.3", previous_config={"enabled": True})
        self.inventory.return_value = [
            {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}
        ]
        for rollback, message in ((None, "inspect installed code"), (self.fixture.release, "manual repair")):
            op["rollback"] = rollback
            self.installer.transition(op, "armed", "ready")
            with patch.object(self.installer, "pip", side_effect=ValueError("failed")) as pip:
                self.installer.bootstrap()
            pip.assert_called_once()
            self.assertIn(message, self.installer.operation()["message"])
            self.assertFalse(load_config(self.root / "yt_library.config.json")["plugins"]["example"]["enabled"])

    def test_controller_refusal_and_launch_failure_do_not_strand_an_operation(self):
        with patch.object(self.installer, "supported", return_value=False), self.assertRaises(ValueError):
            self.installer.begin(self.payload)
        self.assertIsNone(self.installer.operation())
        self.launch.side_effect = OSError("controller unavailable")
        with self.assertRaises(OSError):
            self.installer.begin(self.payload)
        self.assertEqual(self.installer.operation()["state"], "failed")
        self.assertFalse(self.installer.busy())

    def test_remove_preserves_owned_database_and_config(self):
        op = self.prepared("remove")
        op["expected_version"] = "1.2.3"
        own_config = self.root / "custom/config.json"
        installation.atomic_json(own_config, {"database": "untouched.sqlite3"})
        database = own_config.parent / "untouched.sqlite3"
        database.write_bytes(b"owned by plugin")
        op["previous_config"] = {"config": str(own_config), "enabled": True}
        self.inventory.return_value = [{"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}]
        self.installer.transition(op, "armed", "ready")
        with patch.object(self.installer, "pip") as pip:
            self.installer.bootstrap()
        pip.assert_called_once_with(["uninstall", "--yes", "yt-example"])
        self.assertEqual(database.read_bytes(), b"owned by plugin")
        self.assertEqual(packages.read_json(own_config), {"database": "untouched.sqlite3"})

    def test_catalog_merge_keeps_bundled_releases_and_rejects_republished_version(self):
        remote = deepcopy(self.fixture.catalog)
        remote["plugins"][0]["releases"] = []
        installation.atomic_json(self.installer.directory / "catalog.json", remote)
        self.assertEqual(len(self.installer.catalog()["plugins"][0]["releases"]), 1)
        remote = deepcopy(self.fixture.catalog)
        remote["plugins"][0]["releases"][0]["wheel"]["sha256"] = "f" * 64
        installation.atomic_json(self.installer.directory / "catalog.json", remote)
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.installer.catalog()

    def refresh(self, catalog):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(catalog).encode())
        with patch.object(installation.urllib.request, "build_opener", return_value=opener):
            self.installer.refresh({})

    def test_refresh_extends_prior_remote_releases_but_release_preview_is_bundled_only(self):
        bundled = deepcopy(self.fixture.catalog)
        bundled["plugins"][0]["releases"] = []
        installation.atomic_json(self.root / "plugins/catalog.json", bundled)
        self.refresh(self.fixture.catalog)
        self.assertEqual(self.installer.catalog(), self.fixture.catalog)
        self.assertEqual(self.installer.catalog(bundled), bundled)
        self.refresh(bundled)
        self.assertEqual(self.installer.catalog(), self.fixture.catalog)

    def test_refresh_cannot_rewrite_cached_only_release_or_identity(self):
        installation.atomic_json(self.root / "plugins/catalog.json", {"schema_version": 1, "plugins": []})
        self.refresh(self.fixture.catalog)
        cache = self.installer.directory / "catalog.json"
        original = cache.read_bytes()
        changed = deepcopy(self.fixture.plugin)
        changed["releases"][0]["wheel"]["sha256"] = "e" * 64
        renamed = {**self.fixture.plugin, "distribution": "another", "releases": []}
        for plugin, reason in [(renamed, "identity"), (changed, "immutable")]:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(packages.PackageError, reason):
                    self.refresh({"schema_version": 1, "plugins": [plugin]})
                self.assertEqual(cache.read_bytes(), original)

    def test_refresh_cannot_publish_a_cache_larger_than_the_reader_accepts(self):
        self.refresh(self.fixture.catalog)
        cache = self.installer.directory / "catalog.json"
        original = cache.read_bytes()
        new = {**self.fixture.plugin, "id": "another", "distribution": "yt-another", "releases": []}
        with patch.object(packages, "MAX_JSON_BYTES", len(original)):
            with self.assertRaisesRegex(ValueError, "size limit"):
                self.refresh({"schema_version": 1, "plugins": [new]})
            self.assertEqual(cache.read_bytes(), original)
            self.assertEqual(self.installer.catalog(), self.fixture.catalog)

    def test_refresh_failure_and_maintenance_race_preserve_active_catalog(self):
        self.refresh(self.fixture.catalog)
        cache = self.installer.directory / "catalog.json"
        original = cache.read_bytes()

        def start_during_download(*args, **kwargs):
            self.installer.begin(self.payload)
            return io.BytesIO(json.dumps(self.fixture.catalog).encode())

        for response, message in (
            (io.BytesIO(b"invalid"), "unchanged"),
            (io.BytesIO(b" " * (packages.MAX_JSON_BYTES + 1)), "unchanged"),
            (TimeoutError("private detail"), "unchanged"),
            (start_during_download, "active maintenance"),
        ):
            with self.subTest(message=message), patch.object(installation.urllib.request, "build_opener") as build:
                opener = build.return_value
                if isinstance(response, io.BytesIO):
                    opener.open.return_value = response
                else:
                    opener.open.side_effect = response
                handler = self.handler({"action": "refresh"})
                handler._handle_package_post()
                self.assertEqual(handler.send_json.call_args.kwargs["status"], 409)
                self.assertIn(message, handler.send_json.call_args.args[0]["error"])
                self.assertEqual(cache.read_bytes(), original)
                with self.assertRaisesRegex(packages.PackageError, "redirect"):
                    build.call_args.args[0].redirect_request(None, None, 302, "", {}, "https://other.invalid/")

    def test_view_and_actions_reject_partial_and_duplicate_installed_identities(self):
        installed = {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}
        for inventory in (
            [{**installed, "id": "unlisted"}], [{**installed, "distribution": "yt-unlisted"}],
            [installed, installed],
        ):
            with self.subTest(inventory=inventory):
                self.inventory.return_value = inventory
                package = self.installer.view({}, [])["plugins"][0]
                self.assertIn("Conflicting", package["reason"])
                self.assertIsNone(package["installed"])
                for key in ("can_remove", "can_toggle", "can_install", "can_update"):
                    self.assertFalse(package[key])
                with self.assertRaisesRegex(packages.PackageError, "Conflicting"):
                    self.installer.begin({**self.payload, "action": "enable", "expected_version": "1.2.3"})
                self.launch.assert_not_called()

    def test_preparation_and_health_check_require_the_same_identity_as_admin(self):
        operation = self.prepared()
        for changed in ({"id": "other"}, {"distribution": "other-name"}):
            with self.subTest(changed=changed):
                self.inventory.return_value = [
                    {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False, **changed}
                ]
                with self.assertRaisesRegex(packages.PackageError, "Conflicting"):
                    packages.prepare(self.fixture.catalog, "example", "1.2.3", self.root / "delivery")
                for action in ("install", "remove"):
                    self.installer.transition(operation, "verifying", "ready", action=action, desired_enabled=False)
                    with patch.object(installation.urllib.request, "build_opener") as opener:
                        opener.return_value.open.return_value = io.BytesIO(b'{"plugins":[]}')
                        with self.assertRaisesRegex(packages.PackageError, "Conflicting"):
                            self.installer.verify(operation["id"], "http://test.invalid")
                        opener.assert_not_called()

    def test_refresh_uses_renamed_repository_and_preserves_release_records(self):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(self.fixture.catalog).encode())
        with patch.object(installation.urllib.request, "build_opener", return_value=opener):
            self.installer.refresh({})
        opener.open.assert_called_once_with(
            "https://raw.githubusercontent.com/bobfoss/YTLibrary/main/plugins/catalog.json",
            timeout=30,
        )
        self.assertEqual(self.installer.catalog(), self.fixture.catalog)
        self.assertEqual(
            packages.read_json(self.installer.directory / "catalog.json"), self.fixture.catalog,
        )

    def test_public_progress_does_not_expose_config_or_dependency_inventory(self):
        self.prepared()
        view = self.installer.view({"plugins": {}}, [])
        self.assertNotIn("previous_config", view["operation"])
        self.assertNotIn("plan", view["operation"])
        self.assertNotIn("environment", view["operation"])

    def handler(self, payload):
        handler = object.__new__(server.LibraryHandler)
        handler.plugin_installer = self.installer
        handler.config_data = {}
        handler.send_json = Mock()
        body = json.dumps(payload).encode()
        handler.rfile = io.BytesIO(body)
        handler.headers = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765",
                           "Content-Type": "application/json", "Content-Length": str(len(body)),
                           "X-YT-Library-Admin": "1", "X-YT-Library-Token": self.installer.token}
        return handler

    def test_api_requires_same_origin_nonce_and_bounded_body(self):
        for key, value in (("Origin", "http://evil.test"), ("X-YT-Library-Token", "bad"),
                           ("Sec-Fetch-Site", "cross-site"), ("Content-Length", "99999")):
            handler = self.handler(self.payload)
            handler.headers[key] = value
            handler._handle_package_post()
            self.assertIn(handler.send_json.call_args.kwargs["status"], (403, 409))
        self.launch.assert_not_called()
        handler = self.handler(self.payload)
        handler._handle_package_post()
        self.assertEqual(handler.send_json.call_args.kwargs["status"], 202)


if __name__ == "__main__":
    unittest.main()
