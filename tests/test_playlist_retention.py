"""Video retention follows personal annotations, not the lifetime of a playlist."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from yt_library import core, queries
from yt_library.annotations import annotation_for_entity, save_entity_annotation, tag_suggestions
from yt_library.config import config_path, load_config


NOTE_ONLY = "example0002"
TAG_ONLY = "example0003"
UNANNOTATED = "example0004"


class PlaylistRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = load_config(create_library(root / "library"))
        self.conn = self.enterContext(closing(core.connect(config_path(config, "database"))))
        with self.conn:
            core.upsert_video(self.conn, UNANNOTATED, title="Disposable", source="playlist")
            self.conn.execute(
                "INSERT INTO playlist_items(playlist_id, position, video_id) VALUES (?, 6, ?)",
                (PLAYLIST, UNANNOTATED),
            )
            for key in (NOTE_ONLY, TAG_ONLY, UNANNOTATED):
                core.enqueue_metadata_item(self.conn, video_id=key)
                core.enqueue_placeholder_recovery_item(self.conn, video_id=key, manual=True)
        save_entity_annotation(self.conn, "video", NOTE_ONLY, "Keepsake", [])
        save_entity_annotation(self.conn, "video", TAG_ONLY, "", ["Shared"])
        save_entity_annotation(self.conn, "playlist", PLAYLIST, "Discarded", ["Shared", "Exclusive"])

    def assert_removed(self) -> None:
        self.assertIsNone(annotation_for_entity(self.conn, "playlist", PLAYLIST))
        self.assertFalse(self.conn.execute("SELECT 1 FROM playlist_items WHERE playlist_id=?", (PLAYLIST,)).fetchall())
        self.assertFalse(self.conn.execute("SELECT 1 FROM playlist_tags WHERE playlist_id=?", (PLAYLIST,)).fetchall())
        self.assertEqual(annotation_for_entity(self.conn, "video", NOTE_ONLY), {"note": "Keepsake", "tags": []})
        self.assertEqual(annotation_for_entity(self.conn, "video", TAG_ONLY), {"note": "", "tags": ["Shared"]})
        self.assertIsNone(annotation_for_entity(self.conn, "video", UNANNOTATED))
        self.assertIsNotNone(annotation_for_entity(self.conn, "video", VIDEO))
        self.assertEqual(tag_suggestions(self.conn), ["Amber", "Shared"])
        self.assertEqual(
            {tuple(row) for row in self.conn.execute("SELECT worker_type, video_id FROM worker_queue")},
            {(kind, key) for kind in ("metadata", "placeholder") for key in (NOTE_ONLY, TAG_ONLY)},
        )
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_complete_discovery_prunes_only_disposable_video_and_is_idempotent(self) -> None:
        with self.conn:
            result = core.save_discovered_playlists(self.conn, [], reconcile_missing=True)
            repeated = core.save_discovered_playlists(self.conn, [], reconcile_missing=True)
        self.assertEqual((result["tombstoned"], result["videos_deleted"]), (1, 1))
        self.assertEqual((repeated["tombstoned"], repeated["videos_deleted"]), (0, 0))
        self.assert_removed()

    def test_authenticated_removal_preserves_annotations_through_rediscovery(self) -> None:
        with self.conn:
            status = core.playlist_missing_status(self.conn, PLAYLIST)
            core.save_playlist_missing_status(self.conn, PLAYLIST, status, "authenticated 404")
        self.assertTrue(core.playlist_is_tombstoned(self.conn, PLAYLIST))
        self.assert_removed()
        with self.conn:
            core.save_discovered_playlists(self.conn, [{"playlist_id": PLAYLIST, "title": "Returned"}])
            core.save_playlist_scan(self.conn, PLAYLIST, [{"video_id": NOTE_ONLY}, {"video_id": TAG_ONLY}], "ok", "")
        self.assertFalse(core.playlist_is_tombstoned(self.conn, PLAYLIST))
        self.assertEqual(annotation_for_entity(self.conn, "playlist", PLAYLIST), {"note": "", "tags": []})
        self.assertEqual(annotation_for_entity(self.conn, "video", NOTE_ONLY)["note"], "Keepsake")
        self.assertEqual(annotation_for_entity(self.conn, "video", TAG_ONLY)["tags"], ["Shared"])

    def test_foreign_playlist_keeps_its_own_annotations_until_verified_removal(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE playlists SET ownership='others' WHERE playlist_id=?", (PLAYLIST,))
            result = core.reconcile_missing_library_playlists(self.conn, set())
        self.assertEqual(result["verify_ids"], [PLAYLIST])
        self.assertEqual(annotation_for_entity(self.conn, "playlist", PLAYLIST)["note"], "Discarded")
        self.assertIn("Exclusive", tag_suggestions(self.conn))
        with self.conn:
            core.save_playlist_scan(
                self.conn, PLAYLIST, [{"video_id": VIDEO}], "ok", "", {"owner_channel_id": "UCother"},
            )
        self.assertFalse(core.playlist_is_tombstoned(self.conn, PLAYLIST))
        self.assert_removed()

    def test_explicit_removal_preserves_search_without_phantom_playlist_links(self) -> None:
        with self.conn:
            core.tombstone_playlist(self.conn, PLAYLIST, reason="explicit_user")
        for field, query, key in (("notes", "Keepsake", NOTE_ONLY), ("tags", "Shared", TAG_ONLY)):
            with self.subTest(field=field):
                page = queries.omni_search_data(
                    self.conn, query, search_fields={field}, result_kinds={"video", "playlist"},
                )
                self.assertEqual(page["total"], 1)
                self.assertEqual(page["results"][0]["item"]["video_id"], key)
                self.assertEqual(page["playlistMembershipCounts"]["non_member"], 1)
                self.assertEqual(queries.video_detail_data(self.conn, key)["playlist_links"], [])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM entity_note_fts WHERE entity_kind='playlist' AND entity_id=?", (PLAYLIST,),
        ).fetchone())

    def test_empty_playlist_prunes_its_own_tags_but_not_names_in_other_use(self) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO playlists(playlist_id) VALUES ('PLempty')")
        save_entity_annotation(self.conn, "clip", CLIP, "", ["Clips"])
        save_entity_annotation(self.conn, "channel", CHANNEL, "", ["Channels"])
        save_entity_annotation(self.conn, "playlist", "PLempty", "", ["Exclusive", "Clips", "Channels", "Alone"])
        with self.conn:
            self.conn.execute("INSERT INTO tags(name, normalized_name) VALUES ('Unrelated', 'unrelated')")
            self.assertEqual(core.tombstone_playlist(self.conn, "PLempty", reason="explicit_user"), 0)
        self.assertEqual(
            tag_suggestions(self.conn), ["Amber", "Channels", "Clips", "Exclusive", "Shared", "Unrelated"],
        )

    def test_cleared_annotations_do_not_prevent_pruning(self) -> None:
        save_entity_annotation(self.conn, "video", NOTE_ONLY, " \t\n ", [])
        save_entity_annotation(self.conn, "video", TAG_ONLY, "", [])
        with self.conn:
            result = core.reconcile_missing_library_playlists(self.conn, set())
        self.assertEqual(result["videos_deleted"], 3)
        self.assertEqual([row[0] for row in self.conn.execute("SELECT video_id FROM videos")], [VIDEO])
        self.assertEqual(tag_suggestions(self.conn), ["Amber"])

    def test_other_retention_reasons_are_independent_of_annotations(self) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO playlists(playlist_id) VALUES ('PLother')")
            for pos, key in enumerate(("liked000001", "hated000001", "clipvideo01", "shared00001"), start=7):
                core.upsert_video(self.conn, key, source="playlist")
                self.conn.execute(
                    "INSERT INTO playlist_items(playlist_id, position, video_id) VALUES (?, ?, ?)",
                    (PLAYLIST, pos, key),
                )
            self.conn.execute("UPDATE videos SET reaction='LIKE' WHERE video_id='liked000001'")
            self.conn.execute("UPDATE videos SET reaction='DISLIKE' WHERE video_id='hated000001'")
            self.conn.execute("INSERT INTO clips(clip_id, source_video_id) VALUES ('otherclip', 'clipvideo01')")
            self.conn.execute(
                "INSERT INTO playlist_items(playlist_id, position, video_id) VALUES ('PLother', 1, 'shared00001')"
            )
            self.assertEqual(core.tombstone_playlist(self.conn, PLAYLIST, reason="explicit_user"), 1)
        self.assertEqual(
            {row[0] for row in self.conn.execute("SELECT video_id FROM videos")},
            {VIDEO, NOTE_ONLY, TAG_ONLY, "liked000001", "hated000001", "clipvideo01", "shared00001"},
        )

    def test_no_orphans_means_no_queued_work_is_removed(self) -> None:
        save_entity_annotation(self.conn, "video", UNANNOTATED, "Now keep this", ["Shared"])
        with self.conn:
            self.assertEqual(core.tombstone_playlist(self.conn, PLAYLIST, reason="explicit_user"), 0)
        self.assertEqual(core.worker_queue_count(self.conn), 6)
        self.assertEqual(annotation_for_entity(self.conn, "video", UNANNOTATED),
                         {"note": "Now keep this", "tags": ["Shared"]})

    def test_removal_rolls_back_without_losing_links_notes_or_work(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "abort"), self.conn:
            core.tombstone_playlist(self.conn, PLAYLIST, reason="explicit_user")
            raise RuntimeError("abort")
        self.assertFalse(core.playlist_is_tombstoned(self.conn, PLAYLIST))
        self.assertEqual(annotation_for_entity(self.conn, "playlist", PLAYLIST),
                         {"note": "Discarded", "tags": ["Exclusive", "Shared"]})
        self.assertIsNotNone(annotation_for_entity(self.conn, "video", UNANNOTATED))
        self.assertEqual(core.worker_queue_count(self.conn), 6)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM playlist_items").fetchone()[0], 6)
