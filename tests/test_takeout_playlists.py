"""Exercise both Takeout playlist entry points with real CSVs and synthetic SQLite data."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tests.support import migrated_connection
from yt_library import cli, core


HEADERS = "Playlist ID,Playlist Title (Original),Playlist Visibility\n"
MEMBERS = "Video ID,Playlist Video Creation Timestamp\n"


class PlaylistImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "playlists"
        self.folder.mkdir()
        self.archive = self.root / "takeout-20260102T030405Z.zip"
        self.database = self.root / "library.sqlite3"
        self.db = self.enterContext(closing(migrated_connection(self.database)))

    def export(self, rows: str, files: dict[str, str], *, bom: bool = False) -> None:
        encoding = "utf-8-sig" if bom else "utf-8"
        entries = {"playlists.csv": HEADERS + rows}
        for title, members in files.items():
            entries[f"{title}-videos.csv"] = MEMBERS + members
        with zipfile.ZipFile(self.archive, "w") as zf:
            for name, data in entries.items():
                (self.folder / name).write_text(data, encoding=encoding)
                zf.writestr(f"Takeout/YouTube/playlists/{name}", data.encode(encoding))
            zf.writestr("Takeout/other/Noise-videos.csv", MEMBERS + "unexpected,\n")
            zf.writestr("Takeout/YouTube/history/watch-history.json", "[]")

    def command(self, name: str = "import-takeout", *, database: Path | None = None) -> str:
        out = StringIO()
        with redirect_stdout(out), patch.object(cli, "configure_request_pacing"):
            result = cli.main([
                "--config", str(self.root / "config.json"), name, "--db", str(database or self.database),
                "--takeout", str(self.root),
            ])
        self.assertEqual(result, 0)
        return out.getvalue()

    def rows(self, conn) -> list[tuple]:
        return list(map(tuple, conn.execute(
            "SELECT playlist_id, position, video_id, added_at, added_at_source, source_quality FROM playlist_items "
            "ORDER BY playlist_id, position"
        )))

    def test_missing_playlist_source_is_a_cli_error_but_not_a_history_import_failure(self) -> None:
        with self.assertRaisesRegex(SystemExit, "Takeout playlists.csv not found"):
            self.command()
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("Takeout/history/watch-history.json", "[]")
        self.assertEqual(core.import_takeout_playlists_zip(self.db, self.archive), {
            "source_found": 0, "playlists": 0, "items": 0, "unmatched": 0, "tombstoned": 0,
        })

    def test_reading_a_source_does_not_load_the_application(self) -> None:
        script = """
import sys
from yt_library.sources import takeout
assert takeout.normalized_playlist_title("Music (2)") == "Music"
assert not {"yt_library.core", "yt_library.server", "yt_library.database", "yt_library.workers"} & sys.modules.keys()
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_decoding_policy_stays_with_the_source_format(self) -> None:
        self.export("PL1,Mix,private\n", {})
        damaged = MEMBERS.encode() + b"video,\xff\n"
        (self.folder / "Mix-videos.csv").write_bytes(damaged)
        with self.assertRaises(UnicodeDecodeError):
            self.command()
        self.assertFalse(self.db.execute("SELECT 1 FROM playlists").fetchall())
        with zipfile.ZipFile(self.archive, "a") as archive:
            archive.writestr(r"Takeout\playlists\Mix-videos.csv", damaged)
        with self.db:
            self.assertEqual(core.import_takeout_playlists_zip(self.db, self.archive)["items"], 1)
        self.assertEqual(self.rows(self.db), [("PL1", 1, "video", None, "unknown", "takeout")])

    def test_csv_sources_share_matching_normalization_and_seed_membership(self) -> None:
        self.export(
            "PL1,MiX,Private playlist\nPL2,Folder/Show,unlisted\nPL3,Question?,PUBLIC\n"
            ",Missing id,public\nPL4,,\n",
            {"mix(1)": "one,2024-02-03T10:00:00+02:00\n,2024-01-01\ntwo,invalid\n",
             "Folder_Show": "three,2024-02-01T11:00:00\n", "Question_": "four,\n", "Missing id": "skip,\n"},
        )
        expected = [
            ("PL1", 1, "one", "2024-02-03T08:00:00Z", "takeout", "takeout"),
            ("PL1", 2, "two", None, "unknown", "takeout"),
            ("PL2", 1, "three", "2024-02-01T11:00:00Z", "takeout", "takeout"),
            ("PL3", 1, "four", None, "unknown", "takeout"),
        ]
        self.assertIn("4 current playlist items", self.command())
        self.assertEqual(self.rows(self.db), expected)
        self.command()
        self.assertEqual(self.rows(self.db), expected)
        with closing(migrated_connection(self.root / "second.db")) as other, other:
            stats = core.import_takeout_playlists_zip(other, self.archive)
            self.assertEqual(stats, {"source_found": 1, "playlists": 4, "items": 4, "unmatched": 0, "tombstoned": 0})
            self.assertEqual(self.rows(other), expected)
            for conn in (self.db, other):
                self.assertEqual(list(map(tuple, conn.execute(
                    "SELECT playlist_id, visibility, ownership, in_library FROM playlists ORDER BY playlist_id"
                ))), [("PL1", "private", "mine", 1), ("PL2", "unlisted", "mine", 1),
                      ("PL3", "public", "mine", 1), ("PL4", "", "mine", 1)])
                self.assertFalse(conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_unmatched_files_are_explicit_only_and_never_override_tombstones(self) -> None:
        self.export("PLgone,Gone,public\n", {"Gone": "gone,\n", "Unknown": "video,\n", "Removed": "other,\n"})
        with self.db:
            for playlist in ("PLgone", "takeout:Removed"):
                core.tombstone_playlist(self.db, playlist, reason="explicit_user")
            stats = core.import_takeout_playlists_zip(self.db, self.archive)
        self.assertEqual(stats, {"source_found": 1, "playlists": 0, "items": 0, "unmatched": 2, "tombstoned": 1})
        self.assertFalse(self.rows(self.db))
        self.assertIn("filename-derived IDs", self.command())
        self.assertEqual(self.rows(self.db), [("takeout:Unknown", 1, "video", None, "unknown", "takeout")])
        self.assertEqual([r[0] for r in self.db.execute("SELECT video_id FROM videos")], ["video"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM playlist_tombstones").fetchone()[0], 2)

    def test_zip_respects_caller_transaction(self) -> None:
        self.export("PL1,Mix,public\n", {"Mix": "one,2020-01-01\n"})
        with self.assertRaisesRegex(RuntimeError, "cancel"), self.db:
            core.import_takeout_playlists_zip(self.db, self.archive)
            self.assertEqual(len(self.rows(self.db)), 1)
            raise RuntimeError("cancel")
        self.assertFalse(self.rows(self.db))
        self.assertFalse(self.db.execute("SELECT 1 FROM playlists").fetchall())


    def test_both_commands_enrich_scanned_dates_without_replacing_current_membership(self) -> None:
        self.export("PL1,Mix,private\n", {
            "Mix": "duplicate,2020-01-01\ncurrent,2020-02-01T04:00:00-08:00\nabsent,2020-03-01\n"
                   "known,2020-06-01\n",
        })
        for command in ("import-takeout", "import-history"):
            with self.subTest(command=command):
                database = self.root / (command + ".sqlite3")
                with closing(migrated_connection(database)) as db:
                    with db:
                        core.save_playlist_scan(db, "PL1", [
                            {"video_id": "current", "set_video_id": "first"},
                            {"video_id": "duplicate", "set_video_id": "second"},
                            {"video_id": "duplicate", "set_video_id": "third"},
                            {"video_id": "known", "set_video_id": "fourth"},
                        ], "ok", "")
                        db.execute("UPDATE playlist_items SET membership_state='retained_unavailable' WHERE position=3")
                        db.execute("UPDATE playlist_items SET added_at='2023-01-02', added_at_source='music_web' "
                                   "WHERE video_id='known'")
                    identity = """SELECT rowid, position, set_video_id, video_id, source_quality,
                                         membership_state, first_seen_at FROM playlist_items ORDER BY position"""
                    before = list(db.execute(identity))
                    for _ in range(2):
                        self.command(command, database=database)
                        self.assertEqual(list(db.execute(identity)), before)
                        self.assertEqual(list(map(tuple, db.execute(
                            "SELECT video_id, added_at, added_at_source FROM playlist_items "
                            "WHERE added_at IS NOT NULL ORDER BY position"
                        ))), [("current", "2020-02-01T12:00:00Z", "takeout"), ("known", "2023-01-02", "music_web")])
                    self.assertIsNotNone(db.execute("SELECT 1 FROM videos WHERE video_id='absent'").fetchone())
                    self.assertEqual(core.worker_queue_count(db), 0)

    def test_bom_and_root_playlist_paths_work_in_both_formats(self) -> None:
        self.export("PL1,Musik,public\n", {"Musik": "video,2024-01-01\n"}, bom=True)
        self.command()
        with zipfile.ZipFile(self.archive, "w") as zf:
            for path in self.folder.iterdir():
                zf.write(path, "playlists/" + path.name)
        with closing(migrated_connection(self.root / "zip.db")) as other, other:
            self.assertEqual(core.import_takeout_playlists_zip(other, self.archive)["items"], 1)
            self.assertEqual(self.rows(other), self.rows(self.db))

    def test_both_imports_roll_back_headers_and_close_on_member_failure(self) -> None:
        self.export("PL1,First,private\nPL2,Second,unlisted\n", {"First": "one,\n", "Second": "two,\n"})
        with self.db:
            self.db.execute("""
                CREATE TRIGGER fail_second BEFORE INSERT ON playlist_items WHEN NEW.playlist_id='PL2'
                BEGIN SELECT RAISE(ABORT,'fixture failure'); END
            """)
        for command in ("import-takeout", "import-history"):
            with self.subTest(command=command):
                conn = core.connect(self.database)
                with patch.object(core, "connect", return_value=conn):
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture failure"):
                        self.command(command)
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
                for table in ("playlist_items", "playlists", "videos"):
                    self.assertIsNone(self.db.execute(f"SELECT 1 FROM {table}").fetchone())
