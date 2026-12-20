"""Account import preserves occupied slots and uses the ordinary date evidence rules."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from tests.library_fixture import PLAYLIST, VIDEO, create_library
from yt_library.core import save_youtube_data_api_snapshot
from yt_library.database import connect
from yt_library.youtube_data_api import YouTubeAccountSnapshot, YouTubePlaylist, YouTubePlaylistItem


DATE = "2023-01-02T03:04:05Z"
FIRST = "example9998"
SECOND = "example9999"


class SnapshotDateTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = create_library(root / "library").with_name("yt_library.sqlite3")
        self.conn = self.enterContext(closing(connect(db)))

    def save(self, *items, playlist_id=PLAYLIST) -> dict[str, int]:
        playlist = YouTubePlaylist(
            playlist_id, "Album", "", "", "private", "", len(items),
            tuple(YouTubePlaylistItem(playlist_id, video, position, "Title", date, occurrence)
                  for video, position, date, occurrence in items),
        )
        with self.conn:
            return save_youtube_data_api_snapshot(self.conn, YouTubeAccountSnapshot((), (playlist,)))

    def members(self) -> dict[int, tuple]:
        return {r[0]: tuple(r[1:]) for r in self.conn.execute("""
            SELECT position, video_id, added_at, added_at_source, set_video_id, membership_state
            FROM playlist_items WHERE playlist_id=? ORDER BY position
        """, (PLAYLIST,))}

    def test_only_unambiguous_valid_dates_get_a_source_on_insert_and_retry(self) -> None:
        original = self.members()
        rows = (
            (FIRST, 6, DATE, "shared"), (SECOND, 7, DATE, "shared"),
            ("example9981", 8, "3000-01-01T00:00:00Z", "future"),
            ("example9982", 9, "", ""), ("example9983", 10, "not a date", "invalid"),
            ("example9984", 11, "2023-01-01T19:04:05-08:00", "valid"),
        )
        first = self.save(*rows)
        self.assertEqual(first["playlist_items_inserted"], len(rows))
        state = self.members()
        for position in range(6, 11):
            self.assertEqual(state[position][1:4], (None, "unknown", ""), position)
        self.assertEqual(state[11][1:4], (DATE, "youtube_api", "valid"))
        last_changed, = self.conn.execute("SELECT last_changed_at FROM playlists WHERE playlist_id=?", (PLAYLIST,)).fetchone()
        self.assertTrue(last_changed)
        self.assertLess(last_changed, "3000")
        self.assertEqual({pos: state[pos] for pos in original}, original)
        second = self.save(*rows)
        self.assertEqual(second["playlist_items_inserted"], 0)
        self.assertEqual(self.members(), state)
        self.save((FIRST, 6, DATE, "unique"))
        self.assertEqual(self.members()[6][1:4], (DATE, "youtube_api", "unique"))

    def test_repeat_video_and_existing_occurrence_cannot_donate_their_dates(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE playlist_items SET set_video_id='existing' WHERE position=2")
        self.save((VIDEO, 6, DATE, ""), (FIRST, 7, DATE, "existing"))
        state = self.members()
        self.assertEqual(state[2][1:4], (None, "unknown", "existing"))
        for pos in (1, 4, 6, 7):
            self.assertEqual(state[pos][1:4], (None, "unknown", ""))

    def test_position_conflicts_do_not_replace_members_or_guess_an_ambiguous_date(self) -> None:
        original = self.members()
        stats = self.save(
            (FIRST, 5, DATE, "missing"), ("example0002", 1, DATE, "unique"),
            (SECOND, 6, DATE, "a"), (SECOND, 7, "2024-01-01", "b"),
        )
        current = self.members()
        self.assertEqual(stats["playlist_items_unmatched"], 1)
        self.assertEqual(current[5], original[5])
        self.assertEqual(current[1], original[1])
        self.assertEqual(current[2], ("example0002", DATE, "youtube_api", "unique", "current"))
        self.assertEqual(current[3], original[3])
        self.assertEqual(current[6][1:4], (None, "unknown", ""))
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT worker_type, playlist_id FROM worker_queue"
        )], [("playlist", PLAYLIST)])

    def test_unidentified_items_and_playlists_do_not_create_members(self) -> None:
        before = self.members()
        self.save(("", 6, DATE, "missing"))
        self.save((FIRST, 7, DATE, ""), playlist_id="")
        self.assertEqual(self.members(), before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0], 1)
