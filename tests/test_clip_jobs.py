"""Clip discovery and scan boundaries, including secondary source work."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import CLIP, VIDEO, create_library
from yt_library import core, workers
from yt_library.network import ProxyUnavailableError
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config

NEW_CLIP = "UgkxOtherExample"


class ClipJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = load_config(create_library(self.root / "library"))
        self.paths = LibraryPaths.from_config(self.config)
        self.db = self.enterContext(closing(core.connect(self.paths.database)))
        self.worker = workers.ClipWorker()
        self.opener = self.enterContext(patch.object(workers.clips, "load_cookie_opener"))
        self.session = self.enterContext(patch.object(workers.clips, "youtube_session_status", return_value=core.SessionCheck("valid")))
        self.feed = self.enterContext(patch.object(workers.clips, "fetch_current_youtube_clips"))
        self.fetch = self.enterContext(patch.object(workers.clips, "fetch_clip_metadata"))
        self.images = self.enterContext(patch.object(core, "request_bytes", return_value=(b"fixture", "image/png")))
        self.manager = Mock()

    def enqueue(self, clip: str = CLIP, mode: str = "new") -> dict:
        with self.db:
            core.enqueue_clip_item(self.db, clip_id=clip, task_type="scan" if clip else "discover", mode=mode, manual=True)
        return dict(core.worker_queue_rows(self.db)[0])

    def run_job(self, row: dict) -> None:
        self.worker._run("test", self.paths.database, self.paths.youtube_cookies, row, "", self.manager)

    def test_new_then_full_discovery_queue_different_sets(self) -> None:
        self.feed.return_value = (object(), [
            {"clip_id": NEW_CLIP, "title": "New"}, {"clip_id": CLIP, "title": "Existing"},
        ])
        for mode, expected in (("new", [NEW_CLIP]), ("all", [NEW_CLIP, CLIP]), ("new", [])):
            with self.subTest(mode=mode):
                self.run_job(self.enqueue("", mode))
                jobs = core.worker_queue_rows(self.db)
                self.assertEqual([row["clip_id"] for row in jobs], expected)
                self.assertTrue(all(not row["manual"] for row in jobs))
                with self.db:
                    for row in jobs:
                        core.remove_worker_queue_entry(self.db, row["queue_id"])
                self.assertEqual([tuple(row) for row in self.db.execute(
                    "SELECT clip_id, youtube_feed_ordinal FROM clips ORDER BY youtube_feed_ordinal",
                )], [(NEW_CLIP, 1), (CLIP, 2)])
        self.fetch.assert_not_called()
        self.manager.enqueue_hook.assert_not_called()

    def test_clip_scan_caches_all_artwork_and_does_not_requeue_fetched_source(self) -> None:
        self.paths.youtube_cookies.touch()
        with self.db:
            self.db.execute("UPDATE videos SET fetch_status='ok' WHERE video_id=?", (VIDEO,))
        self.fetch.return_value = {
            "clip_id": CLIP, "owner_channel_id": "UCowner", "owner_title": "Creator",
            "source_video_id": VIDEO, "source_channel_id": "UCsource", "source_channel": "Uploader",
            "source_thumbnail_url": "https://example.test/video",
            "owner_thumbnail_url": "https://example.test/owner",
            "source_channel_thumbnail_url": "https://example.test/source",
        }
        self.run_job(self.enqueue())
        self.assertEqual(core.worker_queue_count(self.db), 0)
        self.assertEqual({p.name for p in self.paths.video_thumbnail_dir.iterdir()}, {
            VIDEO + ".png", "UCowner_channel.png", "UCsource_channel.png",
        })
        self.assertEqual(self.images.call_count, 3)
        self.assertEqual(self.db.execute("SELECT owner_thumbnail_path FROM clips WHERE clip_id=?", (CLIP,)).fetchone()[0],
                         "video_thumbs/UCowner_channel.png")
        self.manager.enqueue_hook.assert_called_once()
        self.assertTrue(self.manager.enqueue_hook.call_args.kwargs["manual"])
        self.assertEqual(core.cookie_auth_statuses(self.db)["youtube"]["status"], "valid")

    def test_source_omission_reuses_prior_link_but_does_not_invent_one(self) -> None:
        for clip, linked in ((CLIP, VIDEO), (NEW_CLIP, "")):
            with self.subTest(clip=clip):
                self.manager.reset_mock()
                self.fetch.return_value = {"clip_id": clip, "title": "Refetched"}
                self.run_job(self.enqueue(clip))
                self.assertEqual(self.db.execute(
                    "SELECT COALESCE(source_video_id,'') FROM clips WHERE clip_id=?", (clip,),
                ).fetchone()[0], linked)
                self.assertEqual(self.manager.enqueue_hook.called, bool(linked))
        self.assertEqual([r["video_id"] for r in core.metadata_queue_rows(self.db)], [VIDEO])
        self.images.assert_not_called()

    def test_fetch_failure_keeps_subject_and_source_but_consumes_the_attempt(self) -> None:
        self.feed.side_effect = TimeoutError("offline")
        self.run_job(self.enqueue(""))
        self.assertEqual(core.worker_queue_count(self.db), 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM clips").fetchone()[0], 1)
        self.fetch.side_effect = TimeoutError("offline")
        for clip_id, source in ((CLIP, VIDEO), (NEW_CLIP, "")):
            with self.subTest(clip_id=clip_id):
                self.run_job(self.enqueue(clip_id))
                self.assertEqual(tuple(self.db.execute(
                    "SELECT COALESCE(source_video_id,''), fetch_status, fetch_error FROM clips WHERE clip_id=?",
                    (clip_id,),
                ).fetchone()), (source, "error", "offline"))
                self.assertEqual(core.worker_queue_count(self.db), 0)
        self.manager.enqueue_hook.assert_not_called()

    def test_local_authentication_failure_does_not_start_request_or_consume_job(self) -> None:
        self.paths.youtube_cookies.touch()
        self.session.return_value = core.SessionCheck("expired", "Session expired")
        self.run_job(self.enqueue())
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertIn("expired", self.worker.blocked_reason())
        self.fetch.assert_not_called()
        self.opener.assert_not_called()

    def test_authentication_and_proxy_failures_retain_retryable_work(self) -> None:
        row = self.enqueue()
        for exc, service in ((core.YouTubeAuthenticationError("session rejected"), "youtube"),
                             (ProxyUnavailableError("proxy offline"), "proxy")):
            with self.subTest(service=service):
                self.fetch.side_effect = exc
                self.run_job(row)
                self.assertTrue(core.external_service_block(self.db, service)["blocked"])
                self.assertEqual(core.worker_queue_rows(self.db)[0]["queue_id"], row["queue_id"])
                self.assertEqual(self.db.execute("SELECT title FROM clips").fetchone()[0], "Amber excerpt")
                self.manager.enqueue_hook.assert_not_called()

    def test_dispatch_uses_bound_video_folder_for_clip_and_both_avatars(self) -> None:
        directory = self.root / "custom artwork"
        self.config.update(video_thumbnail_dir=str(directory), dispatch_mode="throttle")
        paths = LibraryPaths.from_config(self.config)
        row = self.enqueue()
        self.fetch.return_value = {
            "clip_id": CLIP, "owner_channel_id": "UCowner", "owner_title": "Creator",
            "source_video_id": VIDEO, "source_channel_id": "UCsource", "source_channel": "Uploader",
            "source_thumbnail_url": "https://example.test/video", "owner_thumbnail_url": "https://example.test/owner",
            "source_channel_thumbnail_url": "https://example.test/channel",
        }
        dispatcher = workers.WorkerQueueDispatcher()
        self.addCleanup(dispatcher.shutdown)
        self.assertTrue(dispatcher.start(*paths.worker_args(self.config), queue_ids=[row["queue_id"]])["started"])
        dispatcher.join(timeout=5)
        self.assertFalse(dispatcher.is_alive())
        self.assertEqual(list(self.paths.video_thumbnail_dir.glob("*")), [])
        self.assertEqual({p.name for p in directory.iterdir()}, {
            VIDEO + ".png", "UCowner_channel.png", "UCsource_channel.png",
        })
        self.assertEqual([r["video_id"] for r in core.metadata_queue_rows(self.db)], [VIDEO])
