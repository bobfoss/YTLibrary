"""Per-library dispatch, arbitration and shutdown."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..config import (
    config_path,
    configured_archivarix_max_in_flight,
    configured_archivarix_request_timeout,
    configured_archivarix_retry_attempts,
    configured_archivarix_retry_backoff,
    configured_archivarix_stream_timeout,
    configured_dispatch_mode,
    configured_job_dispatch_delay,
    configured_proxy,
    configured_youtube_max_in_flight,
    effective_display_timezone,
)
from ..core import (
    clear_external_service_block,
    connect,
    external_service_block,
    log_worker_event,
    log_worker_queue_event,
    remove_worker_queue_entry,
    set_external_service_block,
    utc_now,
)
from ..network import probe_socks5_proxy, ProxyUnavailableError
from ..plugins import PluginManager, PluginTaskWorker
from ..queue_queries import worker_queue_count, worker_queue_order_sql, worker_queue_rows_by_id
from ..request_pacing import queue_rate_limit_stop

from .account import run_optional_account_sync
from .clips import ClipWorker
from .diagnostics import AuthenticationDiagnostics
from .history import LiveHistoryWorker
from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold
from .metadata import MetadataWorker
from .playlists import PlaylistScanWorker
from .recovery import PlaceholderRecoveryWorker


def _blocked_queue_start(
    blocked_by: Literal["maintenance", "youtube", "proxy"], message: str,
) -> dict[str, Any]:
    return {"started": False, "blocked": True, "blocked_by": blocked_by, "message": message}


@dataclass(frozen=True)
class _DispatchWorkers:
    """References only. Never enter a child worker while holding the dispatcher lock."""

    playlists: PlaylistScanWorker
    history: LiveHistoryWorker
    metadata: tuple[MetadataWorker, ...]
    others: tuple[ClipWorker | PlaceholderRecoveryWorker | PluginTaskWorker, ...]

    def request_stop(self) -> dict[str, Any]:
        metadata = {"stopping": False, "message": "Worker is not running"}
        for worker in self.metadata:
            result = worker.stop()
            if result.get("stopping"):
                metadata = result
        for worker in self.others:
            worker.stop()
        return {"metadata": metadata, "playlists": self.playlists.stop(), "history": self.history.stop()}

    def drain(self) -> None:
        self.request_stop()
        jobs = (self.playlists, self.history, *self.metadata, *self.others)
        while any(job.is_alive() for job in jobs):
            time.sleep(0.05)


class WorkerQueueDispatcher(_ThreadWorkerLifecycle):
    def __init__(self) -> None:
        super().__init__()
        # Serialize launch and stop requests. Workers never need this lock to finish.
        self._lifecycle_lock = threading.Lock()
        self._closed = False
        self.playlist_worker = PlaylistScanWorker()
        self._diagnostics = AuthenticationDiagnostics()
        self.history_worker = LiveHistoryWorker(diagnostics=self._diagnostics)
        self._placeholder_block_reason = ""
        self._started_at = ""
        self._started_monotonic = 0.0
        self._initial_count = 0
        self._completed_count = 0
        self._metadata_workers: dict[int, tuple[MetadataWorker, str]] = {}
        self._clip_workers: dict[int, tuple[ClipWorker, str]] = {}
        self._placeholder_workers: dict[int, tuple[PlaceholderRecoveryWorker, str]] = {}
        self._plugin_workers: dict[
            int, tuple[PluginTaskWorker, str, str, str]
        ] = {}
        self._plugin_manager: PluginManager | None = None
        self._archivarix_retry_requested = threading.Event()
        self._proxy_retry_requested = threading.Event()
        self._dispatch_mode = "delay"
        self._job_dispatch_delay = 0.0
        self._youtube_max_in_flight = 1
        self._archivarix_max_in_flight = 1
        self._dispatch_revision = 0

    def stats(self, remaining_count: int) -> dict[str, Any]:
        with self._lock:
            active = bool(self._thread and self._thread.is_alive())
            elapsed = max(0.0, time.monotonic() - self._started_monotonic) if active and self._started_monotonic else 0.0
            completed = self._completed_count
            initial = self._initial_count
            started_at = self._started_at if active else ""
            plugin_services = [
                service
                for _worker, service, _plugin_id, _worker_id in self._plugin_workers.values()
            ]
            youtube_in_flight = (
                len(self._metadata_workers)
                + len(self._clip_workers)
                + plugin_services.count("youtube")
            )
            archivarix_in_flight = len(self._placeholder_workers) + plugin_services.count(
                "archivarix"
            )
            plugin_in_flight = len(self._plugin_workers)
        remaining = max(0, int(remaining_count or 0))
        eta_seconds = 0.0
        if active and completed > 0:
            eta_seconds = max(0.0, (elapsed / completed) * remaining)
        return {
            "started_at": started_at,
            "elapsed_seconds": elapsed,
            "eta_seconds": eta_seconds,
            "eta_available": bool(active and completed > 0),
            "initial_count": initial,
            "completed_count": completed,
            "remaining_count": remaining,
            "youtube_in_flight": youtube_in_flight,
            "archivarix_in_flight": archivarix_in_flight,
            "plugin_in_flight": plugin_in_flight,
        }

    def start(
        self,
        db_path: Path,
        cookie_file: Path,
        thumb_dir: Path,
        config_data: dict[str, Any] | None = None,
        plugin_manager: PluginManager | None = None,
        queue_ids: Collection[int] | None = None,
        *,
        resume_holds: bool = False,
    ) -> dict[str, Any]:
        from ..plugin_installation import maintenance_pending

        config = config_data or {}
        if maintenance_pending():
            return _blocked_queue_start("maintenance", "Plugin maintenance is pausing queue dispatch")
        dispatch_mode = configured_dispatch_mode(config)
        job_dispatch_delay = configured_job_dispatch_delay(config)
        youtube_max_in_flight = configured_youtube_max_in_flight(config)
        archivarix_max_in_flight = configured_archivarix_max_in_flight(config)
        proxy_url = configured_proxy(config)

        conn = connect(db_path)
        try:
            hold = external_service_block(conn, "youtube")
            if hold["blocked"] and (not resume_holds or self.is_alive()):
                return _blocked_queue_start("youtube", hold["message"])
            proxy_block = external_service_block(conn, "proxy")
            if proxy_url or proxy_block["blocked"]:
                proxy_available, proxy_message = probe_socks5_proxy(proxy_url)
                with conn:
                    if proxy_available:
                        if proxy_block["blocked"]:
                            clear_external_service_block(conn, "proxy")
                            log_worker_queue_event(
                                conn,
                                "info",
                                "Proxy connectivity restored; worker queue hold cleared.",
                            )
                    else:
                        set_external_service_block(
                            conn,
                            "proxy",
                            "proxy_unavailable",
                            proxy_message,
                        )
                        log_worker_queue_event(
                            conn,
                            "error",
                            (
                                "Worker queue start blocked because the configured "
                                f"proxy is unavailable. {proxy_message}"
                            ),
                        )
                if not proxy_available:
                    return _blocked_queue_start("proxy", proxy_message)
            if hold["blocked"]:
                with conn:
                    clear_external_service_block(conn, "youtube")
                    log_worker_queue_event(conn, "info", "Manual queue start cleared the YouTube hold.")
        finally:
            conn.close()

        def prepare_run() -> None:
            self._started_at = utc_now()
            self._started_monotonic = time.monotonic()
            self._initial_count = 0
            self._completed_count = 0
            self._metadata_workers = {}
            self._clip_workers = {}
            self._placeholder_workers = {}
            self._plugin_workers = {}
            self._plugin_manager = plugin_manager
            self._archivarix_retry_requested.clear()
            self._proxy_retry_requested.clear()
            self._set_dispatch_settings_unlocked(
                dispatch_mode,
                job_dispatch_delay,
                youtube_max_in_flight,
                archivarix_max_in_flight,
            )

        with self._lifecycle_lock:
            if self._closed:
                return _blocked_queue_start("maintenance", "Worker queue is shutting down")
            return self._start_background(
                self._run,
                lambda _run_id: (
                    db_path,
                    cookie_file,
                    thumb_dir,
                    effective_display_timezone(config),
                    config_path(config, "archivarix_cookies"),
                    config_path(config, "archivarix_thumbnail_dir"),
                    configured_archivarix_request_timeout(config),
                    configured_archivarix_stream_timeout(config),
                    configured_archivarix_retry_attempts(config),
                    configured_archivarix_retry_backoff(config),
                    proxy_url,
                    dict(config),
                    (
                        frozenset(int(queue_id) for queue_id in queue_ids)
                        if queue_ids is not None
                        else None
                    ),
                ),
                started_message="Worker queue dispatcher started",
                already_running_message="Worker queue dispatcher already running",
                create_run_id=False,
                before_start=prepare_run,
            )

    def _workers_unlocked(self) -> _DispatchWorkers:
        return _DispatchWorkers(
            self.playlist_worker,
            self.history_worker,
            tuple(worker for worker, _ in self._metadata_workers.values()),
            tuple(job[0] for pool in (
                self._clip_workers, self._placeholder_workers, self._plugin_workers,
            ) for job in pool.values()),
        )

    def worker_status(self) -> dict[str, bool]:
        with self._lock:
            jobs = self._workers_unlocked()
        return {
            "metadataRunning": any(job.is_running() for job in jobs.metadata),
            "metadataStopping": any(job.is_stopping() for job in jobs.metadata),
            "playlistScanRunning": jobs.playlists.is_running(),
            "playlistScanStopping": jobs.playlists.is_stopping(),
            "liveHistoryRunning": jobs.history.is_running(),
            "liveHistoryStopping": jobs.history.is_stopping(),
        }

    def request_stop(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._request_queue_stop()

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
        self.stop()
        self.join()

    def _request_queue_stop(self) -> dict[str, Any]:
        with self._lock:
            thread = self._thread
            active = bool(thread and thread.is_alive())
            if active:
                self._stop.set()
            jobs = self._workers_unlocked()
        result = jobs.request_stop()
        running = active and thread.is_alive()
        result["dispatcher"] = {
            "stopping": running,
            "running": running,
            "message": (
                "Worker queue dispatcher stop requested" if active
                else "Worker queue dispatcher is not running"
            ),
        }
        return result

    def stop(self) -> dict[str, Any]:
        return self.request_stop()["dispatcher"]

    def join(self, timeout: float | None = None) -> None:
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _drain_workers(self) -> None:
        with self._lock:
            jobs = self._workers_unlocked()
        jobs.drain()
        with self._lock:
            self._metadata_workers.clear()
            self._clip_workers.clear()
            self._placeholder_workers.clear()
            self._plugin_workers.clear()

    def allow_archivarix_retry(self) -> None:
        self._placeholder_block_reason = ""
        self._archivarix_retry_requested.set()

    def allow_proxy_retry(self) -> None:
        self._proxy_retry_requested.set()

    def _set_dispatch_settings_unlocked(
        self,
        mode: str,
        job_delay_seconds: float,
        youtube_max_in_flight: int,
        archivarix_max_in_flight: int,
    ) -> None:
        self._dispatch_mode = "throttle" if mode == "throttle" else "delay"
        self._job_dispatch_delay = max(0.0, float(job_delay_seconds))
        self._youtube_max_in_flight = max(
            1,
            min(100, int(youtube_max_in_flight)),
        )
        self._archivarix_max_in_flight = max(
            1,
            min(20, int(archivarix_max_in_flight)),
        )
        self._dispatch_revision += 1

    def update_dispatch_settings(
        self,
        mode: str,
        job_delay_seconds: float,
        youtube_max_in_flight: int,
        archivarix_max_in_flight: int,
    ) -> dict[str, Any]:
        with self._lock:
            self._set_dispatch_settings_unlocked(
                mode,
                job_delay_seconds,
                youtube_max_in_flight,
                archivarix_max_in_flight,
            )
            return self._dispatch_settings_unlocked()

    def _dispatch_settings_unlocked(self) -> dict[str, Any]:
        effective_delay = (
            0.0 if self._dispatch_mode == "throttle" else self._job_dispatch_delay
        )
        return {
            "dispatch_mode": self._dispatch_mode,
            "job_dispatch_delay_seconds": self._job_dispatch_delay,
            "effective_job_dispatch_delay_seconds": effective_delay,
            "youtube_max_in_flight": self._youtube_max_in_flight,
            "archivarix_max_in_flight": self._archivarix_max_in_flight,
        }

    def dispatch_settings(self) -> dict[str, Any]:
        with self._lock:
            return self._dispatch_settings_unlocked()

    def _mark_initial_count(self, count: int) -> None:
        with self._lock:
            self._initial_count = max(0, int(count or 0))

    def _mark_completed(self, count: int = 1) -> None:
        with self._lock:
            self._completed_count += max(0, int(count or 0))

    def _metadata_run_processed(self, db_path: Path, run_id: str) -> int:
        conn = connect(db_path)
        try:
            row = conn.execute(
                "SELECT processed FROM metadata_worker_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return int(row["processed"] or 0) if row else 0
        finally:
            conn.close()

    def _wait_for_worker(self, worker: Any) -> None:
        while worker.is_alive():
            if self._stop.wait(0.5):
                worker.stop()
                time.sleep(0.05)

    def _next_row(
        self,
        db_path: Path,
        worker_types: tuple[str, ...] = (),
        excluded_queue_ids: set[int] | None = None,
        plugin_process_keys: set[tuple[str, str]] | None = None,
        included_queue_ids: frozenset[int] | None = None,
        placeholder_thumbnail_only: bool = False,
    ) -> dict[str, Any] | None:
        conn = connect(db_path)
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if worker_types:
                placeholders = ", ".join("?" for _ in worker_types)
                clauses.append(f"worker_type IN ({placeholders})")
                params.extend(worker_types)
            if included_queue_ids is not None:
                included = sorted(included_queue_ids)
                if not included:
                    return None
                placeholders = ", ".join("?" for _ in included)
                clauses.append(f"queue_id IN ({placeholders})")
                params.extend(included)
            if placeholder_thumbnail_only:
                clauses.append(
                    "(worker_type <> 'placeholder' OR task_type = 'thumbnail')"
                )
            if "plugin" in worker_types and plugin_process_keys is not None:
                allowed = sorted(plugin_process_keys)
                if allowed:
                    process_clauses = []
                    for plugin_id, worker_id in allowed:
                        process_clauses.append("(source_key = ? AND task_type = ?)")
                        params.extend((plugin_id, worker_id))
                    clauses.append(
                        "(worker_type <> 'plugin' OR ("
                        + " OR ".join(process_clauses)
                        + "))"
                    )
                else:
                    clauses.append("worker_type <> 'plugin'")
            excluded = sorted(excluded_queue_ids or set())
            if excluded:
                placeholders = ", ".join("?" for _ in excluded)
                clauses.append(f"queue_id NOT IN ({placeholders})")
                params.extend(excluded)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            row = conn.execute(
                f"""
                SELECT *
                FROM worker_queue
                {where}
                ORDER BY {worker_queue_order_sql()}
                LIMIT 1
                """,
                params,
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _drop_unknown_row(self, db_path: Path, row: dict[str, Any]) -> None:
        conn = connect(db_path)
        try:
            with conn:
                remove_worker_queue_entry(conn, int(row.get("queue_id") or 0))
        finally:
            conn.close()

    def _run(
        self,
        db_path: Path,
        cookie_file: Path,
        thumb_dir: Path,
        timezone_name: str,
        archivarix_cookie_file: Path,
        archivarix_thumb_dir: Path,
        archivarix_request_timeout: float = 15.0,
        archivarix_stream_timeout: float = 30.0,
        archivarix_retry_attempts: int = 3,
        archivarix_retry_backoff_seconds: float = 2.0,
        proxy_url: str = "",
        config: dict[str, Any] | None = None,
        target_queue_ids: frozenset[int] | None = None,
    ) -> None:
        plugin_manager = self._plugin_manager
        conn = connect(db_path)
        try:
            self._mark_initial_count(
                len(worker_queue_rows_by_id(conn, target_queue_ids))
                if target_queue_ids is not None
                else worker_queue_count(conn)
            )
        finally:
            conn.close()
        last_dispatch: float | None = None
        next_dispatch = time.monotonic()
        dispatch_revision = -1
        conn = connect(db_path)
        try:
            archivarix_block = external_service_block(conn, "archivarix")
            proxy_block = external_service_block(conn, "proxy")
        finally:
            conn.close()
        archivarix_blocked = bool(archivarix_block["blocked"])
        proxy_blocked = bool(proxy_block["blocked"])
        youtube_blocked = False
        deferred_queue_ids: set[int] = set()
        self._placeholder_block_reason = str(archivarix_block["message"])
        if proxy_blocked:
            conn = connect(db_path)
            try:
                with conn:
                    log_worker_queue_event(
                        conn,
                        "error",
                        (
                            "Worker queue start blocked because the configured proxy "
                            f"is unavailable. {proxy_block['message']}"
                        ),
                    )
            finally:
                conn.close()
        monitor = connect(db_path)
        rate_limit_token = queue_rate_limit_stop.set(self._stop.set)
        try:
            while not self._stop.is_set():
                if monitor.execute("SELECT 1 FROM external_service_blocks WHERE service='youtube'").fetchone():
                    self._stop.set()
                    break
                if self._archivarix_retry_requested.is_set():
                    self._archivarix_retry_requested.clear()
                    archivarix_blocked = False
                    self._placeholder_block_reason = ""
                if self._proxy_retry_requested.is_set():
                    self._proxy_retry_requested.clear()
                    proxy_blocked = False
                authentication_blocked = False
                detected_proxy_block = ""
                with self._lock:
                    metadata_workers = dict(self._metadata_workers)
                    clip_workers = dict(self._clip_workers)
                    placeholder_workers = dict(self._placeholder_workers)
                    plugin_workers = dict(self._plugin_workers)

                for queue_id, (worker, run_id) in metadata_workers.items():
                    if worker.is_alive():
                        continue
                    self._mark_completed(self._metadata_run_processed(db_path, run_id))
                    if worker.proxy_block_reason():
                        detected_proxy_block = worker.proxy_block_reason()
                    elif worker.blocked_reason():
                        authentication_blocked = True
                    with self._lock:
                        self._metadata_workers.pop(queue_id, None)

                for queue_id, (worker, _run_id) in clip_workers.items():
                    if worker.is_alive():
                        continue
                    if worker.proxy_block_reason():
                        detected_proxy_block = worker.proxy_block_reason()
                    elif worker.blocked_reason():
                        authentication_blocked = True
                    else:
                        self._mark_completed()
                    with self._lock:
                        self._clip_workers.pop(queue_id, None)

                for queue_id, (worker, _run_id) in placeholder_workers.items():
                    if worker.is_alive():
                        continue
                    proxy_reason = worker.proxy_block_reason()
                    reason = worker.blocked_reason()
                    if proxy_reason:
                        detected_proxy_block = proxy_reason
                    elif reason:
                        self._placeholder_block_reason = reason
                        archivarix_blocked = True
                    else:
                        self._mark_completed()
                    with self._lock:
                        self._placeholder_workers.pop(queue_id, None)

                for queue_id, (
                    worker,
                    _service,
                    _plugin_id,
                    _worker_id,
                ) in plugin_workers.items():
                    if worker.is_alive():
                        continue
                    self._mark_completed()
                    with self._lock:
                        self._plugin_workers.pop(queue_id, None)

                if authentication_blocked:
                    youtube_blocked = True
                    with self._lock:
                        active_metadata_workers = [
                            worker for worker, _run_id in self._metadata_workers.values()
                        ]
                        active_clip_workers = [
                            worker for worker, _run_id in self._clip_workers.values()
                        ]
                    for worker in [*active_metadata_workers, *active_clip_workers]:
                        worker.stop()
                if detected_proxy_block:
                    proxy_blocked = True
                    with self._lock:
                        active_network_workers = [
                            worker for worker, _run_id in self._metadata_workers.values()
                        ] + [
                            worker for worker, _run_id in self._clip_workers.values()
                        ] + [
                            worker for worker, _run_id in self._placeholder_workers.values()
                        ]
                    for worker in active_network_workers:
                        worker.stop()

                now = time.monotonic()
                with self._lock:
                    metadata_queue_ids = set(self._metadata_workers)
                    clip_queue_ids = set(self._clip_workers)
                    placeholder_queue_ids = set(self._placeholder_workers)
                    plugin_queue_ids = set(self._plugin_workers)
                    active_plugin_workers = list(self._plugin_workers.values())
                    current_mode = self._dispatch_mode
                    current_job_delay = self._job_dispatch_delay
                    youtube_max_in_flight = self._youtube_max_in_flight
                    archivarix_max_in_flight = self._archivarix_max_in_flight
                    current_dispatch_revision = self._dispatch_revision
                effective_job_delay = (
                    0.0 if current_mode == "throttle" else current_job_delay
                )
                if current_dispatch_revision != dispatch_revision:
                    next_dispatch = (
                        last_dispatch + effective_job_delay
                        if last_dispatch is not None
                        else now
                    )
                    dispatch_revision = current_dispatch_revision

                active_plugin_process_counts = Counter(
                    (plugin_id, worker_id)
                    for _worker, _service, plugin_id, worker_id in active_plugin_workers
                )
                plugin_youtube_in_flight = sum(
                    service == "youtube"
                    for _worker, service, _plugin_id, _worker_id in active_plugin_workers
                )
                plugin_archivarix_in_flight = sum(
                    service == "archivarix"
                    for _worker, service, _plugin_id, _worker_id in active_plugin_workers
                )
                process_definitions = (
                    plugin_manager.process_definitions() if plugin_manager is not None else {}
                )
                eligible_plugin_processes: set[tuple[str, str]] = set()
                for process_key, process in process_definitions.items():
                    if active_plugin_process_counts[process_key] >= int(
                        process["maxInFlight"]
                    ):
                        continue
                    service = str(process["service"])
                    if service == "youtube" and (
                        proxy_blocked
                        or youtube_blocked
                        or len(metadata_queue_ids) + len(clip_queue_ids) + plugin_youtube_in_flight
                        >= youtube_max_in_flight
                    ):
                        continue
                    if service == "archivarix" and (
                        proxy_blocked
                        or archivarix_blocked
                        or len(placeholder_queue_ids) + plugin_archivarix_in_flight
                        >= archivarix_max_in_flight
                    ):
                        continue
                    eligible_plugin_processes.add(process_key)

                eligible_worker_types: list[str] = []
                if (
                    not proxy_blocked
                    and not youtube_blocked
                    and len(metadata_queue_ids) + len(clip_queue_ids) + plugin_youtube_in_flight
                    < youtube_max_in_flight
                ):
                    eligible_worker_types.extend(("metadata", "clip"))
                if (
                    not proxy_blocked
                    and len(placeholder_queue_ids) + plugin_archivarix_in_flight
                    < archivarix_max_in_flight
                ):
                    eligible_worker_types.append("placeholder")
                if eligible_plugin_processes:
                    eligible_worker_types.append("plugin")
                has_active = bool(
                    metadata_queue_ids or clip_queue_ids or placeholder_queue_ids or plugin_queue_ids
                )
                if not proxy_blocked and not youtube_blocked:
                    eligible_worker_types.extend(("account", "playlist", "history"))
                if not eligible_worker_types:
                    if has_active:
                        self._stop.wait(0.05)
                        continue
                    return
                row = self._next_row(
                    db_path,
                    tuple(eligible_worker_types),
                    metadata_queue_ids
                    | clip_queue_ids
                    | placeholder_queue_ids
                    | plugin_queue_ids
                    | deferred_queue_ids,
                    eligible_plugin_processes,
                    target_queue_ids,
                    archivarix_blocked,
                )
                if not row:
                    if has_active:
                        self._stop.wait(0.05)
                        continue
                    return
                worker_type = row.get("worker_type") or ""
                if has_active and worker_type in {"account", "playlist", "history"}:
                    # Preserve the selected job's priority while active work drains.
                    self._stop.wait(0.05)
                    continue
                if now < next_dispatch:
                    self._stop.wait(
                        max(0.01, min(0.1, next_dispatch - time.monotonic()))
                    )
                    continue
                if self._stop.is_set():
                    break
                queue_id = int(row.get("queue_id") or 0)
                launched = False
                launched_at: float | None = None
                if worker_type == "metadata":
                    worker = MetadataWorker(
                        archivarix_cookie_file=archivarix_cookie_file, diagnostics=self._diagnostics,
                    )
                    result = worker.start(
                        db_path,
                        cookie_file,
                        thumb_dir,
                        delay=0.0,
                        limit=1,
                        force=False,
                        stale_days=30,
                        record_summary=False,
                        queue_id=queue_id,
                        proxy_url=proxy_url,
                        timezone_name=timezone_name,
                        plugin_manager=plugin_manager,
                    )
                    if result.get("started"):
                        with self._lock:
                            self._metadata_workers[queue_id] = (
                                worker,
                                str(result.get("run_id") or ""),
                            )
                        launched = True
                        launched_at = time.monotonic()
                elif worker_type == "clip":
                    worker = ClipWorker()
                    result = worker.start(
                        db_path,
                        cookie_file,
                        row,
                        proxy_url=proxy_url,
                        plugin_manager=plugin_manager,
                        video_thumb_dir=thumb_dir,
                    )
                    if result.get("started"):
                        with self._lock:
                            self._clip_workers[queue_id] = (
                                worker,
                                str(result.get("run_id") or ""),
                            )
                        launched = True
                        launched_at = time.monotonic()
                elif worker_type == "placeholder":
                    worker = PlaceholderRecoveryWorker()
                    result = worker.start(
                        db_path,
                        archivarix_cookie_file,
                        archivarix_thumb_dir,
                        queue_id=queue_id,
                        request_timeout=archivarix_request_timeout,
                        stream_timeout=archivarix_stream_timeout,
                        retry_attempts=archivarix_retry_attempts,
                        retry_backoff_seconds=archivarix_retry_backoff_seconds,
                        proxy_url=proxy_url,
                    )
                    if result.get("blocked"):
                        reason = str(result.get("message") or "unavailable")
                        conn = connect(db_path)
                        try:
                            with conn:
                                if reason != self._placeholder_block_reason:
                                    log_worker_event(
                                        conn,
                                        "",
                                        "placeholder warn",
                                        f"Automatic recovery skipped: {reason}",
                                        row.get("video_id") or "",
                                    )
                        finally:
                            conn.close()
                        self._placeholder_block_reason = reason
                        archivarix_blocked = True
                    elif result.get("started"):
                        self._placeholder_block_reason = ""
                        with self._lock:
                            self._placeholder_workers[queue_id] = (
                                worker,
                                str(result.get("run_id") or ""),
                            )
                        launched = True
                        launched_at = time.monotonic()
                elif worker_type == "playlist":
                    result = self.playlist_worker.start(
                        db_path,
                        cookie_file,
                        delay=0.0,
                        limit=1,
                        force=False,
                        record_summary=False,
                        queue_id=queue_id,
                        proxy_url=proxy_url,
                        timezone_name=timezone_name,
                        date_config=config,
                        video_thumb_dir=thumb_dir,
                        playlist_thumb_dir=(
                            config_path(config, "thumbnail_dir") if config and config.get("thumbnail_dir") else None
                        ),
                    )
                    launched = bool(result.get("started"))
                    if launched:
                        launched_at = time.monotonic()
                    if not result.get("started") and not self.playlist_worker.is_running():
                        time.sleep(0.5)
                    self._wait_for_worker(self.playlist_worker)
                    if self.playlist_worker.proxy_block_reason():
                        proxy_blocked = True
                    elif not self._stop.is_set():
                        self._mark_completed()
                elif worker_type == "history":
                    mode = "verify" if row.get("task_type") == "verify" else "recent"
                    result = self.history_worker.start(
                        db_path,
                        cookie_file,
                        mode=mode,
                        timezone_name=timezone_name,
                        proxy_url=proxy_url,
                    )
                    launched = bool(result.get("started"))
                    if launched:
                        launched_at = time.monotonic()
                    if not result.get("started") and not self.history_worker.is_running():
                        time.sleep(0.5)
                    self._wait_for_worker(self.history_worker)
                    if self.history_worker.proxy_block_reason():
                        proxy_blocked = True
                    elif not self._stop.is_set():
                        self._mark_completed()
                elif worker_type == "plugin":
                    plugin_id = str(row.get("source_key") or "")
                    worker_id = str(row.get("task_type") or "")
                    process = (
                        plugin_manager.process_definition(plugin_id, worker_id)
                        if plugin_manager is not None
                        else None
                    )
                    if process is None or plugin_manager is None:
                        self._drop_unknown_row(db_path, row)
                        self._mark_completed()
                    else:
                        worker = PluginTaskWorker()
                        result = worker.start(
                            db_path,
                            plugin_manager,
                            row,
                            cookie_file=cookie_file,
                            proxy_url=proxy_url,
                        )
                        if result.get("started"):
                            with self._lock:
                                self._plugin_workers[queue_id] = (
                                    worker,
                                    str(process["service"]),
                                    plugin_id,
                                    worker_id,
                                )
                            launched = True
                            launched_at = time.monotonic()
                elif worker_type == "account":
                    account_result = run_optional_account_sync(
                        db_path,
                        config or {},
                        timezone_name,
                        queue_id,
                    )
                    launched = True
                    launched_at = time.monotonic()
                    if account_result["completed"] and not self._stop.is_set():
                        self._mark_completed()
                    proxy_error = account_result.get("proxy_error")
                    if isinstance(proxy_error, ProxyUnavailableError):
                        deferred_queue_ids.add(queue_id)
                        conn = connect(db_path)
                        try:
                            with conn:
                                record_proxy_hold(
                                    conn,
                                    self,
                                    proxy_error,
                                    queue_id=queue_id,
                                )
                        finally:
                            conn.close()
                        proxy_blocked = True
                else:
                    self._drop_unknown_row(db_path, row)
                    self._mark_completed()
                if launched:
                    last_dispatch = launched_at or time.monotonic()
                    next_dispatch = last_dispatch + effective_job_delay
        finally:
            queue_rate_limit_stop.reset(rate_limit_token)
            monitor.close()
            self._drain_workers()
