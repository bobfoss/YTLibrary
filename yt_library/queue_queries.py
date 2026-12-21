"""Queue rows and change cursors shared by dispatch, the CLI and Admin."""

from __future__ import annotations

from collections.abc import Collection
import sqlite3


def worker_queue_order_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}priority, "
        f"{prefix}updated_at DESC, "
        f"{prefix}queue_id DESC"
    )


_QUEUE_COLUMNS_AND_JOINS = """
    SELECT w.queue_id,
           w.subject_key,
           w.worker_type,
           w.task_type,
           w.video_id,
           w.clip_id,
           w.channel_id,
           w.playlist_id,
           w.channel_title,
           w.current_title,
           w.source_key,
           w.playlist_count,
           w.priority,
           w.manual,
           w.plugin_subject_id,
           w.outcome_scope,
           w.payload_json,
           w.created_at,
           w.updated_at,
           p.title AS playlist_title,
           COALESCE(NULLIF(c.title, ''), '') AS known_channel_title,
           COALESCE(NULLIF(clip.title, ''), '') AS known_clip_title,
           p.video_count AS playlist_video_count,
           COALESCE(ps.scan_status, '') AS scan_status,
           COALESCE(ps.video_count, 0) AS video_count,
           COALESCE(ps.unavailable_count, 0) AS unavailable_count
    FROM worker_queue w
    LEFT JOIN playlists p ON p.playlist_id = w.playlist_id
    LEFT JOIN playlist_scans ps ON ps.playlist_id = w.playlist_id
    LEFT JOIN channels c
      ON c.channel_id = CASE
        WHEN w.worker_type = 'metadata' AND w.task_type = 'channel'
          THEN COALESCE(NULLIF(w.channel_id, ''), w.video_id)
        ELSE ''
      END
    LEFT JOIN clips clip ON clip.clip_id = w.clip_id
"""


def _ordered_rows(predicate: str = "") -> str:
    return f"{_QUEUE_COLUMNS_AND_JOINS} {predicate} ORDER BY {worker_queue_order_sql('w')}"


def worker_queue_rows(
    conn: sqlite3.Connection,
    limit: int = 0,
    offset: int = 0,
) -> list[sqlite3.Row]:
    sql = _ordered_rows()
    params: list[int] = []
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
        if offset:
            sql += " OFFSET ?"
            params.append(max(0, offset))
    return conn.execute(sql, params).fetchall()


def worker_queue_rows_by_id(
    conn: sqlite3.Connection,
    queue_ids: Collection[int],
) -> list[sqlite3.Row]:
    ids = sorted({int(queue_id) for queue_id in queue_ids if int(queue_id) > 0})
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    return conn.execute(_ordered_rows(f"WHERE w.queue_id IN ({placeholders})"), ids).fetchall()


def worker_queue_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS count FROM worker_queue").fetchone()
    return int(row["count"] or 0)


def worker_queue_event_cursor(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(event_id), 0) AS event_id FROM worker_queue_events").fetchone()
    return int(row["event_id"] or 0)


def worker_queue_events_after(
    conn: sqlite3.Connection,
    event_id: int,
    *,
    limit: int = 500,
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT event_id, queue_id, operation, created_at
        FROM worker_queue_events
        WHERE event_id > ?
        ORDER BY event_id
        LIMIT ?
        """,
        (max(0, int(event_id)), max(1, min(5000, int(limit)))),
    ).fetchall()
