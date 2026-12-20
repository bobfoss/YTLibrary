"""Per-connection Admin stream cursors. Each poll reads one SQLite snapshot."""

from __future__ import annotations

import sqlite3
from typing import Any, NamedTuple

from .log_queries import worker_log_cursors, worker_log_row, worker_logs_after
from .queue_queries import (
    worker_queue_count,
    worker_queue_event_cursor,
    worker_queue_events_after,
    worker_queue_rows,
    worker_queue_rows_by_id,
)


class AdminEvent(NamedTuple):
    name: str
    payload: dict[str, Any]
    event_id: int | None = None


class QueueEvents:
    def __init__(self) -> None:
        self.cursor: int | None = None

    def _snapshot(self, conn: sqlite3.Connection) -> list[AdminEvent]:
        self.cursor = worker_queue_event_cursor(conn)
        rows = [dict(row) for row in worker_queue_rows(conn)]
        total = len(rows)
        frames = [AdminEvent("queue_reset", {"total": total}, self.cursor)]
        for offset in range(0, total, 250):
            frames.append(AdminEvent("queue_snapshot", {"rows": rows[offset : offset + 250], "total": total}, self.cursor))
        frames.append(AdminEvent("queue_ready", {"total": total}, self.cursor))
        return frames

    def poll(self, conn: sqlite3.Connection) -> list[AdminEvent]:
        if self.cursor is None:
            return self._snapshot(conn)
        events = worker_queue_events_after(conn, self.cursor, limit=500)
        if not events:
            return []
        # A slow client can fall behind the trigger's retained change window.
        if events[0]["event_id"] != self.cursor + 1:
            return self._snapshot(conn)

        latest = {int(row["queue_id"]): row["operation"] for row in events}
        ids = [queue_id for queue_id, operation in latest.items() if operation != "remove"]
        upserts = [dict(row) for row in worker_queue_rows_by_id(conn, ids)]
        # This includes upserts whose rows have already been deleted in a later batch.
        removals = sorted(latest.keys() - {row["queue_id"] for row in upserts})
        self.cursor = int(events[-1]["event_id"])
        return [AdminEvent("queue_delta", {
            "upserts": upserts, "removals": removals, "total": worker_queue_count(conn),
        }, self.cursor)]


class LogEvents:
    def __init__(self, *, display_rows: bool = False) -> None:
        self.display_rows = display_rows
        self.cursors: dict[str, int] | None = None

    def poll(self, conn: sqlite3.Connection) -> list[AdminEvent]:
        if self.cursors is None:
            self.cursors = worker_log_cursors(conn)
            return [AdminEvent("log_reset", {"cursors": self.cursors})]
        logs = worker_logs_after(conn, self.cursors, limit=500)
        if not any(logs.values()):
            return []
        self.cursors = {
            name: int(rows[-1]["id"]) if rows else self.cursors[name]
            for name, rows in logs.items()
        }
        payload: dict[str, Any] = {"cursors": self.cursors}
        if self.display_rows:
            payload["rows"] = [worker_log_row(name, row) for name, rows in logs.items() for row in rows]
        else:
            # Preserve the original, grouped wire format for clients already connected.
            payload.update({name: [dict(row) for row in rows] for name, rows in logs.items()})
        return [AdminEvent("log_delta", payload)]
