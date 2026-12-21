"""Offline playlist-date acquisition through the normal YouTube and Music paths."""

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from yt_library import core
from yt_library.playlist_dates import DateCollectionStopped, web_playlist_dates


def page(**session) -> str:
    config = {
        "LOGGED_IN": True,
        "INNERTUBE_CONTEXT": {"client": {"clientVersion": "1"}},
        "INNERTUBE_CONTEXT_CLIENT_NAME": 1,
        **session,
    }
    return f"ytcfg.set({json.dumps(config)});"


def response(data: dict) -> io.BytesIO:
    return io.BytesIO(json.dumps(data).encode())


def continuation(token: str) -> dict:
    endpoint = {"continuationCommand": {"token": token}}
    return {"playlistVideoListRenderer": {
        "playlistId": "PLtest", "continuationItemRenderer": {"continuationEndpoint": endpoint},
    }}


class PlaylistDateWebTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cookies = root / "cookies.txt"
        self.config = {"youtube_cookies": str(self.cookies)}
        self.enterContext(patch.object(core, "load_cookie_opener"))
        self.enterContext(patch.object(core, "load_cookie_jar"))
        self.enterContext(patch.object(core, "sapisid_auth_header", return_value="synthetic"))
        self.html = self.enterContext(patch.object(core, "request_text", return_value=page()))
        self.browse = self.enterContext(patch.object(core, "open_with_request_pacing"))

    def test_join_uses_original_occurrence_across_pages_and_music_substitutions(self):
        self.html.side_effect = ["ytcfg.set({bad});" + page(SESSION_INDEX=0, DELEGATED_SESSION_ID="owner"), page()]
        original = {"playlistVideoRenderer": {"setVideoId": "a", "videoId": "original"}}
        music = {"musicResponsiveListItemRenderer": {"playlistItemData": {
            "playlistSetVideoId": "a", "videoId": "substitute", "voteSortValue": 1735689600,
        }}}
        self.browse.side_effect = [
            response(continuation("next")),
            response({"onResponseReceivedActions": [{"appendContinuationItemsAction": {
                "targetId": "PLtest", "continuationItems": [original],
            }}]}),
            response({"musicPlaylistShelfRenderer": {"contents": [music]}}),
        ]
        self.assertEqual(web_playlist_dates(self.config, "PLtest"), [{
            "video_id": "original", "set_video_id": "a",
            "added_at": "2025-01-01T00:00:00Z", "added_at_source": "music_web",
        }])
        first, second, last = [call.args[1] for call in self.browse.call_args_list]
        self.assertEqual(first.host, "www.youtube.com")
        self.assertEqual(first.get_header("X-goog-pageid"), "owner")
        self.assertEqual(first.get_header("X-goog-authuser"), "0")
        self.assertEqual(json.loads(second.data)["continuation"], "next")
        self.assertEqual(last.host, "music.youtube.com")
        self.assertNotIn("params", json.loads(last.data))

    def test_distinguishes_missing_session_from_explicit_cookie_rejection(self):
        self.html.return_value = page(LOGGED_IN=False)
        with self.assertRaisesRegex(ValueError, "not authenticated"):
            web_playlist_dates(self.config, "PLtest")
        self.cookies.touch()
        with self.assertRaises(core.YouTubeAuthenticationError):
            web_playlist_dates(self.config, "PLtest")
        self.browse.assert_not_called()
        self.html.return_value = page()
        self.browse.side_effect = [response({"loggedOut": True}), response({"error": "failed"})]
        with self.assertRaises(core.YouTubeAuthenticationError):
            web_playlist_dates(self.config, "PLtest")
        with self.assertRaisesRegex(ValueError, "request failed"):
            web_playlist_dates(self.config, "PLtest")

    def test_voting_playlist_does_not_supply_music_dates(self):
        self.browse.side_effect = [response({}), response({"isVotingEnabled": True})]
        with self.assertRaisesRegex(ValueError, "Voting"):
            web_playlist_dates(self.config, "PLtest")

    def test_cancellation_and_bad_continuations_abort_before_music(self):
        self.browse.side_effect = [response(continuation("next"))]
        with self.assertRaises(DateCollectionStopped):
            web_playlist_dates(self.config, "PLtest", should_stop=Mock(side_effect=[False, False, True]))
        self.browse.assert_called_once()
        self.browse.side_effect = [response(continuation("loop")) for _ in range(2)]
        with self.assertRaisesRegex(ValueError, "Repeated"):
            web_playlist_dates(self.config, "PLtest")
        self.browse.side_effect = (response(continuation(str(i))) for i in range(200))
        with self.assertRaisesRegex(ValueError, "page limit"):
            web_playlist_dates(self.config, "PLtest")
        self.assertEqual(self.html.call_count, 3)
