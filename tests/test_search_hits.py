"""Native word and ID matches, field evidence and provider excerpts share one presentation."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlencode

from tests.library_fixture import CHANNEL, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core, queries
from yt_library.annotations import save_entity_annotation
from yt_library.search_hits import (
    FTS_MARK_END, FTS_MARK_START, marked_segments, matching_lines, native_search_hits,
    fts_expression, normalize_search_hit, search_segments, text_segments,
)


class NativeSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = OfflineService(create_library(root / "library"))
        self.addCleanup(self.host.shutdown)
        self.conn = self.enterContext(closing(core.connect(self.host.database)))
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET title=?,description=? WHERE video_id=?",
                ("Zum Straße Café", "One\r\n\r\nÀ bientôt\nTwo", VIDEO),
            )
            self.conn.execute("UPDATE playlists SET title=?, description=?", ("Rue Straße", "À bientôt"))
            self.conn.execute("UPDATE clips SET title=?", ("Straße excerpt",))
            self.conn.execute("UPDATE channels SET title=?, aliases=?, status_reason=?",
                              ("Straße Channel", "@Été", "À bientôt"))
            save_entity_annotation(self.conn, "video", VIDEO, "café notes", ["Maßstab", "Other"])

    def api(self, path: str, query: str, **options) -> dict:
        with self.host.request("/api/" + path + "?" + urlencode({"q": query, **options})) as response:
            self.assertEqual(response.status, 200, path)
            return json.load(response)

    def matched(self, item: dict) -> list[tuple[str, str]]:
        return [(hit["field"], segment["text"]) for hit in item["searchHits"]
                for segment in hit["segments"] if segment.get("match")]

    def test_omni_titles_channel_names_and_descriptions_have_original_text_evidence(self) -> None:
        for query in ("Straße", "strasse", "STRASSE", "  straße "):
            with self.subTest(query=query):
                data = self.api("search", query, search_fields="titles")
                self.assertEqual(data["total"], 3)
                self.assertEqual({r["kind"] for r in data["results"]}, {"video", "playlist", "clip"})
                for row in data["results"]:
                    self.assertEqual(self.matched(row["item"]), [("titles", "Straße")])
                channels = self.api("search", query, kinds="channel", search_fields="channel_names")
                self.assertEqual(channels["total"], 1)
                self.assertEqual(self.matched(channels["results"][0]["item"]), [("channel_names", "Straße")])
        descriptions = self.api("search", "à BIENTÔT", search_fields="descriptions")
        self.assertEqual({r["kind"] for r in descriptions["results"]}, {"video", "playlist", "channel"})
        for row in descriptions["results"]:
            self.assertEqual(self.matched(row["item"]), [("descriptions", "À"), ("descriptions", "bientôt")])
        aliases = self.api("search", "ÉTÉ", search_fields="channel_names")
        self.assertEqual({r["kind"] for r in aliases["results"]}, {"video", "playlist", "channel", "clip"})
        for row in aliases["results"]:
            self.assertEqual(self.matched(row["item"]), [("channel_names", "Été")])

    def test_history_heatmap_collections_and_paged_lists_agree_with_search(self) -> None:
        for query, field, mark in (
            ("strasse", "titles", "Straße"), ('"à bientôt"', "descriptions", "À bientôt"),
        ):
            with self.subTest(field=field):
                search = self.api("search", query, search_fields=field, kinds="video", video_channel_id=CHANNEL)
                self.assertEqual(search["total"], 1)
                self.assertEqual(self.matched(search["results"][0]["item"]), [(field, mark)])
                for path, count, scope in (("videos", 1, {}), (f"playlists/{PLAYLIST}/videos", 2, {}),
                                           ("videos", 1, {"scope": "channel", "channel_id": CHANNEL})):
                    data = self.api(path, query, search_fields=field, **scope)
                    self.assertEqual(data["total"], count, path)
                    for item in data["results"]:
                        self.assertEqual(self.matched(item), [(field, mark)])
                history = self.api("history/search", query, search_fields=field)
                daily = self.api("history/activity", query, search_fields=field)
                self.assertEqual(history["totals"]["filtered_watch_rows"], 2)
                self.assertEqual(sum(day["watch_count"] for day in daily["activity"]), 2)
                for item in history["watch"]:
                    self.assertEqual(self.matched(item), [(field, mark)])
                for path in ("channels", "playlists"):
                    self.assertEqual(self.api(path, query)["total"], 1)
        self.assertEqual(self.api("search", "cafe", search_fields="titles")["total"], 0)

    def test_word_prefixes_and_quoted_words_have_the_same_boundaries_across_views(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE videos SET title='Olive stream, streaming live',description='festival' WHERE video_id=?", (VIDEO,))
            save_entity_annotation(self.conn, "video", VIDEO, "Streaming live", ["Olive streaming live", "festival"])
        for field in ("titles", "tags", "notes"):
            for query, total in (("live stream", 1), ("STR LIV", 1), ("ive", 0), ('"streaming live"', 1),
                                 ('"live stream"', 0), ('"stream live"', 0), ("str -liv", 0),
                                 ('stream -"streaming live"', 0)):
                with self.subTest(field=field, query=query):
                    page = self.api("search", query, search_fields=field, kinds="video")
                    self.assertEqual(page["total"], total)
        for fields in ("titles,descriptions", "tags"):
            self.assertEqual(self.api("search", "liv fest", kinds="video", search_fields=fields)["total"], 0)
        for route in ("search", "videos", f"playlists/{PLAYLIST}/videos", "history/search"):
            data = self.api(route, "liv str", search_fields="titles")
            rows = data.get("results", data.get("watch"))
            self.assertTrue(rows)
            for row in rows:
                self.assertEqual(self.matched(row.get("item", row)), [
                    ("titles", "stream"), ("titles", "streaming"), ("titles", "live"),
                ])
        self.assertEqual(sum(day["watch_count"] for day in self.api(
            "history/activity", "liv str", search_fields="titles",
        )["activity"]), 2)

    def test_id_fragments_match_anywhere_and_quoted_ids_require_the_entire_value(self) -> None:
        for kind, identity in (("video", VIDEO), ("channel", CHANNEL), ("playlist", PLAYLIST)):
            middle = identity[2:-2]
            for query, present in ((middle, True), (f'"{middle}"', False), (f'"{identity}"', True)):
                rows = self.api("search", query, kinds=kind, search_fields="ids")["results"]
                self.assertEqual(any(row["item"][kind + "_id"] == identity for row in rows), present)
                if present:
                    self.assertIn(("ids", query.strip('"')), self.matched(rows[0]["item"]))
        with self.conn:
            self.conn.execute("UPDATE videos SET title='session' WHERE video_id=?", (VIDEO,))
        for query, count in (('session -"0001"', 1), ('session -0001', 0), (f'session -"{VIDEO}"', 0)):
            self.assertEqual(self.api("search", query, kinds="video", search_fields="ids,titles")["total"], count)

    def test_wildcards_are_literal_and_fields_cannot_match_across_a_boundary(self) -> None:
        literal = "%_\\"
        with self.conn:
            self.conn.execute("UPDATE videos SET title=? WHERE video_id=?", ("100" + literal + " now", VIDEO))
            self.conn.execute("UPDATE channels SET description='not a', status_reason='phrase'")
            self.conn.execute("UPDATE playlists SET title='One', description='Two'")
        for query in (literal, "%", "_", "\\"):
            with self.subTest(query=query):
                data = self.api("search", query, kinds="video", search_fields="titles")
                self.assertEqual(data["total"], 1)
                self.assertEqual(self.matched(data["results"][0]["item"]), [("titles", query)])
                self.assertEqual(self.api("history/search", query, search_fields="titles")["totals"]["filtered_watch_rows"], 2)
        self.assertEqual(self.api("search", "a phrase", kinds="channel", search_fields="descriptions")["total"], 0)
        self.assertEqual(self.api("channels", "Channel UCexample")["total"], 0)
        self.assertEqual(self.api("playlists", "One Straße")["total"], 0)

    def test_tags_keep_normalization_and_notes_keep_full_text_semantics(self) -> None:
        tagged = queries.omni_search_data(self.conn, "ＭＡＳＳＳＴＡＢ", search_fields={"tags"})
        self.assertEqual(self.matched(tagged["results"][0]["item"]), [("tags", "Maßstab")])
        noted = queries.omni_search_data(self.conn, "not", search_fields={"notes"})
        self.assertEqual(self.matched(noted["results"][0]["item"]), [("notes", "notes")])
        self.assertEqual(queries.omni_search_data(self.conn, "ote", search_fields={"notes"})["total"], 0)


class SearchEvidenceTests(unittest.TestCase):
    def test_word_boundaries_and_whole_word_index_queries(self) -> None:
        self.assertEqual(fts_expression('one two "three four"'), '"one" AND "two" AND "three four"')
        self.assertEqual(search_segments("live", "  "), [])
        self.assertEqual(search_segments("Olive stream", "live str"), [])

    def test_adjacent_overlapping_and_expanded_matches_map_back_to_source_characters(self) -> None:
        for text, terms, expected in (
            ("", ["x"], []),
            ("plain", [""], [{"text": "plain"}]),
            ("X Straße! Y", ["", "strasse", "ras", "ss", "e!", "strasse"],
             [{"text": "X "}, {"text": "Straße!", "match": True}, {"text": " Y"}]),
            ("ß·ß", ["s"], [{"text": "ß", "match": True}, {"text": "·"}, {"text": "ß", "match": True}]),
            ("😎İ", ["i"], [{"text": "😎"}, {"text": "İ", "match": True}]),
            ("A[B]C", ["[", "b", "]"], [{"text": "A"}, {"text": "[B]", "match": True}, {"text": "C"}]),
        ):
            with self.subTest(text=text):
                self.assertEqual(text_segments(text, terms), expected)
                self.assertEqual("".join(part["text"] for part in expected), text)
        self.assertEqual(native_search_hits("channel", {}, " ", {"ids"}), [])
        self.assertEqual(native_search_hits("unsupported", {}, "text", {"ids"}), [])
        self.assertEqual(native_search_hits("clip", {"tags": ["Ｆｕｌｌ"]}, "full", {"tags"}),
                         [{"field": "tags", "segments": [{"text": "Ｆｕｌｌ", "match": True}]}])

    def test_multiline_hits_preserve_source_spelling_and_omit_unmarked_lines(self) -> None:
        marked = "ignore\n\nleft " + FTS_MARK_START + "Été\r\n\r\nnext" + FTS_MARK_END + " right\r\nignore"
        hit = normalize_search_hit({"field": "cue", "markedText": marked, "target": "cue:1", "offsetMs": 0},
                                   require_target=True)
        self.assertEqual(set(hit), {"field", "segments", "target", "offsetMs"})
        self.assertEqual(hit["offsetMs"], 0)
        self.assertEqual(matching_lines(hit["segments"]), [
            [{"text": "left ", "match": False}, {"text": "Été", "match": True}],
            [{"text": "next", "match": True}, {"text": " right", "match": False}],
        ])
        self.assertEqual(marked_segments("<mark>x</mark>"), [{"text": "<mark>x</mark>", "match": False}])
        legacy = {"snippet": "<mark>foo</mark>", "target": "cue:2"}
        self.assertEqual(normalize_search_hit(legacy, require_target=True), legacy)

    def test_provider_evidence_rejects_invalid_segments_targets_and_offsets(self) -> None:
        valid = {"field": "cue", "target": "line1", "segments": [{"text": "x", "match": True}]}
        for changes in (
            {"field": ""}, {"field": 0}, {"target": ""}, {"target": 1}, {"label": 1},
            {"offsetMs": True}, {"offsetMs": -1}, {"segments": "x"}, {"segments": ["x"]},
            {"segments": [{"text": 4}]}, {"segments": [{"text": "x", "match": "true"}]},
            {"segments": [{"text": "", "match": True}]}, {"segments": [{"text": "x"}]},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "Invalid structured"):
                normalize_search_hit({**valid, **changes}, require_target=True)
        with self.assertRaisesRegex(ValueError, "detail target"):
            normalize_search_hit({"snippet": "missing"}, require_target=True)
        with self.assertRaisesRegex(ValueError, "mappings"):
            normalize_search_hit("not a record")
        self.assertEqual(normalize_search_hit({**valid, "offsetMs": None, "unknown": 1}), {**valid, "offsetMs": None})
