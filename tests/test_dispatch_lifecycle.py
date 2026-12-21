"""Queue arbitration and cleanup with real SQLite, bounded workers and no external requests."""

from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import Mock, patch

from tests.library_fixture import CLIP, VIDEO, create_library
from yt_library import core, workers
from yt_library.plugins import PluginTaskWorker
from yt_library.request_pacing import queue_rate_limit_stop
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config


class DispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = load_config(create_library(root / "amber"))
        self.config.update(dispatch_mode="throttle", youtube_max_in_flight=2)
        self.paths = LibraryPaths.from_config(self.config)
        self.db = self.paths.database
        self.conn = self.enterContext(closing(core.connect(self.db)))
        self.dispatcher = workers.WorkerQueueDispatcher()

    def enqueue(self, *kinds: str) -> None:
        with self.conn:
            for priority, kind in enumerate(kinds):
                self.conn.execute(
                    """INSERT INTO worker_queue(subject_key, worker_type, task_type, source_key, video_id,
                       priority, created_at, updated_at) VALUES(?, ?, 'fetch', 'fixture', ?, ?, ?, ?)""",
                    (f"{kind}:{priority}", kind, VIDEO, priority, core.utc_now(), core.utc_now()),
                )

    def run_queue(self, *selected: int) -> None:
        p = self.paths
        self.dispatcher._run(self.db, p.youtube_cookies, p.video_thumbnail_dir, "UTC",
                             p.archivarix_cookies, p.archivarix_thumbnail_dir, config=self.config,
                             target_queue_ids=frozenset(selected) if selected else None)

    def manager(self, service: str, limit: int = 1) -> Mock:
        manager = Mock()
        process = {"service": service, "maxInFlight": limit}
        manager.process_definitions.return_value = {("fixture", "fetch"): process}
        manager.process_definition.return_value = process
        self.dispatcher._plugin_manager = manager
        return manager

    def test_target_selection_distinguishes_empty_filters_and_unavailable_provider(self) -> None:
        self.enqueue("plugin", "metadata")
        d = self.dispatcher
        self.assertIsNone(d._next_row(self.db, included_queue_ids=frozenset()))
        self.assertEqual(d._next_row(self.db, ("plugin", "metadata"), plugin_process_keys=set())["queue_id"], 2)
        self.manager("local").process_definitions.return_value = {}
        self.run_queue(1)
        self.assertEqual([row["queue_id"] for row in core.worker_queue_rows(self.conn)], [1, 2])
        self.assertEqual(d.stats(2)["completed_count"], 0)

    def test_clip_completion_and_rejections_keep_the_right_rows_and_counts(self) -> None:
        self.enqueue("clip")
        for proxy, auth, completed in (("offline", "", 0), ("", "expired", 0), ("", "", 1)):
            with self.subTest(proxy=proxy, auth=auth), patch.object(workers.dispatcher, "ClipWorker") as factory:
                job = factory.return_value
                job.is_alive.side_effect = [True, False]
                job.proxy_block_reason.return_value = proxy
                job.blocked_reason.return_value = auth

                def start(db, cookie, row, **kwargs):
                    if completed:
                        with self.conn:
                            core.remove_worker_queue_entry(self.conn, row["queue_id"])
                    return {"started": True}

                job.start.side_effect = start
                self.run_queue()
                self.assertEqual(self.dispatcher.stats(1)["completed_count"], completed)
                self.assertEqual(core.worker_queue_count(self.conn), 1 - completed)
                job.start.assert_called_once()

    def test_retry_flags_clear_run_local_limits_and_refusal_logs_once(self) -> None:
        self.enqueue("placeholder")
        d = self.dispatcher
        with self.conn:
            core.set_external_service_block(self.conn, "archivarix", "rate_limited", "daily")
            core.set_external_service_block(self.conn, "proxy", "proxy_unavailable", "offline")
        d.allow_archivarix_retry()
        d.allow_proxy_retry()
        with patch.object(workers.PlaceholderRecoveryWorker, "start",
                          return_value={"blocked": True, "message": "still unavailable"}) as start:
            self.run_queue()
        start.assert_called_once()
        self.assertEqual(d._placeholder_block_reason, "still unavailable")
        self.assertFalse(d._archivarix_retry_requested.is_set() or d._proxy_retry_requested.is_set())
        self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_exclusive_rejection_backoff_and_proxy_block_keep_job(self) -> None:
        self.enqueue("history", "playlist")
        for index, cls in enumerate((workers.LiveHistoryWorker, workers.PlaylistScanWorker), 1):
            with (
                self.subTest(kind=cls.__name__),
                patch.object(cls, "start", return_value={"started": False}),
                patch.object(cls, "proxy_block_reason", return_value="offline"),
                patch.object(workers.dispatcher.time, "sleep") as wait,
            ):
                self.run_queue(index)
                wait.assert_called_once()
                self.assertEqual(core.worker_queue_count(self.conn), 2)
                self.assertEqual(self.dispatcher.stats(2)["completed_count"], 0)

    def test_recovery_reaps_proxy_and_quota_without_consuming_jobs(self) -> None:
        self.enqueue("placeholder")
        for reason in ("proxy_block_reason", "blocked_reason"):
            with self.subTest(reason=reason), patch.object(workers.dispatcher, "PlaceholderRecoveryWorker") as factory:
                job = factory.return_value
                job.start.return_value = {"started": True}
                job.is_alive.side_effect = [True, False]
                job.proxy_block_reason.return_value = ""
                getattr(job, reason).return_value = "retry later"
                self.run_queue()
                self.assertEqual(self.dispatcher.stats(1)["completed_count"], 0)
                self.assertEqual(core.worker_queue_count(self.conn), 1)
                job.start.assert_called_once()

    def test_queued_429_interrupts_only_this_run_and_keeps_the_clip(self) -> None:
        with self.conn:
            core.enqueue_clip_item(self.conn, clip_id=CLIP, manual=True)
        self.paths.youtube_cookies.touch()
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError("https://www.youtube.com", 429, "Limited", {}, None)
        with (
            patch.object(workers.clips, "load_cookie_opener", return_value=opener),
            patch.object(workers.clips, "youtube_session_status", return_value=core.SessionCheck("valid")),
        ):
            self.run_queue()
        self.assertTrue(self.dispatcher._stop.is_set())
        self.assertIsNone(queue_rate_limit_stop.get())
        self.assertFalse(core.external_service_block(self.conn, "youtube")["blocked"])
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertEqual(self.dispatcher.stats(1)["youtube_in_flight"], 0)
        opener.open.assert_called_once()

    def test_stop_after_selection_launches_nothing(self) -> None:
        self.enqueue("metadata")
        d = self.dispatcher
        select = d._next_row

        def stop_during_read(*args):
            row = select(*args)
            d._stop.set()
            return row

        with patch.object(d, "_next_row", side_effect=stop_during_read), patch.object(workers.dispatcher, "MetadataWorker") as job:
            self.run_queue()
        job.assert_not_called()
        self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_service_and_process_limits_apply_independently(self) -> None:
        self.enqueue("plugin", "plugin")
        d = self.dispatcher
        for service, limit in (("youtube", 2), ("archivarix", 2), ("local", 1)):
            with self.subTest(service=service), patch.object(workers.dispatcher, "PluginTaskWorker") as factory:
                self.manager(service, limit)
                d.update_dispatch_settings("throttle", 1, 1, 1)
                self.assertEqual(d.dispatch_settings()["effective_job_dispatch_delay_seconds"], 0)
                first, second = Mock(), Mock()
                first.is_alive.side_effect = [True, False]
                second.is_alive.return_value = False
                factory.side_effect = [first, second]
                expected = []

                def run(db, manager, row, **kwargs):
                    expected.append((row["queue_id"], d.stats(0)["plugin_in_flight"]))
                    with self.conn:
                        core.remove_worker_queue_entry(self.conn, row["queue_id"])
                    return {"started": True}

                first.start.side_effect = second.start.side_effect = run
                self.run_queue()
                self.assertEqual([count for _, count in expected], [0, 0])
                self.assertEqual(core.worker_queue_count(self.conn), 0)
            if service != "local":
                self.enqueue("plugin", "plugin")

    def test_exclusive_stop_waits_for_the_worker_to_exit(self) -> None:
        worker = Mock()
        worker.is_alive.side_effect = [True, True, False]
        with patch.object(self.dispatcher._stop, "wait", side_effect=[False, True]):
            self.dispatcher._wait_for_worker(worker)
        worker.stop.assert_called_once()
        self.assertEqual(worker.is_alive.call_count, 3)

    def test_refused_parallel_launch_leaves_rows_and_does_not_advance_progress(self) -> None:
        self.enqueue("clip", "placeholder", "metadata", "plugin")
        self.manager("youtube")
        for index, cls in enumerate((workers.ClipWorker, workers.PlaceholderRecoveryWorker,
                                     workers.MetadataWorker, PluginTaskWorker), 1):
            def refuse(*args, **kwargs):
                self.dispatcher._stop.set()
                return {"started": False}
            self.dispatcher._stop.clear()
            with self.subTest(kind=cls.__name__), patch.object(cls, "start", side_effect=refuse) as start:
                self.run_queue(index)
                start.assert_called_once()
                self.assertEqual(self.dispatcher.stats(4)["completed_count"], 0)
                self.assertEqual(core.worker_queue_count(self.conn), 4)

    def test_proxy_or_auth_refusal_stops_sibling_network_work(self) -> None:
        self.enqueue("clip", "clip")
        d = self.dispatcher
        d.update_dispatch_settings("throttle", 0, 2, 1)
        for reason in ("blocked_reason", "proxy_block_reason"):
            with self.subTest(cause=reason), patch.object(workers.dispatcher, "ClipWorker") as factory:
                busy, blocked = Mock(), Mock()
                busy.is_alive.side_effect = [True, True, False]
                blocked.is_alive.return_value = False
                busy.proxy_block_reason.return_value = blocked.proxy_block_reason.return_value = ""
                getattr(blocked, reason).return_value = "failed"
                getattr(busy, reason).return_value = "failed"
                factory.side_effect = [busy, blocked]
                self.run_queue()
                busy.stop.assert_called_once()
                self.assertEqual(core.worker_queue_count(self.conn), 2)

    def test_metadata_auth_rejection_pauses_youtube_but_allows_recovery(self) -> None:
        self.enqueue("metadata", "clip", "placeholder")
        with (
            patch.object(workers.dispatcher, "MetadataWorker") as metadata,
            patch.object(workers.dispatcher, "ClipWorker") as clip,
            patch.object(workers.dispatcher, "PlaceholderRecoveryWorker") as recovery,
        ):
            metadata.return_value.is_alive.return_value = False
            metadata.return_value.proxy_block_reason.return_value = ""
            metadata.return_value.blocked_reason.return_value = "auth required"
            recovery.return_value.start.return_value = {"started": True}
            recovery.return_value.is_alive.return_value = False
            recovery.return_value.proxy_block_reason.return_value = ""
            recovery.return_value.blocked_reason.return_value = "quota"
            self.run_queue()
            clip.assert_not_called()
            recovery.return_value.start.assert_called_once()
        self.assertEqual(core.worker_queue_count(self.conn), 3)
        self.assertEqual(self.dispatcher.stats(3)["completed_count"], 0)

    def test_dispatch_failure_drains_every_registered_pool_before_clearing(self) -> None:
        self.enqueue("metadata", "clip", "placeholder", "plugin")
        self.manager("local")
        d = self.dispatcher
        d.update_dispatch_settings("throttle", 0, 2, 1)
        jobs = [Mock() for _ in range(4)]
        for job in jobs:
            job.is_alive.side_effect = lambda j=job: not j.stop.called
        select = d._next_row

        def fail_after_launch(*args):
            if all(job.start.called for job in jobs):
                raise RuntimeError("planning failed")
            return select(*args)

        with (
            patch.object(d, "_next_row", side_effect=fail_after_launch),
            patch.object(workers.dispatcher, "MetadataWorker", return_value=jobs[0]),
            patch.object(workers.dispatcher, "ClipWorker", return_value=jobs[1]),
            patch.object(workers.dispatcher, "PlaceholderRecoveryWorker", return_value=jobs[2]),
            patch.object(workers.dispatcher, "PluginTaskWorker", return_value=jobs[3]),
            self.assertRaisesRegex(RuntimeError, "planning failed"),
        ):
            jobs[2].start.return_value = {"started": True}
            self.run_queue()
        for job in jobs:
            job.stop.assert_called_once()
        self.assertEqual(core.worker_queue_count(self.conn), 4)
        self.assertIsNone(queue_rate_limit_stop.get())
        for key in ("youtube_in_flight", "archivarix_in_flight", "plugin_in_flight"):
            self.assertEqual(d.stats(4)[key], 0)

    def test_anonymous_background_stop_does_not_publish_a_run_id(self) -> None:
        job = workers.lifecycle._ThreadWorkerLifecycle()
        job._start_background(
            job._stop.wait, lambda _: (3,), started_message="started",
            already_running_message="running", create_run_id=False,
        )
        try:
            self.assertEqual(job._request_stop(
                not_running_message="idle", requested_message="stop", include_run_id=False,
            ), {"stopping": True, "message": "stop"})
        finally:
            job._stop.set()
            job._thread.join(5)

    def test_duplicate_start_and_live_reprioritization(self) -> None:
        self.enqueue("clip", "clip", "clip")
        entered, release = threading.Event(), threading.Event()
        launched = []

        def consume(worker, run_id, db, cookie, row, *args):
            launched.append(row["queue_id"])
            entered.set()
            if release.wait(5):
                with closing(core.connect(db)) as conn, conn:
                    core.remove_worker_queue_entry(conn, row["queue_id"])

        self.config.update(youtube_max_in_flight=1)
        args = self.paths.worker_args(self.config)
        d = self.dispatcher
        with patch.object(workers.ClipWorker, "_run", consume):
            self.assertTrue(d.start(*args)["started"])
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(d.start(*args)["started"])
                self.assertEqual(launched, [1])
                with self.conn:
                    self.conn.execute("UPDATE worker_queue SET priority=-1 WHERE queue_id=3")
            finally:
                release.set()
                d.join(timeout=5)
        self.assertFalse(d.is_alive())
        self.assertEqual(launched, [1, 3, 2])
        self.assertEqual(core.worker_queue_count(self.conn), 0)

    def test_plugin_failure_is_recorded_before_following_work(self) -> None:
        self.enqueue("plugin", "plugin")
        manager = self.manager("local")
        manager.run_worker.side_effect = [
            RuntimeError("synthetic failure"),
            {"outcome": "ok", "processed": 1, "found": 1, "failed": 0, "skipped": 0, "message": "done"},
        ]
        self.run_queue()
        self.assertEqual([tuple(row) for row in self.conn.execute(
            "SELECT queue_id, status FROM plugin_worker_runs ORDER BY queue_id",
        )], [(1, "error"), (2, "complete")])
        self.assertEqual(core.worker_queue_count(self.conn), 0)

    def test_repeated_thumbnail_block_is_not_logged_twice(self) -> None:
        self.enqueue("placeholder")
        with self.conn:
            self.conn.execute("UPDATE worker_queue SET task_type='thumbnail'")
            core.set_external_service_block(self.conn, "archivarix", "rate_limited", "daily")

        def refuse(*args, **kwargs):
            self.dispatcher._stop.set()
            return {"blocked": True, "message": "daily"}

        with patch.object(workers.PlaceholderRecoveryWorker, "start", side_effect=refuse) as launch, \
                patch.object(workers.dispatcher, "log_worker_event") as log:
            self.run_queue()
        launch.assert_called_once()
        log.assert_not_called()
        self.assertEqual(core.worker_queue_count(self.conn), 1)

    def test_unknown_selected_type_drops_only_that_row(self) -> None:
        self.enqueue("future", "clip")
        with patch.object(self.dispatcher, "_next_row", side_effect=[
            {"worker_type": "future", "queue_id": 1}, None,
        ]):
            self.run_queue()
        self.assertEqual([row["queue_id"] for row in core.worker_queue_rows(self.conn)], [2])
        self.assertEqual(self.dispatcher.stats(1)["completed_count"], 1)

    def test_plugin_cancellation_persists_interruption_and_retries_same_task(self) -> None:
        self.enqueue("plugin")
        manager = self.manager("local")
        entered, release = threading.Event(), threading.Event()

        def callback(plugin, worker, task, runtime, *, process):
            self.assertEqual(process["service"], "local")
            entered.set()
            release.wait(5)
            return {"outcome": "ok", "processed": 1, "found": 1, "failed": 0, "skipped": 0, "message": ""}

        manager.run_worker.side_effect = callback
        args = (*self.paths.worker_args(self.config), manager)
        d = self.dispatcher
        self.assertTrue(d.start(*args)["started"])
        try:
            self.assertTrue(entered.wait(3))
            self.assertTrue(d.stop()["stopping"])
            self.assertTrue(manager.run_worker.call_args.args[-1].stop_requested())
        finally:
            release.set()
            d.join(timeout=5)
        self.assertFalse(d.is_alive())
        self.assertEqual(core.worker_queue_count(self.conn), 1)
        self.assertTrue(d.start(*args)["started"])
        d.join(timeout=5)
        self.assertFalse(d.is_alive())
        self.assertEqual(core.worker_queue_count(self.conn), 0)
        self.assertEqual([tuple(row) for row in self.conn.execute(
            "SELECT queue_id, status FROM plugin_worker_runs ORDER BY rowid",
        )], [(1, "interrupted"), (1, "complete")])
