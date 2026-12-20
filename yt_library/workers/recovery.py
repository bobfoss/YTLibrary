"""Archive recovery and bounded retry handling."""

from __future__ import annotations

import json
import math
import random
import sqlite3
import urllib.error
from pathlib import Path
from typing import Any

from ..core import (
    archivarix_session_status,
    archivarix_timeout_error,
    connect,
    cookie_auth_failure_status,
    load_cookie_opener,
    log_placeholder_recovery_event,
    placeholder_worker_queue_rows,
    rebuild_playlist_reconciliation,
    record_cookie_auth_status,
    record_queue_rate_limit,
    recover_archivarix_video,
    save_video_recovery,
    set_external_service_block,
    utc_now,
    worker_queue_payload,
)
from ..network import ProxyUnavailableError
from ..request_pacing import QueueRateLimitStop, stop_on_http_429
from ..worker_runs import WorkerRunRecorder

from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold


def archivarix_retry_delay(base_seconds: float, retry_number: int) -> float:
    cap = min(30.0, max(0.0, base_seconds) * (2 ** max(0, retry_number - 1)))
    return random.uniform(cap / 2, cap) if cap else 0.0


def placeholder_recovery_options(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    values = dict(row)
    task_type = str(values.get("task_type") or "recover")
    payload = worker_queue_payload(values)
    refresh_metadata = payload.get("refresh_metadata")
    no_api = payload.get("no_api")
    try:
        delay_seconds = float(payload.get("delay_seconds", 0.0))
    except (TypeError, ValueError):
        delay_seconds = 0.0
    return {
        "refresh_metadata": (
            refresh_metadata if isinstance(refresh_metadata, bool) else True
        ),
        "no_api": task_type == "thumbnail" or (
            no_api if isinstance(no_api, bool) else False
        ),
        "delay_seconds": (
            max(0.0, delay_seconds) if math.isfinite(delay_seconds) else 0.0
        ),
        "cookie_file": str(payload.get("cookie_file") or ""),
        "thumbnail_dir": str(payload.get("thumbnail_dir") or ""),
    }


class PlaceholderRecoveryWorker(_ThreadWorkerLifecycle):
    def start(
        self,
        db_path: Path,
        archivarix_cookie_file: Path,
        thumb_dir: Path,
        queue_id: int = 0,
        request_timeout: float = 15.0,
        stream_timeout: float = 30.0,
        retry_attempts: int = 3,
        retry_backoff_seconds: float = 2.0,
        proxy_url: str = "",
    ) -> dict[str, Any]:
        return self._start_background(
            self._run,
            lambda run_id: (
                run_id,
                db_path,
                archivarix_cookie_file,
                thumb_dir,
                queue_id,
                request_timeout,
                stream_timeout,
                retry_attempts,
                retry_backoff_seconds,
                proxy_url,
            ),
            started_message="Placeholder recovery started",
            already_running_message="Placeholder recovery already running",
            reset_blocked_reason=True,
        )

    def stop(self) -> dict[str, Any]:
        return self._request_stop(
            not_running_message="Placeholder recovery is not running",
            requested_message="Placeholder recovery stop requested",
        )

    @stop_on_http_429()
    def _run(
        self,
        run_id: str,
        db_path: Path,
        archivarix_cookie_file: Path,
        thumb_dir: Path,
        queue_id: int = 0,
        request_timeout: float = 15.0,
        stream_timeout: float = 30.0,
        retry_attempts: int = 3,
        retry_backoff_seconds: float = 2.0,
        proxy_url: str = "",
    ) -> None:
        conn = connect(db_path)
        runs = WorkerRunRecorder(conn, "placeholder")
        video_id = ""
        try:
            with conn:
                runs.start(
                    run_id,
                    message="Placeholder recovery started",
                    total=1,
                    queue_id=queue_id,
                )
            rows = placeholder_worker_queue_rows(conn, limit=1, queue_id=queue_id)
            if not rows:
                with conn:
                    runs.update(run_id, total=0)
                    runs.finish(
                        run_id,
                        status="complete",
                        message="No placeholder recovery item queued",
                    )
                    log_placeholder_recovery_event(
                        conn,
                        run_id,
                        "info",
                        "No placeholder recovery item queued",
                    )
                return
            row = rows[0]
            recovery_options = placeholder_recovery_options(row)
            if recovery_options["cookie_file"]:
                archivarix_cookie_file = Path(recovery_options["cookie_file"])
            if recovery_options["thumbnail_dir"]:
                thumb_dir = Path(recovery_options["thumbnail_dir"])
            queue_id = int(row["queue_id"] or 0)
            playlist_id = row["playlist_id"] or ""
            video_id = row["video_id"]
            title = row["current_title"] or video_id
            with conn:
                runs.update(
                    run_id,
                    queue_id=queue_id,
                    video_id=video_id,
                    playlist_id=playlist_id,
                )
            if self._stop.is_set():
                with conn:
                    runs.finish(run_id, status="stopped", message="Stop requested")
                    log_placeholder_recovery_event(conn, run_id, "warn", "Stop requested", video_id)
                return
            session_valid, session_message = (
                (True, "")
                if recovery_options["no_api"]
                else archivarix_session_status(archivarix_cookie_file)
            )
            if not session_valid:
                self._set_blocked_reason(session_message)
                with conn:
                    record_cookie_auth_status(
                        conn,
                        "archivarix",
                        cookie_auth_failure_status(session_message),
                        session_message,
                    )
                    set_external_service_block(
                        conn,
                        "archivarix",
                        "authentication_error",
                        session_message,
                        run_id=run_id,
                        queue_id=queue_id,
                    )
                    runs.finish(
                        run_id,
                        status="blocked",
                        message=session_message,
                        recovery_status="authentication_error",
                        failed=1,
                    )
                    log_placeholder_recovery_event(conn, run_id, "warn", session_message, video_id)
                return
            archivarix_opener = load_cookie_opener(archivarix_cookie_file, proxy_url)
            status = "not_found"
            error = ""
            video: dict[str, Any] | None = None
            thumbnail_url = ""
            thumbnail_path = ""
            attempts = (
                1 if recovery_options["no_api"] else max(1, int(retry_attempts))
            )
            attempt = 0
            while True:
                attempt += 1
                with conn:
                    runs.update(
                        run_id,
                        request_started_at=utc_now(),
                        increments={"request_count": 1},
                    )
                try:
                    video, thumbnail_url, thumbnail_path, status, error = recover_archivarix_video(
                        video_id,
                        thumb_dir,
                        archivarix_opener,
                        refresh_metadata=recovery_options["refresh_metadata"],
                        no_api=recovery_options["no_api"],
                        delay=recovery_options["delay_seconds"],
                        channel_cache={},
                        stop_event=self._stop,
                        request_timeout=request_timeout,
                        stream_timeout=stream_timeout,
                        thumbnail_timeout=request_timeout,
                        channel_thumbnail_timeout=stream_timeout,
                    )
                except ProxyUnavailableError as exc:
                    with conn:
                        proxy_message = record_proxy_hold(
                            conn,
                            self,
                            exc,
                            run_id=run_id,
                            queue_id=queue_id,
                        )
                        message = f"Placeholder recovery paused: {proxy_message}"
                        runs.finish(
                            run_id,
                            status="blocked",
                            message=message,
                            recovery_status="proxy_unavailable",
                            failed=1,
                        )
                        log_placeholder_recovery_event(
                            conn,
                            run_id,
                            "proxy error",
                            message,
                            video_id,
                        )
                    return
                except (
                    urllib.error.HTTPError,
                    urllib.error.URLError,
                    TimeoutError,
                    json.JSONDecodeError,
                    OSError,
                ) as exc:
                    status = "timeout" if archivarix_timeout_error(exc) else "error"
                    error = str(exc)
                if self._stop.is_set():
                    with conn:
                        runs.finish(
                            run_id,
                            status="stopped",
                            message="Stop requested",
                            recovery_status=status,
                        )
                        log_placeholder_recovery_event(conn, run_id, "warn", "Stop requested", video_id)
                    return
                if status != "timeout" or attempt >= attempts:
                    break
                delay = archivarix_retry_delay(retry_backoff_seconds, attempt)
                with conn:
                    log_placeholder_recovery_event(
                        conn,
                        run_id,
                        "warn",
                        (
                            f"Archivarix timeout on attempt {attempt}/{attempts}; "
                            f"retrying in {delay:.1f} seconds: {error or 'request timed out'}"
                        ),
                        video_id,
                    )
                if self._stop.wait(delay):
                    with conn:
                        runs.finish(
                            run_id,
                            status="stopped",
                            message="Stop requested",
                            recovery_status="timeout",
                        )
                        log_placeholder_recovery_event(conn, run_id, "warn", "Stop requested", video_id)
                    return

            with conn:
                save_video_recovery(
                    conn,
                    video_id,
                    video,
                    status,
                    error,
                    thumbnail_url,
                    thumbnail_path,
                )
                title = (video or {}).get("title") or title
                if (
                    not recovery_options["no_api"]
                    and status in {"found", "thumbnail_only", "not_found", "rate_limited"}
                ):
                    record_cookie_auth_status(
                        conn,
                        "archivarix",
                        "valid",
                        "Archivarix accepted the authenticated request.",
                    )
                if status == "rate_limited":
                    message = error or "Archivarix daily search limit reached"
                    self._set_blocked_reason(message)
                    set_external_service_block(
                        conn,
                        "archivarix",
                        "rate_limited",
                        message,
                        run_id=run_id,
                        queue_id=queue_id,
                    )
                    runs.finish(
                        run_id,
                        status="blocked",
                        message=message,
                        recovery_status=status,
                        processed=1,
                        failed=1,
                    )
                    log_placeholder_recovery_event(conn, run_id, "warn", message, video_id)
                    return
                if status in {"timeout", "error"}:
                    if recovery_options["no_api"]:
                        message = (
                            "Direct thumbnail recovery failed: "
                            f"{error or status}"
                        )
                        if queue_id:
                            conn.execute(
                                "DELETE FROM worker_queue WHERE queue_id = ?",
                                (queue_id,),
                            )
                        rebuild_playlist_reconciliation(conn, playlist_id)
                        runs.finish(
                            run_id,
                            status="complete",
                            message=message,
                            recovery_status=status,
                            processed=1,
                            failed=1,
                        )
                        log_placeholder_recovery_event(
                            conn,
                            run_id,
                            "error",
                            message,
                            video_id,
                        )
                        return
                    if status == "timeout":
                        message = (
                            f"Archivarix timed out after {attempts} attempts; "
                            f"queue item retained: {error or 'request timed out'}"
                        )
                        reason_code = "timeout"
                        level = "warn"
                    else:
                        message = f"Archivarix request failed; queue item retained: {error or status}"
                        reason_code = "request_error"
                        level = "error"
                    self._set_blocked_reason(message)
                    set_external_service_block(
                        conn,
                        "archivarix",
                        reason_code,
                        message,
                        run_id=run_id,
                        queue_id=queue_id,
                    )
                    runs.finish(
                        run_id,
                        status="blocked",
                        message=message,
                        recovery_status=status,
                        processed=1,
                        failed=1,
                    )
                    log_placeholder_recovery_event(conn, run_id, level, message, video_id)
                    return
                if status == "found":
                    level = "found"
                    message = str((video or {}).get("status") or "found").strip()
                elif status == "thumbnail_only":
                    level = "thumbnail"
                    message = f"thumbnail only: {title}"
                elif status == "thumbnail_missing":
                    level = "thumbnail"
                    message = "No direct thumbnail found"
                elif status == "not_found":
                    level = "not found"
                    message = "not found"
                if queue_id:
                    conn.execute("DELETE FROM worker_queue WHERE queue_id = ?", (queue_id,))
                rebuild_playlist_reconciliation(conn, playlist_id)
                runs.finish(
                    run_id,
                    status="complete",
                    message=message,
                    recovery_status=status,
                    processed=1,
                    found=1 if status in {"found", "thumbnail_only"} else 0,
                    failed=1 if status == "error" else 0,
                )
                log_placeholder_recovery_event(conn, run_id, level, message, video_id)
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
                    queue_id=queue_id,
                )
                message = f"Placeholder recovery paused: {proxy_message}"
                runs.finish(
                    run_id,
                    status="blocked",
                    message=message,
                    recovery_status="proxy_unavailable",
                    failed=1,
                )
                log_placeholder_recovery_event(
                    conn,
                    run_id,
                    "proxy error",
                    message,
                    video_id,
                )
        except Exception as exc:
            with conn:
                runs.finish(
                    run_id,
                    status="error",
                    message=str(exc),
                    recovery_status="error",
                    failed=1,
                )
                log_placeholder_recovery_event(conn, run_id, "error", f"Worker crashed: {exc}", video_id)
        finally:
            conn.close()
