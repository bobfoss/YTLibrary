from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.support import migrated_connection
from tests.test_plugins import FakeEntryPoint, FakePlugin
from yt_library.config import configured_plugin_page_preferences
from yt_library.history_projection import normalize_events
from yt_library.plugin_history import history_snapshot
from yt_library.plugins import PluginContext, PluginManager, _browser_page


class PluginHistorySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "library.sqlite3"
        with closing(migrated_connection(self.path)) as conn, conn:
            conn.execute("INSERT INTO channels(channel_id,title) VALUES ('UCtest','Channel')")
            conn.execute("INSERT INTO videos(video_id,title,duration_text,channel_id,upload_date) VALUES ('abcdefghijk','Title','10:00','UCtest','2026-11-01T12:00:00Z')")
            conn.execute("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision,watch_progress_percent)
                VALUES ('one','abcdefghijk','2026-11-02T01:00:00Z','2026-11-02','exact',50),
                       ('two','abcdefghijk',NULL,'2026-11-03','date_only',100)""")

    def snapshot(self, **kwargs):
        return history_snapshot(self.path, "America/Los_Angeles", **kwargs)

    def test_occurrence_progress_timezone_and_detached_snapshot(self):
        result = self.snapshot()
        self.assertTrue(result["complete"])
        self.assertEqual([row["watch_progress_percent"] for row in result["rows"]], [50, 100])
        self.assertEqual([row["watch_date"] for row in result["rows"]], ["2026-11-01", "2026-11-03"])
        self.assertEqual(result["rows"][0]["duration"], "10:00")
        with closing(migrated_connection(self.path)) as conn, conn:
            conn.execute("UPDATE history_events SET watch_progress_percent=80 WHERE event_id='one'")
        self.assertEqual(result["rows"][0]["watch_progress_percent"], 50)
        self.assertNotEqual(self.snapshot()["revision"], result["revision"])

    def test_shared_music_overlap_retains_native_progress_and_unknown_provider_duration(self):
        events = normalize_events("example", [{"id": "matched", "video_id": "abcdefghijk", "watched_at": "2026-11-02T01:00:00Z", "label": "Example"},
                                               {"id": "extra", "video_id": "unindexed01", "duration": "4:00", "title": "Provider", "label": "Example"}])
        result = history_snapshot(self.path, "UTC", read_providers=Mock(return_value={"events": events}))
        self.assertEqual(len(result["rows"]), 3)
        matched = next(row for row in result["rows"] if row["event_id"] == "one")
        self.assertEqual(matched["provider_id"], "example")
        self.assertEqual(matched["watch_progress_percent"], 50)
        extra = next(row for row in result["rows"] if row["event_id"].startswith("plugin:"))
        self.assertEqual(extra["duration"], "4:00")
        self.assertEqual(extra["duration_source"], "provider")
        self.assertIsNone(extra["watch_date"])
        with closing(migrated_connection(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM videos").fetchone()[0], 1)

    def test_limits_cancellation_and_provider_failure_are_explicit(self):
        self.assertFalse(self.snapshot(max_rows=1)["complete"])
        self.assertTrue(self.snapshot(max_rows=2)["complete"])
        with self.assertRaises(ValueError):
            self.snapshot(max_rows=250001)
        with self.assertRaises(InterruptedError):
            self.snapshot(stop_requested=lambda: True)
        partial = self.snapshot(read_providers=Mock(return_value={"errors": [{"message": "Unavailable"}]}))
        self.assertFalse(partial["complete"])
        self.assertEqual(len(partial["rows"]), 2)

    def provider(self, events):
        plugin = FakePlugin()
        plugin.history_occurrences = Mock(return_value=events)
        manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}}, db_path=self.path,
                                entry_points=[FakeEntryPoint(lambda: plugin)])
        self.addCleanup(manager.shutdown)
        return plugin

    def test_caller_and_host_without_snapshot_access_report_unavailable(self) -> None:
        context = PluginContext(self.path.parent, self.path.with_suffix(".json"), "example", {}, frozenset())
        manager = PluginManager({}, entry_points=[])
        self.addCleanup(manager.shutdown)
        for source in (context, manager):
            with self.subTest(source=type(source)), self.assertRaisesRegex(RuntimeError, "snapshots are unavailable"):
                source.library_history_snapshot()

    def test_preflight_rejects_invalid_and_cancelled_requests_before_provider_work(self) -> None:
        plugin = self.provider([])
        for limit in (True, 0, 250001, "3"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                plugin.context.library_history_snapshot(max_rows=limit)
        with self.assertRaises(InterruptedError):
            plugin.context.library_history_snapshot(stop_requested=lambda: True)
        plugin.history_occurrences.assert_not_called()

    @staticmethod
    def recorded_events(read):
        for i in range(100):
            read.append(i)
            yield {"id": str(i)}

    def test_cancellation_stops_iteration_and_is_not_a_provider_warning(self) -> None:
        read = []
        plugin = self.provider(self.recorded_events(read))
        with self.assertRaisesRegex(InterruptedError, "cancelled"):
            plugin.context.library_history_snapshot(stop_requested=lambda: len(read) >= 3)
        self.assertEqual(read, [0, 1, 2])

    def test_oversized_provider_stops_at_first_excess_row_before_sqlite(self) -> None:
        read = []
        plugin = self.provider(self.recorded_events(read))
        with patch("yt_library.plugin_history.sqlite3.connect") as connect:
            result = plugin.context.library_history_snapshot(max_rows=2)
            connect.assert_not_called()
        self.assertEqual((result["rows"], result["complete"], result["revision"]), ([], False, ""))
        self.assertIn("row limit", result["errors"][0]["message"])
        self.assertEqual(read, [0, 1, 2])

    def test_stop_before_provider_and_after_a_provider_returns_nothing(self) -> None:
        plugin = self.provider([])
        for index, calls in ((2, 0), (3, 1)):
            with self.subTest(index=index):
                plugin.history_occurrences.reset_mock()
                stop = Mock(side_effect=[False] * (index - 1) + [True])
                with self.assertRaises(InterruptedError):
                    plugin.context.library_history_snapshot(stop_requested=stop)
                self.assertEqual(plugin.history_occurrences.call_count, calls)

    def test_snapshot_budget_is_shared_and_does_not_leak_partial_provider_events(self) -> None:
        plugins = []
        entries = []
        for name in ("first", "second", "last"):
            plugin = FakePlugin()
            plugin.plugin_id = name
            plugin.history_occurrences = Mock(return_value=[{"id": "1"}, {"id": "2"}])
            entry = FakeEntryPoint(lambda plugin=plugin: plugin)
            entry.name = name
            entries.append(entry)
            plugins.append(plugin)
        manager = PluginManager({"plugins": {p.plugin_id: {"enabled": True} for p in plugins}},
                                db_path=self.path, entry_points=entries)
        self.addCleanup(manager.shutdown)
        snapshot = plugins[0].context.library_history_snapshot
        result = snapshot(max_rows=3)
        self.assertFalse(result["complete"])
        self.assertEqual(result["rows"], [])
        self.assertIn("row limit", result["errors"][0]["message"])
        plugins[2].history_occurrences.assert_not_called()
        plugins[0].history_occurrences.side_effect = InterruptedError("plugin-specific details")
        incomplete = snapshot(max_rows=6)
        self.assertFalse(incomplete["complete"])
        self.assertEqual([error["id"] for error in incomplete["errors"]], ["first"])
        self.assertNotIn("plugin-specific details", str(incomplete["errors"]))
        self.assertEqual(len(incomplete["rows"]), 6)
        plugins[0].history_occurrences.side_effect = None
        self.assertTrue(snapshot(max_rows=8)["complete"])
        self.assertEqual(len(manager.history_occurrences()["events"]), 6)

    def test_cancellation_during_sql_and_result_batches_releases_the_read_connection(self) -> None:
        connect = sqlite3.connect
        for when in ("query", "batch"):
            handle = None
            cancelled = False

            def opened(*args, **kwargs):
                nonlocal handle
                handle = connect(*args, **kwargs)

                def trace(statement):
                    nonlocal cancelled
                    if "SELECT he.event_id, he.video_id, he.watched_at" in statement:
                        cancelled = True
                        if when == "query":
                            handle.interrupt()

                handle.set_trace_callback(trace)
                return handle

            with self.subTest(when=when), patch("yt_library.plugin_history.sqlite3.connect", side_effect=opened):
                with self.assertRaises(InterruptedError):
                    self.snapshot(stop_requested=lambda: cancelled)
                with self.assertRaises(sqlite3.ProgrammingError):
                    handle.execute("SELECT 1")
        self.assertTrue(self.snapshot()["complete"])

    def test_ordinary_database_error_is_not_mislabeled_cancellation(self) -> None:
        empty = self.path.with_name("empty.sqlite3")
        empty.touch()
        stop = Mock(side_effect=[False, True])
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
            history_snapshot(empty, "UTC", stop_requested=stop)

    def test_sql_progress_handler_remembers_a_one_shot_stop_request(self) -> None:
        with closing(migrated_connection(self.path)) as conn, conn:
            conn.executemany("INSERT INTO history_events(event_id,video_id,time_precision) VALUES (?,'abcdefghijk','unknown')",
                             ((f"event-{i}",) for i in range(1200)))
        stop = Mock(side_effect=[False, True, False])
        with self.assertRaisesRegex(InterruptedError, "cancelled"):
            self.snapshot(stop_requested=stop)
        self.assertEqual(stop.call_count, 2)

    def test_feature_negotiated_context_and_page_route(self):
        plugin = FakePlugin()
        plugin.browser_page = {"label": "Example page"}
        manager = PluginManager({"plugins": {"subtitles": {"enabled": True}}}, db_path=self.path,
                                entry_points=[FakeEntryPoint(lambda: plugin)])
        self.assertTrue(plugin.context.library_history_snapshot()["complete"])
        self.assertTrue(manager.has_browser_collection("/subtitles"))
        self.assertEqual(manager.statuses()[0]["browserPage"], {"path": "/subtitles", "label": "Example page"})
        self.assertIsNone(_browser_page("example", object()))
        with self.assertRaises(ValueError):
            _browser_page("example", SimpleNamespace(browser_page={"label": "Page"}, browser_collection={"label": "Collection"}))
        with self.assertRaises(ValueError):
            _browser_page("history", SimpleNamespace(browser_page={"label": "Page"}))

    def test_page_preferences_are_bounded_and_namespaced(self):
        raw = {"example": {"period": "month", "bad key": "x", "large": "x"*257}, "../bad": {"period": "year"}}
        self.assertEqual(configured_plugin_page_preferences({"plugin_page_preferences": raw}), {"example": {"period": "month"}})
