"""Metadata and optional channel enrichment jobs."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any

from ..core import (
    channel_metadata_status,
    connect,
    cookie_auth_failure_status,
    DEFAULT_DISPLAY_TIMEZONE,
    enqueue_placeholder_recovery_item,
    fetch_channel_metadata,
    fetch_new_channel_metadata_if_needed,
    fetch_watch_metadata,
    history_upload_date_conflicts,
    load_cookie_opener,
    log_worker_event,
    metadata_queue_rows,
    placeholder_recovery_is_complete,
    record_cookie_auth_status,
    record_queue_rate_limit,
    record_youtube_access_failure,
    store_channel_metadata,
    store_video_metadata,
    useful_video_metadata,
    utc_now,
    video_metadata_channel_id,
    worker_queue_type_count,
    youtube_cookie_diagnostics,
    youtube_request_error_diagnostics,
    youtube_session_status,
    YouTubeAuthenticationError,
)
from ..network import ProxyUnavailableError
from ..plugins import PluginManager
from ..request_pacing import QueueRateLimitStop, stop_on_http_429
from ..worker_runs import WorkerRunRecorder

from .diagnostics import AuthenticationDiagnostics, log_history_date_conflicts
from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold


class MetadataWorker(_ThreadWorkerLifecycle):
    def __init__(
        self,
        *,
        archivarix_cookie_file: Path | None = None,
        diagnostics: AuthenticationDiagnostics | None = None,
    ) -> None:
        super().__init__()
        self._archivarix_cookie_file = archivarix_cookie_file
        self._diagnostics = diagnostics or AuthenticationDiagnostics()

    def start(
        self,
        db_path: Path,
        cookie_file: Path,
        thumb_dir: Path,
        delay: float,
        limit: int,
        force: bool,
        stale_days: int,
        record_summary: bool = True,
        queue_id: int = 0,
        proxy_url: str = "",
        timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
        plugin_manager: PluginManager | None = None,
    ) -> dict[str, Any]:
        return self._start_background(
            self._run,
            lambda run_id: (
                run_id,
                db_path,
                cookie_file,
                thumb_dir,
                delay,
                limit,
                force,
                stale_days,
                record_summary,
                queue_id,
                timezone_name,
                plugin_manager,
                proxy_url,
            ),
            started_message="Worker started",
            already_running_message="Worker already running",
            reset_blocked_reason=True,
        )

    def stop(self) -> dict[str, Any]:
        return self._request_stop(
            not_running_message="Worker is not running",
            requested_message="Stop requested",
        )

    @stop_on_http_429()
    def _run(
        self,
        run_id: str,
        db_path: Path,
        cookie_file: Path,
        thumb_dir: Path,
        delay: float,
        limit: int,
        force: bool,
        stale_days: int,
        record_summary: bool,
        target_queue_id: int = 0,
        timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
        plugin_manager: PluginManager | None = None,
        proxy_url: str = "",
    ) -> None:
        conn = connect(db_path)
        runs = WorkerRunRecorder(conn, "metadata")
        current_queue_id = 0
        current_subject_id = ""
        try:
            initial_total = 1 if target_queue_id else worker_queue_type_count(conn, "metadata")
            run_total = min(initial_total, limit) if limit else initial_total
            with conn:
                runs.start(
                    run_id,
                    message="Metadata worker started",
                    total=run_total,
                    delay_seconds=delay,
                    requested_limit=limit,
                    force=1 if force else 0,
                    stale_days=stale_days,
                )
                if record_summary:
                    log_worker_event(conn, run_id, "info", f"Queued {initial_total} metadata items")
                if not cookie_file.is_file():
                    record_cookie_auth_status(
                        conn,
                        "youtube",
                        "missing",
                        "YouTube cookie file is not configured.",
                    )

            processed = 0
            found = 0
            failed = 0
            while not self._stop.is_set() and (not limit or processed < limit):
                rows = metadata_queue_rows(conn, limit=1, queue_id=target_queue_id)
                if not rows:
                    break
                row = rows[0]
                if cookie_file.exists():
                    session_valid, session_message = youtube_session_status(
                        cookie_file,
                        verify_remote=False,
                        proxy_url=proxy_url,
                    )
                    if not session_valid:
                        authentication_error = f"Metadata worker stopped: {session_message}"
                        self._set_blocked_reason(authentication_error)
                        with conn:
                            record_cookie_auth_status(
                                conn,
                                "youtube",
                                cookie_auth_failure_status(session_message),
                                session_message,
                            )
                            runs.finish(
                                run_id,
                                status="error",
                                message=authentication_error,
                            )
                            log_worker_event(conn, run_id, "error", authentication_error)
                            log_worker_event(
                                conn,
                                run_id,
                                "debug",
                                f"YouTube cookie diagnostics: {youtube_cookie_diagnostics(cookie_file)}",
                            )
                        return
                opener = load_cookie_opener(cookie_file, proxy_url)
                row_queue_id = int(row["queue_id"])
                video_id = row["video_id"]
                metadata_source = row["metadata_source"]
                queued_channel_id = row["channel_id"]
                queued_channel_title = row["channel_title"]
                current_queue_id = row_queue_id
                current_subject_id = queued_channel_id if metadata_source == "channel" else video_id
                status = "ok"
                error = ""
                metadata: dict[str, Any] = {"video_id": video_id}
                channel_metadata: dict[str, Any] = {}
                channel_status = channel_error = ""
                placeholder_queue_message = ""
                auth_subject = current_subject_id
                try:
                    if metadata_source == "channel" and queued_channel_id:
                        metadata = fetch_channel_metadata(
                            opener,
                            queued_channel_id,
                            thumb_dir,
                            require_authenticated=cookie_file.exists(),
                            proxy_url=proxy_url,
                            archivarix_cookie_file=self._archivarix_cookie_file,
                        )
                        status = channel_metadata_status(metadata)
                    else:
                        metadata = fetch_watch_metadata(
                            opener,
                            video_id,
                            thumb_dir,
                            require_authenticated=cookie_file.exists(),
                        )
                        if not useful_video_metadata(metadata):
                            status = "no_metadata"
                        elif metadata_source != "channel" and not self._stop.is_set():
                            auth_subject = video_metadata_channel_id(metadata) or video_id
                            channel_metadata, channel_status, channel_error = fetch_new_channel_metadata_if_needed(
                                conn,
                                opener,
                                thumb_dir,
                                metadata,
                                require_authenticated=cookie_file.exists(),
                                proxy_url=proxy_url,
                                archivarix_cookie_file=self._archivarix_cookie_file,
                            )
                except YouTubeAuthenticationError as exc:
                    authentication_error = f"Metadata worker stopped: {exc}"
                    self._set_blocked_reason(authentication_error)
                    with conn:
                        record_youtube_access_failure(conn, exc)
                    debug_message = self._diagnostics.describe(exc, cookie_file, proxy_url)
                    with conn:
                        runs.finish(
                            run_id,
                            status="error",
                            message=authentication_error,
                        )
                        log_worker_event(conn, run_id, "error", authentication_error)
                        log_worker_event(conn, run_id, "debug", debug_message, auth_subject)
                    return
                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    status = "error"
                    operation = "channel metadata" if metadata_source == "channel" else "watch metadata"
                    error = youtube_request_error_diagnostics(exc, operation)
                now = utc_now()
                with conn:
                    if status != "error" and cookie_file.is_file():
                        record_cookie_auth_status(
                            conn,
                            "youtube",
                            "valid",
                            "Authenticated YouTube metadata request accepted.",
                            checked_at=now,
                        )
                    if channel_status:
                        store_channel_metadata(conn, channel_metadata, channel_status, channel_error, updated_at=now)
                    if metadata_source == "channel":
                        store_channel_metadata(conn, metadata, status, error, updated_at=now)
                    else:
                        store_video_metadata(conn, metadata, status, error, updated_at=now)
                        if plugin_manager is not None and status == "ok":
                            plugin_manager.enqueue_hook(
                                conn,
                                "video_scan",
                                {"video_id": [video_id]},
                                manual=bool(row["manual"]),
                            )
                        log_history_date_conflicts(
                            conn,
                            run_id,
                            history_upload_date_conflicts(conn, video_id, timezone_name),
                            worker_type="metadata",
                        )
                        if status == "no_metadata":
                            if placeholder_recovery_is_complete(conn, video_id):
                                placeholder_queue_message = "completed placeholder recovery already recorded"
                            else:
                                placeholder_was_queued = enqueue_placeholder_recovery_item(
                                    conn,
                                    video_id=video_id,
                                    current_title=row["current_title"] or "",
                                    source_key=row["source_key"] or "",
                                    playlist_count=int(row["playlist_count"] or 0),
                                    priority=int(row["priority"] or 0),
                                    updated_at=now,
                                )
                                placeholder_queue_message = (
                                    "placeholder recovery queued"
                                    if placeholder_was_queued
                                    else "placeholder recovery already queued"
                                )
                    processed += 1
                    channel_subject_id = (
                        str(metadata.get("channel_id") or "").strip()
                        or queued_channel_id
                        or video_id
                    )
                    channel_label = metadata.get("channel") or queued_channel_title or queued_channel_id or video_id
                    if status == "error":
                        failed += 1
                        subject_id = channel_subject_id if metadata_source == "channel" else video_id
                        log_worker_event(conn, run_id, f"{metadata_source} error", error, subject_id)
                    else:
                        found += 1
                        title = metadata.get("title") or video_id
                        if metadata_source == "channel":
                            log_worker_event(
                                conn,
                                run_id,
                                metadata_source,
                                f"{status}: {channel_label}",
                                channel_subject_id,
                            )
                        else:
                            message = (
                                f"no metadata from YouTube; {placeholder_queue_message}"
                                if status == "no_metadata" and placeholder_queue_message
                                else f"{status}: {title}"
                            )
                            log_worker_event(conn, run_id, metadata_source, message, video_id)
                            if channel_status:
                                discovered_channel_label = (
                                    channel_metadata.get("channel")
                                    or metadata.get("channel")
                                    or video_metadata_channel_id(metadata)
                                )
                                discovered_channel_id = (
                                    str(channel_metadata.get("channel_id") or "").strip()
                                    or video_metadata_channel_id(metadata)
                                    or discovered_channel_label
                                )
                                log_worker_event(
                                    conn,
                                    run_id,
                                    "channel",
                                    f"{channel_status}: {discovered_channel_label} (discovered via {title})",
                                    discovered_channel_id,
                                )
                    conn.execute("DELETE FROM worker_queue WHERE queue_id = ?", (row_queue_id,))
                    remaining = worker_queue_type_count(conn, "metadata")
                    runs.update(
                        run_id,
                        total=run_total,
                        processed=processed,
                        found=found,
                        failed=failed,
                        last_video_id=video_id,
                        message=(
                            f"Processed {processed} of {run_total}; "
                            f"{remaining} metadata jobs remain queued"
                        ),
                    )
                if delay and remaining:
                    self._stop.wait(delay)
            with conn:
                if self._stop.is_set():
                    runs.finish(run_id, status="stopped", message="Stop requested")
                    log_worker_event(conn, run_id, "warn", "Worker stopped by request")
                else:
                    runs.finish(run_id, status="complete", message=f"Completed {processed} items")
                    if record_summary:
                        log_worker_event(conn, run_id, "info", f"Worker complete: {processed} processed")
        except QueueRateLimitStop as exc:
            with conn:
                record_queue_rate_limit(conn, exc)
                runs.finish(run_id, status="stopped", message=str(exc))
        except ProxyUnavailableError as exc:
            with conn:
                proxy_message = record_proxy_hold(
                    conn,
                    self,
                    exc,
                    run_id=run_id,
                    queue_id=current_queue_id,
                )
                message = f"Metadata worker paused: {proxy_message}"
                runs.finish(
                    run_id,
                    status="blocked",
                    message=message,
                )
                log_worker_event(
                    conn,
                    run_id,
                    "proxy error",
                    message,
                    current_subject_id,
                )
        except Exception as exc:
            with conn:
                runs.finish(
                    run_id,
                    status="error",
                    message=str(exc),
                )
                log_worker_event(conn, run_id, "error", f"Worker crashed: {exc}")
        finally:
            conn.close()
