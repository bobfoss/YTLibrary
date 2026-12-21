from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yt_library import core
from yt_library.playlist_membership import reconcile_memberships

from tests.support import counted_id_type, migrated_connection


class PlaylistAddedDateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.conn = migrated_connection(Path(self.temp_dir.name) / "library.sqlite3")
        self.addCleanup(self.conn.close)

    def scan(self, video_ids: list[str | None], *, observed_at: str = "2026-10-19T20:00:00Z") -> None:
        with patch("yt_library.core.utc_now", return_value=observed_at), self.conn:
            core.save_playlist_scan(
                self.conn,
                "PLdates",
                [
                    {
                        "video_id": video_id,
                        "position": 100 + index,
                        "title": "Fresh title" if video_id else "",
                        "availability": "public" if video_id else "unavailable",
                    }
                    for index, video_id in enumerate(video_ids)
                ],
                "ok",
                "",
            )

    def set_date(self, position: int, added_at: str | None, source: str = "youtube") -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE playlist_items SET added_at = ?, source_quality = ?
                WHERE playlist_id = 'PLdates' AND position = ?
                """,
                (added_at, source, position),
            )

    def dates(self) -> list[tuple[str | None, str | None]]:
        return [
            (row["video_id"], row["added_at"])
            for row in self.conn.execute(
                """
                SELECT video_id, added_at FROM playlist_items
                WHERE playlist_id = 'PLdates' ORDER BY position
                """
            )
        ]

    def test_repeated_no_op_scans_preserve_dates_from_all_existing_sources(self) -> None:
        self.scan(["takeout", "api", "scanned", "unknown", "empty"])
        self.set_date(1, "2025-06-12T17:02:03Z", "takeout")
        self.set_date(2, "2026-09-01T01:02:03Z", "youtube_api")
        self.set_date(3, "2026-10-01T04:05:06Z")
        self.set_date(5, "")
        expected = [
            ("takeout", "2025-06-12T17:02:03Z"),
            ("api", "2026-09-01T01:02:03Z"),
            ("scanned", "2026-10-01T04:05:06Z"),
            ("unknown", None),
            ("empty", None),
        ]
        with self.conn:
            self.conn.execute(
                "UPDATE playlists SET last_changed_at = '2026-10-01T04:05:06Z' WHERE playlist_id = 'PLdates'"
            )
        for observed_at in ("2026-10-20T20:00:00Z", "2026-10-21T20:00:00Z"):
            self.scan(["takeout", "api", "scanned", "unknown", "empty"], observed_at=observed_at)
            self.assertEqual(self.dates(), expected)
            self.assertEqual(
                self.conn.execute("SELECT last_changed_at FROM playlists WHERE playlist_id = 'PLdates'").fetchone()[0],
                "2026-10-01T04:05:06Z",
            )
            self.assertTrue(all(row[0] == "youtube" for row in self.conn.execute("SELECT source_quality FROM playlist_items")))

    def test_unique_dates_follow_video_ids_through_reorder_and_insertions(self) -> None:
        self.scan(["one", "two"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        self.set_date(2, "2025-02-01T02:00:00Z")
        self.scan(["two", "new", "one"])
        self.assertEqual(self.dates(), [
            ("two", "2025-02-01T02:00:00Z"),
            ("new", None),
            ("one", "2025-01-01T01:00:00Z"),
        ])

    def test_duplicate_dates_survive_unchanged_membership_in_their_own_slots(self) -> None:
        self.scan(["repeated", "other", "repeated"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        self.set_date(3, "2025-02-01T02:00:00Z")
        for _ in range(2):
            self.scan(["repeated", "other", "repeated"])
            self.assertEqual(self.dates(), [
                ("repeated", "2025-01-01T01:00:00Z"),
                ("other", None),
                ("repeated", "2025-02-01T02:00:00Z"),
            ])

    def test_changed_duplicate_membership_does_not_guess_occurrence_dates(self) -> None:
        for after in (
            ["repeated", "repeated", "other"],
            ["repeated", "other"],
            ["repeated", "other", "repeated", "repeated"],
        ):
            with self.subTest(after=after):
                self.scan(["repeated", "other", "repeated"])
                self.set_date(1, "2025-01-01T01:00:00Z")
                self.set_date(2, "2025-03-01T03:00:00Z")
                self.set_date(3, "2025-02-01T02:00:00Z")
                self.scan(after)
                self.assertEqual(self.dates(), [
                    ("repeated", "2025-01-01T01:00:00Z"),
                    ("other", "2025-03-01T03:00:00Z"),
                    ("repeated", "2025-02-01T02:00:00Z"),
                ])
                self.assertEqual(self.conn.execute("SELECT scan_status FROM playlist_scans").fetchone()[0], "error")

    def test_new_duplicate_cannot_inherit_a_single_existing_date(self) -> None:
        self.scan(["repeated"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        self.scan(["repeated", "repeated"])
        self.assertEqual(self.dates(), [("repeated", "2025-01-01T01:00:00Z")])

    def test_hidden_slots_never_match_dates_by_position(self) -> None:
        self.scan(["known", None])
        self.set_date(1, "2025-01-01T01:00:00Z", "takeout")
        self.set_date(2, "2025-02-01T02:00:00Z")
        self.scan([None, "new"])
        self.assertEqual(self.dates(), [
            (None, None),
            ("new", None),
            ("known", "2025-01-01T01:00:00Z"),
        ])
        self.assertEqual(
            self.conn.execute("SELECT membership_state FROM playlist_items WHERE video_id = 'known'").fetchone()[0],
            "retained_unavailable",
        )
        self.scan(["known", "new"])
        self.assertEqual(self.dates(), [("known", "2025-01-01T01:00:00Z"), ("new", None)])

    def test_removed_then_readded_member_does_not_reuse_an_old_date(self) -> None:
        self.scan(["one"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        self.scan([])
        self.scan(["one"])
        self.assertEqual(self.dates(), [("one", None)])

    def test_retained_duplicate_is_not_a_unique_date_match(self) -> None:
        self.scan(["one"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO playlist_items(
                    playlist_id, position, video_id, membership_state, source_quality, added_at
                ) VALUES ('PLdates', 2000, 'one', 'retained_unavailable', 'takeout', '2025-02-01T02:00:00Z')
                """
            )
        self.scan(["one"])
        self.assertEqual(self.dates(), [("one", "2025-01-01T01:00:00Z"), ("one", "2025-02-01T02:00:00Z")])

    def test_membership_rows_survive_noop_and_reorder(self) -> None:
        self.scan(["one", "two"])
        def snapshot():
            return {row["video_id"]: (row["rowid"], row["updated_at"]) for row in self.conn.execute("SELECT rowid, * FROM playlist_items")}
        before = snapshot()
        self.scan(["one", "two"], observed_at="2026-10-20T20:00:00Z")
        self.assertEqual(snapshot(), before)
        self.scan(["two", "one"], observed_at="2026-10-21T20:00:00Z")
        self.assertEqual({key: value[0] for key, value in snapshot().items()}, {key: value[0] for key, value in before.items()})

    def test_reconciliation_matches_each_occurrence_with_bounded_comparisons(self) -> None:
        CountedId = counted_id_type()

        size = 256
        for pattern in ("video", "occurrence", "duplicate"):
            with self.subTest(pattern=pattern), self.conn:
                playlist = "PL" + pattern
                rows = [{"video_id": f"v{i}" if pattern != "duplicate" else "same",
                         "set_video_id": str(i) if pattern == "occurrence" else ""} for i in range(size)]
                core.save_playlist_scan(self.conn, playlist, rows, "ok", "")
                counted = [{key: CountedId(value) for key, value in row.items()} for row in rows]
                start = self.conn.total_changes
                CountedId.comparisons = 0
                reconcile_memberships(self.conn, playlist, counted, "2026-11-01T00:00:00Z")
                self.assertEqual(self.conn.total_changes, start)
                self.assertLess(CountedId.comparisons, size * 25)

    def test_first_seen_only_for_new_members_after_baseline(self) -> None:
        self.scan(["existing"])
        self.scan(["existing"], observed_at="2026-10-20T20:00:00Z")
        self.assertIsNone(self.conn.execute("SELECT first_seen_at FROM playlist_items").fetchone()[0])
        self.scan(["new", "existing"], observed_at="2026-10-21T20:00:00Z")
        self.assertEqual(dict(self.conn.execute("SELECT video_id, first_seen_at FROM playlist_items")), {"existing": None, "new": "2026-10-21T20:00:00Z"})
        self.scan(["existing", "new"], observed_at="2026-10-22T20:00:00Z")
        self.assertEqual(self.conn.execute("SELECT first_seen_at FROM playlist_items WHERE video_id='new'").fetchone()[0], "2026-10-21T20:00:00Z")

    def test_occurrence_ids_preserve_duplicate_dates_on_reorder(self) -> None:
        self.scan(["one", "one"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        self.set_date(2, "2025-02-01T01:00:00Z")
        with self.conn:
            self.conn.execute("UPDATE playlist_items SET set_video_id=CASE position WHEN 1 THEN 'a' ELSE 'b' END")
            core.save_playlist_scan(self.conn, "PLdates", [{"video_id": "one", "set_video_id": "b"}, {"video_id": "one", "set_video_id": "a"}], "ok", "")
        self.assertEqual(self.dates(), [("one", "2025-02-01T01:00:00Z"), ("one", "2025-01-01T01:00:00Z")])

    def scan_occurrences(self, *items: tuple[str | None, str]) -> tuple[str, str]:
        with self.conn:
            core.save_playlist_scan(self.conn, "PLdates", [
                {"video_id": video_id, "set_video_id": set_id} for video_id, set_id in items
            ], "ok", "")
        status, error = self.conn.execute(
            "SELECT scan_status, scan_error FROM playlist_scans WHERE playlist_id='PLdates'"
        ).fetchone()
        return status, error

    def membership(self) -> list:
        return self.conn.execute(
            "SELECT rowid, * FROM playlist_items WHERE playlist_id='PLdates' ORDER BY position"
        ).fetchall()

    def test_repeated_or_conflicting_occurrence_claims_never_replace_membership(self) -> None:
        self.assertEqual(self.scan_occurrences(("one", "a"), ("two", "b")), ("ok", ""))
        self.set_date(1, "2025-01-01")
        self.set_date(2, "2025-02-01")
        before = self.membership()
        for items in (
            (("one", "a"), ("two", "a")),
            (("one", "x"), ("two", "x")),
            (("one", "a"), ("one", "a")),
            (("two", "a"), ("one", "b")),
            ((None, "x"), (None, "x")),
        ):
            with self.subTest(items=items):
                status, error = self.scan_occurrences(*items)
                self.assertEqual(status, "error")
                self.assertIn("occurrence", error)
                self.assertEqual(self.membership(), before)
        self.assertEqual(self.scan_occurrences(("two", "b"), ("one", "a")), ("ok", ""))
        self.assertEqual(self.dates(), [("two", "2025-02-01"), ("one", "2025-01-01")])

    def test_an_ambiguous_stored_occurrence_is_not_a_new_one(self) -> None:
        self.scan(["one", "two"])
        self.set_date(1, "2025-01-01")
        with self.conn:
            self.conn.execute("UPDATE playlist_items SET set_video_id='ambiguous'")
        before = self.membership()
        self.assertEqual(self.scan_occurrences(("one", "ambiguous"), ("two", "new"))[0], "error")
        self.assertEqual(self.membership(), before)

    def test_mixed_duplicate_evidence_cannot_transfer_an_existing_occurrence_date(self) -> None:
        self.scan_occurrences(("one", "a"), ("one", ""))
        self.set_date(1, "2025-01-01")
        self.set_date(2, "2025-02-01")
        before = self.membership()
        for items in ((("one", "x"), ("one", "")), (("one", ""), ("one", "a"))):
            with self.subTest(items=items):
                self.assertEqual(self.scan_occurrences(*items)[0], "error")
                self.assertEqual(self.membership(), before)
        self.assertEqual(self.scan_occurrences(("one", "a"), ("one", "b")), ("ok", ""))
        self.assertEqual(self.dates(), [("one", "2025-01-01"), ("one", "2025-02-01")])
        self.assertEqual(self.scan_occurrences(("one", "c"), ("one", "b")), ("ok", ""))
        self.assertEqual(self.dates(), [("one", None), ("one", "2025-02-01")])
        rows = self.membership()
        self.assertTrue(rows[0]["first_seen_at"])
        self.assertEqual(rows[1]["rowid"], before[1]["rowid"])

    def test_hidden_slot_cannot_overwrite_a_different_explicit_occurrence(self) -> None:
        self.scan_occurrences((None, "a"), (None, ""))
        self.set_date(1, "2025-01-01")
        before = self.membership()
        self.assertEqual(self.scan_occurrences((None, "b"), (None, ""))[0], "error")
        self.assertEqual(self.membership(), before)
        self.assertEqual(self.scan_occurrences((None, "a"), (None, "b")), ("ok", ""))
        self.assertEqual(self.dates(), [(None, "2025-01-01"), (None, None)])

    def test_incomplete_observation_does_not_delete_missing_members(self) -> None:
        self.scan(["one", "two"])
        self.set_date(2, "2025-01-01")
        with self.conn:
            core.save_playlist_scan(self.conn, "PLdates", [{"video_id": "one"}], "ok", "", {"video_count": 2})
        self.assertEqual(self.dates(), [("one", None), ("two", "2025-01-01")])
        self.assertEqual(self.conn.execute("SELECT membership_state FROM playlist_items WHERE video_id='two'").fetchone()[0], "current")

    def test_dates_are_scoped_to_the_playlist(self) -> None:
        self.scan(["one"])
        with self.conn:
            self.conn.execute("INSERT INTO playlists(playlist_id) VALUES ('PLother')")
            self.conn.execute(
                """
                INSERT INTO playlist_items(playlist_id, position, video_id, added_at)
                VALUES ('PLother', 1, 'one', '2025-01-01T01:00:00Z')
                """
            )
        self.scan(["one"])
        self.assertEqual(self.dates(), [("one", None)])

    def test_error_and_header_only_observations_leave_member_dates_alone(self) -> None:
        self.scan(["one"])
        self.set_date(1, "2025-01-01T01:00:00Z")
        with self.conn:
            core.save_playlist_scan_error(self.conn, "PLdates", "Incomplete result")
        self.assertEqual(self.dates(), [("one", "2025-01-01T01:00:00Z")])
        with self.conn:
            core.save_playlist_metadata_observation(
                self.conn, "PLdates", {"title": "Header only", "video_count": 1}
            )
        self.assertEqual(self.dates(), [("one", "2025-01-01T01:00:00Z")])


if __name__ == "__main__":
    unittest.main()
