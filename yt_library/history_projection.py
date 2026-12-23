"""Read-only, request-local history contributions from optional plugins."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from .history import WATCH_SUMMARY_SQL
from .time_utils import local_date_for_utc_instant


def occurrence_day(event: Mapping[str, Any], display_timezone: str) -> str | None:
    """Place normalized occurrences on the library calendar, leaving feed groups undated."""
    return local_date_for_utc_instant(event["watched_at"], display_timezone) or event["watch_date"]


def exact_time(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("History timestamps must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def provider_history_event_id(plugin_id: str, identity: str) -> str:
    return f"plugin:{plugin_id}:{identity}"


HISTORY_EVENT_LIMIT = 250_000


class HistoryLimitExceeded(ValueError):
    """A contribution exceeded its event budget."""


class HistoryCancelled(InterruptedError):
    """The host requested cancellation, not a failure from a provider."""


def normalize_events(
    plugin_id: str, events: Iterable[Mapping[str, Any]], *,
    limit: int = HISTORY_EVENT_LIMIT, stop_requested: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    result = []
    seen = set()
    for raw in events:
        if stop_requested and stop_requested():
            raise HistoryCancelled("History snapshot cancelled")
        if len(result) >= limit:
            raise HistoryLimitExceeded("Plugin history limit exceeded")
        identity = str(raw.get("id") or "")
        video_id = str(raw.get("video_id") or "")
        if not identity or len(identity) > 512 or identity in seen:
            raise ValueError("History IDs must be nonempty and unique")
        if video_id and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ValueError("Invalid history video ID")
        watched_at = exact_time(str(raw["watched_at"])) if raw.get("watched_at") else None
        watch_date = str(raw.get("watch_date") or "") or None
        if watch_date and datetime.strptime(watch_date, "%Y-%m-%d").strftime("%Y-%m-%d") != watch_date:
            raise ValueError("Invalid history date")
        item = {key: str(raw.get(key) or "")[:8192] for key in
                ("title", "channel", "duration", "thumbnail_url", "url", "played_label", "label", "action", "activity_id")}
        # Reject the provider batch before malformed text reaches SQLite or a shared response.
        identity.encode("utf-8")
        for value in item.values():
            value.encode("utf-8")
        for key in ("url", "thumbnail_url"):
            if item[key] and (urlsplit(item[key]).scheme != "https" or not urlsplit(item[key]).hostname):
                raise ValueError("History links must use HTTPS")
        result.append({**item, "event_id": provider_history_event_id(plugin_id, identity), "plugin_id": plugin_id,
                       "video_id": video_id, "watched_at": watched_at, "watch_date": watch_date,
                       "is_listen": raw.get("is_listen") is True,
                       "ordinal": len(result)})
        seen.add(identity)
    return result


def _match_history_events(
    conn: sqlite3.Connection, events: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Reserve identity matches before matching remaining occurrences by exact time."""
    by_activity: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_time: dict[tuple[str, str], list[str]] = defaultdict(list)
    core_events: dict[str, dict[str, str]] = defaultdict(dict)
    ids = sorted({row["video_id"] for row in events if row["video_id"]})
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        for row in conn.execute(f"""SELECT event_id, video_id, watched_at, watch_date, my_activity_event_id
                FROM main.history_events WHERE video_id IN ({','.join('?' for _ in batch)}) ORDER BY event_id""", batch):
            instant = exact_time(row["watched_at"]) if row["watched_at"] else None
            core_events[row["video_id"]][row["event_id"]] = instant or row["watch_date"] or ""
            if row["my_activity_event_id"]:
                by_activity[(row["video_id"], row["my_activity_event_id"])].append(row["event_id"])
            if instant:
                by_time[(row["video_id"], instant)].append(row["event_id"])
    used = set()
    matches = {}
    # Reserve identity matches before timestamp matches can consume them.
    for row in events:
        candidates = by_activity.get((row["video_id"], row["activity_id"]), [])
        match = next((value for value in candidates if value not in used), None)
        if match:
            matches[row["event_id"]] = match
            used.add(match)
    for row in events:
        match = matches.get(row["event_id"])
        if not match and row["watched_at"]:
            candidates = by_time.get((row["video_id"], row["watched_at"]), [])
            match = next((value for value in candidates if value not in used), None)
            if match:
                used.add(match)
                matches[row["event_id"]] = match
    return matches, core_events


def exclusive_history_providers(
    conn: sqlite3.Connection, video_ids: Iterable[str], events: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Label a video only when all known occurrences belong to one provider."""
    selected_ids = {video_id for video_id in video_ids if video_id}
    selected_events = [row for row in events if row["video_id"] in selected_ids]
    matches, core_events = _match_history_events(conn, selected_events)
    return _exclusive_history_providers(selected_events, matches, core_events)


def _exclusive_history_providers(
    events: list[dict[str, Any]], matches: Mapping[str, str], core_events: Mapping[str, Mapping[str, str]],
) -> dict[str, dict[str, str]]:
    providers: dict[str, set[tuple[str, str]]] = defaultdict(set)
    matched_ids = set(matches.values())
    for row in events:
        video_id = row["video_id"]
        if video_id:
            providers[video_id].add((row["plugin_id"], row["label"]))
    result = {}
    for video_id, identities in providers.items():
        if len(identities) == 1 and matched_ids.issuperset(core_events.get(video_id, ())):
            plugin_id, label = next(iter(identities))
            if label:
                result[video_id] = {"id": plugin_id, "label": label}
    return result


def prepare_search_history(
    conn: sqlite3.Connection, events: list[dict[str, Any]],
) -> tuple[str, dict[str, dict[str, str]], dict[str, str]]:
    """Give Video cards only unmatched native watches and keep provider-only card history."""
    matches, core_events = _match_history_events(conn, events)
    providers = _exclusive_history_providers(events, matches, core_events)
    provider_event_by_core = {core_id: event_id for event_id, core_id in matches.items()}
    represented_listens = {}
    for video_id in providers:
        video_events = core_events.get(video_id)
        if video_events:
            latest_core_id = max(video_events, key=video_events.__getitem__)
            if "T" in video_events[latest_core_id]:
                represented_listens[video_id] = provider_event_by_core[latest_core_id]
    excluded_ids = [matches[row["event_id"]] for row in events
                    if row["event_id"] in matches and row["video_id"] not in providers]
    return _history_without_events(conn, excluded_ids), providers, represented_listens


def prepare_video_playback(
    conn: sqlite3.Connection, listens: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Keep the video identity even when every native watch matches a listen."""
    matches, _ = _match_history_events(conn, listens)
    return _history_without_events(conn, list(matches.values())), listen_summaries(listens)


def listen_summaries(listens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_provider: dict[str, list[str]] = defaultdict(list)
    for row in listens:
        by_provider[row["plugin_id"]].append(row["watched_at"] or row["watch_date"] or "")
    return [
        {"pluginId": plugin_id, "latest_at": max(dates), "count": len(dates)}
        for plugin_id, dates in by_provider.items()
    ]


def watch_summaries(conn: sqlite3.Connection, listens: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Summarize only native watches left after matching a page of tracks."""
    matches, videos = _match_history_events(conn, listens)
    if not videos:
        return {}
    history_table = _history_without_events(conn, list(matches.values()))
    rows = conn.execute(f"""
        SELECT video_id, {WATCH_SUMMARY_SQL},
               json_group_array(COALESCE(NULLIF(watch_date, ''), watched_at))
                   FILTER (WHERE watch_date > '' OR watched_at > '') AS watch_dates
        FROM {history_table}
        WHERE video_id IN (SELECT value FROM json_each(?))
        GROUP BY video_id
    """, (json.dumps(list(videos)),))
    return {row["video_id"]: {**row, "watch_dates": json.loads(row["watch_dates"])} for row in rows}


def _history_without_events(conn: sqlite3.Connection, excluded_ids: list[str]) -> str:
    if not excluded_ids:
        return "main.history_events"
    conn.execute("DROP VIEW IF EXISTS temp.search_history_events")
    conn.execute("DROP TABLE IF EXISTS temp.search_history_excluded")
    conn.execute("CREATE TEMP TABLE search_history_excluded(event_id TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.executemany("INSERT INTO temp.search_history_excluded VALUES (?)", ((value,) for value in excluded_ids))
    conn.execute("""CREATE TEMP VIEW search_history_events AS
        SELECT he.* FROM main.history_events he
        WHERE NOT EXISTS (SELECT 1 FROM temp.search_history_excluded excluded WHERE excluded.event_id = he.event_id)""")
    return "temp.search_history_events"


def history_video_metadata(
    video_ids: Iterable[str], events: list[dict[str, Any]], providers: Mapping[str, dict[str, str]],
) -> dict[str, dict[str, Any]]:
    """Project provider metadata for a page of canonical videos, newest evidence first."""
    selected_ids = {video_id for video_id in video_ids if video_id}
    selected = [row for row in events if row["video_id"] in selected_ids]
    result: dict[str, dict[str, Any]] = {}
    for row in sorted(selected, key=lambda row: (row["watched_at"] or "", -row["ordinal"]), reverse=True):
        metadata = result.setdefault(row["video_id"], {})
        for field in ("title", "channel", "duration", "thumbnail_url"):
            if row[field] and not metadata.get(f"provider_{field}"):
                metadata[f"provider_{field}"] = row[field]
        if provider := providers.get(row["video_id"]):
            metadata["history_provider"] = provider
            for field in ("label", "url", "action"):
                if row[field] and not metadata.get(f"provider_{field}"):
                    metadata[f"provider_{field}"] = row[field]
    return result


def apply_history_metadata(item: dict[str, Any], provider: Mapping[str, Any] | None = None) -> None:
    """Share canonical-first identity fallbacks between distinct and occurrence views."""
    if provider:
        item.update(provider)
    for field in ("title", "channel", "duration"):
        key = f"metadata_{field}"
        if not item.get(key):
            item[key] = item.get(f"provider_{field}") or ""
    for field in ("title", "channel"):
        if not item.get(field):
            item[field] = item[f"metadata_{field}"]


def prepare_history(conn: sqlite3.Connection, events: list[dict[str, Any]], display_timezone: str) -> None:
    """Overlay occurrences without persisting plugin data or changing canonical rows.

    Match one-to-one by shared activity identity, then exact video/time. A second
    listen never disappears merely because it shares a video or calendar day.
    """
    previous = conn.execute("SELECT type FROM sqlite_temp_master WHERE name='browser_history_events'").fetchone()
    if previous:
        kind = "VIEW" if previous[0] == "view" else "TABLE"
        conn.execute(f"DROP {kind} temp.browser_history_events")
    conn.execute("DROP TABLE IF EXISTS temp.plugin_history_projection")
    conn.execute("""CREATE TEMP TABLE plugin_history_projection(
        event_id TEXT PRIMARY KEY, core_event_id TEXT UNIQUE, plugin_id TEXT, video_id TEXT,
        watched_at TEXT, watch_date TEXT, ordinal INTEGER, title TEXT, channel TEXT,
        duration TEXT, thumbnail_url TEXT, url TEXT, played_label TEXT, label TEXT, action TEXT, is_listen INTEGER)""")
    matches, _ = _match_history_events(conn, events)
    for row in events:
        match = matches.get(row["event_id"])
        date = occurrence_day(row, display_timezone)
        conn.execute("INSERT INTO plugin_history_projection VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (row["event_id"], match, row["plugin_id"], row["video_id"], row["watched_at"], date,
                      row["ordinal"], row["title"], row["channel"], row["duration"], row["thumbnail_url"],
                      row["url"], row["played_label"], row["label"], row["action"], row.get("is_listen", False)))
    kind = "TABLE" if events else "VIEW"
    conn.execute(f"""CREATE TEMP {kind} browser_history_events AS
        SELECT he.event_id, he.video_id, COALESCE(p.watched_at,he.watched_at) AS watched_at,
               COALESCE(p.watch_date,he.watch_date) AS watch_date,
               CASE WHEN p.watched_at IS NOT NULL THEN 'exact' ELSE he.time_precision END AS time_precision, he.source_type, he.match_type, he.youtube_ordinal,
               he.takeout_history_key, he.takeout_row_key, he.imported_at,
               he.watch_progress_percent, he.watch_resume_seconds,
               p.plugin_id, p.title AS provider_title, p.channel AS provider_channel,
               p.duration AS provider_duration, p.thumbnail_url AS provider_thumbnail_url,
               p.url AS provider_url, p.played_label, p.label AS provider_label, p.action AS provider_action,
               COALESCE(p.is_listen, 0) AS is_listen
        FROM main.history_events he LEFT JOIN plugin_history_projection p ON p.core_event_id=he.event_id
        UNION ALL
        SELECT p.event_id, p.video_id, p.watched_at, p.watch_date,
               CASE WHEN p.watched_at IS NOT NULL THEN 'exact' WHEN p.watch_date IS NOT NULL THEN 'date_only' ELSE 'unknown' END,
               'plugin', '', CASE WHEN p.watched_at IS NULL THEN p.ordinal END,
               NULL, NULL, '', 0, 0, p.plugin_id, p.title, p.channel, p.duration, p.thumbnail_url,
               p.url, p.played_label, p.label, p.action, p.is_listen
        FROM plugin_history_projection p WHERE p.core_event_id IS NULL""")
    if not events:
        return
    conn.execute("CREATE UNIQUE INDEX temp.browser_history_identity ON browser_history_events(event_id)")
    conn.execute("CREATE INDEX temp.browser_history_video ON browser_history_events(video_id)")
    conn.execute("CREATE INDEX temp.browser_history_date ON browser_history_events(watch_date)")
    _assign_history_order(conn)


def _assign_history_order(conn: sqlite3.Connection) -> None:
    """Merge timed events into the native sequence without fabricating times.

    Live ordinals can disagree with collected timestamps after another watch.
    Preserve that sequence by making its sorting anchors monotonic. Date-only
    rows follow their preceding anchor; leading rows precede the timed day.
    These anchors are private ordering keys, never occurrence timestamps.
    """
    days: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute("""SELECT event_id, watched_at, watch_date, youtube_ordinal, source_type
            FROM browser_history_events"""):
        days[row["watch_date"] or (row["watched_at"] or "")[:10]].append(row)
    ordered_ids = []
    for day in sorted(days, reverse=True):
        rows = days[day]
        native = sorted((row for row in rows if row["youtube_ordinal"] is not None
                         and row["source_type"] != "plugin"),
                        key=lambda row: (row["youtube_ordinal"], row["event_id"]))
        anchors = {}
        following = ""
        for row in reversed(native):
            if row["watched_at"]:
                following = max(following, exact_time(row["watched_at"]))
                anchors[row["event_id"]] = following
        preceding = "~"
        positions = {}
        for position, row in enumerate(native):
            preceding = anchors.get(row["event_id"], preceding)
            positions[row["event_id"]] = (preceding, -position)
        ordered = sorted(rows, key=lambda row: (
            *positions.get(row["event_id"], (
                exact_time(row["watched_at"]) if row["watched_at"] else "",
                -len(native) - (row["youtube_ordinal"] or 0))),
            row["event_id"]), reverse=True)
        ordered_ids.extend(row["event_id"] for row in ordered)
    conn.execute("ALTER TABLE browser_history_events ADD COLUMN history_sort_order INTEGER")
    conn.executemany("UPDATE browser_history_events SET history_sort_order=? WHERE event_id=?",
                     enumerate(ordered_ids))
