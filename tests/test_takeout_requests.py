"""Takeout imports use temporary exports and real CLI and HTTP entry points."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from yt_library import cli, core, server
from yt_library.database import connect


class TakeoutRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = create_library(root / "amber")
        self.service = OfflineService(self.path)
        self.addCleanup(self.service.shutdown)
        self.directory = self.service.paths.takeout_dir
        self.archive = self.directory / "takeout-20260310T000000Z-001.zip"
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def write_export(self) -> None:
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("history/watch-history.json", json.dumps([{
                "titleUrl": "https://www.youtube.com/watch?v=imported001",
                "title": "Watched Fixture", "time": "2026-02-03T15:01:07Z",
            }]))
            zf.writestr("playlists/playlists.csv", "Playlist ID,Playlist Title (Original)\nPLimported,Demo\n")
            zf.writestr("playlists/Demo-videos.csv", "Video ID\nimported001\n")

    def rows(self, table: str) -> list[dict]:
        with closing(connect(self.service.database)) as conn:
            return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def snapshot(self) -> dict:
        return {table: self.rows(table) for table in (
            "videos", "channels", "playlists", "playlist_items", "history_events", "worker_queue",
        )}

    def submit(self, expected: int) -> dict:
        with self.service.request("/api/admin/history/import-takeout", method="POST") as response:
            data = json.load(response)
            self.assertEqual(response.status, expected, data)
        return data

    def check_error(self, data: dict) -> None:
        run = self.rows("live_history_worker_runs")[-1]
        self.assertEqual((run["status"], run["failed"], run["message"]), ("error", 1, data["error"]))
        self.assertTrue(run["finished_at"])
        log = self.rows("live_history_worker_log")[-1]
        self.assertEqual((log["run_id"], log["level"], log["message"]), (run["run_id"], "error", run["message"]))

    def test_bad_archive_is_a_terminal_error_for_admin_and_cli_and_can_be_retried(self) -> None:
        self.archive.write_bytes(b"invalid archive")
        before = self.snapshot()
        failure = self.submit(400)
        self.assertIn("archive", failure["error"].lower())
        self.check_error(failure)
        with self.assertRaises(SystemExit) as raised:
            cli.main(["--config", str(self.path), "import-history"])
        self.assertEqual(str(raised.exception), failure["error"])
        self.assertEqual(before, self.snapshot())
        self.write_export()
        first = self.submit(200)
        self.assertEqual((first["inserted_watch_rows"], first["playlist_stats"]["items"]), (1, 1))
        again = self.submit(200)
        self.assertEqual((again["inserted_watch_rows"], again["duplicate_watch_rows"]), (0, 1))
        runs = self.rows("live_history_worker_runs")
        self.assertEqual([r["status"] for r in runs], ["error", "complete", "complete"])
        self.assertTrue(all(r["finished_at"] for r in runs))
        self.assertEqual([r["run_id"] for r in runs[1:]], [first["run_id"], again["run_id"]])

    def test_missing_watch_history_is_still_an_input_error(self) -> None:
        missing = self.submit(400)
        self.assertIn("watch history file not found", missing["error"])
        self.check_error(missing)
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("unrelated.txt", "unrelated")
        self.check_error(self.submit(400))

    def test_reconciliation_failure_rolls_back_all_evidence_before_recording_an_error(self) -> None:
        self.write_export()
        before = self.snapshot()

        def fail(conn, *_args):
            self.assertIsNotNone(conn.execute("SELECT 1 FROM history_events WHERE video_id='imported001'").fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM playlist_items WHERE playlist_id='PLimported'").fetchone())
            raise sqlite3.IntegrityError("private fixture data")

        with patch.object(core, "rebuild_history_reconciliation", side_effect=fail):
            failed = self.submit(500)
        self.assertEqual(before, self.snapshot())
        self.assertNotIn("private fixture data", failed["error"])
        self.check_error(failed)
        self.assertEqual(self.submit(200)["inserted_watch_rows"], 1)

    def test_directory_setup_failure_never_starts_a_run(self) -> None:
        with patch.object(server, "ensure_directory", side_effect=OSError("cannot create directory")):
            self.assertIn("Could not create Takeout directory", self.submit(500)["error"])
        self.assertFalse(self.rows("live_history_worker_runs"))

    def test_source_access_failure_after_start_closes_the_run(self) -> None:
        with patch.object(core, "load_takeout_history_sources", side_effect=PermissionError("private detail")):
            result = self.submit(500)
        self.assertNotIn("private detail", result["error"])
        self.check_error(result)

    def test_damaged_playlist_member_is_rejected_after_history_and_header_reads(self) -> None:
        self.write_export()
        before = self.snapshot()
        data = self.archive.read_bytes()
        self.assertIn(b"Video ID\nimported001", data)
        self.archive.write_bytes(data.replace(b"Video ID\nimported001", b"Video ID\nimported002"))
        result = self.submit(400)
        self.assertIn(self.archive.name, result["error"])
        self.check_error(result)
        self.assertEqual(self.snapshot(), before)

    def test_valid_empty_export_is_not_an_error(self) -> None:
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("history/watch-history.json", "[]")
        result = self.submit(200)
        self.assertEqual(result["total_watch_rows"], 0)
        self.assertEqual(self.rows("live_history_worker_runs")[0]["status"], "complete")
