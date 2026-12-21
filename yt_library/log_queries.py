"""Worker log rows, snapshots and per-source change cursors."""

import json
import re
import sqlite3
from typing import Any


WORKER_LOG_TABLES = {
    "metadataLogs": "metadata_worker_log",
    "playlistScanLogs": "playlist_scan_worker_log",
    "liveHistoryLogs": "live_history_worker_log",
    "placeholderRecoveryLogs": "placeholder_recovery_worker_log",
    "pluginWorkerLogs": "plugin_worker_log",
}


def worker_log_select(name: str) -> str:
    table = WORKER_LOG_TABLES[name]
    if name == "pluginWorkerLogs":
        return f"""
            SELECT l.*,
                   COALESCE(NULLIF(v.title, ''), l.subject_id) AS subject_title,
                   CASE WHEN v.video_id IS NULL THEN '' ELSE l.subject_id END AS display_id
            FROM {table} l
            LEFT JOIN videos v ON v.video_id = l.subject_id
        """
    if name == "playlistScanLogs":
        return f"""
            SELECT l.*,
                   COALESCE(NULLIF(p.title, ''), l.playlist_id) AS subject_title,
                   l.playlist_id AS display_id
            FROM {table} l
            LEFT JOIN playlists p ON p.playlist_id = l.playlist_id
        """
    if name == "placeholderRecoveryLogs":
        return f"""
            SELECT l.*,
                   COALESCE(NULLIF(v.title, ''), '') AS subject_title,
                   l.video_id AS display_id
            FROM {table} l
            LEFT JOIN videos v ON v.video_id = l.video_id
        """
    if name == "metadataLogs":
        identifier_condition = """
            v.video_id IS NOT NULL
            OR clip.clip_id IS NOT NULL
            OR c.channel_id IS NOT NULL
            OR legacy_c.channel_id IS NOT NULL
            OR (
              LENGTH(l.video_id) = 11
              AND l.video_id NOT GLOB '*[^A-Za-z0-9_-]*'
            )
            OR l.video_id LIKE 'UC%'
            OR l.video_id LIKE 'HC%'
            OR l.video_id LIKE '@%'
        """
        return f"""
            SELECT l.*,
                   CASE
                     WHEN v.video_id IS NOT NULL
                       THEN COALESCE(NULLIF(v.title, ''), '')
                     WHEN clip.clip_id IS NOT NULL
                       THEN COALESCE(NULLIF(clip.title, ''), '')
                     WHEN c.channel_id IS NOT NULL
                       THEN COALESCE(NULLIF(c.title, ''), l.video_id)
                     WHEN legacy_c.channel_id IS NOT NULL
                       THEN COALESCE(NULLIF(legacy_c.title, ''), l.video_id)
                     WHEN {identifier_condition}
                       THEN ''
                     ELSE l.video_id
                   END AS subject_title,
                   CASE
                     WHEN legacy_c.channel_id IS NOT NULL THEN legacy_c.channel_id
                     WHEN {identifier_condition} THEN l.video_id
                     ELSE ''
                   END AS display_id
            FROM {table} l
            LEFT JOIN videos v ON v.video_id = l.video_id
            LEFT JOIN clips clip ON clip.clip_id = l.video_id
            LEFT JOIN channels c ON c.channel_id = l.video_id
            LEFT JOIN channels legacy_c
              ON legacy_c.channel_id = (
                SELECT c2.channel_id
                FROM channels c2
                WHERE (l.level = 'channel' OR l.level LIKE 'channel %')
                  AND c2.title = l.video_id COLLATE NOCASE
                ORDER BY c2.channel_id
                LIMIT 1
              )
        """
    return f"""
        SELECT l.*,
               COALESCE(NULLIF(v.title, ''), '') AS subject_title,
               CASE WHEN v.video_id IS NULL THEN '' ELSE l.video_id END AS display_id
        FROM {table} l
        LEFT JOIN videos v ON v.video_id = l.video_id
    """


def worker_log_cursors(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        name: int(
            conn.execute(f"SELECT COALESCE(MAX(id), 0) AS id FROM {table}").fetchone()["id"] or 0
        )
        for name, table in WORKER_LOG_TABLES.items()
    }


def worker_log_snapshot(conn: sqlite3.Connection, *, limit: int = 80) -> dict[str, list[sqlite3.Row]]:
    row_limit = max(1, min(500, int(limit)))
    return {
        name: conn.execute(
            worker_log_select(name) + " ORDER BY l.id DESC LIMIT ?",
            (row_limit,),
        ).fetchall()
        for name in WORKER_LOG_TABLES
    }


def worker_logs_after(
    conn: sqlite3.Connection,
    cursors: dict[str, int],
    *,
    limit: int = 500,
) -> dict[str, list[sqlite3.Row]]:
    row_limit = max(1, min(5000, int(limit)))
    return {
        name: conn.execute(
            worker_log_select(name) + " WHERE l.id > ? ORDER BY l.id LIMIT ?",
            (max(0, int(cursors.get(name, 0))), row_limit),
        ).fetchall()
        for name in WORKER_LOG_TABLES
    }


_LOG_LEVELS = ("info", "warn", "error", "debug")
_METADATA_PREFIXES = ("queue", "placeholder", "clip")
_FIXED_SOURCES = {
    "playlistScanLogs": "playlist",
    "liveHistoryLogs": "history",
    "placeholderRecoveryLogs": "placeholder",
}


def _source_and_level(name: str, level: str, plugin_id: str = "") -> tuple[str, str]:
    if name == "metadataLogs":
        prefix, separator, detail = level.partition(" ")
        if separator and prefix.lower() in _METADATA_PREFIXES:
            return prefix.lower(), detail
        return "metadata", level
    if name == "pluginWorkerLogs":
        return f"plugin:{plugin_id}", level
    return _FIXED_SOURCES[name], level


def _visible_levels(level: str) -> tuple[str, ...]:
    """Cumulative verbosity selections that should include this entry."""
    tokens = str(level or "").strip().lower().split()
    if "error" in tokens:
        severity = "error"
    elif "warn" in tokens or "warning" in tokens:
        severity = "warn"
    elif "debug" in tokens:
        severity = "debug"
    else:
        severity = "info"
    return _LOG_LEVELS[_LOG_LEVELS.index(severity):]


def _matching_levels(
    conn: sqlite3.Connection,
    name: str,
    source: str,
    verbosity: str,
) -> tuple[int, list[str], list[str]]:
    """Classify each distinct stored level once for both the count and the page."""
    clauses: list[str] = []
    params: list[str] = []
    if source:
        if name == "pluginWorkerLogs":
            if not source.startswith("plugin:"):
                return 0, [], []
            clauses.append("l.plugin_id = ?")
            params.append(source.removeprefix("plugin:"))
        elif name in _FIXED_SOURCES and source != _FIXED_SOURCES[name]:
            return 0, [], []
    table = WORKER_LOG_TABLES[name]
    where = " WHERE " + clauses[0] if clauses else ""
    counts = conn.execute(
        f"SELECT level, COUNT(*) AS n FROM {table} l{where} GROUP BY level", params,
    )
    total = 0
    levels = []
    for row in counts:
        level = row["level"]
        if name == "metadataLogs" and source and _source_and_level(name, level)[0] != source:
            continue
        if verbosity in _visible_levels(level):
            levels.append(level)
            total += row["n"]
    # Let SQLite walk the newest rows in order and stop at the page limit.
    # Unary + keeps this predicate from choosing a level index plus a full sort.
    clauses.append("+l.level IN (SELECT value FROM json_each(?))")
    params.append(json.dumps(levels))
    return total, clauses, params


def worker_log_row(name: str, row: sqlite3.Row) -> dict[str, Any]:
    plugin_id = row["plugin_id"] if name == "pluginWorkerLogs" else ""
    source, level = _source_and_level(name, row["level"], plugin_id)
    identifier = row["display_id"] or ""
    subject = row["subject_title"] or ""
    if not subject and name == "liveHistoryLogs":
        subject = row["video_id"] or ""
    return {
        "stream": name,
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "source": source,
        "level": level,
        "visible_levels": _visible_levels(row["level"]),
        "identifier": identifier,
        "subject_id": subject,
        "message": row["message"],
    }


def worker_log_page(
    conn: sqlite3.Connection,
    *,
    limit: int = 100,
    offset: int = 0,
    source: str = "",
    severity: str = "",
) -> tuple[list[dict[str, Any]], int]:
    row_limit = max(1, min(200, int(limit)))
    row_offset = max(0, int(offset))
    source_filter = str(source or "").strip().lower()
    severity_filter = str(severity or "").strip().lower()
    if source_filter not in {"", "metadata", *_METADATA_PREFIXES, *_FIXED_SOURCES.values()} and not re.fullmatch(
        r"plugin:[a-z][a-z0-9_-]*", source_filter
    ):
        raise ValueError(f"Unknown log source: {source}")
    if severity_filter and severity_filter not in _LOG_LEVELS:
        raise ValueError(f"Unknown log severity: {severity}")

    candidates: list[dict[str, Any]] = []
    total = 0
    candidate_limit = row_offset + row_limit
    for name in WORKER_LOG_TABLES:
        count, clauses, params = _matching_levels(conn, name, source_filter, severity_filter or "debug")
        if not count:
            continue
        total += count
        rows = conn.execute(
            worker_log_select(name)
            + f" WHERE {' AND '.join(clauses)} ORDER BY l.created_at DESC, l.id DESC LIMIT ?",
            [*params, candidate_limit],
        )
        candidates.extend(worker_log_row(name, row) for row in rows)

    candidates.sort(
        key=lambda row: (
            str(row["created_at"] or ""),
            str(row["stream"]),
            int(row["id"]),
        ),
        reverse=True,
    )
    return candidates[row_offset : row_offset + row_limit], total
