"""Playlist discovery, metadata and membership jobs."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import OpenerDirector

from ..core import (
    cache_channel_thumbnail,
    cache_thumbnail,
    connect,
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
from ..storage import begin_write
from ..thumbnails import ThumbnailKind
from ..time_utils import DEFAULT_DISPLAY_TIMEZONE
from ..worker_runs import WorkerRunRecorder

from .lifecycle import _ThreadWorkerLifecycle, record_proxy_hold


@dataclass(frozen=True, slots=True)
class _PlaylistJob:
    """The selected queue row and its per-job overrides."""

    number: int
    queue_id: int
    playlist_id: str
    title: str
    cookie_file: Path
    manual: bool
    manual_dates: bool
    metadata_only: bool
    previous_count: int
    scanned_before: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row, cookie_file: Path, number: int) -> _PlaylistJob:
        payload = worker_queue_payload(row)
        manual = bool(row["manual"])
        return cls(
            number=number,
            queue_id=int(row["queue_id"]),
            playlist_id=row["playlist_id"],
            title=row["title"] or row["playlist_id"],
            cookie_file=Path(str(payload.get("cookie_file") or cookie_file)),
            manual=manual,
            manual_dates=manual or payload.get("date_collection_manual") is True,
            metadata_only=payload.get("metadata_only") is True,
            previous_count=int(row["video_count"] or 0),
            scanned_before=bool(row["scanned_at"]),
        )


@dataclass(frozen=True, slots=True)
class _PlaylistRun:
    """Record one acknowledgement inside the caller's transaction."""

    runs: WorkerRunRecorder
    run_id: str
    total: int

    @property
    def conn(self) -> sqlite3.Connection:
        return self.runs.conn

    def acknowledge(self, job: _PlaylistJob, *, failed: bool) -> None:
        remove_worker_queue_entry(self.conn, job.queue_id)
        remaining = worker_queue_type_count(self.conn, "playlist")
        kind = "playlist metadata" if job.metadata_only else "playlist"
        message = f"Processed {job.number} of {self.total}; {remaining} {kind} jobs remain queued"
        self.record(job, message, found=int(not failed), failed=failed)

    def record(self, job: _PlaylistJob, message: str, *, found: int, failed: bool) -> None:
        self.runs.update(
            self.run_id, last_playlist_id=job.playlist_id, message=message,
            increments={"processed": 1, "found": found, "failed": int(failed)},
        )

    def log(self, job: _PlaylistJob, level: str, message: str) -> None:
        log_playlist_scan_event(self.conn, self.run_id, level, f"{job.title}: {message}", job.playlist_id)

    def log_failure(self, job: _PlaylistJob, error: str, diagnostics: str) -> None:
        self.log(job, "error", error)
        if diagnostics:
            self.log(job, "debug", f"YouTube diagnostics: {diagnostics}")

    def log_collaboration(self, job: _PlaylistJob, diagnostics: str) -> None:
        if diagnostics:
            self.log(job, "debug", f"YouTube collaborator diagnostics: {diagnostics}")


def _queue_discovery_scans(
    conn: sqlite3.Connection, records: list[dict[str, Any]], *, new_only: bool, manual_dates: bool,
) -> tuple[dict[str, Any], int]:
    begin_write(conn)
    if not records and conn.execute("SELECT 1 FROM playlists WHERE in_library = 1 LIMIT 1").fetchone():
        raise RuntimeError(
            "Authenticated playlist feed returned no playlists; existing library membership was left unchanged"
        )
    stats = save_discovered_playlists(conn, records, reconcile_missing=True)
    inserted = set(stats["new_ids"])
    changes = set(stats["change_candidate_ids"])
    verify = stats["verify_ids"]
    scans = []
    if verify:
        placeholders = ", ".join("?" for _ in verify)
        scans.extend(
            (row["playlist_id"], row["title"], "library_membership")
            for row in conn.execute(
                f"SELECT playlist_id, title FROM playlists WHERE playlist_id IN ({placeholders}) ORDER BY playlist_id",
                verify,
            )
        )
    for record in records:
        playlist_id = record.get("playlist_id", "")
        if playlist_id in changes:
            source = "discovery_change_candidate"
        elif new_only and playlist_id not in inserted:
            continue
        else:
            source = "update" if new_only else ""
        scans.append((playlist_id, record.get("title", ""), source))
    for priority, (playlist_id, title, source) in enumerate(scans, start=1):
        enqueue_playlist_scan_item(
            conn, playlist_id, title=title, source_key=source, priority=priority,
            manual=playlist_id in inserted, payload={"date_collection_manual": True} if manual_dates else None,
        )
    return stats, len(scans)


def _discover(
    run: _PlaylistRun, job: _PlaylistJob, *, mode: str, proxy_url: str, timezone_name: str, stop: threading.Event,
) -> None:
    conn = run.conn
    try:
        _, records = fetch_current_youtube_playlists(
            job.cookie_file, proxy_url=proxy_url, timezone_name=timezone_name, stop_event=stop,
        )
        if stop.is_set():
            raise FeedStopped()
        records = [record for record in records if not is_system_playlist(record.get("playlist_id", ""))]
        with conn:
            stats, scans = _queue_discovery_scans(
                conn, records, new_only=mode.strip().lower() == "new", manual_dates=job.manual,
            )
            remove_worker_queue_entry(conn, job.queue_id)
            remaining = worker_queue_type_count(conn, "playlist")
            message = (
                "Playlist discovery: "
                f"{stats['discovered']} current, "
                f"{stats['inserted']} new, "
                f"{stats['updated']} existing; "
                f"{stats['tombstoned']} owned removed, "
                f"{stats['pending_verification']} foreign awaiting verification, "
                f"{stats['unavailable']} unknown unavailable; "
                f"{len(set(stats['change_candidate_ids']))} change candidates, "
                f"{scans} scans added, "
                f"{remaining} playlist scans queued"
            )
            record_cookie_auth_status(
                conn,
                "youtube",
                "valid",
                "Authenticated YouTube playlist discovery request accepted.",
            )
            log_playlist_scan_event(conn, run.run_id, "info", message)
            run.record(job, message, found=int(stats["inserted"]), failed=False)
    except (FeedStopped, ProxyUnavailableError, YouTubeAuthenticationError):
        raise
    except Exception as exc:
        with conn:
            message = f"Playlist discovery failed: {exc}"
            log_playlist_scan_event(conn, run.run_id, "error", message)
            remove_worker_queue_entry(conn, job.queue_id)
            run.record(job, message, found=0, failed=True)


@dataclass(frozen=True, slots=True)
class _HeaderResponse:
    url: str
    page: str
    metadata: dict[str, Any]
    fetch_error: str
    diagnostics: str
    collaboration_diagnostics: str

    def metadata_error(self) -> str:
        if not self.page:
            detail = f": {self.fetch_error[:500]}" if self.fetch_error else ""
            return f"skipping: YouTube playlist metadata request failed{detail}"
        if not any(self.metadata.get(key) for key in (
            "title", "has_video_count", "visibility", "owner_channel_id", "youtube_updated_date",
        )):
            return "skipping: YouTube playlist metadata was unavailable"
        return ""


def _fetch_header(job: _PlaylistJob, opener: OpenerDirector, timezone_name: str) -> _HeaderResponse:
    playlist_url = f"https://www.youtube.com/playlist?list={urllib.parse.quote(job.playlist_id)}"
    header_page = ""
    header_fetch_error = ""
    header_page_requires_login = False
    youtube_debug = ""
    collaboration_debug = ""
    try:
        header_page = request_text(opener, playlist_url)
        header_page_requires_login = youtube_page_requires_login(header_page)
        header_metadata = extract_playlist_metadata(
            header_page,
            job.playlist_id,
            timezone_name=timezone_name,
        )
    except (OSError, json.JSONDecodeError) as exc:
        header_metadata = {}
        header_fetch_error = str(exc)
        youtube_debug = youtube_request_error_diagnostics(exc, "playlist header")
    if header_page:
        try:
            collaboration_metadata = fetch_playlist_collaboration_metadata(
                opener,
                job.cookie_file,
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
    if header_page_requires_login and not header_metadata.get("has_video_count"):
        raise YouTubeAuthenticationError(
            "YouTube login session is not accepted by YouTube",
            youtube_page_diagnostics(header_page, "playlist header"),
        )
    return _HeaderResponse(
        playlist_url, header_page, header_metadata, header_fetch_error, youtube_debug, collaboration_debug,
    )


def _refresh_metadata(run: _PlaylistRun, job: _PlaylistJob, header: _HeaderResponse) -> None:
    error = header.metadata_error()
    with run.conn:
        if error:
            run.log_failure(job, error, header.diagnostics)
        else:
            save_playlist_metadata_observation(run.conn, job.playlist_id, header.metadata)
            record_cookie_auth_status(
                run.conn, "youtube", "valid", "Authenticated YouTube playlist metadata request accepted.",
            )
            updated = str(header.metadata.get("youtube_updated_date") or "").strip()
            run.log(job, "info", (
                f"playlist metadata updated; YT Last updated {updated or 'not exposed'}; member videos skipped"
            ))
        run.log_collaboration(job, header.collaboration_diagnostics)
        run.acknowledge(job, failed=bool(error))


def _apply_header(
    playlist_id: str,
    opener: OpenerDirector,
    header: _HeaderResponse,
    metadata: dict[str, Any],
    video_thumb_dir: Path,
    playlist_thumb_dir: Path,
) -> None:
    for key in (
        "video_count", "title", "description", "owner", "owner_channel_id", "owner_thumbnail_url",
        "collaborators", "collaborators_authoritative", "thumbnail_url", "url", "youtube_updated_date", "visibility",
    ):
        if header.metadata.get(key):
            metadata[key] = header.metadata[key]
    owner_channel_id = str(metadata.get("owner_channel_id") or "").strip()
    owner_thumbnail_url = str(metadata.get("owner_thumbnail_url") or "").strip()
    if owner_channel_id and owner_thumbnail_url:
        metadata["owner_thumbnail_path"] = cache_channel_thumbnail(
            opener,
            owner_channel_id,
            owner_thumbnail_url,
            video_thumb_dir,
            referer_url=header.url,
        )
    collaborators = metadata.get("collaborators") or []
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
                referer_url=header.url,
            )
    thumbnail_url = str(metadata.get("thumbnail_url") or "").strip()
    if thumbnail_url:
        metadata["thumbnail_path"] = cache_thumbnail(
            opener,
            playlist_id,
            thumbnail_url,
            playlist_thumb_dir,
        )


@dataclass(slots=True)
class _Enumeration:
    """Observed source rows and the count evidence used to accept or reject them."""

    videos: list[dict[str, Any]]
    metadata: dict[str, Any]
    expected_count: int
    exact_count_required: bool
    diagnostics: str
    status: str = "ok"
    error: str = ""

    def reject(self, error: str) -> None:
        self.status = "error"
        self.error = error


def _web_fallback(
    conn: sqlite3.Connection, job: _PlaylistJob, opener: OpenerDirector, proxy_url: str, scan: _Enumeration,
    ytdlp_error: str,
) -> tuple[int, str]:
    session = youtube_session_status(job.cookie_file, verify_remote=True, proxy_url=proxy_url)
    if not session.valid:
        if session.status in {"rejected", "expired"}:
            raise YouTubeAuthenticationError(session.message, session.diagnostics, status=session.status)
        scan.reject(f"skipping: {session.message}")
        scan.diagnostics = session.diagnostics or youtube_cookie_diagnostics(job.cookie_file)
        with conn:
            record_cookie_auth_status(conn, "youtube", session.status, session.message)
        return 0, ""
    with conn:
        record_cookie_auth_status(conn, "youtube", "valid", "Authenticated YouTube playlist request accepted.")
    try:
        videos = scan_playlist_videos(opener, job.playlist_id, job.cookie_file)
    except (OSError, json.JSONDecodeError) as exc:
        if ytdlp_error:
            scan.reject(f"yt-dlp failed: {ytdlp_error[:500]}; web fallback failed: {str(exc)[:500]}")
        return 0, str(exc)
    if len(videos) >= len(scan.videos):
        scan.videos = videos
    return len(videos), ""


def _validate_members(
    scan: _Enumeration, previous_count: int, expected_source: str, *,
    ytdlp_count: int, ytdlp_error: str, web_count: int, web_error: str,
) -> None:
    count = len(scan.videos)
    if playlist_zero_result_is_suspicious(count, ytdlp_error, previous_count):
        scan.reject(
            "Web fallback parsed 0 videos after yt-dlp failed; "
            f"preserving the previous scan of {previous_count} videos"
        )
    elif scan.expected_count and not count:
        scan.reject(f"Parsed 0 visible videos, but YouTube playlist header says {scan.expected_count} videos")
    elif scan.exact_count_required and playlist_scan_is_incomplete(count, scan.expected_count):
        source = f"yt-dlp failed: {ytdlp_error[:500]}" if ytdlp_error else f"yt-dlp parsed {ytdlp_count} videos"
        error = f"{source}; web fallback parsed {web_count} videos, but {expected_source} says {scan.expected_count} videos"
        if web_error:
            error += f"; web fallback failed: {web_error[:500]}"
        scan.reject(error)


def _enumerate_members(
    conn: sqlite3.Connection, job: _PlaylistJob, header: _HeaderResponse, opener: OpenerDirector,
    proxy_url: str, video_thumb_dir: Path, playlist_thumb_dir: Path,
) -> _Enumeration:
    ytdlp_error = ""
    try:
        videos, metadata = scan_playlist_ytdlp(job.playlist_id, job.cookie_file, proxy_url)
    except (ProxyUnavailableError, YouTubeAuthenticationError):
        raise
    except Exception as exc:
        videos, metadata = [], {}
        ytdlp_error = str(exc)
    ytdlp_expected = int(metadata.get("video_count") or 0)
    header_expected = int(header.metadata.get("video_count") or 0)
    ordinary = job.playlist_id != LIKED_VIDEOS_PLAYLIST_ID
    scan = _Enumeration(
        videos, metadata, header_expected or ytdlp_expected,
        ordinary and playlist_scan_requires_exact_count(header.metadata), header.diagnostics,
    )
    if ordinary and youtube_playlist_is_missing(header.page, header.metadata, ytdlp_error):
        scan.status = "missing"
        scan.error = "authenticated YouTube playlist request returned 404 (Requested entity was not found)"
    _apply_header(job.playlist_id, opener, header, metadata, video_thumb_dir, playlist_thumb_dir)
    if scan.status != "ok":
        return scan
    ytdlp_count = len(videos)
    if not header.metadata.get("has_video_count") and not ytdlp_expected:
        error = "skipping: YouTube playlist count unavailable"
        if ytdlp_error:
            error += f"; yt-dlp failed: {ytdlp_error[:500]}"
        elif ytdlp_count:
            error += f"; yt-dlp returned {ytdlp_count} entries without a reported playlist count"
        if scan.diagnostics:
            error += "; request diagnostics logged at debug level"
        scan.reject(error)
        return scan

    web_count, web_error = 0, ""
    if ytdlp_error or playlist_scan_is_incomplete(ytdlp_count, scan.expected_count):
        web_count, web_error = _web_fallback(conn, job, opener, proxy_url, scan, ytdlp_error)
        if scan.status != "ok":
            return scan
    _validate_members(
        scan, job.previous_count, "YouTube playlist header" if header_expected else "yt-dlp playlist metadata",
        ytdlp_count=ytdlp_count, ytdlp_error=ytdlp_error, web_count=web_count, web_error=web_error,
    )
    return scan


def _summary(
    job: _PlaylistJob, scan: _Enumeration, count: int, unavailable: int,
) -> str:
    message = f"{count} videos, {unavailable} unavailable"
    if scan.expected_count and not scan.exact_count_required and count < scan.expected_count:
        message += f"; {count} exposed of {scan.expected_count} reported"
    if job.scanned_before and count != job.previous_count:
        message += f"; count changed {job.previous_count} -> {count} ({count - job.previous_count:+d})"
    return message


def _save_likes(run: _PlaylistRun, job: _PlaylistJob, scan: _Enumeration) -> None:
    complete = not playlist_scan_is_incomplete(len(scan.videos), scan.expected_count)
    count, unavailable = save_liked_video_reactions(run.conn, scan.videos, replace=complete)
    message = _summary(job, scan, count, unavailable)
    if not complete:
        total = run.conn.execute("SELECT COUNT(*) FROM videos WHERE reaction = 'LIKE'").fetchone()[0]
        message += f"; partial result merged, {total} canonical likes retained"
    run.log(job, "info", message)


def _queue_followups(conn: sqlite3.Connection, job: _PlaylistJob, count: int) -> str:
    note = ""
    if count:
        result = enqueue_playlist_metadata_targets(
            conn, job.playlist_id, never_fetched_only=not job.manual, manual=job.manual,
        )
        queued = int(result["queued_count" if job.manual else "inserted_count"])
        if queued:
            note += f"; queued {queued} metadata items"
    placeholders = int(enqueue_placeholder_recovery_targets(conn, job.playlist_id)["inserted"])
    if placeholders:
        note += f"; queued {placeholders} placeholder recoveries"
    return note


def _save_members(run: _PlaylistRun, job: _PlaylistJob, scan: _Enumeration) -> bool:
    """Persist membership and related jobs together. Return whether dates can be collected."""
    conn = run.conn
    if scan.status == "missing":
        begin_write(conn)
        status = playlist_missing_status(conn, job.playlist_id)
        count, _ = save_playlist_missing_status(conn, job.playlist_id, status, scan.error)
        if status == "removed":
            run.log(job, "info", "confirmed removed after authenticated YouTube 404; "
                    "tombstone recorded and canonical playlist deleted")
        else:
            run.log(job, "info", f"marked unavailable after authenticated YouTube 404; preserved {count} videos")
        return False
    if scan.status == "error":
        if job.playlist_id != LIKED_VIDEOS_PLAYLIST_ID:
            save_playlist_scan_error(conn, job.playlist_id, scan.error)
        run.log_failure(job, scan.error, scan.diagnostics)
        return False
    if job.playlist_id == LIKED_VIDEOS_PLAYLIST_ID:
        _save_likes(run, job, scan)
        return True

    count, unavailable = save_playlist_scan(
        conn, job.playlist_id, scan.videos, scan.status, scan.error, playlist_metadata=scan.metadata,
    )
    result = conn.execute(
        "SELECT scan_status, scan_error FROM playlist_scans WHERE playlist_id=?", (job.playlist_id,),
    ).fetchone()
    if result and result["scan_status"] == "error":
        scan.reject(result["scan_error"])
        run.log_failure(job, scan.error, scan.diagnostics)
        return False
    if not conn.execute("SELECT 1 FROM playlists WHERE playlist_id=?", (job.playlist_id,)).fetchone():
        run.log(job, "info", "removed from library; accessible foreign playlist deleted")
        return False
    message = _summary(job, scan, count, unavailable)
    duplicates, occurrences = playlist_duplicate_counts(scan.videos)
    if occurrences:
        message += (
            f"; {occurrences} duplicate occurrence{'s' if occurrences != 1 else ''} "
            f"across {duplicates} video{'s' if duplicates != 1 else ''}"
        )
    run.log(job, "info", message + _queue_followups(conn, job, count))
    return True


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

            run = _PlaylistRun(runs, run_id, run_total)
            processed = 0
            while True:
                rows = playlist_scan_queue_rows(conn, limit=1, queue_id=requested_queue_id)
                if not rows or (limit and processed >= limit):
                    break
                if self._stop.is_set():
                    with conn:
                        runs.finish(run_id, status="stopped", message="Stop requested")
                        log_playlist_scan_event(conn, run_id, "warn", "Playlist scan stopped by request")
                    return

                row = rows[0]
                job = _PlaylistJob.from_row(row, cookie_file, processed + 1)
                opener = load_cookie_opener(job.cookie_file, proxy_url)
                current_queue_id = job.queue_id
                current_playlist_id = job.playlist_id
                if row["task_type"] == "discover":
                    try:
                        _discover(
                            run, job, mode=str(row["source_key"] or "all"), proxy_url=proxy_url,
                            timezone_name=timezone_name, stop=self._stop,
                        )
                    except FeedStopped:
                        continue
                else:
                    header = _fetch_header(job, opener, timezone_name)
                    if job.metadata_only:
                        _refresh_metadata(run, job, header)
                    else:
                        scan = _enumerate_members(
                            conn, job, header, opener, proxy_url, video_thumb_dir, playlist_thumb_dir,
                        )
                        with conn:
                            collect_dates = _save_members(run, job, scan)
                            run.log_collaboration(job, header.collaboration_diagnostics)
                        # Date lookups need committed membership. An interruption must leave the job retryable.
                        if date_config is not None and collect_dates and not self._stop.is_set():
                            collect_playlist_dates(
                                conn, dict(date_config, youtube_cookies=str(job.cookie_file)), job.playlist_id,
                                should_stop=self._stop.is_set, manual=job.manual_dates, run_id=run_id,
                            )
                        with conn:
                            run.acknowledge(job, failed=scan.status == "error")
                processed += 1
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
