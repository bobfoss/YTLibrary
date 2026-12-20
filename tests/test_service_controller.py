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
$queueIntentPath = Join-Path $logDirectory "service-queue-intent.json"
$recoveryStatePath = Join-Path $logDirectory "service-recovery.json"
$TimeoutSeconds = 5
function Write-ControlLog {}
$controller = Join-Path $env:YTL_CHECKOUT "scripts/service.ps1"
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($controller, [ref]$null, [ref]$errors)
if ($errors.Count) { throw $errors[0] }
foreach ($name in $env:YTL_TEST_FUNCTIONS.Split(",")) {
    if ($name -eq "Set-QueueIntent") {
        $runtimeScript = $serviceRuntimeScript
        $installer = Join-Path $env:YTL_CHECKOUT "scripts/windows-service.ps1"
        $ast = [System.Management.Automation.Language.Parser]::ParseFile($installer, [ref]$null, [ref]$errors)
        if ($errors.Count) { throw $errors[0] }
    }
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

    def run_recovery(self, commands: str, *extra: str) -> dict:
        return self.run_controller(
            r"""
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$service = [pscustomobject]@{ libraryId=$serviceConfig.LibraryId; pid=31; status="running" }
$current = [pscustomobject]@{
    service=$service; workerQueueRunning=$false; workerQueueStopping=$false; workerQueueCount=2
}
function Read-ServiceStatus { return $current }
function Invoke-RestMethod { throw "Unexpected HTTP call" }
""" + commands,
            "Get-ObjectValue", "Test-LibraryRecord", "Test-QueueRequest", "Test-RestartQueue", "Get-QueuePlan",
            "Get-ServiceQueueIntent", "Set-ServiceQueueIntent", "Get-ServiceHeaders", "Assert-ServiceTarget",
            "Get-ServiceStatus", "Get-RecoveryState", "Write-RecoveryState", "New-RestartRecoveryState",
            "Clear-RecoveryState", "Update-RecoveryState", "Complete-Recovery", "Resume-Queue",
            "Wait-ForCondition", "Stop-QueueIfRunning", *extra,
        )

    def test_real_controller_target_is_read_only_and_uses_the_application_config(self) -> None:
        config = {"host": "::1", "port": 19993, "database": "space Ω/library.sqlite3", "youtube_cookies": "do-not-emit"}
        self.config.write_text(json.dumps(config), encoding="utf-8")
        expected = LibraryPaths.from_config(load_config(self.config))
        self.config.write_text(json.dumps(dict(config, proxy="invalid")), encoding="utf-8")
        self.assertEqual(self.run_controller("$serviceConfig | ConvertTo-Json -Compress"), {
            "BaseUrl": "http://[::1]:19993", "Port": 19993, "DatabasePath": str(expected.database),
            "LibraryId": expected.routing_id(),
            "LibraryHeader": "X-YT-Library-Id", "BoundQueueStart": "/api/admin/queue/start-bound",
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


    def test_resume_requires_matching_identity_and_a_boolean_in_both_records(self) -> None:
        result = self.run_recovery(r"""
$state = New-RestartRecoveryState 31 $true 2
$valid = (Get-QueuePlan $current (Get-RecoveryState)).Pending
Set-ServiceQueueIntent $true "probe"
$durable = Get-ServiceQueueIntent
$old = $serviceConfig.LibraryId
'{"database":"cobalt.db"}' | Set-Content -LiteralPath $configPath
$serviceConfig = Get-ServiceConfiguration
$current.service.libraryId = $serviceConfig.LibraryId
$changed = Get-QueuePlan $current (Get-RecoveryState)
$foreignRequested = Get-ServiceQueueIntent
$other = Complete-Recovery $state $current
$kept = (Get-RecoveryState).libraryId -ceq $old
$bad = @(
    [pscustomobject]@{ queueShouldRun=$true; queueWasRunning=$true },
    [pscustomobject]@{ libraryId=$serviceConfig.LibraryId; queueShouldRun="false"; queueWasRunning="true" },
    [pscustomobject]@{ libraryId=$serviceConfig.LibraryId; queueShouldRun=1; queueWasRunning=1 }
)
$invalid = foreach ($item in $bad) {
    $item | ConvertTo-Json | Set-Content -LiteralPath $queueIntentPath
    (Get-QueuePlan $current $item).ShouldRun
}
$current.workerQueueRunning = $true
$bound = Get-QueuePlan $current $null
$current.service = [pscustomobject]@{pid=31}
$legacy = Get-QueuePlan (Get-ServiceStatus -AllowLegacy) $null
[pscustomobject]@{
    recovery=$valid; durable=$durable; pending=$changed.Pending; resumed=$other.QueueResumed
    kept=$kept; invalid=$invalid; bound=$bound.ShouldRun; legacy=$legacy.ShouldRun; observed=$legacy.Running
    foreign=$foreignRequested
} | ConvertTo-Json -Compress
""")
        self.assertEqual(result, {
            "recovery": True, "durable": True, "pending": False, "resumed": False, "kept": True, "foreign": False,
            "invalid": [False, False, False], "bound": True, "legacy": False, "observed": True,
        })


    def test_controller_drains_and_resumes_once_with_identity_and_no_hold_override(self) -> None:
        result = self.run_recovery(r"""
$requests = [System.Collections.Generic.List[string]]::new()
function Invoke-RestMethod {
    param($Uri, $Headers, $Method, $Body, $ContentType)
    if ($Headers["X-YT-Library-Id"] -cne $serviceConfig.LibraryId -or $Method -ne "POST" -or $Body) {
        throw "Incorrect request binding"
    }
    $requests.Add($Uri)
    $current.workerQueueRunning = $Uri.EndsWith("/queue/start-bound")
    return [pscustomobject]@{service=$service; dispatcher=[pscustomobject]@{message="started"; started=$true}}
}
$current.workerQueueRunning = $true
$state = New-RestartRecoveryState 31 (Get-QueuePlan $current $null).ShouldRun 2
Stop-QueueIfRunning $current
$paused = -not (Get-ServiceQueueIntent)
$done = Complete-Recovery (Get-RecoveryState) $current
$again = Complete-Recovery $null $current
function Get-PersistentQueueCount { return 2 }
$offline = Get-QueuePlan $null $null
$current.workerQueueRunning = $false
$afterStart = Complete-Recovery $null $current -OfflinePlan $offline
[pscustomobject]@{
    paused=$paused; resumed=$done.QueueResumed; repeated=$again.QueueResumed; requests=$requests
    afterStart=$afterStart.QueueResumed
    intent=Get-ServiceQueueIntent; complete=$null -eq (Get-RecoveryState)
} | ConvertTo-Json -Compress
""")
        self.assertEqual(result, {
            "paused": True, "resumed": True, "repeated": False, "intent": True, "complete": True,
            "afterStart": True,
            "requests": [
                "http://127.0.0.1:8765/api/admin/queue/stop",
                "http://127.0.0.1:8765/api/admin/queue/start-bound",
                "http://127.0.0.1:8765/api/admin/queue/start-bound",
            ],
        })


    def test_wrong_listener_or_response_does_not_complete_recovery_and_hold_remains_pending(self) -> None:
        result = self.run_recovery(r"""
$state = New-RestartRecoveryState 31 $true 2
$foreign = [pscustomobject]@{libraryId="another"; pid=32}
$current.service = $foreign
$wrong = try { Get-ServiceStatus -AllowLegacy } catch { $_.Exception.Message }
$stale = try { Complete-Recovery $state $current } catch { $_.Exception.Message }
$current.service = $service
$reply = $foreign
function Invoke-RestMethod {
    return [pscustomobject]@{service=$reply; dispatcher=[pscustomobject]@{message="hold"; blocked=$true}}
}
$raced = try { Complete-Recovery $state $current } catch { $_.Exception.Message }
$missing = -not (Get-ServiceQueueIntent)
$reply = $service
$held = try { Complete-Recovery $state $current } catch { $_.Exception.Message }
[pscustomobject]@{
    wrong=$wrong; stale=$stale; raced=$raced; missing=$missing; held=$held; intent=Get-ServiceQueueIntent
    stage=(Get-RecoveryState).stage
} | ConvertTo-Json -Compress
""")
        for phase in ("wrong", "stale", "raced"):
            self.assertIn("Cannot verify the selected library", result[phase])
        self.assertIn("resume was blocked: hold", result["held"])
        self.assertTrue(result["missing"] and result["intent"])
        self.assertEqual(result["stage"], "queue_resume_pending")

    def test_installer_carries_forward_the_original_binding_even_if_config_changes(self) -> None:
        result = self.run_recovery(r"""
$previous = [pscustomobject]@{ LibraryId=$serviceConfig.LibraryId; QueueShouldRun=$true }
'{"database":"other.db"}' | Set-Content -LiteralPath $configPath
$serviceConfig = Get-ServiceConfiguration
Set-QueueIntent $previous "fixture"
$state = Get-Content -LiteralPath $queueIntentPath -Raw | ConvertFrom-Json
[pscustomobject]@{
    retained=$state.libraryId -ceq $previous.LibraryId; saved=$state.queueShouldRun; current=Get-ServiceQueueIntent
} | ConvertTo-Json -Compress
""", "Set-QueueIntent")
        self.assertEqual(result, {"retained": True, "saved": True, "current": False})


    def test_current_pause_wins_over_old_running_intent_but_not_pending_recovery(self) -> None:
        result = self.run_recovery(r"""
Set-ServiceQueueIntent $true "prior-resume"
$paused = Get-QueuePlan $current $null
$completed = Complete-Recovery $null $current
$current.workerQueueStopping = $true
$draining = Get-QueuePlan $current $null
function Read-ServiceStatus {
    $current.workerQueueStopping = $false
    return $current
}
Stop-QueueIfRunning $current
$drained = -not $current.workerQueueStopping -and -not (Get-ServiceQueueIntent)
Set-ServiceQueueIntent $true "prior-resume"
$current | Add-Member -NotePropertyName proxyBlock -NotePropertyValue ([pscustomobject]@{blocked=$true})
$held = Get-QueuePlan $current $null
$current.proxyBlock.blocked = $false
$state = New-RestartRecoveryState 31 $true 2
$pending = Get-QueuePlan $current $state
function Get-PersistentQueueCount { return 2 }
$offline = Get-QueuePlan $null $null
$pausedRestart = Get-QueuePlan $null (New-RestartRecoveryState 31 $false 2)
[pscustomobject]@{
    paused=$paused.ShouldRun; draining=$draining.ShouldRun; held=$held.ShouldRun
    pending=$pending.ShouldRun; offline=$offline.ShouldRun
    pausedRestart=$pausedRestart.ShouldRun; drained=$drained; resumed=$completed.QueueResumed
} | ConvertTo-Json -Compress
""")
        self.assertEqual(result, {
            "paused": False, "draining": False, "held": True, "pending": True, "offline": True,
            "pausedRestart": False, "drained": True, "resumed": False,
        })
