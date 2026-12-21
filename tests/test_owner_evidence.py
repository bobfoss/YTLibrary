"""Owner evidence used by discovery, metadata refresh and missing-item verification."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from yt_library import core, queries
from yt_library.config import config_path, load_config
from yt_library.library.playlists import playlist_ownership


OTHER = "UCother"
FOREIGN = "PLforeign"
TITLE = "Amber Channel"


class OwnerEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = load_config(create_library(root / "library"))
        self.db = self.enterContext(closing(core.connect(config_path(config, "database"))))

    def playlist(self, key: str = FOREIGN) -> tuple:
        return tuple(self.db.execute(
            "SELECT owner_channel_id, ownership FROM playlists WHERE playlist_id=?", (key,),
        ).fetchone())

    def test_bootstrap_preserves_the_existing_dominance_threshold_and_skips_incomplete_records(self) -> None:
        mine = {"owner_channel_id": CHANNEL, "owner": TITLE}
        other = {"owner_channel_id": OTHER, "owner": "Someone else"}
        for records in ([], [{}], [mine], [mine, other], [mine] * 3 + [other] * 2):
            self.assertEqual(core.dominant_playlist_owner_identity(records), ("", ""))
        with self.db:
            self.db.execute("DELETE FROM playlists")
            self.assertEqual(core.library_playlist_owner_identity(self.db), ("", ""))
            summary = core.save_discovered_playlists(self.db, [
                {}, dict(mine, playlist_id=PLAYLIST), dict(mine, playlist_id="PLsecond"),
                dict(other, playlist_id=FOREIGN),
            ])
        self.assertEqual(summary["inserted"], 3)
        self.assertEqual(self.playlist(PLAYLIST), (CHANNEL, "mine"))
        self.assertEqual(self.playlist(), (OTHER, "others"))
        self.assertEqual(core.library_playlist_owner_identity(self.db), (CHANNEL, TITLE.casefold()))

    def test_owner_evidence_preserves_compatible_fallbacks(self) -> None:
        for key, title, prior, expected in (
            (CHANNEL, "Renamed", "others", "mine"), ("", "  AMBER Channel  ", "", "mine"),
            ("@handle", TITLE, "unknown", "mine"), ("", "Unrelated", "mine", "others"),
            ("", "", "others", "others"), ("", "", "mine", "mine"), ("", "", "bad", "unknown"),
        ):
            with self.subTest(key=key, title=title, prior=prior):
                identity = core.library_playlist_owner_identity(self.db)
                self.assertEqual(playlist_ownership(key, title, prior, identity), expected)

    def test_discovery_same_title_different_id_takes_verification_path(self) -> None:
        with self.db:
            core.save_discovered_playlists(self.db, [
                dict(playlist_id=FOREIGN, owner_channel_id=OTHER, owner=TITLE),
            ])
            self.assertEqual(self.playlist(), (OTHER, "others"))
            self.assertEqual(core.playlist_missing_status(self.db, FOREIGN), "unavailable")
            results = queries.omni_search_data(self.db, "", result_kinds={"playlist"}, playlist_ownership_filters={"others"})
            self.assertEqual([row["item"]["playlist_id"] for row in results["results"]], [FOREIGN])
            self.assertEqual(results["metaCounts"]["playlists"]["mine"], 1)
            summary = core.save_discovered_playlists(self.db, [{"playlist_id": PLAYLIST}], reconcile_missing=True)
            self.assertEqual((summary["verify_ids"], summary["tombstoned"]), ([FOREIGN], 0))
            self.assertFalse(core.playlist_is_tombstoned(self.db, FOREIGN))
            self.assertEqual(self.playlist(), (OTHER, "others"))
            core.save_playlist_scan(self.db, FOREIGN, [], "ok", "", dict(owner=TITLE, owner_channel_id=OTHER))
            self.assertFalse(self.db.execute("SELECT 1 FROM playlists WHERE playlist_id=?", (FOREIGN,)).fetchone())
            self.assertFalse(core.playlist_is_tombstoned(self.db, FOREIGN))

    def test_known_owner_survives_name_collisions_across_all_three_refresh_paths(self) -> None:
        with self.db:
            core.upsert_channel(self.db, OTHER, title=TITLE)
            self.db.execute(
                "INSERT INTO playlists(playlist_id, owner_channel_id, ownership) VALUES (?, ?, 'others')",
                (FOREIGN, OTHER),
            )
        for mode in ("header", "members", "discovery"):
            for key, owner, title, expected in (
                (FOREIGN, "", TITLE, (OTHER, "others")), (FOREIGN, OTHER, TITLE, (OTHER, "others")),
                (PLAYLIST, "", "New title", (CHANNEL, "mine")),
            ):
                with self.subTest(mode=mode, key=key, owner=owner), self.db:
                    data = dict(playlist_id=key, owner_channel_id=owner, owner=title)
                    if mode == "header":
                        core.save_playlist_metadata_observation(self.db, key, data)
                    elif mode == "discovery":
                        core.save_discovered_playlists(self.db, [data])
                    else:
                        core.save_playlist_scan(self.db, key, [{"video_id": VIDEO}], "ok", "", data)
                    self.assertEqual(self.playlist(key), expected)


    def test_confirmed_returning_owner_and_rollback_use_the_same_decision(self) -> None:
        with self.db:
            core.upsert_channel(self.db, OTHER, title=TITLE)
            self.db.execute(
                """INSERT INTO playlists(playlist_id, owner_channel_id, ownership, library_missing_at)
                   VALUES (?, ?, 'others', 'earlier')""", (FOREIGN, OTHER),
            )
        changed = dict(owner_channel_id=CHANNEL, owner="New name")
        with self.assertRaisesRegex(RuntimeError, "abort"), self.db:
            core.save_playlist_scan(self.db, FOREIGN, [], "ok", "", changed)
            self.assertEqual(self.playlist(), (CHANNEL, "mine"))
            raise RuntimeError("abort")
        self.assertEqual(self.playlist(), (OTHER, "others"))
        self.assertFalse(self.db.execute("SELECT 1 FROM playlist_scans WHERE playlist_id=?", (FOREIGN,)).fetchone())
        with self.db:
            core.save_playlist_scan(self.db, FOREIGN, [], "ok", "", changed)
        self.assertEqual(self.playlist(), (CHANNEL, "mine"))
        self.assertIsNone(self.db.execute("SELECT library_missing_at FROM playlists WHERE playlist_id=?", (FOREIGN,)).fetchone()[0])

    def test_mine_does_not_authorize_copying_our_channel_onto_another_owner(self) -> None:
        with self.db:
            core.upsert_channel(self.db, CHANNEL, thumbnail_url="amber-url", thumbnail_path="amber.png")
            core.upsert_channel(self.db, OTHER, title="Existing", thumbnail_path="other.png")
            core.save_clip_metadata(self.db, dict(clip_id=CLIP, owner_channel_id=OTHER, ownership="mine"), fetched=True)
            core.save_discovered_clips(self.db, [dict(clip_id=CLIP, ownership="mine")])
        item = queries.clip_detail_data(self.db, CLIP)
        self.assertEqual((item["owner_channel_id"], item["resolved_owner_title"], item["resolved_owner_thumbnail_path"]),
                         (OTHER, "Existing", "other.png"))
        self.assertEqual(item["ownership"], "mine")
        self.assertEqual(tuple(self.db.execute(
            "SELECT title, thumbnail_url, thumbnail_path FROM channels WHERE channel_id=?", (OTHER,),
        ).fetchone()), ("Existing", "", "other.png"))

    def test_title_without_id_cannot_rename_a_channel_or_replace_an_identified_owner(self) -> None:
        with self.db:
            core.save_clip_metadata(self.db, dict(clip_id=CLIP, ownership="mine", owner_title="Someone else",
                                                  owner_thumbnail_path="other.png"))
        clip = queries.clip_detail_data(self.db, CLIP)
        self.assertIsNone(clip["owner_channel_id"])
        self.assertEqual(clip["owner_title"], "Someone else")
        self.assertEqual(self.db.execute("SELECT title FROM channels WHERE channel_id=?", (CHANNEL,)).fetchone()[0], TITLE)
        with self.db:
            core.save_discovered_clips(self.db, [dict(clip_id=CLIP, ownership="mine")])
        self.assertIsNone(queries.clip_detail_data(self.db, CLIP)["owner_channel_id"])

    def test_ownership_fallback_is_batch_local_and_never_writes_back_inferred_identity(self) -> None:
        with self.db:
            core.upsert_channel(self.db, CHANNEL, title="Straße", thumbnail_path="amber.png", source="channel")
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            with self.db:
                saved = core.save_discovered_clips(self.db, [
                    dict(clip_id=f"UgkBatch{i}", ownership="mine") for i in range(30)
                ] + [dict(clip_id="UgkBatch0", ownership="mine")])
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual((saved["inserted"], saved["updated"]), (30, 1))
        self.assertEqual(len([s for s in statements if "FROM playlists" in s]), 1)
        self.assertEqual(self.db.execute("SELECT metadata_source FROM channels").fetchone()[0], "channel")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM clips WHERE owner_channel_id=?", (CHANNEL,)).fetchone()[0], 30)
        self.assertEqual(queries.clip_detail_data(self.db, "UgkBatch1")["resolved_owner_thumbnail_path"], "amber.png")
        with self.db:
            core.save_clip_metadata(self.db, dict(clip_id=CLIP, owner_title="STRASSE", ownership="mine"))
        self.assertEqual(queries.clip_detail_data(self.db, CLIP)["owner_channel_id"], CHANNEL)
        self.assertEqual(self.db.execute("SELECT title FROM channels").fetchone()[0], "Straße")

    def test_new_confirmed_clip_owner_never_keeps_the_previous_owners_fields(self) -> None:
        with self.db:
            core.save_clip_metadata(self.db, dict(clip_id=CLIP, owner_channel_id=OTHER, owner_title="Different",
                                                  owner_thumbnail_url="old", owner_thumbnail_path="other.png"))
            core.save_clip_metadata(self.db, dict(clip_id=CLIP, owner_channel_id=CHANNEL, ownership="mine"))
        item = queries.clip_detail_data(self.db, CLIP)
        self.assertEqual((item["owner_channel_id"], item["resolved_owner_title"]), (CHANNEL, TITLE))
        self.assertEqual((item["owner_thumbnail_url"], item["owner_thumbnail_path"]), ("", ""))
        self.assertNotEqual(item["owner_title"], "Different")
        self.assertEqual(queries.omni_search_data(
            self.db, "Different", result_kinds={"clip"}, search_fields={"channel_names"},
        )["total"], 0)

    def test_sparse_owner_updates_within_a_batch_and_across_libraries(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = load_config(create_library(root / "second", alternate=True))
        second = self.enterContext(closing(core.connect(config_path(config, "database"))))
        with second:
            core.upsert_channel(second, OTHER, title="Other library owner")
            second.execute("UPDATE playlists SET owner_channel_id=?", (OTHER,))
        for db, key in ((self.db, CHANNEL), (second, OTHER)):
            with self.subTest(key=key), db:
                core.save_discovered_clips(db, [dict(clip_id=CLIP, ownership="mine")])
                self.assertEqual(queries.clip_detail_data(db, CLIP)["owner_channel_id"], key)
        direct = "UC" + "a" * 22
        with self.db:
            summary = core.save_discovered_clips(self.db, [
                dict(clip_id=CLIP, owner_channel_url=f"/channel/{direct}", owner_title="Confirmed", ownership="mine"),
                dict(clip_id=CLIP, owner_channel_id=direct, owner_thumbnail_path="confirmed.png"),
                dict(clip_id=CLIP, ownership="mine", owner_title="Unrelated", owner_thumbnail_path="unrelated.png"),
            ])
        self.assertEqual(summary["new_ids"], [])
        item = queries.clip_detail_data(self.db, CLIP)
        self.assertEqual((item["owner_channel_id"], item["owner_title"], item["owner_thumbnail_path"]),
                         (direct, "Confirmed", "confirmed.png"))
        self.assertEqual(queries.clip_detail_data(second, CLIP)["owner_channel_id"], OTHER)

    def test_batch_failure_rolls_back_owner_source_and_clip_together(self) -> None:
        with self.assertRaisesRegex(ValueError, "clip IDs"), self.db:
            core.save_discovered_clips(self.db, [
                dict(clip_id=CLIP, source_video_id="example0009", owner_channel_id=OTHER),
                dict(clip_id="UgkReject", source_video_id=CLIP),
            ])
        row = self.db.execute("SELECT source_video_id, owner_channel_id FROM clips").fetchone()
        self.assertEqual(tuple(row), (VIDEO, None))
        self.assertFalse(self.db.execute("SELECT 1 FROM channels WHERE channel_id=?", (OTHER,)).fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM videos WHERE video_id='example0009'").fetchone())
