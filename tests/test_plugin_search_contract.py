"""Search contracts from plugin activation to the selected page and its visible metadata."""

from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import VIDEO
from tests.plugin_fixture import entry
from tests.test_plugins import FakePlugin
from yt_library import plugins


OTHER = "example0002"
ROW = {"id": "match", "video_id": VIDEO}
SCOPED = frozenset([VIDEO])


class SearchContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = FakePlugin()
        self.plugin.plugin_id = "example"
        self.plugin.search_filter_keys = {"selected"}
        self.other = FakePlugin()
        self.other.plugin_id = "other"
        self.other.project_videos = None
        self.manager = plugins.PluginManager(
            {"plugins": {key: {"enabled": key != "disabled"} for key in ("example", "other", "disabled")}},
            entry_points=[entry(self.plugin), entry(self.other)],
        )
        self.addCleanup(self.manager.shutdown)

    def test_channel_matches_intersect_scope_for_fast_and_descriptor_hooks(self) -> None:
        lookup = self.manager.channel_search_descriptors
        self.assertFalse(lookup("missing", "", video_ids=SCOPED))
        self.assertFalse(lookup("missing", "match", video_ids=frozenset()))
        options = {"selected": True}
        self.plugin.search_result_descriptors = Mock(return_value=[
            {**ROW, "newest_at": "2026-01-05"}, {"id": "outside", "video_id": OTHER},
        ])
        scoped = lookup("example", "term", video_ids=SCOPED, filters=options)
        self.assertEqual([(row["video_id"], row["newest_at"]) for row in scoped], [(VIDEO, "2026-01-05")])
        self.plugin.search_result_descriptors.assert_called_once_with("term", filters=options)
        self.plugin.channel_search_video_ids = Mock(return_value=[OTHER, VIDEO, " " + VIDEO])
        matched = lookup("example", "term", video_ids=SCOPED, filters=options)
        self.assertEqual(matched, [{"pluginId": "example", "video_id": VIDEO}])
        self.plugin.channel_search_video_ids.assert_called_once_with("term", video_ids=SCOPED, filters=options)
        self.assertEqual(self.plugin.search_result_descriptors.call_count, 1)

    def test_descriptor_validation_is_per_provider_and_accepts_exact_limit(self) -> None:
        lookup = self.manager.search_result_descriptors
        with self.assertRaisesRegex(TypeError, "does not provide"):
            lookup("example", "match")
        self.plugin.search_result_descriptors = Mock(return_value=["not a descriptor"])
        with self.assertRaisesRegex(TypeError, "mapping"):
            lookup("example", "match")
        rows = [{**ROW, "id": str(i)} for i in range(3)]
        with patch.object(plugins, "PLUGIN_TASK_LIMIT", 2):
            self.plugin.search_result_descriptors.return_value = iter(rows[:2])
            self.assertEqual([row["id"] for row in lookup("example", "match")], ["0", "1"])
            self.plugin.search_result_descriptors.return_value = iter(rows)
            with self.assertRaisesRegex(ValueError, "limit"):
                lookup("example", "match")

    def test_standalone_counts_grouping_and_unidentified_feed_entries(self) -> None:
        lookup = self.manager.standalone_search_result_descriptors
        self.plugin.standalone_search_result_descriptors = provide = Mock(return_value=[])
        with self.assertRaisesRegex(TypeError, "descriptors and filter counts"):
            lookup("example", "")
        for counts in ([], {"x": -1}, {"x": True}, {1: 1}, {str(i): 1 for i in range(21)}):
            provide.return_value = {"filterCounts": counts, "descriptors": []}
            with self.subTest(counts=counts), self.assertRaisesRegex(ValueError, "filter counts"):
                lookup("example", "")
        track = {**ROW, "play_count": 1}
        for rows, message in (
            ([{**ROW, "feed_ordinal": -1}], "feed ordinal"),
            ([{**ROW, "history_event_id": ""}], "history event ID"),
            ([{**ROW, "play_count": True}], "play count"),
            ([{**ROW, "play_count": 0}], "play count"),
            ([track, {**track, "id": "repeat"}], "one track summary"),
        ):
            provide.return_value = {"descriptors": rows}
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, message):
                lookup("example", "")
        provide.return_value = {"descriptors": [track, {"id": "unidentified", "play_count": 2}]}
        rows, counts = lookup("example", "")
        self.assertEqual([(row["video_id"], row["play_count"]) for row in rows], [(VIDEO, 1), ("", 2)])
        self.assertEqual(counts, {})

    def test_excerpt_scope_and_hydration_shapes(self) -> None:
        lines = self.manager.playable_search_lines
        hydrate = self.manager.hydrate_search_results
        self.assertEqual(lines("example", [VIDEO], "match"), {})
        self.plugin.channel_search_lines = Mock(return_value={OTHER: []})
        with self.assertRaisesRegex(ValueError, "on this page"):
            lines("example", [VIDEO], "match")
        self.plugin.channel_search_lines.return_value = {VIDEO: {}}
        with self.assertRaisesRegex(ValueError, "lists of hits"):
            lines("example", [VIDEO], "match")
        self.plugin.hydrate_search_results = Mock(return_value={"match": []})
        with self.assertRaisesRegex(ValueError, "5000"):
            hydrate("example", [str(i) for i in range(5001)], "")
        self.plugin.hydrate_search_results.assert_not_called()
        with self.assertRaisesRegex(TypeError, "mappings"):
            hydrate("example", ["match"], "")
        self.plugin.hydrate_search_results.return_value = {"match": {"searchHits": {}}}
        with self.assertRaisesRegex(ValueError, "must be a list"):
            hydrate("example", ["match"], "")
        self.plugin.hydrate_search_results.return_value = {"match": {"searchHits": []}}
        self.assertEqual(hydrate("example", ["match"], ""), {"match": {"searchHits": []}})

    def test_filters_and_buckets_validate_shape_and_membership(self) -> None:
        lookup = self.manager.filter_videos
        buckets = self.manager.video_search_option_memberships
        self.plugin.filter_videos = None
        with self.assertRaisesRegex(TypeError, "does not provide"):
            lookup("example", "")
        with self.assertRaisesRegex(TypeError, "does not provide"):
            buckets("example", "")
        self.plugin.filter_videos = Mock(return_value=[])
        with self.assertRaisesRegex(TypeError, "mapping"):
            lookup("example", "")
        self.plugin.filter_videos.return_value = {"video_ids": VIDEO}
        with self.assertRaisesRegex(TypeError, "iterable"):
            lookup("example", "")
        self.plugin.filter_videos.return_value = {"video_ids": [VIDEO], "search_match_ids": [OTHER]}
        with self.assertRaisesRegex(ValueError, "must be included"):
            lookup("example", "term")
        self.plugin.video_search_option_memberships = Mock(return_value={"missing": [OTHER]})
        with self.assertRaisesRegex(ValueError, "memberships"):
            buckets("example", "")
        self.plugin.video_search_option_memberships.return_value = {"selected": [VIDEO, VIDEO]}
        self.assertEqual(buckets("example", ""), {"selected": SCOPED})

    def test_projections_are_isolated_and_never_combine_invalid_partial_rows(self) -> None:
        project = self.manager.project_videos
        detail = self.manager.projected_video
        with self.assertRaisesRegex(LookupError, "not enabled"):
            project("missing", SCOPED)
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            project("disabled", SCOPED)
        self.assertEqual(project("other", SCOPED), {})
        self.assertIsNone(detail(" "))
        self.plugin.project_videos = provide = Mock()
        self.assertEqual(project("example", [" "]), {})
        provide.assert_not_called()
        for value, error, message in (([42], TypeError, "objects"), ([{}], ValueError, "require video_id"),
                                      ([ROW, ROW], ValueError, "duplicate")):
            provide.return_value = value
            with self.subTest(value=value), self.assertRaisesRegex(error, message):
                project("example", SCOPED)
            self.assertIsNone(detail(VIDEO))
        provide.side_effect = OSError("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            project("example", SCOPED)
        self.other.project_videos = Mock(return_value=[{**ROW, "title": "second"}])
        self.assertEqual(detail(VIDEO)["projection_plugin_ids"], ["other"])
        provide.side_effect = None
        for title, expected in (("", "second"), (" first ", "first")):
            provide.return_value = [{**ROW, "title": title}]
            self.assertEqual(detail(VIDEO), {"video_id": VIDEO, "title": expected,
                                            "projection_plugin_ids": ["example", "other"]})

    def test_read_services_validate_unique_ids_before_lookup(self) -> None:
        context = self.plugin.context
        self.assertEqual(context.library_videos([]), ())
        with self.assertRaisesRegex(TypeError, "iterable"):
            context.library_videos(VIDEO)
        with patch.object(plugins, "PLUGIN_TASK_LIMIT", 1):
            with self.assertRaisesRegex(ValueError, "at most"):
                context.library_videos([VIDEO, VIDEO, OTHER])
        self.assertEqual(context.library_watch_summaries([ROW]), {})
        lookup = Mock()
        context = replace(context, _library_watch_lookup=lookup)
        with self.assertRaisesRegex(ValueError, "5000 tracks"):
            context.library_watch_summaries({"id": str(i), "video_id": f"{i:011}"} for i in range(5001))
        lookup.assert_not_called()

    def test_standalone_selection_and_hydration_share_supported_fields_and_snapshot_items(self) -> None:
        self.plugin.standalone_search_fields = frozenset({"titles", "ids"})
        self.plugin.standalone_search_result_descriptors = descriptors = Mock(return_value={"descriptors": [ROW]})
        self.plugin.hydrate_search_results = legacy = Mock()
        self.plugin.hydrate_standalone_search_results = hydrate = Mock()
        for fields, expected in ((None, None), ({"ids", "notes"}, {"ids"}), ({"notes"}, set())):
            with self.subTest(fields=fields):
                hydrate.return_value = {"match": {"details": ["original"]}}
                rows, _ = self.manager.standalone_search_result_descriptors("example", "term", search_fields=fields)
                result = self.manager.hydrate_search_results(
                    "example", [row["id"] for row in rows], "term", search_fields=fields,
                )
                self.assertEqual(descriptors.call_args.kwargs.get("search_fields"), expected)
                hydrate.assert_called_with(["match"], "term", search_fields=expected)
                hydrate.return_value["match"]["details"].clear()
                self.assertEqual(result["match"]["details"], ["original"])
        legacy.assert_not_called()
