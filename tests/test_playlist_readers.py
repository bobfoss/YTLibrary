"""Exercise real playlist readers with isolated webpages and extractor transports."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import PLAYLIST, VIDEO
from tests.support import migrated_connection
from yt_library import core


def page(*items: dict, config: dict | None = None) -> str:
    return f"var ytInitialData = {json.dumps({'contents': items})}; ytcfg.set({json.dumps(config or {})});"


def video(video_id: str, title: str, **fields) -> dict:
    return {"playlistVideoRenderer": {"videoId": video_id, "title": {"simpleText": title}, **fields}}


def alert(text: str) -> dict:
    return {"alertWithButtonRenderer": {"text": {"simpleText": text}}}


def continuation(token: str) -> dict:
    return {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": token}}}}


class WebPlaylistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = object()
        self.text = self.enterContext(patch.object(core, "request_text"))
        self.cookies = self.enterContext(patch.object(core, "load_cookie_jar"))
        self.authenticated = self.enterContext(patch.object(core, "request_youtubei_json"))
        self.public = self.enterContext(patch.object(core, "request_json"))

    def scan(self, initial: str, panel: str | Exception = "", cookie_file: Path | None = None) -> list[dict]:
        self.text.side_effect = [initial, panel]
        return core.scan_playlist_videos(self.opener, PLAYLIST, cookie_file)

    def test_alert_is_not_consumed_by_unknown_playability_or_a_members_only_row(self) -> None:
        db = self.enterContext(closing(migrated_connection(Path(self.enterContext(tempfile.TemporaryDirectory())) / "x.db")))
        rows = self.scan(page(
            video(VIDEO, "Visible"),
            video("example0002", "Extra", isPlayable=False, unplayableText="subscriber_only"),
            alert("1 unavailable video is hidden"),
        ))
        self.assertEqual([core.video_availability_category(row) for row in rows],
                         ["public", "members_only", "unavailable"])
        self.assertEqual([(row["video_id"], row["is_playable"]) for row in rows],
                         [(VIDEO, None), ("example0002", 0), ("", 0)])
        with db:
            self.assertEqual(core.save_playlist_scan(db, PLAYLIST, rows, "ok", ""), (3, 1))
            self.assertEqual(core.save_liked_video_reactions(db, rows), (2, 1))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM videos").fetchone()[0], 2)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM playlist_items WHERE video_id IS NULL").fetchone()[0], 1)

    def test_only_unrepresented_hidden_slots_are_added(self) -> None:
        items = [video("", "Private video"), video("example0002", "Deleted video")]
        for count, expected in ((0, 2), (1, 2), (2, 2), (3, 3)):
            with self.subTest(hidden=count):
                rows = self.scan(page(
                    *items, alert(f"{count} unavailable videos are hidden"), alert("Only you can see this list")
                ), TimeoutError())
                self.assertEqual(len(rows), expected)
                self.assertEqual([r["position"] for r in rows], list(range(1, expected + 1)))
                self.assertEqual([r["video_id"] for r in rows].count("example0002"), 1)
        self.assertEqual(self.scan(page()), [])
        self.assertEqual(len(self.scan(page(alert("2 unavailable videos are hidden")))), 2)

    def test_larger_panel_replaces_visible_list_and_counts_hidden_slots_against_the_selected_rows(self) -> None:
        initial = page(video(VIDEO, "First"), alert("1 unavailable video is hidden"))
        panel = page(
            {"playlistPanelVideoRenderer": {"videoId": VIDEO, "indexText": "2", "title": "Second",
                                            "longBylineText": "Long channel"}},
            {"playlistPanelVideoRenderer": {"videoId": "example0002", "index": "1", "title": "First",
                                            "isPlayable": False, "unplayableText": "subscriber_only"}},
        )
        rows = self.scan(initial, panel)
        self.assertEqual([(r["video_id"], r["channel"]) for r in rows],
                         [("example0002", ""), (VIDEO, "Long channel"), ("", "")])
        shorter = page({"playlistPanelVideoRenderer": {"videoId": VIDEO, "title": "Another"}})
        self.assertEqual(self.scan(initial, shorter)[0]["title"], "First")

    def test_continuations_use_the_selected_session_and_keep_repeat_occurrences(self) -> None:
        config = {"INNERTUBE_API_KEY": "a key", "INNERTUBE_CLIENT_NAME": "WEB",
                  "INNERTUBE_CLIENT_VERSION": "1.2", "VISITOR_DATA": "visitor%2Bdata"}
        initial = page(video(VIDEO, "First", index="1", setVideoId="aa"),
                       continuation("page two"), config=config)
        extra = {"items": [video(VIDEO, "First", index="1", setVideoId="aa"),
                           video(VIDEO, "Repeat", index="2", setVideoId="bb"),
                           video("example0002", "Second", index="2"), continuation("page two")]}
        self.authenticated.return_value = self.public.return_value = extra
        public = self.scan(initial)
        self.cookies.assert_not_called()
        self.authenticated.assert_not_called()
        self.public.assert_called_once()
        opener, endpoint, payload, referer = self.public.call_args.args
        self.assertIs(opener, self.opener)
        self.assertTrue(endpoint.endswith("/browse?key=a%20key"))
        self.assertEqual(payload, {"context": {"client": {"clientName": "WEB", "clientVersion": "1.2",
                                                          "visitorData": "visitor+data"}}, "continuation": "page two"})
        self.assertEqual(referer, f"https://www.youtube.com/playlist?list={PLAYLIST}")
        private = self.scan(initial, cookie_file=Path("unused"))
        self.cookies.assert_called_once_with(Path("unused"))
        self.authenticated.assert_called_once_with(self.opener, self.cookies.return_value, "a key", payload, referer, "1.2")
        self.assertEqual(private, public)
        self.assertEqual([(r["position"], r["video_id"], r["set_video_id"]) for r in private],
                         [(1, VIDEO, "aa"), (2, VIDEO, "bb"), (3, "example0002", "")])

    def test_mixed_lockups_use_their_own_metadata_and_the_same_hidden_count_rule(self) -> None:
        lockup = {
            "contentType": "LOCKUP_CONTENT_TYPE_VIDEO", "contentId": VIDEO,
            "metadata": {"lockupMetadataViewModel": {
                "title": {"content": "Lockup"},
                "metadata": {"contentMetadataViewModel": {
                    "metadataRows": [{"metadataParts": [{"text": {"content": "Lockup channel"}}]}],
                }},
            }},
            "badges": [{"thumbnailBadgeViewModel": {"text": "HD"}}, {"thumbnailBadgeViewModel": {"text": "1:03"}}],
            "watchEndpoint": {"index": 2},
        }
        short = {"onTap": {"innertubeCommand": {"reelWatchEndpoint": {"videoId": "example0002"}}},
                 "accessibilityText": "Short, 123 views"}
        rows = self.scan(page({"lockupViewModel": lockup}, {"lockupViewModel": {"contentType": "playlist"}},
                              {"shortsLockupViewModel": short}, alert("1 unavailable video is hidden")))
        self.assertEqual([(r["position"], r["title"], r["duration_text"]) for r in rows], [
            (2, "Short", "Short"), (3, "Lockup", "1:03"), (4, "Unavailable video hidden by YouTube", ""),
        ])
        self.assertEqual(rows[1]["channel"], "Lockup channel")
        self.assertEqual(rows[0]["url"], "https://www.youtube.com/shorts/example0002")
        self.assertEqual(core.parse_video_lockup(PLAYLIST, {}, 1)["url"], "")
        self.assertEqual(core.parse_shorts_lockup(PLAYLIST, {}, 1)["title"], "")
