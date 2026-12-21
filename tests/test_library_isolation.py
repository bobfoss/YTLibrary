"""Characterization across existing boundaries, without a profile registry or real accounts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.test_plugins import FakeEntryPoint, FakePlugin
from yt_library import annotations, core, plugin_installation, queries, server, workers
from yt_library.annotations import annotation_for_entity, save_entity_annotation
from yt_library.application.check_storage import storage_conflicts
from yt_library.application.paths import LibraryPaths
from yt_library.config import ConfigStore, config_path, load_config
from yt_library.database import connect
from yt_library.plugins import PluginManager
from yt_library.worker_runs import WorkerRunRecorder


class LibraryIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.amber = load_config(create_library(root / "first"))
        self.cobalt = load_config(create_library(root / "second", alternate=True))
        self.first = config_path(self.amber, "database")
        self.second = config_path(self.cobalt, "database")

    def test_fixture_refuses_existing_directory_and_never_reseeds(self) -> None:
        before = self.first.read_bytes()
        with self.assertRaises(FileExistsError):
            create_library(self.first.parent, alternate=True)
        self.assertEqual(self.first.read_bytes(), before)

    def test_missing_id_and_punctuation_do_not_match_other_notes(self) -> None:
        with closing(connect(self.first)) as conn:
            self.assertIsNone(annotation_for_entity(conn, "video", "absent"))
            with self.assertRaisesRegex(ValueError, "Unsupported annotation"):
                annotation_for_entity(conn, "missing-kind", VIDEO)
            unresolved = [{"position": 5, "video_id": None}]
            annotations.attach_annotations(conn, "video", unresolved)
            self.assertEqual((unresolved[0]["note"], unresolved[0]["tags"]), ("", []))
            self.assertEqual(annotations.annotation_search_matches(
                conn, "%", search_notes=True, search_tags=True, entity_kinds={"video"},
            ), {"video": set()})

    def test_configuration_credentials_and_assets_are_local_to_each_library(self) -> None:
        self.assertEqual(storage_conflicts([self.amber, self.cobalt]), [])
        for config in (self.amber, self.cobalt):
            root = Path(config["_config_path"]).parent
            for key in (
                "database", "takeout_dir", "youtube_cookies", "my_activity_cookies", "archivarix_cookies",
                "youtube_oauth_token", "youtube_oauth_client_secrets", "thumbnail_dir", "video_thumbnail_dir",
                "archivarix_thumbnail_dir", "plugin_data_directory",
            ):
                self.assertTrue(config_path(config, key).resolve().is_relative_to(root.resolve()), key)
            self.assertEqual(config["plugins"], {})
            self.assertEqual(config["update_frequency"], "off")
        ConfigStore(self.amber).update(lambda cfg: cfg["sort_preferences"].update(search="oldest"))
        self.assertEqual(load_config(self.amber["_config_path"])["sort_preferences"], {"search": "oldest"})
        self.assertEqual(load_config(self.cobalt["_config_path"]), self.cobalt)
        self.assertEqual(self.cobalt["sort_preferences"], {})

    def test_same_ids_keep_different_observations_in_parallel(self) -> None:
        def read(path: Path) -> tuple:
            with closing(connect(path)) as conn:
                video = queries.video_detail_data(conn, VIDEO)
                playlist = queries.playlist_detail_data(conn, PLAYLIST)
                members = queries.video_collection_data(conn, playlist_id=PLAYLIST)
                search = queries.omni_search_data(conn, "", result_kinds={"video"})
                occurrences = queries.history_search_data(conn, "")
                heatmap = queries.history_activity_data(conn)
                clip = queries.clip_detail_data(conn, CLIP)
                self.assertEqual(clip["source_video_id"], VIDEO)
                self.assertEqual(video["channel_id"], CHANNEL)
                self.assertEqual(video["recovered_status"], "DELETED_FULL_META")
                self.assertEqual((members["total"], members["distinctTotal"]), (5, 4))
                self.assertEqual(playlist["unavailable_count"], 2)
                self.assertEqual(search["total"], members["distinctTotal"])
                for category, expected in (("unavailable", 2), ("members_only", 1)):
                    self.assertEqual(members["counts"][category], expected)
                    self.assertEqual(search["metaCounts"]["videos"][category], expected)
                self.assertEqual(video["watch_count"], occurrences["totals"]["watch_rows"])
                self.assertEqual(sum(day["watch_count"] for day in heatmap["activity"]), video["watch_count"])
                return (video["availability_category"], video["reaction"], video["tags"],
                        video["watch_count"], video["watch_progress_percent"])

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(read, [self.first, self.second] * 2))
        self.assertEqual(results, [("public", "LIKE", ["Amber"], 2, 90),
                                   ("unlisted", "DISLIKE", ["Cobalt"], 1, 25)] * 2)

    def test_note_edit_and_full_text_index_are_independent(self) -> None:
        with closing(connect(self.first)) as a, closing(connect(self.second)) as b:
            for kind, identity in (("video", VIDEO), ("clip", CLIP), ("playlist", PLAYLIST), ("channel", CHANNEL)):
                with self.subTest(kind=kind):
                    before = annotation_for_entity(b, kind, identity)
                    save_entity_annotation(a, kind, identity, "Uniquephrase", ["Edited"])
                    self.assertEqual(annotation_for_entity(b, kind, identity), before)
                    for conn, count in ((a, 1), (b, 0)):
                        data = queries.omni_search_data(
                            conn, "Uniquephrase", result_kinds={kind}, search_fields={"notes"},
                        )
                        self.assertEqual(data["total"], count)
            for conn in (a, b):
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_identical_queue_and_run_keys_do_not_share_holds_or_recovery(self) -> None:
        for path in (self.first, self.second):
            with closing(connect(path)) as conn, conn:
                for _ in range(2):
                    core.enqueue_metadata_item(conn, video_id=VIDEO, manual=True)
                WorkerRunRecorder(conn, "metadata").start("same-run", message="working")
        with closing(connect(self.first)) as conn, conn:
            core.record_cookie_auth_status(conn, "youtube", "rejected")
            WorkerRunRecorder(conn, "metadata").interrupt_running()
        for path, blocked, state in ((self.first, True, "interrupted"), (self.second, False, "running")):
            status = core.admin_runtime_status(path)
            self.assertEqual(status["workerQueueCount"], 1)
            self.assertEqual(status["youtubeBlock"]["blocked"], blocked)
            with closing(connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT status FROM metadata_worker_runs").fetchone()[0], state)

    def test_plugin_callbacks_keep_the_database_and_configuration_they_started_with(self) -> None:
        contexts = []
        for config, path in ((self.amber, self.first), (self.cobalt, self.second)):
            plugin = FakePlugin()
            manager = PluginManager(
                {**config, "plugins": {plugin.plugin_id: {"enabled": True}}},
                db_path=path, entry_points=[FakeEntryPoint(lambda: plugin)],
            )
            self.addCleanup(manager.shutdown)
            contexts.append(plugin.context)
        for context, path, reaction, count in (
            (contexts[1], self.second, "DISLIKE", 1),
            (contexts[0], self.first, "LIKE", 2),
        ):
            self.assertEqual(context.resolve_path("plugin-data").resolve(), path.parent.resolve() / "plugin-data")
            self.assertEqual(context.library_videos([VIDEO])[0]["reaction"], reaction)
            snapshot = context.library_history_snapshot()
            self.assertTrue(snapshot["complete"])
            self.assertEqual(len(snapshot["rows"]), count)

    def test_failed_update_plan_rolls_back_before_dispatch(self) -> None:
        dispatcher = workers.WorkerQueueDispatcher()
        with (
            patch.object(server, "log_worker_queue_event", side_effect=RuntimeError("synthetic failure")),
            patch.object(dispatcher, "start") as start,
            self.assertRaisesRegex(RuntimeError, "synthetic failure"),
        ):
            server.enqueue_library_update(LibraryPaths.from_config(self.amber), self.amber, queue_dispatcher=dispatcher)
        start.assert_not_called()
        with closing(connect(self.first)) as conn:
            self.assertEqual(core.worker_queue_count(conn), 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM worker_queue_events").fetchone()[0], 0)

    def test_update_rebuild_and_initialize_keep_their_liked_playlist_policy(self) -> None:
        with closing(connect(self.first)) as conn, conn:
            conn.execute("INSERT INTO playlists(playlist_id, title) VALUES ('LL', 'Liked videos')")
            for plan in (core.enqueue_update_tasks, core.rebuild_library_queue, core.enqueue_initialization_tasks):
                with self.subTest(plan=plan.__name__):
                    plan(conn, self.amber)
                    count = conn.execute("SELECT count(*) FROM worker_queue WHERE playlist_id='LL'").fetchone()[0]
                    self.assertEqual(count, int(plan is core.enqueue_initialization_tasks))
                    self.assertEqual(conn.execute(
                        "SELECT count(*) FROM worker_queue WHERE playlist_id=?", (PLAYLIST,),
                    ).fetchone()[0], 1)

    def test_invalid_queue_plans_cannot_clear_existing_work(self) -> None:
        with closing(connect(self.first)) as conn, conn:
            core.enqueue_metadata_item(conn, video_id=VIDEO, manual=False)
            original = core.worker_queue_rows(conn)
            for option in ("playlist_selection", "metadata_selection"):
                plan = replace(core.REBUILD_QUEUE_PLAN, **{option: "invalid"})
                with self.assertRaisesRegex(ValueError, "Unsupported"):
                    core.enqueue_library_queue_plan(conn, plan)
                self.assertEqual(core.worker_queue_rows(conn), original)

    def test_missing_video_identity_and_partial_collaborators_do_not_create_phantom_rows(self) -> None:
        with closing(connect(self.first)) as conn, conn:
            self.assertEqual(core.upsert_video(conn, " ", channel_id="absent"), "")
            core.save_playlist_scan(conn, "PLpartial", [{"video_id": VIDEO}], "ok", "", {
                "owner_channel_id": CHANNEL, "collaborators_authoritative": True,
                "collaborators": [None, {"channel_id": "UCother"}],
            })
            self.assertEqual([row[0] for row in conn.execute(
                "SELECT channel_id FROM playlist_collaborators WHERE playlist_id='PLpartial'",
            )], ["UCother"])
            self.assertIsNone(conn.execute("SELECT 1 FROM channels WHERE channel_id='absent'").fetchone())

    def test_maintenance_prevents_dispatch_without_consuming_jobs(self) -> None:
        with closing(connect(self.first)) as conn, conn:
            core.enqueue_metadata_item(conn, video_id=VIDEO, manual=True)
        checkout = self.first.parent.parent
        plugin_installation.Installer(checkout).transition({"id": "b" * 32}, "prepared", "paused")
        with patch.object(plugin_installation, "ROOT", checkout), patch.object(workers.dispatcher.threading, "Thread") as thread:
            for config in (self.amber, self.cobalt):
                paths = LibraryPaths.from_config(config)
                result = workers.WorkerQueueDispatcher().start(*paths.worker_args(config))
                self.assertFalse(result["started"])
                self.assertEqual(result["blocked_by"], "maintenance")
            thread.assert_not_called()
        self.assertEqual(core.admin_runtime_status(self.first)["workerQueueCount"], 1)


class DispatcherLifecycleTests(unittest.TestCase):
    def test_active_stop_signals_every_owned_family_without_stopping_another_pool(self) -> None:
        dispatcher = workers.WorkerQueueDispatcher()
        other = workers.WorkerQueueDispatcher()
        self.assertFalse(dispatcher.stop()["stopping"])
        dispatcher._thread = Mock()
        dispatcher._thread.is_alive.return_value = True
        dispatcher._started_monotonic = 10.0
        dispatcher._completed_count = 2
        jobs = [Mock() for _ in range(5)]
        dispatcher._metadata_workers[1] = (jobs[0], "metadata")
        dispatcher._clip_workers[2] = (jobs[1], "clip")
        dispatcher._placeholder_workers[3] = (jobs[2], "recovery")
        dispatcher._plugin_workers[4] = (jobs[3], "youtube", "example", "video")
        dispatcher._plugin_workers[5] = (jobs[4], "archivarix", "example", "archive")
        other._metadata_workers[1] = (Mock(), "metadata")
        with patch.object(workers.dispatcher.time, "monotonic", return_value=20):
            stats = dispatcher.stats(3)
        self.assertEqual((stats["youtube_in_flight"], stats["archivarix_in_flight"], stats["plugin_in_flight"]),
                         (3, 2, 2))
        self.assertEqual(stats["eta_seconds"], 15)
        self.assertTrue(dispatcher.stop()["stopping"])
        for job in jobs:
            job.stop.assert_called_once_with()
        other._metadata_workers[1][0].stop.assert_not_called()
        self.assertFalse(other._stop.is_set())
