"""Offline validation and entry-point contracts for plugin artifacts."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.package_fixture import WheelFixture
from yt_library import plugin_packages as packages


class CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fixture = WheelFixture(self.root)
        self.catalog = self.root / "catalog.json"
        packages.write_json(self.catalog, self.fixture.catalog)

    def test_rejects_missing_or_wrong_types_before_compatibility_checks(self) -> None:
        for location, field, value in (
            ("catalog", "schema_version", True), ("catalog", "plugins", "list"),
            ("catalog", "plugins", [False]), ("plugin", "id", "Example"), ("plugin", "name", ""),
            ("plugin", "distribution", "yt_example"), ("plugin", "repository_url", "bad"),
            ("plugin", "releases", {}), ("plugin", "releases", [1]),
            ("release", "version", None), ("release", "version", ["1.2.3"]),
            ("release", "version", ""), ("release", "version", 123),
            ("release", "browser_api_version", None), ("release", "required_host_features", {}),
            ("release", "dependencies", [1]), ("release", "dependencies", None),
            ("release", "wheel", {}), ("release", "source", None),
            ("wheel", "filename", "unrelated-1.2.3-py3-none-any.whl"),
            ("source", "filename", "example.zip"),
        ):
            with self.subTest(location=location, field=field, value=value):
                catalog = deepcopy(self.fixture.catalog)
                plugin = catalog["plugins"][0]
                release = plugin["releases"][0]
                target = {"catalog": catalog, "plugin": plugin, "release": release,
                          "wheel": release["wheel"], "source": release["source"]}[location]
                if value is None:
                    del target[field]
                else:
                    target[field] = value
                with self.assertRaises(ValueError):
                    packages.validate_catalog(catalog)

    def test_wheel_inspection_requires_one_matching_distribution_and_complete_declarations(self) -> None:
        fixture = self.fixture
        meta = "yt_example-1.2.3.dist-info/METADATA"
        entry = "yt_example-1.2.3.dist-info/entry_points.txt"
        manifest = "yt_example/ytl-plugin.json"
        for field, content, reason in (
            (meta, None, "exactly one distribution"),
            (meta, fixture.files[meta].replace(b"License-Expression:", b"Other:"), "license"),
            (meta, fixture.files[meta].replace(b"Requires-Python:", b"Other:"), "Requires-Python"),
            (entry, None, "entry point"), (entry, b"[unrelated]", "entry point"),
            (entry, b"not a declaration", "entry point"),
            (entry, b"[yt_library.plugins]\nexample = no_factory\n", "factory"),
            (manifest, None, "manifest"),
            (manifest, b"{}", "identity"),
            (manifest, json.dumps({**fixture.manifest, "config_template": []}).encode(), "config object"),
        ):
            with self.subTest(field=field, reason=reason), patch.dict(fixture.files):
                if content is None:
                    del fixture.files[field]
                else:
                    fixture.files[field] = content
                fixture.write_wheel()
                with self.assertRaisesRegex(packages.PackageError, reason):
                    packages.inspect_wheel(fixture.wheel)

    def test_artifact_and_json_limits_are_in_bytes(self) -> None:
        for key in ("MAX_WHEEL_BYTES", "MAX_EXPANDED_BYTES"):
            with self.subTest(limit=key), patch.object(packages, key, 5):
                with self.assertRaisesRegex(packages.PackageError, "size limit"):
                    packages.inspect_wheel(self.fixture.wheel)
        with patch.object(packages, "MAX_JSON_BYTES", 3):
            with self.assertRaisesRegex(packages.PackageError, "large"):
                packages.read_json(self.catalog)

    def test_release_and_host_must_agree_with_wheel_identity_and_platform(self) -> None:
        fixture = self.fixture
        with self.assertRaisesRegex(packages.PackageError, "identity"):
            packages.verify_release_wheel(fixture.wheel, {**fixture.plugin, "id": "other"}, fixture.release)
        with patch.object(packages, "sys_tags", return_value=[]):
            with self.assertRaisesRegex(packages.PackageError, "not compatible"):
                packages.verify_release_wheel(fixture.wheel, fixture.plugin, fixture.release)
            with self.assertRaisesRegex(packages.PackageError, "platform"):
                packages.prepare(fixture.catalog, "example", "1.2.3", self.root / "target")

    def test_inventory_distinguishes_remote_editables_and_legacy_locations(self) -> None:
        entry = SimpleNamespace(name="example", group=packages.ENTRY_GROUP)
        for direct, location, mode in (
            (None, self.root, "unknown"),
            (None, Path(sys.prefix) / "Lib", "package"),
            ({"dir_info": {"editable": True}, "url": "https://test.invalid/"}, self.root, "development"),
            ({"archive_info": {}}, self.root, "package"),
        ):
            with self.subTest(mode=mode):
                dist = SimpleNamespace(
                    metadata={"Name": "YT_Example"}, version="1.2.3", entry_points=[entry],
                    read_text=lambda _: json.dumps(direct) if direct else None,
                    locate_file=lambda _: location,
                )
                result, = packages.installed_inventory([dist, SimpleNamespace(entry_points=[])])
                self.assertEqual((result["distribution"], result["mode"]), ("yt-example", mode))
                self.assertEqual(result["protected"], mode != "package")
                self.assertNotIn("test.invalid", result["source"])

    def cli(self, *args: str | Path, module: str | None = None, code: int = 0) -> str:
        script = packages.ROOT / "scripts/plugin_packages.py"
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "path", list(sys.path)),
            patch.object(sys, "argv", [str(script), *map(str, args)]),
            patch.object(packages, "ROOT", self.root),
            redirect_stdout(out), redirect_stderr(err),
            self.assertRaises(SystemExit) as result,
        ):
            if module:
                with patch.dict(sys.modules):
                    sys.modules.pop(module, None)
                    runpy.run_module(module, run_name="__main__")
            else:
                runpy.run_path(str(script), run_name="__main__")
        self.assertEqual(result.exception.code, code, err.getvalue())
        self.assertEqual(out.getvalue() if code else err.getvalue(), "")
        return (err if code else out).getvalue()

    def test_script_and_module_accept_the_same_catalog_and_do_not_autorun_on_import(self) -> None:
        for module in (None, "yt_library.plugin_packages"):
            self.assertEqual(json.loads(self.cli("catalog", "--catalog", self.catalog, module=module)),
                             self.fixture.catalog)
        with patch.object(sys, "path", list(sys.path)), patch.object(packages, "main") as main:
            runpy.run_path(str(packages.ROOT / "scripts/plugin_packages.py"))
        main.assert_not_called()

    def test_cli_reports_inventory_inspection_and_invalid_wheel_without_traceback(self) -> None:
        with patch.object(packages, "installed_inventory", return_value=[{"id": "other"}]):
            self.assertEqual(json.loads(self.cli("inventory")), [{"id": "other"}])
        self.assertEqual(json.loads(self.cli("inspect", self.fixture.wheel))["id"], "example")
        self.fixture.files["yt_example-1.2.3.dist-info/entry_points.txt"] = b"not a declaration"
        self.fixture.write_wheel()
        error = self.cli("inspect", self.fixture.wheel, code=1)
        self.assertIn("entry point", error)
        self.assertNotIn("Traceback", error)
        self.assertNotIn("not a declaration", error)

    def test_smoke_entry_point_inspects_before_temporary_install_and_isolates_probe(self) -> None:
        script = packages.ROOT / "scripts/smoke_plugin_wheel.py"
        with patch.object(sys, "path", list(sys.path)), patch.object(packages.subprocess, "run") as run:
            runpy.run_path(str(script))
            run.assert_not_called()
            with patch.object(sys, "argv", [str(script), str(self.fixture.wheel)]), self.assertRaises(SystemExit) as result:
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(result.exception.code, 0)
            install, probe = run.call_args_list
            install_args = install.args[0]
            self.assertEqual(install_args[1:9], ["-m", "pip", "--isolated", "install", "--quiet",
                                                 "--no-index", "--no-deps", "--target"])
            self.assertEqual(install_args[-1], str(self.fixture.wheel))
            self.assertEqual(probe.args[0][1:4], ["-I", "-B", "-c"])
            self.assertEqual(install_args[-2], probe.args[0][-3])
            target, data = map(Path, probe.args[0][-3:-1])
            self.assertEqual(target.parent, data.parent)
            self.assertNotEqual(target, data)
            self.assertFalse(data.parent.exists())
            self.fixture.files.pop("yt_example/ytl-plugin.json")
            self.fixture.write_wheel()
            with patch.object(sys, "argv", [str(script), str(self.fixture.wheel)]), self.assertRaises(packages.PackageError):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(run.call_count, 2)

    def test_prepare_cli_observes_config_and_uses_requested_local_wheel(self) -> None:
        packages.write_json(self.root / "yt_library.config.json", {"use_proxy": False})
        destination = self.root / "ready"
        with patch.object(packages, "prepare", return_value={"state": "prepared_not_installed"}) as stage:
            plan = json.loads(self.cli("prepare", "example", "1.2.3", "--catalog", self.catalog,
                                       "--destination", destination, "--local-wheel", self.fixture.wheel))
        stage.assert_called_once_with(self.fixture.catalog, "example", "1.2.3", destination,
                                      local_wheel=self.fixture.wheel, proxy="")
        self.assertEqual(plan["state"], "prepared_not_installed")
        self.assertFalse(destination.exists())


class StagingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fixture = WheelFixture(self.root)
        self.target = self.root / "ready"
        self.inventory = self.enterContext(patch.object(packages, "installed_inventory", return_value=[]))
        self.enterContext(patch.object(packages, "installed_plugin_requirements", return_value=[]))
        self.enterContext(patch.object(packages, "environment_snapshot",
                                       return_value=[{"name": "pinned", "version": "1.0"}]))
        self.build_opener = self.enterContext(patch.object(packages.urllib.request, "build_opener"))
        self.opener = self.build_opener.return_value
        self.process = self.enterContext(patch.object(packages.subprocess, "run", side_effect=self.resolve))
        self.url = "https://files.pythonhosted.org/example_dependency-2.0-py3-none-any.whl"
        self.dependency = self.entry("example-dependency", "2.0", self.url)
        self.plugin = self.entry("yt-example", self.fixture.version, self.fixture.wheel.as_uri())
        self.report = {"version": "1", "install": [self.plugin, self.dependency]}

    def entry(self, name: str, version: str, url: str) -> dict:
        return {
            "metadata": {"name": name, "version": version},
            "download_info": {"url": url, "archive_info": {"hashes": {"sha256": packages.sha256(self.fixture.wheel)}}},
        }

    def resolve(self, command, **kwargs):
        self.assertIn("--dry-run", command)
        packages.write_json(Path(command[command.index("--report") + 1]), self.report)
        return SimpleNamespace(returncode=0)

    def stage(self, plugin_id: str = "example", *, download: bool = True) -> dict:
        return packages.prepare(self.fixture.catalog, plugin_id, self.fixture.version, self.target,
                                local_wheel=self.fixture.wheel, stage_dependencies=download)

    def test_unknown_plugin_and_same_version_never_start_resolution(self) -> None:
        with self.assertRaisesRegex(packages.PackageError, "Unknown"):
            self.stage("missing")
        self.inventory.return_value = [{"id": "example", "distribution": "yt-example",
                                        "version": "1.2.3", "protected": False}]
        with self.assertRaisesRegex(packages.PackageError, "newer"):
            self.stage()
        self.process.assert_not_called()
        self.opener.open.assert_not_called()

    def test_bad_reports_leave_no_plan_or_ready_directory(self) -> None:
        for report, reason in (
            (None, "report"), ({"version": "2"}, "report"), ({"version": "1", "install": 4}, "plan"),
            ({"version": "1", "install": []}, "exact selected"),
            ({"version": "1", "install": [self.plugin, self.plugin]}, "exact selected"),
            ({"version": "1", "install": [{}]}, "plan"),
            ({"version": "1", "install": [None]}, "plan"),
            ({"version": "1", "install": [{"metadata": {"name": "example"}}]}, "plan"),
            ({"version": "1", "install": [self.entry("invalid", "", self.url)]}, "fields"),
            ({"version": "1", "install": [self.entry("yt-example", "1.2.3",
                self.fixture.wheel.as_uri().replace("py3-none", "py2.py3-none"))]}, "exact selected"),
        ):
            with self.subTest(reason=reason):
                self.report = report
                with self.assertRaisesRegex(packages.PackageError, reason):
                    self.stage()
                self.assertFalse(self.target.exists())
                self.assertFalse(list(self.root.glob(".ytl-prepare-*")))
        self.opener.open.assert_not_called()

    def test_malformed_dependencies_fail_before_download(self) -> None:
        for item, reason in (
            (self.entry("pinned", "2", self.url), "installed package"),
            (self.entry("bad", "1", self.url + ".gz"), "hashed wheels"),
            (self.entry("bad", "1", "https://example.invalid/bad.whl"), "PyPI"),
            (self.entry("bad", "1", self.url.replace("example_", "%2F")), "filename"),
            (self.entry("wrong-identity", "2.0", self.url), "mismatch"),
            (self.entry("example-dependency", "1.0", self.url), "mismatch"),
        ):
            for download in (False, True):
                with self.subTest(reason=reason, download=download):
                    self.report["install"] = [self.plugin, item]
                    with self.assertRaisesRegex(packages.PackageError, reason):
                        self.stage(download=download)
                    self.assertFalse(self.target.exists())
        self.opener.open.assert_not_called()

    def test_valid_plan_stages_only_when_requested_and_never_persists_download_urls(self) -> None:
        plan = self.stage(download=False)
        self.opener.open.assert_not_called()
        self.assertFalse(plan["dependencies_staged"])
        self.assertNotIn("filename", plan["dependency_plan"][1])
        self.assertNotIn(self.url, json.dumps(plan))
        self.target = self.root / "staged"
        self.opener.open.return_value = io.BytesIO(self.fixture.wheel.read_bytes())
        staged = self.stage()
        self.opener.open.assert_called_once_with(self.url, timeout=30)
        self.assertTrue(staged["dependencies_staged"])
        self.assertNotIn(self.url, json.dumps(staged))
        self.assertEqual(packages.read_json(self.target / "plan.json"), staged)
        self.assertEqual([item["distribution"] for item in staged["dependency_plan"]],
                         ["yt-example", "example-dependency"])
        for item in staged["dependency_plan"]:
            self.assertEqual(packages.sha256(self.target / item["filename"]), item["sha256"])
            basename = item.pop("filename")
            self.assertTrue(basename.endswith(".whl"))
        self.assertEqual(plan["dependency_plan"], staged["dependency_plan"])
        with self.assertRaisesRegex(packages.PackageError, "redirect"):
            self.build_opener.call_args.args[0].redirect_request(None, None, 302, "", {}, self.url)

    def test_invalid_or_incomplete_resolution_starts_no_download(self) -> None:
        for entries in ([self.dependency], [self.dependency, self.plugin, self.plugin],
                        [self.plugin, self.dependency, self.entry("other", "1", self.url)]):
            with self.subTest(count=len(entries)):
                self.report["install"] = entries
                self.opener.open.return_value = io.BytesIO(self.fixture.wheel.read_bytes())
                with self.assertRaises(packages.PackageError):
                    self.stage()
                self.opener.open.assert_not_called()
                self.assertFalse(self.target.exists())

    def test_duplicate_dependency_is_rejected_consistently_before_staging(self) -> None:
        self.report["install"].append(self.dependency)
        for download in (True, False):
            with self.subTest(download=download):
                self.opener.open.return_value = io.BytesIO(self.fixture.wheel.read_bytes())
                with self.assertRaisesRegex(packages.PackageError, "Duplicate dependency"):
                    self.stage(download=download)
                self.assertFalse(self.target.exists())
                self.opener.open.assert_not_called()

    def test_corrupt_or_oversize_dependencies_leave_no_ready_output(self) -> None:
        for body, reason in ((b"truncated", "SHA-256"), (self.fixture.wheel.read_bytes() + b"extra", "size limit")):
            with self.subTest(reason=reason), patch.object(packages, "MAX_WHEEL_BYTES", self.fixture.wheel.stat().st_size):
                self.opener.open.return_value = io.BytesIO(body)
                with self.assertRaisesRegex(packages.PackageError, reason):
                    self.stage()
                self.assertFalse(self.target.exists())
                self.assertFalse(list(self.root.glob(".ytl-prepare-*")))

    def test_release_redirect_and_size_check_use_catalog_artifact(self) -> None:
        release = self.fixture.release["wheel"]
        request = packages.urllib.request.Request(release["url"])
        approved = "https://release-assets.githubusercontent.com/asset"
        redirected = packages._ReleaseRedirects().redirect_request(request, None, 302, "Found", {}, approved)
        self.assertEqual(redirected.full_url, approved)
        self.opener.open.return_value = io.BytesIO(self.fixture.wheel.read_bytes() + b"oversize")
        with self.assertRaisesRegex(packages.PackageError, "exceeded"):
            packages.prepare(self.fixture.catalog, "example", "1.2.3", self.target)
        self.process.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob(".ytl-prepare-*")))
