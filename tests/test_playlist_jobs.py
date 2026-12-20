"""Exercise playlist selection, scan and persistence using real queue rows."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import CHANNEL, PLAYLIST, VIDEO, create_library
from yt_library import core, workers
from yt_library.network import ProxyUnavailableError
from yt_library.request_pacing import QueueRateLimitStop
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config


def videos(*ids: str) -> list[dict]:
    return [{"playlist_id": PLAYLIST, "position": i, "video_id": video_id, "title": "Song",
             "availability": "public", "is_playable": 1, "url": "https://example.test/" + video_id}
            for i, video_id in enumerate(ids, 1)]


class PlaylistJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = load_config(create_library(self.root / "library"))
        self.paths = LibraryPaths.from_config(self.config)
        self.db = self.enterContext(closing(core.connect(self.paths.database)))
        self.worker = workers.PlaylistScanWorker()
        self.enterContext(patch.object(workers.playlists, "load_cookie_opener"))
        self.page = self.enterContext(patch.object(workers.playlists, "request_text", return_value='{"LOGGED_IN":true}'))
        self.header = self.enterContext(patch.object(workers.playlists, "extract_playlist_metadata", return_value={
            "video_count": 2, "has_video_count": True, "visibility": "private", "title": "Verified playlist",
        }))
        self.collaboration = self.enterContext(patch.object(workers.playlists, "fetch_playlist_collaboration_metadata",
                                                            return_value={}))
        self.extract = self.enterContext(patch.object(workers.playlists, "scan_playlist_ytdlp", return_value=(videos(VIDEO), {})))
        self.web = self.enterContext(patch.object(workers.playlists, "scan_playlist_videos", return_value=[]))
        self.session = self.enterContext(patch.object(workers.playlists, "youtube_session_status", return_value=(True, "")))
        self.dates = self.enterContext(patch.object(workers.playlists, "collect_playlist_dates"))
        self.cover = self.enterContext(patch.object(workers.playlists, "cache_thumbnail", return_value="thumbs/playlist.png"))
        self.avatar = self.enterContext(patch.object(workers.playlists, "cache_channel_thumbnail", return_value="video_thumbs/channel.png"))

    def enqueue(self, playlist: str = PLAYLIST, *, metadata: bool = False, manual: bool = False, priority: int = 100) -> None:
        with self.db:
            core.enqueue_playlist_scan_item(self.db, playlist, payload={"metadata_only": metadata}, manual=manual,
                                            priority=priority)

    def run_job(self, run_id: str = "scan", *, delay: float = 0) -> tuple:
        self.worker._run(run_id, self.paths.database, self.paths.youtube_cookies, delay, 1, False,
                         record_summary=True, date_config=self.config)
        return tuple(self.db.execute(
            "SELECT status, processed, found, failed FROM playlist_scan_worker_runs WHERE run_id=?", (run_id,),
        ).fetchone())

    def messages(self, run_id: str = "scan") -> str:
        return "\n".join(r[0] for r in self.db.execute(
            "SELECT message FROM playlist_scan_worker_log WHERE run_id=? ORDER BY id", (run_id,),
        ))

    def members(self) -> list:
        return list(self.db.execute("SELECT rowid,* FROM playlist_items ORDER BY playlist_id,position"))

    def test_metadata_failures_consume_attempt_and_leave_members_and_header_alone(self) -> None:
        before = self.members()
        self.header.return_value = {}
        for name, page, expected in (("failed", TimeoutError("offline"), "failed: offline"),
                                     ("blank", "", "request failed"), ("shell", "shell", "unavailable")):
            with self.subTest(name=name):
                self.enqueue(metadata=True)
                self.page.side_effect = [page]
                self.assertEqual(self.run_job(name), ("complete", 1, 0, 1))
                self.assertIn(expected, self.messages(name))
                self.assertEqual(core.worker_queue_count(self.db), 0)
                self.assertEqual(self.members(), before)
                self.assertEqual(self.db.execute("SELECT title FROM playlists").fetchone()[0], "Amber collection")
        self.assertIn("YouTube diagnostics", self.messages("failed"))
        self.extract.assert_not_called()
        self.dates.assert_not_called()

    def test_collaborator_diagnostics_do_not_block_metadata_or_members(self) -> None:
        self.collaboration.side_effect = TimeoutError("offline")
        self.extract.return_value = (videos(VIDEO, "example0002"), {})
        self.enqueue(metadata=True)
        self.enqueue("PLother", metadata=True, priority=200)
        next_row = core.playlist_scan_queue_rows(self.db, limit=1, offset=1)[0]
        self.assertEqual(next_row["playlist_id"], "PLother")
        self.assertEqual(self.run_job("metadata", delay=0.001), ("complete", 1, 1, 0))
        self.assertIn("collaborator diagnostics", self.messages("metadata"))
        self.extract.assert_not_called()
        self.assertEqual(self.run_job("other"), ("complete", 1, 1, 0))
        self.enqueue("PLother")
        self.enqueue("PLnext", priority=200)
        self.assertEqual(self.run_job(delay=0.001), ("complete", 1, 1, 0))
        self.assertIn("collaborator diagnostics", self.messages())
        self.assertIn("Playlist scan complete", self.messages())
        self.dates.assert_called_once()

    def test_incomplete_exact_membership_rejects_each_source_failure(self) -> None:
        before = self.members()
        for label, extracted, fallback, error in (
            ("extract-short", (videos(VIDEO), {}), videos(VIDEO), "web fallback parsed 1"),
            ("web-timeout", (videos(VIDEO), {}), TimeoutError("offline"), "web fallback failed: offline"),
            ("both-failed", RuntimeError("extract"), TimeoutError("offline"), "yt-dlp failed: extract; web fallback failed"),
            ("extract-failed", RuntimeError("extract"), videos(VIDEO), "web fallback parsed 1"),
            ("empty", ([], {}), [], "Parsed 0 visible"),
            ("web-empty", RuntimeError("extract"), [], "preserving the previous scan"),
        ):
            with self.subTest(label=label):
                with self.db:
                    self.db.execute("UPDATE playlist_scans SET video_count=5 WHERE playlist_id=?", (PLAYLIST,))
                self.enqueue()
                self.extract.side_effect = [extracted]
                self.web.side_effect = [fallback]
                self.assertEqual(self.run_job(label), ("complete", 1, 0, 1))
                self.assertIn(error, self.messages(label))
                self.assertEqual(self.members(), before)
                self.assertEqual(core.worker_queue_count(self.db), 0)
        self.dates.assert_not_called()

    def test_missing_count_preserves_existing_membership_including_liked_failure(self) -> None:
        before = self.members()
        self.page.side_effect = TimeoutError("offline")
        for item, result, expected in ((PLAYLIST, (videos(VIDEO), {}), "without a reported playlist count"),
                                       ("LL", RuntimeError("not available"), "yt-dlp failed: not available")):
            with self.subTest(item=item):
                self.enqueue(item)
                self.extract.side_effect = [result]
                self.assertEqual(self.run_job(item), ("complete", 1, 0, 1))
                self.assertIn(expected, self.messages(item))
                self.assertIn("YouTube diagnostics", self.messages(item))
                self.assertEqual(self.members(), before)
                self.assertEqual(self.db.execute("SELECT reaction FROM videos WHERE video_id=?", (VIDEO,)).fetchone()[0],
                                 "LIKE")
        self.dates.assert_not_called()
        self.web.assert_not_called()

    def test_access_rejection_keeps_current_job_while_local_missing_cookie_is_an_attempt(self) -> None:
        self.enqueue()
        before = self.members()
        self.session.return_value = (False, "Session expired")
        self.assertEqual(self.run_job("rejected")[0], "blocked")
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertEqual(self.members(), before)
        self.session.return_value = (False, "missing cookie file")
        self.assertEqual(self.run_job("missing"), ("complete", 1, 0, 1))
        self.assertIn("missing cookie file", self.messages("missing"))
        self.assertEqual(self.members(), before)
        self.assertEqual(core.worker_queue_count(self.db), 0)
        self.web.assert_not_called()

    def test_required_access_failures_are_not_optional_collaboration_or_extractor_errors(self) -> None:
        self.enqueue()
        before = self.members()
        for label, target, error, status in (
            ("collaboration", self.collaboration, ProxyUnavailableError("offline"), "blocked"),
            ("extract", self.extract, core.YouTubeAuthenticationError("expired"), "blocked"),
            ("rate-limit", self.extract, QueueRateLimitStop("429"), "stopped"),
        ):
            with self.subTest(label=label):
                target.side_effect = error
                self.assertEqual(self.run_job(label)[0], status)
                target.side_effect = None
                self.assertEqual(self.members(), before)
                self.assertEqual(core.worker_queue_count(self.db), 1)
        self.web.assert_not_called()

    def test_foreign_missing_playlist_is_marked_unavailable_not_tombstoned(self) -> None:
        before = self.members()
        with self.db:
            self.db.execute("UPDATE playlists SET ownership='others'")
        self.header.return_value = {}
        self.extract.side_effect = RuntimeError("HTTP Error 404: Requested entity was not found")
        self.enqueue()
        self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertEqual(self.members(), before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM playlist_tombstones").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT fetch_status FROM playlists").fetchone()[0], "unavailable")
        self.assertIn("marked unavailable", self.messages())
        self.dates.assert_not_called()

    def test_playlist_artwork_and_duplicate_diagnostics(self) -> None:
        self.header.return_value.update(owner_channel_id=CHANNEL, owner_thumbnail_url="owner", thumbnail_url="cover")
        self.collaboration.return_value = {"collaborators": [
            {"channel_id": "UCguest", "title": "Guest", "thumbnail_url": "avatar"},
            {"channel_id": "UCother", "title": "Second"},
        ], "collaborators_authoritative": True}
        self.extract.return_value = (videos(VIDEO, VIDEO), {})
        self.enqueue()
        before = self.members()
        self.assertEqual(self.run_job("ambiguous"), ("complete", 1, 0, 1))
        self.assertIn("prior membership preserved", self.messages("ambiguous"))
        self.assertEqual(self.members(), before)
        self.dates.assert_not_called()
        self.avatar.reset_mock()
        self.cover.reset_mock()
        self.enqueue("PLnew")
        self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertEqual([call.args[1] for call in self.avatar.call_args_list], [CHANNEL, "UCguest"])
        self.cover.assert_called_once()
        self.assertIn("1 duplicate occurrence", self.messages())
        self.assertEqual(self.db.execute("SELECT thumbnail_path FROM playlists WHERE playlist_id='PLnew'").fetchone()[0],
                         "thumbs/playlist.png")

    def test_discovery_normalizes_legacy_mode_and_leaves_work_for_next_dispatch(self) -> None:
        with self.db:
            core.enqueue_playlist_discovery_item(self.db)
            self.db.execute("UPDATE worker_queue SET source_key='legacy'")
        with patch.object(workers.playlists, "fetch_current_youtube_playlists", return_value=(object(), [
            {"playlist_id": PLAYLIST, "title": "Present", "video_count": 5},
        ])):
            self.assertEqual(self.run_job(delay=0.001)[0], "complete")
        self.assertEqual([row["playlist_id"] for row in core.playlist_scan_queue_rows(self.db)], [PLAYLIST])
        self.extract.assert_not_called()

    def test_header_without_ownership_does_not_relax_the_count_guard(self) -> None:
        self.header.return_value = {"video_count": 2, "has_video_count": True}
        self.enqueue()
        before = self.members()
        self.assertEqual(self.run_job(), ("complete", 1, 0, 1))
        self.assertIn("playlist header says 2", self.messages())
        self.assertEqual(self.members(), before)

    def test_collaborator_noise_cannot_block_playlist_or_create_channels(self) -> None:
        self.collaboration.return_value = {"collaborators": [None, "unknown", {}]}
        self.extract.return_value = (videos(VIDEO, "example0002"), {})
        self.enqueue("PLnew")
        self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 1)
        self.avatar.assert_not_called()

    def test_complete_liked_scan_can_clear_prior_likes(self) -> None:
        self.extract.return_value = (videos("example0002", "example0003"), {})
        self.enqueue("LL")
        self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertEqual([r[0] for r in self.db.execute(
            "SELECT video_id FROM videos WHERE reaction='LIKE' ORDER BY video_id",
        )], ["example0002", "example0003"])
        self.assertNotIn("partial result", self.messages())

    def test_dispatch_uses_bound_cover_and_avatar_folders(self) -> None:
        self.config.update(thumbnail_dir="covers", video_thumbnail_dir="art", dispatch_mode="throttle")
        paths = LibraryPaths.from_config(self.config)
        self.header.return_value.update(owner_channel_id=CHANNEL, owner_thumbnail_url="owner", thumbnail_url="cover")
        self.collaboration.return_value = {"collaborators": [
            {"channel_id": "UCguest", "title": "Guest", "thumbnail_url": "guest"},
        ], "collaborators_authoritative": True}
        self.extract.return_value = (videos(VIDEO, "example0002"), {})
        self.enqueue("PLnew")
        queue_id = core.playlist_scan_queue_rows(self.db)[0]["queue_id"]
        dispatcher = workers.WorkerQueueDispatcher()
        self.addCleanup(dispatcher.shutdown)
        self.assertTrue(dispatcher.start(*paths.worker_args(self.config), queue_ids=[queue_id])["started"])
        dispatcher.join(timeout=5)
        self.assertFalse(dispatcher.is_alive())
        self.assertEqual(self.cover.call_args.args[3], paths.thumbnail_dir)
        self.assertEqual([c.args[3] for c in self.avatar.call_args_list], [paths.video_thumbnail_dir] * 2)
        self.dates.assert_called_once()
