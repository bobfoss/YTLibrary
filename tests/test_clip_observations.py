"""Compare YouTube observations through watch, Clip detail and Clip discovery."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import CLIP, VIDEO, create_library
from yt_library import core, queries
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config
from yt_library.search_request import SearchEvidence, SearchRequest, SearchScope


def page(data: dict, player: dict) -> str:
    return f"var ytInitialData = {json.dumps(data)}; var ytInitialPlayerResponse = {json.dumps(player)};"


def clip_data(**attribution) -> dict:
    return {
        "clipAttributionRenderer": {"title": {"simpleText": "Example Clip"}, **attribution},
        "clipConfig": {"postId": CLIP, "startTimeMs": "8100", "endTimeMs": "11000"},
    }


class ClipObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = LibraryPaths.from_config(load_config(create_library(root / "amber")))
        self.db = self.enterContext(closing(core.connect(self.paths.database)))

    def detail(self) -> dict:
        return queries.clip_detail_data(self.db, CLIP)

    def test_clip_page_and_watch_recognize_the_same_explicit_player_states(self) -> None:
        ok = {"status": "OK"}
        offline = {"status": "LIVE_STREAM_OFFLINE"}
        for details, status, microformat, expected in (
            ({}, ok, {}, ("public", 1)),
            ({"isPrivate": True}, ok, {}, ("private", 1)),
            ({}, ok, {"isUnlisted": True}, ("unlisted", 1)),
            ({"isUpcoming": True, "isPrivate": True}, offline, {}, ("private", 0)),
            ({}, {"status": "UNPLAYABLE", "reason": "Members only"}, {}, ("subscriber_only", 0)),
            ({}, {"status": "ERROR", "reason": "Removed", "errorScreen": {
                "playerLegacyDesktopYpcOfferRenderer": None,
            }}, {}, ("unavailable", 0)),
        ):
            with self.subTest(expected=expected):
                player = {"videoDetails": {"videoId": VIDEO, **details}, "playabilityStatus": status,
                          "microformat": {"playerMicroformatRenderer": microformat}}
                html = page(clip_data(), player)
                watch = core.extract_watch_metadata(html, VIDEO)
                self.assertEqual((watch["availability"], core.storable_watch_playability_value(watch)), expected)
                with patch.object(core, "request_text", return_value=html) as read:
                    detail = core.fetch_clip_metadata(None, "https://www.youtube.com/clip/" + CLIP)
                    read.assert_called_once_with(None, "https://www.youtube.com/clip/" + CLIP)
                with self.db:
                    core.save_clip_metadata(self.db, detail, fetched=True)
                item = self.detail()
                self.assertEqual((item["source_availability"], item["source_is_playable"]), expected)
                self.assertEqual((item["availability"], item["clip_id"], item["source_video_id"]),
                                 ("active", CLIP, VIDEO))
                self.assertEqual((item["start_ms"], item["end_ms"]), (8100, 11000))

    def test_unknown_status_and_sparse_title_or_thumbnail_on_watch(self) -> None:
        self.assertEqual(core.watch_playability_availability(None), "")
        data = page({}, {"videoDetails": {
            "videoId": VIDEO, "thumbnail": {"thumbnails": [{"url": "https://example.test/cover.png"}]},
        }})
        watch = core.extract_watch_metadata(data, VIDEO)
        self.assertEqual((watch["title"], watch["availability"], core.storable_watch_playability_value(watch)),
                         ("", "", None))
        self.assertEqual(watch["thumbnail_url"], "https://example.test/cover.png")

    def test_channel_runs_view_counts_and_relative_dates_are_independent(self) -> None:
        for values, count, date_label in (
            ({}, None, ""),
            ({"createdText": "Clipped today"}, None, "Clipped today"),
            ({"createdText": "1,010 views · Last year"}, 1010, "Clipped Last year"),
            ({"createdText": "2 views"}, 2, ""),
            ({"createdText": "Yesterday", "viewCount": "No views"}, 0, "Clipped Yesterday"),
            ({"publishedTimeText": "Yesterday", "createdText": "3 views · Last week"}, 3, "Clipped Yesterday"),
            ({"createdText": "·"}, None, "Clipped ·"),
        ):
            with self.subTest(values=values):
                data = clip_data(author={"runs": [None, {}, {"text": "Owner"}]}, **values)
                data["videoOwnerRenderer"] = {"title": {"runs": [{}]}}
                clip = core.parse_clip_page(data, {"videoDetails": {"videoId": VIDEO}}, CLIP)
                self.assertEqual((clip["owner_title"], clip["source_channel"]), ("Owner", ""))
                self.assertEqual((clip["view_count"], clip["clipped_at_text"]), (count, date_label))

    def test_direct_write_requires_identity_and_discovery_skips_empty_ids(self) -> None:
        with self.db:
            with self.assertRaisesRegex(ValueError, "clip ID"):
                core.save_clip_metadata(self.db, {"source_video_id": VIDEO})
            result = core.save_discovered_clips(self.db, [{}, {"clip_id": CLIP}])
            self.assertEqual(result["new_ids"], [])
        self.assertEqual([row[0] for row in self.db.execute("SELECT clip_id FROM clips")], [CLIP])

    def test_missing_player_evidence_never_changes_known_source_visibility(self) -> None:
        for status in ({}, {"status": "UNKNOWN"}, {"status": "ERROR"},
                       {"status": "UNPLAYABLE", "reason": "   "}, {"status": "LOGIN_REQUIRED"},
                       {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}):
            with self.subTest(status=status):
                player = {"videoDetails": {"videoId": VIDEO, "title": "Useful title"}, "playabilityStatus": status}
                data = clip_data()
                watch = core.extract_watch_metadata(page(data, player), VIDEO)
                clip = core.parse_clip_page(data, player, CLIP)
                self.assertEqual(core.WatchAvailability.from_metadata(watch), core.WatchAvailability("", None))
                self.assertEqual((clip["source_availability"], clip["source_is_playable"]), ("", None))
                with self.db:
                    self.db.execute("UPDATE videos SET availability='unlisted' WHERE video_id=?", (VIDEO,))
                    core.store_video_metadata(self.db, watch, "ok")
                    core.save_clip_metadata(self.db, clip, fetched=True)
                item = self.detail()
                self.assertEqual((item["source_availability"], item["source_is_playable"]), ("unlisted", 1))
                self.assertEqual(item["source_video_title"], "Useful title")
                self.assertEqual(item["availability"], "active")
        for title in ("YouTube", "Some video - YouTube"):
            watch = core.extract_watch_metadata(f"<title>{title}</title>", VIDEO)
            self.assertEqual(core.WatchAvailability.from_metadata(watch), core.WatchAvailability("", None))

    def test_unidentified_clip_source_does_not_carry_a_playability_verdict(self) -> None:
        player = {"playabilityStatus": {"status": "UNPLAYABLE", "reason": "Video was removed"}}
        record = core.parse_clip_page(clip_data(), player, CLIP)
        self.assertEqual(record["availability"], "unknown")
        self.assertFalse(any(key.startswith("source_") for key in record))
        with self.db:
            core.save_clip_metadata(self.db, record, fetched=True)
        item = self.detail()
        self.assertEqual((item["title"], item["start_ms"], item["source_video_id"], item["availability"]),
                         ("Example Clip", 8100, VIDEO, "active"))

    def test_active_member_badge_wins_on_both_paths_and_can_clear(self) -> None:
        player = {"videoDetails": {"videoId": VIDEO}, "playabilityStatus": {"status": "OK"}}
        for badges, expected in (
            ([{"metadataBadgeRenderer": {"style": "BADGE_STYLE_TYPE_MEMBERS_ONLY"}}], "subscriber_only"),
            ([{"badgeViewModel": {"badgeText": "Members only"}}], "subscriber_only"),
            ([], "public"),
        ):
            with self.subTest(badges=badges):
                data = {**clip_data(), "videoPrimaryInfoRenderer": {"badges": badges}}
                watch = core.extract_watch_metadata(page(data, player), VIDEO)
                self.assertEqual(watch["availability"], expected)
                with self.db:
                    core.save_clip_metadata(self.db, core.parse_clip_page(data, player, CLIP), fetched=True)
                item = self.detail()
                self.assertEqual((item["source_availability"], item["source_is_playable"]), (expected, 1))

    def test_partial_or_mismatched_pages_cannot_replace_the_requested_clip_or_source(self) -> None:
        player = {"videoDetails": {"videoId": "example0003"}, "playabilityStatus": {"status": "OK"}}
        other = {"postId": "UgkxWrongClip", "startTimeMs": 12}
        for data, response in (
            ({}, {}), ({}, player),
            (clip_data(), {**player, "clipConfig": other}),
            ({**clip_data(), "clipConfig": other}, player),
            ({}, {"playabilityStatus": {"status": "ERROR", "reason": "Video unavailable"}}),
        ):
            with self.subTest(data=data, player=response):
                record = core.parse_clip_page(data, response, CLIP)
                self.assertEqual((record["availability"], record["fetch_status"]), ("unknown", "error"))
                with self.db:
                    core.save_clip_metadata(self.db, record, fetched=True)
                item = self.detail()
                self.assertEqual((item["title"], item["availability"], item["source_video_id"], item["start_ms"]),
                                 ("Amber excerpt", "active", VIDEO, 5000))
                self.assertEqual(self.db.execute(
                    "SELECT availability FROM videos WHERE video_id='example0003'",
                ).fetchone()[0], "unavailable")

    def test_explicit_clip_loss_and_restoration_leave_source_independent(self) -> None:
        for reason in ("Clip unavailable", "This clip is no longer available."):
            with self.subTest(reason=reason):
                title = self.detail()["title"]
                missing = {"playabilityStatus": {"status": "ERROR", "reason": reason}}
                with self.db:
                    core.save_clip_metadata(self.db, core.parse_clip_page({}, missing, CLIP), fetched=True)
                item = self.detail()
                self.assertEqual((item["availability"], item["fetch_status"], item["source_availability"]),
                                 ("unavailable", "unavailable", "public"))
                self.assertEqual((item["source_video_id"], item["title"]), (VIDEO, title))
                with self.db:
                    player = {"videoDetails": {"videoId": VIDEO}}
                    core.save_clip_metadata(self.db, core.parse_clip_page(clip_data(), player, CLIP), fetched=True)
                self.assertEqual(self.detail()["availability"], "active")

    def test_relative_dates_cover_calendar_and_duration_labels(self) -> None:
        observed = "2024-03-31T01:00:00Z"
        for label, expected in (
            ("Clipped Just now", "2024-03-31"),
            ("Today", "2024-03-31"),
            ("Yesterday", "2024-03-30"),
            ("Clipped about an hour ago", "2024-03-31"),
            ("2 hours ago", "2024-03-30"),
            ("a week ago", "2024-03-24"),
            ("Clipped 1 month ago", "2024-02-29"),
            ("Clipped   one year ago", "2023-03-31"),
            ("Unknown", ""), ("", ""),
        ):
            with self.subTest(label=label):
                self.assertEqual(queries._clip_relative_sort_date(label, observed), expected)
        self.assertEqual(queries._clip_relative_sort_date("Today", "broken"), "")
        self.assertEqual(queries._clip_relative_sort_date("Today", ""), "")

    def sorted_clips(self, sort: str) -> list[str]:
        request = SearchRequest(scope=SearchScope(kinds={"clip"}), sort=sort)
        results = queries.search_omni(self.db, request, SearchEvidence())["results"]
        return [r["item"]["clip_id"] for r in results]

    def test_same_or_missing_age_keeps_first_observation_and_exact_date_wins(self) -> None:
        first, later = "2026-05-10T10:00:00Z", "2026-07-10T10:00:00Z"
        record = {"clip_id": CLIP, "clipped_at_text": "Clipped 1 month ago"}
        with self.db:
            core.save_clip_metadata(self.db, record, observed_at=first)
            core.save_clip_metadata(self.db, {"clip_id": "middle", "clipped_at": first}, observed_at=first)
            core.save_clip_metadata(self.db, record, observed_at=later, fetched=True)
            core.save_clip_metadata(self.db, {"clip_id": CLIP}, observed_at=later, fetched=True)
        item = self.detail()
        self.assertEqual((item["clipped_at_text"], item["clipped_at_observed_at"]), ("Clipped 1 month ago", first))
        self.assertEqual(self.sorted_clips("newest"), ["middle", CLIP])
        with self.db:
            core.save_clip_metadata(self.db, {**record, "clipped_at": later}, observed_at=later)
        self.assertEqual(self.sorted_clips("newest"), [CLIP, "middle"])

    def test_discovery_and_detail_keep_the_age_with_its_own_observation(self) -> None:
        first, later = "2026-05-10T10:00:00Z", "2026-07-10T10:00:00Z"
        player = {"videoDetails": {"videoId": VIDEO}}

        def discover(label: str, at: str) -> None:
            grid = {"videoId": VIDEO, "clipConfig": {"postId": CLIP}, "publishedTimeText": label}
            with patch.object(core, "utc_now", return_value=at):
                core.save_discovered_clips(self.db, [core.parse_clip_grid_renderer(grid)])

        def detail(label: str, at: str) -> None:
            data = core.parse_clip_page(clip_data(createdText=label), player, CLIP)
            core.save_clip_metadata(self.db, data, observed_at=at, fetched=True)

        for one, two in ((discover, detail), (detail, discover)):
            with self.subTest(first=one.__name__):
                with self.db:
                    core.save_clip_metadata(self.db, {"clip_id": "other", "clipped_at": "2026-03-01T00:00:00Z"})
                    one("1 month ago", first)
                    two("3 months ago", later)
                self.assertEqual(self.sorted_clips("newest"), [CLIP, "other"])
                self.assertEqual(self.sorted_clips("oldest"), ["other", CLIP])
                self.assertEqual(self.detail()["clipped_at_observed_at"], later)
                with self.db:
                    one("Clipped 3 months ago", "2026-08-01T00:00:00Z")
                self.assertEqual(self.detail()["clipped_at_observed_at"], later)

    def test_legacy_relative_label_is_displayed_once_and_same_age_does_not_move(self) -> None:
        first = "2026-06-01T00:00:00Z"
        for label in ("Yesterday", "clipped Yesterday", "  Clipped   Yesterday "):
            with self.subTest(label=label), self.db:
                self.db.execute("UPDATE clips SET clipped_at_text=?, clipped_at_observed_at=?", (label, first))
                item = self.detail()
                self.assertEqual(item["clipped_at_text"], "Clipped Yesterday")
                self.assertEqual(self.db.execute("SELECT clipped_at_text FROM clips").fetchone()[0], label)
        with self.db:
            self.db.execute("UPDATE clips SET clipped_at_text='Yesterday', clipped_at_observed_at=?", (first,))
            core.save_clip_metadata(self.db, {"clip_id": CLIP, "clipped_at_text": "Clipped yesterday"},
                                    observed_at="2026-06-04T00:00:00Z")
            self.assertEqual(self.detail()["clipped_at_observed_at"], first)
