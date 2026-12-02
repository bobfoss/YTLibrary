from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from tests.support import migrated_connection
from tests.test_plugins import FakeEntryPoint, FakePlugin
from yt_library.config import configured_plugin_page_preferences
from yt_library.history_projection import normalize_events
from yt_library.plugin_history import history_snapshot
from yt_library.plugins import PluginManager, _browser_page


class PluginHistorySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "library.sqlite3"
        with migrated_connection(self.path) as conn:
            conn.execute("INSERT INTO channels(channel_id,title) VALUES ('UCtest','Channel')")
            conn.execute("INSERT INTO videos(video_id,title,duration_text,channel_id,upload_date) VALUES ('abcdefghijk','Title','10:00','UCtest','2026-11-01T12:00:00Z')")
            conn.execute("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision,watch_progress_percent)
                VALUES ('one','abcdefghijk','2026-11-02T01:00:00Z','2026-11-02','exact',50),
                       ('two','abcdefghijk',NULL,'2026-11-03','date_only',100)""")
        conn.close()

    def snapshot(self, **kwargs):
        return history_snapshot(self.path, {"events": [], "errors": []}, "America/Los_Angeles", **kwargs)

    def test_occurrence_progress_timezone_and_detached_snapshot(self):
        result = self.snapshot()
        self.assertTrue(result["complete"])
        self.assertEqual([row["watch_progress_percent"] for row in result["rows"]], [50, 100])
        self.assertEqual([row["watch_date"] for row in result["rows"]], ["2026-11-01", "2026-11-03"])
        self.assertEqual(result["rows"][0]["duration"], "10:00")
        with migrated_connection(self.path) as conn:
            conn.execute("UPDATE history_events SET watch_progress_percent=80 WHERE event_id='one'")
        conn.close()
        self.assertEqual(result["rows"][0]["watch_progress_percent"], 50)
        self.assertNotEqual(self.snapshot()["revision"], result["revision"])

    def test_shared_music_overlap_retains_native_progress_and_unknown_provider_duration(self):
        events = normalize_events("example", [{"id": "matched", "video_id": "abcdefghijk", "watched_at": "2026-11-02T01:00:00Z", "label": "Example"},
                                               {"id": "extra", "video_id": "unindexed01", "duration": "4:00", "title": "Provider", "label": "Example"}])
        result = history_snapshot(self.path, {"events": events, "errors": []}, "UTC")
        self.assertEqual(len(result["rows"]), 3)
        matched = next(row for row in result["rows"] if row["event_id"] == "one")
        self.assertEqual(matched["provider_id"], "example")
        self.assertEqual(matched["watch_progress_percent"], 50)
        extra = next(row for row in result["rows"] if row["event_id"].startswith("plugin:"))
        self.assertEqual(extra["duration"], "4:00")
        self.assertEqual(extra["duration_source"], "provider")
        self.assertIsNone(extra["watch_date"])
        with migrated_connection(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM videos").fetchone()[0], 1)
        conn.close()

    def test_limits_cancellation_and_provider_failure_are_explicit(self):
        self.assertFalse(self.snapshot(max_rows=1)["complete"])
        self.assertTrue(self.snapshot(max_rows=2)["complete"])
        with self.assertRaises(ValueError):
            self.snapshot(max_rows=250001)
        with self.assertRaises(InterruptedError):
            self.snapshot(stop_requested=lambda: True)
        partial = history_snapshot(self.path, {"events": [], "errors": [{"message": "Unavailable"}]}, "UTC")
        self.assertFalse(partial["complete"])
        self.assertEqual(len(partial["rows"]), 2)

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
