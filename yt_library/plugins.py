"""Versioned optional plugin discovery and request dispatch."""

from __future__ import annotations

from collections.abc import (
    Callable,
    Collection,
    Iterable as IterableCollection,
    Mapping,
)
from contextlib import closing
from copy import deepcopy
from contextvars import copy_context
from functools import partial
import importlib.metadata as importlib_metadata
from itertools import islice
import json
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, NoReturn

from . import plugin_transport
from .database import connect
from .core import record_queue_rate_limit, record_youtube_access_failure
from .history_projection import HISTORY_EVENT_LIMIT, HistoryCancelled, HistoryLimitExceeded, provider_history_event_id
from .library.broadcasts import effective_broadcast_status_sql
from .library.clips import clip_bounds
from .links import youtube_video_url
from .plugin_storage import hosted_plugin_settings
from .plugin_transport import PluginYoutubeSession as PluginYoutubeSession, YOUTUBE_VIDEO_ID
from .request_pacing import QueueRateLimitStop, reports_http_429, stop_on_http_429
from .search_request import split_search_query
from .sources.youtube_access import YouTubeAuthenticationError
from .sources.ytdlp import youtube_ytdlp_access_error, ytdlp_session
from .search_hits import normalize_search_hit
from .storage import begin_write
from .storage.entities import upsert_video
from .time_utils import utc_now
from .worker_runs import WorkerRunRecorder


PLUGIN_API_VERSION = 2
PLUGIN_HOST_FEATURES = frozenset(
    {
        "library_video_lookup_v1",
        "library_history_snapshot_v1",
        "browser_pages_v1",
        "browser_page_paths_v1",
        "library_video_filter_metadata_v1",
        "history_occurrences_v1",
        "video_listen_occurrences_v1",
        "library_watch_summaries_v1",
        "browser_collection_filter_groups_v1",
        "browser_result_filter_groups_v1",
        "plugin_json_mutations_v1",
        "youtube_watch_session_v1",
        "youtube_ytdlp_v1",
        "youtube_next_session_v1",
        "my_activity_session_v1",
        "worker_followup_v1",
        "video_discovery_v1",
        "video_facet_result_cards_v1",
        "unified_search_cards_v1",
        "grouped_channel_search_v1",
        "playable_search_matches_v1",
        "search_hit_segments_v1",
        "standalone_search_cards_v1",
        "browser_collections_v1",
        "search_exclusions_v1",
        "search_phrases_v1",
        "search_prefixes_v1",
        "browser_collection_item_details_v1",
        "plugin_search_filters_v1",
        "youtube_account_identity_v1",
        "partial_video_search_v1",
        "youtube_browse_session_v1",
        "my_activity_watch_pages_v1",
        "browser_collection_sections_v1",
        "browser_collection_headers_v1",
        "browser_worker_actions_v1",
        "admin_select_settings_v1",
        "worker_outcome_scopes_v1",
        "broadcast_retry_window_v1",
        "browser_video_card_artwork_v1",
    }
)
PLUGIN_ENTRY_POINT_GROUP = "yt_library.plugins"
PLUGIN_ID = re.compile(r"^[a-z][a-z0-9_-]*$")
PLUGIN_PROCESS_ID = re.compile(r"^[a-z][a-z0-9_-]{0,79}$")
PLUGIN_BROWSER_ASSET_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
PLUGIN_BROWSER_ASSET_TYPES = {"script", "style"}
PLUGIN_PROCESS_SERVICES = {"local", "youtube", "archivarix"}
PLUGIN_ADMIN_SURFACES = {"none", "basic", "advanced"}
PLUGIN_ADMIN_PLACEMENTS = {"plugin", "videos"}
PLUGIN_ADMIN_METRIC_FORMATS = {"integer", "bytes"}
PLUGIN_ADMIN_METRIC_LIMIT = 12
PLUGIN_ADMIN_SETTING_LIMIT = 12
PLUGIN_ADMIN_OPTION_LIMIT = 256
PLUGIN_TASK_LIMIT = 250_000
PLUGIN_TASK_PAYLOAD_BYTES = 64 * 1024
PLUGIN_JSON_REQUEST_BYTES = 64 * 1024
PLUGIN_NAVIGATION_GROUP_LIMIT = 10_000
PLUGIN_NAVIGATION_MEMBERSHIP_LIMIT = 250_000
PLUGIN_PLAYLIST_GROUP_KEY_PREFIX = "plugin:"
PLUGIN_CHANNEL_GROUP_KEY_PREFIX = "plugin-channel:"
PLUGIN_YTDLP_HOST_OPTIONS = frozenset(
    {
        "cookiefile",
        "cookiesfrombrowser",
        "extractor_args",
        "extractor_retries",
        "fragment_retries",
        "geo_verification_proxy",
        "http_headers",
        "logger",
        "noprogress",
        "postprocessor_hooks",
        "progress_hooks",
        "proxy",
        "quiet",
        "retries",
        "socket_timeout",
        "source_address",
    }
)


class DisabledSearchPluginError(LookupError):
    """An open search page still references an administratively disabled plugin."""


class PartialVideoSearchError(RuntimeError):
    """A provider can establish presence, but cannot safely match its text."""

    def __init__(self, message: str, video_ids: frozenset[str]) -> None:
        super().__init__(message)
        self.video_ids = video_ids


@dataclass(frozen=True)
class PluginContext:
    """Narrow host services made available to an activated plugin."""

    root: Path
    config_path: Path
    plugin_id: str
    plugin_config: dict[str, Any]
    host_features: frozenset[str]
    _library_video_lookup: (
        Callable[[tuple[str, ...]], Iterable[dict[str, Any]]] | None
    ) = None
    _youtube_session_factory: Callable[[str], PluginYoutubeSession] | None = None
    _my_activity_session_factory: Callable[[], Any] | None = None
    _youtube_account_identity: Callable[[], dict[str, str]] | None = None
    _youtube_browse_session_factory: Callable[[str], Any] | None = None
    _library_history_snapshot: Callable[..., dict[str, Any]] | None = None
    _library_watch_lookup: Callable[[list[dict[str, Any]]], dict[str, dict[str, Any]]] | None = None

    def library_watch_summaries(self, listens: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        """Return separate native watch summaries for the supplied listening occurrences."""
        from .history_projection import normalize_events

        if not self._library_watch_lookup:
            return {}
        events = normalize_events(self.plugin_id, listens)
        if len({row["video_id"] for row in events}) > 5000:
            raise ValueError("Watch summaries accept at most 5000 tracks")
        return self._library_watch_lookup(events) if events else {}

    def library_history_snapshot(
        self, *, max_rows: int = HISTORY_EVENT_LIMIT, stop_requested: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Return detached reconciled occurrences and evidence, never a database handle."""
        if not callable(self._library_history_snapshot):
            raise RuntimeError("Library history snapshots are unavailable")
        return self._library_history_snapshot(max_rows=max_rows, stop_requested=stop_requested)

    def resolve_path(self, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.config_path.resolve().parent / path

    def library_videos(
        self,
        video_ids: Iterable[str],
    ) -> tuple[dict[str, Any], ...]:
        """Return bounded canonical video metadata for explicit IDs."""

        if isinstance(video_ids, (str, bytes)):
            raise TypeError("Plugin library video lookup requires an iterable of IDs")
        normalized = tuple(
            dict.fromkeys(str(value or "").strip() for value in video_ids)
        )
        normalized = tuple(value for value in normalized if value)
        if len(normalized) > PLUGIN_TASK_LIMIT:
            raise ValueError(
                f"Plugin library video lookup accepts at most {PLUGIN_TASK_LIMIT} IDs"
            )
        invalid = next(
            (value for value in normalized if not YOUTUBE_VIDEO_ID.fullmatch(value)),
            None,
        )
        if invalid is not None:
            raise ValueError(f"Invalid YouTube video ID: {invalid}")
        if not normalized or not callable(self._library_video_lookup):
            return ()
        return tuple(self._library_video_lookup(normalized))

    def youtube_video_session(self, video_id: str, *, comment_id: str = "") -> PluginYoutubeSession:
        """Open a bounded authenticated session for one YouTube watch page."""

        if not callable(self._youtube_session_factory):
            raise RuntimeError("YouTube video sessions are unavailable")
        with plugin_transport.worker_youtube_session():
            if comment_id:
                return self._youtube_session_factory(video_id, comment_id=comment_id)
            return self._youtube_session_factory(video_id)

    def my_activity_session(self) -> Any:
        if not callable(self._my_activity_session_factory):
            raise RuntimeError("My Activity sessions are unavailable")
        return self._my_activity_session_factory()

    def youtube_browse_session(self, origin: str = "https://www.youtube.com") -> Any:
        """Open a host-authenticated, read-only browse client at an allowed origin."""
        if not callable(self._youtube_browse_session_factory):
            raise RuntimeError("YouTube browse sessions are unavailable")
        with plugin_transport.worker_youtube_session():
            return self._youtube_browse_session_factory(origin)

    def youtube_account_identity(self) -> dict[str, str]:
        """Resolve the active cookie account's channel without exposing credentials."""
        if not callable(self._youtube_account_identity):
            raise RuntimeError("YouTube account identity is unavailable")
        return self._youtube_account_identity()


def _library_watch_summaries(db_path: Path, events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    from .history_projection import watch_summaries

    conn = connect(db_path)
    try:
        return watch_summaries(conn, events)
    finally:
        conn.close()


def _library_videos_by_id(
    db_path: Path,
    video_ids: tuple[str, ...],
) -> tuple[dict[str, Any], ...]:
    from .core import video_availability_category_sql

    rows: list[dict[str, Any]] = []
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        for start in range(0, len(video_ids), 500):
            batch = video_ids[start : start + 500]
            placeholders = ",".join("?" for _value in batch)
            rows.extend(
                dict(row)
                for row in conn.execute(
                    f"""
                    SELECT video_id, title, COALESCE(channel_id, '') AS channel_id,
                           upload_date, availability, is_playable, video_type, reaction,
                           {video_availability_category_sql()} AS availability_category,
                           EXISTS(SELECT 1 FROM playlist_items pi
                                  WHERE pi.video_id = videos.video_id) AS playlist_member,
                           {effective_broadcast_status_sql('')} AS broadcast_status, broadcast_started_at,
                           broadcast_ended_at, broadcast_status_checked_at
                    FROM videos
                    WHERE video_id IN ({placeholders})
                    ORDER BY video_id
                    """,
                    batch,
                )
            )
    finally:
        conn.close()
    return tuple(sorted(rows, key=lambda row: str(row["video_id"])))


class PluginPlanningContext:
    """Bounded read-only library information available while planning tasks."""

    broadcast_retry_window = timedelta(hours=72)

    def __init__(self, conn: sqlite3.Connection, plugin_id: str) -> None:
        self._conn = conn
        self.plugin_id = plugin_id

    def library_videos(self) -> Iterable[dict[str, Any]]:
        yield from self._video_rows("", ())

    def recently_ended_videos(self, *, since: datetime, through: datetime) -> Iterable[dict[str, Any]]:
        """Return known ended livestreams in the requested window, excluding unavailable videos."""
        yield from self._video_rows(
            """AND video_type = 'livestream' AND broadcast_status = 'ended'
            AND substr(broadcast_ended_at, 11, 1) = 'T'
            AND (substr(broadcast_ended_at, -1) = 'Z' OR substr(broadcast_ended_at, -6, 1) IN ('+', '-'))
            AND julianday(broadcast_ended_at) BETWEEN julianday(?) AND julianday(?)
            AND is_playable IS NOT 0
            AND (availability NOT IN ('unavailable', 'deleted', 'removed', 'needs_auth', 'premium_only', 'private')
                 OR (availability = 'private' AND is_playable = 1))""",
            (since.isoformat(), through.isoformat()),
        )

    def _video_rows(self, where: str, args: tuple[str, ...]) -> Iterable[dict[str, Any]]:
        rows = self._conn.execute(
            f"""
            SELECT video_id, title, COALESCE(channel_id, '') AS channel_id,
                   upload_date, availability, is_playable,
                   video_type, {effective_broadcast_status_sql('')} AS broadcast_status, broadcast_started_at,
                   broadcast_ended_at, broadcast_status_checked_at
            FROM videos
            WHERE video_id <> '' {where}
            ORDER BY video_id
            """, args,
        )
        for row in rows:
            yield dict(row)

    def library_clips(self) -> Iterable[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT c.clip_id,
                   c.title,
                   c.source_video_id,
                   COALESCE(v.title, '') AS source_title,
                   c.start_ms,
                   c.end_ms,
                   c.availability
            FROM clips c
            LEFT JOIN videos v ON v.video_id = c.source_video_id
            WHERE c.clip_id <> ''
            ORDER BY c.clip_id
            """
        )
        for row in rows:
            yield dict(row)

    def latest_worker_outcomes(
        self, worker_id: str, *, scope: str | None = None, include_unscoped: bool = False,
        subject_ids: Iterable[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        normalized_worker_id = _plugin_identifier(worker_id, "plugin worker ID")
        scope_filter = ""
        args = [self.plugin_id, normalized_worker_id]
        if scope is not None:
            scope_filter = "AND outcome_scope IN (?, '')" if include_unscoped else "AND outcome_scope = ?"
            args.append(scope)
        ids = list(dict.fromkeys(subject_ids)) if subject_ids is not None else None
        batches = [None] if ids is None else [ids[i:i + 500] for i in range(0, len(ids), 500)]
        return {
            str(row["subject_id"]): dict(row)
            for batch in batches
            for row in self._conn.execute(
                f"""
                SELECT subject_id, outcome, status, finished_at, message, outcome_scope
                FROM (
                  SELECT subject_id, outcome, status, finished_at, message, outcome_scope,
                         ROW_NUMBER() OVER (
                           PARTITION BY subject_id
                           ORDER BY started_at DESC, run_id DESC
                         ) AS rank
                  FROM plugin_worker_runs
                  WHERE plugin_id = ? AND worker_id = ? AND subject_id <> '' {scope_filter}
                  {"" if batch is None else "AND subject_id IN (" + ",".join("?" for _ in batch) + ")"}
                )
                WHERE rank = 1
                """,
                (*args, *(batch or ())),
            )
        }


def _discovered_video_titles(videos: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Finish bounded plugin iteration and take the first title per ID before writing."""
    titles: dict[str, str] = {}
    for index, row in enumerate(videos):
        if index >= 1000:
            raise ValueError("At most 1000 videos may be discovered per call")
        video_id = str(row.get("video_id") or "") if isinstance(row, Mapping) else ""
        if not YOUTUBE_VIDEO_ID.fullmatch(video_id):
            raise ValueError("Discovered videos require valid YouTube IDs")
        if video_id not in titles:
            titles[video_id] = str(row.get("title") or "")[:2000]
    return titles


class PluginWorkerRuntime:
    """Host-owned logging and cancellation surface for one plugin task."""

    def __init__(
        self,
        db_path: Path,
        *,
        run_id: str,
        queue_id: int,
        plugin_id: str,
        worker_id: str,
        subject_id: str,
        stop_event: threading.Event,
        service: str = "local",
        cookie_file: Path | None = None,
        proxy_url: str = "",
    ) -> None:
        self.run_id = run_id
        self.queue_id = queue_id
        self.plugin_id = plugin_id
        self.worker_id = worker_id
        self.subject_id = subject_id
        self._db_path = db_path
        self._stop_event = stop_event
        self._service = service
        self._cookie_file = Path(cookie_file) if cookie_file is not None else None
        self._proxy_url = str(proxy_url or "")
        self._manager: PluginManager | None = None

    def enqueue_process(self, worker_id: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Plan follow-up work belonging to this same plugin."""
        if self._manager is None:
            raise RuntimeError("Plugin follow-up planning is unavailable")
        conn = connect(self._db_path)
        try:
            with conn:
                return self._manager.enqueue_process(
                    conn, self.plugin_id, worker_id, params, manual=False,
                )
        finally:
            conn.close()

    def discover_videos(self, videos: Iterable[Mapping[str, Any]]) -> int:
        """Add explicit discovered identities and queue metadata only for new videos."""
        from .core import enqueue_metadata_item

        titles = _discovered_video_titles(videos)
        if not titles:
            return 0
        added = 0
        with closing(connect(self._db_path)) as conn, conn:
            begin_write(conn)
            for video_id, title in titles.items():
                if conn.execute("SELECT 1 FROM videos WHERE video_id=?", (video_id,)).fetchone():
                    continue
                upsert_video(conn, video_id, title=title, source="provided")
                enqueue_metadata_item(
                    conn, video_id=video_id, current_title=title,
                    metadata_source="provided", source_key=f"plugin:{self.plugin_id}",
                    manual=False,
                )
                added += 1
        return added

    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def log(self, level: str, message: str, *, subject_id: str = "") -> None:
        normalized_level = str(level or "info").strip().lower()[:40] or "info"
        normalized_message = _worker_message(message)
        with closing(connect(self._db_path)) as conn, conn:
            self._write_log(conn, normalized_level, normalized_message, subject_id or self.subject_id)

        if normalized_level in {"warn", "warning", "error"} and plugin_transport.current_youtube_worker.get() is self:
            self._check_reported_rate_limit(normalized_message)

    def _write_log(self, conn: sqlite3.Connection, level: str, message: str, subject_id: str) -> None:
        conn.execute(
            """
            INSERT INTO plugin_worker_log(
              run_id, plugin_id, worker_id, created_at, level, subject_id, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (self.run_id, self.plugin_id, self.worker_id, utc_now(), level, str(subject_id).strip()[:500], message),
        )

    def _check_reported_rate_limit(self, message: str) -> None:
        if reports_http_429(message):
            raise QueueRateLimitStop(f"Plugin {self.plugin_id}/{self.worker_id} reported HTTP 429 (Too Many Requests).")

    def _interrupt_access_failure(self, failure: YouTubeAuthenticationError | QueueRateLimitStop) -> NoReturn:
        conn = connect(self._db_path)
        try:
            with conn:
                if isinstance(failure, QueueRateLimitStop):
                    record_queue_rate_limit(conn, failure)
                else:
                    record_youtube_access_failure(conn, failure)
        finally:
            conn.close()
        self._stop_event.set()
        raise PluginWorkerStopped(str(failure)) from failure

    def run_youtube_ytdlp(
        self,
        video_id: str,
        options: Mapping[str, Any],
        *,
        download: bool,
    ) -> dict[str, Any]:
        """Run a bounded yt-dlp request with host-owned YouTube policy."""
        if self._service != "youtube":
            raise RuntimeError(
                "youtube_ytdlp_v1 is available only to YouTube plugin workers"
            )
        normalized_video_id = str(video_id or "").strip()
        if not YOUTUBE_VIDEO_ID.fullmatch(normalized_video_id):
            raise ValueError(
                f"Expected an 11-character YouTube video ID: {normalized_video_id}"
            )
        if not isinstance(options, Mapping):
            raise TypeError("yt-dlp options must be a mapping")
        protected = sorted(PLUGIN_YTDLP_HOST_OPTIONS.intersection(options))
        if protected:
            raise ValueError(
                "Plugin yt-dlp options may not override host policy: "
                + ", ".join(protected)
            )
        if self.stop_requested():
            raise PluginWorkerStopped("Stopped before yt-dlp retrieval started")
        runtime = self

        def check_access(message: str) -> None:
            failure = youtube_ytdlp_access_error(message, has_cookies=session.cookie_file is not None)
            if failure:
                self._interrupt_access_failure(failure)

        class PluginYtdlpLogger:
            def debug(self, message: str) -> None:
                text = str(message or "")
                if text.startswith("[download]") and "Destination:" in text:
                    runtime.log("debug", text)

            def info(self, message: str) -> None:
                self.debug(message)

            def warning(self, message: str) -> None:
                runtime.log("warn", str(message or ""))
                check_access(str(message or ""))

            def error(self, message: str) -> None:
                runtime.log("error", str(message or ""))
                check_access(str(message or ""))

        def stop_hook(_status: dict[str, Any]) -> None:
            if runtime.stop_requested():
                raise PluginWorkerStopped("Stopped during yt-dlp retrieval")

        try:
            with ytdlp_session(self._cookie_file, self._proxy_url) as session:
                host_options = {
                    **options,
                    "extractor_retries": 2,
                    "fragment_retries": 3,
                    "logger": PluginYtdlpLogger(),
                    "noprogress": True,
                    "progress_hooks": [stop_hook],
                    "retries": 2,
                    "socket_timeout": 30,
                }
                try:
                    info = session.extract(youtube_video_url(normalized_video_id), host_options, download=download)
                except Exception as exc:
                    if not self.stop_requested():
                        check_access(str(exc))
                    raise
            if self.stop_requested():
                raise PluginWorkerStopped("Stopped after yt-dlp retrieval")
        except Exception as exc:
            if self.stop_requested() and not isinstance(exc, PluginWorkerStopped):
                raise PluginWorkerStopped("Stopped during yt-dlp retrieval") from exc
            raise
        if not isinstance(info, Mapping):
            raise RuntimeError("yt-dlp returned no video information")
        return dict(info)


class PluginWorkerStopped(RuntimeError):
    """Host-owned cooperative cancellation for a plugin worker."""


@dataclass
class _PluginRecord:
    plugin_id: str
    configured: dict[str, Any]
    instance: Any | None = None
    state: str = "configured"
    message: str = ""
    required_host_features: frozenset[str] = frozenset()
    capabilities: frozenset[str] = frozenset()
    browser_assets: tuple[dict[str, str], ...] = ()
    static_processes: tuple[dict[str, Any], ...] | None = ()

    def worker_processes(self) -> list[dict[str, Any]]:
        if self.static_processes is None:
            try:
                return _worker_processes(self.instance, self.instance.worker_processes)
            except Exception as exc:
                raise RuntimeError(
                    f"Worker declarations failed for {self.plugin_id}: {_plugin_diagnostic(exc)}"
                ) from exc
        return [deepcopy(process) for process in self.static_processes]


def _installed_entry_points() -> list[Any]:
    discovered = importlib_metadata.entry_points()
    if hasattr(discovered, "select"):
        return list(discovered.select(group=PLUGIN_ENTRY_POINT_GROUP))
    return list(discovered.get(PLUGIN_ENTRY_POINT_GROUP, ()))


def _browser_assets(instance: Any) -> list[dict[str, str]]:
    assets: list[dict[str, str]] = []
    for value in getattr(instance, "browser_assets", ()):
        if not isinstance(value, dict):
            raise TypeError("Plugin browser assets must be objects")
        path = str(value.get("path") or "")
        asset_type = str(value.get("type") or "")
        if (
            not PLUGIN_BROWSER_ASSET_PATH.fullmatch(path)
            or ".." in path.split("/")
            or asset_type not in PLUGIN_BROWSER_ASSET_TYPES
        ):
            raise ValueError(f"Invalid plugin browser asset: {path or '<missing>'}")
        assets.append({"path": path, "type": asset_type})
    if assets and not callable(getattr(instance, "handle_browser_asset", None)):
        raise TypeError("Plugin browser assets require handle_browser_asset")
    return assets


def _browser_collection(plugin_id: str, instance: Any) -> dict[str, Any] | None:
    value = getattr(instance, "browser_collection", None)
    if value is None:
        return None
    if not isinstance(value, dict) or not str(value.get("label") or "").strip():
        raise ValueError("Plugin browser collection requires a label")
    if plugin_id in {"search", "videos", "clips", "playlists", "channels", "history", "admin", "api", "plugins"}:
        raise ValueError("Plugin browser collection conflicts with a host route")
    result = {"path": f"/{plugin_id}", "label": str(value["label"]).strip()}
    if "item_details" in value and type(value["item_details"]) is not bool:
        raise ValueError("Plugin browser collection item_details must be boolean")
    if value.get("item_details") is True:
        result["itemDetails"] = True
    if "section" in value:
        section = str(value["section"]).strip()
        if not section or len(section) > 80:
            raise ValueError("Plugin browser collection section requires 1-80 characters")
        result["section"] = section
    return result


def _browser_page(plugin_id: str, instance: Any) -> dict[str, str] | None:
    value = getattr(instance, "browser_page", None)
    if value is None:
        return None
    if getattr(instance, "browser_collection", None) is not None:
        raise ValueError("A plugin cannot declare both a page and a collection")
    from types import SimpleNamespace
    result = _browser_collection(plugin_id, SimpleNamespace(browser_collection=value))
    if "path" in value:
        path = value["path"]
        if not isinstance(path, str) or not re.fullmatch(r"/[a-z][a-z0-9_-]{0,79}", path):
            raise ValueError("Plugin page path must be a single local route")
        _browser_collection(path[1:], SimpleNamespace(browser_collection=value))
        result["path"] = path
    return result


def plugin_json_bytes(value: Any) -> bytes:
    """Encode values the browser can actually read, including nested plugin data."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _plugin_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Pin validated, detached provider data before including it in a shared response."""
    return json.loads(plugin_json_bytes(payload))


def plugin_message(value: Any) -> str:
    """Keep a provider diagnostic displayable even when its original text is malformed."""
    return str(value).encode("utf-8", errors="replace").decode("utf-8")


def _plugin_diagnostic(exc: Exception) -> str:
    return plugin_message(f"{type(exc).__name__}: {exc}")


def _search_text(value: Any) -> str:
    text = str(value or "")
    text.encode("utf-8")
    return text


def _asset_error(message: str) -> bytes:
    return plugin_json_bytes({"error": message})


def _plugin_items(items: Iterable[Any], label: str) -> Iterable[Any]:
    """Contain lazy provider failures without wrapping the host's validation or database work."""
    try:
        yield from items
    except Exception as exc:
        raise RuntimeError(f"Plugin {label} failed: {_plugin_diagnostic(exc)}") from exc


def _normalized_video_ids(value: Any, label: str) -> frozenset[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, IterableCollection):
        raise TypeError(f"Plugin {label} must be an iterable of video IDs")
    return frozenset(
        video_id
        for item in _plugin_items(value, label)
        if (video_id := _search_text(item).strip())
    )


def _normalized_video_projections(
    value: Any,
    requested_video_ids: Collection[str],
) -> dict[str, dict[str, str]]:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(
        value, IterableCollection
    ):
        raise TypeError("Plugin video projections must be an iterable of objects")
    requested = frozenset(requested_video_ids)
    projections: dict[str, dict[str, str]] = {}
    for item in _plugin_items(value, "video projection"):
        if not isinstance(item, Mapping):
            raise TypeError("Plugin video projections must be objects")
        video_id = str(item.get("video_id") or "").strip()
        if not video_id:
            raise ValueError("Plugin video projections require video_id")
        if video_id not in requested:
            raise ValueError("Plugin returned an unrequested video projection")
        if video_id in projections:
            raise ValueError("Plugin returned duplicate video projections")
        projections[video_id] = {
            "video_id": video_id,
            "title": _search_text(item.get("title")).strip(),
        }
    return projections


def _plugin_navigation_group_key(
    plugin_id: str,
    group_key: str,
    prefix: str,
) -> str:
    return f"{prefix}{plugin_id}:{group_key}"


def _normalized_navigation_group_projection(
    plugin_id: str,
    value: Any,
    *,
    domain: str,
    identifier_field: str,
    key_prefix: str,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"Plugin {domain}-group projection must be an object")
    raw_groups = value.get("groups")
    if isinstance(raw_groups, (str, bytes, Mapping)) or not isinstance(
        raw_groups, IterableCollection
    ):
        raise TypeError(f"Plugin {domain} groups must be an iterable of objects")
    raw_memberships = value.get("memberships")
    if isinstance(raw_memberships, (str, bytes, Mapping)) or not isinstance(
        raw_memberships, IterableCollection
    ):
        raise TypeError(
            f"Plugin {domain} memberships must be an iterable of objects"
        )

    groups: list[dict[str, Any]] = []
    raw_parents: dict[str, str | None] = {}
    unmatched_group_key: str | None = None
    for item in raw_groups:
        if len(groups) >= PLUGIN_NAVIGATION_GROUP_LIMIT:
            raise ValueError(
                "Plugin returned more than "
                f"{PLUGIN_NAVIGATION_GROUP_LIMIT} {domain} groups"
            )
        if not isinstance(item, Mapping):
            raise TypeError(f"Plugin {domain} groups must be objects")
        group_key = str(item.get("group_key") or "").strip()
        name = str(item.get("name") or "").strip()
        parent_value = item.get("parent_key")
        parent_key = str(parent_value or "").strip() or None
        if not group_key or len(group_key) > 500 or any(ord(char) < 32 for char in group_key):
            raise ValueError(f"Plugin {domain} groups require a valid group_key")
        if group_key in raw_parents:
            raise ValueError(f"Plugin returned duplicate {domain} group keys")
        if not name or len(name) > 2_000:
            raise ValueError(f"Plugin {domain} groups require a valid name")
        try:
            position = int(item.get("position") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Plugin {domain} group positions must be integers"
            ) from exc
        if position < 0:
            raise ValueError(
                f"Plugin {domain} group positions must be nonnegative"
            )
        include_unmatched = item.get("include_unmatched", False)
        if not isinstance(include_unmatched, bool):
            raise TypeError(
                f"Plugin {domain} group include_unmatched must be a boolean"
            )
        if include_unmatched:
            if unmatched_group_key is not None:
                raise ValueError(
                    f"Plugin returned multiple unmatched {domain} groups"
                )
            unmatched_group_key = group_key
        icon = str(item.get("icon") or "")[:10_000]
        raw_parents[group_key] = parent_key
        group = {
            "group_key": _plugin_navigation_group_key(
                plugin_id, group_key, key_prefix
            ),
            "name": name,
            "parent_key": (
                _plugin_navigation_group_key(
                    plugin_id, parent_key, key_prefix
                )
                if parent_key
                else None
            ),
            "position": position,
            "icon": icon,
            "source_plugin_id": plugin_id,
        }
        if include_unmatched:
            group["include_unmatched"] = True
        groups.append(group)
    validated: set[str] = set()
    for group_key, parent_key in raw_parents.items():
        if parent_key is not None and parent_key not in raw_parents:
            raise ValueError(
                f"Plugin {domain} group {group_key!r} references a missing parent"
            )
        seen: set[str] = set()
        current: str | None = group_key
        while current is not None and current not in validated:
            if current in seen:
                raise ValueError(
                    f"Plugin {domain} group hierarchy contains a cycle"
                )
            seen.add(current)
            current = raw_parents.get(current)
        validated.update(seen)

    memberships: list[dict[str, Any]] = []
    seen_memberships: set[tuple[str, str]] = set()
    for item in raw_memberships:
        if len(memberships) >= PLUGIN_NAVIGATION_MEMBERSHIP_LIMIT:
            raise ValueError(
                "Plugin returned more than "
                f"{PLUGIN_NAVIGATION_MEMBERSHIP_LIMIT} {domain} memberships"
            )
        if not isinstance(item, Mapping):
            raise TypeError(f"Plugin {domain} memberships must be objects")
        group_key = str(item.get("group_key") or "").strip()
        identifier = str(item.get(identifier_field) or "").strip()
        if group_key not in raw_parents:
            raise ValueError(
                f"Plugin {domain} membership references an unknown group"
            )
        if not identifier or len(identifier) > 500:
            raise ValueError(
                f"Plugin {domain} memberships require {identifier_field}"
            )
        membership_key = (group_key, identifier)
        if membership_key in seen_memberships:
            raise ValueError(f"Plugin returned duplicate {domain} memberships")
        try:
            position = int(item.get("position") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Plugin {domain} membership positions must be integers"
            ) from exc
        if position < 0:
            raise ValueError(
                f"Plugin {domain} membership positions must be nonnegative"
            )
        seen_memberships.add(membership_key)
        memberships.append(
            {
                "group_key": _plugin_navigation_group_key(
                    plugin_id, group_key, key_prefix
                ),
                identifier_field: identifier,
                "position": position,
                "source_plugin_id": plugin_id,
            }
        )
    if unmatched_group_key is not None and any(
        membership[0] == unmatched_group_key for membership in seen_memberships
    ):
        raise ValueError(
            f"Plugin unmatched {domain} group cannot declare memberships"
        )
    return {
        "plugin_id": plugin_id,
        "revision": str(value.get("revision") or "")[:500],
        "groups": groups,
        "memberships": memberships,
    }


def _navigation_memberships_for_known_identifiers(
    projection: Mapping[str, Any],
    known: frozenset[str] | None,
    *,
    identifier_field: str,
) -> list[dict[str, Any]]:
    memberships = [
        dict(membership)
        for membership in projection["memberships"]
        if known is None or membership[identifier_field] in known
    ]
    if known is None:
        return memberships
    unmatched_groups = [
        group for group in projection["groups"] if group.get("include_unmatched") is True
    ]
    if not unmatched_groups:
        return memberships
    assigned = {
        str(membership[identifier_field])
        for membership in projection["memberships"]
        if membership[identifier_field] in known
    }
    unmatched_ids = sorted(known - assigned)
    if len(memberships) + len(unmatched_ids) > PLUGIN_NAVIGATION_MEMBERSHIP_LIMIT:
        raise ValueError(
            "Plugin projection expands beyond the navigation membership limit"
        )
    unmatched_group = unmatched_groups[0]
    memberships.extend(
        {
            "group_key": unmatched_group["group_key"],
            identifier_field: identifier,
            "position": position,
            "source_plugin_id": unmatched_group["source_plugin_id"],
        }
        for position, identifier in enumerate(unmatched_ids)
    )
    return memberships


def _normalized_playlist_group_projection(
    plugin_id: str,
    value: Any,
) -> dict[str, Any]:
    return _normalized_navigation_group_projection(
        plugin_id,
        value,
        domain="playlist",
        identifier_field="playlist_id",
        key_prefix=PLUGIN_PLAYLIST_GROUP_KEY_PREFIX,
    )


def _normalized_channel_group_projection(
    plugin_id: str,
    value: Any,
) -> dict[str, Any]:
    return _normalized_navigation_group_projection(
        plugin_id,
        value,
        domain="channel",
        identifier_field="channel_id",
        key_prefix=PLUGIN_CHANNEL_GROUP_KEY_PREFIX,
    )


def _short_text(value: Any, *, maximum: int) -> str:
    return str(value or "").strip()[:maximum]


def _plugin_identifier(value: Any, label: str) -> str:
    identifier = str(value or "").strip()
    if not PLUGIN_PROCESS_ID.fullmatch(identifier):
        raise ValueError(f"Invalid {label}: {identifier[:80] or '<missing>'}")
    return identifier


def _plugin_admin_metrics(raw_metrics: Any) -> list[dict[str, Any]]:
    if raw_metrics is None:
        return []
    if isinstance(raw_metrics, (str, bytes, Mapping)) or not isinstance(
        raw_metrics, IterableCollection
    ):
        raise TypeError("Plugin admin metrics must be an iterable of objects")
    raw_metrics = list(islice(raw_metrics, PLUGIN_ADMIN_METRIC_LIMIT + 1))
    if len(raw_metrics) > PLUGIN_ADMIN_METRIC_LIMIT:
        raise ValueError(
            f"Plugins may expose at most {PLUGIN_ADMIN_METRIC_LIMIT} admin metrics"
        )
    metrics: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_metric in raw_metrics:
        if not isinstance(raw_metric, Mapping):
            raise TypeError("Plugin admin metrics must be objects")
        metric_id = _plugin_identifier(raw_metric.get("id"), "plugin admin metric ID")
        if metric_id in seen:
            raise ValueError(f"Duplicate plugin admin metric ID: {metric_id}")
        seen.add(metric_id)
        label = _short_text(raw_metric.get("label"), maximum=120)
        if not label:
            raise ValueError(f"Plugin admin metric {metric_id} requires a label")
        metric_format = _short_text(
            raw_metric.get("format") or "integer", maximum=20
        ).lower()
        if metric_format not in PLUGIN_ADMIN_METRIC_FORMATS:
            raise ValueError(
                f"Invalid plugin admin metric format for {metric_id}: {metric_format}"
            )
        value = raw_metric.get("value")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(
                f"Plugin admin metric {metric_id} value must be a nonnegative integer"
            )
        metrics.append(
            {
                "id": metric_id,
                "label": label,
                "value": value,
                "format": metric_format,
                "description": _short_text(
                    raw_metric.get("description"), maximum=250
                ),
            }
        )
    return metrics


def _plugin_admin_settings(instance: Any) -> list[dict[str, Any]]:
    declare = getattr(instance, "admin_select_settings", None)
    if not callable(declare):
        return []
    raw_settings = list(islice(declare(), PLUGIN_ADMIN_SETTING_LIMIT + 1))
    if len(raw_settings) > PLUGIN_ADMIN_SETTING_LIMIT:
        raise ValueError("Too many plugin settings")
    settings = []
    seen = set()
    for raw in raw_settings:
        key = _plugin_identifier(raw["id"], "plugin setting ID")
        if key in seen:
            raise ValueError("Invalid or duplicate plugin setting ID")
        seen.add(key)
        options = list(islice(raw["options"], PLUGIN_ADMIN_OPTION_LIMIT + 1))
        if not 1 <= len(options) <= PLUGIN_ADMIN_OPTION_LIMIT:
            raise ValueError("Invalid number of plugin setting options")
        normalized = [
            {"value": str(option["value"] or "").strip(),
             "label": _short_text(option["label"], maximum=120)}
            for option in options
        ]
        values = {item["value"] for item in normalized}
        value = raw["value"]
        if any(not v or len(v) > 80 for v in values) or len(values) != len(options) or value not in values:
            raise ValueError("Invalid options or value for plugin setting")
        settings.append({
            "id": key, "value": value, "options": normalized,
            "label": _short_text(raw["label"], maximum=120),
            "description": _short_text(raw.get("description"), maximum=250),
        })
    return settings


def _plugin_admin_inputs(
    worker_id: str,
    action_id: str,
    raw_inputs: Any,
) -> list[dict[str, Any]]:
    if raw_inputs is None:
        return []
    if isinstance(raw_inputs, (str, bytes, Mapping)) or not isinstance(
        raw_inputs, IterableCollection
    ):
        raise TypeError(
            f"Plugin worker process {worker_id} admin action {action_id} "
            "inputs must be iterable"
        )
    inputs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_input in raw_inputs:
        if not isinstance(raw_input, Mapping):
            raise TypeError("Plugin admin action inputs must be objects")
        name = _plugin_identifier(raw_input.get("name"), "plugin admin input name")
        if name in seen:
            raise ValueError(f"Duplicate plugin admin input name: {name}")
        seen.add(name)
        label = _short_text(raw_input.get("label") or name, maximum=120)
        try:
            max_length = int(
                raw_input.get("max_length", raw_input.get("maxLength", 500))
            )
        except (TypeError, ValueError):
            max_length = 500
        inputs.append(
            {
                "name": name,
                "label": label,
                "placeholder": _short_text(
                    raw_input.get("placeholder"), maximum=250
                ),
                "required": raw_input.get("required") is True,
                "maxLength": max(1, min(2000, max_length)),
            }
        )
    return inputs


def _plugin_admin_actions(
    worker_id: str,
    raw_process: Mapping[str, Any],
    *,
    process_name: str,
    process_description: str,
    legacy_surface: str,
    legacy_button_label: str,
    legacy_confirm: str,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    seen: set[str] = set()
    if legacy_surface != "none":
        actions.append(
            {
                "id": "default",
                "placement": "plugin",
                "surface": legacy_surface,
                "buttonLabel": legacy_button_label,
                "description": process_description,
                "confirm": legacy_confirm,
                "inputs": [],
            }
        )
        seen.add("default")
    raw_actions = raw_process.get("admin_actions", raw_process.get("adminActions"))
    if raw_actions is None:
        return actions
    if isinstance(raw_actions, (str, bytes, Mapping)) or not isinstance(
        raw_actions, IterableCollection
    ):
        raise TypeError(f"Plugin worker process {worker_id} admin actions must be iterable")
    for raw_action in raw_actions:
        if not isinstance(raw_action, Mapping):
            raise TypeError("Plugin worker process admin actions must be objects")
        action_id = _plugin_identifier(raw_action.get("id"), "plugin admin action ID")
        if action_id in seen:
            raise ValueError(f"Duplicate plugin admin action ID: {action_id}")
        seen.add(action_id)
        placement = _short_text(
            raw_action.get("placement") or "plugin", maximum=20
        ).lower()
        if placement not in PLUGIN_ADMIN_PLACEMENTS:
            raise ValueError(f"Invalid plugin admin placement: {placement}")
        surface = _short_text(
            raw_action.get("surface") or "advanced", maximum=20
        ).lower()
        if surface not in PLUGIN_ADMIN_SURFACES - {"none"}:
            raise ValueError(f"Invalid plugin admin action surface: {surface}")
        actions.append(
            {
                "id": action_id,
                "placement": placement,
                "surface": surface,
                "buttonLabel": _short_text(
                    raw_action.get("button_label")
                    or raw_action.get("buttonLabel")
                    or process_name,
                    maximum=120,
                ),
                "description": _short_text(
                    raw_action.get("description"), maximum=500
                ),
                "confirm": _short_text(raw_action.get("confirm"), maximum=500),
                "inputs": _plugin_admin_inputs(
                    worker_id,
                    action_id,
                    raw_action.get("inputs"),
                ),
            }
        )
    return actions


def _worker_processes(instance: Any, raw_processes: Any) -> list[dict[str, Any]]:
    if callable(raw_processes):
        raw_processes = raw_processes()
    if isinstance(raw_processes, (str, bytes, Mapping)) or not isinstance(
        raw_processes, IterableCollection
    ):
        raise TypeError("Plugin worker_processes must be an iterable of objects")
    processes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_processes:
        if not isinstance(raw, Mapping):
            raise TypeError("Plugin worker process definitions must be objects")
        worker_id = _plugin_identifier(raw.get("id"), "plugin worker process ID")
        if worker_id in seen:
            raise ValueError(f"Duplicate plugin worker process ID: {worker_id}")
        seen.add(worker_id)
        name = _short_text(raw.get("name"), maximum=120)
        if not name:
            raise ValueError(f"Plugin worker process {worker_id} requires a name")
        service = _short_text(raw.get("service") or "local", maximum=40).lower()
        if service not in PLUGIN_PROCESS_SERVICES:
            raise ValueError(f"Invalid service for plugin worker process {worker_id}: {service}")
        surface = _short_text(
            raw.get("admin_surface") or raw.get("adminSurface") or "none",
            maximum=20,
        ).lower()
        if surface not in PLUGIN_ADMIN_SURFACES:
            raise ValueError(
                f"Invalid admin surface for plugin worker process {worker_id}: {surface}"
            )
        try:
            max_in_flight = int(raw.get("max_in_flight", raw.get("maxInFlight", 1)))
        except (TypeError, ValueError):
            max_in_flight = 1
        hooks_value = raw.get("hooks") or ()
        if isinstance(hooks_value, (str, bytes)):
            hooks_value = (hooks_value,)
        if not isinstance(hooks_value, IterableCollection):
            raise TypeError(f"Plugin worker process {worker_id} hooks must be iterable")
        hooks: list[str] = []
        for value in hooks_value:
            hook = _plugin_identifier(value, "plugin lifecycle hook")
            if hook not in hooks:
                hooks.append(hook)
        description = _short_text(raw.get("description"), maximum=500)
        button_label = _short_text(
            raw.get("button_label") or raw.get("buttonLabel") or name,
            maximum=120,
        )
        confirm = _short_text(raw.get("confirm"), maximum=500)
        process = {
            "id": worker_id,
            "name": name,
            "description": description,
            "service": service,
            "maxInFlight": max(1, min(100, max_in_flight)),
            "adminSurface": surface,
            "buttonLabel": button_label,
            "confirm": confirm,
            "hooks": hooks,
        }
        process["adminActions"] = _plugin_admin_actions(
            worker_id,
            raw,
            process_name=name,
            process_description=description,
            legacy_surface=surface,
            legacy_button_label=button_label,
            legacy_confirm=confirm,
        )
        processes.append(process)
    if processes:
        if not callable(getattr(instance, "plan_worker", None)):
            raise TypeError("Plugin worker processes require plan_worker")
        if not callable(getattr(instance, "run_worker", None)):
            raise TypeError("Plugin worker processes require run_worker")
    return processes


def _required_host_features(instance: Any) -> frozenset[str]:
    values = getattr(instance, "required_host_features", ())
    if isinstance(values, (str, bytes)) or not isinstance(
        values, IterableCollection
    ):
        raise TypeError("Plugin required_host_features must be an iterable")
    return frozenset(_plugin_identifier(value, "required host feature") for value in values)


def _task_payload_json(value: Any) -> str:
    if not isinstance(value, Mapping):
        raise TypeError("Plugin worker task payload must be an object")
    try:
        text = json.dumps(dict(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(text.encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("Plugin worker task payload is invalid JSON") from exc
    if size > PLUGIN_TASK_PAYLOAD_BYTES:
        raise ValueError("Plugin worker task payload is too large")
    return text


def _normalize_plugin_task(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise TypeError("Plugin worker tasks must be objects")
    task_id = _short_text(raw.get("task_id") or raw.get("taskId"), maximum=500)
    if not task_id:
        raise ValueError("Plugin worker tasks require task_id")
    subject_id = _short_text(raw.get("subject_id") or raw.get("subjectId") or task_id, maximum=500)
    video_id = _short_text(raw.get("video_id") or raw.get("videoId"), maximum=500)
    title = _short_text(raw.get("title"), maximum=2_000)
    payload_json = _task_payload_json(raw.get("payload", {}))
    scope = str(raw.get("outcome_scope") or "").strip()
    if len(scope) > 80:
        raise ValueError("Plugin worker outcome scope exceeds 80 characters")
    try:
        priority = int(raw.get("priority", 0))
    except (TypeError, ValueError):
        priority = 0
    return {
        "task_id": task_id,
        "subject_id": subject_id,
        "video_id": video_id,
        "title": title,
        "payload_json": payload_json,
        "outcome_scope": scope,
        "priority": max(-1_000, min(1_000, priority)),
    }


def _worker_message(value: Any) -> str:
    return plugin_message(_short_text(value, maximum=10_000))


def _normalize_worker_result(value: Any) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise TypeError("Plugin worker result must be an object")
    outcome = _plugin_identifier(str(value.get("outcome") or "complete").lower(), "plugin worker outcome")

    def count(name: str, default: int = 0) -> int:
        try:
            total = int(value.get(name, default))
        except (TypeError, ValueError, OverflowError):
            return default
        if total > 2**63 - 1:
            raise ValueError(f"Plugin worker {name} exceeds SQLite integer range")
        return max(0, total)

    return {
        "outcome": outcome,
        "processed": count("processed", 1),
        "found": count("found"),
        "failed": count("failed"),
        "skipped": count("skipped"),
        "message": _worker_message(value.get("message")),
    }


class PluginManager:
    """Track configured plugins, load enabled ones, and contain failures."""

    def __init__(
        self,
        config: dict[str, Any],
        *,
        db_path: Path | None = None,
        entry_points: Iterable[Any] | None = None,
        youtube_cookie_file: Path | None = None,
        proxy_url: str = "",
        youtube_session_factory: Callable[[str], PluginYoutubeSession] | None = None,
        youtube_account_identity: Callable[[], dict[str, str]] | None = None,
        my_activity_cookie_file: Path | None = None,
    ) -> None:
        self._config = config
        self._db_path = Path(db_path) if db_path is not None else None

        self._youtube_browse_session_factory = (
            partial(plugin_transport.PluginYoutubeBrowseSession, Path(youtube_cookie_file), str(proxy_url or ""))
            if youtube_cookie_file is not None else None
        )

        self._my_activity_session_factory = (
            partial(plugin_transport.PluginMyActivitySession, Path(my_activity_cookie_file), str(proxy_url or ""))
            if my_activity_cookie_file is not None else None
        )
        self._youtube_session_factory = youtube_session_factory
        self._youtube_account_identity = youtube_account_identity
        if self._youtube_session_factory is None and youtube_cookie_file is not None:
            self._youtube_session_factory = partial(
                plugin_transport.open_youtube_session,
                Path(youtube_cookie_file),
                str(proxy_url or ""),
            )
        self._records: dict[str, _PluginRecord] = {}
        configured = config.get("plugins")
        if not isinstance(configured, dict):
            return
        configured_plugins = {
            plugin_id: dict(plugin_config)
            for plugin_id, plugin_config in configured.items()
            if (
                isinstance(plugin_id, str)
                and PLUGIN_ID.fullmatch(plugin_id)
                and isinstance(plugin_config, dict)
            )
        }
        if not configured_plugins:
            return
        has_enabled_plugin = any(
            plugin_config.get("enabled") is True
            for plugin_config in configured_plugins.values()
        )
        available = (
            list(entry_points) if entry_points is not None else _installed_entry_points()
        ) if has_enabled_plugin else []
        by_name: dict[str, list[Any]] = {}
        for entry_point in available:
            by_name.setdefault(str(entry_point.name), []).append(entry_point)
        for plugin_id, plugin_config in configured_plugins.items():
            record = _PluginRecord(plugin_id=plugin_id, configured=plugin_config)
            self._records[plugin_id] = record
            if plugin_config.get("enabled") is not True:
                record.state = "disabled"
                record.message = "Plugin is disabled"
                continue
            matches = by_name.get(plugin_id, [])
            if not matches:
                record.state = "missing"
                record.message = f"No installed {PLUGIN_ENTRY_POINT_GROUP} entry point named {plugin_id}"
                continue
            if len(matches) > 1:
                record.state = "error"
                record.message = f"Multiple installed entry points are named {plugin_id}"
                continue
            self._load_plugin(record, matches[0])

    def _load_plugin(self, record: _PluginRecord, entry_point: Any) -> None:
        try:
            factory = entry_point.load()
            instance = factory()
            instance_id = str(getattr(instance, "plugin_id", ""))
            api_version = int(getattr(instance, "plugin_api_version", 0))
            if instance_id != record.plugin_id:
                raise ValueError(
                    f"Entry point {record.plugin_id} created plugin {instance_id or '<missing>'}"
                )
            if api_version != PLUGIN_API_VERSION:
                record.state = "incompatible"
                record.message = (
                    f"Plugin API {api_version} is incompatible with host API {PLUGIN_API_VERSION}"
                )
                return
            record.required_host_features = _required_host_features(instance)
            missing_host_features = sorted(
                record.required_host_features.difference(PLUGIN_HOST_FEATURES)
            )
            if missing_host_features:
                record.state = "incompatible"
                record.message = (
                    "Plugin requires unavailable host features: "
                    + ", ".join(missing_host_features)
                )
                return
            record.capabilities = frozenset(str(value) for value in getattr(instance, "capabilities", ()))
            if "playlist_groups" in record.capabilities and not callable(
                getattr(instance, "project_playlist_groups", None)
            ):
                raise TypeError(
                    "Plugin playlist_groups capability requires "
                    "project_playlist_groups"
                )
            if "channel_groups" in record.capabilities and not callable(
                getattr(instance, "project_channel_groups", None)
            ):
                raise TypeError(
                    "Plugin channel_groups capability requires "
                    "project_channel_groups"
                )
            record.browser_assets = tuple(_browser_assets(instance))
            _browser_collection(record.plugin_id, instance)
            page = _browser_page(record.plugin_id, instance)
            if page and page["path"] != f"/{record.plugin_id}":
                if page["path"][1:] in self._config.get("plugins", {}):
                    raise ValueError("Plugin page path conflicts with another plugin ID")
                if self.has_browser_collection(page["path"]):
                    raise ValueError("Plugin page path is already in use")
            declarations = getattr(instance, "worker_processes", ())
            processes = _worker_processes(instance, declarations)
            record.static_processes = None if callable(declarations) else tuple(processes)
            context = PluginContext(
                root=Path(__file__).resolve().parent.parent,
                config_path=Path(
                    str(self._config.get("_config_path") or "yt_library.config.json")
                ),
                plugin_id=record.plugin_id,
                plugin_config=hosted_plugin_settings(self._config, record.plugin_id, record.configured),
                host_features=PLUGIN_HOST_FEATURES,
                _library_video_lookup=(
                    partial(_library_videos_by_id, self._db_path)
                    if self._db_path is not None
                    else None
                ),
                _youtube_session_factory=self._youtube_session_factory,
                _youtube_account_identity=self._youtube_account_identity,
                _my_activity_session_factory=self._my_activity_session_factory,
                _youtube_browse_session_factory=self._youtube_browse_session_factory,
                _library_history_snapshot=self.library_history_snapshot if self._db_path is not None else None,
                _library_watch_lookup=partial(_library_watch_summaries, self._db_path) if self._db_path else None,
            )
            instance.start(context)
            record.instance = instance
            record.state = "loaded"
        except Exception as exc:
            record.state = "error"
            record.message = _plugin_diagnostic(exc)

    def _record_status(self, record: _PluginRecord) -> dict[str, Any]:
        instance = record.instance
        payload: dict[str, Any] = {
            "id": record.plugin_id,
            "name": str(record.configured.get("name") or record.plugin_id),
            "enabled": record.configured.get("enabled") is True,
            "state": record.state,
        }
        if record.message:
            payload["message"] = record.message
        if instance is None:
            return payload
        try:
            return self._loaded_status(record, payload.copy())
        except Exception as exc:
            payload["state"] = "error"
            payload["message"] = f"Status failed: {_plugin_diagnostic(exc)}"
            return payload

    def _loaded_status(self, record: _PluginRecord, payload: dict[str, Any]) -> dict[str, Any]:
        plugin_id = record.plugin_id
        instance = record.instance
        payload.update(
            {
                "name": str(getattr(instance, "plugin_name", plugin_id)),
                "version": str(getattr(instance, "plugin_version", "")),
                "apiVersion": int(getattr(instance, "plugin_api_version", 0)),
                "capabilities": sorted(record.capabilities),
                "requiredHostFeatures": sorted(record.required_host_features),
            }
        )
        if record.browser_assets:
            payload["browserAssets"] = record.browser_assets
        collection = _browser_collection(plugin_id, instance)
        if collection:
            payload["browserCollection"] = collection
        page = _browser_page(plugin_id, instance)
        if page:
            payload["browserPage"] = page
        worker_processes = record.worker_processes()
        if worker_processes:
            payload["workerProcesses"] = self._worker_process_statuses(
                plugin_id,
                worker_processes,
            )
        plugin_status = instance.status()
        if not isinstance(plugin_status, dict):
            raise TypeError("Plugin status must be a JSON object")
        payload["pluginStatus"] = plugin_status
        admin_metrics = _plugin_admin_metrics(plugin_status.get("adminMetrics"))
        if admin_metrics:
            payload["adminMetrics"] = admin_metrics
        settings = _plugin_admin_settings(instance)
        if settings:
            payload["adminSelectSettings"] = settings
        payload["state"] = str(plugin_status.get("state") or "ready")
        return _plugin_snapshot(payload)

    def statuses(self) -> list[dict[str, Any]]:
        return [self._record_status(record) for record in self._records.values()]

    def history_occurrences(
        self, *, listen_video_id: str | None = None, max_rows: int | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        from .history_projection import normalize_events

        events, errors = [], []
        hook = "history_occurrences" if listen_video_id is None else "video_listen_occurrences"
        for plugin_id, record in self._records.items():
            if record.state != "loaded" or record.instance is None:
                continue
            handler = getattr(record.instance, hook, None)
            if not callable(handler):
                continue
            if stop_requested and stop_requested():
                raise HistoryCancelled("History snapshot cancelled")
            try:
                raw = handler() if listen_video_id is None else handler(listen_video_id)
                remaining = HISTORY_EVENT_LIMIT if max_rows is None else max_rows - len(events)
                rows = normalize_events(plugin_id, raw, limit=remaining, stop_requested=stop_requested)
                if listen_video_id is not None and any(row["video_id"] != listen_video_id for row in rows):
                    raise ValueError("Unexpected video in listen history")
                events.extend(rows)
            except HistoryCancelled:
                raise
            except Exception as exc:
                if max_rows is not None and isinstance(exc, HistoryLimitExceeded):
                    return {"events": [], "errors": errors, "overflow": True}
                errors.append({"id": plugin_id, "message": "History contribution unavailable; use Refresh to retry."})
        return {"events": events, "errors": errors}

    def has_browser_collection(self, path: str) -> bool:
        return self.browser_route_label(path) is not None

    def browser_route_label(self, path: str) -> str | None:
        """Resolve the public label without loading status or collection data."""
        path = path.rstrip("/")
        parent, _, item = path.rpartition("/")
        for record in self._records.values():
            if record.configured.get("enabled") is not True or record.state != "loaded" or record.instance is None:
                continue
            collection = _browser_collection(record.plugin_id, record.instance)
            definition = collection or _browser_page(record.plugin_id, record.instance)
            if definition and definition["path"] == path:
                return definition["label"]
            if (collection and collection.get("itemDetails") and collection["path"] == parent
                    and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item)):
                return collection["label"]
        return None

    def library_history_snapshot(self, **kwargs: Any) -> dict[str, Any]:
        from .config import effective_display_timezone
        from .plugin_history import history_snapshot
        if self._db_path is None:
            raise RuntimeError("Library history snapshots are unavailable")
        return history_snapshot(self._db_path, effective_display_timezone(self._config),
                                read_providers=self.history_occurrences, **kwargs)

    def _worker_process_statuses(
        self,
        plugin_id: str,
        processes: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if self._db_path is None or not self._db_path.exists():
            return [
                {**process, "queuedCount": 0, "runningCount": 0, "latestRun": None}
                for process in processes
            ]
        conn = connect(self._db_path)
        try:
            queued = {
                str(row["task_type"]): int(row["count"] or 0)
                for row in conn.execute(
                    """
                    SELECT task_type, COUNT(*) AS count
                    FROM worker_queue
                    WHERE worker_type = 'plugin' AND source_key = ?
                    GROUP BY task_type
                    """,
                    (plugin_id,),
                )
            }
            running = {
                str(row["worker_id"]): int(row["count"] or 0)
                for row in conn.execute(
                    """
                    SELECT worker_id, COUNT(*) AS count
                    FROM plugin_worker_runs
                    WHERE plugin_id = ? AND status = 'running'
                    GROUP BY worker_id
                    """,
                    (plugin_id,),
                )
            }
            latest = {
                str(row["worker_id"]): dict(row)
                for row in conn.execute(
                    """
                    SELECT *
                    FROM (
                      SELECT runs.*,
                             ROW_NUMBER() OVER (
                               PARTITION BY worker_id
                               ORDER BY started_at DESC, run_id DESC
                             ) AS rank
                      FROM plugin_worker_runs runs
                      WHERE plugin_id = ?
                    )
                    WHERE rank = 1
                    """,
                    (plugin_id,),
                )
            }
        finally:
            conn.close()
        return [
            {
                **process,
                "queuedCount": queued.get(process["id"], 0),
                "runningCount": running.get(process["id"], 0),
                "latestRun": latest.get(process["id"]),
            }
            for process in processes
        ]

    def process_definition(self, plugin_id: str, worker_id: str) -> dict[str, Any] | None:
        record = self._records.get(plugin_id)
        if record is None or record.instance is None:
            return None
        return next(
            (
                process
                for process in record.worker_processes()
                if process["id"] == worker_id
            ),
            None,
        )

    def process_definitions(self) -> dict[tuple[str, str], dict[str, Any]]:
        definitions: dict[tuple[str, str], dict[str, Any]] = {}
        for plugin_id, record in self._records.items():
            if record.instance is None:
                continue
            try:
                processes = record.worker_processes()
            except RuntimeError:
                # Status and targeted requests report this provider's error. Leave its jobs pending.
                continue
            for process in processes:
                definitions[(plugin_id, process["id"])] = process
        return definitions

    def enqueue_process(
        self,
        conn: sqlite3.Connection,
        plugin_id: str,
        worker_id: str,
        params: Mapping[str, Any] | None = None,
        *,
        manual: bool,
        refresh_existing: bool = True,
    ) -> dict[str, Any]:
        record = self._records.get(plugin_id)
        if record is None:
            raise LookupError(f"Plugin is not enabled: {plugin_id}")
        if record.instance is None:
            raise RuntimeError(f"Plugin is unavailable: {plugin_id}")
        process = self.process_definition(plugin_id, worker_id)
        if process is None:
            raise LookupError(f"Unknown plugin worker process: {plugin_id}/{worker_id}")
        try:
            planning_params = dict(params or {})
            planning_params["manual"] = bool(manual)
            planned = record.instance.plan_worker(
                worker_id,
                PluginPlanningContext(conn, plugin_id),
                planning_params,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Plugin worker planning failed: {plugin_id}/{worker_id}: "
                f"{_plugin_diagnostic(exc)}"
            ) from exc
        if isinstance(planned, (str, bytes, Mapping)) or not isinstance(
            planned, IterableCollection
        ):
            raise TypeError("Plugin worker plan must be an iterable of task objects")
        now = utc_now()
        inserted = 0
        already_queued = 0
        planned_count = 0
        log_subject_id = ""
        for raw_task in _plugin_items(planned, f"worker planning for {plugin_id}/{worker_id}"):
            planned_count += 1
            if planned_count > PLUGIN_TASK_LIMIT:
                raise ValueError(
                    f"Plugin worker plan exceeds the {PLUGIN_TASK_LIMIT} task limit"
                )
            task = _normalize_plugin_task(raw_task)
            if planned_count == 1:
                log_subject_id = task["subject_id"]
            elif planned_count == 2:
                log_subject_id = ""
            subject_key = (
                f"plugin:{plugin_id}:{worker_id}:{task['task_id']}"
            )
            if not refresh_existing and conn.execute(
                "SELECT 1 FROM worker_queue WHERE subject_key = ?", (subject_key,),
            ).fetchone():
                already_queued += 1
                continue
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO worker_queue(
                  subject_key, worker_type, task_type, video_id, current_title,
                  source_key, priority, manual, plugin_subject_id, payload_json, outcome_scope,
                  created_at, updated_at
                )
                VALUES (?, 'plugin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    subject_key,
                    worker_id,
                    task["video_id"],
                    task["title"],
                    plugin_id,
                    task["priority"],
                    1 if manual else 0,
                    task["subject_id"],
                    task["payload_json"],
                    task["outcome_scope"],
                    now,
                    now,
                ),
            )
            if cursor.rowcount:
                inserted += 1
            elif refresh_existing:
                already_queued += 1
                conn.execute(
                    """
                    UPDATE worker_queue
                    SET priority = MIN(priority, ?),
                        manual = MAX(manual, ?),
                        current_title = CASE
                          WHEN current_title = '' THEN ? ELSE current_title
                        END,
                        plugin_subject_id = ?,
                        payload_json = ?,
                        outcome_scope = ?,
                        updated_at = ?
                    WHERE subject_key = ?
                    """,
                    (
                        task["priority"],
                        1 if manual else 0,
                        task["title"],
                        task["subject_id"],
                        task["payload_json"],
                        task["outcome_scope"],
                        now,
                        subject_key,
                    ),
                )
            else:
                already_queued += 1
        if inserted or refresh_existing:
            hook_label = f"{planning_params['hook']}: " if not refresh_existing and planning_params.get("hook") else ""
            conn.execute(
                """
                INSERT INTO plugin_worker_log(
                  run_id, plugin_id, worker_id, created_at, level, subject_id, message
                )
                VALUES ('', ?, ?, ?, 'queue info', ?, ?)
                """,
                (
                    plugin_id,
                    worker_id,
                    now,
                    log_subject_id,
                    (
                        f"{hook_label}Queued {inserted} {process['name']} tasks; "
                        f"{already_queued} already queued"
                    ),
                ),
            )
        return {
            "pluginId": plugin_id,
            "workerId": worker_id,
            "name": process["name"],
            "planned": planned_count,
            "inserted": inserted,
            "alreadyQueued": already_queued,
        }

    def enqueue_hook(
        self,
        conn: sqlite3.Connection,
        hook: str,
        params: Mapping[str, Any] | None = None,
        *,
        manual: bool = False,
        refresh_existing: bool = True,
    ) -> list[dict[str, Any]]:
        normalized_hook = str(hook or "").strip()
        hook_params = dict(params or {})
        hook_params["hook"] = normalized_hook
        results: list[dict[str, Any]] = []
        for index, ((plugin_id, worker_id), process) in enumerate(
            self.process_definitions().items()
        ):
            if normalized_hook not in process["hooks"]:
                continue
            savepoint = f"plugin_hook_{index}"
            conn.execute(f"SAVEPOINT {savepoint}")
            try:
                result = self.enqueue_process(
                    conn,
                    plugin_id,
                    worker_id,
                    hook_params,
                    manual=manual,
                    refresh_existing=refresh_existing,
                )
            except Exception as exc:
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")
                message = f"{type(exc).__name__}: {exc}"
                conn.execute(
                    """
                    INSERT INTO plugin_worker_log(
                      run_id, plugin_id, worker_id, created_at, level,
                      subject_id, message
                    )
                    VALUES ('', ?, ?, ?, 'queue error', '', ?)
                    """,
                    (
                        plugin_id,
                        worker_id,
                        utc_now(),
                        f"{normalized_hook} hook planning failed: {message}",
                    ),
                )
                result = {
                    "pluginId": plugin_id,
                    "workerId": worker_id,
                    "name": process["name"],
                    "planned": 0,
                    "inserted": 0,
                    "alreadyQueued": 0,
                    "error": message,
                }
            else:
                conn.execute(f"RELEASE {savepoint}")
            results.append(result)
        return results

    def run_worker(
        self,
        plugin_id: str,
        worker_id: str,
        task: Mapping[str, Any],
        runtime: PluginWorkerRuntime,
        *,
        process: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = self._records.get(plugin_id)
        if record is None or record.instance is None:
            raise RuntimeError(f"Plugin worker is unavailable: {plugin_id}/{worker_id}")
        if process is None:
            process = self.process_definition(plugin_id, worker_id)
        if process is None or process["id"] != worker_id:
            raise LookupError(f"Unknown plugin worker process: {plugin_id}/{worker_id}")
        token = plugin_transport.current_youtube_worker.set(runtime)
        try:
            runtime._manager = self
            with stop_on_http_429():
                result = _normalize_worker_result(
                    record.instance.run_worker(worker_id, dict(task), runtime)
                )
                if result["failed"]:
                    runtime._check_reported_rate_limit(result["message"])
                return result
        except PluginWorkerStopped:
            raise
        except (YouTubeAuthenticationError, QueueRateLimitStop) as exc:
            runtime._interrupt_access_failure(exc)
        except Exception as exc:
            if runtime.stop_requested():
                raise PluginWorkerStopped("Interrupted during plugin work") from exc
            if reports_http_429(str(exc)):
                runtime._interrupt_access_failure(QueueRateLimitStop(
                    f"Plugin {plugin_id}/{worker_id} raised HTTP 429 (Too Many Requests)."
                ))
            raise RuntimeError(
                f"Plugin worker failed: {plugin_id}/{worker_id}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        finally:
            plugin_transport.current_youtube_worker.reset(token)

    def handle_api(
        self,
        plugin_id: str,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        record = self._records.get(plugin_id)
        if record is None:
            return 404, {"error": f"Plugin is not enabled: {plugin_id}"}
        if record.instance is None:
            return 503, {
                "error": f"Plugin is unavailable: {plugin_id}",
                "plugin": self._record_status(record),
            }
        try:
            if method == "POST" and path == "admin-settings" and body is not None:
                settings = _plugin_admin_settings(record.instance)
                setting = next((item for item in settings if item["id"] == body.get("id")), None)
                save = getattr(record.instance, "save_admin_select_setting", None)
                if not setting or not callable(save):
                    return 404, {"error": "Unknown plugin setting"}
                if not any(option["value"] == body.get("value") for option in setting["options"]):
                    return 400, {"error": "Choose one of the listed options"}
                value = save(setting["id"], body["value"])
                return 200, {"value": value}
            paths = getattr(record.instance, "search_exclusion_paths", None)
            if method == "GET" and isinstance(paths, (set, frozenset)) and path in paths:
                positive, excluded = split_search_query((query.get("q") or [""])[0])
                query = {**query, "q": [positive], "excluded_terms": list(excluded)}
            if body is None:
                response = record.instance.handle_api(method, path, query)
            else:
                handler = getattr(record.instance, "handle_api_request", None)
                if not callable(handler):
                    return 405, {
                        "error": f"Plugin method is not supported: {plugin_id}/{path}"
                    }
                response = handler(method, path, query, body)
            if response is None:
                return 404, {"error": f"Unknown plugin route: {plugin_id}/{path}"}
            status, payload = response
            status = int(status)
            if status < 100 or status > 599:
                raise ValueError(f"Plugin returned invalid HTTP status {status}")
            return status, payload
        except Exception as exc:
            return 503, {
                "error": f"Plugin request failed: {plugin_id}",
                "message": _plugin_diagnostic(exc),
            }

    def handle_browser_asset(self, plugin_id: str, path: str) -> tuple[int, str, bytes]:
        record = self._records.get(plugin_id)
        if record is None:
            return 404, "application/json; charset=utf-8", _asset_error(
                f"Plugin is not enabled: {plugin_id}"
            )
        if record.instance is None:
            return 503, "application/json; charset=utf-8", _asset_error(
                f"Plugin is unavailable: {plugin_id}"
            )
        if not any(asset["path"] == path for asset in record.browser_assets):
            return 404, "application/json; charset=utf-8", _asset_error(
                f"Unknown plugin browser asset: {plugin_id}/{path}"
            )
        try:
            response = record.instance.handle_browser_asset(path)
            if not isinstance(response, tuple) or len(response) != 2:
                raise TypeError("Plugin browser asset response must be (content_type, body)")
            content_type, body = response
            if isinstance(body, str):
                body = body.encode("utf-8")
            if not isinstance(body, bytes):
                raise TypeError("Plugin browser asset body must be bytes or text")
            return 200, str(content_type), body
        except Exception as exc:
            return 503, "application/json; charset=utf-8", _asset_error(
                f"Plugin browser asset failed: {_plugin_diagnostic(exc)}"
            )

    def _search_instance(self, plugin_id: str) -> Any:
        record = self._records.get(plugin_id)
        if record is not None and record.state == "disabled":
            raise DisabledSearchPluginError(f"Plugin is disabled: {plugin_id}")
        if record is None or record.instance is None:
            raise LookupError(f"Plugin is unavailable: {plugin_id}")
        return record.instance

    def _search_card_handler(self, plugin_id: str, name: str):
        handler = getattr(self._search_instance(plugin_id), name, None)
        if not callable(handler):
            raise TypeError(f"Plugin does not provide {name}: {plugin_id}")
        return handler

    def _search_filter_kwargs(self, plugin_id: str, filters: Mapping[str, bool] | None) -> dict[str, Any]:
        if filters is None:
            return {}
        record = self._records.get(plugin_id)
        allowed = getattr(record.instance, "search_filter_keys", ()) if record else ()
        if not isinstance(filters, Mapping) or any(
            key not in allowed or type(value) is not bool for key, value in filters.items()
        ) or not allowed:
            raise ValueError(f"Unsupported plugin search filters: {plugin_id}")
        return {"filters": dict(filters)}

    def search_result_descriptors(
        self, plugin_id: str, query: str, *, filters: Mapping[str, bool] | None = None,
        video_ids: frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not query.strip() or (video_ids is not None and not video_ids):
            return []
        instance = self._search_instance(plugin_id)
        kwargs = self._search_filter_kwargs(plugin_id, filters)
        scoped = getattr(instance, "scoped_search_result_descriptors", None)
        if video_ids is not None and callable(scoped):
            payload = scoped(query, video_ids=video_ids, **kwargs)
        else:
            payload = self._search_card_handler(plugin_id, "search_result_descriptors")(query, **kwargs)
        results = self._normalize_search_descriptors(plugin_id, payload, allow_date_only=video_ids is not None)
        return results if video_ids is None else [row for row in results if row["video_id"] in video_ids]

    def standalone_search_result_descriptors(
        self, plugin_id: str, query: str, *, filters: Mapping[str, bool] | None = None,
        search_fields: set[str] | None = None, excluded_terms: tuple[str, ...] = (),
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        instance = self._search_instance(plugin_id)
        options = self._search_filter_kwargs(plugin_id, filters)
        declared_fields = getattr(instance, "standalone_search_fields", None)
        if excluded_terms and getattr(instance, "standalone_search_exclusions", False) is True:
            options["excluded_terms"] = excluded_terms
        if search_fields is not None and isinstance(declared_fields, (set, frozenset)):
            options["search_fields"] = search_fields & declared_fields
        payload = self._search_card_handler(plugin_id, "standalone_search_result_descriptors")(query, **options)
        if not isinstance(payload, Mapping):
            raise TypeError("Standalone search must return descriptors and filter counts")
        counts = payload.get("filterCounts", {})
        if not isinstance(counts, Mapping) or len(counts) > 20 or any(
            not isinstance(key, str) or type(value) is not int or value < 0
            for key, value in counts.items()
        ):
            raise ValueError("Invalid standalone search filter counts")
        descriptors = self._normalize_search_descriptors(plugin_id, payload["descriptors"], standalone=True)
        return descriptors, {_search_text(key): count for key, count in counts.items()}

    @staticmethod
    def _normalize_search_descriptors(
        plugin_id: str, payload: Iterable[Mapping[str, Any]], *, standalone: bool = False,
        allow_date_only: bool = False,
    ) -> list[dict[str, Any]]:
        results = []
        seen = set()
        grouped_video_ids = set()
        for raw in payload:
            if len(results) >= PLUGIN_TASK_LIMIT:
                raise ValueError("Plugin search result limit exceeded")
            if not isinstance(raw, Mapping):
                raise TypeError("Plugin search descriptor must be a mapping")
            identity = _search_text(raw.get("id"))
            video_id = str(raw.get("video_id") or "")
            if not identity or len(identity) > 512 or identity in seen:
                raise ValueError("Plugin search result IDs must be nonempty and unique")
            if (video_id or not standalone) and not YOUTUBE_VIDEO_ID.fullmatch(video_id):
                raise ValueError("Plugin search result must reference a video ID")
            dates = {}
            for key in ("newest_at", "oldest_at"):
                value = raw.get(key)
                if value:
                    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                    if parsed.tzinfo is not None:
                        value = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                    elif not (allow_date_only and str(value) == parsed.date().isoformat()):
                        raise ValueError("Plugin search dates must include a timezone")
                dates[key] = value or ""
            likes = raw.get("like_count")
            if likes is not None and (type(likes) is not int or likes < 0):
                raise ValueError("Plugin search like count must be a nonnegative integer or null")
            descriptor = {"id": identity, "pluginId": plugin_id, "video_id": video_id,
                          "title": _search_text(raw.get("title")), "like_count": likes, **dates}
            if standalone:
                ordinal = raw.get("feed_ordinal", 0)
                if type(ordinal) is not int or ordinal < 0:
                    raise ValueError("Plugin search feed ordinal must be a nonnegative integer")
                descriptor.update(standalone=True, feed_ordinal=ordinal)
                history_id = raw.get("history_event_id")
                if history_id is not None:
                    if not isinstance(history_id, str) or not history_id or len(history_id) > 512:
                        raise ValueError("Plugin search history event ID must be nonempty and at most 512 characters")
                    descriptor["history_event_id"] = provider_history_event_id(plugin_id, _search_text(history_id))
                play_count = raw.get("play_count")
                if play_count is not None:
                    if type(play_count) is not int or play_count < 1:
                        raise ValueError("Plugin search play count must be a positive integer")
                    if video_id and video_id in grouped_video_ids:
                        raise ValueError("Plugin search can return only one track summary per video ID")
                    if video_id:
                        grouped_video_ids.add(video_id)
                    descriptor["play_count"] = play_count
            results.append(descriptor)
            seen.add(identity)
        return results

    def hydrate_search_results(
        self, plugin_id: str, ids: list[str], query: str, *, filters: Mapping[str, bool] | None = None,
        search_fields: set[str] | None = None,
    ) -> dict[str, Any]:
        if len(ids) > 5000:
            raise ValueError("Plugin search hydration accepts at most 5000 results")
        instance = self._search_instance(plugin_id)
        options = self._search_filter_kwargs(plugin_id, filters)
        declared = getattr(instance, "standalone_search_fields", None)
        if isinstance(declared, (set, frozenset)) and callable(
            handler := getattr(instance, "hydrate_standalone_search_results", None)
        ):
            options["search_fields"] = None if search_fields is None else search_fields.intersection(declared)
        else:
            handler = self._search_card_handler(plugin_id, "hydrate_search_results")
        payload = handler(ids, query, **options)
        if not isinstance(payload, Mapping) or set(payload).difference(ids):
            raise ValueError("Plugin search hydration must map requested IDs to items")
        if any(not isinstance(item, Mapping) for item in payload.values()):
            raise TypeError("Plugin search items must be mappings")
        items = {key: dict(value) for key, value in payload.items()}
        for item in items.values():
            if "searchHits" in item:
                if not isinstance(item["searchHits"], list):
                    raise ValueError("Search hits must be a list")
                item["searchHits"] = [normalize_search_hit(hit) for hit in item["searchHits"]]
        return _plugin_snapshot(items)

    def supports_grouped_search_matches(self, plugin_id: str) -> bool:
        return callable(self._playable_search_lines_handler(plugin_id))

    def _playable_search_lines_handler(self, plugin_id: str):
        instance = self._search_instance(plugin_id)
        handler = getattr(instance, "playable_search_lines", None)
        return handler if callable(handler) else getattr(instance, "channel_search_lines", None)

    def playable_search_lines(
        self, plugin_id: str, video_ids: list[str], query: str, *, filters: Mapping[str, bool] | None = None,
    ) -> dict[str, list[dict]]:
        handler = self._playable_search_lines_handler(plugin_id)
        if not callable(handler):
            return {}  # Older providers still contribute matching video IDs.
        lines = handler(video_ids, query, **self._search_filter_kwargs(plugin_id, filters))
        if not isinstance(lines, Mapping) or set(lines).difference(video_ids):
            raise ValueError("Search excerpts must belong to playables on this page")
        if any(not isinstance(rows, list) for rows in lines.values()):
            raise ValueError("Search excerpts must be lists of hits")
        normalized = {key: [normalize_search_hit(hit, require_target=True) for hit in rows]
                      for key, rows in lines.items()}
        return _plugin_snapshot(normalized)

    def channel_search_descriptors(
        self, plugin_id: str, query: str, *, video_ids: frozenset[str], filters: Mapping[str, bool] | None = None,
    ) -> list[dict]:
        if not video_ids or not query.strip():
            return []
        handler = getattr(self._search_instance(plugin_id), "channel_search_video_ids", None)
        if not callable(handler):
            return self.search_result_descriptors(plugin_id, query, video_ids=video_ids, filters=filters)
        matches = handler(query, video_ids=video_ids, **self._search_filter_kwargs(plugin_id, filters))
        ids = _normalized_video_ids(matches, "video_ids")
        return [{"video_id": key, "pluginId": plugin_id} for key in ids.intersection(video_ids)]

    def filter_videos(
        self,
        plugin_id: str,
        query: str,
        *, filters: Mapping[str, bool] | None = None,
    ) -> tuple[frozenset[str], frozenset[str]]:
        handler = getattr(self._search_instance(plugin_id), "filter_videos", None)
        if not callable(handler):
            raise TypeError(f"Plugin does not provide a video filter: {plugin_id}")
        try:
            payload = handler(query, **self._search_filter_kwargs(plugin_id, filters))
        except Exception as exc:
            raise RuntimeError(
                f"Plugin video filter failed: {plugin_id}: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise TypeError("Plugin video filter response must be a mapping")
        video_ids = _normalized_video_ids(payload.get("video_ids"), "video_ids")
        search_match_ids = _normalized_video_ids(
            payload.get("search_match_ids", ()),
            "search_match_ids",
        )
        if not search_match_ids.issubset(video_ids):
            raise ValueError("Plugin search matches must be included in its video filter")
        search_error = payload.get("search_error")
        if search_error is not None:
            if not isinstance(search_error, str) or not search_error.strip() or search_match_ids:
                raise ValueError("An unavailable plugin search must explain its failure and omit matches")
            raise PartialVideoSearchError(search_error, video_ids)
        return video_ids, search_match_ids

    def restrict_video_filter(
        self, plugin_id: str, video_ids: frozenset[str], *, filters: Mapping[str, bool] | None = None,
    ) -> frozenset[str]:
        """Apply provider options only to an explicit positive video filter."""
        handler = getattr(self._search_instance(plugin_id), "restrict_video_filter", None)
        if not callable(handler) or filters is None:
            return video_ids
        selected = _normalized_video_ids(
            handler(video_ids, **self._search_filter_kwargs(plugin_id, filters)), "video_ids",
        )
        if not selected.issubset(video_ids):
            raise ValueError("A restricted video filter cannot add videos to the presence facet")
        return selected

    def video_search_option_memberships(self, plugin_id: str, query: str) -> dict[str, frozenset[str]]:
        instance = self._search_instance(plugin_id)
        handler = getattr(instance, "video_search_option_memberships", None)
        if not callable(handler):
            raise TypeError("Plugin does not provide video search option memberships")
        payload = handler(query)
        allowed = getattr(instance, "search_filter_keys", ())
        if not isinstance(payload, Mapping) or len(payload) > 20 or any(key not in allowed for key in payload):
            raise ValueError("Invalid video search option memberships")
        return {key: _normalized_video_ids(ids, "video_ids") for key, ids in payload.items()}

    def filter_clips(
        self,
        plugin_id: str,
        query: str,
        clips: Iterable[Mapping[str, Any]],
    ) -> tuple[frozenset[str], frozenset[str]]:
        handler = getattr(self._search_instance(plugin_id), "filter_clips", None)
        if not callable(handler):
            raise TypeError(f"Plugin does not provide a clip filter: {plugin_id}")
        normalized_clips: list[dict[str, Any]] = []
        requested_clip_ids: set[str] = set()
        for raw_clip in clips:
            clip_id = str(raw_clip.get("clip_id") or "").strip()
            source_video_id = str(raw_clip.get("source_video_id") or "").strip()
            if not clip_id or clip_id in requested_clip_ids:
                continue
            try:
                start_ms, end_ms = clip_bounds(raw_clip.get("start_ms"), raw_clip.get("end_ms"))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid clip bounds: {clip_id}") from exc
            if not source_video_id or start_ms is None or end_ms is None or end_ms <= start_ms:
                continue
            requested_clip_ids.add(clip_id)
            normalized_clips.append(
                {
                    "clip_id": clip_id,
                    "source_video_id": source_video_id,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                }
            )
        if len(normalized_clips) > PLUGIN_TASK_LIMIT:
            raise ValueError(f"Plugin clip filter exceeds the {PLUGIN_TASK_LIMIT} clip limit")
        try:
            payload = handler(query, tuple(normalized_clips))
        except Exception as exc:
            raise RuntimeError(
                f"Plugin clip filter failed: {plugin_id}: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise TypeError("Plugin clip filter response must be a mapping")
        clip_ids = _normalized_video_ids(payload.get("clip_ids"), "clip_ids")
        search_match_ids = _normalized_video_ids(
            payload.get("search_match_ids", ()),
            "search_match_ids",
        )
        requested = frozenset(requested_clip_ids)
        if not clip_ids.issubset(requested):
            raise ValueError("Plugin clip filter returned an unrequested clip ID")
        if not search_match_ids.issubset(clip_ids):
            raise ValueError("Plugin search matches must be included in its clip filter")
        return clip_ids, search_match_ids

    def project_videos(
        self,
        plugin_id: str,
        video_ids: Collection[str],
    ) -> dict[str, dict[str, str]]:
        record = self._records.get(plugin_id)
        if record is None:
            raise LookupError(f"Plugin is not enabled: {plugin_id}")
        if record.instance is None:
            raise RuntimeError(f"Plugin is unavailable: {plugin_id}")
        requested_video_ids = frozenset(
            video_id
            for value in video_ids
            if (video_id := str(value).strip())
        )
        if not requested_video_ids:
            return {}
        handler = getattr(record.instance, "project_videos", None)
        if not callable(handler):
            return {}
        try:
            payload = handler(requested_video_ids)
        except Exception as exc:
            raise RuntimeError(
                f"Plugin video projection failed: {plugin_id}: {type(exc).__name__}: {exc}"
            ) from exc
        return _normalized_video_projections(payload, requested_video_ids)

    def projected_video(self, video_id: str) -> dict[str, Any] | None:
        video_id = str(video_id).strip()
        if not video_id:
            return None
        projection: dict[str, Any] | None = None
        plugin_ids: list[str] = []
        for plugin_id in sorted(self._records):
            record = self._records[plugin_id]
            if record.instance is None:
                continue
            try:
                candidate = self.project_videos(plugin_id, {video_id}).get(video_id)
            except (RuntimeError, TypeError, ValueError):
                continue
            if candidate is None:
                continue
            plugin_ids.append(plugin_id)
            if projection is None or (not projection["title"] and candidate["title"]):
                projection = dict(candidate)
        if projection is None:
            return None
        projection["projection_plugin_ids"] = plugin_ids
        return projection

    def _project_navigation_groups(
        self,
        *,
        capability: str,
        method_name: str,
        identifier_field: str,
        normalizer: Any,
        known_identifiers: Collection[str] | None = None,
    ) -> dict[str, Any]:
        known = (
            None
            if known_identifiers is None
            else frozenset(
                identifier
                for value in known_identifiers
                if (identifier := str(value).strip())
            )
        )
        groups: list[dict[str, Any]] = []
        memberships: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for plugin_id in sorted(self._records):
            record = self._records[plugin_id]
            instance = record.instance
            if instance is None or capability not in record.capabilities:
                continue
            try:
                status = instance.status()
                if not isinstance(status, Mapping):
                    raise TypeError("Plugin status must be a JSON object")
                if str(status.get("state") or "ready") != "ready":
                    continue
                payload = getattr(instance, method_name)()
                projection = normalizer(plugin_id, payload)
                projected_memberships = _navigation_memberships_for_known_identifiers(
                    projection,
                    known,
                    identifier_field=identifier_field,
                )
            except Exception as exc:
                errors.append(
                    {
                        "pluginId": plugin_id,
                        "message": _plugin_diagnostic(exc),
                    }
                )
                continue
            groups.extend(projection["groups"])
            memberships.extend(projected_memberships)
        return {
            "groups": groups,
            "memberships": memberships,
            "errors": errors,
        }

    def project_playlist_groups(
        self,
        known_playlist_ids: Collection[str] | None = None,
    ) -> dict[str, Any]:
        return self._project_navigation_groups(
            capability="playlist_groups",
            method_name="project_playlist_groups",
            identifier_field="playlist_id",
            normalizer=_normalized_playlist_group_projection,
            known_identifiers=known_playlist_ids,
        )

    def project_channel_groups(
        self,
        known_channel_ids: Collection[str] | None = None,
    ) -> dict[str, Any]:
        return self._project_navigation_groups(
            capability="channel_groups",
            method_name="project_channel_groups",
            identifier_field="channel_id",
            normalizer=_normalized_channel_group_projection,
            known_identifiers=known_channel_ids,
        )

    @staticmethod
    def _identifiers_for_group(
        group_key: str,
        *,
        identifier_field: str,
        projection: dict[str, Any],
    ) -> frozenset[str] | None:
        normalized_group_key = str(group_key or "").strip()
        children: dict[str, list[str]] = {group["group_key"]: [] for group in projection["groups"]}
        if normalized_group_key not in children:
            return None
        for group in projection["groups"]:
            if group["parent_key"] is not None:
                children[group["parent_key"]].append(group["group_key"])

        # Each validated group has at most one parent and no cycle.
        selected_groups: set[str] = set()
        pending = [normalized_group_key]
        while pending:
            current = pending.pop()
            selected_groups.add(current)
            pending.extend(children[current])
        return frozenset(
            str(membership[identifier_field])
            for membership in projection["memberships"]
            if membership["group_key"] in selected_groups
        )

    def playlist_ids_for_group(
        self,
        group_key: str,
        known_playlist_ids: Collection[str] | None = None,
    ) -> frozenset[str] | None:
        if not str(group_key or "").strip().startswith(
            PLUGIN_PLAYLIST_GROUP_KEY_PREFIX
        ):
            return None
        return self._identifiers_for_group(
            group_key,
            identifier_field="playlist_id",
            projection=self.project_playlist_groups(known_playlist_ids),
        )

    def channel_ids_for_group(
        self,
        group_key: str,
        known_channel_ids: Collection[str] | None = None,
    ) -> frozenset[str] | None:
        if not str(group_key or "").strip().startswith(
            PLUGIN_CHANNEL_GROUP_KEY_PREFIX
        ):
            return None
        return self._identifiers_for_group(
            group_key,
            identifier_field="channel_id",
            projection=self.project_channel_groups(known_channel_ids),
        )

    def shutdown(self) -> None:
        for record in reversed(list(self._records.values())):
            if record.instance is None:
                continue
            try:
                record.instance.shutdown()
            except Exception:
                pass
            record.instance = None


class PluginTaskWorker:
    """Run one queued plugin task with host-owned lifecycle persistence."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._run_id = ""

    def is_alive(self) -> bool:
        with self._lock:
            return bool(self._thread and self._thread.is_alive())

    def is_running(self) -> bool:
        return self.is_alive() and not self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()

    def start(
        self,
        db_path: Path,
        manager: PluginManager,
        row: Mapping[str, Any],
        *,
        process: Mapping[str, Any] | None = None,
        cookie_file: Path | None = None,
        proxy_url: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return {
                    "started": False,
                    "run_id": self._run_id,
                    "message": "Plugin worker task already running",
                }
            if process is None:
                plugin_id = str(row.get("source_key") or "").strip()
                worker_id = str(row.get("task_type") or "").strip()
                try:
                    process = manager.process_definition(plugin_id, worker_id)
                except RuntimeError as exc:
                    return {"started": False, "message": str(exc)}
                if process is None:
                    return {"started": False, "message": f"Unavailable plugin process: {plugin_id}/{worker_id}"}
            self._stop.clear()
            self._run_id = uuid.uuid4().hex
            self._thread = threading.Thread(
                target=copy_context().run,
                args=(
                    self._run,
                    Path(db_path),
                    manager,
                    dict(row),
                    dict(process),
                    Path(cookie_file) if cookie_file is not None else None,
                    str(proxy_url or ""),
                ),
                name=f"plugin-worker-{row.get('source_key', '')}-{row.get('task_type', '')}",
                daemon=True,
            )
            self._thread.start()
            return {
                "started": True,
                "run_id": self._run_id,
                "message": "Plugin worker task started",
            }

    def _run(
        self,
        db_path: Path,
        manager: PluginManager,
        row: dict[str, Any],
        process: dict[str, Any],
        cookie_file: Path | None,
        proxy_url: str,
    ) -> None:
        run_id = self._run_id
        queue_id = int(row.get("queue_id") or 0)
        plugin_id = str(row.get("source_key") or "").strip()
        worker_id = str(row.get("task_type") or "").strip()
        subject_id = str(
            row.get("plugin_subject_id") or row.get("video_id") or ""
        ).strip()
        if not subject_id:
            subject_key = str(row.get("subject_key") or "")
            subject_id = subject_key.rsplit(":", 1)[-1]
        started_at = utc_now()
        conn = connect(db_path)
        try:
            with conn:
                WorkerRunRecorder(conn, "plugin").start(
                    run_id,
                    message="Plugin worker task started",
                    started_at=started_at,
                    plugin_id=plugin_id,
                    worker_id=worker_id,
                    queue_id=queue_id,
                    subject_id=subject_id,
                    outcome_scope=str(row.get("outcome_scope") or ""),
                )
        finally:
            conn.close()
        runtime = PluginWorkerRuntime(
            db_path,
            run_id=run_id,
            queue_id=queue_id,
            plugin_id=plugin_id,
            worker_id=worker_id,
            subject_id=subject_id,
            stop_event=self._stop,
            service=process["service"],
            cookie_file=cookie_file,
            proxy_url=proxy_url,
        )
        status = "complete"
        try:
            try:
                payload = json.loads(str(row.get("payload_json") or "{}"))
            except (ValueError, RecursionError) as exc:
                raise ValueError("Queued plugin task payload is invalid JSON") from exc
            _task_payload_json(payload)
            task = {
                "queue_id": queue_id,
                "subject_id": subject_id,
                "video_id": str(row.get("video_id") or ""),
                "title": str(row.get("current_title") or ""),
                "payload": payload,
                "outcome_scope": str(row.get("outcome_scope") or ""),
            }
            result = manager.run_worker(plugin_id, worker_id, task, runtime, process=process)
            if self._stop.is_set():
                status = "interrupted"
                result["message"] = result["message"] or "Interrupted by stop request"
        except PluginWorkerStopped as exc:
            status = "interrupted"
            result = {
                "outcome": "cancelled",
                "processed": 0,
                "found": 0,
                "failed": 0,
                "skipped": 1,
                "message": _worker_message(exc) or "Interrupted by stop request",
            }
        except Exception as exc:
            status = "error"
            result = {
                "outcome": "worker_error",
                "processed": 1,
                "found": 0,
                "failed": 1,
                "skipped": 0,
                "message": _worker_message(_plugin_diagnostic(exc)),
            }
        with closing(connect(db_path)) as conn:
            runs = WorkerRunRecorder(conn, "plugin")
            try:
                with conn:
                    if status == "error":
                        runtime._write_log(conn, "error", result["message"], subject_id)
                    if status != "interrupted":
                        conn.execute("DELETE FROM worker_queue WHERE queue_id = ?", (queue_id,))
                    runs.finish(run_id, status=status, **result)
            except sqlite3.Error as exc:
                # The terminal write rolled back, including consumption. Do not replay here.
                with conn:
                    runs.finish(
                        run_id, status="interrupted", outcome="storage_error",
                        message=f"Could not record plugin result: {_plugin_diagnostic(exc)}",
                    )
