"""Characterize source authority through real writes and public reads, without a network."""

from contextlib import closing
from itertools import product
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import CHANNEL, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core, queries, workers

FIRST = "2026-08-01T00:00:00Z"
LATER = "2026-08-02T00:00:00Z"


class ObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = OfflineService(create_library(self.root / "amber"))
        self.addCleanup(self.host.plugins.shutdown)
        self.conn = self.enterContext(closing(core.connect(self.host.database)))

    def video(self, video_id: str = VIDEO) -> dict:
        return dict(self.conn.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone())

    def api(self, path: str, host: OfflineService | None = None) -> dict:
        with (host or self.host).request("/api/" + path) as response:
            self.assertEqual(response.status, 200, path)
            return json.load(response)

    def test_classification_matches_sql_and_keeps_removal_local_to_the_collection(self) -> None:
        categories = {
            "public": ("public",) * 3, "unlisted": ("unlisted",) * 3,
            "private": ("unavailable", "unavailable", "private"),
            "subscriber_only": ("members_only",) * 3,
            "": ("unknown", "unavailable", "public"),
            "unknown": ("unknown", "unavailable", "public"),
            **dict.fromkeys(("removed", "deleted", "unavailable", "needs_auth", "premium_only"),
                            ("unavailable",) * 3),
        }
        category = core.video_availability_category_sql()
        overlay = queries._video_collection_category_sql()
        ordinary = queries._video_collection_category_sql(match_type="''")
        scanned = queries._video_collection_category_sql(source_quality="'playlist'")
        for video_id, name, playable in product((None, "", VIDEO), categories, (None, 0, 1)):
            item = dict(video_id=video_id, availability=name.upper(), is_playable=playable,
                        source_quality="takeout", match_type="ambiguous_hidden_candidate")
            expected = categories[name][(None, 0, 1).index(playable)] if video_id else "unavailable"
            with self.subTest(**item):
                sql = self.conn.execute(
                    f"""SELECT {category}, {overlay}, {ordinary}, {scanned} FROM (SELECT :video_id AS video_id,
                        :availability AS availability, :is_playable AS is_playable,
                        :source_quality AS source_quality, :match_type AS match_type)""", item,
                ).fetchone()
                self.assertEqual(tuple(sql), (expected, "removed", expected, expected))
                self.assertEqual(core.video_availability_category(item), expected)

    def test_legacy_normalization_and_unsupported_watch_status(self) -> None:
        for value, status, expected in (
            ("Unavailable video is hidden", "", "unavailable"),
            ("", "DELETED_FULL_META", "unavailable"),
            ("", "NOT_FOUND", "unavailable"), ("", "LIVE", "public"),
            (core.playlist_match_type_note("ambiguous_hidden_candidate"), "", "unknown"),
            ("Takeout candidate; current hidden slot match is ambiguous", "LIVE", "public"),
        ):
            self.assertEqual(core.normalize_video_availability(VIDEO, value, None, status), expected)
        self.assertIsNone(core.storable_watch_playability_value({"yt_status": "INCONCLUSIVE"}))

    def test_identity_priority_is_not_authority_over_every_field(self) -> None:
        sources = ("provided", "archivarix", "takeout", "my_activity", "youtube_history",
                   "playlist", "youtube_data_api", "metadata", "youtube")
        for index, (old, new) in enumerate(product(sources, repeat=2)):
            key = f"order{index:06}"
            with self.subTest(previous=old, incoming=new):
                core.upsert_video(self.conn, key, source=old, title="Original", channel_id="UCfirst",
                                  reaction="DISLIKE", max_video_height=720, updated_at=FIRST)
                core.upsert_video(self.conn, key, source=new, title="Incoming", channel_id="UCnext",
                                  reaction="INDIFFERENT", description=" Fill ", max_video_height=1080,
                                  is_playable=1, availability="unlisted", updated_at=LATER)
                row = self.video(key)
                wins = new in {"youtube", "metadata"} or sources.index(new) >= sources.index(old)
                self.assertEqual((row["title"], row["channel_id"], row["reaction"],
                                  row["max_video_height"], row["metadata_source"]),
                                 ("Incoming", "UCnext", "INDIFFERENT", 1080, new) if wins
                                 else ("Original", "UCfirst", "DISLIKE", 720, old))
                self.assertEqual(row["description"], "Fill")
                self.assertEqual((row["availability"], row["is_playable"], row["last_seen_available_at"]),
                                 ("unknown", None, None) if new == "archivarix" else ("unlisted", 1, LATER))

    def test_inconclusive_and_explicit_metadata_keep_different_meanings(self) -> None:
        first = dict(video_id=VIDEO, yt_status="OK", availability="private", reaction="LIKE",
                     title="Known", video_type="movie", movie_offer="Rental", max_video_height=2160,
                     content_check_required=True, content_check_reason="Warning",
                     ai_disclosure=True, ai_disclosure_text="Synthetic", auto_dubbed=True)
        with self.conn:
            core.store_video_metadata(self.conn, first, "ok", updated_at=FIRST)
            core.store_video_metadata(self.conn, {"video_id": VIDEO, "yt_status": "ERROR", "reaction": ""},
                                      "error", "not confirmed", updated_at=LATER)
        row = self.video()
        self.assertEqual((row["availability"], row["is_playable"], row["reaction"], row["movie_offer"],
                          row["content_check_reason"], row["ai_disclosure_text"], row["auto_dubbed"]),
                         ("private", 1, "LIKE", "Rental", "Warning", "Synthetic", 1))
        self.assertEqual((row["visibility_checked_at"], row["last_seen_available_at"], row["last_checked_at"],
                          row["fetch_status"], row["fetch_error"]), (FIRST, FIRST, LATER, "error", "not confirmed"))
        with self.conn:
            core.store_video_metadata(self.conn, dict(video_id=VIDEO, title="Deleted video", video_type="video",
                reaction="INDIFFERENT", availability="subscriber_only", yt_status="UNPLAYABLE",
                content_check_required=0, ai_disclosure=0, auto_dubbed=False), "ok", updated_at=LATER)
        row = self.video()
        self.assertEqual((row["title"], row["availability"], row["is_playable"], row["reaction"],
                          row["content_check_reason"], row["ai_disclosure_text"], row["auto_dubbed"]),
                         ("Known", "subscriber_only", 0, "INDIFFERENT", "", "", 0))
        self.assertEqual((row["movie_offer"], row["visibility_checked_at"], row["max_video_height"],
                          row["last_seen_available_at"], row["fetch_error"]), ("", LATER, 2160, FIRST, ""))
        self.assertEqual(row["note"], "Amber note 0:12")

    def test_channel_authority_and_account_observations_through_fallback(self) -> None:
        archived = dict(channel_id=CHANNEL, channel="Recovered", channel_status="deleted",
                        channel_status_reason="Archive", channel_aliases="@archive",
                        channel_subscribed="0", channel_notification_level="NONE")
        explicit = dict(channel_id=CHANNEL, channel_status="terminated", channel_status_reason="Removed",
                        channel_status_observed=True, channel_subscribed="1", channel_notification_level="ALL",
                        channel_aliases="@original", channel_aliases_observed=True,
                        channel_featured_channels_observed=True,
                        channel_featured_channels=[None, {"channel_id": CHANNEL}, {"channel_id": "UCsecond"},
                                                   {"channel_id": "UCsecond"}, {"channel_id": "not-a-channel"}])
        with self.conn:
            core.store_channel_metadata(self.conn, core.merge_channel_metadata(explicit, archived),
                                        "ok", updated_at=FIRST)
            core.store_channel_metadata(self.conn, core.merge_channel_metadata({}, archived),
                                        "error", "offline", updated_at=LATER)
            core.store_video_metadata(self.conn, dict(video_id=VIDEO, channel_id=CHANNEL, channel_status="",
                                                      channel_status_observed=True), "ok")
        detail = self.api(f"channels/{CHANNEL}")
        self.assertEqual((detail["status"], detail["status_reason"], detail["notification_level"]),
                         ("terminated", "Removed", "all"))
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT featured_channel_id, position FROM channel_featured_channels")], [("UCsecond", 2)])
        self.assertEqual(self.api("admin/status")["channelCounts"]["terminated"], 1)
        self.assertEqual(self.api(f"playlists/{PLAYLIST}")["owner_channel_status"], "terminated")
        active = dict(explicit, channel_status="", channel_status_reason="", channel_subscribed="0",
                      channel_aliases="", channel_featured_channels=[])
        with self.conn:
            core.store_channel_metadata(self.conn, core.merge_channel_metadata(active, archived),
                                        "ok", updated_at=LATER)
        row = self.conn.execute("SELECT * FROM channels WHERE channel_id=?", (CHANNEL,)).fetchone()
        self.assertEqual((row["status"], row["status_reason"], row["aliases"], row["subscribed"],
                          row["notification_level"], row["notification_checked_at"]), ("", "", "", 0, "", LATER))
        self.assertFalse(self.conn.execute("SELECT 1 FROM channel_featured_channels").fetchone())
        self.assertEqual(self.api("admin/status")["channelCounts"]["terminated"], 0)
        self.assertEqual(self.api(f"playlists/{PLAYLIST}")["owner_channel_status"], "")
        self.assertEqual(self.api("search?kinds=channel&channel_status=active")["metaCounts"]["channels"]["active"], 1)

    def test_channel_page_and_identity_write_resolve_the_same_channel_from_url(self) -> None:
        key = "UC" + "x" * 22
        with self.conn:
            core.upsert_channel(self.conn, key, status="terminated", status_reason="Former verdict")
            page = dict(channel_id=" ", channel_url=f"https://www.youtube.com/channel/{key}",
                        channel_status_observed=True, channel_subscribed="1",
                        channel_featured_channels_observed=True, channel_featured_channels=[{"channel_id": key}])
            self.assertEqual(core.store_channel_metadata(self.conn, page, "ok"), key)
        row = self.conn.execute("SELECT status, status_reason, subscribed FROM channels WHERE channel_id=?", (key,))
        self.assertEqual(tuple(row.fetchone()), ("", "", 1))
        self.assertFalse(self.conn.execute("SELECT 1 FROM channel_featured_channels").fetchone())

    def test_header_and_member_scans_preserve_different_count_and_membership_rules(self) -> None:
        header = dict(title=" Observed ", owner_channel_id=CHANNEL, owner=" Owner ",
                      visibility=" private ", collaborators_authoritative=True, video_count=0,
                      collaborators=[None, {"channel_id": CHANNEL}, {"channel_id": " UCcollab ", "title": " Collaborator "},
                                     {"channel_id": "UCcollab"}, {}], youtube_updated_date="2026-08-02")
        self.assertFalse(core.save_playlist_metadata_observation(self.conn, "absent", header))
        self.assertFalse(self.conn.execute("SELECT 1 FROM channels WHERE channel_id='UCcollab'").fetchone())
        with self.conn:
            self.conn.execute("UPDATE playlists SET library_missing_at='earlier' WHERE playlist_id=?", (PLAYLIST,))
            self.assertTrue(core.save_playlist_metadata_observation(self.conn, PLAYLIST, header))
        self.assertEqual(self.api(f"playlists/{PLAYLIST}")["video_count"], 5)
        self.assertFalse(self.conn.execute("SELECT 1 FROM playlist_scans").fetchone())
        self.assertEqual(self.api(f"playlists/{PLAYLIST}/videos")["total"], 5)
        for action in ("header", "members"):
            if action == "members":
                with self.conn:
                    core.save_playlist_scan(self.conn, PLAYLIST, [], "ok", "", dict(header, has_video_count=True))
            row = self.conn.execute("SELECT * FROM playlists WHERE playlist_id=?", (PLAYLIST,)).fetchone()
            self.assertEqual(row["library_missing_at"], "earlier" if action == "header" else None)
            self.assertEqual((row["title"], row["owner_channel_id"], row["visibility"], row["ownership"],
                              row["video_count"], row["youtube_updated_date"]),
                             ("Observed", CHANNEL, "private", "mine", 5, "2026-08-02"))
            self.assertEqual([tuple(r) for r in self.conn.execute(
                "SELECT channel_id, position FROM playlist_collaborators")], [("UCcollab", 2)])

        with self.conn:
            core.save_playlist_metadata_observation(self.conn, PLAYLIST, dict(
                header, has_video_count=True, collaborators=[], youtube_updated_date="2026-07-bad",
                youtube_updated_text="Updated yesterday"))
        self.assertFalse(self.conn.execute("SELECT 1 FROM playlist_collaborators").fetchone())
        self.assertEqual(self.api(f"playlists/{PLAYLIST}")["video_count"], 0)
        self.assertEqual(self.api(f"playlists/{PLAYLIST}")["youtube_updated_date"], "2026-08-02")
        with self.conn:
            core.save_playlist_scan(self.conn, PLAYLIST, [], "error", "failed", {"title": "Attempt"})
        row = self.conn.execute("SELECT * FROM playlists WHERE playlist_id=?", (PLAYLIST,)).fetchone()
        self.assertEqual((row["fetch_status"], row["fetch_error"]), ("error", "failed"))

    def test_both_playlist_writers_roll_back_related_rows_on_header_failure(self) -> None:
        header = dict(title="Failed change", owner_channel_id=CHANNEL, collaborators_authoritative=True,
                      collaborators=[{"channel_id": "UCcollab"}])
        self.conn.execute("""
            CREATE TRIGGER fail_header BEFORE UPDATE OF fetch_status ON playlists
            BEGIN SELECT RAISE(ABORT, 'header failed'); END
        """)

        def snapshot() -> dict:
            tables = ("channels", "videos", "playlists", "playlist_collaborators", "playlist_items", "playlist_scans")
            return {table: self.conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables}

        before = snapshot()
        for action in ("header", "members"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "header failed"), self.conn:
                    if action == "header":
                        core.save_playlist_metadata_observation(self.conn, PLAYLIST, header)
                    else:
                        incoming = [{"video_id": "example0006", "title": "New", "availability": "public"}]
                        core.save_playlist_scan(self.conn, PLAYLIST, incoming, "ok", "", header)
                self.assertEqual(snapshot(), before)

    def test_hidden_slot_contributes_channel_identity_only_to_ordinary_scans(self) -> None:
        hidden = {"channel_id": "UChidden", "channel": "Known owner"}
        with self.conn:
            self.assertEqual(core.save_liked_video_reactions(self.conn, [hidden], replace=False), (0, 1))
            self.assertFalse(self.conn.execute("SELECT 1 FROM channels WHERE channel_id='UChidden'").fetchone())
            self.assertEqual(core.save_playlist_scan(self.conn, PLAYLIST, [hidden], "ok", ""), (1, 1))
        row = self.conn.execute("SELECT title FROM channels WHERE channel_id='UChidden'").fetchone()
        self.assertEqual(row[0], "Known owner")
        self.assertFalse(self.conn.execute("SELECT 1 FROM videos WHERE channel_id='UChidden'").fetchone())

    def test_short_playlist_and_likes_preserve_unseen_members_and_reactions(self) -> None:
        incoming = [{"video_id": "example0002", "availability": "subscriber_only", "is_playable": 0},
                    {"video_id": None, "availability": "unavailable"}]
        with self.conn:
            self.assertEqual(core.save_playlist_scan(self.conn, PLAYLIST, incoming, "ok", "", {"video_count": 8}),
                             (2, 1))
            self.assertEqual(core.save_liked_video_reactions(self.conn, [*incoming, incoming[0]], replace=False),
                             (1, 1))
        members = self.api(f"playlists/{PLAYLIST}/videos")
        self.assertEqual(members["counts"]["members_only"], 1)
        self.assertEqual(members["counts"]["public"], 1)
        self.assertEqual(self.video()["reaction"], "LIKE")
        self.assertEqual(self.video("example0002")["reaction"], "LIKE")
        self.assertEqual(self.conn.execute("SELECT membership_complete FROM playlist_scans").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT membership_state FROM playlist_items WHERE video_id='example0003'").fetchone()[0],
            "retained_unavailable")
        positions = list(self.conn.execute("SELECT * FROM playlist_items ORDER BY position"))
        with self.conn:
            core.save_liked_video_reactions(self.conn, incoming, replace=True)
        self.assertEqual(self.video()["reaction"], "")
        self.assertEqual(self.video("example0002")["reaction"], "LIKE")
        self.assertEqual(list(self.conn.execute("SELECT * FROM playlist_items ORDER BY position")), positions)

    def run_metadata(self, run_id: str, payload: dict, hooks: Mock) -> None:
        with (
            patch.object(workers.metadata, "load_cookie_opener", return_value=object()),
            patch.object(workers.metadata, "fetch_watch_metadata", return_value=dict(payload, video_id=VIDEO)),
            patch.object(workers.metadata, "fetch_new_channel_metadata_if_needed", return_value=({}, "", "")),
        ):
            workers.MetadataWorker()._run(
                run_id, self.host.database, self.root / "cookies", self.root / "thumbs",
                delay=0, limit=1, force=False, stale_days=30, record_summary=False, plugin_manager=hooks,
            )

    def run_recovery(self, run_id: str, payload: dict) -> None:
        with (
            patch.object(workers.recovery, "archivarix_session_status", return_value=core.SessionCheck("valid")),
            patch.object(workers.recovery, "load_cookie_opener", return_value=object()),
            patch.object(workers.recovery, "recover_archivarix_video", return_value=(payload, "", "", "found", "")),
        ):
            workers.PlaceholderRecoveryWorker()._run(
                run_id, self.host.database, self.root / "cookies", self.root / "thumbs",
            )

    def test_metadata_rollback_keeps_job_for_retry_then_recovery_is_independent(self) -> None:
        other = OfflineService(create_library(self.root / "cobalt", alternate=True))
        self.addCleanup(other.plugins.shutdown)
        before = self.api(f"videos/{VIDEO}", other)
        hooks = Mock()
        hooks.enqueue_hook.side_effect = RuntimeError("after metadata")
        observed = dict(title="Known session", availability="subscriber_only", yt_status="UNPLAYABLE",
                        reaction="INDIFFERENT", watch_progress_percent=100)
        with self.conn:
            core.enqueue_metadata_item(self.conn, video_id=VIDEO, manual=True)
        self.run_metadata("failed", observed, hooks)
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertEqual(self.video()["title"], "Amber session")
        self.assertEqual(self.conn.execute("SELECT status FROM metadata_worker_runs").fetchone()[0], "error")
        hooks.enqueue_hook.side_effect = None
        self.run_metadata("retry", observed, hooks)
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertEqual(hooks.enqueue_hook.call_count, 2)
        self.assertEqual(hooks.enqueue_hook.call_args.args[1:], ("video_scan", {"video_id": [VIDEO]}))
        self.assertTrue(hooks.enqueue_hook.call_args.kwargs["manual"])

        for run, url in (("with-media", "media"), ("no-media", "   ")):
            with self.conn:
                self.assertTrue(core.enqueue_placeholder_recovery_item(self.conn, video_id=VIDEO, manual=True))
            self.run_recovery(run, {"status": "DELETED_FULL_META", "title": "Old", "videoFileUrl": url})
            self.assertEqual(core.worker_queue_count(self.conn), 0)
            detail = self.api(f"videos/{VIDEO}")
            self.assertEqual(bool(detail["video_file_url"]), bool(url.strip()))
            self.assertEqual((detail["availability_category"], detail["reaction"], detail["recovered_status"]),
                             ("members_only", "INDIFFERENT", "DELETED_FULL_META"))
            self.assertEqual(detail["note"], "Amber note 0:12")
        result = self.api("search?q=session&kinds=video&video_meta=members_only")
        self.assertEqual((result["total"], result["metaCounts"]["videos"]["members_only"]), (1, 1))
        self.assertEqual(result["results"][0]["item"]["title"], "Known session")
        self.assertEqual(self.api("search?q=session&kinds=video&video_meta=public")["total"], 0)
        self.assertEqual(self.api(f"playlists/{PLAYLIST}/videos")["counts"]["members_only"], 2)
        self.assertEqual(self.api("history/search?limit=1")["watch"][0]["availability_category"], "members_only")
        self.assertEqual(self.conn.execute("SELECT MAX(watch_progress_percent) FROM history_events").fetchone()[0], 90)
        self.assertEqual(self.api(f"videos/{VIDEO}", other), before)
