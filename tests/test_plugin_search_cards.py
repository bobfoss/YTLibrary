from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
import urllib.parse
from unittest.mock import Mock

from yt_library import core, server
from yt_library.history_projection import normalize_events
from yt_library.plugins import PartialVideoSearchError, PluginManager
from yt_library.queries import history_search_data, omni_search_data, video_collection_data


class PlayableMatchProvider:
    def __init__(self, target: str, video_ids: tuple[str, ...]):
        self.target = target
        self.video_ids = video_ids
        self.requests = []

    def search_result_descriptors(self, query):
        return [{"id": video_id, "video_id": video_id} for video_id in self.video_ids]

    def playable_search_lines(self, video_ids, query):
        self.requests.append(video_ids)
        return {video_id: [{"target": self.target, "snippet": "<mark>Needle</mark>"}]
                for video_id in video_ids}


class StructuredMatchProvider(PlayableMatchProvider):
    def playable_search_lines(self, video_ids, query):
        self.requests.append(video_ids)
        return {video_id: [self.hit()] for video_id in video_ids}

    def hydrate_search_results(self, ids, query):
        return {id_: {"video_id": id_, "searchHits": [self.hit()]} for id_ in ids}

    def hit(self):
        return {"field": "chapter_heading", "target": self.target, "label": "Chapter",
                "segments": [{"text": "Café", "match": True}, {"text": " <mark>example</mark>"}]}


class UnifiedSearchCardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "library.sqlite3"
        core.migrate_database(path)
        self.conn = core.connect(path)
        self.addCleanup(self.conn.close)
        for video_id, title, date in (
            ("abcdefghijk", "Needle Alpha", "2024-01-01T00:00:00Z"),
            ("ABCDEFGHIJK", "Needle Beta", "2026-01-01T00:00:00Z"),
        ):
            core.upsert_video(self.conn, video_id, title=title, source="metadata")
            self.conn.execute("INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision) VALUES(?,?,?,?,'exact')",
                              (video_id, video_id, date, date[:10]))
        self.descriptors = [
            {"id": "early", "pluginId": "example", "video_id": "abcdefghijk", "title": "Needle Alpha",
             "oldest_at": "2020-01-01T00:00:00Z", "newest_at": "2025-01-01T00:00:00Z", "like_count": 0},
            {"id": "late", "pluginId": "example", "video_id": "ABCDEFGHIJK", "title": "Needle Beta",
             "oldest_at": "2023-01-01T00:00:00Z", "newest_at": "2027-01-01T00:00:00Z", "like_count": 5},
        ]

    def search(self, **kwargs):
        return omni_search_data(self.conn, kwargs.pop("query", "needle"), result_kinds={"video"},
                                plugin_result_descriptors=self.descriptors, **kwargs)

    def test_native_search_evidence_reaches_collections_and_occurrences(self):
        self.conn.execute("INSERT INTO channels(channel_id,title,aliases) VALUES ('UCfixture','Needle Channel','Needle Alias')")
        self.conn.execute("UPDATE videos SET channel_id='UCfixture' WHERE video_id='abcdefghijk'")
        self.conn.execute("INSERT INTO playlists(playlist_id,title) VALUES ('PLfixture','Needle Playlist')")
        self.conn.execute("""
            INSERT INTO playlist_items(playlist_id, position, video_id, membership_state)
            VALUES ('PLfixture', 1, 'abcdefghijk', 'current')
        """)
        self.conn.execute("""
            INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision)
            VALUES ('repeat','abcdefghijk','2026-05-03T01:00:00Z','2026-05-03','exact')
        """)
        collections = omni_search_data(self.conn, "Needle", search_fields={"titles", "channel_names"},
                                       result_kinds={"playlist", "channel"})
        fields = {row["kind"]: {hit["field"] for hit in row["item"]["searchHits"]} for row in collections["results"]}
        self.assertEqual(fields, {"channel": {"channel_names"}, "playlist": {"titles"}})
        playlist = video_collection_data(self.conn, playlist_id="PLfixture", query="Needle", search_fields={"titles"})
        self.assertEqual([hit["field"] for hit in playlist["results"][0]["searchHits"]], ["titles"])
        events = history_search_data(self.conn, "Needle Alias", search_fields={"channel_names"})["watch"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["searchHits"], events[1]["searchHits"])
        self.assertEqual(events[0]["searchHits"][0]["segments"], [
            {"text": "Needle", "match": True}, {"text": " "}, {"text": "Alias", "match": True},
        ])

    def test_native_and_plugin_cards_sort_and_paginate_together(self):
        expected = {
            "newest": ["late", "ABCDEFGHIJK", "early", "abcdefghijk"],
            "oldest": ["early", "late", "abcdefghijk", "ABCDEFGHIJK"],
            "most_liked": ["late", "early", "abcdefghijk", "ABCDEFGHIJK"],
        }
        for sort, ids in expected.items():
            with self.subTest(sort=sort):
                pages = [self.search(sort=sort, limit=1, offset=offset) for offset in range(4)]
                rows = [page["results"][0] for page in pages]
                self.assertEqual([row.get("id") or row["item"]["video_id"] for row in rows], ids)
                self.assertEqual([page["total"] for page in pages], [4] * 4)
                self.assertTrue(all(page["counts"]["plugins"] == {"example": 2} for page in pages))
                self.assertTrue(all(page["counts"]["videos"] == 2 for page in pages))

    def test_blank_search_and_video_filters_do_not_leak_plugin_cards(self):
        blank = self.search(query="  ", sort="newest")
        self.assertEqual(blank["total"], 2)
        self.assertTrue(all(row["kind"] == "video" for row in blank["results"]))
        filtered = self.search(video_id_exclusion_filters=[{"abcdefghijk"}])
        self.assertEqual(filtered["total"], 2)
        self.assertEqual(filtered["counts"]["plugins"], {"example": 1})
        self.assertEqual({row["item"]["video_id"] for row in filtered["results"]}, {"ABCDEFGHIJK"})

    def test_grouped_omni_search_counts_each_video_once_before_sorting_and_pagination(self):
        self.conn.execute("UPDATE videos SET title='From plugin only' WHERE video_id='abcdefghijk'")
        self.conn.execute("UPDATE videos SET note='Needle in notes' WHERE video_id='ABCDEFGHIJK'")
        self.descriptors.extend([
            dict(self.descriptors[0], id="extra", like_count=3),
            dict(self.descriptors[1], id="also-late", like_count=1),
            dict(self.descriptors[0], id="legacy", pluginId="legacy", like_count=2),
            dict(self.descriptors[0], id="independent", standalone=True, video_id="", like_count=4),
        ])
        options = {
            "grouped_match_plugins": {"example", "subtitles"},
            "video_search_match_memberships": {"subtitles": {"ABCDEFGHIJK"}},
            "sort": "most_liked",
            "limit": 1,
        }
        pages = [self.search(**options, offset=offset) for offset in range(4)]
        self.assertEqual([page["total"] for page in pages], [4] * 4)
        self.assertTrue(all(page["counts"]["plugins"] == {"example": 3, "subtitles": 1, "legacy": 1} for page in pages))
        beta, independent, alpha, legacy = (page["results"][0] for page in pages)
        self.assertEqual([beta["kind"], independent["kind"], alpha["kind"], legacy["kind"]],
                         ["video", "plugin", "video", "plugin"])
        self.assertEqual([beta["item"]["video_id"], independent["id"], alpha["item"]["video_id"], legacy["id"]],
                         ["ABCDEFGHIJK", "independent", "abcdefghijk", "legacy"])
        self.assertEqual(beta["channelMatches"], {"example": [], "subtitles": []})
        self.assertEqual(beta["item"]["matchedNote"], "<mark>Needle</mark> in notes")
        self.assertEqual(alpha["channelMatches"], {"example": []})
        self.assertEqual(alpha["pluginSearchMatches"], ["legacy"])
        filtered = self.search(**options, video_id_exclusion_filters=[{"abcdefghijk"}])
        self.assertEqual(filtered["total"], 2)
        self.assertEqual(filtered["counts"]["plugins"], {"example": 2, "subtitles": 1})

    def test_channel_search_groups_all_sources_before_sort_and_pagination(self):
        self.conn.execute("INSERT INTO channels(channel_id, title) VALUES ('UCtarget', 'Needle channel')")
        self.conn.execute("UPDATE videos SET channel_id='UCtarget', upload_date='2024-01-01'")
        self.conn.execute("UPDATE videos SET title='Transcript only' WHERE video_id='abcdefghijk'")
        core.upsert_video(self.conn, "xXxXxXxXxXx", title="Needle elsewhere", channel_id="UCother")
        self.descriptors.extend([
            dict(self.descriptors[0], id="third", pluginId="another"),
            dict(self.descriptors[0], id="fourth"),
            dict(self.descriptors[0], id="elsewhere", video_id="xXxXxXxXxXx"),
            dict(self.descriptors[0], id="independent", standalone=True),
        ])
        pages = [self.search(video_channel_id="UCtarget", limit=1, offset=offset) for offset in range(2)]
        self.assertEqual([page["total"] for page in pages], [2, 2])
        self.assertEqual([page["sourceVideoTotal"] for page in pages], [2, 2])
        self.assertEqual(
            [(row["kind"], row.get("id") or row["item"]["video_id"]) for page in pages for row in page["results"]],
            [("video", "ABCDEFGHIJK"), ("video", "abcdefghijk")],
        )
        self.assertEqual(pages[0]["counts"]["videos"], 2)
        self.assertEqual(set(pages[1]["results"][0]["channelMatches"]), {"another", "example"})
        only_cards = self.search(video_channel_id="UCtarget", search_fields=set())
        self.assertEqual(only_cards["total"], 2)
        restricted = self.search(video_channel_id="UCtarget", video_id_exclusion_filters=[{"abcdefghijk"}])
        self.assertEqual(restricted["total"], 1)
        self.assertEqual(restricted["sourceVideoTotal"], 1)
        native_only = omni_search_data(self.conn, "needle", video_channel_id="UCtarget")
        self.assertEqual([row["item"]["video_id"] for row in native_only["results"]], ["ABCDEFGHIJK"])
        by_channel_name = omni_search_data(self.conn, "needle channel", video_channel_id="UCtarget")
        self.assertEqual(by_channel_name["results"], [])

    def test_standalone_cards_interleave_on_blank_search_across_pages(self):
        descriptors = [
            dict(self.descriptors[0], id="first", video_id="", standalone=True,
                 newest_at="2026-01-01T00:00:00.123456Z"),
            dict(self.descriptors[0], id="middle", video_id="notinlib123", standalone=True),
            dict(self.descriptors[0], id="feed-1", title="Z", newest_at="", standalone=True, feed_ordinal=1),
            dict(self.descriptors[0], id="feed-2", title="A", newest_at="", standalone=True, feed_ordinal=2),
        ]
        pages = [omni_search_data(
            self.conn, "", plugin_result_descriptors=descriptors, result_kinds={"video"},
            sort="newest", limit=2, offset=offset,
        ) for offset in (0, 2, 4)]
        self.assertEqual(
            [[row.get("id") or row["item"]["video_id"] for row in page["results"]] for page in pages],
            [["first", "ABCDEFGHIJK"], ["middle", "abcdefghijk"], ["feed-1", "feed-2"]],
        )
        self.assertEqual([page["total"] for page in pages], [6, 6, 6])
        self.assertEqual(pages[0]["counts"]["plugins"], {"example": 4})
        standalone_only = omni_search_data(self.conn, "", result_kinds=set(), plugin_result_descriptors=descriptors)
        self.assertEqual(standalone_only["total"], 4)

    def test_channel_notes_keep_fts_marks_across_separate_lines(self):
        self.conn.execute("INSERT INTO channels(channel_id) VALUES ('UCtarget')")
        self.conn.execute("UPDATE videos SET channel_id='UCtarget', note=? WHERE video_id='abcdefghijk'",
                          ("First singing line\nUnrelated\nA later note",))
        data = omni_search_data(self.conn, "sing lat", search_fields={"notes"}, video_channel_id="UCtarget")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["results"][0]["item"]["matchedNote"],
                         "First <mark>singing</mark> line\nUnrelated\nA <mark>later</mark> note")

    def test_playable_provider_contract_groups_tracks_and_videos_but_preserves_clip_identity(self):
        shared, only_track = "abcdefghijk", "outside0001"
        self.conn.execute(
            "INSERT INTO clips(clip_id,title,source_video_id) VALUES ('clip-one','Needle Clip',?)", (shared,),
        )
        first = PlayableMatchProvider("first-hit", (shared, only_track))
        second = StructuredMatchProvider("second-hit", (shared, only_track))
        manager = object.__new__(PluginManager)
        listen_dates = ["2025-01-01T01:00:00Z", "2025-01-02T01:00:00Z"]
        track_descriptors = [{"id": video_id, "video_id": video_id, "title": "Needle track",
                              "play_count": 2, "newest_at": listen_dates[-1]}
                             for video_id in (shared, only_track)]
        tracks = SimpleNamespace(
            standalone_search_result_descriptors=lambda query: {"descriptors": track_descriptors},
            hydrate_search_results=lambda ids, query: {id_: {"video_id": id_} for id_ in ids},
        )
        manager._records = {
            key: SimpleNamespace(instance=provider, state="loaded")
            for key, provider in [("first", first), ("second", second), ("tracks", tracks)]
        }
        params = {"result_plugin": ["first", "second"], "standalone_result_plugin": ["tracks"]}
        descriptors = server.plugin_search_card_query_data(manager, params, "Needle")["descriptors"]
        events = normalize_events("tracks", [
            {"id": f"{video_id}-{index}", "video_id": video_id, "watched_at": when,
             "label": "Music", "action": "Listened"}
            for video_id in (shared, only_track) for index, when in enumerate(listen_dates)
        ])
        pages = [omni_search_data(
            self.conn, "Needle", result_kinds={"video", "clip"}, sort="newest", limit=1, offset=offset,
            plugin_result_descriptors=descriptors, grouped_match_plugins={"first", "second"},
            plugin_history_events=events,
        ) for offset in range(4)]
        self.assertEqual([page["total"] for page in pages], [4] * 4)
        rows = [page["results"][0] for page in pages]
        self.assertCountEqual([row["kind"] for row in rows], ["video", "video", "plugin", "clip"])
        video = next(row for row in rows if row["kind"] == "video" and row["item"]["video_id"] == shared)
        self.assertEqual(video["item"]["watch_count"], 1)
        self.assertEqual(video["item"]["latest_watch_at"], "2024-01-01T00:00:00Z")
        self.assertEqual(video["item"]["track_activity"],
                         [{"pluginId": "tracks", "latest_at": listen_dates[-1], "count": 2}])
        self.assertEqual(next(row for row in rows if row["kind"] == "clip")["item"]["clip_id"], "clip-one")
        for page in pages:
            errors = []
            server.hydrate_plugin_search_cards(manager, page, "Needle", errors, params)
            self.assertEqual(errors, [])
        track = next(row for row in rows if row["kind"] == "plugin")
        for row in (video, track):
            self.assertEqual({key: lines[0]["target"] for key, lines in row["channelMatches"].items()},
                             {"first": "first-hit", "second": "second-hit"})
            modern = row["channelMatches"]["second"][0]
            self.assertEqual(modern["field"], "chapter_heading")
            self.assertEqual(modern["segments"], [
                {"text": "Café", "match": True}, {"text": " <mark>example</mark>", "match": False},
            ])
        for provider in (first, second):
            self.assertCountEqual(provider.requests, [[shared], [only_track]])
        standalone = manager.hydrate_search_results("second", [only_track], "cafe")
        self.assertEqual(standalone[only_track]["searchHits"][0], modern)

    def test_plugin_only_text_match_enters_the_native_video_filter_pipeline(self):
        payload = self.search(query="a phrase only the plugin indexed", search_fields=set())
        self.assertEqual(payload["total"], 4)
        self.assertEqual(payload["counts"]["plugins"], {"example": 2})
        self.assertEqual(payload["counts"]["videos"], 2)

    def test_filtered_later_page_still_uses_full_result_membership(self):
        for index in range(5):
            self.descriptors.append(dict(self.descriptors[0], id=f"extra-{index}"))
        page = self.search(sort="newest", limit=2, offset=6)
        self.assertEqual(page["total"], 9)
        self.assertEqual(page["counts"]["plugins"], {"example": 7})
        self.assertEqual(len(page["results"]), 2)


class PluginSearchBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = Mock()
        self.plugin.playable_search_lines = self.plugin.channel_search_lines = None
        self.plugin.hydrate_standalone_search_results = None
        self.manager = object.__new__(PluginManager)
        self.manager._records = {"example": SimpleNamespace(instance=self.plugin, state="loaded")}
        self.plugin.history_occurrences.return_value = []
        self.descriptor = {"id": "one", "video_id": "abcdefghijk", "title": "Title",
                           "newest_at": "2026-01-01T02:00:00+02:00", "oldest_at": None, "like_count": 0}

    def test_only_opted_in_search_routes_receive_separate_exclusions(self):
        self.plugin.handle_api.side_effect = lambda method, path, params: (200, params)
        original = {"q": ["New -live York -mix"], "offset": ["1"]}
        get = lambda route: self.manager.handle_api("example", "GET", route, original)[1]
        self.assertEqual(get("collection"), original)
        self.plugin.search_exclusion_paths = {"collection"}
        self.assertEqual(get("collection"), {"q": ["New York"], "excluded_terms": ["live", "mix"], "offset": ["1"]})
        self.assertEqual(get("messages"), original)
        original["q"] = ['festival "main stage" -"live stream"']
        self.assertEqual(get("collection"), {
            "q": ['festival "main stage"'], "excluded_terms": ['"live stream"'], "offset": ["1"],
        })
        self.plugin.standalone_search_result_descriptors.return_value = {"descriptors": []}
        for opt_in in (False, True):
            self.plugin.standalone_search_exclusions = opt_in
            self.manager.standalone_search_result_descriptors("example", "song", excluded_terms=("mix",))
            options = {"excluded_terms": ("mix",)} if opt_in else {}
            self.plugin.standalone_search_result_descriptors.assert_called_with("song", **options)

    def test_descriptors_are_bounded_validated_and_blank_queries_do_not_call_plugin(self):
        self.assertEqual(self.manager.search_result_descriptors("example", "  "), [])
        self.plugin.search_result_descriptors.assert_not_called()
        self.plugin.search_result_descriptors.return_value = [self.descriptor]
        rows = self.manager.search_result_descriptors("example", "match")
        self.assertEqual(rows[0]["newest_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(rows[0]["pluginId"], "example")
        for change in ({"video_id": "bad"}, {"newest_at": "2026-01-01"}, {"like_count": -1}, {"id": ""}):
            with self.subTest(change=change):
                self.plugin.search_result_descriptors.return_value = [dict(self.descriptor, **change)]
                with self.assertRaises(ValueError):
                    self.manager.search_result_descriptors("example", "match")
        self.plugin.search_result_descriptors.return_value = [self.descriptor, self.descriptor]
        with self.assertRaises(ValueError):
            self.manager.search_result_descriptors("example", "match")

    def test_hydration_only_accepts_requested_results(self):
        self.plugin.hydrate_search_results.return_value = {"one": {"text": "Saved"}}
        self.assertEqual(self.manager.hydrate_search_results("example", ["one"], "match"), {"one": {"text": "Saved"}})
        self.plugin.hydrate_search_results.return_value = {"unrequested": {}}
        with self.assertRaises(ValueError):
            self.manager.hydrate_search_results("example", ["one"], "match")

    def test_scoped_descriptors_can_narrow_lookup_and_validate_channel_membership(self):
        self.plugin.scoped_search_result_descriptors.return_value = [
            dict(self.descriptor, newest_at="2026-01-01"),
            dict(self.descriptor, id="outside", video_id="zyxwvutsrqp"),
        ]
        scope = frozenset({self.descriptor["video_id"]})
        rows = self.manager.search_result_descriptors("example", "match", video_ids=scope)
        self.assertEqual([(row["id"], row["newest_at"]) for row in rows], [("one", "2026-01-01")])
        self.plugin.scoped_search_result_descriptors.assert_called_once_with("match", video_ids=scope)
        self.plugin.search_result_descriptors.assert_not_called()
        self.plugin.scoped_search_result_descriptors = None
        self.plugin.search_result_descriptors.return_value = [
            self.descriptor, dict(self.descriptor, id="outside", video_id="zyxwvutsrqp"),
        ]
        self.assertEqual(len(self.manager.search_result_descriptors("example", "match", video_ids=scope)), 1)

    def test_server_requests_only_selected_plugins_and_hydrates_only_the_page(self):
        manager = Mock()
        manager.search_result_descriptors.return_value = [self.descriptor]
        data = server.plugin_search_card_query_data(manager, {"result_plugin": ["example", "example"]}, "match")
        manager.search_result_descriptors.assert_called_once_with("example", "match")
        self.assertEqual(data["descriptors"], [self.descriptor])
        manager.hydrate_search_results.return_value = {"one": {"text": "Saved"}}
        page = {"results": [{"kind": "plugin", "pluginId": "example", "id": "one", "item": {}}]}
        server.hydrate_plugin_search_cards(manager, page, "match", [])
        manager.hydrate_search_results.assert_called_once_with("example", ["one"], "match")
        self.assertEqual(page["results"][0]["item"], {"text": "Saved"})
        self.assertEqual(server.plugin_search_card_query_data(manager, {"result_plugin": ["example"]}, " "),
                         {"descriptors": [], "errors": [], "filter_counts": {}})

    def test_grouped_hydration_uses_page_video_ids_and_existing_author_filters(self):
        self.plugin.playable_search_lines = None
        self.plugin.channel_search_lines = None
        self.assertFalse(self.manager.supports_grouped_search_matches("example"))
        self.plugin.search_filter_keys = {"own", "others"}
        lines = [{"target": "message-1", "snippet": "A <mark>match</mark>"}]
        self.plugin.channel_search_lines = Mock(return_value={"abcdefghijk": lines})
        self.assertTrue(self.manager.supports_grouped_search_matches("example"))
        page = {"results": [
            {"kind": "video", "item": {"video_id": "abcdefghijk"}, "channelMatches": {"example": []}},
            {"kind": "video", "item": {"video_id": "ABCDEFGHIJK"}},
        ]}
        filters = {"own": False, "others": True}
        server.hydrate_plugin_search_cards(self.manager, page, "match", [], {
            "plugin_filters_example": ['{"own":false,"others":true}'],
        })
        self.plugin.channel_search_lines.assert_called_once_with(["abcdefghijk"], "match", filters=filters)
        self.plugin.hydrate_search_results.assert_not_called()
        self.assertEqual(page["results"][0]["channelMatches"], {"example": lines})

    def test_standalone_request_accepts_blank_queries_and_unidentified_feed_rows(self):
        self.plugin.search_filter_keys = {"unknown"}
        self.plugin.standalone_search_result_descriptors.return_value = {
            "descriptors": [dict(self.descriptor, video_id="", newest_at=None, feed_ordinal=1),
                            dict(self.descriptor, id="exact", history_event_id="listen", play_count=4)],
            "filterCounts": {"unknown": 2},
        }
        result = server.plugin_search_card_query_data(self.manager, {
            "standalone_result_plugin": ["example", "example"],
            "plugin_filters_example": ['{"unknown":true}'],
        }, "")
        self.plugin.standalone_search_result_descriptors.assert_called_once_with("", filters={"unknown": True})
        self.assertEqual(result["filter_counts"], {"example": {"unknown": 2}})
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["descriptors"][0]["video_id"], "")
        self.assertTrue(result["descriptors"][0]["standalone"])
        self.assertNotIn("history_event_id", result["descriptors"][0])
        self.assertEqual(result["descriptors"][1]["history_event_id"], "plugin:example:listen")
        self.plugin.standalone_search_fields = frozenset({"titles", "channel_names"})
        server.plugin_search_card_query_data(self.manager, {
            "standalone_result_plugin": ["example"], "search_fields": ["channel_names,notes"],
        }, "creator")
        self.plugin.standalone_search_result_descriptors.assert_called_with("creator", search_fields={"channel_names"})
        self.assertEqual(result["descriptors"][1]["play_count"], 4)
        self.plugin.hydrate_search_results.return_value = {"exact": {"title": "Track"}}
        page = {"results": [{"kind": "plugin", "pluginId": "example", "id": "exact", "item": {"play_count": 4}}]}
        server.hydrate_plugin_search_cards(self.manager, page, "", [])
        self.assertEqual(page["results"][0]["item"], {"title": "Track", "play_count": 4})

    def test_plugin_failures_leave_native_results_available(self):
        manager = Mock()
        manager.search_result_descriptors.side_effect = RuntimeError("offline")
        data = server.plugin_search_card_query_data(manager, {"result_plugin": ["example"]}, "match")
        self.assertEqual(data["descriptors"], [])
        self.assertEqual(data["errors"][0]["message"], "offline")
        manager.hydrate_search_results.side_effect = RuntimeError("unavailable")
        page = {"results": [{"kind": "video", "item": {}},
                            {"kind": "plugin", "pluginId": "example", "id": "one", "item": {}}]}
        server.hydrate_plugin_search_cards(manager, page, "match", [])
        self.assertNotIn("error", page["results"][0])
        self.assertEqual(page["results"][1]["error"], "unavailable")

    def test_channel_card_hydration_rejects_a_changed_source(self):
        manager = Mock()
        manager.hydrate_search_results.return_value = {"one": {"video_id": "zyxwvutsrqp"}}
        page = {
            "sourceVideoTotal": 1,
            "results": [{"kind": "plugin", "pluginId": "example", "id": "one", "item": {"video_id": "abcdefghijk"}}],
        }
        server.hydrate_plugin_search_cards(manager, page, "match", [])
        self.assertTrue(page["resultsIncomplete"])
        self.assertIn("changed source", page["results"][0]["error"])
        self.assertEqual(page["results"][0]["item"]["video_id"], "abcdefghijk")

    def test_optional_filters_reach_matching_and_hydration_without_breaking_legacy_plugins(self):
        self.plugin.search_filter_keys = {"first", "second"}
        self.plugin.search_result_descriptors.return_value = [self.descriptor]
        self.plugin.hydrate_search_results.return_value = {"one": {"text": "Selected"}}
        self.plugin.filter_videos.return_value = {"video_ids": ["abcdefghijk"], "search_match_ids": ["abcdefghijk"]}
        filters = {"first": True, "second": False}
        params = {"result_plugin": ["example"], "video_search_plugin": ["example"],
                  "plugin_filters_example": ['{"first":true,"second":false}']}
        data = server.plugin_search_card_query_data(self.manager, params, "match")
        self.assertEqual(len(data["descriptors"]), 1)
        self.plugin.search_result_descriptors.assert_called_once_with("match", filters=filters)
        server.video_plugin_query_data(self.manager, params, "match")
        self.plugin.filter_videos.assert_called_once_with("match", filters=filters)
        page = {"results": [{"kind": "plugin", "pluginId": "example", "id": "one"}]}
        server.hydrate_plugin_search_cards(self.manager, page, "match", [], params)
        self.plugin.hydrate_search_results.assert_called_once_with(["one"], "match", filters=filters)
        for bad in ({"unknown": True}, {"first": 1}, {"first": "false"}):
            with self.assertRaises(ValueError):
                self.manager.search_result_descriptors("example", "match", filters=bad)
        self.plugin.search_filter_keys = ()
        with self.assertRaises(ValueError):
            self.manager.search_result_descriptors("example", "match", filters=filters)
        self.manager.search_result_descriptors("example", "match")
        self.plugin.search_result_descriptors.assert_called_with("match")
        for raw in ('[]', '{"first":1}', 'null', 'bad json'):
            with self.assertRaises(ValueError):
                server.plugin_search_filter_kwargs({"plugin_filters_example": [raw]}, "example")

    def test_partial_matching_retains_validated_presence_and_never_claims_matches(self):
        self.plugin.filter_videos.return_value = {
            "video_ids": ["abcdefghijk"], "search_match_ids": [], "search_error": "Verification unavailable",
        }
        with self.assertRaises(PartialVideoSearchError) as raised:
            self.manager.filter_videos("example", "needle")
        self.assertEqual(raised.exception.video_ids, {"abcdefghijk"})
        for constraint, field in (("video_filter_plugin", "video_id_filters"),
                                  ("video_exclude_filter_plugin", "video_id_exclusion_filters")):
            data = server.video_plugin_query_data(self.manager, {
                constraint: ["example"], "video_search_plugin": ["example"],
            }, "needle", isolate_errors=True)
            self.assertEqual(data[field], [frozenset({"abcdefghijk"})])
            self.assertEqual(data["video_facet_memberships"], {"example": frozenset({"abcdefghijk"})})
            self.assertEqual(data["video_search_match_ids"], set())
            self.assertEqual(len(data["errors"]), 1)
        self.plugin.filter_videos.return_value["search_match_ids"] = ["abcdefghijk"]
        with self.assertRaises(ValueError):
            self.manager.filter_videos("example", "needle")

    def test_unavailable_membership_is_optional_unless_explicitly_restricted(self):
        self.plugin.filter_videos.side_effect = RuntimeError("offline")
        params = {"video_search_plugin": ["example"]}
        data = server.video_plugin_query_data(self.manager, params, "needle", isolate_errors=True)
        self.assertEqual(data["video_search_match_ids"], set())
        self.assertEqual(data["video_facet_memberships"], {})
        self.assertEqual(len(data["errors"]), 1)
        for constraint in ("video_filter_plugin", "video_exclude_filter_plugin"):
            with self.assertRaisesRegex(RuntimeError, "No results are shown"):
                server.video_plugin_query_data(self.manager, {**params, constraint: ["example"]},
                                               "needle", isolate_errors=True)

    def test_omni_route_returns_partial_native_results_and_recovers_without_changing_query(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            core.migrate_database(path)
            conn = core.connect(path)
            with conn:
                core.upsert_video(conn, "abcdefghijk", title="Needle native match", source="metadata")
            conn.close()
            handler = object.__new__(server.LibraryHandler)
            handler.db_path, handler.config_data = path, {}
            handler.plugin_manager = self.manager
            handler.send_json = Mock()
            self.plugin.filter_videos.return_value = {
                "video_ids": ["abcdefghijk"], "search_match_ids": [], "search_error": "Verification unavailable",
            }
            self.plugin.project_videos.return_value = []
            self.plugin.search_result_descriptors.return_value = [self.descriptor]
            self.plugin.hydrate_search_results.return_value = {"one": {"text": "Selected author"}}
            route = urllib.parse.urlparse('/api/search?q=needle&kinds=video&video_search_plugin=example&result_plugin=example')
            handler._handle_library_get(route)
            data = handler.send_json.call_args.args[0]
            self.assertEqual(handler.send_json.call_args.kwargs, {})
            self.assertEqual(data["total"], 1)
            self.assertEqual(data["results"][0]["kind"], "video")
            self.assertTrue(data["resultsIncomplete"])
            self.assertFalse(data["totalIsExact"])
            self.assertFalse(data["countsAreExact"])
            self.assertEqual(len(data["pluginErrors"]), 1)
            self.plugin.search_result_descriptors.assert_not_called()
            self.plugin.hydrate_search_results.assert_not_called()
            self.plugin.filter_videos.return_value.pop("search_error")
            handler._handle_library_get(route)
            recovered = handler.send_json.call_args.args[0]
            self.assertEqual(recovered["total"], 2)
            self.assertNotIn("pluginErrors", recovered)
            self.assertNotIn("resultsIncomplete", recovered)
            self.assertEqual({row["kind"] for row in recovered["results"]}, {"video", "plugin"})

    def test_scoped_search_retains_native_matches_and_recovers_from_partial_provider(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            core.migrate_database(path)
            conn = core.connect(path)
            with conn:
                for video_id, title in (("abcdefghijk", "Needle native"),
                                        ("ABCDEFGHIJK", "Plugin only"),
                                        ("outside0001", "Needle outside")):
                    core.upsert_video(conn, video_id, title=title, source="metadata")
                conn.execute("INSERT INTO playlists(playlist_id, title) VALUES ('PLtest', 'Test')")
                conn.executemany(
                    "INSERT INTO playlist_items(playlist_id, position, video_id, membership_state) "
                    "VALUES ('PLtest', ?, ?, 'current')",
                    [(1, "abcdefghijk"), (2, "ABCDEFGHIJK")],
                )
                conn.execute("INSERT INTO channels(channel_id, title) VALUES ('UCtest', 'Test')")
                conn.execute("UPDATE videos SET channel_id='UCtest' WHERE video_id <> 'outside0001'")
            conn.close()
            handler = object.__new__(server.LibraryHandler)
            handler.db_path, handler.config_data = path, {}
            handler.plugin_manager = self.manager
            handler.send_json = Mock()
            for base in ('/api/playlists/PLtest/videos?', '/api/videos?scope=channel&channel_id=UCtest&'):
                with self.subTest(base=base):
                    route = urllib.parse.urlparse(base + 'q=needle&video_search_plugin=example')
                    self.plugin.filter_videos.side_effect = None
                    self.plugin.filter_videos.return_value = {
                        "video_ids": ["abcdefghijk", "ABCDEFGHIJK"],
                        "search_match_ids": [], "search_error": "Verification unavailable",
                    }
                    handler._handle_library_get(route)
                    data = handler.send_json.call_args.args[0]
                    self.assertEqual(handler.send_json.call_args.kwargs, {})
                    self.assertEqual([row['video_id'] for row in data['results']], ['abcdefghijk'])
                    self.assertTrue(data['resultsIncomplete'])
                    self.assertFalse(data['totalIsExact'])
                    self.assertFalse(data['countsAreExact'])
                    self.assertEqual(data['pluginErrors'][0]['message'], 'Verification unavailable')
                    self.plugin.filter_videos.return_value = {
                        "video_ids": ["abcdefghijk", "ABCDEFGHIJK", "outside0001"],
                        "search_match_ids": ["ABCDEFGHIJK", "outside0001"],
                    }
                    handler._handle_library_get(route)
                    recovered = handler.send_json.call_args.args[0]
                    self.assertEqual({row['video_id'] for row in recovered['results']},
                                     {'abcdefghijk', 'ABCDEFGHIJK'})
                    self.assertNotIn('resultsIncomplete', recovered)
                    self.plugin.filter_videos.side_effect = RuntimeError('offline')
                    for constraint in ('video_filter_plugin', 'video_exclude_filter_plugin'):
                        handler._handle_library_get(urllib.parse.urlparse(
                            base + f'q=needle&{constraint}=example&video_search_plugin=example'))
                        self.assertEqual(handler.send_json.call_args.kwargs, {'status': 503})
                        self.assertIn('No results are shown', handler.send_json.call_args.args[0]['message'])

    def test_restrictive_filter_failure_returns_explanation_instead_of_native_matches(self):
        handler = object.__new__(server.LibraryHandler)
        handler.config_data = {}
        handler.plugin_manager = self.manager
        handler.send_json = Mock()
        self.plugin.filter_videos.side_effect = RuntimeError("offline")
        for constraint in ('video_filter_plugin', 'video_exclude_filter_plugin'):
            handler._handle_library_get(urllib.parse.urlparse(
                f'/api/search?q=needle&{constraint}=example&video_search_plugin=example',
            ))
            self.assertEqual(handler.send_json.call_args.kwargs, {"status": 503})
            self.assertIn("No results are shown", handler.send_json.call_args.args[0]["message"])

    def test_option_counts_reuse_video_facets_and_ignore_provider_option_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            core.migrate_database(path)
            conn = core.connect(path)
            with conn:
                core.upsert_video(conn, "abcdefghijk", title="Needle", source="metadata")
                core.upsert_video(conn, "ABCDEFGHIJK", title="Needle short", source="metadata", video_type="short")
            conn.close()
            self.plugin.search_filter_keys = {"own", "others"}
            self.plugin.filter_videos.return_value = {
                "video_ids": ["abcdefghijk", "ABCDEFGHIJK"], "search_match_ids": [],
            }
            self.plugin.video_search_option_memberships.return_value = {
                "own": ["abcdefghijk"], "others": ["abcdefghijk", "ABCDEFGHIJK"],
            }
            handler = object.__new__(server.LibraryHandler)
            handler.db_path, handler.config_data = path, {}
            handler.plugin_manager = self.manager
            handler.send_json = Mock()
            route = urllib.parse.urlparse("/api/search?" + urllib.parse.urlencode({
                "q": "needle", "video_option_count_plugin": "example", "video_type": "video,unknown",
                "video_facet_plugin": "example", "video_search_plugin": "example",
                "plugin_filters_example": '{"own":true,"others":false}', "offset": 10,
            }))
            handler._handle_library_get(route)
            handler.send_json.assert_called_once_with({"filterCounts": {"own": 1, "others": 1}})
            self.plugin.video_search_option_memberships.assert_called_once_with("")
            self.plugin.filter_videos.assert_called_with("needle")
            self.plugin.video_search_option_memberships.side_effect = RuntimeError("offline")
            handler._handle_library_get(route)
            self.assertEqual(handler.send_json.call_args.kwargs, {"status": 503})
            handler._handle_library_get(urllib.parse.urlparse("/api/search?q=needle&kinds=video"))
            self.assertEqual(handler.send_json.call_args.args[0]["total"], 2)

    def test_positive_video_option_filter_narrows_native_browse_and_title_matches(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "library.sqlite3"
            core.migrate_database(path)
            with core.connect(path) as conn:
                core.upsert_video(conn, "abcdefghijk", title="Needle own", source="metadata")
                core.upsert_video(conn, "ABCDEFGHIJK", title="Needle other", source="metadata")
            conn.close()
            self.plugin.search_filter_keys = {"own", "others"}
            self.plugin.filter_videos.return_value = {"video_ids": ["abcdefghijk", "ABCDEFGHIJK"]}
            self.plugin.restrict_video_filter.return_value = ["abcdefghijk"]
            handler = object.__new__(server.LibraryHandler)
            handler.db_path, handler.config_data = path, {}
            handler.plugin_manager = self.manager
            handler.send_json = Mock()
            base = {"kinds": "video", "video_facet_plugin": "example", "video_search_plugin": "__none__",
                    "plugin_filters_example": '{"own":true,"others":false}'}

            def search(**changes):
                query = urllib.parse.urlencode(base | changes)
                handler._handle_library_get(urllib.parse.urlparse(f"/api/search?{query}"))
                return handler.send_json.call_args.args[0]

            for query in ("", "needle"):
                with self.subTest(query=query):
                    data = search(q=query, video_filter_plugin="example")
                    self.assertEqual([row["item"]["video_id"] for row in data["results"]], ["abcdefghijk"])
                    self.assertEqual(data["metaCounts"]["videoPlugins"]["example"], {"present": 2, "absent": 0})
            self.plugin.restrict_video_filter.assert_called_with(
                frozenset({"abcdefghijk", "ABCDEFGHIJK"}), filters={"own": True, "others": False},
            )

            self.plugin.restrict_video_filter.side_effect = RuntimeError("Verification unavailable")
            error = search(video_filter_plugin="example")
            self.assertEqual(handler.send_json.call_args.kwargs, {"status": 503})
            self.assertIn("Verification unavailable", error["message"])
            self.plugin.restrict_video_filter.reset_mock()
            self.assertEqual(search(q="needle")["total"], 2)
            self.assertEqual(search(video_exclude_filter_plugin="example")["total"], 0)
            self.plugin.restrict_video_filter.assert_not_called()
            self.plugin.restrict_video_filter = None
            self.assertEqual(search(video_filter_plugin="example")["total"], 2)

    def test_provider_option_restriction_cannot_add_video_ids(self):
        self.plugin.search_filter_keys = {"own"}
        self.plugin.restrict_video_filter.return_value = ["ABCDEFGHIJK"]
        with self.assertRaisesRegex(ValueError, "cannot add videos"):
            self.manager.restrict_video_filter("example", frozenset({"abcdefghijk"}), filters={"own": True})

    def test_disabled_plugin_in_stale_search_requests(self):
        manager = PluginManager({'plugins': {'example': {'enabled': False}}}, entry_points=[])
        params = {key: ['example'] for key in ('video_search_plugin', 'video_facet_plugin',
                                               'result_plugin', 'clip_search_plugin', 'clip_facet_plugin')}
        params['plugin_filters_example'] = ['{"own":true}']
        data = server.video_plugin_query_data(manager, params, 'needle', isolate_errors=True)
        self.assertEqual(data['errors'], [])
        self.assertEqual(data['video_facet_memberships'], {})
        self.assertEqual(server.plugin_search_card_query_data(manager, params, 'needle'),
                         {'descriptors': [], 'errors': [], 'filter_counts': {}})
        self.assertEqual(server.clip_plugin_query_data(manager, params, 'needle', [])['clip_facet_memberships'], {})
        for key in ('video_filter_plugin', 'video_exclude_filter_plugin'):
            with self.assertRaisesRegex(LookupError, 'disabled'):
                server.video_plugin_query_data(manager, {**params, key: ['example']}, 'needle', isolate_errors=True)

    def test_native_only_route_does_not_invoke_an_unavailable_provider(self):
        self.plugin.filter_videos.side_effect = RuntimeError("offline")
        data = server.video_plugin_query_data(self.manager, {"video_search_plugin": ["__none__"]},
                                              "needle", isolate_errors=True)
        self.assertEqual(data["errors"], [])
        self.plugin.filter_videos.assert_not_called()


if __name__ == "__main__":
    unittest.main()
