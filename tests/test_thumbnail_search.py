"""The manual playlist-title thumbnail lookup is independent of direct video recovery."""

from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import call, patch

from tests.library_fixture import PLAYLIST, VIDEO, create_library
from yt_library import cli, core, queries
from yt_library.config import config_path, load_config, save_config


OTHER = "example0002"
CANDIDATE = {"videoId": VIDEO, "status": "DELETED_FULL_META", "thumbnailArchiveUrl": "archived"}


class ThumbnailSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = create_library(root / "library")
        config = load_config(self.path)
        config.update(use_proxy=True, proxy="socks5h://proxy.invalid:1080")
        save_config(config)
        self.database = config_path(config, "database")
        self.conn = self.enterContext(closing(core.connect(self.database)))
        self.opener = self.enterContext(patch.object(core, "network_opener"))
        self.search = self.enterContext(patch.object(core, "archivarix_search_deleted", return_value=[]))
        self.cache = self.enterContext(patch.object(core, "cache_archivarix_thumbnail", return_value="file.jpg"))
        self.enterContext(patch.object(cli, "configure_request_pacing"))
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def collect(self, *args) -> None:
        code = cli.main(["--config", str(self.path), "archivarix-thumbnails", *args])
        self.assertEqual(code, 0)

    def add_playlist(self, key: str, title: str, video_id: str | None, old_count: int) -> None:
        self.conn.execute("INSERT INTO playlists(playlist_id,title) VALUES(?,?)", (key, title))
        self.conn.execute(
            "INSERT INTO playlist_items(playlist_id,position,video_id,membership_state) VALUES(?,1,?,?)",
            (key, video_id, "retained_unavailable" if video_id else "unresolved_unavailable"),
        )
        self.conn.execute("INSERT INTO playlist_scans(playlist_id,scanned_at,unavailable_count) VALUES(?,?,?)",
                          (key, "2024-01-01", old_count))

    def test_titles_and_limit_follow_current_collection_counts_not_scan_history(self) -> None:
        with self.conn:
            self.add_playlist("PLold", "Previously lost", VIDEO, 200)
            self.add_playlist("PLmember", "Members", OTHER, 100)
            self.add_playlist("PLunknown", "Unknown slot", None, 0)
            self.add_playlist("PLlost", "Current loss", "example0003", 0)
            self.add_playlist("PLremoved", "Removed", "example0003", 8)
            self.conn.execute("""UPDATE playlist_items SET source_quality='takeout',
                                 match_type='ambiguous_hidden_candidate' WHERE playlist_id='PLremoved'""")
        counts = queries.playlist_list_data(self.conn, unavailable_only=True)
        expected = {"Amber collection": 2, "Unknown slot": 1, "Current loss": 1}
        self.assertEqual({row["title"]: row["unavailable_count"] for row in counts["results"]}, expected)
        before = self.conn.execute("SELECT * FROM playlist_scans ORDER BY playlist_id").fetchall()
        self.collect("--limit", "2", "--page-size", "20")
        self.opener.assert_called_once_with("socks5h://proxy.invalid:1080")
        self.assertEqual(self.search.call_args_list, [
            call(title, page_size=20, opener=self.opener.return_value) for title in ("Amber collection", "Current loss")
        ])
        self.search.reset_mock()
        with self.conn:
            self.conn.execute("UPDATE videos SET availability='public', is_playable=1 WHERE video_id='example0003'")
        self.collect()
        self.assertEqual([c.args[0] for c in self.search.call_args_list], ["Amber collection", "Unknown slot"])
        self.assertEqual(self.conn.execute("SELECT * FROM playlist_scans ORDER BY playlist_id").fetchall(), before)

    def test_full_text_hits_preserve_media_and_do_not_create_library_videos(self) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO playlist_scans(playlist_id,scanned_at,unavailable_count) VALUES(?,?,1)",
                              (PLAYLIST, "2025-01-01"))
            self.conn.execute("UPDATE video_recovery SET media_available=1")
        self.search.return_value = [
            CANDIDATE, {"videoId": OTHER, "status": "DELETED", "thumbnailUrl": "fallback"},
            {"videoId": "outside0000", "status": "DELETED", "thumbnailUrl": "not-in-library"},
            {}, None, {"videoId": "example0003", "status": "LIVE"},
        ]
        self.cache.side_effect = ["saved.jpg", "", "external.jpg"]
        self.collect()
        self.assertEqual([(c.args[0], c.args[1]) for c in self.cache.call_args_list],
                         [(VIDEO, "archived"), (OTHER, "fallback"), ("outside0000", "not-in-library")])
        rows = self.conn.execute("""
            SELECT video_id, availability, is_playable, archivarix_status, media_available
            FROM videos LEFT JOIN video_recovery USING(video_id) ORDER BY video_id
        """).fetchall()
        self.assertEqual([tuple(r) for r in rows], [
            (VIDEO, "public", 1, "DELETED_FULL_META", 1), (OTHER, "subscriber_only", 0, "DELETED", None),
            ("example0003", "unavailable", 0, None, None),
        ])
        self.assertIn("Found 3 candidates and cached 2 thumbnails.", self.output.getvalue())
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        with self.conn:
            core.save_video_recovery(self.conn, VIDEO, CANDIDATE, "found", "")
        self.assertEqual(self.conn.execute("SELECT media_available FROM video_recovery WHERE video_id=?", (VIDEO,)).fetchone()[0], 0)

    def test_download_failures_do_not_hold_the_writer_or_publish_partial_rows(self) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO playlist_scans(playlist_id,scanned_at,unavailable_count) VALUES(?,?,1)",
                              (PLAYLIST, "2025-01-01"))
        self.search.return_value = [CANDIDATE, {**CANDIDATE, "videoId": OTHER}]
        before = self.conn.execute("SELECT * FROM video_recovery").fetchall()
        self.conn.execute("PRAGMA busy_timeout=5")

        def cache(video_id, *_args):
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
            if video_id == OTHER:
                raise OSError("disk full")
            return "ok.jpg"

        self.cache.side_effect = cache
        connection = self.enterContext(closing(core.connect(self.database)))
        with patch.object(core, "connect", return_value=connection):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.collect()
        self.assertEqual(self.conn.execute("SELECT * FROM video_recovery").fetchall(), before)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_failure_advances_to_the_next_playlist_and_bad_candidates_are_skipped(self) -> None:
        with self.conn:
            self.add_playlist("two", "Second", None, 1)
        self.search.side_effect = [TimeoutError("offline"), [
            {"videoId": VIDEO, "status": None}, {"videoId": "", "status": "DELETED"}, CANDIDATE,
        ]]
        self.collect()
        self.assertIn("ERROR Amber collection: offline", self.output.getvalue())
        self.assertIn("Found 1 candidates and cached 1 thumbnails.", self.output.getvalue())
        self.cache.assert_called_once()
        self.assertEqual(self.cache.call_args.args[0], VIDEO)

    def test_invalid_limits_are_rejected_before_contacting_the_provider(self) -> None:
        for args in (("--limit", "-1"), ("--page-size", "0")):
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "page-size"):
                self.collect(*args)
        self.opener.assert_not_called()
        self.search.assert_not_called()

    def test_failed_second_save_rolls_back_all_evidence_for_the_title(self) -> None:
        self.search.return_value = [CANDIDATE, {**CANDIDATE, "videoId": OTHER}]
        with self.conn:
            self.conn.execute("""
                CREATE TRIGGER fail_recovery BEFORE INSERT ON video_recovery
                WHEN NEW.video_id='example0002'
                BEGIN SELECT RAISE(FAIL, 'second save failed'); END
            """)
        before = self.conn.execute("SELECT * FROM video_recovery").fetchall()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second save failed"):
            self.collect()
        self.assertEqual(self.cache.call_count, 2)
        self.assertEqual(self.conn.execute("SELECT * FROM video_recovery").fetchall(), before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM videos WHERE thumbnail_path='file.jpg'").fetchone()[0], 0)

    def test_blank_titles_are_not_broad_searches_and_empty_results_are_harmless(self) -> None:
        with self.conn:
            self.add_playlist("untitled", " ", None, 1)
        self.collect()
        self.search.assert_called_once_with("Amber collection", page_size=50, opener=self.opener.return_value)
        self.cache.assert_not_called()
        self.assertIn("Found 0 candidates", self.output.getvalue())
