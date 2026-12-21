"""Exercise construction and target selection without a network listener."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, closing, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import create_library
from tests.session_fixture import netscape_cookie
from tests.offline_service import OfflineService
from yt_library import cli, config as settings, core, plugin_installation, server, workers
from yt_library.application.paths import BOUND_QUEUE_START, LIBRARY_ID_HEADER, LibraryPaths
from yt_library.config import config_path, load_config, save_config


class ServiceEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config_file = create_library(self.root / "amber")
        self.enterContext(redirect_stdout(StringIO()))
        self.cli_pacing = self.enterContext(patch.object(cli, "configure_request_pacing"))
        self.server_pacing = self.enterContext(patch.object(server, "configure_request_pacing"))
        self.version = self.enterContext(patch.object(server.AdminVersion, "from_checkout"))
        self.http = self.enterContext(patch.object(server.http.server, "ThreadingHTTPServer"))
        self.scheduler = self.enterContext(patch.object(server, "UpdateScheduler")).return_value
        self.plugins = self.enterContext(patch.object(server, "PluginManager"))
        self.installer = plugin_installation.Installer(self.config_file.parent)
        self.enterContext(patch.object(settings, "DEFAULT_CONFIG_PATH", self.config_file))
        self.enterContext(patch.object(cli, "Installer", return_value=self.installer))
        self.enterContext(patch.object(
            self.installer, "supported", side_effect=lambda: self.installer.running_config_matches_controller,
        ))
        self.replacement = self.enterContext(patch.object(server, "launch_service_replacement"))

    def test_implicit_serve_shares_config_relative_paths_and_closes_on_interrupt(self) -> None:
        self.http.return_value.serve_forever.side_effect = KeyboardInterrupt
        self.assertEqual(cli.main(["--config", str(self.config_file)]), 0)
        address, _ = self.http.call_args.args
        self.assertEqual(address, ("127.0.0.1", 18765))
        paths, settings, manager = self.scheduler.start.call_args.args
        self.cli_pacing.assert_not_called()
        self.server_pacing.assert_called_once_with(settings)
        db, cookie, thumbs = paths.database, paths.youtube_cookies, paths.video_thumbnail_dir
        self.assertEqual((db, cookie, thumbs), tuple(
            config_path(settings, key) for key in ("database", "youtube_cookies", "video_thumbnail_dir")
        ))
        self.assertEqual(self.plugins.call_args.kwargs["my_activity_cookie_file"],
                         self.config_file.parent / "my_activity_cookies.txt")
        self.assertIs(manager, self.plugins.return_value)
        self.assertTrue(self.installer.running_config_matches_controller)
        self.scheduler.stop.assert_called_once()
        manager.shutdown.assert_called_once()
        self.http.return_value.server_close.assert_called_once()
        self.replacement.assert_not_called()

    def test_serve_binds_overrides_once_for_http_plugins_and_scheduler(self) -> None:
        db, cookie, thumbs, takeout = (self.root / name for name in ("other.db", "yt.txt", "images", "imports"))
        with patch.object(server, "LibraryHandler") as handler, patch.object(server.threading, "Thread") as thread:
            def run() -> None:
                self.version.assert_called_once_with(server.ROOT)
                self.http.call_args.args[1]()
                self.http.call_args.args[1]()
                for request in handler.call_args_list:
                    self.assertIs(request.kwargs["admin_version"], self.version.return_value)
                self.version.assert_called_once()
                options = handler.call_args.kwargs
                self.assertFalse(options["restart_pending"]())
                self.assertTrue(options["request_restart"]())
                self.assertTrue(options["restart_pending"]())
                self.assertFalse(options["request_restart"]())
                with patch.object(server.time, "sleep"):
                    thread.call_args.kwargs["target"]()
            self.http.return_value.serve_forever.side_effect = run
            cli.main(["--config", str(self.config_file), "serve", "--db", str(db), "--cookies", str(cookie),
                      "--video-thumbs", str(thumbs), "--takeout", str(takeout), "--port", "18768"])
        self.assertEqual(self.http.call_args.args[0], ("127.0.0.1", 18768))
        self.assertEqual(self.plugins.call_args.kwargs["db_path"], db)
        self.assertEqual(self.plugins.call_args.kwargs["youtube_cookie_file"], cookie)
        options = handler.call_args.kwargs
        runtime = options["runtime"]
        paths = runtime.paths
        self.assertIs(self.plugins.call_args.kwargs["youtube_account_identity"], runtime.youtube_account_identity)
        self.assertEqual(runtime.youtube_account_identity.cookie_file, cookie)
        self.assertIs(runtime.scheduler, self.scheduler)
        self.assertIs(runtime.plugin_manager, self.plugins.return_value)
        self.assertIs(self.scheduler.start.call_args.args[0], paths)
        self.assertEqual((paths.database, paths.youtube_cookies, paths.video_thumbnail_dir,
                          paths.takeout_dir), (db, cookie, thumbs, takeout))
        self.assertEqual(options["library_id"], paths.routing_id())
        self.assertIs(runtime.config_store.config, self.scheduler.start.call_args.args[1])
        self.assertFalse(self.installer.running_config_matches_controller)
        self.assertEqual(load_config(self.config_file)["database"], "yt_library.sqlite3")
        self.http.return_value.shutdown.assert_called_once()
        self.replacement.assert_called_once()

    def test_implicit_and_explicit_standard_launch_apply_before_loading_plugins(self) -> None:
        base = ["--config", str(self.config_file)]
        for argv in ([], ["serve"], base, [*base, "serve"],
                     [f"--config={self.config_file}", "serve", "--port", "18765",
                      "--db", str(self.config_file.parent / "yt_library.sqlite3")]):
            with self.subTest(argv=argv):
                self.installer.transition({
                    "id": "a" * 32, "plugin_id": "example", "plugin": {"name": "Example"},
                    "previous_config": {"enabled": True},
                }, "applying", "interrupted")
                config = load_config(self.config_file)
                config["plugins"] = {"example": {"enabled": True}}
                save_config(config)
                with patch.object(sys, "argv", ["yt_library_manager.py", *argv]), self.assertRaises(SystemExit) as exit:
                    runpy.run_module("yt_library_manager", run_name="__main__")
                self.assertEqual(exit.exception.code, 0)
                self.assertEqual(self.installer.operation()["state"], "failed")
                self.assertFalse(self.plugins.call_args.args[0]["plugins"]["example"]["enabled"])
                self.assertTrue(self.installer.running_config_matches_controller)

    def test_clean_interpreter_reaches_bootstrap_before_server_workers_or_plugins(self) -> None:
        script = """
import runpy
import sys
from unittest.mock import patch
from yt_library.plugin_installation import Installer

def check(self):
    for name in sys.modules:
        if name in ("yt_library.server", "yt_library.plugins") or name.startswith("yt_library.workers"):
            raise AssertionError(name)
    raise SystemExit(42)

with patch.object(Installer, "bootstrap", check):
    runpy.run_module("yt_library_manager", run_name="__main__")
"""
        result = subprocess.run(
            [sys.executable, "-c", script, "--config", str(self.config_file), "serve"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 42, result.stderr)

    def test_worker_package_can_be_imported_first_in_a_clean_process(self) -> None:
        script = """
import sys
from yt_library import workers
from yt_library.workers import (
    ClipWorker, LiveHistoryWorker, MetadataWorker, PlaceholderRecoveryWorker,
    PlaylistScanWorker, WorkerQueueDispatcher,
)

assert "yt_library.server" not in sys.modules
dispatcher = WorkerQueueDispatcher()
assert type(dispatcher) is workers.WorkerQueueDispatcher
assert not dispatcher.is_alive()
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_alternate_launch_cannot_consume_package_work(self) -> None:
        other = create_library(self.root / "cobalt", alternate=True)
        for state in ("armed", "applying"):
            self.installer.transition({"id": "a" * 32}, state, "untouched")
            before = [path.read_bytes() for path in (self.installer.operation_path, self.config_file, other)]
            for argv in (["--config", str(other)], ["--config", str(other), "serve"],
                         ["serve", "--host", "localhost"], ["serve", "--port", "12345"],
                         ["serve", "--db", "different.db"], ["serve", "--cookies", "other.txt"],
                         ["serve", "--video-thumbs", "other"], ["serve", "--takeout", "exports"]):
                with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "maintenance"):
                    cli.main(argv)
                self.assertFalse(self.installer.running_config_matches_controller)
            self.assertEqual([path.read_bytes() for path in (self.installer.operation_path, self.config_file, other)], before)
        self.http.assert_not_called()
        self.plugins.assert_not_called()

    def test_unsupported_interpreter_cannot_apply_pending_packages(self) -> None:
        self.installer.transition({"id": "a" * 32}, "armed", "pending")
        with patch.object(self.installer, "supported", return_value=False), self.assertRaisesRegex(SystemExit, "maintenance"):
            cli.main([])
        self.assertEqual(self.installer.operation()["state"], "armed")
        self.plugins.assert_not_called()

    def test_bind_failure_leaves_an_existing_library_untouched(self) -> None:
        database = self.config_file.parent / "yt_library.sqlite3"
        with closing(core.connect(database)) as observer:
            with observer:
                observer.execute("""
                    INSERT INTO metadata_worker_runs(run_id, status, started_at, message)
                    VALUES ('busy', 'running', '2026-07-14T12:00:00Z', 'Started')
                """)
                core.set_external_service_block(observer, "rate_limit", "example", "wait")
                core.enqueue_metadata_item(observer, video_id="example0001", manual=True)
            before = list(observer.iterdump())
            self.http.return_value.server_bind.side_effect = OSError("address in use")
            with (
                patch.object(server, "migrate_database", wraps=server.migrate_database) as migrate,
                self.assertRaisesRegex(OSError, "address in use"),
            ):
                cli.main(["--config", str(self.config_file), "serve"])
            self.assertEqual(before, list(observer.iterdump()))
        self.assertFalse(self.http.call_args.kwargs["bind_and_activate"])
        self.assertEqual(self.http.return_value.allow_reuse_address, os.name != "nt")
        self.http.return_value.server_activate.assert_not_called()
        self.http.return_value.server_close.assert_called_once()
        self.server_pacing.assert_not_called()
        migrate.assert_not_called()
        self.plugins.assert_not_called()
        self.scheduler.start.assert_not_called()
        self.replacement.assert_not_called()

    def test_activation_failure_closes_socket_before_worker_reconciliation(self) -> None:
        database = self.config_file.parent / "yt_library.sqlite3"
        with closing(core.connect(database)) as conn, conn:
            core.set_external_service_block(conn, "rate_limit", "example", "wait")
        self.http.return_value.server_activate.side_effect = OSError("listen failed")
        with (
            patch.object(server, "reconcile_worker_runs") as reconcile,
            self.assertRaisesRegex(OSError, "listen failed"),
        ):
            cli.main(["--config", str(self.config_file), "serve"])
        reconcile.assert_not_called()
        with closing(core.connect(database)) as conn:
            self.assertTrue(core.external_service_block(conn, "rate_limit")["blocked"])
        self.plugins.assert_not_called()
        self.scheduler.start.assert_not_called()
        self.http.return_value.server_close.assert_called_once()
        self.replacement.assert_not_called()

    def test_successful_listener_reconciles_only_its_own_runs_before_loading_plugins(self) -> None:
        other = create_library(self.root / "cobalt", alternate=True)
        first, second = (path.parent / "yt_library.sqlite3" for path in (self.config_file, other))
        for database in (first, second):
            with closing(core.connect(database)) as conn, conn:
                core.set_external_service_block(conn, "rate_limit", "example", "wait")
                core.set_external_service_block(conn, "youtube", "auth", "stopped")
                conn.execute("""
                    INSERT INTO metadata_worker_runs(run_id, status, started_at, message)
                    VALUES ('busy', 'running', '2026-07-14T12:00:00Z', 'Started')
                """)

        def load(*_args, **_kwargs):
            self.http.return_value.server_activate.assert_called_once()
            self.http.return_value.serve_forever.assert_not_called()
            for database in (first, second):
                with closing(core.connect(database)) as conn:
                    self.assertEqual(core.external_service_block(conn, "rate_limit")["blocked"], database == second)
                    self.assertTrue(core.external_service_block(conn, "youtube")["blocked"])
                    status = conn.execute("SELECT status FROM metadata_worker_runs").fetchone()[0]
                    self.assertEqual(status, "interrupted" if database == first else "running")
            return self.plugins.return_value

        self.plugins.side_effect = load
        cli.main(["--config", str(self.config_file), "serve"])
        self.plugins.assert_called_once()
        self.http.return_value.serve_forever.assert_called_once()
        self.http.return_value.server_close.assert_called_once()

    def test_scheduler_start_failure_closes_library_resources_before_socket(self) -> None:
        order = []
        self.scheduler.start.side_effect = RuntimeError("scheduler unavailable")
        self.scheduler.stop.side_effect = lambda: order.append("scheduler")
        self.plugins.return_value.shutdown.side_effect = lambda: order.append("plugins")
        self.http.return_value.server_close.side_effect = lambda: order.append("socket")
        with (
            patch.object(server.WorkerQueueDispatcher, "shutdown", side_effect=lambda: order.append("dispatcher")),
            self.assertRaisesRegex(RuntimeError, "scheduler unavailable"),
        ):
            cli.main(["--config", str(self.config_file), "serve"])
        self.assertEqual(order, ["scheduler", "dispatcher", "plugins", "socket"])
        self.http.return_value.serve_forever.assert_not_called()
        self.replacement.assert_not_called()

    def test_runtime_shutdown_failure_does_not_leak_a_listener(self) -> None:
        self.plugins.return_value.shutdown.side_effect = RuntimeError("shutdown failed")
        with self.assertRaisesRegex(RuntimeError, "shutdown failed"):
            cli.main(["--config", str(self.config_file), "serve"])
        self.http.return_value.server_close.assert_called_once()
        self.replacement.assert_not_called()

    def test_plugin_startup_failure_releases_listener_without_scheduling(self) -> None:
        self.plugins.side_effect = RuntimeError("plugin host could not start")
        with self.assertRaisesRegex(RuntimeError, "plugin host could not start"):
            cli.main(["--config", str(self.config_file), "serve"])
        self.scheduler.start.assert_not_called()
        self.http.return_value.serve_forever.assert_not_called()
        self.http.return_value.server_close.assert_called_once()
        self.replacement.assert_not_called()

    def test_schema_failure_does_not_start_a_listener_or_workers(self) -> None:
        with (
            patch.object(server, "clear_external_service_block", side_effect=sqlite3.OperationalError("broken")),
            self.assertRaisesRegex(SystemExit, "Database schema migration failed"),
        ):
            cli.main(["--config", str(self.config_file), "serve"])
        self.http.return_value.server_bind.assert_called_once()
        self.http.return_value.server_activate.assert_not_called()
        self.http.return_value.serve_forever.assert_not_called()
        self.http.return_value.server_close.assert_called_once()
        self.scheduler.start.assert_not_called()


class QueueTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.amber = OfflineService(create_library(self.root / "amber"))
        self.cobalt = OfflineService(create_library(self.root / "cobalt", alternate=True))
        self.addCleanup(self.amber.plugins.shutdown)
        self.addCleanup(self.cobalt.plugins.shutdown)
        self.enterContext(patch.object(cli, "configure_request_pacing"))
        self.enterContext(redirect_stdout(StringIO()))
        self.local = Mock()
        self.start = self.enterContext(patch.object(self.amber.dispatcher, "start",
                                                   return_value={"started": True}))
        self.http = self.enterContext(patch.object(cli, "HTTPConnection")).return_value
        self.connection = self.enterContext(closing(core.connect(self.amber.database)))

    def route(self, *targets: OfflineService) -> None:
        services = iter(targets)
        def reply():
            method, path = self.http.request.call_args.args
            return next(services).raw_request(path, method=method, **self.http.request.call_args.kwargs["headers"])
        self.http.getresponse.side_effect = reply

    def command(self, *args: str) -> int:
        with patch.object(workers, "WorkerQueueDispatcher", self.local):
            return cli.main(["--config", str(self.amber.paths.config_file), *args])

    def test_bound_start_requires_expected_library_and_never_resumes_holds(self) -> None:
        paths = self.amber.paths
        with self.amber.request("/api/admin/service/status") as response:
            status = json.load(response)["service"]
        self.assertEqual(status["libraryId"], paths.routing_id())
        self.assertNotIn(self.root.name, repr(status))
        self.assertNotIn(paths.youtube_cookies.name, repr(status))
        with self.amber.raw_request(BOUND_QUEUE_START, method="POST") as response:
            self.assertEqual(response.status, 409)
        headers = {LIBRARY_ID_HEADER: status["libraryId"]}
        with patch.object(server.LibraryHandler, "service_status", return_value={**status, "status": "restarting"}):
            with self.amber.request(BOUND_QUEUE_START, method="POST", **headers) as response:
                self.assertEqual(response.status, 409)
        self.start.assert_not_called()
        with self.amber.request(BOUND_QUEUE_START + "?resume_holds=1", method="POST", **headers) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response)["service"]["libraryId"], paths.routing_id())
        self.start.assert_called_once()
        self.assertNotIn("resume_holds", self.start.call_args.kwargs)

    def test_successful_commands_persist_invocation_relative_job_inputs(self) -> None:
        with chdir(self.root):
            for command, options, expected in (
                ("scan-hidden", ["--cookies", "session.txt"], {"cookie_file": "session.txt"}),
                ("recover-missing-thumbnails", ["--archivarix-cookies", "archive.txt", "--thumbs", "image files"],
                 {"cookie_file": "archive.txt", "thumbnail_dir": "image files"}),
            ):
                def consume(*args) -> dict:
                    with self.connection:
                        job, = core.worker_queue_rows(self.connection)
                        payload = json.loads(job["payload_json"])
                        for key, value in expected.items():
                            self.assertEqual(Path(payload[key]), self.root / value)
                        core.remove_worker_queue_entry(self.connection, job["queue_id"])
                    return {"started": True}
                self.start.side_effect = consume
                self.route(self.amber, self.amber)
                self.assertEqual(self.command(command, *options), 0)
        self.assertEqual(self.start.call_count, 2)
        self.local.assert_not_called()

    def test_both_commands_refuse_another_library_on_the_same_listener(self) -> None:
        for command in ("scan-hidden", "recover-missing-thumbnails"):
            self.route(self.cobalt)
            with self.assertRaisesRegex(SystemExit, "different library"):
                self.command(command)
        self.local.assert_not_called()
        self.start.assert_not_called()
        self.assertEqual([c.args[0] for c in self.http.request.call_args_list], ["GET", "GET"])
        self.assertEqual({row["worker_type"] for row in core.worker_queue_rows(self.connection)},
                         {"playlist", "placeholder"})
        self.assertEqual(core.admin_runtime_status(self.cobalt.database)["workerQueueCount"], 0)

    def test_explicit_alternate_database_dispatches_only_selected_rows_locally(self) -> None:
        runner = self.local.return_value
        runner.start.return_value = {"started": False, "message": "Fixture stopped."}
        with chdir(self.root), self.assertRaisesRegex(SystemExit, r"Fixture stopped\. Queued tasks were retained"):
            self.command("scan-hidden", "--db", "cobalt/yt_library.sqlite3", "--cookies", "explicit.txt")
        self.http.request.assert_not_called()
        self.start.assert_not_called()
        db, cookie, thumbs, settings = runner.start.call_args.args
        self.assertEqual(db, self.cobalt.database)
        self.assertEqual(config_path(settings, "database"), db)
        self.assertEqual(cookie, self.amber.paths.youtube_cookies)
        self.assertEqual(thumbs, self.amber.paths.video_thumbnail_dir)
        self.assertEqual(core.worker_queue_count(self.connection), 0)
        with closing(core.connect(self.cobalt.database)) as conn:
            row, = core.worker_queue_rows(conn)
            self.assertEqual(set(runner.start.call_args.kwargs["queue_ids"]), {row["queue_id"]})
            self.assertEqual(json.loads(row["payload_json"])["cookie_file"], str(self.root / "explicit.txt"))

    def test_identity_tracks_config_and_database_not_preferences_or_credentials(self) -> None:
        paths = self.amber.paths
        identifier = paths.routing_id()
        self.assertNotEqual(replace(paths, database=self.cobalt.database).routing_id(), identifier)
        self.assertNotEqual(replace(paths, config_file=self.cobalt.paths.config_file).routing_id(), identifier)
        alias = paths.database.parent / "takeout" / ".." / paths.database.name
        self.assertEqual(replace(paths, database=alias).routing_id(), identifier)
        with self.assertRaises(FrozenInstanceError):
            paths.database = self.cobalt.database
        self.amber.config_store.update(lambda settings: settings.update(page_size=50))
        reloaded = load_config(paths.config_file)
        self.assertEqual(reloaded["page_size"], 50)
        self.assertEqual(LibraryPaths.from_config(reloaded), paths)
        self.assertEqual(LibraryPaths.from_config(reloaded).routing_id(), identifier)
        self.assertNotIn(identifier, json.dumps(reloaded))

    def test_admin_rotates_the_bound_cookie_without_moving_or_persisting_the_override(self) -> None:
        default = self.amber.paths.youtube_cookies
        override = self.root / "session.txt"
        self.amber.paths = replace(self.amber.paths, youtube_cookies=override)
        before = self.amber.paths.routing_id()
        for value in (b"one", b"replacement"):
            content = netscape_cookie("youtube.com").replace(b"secret-value", value)
            with self.amber.request("/api/admin/cookies/youtube", method="POST", body=content,
                                    **{"Content-Type": "text/plain", "X-YT-Library-Admin": "1"}) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(json.load(response)["status"]["valid"])
            self.assertEqual(override.read_bytes(), content)
            self.assertFalse(default.exists())
            with self.amber.request("/api/admin/cookies/status") as response:
                self.assertTrue(json.load(response)["cookies"]["youtube"]["valid"])
            self.assertEqual(self.amber.paths.routing_id(), before)
        reloaded = load_config(self.amber.paths.config_file)
        self.assertEqual(config_path(reloaded, "youtube_cookies"), default)

    def test_worker_launch_pins_paths_but_observes_cookie_rotation(self) -> None:
        paths = self.amber.paths
        paths.youtube_cookies.write_bytes(b"first")
        live = self.amber.config
        live.update(archivarix_retry_attempts=7)
        dispatcher = workers.WorkerQueueDispatcher()
        with patch.object(workers.dispatcher.threading, "Thread") as thread:
            dispatcher.start(*paths.worker_args(live))
        _, db, cookie, thumbs, _, archive_cookie, archive_dir, *rest = thread.call_args.kwargs["args"]
        settings = rest[-2]
        live.update(self.cobalt.config)
        self.assertEqual((db, cookie, thumbs), (paths.database, paths.youtube_cookies, paths.video_thumbnail_dir))
        self.assertEqual((archive_cookie, archive_dir), (paths.archivarix_cookies, paths.archivarix_thumbnail_dir))
        self.assertEqual(settings["archivarix_retry_attempts"], 7)
        self.assertEqual(LibraryPaths.from_config(settings), paths)
        with patch.object(workers.diagnostics, "probe_youtube_authentication_ytdlp", side_effect=["old", "new"]) as check:
            self.assertEqual(dispatcher._diagnostics.probe(cookie), "old")
            self.assertEqual(dispatcher._diagnostics.probe(cookie), "old")
            paths.youtube_cookies.write_bytes(b"changed")
            self.assertEqual(dispatcher._diagnostics.probe(cookie), "new")
            self.assertEqual(check.call_count, 2)

    def test_listener_swaps_before_start_and_during_poll(self) -> None:
        self.route(self.amber, self.cobalt)
        with self.assertRaisesRegex(SystemExit, "HTTP 409"):
            self.command("scan-hidden")
        self.start.assert_not_called()
        self.route(self.amber, self.amber, self.cobalt)
        with self.assertRaisesRegex(SystemExit, "different library"):
            self.command("scan-hidden")
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.args[0], self.amber.database)
        self.local.assert_not_called()
        self.assertEqual(core.worker_queue_count(self.connection), 1)
        self.assertEqual(core.admin_runtime_status(self.cobalt.database)["workerQueueCount"], 0)

    def test_diagnostics_are_local_even_during_a_slow_probe(self) -> None:
        amber = self.amber.dispatcher
        cobalt = self.cobalt.dispatcher
        a, b = self.amber.paths.youtube_cookies, self.cobalt.paths.youtube_cookies
        a.write_bytes(b"first")
        b.write_bytes(b"other")
        entered, release = threading.Event(), threading.Event()

        def observe(cookie, proxy_url):
            if cookie == a:
                entered.set()
                self.assertTrue(release.wait(5))
                return "amber"
            return "cobalt"

        with (patch.object(workers.diagnostics, "probe_youtube_authentication_ytdlp", side_effect=observe) as check,
              ThreadPoolExecutor(max_workers=3) as pool):
            first = pool.submit(amber._diagnostics.probe, a)
            try:
                self.assertTrue(entered.wait(2))
                same = pool.submit(amber.history_worker._diagnostics.probe, a)
                second = pool.submit(cobalt._diagnostics.probe, b)
                self.assertEqual(second.result(timeout=2), "cobalt")
            finally:
                release.set()
            self.assertEqual((first.result(), same.result()), ("amber", "amber"))
            self.assertEqual(cobalt._diagnostics.probe(b), "cobalt")
            self.assertEqual(check.call_count, 2)

    def test_diagnostics_invalidate_on_rotation_proxy_and_expiry_without_shared_state(self) -> None:
        cookie = self.amber.paths.youtube_cookies
        cookie.write_bytes(b"first")
        stamp = cookie.stat()
        cache = self.amber.dispatcher._diagnostics
        with (
            patch.object(workers.diagnostics, "probe_youtube_authentication_ytdlp", side_effect=["old", "rotated", "proxy", "expired", "other"]) as check,
            patch.object(workers.diagnostics.time, "monotonic", return_value=1) as clock,
        ):
            self.assertEqual(cache.probe(cookie), "old")
            cookie.write_bytes(b"other")
            os.utime(cookie, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(cache.probe(cookie), "rotated")
            self.assertEqual(cache.probe(cookie, "proxy"), "proxy")
            clock.return_value = 300
            self.assertEqual(cache.probe(cookie, "proxy"), "proxy")
            clock.return_value = 301
            self.assertEqual(cache.probe(cookie, "proxy"), "expired")
            self.assertEqual(self.cobalt.dispatcher._diagnostics.probe(cookie, "proxy"), "other")
            self.assertNotIn("expired", cache.describe(core.YouTubeBotChallenge(), cookie, "proxy"))
            self.assertEqual(check.call_count, 5)
