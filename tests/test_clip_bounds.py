"""A Clip starting at the beginning of its source has a known bound, not an absent one."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import CLIP, VIDEO, create_library
from tests.offline_service import OfflineService
from tests.test_clip_observations import clip_data
from yt_library import core, server
from yt_library.plugins import PluginPlanningContext


class ClipBoundsTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = OfflineService(create_library(root / "library"))
        self.addCleanup(self.host.shutdown)
        self.db = self.enterContext(closing(core.connect(self.host.database)))
        self.provider = Mock()
        self.enterContext(patch.object(self.host.plugins, "_search_instance", return_value=self.provider))

    def api(self, path: str) -> dict:
        with self.host.request("/api/" + path) as response:
            self.assertEqual(response.status, 200)
            return json.load(response)

    def test_zero_survives_discovery_and_detail_and_missing_bounds_cannot_reset_it(self) -> None:
        player = {"videoDetails": {"videoId": VIDEO}}
        for source, response in (("grid", None), ("page", player), ("partial", {})):
            for start in (0, "0"):
                with self.subTest(source=source, start=start):
                    with self.db:
                        self.db.execute("UPDATE clips SET start_ms=5000, end_ms=15000")
                        for fields, expected in (
                            ({}, (5000, 15000)),
                            ({"startTimeMs": start, "endTimeMs": "11000"}, (0, 11000)),
                            ({"startTimeMs": "", "endTimeMs": None}, (0, 11000)),
                        ):
                            config = {"postId": CLIP, **fields}
                            if response is None:
                                record = core.parse_clip_grid_renderer({"videoId": VIDEO, "clipConfig": config})
                                core.save_discovered_clips(self.db, [record])
                            else:
                                data = {**clip_data(), "clipConfig": config}
                                record = core.parse_clip_page(data, response, CLIP)
                                core.save_clip_metadata(self.db, record, fetched=True)
                            row = self.db.execute("SELECT start_ms,end_ms FROM clips WHERE clip_id=?", (CLIP,)).fetchone()
                            self.assertEqual(tuple(row), expected)
                            if not fields:
                                self.assertIsNone(record["start_ms"])
                                self.assertIsNone(record["end_ms"])

    def test_search_detail_and_planning_agree_on_missing_and_zero_start(self) -> None:
        def match(query, clips):
            return {"clip_ids": [c["clip_id"] for c in clips]}

        self.provider.filter_clips.side_effect = match
        with self.db:
            self.db.execute("DELETE FROM clips")
            for suffix, start in (("", "0"), ("Missing", None)):
                config = {"postId": CLIP + suffix, "endTimeMs": "10000", "startTimeMs": start}
                record = core.parse_clip_grid_renderer({"videoId": VIDEO, "clipConfig": config})
                core.save_discovered_clips(self.db, [record])
        rows = list(PluginPlanningContext(self.db, "panel").library_clips())
        self.assertEqual([(c["clip_id"], c["start_ms"]) for c in rows], [(CLIP, 0), (CLIP + "Missing", None)])
        descriptor = {"clip_id": CLIP, "source_video_id": VIDEO, "start_ms": 0, "end_ms": 10000}
        self.assertEqual(list(server.library_clip_descriptors(self.db)), [descriptor])
        path = "search?kinds=clip&clip_facet_plugin=panel"
        page = self.api(path)
        self.assertEqual(page["metaCounts"]["clipPlugins"]["panel"], {"present": 1, "absent": 1})
        self.assertEqual(self.provider.filter_clips.call_args.args, ("", (descriptor,)))
        filtered = self.api(path + "&clip_filter_plugin=panel")
        self.assertEqual([r["item"]["clip_id"] for r in filtered["results"]], [CLIP])
        for clip_id, start, matches in ((CLIP, 0, True), (CLIP + "Missing", None, False)):
            item = self.api("clips/" + clip_id + "?clip_facet_plugin=panel")
            self.assertEqual(item["start_ms"], start)
            self.assertEqual(item["pluginFacets"], {"panel": matches})
            self.assertEqual(self.provider.filter_clips.call_args.args, ("", (descriptor,) if matches else ()))

    def test_invalid_or_missing_intervals_never_reach_a_filter_as_clamped_zero(self) -> None:
        with self.db:
            self.db.execute("UPDATE clips SET start_ms=-1")
        self.assertEqual(list(server.library_clip_descriptors(self.db)), [])
        valid = {"clip_id": CLIP, "source_video_id": VIDEO, "start_ms": 0, "end_ms": 10000}
        invalid = (
            {"clip_id": ""}, {"start_ms": None}, {"start_ms": ""}, {"start_ms": -1},
            {"start_ms": 10000}, {"end_ms": None}, {"end_ms": 0}, {"source_video_id": ""}, {"start_ms": " "},
        )
        clips = [{**valid, "clip_id": f"invalid{i}", **extra} for i, extra in enumerate(invalid)]
        clips.extend([dict(valid, start_ms="0"), valid])
        self.provider.filter_clips.return_value = {"clip_ids": [CLIP], "search_match_ids": [CLIP]}
        result = self.host.plugins.filter_clips("panel", "spoken", clips)
        self.assertEqual(result, ({CLIP}, {CLIP}))
        self.provider.filter_clips.assert_called_once_with("spoken", (valid,))

    def test_filter_errors_do_not_turn_into_positive_evidence(self) -> None:
        def run(**changes):
            descriptor = {"clip_id": CLIP, "source_video_id": VIDEO, "start_ms": 0, "end_ms": 10000}
            return self.host.plugins.filter_clips("panel", "", [{**descriptor, **changes}])

        for malformed in ("not a timestamp", False, 0.5):
            with self.subTest(value=malformed), self.assertRaisesRegex(ValueError, "Invalid clip bounds"):
                run(start_ms=malformed)
        with patch("yt_library.plugins.PLUGIN_TASK_LIMIT", 0), self.assertRaisesRegex(ValueError, "clip limit"):
            run()
        self.provider.filter_clips.assert_not_called()
        for response, error, message in (
            (None, TypeError, "mapping"),
            ({"clip_ids": ["other"]}, ValueError, "unrequested"),
            ({"clip_ids": [], "search_match_ids": [CLIP]}, ValueError, "must be included"),
        ):
            self.provider.filter_clips.return_value = response
            with self.assertRaisesRegex(error, message):
                run()
        self.provider.filter_clips.side_effect = OSError("offline")
        with self.assertRaisesRegex(RuntimeError, "clip filter failed"):
            run()
        self.provider.filter_clips = None
        with self.assertRaisesRegex(TypeError, "does not provide"):
            run()
