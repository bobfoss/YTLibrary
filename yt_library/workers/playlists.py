"""Playlist discovery, metadata and membership jobs."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from ..core import (
    cache_channel_thumbnail,
    cache_thumbnail,
    connect,
    cookie_auth_failure_status,
    DEFAULT_DISPLAY_TIMEZONE,
    enqueue_placeholder_recovery_targets,
    enqueue_playlist_metadata_targets,
    enqueue_playlist_scan_item,
    extract_playlist_metadata,
    FeedStopped,
    fetch_current_youtube_playlists,
    fetch_playlist_collaboration_metadata,
    is_system_playlist,
    LIKED_VIDEOS_PLAYLIST_ID,
    load_cookie_opener,
    log_playlist_scan_event,
    playlist_duplicate_counts,
    playlist_missing_status,
    playlist_scan_is_incomplete,
    playlist_scan_queue_rows,
    playlist_scan_requires_exact_count,
    playlist_zero_result_is_suspicious,
    record_cookie_auth_status,
    record_queue_rate_limit,
    record_youtube_access_failure,
    remove_worker_queue_entry,
    request_text,
    save_discovered_playlists,
    save_liked_video_reactions,
    save_playlist_metadata_observation,
    save_playlist_missing_status,
    save_playlist_scan,
    save_playlist_scan_error,
    scan_playlist_videos,
    scan_playlist_ytdlp,
    worker_queue_payload,
    worker_queue_type_count,
    youtube_cookie_diagnostics,
    youtube_page_diagnostics,
    youtube_page_requires_login,
    youtube_playlist_is_missing,
    youtube_request_error_diagnostics,
    youtube_session_status,
    YouTubeAuthenticationError,
)
from ..network import ProxyUnavailableError
from ..playlist_dates import collect_playlist_dates
from ..request_pacing import QueueRateLimitStop, stop_on_http_429
from ..thumbnails import ThumbnailKind
from ..worker_runs import WorkerRunRecorder

from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold


class PlaylistScanWorker(_ThreadWorkerLifecycle):
    def start(
        self,
        db_path: Path,
        cookie_file: Path,
        delay: float,
        limit: int,
        force: bool,
        record_summary: bool = True,
        queue_id: int = 0,
        proxy_url: str = "",
        timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
        date_config: dict[str, Any] | None = None,
        video_thumb_dir: Path | None = None,
        playlist_thumb_dir: Path | None = None,
    ) -> dict[str, Any]:
        return self._start_background(
            self._run,
            lambda run_id: (
                run_id,
                db_path,
                cookie_file,
                delay,
                limit,
                force,
                record_summary,
                queue_id,
                proxy_url,
                timezone_name,
                date_config,
                video_thumb_dir,
                playlist_thumb_dir,
            ),
            started_message="Playlist scan started",
            already_running_message="Playlist scan already running",
        )

    def stop(self) -> dict[str, Any]:
        return self._request_stop(
            not_running_message="Playlist scan is not running",
            requested_message="Playlist scan stop requested",
        )

    @stop_on_http_429()
    def _run(
        self,
        run_id: str,
        db_path: Path,
        cookie_file: Path,
        delay: float,
        limit: int,
        force: bool,
        record_summary: bool,
        queue_id: int = 0,
        proxy_url: str = "",
        timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
        date_config: dict[str, Any] | None = None,
        video_thumb_dir: Path | None = None,
        playlist_thumb_dir: Path | None = None,
    ) -> None:
        video_thumb_dir = video_thumb_dir or db_path.parent / ThumbnailKind.VIDEO
        playlist_thumb_dir = playlist_thumb_dir or db_path.parent / ThumbnailKind.PLAYLIST
        conn = connect(db_path)
        runs = WorkerRunRecorder(conn, "playlist")
        requested_queue_id = queue_id
        current_queue_id = 0
        current_playlist_id = ""
        try:
            initial_total = (
                len(playlist_scan_queue_rows(conn, queue_id=requested_queue_id))
                if requested_queue_id
                else worker_queue_type_count(conn, "playlist")
            )
            run_total = min(initial_total, limit) if limit else initial_total
            with conn:
                runs.start(
                    run_id,
                    message="Playlist scan worker started",
                    total=run_total,
                    delay_seconds=delay,
                    requested_limit=limit,
                    force=1 if force else 0,
                )
                if record_summary:
                    log_playlist_scan_event(conn, run_id, "info", f"Queued {initial_total} playlists")

            processed = 0
            found = 0
            failed = 0
            while True:
                rows = playlist_scan_queue_rows(conn, limit=1, queue_id=requested_queue_id)
                if not rows:
                    break
                if limit and processed >= limit:
                    break
                row = rows[0]
                if self._stop.is_set():
                    with conn:
                        runs.finish(
                            run_id,
                            status="stopped",
                            message="Stop requested",
                        )
                        log_playlist_scan_event(conn, run_id, "warn", "Playlist scan stopped by request")
                    return

                queue_id = int(row["queue_id"])
                playlist_id = row["playlist_id"]
                title = row["title"] or playlist_id
                payload = worker_queue_payload(row)
                row_cookie_file = Path(
                    str(payload.get("cookie_file") or cookie_file)
                )
                opener = load_cookie_opener(row_cookie_file, proxy_url)
                current_queue_id = queue_id
                current_playlist_id = playlist_id
                if row["task_type"] == "discover":
                    try:
                        discovery_mode = str(row["source_key"] or "all").strip().lower()
                        if discovery_mode not in {"all", "new"}:
                            discovery_mode = "all"
                        _opener, discovered_records = fetch_current_youtube_playlists(
                            row_cookie_file,
                            proxy_url=proxy_url,
                            timezone_name=timezone_name,
                            stop_event=self._stop,
                        )
                        if self._stop.is_set():
                            continue
                        discovered_records = [
                            record
                            for record in discovered_records
                            if not is_system_playlist(record.get("playlist_id", ""))
                        ]
                        with conn:
                            known_playlist_ids = {
                                existing["playlist_id"]
                                for existing in conn.execute(
                                    "SELECT playlist_id FROM playlists WHERE playlist_id <> ''"
                                )
                            }
                            library_playlist_count = int(
                                conn.execute(
                                    "SELECT COUNT(*) FROM playlists WHERE in_library = 1"
                                ).fetchone()[0]
                                or 0
                            )
                            if library_playlist_count and not discovered_records:
                                raise RuntimeError(
                                    "Authenticated playlist feed returned no playlists; "
                                    "existing library membership was left unchanged"
                                )
                            discovery_stats = save_discovered_playlists(
                                conn,
                                discovered_records,
                                reconcile_missing=True,
                            )
                            change_candidate_ids = set(
                                discovery_stats["change_candidate_ids"]
                            )
                            verification_records = [
                                dict(existing)
                                for existing in conn.execute(
                                    """
                                    SELECT playlist_id, title
                                    FROM playlists
                                    WHERE playlist_id IN ({})
                                    ORDER BY playlist_id
                                    """.format(
                                        ", ".join(
                                            "?" for _ in discovery_stats["verify_ids"]
                                        )
                                    ),
                                    discovery_stats["verify_ids"],
                                )
                            ] if discovery_stats["verify_ids"] else []
                            scan_records = (
                                [
                                    record
                                    for record in discovered_records
                                    if (
                                        record.get("playlist_id", "") not in known_playlist_ids
                                        or record.get("playlist_id", "")
                                        in change_candidate_ids
                                    )
                                ]
                                if discovery_mode == "new"
                                else discovered_records
                            )
                            scan_records = [*verification_records, *scan_records]
                            verification_ids = set(discovery_stats["verify_ids"])
                            for index, record in enumerate(scan_records, start=1):
                                is_new = record.get("playlist_id", "") not in known_playlist_ids
                                enqueue_playlist_scan_item(
                                    conn,
                                    record.get("playlist_id", ""),
                                    title=record.get("title", ""),
                                    source_key=(
                                        "library_membership"
                                        if record.get("playlist_id", "") in verification_ids
                                        else "discovery_change_candidate"
                                        if record.get("playlist_id", "")
                                        in change_candidate_ids
                                        else "update" if discovery_mode == "new" else ""
                                    ),
                                    priority=index,
                                    manual=is_new,
                                    payload={"date_collection_manual": True} if row["manual"] else None,
                                )
                            remove_worker_queue_entry(conn, queue_id)
                            processed += 1
                            found += int(discovery_stats["inserted"])
                            remaining = worker_queue_type_count(conn, "playlist")
                            message = (
                                "Playlist discovery: "
                                f"{discovery_stats['discovered']} current, "
                                f"{discovery_stats['inserted']} new, "
                                f"{discovery_stats['updated']} existing; "
                                f"{discovery_stats['tombstoned']} owned removed, "
                                f"{discovery_stats['pending_verification']} foreign awaiting verification, "
                                f"{discovery_stats['unavailable']} unknown unavailable; "
                                f"{len(change_candidate_ids)} change candidates, "
                                f"{len(scan_records)} scans added, "
                                f"{remaining} playlist scans queued"
                            )
                            record_cookie_auth_status(
                                conn,
                                "youtube",
                                "valid",
                                "Authenticated YouTube playlist discovery request accepted.",
                            )
                            log_playlist_scan_event(conn, run_id, "info", message)
                            runs.update(
                                run_id,
                                total=run_total,
                                processed=processed,
                                found=found,
                                failed=failed,
                                last_playlist_id="",
                                message=message,
                            )
                    except FeedStopped:
                        continue
                    except (ProxyUnavailableError, YouTubeAuthenticationError):
                        raise
                    except Exception as exc:
                        with conn:
                            processed += 1
                            failed += 1
                            message = f"Playlist discovery failed: {exc}"
                            log_playlist_scan_event(conn, run_id, "error", message)
                            remove_worker_queue_entry(conn, queue_id)
                            runs.update(
                                run_id,
                                total=run_total,
                                processed=processed,
                                found=found,
                                failed=failed,
                                last_playlist_id="",
                                message=message,
                            )
                    if delay and worker_queue_type_count(conn, "playlist") > 0:
                        time.sleep(delay)
                    continue
                status = "ok"
                error = ""
                ytdlp_error = ""
                web_error = ""
                ytdlp_count = 0
                web_count = 0
                videos: list[dict[str, Any]] = []
                playlist_metadata: dict[str, Any] = {}
                header_metadata: dict[str, Any] = {}
                header_page = ""
                header_fetch_error = ""
                header_page_requires_login = False
                missing_status = ""
                youtube_debug = ""
                collaboration_debug = ""
                try:
                    playlist_url = f"https://www.youtube.com/playlist?list={urllib.parse.quote(playlist_id)}"
                    header_page = request_text(opener, playlist_url)
                    header_page_requires_login = youtube_page_requires_login(header_page)
                    header_metadata = extract_playlist_metadata(
                        header_page,
                        playlist_id,
                        timezone_name=timezone_name,
                    )
                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    header_metadata = {}
                    header_fetch_error = str(exc)
                    youtube_debug = youtube_request_error_diagnostics(exc, "playlist header")
                if header_page:
                    try:
                        collaboration_metadata = fetch_playlist_collaboration_metadata(
                            opener,
                            row_cookie_file,
                            header_page,
                            playlist_url,
                        )
                        header_metadata.update(collaboration_metadata)
                    except (ProxyUnavailableError, YouTubeAuthenticationError):
                        raise
                    except Exception as exc:
                        collaboration_debug = youtube_request_error_diagnostics(
                            exc,
                            "playlist collaborators",
                        )
                header_count_available = bool(header_metadata.get("has_video_count"))
                metadata_only = payload.get("metadata_only") is True
                if header_page_requires_login and not header_count_available:
                    raise YouTubeAuthenticationError(
                        "YouTube login session is not accepted by YouTube",
                        youtube_page_diagnostics(header_page, "playlist header"),
                    )
                if metadata_only:
                    if not header_page:
                        status = "error"
                        error = "skipping: YouTube playlist metadata request failed"
                        if header_fetch_error:
                            error += f": {header_fetch_error[:500]}"
                    elif not any(
                        (
                            header_metadata.get("title"),
                            header_count_available,
                            header_metadata.get("visibility"),
                            header_metadata.get("owner_channel_id"),
                            header_metadata.get("youtube_updated_date"),
                        )
                    ):
                        status = "error"
                        error = "skipping: YouTube playlist metadata was unavailable"
                    with conn:
                        processed += 1
                        if status == "ok":
                            save_playlist_metadata_observation(
                                conn,
                                playlist_id,
                                header_metadata,
                            )
                            found += 1
                            record_cookie_auth_status(
                                conn,
                                "youtube",
                                "valid",
                                "Authenticated YouTube playlist metadata request accepted.",
                            )
                            youtube_updated_date = str(
                                header_metadata.get("youtube_updated_date") or ""
                            ).strip()
                            log_playlist_scan_event(
                                conn,
                                run_id,
                                "info",
                                (
                                    f"{title}: playlist metadata updated; "
                                    "YT Last updated "
                                    f"{youtube_updated_date or 'not exposed'}; "
                                    "member videos skipped"
                                ),
                                playlist_id,
                            )
                        else:
                            failed += 1
                            log_playlist_scan_event(
                                conn,
                                run_id,
                                "error",
                                f"{title}: {error}",
                                playlist_id,
                            )
                            if youtube_debug:
                                log_playlist_scan_event(
                                    conn,
                                    run_id,
                                    "debug",
                                    f"{title}: YouTube diagnostics: {youtube_debug}",
                                    playlist_id,
                                )
                        if collaboration_debug:
                            log_playlist_scan_event(
                                conn,
                                run_id,
                                "debug",
                                (
                                    f"{title}: YouTube collaborator diagnostics: "
                                    f"{collaboration_debug}"
                                ),
                                playlist_id,
                            )
                        remove_worker_queue_entry(conn, queue_id)
                        remaining = worker_queue_type_count(conn, "playlist")
                        runs.update(
                            run_id,
                            total=run_total,
                            processed=processed,
                            found=found,
                            failed=failed,
                            last_playlist_id=playlist_id,
                            message=(
                                f"Processed {processed} of {run_total}; "
                                f"{remaining} playlist metadata jobs remain queued"
                            ),
                        )
                    if delay and worker_queue_type_count(conn, "playlist") > 0:
                        time.sleep(delay)
                    continue
                try:
                    videos, playlist_metadata = scan_playlist_ytdlp(
                        playlist_id,
                        row_cookie_file,
                        proxy_url,
                    )
                except (ProxyUnavailableError, YouTubeAuthenticationError):
                    raise
                except Exception as exc:
                    ytdlp_error = str(exc)
                ytdlp_count = len(videos)
                ytdlp_expected_count = int(playlist_metadata.get("video_count") or 0)
                if (
                    playlist_id != LIKED_VIDEOS_PLAYLIST_ID
                    and youtube_playlist_is_missing(
                        header_page,
                        header_metadata,
                        ytdlp_error,
                    )
                ):
                    missing_status = playlist_missing_status(conn, playlist_id)
                    status = missing_status
                    error = (
                        "authenticated YouTube playlist request returned 404 "
                        "(Requested entity was not found)"
                    )
                if header_metadata.get("video_count"):
                    playlist_metadata["video_count"] = header_metadata["video_count"]
                for key in (
                    "title",
                    "description",
                    "owner",
                    "owner_channel_id",
                    "owner_thumbnail_url",
                    "collaborators",
                    "collaborators_authoritative",
                    "thumbnail_url",
                    "url",
                    "youtube_updated_date",
                ):
                    if header_metadata.get(key):
                        playlist_metadata[key] = header_metadata[key]
                if header_metadata.get("visibility"):
                    playlist_metadata["visibility"] = header_metadata["visibility"]
                owner_channel_id = str(playlist_metadata.get("owner_channel_id") or "").strip()
                owner_thumbnail_url = str(playlist_metadata.get("owner_thumbnail_url") or "").strip()
                if owner_channel_id and owner_thumbnail_url:
                    playlist_metadata["owner_thumbnail_path"] = cache_channel_thumbnail(
                        opener,
                        owner_channel_id,
                        owner_thumbnail_url,
                        video_thumb_dir,
                        referer_url=playlist_url,
                    )
                collaborators = playlist_metadata.get("collaborators") or []
                for collaborator in collaborators:
                    if not isinstance(collaborator, dict):
                        continue
                    collaborator_id = str(collaborator.get("channel_id") or "").strip()
                    collaborator_thumbnail_url = str(
                        collaborator.get("thumbnail_url") or ""
                    ).strip()
                    if collaborator_id and collaborator_thumbnail_url:
                        collaborator["thumbnail_path"] = cache_channel_thumbnail(
                            opener,
                            collaborator_id,
                            collaborator_thumbnail_url,
                            video_thumb_dir,
                            referer_url=playlist_url,
                        )
                thumbnail_url = str(playlist_metadata.get("thumbnail_url") or "").strip()
                if thumbnail_url:
                    playlist_metadata["thumbnail_path"] = cache_thumbnail(
                        opener,
                        playlist_id,
                        thumbnail_url,
                        playlist_thumb_dir,
                    )
                header_expected_count = int(header_metadata.get("video_count") or 0)
                expected_count = header_expected_count or ytdlp_expected_count
                expected_source = (
                    "YouTube playlist header"
                    if header_expected_count
                    else "yt-dlp playlist metadata"
                )
                exact_count_required = (
                    playlist_id != LIKED_VIDEOS_PLAYLIST_ID
                    and playlist_scan_requires_exact_count(header_metadata)
                )
                previous_scan_count = int(row["video_count"] or 0)
                if status == "ok" and not header_count_available and not ytdlp_expected_count:
                    status = "error"
                    error = "skipping: YouTube playlist count unavailable"
                    if ytdlp_error:
                        error += f"; yt-dlp failed: {ytdlp_error[:500]}"
                    elif ytdlp_count:
                        error += (
                            f"; yt-dlp returned {ytdlp_count} entries without "
                            "a reported playlist count"
                        )
                    if youtube_debug:
                        error += "; request diagnostics logged at debug level"
                if status == "ok" and (ytdlp_error or playlist_scan_is_incomplete(ytdlp_count, expected_count)):
                    session_valid, session_message = youtube_session_status(
                        row_cookie_file,
                        verify_remote=True,
                        proxy_url=proxy_url,
                    )
                    if not session_valid:
                        if cookie_auth_failure_status(session_message) in {"rejected", "expired"}:
                            raise YouTubeAuthenticationError(session_message)
                        status = "error"
                        error = f"skipping: {session_message}"
                        youtube_debug = youtube_cookie_diagnostics(row_cookie_file)
                        with conn:
                            record_cookie_auth_status(
                                conn,
                                "youtube",
                                cookie_auth_failure_status(session_message),
                                session_message,
                            )
                    else:
                        with conn:
                            record_cookie_auth_status(
                                conn,
                                "youtube",
                                "valid",
                                "Authenticated YouTube playlist request accepted.",
                            )
                        try:
                            web_videos = scan_playlist_videos(
                                opener,
                                playlist_id,
                                row_cookie_file,
                            )
                            web_count = len(web_videos)
                            if web_count >= ytdlp_count:
                                videos = web_videos
                        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as web_exc:
                            web_error = str(web_exc)
                            if ytdlp_error:
                                status = "error"
                                error = f"yt-dlp failed: {ytdlp_error[:500]}; web fallback failed: {web_error[:500]}"
                if status == "ok" and playlist_zero_result_is_suspicious(
                    len(videos),
                    ytdlp_error,
                    previous_scan_count,
                ):
                    status = "error"
                    error = (
                        "Web fallback parsed 0 videos after yt-dlp failed; "
                        f"preserving the previous scan of {previous_scan_count} videos"
                    )
                if status == "ok" and expected_count and not videos:
                    status = "error"
                    error = (
                        "Parsed 0 visible videos, but YouTube playlist header says "
                        f"{expected_count} videos"
                    )
                if (
                    status == "ok"
                    and exact_count_required
                    and playlist_scan_is_incomplete(len(videos), expected_count)
                ):
                    status = "error"
                    if ytdlp_error:
                        error = (
                            f"yt-dlp failed: {ytdlp_error[:500]}; web fallback parsed {web_count} videos, "
                            f"but {expected_source} says {expected_count} videos"
                        )
                    else:
                        error = (
                            f"yt-dlp parsed {ytdlp_count} videos; web fallback parsed {web_count} videos, "
                            f"but {expected_source} says {expected_count} videos"
                        )
                    if web_error:
                        error += f"; web fallback failed: {web_error[:500]}"
                with conn:
                    metadata_queued = 0
                    placeholder_queued = 0
                    removed_from_library = False
                    liked_partial_note = ""
                    duplicate_note = ""
                    if status in {"removed", "unavailable"}:
                        video_count, unavailable_count = save_playlist_missing_status(
                            conn,
                            playlist_id,
                            status,
                            error,
                        )
                    elif status == "error" and playlist_id == LIKED_VIDEOS_PLAYLIST_ID:
                        video_count = int(
                            conn.execute("SELECT COUNT(*) FROM videos WHERE reaction = 'LIKE'").fetchone()[0]
                            or 0
                        )
                        unavailable_count = 0
                    elif status == "error":
                        video_count, unavailable_count = save_playlist_scan_error(conn, playlist_id, error)
                    elif playlist_id == LIKED_VIDEOS_PLAYLIST_ID:
                        replace_likes = not expected_count or len(videos) >= expected_count
                        video_count, unavailable_count = save_liked_video_reactions(
                            conn,
                            videos,
                            replace=replace_likes,
                        )
                        if not replace_likes:
                            liked_total = int(
                                conn.execute(
                                    "SELECT COUNT(*) FROM videos WHERE reaction = 'LIKE'"
                                ).fetchone()[0]
                                or 0
                            )
                            liked_partial_note = (
                                f"; partial result merged, {liked_total} canonical likes retained"
                            )
                    else:
                        video_count, unavailable_count = save_playlist_scan(
                            conn,
                            playlist_id,
                            videos,
                            status,
                            error,
                            playlist_metadata=playlist_metadata,
                        )
                        scan_result = conn.execute("SELECT scan_status, scan_error FROM playlist_scans WHERE playlist_id=?", (playlist_id,)).fetchone()
                        if scan_result and scan_result["scan_status"] == "error":
                            status, error = "error", scan_result["scan_error"]
                        removed_from_library = not bool(
                            conn.execute(
                                "SELECT 1 FROM playlists WHERE playlist_id = ?",
                                (playlist_id,),
                            ).fetchone()
                        )
                        duplicate_video_count, duplicate_occurrence_count = (
                            playlist_duplicate_counts(videos)
                        )
                        if duplicate_occurrence_count:
                            duplicate_note = (
                                f"; {duplicate_occurrence_count} duplicate "
                                f"occurrence{'s' if duplicate_occurrence_count != 1 else ''} "
                                f"across {duplicate_video_count} "
                                f"video{'s' if duplicate_video_count != 1 else ''}"
                            )
                        if not removed_from_library and video_count and status == "ok":
                            manual_scan = bool(row["manual"])
                            metadata_result = enqueue_playlist_metadata_targets(
                                conn,
                                playlist_id,
                                never_fetched_only=not manual_scan,
                                manual=manual_scan,
                            )
                            metadata_queued = int(
                                metadata_result[
                                    "queued_count" if manual_scan else "inserted_count"
                                ]
                            )
                        if not removed_from_library and status == "ok" and playlist_id != LIKED_VIDEOS_PLAYLIST_ID:
                            placeholder_result = enqueue_placeholder_recovery_targets(
                                conn,
                                playlist_id,
                            )
                            placeholder_queued = int(placeholder_result["inserted"])
                    processed += 1
                    if status == "error":
                        failed += 1
                        log_playlist_scan_event(conn, run_id, "error", f"{title}: {error}", playlist_id)
                        if youtube_debug:
                            log_playlist_scan_event(
                                conn,
                                run_id,
                                "debug",
                                f"{title}: YouTube diagnostics: {youtube_debug}",
                                playlist_id,
                            )
                    elif status == "removed":
                        found += 1
                        log_playlist_scan_event(
                            conn,
                            run_id,
                            "info",
                            (
                                f"{title}: confirmed removed after authenticated YouTube 404; "
                                "tombstone recorded and canonical playlist deleted"
                            ),
                            playlist_id,
                        )
                    elif status == "unavailable":
                        found += 1
                        log_playlist_scan_event(
                            conn,
                            run_id,
                            "info",
                            (
                                f"{title}: marked unavailable after authenticated YouTube 404; "
                                f"preserved {video_count} videos"
                            ),
                            playlist_id,
                        )
                    elif removed_from_library:
                        found += 1
                        log_playlist_scan_event(
                            conn,
                            run_id,
                            "info",
                            f"{title}: removed from library; accessible foreign playlist deleted",
                            playlist_id,
                        )
                    else:
                        found += 1
                        reported_note = ""
                        count_change_note = ""
                        if (
                            expected_count
                            and not exact_count_required
                            and video_count < expected_count
                        ):
                            reported_note = f"; {video_count} exposed of {expected_count} reported"
                        if row["scanned_at"] and video_count != previous_scan_count:
                            count_delta = video_count - previous_scan_count
                            count_change_note = (
                                f"; count changed {previous_scan_count} -> {video_count} "
                                f"({count_delta:+d})"
                            )
                        log_playlist_scan_event(
                            conn,
                            run_id,
                            "info",
                            (
                                f"{title}: {video_count} videos, {unavailable_count} unavailable"
                                + reported_note
                                + count_change_note
                                + duplicate_note
                                + liked_partial_note
                                + (f"; queued {metadata_queued} metadata items" if metadata_queued else "")
                                + (f"; queued {placeholder_queued} placeholder recoveries" if placeholder_queued else "")
                            ),
                            playlist_id,
                        )
                    if collaboration_debug:
                        log_playlist_scan_event(
                            conn,
                            run_id,
                            "debug",
                            f"{title}: YouTube collaborator diagnostics: {collaboration_debug}",
                            playlist_id,
                        )
                if date_config is not None and status == "ok" and not removed_from_library and not self._stop.is_set():
                    collect_playlist_dates(
                        conn, dict(date_config, youtube_cookies=str(row_cookie_file)), playlist_id,
                        should_stop=self._stop.is_set,
                        manual=bool(row["manual"]) or payload.get("date_collection_manual") is True,
                        run_id=run_id,
                    )
                with conn:
                    remove_worker_queue_entry(conn, queue_id)
                    remaining = worker_queue_type_count(conn, "playlist")
                    runs.update(
                        run_id,
                        total=run_total,
                        processed=processed,
                        found=found,
                        failed=failed,
                        last_playlist_id=playlist_id,
                        message=(
                            f"Processed {processed} of {run_total}; "
                            f"{remaining} playlist jobs remain queued"
                        ),
                    )
                if delay and worker_queue_type_count(conn, "playlist") > 0:
                    time.sleep(delay)
            with conn:
                runs.finish(
                    run_id,
                    status="complete",
                    message=f"Completed {processed} playlists",
                )
                if record_summary:
                    log_playlist_scan_event(conn, run_id, "info", f"Playlist scan complete: {processed} processed")
        except QueueRateLimitStop as exc:
            with conn:
                record_queue_rate_limit(conn, exc)
                runs.finish(run_id, status="stopped", message=str(exc))
        except YouTubeAuthenticationError as exc:
            with conn:
                record_youtube_access_failure(conn, exc)
                runs.finish(run_id, status="blocked", message=str(exc))
                log_playlist_scan_event(conn, run_id, "error", str(exc), current_playlist_id)
                if exc.diagnostics:
                    log_playlist_scan_event(conn, run_id, "debug", exc.diagnostics, current_playlist_id)
        except ProxyUnavailableError as exc:
            with conn:
                proxy_message = record_proxy_hold(
                    conn,
                    self,
                    exc,
                    run_id=run_id,
                    queue_id=current_queue_id,
                )
                message = f"Playlist scan paused: {proxy_message}"
                runs.finish(
                    run_id,
                    status="blocked",
                    message=message,
                )
                log_playlist_scan_event(
                    conn,
                    run_id,
                    "proxy error",
                    message,
                    current_playlist_id,
                )
        except Exception as exc:
            with conn:
                runs.finish(
                    run_id,
                    status="error",
                    message=str(exc),
                )
                log_playlist_scan_event(
                    conn,
                    run_id,
                    "error",
                    f"Playlist scan crashed: {exc}",
                    current_playlist_id,
                )
        finally:
            conn.close()
