"""Worker log rows, snapshots and per-source change cursors."""

import sqlite3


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
