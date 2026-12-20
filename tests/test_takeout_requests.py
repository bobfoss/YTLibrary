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
from yt_library.plugin_history import history_snapshot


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

    def api(self, path: str, method: str = "GET") -> dict:
        with self.service.request(path, method=method) as response:
            data = json.load(response)
            self.assertEqual(response.status, 200, data)
            return data

    def assert_midnight_date(self, date: str, instant: str) -> None:
        row, = [r for r in self.rows("history_events") if r["video_id"] == "imported001"]
        self.assertEqual((row["watch_date"], row["watched_at"]), (date, instant))
        watch, = self.api("/api/history/search?q=Midnight")["watch"]
        self.assertEqual((watch["watch_date"], watch["watched_at"]), (date, instant))
        self.assertEqual(self.api("/api/history/activity?q=Midnight")["activity"], [
            {"watch_date": date, "watch_count": 1, "offset": 0},
        ])
        hit, = self.api("/api/search?q=Midnight&kinds=video&watch_timeline=1")["results"]
        self.assertEqual(hit["item"]["watch_dates"], [date])
        snapshot = history_snapshot(self.service.database, {}, self.service.config["display_timezone"])
        match, = [r for r in snapshot["rows"] if r["video_id"] == "imported001"]
        self.assertEqual((match["watch_date"], match["watched_at"]), (date, instant))
        date_only, = [r for r in self.rows("history_events") if r["event_id"] == "earlier"]
        self.assertEqual((date_only["watch_date"], date_only["watch_progress_percent"]), ("2026-07-01", 40))

    def test_admin_zip_uses_local_watch_day_and_preserves_unknown_time_and_reimport(self) -> None:
        self.api("/api/settings/timezone?value=America%2FLos_Angeles", "POST")
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("history/watch-history.json", json.dumps([
                {"title": "Watched unavailable video", "time": "2026-02-03T03:01:07Z"},
                {"titleUrl": "https://youtu.be/imported001", "title": "Watched Midnight", "time": "2026-02-03T03:01:07Z"},
                {"titleUrl": "https://youtu.be/imported002", "title": "Watched Another", "time": "not recorded"},
            ]))
        report = self.submit(200)
        self.assertEqual((report["total_watch_rows"], report["inserted_watch_rows"], report["distinct_video_ids"]), (2, 2, 2))
        self.assert_midnight_date("2026-02-02", "2026-02-03T03:01:07Z")
        self.assertEqual(self.submit(200)["duplicate_watch_rows"], 2)
        self.api("/api/settings/timezone?value=UTC", "POST")
        self.assert_midnight_date("2026-02-03", "2026-02-03T03:01:07Z")
        unknown, = [r for r in self.rows("history_events") if r["video_id"] == "imported002"]
        self.assertEqual((unknown["time_precision"], unknown["watch_date"]), ("unknown", None))

    def test_cli_extracted_html_uses_library_zone_and_normalizes_the_export_offset(self) -> None:
        self.api("/api/settings/timezone?value=Asia%2FTokyo", "POST")
        source = self.directory / "history" / "watch-history.html"
        source.parent.mkdir(parents=True)
        source.write_text(
            'Watched <a href="https://youtube.com/watch">Missing</a><br>Jul 2, 2026, 2:10:00 PM PDT<br>'
            'Watched <a href="https://youtu.be/imported001">Midnight</a><br>Jul 2, 2026, 2:10:00 PM PDT<br>',
            encoding="utf-8",
        )
        with patch.object(cli, "configure_request_pacing"):
            self.assertEqual(cli.main(["--config", str(self.path), "import-history"]), 0)
        self.assertIn("1 rows scanned, 1 distinct videos", self.output.getvalue())
        self.assert_midnight_date("2026-07-03", "2026-07-02T21:10:00Z")

    def switch_timezone_at_writer_boundary(self, path: str) -> dict:
        changed = []
        errors = []

        def observe(statement: str) -> None:
            if changed or not statement.startswith("BEGIN"):
                return
            changed.append(statement)
            try:
                self.api("/api/settings/timezone?value=America%2FLos_Angeles", "POST")
            except Exception as exc:
                # SQLite ignores exceptions escaping trace callbacks.
                errors.append(exc)

        def traced(database: Path) -> sqlite3.Connection:
            conn = connect(database)
            conn.set_trace_callback(observe)
            return conn

        with patch.object(server, "connect", side_effect=traced):
            response = self.api(path, "POST")
        self.assertEqual(errors, [])
        self.assertEqual(changed, ["BEGIN IMMEDIATE"])
        self.assertEqual(self.service.config["display_timezone"], "America/Los_Angeles")
        return response

    def test_waiting_timezone_refresh_cannot_overwrite_a_newer_timezone(self) -> None:
        with closing(connect(self.service.database)) as conn, conn:
            conn.execute("UPDATE history_events SET watched_at='2026-07-02T03:00:00Z' WHERE event_id='latest'")
        self.switch_timezone_at_writer_boundary("/api/settings/timezone?value=Asia%2FTokyo")
        dates = {r["event_id"]: r["watch_date"] for r in self.rows("history_events")}
        self.assertEqual(dates, {"earlier": "2026-07-01", "latest": "2026-07-01"})

    def test_waiting_admin_reconciliation_uses_the_current_timezone(self) -> None:
        with closing(connect(self.service.database)) as conn, conn:
            conn.execute(
                """UPDATE history_events SET watched_at='2026-07-02T03:00:00Z', takeout_history_key='export',
                       takeout_row_key='row' WHERE event_id='latest'"""
            )
        report = self.switch_timezone_at_writer_boundary("/api/admin/history/reconcile")
        self.assertEqual((report["matched"], report["rows"]), (1, 1))
        watch, = self.rows("history_events")
        self.assertEqual((watch["watch_date"], watch["watch_progress_percent"]), ("2026-07-01", 40))

    def test_timezone_errors_do_not_replace_the_previous_library_setting(self) -> None:
        with self.service.request("/api/settings/timezone?value=Not%2FAZone", method="POST") as response:
            self.assertEqual(response.status, 400)
        self.assertEqual(self.service.config["display_timezone"], "UTC")
        self.assertEqual(core.local_date_for_utc_instant("", "UTC"), "")
        self.assertEqual(core.local_date_for_utc_instant("2026-01-01T03:00:00", "America/Los_Angeles"), "2025-12-31")
        self.assertEqual(core.local_date_for_utc_instant("not a date", "UTC"), "not a date")
        self.assertEqual(core.local_date_for_utc_instant("2026-01-01T03:00:00Z", "Not/AZone"), "2026-01-01")
