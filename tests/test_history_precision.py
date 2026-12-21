"""Compare whole-second exports with precise playback without changing either observation."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from tests.support import migrated_connection
from yt_library import core, queries
from yt_library.history import playback_order_key, playback_order_sql
from yt_library.history_projection import normalize_events, prepare_search_history, watch_summaries


WHOLE = "2026-11-23T03:00:00Z"
FRACTION = "2026-11-23T03:00:00.001500Z"
DAY = WHOLE[:10]
VIDEO = "abcdefghijk"


class HistoryPrecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(migrated_connection(root / "history.sqlite3")))
        self.db.execute("INSERT INTO videos(video_id,title,reaction) VALUES (?, 'Recording', 'LIKE')", (VIDEO,))
        self.db.executemany(
            """INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision,takeout_history_key)
               VALUES (?,?,?,?,'exact',?)""",
            [(name, VIDEO, instant, DAY, name) for name, instant in (("whole", WHOLE), ("part", FRACTION))],
        )

    def test_history_pages_preserve_native_order_and_only_sort_unanchored_instants(self) -> None:
        def pages(events=None) -> list[str]:
            return [
                queries.history_search_data(self.db, "", offset=i, limit=1, plugin_events=events)["watch"][0]["reconciled_id"]
                for i in range(2)
            ]

        overlay = normalize_events("music", [{"id": "other", "label": "Music"}])
        self.assertEqual(pages(), ["part", "whole"])
        self.assertEqual(pages(overlay), pages())
        self.db.execute("UPDATE history_events SET youtube_ordinal=CASE event_id WHEN 'whole' THEN 0 ELSE 1 END")
        self.assertEqual(pages(), ["whole", "part"])
        self.assertEqual(pages(overlay), pages())

    def test_latest_playback_is_consistent_across_views_and_preserves_source_precision(self) -> None:
        self.db.execute("INSERT INTO clips(clip_id,source_video_id,title) VALUES ('clip01',?,'Clip')", (VIDEO,))
        listens = normalize_events("music", [{"id": "other", "video_id": VIDEO}])
        for expected in (FRACTION, WHOLE, DAY):
            with self.subTest(expected=expected):
                card, = queries.omni_search_data(self.db, "", result_kinds={"video"})["results"]
                liked, = queries.video_collection_data(self.db, scope="liked")["results"]
                clip, = queries.omni_search_data(self.db, "", result_kinds={"clip"})["results"]
                summary = watch_summaries(self.db, listens)[VIDEO]
                self.assertEqual([card["item"]["latest_watch_at"], liked["latest_watch_at"],
                                  clip["item"]["source_last_watched_at"], summary["latest_watch_at"]], [expected] * 4)
            self.db.execute("UPDATE history_events SET watched_at=NULL, time_precision='date_only' WHERE watched_at=?", (expected,))

    def test_exclusive_provider_represents_the_actual_latest_listen(self) -> None:
        events = normalize_events("music", [
            {"id": name, "video_id": VIDEO, "label": "Music", "watched_at": instant}
            for name, instant in (("whole", WHOLE), ("part", FRACTION))
        ])
        self.assertEqual(prepare_search_history(self.db, events)[2], {VIDEO: "plugin:music:part"})

    def test_progress_attaches_to_the_newest_exact_watch_only(self) -> None:
        self.db.execute(
            """INSERT INTO history_events(event_id,video_id,watch_date,time_precision,youtube_ordinal,watch_progress_percent)
               VALUES ('feed',?,?,'date_only',0,65)""", (VIDEO, DAY))
        self.assertEqual(core.rebuild_history_reconciliation(self.db, "UTC")["matched"], 1)
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT watched_at,youtube_ordinal,watch_progress_percent FROM history_events ORDER BY event_id"
        )], [(FRACTION, 0, 65), (WHOLE, None, 0)])

    def test_equal_instants_use_event_id_not_number_of_fractional_digits(self) -> None:
        self.db.execute("UPDATE history_events SET event_id='a' WHERE event_id='whole'")
        self.db.execute("UPDATE history_events SET watched_at=? WHERE event_id='part'", (WHOLE[:-1] + ".000000Z",))
        self.db.execute(
            """INSERT INTO history_events(event_id,video_id,watch_date,time_precision,youtube_ordinal)
               VALUES ('feed',?,?,'date_only',0)""", (VIDEO, DAY))
        core.rebuild_history_reconciliation(self.db, "UTC")
        self.assertEqual(self.db.execute("SELECT event_id FROM history_events WHERE youtube_ordinal=0").fetchone()[0], "a")

    def test_sort_keys_compare_actual_fractions_without_trimming_second_or_date_digits(self) -> None:
        cases = [
            ("",), ("2026-11-20",), (DAY,), (WHOLE, WHOLE[:-1] + ".000000Z"),
            (WHOLE[:-1] + ".000001Z",), (FRACTION, WHOLE[:-1] + ".0015Z"),
            (WHOLE[:-1] + ".01Z",), (WHOLE[:-1] + ".1Z",), ("2026-11-23T03:00:01Z",),
        ]
        last = None
        for group in cases:
            expected = playback_order_key(group[0])
            if last is not None:
                self.assertLess(last, expected)
            for value in group:
                self.assertEqual(playback_order_key(value), expected)
                sql = playback_order_sql(":value")
                self.assertEqual(self.db.execute(f"SELECT {sql}", {"value": value}).fetchone()[0], expected)
            last = expected

    def test_sql_and_combined_search_pages_break_equal_time_ties_by_title(self) -> None:
        self.db.execute("DELETE FROM history_events WHERE event_id='part'")
        self.db.execute("INSERT INTO videos(video_id,title) VALUES ('otherclip01','Zulu')")
        self.db.execute("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision)
                           VALUES ('another','otherclip01',?,?,'exact')""", (WHOLE[:-1] + ".000000Z", DAY))
        for sort in ("newest", "oldest"):
            for limit in (1, 2):
                with self.subTest(sort=sort, limit=limit):
                    page = queries.omni_search_data(self.db, "", result_kinds={"video"}, sort=sort, limit=limit)
                    self.assertEqual(page["results"][0]["item"]["video_id"], VIDEO)

    def test_most_watched_counts_both_watches_of_the_same_second(self) -> None:
        self.db.execute("INSERT INTO videos(video_id,title) VALUES ('otherclip01','Alpha')")
        self.db.execute("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision)
                           VALUES ('another','otherclip01',?,?,'exact')""", (WHOLE, DAY))
        page = queries.omni_search_data(self.db, "", result_kinds={"video"}, sort="most_watched")
        self.assertEqual([(r["item"]["video_id"], r["item"]["watch_count"]) for r in page["results"]],
                         [(VIDEO, 2), ("otherclip01", 1)])

    def test_history_priority_orders_metadata_and_visibility_candidates_by_latest_instant(self) -> None:
        self.db.execute("INSERT INTO videos(video_id,title) VALUES ('wholeonly01','A')")
        self.db.execute("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision)
                           VALUES ('another','wholeonly01',?,?,'exact')""", (WHOLE, DAY))
        for rows in (core.metadata_queue_candidate_rows(self.db, metadata_kind="video"),
                     core.feature_backfill_candidate_rows(self.db, "video_visibility")):
            with self.subTest(keys=rows[0].keys()):
                self.assertEqual([r["video_id"] for r in rows], [VIDEO, "wholeonly01"])
        with self.assertRaisesRegex(ValueError, "Metadata kind"):
            core.metadata_queue_candidate_rows(self.db, metadata_kind="invalid")
