"""Batched watch history synchronization."""

from __future__ import annotations

import json
import urllib.error
from collections import Counter
from pathlib import Path
from typing import Any

from ..core import (
    connect,
    enqueue_new_history_metadata_targets,
    FeedStopped,
    fetch_youtube_history_web,
    HISTORY_BATCH_DELAY_SECONDS,
    HISTORY_BATCH_SIZE,
    HistoryDayOverlapTracker,
    HistoryOccurrenceKey,
    HistoryOccurrenceSnapshot,
    log_live_history_event,
    RECENT_HISTORY_BATCH_SIZE,
    RECENT_HISTORY_OVERLAP_DAYS,
    record_cookie_auth_status,
    record_queue_rate_limit,
    record_youtube_access_failure,
    save_youtube_history_events,
    synchronize_youtube_history_order,
    youtube_cookie_diagnostics,
    youtube_history_day_counts,
    youtube_history_occurrence_snapshot,
    youtube_history_order_shift,
    youtube_request_error_diagnostics,
    youtube_takeout_match_count,
    YouTubeAuthenticationError,
)
from ..history_reconciliation import rebuild_history_reconciliation
from ..network import ProxyUnavailableError
from ..request_pacing import QueueRateLimitStop, stop_on_http_429
from ..time_utils import DEFAULT_DISPLAY_TIMEZONE
from ..worker_runs import WorkerRunRecorder

from .diagnostics import AuthenticationDiagnostics, log_history_date_conflicts
from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold


class LiveHistoryWorker(_ThreadWorkerLifecycle):
    def __init__(self, *, diagnostics: AuthenticationDiagnostics | None = None) -> None:
        super().__init__()
        self._diagnostics = diagnostics or AuthenticationDiagnostics()

    def start(
        self,
        db_path: Path,
        cookie_file: Path,
        mode: str,
        timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
        proxy_url: str = "",
    ) -> dict[str, Any]:
        label = "Verify history" if mode == "verify" else "History fetch"
        return self._start_background(
            self._run,
            lambda run_id: (
                run_id,
                db_path,
                cookie_file,
                mode,
                timezone_name,
                proxy_url,
            ),
            started_message=f"{label} started",
            already_running_message="History fetch already running",
        )

    def stop(self) -> dict[str, Any]:
        return self._request_stop(
            not_running_message="History fetch is not running",
            requested_message="History fetch stop requested",
        )

    @stop_on_http_429()
    def _run(
        self,
        run_id: str,
        db_path: Path,
        cookie_file: Path,
        mode: str,
        timezone_name: str,
        proxy_url: str = "",
    ) -> None:
        conn = connect(db_path)
        runs = WorkerRunRecorder(conn, "history")
        mode = "verify" if mode == "verify" else "recent"
        label = "Verify history" if mode == "verify" else "History fetch"
        batch_size = HISTORY_BATCH_SIZE if mode == "verify" else RECENT_HISTORY_BATCH_SIZE
        occurrence_snapshot: HistoryOccurrenceSnapshot = {}
        seen_occurrences: Counter[HistoryOccurrenceKey] = Counter()
        assigned_event_ids: set[str] = set()
        assignments: list[dict[str, Any]] = []
        overlap_tracker: HistoryDayOverlapTracker | None = None
        processed = 0
        inserted_total = 0
        skipped_total = 0
        takeout_matches_total = 0
        metadata_queued_ids: set[str] = set()
        queue_row = conn.execute(
            """
            SELECT queue_id
            FROM worker_queue
            WHERE worker_type = 'history' AND task_type = ?
            ORDER BY priority, queue_id
            LIMIT 1
            """,
            (mode,),
        ).fetchone()
        current_queue_id = int(queue_row["queue_id"] or 0) if queue_row else 0
        try:
            occurrence_snapshot = youtube_history_occurrence_snapshot(conn)
            overlap_tracker = (
                HistoryDayOverlapTracker(youtube_history_day_counts(occurrence_snapshot))
                if mode == "recent"
                else None
            )
            with conn:
                runs.start(
                    run_id,
                    message=f"{label} started",
                    delay_seconds=HISTORY_BATCH_DELAY_SECONDS,
                    requested_limit=batch_size,
                )
                log_live_history_event(conn, run_id, "info", f"{label} started with {batch_size} per batch")
                if not cookie_file.is_file():
                    record_cookie_auth_status(
                        conn,
                        "youtube",
                        "missing",
                        "YouTube cookie file is not configured.",
                    )

            if self._stop.is_set():
                with conn:
                    runs.finish(
                        run_id,
                        status="stopped",
                        message="Stopped before fetch",
                    )
                    log_live_history_event(conn, run_id, "warn", "History fetch stopped before fetch")
                return

            start = 1
            last_video_id = ""
            final_message = ""
            completion_reason = ""
            while not self._stop.is_set():
                end = start + batch_size - 1
                try:
                    rows = fetch_youtube_history_web(
                        cookie_file,
                        limit=batch_size,
                        start=start,
                        timezone_name=timezone_name,
                        proxy_url=proxy_url,
                        stop_event=self._stop,
                    )
                except FeedStopped:
                    break
                if self._stop.is_set():
                    break
                seen = len(rows)
                overlap_reached = overlap_tracker.add_rows(rows) if overlap_tracker else False
                if overlap_tracker and seen < batch_size:
                    overlap_reached = overlap_tracker.finish()
                with conn:
                    if cookie_file.is_file():
                        record_cookie_auth_status(
                            conn,
                            "youtube",
                            "valid",
                            "Authenticated YouTube history request accepted.",
                        )
                    save_stats = save_youtube_history_events(
                        conn,
                        rows,
                        start,
                        occurrence_snapshot,
                        seen_occurrences,
                        timezone_name,
                    )
                    log_history_date_conflicts(
                        conn,
                        run_id,
                        save_stats["date_conflicts"],
                        worker_type="history",
                    )
                    for guard in save_stats["progress_guards"]:
                        log_live_history_event(
                            conn,
                            run_id,
                            "info",
                            (
                                f"watch percentage: {guard['reported']}% reported by YouTube; "
                                f"{guard['retained']}% retained"
                            ),
                            guard["video_id"],
                        )
                    processed += seen
                    inserted_total += save_stats["new"]
                    skipped_total += save_stats["existing"]
                    assignments.extend(save_stats["assignments"])
                    assigned_event_ids.update(
                        assignment["event_id"] for assignment in save_stats["assignments"]
                    )
                    matching_days = (
                        set(overlap_tracker.confirmed_days)
                        if overlap_tracker and overlap_reached
                        else None
                    )
                    shift = youtube_history_order_shift(
                        assignments,
                        matching_days=matching_days,
                        fallback=inserted_total,
                    )
                    complete_scan = seen < batch_size and bool(processed)
                    synchronize_youtube_history_order(
                        conn,
                        occurrence_snapshot,
                        assigned_event_ids,
                        processed=processed,
                        shift=shift,
                        final=complete_scan or overlap_reached,
                        complete_scan=complete_scan,
                    )
                    rebuild_history_reconciliation(conn, timezone_name)
                    batch_metadata_ids = enqueue_new_history_metadata_targets(
                        conn,
                        save_stats["assignments"],
                        excluded_video_ids=metadata_queued_ids,
                    )
                    metadata_queued_ids.update(batch_metadata_ids)
                    batch_takeout_matches = youtube_takeout_match_count(conn, start, seen)
                    takeout_matches_total += batch_takeout_matches
                    batch_last_video_id = save_stats["last_video_id"]
                    if batch_last_video_id:
                        last_video_id = batch_last_video_id
                    final_message = (
                        f"{label}: entries {start}-{end}; {seen} fetched, "
                        f"{save_stats['new']} new watches, "
                        f"{save_stats['existing']} existing watches, "
                        f"{batch_takeout_matches} Takeout matches, "
                        f"{len(batch_metadata_ids)} metadata queued"
                    )
                    runs.update(
                        run_id,
                        total=processed,
                        processed=processed,
                        found=inserted_total,
                        skipped=skipped_total,
                        last_video_id=last_video_id,
                        message=final_message,
                    )
                    log_live_history_event(conn, run_id, "info", final_message)
                if seen < batch_size:
                    completion_reason = "reached the end of available history"
                    break
                if mode == "recent" and overlap_reached:
                    completion_reason = (
                        f"reached {RECENT_HISTORY_OVERLAP_DAYS} matching complete days "
                        f"({', '.join(overlap_tracker.confirmed_days)})"
                    )
                    break
                if self._stop.wait(HISTORY_BATCH_DELAY_SECONDS):
                    break
                start += batch_size

            takeout_matches_total = youtube_takeout_match_count(conn, 1, processed)
            status = "stopped" if self._stop.is_set() else "complete"
            if not final_message:
                final_message = f"{label}: no history rows fetched"
            elif status == "complete":
                final_message = (
                    f"{label} complete"
                    f"{f' ({completion_reason})' if completion_reason else ''}: "
                    f"{processed} fetched, {inserted_total} new watches, "
                    f"{skipped_total} existing watches, "
                    f"{takeout_matches_total} Takeout matches, "
                    f"{len(metadata_queued_ids)} metadata queued"
                )
            else:
                final_message = (
                    f"{label} stopped: {processed} fetched, "
                    f"{inserted_total} new watches, {skipped_total} existing watches, "
                    f"{takeout_matches_total} Takeout matches, "
                    f"{len(metadata_queued_ids)} metadata queued"
                )
            with conn:
                if status == "complete":
                    conn.execute(
                        """
                        DELETE FROM worker_queue
                        WHERE worker_type = 'history' AND task_type = ?
                        """,
                        (mode,),
                    )
                runs.finish(
                    run_id,
                    status=status,
                    message=final_message,
                    total=processed,
                    processed=processed,
                    found=inserted_total,
                    skipped=skipped_total,
                    last_video_id=last_video_id,
                )
                log_live_history_event(conn, run_id, "info" if status == "complete" else "warn", final_message)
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
                message = f"{label} paused: {proxy_message}"
                runs.finish(
                    run_id,
                    status="blocked",
                    message=message,
                )
                log_live_history_event(
                    conn,
                    run_id,
                    "proxy error",
                    message,
                )
        except Exception as exc:
            if isinstance(exc, YouTubeAuthenticationError):
                error_message = str(exc)
                with conn:
                    record_youtube_access_failure(conn, exc)
                debug_message = self._diagnostics.describe(exc, cookie_file, proxy_url)
            elif isinstance(
                exc,
                (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError),
            ):
                error_message = youtube_request_error_diagnostics(exc, "history fetch")
                debug_message = f"YouTube cookie diagnostics: {youtube_cookie_diagnostics(cookie_file)}"
            else:
                error_message = str(exc)
                debug_message = ""
            with conn:
                runs.finish(
                    run_id,
                    status="error",
                    message=error_message,
                )
                log_live_history_event(conn, run_id, "error", f"History fetch crashed: {error_message}")
                if debug_message:
                    log_live_history_event(conn, run_id, "debug", debug_message)
        finally:
            conn.close()
