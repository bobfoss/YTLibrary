"""Clip discovery and metadata jobs."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any

from ..core import (
    cache_channel_thumbnail,
    cache_video_thumbnail,
    connect,
    enqueue_clip_item,
    enqueue_metadata_item,
    FeedStopped,
    fetch_clip_metadata,
    fetch_current_youtube_clips,
    load_cookie_opener,
    log_worker_event,
    record_cookie_auth_status,
    record_queue_rate_limit,
    record_youtube_access_failure,
    remove_worker_queue_entry,
    save_clip_metadata,
    save_discovered_clips,
    youtube_request_error_diagnostics,
    youtube_session_status,
    YouTubeAuthenticationError,
)
from ..network import ProxyUnavailableError
from ..plugins import PluginManager
from ..request_pacing import QueueRateLimitStop, stop_on_http_429
from ..thumbnails import ThumbnailKind

from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold


class ClipWorker(_ThreadWorkerLifecycle):
    def start(
        self,
        db_path: Path,
        cookie_file: Path,
        row: dict[str, Any],
        *,
        proxy_url: str = "",
        plugin_manager: PluginManager | None = None,
        video_thumb_dir: Path | None = None,
    ) -> dict[str, Any]:
        return self._start_background(
            self._run,
            lambda run_id: (
                run_id,
                db_path,
                cookie_file,
                dict(row),
                proxy_url,
                plugin_manager,
                video_thumb_dir,
            ),
            started_message="Clip worker started",
            already_running_message="Clip worker already running",
            reset_blocked_reason=True,
        )

    def stop(self) -> dict[str, Any]:
        return self._request_stop(
            not_running_message="Clip worker is not running",
            requested_message="Stop requested",
        )

    @stop_on_http_429()
    def _run(
        self,
        run_id: str,
        db_path: Path,
        cookie_file: Path,
        row: dict[str, Any],
        proxy_url: str,
        plugin_manager: PluginManager | None = None,
        video_thumb_dir: Path | None = None,
    ) -> None:
        if self._stop.is_set():
            return
        queue_id = int(row.get("queue_id") or 0)
        clip_id = str(row.get("clip_id") or "").strip()
        task_type = str(row.get("task_type") or "scan").strip()
        video_thumb_dir = video_thumb_dir or db_path.parent / ThumbnailKind.VIDEO
        conn = connect(db_path)
        try:
            if not cookie_file.is_file():
                with conn:
                    record_cookie_auth_status(
                        conn,
                        "youtube",
                        "missing",
                        "YouTube cookie file is not configured.",
                    )
            if cookie_file.exists():
                session = youtube_session_status(
                    cookie_file,
                    verify_remote=False,
                    proxy_url=proxy_url,
                )
                if not session.valid:
                    message = f"Clip worker stopped: {session.message}"
                    self._set_blocked_reason(message)
                    with conn:
                        record_cookie_auth_status(
                            conn,
                            "youtube",
                            session.status,
                            session.message,
                        )
                        log_worker_event(conn, run_id, "clip error", message, clip_id)
                    return
            if task_type == "discover":
                _opener, records = fetch_current_youtube_clips(cookie_file, proxy_url, stop_event=self._stop)
                if self._stop.is_set():
                    return
                with conn:
                    record_cookie_auth_status(
                        conn,
                        "youtube",
                        "valid",
                        "Authenticated YouTube clip discovery request accepted.",
                    )
                    saved = save_discovered_clips(conn, records)
                    scan_ids = (
                        [str(record.get("clip_id") or "") for record in records]
                        if str(row.get("source_key") or "") == "all"
                        else list(saved["new_ids"])
                    )
                    titles = {
                        str(record.get("clip_id") or ""): str(record.get("title") or "")
                        for record in records
                    }
                    for index, discovered_clip_id in enumerate(scan_ids, start=1):
                        enqueue_clip_item(
                            conn,
                            clip_id=discovered_clip_id,
                            task_type="scan",
                            title=titles.get(discovered_clip_id, ""),
                            priority=100_000 + index,
                            manual=False,
                        )
                    remove_worker_queue_entry(conn, queue_id)
                    log_worker_event(
                        conn,
                        run_id,
                        "clip info",
                        (
                            f"Clip discovery complete: {saved['discovered']} found, "
                            f"{saved['inserted']} new, {len(scan_ids)} metadata queued"
                        ),
                    )
                return

            opener = load_cookie_opener(cookie_file, proxy_url)
            metadata = fetch_clip_metadata(opener, clip_id)
            source_video_id = str(metadata.get("source_video_id") or "").strip()
            source_thumbnail_url = str(metadata.get("source_thumbnail_url") or "").strip()
            if source_video_id and source_thumbnail_url:
                metadata["source_thumbnail_path"] = cache_video_thumbnail(
                    opener,
                    source_video_id,
                    source_thumbnail_url,
                    video_thumb_dir,
                )
            owner_thumbnail_url = str(metadata.get("owner_thumbnail_url") or "").strip()
            if owner_thumbnail_url:
                metadata["owner_thumbnail_path"] = cache_channel_thumbnail(
                    opener,
                    str(metadata.get("owner_channel_id") or f"clip-{clip_id}"),
                    owner_thumbnail_url,
                    video_thumb_dir,
                    referer_url=f"https://www.youtube.com/clip/{clip_id}",
                )
            source_channel_thumbnail_url = str(
                metadata.get("source_channel_thumbnail_url") or ""
            ).strip()
            if source_channel_thumbnail_url:
                metadata["source_channel_thumbnail_path"] = cache_channel_thumbnail(
                    opener,
                    str(metadata.get("source_channel_id") or f"clip-source-{clip_id}"),
                    source_channel_thumbnail_url,
                    video_thumb_dir,
                    referer_url=f"https://www.youtube.com/clip/{clip_id}",
                )
            with conn:
                if cookie_file.is_file():
                    record_cookie_auth_status(
                        conn,
                        "youtube",
                        "valid",
                        "Authenticated YouTube clip request accepted.",
                    )
                existing = conn.execute(
                    "SELECT source_video_id FROM clips WHERE clip_id = ?",
                    (clip_id,),
                ).fetchone()
                if not source_video_id and existing:
                    metadata["source_video_id"] = existing["source_video_id"] or ""
                    source_video_id = str(metadata["source_video_id"] or "")
                save_clip_metadata(conn, metadata, fetched=True)
                if plugin_manager is not None and source_video_id:
                    plugin_manager.enqueue_hook(
                        conn,
                        "clip_scan",
                        {
                            "clip_id": [clip_id],
                            "source_video_id": [source_video_id],
                        },
                        manual=bool(row.get("manual")),
                    )
                if source_video_id:
                    source_video = conn.execute(
                        "SELECT title, fetch_status FROM videos WHERE video_id = ?",
                        (source_video_id,),
                    ).fetchone()
                    if source_video and not str(source_video["fetch_status"] or "").strip():
                        enqueue_metadata_item(
                            conn,
                            video_id=source_video_id,
                            current_title=source_video["title"] or "",
                            metadata_source="clip",
                            source_key=clip_id,
                            priority=200_000,
                            manual=False,
                        )
                remove_worker_queue_entry(conn, queue_id)
                log_worker_event(
                    conn,
                    run_id,
                    "clip info",
                    f"ok: {metadata.get('title') or clip_id}",
                    clip_id,
                )
        except FeedStopped:
            return
        except QueueRateLimitStop as exc:
            with conn:
                record_queue_rate_limit(conn, exc)
                log_worker_event(conn, run_id, "clip warn", str(exc), clip_id)
        except YouTubeAuthenticationError as exc:
            message = f"Clip worker stopped: {exc}"
            self._set_blocked_reason(message)
            with conn:
                record_youtube_access_failure(conn, exc)
                log_worker_event(conn, run_id, "clip error", message, clip_id)
        except ProxyUnavailableError as exc:
            with conn:
                message = record_proxy_hold(
                    conn,
                    self,
                    exc,
                    run_id=run_id,
                    queue_id=queue_id,
                )
                log_worker_event(
                    conn,
                    run_id,
                    "clip proxy error",
                    f"Clip worker paused: {message}",
                    clip_id,
                )
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
            if self._stop.is_set():
                return
            with conn:
                if clip_id:
                    existing = conn.execute(
                        "SELECT source_video_id FROM clips WHERE clip_id = ?",
                        (clip_id,),
                    ).fetchone()
                    save_clip_metadata(
                        conn,
                        {
                            "clip_id": clip_id,
                            "source_video_id": (
                                existing["source_video_id"] or "" if existing else ""
                            ),
                            "availability": "unavailable",
                            "fetch_status": "error",
                            "fetch_error": str(exc),
                        },
                        fetched=True,
                    )
                remove_worker_queue_entry(conn, queue_id)
                log_worker_event(
                    conn,
                    run_id,
                    "clip error",
                    youtube_request_error_diagnostics(exc, "clip metadata"),
                    clip_id,
                )
        finally:
            conn.close()
