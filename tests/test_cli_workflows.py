"""Exercise real queue rows and CLI polling with the service and worker edges replaced."""

import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import PLAYLIST, VIDEO, create_library
from yt_library import cli, core, workers
from yt_library.application.paths import BOUND_QUEUE_START, LIBRARY_ID_HEADER, LibraryPaths
from yt_library.config import config_path, load_config
from yt_library.worker_runs import WorkerRunRecorder
from yt_library.youtube_data_api import YouTubeAccountSnapshot, YouTubeDataApiError


def response(body: bytes, status: int = 200) -> BytesIO:
    reply = BytesIO(body)
    reply.status = status
    return reply


def service_reply(paths: LibraryPaths, **data) -> BytesIO:
    service = {"status": "running", "libraryId": paths.routing_id()}
    return response(json.dumps({"service": service, **data}).encode())


def running_batch(paths: LibraryPaths) -> list[BytesIO]:
    return [
        service_reply(paths), service_reply(paths, dispatcher={"started": True}),
        service_reply(paths, workerQueueRunning=True),
    ]


class PlaylistCompletionTests(unittest.TestCase):
    def test_scan_hidden_reports_consumed_results_in_both_runners(self) -> None:
        for runner in ("local", "service"):
            for upgraded in (False, True):
                with self.subTest(runner=runner, upgraded=upgraded), tempfile.TemporaryDirectory() as root:
                    config = load_config(create_library(Path(root) / "library"))
                    with closing(core.connect(config_path(config, "database"))) as conn:
                        with conn:
                            conn.executemany(
                                "INSERT INTO playlists(playlist_id, title, ownership) VALUES (?, ?, ?)",
                                [("PLbad", "Bad scan", "mine"), ("PLgone", "Gone", "mine"),
                                 ("PLother", "Other", "others")],
                            )
                            core.save_playlist_scan(conn, "PLbad", [{"video_id": VIDEO}], "ok", "")
                            core.save_playlist_scan_error(conn, PLAYLIST, "old error")
                            core.enqueue_placeholder_recovery_item(conn, video_id=VIDEO, manual=True)
                            if upgraded:
                                conn.execute("ALTER TABLE worker_queue DROP COLUMN outcome_scope")
                                conn.execute("ALTER TABLE plugin_worker_runs DROP COLUMN outcome_scope")
                                conn.execute("DELETE FROM schema_migrations WHERE version > 39")
                        self.check_batch(config, conn, runner)

    def check_batch(self, config: dict, conn: sqlite3.Connection, runner: str) -> None:
        def consume_scans(_delay: float) -> None:
            jobs = {row["playlist_id"]: row["queue_id"] for row in core.worker_queue_rows(conn)
                    if row["worker_type"] == "playlist"}
            self.assertEqual(set(jobs), {PLAYLIST, "PLbad", "PLgone", "PLother"})
            if runner == "local":
                self.assertEqual(set(local.return_value.start.call_args.kwargs["queue_ids"]), set(jobs.values()))
            with conn:
                core.save_playlist_scan(conn, PLAYLIST, [
                    {"video_id": VIDEO, "availability": "public", "is_playable": True},
                    {"video_id": "example0002", "availability": "subscriber_only", "is_playable": False},
                    {"video_id": "example0003", "availability": "unavailable", "is_playable": False},
                    {"video_id": VIDEO, "availability": "public", "is_playable": True},
                ], "ok", "")
                core.save_playlist_scan_error(conn, "PLbad", "incomplete scan")
                core.save_playlist_missing_status(conn, "PLgone", "removed", "authenticated 404")
                core.save_playlist_missing_status(conn, "PLother", "unavailable", "")
                for queue_id in jobs.values():
                    self.assertTrue(core.remove_worker_queue_entry(conn, queue_id))

        with (
            patch.object(cli, "HTTPConnection") as http,
            patch.object(workers, "WorkerQueueDispatcher", autospec=True) as local,
            patch.object(cli, "configure_request_pacing") as pacing,
            patch.object(cli.time, "sleep", side_effect=consume_scans) as wait,
            redirect_stdout(StringIO()) as output,
        ):
            http.return_value.getresponse.side_effect = (
                running_batch(LibraryPaths.from_config(config)) if runner == "service" else ConnectionRefusedError
            )
            local.return_value.start.return_value = {"started": True}
            local.return_value.is_alive.return_value = True
            self.assertEqual(cli.main(["--config", config["_config_path"], "scan-hidden"]), 0)
        wait.assert_called_once()
        pacing.assert_called_once()
        self.assertEqual(pacing.call_args.args[0]["_config_path"], config["_config_path"])
        if runner == "service":
            local.assert_not_called()
            self.assertEqual(http.return_value.request.call_args_list[1].args, ("POST", BOUND_QUEUE_START))
        self.assertEqual(output.getvalue().splitlines()[-5:], [
            "[001/004] 1 unavailable / 4 videos - Amber collection",
            "[002/004] incomplete scan - Bad scan",
            "[003/004] Gone",
            "[004/004] unavailable - Other",
            "Completed 4 playlist scans (1 failed).",
        ])
        self.assertEqual([row["worker_type"] for row in core.worker_queue_rows(conn)], ["placeholder"])
        self.assertEqual(conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], core.SCHEMA_VERSION)


class BatchTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = load_config(create_library(root / "library"))
        self.db = config_path(self.cfg, "database")
        self.paths = LibraryPaths.from_config(self.cfg)
        self.args = argparse.Namespace(db=str(self.db), config_data=self.cfg, paths=self.paths)
        self.conn = self.enterContext(closing(core.connect(self.db)))
        self.enterContext(redirect_stdout(StringIO()))
        self.connection = self.enterContext(patch.object(cli, "HTTPConnection"))
        self.http = self.connection.return_value.getresponse
        self.http.side_effect = AssertionError("unexpected HTTP")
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

    def test_empty_batch_and_alternate_db_skip_service_but_unresolved_paths_fail(self) -> None:
        self.assertEqual(cli._run_queued_cli_batch(self.args, []), {"completed": 0, "failed": 0})
        self.args.db = str(self.db.with_name("alternate.sqlite3"))
        self.assertIsNone(cli._queue_service(self.args))
        with patch.object(Path, "resolve", side_effect=OSError), self.assertRaisesRegex(SystemExit, "resolve"):
            cli._queue_service(self.args)
        self.connection.assert_not_called()

    def test_service_discovery_normalizes_wildcard_and_ipv6_binds(self) -> None:
        for host, expected in (("0.0.0.0", "127.0.0.1"), ("::1", "[::1]"), ("[::1]", "[::1]")):
            self.cfg["host"] = host
            self.http.side_effect = [service_reply(self.paths)]
            self.assertEqual(cli._queue_service(self.args).address, f"{expected}:18765")
            self.connection.assert_called_with(f"{expected}:18765", timeout=5.0)
            self.assertEqual(self.connection.return_value.request.call_args.args, ("GET", "/api/admin/service/status"))
        self.http.side_effect = ConnectionRefusedError
        self.assertIsNone(cli._queue_service(self.args))

    def test_uncertain_service_cannot_launch_another_dispatcher(self) -> None:
        target = self.target()
        for reply in [
            response(b"[]"), response(b"invalid response"), response(b"\xff"), response(b'{"service":null}'),
            response(b'{"service":{"status":"running"}}'), response(b"{}", 302), response(b"{}", 503),
            service_reply(self.paths, service={"status": "restarting", "libraryId": self.paths.routing_id()}),
            TimeoutError(), ConnectionResetError(), cli.HTTPException("bad response"),
        ]:
            self.http.side_effect = [reply]
            with (
                self.subTest(reply=reply),
                patch.object(workers, "WorkerQueueDispatcher") as local,
                self.assertRaisesRegex(SystemExit, "Queued tasks were retained"),
            ):
                cli._run_queued_cli_batch(self.args, [target])
            local.assert_not_called()
            self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertTrue(all(c.args[0] == "GET" for c in self.connection.return_value.request.call_args_list))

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
        self.http.side_effect = ConnectionRefusedError
        with patch.object(workers, "WorkerQueueDispatcher", autospec=True) as factory:
            dispatcher = factory.return_value
            dispatcher.start.return_value = {"started": True}
            dispatcher.is_alive.return_value = True
            self.sleep.side_effect = KeyboardInterrupt
            with self.assertRaisesRegex(SystemExit, "unfinished"):
                cli._run_queued_cli_batch(self.args, [target])
            dispatcher.stop.assert_called_once_with()
            dispatcher.join.assert_called_once_with()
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
        self.http.side_effect = ConnectionRefusedError
        with patch.object(workers, "WorkerQueueDispatcher", autospec=True) as factory:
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
        for reply, reason in (
            (ConnectionRefusedError(), "Lost"), (response(b"{}", 409), "409"),
            (service_reply(self.paths), "Invalid queue start"),
            (service_reply(self.paths, dispatcher={"started": False, "blocked": True, "message": "hold"}), "hold"),
        ):
            self.http.side_effect = [service_reply(self.paths), reply]
            with patch.object(workers, "WorkerQueueDispatcher") as local, self.assertRaisesRegex(SystemExit, reason):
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
        self.http.side_effect = running_batch(self.paths)
        with redirect_stdout(StringIO()) as output:
            result = cli._run_queued_cli_batch(self.args, [recovery])
        self.assertEqual(result, {"completed": 1, "failed": 1})
        self.assertIn("failed scan", output.getvalue())
        start = self.connection.return_value.request.call_args_list[1]
        self.assertEqual(start.args, ("POST", BOUND_QUEUE_START))
        self.assertEqual(start.kwargs["headers"][LIBRARY_ID_HEADER], self.paths.routing_id())

    def test_remote_poll_retains_jobs_after_stop_or_interrupt(self) -> None:
        target = self.target(playlist=True)
        for poll, message in (
            (service_reply(self.paths, workerQueueRunning=False), "stopped"),
            (service_reply(self.paths, workerQueueRunning="false"), "Invalid queue status"),
            (KeyboardInterrupt(), "Interrupted"),
        ):
            self.http.side_effect = [
                service_reply(self.paths), service_reply(self.paths, dispatcher={"started": False}), poll,
            ]
            with self.assertRaisesRegex(SystemExit, message):
                cli._run_queued_cli_batch(self.args, [target])
            self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_interrupt_reports_only_consumed_playlists_and_retains_pending_work(self) -> None:
        pending = self.target(playlist=True)
        with self.conn:
            core.save_playlist_scan_error(self.conn, PLAYLIST, "stale result")
            core.save_playlist_scan_error(self.conn, "PLdone", "new failure")
        for runner in ("local", "service"):
            with self.subTest(runner=runner):
                with self.conn:
                    key = core.enqueue_playlist_scan_item(self.conn, "PLdone", manual=True)
                completed = next(dict(row) for row in core.worker_queue_rows(self.conn) if row["subject_key"] == key)
                completed.update(subject_id="PLdone", label="Finished")
                self.consume(completed)
                self.sleep.side_effect = KeyboardInterrupt
                self.http.side_effect = running_batch(self.paths) if runner == "service" else ConnectionRefusedError
                with patch.object(workers, "WorkerQueueDispatcher", autospec=True) as local, redirect_stdout(StringIO()) as out:
                    local.return_value.start.return_value = {"started": True}
                    local.return_value.is_alive.return_value = True
                    with self.assertRaisesRegex(SystemExit, "unfinished"):
                        cli._run_queued_cli_batch(self.args, [pending, completed])
                if runner == "local":
                    local.return_value.stop.assert_called_once_with()
                    local.return_value.join.assert_called_once_with()
                else:
                    local.assert_not_called()
                self.assertIn("[001/002] new failure - Finished", out.getvalue())
                self.assertNotIn("stale result", out.getvalue())
                self.assertEqual([row["queue_id"] for row in core.worker_queue_rows(self.conn)], [pending["queue_id"]])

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

    def test_shim_never_applies_packages_for_non_service_or_invalid_commands(self) -> None:
        with (
            patch.object(cli, "Installer") as installer,
            patch.object(cli, "migrate") as migrate,
            patch.object(cli, "configure_request_pacing") as pacing,
            redirect_stdout(StringIO()), redirect_stderr(StringIO()),
        ):
            runpy.run_module("yt_library_manager", run_name="import_only")
            for args, code in ((["migrate"], 0), (["--version"], 0), (["--help"], 0),
                               (["serve", "--help"], 0), (["serve", "--port", "bad"], 2)):
                argv = ["yt_library_manager.py", "--config", self.cfg["_config_path"], *args]
                with self.subTest(args=args), patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as exit:
                    runpy.run_module("yt_library_manager", run_name="__main__")
                self.assertEqual(exit.exception.code, code)
            migrate.assert_called_once()
            installer.assert_not_called()
            pacing.assert_not_called()
