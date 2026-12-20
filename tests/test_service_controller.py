"""Run selected controller functions in a temporary root, never the operator entry point."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")


@unittest.skipUnless(PWSH, "Controller rehearsals require PowerShell 7")
class ControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = self.root / "yt_library.config.json"

    def run_controller(self, commands: str, *functions: str) -> dict:
        script = r"""
$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$serviceRuntimeScript = Join-Path $env:YTL_CHECKOUT "scripts/service_runtime.py"
$venvPython = $env:YTL_TEST_PYTHON
$configPath = Join-Path $PWD "yt_library.config.json"
$logDirectory = Join-Path $PWD "logs"
$controller = Join-Path $env:YTL_CHECKOUT "scripts/service.ps1"
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($controller, [ref]$null, [ref]$errors)
if ($errors.Count) { throw $errors[0] }
foreach ($name in $env:YTL_TEST_FUNCTIONS.Split(",")) {
    $node = $ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name}, $false)
    if (-not $node) { throw "Missing: $name" }
    . ([scriptblock]::Create($node.Extent.Text))
}
$serviceConfig = Get-ServiceConfiguration
"""
        result = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-Command", script + commands],
            cwd=self.root, capture_output=True, timeout=20, text=True, encoding="utf-8",
            env={**os.environ, "YTL_CHECKOUT": str(ROOT), "YTL_TEST_PYTHON": sys.executable,
                 "YTL_TEST_FUNCTIONS": ",".join(("Invoke-ServiceRuntime", "Get-ServiceConfiguration", *functions))},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_real_controller_target_is_read_only_and_uses_the_application_config(self) -> None:
        config = {"host": "::1", "port": 19993, "database": "space Ω/library.sqlite3", "youtube_cookies": "do-not-emit"}
        self.config.write_text(json.dumps(config), encoding="utf-8")
        expected = LibraryPaths.from_config(load_config(self.config))
        self.config.write_text(json.dumps(dict(config, proxy="invalid")), encoding="utf-8")
        self.assertEqual(self.run_controller("$serviceConfig | ConvertTo-Json -Compress"), {
            "BaseUrl": "http://[::1]:19993", "Port": 19993, "DatabasePath": str(expected.database),
            "LibraryId": expected.routing_id(),
        })
        self.assertEqual(list(self.root.iterdir()), [self.config])

    def test_stopped_queue_count_resolves_the_exact_database_including_uri_delimiters(self) -> None:
        folder = self.root / "space Ω"
        folder.mkdir()
        name = "a #1%20.sqlite3"
        self.config.write_text(json.dumps({"database": f"{folder.name}/{name}"}), encoding="utf-8")
        with closing(sqlite3.connect(folder / name)) as conn, conn:
            conn.execute("CREATE TABLE worker_queue(id INTEGER)")
            conn.execute("INSERT INTO worker_queue VALUES (1), (2)")
        output = self.run_controller(
            "[pscustomobject]@{Count=Get-PersistentQueueCount} | ConvertTo-Json -Compress",
            "Get-PersistentQueueCount",
        )
        self.assertEqual(output, {"Count": 2})
        self.assertEqual([item.name for item in folder.iterdir()], [name])
