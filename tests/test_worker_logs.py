"""Filter and page worker logs across the shared metadata and dedicated sources."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlencode

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core


class WorkerLogTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = OfflineService(create_library(root / "amber"))
        self.addCleanup(self.service.shutdown)
        self.db = self.enterContext(closing(core.connect(self.service.database)))

    def request(self, expected: int = 200, **filters) -> dict:
        with self.service.request("/api/admin/logs?" + urlencode(filters)) as response:
            self.assertEqual(response.status, expected)
            return json.load(response)

    def plugin(self, plugin_id: str, subject: str, level: str, message: str) -> None:
        self.db.execute(
            """INSERT INTO plugin_worker_log(plugin_id,worker_id,created_at,subject_id,level,message)
               VALUES (?,'fetch','2026-01-01',?,?,?)""", (plugin_id, subject, level, message),
        )

    def test_all_sources_and_verbosity_thresholds_have_exact_pagination(self) -> None:
        sources = ("metadata", "clip", "queue", "playlist", "history", "placeholder", "plugin:first", "plugin:other")
        levels = ("info", "warn", "error", "debug")
        with self.db:
            for n, level in enumerate(levels):
                for source in sources:
                    message = f"{source}.{level}"
                    if source == "playlist":
                        core.log_playlist_scan_event(self.db, "", level, message, PLAYLIST)
                    elif source == "history":
                        core.log_live_history_event(self.db, "", level, message, VIDEO)
                    elif source == "placeholder" and n % 2:
                        core.log_placeholder_recovery_event(self.db, "", level, message, VIDEO)
                    elif source.startswith("plugin:"):
                        self.plugin(source[7:], VIDEO, level, message)
                    else:
                        label = (source if source != "metadata" else "video") + " " + level
                        core.log_worker_event(self.db, "", label, message, CLIP if source == "clip" else VIDEO)
        full = self.request(limit=200)
        self.assertEqual(full["total"], len(sources) * len(levels))
        self.assertEqual({r["message"] for r in full["rows"]}, {f"{s}.{l}" for s in sources for l in levels})
        for source in (*sources, "all"):
            for rank, severity in enumerate(levels):
                with self.subTest(source=source, severity=severity):
                    expected = [
                        row for row in full["rows"]
                        if (source == "all" or row["message"].rsplit(".", 1)[0] == source)
                        and levels.index(row["message"].rsplit(".", 1)[1]) <= rank
                    ]
                    actual = []
                    for offset in range(0, len(expected) + 3, 3):
                        page = self.request(level=severity, source=source, limit=3, offset=offset)
                        self.assertEqual(page["total"], len(expected))
                        actual.extend(page["rows"])
                    self.assertEqual(actual, expected)
        self.assertEqual(self.request(400, source="not-a-source")["error"], "Unknown log source: not-a-source")
        self.assertEqual(self.request(400, level="random")["error"], "Unknown log severity: random")

    def test_missing_subjects_and_legacy_channel_titles_keep_their_display_contract(self) -> None:
        with self.db:
            core.log_worker_event(self.db, "", "channel", "legacy", "Amber Channel")
            core.log_worker_event(self.db, "", "video", "unknown video", "abcdefghijk")
            core.log_worker_event(self.db, "", "queue info", "unidentified", "a description")
            core.log_live_history_event(self.db, "", "info", "history", "missing")
            core.log_playlist_scan_event(self.db, "", "info", "no playlist")
            core.log_placeholder_recovery_event(self.db, "", "warn", "no video", "absent")
            self.plugin("first", "", "debug", "empty plugin")
        rows = self.request()["rows"]
        subjects = {r["message"]: (r["identifier"], r["subject_id"]) for r in rows}
        self.assertEqual(subjects, {
            "legacy": (CHANNEL, "Amber Channel"), "unknown video": ("abcdefghijk", ""),
            "unidentified": ("", "a description"), "history": ("", "missing"),
            "no playlist": ("", ""), "no video": ("absent", ""), "empty plugin": ("", ""),
        })

    def test_mixed_tokens_follow_the_same_precedence_in_counts_and_results(self) -> None:
        observations = (
            ("debug error", "metadata", "error"),
            ("clip debug warning", "clip", "warn"),
            ("channel\twarn", "metadata", "warn"),
            ("QUEUE Debug", "queue", "debug"),
            ("error debug", "metadata", "error"),
            ("clip warn", "clip", "warn"),
            ("channel", "metadata", "info"),
        )
        with self.db:
            for level, _, _ in observations:
                core.log_worker_event(self.db, "", level, level, VIDEO)
            self.plugin("first", VIDEO, "WARN debug", "first")
            self.plugin("other", VIDEO, "debug error", "other")
        levels = ("info", "warn", "error", "debug")
        for threshold in levels:
            for source in ("all", "metadata", "queue", "clip", "plugin:first", "plugin:other"):
                with self.subTest(source=source, threshold=threshold):
                    expected = {
                        name for name, origin, severity in (
                            *observations, ("first", "plugin:first", "warn"), ("other", "plugin:other", "error"),
                        )
                        if (source == "all" or source == origin)
                        and levels.index(severity) <= levels.index(threshold)
                    }
                    result = self.request(level=threshold, source=source)
                    self.assertEqual(result["total"], len(expected))
                    self.assertEqual({r["message"] for r in result["rows"]}, expected)
                    self.assertEqual(len(result["rows"]), result["total"])

    def test_filtering_many_level_values_does_not_depend_on_sql_variable_limit(self) -> None:
        with self.db:
            self.db.executemany(
                "INSERT INTO metadata_worker_log(created_at,level,message) VALUES('2026-07-01',?,?)",
                ((f"clip phase-{n} warn", str(n)) for n in range(1100)),
            )
            core.log_worker_event(self.db, "", "queue error", "excluded")
        page = self.request(source="clip", level="warn", limit=3, offset=1098)
        self.assertEqual(page["total"], 1100)
        self.assertEqual([row["message"] for row in page["rows"]], ["1", "0"])
