"""Offline account snapshots: only a complete subscription response may remove subscriptions."""

from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import CHANNEL, create_library
from tests.test_youtube_data_api import FIRST_CHANNEL, SECOND_CHANNEL, FakeService
from yt_library import cli, core, youtube_data_api as api
from yt_library.database import connect


class SubscriptionSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database = create_library(root / "library").with_name("yt_library.sqlite3")
        self.args = SimpleNamespace(db=database, token=root / "token", client_secrets=root / "client")
        self.service = FakeService()
        self.pages = self.service.subscription_resource.responses
        self.service.playlist_resource.responses[("", "")] = {"items": []}
        self.enterContext(patch.object(cli, "build_youtube_data_service", return_value=self.service))
        self.pace = self.enterContext(patch.object(cli, "pace_outbound_request"))
        self.enterContext(redirect_stdout(StringIO()))
        with closing(connect(database)) as conn, conn:
            conn.execute("UPDATE channels SET notification_level='all' WHERE channel_id=?", (CHANNEL,))

    def state(self) -> list[tuple]:
        with closing(connect(self.args.db)) as conn:
            return [tuple(r) for r in conn.execute(
                "SELECT channel_id, subscribed, notification_level, subscription_checked_at FROM channels ORDER BY channel_id"
            )]

    def rejected(self, fragment: str = "subscription") -> None:
        before = self.state()
        with self.assertRaisesRegex(SystemExit, fragment):
            cli.collect_youtube_data_api(self.args)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.service.playlist_resource.calls, [])

    def test_missing_or_unidentifiable_rows_do_not_revoke_any_subscription(self) -> None:
        for payload in (
            {}, {"error": {"message": "failed"}}, {"items": None}, {"items": {}}, {"items": [None]},
            {"items": [{}]}, {"items": [{"snippet": {"resourceId": None}}]},
            {"items": [{"snippet": {"resourceId": {"channelId": "  "}}}]},
            {"items": [{"snippet": {"resourceId": {"channelId": "UCtruncated"}}}]},
            {"items": [{"snippet": {"resourceId": {"channelId": 42}}}]},
            {"items": [], "pageInfo": {"totalResults": 1}},
            {"items": [], "nextPageToken": "next"}, {"items": [], "nextPageToken": 9},
            {"items": [], "pageInfo": []}, {"items": [], "pageInfo": {"totalResults": -1}}, {"items": [], "pageInfo": {"totalResults": False}},
        ):
            with self.subTest(response=payload):
                self.pages[("", "")] = payload
                self.rejected()

    def test_no_earlier_page_is_applied_on_late_failure_or_duplicate_identity(self) -> None:
        first = self.pages[("", "")]
        first["pageInfo"] = {"totalResults": 2}
        last = self.pages[("", "second")]
        for page, fragment in (
            ({"items": [None]}, "subscription"), ({"items": []}, "subscription"),
            ({"items": first["items"]}, "subscription"),
            ({**last, "pageInfo": {"totalResults": 3}}, "subscription"),
            ({**last, "nextPageToken": "second"}, "repeated page token"),
            ([], "unexpected response"),
        ):
            with self.subTest(page=page):
                self.pages[("", "second")] = page
                self.rejected(fragment)
        self.pages[("", "second")] = last
        self.pace.reset_mock()
        result = cli.collect_youtube_data_api(self.args)
        self.assertEqual(self.pace.call_count, 3)
        self.assertEqual(result["subscriptions"], 2)
        state = {row[0]: row[1:] for row in self.state()}
        self.assertEqual(state[CHANNEL][:2], (0, ""))
        self.assertEqual((state[FIRST_CHANNEL][0], state[SECOND_CHANNEL][0]), (1, 1))

    def test_zero_rows_after_a_previous_page_are_not_a_complete_snapshot(self) -> None:
        self.pages[("", "second")] = {"items": []}
        self.rejected()

    def test_explicit_empty_list_is_authoritative(self) -> None:
        self.pages[("", "")] = {"items": [], "pageInfo": {"totalResults": 0}}
        self.assertEqual(cli.collect_youtube_data_api(self.args)["subscriptions"], 0)
        row, = self.state()
        self.assertEqual(row[:3], (CHANNEL, 0, ""))
        self.assertTrue(row[3])

    def test_direct_storage_rejects_an_invalid_set_before_any_write(self) -> None:
        valid = api.YouTubeSubscription(FIRST_CHANNEL, "Title", "")
        before = self.state()
        for invalid in ("", FIRST_CHANNEL, "bad-id"):
            with self.subTest(invalid=invalid), closing(connect(self.args.db)) as conn:
                rows = valid, api.YouTubeSubscription(invalid, "Other", "")
                with self.assertRaisesRegex(api.YouTubeDataApiError, "subscription"):
                    core.save_youtube_data_api_snapshot(conn, api.YouTubeAccountSnapshot(rows, ()))
                self.assertEqual(conn.total_changes, 0)
                self.assertFalse(conn.in_transaction)
        self.assertEqual(self.state(), before)

    def test_failed_request_does_not_include_a_raw_provider_error(self) -> None:
        factory = Mock()
        factory.return_value.execute.side_effect = OSError("sensitive diagnostic")
        with self.assertRaisesRegex(api.YouTubeDataApiError, "request failed") as raised:
            list(api._response_pages(factory))
        self.assertNotIn("sensitive diagnostic", str(raised.exception))

    def test_missing_playlist_or_video_ids_do_not_create_synthetic_entries(self) -> None:
        service = FakeService()
        service.playlist_resource.responses[("", "")]["items"].append({"id": ""})
        service.playlist_item_resource.responses[("PLone", "")]["items"].append({"snippet": {}})
        snapshot = api.fetch_youtube_account_snapshot(service)
        playlist, = snapshot.playlists
        self.assertEqual(playlist.playlist_id, "PLone")
        self.assertEqual([row.video_id for row in playlist.items], ["video-one"])
        self.assertEqual([call["playlistId"] for call in service.playlist_item_resource.calls], ["PLone"])
