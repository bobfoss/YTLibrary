"""Bounded, detached read snapshots for optional history consumers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .history_projection import HISTORY_EVENT_LIMIT, prepare_history
from .time_utils import utc_now


def history_snapshot(
    db_path: Path, timezone_name: str, *, read_providers: Callable[..., dict[str, Any]] | None = None,
    max_rows: int = HISTORY_EVENT_LIMIT, stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Export shared History facts without exposing a connection or SQL interface."""
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or not 1 <= max_rows <= HISTORY_EVENT_LIMIT:
        raise ValueError(f"History snapshot limit must be between 1 and {HISTORY_EVENT_LIMIT}")
    zone = ZoneInfo(timezone_name)
    stop = stop_requested or (lambda: False)
    if stop():
        raise InterruptedError("History snapshot cancelled")
    provider_data = {}
    if read_providers is not None:
        provider_data = read_providers(max_rows=max_rows, stop_requested=stop)
        if stop():
            raise InterruptedError("History snapshot cancelled")
    provider_events = provider_data.get("events", [])
    errors = list(provider_data.get("errors", []))
    if provider_data.get("overflow") or len(provider_events) > max_rows:
        return {"rows": [], "complete": False, "errors": [*errors, {"message": "History provider row limit exceeded"}],
                "timezone": timezone_name, "as_of": utc_now(), "revision": ""}
    cancelled = False

    def check_progress() -> int:
        nonlocal cancelled
        cancelled = cancelled or bool(stop())
        return int(cancelled)

    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.set_progress_handler(check_progress, 10000)
    rows: list[dict[str, Any]] = []
    digest = hashlib.sha256(timezone_name.encode())
    try:
        conn.execute("BEGIN")
        prepare_history(conn, provider_events, timezone_name)
        cursor = conn.execute("""SELECT he.event_id, he.video_id, he.watched_at, he.watch_date,
            he.time_precision, he.watch_progress_percent, he.plugin_id AS provider_id,
            he.provider_label, he.provider_duration, he.provider_channel, he.provider_title,
            v.title, v.duration_text, v.channel_id, ch.title AS channel_title,
            v.upload_date, v.video_type, v.broadcast_status, v.broadcast_started_at,
            v.broadcast_ended_at, v.availability,
            original.observed_at
            FROM browser_history_events he
            LEFT JOIN videos v ON v.video_id=he.video_id
            LEFT JOIN channels ch ON ch.channel_id=v.channel_id
            LEFT JOIN main.history_events original ON original.event_id=he.event_id
            ORDER BY he.event_id LIMIT ?""", (max_rows + 1,))
        while batch := cursor.fetchmany(1000):
            if stop():
                raise InterruptedError("History snapshot cancelled")
            for row in batch:
                if len(rows) >= max_rows:
                    errors.append({"message": "History snapshot row limit exceeded"})
                    break
                item = dict(row)
                for field, canonical, fallback in (("title", "title", "provider_title"),
                                                    ("duration", "duration_text", "provider_duration"),
                                                    ("channel_title", "channel_title", "provider_channel")):
                    item[field] = str(row[canonical] or row[fallback] or "")
                item["duration_source"] = "canonical" if row["duration_text"] else "provider" if row["provider_duration"] else "unknown"
                if row["watched_at"]:
                    instant = datetime.fromisoformat(row["watched_at"].replace("Z", "+00:00"))
                    item["watch_date"] = instant.astimezone(zone).date().isoformat()
                else:
                    item["watch_date"] = row["watch_date"] or None
                for field in ("provider_duration", "provider_title", "provider_channel", "duration_text"):
                    item.pop(field)
                digest.update(json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())
                rows.append(item)
            if len(rows) >= max_rows and errors:
                break
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT and (cancelled or stop()):
            raise InterruptedError("History snapshot cancelled") from None
        raise
    finally:
        conn.close()
    return {"rows": rows, "complete": not errors, "errors": errors, "timezone": timezone_name,
            "as_of": utc_now(), "revision": digest.hexdigest()}
