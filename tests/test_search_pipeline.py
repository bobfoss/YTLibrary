"""Search requests across the HTTP boundary, using only synthetic data and providers."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core, queries, server
from yt_library.annotations import save_entity_annotation
from yt_library.history_projection import normalize_events
from yt_library.plugins import DisabledSearchPluginError, PartialVideoSearchError
from yt_library.search_request import SearchEvidence, SearchRequest, VideoFilters, split_search_query


def descriptor(video_id: str, **changes) -> dict:
    fields = dict(id=video_id, pluginId="panel", video_id=video_id, title="Session", like_count=2,
                  newest_at="", oldest_at="")
    return {**fields, **changes}


class SearchPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = OfflineService(create_library(root / "library"))
        self.addCleanup(self.host.plugins.shutdown)
        self.manager = self.host.plugins
        self.conn = self.enterContext(closing(core.connect(self.host.database)))

    def api(self, path: str, status: int = 200, **headers) -> dict:
        with self.host.request("/api/" + path, **headers) as response:
            self.assertEqual(response.status, status, path)
            return json.load(response)

    def test_only_an_attached_leading_minus_excludes_one_word(self) -> None:
        for literal in ("ice-cream", "a - b", "live -", "-", "--long", "New  York"):
            self.assertEqual(split_search_query(literal), (literal, ()))
        self.assertEqual(split_search_query("-one New -two York\t-one"), ("New York", ("one", "two")))
        self.assertEqual(split_search_query(r"\-1EKIIM3ShI"), ("-1EKIIM3ShI", ()))
        self.assertEqual(split_search_query("-café -x-ray"), ("", ("café", "x-ray")))

    def test_positive_and_negative_phrases_remain_intact(self) -> None:
        self.assertEqual(split_search_query('festival -"live stream" -mix'), ('festival', ('"live stream"', 'mix')))
        self.assertEqual(split_search_query('festival "live -stream" -"after party"'),
                         ('festival "live -stream"', ('"after party"',)))
        for literal in ('festival - "live stream"', 'festival -"live stream', 'x-"live stream"', '-""', '12" screen'):
            self.assertEqual(split_search_query(literal), (literal, ()))

    def test_phrases_require_all_parts_in_one_field_and_highlight_each_part(self) -> None:
        with self.conn:
            self.conn.executemany("UPDATE videos SET title=?,description=? WHERE video_id=?", [
                ("Live stream from a Festival", "Live stream", VIDEO),
                ("Festival live new stream", "", "example0002"),
                ("Festival", "Live stream", "example0003"),
            ])
            save_entity_annotation(self.conn, "video", VIDEO, "Live stream from a festival", ["festival live stream"])
            save_entity_annotation(self.conn, "video", "example0002", "festival live new stream", ["festival", "live stream"])
        mixed = 'festival "live stream"'
        for fields in ("titles,descriptions", "notes", "tags"):
            page = self.api("search?" + urlencode({"kinds": "video", "q": mixed, "search_fields": fields}))
            self.assertEqual((page["query"], page["matchQuery"], page["total"]), (mixed, mixed, 1))
            row, = page["results"]
            self.assertEqual(row["item"]["video_id"], VIDEO)
            hits = row["item"]["searchHits"]
            self.assertEqual([hit["field"] for hit in hits], [fields.split(",")[0]])
            self.assertCountEqual([s["text"].casefold() for s in hits[0]["segments"] if s.get("match")],
                                  ["live stream", "festival"])
        title_query = urlencode({"q": 'festival -"live stream"', "search_fields": "titles"})
        for path in ("search?kinds=video", "search?video_channel_id=" + CHANNEL,
                     f"playlists/{PLAYLIST}/videos?sort=title"):
            page = self.api(path + "&" + title_query)
            self.assertEqual(page["matchQuery"], "festival")
            self.assertCountEqual([r.get("item", r)["video_id"] for r in page["results"]], ["example0002", "example0003"])
        self.assertEqual(self.api("search?kinds=video&" + title_query + ",descriptions")["total"], 1)
        for query, count in ((mixed, 2), ('"live stream" -"from a"', 0), ('"stream from" "live stream"', 2)):
            params = urlencode({"q": query, "search_fields": "titles"})
            self.assertEqual(self.api("history/search?" + params)["totals"]["filtered_watch_rows"], count)
            self.assertEqual(sum(d["watch_count"] for d in self.api("history/activity?" + params)["activity"]), count)

    def test_provider_receives_one_expression_per_positive_and_excluded_phrase(self) -> None:
        self.manager.filter_videos = Mock(side_effect=lambda key, q: (
            {VIDEO, "example0002"}, {VIDEO} if q == '"live stream"' else {VIDEO, "example0002"},
        ))
        expression = 'festival "main stage" -"live stream"'
        page = self.api("search?kinds=video&video_search_plugin=panel&" + urlencode({"q": expression}))
        self.assertEqual([r["item"]["video_id"] for r in page["results"]], ["example0002"])
        self.assertEqual([call.args[1] for call in self.manager.filter_videos.call_args_list],
                         ['festival "main stage"', '"live stream"'])

    def test_provider_prefix_hits_cannot_restore_a_negative_native_or_provider_match(self) -> None:
        from yt_library.search_hits import text_matcher

        contains = text_matcher()
        messages = {VIDEO: "Streaming live from the beach", "example0002": "Streaming live at home",
                    "example0003": "An olive stream"}
        self.manager.filter_videos = Mock(side_effect=lambda key, q: (
            set(messages), {video for video, text in messages.items() if contains(text, q)},
        ))
        with self.conn:
            self.conn.execute("UPDATE videos SET title='Live concert streaming' WHERE video_id=?", (VIDEO,))
            self.conn.execute("UPDATE videos SET title='Streaming outside live' WHERE video_id='example0002'")
        path = "search?kinds=video&search_fields=titles&video_search_plugin=panel&"
        for query, expected in (("liv str", [VIDEO, "example0002"]), ("str liv -bea", ["example0002"]),
                                ("str liv -out", [VIDEO]), ('"live stream"', [])):
            page = self.api(path + urlencode({"q": query}))
            self.assertCountEqual([row["item"]["video_id"] for row in page["results"]], expected)

    def test_exclusions_across_selected_fields_precede_counts_and_paging(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE videos SET description='Café remix' WHERE video_id=?", (VIDEO,))
            self.conn.execute("UPDATE videos SET title='Amber session II' WHERE video_id='example0002'")
            self.conn.execute("UPDATE videos SET title='Amber session III' WHERE video_id='example0003'")
        query = urlencode({"q": "Amber -CAFÉ session -III", "limit": 1, "offset": 1})
        for route in ("search?kinds=video", "search?video_channel_id=" + CHANNEL,
                      "videos?scope=channel&channel_id=" + CHANNEL, f"playlists/{PLAYLIST}/videos?sort=title"):
            with self.subTest(route=route):
                page = self.api(route + "&" + query)
                self.assertEqual((page["total"], page["offset"], page["matchQuery"]), (1, 0, "Amber session"))
                row, = page["results"]
                item = row.get("item", row)
                self.assertEqual(item["video_id"], "example0002")
                self.assertEqual(item["searchHits"][0]["field"], "titles")
                self.assertGreater(self.api(route + "&" + query + "&search_fields=titles")["total"], 1)
        self.assertEqual(self.api("search?kinds=video&q=-session&search_fields=titles")["total"], 1)
        self.assertEqual(self.api("search?kinds=video&q=-session+-unavailable&search_fields=titles")["total"], 0)
        self.assertEqual(self.api("search?kinds=video&q=session+-note&search_fields=titles,notes")["total"], 2)
        self.assertEqual(self.api("search?kinds=video&q=session+-amber&search_fields=descriptions,tags")["total"], 0)
        self.assertEqual(self.api("search?kinds=video&q=remix+-amber&search_fields=descriptions,tags")["total"], 0)
        self.assertEqual(self.api("search?kinds=video&q=session+-0001&search_fields=titles,ids")["total"], 2)

    def test_other_entities_history_and_heatmap_share_the_exclusion(self) -> None:
        for kind, word in (("channel", "channel"), ("playlist", "collection"), ("clip", "excerpt")):
            with self.subTest(kind=kind):
                route = "search?kinds=" + kind + "&q=amber"
                self.assertEqual(self.api(route + "+-absent")["total"], 1)
                self.assertEqual(self.api(route + "+-" + word)["total"], 0)
        for route in ("channels", "playlists"):
            self.assertEqual(self.api(route + "?q=amber+-amber")["total"], 0)
        for q, count in (("amber -absent", 2), ("-session", 0), ("session -channel", 0)):
            params = urlencode({"q": q, "channel_id": CHANNEL})
            page = self.api("history/search?" + params)
            self.assertEqual(page["totals"]["filtered_watch_rows"], count)
            self.assertEqual(len(page["watch"]), count)
            activity = self.api("history/activity?" + params)
            self.assertEqual(sum(row["watch_count"] for row in activity["activity"]), count)

    def test_provider_exclusions_apply_to_the_whole_playable_and_only_hydrate_positive_hits(self) -> None:
        self.manager.supports_grouped_search_matches = Mock(return_value=True)
        self.manager.playable_search_lines = Mock(return_value={"example0002": [{"target": "yes"}]})
        self.manager.filter_videos = Mock(side_effect=lambda key, q: (
            {VIDEO, "example0002"}, {VIDEO} if q == "skip" else {"example0002"},
        ))
        self.manager.search_result_descriptors = Mock(return_value=[descriptor("example0002")])
        route = "search?q=session+-skip&kinds=video&video_search_plugin=panel&group_video_matches=1&result_plugin=panel"
        page = self.api(route)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["results"][0]["item"]["video_id"], "example0002")
        self.manager.playable_search_lines.assert_called_once_with("panel", ["example0002"], "session")
        playlist = self.api(f"playlists/{PLAYLIST}/videos?q=amber+-skip&search_fields=titles&video_search_plugin=panel")
        self.assertEqual([row["video_id"] for row in playlist["results"]], ["example0002"])
        self.manager.channel_search_descriptors = Mock(side_effect=lambda key, q, **opts: (
            [descriptor(VIDEO)] if q == "skip" else []
        ))
        self.assertEqual(self.api(route + "&video_channel_id=" + CHANNEL)["total"], 0)
        self.manager.filter_clips = Mock(return_value=({CLIP}, {CLIP}))
        self.assertEqual(self.api("search?q=amber+-skip&kinds=clip&clip_search_plugin=panel")["total"], 0)
        self.manager.filter_videos.side_effect = RuntimeError("unavailable")
        self.api(route, 503)

    def test_unlinked_card_exclusion_requires_a_successful_lookup(self) -> None:
        card = descriptor("", id="independent", standalone=True)
        self.manager.standalone_search_result_descriptors = Mock(return_value=([card], {}))
        route = "search?q=session+-skip&kinds=__none__&standalone_result_plugin=panel"
        self.assertEqual(self.api(route)["total"], 0)
        self.manager.standalone_search_result_descriptors.side_effect = [([card], {}), RuntimeError("offline")]
        self.assertEqual(self.api(route, 503)["error"], "Search exclusions unavailable")

    def test_grouped_track_count_without_a_listen_date(self) -> None:
        track = descriptor(VIDEO, standalone=True, play_count=2)
        page = queries.omni_search_data(self.conn, "session", result_kinds={"video"},
                                        plugin_result_descriptors=[track], grouped_match_plugins=set())
        row = next(row for row in page["results"] if row["item"]["video_id"] == VIDEO)
        self.assertEqual(row["item"]["track_activity"], [{"pluginId": "panel", "count": 2, "latest_at": ""}])
        self.assertFalse(row["item"].get("listen_dates"))

    def test_excluded_tracks_cannot_return_through_another_result_type(self) -> None:
        self.manager.standalone_search_result_descriptors = Mock(side_effect=lambda key, q, **opts: (
            [descriptor(VIDEO, standalone=True, play_count=1)] if q in {"skip", "session"} else [], {}
        ))
        for term in ("skip", "amber"):
            page = self.api(f"search?q=session+-{term}&kinds=video&standalone_result_plugin=tracks&group_video_matches=1")
            self.assertEqual(page["total"], 0)

    def test_omitted_empty_and_bounded_parameters_are_route_specific(self) -> None:
        page = self.api("search?kinds=video&sort=recently_subscribed&limit=bad&offset=2")
        self.assertEqual((page["sort"], page["limit"], page["offset"]), ("newest", 100, 2))
        page = self.api("search?kinds=__none__&limit=9000&offset=bad")
        self.assertEqual((page["resultKinds"], page["limit"], page["offset"], page["total"]), ([], 5000, 0, 0))
        page = self.api("search?q=session&search_fields=__none__")
        self.assertEqual((page["searchFields"], page["total"]), ([], 0))
        for route in ("videos", f"playlists/{PLAYLIST}/videos"):
            with self.subTest(route=route):
                default = self.api(route)
                self.assertEqual(self.api(route + "?limit=bad&offset=2&completion_min_percent=bad"), default)
                hidden = self.api(route + "?limit=9000&offset=-3&public=no&members_only=false&unavailable=0")
                self.assertEqual((hidden["limit"], hidden["offset"], hidden["total"]), (500, 0, 0))
                self.assertEqual(hidden["counts"], default["counts"])
                empty = self.api(route + "?notes=__none__&reaction=__none__")
                self.assertEqual(empty["total"], 0)
                self.assertEqual(empty["reactionCounts"], default["reactionCounts"])
        self.assertEqual(self.api("videos?scope=channel&channel_id=" + CHANNEL + "&q=session")["total"], 1)
        self.api("videos?scope=channel&q=session&video_search_plugin=panel", 409, **{"Sec-Fetch-Site": "same-origin"})

    def test_legacy_browse_routes_keep_their_paging_and_detail_boundaries(self) -> None:
        for route in ("playlists?visibility=private", "channels?categories=subscribed",
                      f"channels/{CHANNEL}/videos?sort=title", f"channels/{CHANNEL}/playlists?sort=title"):
            self.assertEqual(self.api(route + "&limit=1&offset=bad"), self.api(route), route)
        self.assertEqual(self.api("channels")["total"], 1)
        self.assertEqual(self.api("playlists")["total"], 1)
        self.api("channels/absent/videos", 404)
        self.api("playlists/absent", 404)
        self.api("clips/absent", 404)
        self.api("clips/" + CLIP + "?clip_facet_plugin=absent", 503)
        self.api("videos/missing0001", 404)
        for route in ("videos/batch", "channels/batch"):
            self.api(route, 400)
            self.api(route + "?" + urlencode({"id": list(range(101))}, doseq=True), 400)
        self.assertEqual(self.api("tags?limit=bad"), self.api("tags"))
        self.assertIn("displayTimezone", self.api("settings"))
        self.assertEqual(self.api("plugins")["plugins"], self.manager.statuses())
        self.api("plugins/example", 404)
        self.api("history/search?limit=bad&offset=bad")
        self.assertTrue(self.api(f"videos/{VIDEO}?match=session&fields=titles")["searchHits"])
        self.assertEqual(self.api(f"videos/{VIDEO}/match-lines"), {"lines": []})
        self.api(f"videos/{VIDEO}/match-lines?q=session&panel=absent", 400)
        with patch.object(self.manager, "playable_search_lines", return_value={VIDEO: [{"target": "hit"}]}):
            self.assertEqual(self.api(f"videos/{VIDEO}/match-lines?q=hit&panel=panel")["lines"], [{"target": "hit"}])

    def test_list_facets_survive_empty_selections_and_out_of_range_pages(self) -> None:
        for route, param in (("playlists", "visibility"), ("channels", "categories")):
            with self.subTest(route=route):
                baseline = self.api(route + "?limit=1")
                self.assertEqual(self.api(route + "?limit=1&offset=50"), baseline)
                empty = self.api(f"{route}?{param}=invalid")
                self.assertEqual((empty["results"], empty["total"], empty["counts"]), ([], 0, baseline["counts"]))

    def test_channel_reads_tolerate_empty_keys_and_removal_during_lookup(self) -> None:
        self.assertIsNone(queries.channel_detail_data(self.conn, "  "))
        self.assertEqual(queries.channel_summaries_data(self.conn, ["", ""]), {"channels": []})
        with patch.object(queries, "resolve_channel_id", return_value="deleted-before-read"):
            self.assertIsNone(queries.channel_detail_data(self.conn, CHANNEL))

    def test_invalid_legacy_watch_dates_do_not_invent_a_calendar_day(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE history_events SET watched_at='invalid',watch_date=NULL")
        page = self.api("search?kinds=video&watch_timeline=1")
        self.assertIsNone(page["watchTimelineRange"])
        self.assertIsNone(self.api("bootstrap")["watchTimelineRange"])
        self.assertFalse(any(r["item"].get("watch_dates") for r in page["results"]))
        self.assertEqual(queries._date_only_sort_at("2026-99-15", "UTC"), "2026-99-15")
        self.assertEqual(queries._date_only_sort_at("2026-12-15", "Invalid/Zone"), "2026-12-15")

    def test_channel_search_never_claims_a_playlist_slot_without_a_video_id(self) -> None:
        for query in ("", "&q=Unavailable"):
            with self.subTest(query=query):
                route = f"search?kinds=video{query}"
                for scope in ("", "&video_source=playlist_member"):
                    items = self.api(route + scope)["results"]
                    slots = [r["item"] for r in items if not r["item"]["video_id"]]
                    self.assertEqual([s["playlist_id"] for s in slots], [PLAYLIST])
                self.assertFalse(any(not r["item"]["video_id"] for r in self.api(route + "&video_source=liked")["results"]))
                for channel in (CHANNEL, "absent"):
                    page = self.api(route + "&video_channel_id=" + channel + "&limit=1&offset=50")
                    total = 3 if channel == CHANNEL and not query else 0
                    self.assertEqual((page["sourceVideoTotal"], page["total"], page["metaCounts"]["videos"]["total"]),
                                     (total, total, total))
                    self.assertEqual(page["metaCounts"]["videos"]["unavailable"], int(bool(total)))
                    self.assertTrue(all(r["item"]["video_id"] for r in page["results"]))
        page = self.api(f"search?video_channel_id={CHANNEL}&video_meta=unavailable")
        self.assertEqual([r["item"]["video_id"] for r in page["results"]], ["example0003"])

    def test_search_note_presence_agrees_with_selection_facets_and_page_items(self) -> None:
        ids = {"video": VIDEO, "clip": CLIP, "channel": CHANNEL, "playlist": PLAYLIST}
        for note in ("Recorded", ""):
            with self.conn:
                for kind, identity in ids.items():
                    save_entity_annotation(self.conn, kind, identity, note, ["Saved"])
            for selection in ("with_note", "without_note"):
                with self.subTest(note=note, selection=selection):
                    filters = urlencode({kind + "_notes": selection for kind in ids})
                    page = self.api("search?" + filters)
                    for kind in ids:
                        self.assertEqual(page["metaCounts"][kind + "s"]["with_note"], int(bool(note)))
                    annotated = len(ids) if note else 0
                    self.assertEqual(page["total"], annotated if selection == "with_note" else 7 - annotated)
                    for row in page["results"]:
                        self.assertEqual(row["notePresence"], selection)
                        self.assertEqual(bool(row["item"].get("note")), selection == "with_note")
            matching = self.api(f"search?q=Recorded&search_fields=notes&video_channel_id={CHANNEL}")
            self.assertEqual([row["notePresence"] for row in matching["results"]], ["with_note"] if note else [])

    def test_empty_overlap_and_channel_scope_preserve_identity_before_paging(self) -> None:
        route = "search?q=session&kinds=video&group_video_matches=1"
        native = self.api(route)
        self.manager.search_result_descriptors = Mock(return_value=[])
        self.assertEqual(self.api(route + "&result_plugin=panel"), native)
        self.manager.search_result_descriptors.return_value = [
            descriptor(VIDEO), descriptor(VIDEO, id="second"), descriptor("example0002"),
        ]
        self.manager.supports_grouped_search_matches = Mock(return_value=True)
        self.manager.playable_search_lines = Mock(side_effect=lambda plugin, ids, q: {i: [{"target": i}] for i in ids})
        path = route + "&result_plugin=panel&limit=1&sort=title"
        pages = [self.api(path + f"&offset={offset}") for offset in (0, 1, 50)]
        self.assertEqual(pages[1], pages[2])
        ids = [page["results"][0]["item"]["video_id"] for page in pages]
        self.assertEqual(ids, [VIDEO, "example0002", "example0002"])
        for page, key, call in zip(pages, ids, self.manager.playable_search_lines.call_args_list, strict=True):
            self.assertEqual(page["total"], 2)
            self.assertEqual(page["counts"]["plugins"], {"panel": 2})
            self.assertEqual(page["results"][0]["channelMatches"]["panel"], [{"target": key}])
            self.assertEqual(call.args, ("panel", [key], "session"))
        self.manager.channel_search_descriptors = Mock(return_value=[descriptor("example0002")])
        scoped = self.api(path + f"&video_channel_id={CHANNEL}")
        self.manager.channel_search_descriptors.assert_called_once_with(
            "panel", "session", video_ids=frozenset([VIDEO, "example0002", "example0003"]),
        )
        self.assertEqual(scoped["sourceVideoTotal"], 2)
        self.assertNotIn("channel_names", scoped["searchFields"])
        self.assertIsNone(scoped["watchTimelineRange"])
        self.assertEqual(self.api(route + f"&video_channel_id={CHANNEL}")["total"], 1)

    def test_playlist_hydrates_each_matching_id_once_and_retains_positions(self) -> None:
        self.manager.filter_videos = Mock(return_value=(frozenset({VIDEO}), frozenset({VIDEO})))
        self.manager.supports_grouped_search_matches = Mock(return_value=True)
        self.manager.playable_search_lines = Mock(return_value={VIDEO: [{"target": "panel:1"}]})
        path = f"playlists/{PLAYLIST}/videos?q=session&video_search_plugin=panel&duplicates=1"
        data = self.api(path)
        self.assertEqual([r["position"] for r in data["results"]], [1, 4])
        for row in data["results"]:
            self.assertEqual(row["channelMatches"], {"panel": [{"target": "panel:1"}]})
        self.manager.playable_search_lines.assert_called_once_with("panel", [VIDEO], "session")
        self.manager.playable_search_lines.side_effect = RuntimeError("panel offline")
        partial = self.api(path)
        self.assertFalse(partial["countsAreExact"])
        self.assertEqual(partial["total"], 2)
        self.assertEqual(len(partial["pluginErrors"]), 1)
        self.manager.playable_search_lines.side_effect = None
        self.assertEqual(self.api(path), data)

    def test_provider_option_snapshot_and_failures_never_broaden_restrictions(self) -> None:
        native = "search?q=session&kinds=video"
        self.manager.video_search_option_memberships = Mock(return_value={"one": {VIDEO}, "two": set()})
        self.manager.filter_videos = Mock(return_value=(frozenset({VIDEO}), frozenset({VIDEO})))
        self.manager.project_videos = Mock(return_value={})
        path = (native + "&video_option_count_plugin=panel&video_search_plugin=panel"
                "&plugin_filters_panel=bad&result_plugin=bad&clip_filter_plugin=bad&offset=200")
        self.assertEqual(self.api(path), {"filterCounts": {"one": 1, "two": 0}})
        self.manager.filter_videos.assert_called_once_with("panel", "session")
        self.manager.project_videos.side_effect = RuntimeError("projection failed")
        self.api(path, 503)
        options = {"video_search_plugin": ["panel"]}
        with self.assertRaisesRegex(RuntimeError, "projection failed"):
            server.video_plugin_query_data(self.manager, options, "session", include_projections=True)
        for failure in (PartialVideoSearchError("text unavailable", frozenset({VIDEO})), RuntimeError("failed")):
            self.manager.filter_videos.side_effect = failure
            with self.assertRaises(type(failure)):
                server.video_plugin_query_data(self.manager, options, "session")
            partial = self.api(native + "&video_search_plugin=panel")
            self.assertEqual(partial["total"], 1)
            self.assertFalse(partial["totalIsExact"])
            self.assertFalse(partial["countsAreExact"])
        self.api(native + "&video_filter_plugin=panel", 503)
        self.manager.standalone_search_result_descriptors = Mock(side_effect=DisabledSearchPluginError())
        self.assertEqual(self.api(native + "&standalone_result_plugin=gone"), self.api(native))
        self.manager.standalone_search_result_descriptors.side_effect = RuntimeError("offline")
        self.assertTrue(self.api(native + "&standalone_result_plugin=gone")["resultsIncomplete"])

    def test_clip_exclusions_and_nonmatching_native_filter_have_distinct_counts(self) -> None:
        self.manager.filter_clips = Mock(return_value=(frozenset({CLIP}), frozenset()))
        path = "search?kinds=clip&clip_facet_plugin=panel"
        original = self.api(path)
        hidden = self.api(path + "&clip_exclude_filter_plugin=panel")
        self.assertEqual(hidden["total"], 0)
        self.assertEqual(hidden["metaCounts"]["clipPlugins"], original["metaCounts"]["clipPlugins"])
        filtered = self.api(path + "&clip_notes=with_note")
        self.assertEqual(filtered["total"], 0)
        self.assertEqual(filtered["metaCounts"]["clipPlugins"]["panel"], {"present": 0, "absent": 0})
        self.assertEqual(original["metaCounts"]["clips"], filtered["metaCounts"]["clips"])
        self.manager.filter_clips.side_effect = DisabledSearchPluginError("gone")
        self.api(path + "&clip_exclude_filter_plugin=panel", 503)

    def test_overlapping_projections_fill_title_without_duplicate_rows_or_stale_facets(self) -> None:
        key = "virtual0001"
        options = dict(result_kinds={"video"}, video_facet_memberships={"first": {key}},
                       video_projections={"first": {key: {"video_id": key}},
                                          "second": {key: {"video_id": key, "title": "From second"}}})
        result = queries.omni_search_data(self.conn, "", **options)
        item = next(r["item"] for r in result["results"] if r["item"]["video_id"] == key)
        self.assertEqual(item["metadata_title"], "From second")
        self.assertEqual(item["projection_plugin_ids"], ["first", "second"])
        self.assertEqual(result["metaCounts"]["videoPlugins"]["first"]["present"], 1)
        restricted = queries.omni_search_data(self.conn, "", video_meta_filters={"public"}, **options)
        self.assertEqual(restricted["metaCounts"]["videoPlugins"]["first"]["present"], 0)
        self.assertEqual(restricted["metaCounts"]["videos"], result["metaCounts"]["videos"])
        self.assertEqual(queries.omni_search_data(self.conn, "", **options), result)
        self.assertFalse(self.conn.execute("SELECT 1 FROM videos WHERE video_id=?", (key,)).fetchone())

    def test_exclusive_track_keeps_provider_hits_on_the_canonical_card(self) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM history_events WHERE event_id='earlier'")
        at = "2026-07-02T12:00:00Z"
        events = normalize_events("feed", [dict(id="exact", video_id=VIDEO, watched_at=at, label="Feed",
                                                action="Listened", is_listen=True)])
        track = descriptor(VIDEO, id="track", pluginId="feed", standalone=True, play_count=1,
                           newest_at=at, oldest_at=at)
        self.manager.history_occurrences = Mock(return_value={"events": events, "errors": []})
        self.manager.standalone_search_result_descriptors = Mock(return_value=([track], {}))
        self.manager.hydrate_search_results = Mock(return_value={"track": {"searchHits": [{"field": "song"}]}})
        path = "search?kinds=video&q=session&standalone_result_plugin=feed&limit=1"
        page = self.api(path)
        self.assertEqual((page["total"], page["counts"]["plugins"]), (1, {"feed": 1}))
        row = page["results"][0]
        self.assertEqual((row["kind"], row["item"]["video_id"]), ("video", VIDEO))
        self.assertEqual(row["trackSearchHits"], [{"field": "song"}])
        self.assertNotIn("_trackSearchResult", row)
        self.manager.hydrate_search_results.return_value = {}
        self.assertNotIn("trackSearchHits", self.api(path)["results"][0])
        self.manager.standalone_search_result_descriptors.return_value = (
            [descriptor("", pluginId="feed", id="blind", standalone=True, play_count=1)], {},
        )
        self.assertEqual(self.api(path + "&sort=type")["total"], 2)
        self.assertTrue(self.api("search?kinds=__none__&standalone_result_plugin=feed")["resultsIncomplete"])
        duplicates = [dict(track, play_count=None, id=str(i), history_event_id=events[0]["event_id"])
                      for i in range(2)]
        merged = queries.omni_search_data(self.conn, "session", plugin_history_events=events,
                                         plugin_result_descriptors=duplicates)
        self.assertEqual(merged["counts"]["plugins"], {"feed": 1})

    def test_equal_titles_and_removed_members_keep_their_own_counting_units(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE videos SET title='Tie'")
            self.conn.execute("""UPDATE playlist_items SET source_quality='takeout',
                                 match_type='ambiguous_hidden_candidate' WHERE video_id='example0003'""")
        members = self.api(f"playlists/{PLAYLIST}/videos?removed=0")
        self.assertEqual((members["total"], members["counts"]["removed"], members["counts"]["unavailable"]), (4, 1, 1))
        path = "search?kinds=video&sort=title&q=Tie"
        whole = self.api(path)
        self.assertEqual(whole["metaCounts"]["videos"]["unavailable"], 1)
        for offset in (0, 1, 2, 100):
            page = self.api(path + f"&limit=1&offset={offset}")
            self.assertEqual(page["results"], [whole["results"][min(offset, 2)]])
            self.assertEqual(page["metaCounts"], whole["metaCounts"])

    def test_invalid_minimum_and_partial_clip_id_are_not_false_matches(self) -> None:
        for search in (queries.omni_search_data, queries.video_collection_data):
            field = "video_partial_min_percent" if search is queries.omni_search_data else "partial_min_percent"
            self.assertEqual(search(self.conn, query="", **{field: "bad"}), search(self.conn, query=""))
        self.assertIsNone(queries.clip_detail_data(self.conn, CLIP[:8]))

    def test_clip_detail_is_exact_even_when_search_pages_hide_it(self) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO clips(clip_id,title,source_video_id) VALUES(?,?,?)",
                [(CLIP + str(i), f"0 Other {i}", VIDEO) for i in range(20)],
            )
            save_entity_annotation(self.conn, "clip", CLIP, "Check 0:02", ["Saved"])
        path = f"search?kinds=clip&search_fields=ids&q={CLIP}"
        first = self.api(path + "&limit=10")
        self.assertEqual(first["total"], 21)
        self.assertNotIn(CLIP, [r["item"]["clip_id"] for r in first["results"]])
        target = self.api(path + "&limit=10&offset=20")["results"][0]
        detail = self.api("clips/" + CLIP)
        self.assertEqual(detail.pop("source_playback"), {"watch_dates": self.api("videos/" + VIDEO)["watch_dates"]})
        self.assertEqual(detail, {**target["item"], "pluginFacets": target["pluginFacets"]})
        self.assertEqual((detail["note"], detail["tags"], detail["source_watch_count"]), ("Check 0:02", ["Saved"], 2))
        self.assertEqual(detail["source_video_id"], VIDEO)
        self.assertEqual(detail["searchHits"][0]["field"], "ids")
        for missing in (VIDEO, CLIP.lower(), CLIP[:7], "missing"):
            self.api("clips/" + missing, 404)

    def test_clip_without_a_source_keeps_detail_and_annotations_without_an_inferred_watch(self) -> None:
        key = "Ugkx_partial"
        with self.conn:
            self.conn.execute("INSERT INTO clips(clip_id, title) VALUES(?, 'No source')", (key,))
            save_entity_annotation(self.conn, "clip", key, "Orphan", [])
        detail = self.api("clips/" + key)
        self.assertEqual((detail["note"], detail["tags"], detail["source_video_id"]), ("Orphan", [], None))
        self.assertNotIn("source_watch_count", detail)
        self.assertNotIn("source_playback", detail)
        self.assertEqual(detail["pluginFacets"], {})
        self.api("clips/UgkxXpartial", 404)

    def test_channel_result_keeps_the_matching_source_if_hydration_omits_it(self) -> None:
        self.manager.hydrate_search_results = Mock(return_value={"hit": {"title": "Match"}})
        data = {"sourceVideoTotal": 1, "results": [dict(kind="plugin", id="hit", pluginId="panel",
                                                        item={"video_id": VIDEO})]}
        server.hydrate_plugin_search_cards(self.manager, data, "session", [])
        self.assertEqual(data["results"][0]["item"], {"title": "Match", "video_id": VIDEO})

    def test_missing_routes_and_bootstrap_provider_warnings_are_not_search_results(self) -> None:
        with self.host.request("/plugins/panel") as response:
            self.assertEqual(response.status, 404)
            self.assertEqual(json.load(response)["error"], "Plugin browser asset is required")
        with self.host.request("/not-a-library-resource") as response:
            self.assertEqual(response.status, 404)
        events = normalize_events("feed", [
            dict(id="other", video_id="example0002", watched_at="2026-07-09T08:00:00Z",
                 label="Feed", action="Listened", is_listen=True),
        ])
        self.manager.history_occurrences = Mock(return_value={"events": events, "errors": []})
        for kind in ("channel", "playlist"):
            data = {"groups": [], "memberships": [], "errors": [{"message": kind}]}
            setattr(self.manager, f"project_{kind}_groups", Mock(return_value=data))
        bootstrap = self.api("bootstrap")
        self.assertEqual(bootstrap["counts"]["history"], 3)
        self.assertEqual(bootstrap["pluginGroupErrors"], [{"message": "playlist"}])
        self.assertEqual(bootstrap["pluginChannelGroupErrors"], [{"message": "channel"}])

    def test_supplemental_broadcast_uses_same_counts_as_sql_candidates(self) -> None:
        # The public projection currently omits broadcast fields. Exercise the
        # supplemental filter directly with a categorized livestream candidate.
        def select(status: str) -> tuple[list, dict]:
            request = queries._normalize_search(
                SearchRequest(video=VideoFilters(broadcast_status={status})), (),
            )
            item = dict(video_id="virtual0001", video_type="livestream", broadcast_status="live",
                        availability="public", is_playable=1)
            candidate = queries._omni_result("video", 0, item, matched_description=False)
            return queries._filter_omni_candidates(self.conn, request, SearchEvidence(), [candidate], {}, ())

        visible, counts = select("live")
        hidden, other_counts = select("ended")
        self.assertEqual(len(visible), 1)
        self.assertEqual(hidden, [])
        self.assertEqual(counts["broadcastStatusCounts"]["live"], 1)
        self.assertEqual(other_counts, counts)

    def test_http_and_keyword_callers_agree_on_full_serialized_pages(self) -> None:
        for query, fields in (("", None), ("Amber", {"titles", "tags"}), ("session", set())):
            for offset in (0, 1, 200):
                with self.subTest(query=query, offset=offset):
                    params = {"q": query, "limit": 1, "offset": offset, "sort": "title"}
                    if fields is not None:
                        params["search_fields"] = ",".join(sorted(fields)) or "__none__"
                    base = dict(query=query, search_fields=fields, sort="title", limit=1, offset=offset)
                    wire = self.api("search?" + urlencode({
                        **params, "video_completion_min_percent": "98", "video_reaction": "none,liked",
                        "kinds": "video,clip", "clip_notes": "without_note",
                    }))
                    direct = queries.omni_search_data(
                        self.conn, result_kinds={"clip", "video"}, video_partial_min_percent=98,
                        video_reaction_filters={"none", "liked"}, clip_note_filters={"without_note"}, **base,
                    )
                    self.assertEqual(wire, json.loads(json.dumps({**direct, "pluginFilterCounts": {}})))
                    wire = self.api(f"playlists/{PLAYLIST}/videos?" + urlencode({
                        **params, "completion_min_percent": "98", "reaction": "none,liked", "unavailable": 0,
                    }))
                    direct = queries.video_collection_data(
                        self.conn, playlist_id=PLAYLIST, partial_min_percent=98, reaction_filters={"none", "liked"},
                        include_unavailable=False, include_members_only=True, **base,
                    )
                    self.assertEqual(wire, json.loads(json.dumps(direct)))


    def test_search_facets_are_complete_before_and_after_native_filters_and_paging(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE videos SET uploader_category = 'Travel' WHERE video_id = ?", (VIDEO,))

        def facets(page: dict) -> dict:
            return {key: value for key, value in page.items() if key.endswith("Counts")}

        baseline = self.api("search")
        counts = facets(baseline)
        self.assertEqual({kind: group["total"] for kind, group in counts["metaCounts"].items()},
                         {"videos": 4, "clips": 1, "playlists": 1, "channels": 1})
        self.assertEqual(counts["uploaderCategoryCounts"], {"total": 4, "__no_category__": 3, "Travel": 1})
        self.assertEqual(counts["broadcastStatusCounts"]["total"], 0)
        for name in ("reaction", "videoType", "aiDisclosure", "completion", "playlistMembership"):
            group = counts[name + "Counts"]
            self.assertEqual(group["total"], 4)  # Three canonical videos plus one hidden slot.
            self.assertEqual(sum(value for key, value in group.items() if key != "total"), 4)
        for selection in ("video_meta", "video_reaction", "video_type", "video_ai_disclosure",
                          "video_playlist_membership", "video_uploader_category", "video_completion",
                          "video_notes", "channel_status", "channel_subscription", "channel_notes",
                          "clip_ownership", "clip_notes", "playlist_meta", "playlist_ownership", "playlist_notes"):
            with self.subTest(selection=selection):
                filtered = self.api("search?limit=1&" + selection + "=__none__")
                self.assertLess(filtered["total"], baseline["total"])
                self.assertEqual(facets(filtered), counts)

        empty = facets(self.api("search?kinds=__none__"))
        for key, group in counts.items():
            if key == "metaCounts":
                self.assertEqual(empty[key], {kind: dict.fromkeys(values, 0) for kind, values in group.items()})
            else:
                self.assertEqual(empty[key], dict.fromkeys(group, 0))

    def test_supplemental_reactions_count_once_before_selection(self) -> None:
        request = queries._normalize_search(SearchRequest(video=VideoFilters(reaction={"liked"})), ())
        candidates = [
            queries._omni_result("video", 0, dict(video_id=key, reaction=reaction), matched_description=False)
            for key, reaction in (("virtual0001", "LIKE"), ("virtual0002", "DISLIKE"), ("virtual0003", ""))
        ]
        rows, counts = queries._filter_omni_candidates(self.conn, request, SearchEvidence(), candidates, {}, ())
        self.assertEqual([row["item"]["video_id"] for row in rows], ["virtual0001"])
        self.assertEqual(counts["reactionCounts"], {"total": 3, "liked": 1, "disliked": 1, "none": 1})
