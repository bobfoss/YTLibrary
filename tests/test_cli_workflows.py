"""Exercise real queue rows and CLI polling with the service and worker edges replaced."""

import argparse
from contextlib import closing, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from tests.library_fixture import PLAYLIST, VIDEO, create_library
from yt_library import cli, core
from yt_library.config import config_path, load_config
from yt_library.worker_runs import WorkerRunRecorder
from yt_library.youtube_data_api import YouTubeAccountSnapshot, YouTubeDataApiError


class BatchTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = load_config(create_library(root / "library"))
        self.db = config_path(self.cfg, "database")
        self.args = argparse.Namespace(db=str(self.db), config_data=self.cfg)
        self.conn = self.enterContext(closing(core.connect(self.db)))
        self.enterContext(redirect_stdout(StringIO()))
        self.http = self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("unexpected HTTP")))
        self.sleep = self.enterContext(patch.object(cli.time, "sleep", side_effect=AssertionError("unexpected wait")))

    def target(self, *, playlist: bool = False) -> dict:
        with self.conn:
            if playlist:
                core.enqueue_playlist_scan_item(self.conn, PLAYLIST, manual=True)
            else:
                core.enqueue_placeholder_recovery_item(self.conn, video_id=VIDEO, manual=True)
        kind = "playlist" if playlist else "placeholder"
        row = self.conn.execute("SELECT queue_id FROM worker_queue WHERE worker_type=?", (kind,)).fetchone()
        return dict(queue_id=row[0], subject_id=PLAYLIST if playlist else VIDEO, label="selected", worker_type=kind)

    def consume(self, target: dict) -> None:
        with self.conn:
            core.remove_worker_queue_entry(self.conn, target["queue_id"])

    def test_skip_service_for_db_override_empty_batch_or_unresolvable_path(self) -> None:
        self.assertEqual(cli._run_queued_cli_batch(self.args, []), {"completed": 0, "failed": 0})
        self.args.db = str(self.db.with_name("alternate.sqlite3"))
        self.assertEqual(cli._active_service_base_url(self.args), "")
        with patch.object(Path, "resolve", side_effect=OSError):
            self.assertEqual(cli._active_service_base_url(self.args), "")
        self.http.assert_not_called()

    def test_service_discovery_normalizes_wildcard_and_ipv6_binds_and_requires_running(self) -> None:
        for host, expected in (("0.0.0.0", "127.0.0.1"), ("::1", "[::1]")):
            self.cfg["host"] = host
            for body in (b"[]", b'{"service":{"status":"restarting"}}',
                         b'{"service":{"status":"running"}}'):
                self.http.side_effect = [BytesIO(body)]
                url = f"http://{expected}:18765"
                self.assertEqual(cli._active_service_base_url(self.args), url if b"running" in body else "")
                self.assertEqual(self.http.call_args.args[0].full_url, url + "/api/admin/service/status")
        self.http.side_effect = URLError("offline")
        self.assertEqual(cli._active_service_base_url(self.args), "")

    def test_malformed_service_response_does_not_launch_another_dispatcher(self) -> None:
        target = self.target()
        self.http.side_effect = [BytesIO(b"invalid response")]
        with patch.object(cli, "WorkerQueueDispatcher") as local, self.assertRaises((ValueError, SystemExit)):
            cli._run_queued_cli_batch(self.args, [target])
        local.assert_not_called()
        self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_scan_hidden_uses_selected_config_for_unlimited_local_queue(self) -> None:
        with (
            patch.object(sys, "argv", ["yt_library_manager.py", "--config", self.cfg["_config_path"], "scan-hidden"]),
            patch.object(cli, "configure_request_pacing"),
            patch.object(cli, "_run_queued_cli_batch", return_value={"completed": 1, "failed": 0}) as batch,
        ):
            self.assertEqual(cli.main(), 0)
        args, targets = batch.call_args.args
        self.assertEqual(Path(args.db), self.db)
        self.assertEqual(Path(args.cookies), config_path(self.cfg, "youtube_cookies"))
        self.assertEqual([row["subject_id"] for row in targets], [PLAYLIST])
        self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_local_dispatch_receives_only_requested_ids_and_stops_on_interrupt(self) -> None:
        target = self.target()
        other = self.target(playlist=True)
        self.http.side_effect = URLError("offline")
        with patch.object(cli, "WorkerQueueDispatcher", autospec=True) as factory:
            dispatcher = factory.return_value
            dispatcher.start.return_value = {"started": True}
            dispatcher.is_alive.return_value = True
            self.sleep.side_effect = KeyboardInterrupt
            with self.assertRaisesRegex(SystemExit, "unfinished"):
                cli._run_queued_cli_batch(self.args, [target])
            dispatcher.stop.assert_called_once_with()
            self.assertEqual(set(dispatcher.start.call_args.kwargs["queue_ids"]), {target["queue_id"]})
            self.assertEqual(dispatcher.start.call_args.args[:3], (
                self.db, config_path(self.cfg, "youtube_cookies"), config_path(self.cfg, "video_thumbnail_dir"),
            ))
            self.assertEqual(core.worker_queue_count(self.conn), 2)
            self.sleep.side_effect = lambda _: self.consume(target)
            result = cli._run_queued_cli_batch(self.args, [target])
        self.assertEqual(result, {"completed": 1, "failed": 0})
        self.assertEqual(core.worker_queue_rows(self.conn)[0]["queue_id"], other["queue_id"])

    def test_local_start_failure_and_stopped_worker_preserve_pending_work(self) -> None:
        target = self.target()
        self.http.side_effect = URLError("offline")
        with patch.object(cli, "WorkerQueueDispatcher", autospec=True) as factory:
            dispatcher = factory.return_value
            dispatcher.start.return_value = {"started": False, "message": "paused"}
            with self.assertRaisesRegex(SystemExit, "paused"):
                cli._run_queued_cli_batch(self.args, [target])
            with self.conn:
                recorder = WorkerRunRecorder(self.conn, "placeholder")
                recorder.start("held", queue_id=target["queue_id"], message="starting")
                recorder.finish("held", status="blocked", message="quota")
            dispatcher.start.return_value = {"started": True}
            dispatcher.is_alive.return_value = False
            with self.assertRaisesRegex(SystemExit, "quota"):
                cli._run_queued_cli_batch(self.args, [target])
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertEqual(cli._retained_queue_error(self.conn, set()), "")

    def test_remote_start_failure_never_falls_back_to_a_second_dispatcher(self) -> None:
        target = self.target()
        for response, reason in (
            (None, "could not be started"), ({"dispatcher": {"blocked": True, "message": "hold"}}, "hold"),
        ):
            with (
                patch.object(cli, "_request_service_json", side_effect=[{"service": {"status": "running"}}, response]),
                patch.object(cli, "WorkerQueueDispatcher") as local,
                self.assertRaisesRegex(SystemExit, reason),
            ):
                cli._run_queued_cli_batch(self.args, [target])
            local.assert_not_called()
            self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_remote_poll_reports_results_and_preserves_errors(self) -> None:
        recovery = self.target()
        with self.conn:
            recorder = WorkerRunRecorder(self.conn, "placeholder")
            recorder.start("retry", queue_id=recovery["queue_id"], message="starting")
            recorder.finish("retry", status="error", message="failed scan")
        self.sleep.side_effect = lambda _: self.consume(recovery)
        self.http.side_effect = [
            BytesIO(b'{"service":{"status":"running"}}'), BytesIO(b'{"dispatcher":{"started":true}}'),
            BytesIO(b'{"workerQueueRunning":true}'),
        ]
        with redirect_stdout(StringIO()) as output:
            result = cli._run_queued_cli_batch(self.args, [recovery])
        self.assertEqual(result, {"completed": 1, "failed": 1})
        self.assertIn("failed scan", output.getvalue())
        start = self.http.call_args_list[1].args[0]
        self.assertEqual(start.get_method(), "POST")
        self.assertEqual(start.selector, "/api/admin/queue/start")

    def test_remote_poll_retains_jobs_after_stop_or_interrupt(self) -> None:
        target = self.target(playlist=True)
        for poll, message in ((None, "stopped"), (KeyboardInterrupt, "Interrupted")):
            with (
                patch.object(cli, "_request_service_json", side_effect=[
                    {"service": {"status": "running"}}, {"dispatcher": {}}, poll,
                ]) as service,
                self.assertRaisesRegex(SystemExit, message),
            ):
                cli._run_queued_cli_batch(self.args, [target])
            self.assertEqual(service.call_count, 3)
            self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_invalid_batch_limits_fail_before_enqueue(self) -> None:
        self.args.limit = -1
        for action in (cli.scan_hidden_queued, cli.recover_unavailable_videos_queued):
            with self.assertRaisesRegex(SystemExit, "--limit"):
                action(self.args)
        self.args.limit = 0
        self.args.delay = -1
        with self.assertRaisesRegex(SystemExit, "--delay"):
            cli.recover_unavailable_videos_queued(self.args)
        self.assertEqual(core.worker_queue_count(self.conn), 0)

    def test_oauth_commands_resolve_only_selected_library_paths(self) -> None:
        self.args.token = config_path(self.cfg, "youtube_oauth_token")
        self.args.client_secrets = config_path(self.cfg, "youtube_oauth_client_secrets")
        with (
            patch.object(cli, "authorize_youtube_data_api") as authorize,
            patch.object(cli, "build_youtube_data_service") as build,
            patch.object(cli, "fetch_youtube_account_snapshot", return_value=YouTubeAccountSnapshot((), ())) as fetch,
        ):
            cli.authorize_youtube(self.args)
            authorize.assert_called_once_with(self.args.client_secrets, self.args.token)
            result = cli.collect_youtube_data_api(self.args)
            build.assert_called_once_with(self.args.client_secrets, self.args.token, "")
            self.assertEqual(result["subscriptions"], 0)
            for operation, edge in ((cli.authorize_youtube, authorize), (cli.collect_youtube_data_api, fetch)):
                edge.side_effect = YouTubeDataApiError("grant expired")
                with self.assertRaisesRegex(SystemExit, "grant expired"):
                    operation(self.args)

    def test_cli_shim_runs_maintenance_only_before_service_start(self) -> None:
        events = Mock()
        with (
            patch("yt_library.plugin_installation.Installer", return_value=events),
            patch.object(cli, "main", events.run),
        ):
            events.run.return_value = 0
            runpy.run_module("yt_library_manager", run_name="import_only")
            self.assertFalse(events.method_calls)
            for args, expected in (([], ["bootstrap", "run"]), (["serve"], ["bootstrap", "run"]),
                                   (["migrate"], ["run"])):
                events.reset_mock()
                with patch.object(sys, "argv", ["yt_library_manager.py", *args]), self.assertRaises(SystemExit) as exit:
                    runpy.run_module("yt_library_manager", run_name="__main__")
                self.assertEqual(exit.exception.code, 0)
                self.assertEqual([event[0] for event in events.method_calls], expected)
