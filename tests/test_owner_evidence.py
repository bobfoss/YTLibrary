"""Owner evidence used by discovery, metadata refresh and missing-item verification."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from tests.library_fixture import CHANNEL, PLAYLIST, VIDEO, create_library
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
