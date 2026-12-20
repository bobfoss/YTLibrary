"""Exercise playlist selection, scan and persistence using real queue rows."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import CHANNEL, PLAYLIST, VIDEO, create_library
from tests.session_fixture import netscape_cookie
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
        self.session = self.enterContext(patch.object(workers.playlists, "youtube_session_status", return_value=core.SessionCheck("valid")))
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

    def test_history_rejection_holds_same_playlist_until_authenticated_retry(self) -> None:
        self.enqueue()
        before = self.members()
        original = tuple(self.db.execute("SELECT * FROM worker_queue").fetchone())
        self.paths.youtube_cookies.write_bytes(netscape_cookie("youtube.com"))
        self.session.side_effect = core.youtube_session_status
        self.header.return_value["video_count"] = 4
        current = [VIDEO, "example0002", "example0003", VIDEO]
        self.web.return_value = videos(*current)
        with patch.object(core, "request_text") as check:
            for index, page in enumerate((
                '{"LOGGED_IN":false}', "Keep track of what you watch",
                "Watch history isn't viewable when signed out",
            )):
                with self.subTest(page=page):
                    check.return_value = page
                    self.assertEqual(self.run_job(f"blocked-{index}")[0], "blocked")
                    self.assertEqual(core.cookie_auth_statuses(self.db)["youtube"]["status"], "rejected")
                    self.assertEqual(core.external_service_block(self.db, "youtube")["reason_code"], "cookies_rejected")
                    self.assertEqual(tuple(self.db.execute("SELECT * FROM worker_queue").fetchone()), original)
                    self.assertEqual(self.members(), before)
                    self.web.assert_not_called()
                    with self.db:
                        core.clear_external_service_block(self.db, "youtube")
            check.return_value = '{"LOGGED_IN":true} ServiceLogin'
            self.assertEqual(self.run_job("retry"), ("complete", 1, 1, 0))
        self.web.assert_called_once()
        self.assertEqual(core.cookie_auth_statuses(self.db)["youtube"]["status"], "valid")
        self.assertEqual(core.worker_queue_type_count(self.db, "playlist"), 0)
        self.assertFalse(core.external_service_block(self.db, "youtube")["blocked"])
        self.assertEqual([row["video_id"] for row in self.members()], current)

    def test_inconclusive_session_is_neither_accepted_nor_rejected(self) -> None:
        before = self.members()
        self.paths.youtube_cookies.write_bytes(netscape_cookie("youtube.com"))
        self.session.side_effect = core.youtube_session_status
        for index, reply in enumerate(("ServiceLogin", TimeoutError("missing response; expired request"))):
            with self.subTest(reply=reply), patch.object(core, "request_text", side_effect=[reply]):
                self.enqueue()
                self.assertEqual(self.run_job(f"inconclusive-{index}"), ("complete", 1, 0, 1))
                self.assertEqual(core.cookie_auth_statuses(self.db)["youtube"]["status"], "error")
                self.assertFalse(core.external_service_block(self.db, "youtube")["blocked"])
                self.assertEqual(core.worker_queue_count(self.db), 0)
                self.assertEqual(self.members(), before)
                self.web.assert_not_called()

    def test_access_rejection_keeps_current_job_while_local_missing_cookie_is_an_attempt(self) -> None:
        self.enqueue()
        before = self.members()
        self.session.return_value = core.SessionCheck("expired", "Session expired")
        self.assertEqual(self.run_job("rejected")[0], "blocked")
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertEqual(self.members(), before)
        self.session.return_value = core.SessionCheck("missing", "missing cookie file")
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
            ("extract", self.extract, core.YouTubeAuthenticationError("expired", status="expired"), "blocked"),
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

    def test_tombstone_resists_late_failures_and_can_be_restored_only_by_a_scan(self) -> None:
        self.assertEqual(core.playlist_missing_status(self.db, "new"), "unavailable")
        with self.assertRaisesRegex(ValueError, "Unsupported playlist missing"):
            core.save_playlist_missing_status(self.db, PLAYLIST, "other", "bad")
        with self.assertRaisesRegex(ValueError, "Playlist ID"):
            with self.db:
                core.save_playlist_scan_error(self.db, "  ", "invalid")
        with self.db:
            core.tombstone_playlist(self.db, PLAYLIST, reason="explicit_user", observed_at="2026-01-01T00:00:00Z")
            self.assertEqual(core.playlist_missing_status(self.db, PLAYLIST), "removed")
            self.assertEqual(core.save_playlist_scan_error(self.db, PLAYLIST, "late error"), (0, 0))
            self.assertEqual(core.save_playlist_missing_status(self.db, PLAYLIST, "unavailable", "404"), (0, 0))
            self.assertFalse(self.db.execute("SELECT 1 FROM playlists WHERE playlist_id=?", (PLAYLIST,)).fetchone())
            self.assertFalse(self.db.execute("SELECT 1 FROM playlist_scans WHERE playlist_id=?", (PLAYLIST,)).fetchone())
            row = self.db.execute("SELECT reason, last_confirmed_at FROM playlist_tombstones").fetchone()
            self.assertEqual(row["reason"], "explicit_user")
            self.assertNotEqual(row["last_confirmed_at"], "2026-01-01T00:00:00Z")
            core.save_playlist_scan(self.db, PLAYLIST, videos(VIDEO), "ok", "")
        self.assertFalse(core.playlist_is_tombstoned(self.db, PLAYLIST))
        self.assertEqual(len(self.members()), 1)

    def test_404_uses_ownership_at_commit_after_network_work(self) -> None:
        self.header.return_value = {}
        self.extract.side_effect = RuntimeError("HTTP Error 404: Requested entity was not found")
        before = self.members()

        def change_owner(*args) -> None:
            # A separate connection can still commit while artwork is being collected.
            with self.db:
                self.db.execute("UPDATE playlists SET ownership='others' WHERE playlist_id=?", (PLAYLIST,))

        self.db.execute("PRAGMA busy_timeout=0")
        self.enqueue()
        with patch.object(workers.playlists, "_apply_header", side_effect=change_owner):
            self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertEqual(self.members(), before)
        self.assertEqual(self.db.execute("SELECT fetch_status FROM playlists").fetchone()[0], "unavailable")
        self.assertFalse(core.playlist_is_tombstoned(self.db, PLAYLIST))
        self.assertIn("marked unavailable", self.messages())
        self.dates.assert_not_called()

    def test_playlist_writes_read_mutable_evidence_only_under_the_writer_reservation(self) -> None:
        rival = self.enterContext(closing(core.connect(self.paths.database)))
        rival.execute("PRAGMA busy_timeout=0")
        record = {"playlist_id": PLAYLIST, "title": "Refreshed"}
        for path, write in (
            ("plan", lambda: workers.playlists._queue_discovery_scans(
                self.db, [record], new_only=True, manual_dates=False,
            )),
            ("discover", lambda: core.save_discovered_playlists(self.db, [record])),
            ("reconcile", lambda: core.reconcile_missing_library_playlists(self.db, set())),
            ("header", lambda: core.save_playlist_metadata_observation(self.db, PLAYLIST, record)),
            ("members", lambda: core.save_playlist_scan(self.db, PLAYLIST, videos(VIDEO), "ok", "", record)),
            ("failure", lambda: core.save_playlist_scan_error(self.db, PLAYLIST, "partial")),
            ("missing", lambda: core.save_playlist_missing_status(self.db, PLAYLIST, "unavailable", "gone")),
        ):
            with self.subTest(path=path):
                attempts = []

                def trace(statement: str) -> None:
                    if not attempts and statement.lstrip().startswith("SELECT"):
                        try:
                            with rival:
                                rival.execute("UPDATE playlists SET title='Competing' WHERE playlist_id=?", (PLAYLIST,))
                        except sqlite3.OperationalError as exc:
                            attempts.append(exc.sqlite_errorcode)
                        else:
                            attempts.append("committed")

                self.db.set_trace_callback(trace)
                try:
                    write()
                finally:
                    self.db.set_trace_callback(None)
                    self.db.rollback()
                self.assertEqual(attempts, [sqlite3.SQLITE_BUSY])
                self.assertEqual(self.db.execute("SELECT title FROM playlists").fetchone()[0], "Amber collection")
        with rival:
            rival.execute("UPDATE playlists SET title='After release' WHERE playlist_id=?", (PLAYLIST,))
        self.assertEqual(self.db.execute("SELECT title FROM playlists").fetchone()[0], "After release")

    def test_duplicate_occurrence_scan_is_reported_without_membership_or_followup_changes(self) -> None:
        self.extract.return_value = ([dict(item, set_video_id="same") for item in
                                      videos("example0002", "example0003")], {})
        before = self.members()
        self.enqueue(manual=True)
        self.assertEqual(self.run_job(), ("complete", 1, 0, 1))
        self.assertIn("occurrence identity", self.messages())
        self.assertEqual(self.members(), before)
        self.dates.assert_not_called()
        self.assertFalse(self.db.execute("SELECT 1 FROM worker_queue WHERE worker_type='metadata'").fetchone())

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

    def test_discovery_plans_from_the_same_insertions_that_were_saved(self) -> None:
        feed = [dict(playlist_id=PLAYLIST, title="Known", video_count=5), dict(playlist_id="PLnew", title="New")]
        with self.db:
            stats, planned = workers.playlists._queue_discovery_scans(self.db, feed, new_only=True, manual_dates=False)
        self.assertEqual((stats["new_ids"], stats["inserted"], planned), (["PLnew"], 1, 1))
        self.assertEqual([(row["playlist_id"], row["manual"]) for row in core.playlist_scan_queue_rows(self.db)],
                         [("PLnew", 1)])
        with self.db:
            self.db.execute("DELETE FROM worker_queue WHERE worker_type='playlist'")
            stats, planned = workers.playlists._queue_discovery_scans(self.db, feed, new_only=False, manual_dates=True)
        self.assertEqual((stats["new_ids"], stats["inserted"], planned), ([], 0, 2))
        rows = core.playlist_scan_queue_rows(self.db)
        self.assertEqual([(row["playlist_id"], row["manual"]) for row in rows], [(PLAYLIST, 0), ("PLnew", 0)])
        self.assertTrue(all(core.worker_queue_payload(row)["date_collection_manual"] for row in rows))

    def test_nonmembership_results_keep_counts_completion_and_date_checks(self) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO playlist_scans(
                       playlist_id, scanned_at, video_count, unavailable_count, membership_complete,
                       date_checked_at, api_date_checked_at, music_date_checked_at
                   ) VALUES (?, 'then', 5, 2, 1, 'a', 'b', 'c')""", (PLAYLIST,),
            )
        for status in ("error", "unavailable"):
            with self.subTest(status=status), self.db:
                if status == "error":
                    counts = core.save_playlist_scan_error(self.db, PLAYLIST, "failed")
                else:
                    counts = core.save_playlist_missing_status(self.db, PLAYLIST, status, "failed")
                self.assertEqual(counts, (5, 2))
                row = self.db.execute(
                    """SELECT scan_status, scan_error, video_count, unavailable_count, membership_complete,
                              date_checked_at, api_date_checked_at, music_date_checked_at FROM playlist_scans"""
                ).fetchone()
                self.assertEqual(tuple(row), (status, "failed", 5, 2, 1, "a", "b", "c"))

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


    def test_metadata_queue_failure_rolls_back_the_header_and_progress(self) -> None:
        self.enqueue(metadata=True)
        before = self.members()
        with patch.object(workers.playlists, "remove_worker_queue_entry", side_effect=RuntimeError("cannot acknowledge")):
            self.assertEqual(self.run_job("failure"), ("error", 0, 0, 0))
        self.assertIn("cannot acknowledge", self.messages("failure"))
        self.assertNotIn("playlist metadata updated", self.messages("failure"))
        self.assertEqual(self.db.execute("SELECT title FROM playlists").fetchone()[0], "Amber collection")
        self.assertEqual(len(core.playlist_scan_queue_rows(self.db)), 1)
        self.assertEqual(self.run_job("retry"), ("complete", 1, 1, 0))
        self.assertEqual(self.db.execute("SELECT title FROM playlists").fetchone()[0], "Verified playlist")
        self.assertFalse(core.playlist_scan_queue_rows(self.db))
        self.assertEqual(self.members(), before)
        self.extract.assert_not_called()
        self.dates.assert_not_called()

    def test_date_collection_sees_committed_members_but_an_unfinished_job(self) -> None:
        self.enqueue(manual=True)
        queue_id = core.playlist_scan_queue_rows(self.db)[0]["queue_id"]
        self.extract.return_value = (videos("example0002", "example0003"), {})

        def interrupt(conn, config, playlist_id, **options):
            self.assertFalse(conn.in_transaction)
            self.assertTrue(options["manual"])
            self.assertEqual(playlist_id, PLAYLIST)
            self.assertEqual([r["video_id"] for r in self.members()], ["example0002", "example0003"])
            self.assertEqual(core.playlist_scan_queue_rows(self.db)[0]["queue_id"], queue_id)
            self.assertIn("2 videos", self.messages("interrupted"))
            raise QueueRateLimitStop("stop at dates")

        self.dates.side_effect = interrupt
        self.assertEqual(self.run_job("interrupted"), ("stopped", 0, 0, 0))
        self.assertEqual(core.playlist_scan_queue_rows(self.db)[0]["queue_id"], queue_id)
        self.dates.side_effect = None
        self.assertEqual(self.run_job("retry"), ("complete", 1, 1, 0))
        self.assertFalse(core.playlist_scan_queue_rows(self.db))
        self.assertEqual([r["video_id"] for r in self.members()], ["example0002", "example0003"])
        self.assertEqual(self.dates.call_count, 2)


    def test_followup_enqueue_failure_rolls_back_scan_and_preserves_job(self) -> None:
        self.enqueue()
        before = self.members()
        self.extract.return_value = (videos("example0002", "example0003"), {})
        with patch.object(workers.playlists, "enqueue_placeholder_recovery_targets", side_effect=RuntimeError("offline")):
            self.assertEqual(self.run_job(), ("error", 0, 0, 0))
        self.assertEqual(self.members(), before)
        self.assertEqual([(r["worker_type"], r["playlist_id"]) for r in core.worker_queue_rows(self.db)],
                         [("playlist", PLAYLIST)])
        self.dates.assert_not_called()

    def test_mixed_batch_tracks_only_finished_jobs_and_waits_between_them(self) -> None:
        self.enqueue("PLfirst", metadata=True)
        self.enqueue("PLsecond", metadata=True, priority=200)
        self.enqueue(PLAYLIST, priority=300)
        self.page.side_effect = [TimeoutError("header missing"), "metadata", "full"]
        self.extract.return_value = (videos("example0002", "example0003"), {})
        with patch.object(workers.playlists.time, "sleep") as wait:
            self.worker._run("mixed", self.paths.database, self.paths.youtube_cookies, 0.5, 0, False, True)
        self.assertEqual([c.args for c in wait.call_args_list], [(0.5,), (0.5,)])
        self.assertEqual(tuple(self.db.execute("""
            SELECT status, total, processed, found, failed, last_playlist_id, message
            FROM playlist_scan_worker_runs WHERE run_id='mixed'
        """).fetchone()), ("complete", 3, 3, 2, 1, PLAYLIST, "Completed 3 playlists"))
        self.assertFalse(core.playlist_scan_queue_rows(self.db))
        self.extract.assert_called_once()
        self.assertIn("PLfirst: skipping", self.messages("mixed"))
        self.assertIn("PLsecond: playlist metadata updated", self.messages("mixed"))


    def test_discovery_queue_failure_rolls_back_the_entire_feed(self) -> None:
        before = self.members()
        with self.db:
            core.enqueue_playlist_discovery_item(self.db)
        records = [{"playlist_id": PLAYLIST, "title": "Changed"}, {"playlist_id": "PLnew", "title": "New"}]

        def enqueue(conn, playlist_id, **options):
            if playlist_id == "PLnew":
                raise RuntimeError("cannot queue second scan")
            return core.enqueue_playlist_scan_item(conn, playlist_id, **options)

        with (
            patch.object(workers.playlists, "fetch_current_youtube_playlists", return_value=(object(), records)),
            patch.object(workers.playlists, "enqueue_playlist_scan_item", side_effect=enqueue),
        ):
            self.assertEqual(self.run_job(), ("complete", 1, 0, 1))
        self.assertIn("cannot queue second scan", self.messages())
        self.assertEqual(self.members(), before)
        self.assertEqual([r[0] for r in self.db.execute("SELECT title FROM playlists")], ["Amber collection"])
        self.assertFalse(core.playlist_scan_queue_rows(self.db))


    def test_confirmed_empty_membership_does_not_enqueue_video_metadata(self) -> None:
        self.enqueue("PLempty")
        self.header.return_value["video_count"] = 0
        self.extract.return_value = ([], {})
        with patch.object(workers.playlists, "enqueue_playlist_metadata_targets") as enqueue:
            self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertIn("0 videos, 0 unavailable", self.messages())
        enqueue.assert_not_called()
        self.assertEqual(core.worker_queue_count(self.db), 0)
        self.dates.assert_called_once()

    def test_only_current_unavailable_members_add_recovery_jobs(self) -> None:
        self.enqueue()
        unavailable, restricted = videos("example0002", "example0003")
        unavailable.update(availability="unavailable", is_playable=0)
        restricted.update(availability="subscriber_only", is_playable=0)
        self.extract.return_value = ([unavailable, restricted], {})
        self.assertEqual(self.run_job(), ("complete", 1, 1, 0))
        self.assertIn("2 videos, 1 unavailable", self.messages())
        self.assertIn("queued 1 placeholder recoveries", self.messages())
        self.assertEqual([r["video_id"] for r in core.worker_queue_rows(self.db)
                          if r["worker_type"] == "placeholder"], ["example0002"])
        self.enqueue()
        self.assertEqual(self.run_job("again"), ("complete", 1, 1, 0))
        self.assertNotIn("placeholder recoveries", self.messages("again"))
        self.assertEqual([r["video_id"] for r in core.worker_queue_rows(self.db)
                          if r["worker_type"] == "placeholder"], ["example0002"])
