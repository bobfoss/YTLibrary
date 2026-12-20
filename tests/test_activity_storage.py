"""Collision, overlap, rollback and reconciliation at the activity write boundary."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.support import migrated_connection
from yt_library import core
from yt_library.sources.my_activity import MyActivitySubscriptionEvent, MyActivityWatchEvent
from yt_library.storage import my_activity as activity


STAMP = "2026-07-30T01:50:34.250001Z"
LATER = "2026-07-30T01:50:34.250002Z"
VIDEO = "abcdefghijk"
CHANNEL = "UC" + "a" * 22
WATCH = MyActivityWatchEvent("watch", VIDEO, STAMP, "Track", "https://youtu.be/" + VIDEO)
SUB = MyActivitySubscriptionEvent("subscription", CHANNEL, STAMP, "Artist", "https://youtube.com/channel/" + CHANNEL)


class ReconciliationBoundaryTests(unittest.TestCase):
    def test_matcher_loads_without_the_runtime_and_has_one_owner(self) -> None:
        code = """
import sys
from yt_library import history_reconciliation as matcher, time_utils
from yt_library.storage import my_activity
for layer in ("core", "cli", "workers", "plugins", "server", "sources", "cookie_files", "config", "network", "database"):
    assert "yt_library." + layer not in sys.modules, layer

from yt_library import cli, core, server
from yt_library.workers import account, history
assert core.save_my_activity_events is cli.save_my_activity_events is account.save_my_activity_events
assert core.save_my_activity_events is my_activity.save_my_activity_events
for name in ("history_instant_key", "merge_my_activity_takeout_duplicates",
             "rebuild_history_reconciliation", "refresh_exact_history_dates"):
    assert getattr(core, name) is getattr(matcher, name), name
assert server.rebuild_history_reconciliation is history.rebuild_history_reconciliation is matcher.rebuild_history_reconciliation
assert server.refresh_exact_history_dates is matcher.refresh_exact_history_dates
assert server.valid_timezone_name is core.valid_timezone_name is time_utils.valid_timezone_name
assert core.local_date_for_utc_instant is matcher.local_date_for_utc_instant is time_utils.local_date_for_utc_instant
"""
        subprocess.run([sys.executable, "-B", "-c", code], check=True, timeout=15)


class ActivityStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(migrated_connection(self.root / "events.sqlite3")))

    def stored(self) -> dict[str, list[tuple]]:
        return {
            table: [tuple(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("videos", "channels", "my_activity_watch_events", "my_activity_subscription_events",
                          "history_events", "worker_queue")
        }

    def test_overlap_counts_distinct_preexisting_occurrences_not_ids_or_repeats(self) -> None:
        watch2 = replace(WATCH, event_id="watch2", watched_at=LATER)
        sub2 = replace(SUB, event_id="sub2", subscribed_at=LATER)
        with self.db:
            first = core.save_my_activity_events(self.db, [WATCH, WATCH], [SUB, SUB], "UTC")
        self.assertEqual((first["first_collection"], first["known_before"], first["overlap_events"]), (True, 0, 0))
        self.assertEqual((first["watch_inserted"], first["watch_existing"]), (1, 1))
        self.assertEqual((first["subscription_inserted"], first["subscription_existing"]), (1, 1))
        with self.db:
            second = core.save_my_activity_events(
                self.db,
                [watch2, watch2, replace(WATCH, event_id="new-token", title="", url=""), WATCH],
                [SUB, sub2, replace(SUB, event_id="new-identity", title="Revised", url="")],
                "UTC",
            )
        self.assertEqual((second["first_collection"], second["known_before"], second["overlap_events"]), (False, 2, 2))
        self.assertEqual((second["watch_inserted"], second["watch_existing"]), (1, 3))
        self.assertEqual((second["subscription_inserted"], second["subscription_existing"]), (1, 2))
        self.assertEqual(second["new_watch_video_ids"], [VIDEO])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM history_events").fetchone()[0], 2)
        saved = self.db.execute("SELECT * FROM my_activity_subscription_events WHERE event_id=?", (SUB.event_id,)).fetchone()
        self.assertEqual((saved["observed_title"], saved["observed_url"]), ("Revised", SUB.url))
        channel = self.db.execute("SELECT subscribed_at, subscribed_at_source FROM channels").fetchone()
        self.assertEqual(tuple(channel), (LATER, "my_activity"))
        with self.db:
            empty = core.save_my_activity_events(self.db, [], [], "UTC")
        self.assertEqual((empty["known_before"], empty["overlap_events"], empty["first_collection"]), (4, 0, False))

    def test_reissued_ids_preserve_source_identity_first_collection_and_unobserved_fields(self) -> None:
        with patch.object(activity, "utc_now", return_value=STAMP), self.db:
            core.save_my_activity_events(self.db, [WATCH], [SUB])
        with patch.object(activity, "utc_now", return_value=LATER), self.db:
            stats = core.save_my_activity_events(
                self.db, [replace(WATCH, event_id="retry", title="", url="new watch")],
                [replace(SUB, event_id="retry", title="new artist", url="")],
            )
        self.assertEqual((stats["overlap_events"], stats["watch_existing"], stats["subscription_existing"]), (2, 1, 1))
        for table, event_id, title, url in (
            ("my_activity_watch_events", WATCH.event_id, WATCH.title, "new watch"),
            ("my_activity_subscription_events", SUB.event_id, "new artist", SUB.url),
        ):
            row, = self.db.execute(
                f"SELECT event_id, observed_title, observed_url, collected_at, updated_at FROM {table}"
            )
            self.assertEqual(tuple(row), (event_id, title, url, STAMP, LATER))

    def test_existing_id_conflict_wins_over_a_separate_matching_occurrence(self) -> None:
        later_watch = replace(WATCH, event_id="next-watch", watched_at=LATER)
        later_sub = replace(SUB, event_id="next-sub", subscribed_at=LATER)
        with self.db:
            core.save_my_activity_events(self.db, [WATCH, later_watch], [SUB, later_sub])
        before = self.stored()
        for watches, subs in (
            ([replace(later_watch, event_id=WATCH.event_id)], []),
            ([], [replace(later_sub, event_id=SUB.event_id)]),
        ):
            with self.subTest(watches=watches, subs=subs):
                with self.assertRaisesRegex(RuntimeError, "Stored My Activity identity conflicts"), self.db:
                    core.save_my_activity_events(self.db, watches, subs)
                self.assertEqual(self.stored(), before)

    def test_source_conflicts_roll_back_the_entire_batch(self) -> None:
        with self.db:
            core.save_my_activity_events(self.db, [WATCH], [SUB], "UTC")
        before = self.stored()
        for watches, subs in (
            ([replace(WATCH, watched_at=LATER)], []),
            ([replace(WATCH, video_id="other000000")], []),
            ([], [replace(SUB, subscribed_at=LATER)]),
            ([], [replace(SUB, channel_id="UC" + "b" * 22)]),
        ):
            with self.subTest(watches=watches, subs=subs):
                with self.assertRaisesRegex(RuntimeError, "Stored My Activity identity conflicts"), self.db:
                    core.save_my_activity_events(self.db, [replace(WATCH, event_id="fresh", watched_at=LATER), *watches], subs)
                self.assertEqual(self.stored(), before)

    def test_overlap_and_gap_use_original_sources_even_when_event_ids_cross_kinds(self) -> None:
        collision = replace(SUB, event_id=WATCH.event_id)
        with self.db:
            first = core.save_my_activity_events(self.db, [WATCH], [], "UTC")
            gap = core.save_my_activity_events(self.db, [], [collision, collision], "UTC")
            overlap = core.save_my_activity_events(self.db, [WATCH], [collision], "UTC")
        self.assertFalse(first["coverage_gap"])
        self.assertTrue(gap["coverage_gap"])
        self.assertEqual((gap["known_before"], gap["overlap_events"]), (1, 0))
        self.assertFalse(overlap["coverage_gap"])
        self.assertEqual((overlap["known_before"], overlap["overlap_events"]), (2, 2))

    def test_small_batch_does_not_materialize_the_entire_source_library(self) -> None:
        with self.db:
            core.upsert_video(self.db, VIDEO)
            self.db.executemany(
                "INSERT INTO my_activity_watch_events(event_id,video_id,watched_at) VALUES(?,?,?)",
                [(f"known-{i}", VIDEO, f"2025-01-01T00:00:00.{i:06d}Z") for i in range(1000)],
            )
        rows_read = []

        def count_row(cursor: sqlite3.Cursor, row: tuple) -> sqlite3.Row:
            rows_read.append(1)
            return sqlite3.Row(cursor, row)

        self.db.row_factory = count_row
        with self.db:
            stats = core.save_my_activity_events(self.db, [WATCH], [SUB], "UTC")
        self.assertEqual(stats["known_before"], 1000)
        self.assertLess(len(rows_read), 100)

    def test_a_conflicting_canonical_event_does_not_commit_source_evidence(self) -> None:
        with self.db:
            core.upsert_video(self.db, VIDEO)
            self.db.execute(
                "INSERT INTO history_events(event_id,video_id,watched_at,time_precision) VALUES(?,?,?,'exact')",
                (WATCH.event_id, VIDEO, "2026-07-30T01:40:34Z"),
            )
        before = self.stored()
        with self.assertRaisesRegex(RuntimeError, "Canonical history identity conflicts"), self.db:
            core.save_my_activity_events(self.db, [WATCH], [SUB], "UTC")
        self.assertEqual(self.stored(), before)

    def test_missing_subscription_parent_aborts_even_with_caller_deferred_foreign_keys(self) -> None:
        invalid = replace(SUB, event_id="missing-channel", channel_id="", url="")
        for defer in (False, True):
            with self.subTest(defer=defer):
                before = self.stored()
                with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"), self.db:
                    self.db.execute("BEGIN")
                    if defer:
                        self.db.execute("PRAGMA defer_foreign_keys=ON")
                    core.save_my_activity_events(self.db, [WATCH], [SUB, invalid], "UTC")
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(self.stored(), before)

    def test_activity_takes_precedence_and_only_newer_activity_can_advance_the_date(self) -> None:
        with self.db:
            core.upsert_channel(self.db, CHANNEL)
            self.db.execute("UPDATE channels SET subscribed_at='2026-08-02', subscribed_at_source='youtube_data_api'")
            for event, expected in (
                (SUB, STAMP), (replace(SUB, event_id="latest", subscribed_at=LATER), LATER), (SUB, LATER),
            ):
                core.save_my_activity_events(self.db, [], [event], "UTC")
                saved = self.db.execute("SELECT subscribed_at, subscribed_at_source FROM channels").fetchone()
                self.assertEqual(tuple(saved), (expected, "my_activity"))

    def test_caller_controls_commit_and_rollback_for_source_and_canonical_rows(self) -> None:
        self.db.execute("BEGIN")
        initial = self.stored()
        core.save_my_activity_events(self.db, [WATCH], [SUB], "UTC")
        self.assertTrue(self.db.in_transaction)
        self.assertNotEqual(self.stored(), initial)
        self.db.rollback()
        self.assertEqual(self.stored(), initial)

    def test_competing_sync_cannot_change_overlap_but_a_second_library_can_commit(self) -> None:
        other = self.enterContext(closing(core.connect(self.root / "events.sqlite3")))
        sibling = self.enterContext(closing(migrated_connection(self.root / "sibling.sqlite3")))
        results = []
        for conn in (other, sibling):
            conn.execute("PRAGMA busy_timeout=0")

        def competing_sync(sql: str) -> None:
            if results or not sql.strip().upper().startswith(("SELECT", "WITH")):
                return
            for conn in (other, sibling):
                try:
                    with conn:
                        core.save_my_activity_events(conn, [WATCH], [], "UTC")
                except sqlite3.OperationalError as exc:
                    results.append(exc.sqlite_errorcode)
                else:
                    results.append("committed")

        self.db.set_trace_callback(competing_sync)
        try:
            with self.db:
                stats = core.save_my_activity_events(self.db, [WATCH], [], "UTC")
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(results, [sqlite3.SQLITE_BUSY, "committed"])
        self.assertEqual((stats["known_before"], stats["overlap_events"], stats["watch_inserted"]), (0, 0, 1))
        with other:
            retry = core.save_my_activity_events(other, [WATCH], [], "UTC")
        self.assertEqual((retry["known_before"], retry["overlap_events"], retry["watch_inserted"]), (1, 1, 0))
        self.assertEqual(sibling.execute("SELECT COUNT(*) FROM history_events").fetchone()[0], 1)

    def test_reconciliation_and_date_refresh_reserve_only_the_selected_writer_before_reads(self) -> None:
        other = self.enterContext(closing(core.connect(self.root / "events.sqlite3")))
        sibling = self.enterContext(closing(migrated_connection(self.root / "sibling.sqlite3")))
        for conn in (other, sibling):
            conn.execute("PRAGMA busy_timeout=0")
            with conn:
                core.save_my_activity_events(conn, [WATCH], [], "UTC")
                conn.execute(
                    """INSERT INTO history_events(event_id,video_id,watch_date,time_precision,
                              youtube_ordinal,watch_progress_percent)
                       VALUES('date',?,'2026-07-30','date_only',3,10)""",
                    (VIDEO,),
                )
        before = self.stored()
        for operation, zone, sql in (
            (core.rebuild_history_reconciliation, "UTC",
             "UPDATE history_events SET watch_progress_percent=92 WHERE youtube_ordinal=3"),
            (core.refresh_exact_history_dates, "America/Los_Angeles",
             "UPDATE history_events SET watched_at='2026-08-04T00:01:47Z',watch_date='2026-08-03' WHERE event_id='watch'"),
        ):
            with self.subTest(operation=operation.__name__):
                results = []

                def compete(statement: str) -> None:
                    if results or not statement.strip().startswith("SELECT"):
                        return
                    for conn in (other, sibling):
                        try:
                            with conn:
                                changed = conn.execute(sql).rowcount
                        except sqlite3.OperationalError as exc:
                            results.append(exc.sqlite_errorcode)
                        else:
                            results.append(changed)

                self.db.set_trace_callback(compete)
                try:
                    operation(self.db, zone)
                    self.assertEqual(results, [sqlite3.SQLITE_BUSY, 1])
                    self.assertNotEqual(self.stored(), before)
                finally:
                    self.db.set_trace_callback(None)
                    self.db.rollback()
                self.assertEqual(self.stored(), before)

        with other:
            other.execute("UPDATE history_events SET watch_progress_percent=92 WHERE youtube_ordinal=3")
        with self.db:
            self.assertEqual(core.rebuild_history_reconciliation(self.db, "UTC")["matched"], 1)
        self.assertEqual(other.execute("SELECT watch_progress_percent FROM history_events").fetchone()[0], 92)

    def test_missing_canonical_row_counts_as_new_watch_but_preexisting_source_evidence(self) -> None:
        with self.db:
            core.save_my_activity_events(self.db, [WATCH], [], "UTC")
            self.db.execute("DELETE FROM history_events")
            result = core.save_my_activity_events(self.db, [WATCH], [], "UTC")
        self.assertEqual((result["known_before"], result["overlap_events"], result["watch_inserted"]), (1, 1, 1))
        self.assertEqual(result["new_watch_video_ids"], [VIDEO])

    def add_takeout(self, name: str, *, ordinal: int | None = None) -> None:
        self.db.execute(
            """INSERT INTO history_events(
                   event_id,video_id,watched_at,time_precision,takeout_history_key,takeout_row_key,
                   youtube_ordinal,watch_progress_percent,watch_resume_seconds,observed_at,imported_at
               ) VALUES(?,?,?,'exact',?,?,?,70,123,?,'2020-01-01T00:00:00Z')""",
            (name, VIDEO, STAMP, "archive", name, ordinal, LATER),
        )

    def test_merge_never_guesses_between_occurrences_or_discards_conflicting_evidence(self) -> None:
        for reason in ("repeat", "existing_takeout", "other_ordinal", "two_export_rows"):
            with self.subTest(reason=reason):
                self.db.execute("BEGIN")
                core.save_my_activity_events(self.db, [WATCH], [], "UTC")
                if reason == "repeat":
                    core.save_my_activity_events(self.db, [replace(WATCH, event_id="again", watched_at=LATER)], [], "UTC")
                elif reason == "existing_takeout":
                    self.db.execute("UPDATE history_events SET takeout_history_key='earlier',takeout_row_key='earlier'")
                elif reason == "other_ordinal":
                    self.db.execute("UPDATE history_events SET youtube_ordinal=4")
                else:
                    self.add_takeout("extra")
                self.add_takeout("export", ordinal=7)
                before = self.stored()
                self.assertEqual(core.merge_my_activity_takeout_duplicates(self.db), {"merged": 0, "ambiguous": 1})
                self.assertEqual(self.stored(), before)
                self.db.rollback()

    def test_unambiguous_takeout_merge_retains_playback_from_the_youtube_occurrence(self) -> None:
        with self.db:
            core.save_my_activity_events(self.db, [WATCH], [], "UTC")
            self.add_takeout("export", ordinal=3)
            self.assertEqual(core.merge_my_activity_takeout_duplicates(self.db), {"merged": 1, "ambiguous": 0})
        row, = self.db.execute("SELECT * FROM history_events")
        self.assertEqual((row["event_id"], row["my_activity_event_id"], row["takeout_row_key"]), ("watch", "watch", "export"))
        self.assertEqual((row["youtube_ordinal"], row["watch_progress_percent"], row["watch_resume_seconds"]), (3, 70, 123))
        self.assertEqual((row["observed_at"], row["imported_at"]), (LATER, "2020-01-01T00:00:00Z"))
        self.assertEqual(row["source_type"], "takeout_my_activity_youtube")

    def test_date_only_matches_are_one_to_one_in_youtube_order_and_skip_unknown_dates(self) -> None:
        with self.db:
            core.save_my_activity_events(self.db, [WATCH, replace(WATCH, event_id="later", watched_at=LATER)], [], "UTC")
            self.db.executemany(
                """INSERT INTO history_events(event_id,video_id,watch_date,time_precision,youtube_ordinal,watch_progress_percent)
                   VALUES(?,?,?,'date_only',?,?)""",
                [(f"yt-{n}", VIDEO, "2026-07-30" if n else None, n, n * 10) for n in reversed(range(4))],
            )
            report = core.rebuild_history_reconciliation(self.db, "UTC")
        self.assertEqual(report, {"rows": 4, "matched": 2, "takeout": 0, "my_activity": 2, "exact": 2, "youtube": 4})
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT event_id,youtube_ordinal,watch_progress_percent FROM history_events ORDER BY youtube_ordinal"
        )], [("yt-0", 0, 0), ("later", 1, 10), ("watch", 2, 20), ("yt-3", 3, 30)])
        self.assertEqual(core.rebuild_history_reconciliation(self.db, "UTC")["matched"], 0)

    def test_timezone_boundaries_and_equal_timestamps_resolve_per_library(self) -> None:
        sibling = self.enterContext(closing(migrated_connection(self.root / "sibling.sqlite3")))
        for db, zone, date, other in (
            (self.db, "UTC", "2026-07-30", "2026-07-29"),
            (sibling, "America/Los_Angeles", "2026-07-29", "2026-07-30"),
        ):
            with self.subTest(zone=zone), db:
                core.upsert_video(db, VIDEO)
                db.executemany(
                    """INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision,
                               takeout_history_key,takeout_row_key)
                       VALUES(?,?,?,'2026-07-30','exact','takeout',?)""",
                    [(key, VIDEO, STAMP, key) for key in ("z", "a")],
                )
                db.executemany(
                    """INSERT INTO history_events(event_id,video_id,watch_date,time_precision,
                               youtube_ordinal,watch_progress_percent,watch_resume_seconds,observed_at)
                       VALUES(?,?,?,'date_only',?,?,?,?)""",
                    [("other", VIDEO, other, 1, 33, 66, LATER), ("match", VIDEO, date, 2, 77, 155, STAMP)],
                )
                stats = core.rebuild_history_reconciliation(db, zone)
                self.assertEqual(stats, {"rows": 3, "exact": 2, "youtube": 2, "takeout": 2, "my_activity": 0, "matched": 1})
                self.assertEqual([tuple(r) for r in db.execute(
                    """SELECT event_id,youtube_ordinal,watch_progress_percent,watch_resume_seconds,observed_at
                       FROM history_events ORDER BY event_id"""
                )], [("a", 2, 77, 155, STAMP), ("other", 1, 33, 66, LATER), ("z", None, 0, 0, None)])

    def test_repeated_playback_visits_each_exact_candidate_once(self) -> None:
        size = 100
        with self.db:
            core.upsert_video(self.db, VIDEO)
            self.db.executemany(
                """INSERT INTO history_events(event_id,video_id,watched_at,time_precision,takeout_history_key)
                   VALUES(?,?,?,'exact','archive')""",
                [(f"exact-{n}", VIDEO, f"2026-07-30T12:00:00.{n:06d}Z") for n in range(size)],
            )
            self.db.executemany(
                """INSERT INTO history_events(event_id,video_id,watch_date,time_precision,youtube_ordinal)
                   VALUES(?,?,'2026-07-30','date_only',?)""",
                [(f"live-{n}", VIDEO, n) for n in range(size)],
            )

        class CountedRow(sqlite3.Row):
            reads = 0

            def __getitem__(self, key):
                if key == "event_id":
                    CountedRow.reads += 1
                return super().__getitem__(key)

        self.db.row_factory = CountedRow
        with self.db:
            stats = core.rebuild_history_reconciliation(self.db, "UTC")
        self.assertEqual((stats["rows"], stats["matched"]), (size, size))
        self.assertLess(CountedRow.reads, 5 * size)
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT event_id FROM history_events ORDER BY youtube_ordinal"
        )], [f"exact-{n}" for n in reversed(range(size))])

    def test_unrelated_sources_are_validated_without_loading_playback_fields(self) -> None:
        with self.db:
            core.save_my_activity_events(self.db, [WATCH], [], "UTC")
            self.add_takeout("export")
            self.db.execute("UPDATE history_events SET watched_at=? WHERE event_id='export'", ("2026-07-31T01:00:00Z",))
        columns = []

        def observe(cursor: sqlite3.Cursor, row: tuple) -> sqlite3.Row:
            columns.extend(item[0] for item in cursor.description)
            return sqlite3.Row(cursor, row)

        self.db.row_factory = observe
        with self.db:
            result = core.merge_my_activity_takeout_duplicates(self.db)
        self.db.row_factory = sqlite3.Row
        self.assertEqual(result, {"merged": 0, "ambiguous": 0})
        self.assertNotIn("watch_progress_percent", columns)
        for identity in ("watch", "export"):
            before = self.stored()
            with self.subTest(identity=identity), self.assertRaises(ValueError), self.db:
                self.db.execute("UPDATE history_events SET watched_at='malformed' WHERE event_id=?", (identity,))
                core.merge_my_activity_takeout_duplicates(self.db)
            self.assertEqual(self.stored(), before)

    def test_match_batches_span_multiple_sql_reads_without_losing_ambiguity(self) -> None:
        size = 517
        with self.db:
            core.upsert_video(self.db, VIDEO)
            self.db.executemany(
                "INSERT INTO my_activity_watch_events(event_id,video_id,watched_at) VALUES(?,?,?)",
                [(f"watch-{i}", VIDEO, f"2025-11-01T01:{i // 60:02d}:{i % 60:02d}.000750Z") for i in range(size)],
            )
            self.db.execute(
                """INSERT INTO history_events(event_id, video_id, watched_at, time_precision, my_activity_event_id)
                   SELECT event_id, video_id, watched_at, 'exact', event_id FROM my_activity_watch_events"""
            )
            self.db.execute(
                """INSERT INTO history_events(event_id, video_id, watched_at, time_precision, takeout_history_key,
                           takeout_row_key, youtube_ordinal, watch_progress_percent)
                   SELECT 't-' || event_id, video_id, substr(watched_at,1,19) || 'Z', 'exact', 't',
                          event_id, rowid, rowid % 100 FROM my_activity_watch_events"""
            )
            self.db.execute(
                """INSERT INTO history_events(event_id, video_id, watched_at, time_precision, takeout_history_key,
                           takeout_row_key) VALUES('extra',?,'2025-11-01T01:08:20+00:00','exact','t','extra')""",
                (VIDEO,),
            )
            reads = []
            self.db.set_trace_callback(lambda sql: reads.append(sql) if sql.lstrip().startswith("SELECT") else None)
            try:
                result = core.merge_my_activity_takeout_duplicates(self.db)
            finally:
                self.db.set_trace_callback(None)
        self.assertEqual(result, {"merged": size - 1, "ambiguous": 1})
        self.assertLess(len(reads), 20)
        rows = self.db.execute("SELECT * FROM history_events WHERE my_activity_event_id IS NOT NULL").fetchall()
        self.assertEqual(len(rows), size)
        for row in rows:
            n = int(row["event_id"].split("-")[1])
            if n == 500:
                self.assertIsNone(row["takeout_row_key"])
                self.assertIsNone(row["youtube_ordinal"])
            else:
                self.assertEqual(row["takeout_row_key"], row["event_id"])
                self.assertEqual((row["youtube_ordinal"], row["watch_progress_percent"]), (n + 1, (n + 1) % 100))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM history_events").fetchone()[0], size + 2)
