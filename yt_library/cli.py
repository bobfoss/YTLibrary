"""Command-line interface for YT Library Manager."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass, replace
from http.client import HTTPConnection, HTTPException
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .application.paths import BOUND_QUEUE_START, LIBRARY_ID_HEADER, LibraryPaths
from .application.service_target import ServiceTarget
from .config import (
    config_int,
    configured_proxy,
    effective_display_timezone,
    ensure_config_file,
    load_config,
)
from .core import (
    connect,
    discover_current_playlists,
    enqueue_placeholder_recovery_item,
    enqueue_playlist_scan_item,
    import_history,
    import_playlists,
    import_takeout_playlists,
    migrate_database,
    placeholder_recovery_candidate_rows,
    recover_archivarix_thumbnails,
    save_my_activity_events,
    save_youtube_data_api_snapshot,
    worker_queue_rows_by_id,
)
from .sources.my_activity import activity_events, fetch_my_activity_pages, parse_saved_activity_page
from .plugin_installation import Installer
from .request_pacing import configure_request_pacing, pace_outbound_request
from .sources.takeout import TakeoutSourceError
from .youtube_data_api import (
    YouTubeDataApiError,
    authorize_youtube_data_api,
    build_youtube_data_service,
    fetch_youtube_account_snapshot,
)


def _start_failure(result: dict[str, Any]) -> SystemExit:
    reason = str(result.get("message") or "unavailable").rstrip(".")
    return SystemExit(f"Worker queue could not start: {reason}. Queued tasks were retained.")


@dataclass(frozen=True, slots=True)
class _QueueService:
    address: str
    library_id: str

    def request(self, path: str, *, method: str = "GET", timeout: float = 2.0) -> dict[str, Any]:
        # Contact only this listener. Never follow redirects or a system HTTP proxy.
        headers = {"Accept": "application/json"}
        if method == "POST":
            headers[LIBRARY_ID_HEADER] = self.library_id
        try:
            with closing(HTTPConnection(self.address, timeout=timeout)) as connection:
                connection.request(method, path, headers=headers)
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise SystemExit(
                            f"Queue service returned HTTP {response.status}. Check the configured service and retry. "
                            "Queued tasks were retained."
                        )
                    data = json.load(response)
        except ConnectionRefusedError as exc:
            if path == "/api/admin/service/status":
                raise
            raise SystemExit("Lost the queue service connection. Queued tasks were retained.") from exc
        except (OSError, HTTPException, ValueError) as exc:
            raise SystemExit("Cannot verify the queue service response. Check the listener and retry. "
                             "Queued tasks were retained.") from exc
        service = data.get("service") if isinstance(data, dict) else None
        if not isinstance(service, dict) or not service.get("libraryId"):
            raise SystemExit("Cannot verify the queue service identity. Check its version and restart it. "
                             "Queued tasks were retained.")
        if service["libraryId"] != self.library_id:
            raise SystemExit("The configured service is running a different library. Check --config and the listener. "
                             "Queued tasks were retained.")
        if service.get("status") != "running":
            raise SystemExit("The configured service is not ready. Retry when it is running. Queued tasks were retained.")
        return data

    def start(self) -> None:
        data = self.request(BOUND_QUEUE_START, method="POST", timeout=10.0)
        dispatcher = data.get("dispatcher")
        if not isinstance(dispatcher, dict) or not isinstance(dispatcher.get("started"), bool):
            raise SystemExit("Invalid queue start response. Queued tasks were retained.")
        if dispatcher.get("blocked"):
            raise _start_failure(dispatcher)

    def running(self) -> bool:
        running = self.request("/api/admin/runtime/status").get("workerQueueRunning")
        if not isinstance(running, bool):
            raise SystemExit("Invalid queue status response. Queued tasks were retained.")
        return running


def _queue_service(args: argparse.Namespace) -> _QueueService | None:
    paths: LibraryPaths = args.paths
    try:
        if Path(args.db).resolve() != paths.database.resolve():
            return None  # An explicit alternate database is a local-only command.
        target = ServiceTarget.from_config(args.config_data, paths)
    except (OSError, RuntimeError) as exc:
        raise SystemExit("Cannot resolve the selected library. Check --config and --db. Queued tasks were retained.") from exc
    service = _QueueService(target.address, target.library_id)
    try:
        # On Windows a closed loopback port can take just over two seconds to refuse a connection.
        service.request("/api/admin/service/status", timeout=5.0)
    except ConnectionRefusedError:
        return None
    return service


def _manual_queue_priority(conn: Any, count: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MIN(priority), 0) AS priority FROM worker_queue"
    ).fetchone()
    return min(-1, int(row["priority"] or 0) - max(1, count))


def _queued_task_status(
    conn: Any,
    target: dict[str, Any],
) -> tuple[str, str]:
    if target["worker_type"] == "playlist":
        row = conn.execute(
            """
            SELECT scan_status, unavailable_count, video_count, scan_error
            FROM playlist_scans
            WHERE playlist_id = ?
            """,
            (target["subject_id"],),
        ).fetchone()
        if not row:
            return "complete", target["label"]
        status = str(row["scan_status"] or "complete")
        detail = (
            str(row["scan_error"] or status)
            if status not in {"ok", "complete"}
            else f"{int(row['unavailable_count'] or 0)} unavailable / {int(row['video_count'] or 0)} videos"
        )
        return status, f"{detail} - {target['label']}"
    row = conn.execute(
        """
        SELECT status, recovery_status, message
        FROM placeholder_recovery_worker_runs
        WHERE queue_id = ?
        ORDER BY started_at DESC
        LIMIT 1
        """,
        (target["queue_id"],),
    ).fetchone()
    if not row:
        return "complete", target["label"]
    status = str(row["recovery_status"] or row["status"] or "complete")
    return status, f"{row['message'] or status} - {target['label']}"


def _retained_queue_error(conn: Any, queue_ids: set[int]) -> str:
    if not queue_ids:
        return ""
    placeholders = ",".join("?" for _ in queue_ids)
    row = conn.execute(
        f"""
        SELECT message
        FROM placeholder_recovery_worker_runs
        WHERE queue_id IN ({placeholders})
          AND status IN ('blocked', 'error', 'stopped')
        ORDER BY started_at DESC
        LIMIT 1
        """,
        sorted(queue_ids),
    ).fetchone()
    return str(row["message"] or "") if row else ""


def _run_queued_cli_batch(
    args: argparse.Namespace,
    targets: list[dict[str, Any]],
) -> dict[str, int]:
    from .workers import WorkerQueueDispatcher

    if not targets:
        return {"completed": 0, "failed": 0}
    db_path = Path(args.db)
    pending = {int(target["queue_id"]): target for target in targets}
    service = _queue_service(args)
    dispatcher: WorkerQueueDispatcher | None = None
    if service is not None:
        service.start()
        print("Using the running service worker queue.")
    else:
        dispatcher = WorkerQueueDispatcher()
        paths = replace(args.paths, database=db_path)
        result = dispatcher.start(*paths.worker_args(args.config_data), queue_ids=pending)
        if not result.get("started"):
            raise _start_failure(result)
        print("Using a local worker queue for the selected tasks.")

    completed = 0
    failed = 0
    try:
        while True:
            conn = connect(db_path)
            try:
                remaining = {
                    int(row["queue_id"])
                    for row in worker_queue_rows_by_id(conn, pending)
                }
                finished = [queue_id for queue_id in pending if queue_id not in remaining]
                for queue_id in finished:
                    target = pending.pop(queue_id)
                    completed += 1
                    status, message = _queued_task_status(conn, target)
                    if status in {"error", "blocked", "timeout"}:
                        failed += 1
                    print(f"[{completed:03d}/{len(targets):03d}] {message}")
                if not pending:
                    return {"completed": completed, "failed": failed}
                runner_active = service.running() if service is not None else dispatcher.is_alive()
                if not runner_active:
                    message = _retained_queue_error(conn, set(pending))
                    raise SystemExit(
                        (message or "Worker queue stopped before the selected tasks completed.")
                        + " Queued tasks were retained."
                    )
            finally:
                conn.close()
            time.sleep(0.25)
    except KeyboardInterrupt as exc:
        if dispatcher is not None:
            dispatcher.stop()
        raise SystemExit("Interrupted; unfinished tasks remain in the worker queue.") from exc
    finally:
        if dispatcher is not None:
            dispatcher.join()


def scan_hidden_queued(args: argparse.Namespace) -> dict[str, int]:
    if args.limit < 0:
        raise SystemExit("--limit must be zero or greater")
    conn = connect(Path(args.db))
    targets: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            "SELECT playlist_id, title FROM playlists ORDER BY title COLLATE NOCASE"
        ).fetchall()
        if args.limit:
            rows = rows[: args.limit]
        priority = _manual_queue_priority(conn, len(rows))
        with conn:
            for index, row in enumerate(rows):
                subject_key = enqueue_playlist_scan_item(
                    conn,
                    row["playlist_id"],
                    title=row["title"] or row["playlist_id"],
                    source_key="cli:scan-hidden",
                    priority=priority + index,
                    manual=True,
                    payload={"cookie_file": str(Path(args.cookies))},
                )
                queued = conn.execute(
                    "SELECT queue_id FROM worker_queue WHERE subject_key = ?",
                    (subject_key,),
                ).fetchone()
                targets.append(
                    {
                        "queue_id": int(queued["queue_id"]),
                        "worker_type": "playlist",
                        "subject_id": row["playlist_id"],
                        "label": row["title"] or row["playlist_id"],
                    }
                )
    finally:
        conn.close()
    print(f"Queued {len(targets)} playlists for authoritative unavailable-video scans.")
    result = _run_queued_cli_batch(args, targets)
    print(f"Completed {result['completed']} playlist scans ({result['failed']} failed).")
    return result


def recover_unavailable_videos_queued(args: argparse.Namespace) -> dict[str, int]:
    if args.limit < 0:
        raise SystemExit("--limit must be zero or greater")
    if args.delay < 0:
        raise SystemExit("--delay must be zero or greater")
    conn = connect(Path(args.db))
    targets: list[dict[str, Any]] = []
    try:
        rows = placeholder_recovery_candidate_rows(
            conn,
            limit=args.limit,
            include_completed=True,
            video_id=args.video_id,
            only_missing_thumbnails=args.only_missing,
            likely_unavailable_only=args.likely_unavailable_only,
            order_by="video",
        )
        priority = _manual_queue_priority(conn, len(rows))
        with conn:
            for index, row in enumerate(rows):
                video_id = str(row["video_id"] or "")
                subject_key = f"placeholder:{video_id}"
                enqueue_placeholder_recovery_item(
                    conn,
                    video_id=video_id,
                    playlist_id=row["playlist_id"] or "",
                    current_title=row["title"] or video_id,
                    source_key="cli:recover-missing-thumbnails",
                    playlist_count=int(row["playlist_count"] or 0),
                    priority=priority + index,
                    manual=True,
                    task_type="thumbnail" if args.no_api else "recover",
                    payload={
                        "cookie_file": str(Path(args.archivarix_cookies)),
                        "thumbnail_dir": str(Path(args.thumbs)),
                        "refresh_metadata": bool(args.refresh_metadata),
                        "no_api": bool(args.no_api),
                        "delay_seconds": float(args.delay),
                    },
                )
                queued = conn.execute(
                    "SELECT queue_id FROM worker_queue WHERE subject_key = ?",
                    (subject_key,),
                ).fetchone()
                targets.append(
                    {
                        "queue_id": int(queued["queue_id"]),
                        "worker_type": "placeholder",
                        "subject_id": video_id,
                        "label": row["title"] or video_id,
                    }
                )
    finally:
        conn.close()
    scope = "likely unavailable" if args.likely_unavailable_only else "unavailable"
    print(f"Queued {len(targets)} {scope} video IDs for authoritative recovery.")
    result = _run_queued_cli_batch(args, targets)
    print(f"Completed {result['completed']} recovery tasks ({result['failed']} failed).")
    return result


def migrate(args: argparse.Namespace) -> None:
    ensure_config_file(args.config_data)
    migrate_database(Path(args.db))
    print(f"Migrated {args.db}")


def authorize_youtube(args: argparse.Namespace) -> None:
    try:
        token_path = authorize_youtube_data_api(
            Path(args.client_secrets),
            Path(args.token),
        )
    except YouTubeDataApiError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"Saved YouTube Data API OAuth token to {token_path}")


def collect_my_activity(args: argparse.Namespace) -> dict[str, Any]:
    if args.max_pages < 1:
        raise SystemExit("--max-pages must be at least 1")
    try:
        if args.html:
            if args.max_pages != 1:
                raise SystemExit("--html supports only --max-pages 1")
            if not args.html.is_file():
                raise SystemExit(f"My Activity HTML file not found: {args.html}")
            pages = [parse_saved_activity_page(args.html.read_text(encoding="utf-8", errors="replace"))]
        else:
            pages = fetch_my_activity_pages(
                args.cookies, max_pages=args.max_pages, proxy_url=configured_proxy(args.config_data),
            )
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc

    watch_events, subscription_events = activity_events(pages)
    if not watch_events and not subscription_events:
        raise SystemExit("The fetched My Activity pages contained no relevant YouTube events")

    with closing(connect(args.db)) as conn, conn:
        stats = save_my_activity_events(
            conn, watch_events, subscription_events, effective_display_timezone(args.config_data),
        )

    records = sum(page.activity_records for page in pages)
    overlap = (
        "first collection"
        if stats["first_collection"]
        else f"{stats['overlap_events']} overlapping events"
    )
    print(
        f"Collected {stats['watch_inserted']} new exact watch events and "
        f"{stats['subscription_inserted']} new subscription events in {args.db}; "
        f"{len(pages)} page(s) contained {records} "
        f"activity records, {stats['watch_events']} watched events, and "
        f"{stats['subscription_events']} subscription events "
        f"({overlap})."
    )
    continuation_remaining = bool(pages[-1].continuation_token)
    stats.update(
        {
            "pages_fetched": len(pages),
            "activity_records": records,
            "continuation_remaining": continuation_remaining,
            "coverage_gap": bool(
                not stats["first_collection"] and not stats["overlap_events"]
            ),
        }
    )
    if stats["coverage_gap"]:
        print(
            "Warning: this collection did not overlap stored My Activity events; "
            "a collection gap may exist. Received events were preserved."
        )
    if continuation_remaining:
        print(
            "Older activity remains available. Increase --max-pages for a deeper "
            "bounded backfill."
        )
    else:
        print("Reached the end of the available My Activity history.")
    return stats


def collect_youtube_data_api(args: argparse.Namespace) -> dict[str, int]:
    try:
        service = build_youtube_data_service(
            Path(args.client_secrets),
            Path(args.token),
            configured_proxy(getattr(args, "config_data", {})),
        )
        snapshot = fetch_youtube_account_snapshot(
            service,
            before_request=pace_outbound_request,
        )
    except YouTubeDataApiError as exc:
        raise SystemExit(str(exc)) from exc
    conn = connect(Path(args.db))
    try:
        with conn:
            stats = save_youtube_data_api_snapshot(conn, snapshot)
    finally:
        conn.close()
    print(
        f"Collected {stats['subscriptions']} subscriptions, "
        f"{stats['playlists']} playlists, and {stats['playlist_items']} playlist "
        f"items from the YouTube Data API; updated {stats['playlist_items_updated']} "
        f"and inserted {stats['playlist_items_inserted']} playlist-item dates "
        f"({stats['playlist_items_unmatched']} unmatched)."
    )
    return stats


def _preparse_config(argv: list[str] | None) -> tuple[list[str] | None, dict[str, Any]]:
    config_parser = argparse.ArgumentParser(add_help=False)
    config_parser.add_argument("--version", action="version", version=f"YT Library {__version__}")
    config_parser.add_argument("--config", default=None)
    known, _ = config_parser.parse_known_args(argv)
    return argv, load_config(known.config)


def _command_path(value: str) -> Path:
    return Path(value).absolute()


def serve(args: argparse.Namespace) -> None:
    installer = Installer()
    config = args.config_data
    paths: LibraryPaths = args.paths
    defaults = LibraryPaths.from_config(config)
    installer.running_config_matches_controller = (
        paths.config_file == (installer.root / "yt_library.config.json").resolve()
        and args.host == config["host"]
        and args.port == config_int(config, "port")
        and all(getattr(paths, name).resolve() == getattr(defaults, name).resolve()
                for name in ("database", "youtube_cookies", "video_thumbnail_dir", "takeout_dir"))
    )
    if installer.bootstrap():
        args.config_data = load_config(paths.config_file)

    # Applying packages must finish before importing either workers or the plugin host.
    from . import server

    server.serve(args, plugin_installer=installer)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    argv, config = _preparse_config(argv)
    paths = LibraryPaths.from_config(config)
    parser = argparse.ArgumentParser(description="Import YouTube library data and browse it locally.")
    parser.add_argument("--version", action="version", version=f"YT Library {__version__}")
    parser.add_argument("--config", default=str(config["_config_path"]), help="Path to the JSON configuration file")
    subparsers = parser.add_subparsers(dest="command")

    import_parser = subparsers.add_parser("import", help="Import playlists and cache thumbnails")
    import_parser.add_argument("--db", type=_command_path, default=paths.database)
    import_parser.add_argument("--thumbs", type=_command_path, default=paths.thumbnail_dir)
    import_parser.add_argument("--cookies", type=_command_path, default=paths.youtube_cookies)
    import_parser.add_argument("--pockettube", type=_command_path, required=True)
    import_parser.set_defaults(func=import_playlists)

    discover_parser = subparsers.add_parser(
        "discover-current",
        help="Discover current signed-in YouTube playlists and update library rows",
    )
    discover_parser.add_argument("--db", type=_command_path, default=paths.database)
    discover_parser.add_argument("--thumbs", type=_command_path, default=paths.thumbnail_dir)
    discover_parser.add_argument("--cookies", type=_command_path, default=paths.youtube_cookies)
    discover_parser.add_argument("--browse-id", default="FEplaylist_aggregation")
    discover_parser.add_argument("--include-system", action="store_true")
    discover_parser.set_defaults(func=discover_current_playlists)

    scan_parser = subparsers.add_parser("scan-hidden", help="Scan playlists for unavailable videos")
    scan_parser.add_argument("--db", type=_command_path, default=paths.database)
    scan_parser.add_argument("--cookies", type=_command_path, default=paths.youtube_cookies)
    scan_parser.add_argument("--limit", type=int, default=0, help="Scan only the first N playlists")
    scan_parser.set_defaults(func=scan_hidden_queued)

    archivarix_parser = subparsers.add_parser(
        "archivarix-thumbnails",
        help="Search Archivarix for deleted video thumbnail candidates",
    )
    archivarix_parser.add_argument("--db", type=_command_path, default=paths.database)
    archivarix_parser.add_argument("--thumbs", type=_command_path, default=paths.archivarix_thumbnail_dir)
    archivarix_parser.add_argument("--limit", type=int, default=0, help="Search only the first N affected playlists")
    archivarix_parser.add_argument("--page-size", type=int, default=50)
    archivarix_parser.set_defaults(func=recover_archivarix_thumbnails)

    takeout_parser = subparsers.add_parser("import-takeout", help="Import current playlists from an extracted Takeout")
    takeout_parser.add_argument("--db", type=_command_path, default=paths.database)
    takeout_parser.add_argument("--takeout", type=_command_path, default=paths.takeout_dir)
    takeout_parser.set_defaults(func=import_takeout_playlists)

    history_parser = subparsers.add_parser("import-history", help="Import YouTube Takeout watch/search history")
    history_parser.add_argument("--db", type=_command_path, default=paths.database)
    history_parser.add_argument("--takeout", type=_command_path, default=paths.takeout_dir)
    history_parser.add_argument("--history-key", default="")
    history_parser.set_defaults(func=import_history)

    my_activity_parser = subparsers.add_parser(
        "collect-my-activity",
        help="Collect exact YouTube watch and subscription events from Google My Activity",
    )
    my_activity_parser.add_argument("--db", type=_command_path, default=paths.database)
    my_activity_parser.add_argument(
        "--cookies",
        type=_command_path, default=paths.my_activity_cookies,
        help="Netscape cookie export containing google.com cookies",
    )
    my_activity_parser.add_argument(
        "--html",
        type=_command_path,
        help="Parse a saved My Activity HTML page instead of fetching it",
    )
    my_activity_parser.add_argument(
        "--max-pages",
        type=int,
        default=25,
        help="Fetch at most N activity pages, including the initial page (default: 25)",
    )
    my_activity_parser.set_defaults(func=collect_my_activity)

    youtube_authorize_parser = subparsers.add_parser(
        "authorize-youtube-data-api",
        help="Authorize read-only YouTube Data API access and save a local OAuth token",
    )
    youtube_authorize_parser.add_argument(
        "--client-secrets",
        type=_command_path, default=paths.youtube_oauth_client_secrets,
    )
    youtube_authorize_parser.add_argument(
        "--token",
        type=_command_path, default=paths.youtube_oauth_token,
    )
    youtube_authorize_parser.set_defaults(func=authorize_youtube)

    youtube_collect_parser = subparsers.add_parser(
        "collect-youtube-data-api",
        help="Collect subscription, playlist, and playlist-item dates through YouTube Data API",
    )
    youtube_collect_parser.add_argument("--db", type=_command_path, default=paths.database)
    youtube_collect_parser.add_argument(
        "--client-secrets",
        type=_command_path, default=paths.youtube_oauth_client_secrets,
    )
    youtube_collect_parser.add_argument(
        "--token",
        type=_command_path, default=paths.youtube_oauth_token,
    )
    youtube_collect_parser.set_defaults(func=collect_youtube_data_api)

    recover_missing_parser = subparsers.add_parser(
        "recover-missing-thumbnails",
        help="Recover Archivarix metadata for exact unavailable video IDs",
    )
    recover_missing_parser.add_argument("--db", type=_command_path, default=paths.database)
    recover_missing_parser.add_argument("--thumbs", type=_command_path, default=paths.archivarix_thumbnail_dir)
    recover_missing_parser.add_argument("--archivarix-cookies", type=_command_path, default=paths.archivarix_cookies)
    recover_missing_parser.add_argument("--video-id", default="")
    recover_missing_parser.add_argument("--limit", type=int, default=0)
    recover_missing_parser.add_argument("--only-missing", action="store_true")
    recover_missing_parser.add_argument("--likely-unavailable-only", action="store_true")
    recover_missing_parser.add_argument("--no-api", action="store_true", help="Only try direct Archivarix thumbnail URLs")
    recover_missing_parser.add_argument("--delay", type=float, default=3.0, help="Seconds to wait before each Archivarix API search")
    recover_missing_parser.add_argument("--refresh-metadata", action="store_true", help="Use Archivarix API even when a thumbnail is already cached")
    recover_missing_parser.set_defaults(func=recover_unavailable_videos_queued)

    migrate_parser = subparsers.add_parser(
        "migrate",
        help="Initialize or upgrade the configured database schema",
    )
    migrate_parser.add_argument("--db", type=_command_path, default=paths.database)
    migrate_parser.set_defaults(func=migrate)

    serve_parser = subparsers.add_parser("serve", help="Serve the library manager")
    serve_parser.add_argument("--db", type=_command_path, default=paths.database)
    serve_parser.add_argument("--cookies", type=_command_path, default=paths.youtube_cookies)
    serve_parser.add_argument("--video-thumbs", type=_command_path, default=paths.video_thumbnail_dir)
    serve_parser.add_argument("--takeout", type=_command_path, default=paths.takeout_dir)
    serve_parser.add_argument("--host", default=str(config["host"]))
    serve_parser.add_argument("--port", type=int, default=config_int(config, "port"))
    serve_parser.set_defaults(func=serve)

    args = parser.parse_args(argv)
    if args.command is None:
        args = parser.parse_args([*(argv or []), "serve"])
    args.config_data = config
    args.paths = paths
    if args.command == "serve":
        args.paths = replace(
            paths, database=args.db, youtube_cookies=args.cookies,
            video_thumbnail_dir=args.video_thumbs, takeout_dir=args.takeout,
        )
    elif args.command != "migrate":
        configure_request_pacing(config)
    if hasattr(args, "db") and args.command not in {"serve", "migrate"}:
        migrate_database(Path(args.db))
    try:
        args.func(args)
    except TakeoutSourceError as exc:
        raise SystemExit(str(exc)) from None
    return 0
