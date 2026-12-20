"""Store My Activity source occurrences and their canonical projections together."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import sqlite3
from typing import TYPE_CHECKING, Any

from ..history import history_match_type_for_identity, history_source_type_for_identity
from ..history_reconciliation import (
    history_instant_key,
    merge_my_activity_takeout_duplicates,
    rebuild_history_reconciliation,
)
from ..time_utils import DEFAULT_DISPLAY_TIMEZONE, local_date_for_utc_instant, utc_now
from . import begin_write
from .entities import upsert_channel, upsert_video

if TYPE_CHECKING:
    from ..sources.my_activity import MyActivitySubscriptionEvent, MyActivityWatchEvent


@dataclass(frozen=True)
class _ActivitySource:
    table: str
    subject: str
    instant: str


_WATCH = _ActivitySource("my_activity_watch_events", "video_id", "watched_at")
_SUBSCRIPTION = _ActivitySource("my_activity_subscription_events", "channel_id", "subscribed_at")


def _save_source(
    conn: sqlite3.Connection,
    source: _ActivitySource,
    event_id: str,
    subject: str,
    instant: str,
    title: str,
    url: str,
    now: str,
) -> tuple[str, bool]:
    """Prefer the given ID, falling back to the stored ID of a legacy occurrence."""
    # Only the two fixed schemas above supply identifiers. All source values are bound.
    stored = conn.execute(
        f"""
        SELECT event_id, {source.subject}, {source.instant}
        FROM {source.table}
        WHERE event_id = ? OR ({source.subject} = ? AND {source.instant} = ?)
        ORDER BY event_id = ? DESC
        LIMIT 1
        """,
        (event_id, subject, instant, event_id),
    ).fetchone()
    if stored is not None:
        event_id = str(stored["event_id"])
        if stored[source.subject] != subject or stored[source.instant] != instant:
            raise RuntimeError(f"Stored My Activity identity conflicts with {event_id}")
    conn.execute(
        f"""
        INSERT INTO {source.table}(
          event_id, {source.subject}, {source.instant}, observed_title, observed_url,
          collected_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_id) DO UPDATE SET
          observed_title=COALESCE(NULLIF(excluded.observed_title, ''), observed_title),
          observed_url=COALESCE(NULLIF(excluded.observed_url, ''), observed_url),
          updated_at=excluded.updated_at
        """,
        (event_id, subject, instant, title, url, now, now),
    )
    return event_id, stored is not None


def _project_watch(
    conn: sqlite3.Connection,
    event_id: str,
    video_id: str,
    watched_at: str,
    timezone_name: str,
    now: str,
) -> bool:
    """Report whether this creates a canonical play, regardless of source overlap."""
    canonical = conn.execute(
        """
        SELECT event_id, video_id, watched_at, takeout_history_key, youtube_ordinal
        FROM history_events
        WHERE my_activity_event_id = ? OR event_id = ?
        ORDER BY my_activity_event_id IS NOT NULL DESC
        LIMIT 1
        """,
        (event_id, event_id),
    ).fetchone()
    watch_date = local_date_for_utc_instant(watched_at, timezone_name) or None
    if not canonical:
        conn.execute(
            """
            INSERT INTO history_events(
              event_id, video_id, watched_at, watch_date, time_precision,
              source_type, match_type, my_activity_event_id, imported_at, updated_at
            ) VALUES (?, ?, ?, ?, 'exact', 'my_activity', 'my_activity_only', ?, ?, ?)
            """,
            (event_id, video_id, watched_at, watch_date, event_id, now, now),
        )
        return True
    if (
        canonical["video_id"] != video_id
        or history_instant_key(canonical["video_id"], canonical["watched_at"])
        != history_instant_key(video_id, watched_at)
    ):
        raise RuntimeError(f"Canonical history identity conflicts with {event_id}")
    identity = (event_id, canonical["takeout_history_key"], canonical["youtube_ordinal"])
    conn.execute(
        """
        UPDATE history_events
        SET video_id=?, watched_at=?, watch_date=?, time_precision='exact',
            my_activity_event_id=?, source_type=?, match_type=?, updated_at=?
        WHERE event_id=?
        """,
        (
            video_id, watched_at, watch_date, event_id, history_source_type_for_identity(*identity),
            history_match_type_for_identity(*identity), now, canonical["event_id"],
        ),
    )
    return False


def _project_subscription(
    conn: sqlite3.Connection,
    channel_id: str,
    subscribed_at: str,
    now: str,
) -> None:
    """Activity takes precedence over other sources; keep the latest activity date."""
    conn.execute(
        """
        UPDATE channels
        SET subscribed_at=CASE WHEN subscribed_at_source='my_activity'
                THEN MAX(COALESCE(subscribed_at, ''), ?) ELSE ? END,
            subscribed_at_source='my_activity', updated_at=?
        WHERE channel_id=?
        """,
        (subscribed_at, subscribed_at, now, channel_id),
    )


def save_my_activity_events(
    conn: sqlite3.Connection,
    watch_events: Sequence[MyActivityWatchEvent],
    subscription_events: Sequence[MyActivitySubscriptionEvent],
    timezone_name: str = DEFAULT_DISPLAY_TIMEZONE,
) -> dict[str, Any]:
    """Persist normalized My Activity evidence and refresh canonical projections."""

    begin_write(conn)
    now = utc_now()
    known_before = conn.execute(
        """
        SELECT (SELECT COUNT(*) FROM my_activity_watch_events)
             + (SELECT COUNT(*) FROM my_activity_subscription_events)
        """
    ).fetchone()[0]
    # Each unique source occurrence resolves to one stored ID, including legacy IDs.
    # Repeated input must retain the first lookup, before this batch could insert it.
    existing_sources: dict[tuple[str, str], bool] = {}
    watch_inserted = 0
    new_watch_video_ids: dict[str, None] = {}
    subscription_inserted = 0

    for event in watch_events:
        incoming_event_id = str(event.event_id)
        video_id = str(event.video_id)
        watched_at = str(event.watched_at)
        observed_title = str(event.title or "")
        observed_url = str(event.url or "")
        upsert_video(conn, video_id, title=observed_title, source="my_activity", updated_at=now)
        event_id, existed = _save_source(
            conn, _WATCH, incoming_event_id, video_id, watched_at, observed_title, observed_url, now,
        )
        existing_sources.setdefault(("watch", event_id), existed)
        if _project_watch(conn, event_id, video_id, watched_at, timezone_name, now):
            watch_inserted += 1
            new_watch_video_ids[video_id] = None

    for event in subscription_events:
        incoming_event_id = str(event.event_id)
        channel_id = str(event.channel_id)
        subscribed_at = str(event.subscribed_at)
        observed_title = str(event.title or "")
        observed_url = str(event.url or "")
        upsert_channel(
            conn,
            channel_id,
            title=observed_title,
            url=observed_url,
            source="my_activity",
            updated_at=now,
        )
        event_id, existed = _save_source(
            conn, _SUBSCRIPTION, incoming_event_id, channel_id, subscribed_at, observed_title, observed_url, now,
        )
        existing_sources.setdefault(("subscription", event_id), existed)
        _project_subscription(conn, channel_id, subscribed_at, now)
        if not existed:
            subscription_inserted += 1

    overlap = sum(existing_sources.values())
    merge_stats = merge_my_activity_takeout_duplicates(conn)
    reconciliation = rebuild_history_reconciliation(conn, timezone_name)
    return {
        "watch_events": len(watch_events),
        "watch_inserted": watch_inserted,
        "new_watch_video_ids": list(new_watch_video_ids),
        "watch_existing": len(watch_events) - watch_inserted,
        "subscription_events": len(subscription_events),
        "subscription_inserted": subscription_inserted,
        "subscription_existing": len(subscription_events) - subscription_inserted,
        "known_before": known_before,
        "overlap_events": overlap,
        "first_collection": known_before == 0,
        "coverage_gap": known_before > 0 and overlap == 0,
        "merged_takeout_rows": merge_stats["merged"],
        "ambiguous_takeout_rows": merge_stats["ambiguous"],
        "history_rows": reconciliation["rows"],
        "matched_history_rows": reconciliation["matched"],
    }
