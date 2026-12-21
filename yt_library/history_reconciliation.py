"""Reconcile exact and date-only history evidence inside the caller's transaction."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
import sqlite3

from .history import history_match_type_for_identity, history_source_type_for_identity, playback_order_sql
from .storage import begin_write
from .time_utils import DEFAULT_DISPLAY_TIMEZONE, local_date_for_utc_instant, normalize_utc_timestamp, utc_now


def history_instant_key(video_id: str, watched_at: str) -> tuple[str, str]:
    return video_id or "", normalize_utc_timestamp(watched_at)


def refresh_exact_history_dates(conn: sqlite3.Connection, timezone_name: str) -> None:
    begin_write(conn)
    rows = conn.execute(
        "SELECT event_id, watched_at FROM history_events WHERE time_precision = 'exact'"
    ).fetchall()
    conn.executemany(
        "UPDATE history_events SET watch_date = ? WHERE event_id = ?",
        [
            (local_date_for_utc_instant(row["watched_at"], timezone_name), row["event_id"])
            for row in rows
        ],
    )


def _activity_takeout_pairs(conn: sqlite3.Connection) -> tuple[list[tuple[str, str]], int]:
    """Normalize both sources; an instant with several IDs on either side is ambiguous."""
    activity: dict[tuple[str, str], str | None] = {}
    exported: dict[tuple[str, str], str | None] = {}
    for row in conn.execute(
        """
        SELECT event_id, video_id, watched_at, my_activity_event_id
        FROM history_events
        WHERE (my_activity_event_id IS NOT NULL OR takeout_history_key IS NOT NULL)
          AND COALESCE(watched_at, '') <> ''
        """
    ):
        instant = history_instant_key(row["video_id"], row["watched_at"])
        source = activity if row["my_activity_event_id"] is not None else exported
        source[instant] = None if instant in source else row["event_id"]

    pairs = []
    ambiguous = 0
    for instant in activity.keys() & exported.keys():
        activity_id, takeout_id = activity[instant], exported[instant]
        if activity_id is None or takeout_id is None:
            ambiguous += 1
        else:
            pairs.append((activity_id, takeout_id))
    return pairs, ambiguous


def _load_history_pairs(
    conn: sqlite3.Connection,
    pairs: list[tuple[str, str]],
) -> Iterator[tuple[sqlite3.Row, sqlite3.Row]]:
    pairs_per_batch = 250  # Two IDs per pair, at most 500 bound values.
    for start in range(0, len(pairs), pairs_per_batch):
        batch = pairs[start:start + pairs_per_batch]
        ids = [key for pair in batch for key in pair]
        marks = ",".join("?" for _ in ids)
        rows = {
            row["event_id"]: row
            for row in conn.execute(
                f"""
                SELECT event_id, my_activity_event_id, takeout_history_key, takeout_row_key,
                       youtube_ordinal, watch_progress_percent, watch_resume_seconds,
                       observed_at, imported_at
                FROM history_events WHERE event_id IN ({marks})
                """,
                ids,
            )
        }
        for activity_id, takeout_id in batch:
            yield rows[activity_id], rows[takeout_id]


def merge_my_activity_takeout_duplicates(
    conn: sqlite3.Connection,
) -> dict[str, int]:
    begin_write(conn)
    pairs, ambiguous = _activity_takeout_pairs(conn)
    now = utc_now()
    merged = 0
    for activity, exported in _load_history_pairs(conn, pairs):
        if (
            activity["takeout_history_key"]
            and activity["takeout_history_key"] != exported["takeout_history_key"]
        ):
            ambiguous += 1
            continue
        activity_ordinal = activity["youtube_ordinal"]
        takeout_ordinal = exported["youtube_ordinal"]
        if (
            activity_ordinal is not None
            and takeout_ordinal is not None
            and activity_ordinal != takeout_ordinal
        ):
            ambiguous += 1
            continue
        youtube_ordinal = (
            activity_ordinal if activity_ordinal is not None else takeout_ordinal
        )
        progress_source = (
            activity
            if activity_ordinal is not None or takeout_ordinal is None
            else exported
        )
        imported_values = [
            value
            for value in (activity["imported_at"], exported["imported_at"])
            if value
        ]
        source_type = history_source_type_for_identity(
            activity["my_activity_event_id"],
            exported["takeout_history_key"],
            youtube_ordinal,
        )
        match_type = history_match_type_for_identity(
            activity["my_activity_event_id"],
            exported["takeout_history_key"],
            youtube_ordinal,
        )
        conn.execute(
            "DELETE FROM history_events WHERE event_id = ?",
            (exported["event_id"],),
        )
        conn.execute(
            """
            UPDATE history_events
            SET takeout_history_key=?, takeout_row_key=?,
                source_type=?, match_type=?, youtube_ordinal=?,
                watch_progress_percent=?, watch_resume_seconds=?,
                observed_at=COALESCE(?, observed_at), imported_at=?, updated_at=?
            WHERE event_id=?
            """,
            (
                exported["takeout_history_key"],
                exported["takeout_row_key"],
                source_type,
                match_type,
                youtube_ordinal,
                progress_source["watch_progress_percent"],
                progress_source["watch_resume_seconds"],
                progress_source["observed_at"],
                min(imported_values) if imported_values else now,
                now,
                activity["event_id"],
            ),
        )
        merged += 1
    return {"merged": merged, "ambiguous": ambiguous}


def rebuild_history_reconciliation(
    conn: sqlite3.Connection,
    timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
) -> dict[str, int]:
    begin_write(conn)
    now = utc_now()
    youtube_rows = conn.execute(
        """
        SELECT event_id, video_id, watch_date, youtube_ordinal,
               watch_progress_percent, watch_resume_seconds, observed_at
        FROM history_events
        WHERE youtube_ordinal IS NOT NULL
          AND watched_at IS NULL
        ORDER BY youtube_ordinal
        """
    ).fetchall()
    needed = Counter((row["video_id"], row["watch_date"]) for row in youtube_rows)
    # Keep only the newest N eligible candidates per local day, in tie-break order.
    candidates: dict[tuple[str, str], list[sqlite3.Row]] = {}
    exact_count = takeout_count = activity_count = 0
    for row in conn.execute(
        f"""
        SELECT event_id, video_id, watched_at, takeout_history_key, my_activity_event_id
        FROM history_events
        WHERE youtube_ordinal IS NULL
          AND COALESCE(watched_at, '') <> ''
          AND (takeout_history_key IS NOT NULL OR my_activity_event_id IS NOT NULL)
        ORDER BY {playback_order_sql("watched_at")} DESC, event_id
        """
    ):
        exact_count += 1
        takeout_count += bool(row["takeout_history_key"])
        activity_count += bool(row["my_activity_event_id"])
        if not needed:
            continue
        key = (row["video_id"], local_date_for_utc_instant(row["watched_at"], timezone_name))
        if needed[key] > 0:
            candidates.setdefault(key, []).append(row)
            needed[key] -= 1

    for matches in candidates.values():
        matches.reverse()
    matched = 0
    for youtube in youtube_rows:
        key = (youtube["video_id"], youtube["watch_date"])
        available = candidates.get(key)
        if not key[0] or not key[1] or not available:
            continue
        exact = available.pop()
        source_type = history_source_type_for_identity(
            exact["my_activity_event_id"],
            exact["takeout_history_key"],
            youtube["youtube_ordinal"],
        )
        match_type = history_match_type_for_identity(
            exact["my_activity_event_id"],
            exact["takeout_history_key"],
            youtube["youtube_ordinal"],
        )
        conn.execute(
            """
            UPDATE history_events
            SET source_type=?, match_type=?,
                youtube_ordinal=?, watch_progress_percent=?, watch_resume_seconds=?,
                observed_at=?, updated_at=?
            WHERE event_id=?
            """,
            (
                source_type,
                match_type,
                youtube["youtube_ordinal"],
                youtube["watch_progress_percent"],
                youtube["watch_resume_seconds"],
                youtube["observed_at"],
                now,
                exact["event_id"],
            ),
        )
        conn.execute("DELETE FROM history_events WHERE event_id = ?", (youtube["event_id"],))
        matched += 1
    inserted = conn.execute("SELECT COUNT(*) FROM history_events").fetchone()[0]
    return {
        "rows": inserted,
        "matched": matched,
        "takeout": takeout_count,
        "my_activity": activity_count,
        "exact": exact_count,
        "youtube": len(youtube_rows),
    }
