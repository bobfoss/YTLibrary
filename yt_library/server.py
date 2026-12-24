"""HTTP server and request routing for YT Library Manager."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import html
import http.server
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from . import __version__
from .admin_events import LogEvents, QueueEvents
from .application.paths import BOUND_QUEUE_START, LIBRARY_ID_HEADER, LibraryPaths
from .application.version import AdminVersion
from .thumbnails import THUMBNAIL_CONTENT_TYPES, resolve_thumbnail
from .annotations import attach_search_hits, attach_video_note_matches, save_entity_annotation, tag_suggestions
from .plugin_installation import Installer, maintenance_pending
from .plugin_packages import PackageError
from .config import (
    CARD_LAYOUTS,
    ConfigStore,
    PAGE_SIZES,
    SORT_PREFERENCE_VALUES,
    WEEK_STARTS,
    configured_archivarix_max_in_flight,
    configured_archivarix_auto_retry,
    configured_youtube_data_api_enabled,
    configured_admin_advanced,
    configured_channel_history_card_layout,
    configured_channel_playlisted_video_card_layout,
    configured_channel_playlist_card_layout,
    configured_dispatch_mode,
    configured_display_timezone,
    configured_filter_preferences,
    configured_plugin_page_preferences,
    configured_hide_empty_filters,
    configured_history_card_layout,
    configured_job_dispatch_delay,
    configured_navigation_group_tree_collapsed,
    configured_page_size,
    configured_partial_completion_min_percent,
    configured_playlist_card_layout,
    configured_proxy,
    configured_proxy_address,
    configured_request_delay_range,
    configured_search_filter_tree_expanded,
    configured_search_card_layout,
    configured_sort_preferences,
    configured_update_frequency,
    configured_update_hour_minute,
    configured_update_time,
    configured_use_proxy,
    configured_week_start,
    configured_youtube_max_in_flight,
    effective_display_timezone,
    ensure_config_file,
    ensure_directory,
    next_update_at,
    valid_update_frequency,
    valid_filter_preference_key,
    valid_navigation_group_tree_node,
    valid_search_filter_tree_node,
    valid_update_hour_minute,
    valid_update_time,
)
from .cookie_files import (
    COOKIE_CONFIG,
    MAX_COOKIE_FILE_BYTES,
    CookieFileError,
    cookie_file_status,
    replace_cookie_file,
)
from .core import (
    FEATURE_BACKFILL_KINDS,
    ROOT,
    admin_runtime_status,
    admin_status,
    clear_external_service_block,
    clear_worker_queue,
    connect,
    enqueue_account_sync_task,
    enqueue_all_playlist_metadata_scan_items,
    enqueue_all_playlist_scan_items,
    enqueue_clip_item,
    enqueue_feature_backfill,
    enqueue_history_task,
    enqueue_initialization_tasks,
    enqueue_metadata_if_empty,
    enqueue_update_tasks,
    enqueue_worker_queue_target,
    external_service_block,
    import_history,
    log_live_history_event,
    log_playlist_scan_event,
    log_worker_queue_event,
    migrate_database,
    rebuild_library_queue,
    rebuild_playlist_reconciliation,
    reconcile_worker_runs,
    remove_worker_queue_entry,
    takeout_import_message,
    utc_now,
)
from .log_queries import worker_log_page
from .queue_queries import worker_queue_count, worker_queue_rows
from .network import ProxyUnavailableError, validated_socks5_proxy_url
from .request_pacing import configure_request_pacing
from .history_projection import occurrence_day, prepare_history, prepare_video_playback
from .history_reconciliation import rebuild_history_reconciliation, refresh_exact_history_dates
from .plugins import (
    PLUGIN_JSON_REQUEST_BYTES, DisabledSearchPluginError, PartialVideoSearchError, PluginManager,
    plugin_json_bytes, plugin_message,
)
from .search_request import (
    ProviderMatches, ProviderSelection, SearchEvidence, SearchPage, SearchRequest, SearchScope,
    parse_search_request, query_bool_param, query_set_param, split_search_query,
)
from .queries import (
    channel_detail_data,
    channel_list_data,
    channel_summaries_data,
    clip_detail_data,
    history_activity_data,
    history_search_data,
    library_bootstrap_data,
    search_omni,
    playlist_detail_data,
    playlist_list_data,
    projected_video_data,
    search_collection,
    video_detail_data,
    video_summaries_data,
)
from .sources.takeout import TakeoutSourceError
from .storage import begin_write
from .templates import load_template
from .time_utils import valid_timezone_name
from .worker_runs import WorkerRunRecorder
from .workers import WorkerQueueDispatcher
from .youtube_identity import YoutubeAccountIdentity


INDEX_HTML = load_template("index.html")
BROWSER_SECTIONS = {
    "history": {"label": "History"},
    "videos": {"label": "Videos", "detailLabel": "Video"},
    "clips": {"label": "Clips", "detailLabel": "Clip"},
    "playlists": {"label": "Playlists", "detailLabel": "Playlist"},
    "channels": {"label": "Channels", "detailLabel": "Channel"},
}
ADMIN_HTML = load_template("admin.html")
THEME_JS = load_template("theme.js")
TIMEZONE_JS = load_template("timezone.js")
VIDEO_CARD_JS = load_template("video-card.js")
COLLECTION_CARD_JS = load_template("collection-card.js")
ENTITY_CARD_EXTENSIONS_JS = load_template("entity-card-extensions.js")
SEARCH_RESULT_PRESENTATIONS_JS = load_template("search-result-presentations.js")
HISTORY_WORKFLOW_JS = load_template("history-workflow.js")
BROWSER_STATE_JS = load_template("browser-state.js")
LIBRARY_CLIENT_JS = load_template("library-client.js")
INDEX_JS = load_template("index.js")
ADMIN_TRANSPORT_JS = load_template("admin-transport.js")
ADMIN_JS = load_template("admin.js")
ADMIN_PLUGIN_PACKAGES_JS = load_template("admin-plugin-packages.js")
FAVICON_SVG = load_template("favicon.svg")

PREFERENCE_POST_PATHS = frozenset(
    {
        "/api/settings/layout",
        "/api/settings/sort",
        "/api/settings/page-size",
        "/api/settings/partial-completion-minimum",
        "/api/settings/hide-empty-filters",
        "/api/settings/filter-preference",
        "/api/settings/plugin-page-preferences",
        "/api/settings/search-filter-tree",
        "/api/settings/navigation-group-tree",
    }
)
ADMIN_CONFIGURATION_POST_PATHS = frozenset(
    {
        "/api/admin/update-schedule",
        "/api/admin/archivarix-auto-retry",
        "/api/admin/advanced",
        "/api/admin/settings",
        "/api/admin/service/restart",
        "/api/settings/timezone",
        "/api/admin/dispatch-settings",
    }
)


def _decode_json(data: bytes | str) -> Any:
    try:
        value = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
        plugin_json_bytes(value)  # Only accept finite values and text that round-trips through UTF-8.
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid JSON") from exc
    return value


def _admin_flag(value: str) -> bool | None:
    match value.strip().lower():
        case "1" | "true" | "yes" | "on":
            return True
        case "0" | "false" | "no" | "off":
            return False
    return None


def _queue_integer(
    params: dict[str, list[str]], name: str, *, default: int = 0, maximum: int = 2**63 - 1,
) -> int | None:
    """Honor blank defaults but reject values outside SQLite or the action's range."""
    try:
        value = int((params.get(name) or [""])[0] or default)
    except ValueError:
        return None
    if not -(2**63) <= value <= maximum:
        return None
    return value


def _search_error(plugin_id: str, exc: Exception) -> dict[str, str]:
    return {"id": plugin_id, "label": plugin_id, "message": plugin_message(exc)}


def plugin_search_filter_kwargs(params: dict[str, list[str]], plugin_id: str) -> dict[str, Any]:
    raw = params.get(f"plugin_filters_{plugin_id}")
    if not raw:
        return {}
    filters = json.loads(raw[0])
    if not isinstance(filters, dict) or len(filters) > 20 or any(
        not isinstance(key, str) or type(value) is not bool for key, value in filters.items()
    ):
        raise ValueError("Plugin search filters must be a boolean object")
    return {"filters": filters}


def plugin_search_card_query_data(
    manager: PluginManager, params: dict[str, list[str]], query: str,
    *, unavailable_plugins: Iterable[str] = (),
    video_ids: frozenset[str] | None = None,
    excluded_terms: tuple[str, ...] = (),
) -> dict[str, Any]:
    descriptors = []
    errors = []
    filter_counts = {}
    search_fields = query_set_param(params, "search_fields")
    standalone_plugins = dict.fromkeys(params.get("standalone_result_plugin", [])) if video_ids is None else {}
    for plugin_id in standalone_plugins:
        try:
            options = plugin_search_filter_kwargs(params, plugin_id)
            if search_fields is not None:
                options["search_fields"] = search_fields
            if excluded_terms:
                options["excluded_terms"] = excluded_terms
            rows, counts = manager.standalone_search_result_descriptors(plugin_id, query, **options)
            descriptors.extend(rows)
            filter_counts[plugin_id] = counts
        except DisabledSearchPluginError:
            continue
        except Exception as exc:
            errors.append(_search_error(plugin_id, exc))
    if query.strip():
        for plugin_id in dict.fromkeys(params.get("result_plugin", [])):
            if plugin_id in unavailable_plugins or plugin_id in standalone_plugins:
                continue
            try:
                options = plugin_search_filter_kwargs(params, plugin_id)
                if video_ids is not None:
                    options["video_ids"] = video_ids
                lookup = manager.channel_search_descriptors if video_ids is not None else manager.search_result_descriptors
                descriptors.extend(lookup(plugin_id, query, **options))
            except DisabledSearchPluginError:
                continue
            except Exception as exc:
                errors.append(_search_error(plugin_id, exc))
    return {"descriptors": descriptors, "errors": errors, "filter_counts": filter_counts}


def hydrate_plugin_search_cards(
    manager: PluginManager, data: dict[str, Any], query: str, errors: list[dict],
    params: dict[str, list[str]] | None = None,
) -> None:
    grouped: dict[str, list[dict]] = {}
    track_results: dict[str, list[tuple[str, dict]]] = {}
    matched_videos: dict[str, dict[str, dict]] = {}
    for result in data.get("results", []):
        if contribution := result.pop("_trackSearchResult", None):
            provider, item_id = contribution
            track_results.setdefault(provider, []).append((item_id, result))
        for plugin_id in result.get("channelMatches", {}):
            matched_videos.setdefault(plugin_id, {})[result["item"]["video_id"]] = result["channelMatches"]
        if result.get("kind") == "plugin":
            grouped.setdefault(result["pluginId"], []).append(result)
    for plugin_id, videos in matched_videos.items():
        try:
            lines = manager.playable_search_lines(
                plugin_id, list(videos), query, **plugin_search_filter_kwargs(params or {}, plugin_id),
            )
            for video_id, rows in lines.items():
                videos[video_id][plugin_id] = rows
        except Exception as exc:
            errors.append(_search_error(plugin_id, exc))
    for plugin_id in grouped.keys() | track_results.keys():
        results = grouped.get(plugin_id, [])
        tracks = track_results.get(plugin_id, [])
        try:
            options = plugin_search_filter_kwargs(params or {}, plugin_id)
            if plugin_id in (params or {}).get("standalone_result_plugin", ()):
                options["search_fields"] = query_set_param(params or {}, "search_fields")
            items = manager.hydrate_search_results(
                plugin_id, list(dict.fromkeys([*(row["id"] for row in results), *(key for key, _ in tracks)])),
                query, **options,
            )
            for key, result in tracks:
                if hits := items.get(key, {}).get("searchHits"):
                    result["trackSearchHits"] = hits
            for result in results:
                if result["id"] not in items:
                    raise ValueError("A matching result is no longer available; refresh search")
                item = items[result["id"]]
                if "sourceVideoTotal" in data:
                    video_id = result["item"]["video_id"]
                    if item.get("video_id", video_id) != video_id:
                        raise ValueError("The matching result changed source videos; refresh search")
                    item = {**item, "video_id": video_id}
                play_count = result.get("item", {}).get("play_count")
                result["item"] = item
                if play_count is not None:
                    result["item"]["play_count"] = play_count
        except Exception as exc:
            error = _search_error(plugin_id, exc)
            errors.append(error)
            for result in results:
                result["error"] = error["message"]
    mark_incomplete_search(data, errors)


def mark_incomplete_search(data: dict[str, Any], errors: list[dict]) -> None:
    if errors:
        data["pluginErrors"] = list({(error["id"], error["message"]): error for error in errors}.values())
        data["resultsIncomplete"] = True
        data["totalIsExact"] = False
        data["countsAreExact"] = False


def video_plugin_query_data(
    plugin_manager: PluginManager,
    params: dict[str, list[str]],
    query: str,
    *,
    include_projections: bool = False,
    isolate_errors: bool = False,
    excluded_terms: tuple[str, ...] = (),
) -> dict[str, Any]:
    selected = ProviderSelection.parse(params, "video")
    video_id_filters: list[frozenset[str]] = []
    video_id_exclusion_filters: list[frozenset[str]] = []
    video_facet_memberships: dict[str, frozenset[str]] = {}
    video_search_match_ids: set[str] = set()
    omitted = set()
    video_search_match_memberships: dict[str, frozenset[str]] = {}
    video_projections: dict[str, dict[str, dict[str, str]]] = {}
    errors: list[dict[str, str]] = []
    for plugin_id in selected.facets:
        try:
            options = plugin_search_filter_kwargs(params, plugin_id)
            try:
                video_ids, search_match_ids = plugin_manager.filter_videos(
                    plugin_id, query if plugin_id in selected.search else "", **options,
                )
            except PartialVideoSearchError as exc:
                if not isolate_errors:
                    raise
                video_ids, search_match_ids = exc.video_ids, frozenset()
                errors.append(_search_error(plugin_id, exc))
            if plugin_id in selected.search:
                for term in excluded_terms:
                    _, negative_ids = plugin_manager.filter_videos(plugin_id, term, **options)
                    omitted.update(negative_ids)
            selected_video_ids = video_ids
            if plugin_id in selected.included and options:
                selected_video_ids = plugin_manager.restrict_video_filter(plugin_id, video_ids, **options)
        except DisabledSearchPluginError:
            if plugin_id in selected.included or plugin_id in selected.excluded:
                raise
            continue
        except Exception as exc:
            if not isolate_errors:
                raise
            if plugin_id in selected.included or plugin_id in selected.excluded or (
                excluded_terms and plugin_id in selected.search
            ):
                raise RuntimeError(
                    f"The selected {plugin_id} video filter cannot be applied. "
                    f"No results are shown. Retry or change that filter. {exc}"
                ) from exc
            errors.append(_search_error(plugin_id, exc))
            continue
        video_facet_memberships[plugin_id] = video_ids
        if plugin_id in selected.included:
            video_id_filters.append(selected_video_ids)
        if plugin_id in selected.search:
            video_search_match_ids.update(search_match_ids)
            video_search_match_memberships[plugin_id] = search_match_ids
        if plugin_id in selected.excluded:
            video_id_exclusion_filters.append(video_ids)
        if not include_projections:
            continue
        projection_ids: frozenset[str] = frozenset()
        if plugin_id in selected.included:
            projection_ids = search_match_ids & selected_video_ids if query.strip() else selected_video_ids
        if plugin_id in selected.search and query.strip():
            projection_ids = projection_ids.union(search_match_ids)
        if projection_ids:
            try:
                video_projections[plugin_id] = plugin_manager.project_videos(plugin_id, projection_ids)
            except Exception as exc:
                if not isolate_errors:
                    raise
                errors.append(_search_error(plugin_id, exc))
    return {
        "video_id_filters": video_id_filters,
        "video_id_exclusion_filters": video_id_exclusion_filters,
        "video_facet_memberships": video_facet_memberships,
        "video_search_match_ids": video_search_match_ids,
        "video_search_match_memberships": video_search_match_memberships,
        "video_projections": video_projections,
        "omitted": omitted,
        "errors": errors,
    }


def _provider_matches(data: Mapping[str, Any], kind: str) -> ProviderMatches:
    return ProviderMatches(
        included=data[f"{kind}_id_filters"], excluded=data[f"{kind}_id_exclusion_filters"],
        facets=data[f"{kind}_facet_memberships"], match_ids=data[f"{kind}_search_match_ids"],
        matches=data[f"{kind}_search_match_memberships"],
        omitted=data.get("omitted", ()),
    )


def clip_plugin_query_data(
    plugin_manager: PluginManager,
    params: dict[str, list[str]],
    query: str,
    clips: Iterable[Mapping[str, Any]],
    *, excluded_terms: tuple[str, ...] = (),
) -> dict[str, Any]:
    selected = ProviderSelection.parse(params, "clip")
    clip_id_filters: list[frozenset[str]] = []
    clip_id_exclusion_filters: list[frozenset[str]] = []
    clip_facet_memberships: dict[str, frozenset[str]] = {}
    clip_search_match_ids: set[str] = set()
    omitted = set()
    clip_search_match_memberships: dict[str, frozenset[str]] = {}
    clip_rows = tuple(clips) if selected.facets else ()
    for plugin_id in selected.facets:
        try:
            clip_ids, search_match_ids = plugin_manager.filter_clips(
                plugin_id,
                query if plugin_id in selected.search else "",
                clip_rows,
            )
            if plugin_id in selected.search:
                for term in excluded_terms:
                    _, negative_ids = plugin_manager.filter_clips(plugin_id, term, clip_rows)
                    omitted.update(negative_ids)
        except DisabledSearchPluginError:
            if plugin_id in selected.included or plugin_id in selected.excluded:
                raise
            continue
        clip_facet_memberships[plugin_id] = clip_ids
        if plugin_id in selected.included:
            clip_id_filters.append(clip_ids)
        if plugin_id in selected.excluded:
            clip_id_exclusion_filters.append(clip_ids)
        if plugin_id in selected.search:
            clip_search_match_ids.update(search_match_ids)
            clip_search_match_memberships[plugin_id] = search_match_ids
    return {
        "clip_id_filters": clip_id_filters,
        "clip_id_exclusion_filters": clip_id_exclusion_filters,
        "clip_facet_memberships": clip_facet_memberships,
        "clip_search_match_ids": clip_search_match_ids,
        "clip_search_match_memberships": clip_search_match_memberships,
        "omitted": omitted,
    }


def library_clip_descriptors(conn: sqlite3.Connection) -> Iterable[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT clip_id, source_video_id, start_ms, end_ms
        FROM clips
        WHERE clip_id <> '' AND source_video_id <> '' AND start_ms >= 0 AND end_ms > start_ms
        ORDER BY clip_id
        """
    )
    for row in rows:
        yield dict(row)


def service_restart_command() -> list[str]:
    return [
        sys.executable,
        str(Path(sys.argv[0]).resolve()),
        *sys.argv[1:],
    ]


WINDOWS_SERVICE_ENVIRONMENT_KEY = "YT_LIBRARY_WINDOWS_SERVICE"
WINDOWS_SERVICE_RESTART_EXIT_CODE = 75


def launch_service_replacement() -> None:
    if os.environ.get(WINDOWS_SERVICE_ENVIRONMENT_KEY) == "1":
        raise SystemExit(WINDOWS_SERVICE_RESTART_EXIT_CODE)
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NO_WINDOW
    log_dir = ROOT / ".codex" / "service-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    with (
        (log_dir / "yt-library.out.log").open("a", encoding="utf-8") as stdout,
        (log_dir / "yt-library.err.log").open("a", encoding="utf-8") as stderr,
    ):
        subprocess.Popen(
            service_restart_command(),
            cwd=str(Path.cwd()),
            creationflags=creationflags,
            stdout=stdout,
            stderr=stderr,
        )


def utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _start_library_queue(
    queue_dispatcher: WorkerQueueDispatcher,
    paths: LibraryPaths,
    config_data: dict[str, Any],
    plugin_manager: PluginManager | None,
    *,
    resume_holds: bool = False,
) -> dict[str, Any]:
    args = paths.worker_args(config_data)
    if plugin_manager is not None:
        args += (plugin_manager,)
    if resume_holds:
        return queue_dispatcher.start(*args, resume_holds=True)
    return queue_dispatcher.start(*args)


def enqueue_library_update(
    paths: LibraryPaths,
    config_data: dict[str, Any],
    *,
    queue_dispatcher: WorkerQueueDispatcher,
    scheduled: bool = False,
    plugin_manager: PluginManager | None = None,
) -> dict[str, Any]:
    conn = connect(paths.database)
    try:
        with conn:
            queue_stats = enqueue_update_tasks(conn, config_data)
            plugin_queue = (
                plugin_manager.enqueue_hook(
                    conn,
                    "library_update",
                    manual=not scheduled,
                )
                if plugin_manager is not None
                else []
            )
            log_worker_queue_event(
                conn,
                "info",
                (
                    "Scheduled update queued: "
                    if scheduled
                    else "Update queued: "
                )
                + (
                    f"{queue_stats['inserted']} new jobs, "
                    f"{queue_stats['already_queued']} already queued"
                ),
            )
    finally:
        conn.close()
    dispatcher = _start_library_queue(queue_dispatcher, paths, config_data, plugin_manager)
    return {
        "queue": queue_stats,
        "pluginQueue": plugin_queue,
        "dispatcher": dispatcher,
    }


RECENT_BROADCAST_RETRY_HOOK = "recent_broadcast_retry"
RECENT_BROADCAST_RETRY_INTERVAL_SECONDS = 300


def enqueue_recent_broadcast_retries(
    db_path: Path, plugin_manager: PluginManager | None,
) -> list[dict[str, Any]]:
    """Let opted-in plugins requeue due work without changing dispatcher intent."""
    if plugin_manager is None or not any(
        RECENT_BROADCAST_RETRY_HOOK in process["hooks"]
        for process in plugin_manager.process_definitions().values()
    ):
        return []
    conn = connect(db_path)
    try:
        with conn:
            begin_write(conn)
            return plugin_manager.enqueue_hook(
                conn, RECENT_BROADCAST_RETRY_HOOK, refresh_existing=False,
            )
    finally:
        conn.close()


class UpdateScheduler:
    def __init__(self, dispatcher: WorkerQueueDispatcher) -> None:
        self.dispatcher = dispatcher
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._paths: LibraryPaths | None = None
        self._config_data: dict[str, Any] | None = None
        self._plugin_manager: PluginManager | None = None
        self._next_run_at: datetime | None = None
        self._last_queued_at = ""
        self._last_result: dict[str, Any] = {}
        self._last_error = ""
        self._last_error_kind = ""
        self._archivarix_checked_utc_date = ""

    def start(
        self,
        paths: LibraryPaths,
        config_data: dict[str, Any],
        plugin_manager: PluginManager | None = None,
    ) -> None:
        with self._lock:
            self._paths = paths
            self._config_data = config_data
            self._plugin_manager = plugin_manager
            self._next_run_at = self._calculate_next_run(config_data)
            self._archivarix_checked_utc_date = ""
            if self._thread and self._thread.is_alive():
                self._wake.set()
                return
            self._stop = threading.Event()
            self._wake = threading.Event()
            self._thread = threading.Thread(
                target=self._run,
                name="library-update-scheduler",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join()

    def schedule_changed(self, config_data: dict[str, Any]) -> None:
        with self._lock:
            self._config_data = config_data
            self._next_run_at = self._calculate_next_run(config_data)
            self._last_error = ""
            self._last_error_kind = ""
            self._archivarix_checked_utc_date = ""
        self._wake.set()

    def clear_resolved_start_error(self, *, resume_holds: bool = False) -> None:
        with self._lock:
            if self._last_error_kind == "proxy" or (resume_holds and self._last_error_kind == "youtube"):
                self._last_error = ""
                self._last_error_kind = ""

    def record_update_result(
        self,
        queue_stats: dict[str, Any],
        *,
        scheduled: bool,
        queued_at: str | None = None,
    ) -> None:
        with self._lock:
            self._record_update_result_locked(
                queue_stats,
                scheduled=scheduled,
                queued_at=queued_at or utc_now(),
            )

    def _record_update_result_locked(
        self,
        queue_stats: dict[str, Any],
        *,
        scheduled: bool,
        queued_at: str,
    ) -> None:
        self._last_queued_at = queued_at
        self._last_result = {
            "source": "scheduled" if scheduled else "manual",
            "queuedAt": queued_at,
            "inserted": int(queue_stats.get("inserted") or 0),
            "alreadyQueued": int(queue_stats.get("already_queued") or 0),
        }

    def status(self, config_data: dict[str, Any]) -> dict[str, Any]:
        frequency = configured_update_frequency(config_data)
        enabled = frequency != "off"
        with self._lock:
            next_run_at = self._next_run_at
            if enabled and next_run_at is None:
                next_run_at = next_update_at(config_data)
            return {
                "enabled": enabled,
                "frequency": frequency,
                "hourMinute": configured_update_hour_minute(config_data),
                "time": configured_update_time(config_data),
                "nextRunAt": utc_timestamp(next_run_at) if enabled and next_run_at else "",
                "lastQueuedAt": self._last_queued_at,
                "lastResult": dict(self._last_result),
                "lastError": self._last_error,
                "lastErrorKind": self._last_error_kind,
            }

    @staticmethod
    def _calculate_next_run(config_data: dict[str, Any]) -> datetime | None:
        if configured_update_frequency(config_data) == "off":
            return None
        return next_update_at(config_data)

    def _run(self) -> None:
        next_broadcast_retry_check = 0.0
        while not self._stop.is_set():
            with self._lock:
                config_data = self._config_data
                next_run_at = self._next_run_at
                paths = self._paths
                plugin_manager = self._plugin_manager
                archivarix_checked_utc_date = self._archivarix_checked_utc_date
            if maintenance_pending():
                self._stop.wait(1)
                continue
            tick = time.monotonic()
            if paths and tick >= next_broadcast_retry_check:
                next_broadcast_retry_check = tick + RECENT_BROADCAST_RETRY_INTERVAL_SECONDS
                try:
                    enqueue_recent_broadcast_retries(paths.database, plugin_manager)
                except Exception:
                    logging.getLogger(__name__).exception("Recent broadcast retry planning failed")
            current_utc_date = datetime.now(timezone.utc).date().isoformat()
            if (
                config_data
                and configured_archivarix_auto_retry(config_data)
                and paths
                and archivarix_checked_utc_date != current_utc_date
            ):
                try:
                    retry_archivarix_queue(
                        paths,
                        config_data,
                        queue_dispatcher=self.dispatcher,
                        plugin_manager=plugin_manager,
                        automatic=True,
                    )
                except Exception as exc:
                    with self._lock:
                        self._last_error = str(exc)
                        self._last_error_kind = (
                            "proxy" if isinstance(exc, ProxyUnavailableError) else "update"
                        )
                else:
                    with self._lock:
                        self._archivarix_checked_utc_date = current_utc_date
            if (
                not config_data
                or configured_update_frequency(config_data) == "off"
                or not next_run_at
                or not paths
            ):
                self._wake.wait(60)
                self._wake.clear()
                continue

            wait_seconds = (next_run_at - datetime.now(timezone.utc)).total_seconds()
            if wait_seconds > 0:
                self._wake.wait(min(60, wait_seconds))
                self._wake.clear()
                continue

            queued_at = utc_now()
            error = ""
            error_kind = ""
            queue_result: dict[str, Any] | None = None
            try:
                result = enqueue_library_update(
                    paths,
                    config_data,
                    queue_dispatcher=self.dispatcher,
                    scheduled=True,
                    plugin_manager=plugin_manager,
                )
                queue_result = result.get("queue")
                dispatcher = result["dispatcher"]
                if dispatcher.get("blocked"):
                    error = str(dispatcher.get("message") or "Worker queue could not start")
                    error_kind = str(dispatcher.get("blocked_by") or "update")
            except Exception as exc:
                error = str(exc)
                error_kind = "proxy" if isinstance(exc, ProxyUnavailableError) else "update"
            with self._lock:
                if queue_result is None:
                    self._last_queued_at = queued_at
                else:
                    self._record_update_result_locked(
                        queue_result,
                        scheduled=True,
                        queued_at=queued_at,
                    )
                self._last_error = error
                self._last_error_kind = error_kind
                self._next_run_at = self._calculate_next_run(config_data)


def _parse_utc_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def archivarix_auto_retry_due(
    block: Mapping[str, Any],
    now: datetime | None = None,
) -> bool:
    if not block.get("blocked") or block.get("reason_code") != "rate_limited":
        return False
    blocked_at = _parse_utc_timestamp(str(block.get("blocked_at") or ""))
    if blocked_at is None:
        return False
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return blocked_at.date() < current_utc.date()


def retry_archivarix_queue(
    paths: LibraryPaths,
    config_data: dict[str, Any],
    *,
    queue_dispatcher: WorkerQueueDispatcher,
    plugin_manager: PluginManager | None = None,
    automatic: bool = False,
) -> dict[str, Any]:
    conn = connect(paths.database)
    try:
        with conn:
            block = external_service_block(conn, "archivarix")
            if automatic and not archivarix_auto_retry_due(block):
                return {"retried": False, "cleared": False, "dispatcher": {}}
            cleared = clear_external_service_block(conn, "archivarix")
            if automatic and not cleared:
                return {"retried": False, "cleared": False, "dispatcher": {}}
            if automatic:
                log_worker_queue_event(
                    conn,
                    "info",
                    "Archivarix automatic retry started for the new UTC day.",
                )
    finally:
        conn.close()

    queue_dispatcher.allow_archivarix_retry()
    dispatcher = _start_library_queue(queue_dispatcher, paths, config_data, plugin_manager)
    return {"retried": True, "cleared": cleared, "dispatcher": dispatcher}


class LibraryRuntime:
    """The lifetime of one served library. Process-wide pacing stays outside it."""

    def __init__(
        self, paths: LibraryPaths, config_data: dict[str, Any], *, entry_points: Iterable[Any] | None = None,
    ) -> None:
        self.paths = paths
        self.stream_stop = threading.Event()
        self.config_store = ConfigStore(config_data)
        proxy_url = configured_proxy(config_data)
        self.youtube_account_identity = YoutubeAccountIdentity(paths.youtube_cookies, proxy_url)
        self.plugin_manager = PluginManager(
            config_data,
            db_path=paths.database,
            entry_points=entry_points,
            youtube_cookie_file=paths.youtube_cookies,
            my_activity_cookie_file=paths.my_activity_cookies,
            proxy_url=proxy_url,
            youtube_account_identity=self.youtube_account_identity,
        )
        self.dispatcher = WorkerQueueDispatcher()
        self.scheduler = UpdateScheduler(self.dispatcher)

    def start(self) -> None:
        self.scheduler.start(self.paths, self.config_store.config, self.plugin_manager)

    def shutdown(self) -> None:
        self.stream_stop.set()
        self.scheduler.stop()
        self.dispatcher.shutdown()
        self.plugin_manager.shutdown()


class LibraryHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, **THUMBNAIL_CONTENT_TYPES}

    def __init__(
        self,
        *args,
        runtime: LibraryRuntime,
        library_id: str,
        service_started_at: str,
        admin_version: AdminVersion,
        restart_pending: Callable[[], bool],
        request_restart: Callable[[], bool],
        plugin_installer: Installer | None = None,
        directory: str | None = None,
        **kwargs,
    ):
        self.paths = runtime.paths
        self.stream_stop = runtime.stream_stop
        self.library_id = library_id
        self.db_path = self.paths.database
        self.takeout_dir = self.paths.takeout_dir
        self.config_store = runtime.config_store
        self.config_data = self.config_store.config
        self.plugin_manager = runtime.plugin_manager
        self.dispatcher = runtime.dispatcher
        self.scheduler = runtime.scheduler
        self.plugin_installer = plugin_installer
        self.service_started_at = service_started_at
        self.admin_version = admin_version
        self.restart_pending = restart_pending
        self.request_restart = request_restart
        super().__init__(*args, directory=directory, **kwargs)

    def parse_request(self) -> bool:
        """Require a single original library header for writes. Reads can be public."""
        if not super().parse_request():
            return False
        targets = self.headers.get_all(LIBRARY_ID_HEADER, [])
        path, _, query = self.path.partition("?")
        write = self.command not in {"GET", "HEAD", "OPTIONS"}
        # EventSource and resource elements cannot set request headers.
        if not write and (not path.startswith("/api/") or path in {"/api/admin/queue/events", "/api/admin/logs/events"}):
            targets.extend(urllib.parse.parse_qs(query, keep_blank_values=True).get("_ytl", []))
        if (write and len(targets) != 1) or any(target != self.library_id for target in targets):
            self.close_connection = True
            self.send_json(
                {"error": "Missing or incorrect X-YT-Library-Id. Reload the page before continuing."},
                status=409, headers=(("X-YT-Library-Changed", "1"), ("Connection", "close")),
            )
            return False
        return True

    def _update_config(
        self,
        mutation: Callable[[dict[str, Any]], Any],
    ) -> Any:
        store = getattr(self, "config_store", None)
        if store is None or store.config is not self.config_data:
            store = ConfigStore(self.config_data)
            self.config_store = store
        return store.update(mutation)

    @contextmanager
    def _history_write(self) -> Iterator[tuple[sqlite3.Connection, str]]:
        with self._transaction() as conn:
            # A newer timezone may have been saved while this request waited.
            begin_write(conn)
            yield conn, effective_display_timezone(self.config_data)

    def _apply_timezone_change(self, previous: str, current: str) -> None:
        if previous == current:
            return
        self.scheduler.schedule_changed(self.config_data)
        with self._history_write() as (conn, timezone_name):
            refresh_exact_history_dates(conn, timezone_name)

    def _set_display_timezone(self, value: str) -> None:
        def update_timezone(config: dict[str, Any]) -> str:
            previous = configured_display_timezone(config)
            config["display_timezone"] = value
            return previous

        previous = self._update_config(update_timezone)
        self._apply_timezone_change(previous, value)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Open this library's database and finish writes before dispatch or response."""
        with closing(connect(self.db_path)) as conn, conn:
            yield conn

    def _start_worker_queue(self, *, resume_holds: bool = False) -> dict[str, Any]:
        dispatcher = _start_library_queue(
            self.dispatcher, self.paths, self.config_data, getattr(self, "plugin_manager", None),
            resume_holds=resume_holds,
        )
        if not dispatcher.get("blocked"):
            self.scheduler.clear_resolved_start_error(resume_holds=resume_holds)
        return dispatcher

    def _enqueue_and_start(
        self,
        enqueue: Callable[[sqlite3.Connection], Any],
    ) -> tuple[Any, dict[str, Any]]:
        with self._transaction() as conn:
            result = enqueue(conn)
        return result, self._start_worker_queue()

    def _handle_initialize(self) -> None:
        def enqueue(conn: sqlite3.Connection) -> dict[str, Any]:
            core_queue = enqueue_initialization_tasks(conn, self.config_data)
            plugin_manager = getattr(self, "plugin_manager", None)
            return {
                **core_queue,
                "plugins": (
                    plugin_manager.enqueue_hook(
                        conn,
                        "library_initialize",
                        manual=True,
                    )
                    if plugin_manager is not None
                    else []
                ),
            }

        queue_stats, dispatcher = self._enqueue_and_start(enqueue)
        self.send_json({"ok": True, "queue": queue_stats, "dispatcher": dispatcher})

    def _handle_metadata_start(self, params: dict[str, list[str]]) -> None:
        stale_days = _queue_integer(
            params, "stale_days", default=30, maximum=datetime.now(timezone.utc).toordinal() - 1,
        )
        if stale_days is None:
            self.send_json({"error": "Invalid stale_days"}, status=400)
            return
        force = (params.get("force") or ["0"])[0] in {"1", "true", "yes"}
        metadata_kind = (params.get("kind") or ["all"])[0].strip().lower()
        if metadata_kind not in {"all", "video", "channel"}:
            self.send_json(
                {"error": "Metadata kind must be all, video, or channel"},
                status=400,
            )
            return

        queue_stats, dispatcher = self._enqueue_and_start(
            lambda conn: enqueue_metadata_if_empty(
                conn, force=force, stale_days=max(0, stale_days), metadata_kind=metadata_kind,
            )
        )
        self.send_json({"queue": queue_stats, "dispatcher": dispatcher})

    def _handle_feature_backfill_start(self, params: dict[str, list[str]]) -> None:
        kind = (params.get("kind") or [""])[0].strip().lower()
        if kind not in FEATURE_BACKFILL_KINDS:
            self.send_json(
                {
                    "error": (
                        "Feature backfill kind must be video_visibility, "
                        "playlist_metadata, or channel_account"
                    )
                },
                status=400,
            )
            return
        limit = _queue_integer(params, "limit")
        if limit is None:
            self.send_json({"error": "Invalid limit"}, status=400)
            return
        queue_stats, dispatcher = self._enqueue_and_start(
            lambda conn: enqueue_feature_backfill(conn, kind, limit=max(0, limit))
        )
        self.send_json({"queue": queue_stats, "dispatcher": dispatcher})

    def _handle_playlist_scan_start(
        self,
        params: dict[str, list[str]],
    ) -> None:
        metadata_only = (params.get("metadata_only") or [""])[0].strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        queue_stats, dispatcher = self._enqueue_and_start(
            (
                enqueue_all_playlist_metadata_scan_items
                if metadata_only
                else lambda conn: enqueue_all_playlist_scan_items(
                    conn,
                    force=True,
                    discover_current=True,
                    manual=True,
                )
            )
        )
        self.send_json({"queue": queue_stats, "dispatcher": dispatcher})

    def _handle_history_fetch_start(self, mode: str) -> None:
        def enqueue(conn: sqlite3.Connection) -> None:
            enqueue_history_task(conn, mode, priority=0, manual=True)
            enqueue_account_sync_task(conn, priority=-1, manual=True)

        _, dispatcher = self._enqueue_and_start(enqueue)
        self.send_json({"dispatcher": dispatcher})

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        *,
        cache_control: str,
        status: int = 200,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle_page_get(self, path: str) -> bool:
        static_assets = {
            "/favicon.svg": (FAVICON_SVG, "image/svg+xml"),
            "/timezone.js": (TIMEZONE_JS, "text/javascript; charset=utf-8"),
            "/theme.js": (THEME_JS, "text/javascript; charset=utf-8"),
            "/library-client.js": (LIBRARY_CLIENT_JS, "text/javascript; charset=utf-8"),
            "/video-card.js": (VIDEO_CARD_JS, "text/javascript; charset=utf-8"),
            "/collection-card.js": (
                COLLECTION_CARD_JS,
                "text/javascript; charset=utf-8",
            ),
            "/entity-card-extensions.js": (
                ENTITY_CARD_EXTENSIONS_JS,
                "text/javascript; charset=utf-8",
            ),
            "/search-result-presentations.js": (
                SEARCH_RESULT_PRESENTATIONS_JS,
                "text/javascript; charset=utf-8",
            ),
            "/history-workflow.js": (
                HISTORY_WORKFLOW_JS,
                "text/javascript; charset=utf-8",
            ),
            "/browser-state.js": (BROWSER_STATE_JS, "text/javascript; charset=utf-8"),
            "/index.js": (INDEX_JS, "text/javascript; charset=utf-8"),
            "/admin-transport.js": (
                ADMIN_TRANSPORT_JS,
                "text/javascript; charset=utf-8",
            ),
            "/admin.js": (ADMIN_JS, "text/javascript; charset=utf-8"),
            "/admin-plugin-packages.js": (ADMIN_PLUGIN_PACKAGES_JS, "text/javascript; charset=utf-8"),
        }
        asset = static_assets.get(path)
        if asset is not None:
            text, content_type = asset
            self._send_bytes(
                text.encode("utf-8"),
                content_type,
                cache_control="no-cache",
            )
            return True
        if path == "/admin":
            self._send_bytes(
                self.render_page(ADMIN_HTML),
                "text/html; charset=utf-8",
                cache_control="no-store",
            )
            return True
        section, _, item = path.strip("/").partition("/")
        if path in {"/", "/index.html", "/search"}:
            label = ""
        elif section in BROWSER_SECTIONS:
            label = BROWSER_SECTIONS[section].get("detailLabel" if item else "label")
        else:
            label = self.plugin_manager.browser_route_label(path)
        if label is not None:
            self._send_bytes(
                self.render_page(INDEX_HTML, view_label=label),
                "text/html; charset=utf-8",
                cache_control="no-store",
            )
            return True
        return False

    def _handle_admin_get(self, parsed: urllib.parse.ParseResult) -> None:
        if parsed.path == "/api/admin/plugin-packages":
            try:
                self.send_json(self.plugin_installer.view(self.config_data, self.plugin_manager.statuses()))
            except (ValueError, OSError, KeyError) as exc:
                self.send_json({"error": f"Plugin catalog unavailable: {type(exc).__name__}"}, status=503)
            return
        if parsed.path == "/api/admin/service/status":
            self.send_json({"service": self.service_status()})
            return
        if parsed.path == "/api/admin/runtime/status":
            data = admin_runtime_status(self.db_path, self.dispatcher)
            data["service"] = self.service_status()
            data["youtubeOAuthStatus"] = self.youtube_oauth_status()
            self.send_json(data)
            return
        if parsed.path == "/api/admin/status":
            params = urllib.parse.parse_qs(parsed.query)
            include_logs = (params.get("include_logs") or ["1"])[0].strip().lower() not in {"0", "false", "no"}
            try:
                worker_queue_limit = max(0, min(10000, int((params.get("queue_limit") or ["500"])[0] or 500)))
            except ValueError:
                worker_queue_limit = 500
            data = admin_status(
                self.db_path,
                self.dispatcher,
                include_logs,
                worker_queue_limit,
            )
            data["dispatchSettings"] = self.dispatch_settings()
            data["settings"] = self.admin_settings()
            data["service"] = self.service_status()
            data["youtubeOAuthStatus"] = self.youtube_oauth_status()
            data["plugins"] = self.plugin_manager.statuses()
            self.send_json(data)
            return
        if parsed.path == "/api/admin/cookies/status":
            self.send_json(
                {
                    "cookies": {
                        kind: cookie_file_status(
                            getattr(self.paths, service.config_key),
                            service.expected_domains,
                        )
                        for kind, service in COOKIE_CONFIG.items()
                    }
                }
            )
            return
        if parsed.path == "/api/admin/queue/events":
            self.stream_worker_queue_events()
            return
        if parsed.path == "/api/admin/logs/events":
            self.stream_worker_log_events()
            return
        if parsed.path == "/api/admin/logs":
            params = urllib.parse.parse_qs(parsed.query)
            source = (params.get("source") or [""])[0].strip().lower()
            severity = (params.get("level") or [""])[0].strip().lower()
            if source == "all":
                source = ""
            if severity == "all":
                severity = ""
            try:
                limit = max(1, min(200, int((params.get("limit") or ["100"])[0] or 100)))
                offset = max(0, int((params.get("offset") or ["0"])[0] or 0))
            except ValueError:
                self.send_json({"error": "Invalid log pagination"}, status=400)
                return
            try:
                with self._transaction() as conn:
                    conn.execute("BEGIN")
                    rows, total = worker_log_page(
                        conn, limit=limit, offset=offset, source=source, severity=severity,
                    )
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            self.send_json({"limit": limit, "offset": offset, "total": total, "rows": rows})
            return
        if parsed.path == "/api/admin/queue":
            params = urllib.parse.parse_qs(parsed.query)
            queue_type = (params.get("type") or [""])[0]
            try:
                limit = max(1, min(100, int((params.get("limit") or ["20"])[0] or 20)))
            except ValueError:
                limit = 20
            try:
                offset = max(0, int((params.get("offset") or ["0"])[0] or 0))
            except ValueError:
                offset = 0
            include_total = (params.get("include_total") or ["1"])[0] not in {"0", "false", "no"}
            if queue_type != "worker":
                self.send_json({"error": "Unknown queue type"}, status=400)
                return
            with self._transaction() as conn:
                conn.execute("BEGIN")
                total = worker_queue_count(conn) if include_total else 0
                rows = worker_queue_rows(conn, limit=limit, offset=offset)
            self.send_json({
                "type": queue_type, "limit": limit, "offset": offset,
                "total": total, "rows": [dict(row) for row in rows],
            })
            return

        self.send_error(404, "Not found")

    def _handle_video_collection(self, params: dict[str, list[str]], *, playlist_id: str | None = None) -> None:
        scope = "playlist" if playlist_id is not None else (params.get("scope") or ["playlist"])[0]
        request = parse_search_request(params, collection=scope, playlist_id=playlist_id)
        query, excluded = split_search_query(request.query)
        if (
            scope == "channel"
            and query.strip()
            and set(params.get("video_search_plugin", [])) - {"__none__"}
        ):
            headers = getattr(self, "headers", {})
            referer = headers.get("Referer", "")
            host = headers.get("Host", "")
            from_channel_page = bool(host) and referer.startswith((
                f"http://{host}/channels/", f"https://{host}/channels/",
            ))
            if from_channel_page or headers.get("Sec-Fetch-Site") == "same-origin":
                # An older page still renders this response as videos.
                self.send_json(
                    {"error": "Reload this channel page to see matching subtitles, comments, and live chats as separate cards."},
                    status=409,
                )
                return
        try:
            evidence = video_plugin_query_data(
                self.plugin_manager, params, query, isolate_errors=True, excluded_terms=excluded,
            )
        except (LookupError, RuntimeError, TypeError, ValueError) as exc:
            self.send_json({"error": "Video filter unavailable", "message": plugin_message(exc)}, status=503)
            return
        conn = connect(self.db_path)
        try:
            data = search_collection(conn, request, _provider_matches(evidence, "video"))
        finally:
            conn.close()
        errors = evidence["errors"]
        if playlist_id is not None and query:
            by_video = {}
            for row in data["results"]:
                selected = {key: [] for key in row["pluginSearchMatches"]
                            if self.plugin_manager.supports_grouped_search_matches(key)}
                if selected and row["video_id"] not in by_video:
                    by_video[row["video_id"]] = {"item": row, "channelMatches": selected}
            hydrate_plugin_search_cards(self.plugin_manager, {"results": list(by_video.values())},
                                        query, errors, params)
            for row in data["results"]:
                if matched := by_video.get(row["video_id"]):
                    row["channelMatches"] = matched["channelMatches"]
        mark_incomplete_search(data, errors)
        self.send_json(data)

    def _handle_omni_search(self, params: dict[str, list[str]]) -> None:
        params = params.copy()
        count_provider = (params.get("video_option_count_plugin") or [""])[0]
        option_memberships = {}
        if count_provider:
            try:
                # Search determines the candidate videos; these buckets describe their presence, not their text.
                option_memberships = self.plugin_manager.video_search_option_memberships(count_provider, "")
            except Exception as exc:
                self.send_json({"error": "Video option counts unavailable", "message": plugin_message(exc)}, status=503)
                return
            # A count snapshot must not narrow matches by this provider's current options.
            params.pop(f"plugin_filters_{count_provider}", None)
            for key in ("result_plugin", "standalone_result_plugin", "clip_filter_plugin",
                        "clip_exclude_filter_plugin", "clip_facet_plugin", "clip_search_plugin"):
                params.pop(key, None)
            params.update(kinds=["video"], limit=["1"], offset=["0"])
        request = parse_search_request(params, display_timezone=effective_display_timezone(self.config_data))
        query, excluded = split_search_query(request.query)
        video_channel_id = request.scope.channel_id
        scoped_video_ids = None
        if video_channel_id:
            params["video_search_plugin"] = ["__none__"]
            scoped_video_ids = frozenset()
        playlist_group_key = request.scope.playlist_group
        channel_group_key = request.scope.channel_group
        known_playlist_ids: frozenset[str] | None = None
        known_channel_ids: frozenset[str] | None = None
        if playlist_group_key or channel_group_key or (video_channel_id and params.get("result_plugin") and request.query.strip()):
            conn = connect(self.db_path)
            try:
                if video_channel_id:
                    scoped_video_ids = frozenset(
                        row[0] for row in conn.execute(
                            "SELECT video_id FROM videos WHERE channel_id = ?", (video_channel_id,),
                        )
                    )
                if playlist_group_key:
                    known_playlist_ids = frozenset(
                        str(row[0])
                        for row in conn.execute(
                            "SELECT playlist_id FROM playlists WHERE playlist_id <> ''"
                        )
                    )
                if channel_group_key:
                    known_channel_ids = frozenset(
                        str(row[0])
                        for row in conn.execute(
                            "SELECT channel_id FROM channels WHERE channel_id <> ''"
                        )
                    )
            finally:
                conn.close()
        playlist_id_filter = (
            self.plugin_manager.playlist_ids_for_group(
                playlist_group_key,
                known_playlist_ids,
            )
            if playlist_group_key
            else None
        )
        channel_id_filter = (
            self.plugin_manager.channel_ids_for_group(
                channel_group_key,
                known_channel_ids,
            )
            if channel_group_key
            else None
        )
        try:
            plugin_data = video_plugin_query_data(
                self.plugin_manager,
                params,
                query,
                include_projections=not video_channel_id,
                isolate_errors=True,
                excluded_terms=excluded,
            )
        except (LookupError, RuntimeError, TypeError, ValueError) as exc:
            self.send_json(
                {"error": "Video filter unavailable", "message": plugin_message(exc)},
                status=503,
            )
            return
        search_cards = plugin_search_card_query_data(
            self.plugin_manager, params, query,
            unavailable_plugins={error["id"] for error in plugin_data["errors"]},
            video_ids=scoped_video_ids,
            excluded_terms=excluded,
        )
        search_cards["errors"].extend(plugin_data["errors"])
        if excluded:
            # Video facets already looked up their own hits. Query only the remaining providers.
            negative_params = {**params, "result_plugin": [
                key for key in params.get("result_plugin", ())
                if key not in plugin_data["video_search_match_memberships"]
            ]}
            omitted_cards = set()
            for term in excluded:
                negative = plugin_search_card_query_data(
                    self.plugin_manager, negative_params, term, video_ids=scoped_video_ids,
                )
                if negative["errors"]:
                    self.send_json({"error": "Search exclusions unavailable", "message": negative["errors"][0]["message"]},
                                   status=503)
                    return
                for row in negative["descriptors"]:
                    if row.get("video_id"):
                        plugin_data["omitted"].add(row["video_id"])
                    else:
                        omitted_cards.add((row["pluginId"], row["id"]))
            search_cards["descriptors"] = [
                row for row in search_cards["descriptors"] if (row["pluginId"], row.get("id")) not in omitted_cards
            ]
        option_keys = {key: f"{count_provider}:{key}" for key in option_memberships}
        plugin_data["video_facet_memberships"].update({
            option_keys[key]: ids for key, ids in option_memberships.items()
        })
        grouped_match_plugins = None
        if not video_channel_id and query_bool_param(params, "group_video_matches", default=False):
            video_match_plugins = set(plugin_data["video_search_match_memberships"])
            video_match_plugins.update(row["pluginId"] for row in search_cards["descriptors"] if not row.get("standalone"))
            grouped_match_plugins = {
                plugin_id for plugin_id in video_match_plugins
                if self.plugin_manager.supports_grouped_search_matches(plugin_id)
            }
        conn = connect(self.db_path)
        try:
            try:
                clip_plugin_data = clip_plugin_query_data(
                    self.plugin_manager,
                    params,
                    query,
                    library_clip_descriptors(conn) if not video_channel_id else (),
                    excluded_terms=excluded,
                )
            except (LookupError, RuntimeError, TypeError, ValueError) as exc:
                self.send_json(
                    {"error": "Clip filter unavailable", "message": plugin_message(exc)},
                    status=503,
                )
                return
            evidence = SearchEvidence(
                videos=_provider_matches(plugin_data, "video"),
                clips=_provider_matches(clip_plugin_data, "clip"),
                descriptors=search_cards["descriptors"],
                grouped_plugins=grouped_match_plugins,
                history=self.plugin_manager.history_occurrences()["events"] if not video_channel_id else None,
                excluded_history=params.get("exclude_history_plugin", []),
                playlist_ids=playlist_id_filter, channel_ids=channel_id_filter,
                projections=plugin_data["video_projections"],
            )
            data = search_omni(conn, request, evidence)
        finally:
            conn.close()
        if count_provider:
            if search_cards["errors"]:
                self.send_json({"error": "Video option counts unavailable"}, status=503)
                return
            facet_counts = data["metaCounts"].get("videoPlugins", {})
            self.send_json({"filterCounts": {key: facet_counts[value]["present"] for key, value in option_keys.items()}})
            return
        data["pluginFilterCounts"] = search_cards["filter_counts"]
        hydrate_plugin_search_cards(self.plugin_manager, data, query, search_cards["errors"], params)
        self.send_json(data)

    def _detail_playback(
        self, conn: sqlite3.Connection, video_id: str, zone: str,
    ) -> tuple[str, dict[str, Any]]:
        contributions = self.plugin_manager.history_occurrences(listen_video_id=video_id)
        events = contributions["events"]
        table, activity = prepare_video_playback(conn, events)
        playback = {}
        if activity:
            playback["track_activity"] = activity
            playback["listen_dates"] = [day for row in events if (day := occurrence_day(row, zone))]
        if contributions["errors"]:
            playback["pluginErrors"] = contributions["errors"]
        return table, playback

    def _handle_library_get(self, parsed: urllib.parse.ParseResult) -> None:
        if parsed.path == "/api/tags":
            params = urllib.parse.parse_qs(parsed.query)
            query = (params.get("q") or [""])[0]
            try:
                limit = min(100, max(1, int((params.get("limit") or ["20"])[0])))
            except ValueError:
                limit = 20
            conn = connect(self.db_path)
            try:
                tags = tag_suggestions(conn, query=query, limit=limit)
            finally:
                conn.close()
            self.send_json({"tags": tags})
            return
        if parsed.path.startswith("/plugins/"):
            suffix = parsed.path[len("/plugins/") :]
            plugin_id, separator, asset_path = suffix.partition("/assets/")
            if not separator or not plugin_id or not asset_path:
                self.send_json({"error": "Plugin browser asset is required"}, status=404)
                return
            status, content_type, body = self.plugin_manager.handle_browser_asset(
                plugin_id,
                urllib.parse.unquote(asset_path),
            )
            self._send_bytes(
                body,
                content_type,
                cache_control="no-cache",
                status=status,
            )
            return
        if parsed.path == "/api/plugins":
            self.send_json({"plugins": self.plugin_manager.statuses()})
            return
        if parsed.path.startswith("/api/plugins/"):
            suffix = parsed.path[len("/api/plugins/") :]
            plugin_id, separator, plugin_path = suffix.partition("/")
            if not separator or not plugin_path:
                self.send_json({"error": "Plugin route is required"}, status=404)
                return
            status, payload = self.plugin_manager.handle_api(
                plugin_id,
                "GET",
                plugin_path,
                urllib.parse.parse_qs(parsed.query),
            )
            self._send_plugin_json(payload, status)
            return
        if parsed.path == "/api/settings":
            conn = connect(self.db_path)
            try:
                self.send_json(
                    {
                        "displayTimezone": self.display_timezone_name(),
                        **self.layout_settings(),
                    }
                )
            finally:
                conn.close()
            return
        if parsed.path == "/api/bootstrap":
            conn = connect(self.db_path)
            try:
                contributions = self.plugin_manager.history_occurrences()
                zone = effective_display_timezone(self.config_data)
                data = library_bootstrap_data(conn, history=contributions["events"], display_timezone=zone)
                if contributions["events"]:
                    prepare_history(conn, contributions["events"], zone)
                    data["counts"]["history"] = conn.execute("SELECT COUNT(*) FROM browser_history_events").fetchone()[0]
                known_playlist_ids = frozenset(
                    str(row[0])
                    for row in conn.execute(
                        "SELECT playlist_id FROM playlists WHERE playlist_id <> ''"
                    )
                )
                known_channel_ids = frozenset(
                    str(row[0])
                    for row in conn.execute(
                        "SELECT channel_id FROM channels WHERE channel_id <> ''"
                    )
                )
            finally:
                conn.close()
            playlist_groups = self.plugin_manager.project_playlist_groups(
                known_playlist_ids
            )
            data["groups"].extend(playlist_groups["groups"])
            data["memberships"].extend(playlist_groups["memberships"])
            if playlist_groups["errors"]:
                data["pluginGroupErrors"] = playlist_groups["errors"]
            channel_groups = self.plugin_manager.project_channel_groups(
                known_channel_ids
            )
            data["channelGroups"] = channel_groups["groups"]
            data["channelMemberships"] = channel_groups["memberships"]
            if channel_groups["errors"]:
                data["pluginChannelGroupErrors"] = channel_groups["errors"]
            data["plugins"] = self.plugin_manager.statuses()
            self.send_json(data)
            return
        if parsed.path == "/api/playlists":
            params = urllib.parse.parse_qs(parsed.query)
            visibility_value = (params.get("visibility") or [""])[0]
            visibilities = (
                {value for value in visibility_value.split(",") if value}
                if visibility_value
                else None
            )
            page = SearchPage.collection(params)
            conn = connect(self.db_path)
            try:
                data = playlist_list_data(
                    conn,
                    query=(params.get("q") or [""])[0],
                    visibilities=visibilities,
                    include_unavailable=(params.get("unavailable") or ["0"])[0] == "1",
                    sort=(params.get("sort") or ["title"])[0],
                    unavailable_only=(params.get("unavailable_only") or ["0"])[0] == "1",
                    group_key=(params.get("group_key") or [""])[0],
                    limit=page.limit,
                    offset=page.offset,
                )
            finally:
                conn.close()
            self.send_json(data)
            return
        if parsed.path.startswith("/api/clips/"):
            clip_id = urllib.parse.unquote(parsed.path[len("/api/clips/") :]).strip()
            params = urllib.parse.parse_qs(parsed.query)
            conn = connect(self.db_path)
            try:
                zone = effective_display_timezone(self.config_data)
                data = clip_detail_data(
                    conn, clip_id, display_timezone=zone,
                    playback_for=lambda source: self._detail_playback(conn, source, zone),
                )
            finally:
                conn.close()
            if data is not None:
                facets: dict[str, bool] = {}
                try:
                    for plugin_id in dict.fromkeys(params.get("clip_facet_plugin") or []):
                        clip_ids, _search_matches = self.plugin_manager.filter_clips(
                            plugin_id,
                            "",
                            (data,),
                        )
                        facets[plugin_id] = str(data["clip_id"]) in clip_ids
                except (LookupError, RuntimeError, TypeError, ValueError) as exc:
                    self.send_json(
                        {"error": "Clip filter unavailable", "message": plugin_message(exc)},
                        status=503,
                    )
                    return
                data["pluginFacets"] = facets
            if data is None:
                self.send_json({"error": "Clip not found"}, status=404)
            else:
                self.send_json(data)
            return
        if parsed.path.startswith("/api/playlists/"):
            suffix = parsed.path[len("/api/playlists/") :]
            is_videos = suffix.endswith("/videos")
            playlist_id = urllib.parse.unquote(suffix[: -len("/videos")] if is_videos else suffix)
            if is_videos:
                self._handle_video_collection(urllib.parse.parse_qs(parsed.query), playlist_id=playlist_id)
                return
            conn = connect(self.db_path)
            try:
                data = playlist_detail_data(conn, playlist_id)
            finally:
                conn.close()
            if data is None:
                self.send_json({"error": "Playlist not found"}, status=404)
            else:
                self.send_json(data)
            return
        if parsed.path == "/api/videos":
            self._handle_video_collection(urllib.parse.parse_qs(parsed.query))
            return
        if parsed.path == "/api/videos/batch":
            params = urllib.parse.parse_qs(parsed.query)
            video_ids = list(dict.fromkeys(params.get("id") or []))
            if not video_ids:
                self.send_json({"error": "At least one video id is required"}, status=400)
                return
            if len(video_ids) > 100:
                self.send_json({"error": "At most 100 video ids are allowed"}, status=400)
                return
            conn = connect(self.db_path)
            try:
                data = video_summaries_data(conn, video_ids)
            finally:
                conn.close()
            self.send_json(data)
            return
        if match := re.fullmatch(r"/api/videos/([A-Za-z0-9_-]{11})/match-lines", parsed.path):
            params = urllib.parse.parse_qs(parsed.query)
            query = (params.get("q") or [""])[0].strip()
            provider = (params.get("panel") or [""])[0]
            try:
                filters = plugin_search_filter_kwargs(params, provider)
                rows = self.plugin_manager.playable_search_lines(provider, [match[1]], query, **filters) if query else {}
            except (LookupError, RuntimeError, TypeError, ValueError) as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            self.send_json({"lines": rows.get(match[1], [])})
            return
        if parsed.path.startswith("/api/videos/"):
            video_id = urllib.parse.unquote(parsed.path[len("/api/videos/") :])
            zone = effective_display_timezone(self.config_data)
            conn = connect(self.db_path)
            try:
                history_table, playback = self._detail_playback(conn, video_id, zone)
                data = video_detail_data(conn, video_id, history_table=history_table, display_timezone=zone)
                params = urllib.parse.parse_qs(parsed.query)
                note_query = (params.get("match_note") or [""])[0]
                if data and note_query:
                    attach_video_note_matches(conn, [data], note_query)
                if data and (query := (params.get("match") or [""])[0]):
                    attach_search_hits(conn, "video", [data], query, query_set_param(params, "fields") or set())
            finally:
                conn.close()
            if data is None:
                projection = self.plugin_manager.projected_video(video_id)
                if projection is not None:
                    data = projected_video_data(projection)
            if data is None:
                self.send_json({"error": "Video not found"}, status=404)
            else:
                data.update(playback)
                self.send_json(data)
            return
        if parsed.path == "/api/channels/batch":
            params = urllib.parse.parse_qs(parsed.query)
            channel_ids = list(dict.fromkeys(params.get("id") or []))
            if not channel_ids:
                self.send_json({"error": "At least one channel id is required"}, status=400)
                return
            if len(channel_ids) > 100:
                self.send_json({"error": "At most 100 channel ids are allowed"}, status=400)
                return
            conn = connect(self.db_path)
            try:
                data = channel_summaries_data(conn, channel_ids)
            finally:
                conn.close()
            self.send_json(data)
            return
        if parsed.path == "/api/channels":
            params = urllib.parse.parse_qs(parsed.query)
            category_value = (params.get("categories") or [""])[0]
            categories = {value for value in category_value.split(",") if value} if category_value else None
            page = SearchPage.collection(params)
            conn = connect(self.db_path)
            try:
                data = channel_list_data(
                    conn,
                    query=(params.get("q") or [""])[0],
                    categories=categories,
                    subscribed_only=(params.get("subscribed_only") or ["0"])[0] == "1",
                    sort=(params.get("sort") or ["title"])[0],
                    limit=page.limit,
                    offset=page.offset,
                )
            finally:
                conn.close()
            self.send_json(data)
            return
        if parsed.path.startswith("/api/channels/"):
            suffix = parsed.path[len("/api/channels/") :]
            is_videos = suffix.endswith("/videos")
            is_playlists = suffix.endswith("/playlists")
            resource_suffix = "/videos" if is_videos else "/playlists" if is_playlists else ""
            channel_reference = urllib.parse.unquote(
                suffix[: -len(resource_suffix)] if resource_suffix else suffix
            )
            conn = connect(self.db_path)
            try:
                channel = channel_detail_data(conn, channel_reference)
                if is_videos or is_playlists:
                    params = urllib.parse.parse_qs(parsed.query)
                    page = SearchPage.collection(params)
                    sort = (params.get("sort") or ["title"])[0]
                    if channel is None:
                        data = None
                    elif is_videos:
                        request = SearchRequest(
                            scope=SearchScope(collection="playlist", channel_id=channel["channel_id"]),
                            sort=sort, page=page,
                        )
                        data = search_collection(conn, request, ProviderMatches())
                    else:
                        data = playlist_list_data(
                            conn, owner_channel_id=channel["channel_id"], sort=sort, limit=page.limit, offset=page.offset,
                        )
                else:
                    data = channel
            finally:
                conn.close()
            if data is None:
                self.send_json({"error": "Channel not found"}, status=404)
            else:
                self.send_json(data)
            return
        if parsed.path == "/api/search":
            self._handle_omni_search(urllib.parse.parse_qs(parsed.query))
            return
        if parsed.path == "/api/history/search":
            params = urllib.parse.parse_qs(parsed.query)
            query = (params.get("q") or [""])[0]
            channel_id = (params.get("channel_id") or [""])[0]
            search_fields = query_set_param(params, "search_fields")
            try:
                limit = max(1, int((params.get("limit") or ["200"])[0] or 200))
            except ValueError:
                limit = 200
            try:
                offset = max(0, int((params.get("offset") or ["0"])[0] or 0))
            except ValueError:
                offset = 0
            contributions = self.plugin_manager.history_occurrences()
            conn = connect(self.db_path)
            try:
                data = history_search_data(
                    conn,
                    query,
                    limit=limit,
                    offset=offset,
                    channel_id=channel_id,
                    search_fields=search_fields,
                    plugin_events=contributions["events"],
                    display_timezone=effective_display_timezone(self.config_data),
                )
            finally:
                conn.close()
            data["pluginErrors"] = contributions["errors"]
            self.send_json(data)
            return
        if parsed.path == "/api/history/activity":
            params = urllib.parse.parse_qs(parsed.query)
            start_date = (params.get("start") or [""])[0]
            end_date = (params.get("end") or [""])[0]
            channel_id = (params.get("channel_id") or [""])[0]
            query = (params.get("q") or [""])[0]
            search_fields = query_set_param(params, "search_fields")
            contributions = self.plugin_manager.history_occurrences()
            conn = connect(self.db_path)
            try:
                data = history_activity_data(
                    conn,
                    start_date=start_date,
                    end_date=end_date,
                    channel_id=channel_id,
                    query=query,
                    search_fields=search_fields,
                    plugin_events=contributions["events"],
                    display_timezone=effective_display_timezone(self.config_data),
                )
            finally:
                conn.close()
            data["pluginErrors"] = contributions["errors"]
            self.send_json(data)
            return

        return super().do_GET()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if self._handle_page_get(parsed.path):
            return
        if parsed.path.startswith("/api/admin/"):
            self._handle_admin_get(parsed)
            return
        self._handle_library_get(parsed)

    def _content_type(self) -> str:
        return self.headers.get("Content-Type", "").partition(";")[0].strip().lower()

    def _local_origin(self, *, required: bool = False) -> bool:
        value = self.headers.get("Origin", "")
        if not value:
            return not required
        try:
            origin = urllib.parse.urlsplit(value)
        except ValueError:
            return False
        return origin.scheme in {"http", "https"} and origin.netloc == self.headers.get("Host")

    def _request_body(self, limit: int) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= limit:
            self.close_connection = True
            raise ValueError("Invalid request length")
        data = self.rfile.read(length)
        if len(data) != length:
            self.close_connection = True
            raise EOFError("Incomplete request body")
        return data

    def _json_request(self, label: str, limit: int) -> dict[str, Any] | None:
        try:
            data = self._request_body(limit)
        except ValueError:
            self.send_json({"error": f"{label} JSON body must be from 1 byte to {limit // 1024} KiB"}, status=413)
            return None
        except EOFError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return None
        try:
            body = _decode_json(data)
        except ValueError:
            self.send_json({"error": f"{label} JSON body is invalid"}, status=400)
            return None
        if not isinstance(body, dict):
            self.send_json({"error": f"{label} JSON body must be an object"}, status=400)
            return None
        return body

    def _handle_cookie_post(self, parsed: urllib.parse.ParseResult) -> None:
        kind = parsed.path.rsplit("/", 1)[-1]
        cookie_config = COOKIE_CONFIG.get(kind)
        if cookie_config is None:
            self.send_json({"error": "Unknown cookie service"}, status=404)
            return
        if self.headers.get("X-YT-Library-Admin") != "1":
            self.send_json({"error": "Missing admin request header"}, status=403)
            return
        if not self._local_origin():
            self.send_json({"error": "Cross-origin cookie updates are not allowed"}, status=403)
            return
        if self._content_type() != "text/plain":
            self.send_json({"error": "Cookie updates require text/plain content"}, status=415)
            return
        try:
            content = self._request_body(MAX_COOKIE_FILE_BYTES)
        except ValueError:
            self.send_json({"error": "Cookie content must be from 1 byte to 2 MiB"}, status=413)
            return
        except EOFError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        try:
            status = replace_cookie_file(
                getattr(self.paths, cookie_config.config_key),
                content,
                cookie_config.expected_domains,
                expected_kind=kind,
            )
        except CookieFileError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        with closing(connect(self.db_path)) as conn, conn:
            log_worker_queue_event(
                conn,
                "info",
                f"{cookie_config.label} cookies updated via Admin upload; "
                "authentication will be checked on the next request.",
            )
        self.send_json({"ok": True, "kind": kind, "status": status})

    def _handle_plugin_post(self, parsed: urllib.parse.ParseResult) -> None:
        suffix = parsed.path[len("/api/plugins/") :]
        plugin_id, separator, plugin_path = suffix.partition("/")
        if not separator or not plugin_id or not plugin_path:
            self.send_json({"error": "Plugin route is required"}, status=404)
            return
        if self._content_type() != "application/json":
            self.send_json({"error": "Plugin mutations require application/json"}, status=415)
            return
        if not self._local_origin():
            self.send_json({"error": "Cross-origin plugin mutations are not allowed"}, status=403)
            return
        body = self._json_request("Plugin", PLUGIN_JSON_REQUEST_BYTES)
        if body is None:
            return
        status, payload = self.plugin_manager.handle_api(
            plugin_id,
            "POST",
            urllib.parse.unquote(plugin_path),
            urllib.parse.parse_qs(parsed.query),
            body,
        )
        self._send_plugin_json(payload, status)

    def _send_plugin_json(self, payload: Any, status: int) -> None:
        try:
            body = plugin_json_bytes(payload)
        except Exception:
            self.send_json({"error": "Plugin returned an invalid JSON response"}, status=503)
            return
        self._send_json_bytes(body, status)

    def _handle_annotation_put(self, parsed: urllib.parse.ParseResult) -> None:
        match = re.fullmatch(
            r"/api/annotations/(video|clip|playlist|channel)/([^/]+)",
            parsed.path,
        )
        if match is None:
            self.send_json({"error": "Annotation route is invalid"}, status=404)
            return
        if self._content_type() != "application/json":
            self.send_json({"error": "Annotation updates require application/json"}, status=415)
            return
        if not self._local_origin():
            self.send_json({"error": "Cross-origin annotation updates are not allowed"}, status=403)
            return
        body = self._json_request("Annotation", 128 * 1024)
        if body is None:
            return
        note = body.get("note", "")
        tags = body.get("tags", [])
        if not isinstance(note, str) or not isinstance(tags, list) or any(
            not isinstance(tag, str) for tag in tags
        ):
            self.send_json(
                {"error": "Annotation note must be text and tags must be a text list"},
                status=400,
            )
            return
        entity_kind, encoded_entity_id = match.groups()
        entity_id = urllib.parse.unquote(encoded_entity_id)
        conn = connect(self.db_path)
        try:
            try:
                with conn:
                    # Entering the connection alone does not start a transaction before a savepoint.
                    conn.execute("BEGIN")
                    annotation = save_entity_annotation(
                        conn,
                        entity_kind,
                        entity_id,
                        note=note,
                        tags=tags,
                    )
            except KeyError:
                self.send_json({"error": "Entity was not found"}, status=404)
                return
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
        finally:
            conn.close()
        self.send_json(
            {
                "ok": True,
                "kind": entity_kind,
                "id": entity_id,
                **annotation,
            }
        )

    def _handle_preference_post(
        self,
        parsed: urllib.parse.ParseResult,
        params: dict[str, list[str]],
    ) -> None:
        if parsed.path == "/api/settings/layout":
            context = (params.get("context") or [""])[0].strip().lower()
            layout = (params.get("value") or [""])[0].strip().lower()
            config_key = {
                "search": "search_card_layout",
                "playlist": "playlist_card_layout",
                "history": "history_card_layout",
                "channel-playlisted-videos": "channel_playlisted_video_card_layout",
                "channel-playlists": "channel_playlist_card_layout",
                "channel-history": "channel_history_card_layout",
            }.get(context)
            if config_key is None or layout not in CARD_LAYOUTS:
                self.send_json({"error": "Invalid card layout preference"}, status=400)
                return
            self._update_config(lambda config: config.__setitem__(config_key, layout))
            self.send_json({"ok": True, "context": context, "layout": layout})
            return
        if parsed.path == "/api/settings/sort":
            context = (params.get("context") or [""])[0].strip().lower()
            sort = (params.get("value") or [""])[0].strip().lower()
            if sort not in SORT_PREFERENCE_VALUES.get(context, frozenset()):
                self.send_json({"error": "Invalid sort preference"}, status=400)
                return
            def update_sort(config: dict[str, Any]) -> None:
                preferences = configured_sort_preferences(config)
                preferences[context] = sort
                config["sort_preferences"] = preferences

            self._update_config(update_sort)
            self.send_json({"ok": True, "context": context, "sort": sort})
            return
        if parsed.path == "/api/settings/page-size":
            try:
                page_size = int((params.get("value") or [""])[0])
            except ValueError:
                page_size = 0
            if page_size not in PAGE_SIZES:
                self.send_json({"error": "Invalid page size preference"}, status=400)
                return
            self._update_config(
                lambda config: config.__setitem__("page_size", page_size)
            )
            self.send_json({"ok": True, "pageSize": page_size})
            return
        if parsed.path == "/api/settings/partial-completion-minimum":
            try:
                minimum_percent = int((params.get("value") or [""])[0])
            except ValueError:
                minimum_percent = 0
            if not 1 <= minimum_percent <= 99:
                self.send_json(
                    {"error": "Partial completion minimum must be from 1 to 99"},
                    status=400,
                )
                return
            self._update_config(
                lambda config: config.__setitem__(
                    "partial_completion_min_percent",
                    minimum_percent,
                )
            )
            self.send_json(
                {
                    "ok": True,
                    "partialCompletionMinPercent": minimum_percent,
                }
            )
            return
        if parsed.path == "/api/settings/hide-empty-filters":
            enabled_value = (params.get("enabled") or [""])[0].strip().lower()
            if enabled_value not in {"0", "1", "false", "true"}:
                self.send_json(
                    {"error": "Invalid hide empty filters preference"},
                    status=400,
                )
                return
            enabled = enabled_value in {"1", "true"}
            self._update_config(
                lambda config: config.__setitem__("hide_empty_filters", enabled)
            )
            self.send_json({"ok": True, "hideEmptyFilters": enabled})
            return
        if parsed.path == "/api/settings/plugin-page-preferences":
            plugin_id = (params.get("plugin_id") or [""])[0]
            raw = (params.get("preferences") or [""])[0]
            try:
                if len(raw) > 10000:
                    raise ValueError("Invalid plugin page preferences")
                values = _decode_json(raw)
                normalized = configured_plugin_page_preferences({"plugin_page_preferences": {plugin_id: values}})
                if normalized.get(plugin_id) != values or not isinstance(values, dict):
                    raise ValueError("Invalid plugin page preferences")
            except (ValueError, TypeError):
                self.send_json({"error": "Invalid plugin page preferences"}, status=400)
                return

            def update_page_preferences(config: dict[str, Any]) -> None:
                preferences = configured_plugin_page_preferences(config)
                preferences[plugin_id] = values
                config["plugin_page_preferences"] = preferences

            self._update_config(update_page_preferences)
            self.send_json({"ok": True, "preferences": values})
            return
        if parsed.path == "/api/settings/filter-preference":
            preference_key = (params.get("key") or [""])[0].strip()
            enabled_value = (params.get("enabled") or [""])[0].strip().lower()
            if not valid_filter_preference_key(preference_key):
                self.send_json({"error": "Invalid filter preference"}, status=400)
                return
            if enabled_value not in {"0", "1", "false", "true"}:
                self.send_json({"error": "Invalid filter preference value"}, status=400)
                return
            enabled = enabled_value in {"1", "true"}
            def update_filter_preferences(config: dict[str, Any]) -> dict[str, bool]:
                preferences = configured_filter_preferences(config)
                if enabled:
                    preferences[preference_key] = True
                else:
                    preferences.pop(preference_key, None)
                config["filter_preferences"] = preferences
                return preferences

            preferences = self._update_config(update_filter_preferences)
            self.send_json(
                {
                    "ok": True,
                    "key": preference_key,
                    "enabled": enabled,
                    "filterPreferences": preferences,
                }
            )
            return
        if parsed.path == "/api/settings/search-filter-tree":
            raw_nodes = (params.get("expanded") or [""])[0]
            nodes = list(dict.fromkeys(
                node.strip() for node in raw_nodes.split(",") if node.strip()
            ))
            if len(nodes) > 100 or any(
                not valid_search_filter_tree_node(node) for node in nodes
            ):
                self.send_json({"error": "Invalid search filter tree state"}, status=400)
                return
            self._update_config(
                lambda config: config.__setitem__("search_filter_tree_expanded", nodes)
            )
            self.send_json(
                {
                    "ok": True,
                    "searchFilterTreeExpanded": nodes,
                }
            )
            return
        if parsed.path == "/api/settings/navigation-group-tree":
            raw_nodes = params.get("collapsed") or []
            nodes = list(dict.fromkeys(node.strip() for node in raw_nodes))
            if len(nodes) > 1_000 or any(
                not valid_navigation_group_tree_node(node) for node in nodes
            ):
                self.send_json(
                    {"error": "Invalid navigation group tree state"},
                    status=400,
                )
                return
            self._update_config(
                lambda config: config.__setitem__(
                    "navigation_group_tree_collapsed",
                    nodes,
                )
            )
            self.send_json(
                {
                    "ok": True,
                    "navigationGroupTreeCollapsed": nodes,
                }
            )
            return

    def _handle_admin_configuration_post(
        self,
        parsed: urllib.parse.ParseResult,
        params: dict[str, list[str]],
    ) -> None:
        if parsed.path == "/api/admin/update-schedule":
            frequency = (params.get("frequency") or [""])[0].strip().lower()
            if not valid_update_frequency(frequency):
                self.send_json(
                    {"error": "Update frequency must be off, hourly, or daily"},
                    status=400,
                )
                return
            update_time = (params.get("at") or [""])[0].strip()
            hour_minute = (params.get("minute") or [""])[0].strip()
            if frequency == "daily" and not valid_update_time(update_time):
                self.send_json({"error": "Update time must use HH:MM"}, status=400)
                return
            if frequency == "hourly" and not valid_update_hour_minute(hour_minute):
                self.send_json(
                    {"error": "Hourly update minute must be between 0 and 59"},
                    status=400,
                )
                return
            def update_schedule(config: dict[str, Any]) -> None:
                config["update_frequency"] = frequency
                if valid_update_time(update_time):
                    config["update_time"] = update_time
                if valid_update_hour_minute(hour_minute):
                    config["update_hour_minute"] = int(hour_minute)

            self._update_config(update_schedule)
            self.scheduler.schedule_changed(self.config_data)
            self.send_json({"ok": True, "settings": self.admin_settings()})
            return
        if parsed.path == "/api/admin/advanced":
            enabled = _admin_flag((params.get("enabled") or [""])[0])
            if enabled is None:
                self.send_json({"error": "Advanced mode must be enabled or disabled"}, status=400)
                return
            self._update_config(
                lambda config: config.__setitem__("admin_advanced", enabled)
            )
            self.send_json({"ok": True, "settings": self.admin_settings()})
            return
        if parsed.path == "/api/admin/archivarix-auto-retry":
            retry_enabled = _admin_flag((params.get("enabled") or [""])[0])
            if retry_enabled is None:
                self.send_json({"error": "Auto retry must be enabled or disabled"}, status=400)
                return
            self._update_config(
                lambda config: config.__setitem__("archivarix_auto_retry", retry_enabled)
            )
            self.scheduler.schedule_changed(self.config_data)
            self.send_json({"ok": True, "settings": self.admin_settings()})
            return
        if parsed.path == "/api/admin/settings":
            changes: dict[str, Any] = {}
            for key in ("use_proxy", "youtube_data_api_enabled", "hide_empty_filters"):
                if key in params:
                    flag = _admin_flag(params[key][0])
                    if flag is None:
                        self.send_json({"error": f"{key} must be enabled or disabled"}, status=400)
                        return
                    changes[key] = flag
            if "week_start" in params:
                week_start = params["week_start"][0].strip().lower()
                if week_start not in WEEK_STARTS:
                    self.send_json({"error": f"Invalid week start: {week_start}"}, status=400)
                    return
                changes["week_start"] = week_start
            if "display_timezone" in params:
                timezone_name = params["display_timezone"][0].strip()
                if not valid_timezone_name(timezone_name):
                    self.send_json({"error": f"Invalid IANA timezone: {timezone_name}"}, status=400)
                    return
                changes["display_timezone"] = timezone_name

            def update_admin_settings(config: dict[str, Any]) -> tuple[str, str, bool]:
                previous_timezone = configured_display_timezone(config)
                previous_proxy = configured_proxy(config)
                config.update(changes)
                if configured_use_proxy(config) and not configured_proxy_address(config):
                    raise ValueError("Enter a SOCKS5 proxy URL or clear Use proxy")
                return previous_timezone, configured_display_timezone(config), previous_proxy != configured_proxy(config)

            try:
                if "proxy" in params:
                    changes["proxy"] = validated_socks5_proxy_url(params["proxy"][0])
                if not changes:
                    raise ValueError("No settings supplied")
                previous_timezone, timezone_name, proxy_changed = self._update_config(update_admin_settings)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            self._apply_timezone_change(previous_timezone, timezone_name)
            if proxy_changed:
                conn = connect(self.db_path)
                try:
                    with conn:
                        clear_external_service_block(conn, "proxy")
                finally:
                    conn.close()
                self.request_restart()
            self.send_json(
                {
                    "ok": True,
                    "settings": self.admin_settings(),
                    "restartScheduled": proxy_changed,
                    "service": self.service_status(),
                }
            )
            return
        if parsed.path == "/api/admin/service/restart":
            scheduled = self.request_restart()
            self.send_json(
                {
                    "ok": True,
                    "restartScheduled": scheduled,
                    "service": self.service_status(),
                }
            )
            return
        if parsed.path == "/api/settings/timezone":
            value = (params.get("value") or [""])[0].strip()
            if not valid_timezone_name(value):
                self.send_json({"error": f"Invalid IANA timezone: {value}"}, status=400)
                return
            self._set_display_timezone(value)
            self.send_json({"ok": True, "displayTimezone": value})
            return
        if parsed.path == "/api/admin/dispatch-settings":
            try:
                job_dispatch_delay = float(
                    (params.get("job_dispatch_delay_seconds") or [""])[0]
                )
                request_delay_min = float(
                    (params.get("request_delay_min_seconds") or [""])[0]
                )
                request_delay_max = float(
                    (params.get("request_delay_max_seconds") or [""])[0]
                )
                youtube_max_in_flight = int(
                    (params.get("youtube_max_in_flight") or [""])[0]
                )
                archivarix_max_in_flight = int(
                    (params.get("archivarix_max_in_flight") or [""])[0]
                )
            except ValueError:
                self.send_json(
                    {"error": "Dispatch settings must be numbers"},
                    status=400,
                )
                return
            request_delays = (
                job_dispatch_delay,
                request_delay_min,
                request_delay_max,
            )
            if (
                any(not math.isfinite(value) for value in request_delays)
                or any(value < 0 for value in request_delays)
            ):
                self.send_json(
                    {"error": "Delays must be finite and zero or greater"},
                    status=400,
                )
                return
            if request_delay_max < request_delay_min:
                self.send_json(
                    {"error": "Throttle maximum must be greater than or equal to minimum"},
                    status=400,
                )
                return
            if not 1 <= youtube_max_in_flight <= 100:
                self.send_json(
                    {"error": "YouTube max in flight must be between 1 and 100"},
                    status=400,
                )
                return
            if not 1 <= archivarix_max_in_flight <= 20:
                self.send_json(
                    {"error": "Archivarix max in flight must be between 1 and 20"},
                    status=400,
                )
                return
            dispatch_mode = (
                (params.get("dispatch_mode") or [""])[0].strip().lower()
            )
            if dispatch_mode not in {"delay", "throttle"}:
                self.send_json(
                    {"error": "Dispatch mode must be delay or throttle"},
                    status=400,
                )
                return
            def update_dispatch_settings(config: dict[str, Any]) -> None:
                config["dispatch_mode"] = dispatch_mode
                config["job_dispatch_delay_seconds"] = job_dispatch_delay
                config["request_delay_min_seconds"] = request_delay_min
                config["request_delay_max_seconds"] = request_delay_max
                config["youtube_max_in_flight"] = youtube_max_in_flight
                config["archivarix_max_in_flight"] = archivarix_max_in_flight

            self._update_config(update_dispatch_settings)
            self.dispatcher.update_dispatch_settings(
                dispatch_mode,
                job_dispatch_delay,
                youtube_max_in_flight,
                archivarix_max_in_flight,
            )
            configure_request_pacing(self.config_data)
            self.send_json(
                {
                    "ok": True,
                    "dispatchSettings": self.dispatch_settings(),
                }
            )
            return

    def _handle_admin_action_post(
        self,
        parsed: urllib.parse.ParseResult,
        params: dict[str, list[str]],
    ) -> None:
        plugin_enabled_match = re.fullmatch(
            r"/api/admin/plugins/([a-z][a-z0-9_-]*)/enabled",
            parsed.path,
        )
        if plugin_enabled_match:
            self._handle_plugin_toggle(plugin_enabled_match.group(1), params)
            return
        plugin_process_match = re.fullmatch(
            r"/api/admin/plugins/([a-z][a-z0-9_-]*)/processes/"
            r"([a-z][a-z0-9_-]*)/enqueue",
            parsed.path,
        )
        if plugin_process_match:
            self._handle_plugin_process(*plugin_process_match.groups(), params)
            return

        path = parsed.path
        if path == "/api/admin/initialize":
            self._handle_initialize()
        elif path == "/api/admin/update/start":
            self._handle_update_start()
        elif path == "/api/admin/metadata/start":
            self._handle_metadata_start(params)
        elif path == "/api/admin/clips/discover":
            self._handle_clip_discovery()
        elif path == "/api/admin/feature-backfill/start":
            self._handle_feature_backfill_start(params)
        elif path == "/api/admin/queue/add-target":
            self._handle_queue_target(params)
        elif path == "/api/admin/queue/rebuild":
            self._handle_queue_rebuild()
        elif path == "/api/admin/queue/clear":
            self._handle_queue_clear()
        elif path == "/api/admin/queue/remove":
            self._handle_queue_remove(params)
        elif path == BOUND_QUEUE_START:
            self._start_bound_queue()
        elif path in {"/api/admin/queue/start", "/api/admin/queue/resume"}:
            self._handle_queue_start(path, params)
        elif path == "/api/admin/archivarix/retry":
            result = retry_archivarix_queue(
                self.paths,
                self.config_data,
                queue_dispatcher=self.dispatcher,
                plugin_manager=self.plugin_manager,
            )
            self.send_json({"ok": True, **result})
        elif path == "/api/admin/proxy/retry":
            self._handle_proxy_retry()
        elif path == "/api/admin/queue/stop":
            result = self.dispatcher.request_stop()
            self.send_json({"ok": True, **result})
        elif path == "/api/admin/playlists/start":
            self._handle_playlist_scan_start(params)
        elif path == "/api/admin/playlists/reconcile":
            self._handle_playlist_reconciliation()
        elif path == "/api/admin/live-history/start":
            self._handle_history_fetch_start("recent")
        elif path == "/api/admin/live-history/verify":
            self._handle_history_fetch_start("verify")
        elif path == "/api/admin/history/import-takeout":
            self._handle_takeout_import()
        elif path == "/api/admin/history/reconcile":
            with self._history_write() as (conn, timezone_name):
                stats = rebuild_history_reconciliation(conn, timezone_name)
            self.send_json({"ok": True, **stats})
        else:
            self.send_error(404, "Not found")

    def _handle_plugin_toggle(self, plugin_id: str, params: dict[str, list[str]]) -> None:
        if getattr(self, "plugin_installer", None) is not None:
            self.send_json({"error": "Use Admin package management for coordinated enable/disable"}, status=409)
            return
        plugins = self.config_data.get("plugins")
        plugin_config = plugins.get(plugin_id) if isinstance(plugins, dict) else None
        if not isinstance(plugin_config, dict):
            self.send_json(
                {"error": f"Plugin is not configured: {plugin_id}"},
                status=404,
            )
            return
        enabled = (params.get("enabled") or [""])[0].strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        previous_enabled = plugin_config.get("enabled") is True
        if previous_enabled == enabled:
            self.send_json(
                {
                    "ok": True,
                    "pluginId": plugin_id,
                    "enabled": enabled,
                    "restartScheduled": False,
                    "service": self.service_status(),
                }
            )
            return
        if self.dispatcher.is_alive():
            self.send_json(
                {"error": "Stop active workers before changing plugin state"},
                status=409,
            )
            return
        current_status = next(
            (
                status
                for status in self.plugin_manager.statuses()
                if status.get("id") == plugin_id
            ),
            {},
        )
        display_name = str(current_status.get("name") or "").strip()

        def update_plugin_state(config: dict[str, Any]) -> None:
            plugins = config.get("plugins")
            current_plugin = (
                plugins.get(plugin_id) if isinstance(plugins, dict) else None
            )
            if not isinstance(current_plugin, dict):
                raise KeyError(f"Plugin is not configured: {plugin_id}")
            if display_name:
                current_plugin["name"] = display_name
            current_plugin["enabled"] = enabled

        try:
            self._update_config(update_plugin_state)
        except KeyError:
            self.send_json({"error": f"Plugin is not configured: {plugin_id}"}, status=404)
            return
        scheduled = self.request_restart()
        self.send_json(
            {
                "ok": True,
                "pluginId": plugin_id,
                "enabled": enabled,
                "restartScheduled": bool(scheduled or self.restart_pending()),
                "service": self.service_status(),
            }
        )

    def _handle_plugin_process(
        self, plugin_id: str, worker_id: str, params: dict[str, list[str]],
    ) -> None:
        try:
            with self._transaction() as conn:
                queue = self.plugin_manager.enqueue_process(conn, plugin_id, worker_id, params, manual=True)
        except LookupError as exc:
            self.send_json({"error": str(exc)}, status=404)
            return
        except (RuntimeError, TypeError, ValueError) as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        dispatcher = self._start_worker_queue()
        self.send_json({"ok": True, "queue": queue, "dispatcher": dispatcher})

    def _handle_update_start(self) -> None:
        result = enqueue_library_update(
            self.paths,
            self.config_data,
            queue_dispatcher=self.dispatcher,
            plugin_manager=getattr(self, "plugin_manager", None),
        )
        queued_at = utc_now()
        self.scheduler.record_update_result(
            result.get("queue") or {},
            scheduled=False,
            queued_at=queued_at,
        )
        result["queue"] = {
            **(result.get("queue") or {}),
            "source": "manual",
            "queuedAt": queued_at,
        }
        self.send_json({"ok": True, **result})

    def _handle_clip_discovery(self) -> None:
        subject_key, dispatcher = self._enqueue_and_start(
            lambda conn: enqueue_clip_item(conn, task_type="discover", mode="all", priority=0, manual=True)
        )
        self.send_json({"ok": True, "subject_key": subject_key, "dispatcher": dispatcher})

    def _handle_queue_target(self, params: dict[str, list[str]]) -> None:
        target = (params.get("target") or [""])[0]
        with self._transaction() as conn:
            try:
                result = enqueue_worker_queue_target(conn, target)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            video_id = result.get("video_id", "")
            plugin_queue = (
                self.plugin_manager.enqueue_hook(
                    conn,
                    "video_scan",
                    {"video_id": [video_id]},
                    manual=True,
                )
                if video_id
                else []
            )
        self.send_json({"ok": True, **result, "pluginQueue": plugin_queue})

    def _handle_queue_rebuild(self) -> None:
        if self.dispatcher.is_alive():
            self.send_json({"error": "Stop active workers before rebuilding the queue"}, status=409)
            return
        with self._transaction() as conn:
            queue = rebuild_library_queue(conn, self.config_data)
        self.send_json(
            {
                "ok": True,
                "cleared": queue["cleared"],
                "clearedByType": queue["cleared_by_type"],
                "preserved": queue["preserved"],
                "preservedByType": queue["preserved_by_type"],
                "metadata": {
                    "cleared": queue["cleared_by_type"].get("metadata", 0),
                    "inserted": queue["metadata"],
                },
                "playlists": {
                    "cleared": queue["cleared_by_type"].get("playlist", 0),
                    "inserted": queue["playlist_scans"],
                },
                "history": queue["history"],
                "account": queue["account"],
                "clips": queue["clips"],
                "discovery": queue["discovery"],
                "started": False,
            }
        )

    def _handle_queue_clear(self) -> None:
        if self.dispatcher.is_alive():
            self.send_json({"error": "Stop active workers before clearing the queue"}, status=409)
            return
        with self._transaction() as conn:
            cleared = clear_worker_queue(conn)
        self.send_json({"ok": True, "cleared": cleared})

    def _handle_queue_remove(self, params: dict[str, list[str]]) -> None:
        queue_id = _queue_integer(params, "queue_id")
        if not queue_id:
            self.send_json({"error": "Missing queue_id"}, status=400)
            return
        with self._transaction() as conn:
            removed = remove_worker_queue_entry(conn, queue_id)
        self.send_json({"ok": removed, "removed": removed})

    def _handle_queue_start(self, path: str, params: dict[str, list[str]]) -> None:
        resume_holds = (
            path.endswith("/resume")
            or params.get("resume_holds") == ["1"]
            or params.get("resume_youtube") == ["1"]
        )
        dispatcher = self._start_worker_queue(resume_holds=resume_holds)
        if (
            dispatcher.get("blocked")
            and not resume_holds
            and params.get("automatic") != ["1"]
            and (self.headers.get("Origin") or self.headers.get("Sec-Fetch-Site") == "same-origin")
        ):
            # Older Admin tabs used the same URL as automatic starts.
            self.send_json({
                "error": f"{dispatcher['message']} Reload Admin before using Start queue.",
                "dispatcher": dispatcher,
            }, status=409)
            return
        self.send_json({"ok": True, "dispatcher": dispatcher})

    def _handle_proxy_retry(self) -> None:
        with self._transaction() as conn:
            was_blocked = external_service_block(conn, "proxy")["blocked"]
            log_worker_queue_event(
                conn,
                "info",
                "Proxy retry requested; restarting the worker queue.",
            )
        dispatcher = self._start_worker_queue()
        with closing(connect(self.db_path)) as conn:
            proxy_block = external_service_block(conn, "proxy")
        self.send_json(
            {
                "ok": not bool(dispatcher.get("blocked")),
                "cleared": bool(was_blocked and not proxy_block["blocked"]),
                "proxyBlock": proxy_block,
                "dispatcher": dispatcher,
            }
        )

    def _handle_playlist_reconciliation(self) -> None:
        with self._transaction() as conn:
            run_id = uuid.uuid4().hex
            started_at = utc_now()
            runs = WorkerRunRecorder(conn, "playlist")
            runs.start(
                run_id,
                message="Playlist reconciliation started",
                started_at=started_at,
                requested_limit=0,
            )
            log_playlist_scan_event(conn, run_id, "info", "Playlist reconciliation started")
            stats = rebuild_playlist_reconciliation(conn)
            message = (
                f"Playlist reconciliation complete: {stats['rows']} rows, "
                f"{stats['inferred']} inferred, {stats['ambiguous']} ambiguous"
            )
            runs.finish(
                run_id,
                status="complete",
                message=message,
                total=stats["playlists"],
                processed=stats["playlists"],
                found=stats["inferred"],
                failed=0,
            )
            log_playlist_scan_event(conn, run_id, "info", message)
        self.send_json({"ok": True, "run_id": run_id, **stats})

    def _handle_takeout_import(self) -> None:
        try:
            ensure_directory(self.takeout_dir)
        except OSError as exc:
            self.send_json({"error": f"Could not create Takeout directory: {exc}"}, status=500)
            return
        run_id = uuid.uuid4().hex
        started_at = utc_now()
        with self._transaction() as conn:
            WorkerRunRecorder(conn, "history").start(
                run_id,
                message="Takeout directory import started",
                started_at=started_at,
                requested_limit=0,
            )
            log_live_history_event(conn, run_id, "info", "Takeout directory import started")
        try:
            import_stats = import_history(
                argparse.Namespace(
                    db=str(self.db_path),
                    takeout=str(self.takeout_dir),
                    history_key="",
                    config_data=self.config_data,
                )
            )
        except Exception as exc:
            source_error = isinstance(exc, TakeoutSourceError)
            message = str(exc) if source_error else f"Takeout import failed ({type(exc).__name__})"
            with self._transaction() as conn:
                WorkerRunRecorder(conn, "history").finish(
                    run_id,
                    status="error",
                    message=message,
                    failed=1,
                )
                log_live_history_event(conn, run_id, "error", message)
            self.send_json({"error": message}, status=400 if source_error else 500)
            return
        message = takeout_import_message(import_stats)
        with self._transaction() as conn:
            WorkerRunRecorder(conn, "history").finish(
                run_id,
                status="complete",
                message=message,
                total=import_stats["total_watch_rows"],
                processed=import_stats["total_watch_rows"],
                found=import_stats["inserted_watch_rows"],
                skipped=import_stats["duplicate_watch_rows"],
            )
            log_live_history_event(conn, run_id, "info", message)
        self.send_json({"ok": True, "run_id": run_id, "message": message, **import_stats})

    def _start_bound_queue(self) -> None:
        service = self.service_status()
        if service["status"] != "running":
            self.send_json({"error": "Queue target changed or is restarting"}, status=409)
            return
        self.send_json({"ok": True, "service": service, "dispatcher": self._start_worker_queue()})

    def _reject_paused_write(self) -> bool:
        installer = getattr(self, "plugin_installer", None)
        if not installer or not installer.maintenance():
            return False
        self.close_connection = True
        self.send_json({"error": "Plugin maintenance is pausing mutations; try again after restart"}, status=409)
        return True

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if parsed.path == "/api/admin/plugin-packages":
            self._handle_package_post()
            return
        if parsed.path not in {"/api/admin/queue/stop", "/api/admin/service/restart"} and self._reject_paused_write():
            return
        if parsed.path.startswith("/api/plugins/"):
            self._handle_plugin_post(parsed)
            return
        if parsed.path.startswith("/api/admin/cookies/"):
            self._handle_cookie_post(parsed)
            return
        if parsed.path in PREFERENCE_POST_PATHS:
            self._handle_preference_post(parsed, params)
            return
        if parsed.path in ADMIN_CONFIGURATION_POST_PATHS:
            self._handle_admin_configuration_post(parsed, params)
            return
        if parsed.path.startswith("/api/admin/"):
            self._handle_admin_action_post(parsed, params)
            return
        self.send_error(404, "Not found")

    def _handle_package_post(self) -> None:
        installer = self.plugin_installer
        if (not installer or self.headers.get("X-YT-Library-Admin") != "1"
                or not secrets.compare_digest(self.headers.get("X-YT-Library-Token", ""), installer.token)
                or not self._local_origin(required=True)
                or self.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}):
            self.close_connection = True
            self.send_json({"error": "Same-origin Admin token required"}, status=403)
            return
        try:
            if not installer.supported():
                raise PackageError("Manage packages from the standard configured service in this checkout's .venv")
            if self._content_type() != "application/json":
                raise ValueError("Expected a bounded JSON request")
            try:
                data = self._request_body(4096)
            except (ValueError, EOFError) as exc:
                raise ValueError("Expected a complete bounded JSON request") from exc
            payload = _decode_json(data)
            if not isinstance(payload, dict):
                raise ValueError("Expected an object")
            if payload == {"action": "refresh"}:
                if installer.busy():
                    raise PackageError("Wait for active maintenance before refreshing the catalog")
                installer.refresh(self.config_data)
            elif payload == {"action": "recover"}:
                op = installer.operation()
                if not op or not installer.busy():
                    raise PackageError("No unfinished operation to recover")
                installer.launch(op)
            else:
                installer.begin(payload)
            self.send_json({"ok": True}, status=202)
        except (ValueError, OSError) as exc:
            self.close_connection = True
            message = str(exc) if isinstance(exc, ValueError) else "Could not launch plugin maintenance"
            self.send_json({"error": message}, status=409)

    def do_PUT(self) -> None:
        if self._reject_paused_write():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/annotations/"):
            self._handle_annotation_put(parsed)
            return
        self.send_error(404, "Not found")

    def do_DELETE(self) -> None:
        if self._reject_paused_write():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/settings/timezone":
            self.send_error(404, "Not found")
            return
        value = ""
        self._set_display_timezone(value)
        self.send_json({"ok": True, "displayTimezone": value})

    def render_page(self, template: str, *, view_label: str = "") -> bytes:
        timezone_name = self.display_timezone_name()
        config = json.dumps(
            {
                "displayTimezone": timezone_name,
                "appVersion": __version__,
                "libraryId": self.library_id,
                **({"browserSections": BROWSER_SECTIONS} if template == INDEX_HTML else {}),
                **self.layout_settings(),
            },
            ensure_ascii=False,
        )
        scripts = (
            f"<script>window.YT_LIBRARY_CONFIG={config};</script>"
            '<script src="/library-client.js"></script>'
            '<script src="/timezone.js"></script>'
            '<script src="/video-card.js"></script>'
            '<script src="/collection-card.js"></script>'
            '<script src="/entity-card-extensions.js"></script>'
            '<script src="/search-result-presentations.js"></script>'
            '<script src="/history-workflow.js"></script>'
            '<script src="/browser-state.js"></script>'
        )
        shell = template.replace("{{YTL_VERSION}}", __version__)
        if template == ADMIN_HTML:
            shell = shell.replace("{{ADMIN_VERSION}}", html.escape(self.admin_version.label))
            shell = shell.replace("{{ADMIN_VERSION_TITLE}}", html.escape(self.admin_version.title))
        shell = shell.replace("{{YTL_TITLE_SUFFIX}}", " - {{YTL_HEADING}}" if view_label else "")
        shell = shell.replace("{{YTL_HEADING}}", html.escape(view_label))
        return shell.replace("</head>", scripts + "</head>").encode("utf-8")

    def display_timezone_name(self) -> str:
        return configured_display_timezone(self.config_data)

    def layout_settings(self) -> dict[str, Any]:
        return {
            "weekStart": configured_week_start(self.config_data),
            "hideEmptyFilters": configured_hide_empty_filters(self.config_data),
            "searchCardLayout": configured_search_card_layout(self.config_data),
            "playlistCardLayout": configured_playlist_card_layout(self.config_data),
            "historyCardLayout": configured_history_card_layout(self.config_data),
            "channelPlaylistedVideoCardLayout": (
                configured_channel_playlisted_video_card_layout(self.config_data)
            ),
            "channelPlaylistCardLayout": configured_channel_playlist_card_layout(
                self.config_data
            ),
            "channelHistoryCardLayout": configured_channel_history_card_layout(
                self.config_data
            ),
            "sortPreferences": configured_sort_preferences(self.config_data),
            "pageSize": configured_page_size(self.config_data),
            "partialCompletionMinPercent": (
                configured_partial_completion_min_percent(self.config_data)
            ),
            "filterPreferences": configured_filter_preferences(self.config_data),
            "pluginPagePreferences": configured_plugin_page_preferences(self.config_data),
            "searchFilterTreeExpanded": configured_search_filter_tree_expanded(
                self.config_data
            ),
            "navigationGroupTreeCollapsed": (
                configured_navigation_group_tree_collapsed(self.config_data)
            ),
        }

    def dispatch_settings(self) -> dict[str, Any]:
        request_delay_min, request_delay_max = configured_request_delay_range(
            self.config_data
        )
        dispatch_mode = configured_dispatch_mode(self.config_data)
        job_dispatch_delay = configured_job_dispatch_delay(self.config_data)
        return {
            "dispatch_mode": dispatch_mode,
            "job_dispatch_delay_seconds": job_dispatch_delay,
            "effective_job_dispatch_delay_seconds": (
                0.0 if dispatch_mode == "throttle" else job_dispatch_delay
            ),
            "request_delay_min_seconds": request_delay_min,
            "request_delay_max_seconds": request_delay_max,
            "youtube_max_in_flight": configured_youtube_max_in_flight(
                self.config_data
            ),
            "archivarix_max_in_flight": configured_archivarix_max_in_flight(
                self.config_data
            ),
        }

    def admin_settings(self) -> dict[str, Any]:
        return {
            "displayTimezone": configured_display_timezone(self.config_data),
            "weekStart": configured_week_start(self.config_data),
            "hideEmptyFilters": configured_hide_empty_filters(self.config_data),
            "useProxy": configured_use_proxy(self.config_data),
            "proxy": configured_proxy_address(self.config_data),
            "updateFrequency": configured_update_frequency(self.config_data),
            "updateHourMinute": configured_update_hour_minute(self.config_data),
            "updateTime": configured_update_time(self.config_data),
            "updateSchedule": self.scheduler.status(self.config_data),
            "archivarixAutoRetry": configured_archivarix_auto_retry(self.config_data),
            "youtubeDataApiEnabled": configured_youtube_data_api_enabled(self.config_data),
            "adminAdvanced": configured_admin_advanced(self.config_data),
        }

    def youtube_oauth_status(self) -> dict[str, Any]:
        from .youtube_data_api import youtube_oauth_status
        return youtube_oauth_status(
            self.paths.youtube_oauth_token,
            enabled=configured_youtube_data_api_enabled(self.config_data),
        )

    def service_status(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "versionLabel": self.admin_version.label,
            "versionTitle": self.admin_version.title,
            "libraryId": self.library_id,
            "status": "restarting" if self.restart_pending() else "running",
            "pid": os.getpid(),
            "startedAt": self.service_started_at,
            "serverTime": utc_timestamp(datetime.now(timezone.utc)),
        }

    def send_json(
        self, data: Any, status: int = 200, *, headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_json_bytes(body, status, headers=headers)

    def _send_json_bytes(
        self, body: bytes, status: int, *, headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._send_bytes(body, "application/json; charset=utf-8", cache_control="no-store", status=status, headers=headers)

    def send_sse(self, event: str, data: Any, event_id: int | None = None) -> None:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        parts = []
        if event_id is not None:
            parts.append(f"id: {event_id}\n")
        parts.append(f"event: {event}\n")
        parts.append(f"data: {payload}\n\n")
        self.wfile.write("".join(parts).encode("utf-8"))
        self.wfile.flush()

    def _stream_admin_events(self, stream: QueueEvents | LogEvents) -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            with closing(connect(self.db_path)) as conn:
                last_heartbeat = time.monotonic()
                while not self.stream_stop.is_set():
                    with conn:
                        conn.execute("BEGIN")
                        frames = stream.poll(conn)
                    if frames:
                        for frame in frames:
                            if self.stream_stop.is_set():
                                return
                            self.send_sse(*frame)
                        last_heartbeat = time.monotonic()
                        continue
                    if time.monotonic() - last_heartbeat >= 15:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        last_heartbeat = time.monotonic()
                    self.stream_stop.wait(0.5)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            self.close_connection = True

    def stream_worker_queue_events(self) -> None:
        self._stream_admin_events(QueueEvents())

    def stream_worker_log_events(self) -> None:
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        self._stream_admin_events(LogEvents(display_rows=params.get("view") == ["rows"]))

    def translate_path(self, path: str) -> str:
        """SimpleHTTPRequestHandler uses this for both file GET and HEAD. Empty means no file."""
        return resolve_thumbnail(path, self.paths, ROOT)

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), format % args))

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        if self.command == "POST" and self.path.partition("?")[0] == "/api/admin/settings":
            # Proxy addresses can contain credentials. Keep settings values out of access logs.
            self.log_message('"%s /api/admin/settings %s" %s %s', self.command, self.request_version, code, size)
        else:
            super().log_request(code, size)


def serve(args: argparse.Namespace, *, plugin_installer: Installer) -> None:
    paths: LibraryPaths = args.paths
    library_id = paths.routing_id()
    admin_version = AdminVersion.from_checkout(ROOT)
    restart_requested = threading.Event()

    def restart_pending() -> bool:
        return restart_requested.is_set()

    def request_restart() -> bool:
        if restart_requested.is_set():
            return False
        restart_requested.set()

        def shutdown_after_response() -> None:
            time.sleep(0.35)
            server.shutdown()

        threading.Thread(target=shutdown_after_response, daemon=True).start()
        return True

    def handler(*handler_args, **handler_kwargs):
        return LibraryHandler(
            *handler_args,
            runtime=runtime,
            library_id=library_id,
            service_started_at=service_started_at,
            admin_version=admin_version,
            restart_pending=restart_pending,
            request_restart=request_restart,
            plugin_installer=plugin_installer,
            directory=str(ROOT),
            **handler_kwargs,
        )

    with ExitStack() as cleanup:
        server = http.server.ThreadingHTTPServer((args.host, args.port), handler, bind_and_activate=False)
        cleanup.callback(server.server_close)
        # Windows SO_REUSEADDR can allow two live listeners on the same address.
        server.allow_reuse_address = os.name != "nt"
        server.server_bind()
        ensure_config_file(args.config_data)
        migrate_database(paths.database)
        try:
            with closing(connect(paths.database)) as conn, conn:
                conn.execute("SELECT 1 FROM playlists LIMIT 1")
                clear_external_service_block(conn, "rate_limit")
                server.server_activate()
        except sqlite3.OperationalError as exc:
            raise SystemExit(f"Database schema migration failed: {exc}") from exc
        configure_request_pacing(args.config_data)
        reconcile_worker_runs(paths.database)
        runtime = LibraryRuntime(paths, args.config_data)
        cleanup.callback(runtime.shutdown)
        service_started_at = utc_now()
        runtime.start()
        print(f"Serving http://{args.host}:{args.port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped")
    if restart_requested.is_set():
        print("Restarting service")
        launch_service_replacement()
