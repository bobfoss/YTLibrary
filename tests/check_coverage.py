"""Check a fresh coverage.py JSON report before moving a production boundary."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile


# Ratchet independently as characterization grows. These are floors, not targets.
STATEMENT_FLOOR = 95.6
BRANCH_FLOOR = 92.3
PROTECTED = {
    "yt_library/playlist_dates.py",
    "yt_library/playlist_membership.py",
    "yt_library/links.py",
    "yt_library/queue_queries.py",
    "yt_library/log_queries.py", "yt_library/admin_events.py",
    "yt_library/server.py::LibraryHandler._stream_admin_events",
    "yt_library/server.py::LibraryHandler.send_sse", "yt_library/server.py::LibraryHandler.stream_worker_queue_events",
    "yt_library/server.py::LibraryHandler.stream_worker_log_events",
    "yt_library/library/broadcasts.py", "yt_library/broadcasts.py",
    "yt_library/annotations.py", "yt_library/config.py", "yt_library/history.py",
    "yt_library/request_pacing.py", "yt_library/worker_runs.py", "yt_library/youtube_identity.py",
    "yt_library_manager.py", "yt_library/core.py::enqueue_library_queue_plan",
    "yt_library/server.py::UpdateScheduler", "yt_library/server.py::enqueue_library_update",
    "yt_library/server.py::retry_archivarix_queue", "yt_library/server.py::LibraryHandler._handle_annotation_put",
    "yt_library/core.py::save_video_recovery", "yt_library/storage/entities.py",
    "yt_library/database.py::delete_playlist_and_orphaned_unwatched_videos",
    "yt_library/cli.py", "yt_library/application/paths.py",
    "yt_library/server.py::serve", "yt_library/server.py::serve.handler",
    "yt_library/server.py::serve.request_restart", "yt_library/server.py::serve.restart_pending",
    "yt_library/server.py::serve.request_restart.shutdown_after_response",
    "yt_library/server.py::LibraryHandler.service_status", "yt_library/server.py::LibraryHandler._start_bound_queue",
    "yt_library/server.py::LibraryHandler._start_worker_queue",
    "yt_library/server.py::LibraryRuntime", "yt_library/server.py::_start_library_queue",
    "yt_library/server.py::enqueue_recent_broadcast_retries",
    "yt_library/server.py::_queue_integer", "yt_library/server.py::LibraryHandler._handle_admin_action_post",
    "yt_library/server.py::LibraryHandler._handle_plugin_toggle.update_plugin_state",
    "yt_library/server.py::LibraryHandler._handle_plugin_toggle", "yt_library/server.py::LibraryHandler._handle_plugin_process",
    "yt_library/server.py::LibraryHandler._handle_update_start", "yt_library/server.py::LibraryHandler._handle_clip_discovery",
    "yt_library/server.py::LibraryHandler._handle_queue_target", "yt_library/server.py::LibraryHandler._handle_queue_rebuild",
    "yt_library/server.py::LibraryHandler._handle_queue_clear", "yt_library/server.py::LibraryHandler._handle_queue_remove",
    "yt_library/server.py::LibraryHandler._handle_queue_start", "yt_library/server.py::LibraryHandler._handle_proxy_retry",
    "yt_library/server.py::LibraryHandler._handle_playlist_reconciliation", "yt_library/server.py::LibraryHandler._handle_takeout_import",
    "yt_library/storage/__init__.py", "yt_library/core.py::metadata_queue_count",
    "yt_library/core.py::enqueue_metadata_item", "yt_library/core.py::enqueue_metadata_if_empty",
    "yt_library/core.py::enqueue_all_playlist_scan_items", "yt_library/core.py::enqueue_all_playlist_metadata_scan_items",
    "yt_library/core.py::enqueue_feature_backfill", "yt_library/core.py::feature_backfill_candidate_rows",
    "yt_library/core.py::clear_worker_queue", "yt_library/core.py::clear_automatic_worker_queue_type",
    "yt_library/core.py::enqueue_initialization_tasks", "yt_library/core.py::enqueue_update_tasks",
    "yt_library/core.py::rebuild_library_queue", "yt_library/core.py::remove_worker_queue_entry",
    "yt_library/server.py::LibraryHandler._handle_metadata_start", "yt_library/server.py::LibraryHandler._handle_feature_backfill_start",
    "yt_library/server.py::LibraryHandler._handle_playlist_scan_start",
    "yt_library/server.py::archivarix_auto_retry_due", "yt_library/server.py::_parse_utc_timestamp",
    "yt_library/plugin_storage.py", "yt_library/plugins.py::PluginContext.resolve_path",
    "yt_library/plugins.py::PluginManager.__init__", "yt_library/plugins.py::PluginManager._load_plugin",
    "yt_library/plugins.py::PluginManager.shutdown",
    "yt_library/plugins.py::PluginManager._identifiers_for_group",
    "yt_library/plugins.py::PluginManager.run_worker", "yt_library/plugins.py::PluginTaskWorker",
    "yt_library/plugins.py::PluginWorkerRuntime.log", "yt_library/plugins.py::PluginWorkerRuntime._interrupt_access_failure",
    "yt_library/plugin_transport.py", "yt_library/core.py::request_bytes",
    "yt_library/network.py::read_response_bytes",
    "yt_library/plugins.py::_plugin_identifier", "yt_library/plugins.py::_task_payload_json",
    "yt_library/plugins.py::PluginPlanningContext.latest_worker_outcomes",
    "yt_library/plugins.py::_normalize_worker_result", "yt_library/plugins.py::_normalize_worker_result.count",
    "yt_library/plugins.py::_worker_message", "yt_library/plugins.py::PluginWorkerRuntime._write_log",
    "yt_library/plugins.py::_PluginRecord.worker_processes",
    "yt_library/plugins.py::_asset_error", "yt_library/plugins.py::_plugin_diagnostic",
    "yt_library/plugins.py::plugin_json_bytes", "yt_library/plugins.py::PluginManager._record_status",
    "yt_library/plugins.py::PluginManager._loaded_status", "yt_library/plugins.py::PluginManager.handle_api",
    "yt_library/plugins.py::PluginManager.handle_browser_asset", "yt_library/server.py::LibraryHandler._handle_plugin_post",
    "yt_library/server.py::LibraryHandler._send_plugin_json", "yt_library/server.py::LibraryHandler._send_json_bytes",
    "yt_library/core.py::metadata_queue_candidate_rows", "yt_library/queries.py::_history_event_order_sql",
    "yt_library/queries.py::_video_candidate_query", "yt_library/queries.py::_latest_playback_sort_at",
    "yt_library/queries.py::_sort_omni_results",
    "yt_library/plugin_history.py", "yt_library/history_projection.py",
    "yt_library/plugins.py::PluginManager.history_occurrences", "yt_library/plugins.py::PluginManager.library_history_snapshot",
    "yt_library/plugins.py::PluginContext.library_history_snapshot",
    "yt_library/server.py::LibraryHandler._history_write", "yt_library/server.py::LibraryHandler._apply_timezone_change",
    "yt_library/server.py::LibraryHandler._set_display_timezone",
    "yt_library/sources/my_activity.py",
    "yt_library/database.py::connect", "yt_library/core.py::existing_takeout_history_event_keys",
    "yt_library/history_reconciliation.py", "yt_library/storage/my_activity.py",
    "yt_library/core.py::SessionCheck", "yt_library/sources/youtube_access.py",
    "yt_library/core.py::history_page_login_state", "yt_library/core.py::youtube_page_login_state",
    "yt_library/core.py::youtube_page_requires_login", "yt_library/core.py::record_youtube_access_failure",
    "yt_library/core.py::record_cookie_auth_status", "yt_library/core.py::clear_cookie_auth_status",
    "yt_library/core.py::load_cookie_jar", "yt_library/core.py::youtube_auth_cookies",
    "yt_library/core.py::youtube_cookie_diagnostics", "yt_library/core.py::youtube_session_status",
    "yt_library/sources/ytdlp.py", "yt_library/core.py::archivarix_session_status",
    "yt_library/core.py::cookie_value", "yt_library/core.py::opener_cookie_jar",
    "yt_library/cookie_files.py",
    "yt_library/core.py::request_youtubei_json",
    "yt_library/plugins.py::PluginManager.enqueue_process", "yt_library/plugins.py::PluginManager.enqueue_hook",
    "yt_library/plugins.py::PluginWorkerRuntime.enqueue_process", "yt_library/plugins.py::_normalize_plugin_task",
    "yt_library/server.py::LibraryHandler._transaction", "yt_library/server.py::LibraryHandler._enqueue_and_start",
    "yt_library/plugins.py::PluginContext.youtube_video_session",
    "yt_library/plugins.py::PluginContext.my_activity_session", "yt_library/plugins.py::PluginContext.youtube_browse_session",
    "yt_library/plugins.py::PluginContext.youtube_account_identity",
    "yt_library/library/videos.py", "yt_library/library/channels.py",
    "yt_library/library/playlists.py", "yt_library/library/recovery.py",
    "yt_library/plugins.py::PluginWorkerRuntime.discover_videos", "yt_library/plugins.py::_discovered_video_titles",
    "yt_library/core.py::store_video_metadata", "yt_library/core.py::store_channel_metadata",
    "yt_library/core.py::_observed_playlist_ownership", "yt_library/core.py::_save_playlist_header",
    "yt_library/core.py::dominant_playlist_owner_identity", "yt_library/core.py::library_playlist_owner_identity",
    "yt_library/core.py::save_discovered_playlists",
    "yt_library/core.py::_save_playlist_video", "yt_library/core.py::save_playlist_scan",
    "yt_library/core.py::save_playlist_metadata_observation", "yt_library/core.py::save_liked_video_reactions",
    "yt_library/server.py::LibraryHandler._handle_library_get",
    "yt_library/server.py::LibraryHandler._handle_page_get", "yt_library/server.py::LibraryHandler.render_page",
    "yt_library/server.py::LibraryHandler._handle_omni_search",
    "yt_library/server.py::LibraryHandler._handle_video_collection",
    "yt_library/server.py::plugin_search_filter_kwargs", "yt_library/server.py::plugin_search_card_query_data",
    "yt_library/server.py::hydrate_plugin_search_cards", "yt_library/server.py::mark_incomplete_search",
    "yt_library/server.py::video_plugin_query_data", "yt_library/server.py::_provider_matches",
    "yt_library/server.py::clip_plugin_query_data", "yt_library/queries.py::_selected",
    "yt_library/queries.py::_video_filters", "yt_library/queries.py::_video_facet_columns",
    "yt_library/queries.py::_sql_set_clause", "yt_library/queries.py::_video_filter_clause",
    "yt_library/queries.py::video_collection_data", "yt_library/queries.py::search_collection",
    "yt_library/search_hits.py", "yt_library/queries.py::_search_text_match",
    "yt_library/queries.py::_title_or_id_match", "yt_library/queries.py::_history_filter_conditions",
    "yt_library/queries.py::_hydrate_collection_page", "yt_library/queries.py::_omni_video_sql_data",
    "yt_library/queries.py::omni_search_data", "yt_library/queries.py::_normalize_search",
    "yt_library/queries.py::_prepare_playables", "yt_library/queries.py::_match_sets",
    "yt_library/queries.py::_select_omni_candidates", "yt_library/queries.py::_filter_omni_candidates",
    "yt_library/queries.py::_group_omni_page", "yt_library/queries.py::_hydrate_omni_page",
    "yt_library/queries.py::search_omni", "yt_library/queries.py::clip_detail_data",
    "yt_library/queries.py::_clip_items", "yt_library/queries.py::_hydrate_clips",
    "yt_library/queries.py::_group_predicates", "yt_library/queries.py::_search_match_tables",
    "yt_library/queries.py::_clip_candidates", "yt_library/queries.py::_playlist_candidates",
    "yt_library/queries.py::_channel_candidates", "yt_library/queries.py::_hidden_slot_candidates",
    "yt_library/queries.py::_projected_candidates", "yt_library/queries.py::_video_filter_clause.matches",
    "yt_library/search_request.py",
    "yt_library/plugin_installation.py", "scripts/plugin_installation.py",
    "yt_library/plugin_packages.py", "scripts/plugin_packages.py", "scripts/smoke_plugin_wheel.py",
    "yt_library/server.py::LibraryHandler._reject_paused_write", "yt_library/server.py::LibraryHandler.do_POST",
    "yt_library/server.py::LibraryHandler.do_PUT", "yt_library/server.py::LibraryHandler.do_DELETE",
    "yt_library/server.py::LibraryHandler._handle_package_post", "yt_library/server.py::LibraryHandler.translate_path",
    "yt_library/server.py::LibraryHandler._handle_admin_get",
    "yt_library/plugins.py::_browser_assets", "yt_library/plugins.py::_browser_collection",
    "yt_library/plugins.py::_required_host_features", "yt_library/plugins.py::_installed_entry_points",
    "yt_library/plugins.py::_plugin_admin_inputs", "yt_library/plugins.py::_plugin_admin_actions",
    "yt_library/plugins.py::_plugin_admin_metrics", "yt_library/plugins.py::_plugin_admin_settings",
    "yt_library/plugins.py::_worker_processes", "yt_library/plugins.py::PluginManager.process_definition",
    "yt_library/plugins.py::PluginManager.process_definitions",
    "yt_library/plugins.py::_normalized_navigation_group_projection", "yt_library/plugins.py::_navigation_memberships_for_known_identifiers",
    "yt_library/plugins.py::PluginManager._project_navigation_groups", "yt_library/plugins.py::PluginManager.project_playlist_groups",
    "yt_library/plugins.py::PluginManager.project_channel_groups", "yt_library/plugins.py::PluginManager.playlist_ids_for_group",
    "yt_library/plugins.py::PluginManager.channel_ids_for_group",
    "yt_library/queries.py::channel_list_data", "yt_library/queries.py::playlist_list_data",
    "yt_library/queries.py::_date_only_sort_at", "yt_library/queries.py::_watch_calendar_date",
    "yt_library/queries.py::channel_summaries_data", "yt_library/queries.py::resolve_channel_id",
    "yt_library/queries.py::channel_detail_data",
    "yt_library/core.py::_ensure_playlist_parent", "yt_library/core.py::_record_playlist_scan_failure",
    "yt_library/core.py::_playlist_scan_counts", "yt_library/core.py::playlist_missing_status",
    "yt_library/core.py::save_playlist_missing_status", "yt_library/core.py::save_playlist_scan_error",
    "yt_library/core.py::reconcile_missing_library_playlists",
    "yt_library/queries.py::_video_collection_category_sql", "yt_library/queries.py::_empty_meta_counts",
    "yt_library/queries.py::_empty_facet", "yt_library/queries.py::_video_reaction_category",
    "yt_library/queries.py::_video_playlist_membership_category", "yt_library/queries.py::_video_uploader_category",
    "yt_library/queries.py::_assign_omni_meta_categories",
    "yt_library/core.py::scan_playlist_ytdlp", "yt_library/core.py::playlist_metadata_from_ytdlp_info",
    "yt_library/plugins.py::PluginWorkerRuntime.run_youtube_ytdlp",
    "yt_library/plugins.py::PluginWorkerRuntime.run_youtube_ytdlp.stop_hook",
    "yt_library/plugins.py::PluginWorkerRuntime.run_youtube_ytdlp.check_access",
    "yt_library/plugins.py::PluginWorkerRuntime.run_youtube_ytdlp.PluginYtdlpLogger",
    "yt_library/core.py::playlist_video_renderers", "yt_library/core.py::playlist_panel_video_renderers",
    "yt_library/core.py::scan_playlist_videos", "yt_library/core.py::scan_playlist_videos.add_video",
    "yt_library/core.py::video_lockup_renderers", "yt_library/core.py::shorts_lockup_renderers",
    "yt_library/core.py::append_playlist_occurrence", "yt_library/core.py::parse_video_renderer",
    "yt_library/core.py::parse_panel_video_renderer", "yt_library/core.py::parse_shorts_lockup",
    "yt_library/core.py::hidden_alert_count", "yt_library/core.py::parse_video_lockup",
    "yt_library/sources/archivarix.py", "yt_library/network.py::network_opener",
    "yt_library/server.py::LibraryHandler.parse_request", "yt_library/server.py::LibraryHandler._send_bytes",
    "yt_library/server.py::LibraryHandler.send_json",
    "scripts/windows_service_host.py", "scripts/service_runtime.py",
    "yt_library/application/check_storage.py",
    "yt_library/application/service_target.py",
    "yt_library/sources/takeout.py", "yt_library/core.py::import_takeout_playlists",
    "yt_library/core.py::import_history",
    "yt_library/core.py::save_takeout_playlist_header", "yt_library/core.py::import_takeout_playlists_zip",
    "yt_library/time_utils.py", "yt_library/core.py::_import_playlist_export",
    "yt_library/core.py::_import_takeout_members",
    "yt_library/workers/__init__.py",
    "yt_library/workers/account.py",
    "yt_library/workers/clips.py",
    "yt_library/workers/diagnostics.py",
    "yt_library/workers/dispatcher.py",
    "yt_library/workers/history.py",
    "yt_library/workers/lifecycle.py",
    "yt_library/workers/metadata.py",
    "yt_library/workers/playlists.py",
    "yt_library/workers/recovery.py",
    "yt_library/core.py::playlist_scan_queue_rows",
    "yt_library/core.py::cache_thumbnail", "yt_library/core.py::cache_video_thumbnail",
    "yt_library/core.py::cache_channel_thumbnail", "yt_library/core.py::cache_archivarix_thumbnail",
    "yt_library/core.py::recover_archivarix_video", "yt_library/core.py::import_playlists",
    "yt_library/core.py::fetch_watch_metadata", "yt_library/core.py::_cache_thumbnail",
    "yt_library/core.py::_import_grouped_playlists", "yt_library/thumbnails.py",
    "yt_library/core.py::fetch_new_channel_metadata_if_needed", "yt_library/core.py::fetch_channel_metadata",
    "yt_library/core.py::video_metadata_channel_id", "yt_library/core.py::archivarix_channel_metadata",
    "yt_library/core.py::load_cookie_opener", "yt_library/core.py::channel_metadata_status",
    "yt_library/core.py::metadata_queue_rows",
    "yt_library/core.py::fetch_current_youtube_playlists", "yt_library/core.py::fetch_youtube_history_web",
    "yt_library/core.py::discover_current_playlists", "yt_library/core.py::youtube_web_context",
    "yt_library/core.py::walk", "yt_library/core.py::_feed_pages",
    "yt_library/core.py::_cookie_session", "yt_library/core.py::_clip_config",
    "yt_library/core.py::fetch_current_youtube_clips", "yt_library/core.py::parse_clip_grid_renderer",
    "yt_library/core.py::_clip_ownership", "yt_library/core.py::_clip_view_count",
    "yt_library/core.py::parse_clip_page", "yt_library/core.py::fetch_clip_metadata",
    "yt_library/library/clips.py",
    "yt_library/core.py::_clip_times", "yt_library/plugins.py::PluginManager.filter_clips",
    "yt_library/server.py::library_clip_descriptors",
    "yt_library/queries.py::_clip_relative_sort_date",
    "yt_library/core.py::save_clip_metadata", "yt_library/core.py::save_discovered_clips",
    "yt_library/core.py::_clip_owners", "yt_library/core.py::_clip_owner_fallback", "yt_library/core.py::_save_clip",
    "yt_library/core.py::_clip_created_metadata", "yt_library/core.py::_channel_from_runs",
    "yt_library/core.py::watch_playability_availability", "yt_library/core.py::extract_watch_metadata",
    "yt_library/core.py::_watch_access_fields", "yt_library/core.py::watch_primary_info_availability",
    "yt_library/core.py::playlist_continuation_token", "yt_library/core.py::_command_token",
    "yt_library/core.py::_continuation_item_token", "yt_library/core.py::_feed_continuation",
}


def source_files(root: Path) -> set[str]:
    files = set(root.glob("*.py"))
    for folder in ("yt_library", "scripts"):
        files.update((root / folder).rglob("*.py"))
    return {path.relative_to(root).as_posix() for path in files}


def check(report: dict, expected: set[str], focus: list[str]) -> list[str]:
    if not report["meta"]["branch_coverage"]:
        return ["Statement-only coverage is not sufficient; enable branch measurement."]
    issues = []
    measured = {Path(path).as_posix(): data for path, data in report["files"].items()}
    for path in sorted(measured.keys() - expected):
        issues.append(f"Unexpected source in denominator: {path}")
    for path in sorted(expected - measured.keys()):
        issues.append(f"Missing production source: {path}")

    def enforce(name: str, summary: dict, statements: float, branches: float) -> None:
        scores = []
        for label, count, total, minimum in (
            ("statements", "covered_lines", "num_statements", statements),
            ("branches", "covered_branches", "num_branches", branches),
        ):
            covered, possible = summary[count], summary[total]
            percent = 100 * covered / possible if possible else 100
            scores.append(f"{label} {covered}/{possible} ({percent:.2f}%)")
            if percent < minimum:
                issues.append(f"{name}: {label} {percent:.2f}% below {minimum:g}%")
        print(f"{name}: " + ", ".join(scores))

    enforce("Repository", report["totals"], STATEMENT_FLOOR, BRANCH_FLOOR)
    for key in sorted(PROTECTED.union(focus)):
        path, _, symbol = key.partition("::")
        data = measured.get(path)
        if data and symbol:
            data = data["functions"].get(symbol) or data["classes"].get(symbol)
        if not data or not data["summary"]["num_statements"]:
            issues.append(f"Missing or empty scope: {key}")
            continue
        target = 100 if key in PROTECTED else 95
        enforce(key, data["summary"], target, target)
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("focus", nargs="*", help="Additional file.py or file.py::qualified_name to gate at 95%%")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    coverage = [sys.executable, "-m", "coverage"]
    with tempfile.TemporaryDirectory() as temp:
        # A unique data file avoids combining results from different checkouts or earlier runs.
        data = f"--data-file={Path(temp) / 'measurement'}"
        run = subprocess.run(
            [*coverage, "run", data, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=root,
        )
        if run.returncode:
            return run.returncode
        subprocess.run([*coverage, "json", data, "-o", "coverage.json"], cwd=root, check=True)
    report = json.loads((root / "coverage.json").read_text(encoding="utf-8"))
    issues = check(report, source_files(root), args.focus)
    for message in issues:
        print(message, file=sys.stderr)
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
