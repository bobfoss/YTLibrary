"""Drive controller commands against a disposable checkout, with no service or installation."""

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.package_fixture import WheelFixture
from yt_library import plugin_installation as installation, plugin_packages as packages


class ControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fixture = WheelFixture(self.root)
        installation.atomic_json(self.root / "plugins/catalog.json", self.fixture.catalog)
        self.installer = installation.Installer(self.root)
        self.enterContext(patch.object(installation, "Installer", return_value=self.installer))
        self.enterContext(patch.object(self.installer, "supported", return_value=True))
        self.inventory = self.enterContext(patch.object(packages, "installed_inventory", return_value=[]))
        self.environment = self.enterContext(patch.object(packages, "environment_snapshot", return_value=[]))
        self.process = self.enterContext(patch.object(installation.subprocess, "run"))
        self.process.return_value.returncode = 0
        self.opener = self.enterContext(patch.object(installation.urllib.request, "build_opener")).return_value
        self.payload = {"action": "install", "plugin_id": "example", "version": "1.2.3", "expected_version": ""}
        self.installed = {"id": "example", "distribution": "yt-example", "version": "1.2.3", "protected": False}

    def begin(self, **changes) -> str:
        with patch.object(self.installer, "launch"):
            return self.installer.begin({**self.payload, **changes})["id"]

    def command(self, action: str, operation_id: str, *options: str, code: int = 0) -> str:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", ["plugin_installation.py", action, operation_id, *options]),
            redirect_stdout(out), redirect_stderr(err),
        ):
            self.assertEqual(installation.main(), code, err.getvalue())
        self.assertEqual(out.getvalue() if code else err.getvalue(), "")
        return (err if code else out).getvalue().strip()

    def test_stale_or_malformed_command_never_fails_a_different_operation(self) -> None:
        current = self.begin()
        before = self.installer.operation_path.read_bytes()
        for invalid, message in (("bad", "Invalid operation ID"), ("0" * 32, "no longer current")):
            for step in ("state", "prepare", "fail", "finish"):
                with self.subTest(step=step, invalid=invalid):
                    self.assertIn(message, self.command(step, invalid, code=1))
                    self.assertEqual(self.installer.operation_path.read_bytes(), before)
        self.assertEqual(self.command("state", current), "queued")

    def test_late_finish_cannot_turn_a_failed_operation_into_success(self) -> None:
        key = self.begin()
        self.command("fail", key)
        failed = self.installer.get(key)
        self.command("fail", key)
        self.assertEqual(self.installer.get(key), failed)
        self.assertIn("verification", self.command("finish", key, code=1))
        self.assertEqual(self.installer.get(key), failed)
        self.assertIn("already finished", self.command("prepare", key, code=1))
        self.assertEqual(self.installer.get(key), failed)

    def test_lost_verification_response_does_not_claim_packages_are_unchanged(self) -> None:
        self.inventory.return_value = [self.installed]
        key = self.begin(action="enable", expected_version="1.2.3")
        op = self.installer.get(key)
        self.installer.transition(op, "verifying", "applied", plugin=self.fixture.plugin, desired_enabled=True)
        self.opener.open.side_effect = TimeoutError("private connection details")
        self.assertEqual(self.command("verify", key, "--url", "http://test.invalid", code=1), "TimeoutError")
        stored = self.installer.get(key)
        self.assertEqual(stored["state"], "failed")
        self.assertIn("verification", stored["message"])
        self.assertNotIn("private", stored["message"])
        self.assertNotIn("packages not changed", stored["message"])

    def test_staged_plan_cannot_be_rebound_to_a_newer_environment(self) -> None:
        key = self.begin()
        self.environment.return_value = [{"name": "other", "version": "2.0"}]
        with patch.object(packages, "prepare", return_value={"environment": []}):
            self.assertIn("Environment changed", self.command("prepare", key, code=1))
        self.assertEqual(self.command("state", key), "failed")
        self.process.assert_not_called()

    def resolve(self, command, **kwargs):
        if "--dry-run" in command:
            wheel = Path(command[-1])
            self.assertEqual(wheel.read_bytes(), self.fixture.wheel.read_bytes())
            packages.write_json(Path(command[command.index("--report") + 1]), {
                "version": "1", "install": [{
                    "metadata": {"name": "yt-example", "version": "1.2.3"},
                    "download_info": {"url": wheel.as_uri(), "archive_info": {
                        "hashes": {"sha256": packages.sha256(wheel)}}},
                }],
            })
        else:
            self.assertEqual(command[:5], [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check"])
            self.assertEqual(command[5:-1], ["install", "--no-index", "--no-deps", "--only-binary=:all:",
                                            "--require-hashes", "-r"])
            self.assertEqual(kwargs["timeout"], 40)
            requirements = Path(command[-1])
            staged = requirements.parent / self.fixture.wheel.name
            self.assertEqual(requirements.read_text().strip(),
                             f"{staged.as_uri()} --hash=sha256:{packages.sha256(staged)}")
            self.inventory.return_value = [self.installed]
        return self.process.return_value

    def install(self, *, updating: bool) -> None:
        previous = WheelFixture(self.root, "1.0.0")
        self.fixture.plugin["releases"].append(previous.release)
        installation.atomic_json(self.root / "plugins/catalog.json", self.fixture.catalog)
        downloads = [io.BytesIO(self.fixture.wheel.read_bytes())]
        if updating:
            self.inventory.return_value = [{**self.installed, "version": previous.version}]
            downloads.insert(0, io.BytesIO(previous.wheel.read_bytes()))
            installation.atomic_json(self.root / "yt_library.config.json", {"plugins": {"example": {"enabled": True}}})
        self.opener.open.side_effect = downloads
        self.process.side_effect = self.resolve
        key = self.begin(action="update" if updating else "install", expected_version=previous.version if updating else "")
        with patch.object(packages, "installed_plugin_requirements", return_value=[]):
            self.command("prepare", key)
        staged = self.installer.get(key)
        self.assertEqual(staged["state"], "prepared")
        self.assertTrue(self.installer.maintenance())
        self.assertEqual(staged["rollback"], previous.release if updating else None)
        if updating:
            backup = self.installer.directory / staged["stage"] / previous.wheel.name
            self.assertEqual(backup.read_bytes(), previous.wheel.read_bytes())
        self.assertEqual(self.process.call_count, 1)
        self.command("arm", key)
        self.assertEqual(self.command("state", key), "armed")
        self.assertTrue(self.installer.bootstrap())
        self.assertFalse(self.installer.bootstrap())
        self.assertEqual(self.process.call_count, 2)
        self.assertEqual(self.command("state", key), "verifying")
        self.assertFalse(self.installer.maintenance())
        self.assertTrue(self.installer.busy())
        self.assertIs(self.installer.get(key)["desired_enabled"], updating)
        self.opener.open.side_effect = None
        self.opener.open.return_value = io.BytesIO(
            b'{"plugins":[{"id":"example","enabled":true,"state":"ready"}]}' if updating else b'{"plugins":[]}'
        )
        self.command("verify", key, "--url", "http://localhost:1/")
        self.command("finish", key)
        self.assertEqual(self.command("state", key), "succeeded")
        self.assertFalse(self.installer.busy())
        self.command("fail", key)
        self.assertEqual(self.command("state", key), "succeeded")

    def test_install_enters_verification_disabled_and_finishes_once(self) -> None:
        self.install(updating=False)

    def test_update_stages_prior_wheel_and_retains_activation(self) -> None:
        self.install(updating=True)

    def test_activation_rechecks_environment_at_arm_and_does_not_install(self) -> None:
        self.inventory.return_value = [self.installed]
        key = self.begin(action="enable", expected_version="1.2.3")
        with self.assertRaisesRegex(packages.PackageError, "not prepared"):
            self.installer.arm(key)
        self.command("prepare", key)
        self.command("prepare", key)
        self.assertIsNone(self.installer.get(key)["plan"])
        self.environment.return_value = [{"name": "changed", "version": "2.0"}]
        self.assertIn("Environment changed", self.command("arm", key, code=1))
        self.assertEqual(self.command("state", key), "failed")
        self.process.assert_not_called()
        self.opener.open.assert_not_called()

    def test_missing_rollback_prevents_download_and_unsafe_resume_is_rejected(self) -> None:
        self.inventory.return_value = [{**self.installed, "version": "0.9"}]
        key = self.begin(action="update", expected_version="0.9")
        self.assertIn("rollback wheel", self.command("prepare", key, code=1))
        self.assertEqual(self.command("state", key), "failed")
        self.assertFalse(self.installer.maintenance())
        key = self.begin(action="disable", expected_version="0.9")
        self.command("prepare", key)
        self.command("arm", key)
        with self.assertRaisesRegex(packages.PackageError, "Interrupted maintenance"):
            self.installer.prepare(key)
        self.assertEqual(self.command("state", key), "armed")
        self.opener.open.assert_not_called()
        self.process.assert_not_called()

    def test_failed_offline_pip_and_early_preparation_errors_are_bounded(self) -> None:
        self.process.return_value.returncode = 1
        with self.assertRaisesRegex(packages.PackageError, "Offline package"):
            self.installer.pip(["install", "--no-index", "synthetic.whl"])
        key = self.begin()
        self.opener.open.side_effect = OSError("do not include connection details")
        self.assertEqual(self.command("prepare", key, code=1), "OSError")
        record = self.installer.get(key)
        self.assertEqual(record["state"], "failed")
        self.assertNotIn("connection details", record["message"])

    def test_operation_launch_is_detached_and_logs_to_the_operation_directory(self) -> None:
        with patch.object(installation.shutil, "which", return_value=None):
            with self.assertRaisesRegex(packages.PackageError, "PowerShell"):
                self.installer.begin(self.payload)
        self.assertFalse(self.installer.busy())
        with (
            patch.object(installation.shutil, "which", return_value="pwsh"),
            patch.object(installation.subprocess, "CREATE_NO_WINDOW", 8, create=True),
            patch.object(installation.subprocess, "CREATE_NEW_PROCESS_GROUP", 16, create=True),
            patch.object(installation.subprocess, "Popen") as spawn,
        ):
            op = self.installer.begin(self.payload)
        command, = spawn.call_args.args
        self.assertEqual(command, ["pwsh", "-NoProfile", "-File", str(self.root / "scripts/service.ps1"),
                                  "plugin", "-OperationId", op["id"], "-TimeoutSeconds", "300", "-Json"])
        options = spawn.call_args.kwargs
        self.assertEqual(options["cwd"], self.root)
        self.assertEqual(options["creationflags"], 24)
        self.assertIs(options["stderr"], options["stdout"])
        self.assertEqual(Path(options["stdout"].name), self.installer.directory / op["id"] / "controller.log")
        self.assertTrue(options["stdout"].closed)

    def test_controller_entry_points_report_the_same_durable_state(self) -> None:
        key = self.begin()
        script = packages.ROOT / "scripts/plugin_installation.py"
        for entry in (script, packages.ROOT / "yt_library/plugin_installation.py"):
            with (
                self.subTest(entry=entry),
                patch.object(sys, "argv", [str(entry), "state", key]),
                patch.object(sys, "path", list(sys.path)),
                patch.object(packages, "ROOT", self.root),
                redirect_stdout(io.StringIO()) as out,
                self.assertRaises(SystemExit) as result,
            ):
                if entry == script:
                    runpy.run_path(str(script), run_name="__main__")
                else:
                    with patch.dict(sys.modules):
                        sys.modules.pop("yt_library.plugin_installation", None)
                        runpy.run_module("yt_library.plugin_installation", run_name="__main__")
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(out.getvalue(), "queued\n")

    def test_importing_the_controller_shim_does_not_execute_commands(self) -> None:
        with patch.object(sys, "path", list(sys.path)), patch.object(installation, "main") as entry:
            runpy.run_path(str(packages.ROOT / "scripts/plugin_installation.py"))
        entry.assert_not_called()

    def test_replacement_operation_is_not_failed_by_an_older_command(self) -> None:
        key = self.begin()

        def replace_operation(*args) -> None:
            self.installer.transition(self.installer.get(key), "failed", "old")
            self.begin()
            raise packages.PackageError("Operation is no longer current")

        with patch.object(self.installer, "prepare", side_effect=replace_operation):
            self.assertIn("no longer current", self.command("prepare", key, code=1))
        current = self.installer.operation()
        self.assertNotEqual(current["id"], key)
        self.assertEqual(current["state"], "queued")
