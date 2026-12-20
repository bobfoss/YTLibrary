"""Optional account timestamp synchronization."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import config_path, configured_proxy
from ..core import (
    connect,
    enqueue_new_history_metadata_targets,
    log_worker_queue_event,
    record_cookie_auth_status,
    record_queue_rate_limit,
    remove_worker_queue_entry,
    save_my_activity_events,
)
from ..my_activity import fetch_my_activity_pages, MyActivityError
from ..network import proxy_unavailable_error, ProxyUnavailableError
from ..request_pacing import QueueRateLimitStop, stop_on_http_429


@stop_on_http_429()
def run_optional_account_sync(
    db_path: Path,
    config: dict[str, Any],
    timezone_name: str,
    queue_id: int,
) -> dict[str, Any]:
    """Collect optional account-level timestamp sources without blocking other work."""

    source_failed = False
    detected_proxy_error: ProxyUnavailableError | None = None
    proxy_url = configured_proxy(config)
    my_activity_cookie = config_path(config, "my_activity_cookies")
    if not my_activity_cookie.is_file():
        conn = connect(db_path)
        try:
            with conn:
                record_cookie_auth_status(
                    conn,
                    "google",
                    "missing",
                    "Google My Activity cookie file is not configured.",
                )
                log_worker_queue_event(
                    conn,
                    "info",
                    "Google My Activity cookies are not configured; exact watch and subscription dates may be incomplete.",
                )
        finally:
            conn.close()
    else:
        try:
            pages = fetch_my_activity_pages(
                my_activity_cookie,
                max_pages=25,
                proxy_url=proxy_url,
            )
            watch_events = sorted(
                {event.event_id: event for page in pages for event in page.events}.values(),
                key=lambda event: (event.watched_at, event.event_id),
                reverse=True,
            )
            subscription_events = sorted(
                {
                    event.event_id: event
                    for page in pages
                    for event in page.subscription_events
                }.values(),
                key=lambda event: (event.subscribed_at, event.event_id),
                reverse=True,
            )
            conn = connect(db_path)
            try:
                with conn:
                    record_cookie_auth_status(
                        conn,
                        "google",
                        "valid",
                        "Google My Activity accepted the authenticated request.",
                    )
                    stats = save_my_activity_events(
                        conn,
                        watch_events,
                        subscription_events,
                        timezone_name,
                    )
                    metadata_ids = enqueue_new_history_metadata_targets(
                        conn, [{"video_id": video_id} for video_id in stats["new_watch_video_ids"]],
                    )
                    gap = bool(
                        not stats["first_collection"] and not stats["overlap_events"]
                    )
                    level = "warn" if gap else "info"
                    suffix = (
                        " No stored event overlapped this scan, so a collection gap may exist."
                        if gap
                        else ""
                    )
                    log_worker_queue_event(
                        conn,
                        level,
                        (
                            "My Activity sync: "
                            f"{stats['watch_inserted']} new watches, "
                            f"{stats['subscription_inserted']} new subscriptions, "
                            f"{stats['overlap_events']} overlapping events across "
                            f"{len(pages)} pages; {len(metadata_ids)} metadata queued.{suffix}"
                        ),
                    )
            finally:
                conn.close()
        except QueueRateLimitStop as exc:
            conn = connect(db_path)
            try:
                with conn:
                    record_queue_rate_limit(conn, exc)
            finally:
                conn.close()
            return {"completed": False, "source_failed": True}
        except (MyActivityError, OSError, RuntimeError) as exc:
            source_failed = True
            detected_proxy_error = proxy_unavailable_error(exc, proxy_url)
            conn = connect(db_path)
            try:
                with conn:
                    error_text = str(exc)
                    lowered_error = error_text.casefold()
                    auth_status = (
                        "expired"
                        if "expired" in lowered_error
                        else "rejected"
                        if any(
                            marker in lowered_error
                            for marker in ("cookie", "login", "bootstrap", "signed in")
                        )
                        else "error"
                    )
                    if detected_proxy_error is None:
                        record_cookie_auth_status(
                            conn,
                            "google",
                            auth_status,
                            error_text,
                        )
                    log_worker_queue_event(
                        conn,
                        "warn",
                        f"My Activity sync was skipped: {exc}",
                    )
            finally:
                conn.close()

    if detected_proxy_error is not None:
        return {
            "completed": False,
            "source_failed": source_failed,
            "proxy_error": detected_proxy_error,
        }

    # Runtime API enrichment is playlist-scoped, after a successful member scan.
    # The broad account snapshot remains an explicit CLI operation only.

    # Account synchronization is reproducible polling work. Consume ordinary
    # source failures after logging them, but preserve every job when the
    # configured proxy is unavailable so the whole queue can resume in place.
    conn = connect(db_path)
    try:
        with conn:
            remove_worker_queue_entry(conn, queue_id)
    finally:
        conn.close()
    return {"completed": True, "source_failed": source_failed, "proxy_error": None}
