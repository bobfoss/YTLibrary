"""Read models for the library and history web views."""

from __future__ import annotations

import calendar
import json
import re
import sqlite3
import urllib.parse
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .annotations import (
    annotation_presence,
    annotation_search_matches,
    attach_annotations,
    attach_search_hits,
)
from .search_hits import text_matcher
from .search_request import (
    CHANNEL_SEARCH_SORTS, OMNI_SEARCH_KIND_ORDER, SEARCH_SORTS,
    EntityFilters, ProviderMatches, SearchEvidence, SearchPage, SearchRequest, SearchScope, VideoFilters,
    bounded_partial_min_percent as _bounded_partial_min_percent, split_search_query,
)
from .history_projection import (
    apply_history_metadata, history_video_metadata, listen_summaries, occurrence_day, prepare_history,
    prepare_search_history,
)
from .history import (
    LATEST_WATCH_SQL,
    WATCH_SUMMARY_SQL,
    history_match_type_label,
    history_source_type_label,
    history_time_quality_label,
    history_time_quality_note,
    playback_order_key,
    playback_order_sql,
)
from .library.broadcasts import display_broadcast_status_sql, effective_broadcast_status
from .library.clips import clip_age_label
from .library.playlists import playlist_match_type_label, playlist_match_type_note
from .library.videos import (
    video_availability_category as _video_availability_category,
    video_availability_category_sql as _video_availability_category_sql,
)
from .links import (
    archivarix_media_url,
    preferred_youtube_channel_reference,
    preferred_youtube_channel_url,
    wayback_video_url,
    youtube_channel_ref_from_url,
    youtube_playlist_url,
    youtube_video_url,
)


def _history_event_order_sql(alias: str = "he") -> str:
    watch_date = (
        f"COALESCE(NULLIF({alias}.watch_date, ''), "
        f"substr({alias}.watched_at, 1, 10), '')"
    )
    return (
        f"{watch_date} DESC, "
        f"CASE WHEN {alias}.youtube_ordinal IS NULL THEN 1 ELSE 0 END, "
        f"{alias}.youtube_ordinal, "
        f"{playback_order_sql(f'{alias}.watched_at')} DESC, "
        f"{alias}.event_id"
    )



def clean_playlist_owner_name(value: str) -> str:
    value = (value or "").strip()
    return value[3:].strip() if value.lower().startswith("by ") else value


def library_bootstrap_data(
    conn: sqlite3.Connection, *, history: Sequence[Mapping[str, Any]] = (), display_timezone: str = "UTC",
) -> dict[str, Any]:
    groups = [
        dict(row)
        for row in conn.execute("SELECT * FROM groups ORDER BY COALESCE(parent_key, ''), position, name")
    ]
    memberships = [
        dict(row)
        for row in conn.execute(
            """
            SELECT gp.group_key, gp.playlist_id, gp.position
            FROM group_playlists gp
            JOIN playlists p ON p.playlist_id = gp.playlist_id
            ORDER BY gp.group_key, gp.position, p.title COLLATE NOCASE
            """
        )
    ]
    counts = dict(
        conn.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM videos) AS videos,
              (SELECT COUNT(*) FROM clips) AS clips,
              (SELECT COUNT(*) FROM playlists) AS playlists,
              (SELECT COUNT(*) FROM history_events) AS history,
              (SELECT COUNT(*) FROM channels) AS channels
            """
        ).fetchone()
    )
    return {
        "groups": groups, "memberships": memberships, "counts": counts,
        "watchTimelineRange": _watch_timeline_range(conn, history, ZoneInfo(display_timezone)),
    }


def _video_collection_category_sql(
    *,
    video_id: str = "video_id",
    availability: str = "availability",
    is_playable: str = "is_playable",
    source_quality: str = "source_quality",
    match_type: str = "match_type",
) -> str:
    availability_category_sql = _video_availability_category_sql(
        video_id=video_id,
        availability=availability,
        is_playable=is_playable,
    )
    return f"""
        CASE
          WHEN {source_quality} = 'takeout'
           AND {match_type} = 'ambiguous_hidden_candidate'
            THEN 'removed'
          ELSE ({availability_category_sql})
        END
    """


def _playlist_unavailable_counts_ctes() -> str:
    category_sql = _video_collection_category_sql(
        video_id="pi.video_id",
        availability=(
            "CASE WHEN pi.video_id IS NULL "
            "THEN pi.unavailable_kind ELSE v.availability END"
        ),
        is_playable="v.is_playable",
        source_quality="pi.source_quality",
        match_type="pi.match_type",
    )
    return f"""
        playlist_video_categories AS (
          SELECT pi.playlist_id,
                 CASE
                   WHEN COALESCE(pi.video_id, '') <> '' THEN 'video:' || pi.video_id
                   ELSE 'slot:' || pi.playlist_id || ':' || pi.position
                 END AS count_key,
                 {category_sql} AS collection_category
          FROM playlist_items pi
          LEFT JOIN videos v ON v.video_id = pi.video_id
        ),
        playlist_unavailable_counts AS (
          SELECT playlist_id, COUNT(DISTINCT count_key) AS unavailable_count
          FROM playlist_video_categories
          WHERE collection_category = 'unavailable'
          GROUP BY playlist_id
        )
    """


def unavailable_playlist_titles(conn: sqlite3.Connection, limit: int = 0) -> list[str]:
    """Use current playlist counts, including explicit slots, for manual title searches."""
    rows = conn.execute(
        f"""
        WITH {_playlist_unavailable_counts_ctes()}
        SELECT p.title
        FROM playlist_unavailable_counts AS c
        JOIN playlists AS p USING (playlist_id)
        WHERE trim(p.title) <> ''
        ORDER BY c.unavailable_count DESC, p.title COLLATE NOCASE, p.playlist_id
        LIMIT ?
        """,
        (limit or -1,),
    )
    return [row["title"] for row in rows]


def _attach_playlist_collaborators(
    conn: sqlite3.Connection,
    playlists: list[dict[str, Any]],
) -> None:
    playlist_ids = [
        str(playlist.get("playlist_id") or "").strip()
        for playlist in playlists
        if str(playlist.get("playlist_id") or "").strip()
    ]
    collaborators_by_playlist: dict[str, list[dict[str, Any]]] = {
        playlist_id: [] for playlist_id in playlist_ids
    }
    if playlist_ids:
        placeholders = ", ".join("?" for _ in playlist_ids)
        for row in conn.execute(
            f"""
            SELECT pc.playlist_id, pc.position,
                   ch.channel_id, ch.title, ch.aliases, ch.thumbnail_path, ch.status
            FROM playlist_collaborators pc
            JOIN channels ch ON ch.channel_id = pc.channel_id
            WHERE pc.playlist_id IN ({placeholders})
            ORDER BY pc.playlist_id, pc.position, ch.channel_id
            """,
            playlist_ids,
        ):
            collaborator = dict(row)
            collaborator["channel_reference"] = preferred_youtube_channel_reference(
                collaborator.get("channel_id", ""),
                collaborator.get("aliases", ""),
            )
            collaborator["channel_url"] = preferred_youtube_channel_url(
                collaborator.get("channel_id", ""),
                collaborator.get("aliases", ""),
            )
            collaborators_by_playlist[row["playlist_id"]].append(collaborator)
    for playlist in playlists:
        playlist["collaborators"] = collaborators_by_playlist.get(
            str(playlist.get("playlist_id") or ""),
            [],
        )


def _attach_channel_featured_channels(
    conn: sqlite3.Connection,
    channels: list[dict[str, Any]],
) -> None:
    channel_ids = list(
        dict.fromkeys(
            str(channel.get("channel_id") or "").strip()
            for channel in channels
            if str(channel.get("channel_id") or "").strip()
        )
    )
    featured_by_owner: dict[str, list[dict[str, Any]]] = {
        channel_id: [] for channel_id in channel_ids
    }
    if channel_ids:
        placeholders = ", ".join("?" for _ in channel_ids)
        for row in conn.execute(
            f"""
            SELECT cfc.owner_channel_id, cfc.featured_channel_id,
                   cfc.title AS observed_title,
                   cfc.channel_reference AS observed_reference,
                   cfc.position,
                   ch.channel_id AS cataloged_channel_id,
                   COALESCE(ch.title, '') AS cataloged_title,
                   COALESCE(ch.aliases, '') AS cataloged_aliases
            FROM channel_featured_channels cfc
            LEFT JOIN channels ch ON ch.channel_id = cfc.featured_channel_id
            WHERE cfc.owner_channel_id IN ({placeholders})
            ORDER BY cfc.owner_channel_id, cfc.position, cfc.featured_channel_id
            """,
            channel_ids,
        ):
            item = dict(row)
            cataloged = bool(item.pop("cataloged_channel_id"))
            cataloged_title = str(item.pop("cataloged_title") or "").strip()
            cataloged_aliases = str(item.pop("cataloged_aliases") or "").strip()
            observed_title = str(item.pop("observed_title") or "").strip()
            observed_reference = str(item.pop("observed_reference") or "").strip()
            featured_channel_id = str(item.get("featured_channel_id") or "").strip()
            preferred_reference = (
                preferred_youtube_channel_reference(
                    featured_channel_id,
                    cataloged_aliases,
                )
                if cataloged
                else ""
            )
            external_reference = (
                preferred_reference or observed_reference or featured_channel_id
            )
            item["title"] = (
                cataloged_title
                or observed_title
                or featured_channel_id
            )
            item["cataloged"] = cataloged
            item["preferred_reference"] = preferred_reference
            item["url"] = preferred_youtube_channel_url(external_reference)
            featured_by_owner[row["owner_channel_id"]].append(item)
    for channel in channels:
        channel["featured_channels"] = featured_by_owner.get(
            str(channel.get("channel_id") or ""),
            [],
        )


def _playlist_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = [
        dict(row)
        for row in conn.execute(
            f"""
            WITH {_playlist_unavailable_counts_ctes()}
            SELECT p.*,
                   COALESCE(s.video_count, 0) AS scanned_video_count,
                   COALESCE(puc.unavailable_count, 0) AS unavailable_count,
                   s.scanned_at,
                   COALESCE(s.scan_status, '') AS scan_status,
                   COALESCE(ch.title, '') AS owner_channel_title,
                   COALESCE(ch.aliases, '') AS owner_channel_aliases,
                   COALESCE(ch.thumbnail_path, '') AS owner_channel_thumbnail_path,
                   COALESCE(ch.status, '') AS owner_channel_status
            FROM playlists p
            LEFT JOIN playlist_scans s ON s.playlist_id = p.playlist_id
            LEFT JOIN playlist_unavailable_counts puc
              ON puc.playlist_id = p.playlist_id
            LEFT JOIN channels ch ON ch.channel_id = p.owner_channel_id
            ORDER BY p.title COLLATE NOCASE
            """
        )
    ]
    for playlist in rows:
        playlist["owner_channel_title"] = clean_playlist_owner_name(
            playlist.get("owner_channel_title") or ""
        )
        playlist["url"] = youtube_playlist_url(playlist.get("playlist_id", ""))
        playlist["owner_channel_reference"] = preferred_youtube_channel_reference(
            playlist.get("owner_channel_id", ""),
            playlist.get("owner_channel_aliases", ""),
        )
        playlist["owner_channel_url"] = preferred_youtube_channel_url(
            playlist.get("owner_channel_id", ""),
            playlist.get("owner_channel_aliases", ""),
        )
    _attach_playlist_collaborators(conn, rows)
    attach_annotations(conn, "playlist", rows)
    return rows


def _playlist_availability_category(playlist: dict[str, Any]) -> str:
    if str(playlist.get("fetch_status") or "") == "unavailable":
        return "unavailable"
    visibility = str(playlist.get("visibility") or "").strip().lower()
    if visibility in {"private", "public", "unlisted"}:
        return visibility
    return "unknown"


def _playlist_ownership_category(playlist: dict[str, Any]) -> str:
    ownership = str(playlist.get("ownership") or "unknown").strip().lower()
    return ownership if ownership in {"mine", "others"} else "ownership_unknown"


def playlist_list_data(
    conn: sqlite3.Connection,
    *,
    query: str = "",
    owner_channel_id: str = "",
    visibilities: set[str] | None = None,
    include_unavailable: bool = False,
    sort: str = "title",
    unavailable_only: bool = False,
    group_key: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    query, excluded = split_search_query(query)
    params: dict[str, Any] = {
        "term": query.casefold(), "excluded_terms": _excluded_terms(excluded),
        "owner_channel_id": owner_channel_id.strip(),
        "group_key": group_key.strip(),
        "unavailable_only": int(unavailable_only),
    }
    match = _search_text_match(":term", "p.title", "ch.title", "p.visibility", "p.description",
                               identifiers=("p.owner_channel_id", "p.playlist_id"))
    filtered_cte = f"""
        WITH {_playlist_unavailable_counts_ctes()},
        playlist_rows AS (
          SELECT p.*,
                 COALESCE(s.video_count, 0) AS scanned_video_count,
                 COALESCE(puc.unavailable_count, 0) AS unavailable_count,
                 s.scanned_at,
                 COALESCE(s.scan_status, '') AS scan_status,
                 CASE
                   WHEN lower(trim(COALESCE(ch.title, ''))) LIKE 'by %'
                     THEN trim(substr(trim(ch.title), 4))
                   ELSE trim(COALESCE(ch.title, ''))
                 END AS owner_channel_title,
                 COALESCE(ch.aliases, '') AS owner_channel_aliases,
                 COALESCE(ch.thumbnail_path, '') AS owner_channel_thumbnail_path,
                 COALESCE(ch.status, '') AS owner_channel_status
          FROM playlists p
          LEFT JOIN playlist_scans s ON s.playlist_id = p.playlist_id
          LEFT JOIN playlist_unavailable_counts puc
            ON puc.playlist_id = p.playlist_id
          LEFT JOIN channels ch ON ch.channel_id = p.owner_channel_id
          WHERE (:term = '' OR {match}) {_text_exclusion(params, match)}
            AND (
              :owner_channel_id = ''
              OR p.owner_channel_id = :owner_channel_id
            )
            AND (
              :group_key = ''
              OR EXISTS (
                SELECT 1
                FROM group_playlists gp
                WHERE gp.playlist_id = p.playlist_id
                  AND (
                    gp.group_key = :group_key
                    OR gp.group_key IN (
                      SELECT group_key FROM groups WHERE parent_key = :group_key
                    )
                  )
              )
            )
            AND (:unavailable_only = 0 OR COALESCE(puc.unavailable_count, 0) > 0)
        ),
        categorized AS (
          SELECT playlist_rows.*,
                 CASE
                   WHEN fetch_status = 'unavailable' THEN 'unavailable'
                   WHEN lower(trim(visibility)) IN ('private', 'public', 'unlisted')
                     THEN lower(trim(visibility))
                   WHEN ownership = 'others'
                     THEN 'others'
                   ELSE 'unknown'
                 END AS list_category
          FROM playlist_rows
        )
    """
    categories = ("private", "public", "unlisted", "others", "unknown", "unavailable")
    count_rows = conn.execute(
        filtered_cte
        + "SELECT list_category, COUNT(*) AS count FROM categorized GROUP BY list_category",
        params,
    ).fetchall()
    counts = {category: 0 for category in categories}
    counts.update({row["list_category"]: row["count"] for row in count_rows})

    category_clause = ""
    if visibilities is not None:
        selected_categories = set(visibilities)
        if include_unavailable:
            selected_categories.add("unavailable")
        selected = sorted(selected_categories & set(categories))
        if selected:
            placeholders = ", ".join(f":category_{index}" for index in range(len(selected)))
            category_clause = f"WHERE list_category IN ({placeholders})"
            params.update(
                {f"category_{index}": value for index, value in enumerate(selected)}
            )
        else:
            category_clause = "WHERE 0"
    elif not include_unavailable:
        category_clause = "WHERE list_category <> 'unavailable'"
    total = conn.execute(
        filtered_cte + f"SELECT COUNT(*) FROM categorized {category_clause}",
        params,
    ).fetchone()[0]
    if total and offset >= total:
        offset = ((total - 1) // limit) * limit
    order_by = {
        "title_desc": "COALESCE(NULLIF(title, ''), playlist_id) COLLATE NOCASE DESC, playlist_id",
        "newest_updated": (
            "COALESCE(last_changed_at, '') DESC, "
            "COALESCE(NULLIF(title, ''), playlist_id) COLLATE NOCASE, playlist_id"
        ),
        "oldest_updated": (
            "COALESCE(last_changed_at, ''), "
            "COALESCE(NULLIF(title, ''), playlist_id) COLLATE NOCASE, playlist_id"
        ),
        "most_videos": (
            "scanned_video_count DESC, "
            "COALESCE(NULLIF(title, ''), playlist_id) COLLATE NOCASE, playlist_id"
        ),
        "most_unavailable": (
            "unavailable_count DESC, "
            "COALESCE(NULLIF(title, ''), playlist_id) COLLATE NOCASE, playlist_id"
        ),
    }.get(
        sort,
        "COALESCE(NULLIF(title, ''), playlist_id) COLLATE NOCASE, playlist_id",
    )
    params.update({"limit": limit, "offset": offset})
    rows = [
        dict(row)
        for row in conn.execute(
            filtered_cte
            + f"""
              SELECT * FROM categorized
              {category_clause}
              ORDER BY {order_by}
              LIMIT :limit OFFSET :offset
            """,
            params,
        )
    ]
    for playlist in rows:
        playlist.pop("list_category", None)
        playlist["url"] = youtube_playlist_url(playlist.get("playlist_id", ""))
        playlist["owner_channel_reference"] = preferred_youtube_channel_reference(
            playlist.get("owner_channel_id", ""),
            playlist.get("owner_channel_aliases", ""),
        )
        playlist["owner_channel_url"] = preferred_youtube_channel_url(
            playlist.get("owner_channel_id", ""),
            playlist.get("owner_channel_aliases", ""),
        )
    _attach_playlist_collaborators(conn, rows)
    attach_annotations(conn, "playlist", rows)
    return {
        "results": rows,
        "total": total,
        "counts": counts,
        "limit": limit,
        "offset": offset,
    }


def playlist_detail_data(conn: sqlite3.Connection, playlist_id: str) -> dict[str, Any] | None:
    return next((row for row in _playlist_rows(conn) if row.get("playlist_id") == playlist_id), None)


def _search_text_match(term: str, *fields: str, identifiers: tuple[str, ...] = ()) -> str:
    """Evaluate each selected field separately, keeping identifiers opaque."""
    clauses = [f"ytl_contains({field}, {term})" for field in fields]
    clauses.extend(f"ytl_id_matches({field}, {term})" for field in identifiers)
    return "(" + " OR ".join(clauses) + ")" if clauses else "0"


def _title_or_id_match(
    term: str, search_fields: Collection[str], title: str, *identifiers: str,
) -> str:
    columns = [title] if title and "titles" in search_fields else []
    return _search_text_match(term, *columns, identifiers=identifiers if "ids" in search_fields else ())


def _matches_excluded_text(*matches: str) -> str:
    """Reuse the positive field expressions with bound exclusions."""
    predicate = " OR ".join(matches).replace(":term", "omitted.value")
    return f"EXISTS (SELECT 1 FROM json_each(:excluded_terms) omitted WHERE {predicate})"


def _text_exclusion(params: dict[str, Any], *matches: str) -> str:
    return " AND NOT " + _matches_excluded_text(*matches) if params.get("excluded_terms") and matches else ""


def _video_exclusion(params: dict[str, Any], ids: Collection[str]) -> str:
    if not ids:
        return ""
    params["omitted_videos"] = json.dumps(list(ids))
    return " AND COALESCE(v.video_id, '') NOT IN (SELECT value FROM json_each(:omitted_videos))"


def _video_text_matches(fields: Collection[str]) -> tuple[str, str, str]:
    return (
        _title_or_id_match(":term", fields, "v.title", "v.video_id"),
        _search_text_match(":term", "ch.title", "ch.aliases") if "channel_names" in fields else "0",
        _search_text_match(":term", "v.description") if "descriptions" in fields else "0",
    )


def _excluded_annotations(
    conn: sqlite3.Connection, terms: Sequence[str], fields: Collection[str], kinds: Collection[str],
) -> dict[str, set[str]]:
    excluded = defaultdict(set)
    if "notes" in fields or "tags" in fields:
        for term in terms:
            matches = annotation_search_matches(
                conn, term, search_notes="notes" in fields, search_tags="tags" in fields, entity_kinds=kinds,
            )
            for kind, ids in matches.items():
                excluded[kind].update(ids)
    return excluded


def _excluded_terms(terms: Sequence[str]) -> str:
    return json.dumps([term.casefold() for term in terms]) if terms else ""


def _video_candidate_query(
    *,
    scope: str,
    playlist_id: str = "",
    channel_id: str = "",
    query: str = "",
    excluded_terms: Sequence[str] = (),
    omitted: Collection[str] = (),
    search_fields: set[str] | None = None,
    has_video_search_matches: bool = False,
    has_annotation_search_matches: bool = False,
) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {"term": query.strip().casefold(), "excluded_terms": _excluded_terms(excluded_terms)}
    active_search_fields = {"titles", "descriptions", "ids"} if search_fields is None else search_fields
    if search_fields is None and scope != "channel":
        active_search_fields.add("channel_names")
    search_clauses = list(_video_text_matches(active_search_fields))
    exclusion = _text_exclusion(params, *search_clauses) + _video_exclusion(params, omitted)
    if has_video_search_matches:
        search_clauses.append(
            "EXISTS (SELECT 1 FROM temp.video_collection_search_matches matches "
            "WHERE matches.video_id = v.video_id)"
        )
    if has_annotation_search_matches:
        search_clauses.append(
            "EXISTS (SELECT 1 FROM temp.video_collection_annotation_search_matches matches "
            "WHERE matches.video_id = v.video_id)"
        )
    query_match_sql = " OR ".join(search_clauses) or "0"
    query_clause = f"AND (:term = '' OR ({query_match_sql})){exclusion}"
    history_scope_clause = ""
    if playlist_id:
        params["playlist_id"] = playlist_id
        history_scope_clause = """
          WHERE video_id IN (
            SELECT video_id
            FROM playlist_items
            WHERE playlist_id = :playlist_id AND video_id IS NOT NULL
          )
        """
    elif channel_id:
        params["channel_id"] = channel_id
        history_scope_clause = (
            """
              WHERE video_id IN (
                SELECT video_id
                FROM videos
                WHERE channel_id = :channel_id
              )
            """
            if scope == "channel"
            else """
              WHERE video_id IN (
                SELECT pi.video_id
                FROM playlist_items pi
                JOIN videos candidate_video ON candidate_video.video_id = pi.video_id
                WHERE candidate_video.channel_id = :channel_id
              )
            """
        )
    history_cte = f"""
      WITH history_stats AS (
        SELECT video_id, {WATCH_SUMMARY_SQL}
        FROM history_events
        {history_scope_clause}
        GROUP BY video_id
      )
    """
    if scope in {"liked", "channel"}:
        if scope == "liked":
            source_clause = "upper(v.reaction) = 'LIKE'"
        else:
            params["channel_id"] = channel_id
            source_clause = "v.channel_id = :channel_id" if channel_id else "0"
        sql = history_cte + f"""
          SELECT v.video_id, v.title, v.title AS metadata_title, v.upload_date AS metadata_upload_date,
                 v.updated_at, '' AS playlist_id, '' AS playlist_title, 0 AS position,
                 '' AS membership_state, '' AS unavailable_kind, '' AS source_quality,
                 '' AS match_type, '' AS match_confidence, '' AS added_at,
                 '' AS first_seen_at, 'unknown' AS added_at_source,
                 v.is_playable, v.availability, v.reaction, v.uploader_category,
                 v.note,
                 v.video_type, {display_broadcast_status_sql()} AS broadcast_status, v.ai_disclosure,
                 COALESCE(hs.watch_progress_percent, 0) AS watch_progress_percent,
                 COALESCE(hs.watch_count, 0) AS watch_count,
                 COALESCE(hs.latest_watch_at, '') AS latest_watch_at,
                 100 AS completeness_score
          FROM videos v
          LEFT JOIN channels ch ON ch.channel_id = v.channel_id
          LEFT JOIN history_stats hs ON hs.video_id = v.video_id
          WHERE {source_clause}
          {query_clause}
        """
    else:
        where = []
        if playlist_id:
            where.append("pi.playlist_id = :playlist_id")
            params["playlist_id"] = playlist_id
        if channel_id:
            where.append("v.channel_id = :channel_id")
            params["channel_id"] = channel_id
        sql = history_cte + f"""
          SELECT pi.video_id, COALESCE(v.title, '') AS title,
                 COALESCE(v.title, '') AS metadata_title,
                 COALESCE(v.upload_date, '') AS metadata_upload_date,
                 COALESCE(v.updated_at, pi.updated_at) AS updated_at,
                 pi.playlist_id, p.title AS playlist_title, pi.position,
                 pi.membership_state, pi.unavailable_kind, pi.source_quality,
                 pi.match_type, pi.match_confidence, COALESCE(pi.added_at, '') AS added_at,
                 COALESCE(pi.first_seen_at, '') AS first_seen_at, pi.added_at_source,
                 v.is_playable, COALESCE(v.reaction, '') AS reaction,
                 COALESCE(v.uploader_category, '') AS uploader_category,
                 COALESCE(v.note, '') AS note,
                 COALESCE(v.video_type, '') AS video_type,
                 {display_broadcast_status_sql()} AS broadcast_status,
                 v.ai_disclosure,
                 COALESCE(hs.watch_progress_percent, 0) AS watch_progress_percent,
                 CASE WHEN pi.video_id IS NULL THEN pi.unavailable_kind ELSE v.availability END AS availability,
                 COALESCE(hs.watch_count, 0) AS watch_count,
                 COALESCE(hs.latest_watch_at, '') AS latest_watch_at,
                 (CASE WHEN v.thumbnail_path != '' THEN 12 ELSE 0 END
                   + CASE WHEN v.title != '' THEN 8 ELSE 0 END
                   + CASE WHEN ch.title != '' THEN 5 ELSE 0 END
                   + CASE WHEN v.description != '' THEN 4 ELSE 0 END
                   + CASE WHEN COALESCE(v.is_playable, 0) = 1 THEN 2 ELSE 0 END) AS completeness_score
          FROM playlist_items pi
          JOIN playlists p ON p.playlist_id = pi.playlist_id
          LEFT JOIN videos v ON v.video_id = pi.video_id
          LEFT JOIN channels ch ON ch.channel_id = v.channel_id
          LEFT JOIN history_stats hs ON hs.video_id = pi.video_id
          WHERE {' AND '.join(where) if where else '1 = 1'}
          {query_clause}
        """
    return sql, params


VIDEO_AVAILABILITY_CATEGORIES = (
    "public",
    "unlisted",
    "private",
    "members_only",
    "unavailable",
    "unknown",
)
VIDEO_COMPLETION_CATEGORIES = (
    "complete",
    "partial",
    "partial_below_minimum",
    "unknown",
    "never_watched",
)
VIDEO_REACTION_CATEGORIES = ("none", "liked", "disliked")
VIDEO_TYPE_CATEGORIES = ("video", "short", "livestream", "movie", "unknown")
BROADCAST_STATUS_CATEGORIES = ("live", "ended", "upcoming", "unknown")
AI_DISCLOSURE_CATEGORIES = ("made_with_ai", "no_disclosure", "unknown")
NO_UPLOADER_CATEGORY_FILTER = "__no_category__"


def _video_type_category(item: Mapping[str, Any]) -> str:
    video_type = str(item.get("video_type") or "").strip().lower()
    return video_type if video_type in VIDEO_TYPE_CATEGORIES[:-1] else "unknown"


def _video_broadcast_status_category(item: Mapping[str, Any]) -> str:
    if _video_type_category(item) != "livestream":
        return "not_applicable"
    status = effective_broadcast_status(item.get("broadcast_status"), str(item.get("availability") or ""), item.get("is_playable"))
    if status is None:
        return "unknown"
    normalized = str(status).strip().lower()
    return normalized if normalized in BROADCAST_STATUS_CATEGORIES[:-1] else "unknown"


def _video_ai_disclosure_category(item: Mapping[str, Any]) -> str:
    disclosure = item.get("ai_disclosure")
    if disclosure is None:
        return "unknown"
    return "made_with_ai" if bool(disclosure) else "no_disclosure"


def _video_completion_category(item: dict[str, Any]) -> str:
    if not item.get("video_id") or item.get("virtual_video"):
        return "unknown"
    progress = int(item.get("watch_progress_percent") or 0)
    if progress >= 100:
        return "complete"
    if progress > 0:
        return "partial"
    if int(item.get("watch_count") or 0) > 0:
        return "unknown"
    return "never_watched"


def _video_completion_filter_category(
    item: dict[str, Any],
    partial_min_percent: int,
) -> str:
    category = _video_completion_category(item)
    if (
        category == "partial"
        and int(item.get("watch_progress_percent") or 0) < partial_min_percent
    ):
        return "partial_below_minimum"
    return category


def _selected(values: Collection[str] | None, allowed: Collection[str]) -> set[str]:
    return set(allowed) if values is None else set(allowed).intersection(values)


def _video_filters(
    filters: VideoFilters, *, collection: bool, categories: Collection[str] = (),
) -> VideoFilters:
    availability = VIDEO_AVAILABILITY_CATEGORIES
    if collection:
        availability = (*availability, "removed")
        uploaders = None if filters.uploader_category is None else {
            str(value).strip() for value in filters.uploader_category if str(value).strip()
        }
    else:
        uploaders = _selected(filters.uploader_category, (NO_UPLOADER_CATEGORY_FILTER, *categories))
    return VideoFilters(
        availability=_selected(filters.availability, availability),
        completion=_selected(filters.completion, VIDEO_COMPLETION_CATEGORIES),
        partial_min_percent=_bounded_partial_min_percent(filters.partial_min_percent),
        reaction=_selected(filters.reaction, VIDEO_REACTION_CATEGORIES),
        video_type=_selected(filters.video_type, VIDEO_TYPE_CATEGORIES),
        broadcast_status=_selected(filters.broadcast_status, BROADCAST_STATUS_CATEGORIES),
        ai_disclosure=_selected(filters.ai_disclosure, AI_DISCLOSURE_CATEGORIES),
        notes=_selected(filters.notes, OMNI_SEARCH_NOTE_FILTERS),
        membership=_selected(filters.membership, OMNI_SEARCH_PLAYLIST_MEMBERSHIP_FILTERS),
        uploader_category=uploaders, duplicates_only=filters.duplicates_only,
    )


def _video_facet_columns(*, collection: bool) -> str:
    # Playlist slots without a video ID have no observable playback history.
    missing = "WHEN COALESCE(video_id, '') = '' THEN 'unknown'" if collection else ""
    return f"""
        CASE
          {missing}
          WHEN COALESCE(watch_progress_percent, 0) >= 100 THEN 'complete'
          WHEN COALESCE(watch_progress_percent, 0) > 0
           AND COALESCE(watch_progress_percent, 0) < :partial_min_percent
            THEN 'partial_below_minimum'
          WHEN COALESCE(watch_progress_percent, 0) > 0 THEN 'partial'
          WHEN COALESCE(watch_count, 0) > 0 THEN 'unknown'
          ELSE 'never_watched'
        END AS completion_category,
        CASE upper(COALESCE(reaction, ''))
          WHEN 'LIKE' THEN 'liked'
          WHEN 'DISLIKE' THEN 'disliked'
          ELSE 'none'
        END AS reaction_category,
        CASE WHEN trim(COALESCE(uploader_category, '')) = '' THEN '{NO_UPLOADER_CATEGORY_FILTER}'
             ELSE trim(uploader_category) END AS uploader_category_category,
        CASE lower(trim(COALESCE(video_type, '')))
          WHEN 'video' THEN 'video'
          WHEN 'short' THEN 'short'
          WHEN 'livestream' THEN 'livestream'
          WHEN 'movie' THEN 'movie'
          ELSE 'unknown'
        END AS video_type_category,
        CASE
          WHEN lower(trim(COALESCE(video_type, ''))) <> 'livestream'
            THEN 'not_applicable'
          ELSE CASE lower(trim(COALESCE(broadcast_status, '')))
            WHEN 'live' THEN 'live'
            WHEN 'ended' THEN 'ended'
            WHEN 'upcoming' THEN 'upcoming'
            ELSE 'unknown'
          END
        END AS broadcast_status_category,
        CASE ai_disclosure
          WHEN 1 THEN 'made_with_ai'
          WHEN 0 THEN 'no_disclosure'
          ELSE 'unknown'
        END AS ai_disclosure_category,
        CASE WHEN trim(COALESCE(note, '')) <> ''
          THEN 'with_note' ELSE 'without_note' END AS note_presence_category
    """


def _sql_set_clause(
    column: str,
    values: Collection[str],
    prefix: str,
    params: dict[str, Any],
) -> str:
    normalized = sorted(set(values))
    if not normalized:
        return "0"
    placeholders = []
    for index, value in enumerate(normalized):
        name = f"{prefix}_{index}"
        params[name] = value
        placeholders.append(f":{name}")
    return f"{column} IN ({', '.join(placeholders)})"


def _video_filter_clause(filters: VideoFilters, params: dict[str, Any], *, collection: bool) -> str:
    """Bind the same selections to each population's own categorized columns."""
    prefix = "" if collection else "candidate."

    def matches(column: str, values: Collection[str] | None) -> str:
        if values is None:
            return "1"
        return _sql_set_clause(prefix + column, values, "selected_" + column, params)

    clauses = [
        matches("video_type_category", filters.video_type),
        matches("ai_disclosure_category", filters.ai_disclosure),
        matches("collection_category" if collection else "availability_category", filters.availability),
        matches("reaction_category", filters.reaction),
        matches("completion_category", filters.completion),
        matches("uploader_category_category", filters.uploader_category),
        matches("note_presence_category", filters.notes),
        f"({prefix}broadcast_status_category = 'not_applicable' OR "
        f"{matches('broadcast_status_category', filters.broadcast_status)})",
    ]
    if not collection:
        clauses.append(matches("membership_category", filters.membership))
    return " AND ".join(clauses)


def video_collection_data(
    conn: sqlite3.Connection,
    *,
    scope: str = "playlist",
    playlist_id: str = "",
    channel_id: str = "",
    query: str = "",
    search_fields: set[str] | None = None,
    include_public: bool = True,
    include_unlisted: bool = True,
    include_private: bool = True,
    include_unavailable: bool = True,
    include_members_only: bool | None = None,
    include_unknown: bool = True,
    include_removed: bool = True,
    duplicates_only: bool = False,
    completion_filters: set[str] | None = None,
    reaction_filters: set[str] | None = None,
    video_type_filters: set[str] | None = None,
    broadcast_status_filters: set[str] | None = None,
    ai_disclosure_filters: set[str] | None = None,
    uploader_category_filters: set[str] | None = None,
    note_filters: set[str] | None = None,
    included_video_ids: Collection[str] | None = None,
    excluded_video_ids: Collection[str] = (),
    video_facet_memberships: Mapping[str, Collection[str]] | None = None,
    video_search_match_ids: Collection[str] = (),
    video_search_match_memberships: Mapping[str, Collection[str]] | None = None,
    partial_min_percent: int = 1,
    sort: str = "newest_added",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Keyword adapter for callers outside the HTTP parser."""
    selected_categories = {
        category
        for category, enabled in {
            "public": include_public,
            "unlisted": include_unlisted,
            "private": include_private,
            "unavailable": include_unavailable,
            "members_only": (
                include_unavailable
                if include_members_only is None
                else include_members_only
            ),
            "unknown": include_unknown,
            "removed": include_removed,
        }.items()
        if enabled
    }
    request = SearchRequest(
        query=query, fields=search_fields, scope=SearchScope(
            collection=scope, playlist_id=playlist_id, channel_id=channel_id,
        ),
        video=VideoFilters(
            availability=selected_categories, completion=completion_filters, reaction=reaction_filters,
            video_type=video_type_filters, broadcast_status=broadcast_status_filters,
            ai_disclosure=ai_disclosure_filters, uploader_category=uploader_category_filters,
            notes=note_filters, partial_min_percent=partial_min_percent, duplicates_only=duplicates_only,
        ),
        sort=sort, page=SearchPage(max(1, min(int(limit), 500)), max(0, int(offset))),
    )
    matches = ProviderMatches(
        included=() if included_video_ids is None else (included_video_ids,),
        excluded=(excluded_video_ids,), facets=video_facet_memberships or {},
        match_ids=video_search_match_ids, matches=video_search_match_memberships or {},
    )
    return search_collection(conn, request, matches)


def search_collection(
    conn: sqlite3.Connection, request: SearchRequest, matches: ProviderMatches,
) -> dict[str, Any]:
    scope, playlist_id = request.scope.collection, request.scope.playlist_id
    query, excluded = split_search_query(request.query)
    request = replace(request, query=query)
    search_fields = request.fields
    filters = _video_filters(request.video, collection=True)
    included_video_ids = set.intersection(*(set(ids) for ids in matches.included)) if matches.included else None
    excluded_video_ids = set().union(*matches.excluded)
    omitted = set(matches.omitted)
    if excluded:
        fields = OMNI_SEARCH_FIELDS if search_fields is None else search_fields
        omitted.update(_excluded_annotations(conn, excluded, fields, {"video"})["video"])
    active_video_search_match_memberships = {
        str(plugin_id): {
            str(video_id).strip()
            for video_id in video_ids
            if str(video_id).strip()
        }
        for plugin_id, video_ids in matches.matches.items()
    }
    active_search_match_ids = {
        str(video_id).strip()
        for video_id in matches.match_ids
        if str(video_id).strip()
    }
    for video_ids in active_video_search_match_memberships.values():
        active_search_match_ids.update(video_ids)
    annotation_matches = annotation_search_matches(
        conn,
        query,
        search_notes=search_fields is None or "notes" in search_fields,
        search_tags=search_fields is None or "tags" in search_fields,
        entity_kinds={"video"},
    )["video"]
    conn.execute("DROP TABLE IF EXISTS temp.video_collection_annotation_search_matches")
    if query.strip() and annotation_matches:
        conn.execute(
            """
            CREATE TEMP TABLE video_collection_annotation_search_matches(
              video_id TEXT PRIMARY KEY
            ) WITHOUT ROWID
            """
        )
        conn.executemany(
            """
            INSERT INTO temp.video_collection_annotation_search_matches(video_id)
            VALUES (?)
            """,
            ((video_id,) for video_id in annotation_matches),
        )
    conn.execute("DROP TABLE IF EXISTS temp.video_collection_search_matches")
    if query.strip() and active_search_match_ids:
        conn.execute(
            "CREATE TEMP TABLE video_collection_search_matches(video_id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
        conn.executemany(
            "INSERT INTO temp.video_collection_search_matches(video_id) VALUES (?)",
            ((video_id,) for video_id in active_search_match_ids),
        )

    active_included_video_ids = (
        None
        if included_video_ids is None
        else {
            str(video_id).strip()
            for video_id in included_video_ids
            if str(video_id).strip()
        }
    )
    conn.execute("DROP TABLE IF EXISTS temp.video_collection_included")
    if active_included_video_ids is not None:
        conn.execute(
            "CREATE TEMP TABLE video_collection_included(video_id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
        conn.executemany(
            "INSERT INTO temp.video_collection_included(video_id) VALUES (?)",
            ((video_id,) for video_id in active_included_video_ids),
        )

    active_excluded_video_ids = {
        str(video_id).strip()
        for video_id in excluded_video_ids
        if str(video_id).strip()
    }
    conn.execute("DROP TABLE IF EXISTS temp.video_collection_excluded")
    if active_excluded_video_ids:
        conn.execute(
            "CREATE TEMP TABLE video_collection_excluded(video_id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
        conn.executemany(
            "INSERT INTO temp.video_collection_excluded(video_id) VALUES (?)",
            ((video_id,) for video_id in active_excluded_video_ids),
        )

    candidate_sql, params = _video_candidate_query(
        scope=scope,
        playlist_id=playlist_id,
        channel_id=request.scope.channel_id,
        query=query,
        excluded_terms=excluded,
        omitted=omitted,
        search_fields=search_fields,
        has_video_search_matches=bool(query.strip() and active_search_match_ids),
        has_annotation_search_matches=bool(query.strip() and annotation_matches),
    )
    params["partial_min_percent"] = filters.partial_min_percent
    collection_category_sql = _video_collection_category_sql()
    availability_category_sql = _video_availability_category_sql()
    categorized_cte = f"""
        WITH raw_candidates AS MATERIALIZED (
          {candidate_sql}
        ),
        candidate_occurrences AS (
          SELECT raw_candidates.*,
                 CASE
                   WHEN COALESCE(video_id, '') = '' THEN 1
                   ELSE COUNT(*) OVER (PARTITION BY playlist_id, video_id)
                 END AS playlist_occurrence_count
          FROM raw_candidates
        ),
        categorized AS (
          SELECT candidate_occurrences.*,
                 {availability_category_sql} AS availability_category,
                 {collection_category_sql} AS collection_category,
                 {_video_facet_columns(collection=True)},
                 CASE
                   WHEN COALESCE(video_id, '') <> '' THEN 'video:' || video_id
                   ELSE 'slot:' || playlist_id || ':' || position
                 END AS count_key
          FROM candidate_occurrences
        )
    """
    plugin_filter_clauses = []
    if active_included_video_ids is not None:
        plugin_filter_clauses.append(
            "EXISTS (SELECT 1 FROM temp.video_collection_included included "
            "WHERE included.video_id = categorized.video_id)"
        )
    if active_excluded_video_ids:
        plugin_filter_clauses.append(
            "NOT EXISTS (SELECT 1 FROM temp.video_collection_excluded excluded "
            "WHERE excluded.video_id = categorized.video_id)"
        )
    plugin_filter_clause = " AND ".join(plugin_filter_clauses) or "1"
    duplicate_count = 0
    if playlist_id:
        duplicate_count = int(
            conn.execute(
                """
                SELECT COALESCE(SUM(occurrence_count), 0)
                FROM (
                  SELECT COUNT(*) AS occurrence_count
                  FROM playlist_items
                  WHERE playlist_id = ?
                    AND video_id IS NOT NULL
                  GROUP BY video_id
                  HAVING COUNT(*) > 1
                )
                """,
                (playlist_id,),
            ).fetchone()[0]
            or 0
        )
    count_rows = conn.execute(
        categorized_cte
        + f"""
          SELECT 'collection' AS count_type, collection_category AS category,
                 COUNT(DISTINCT count_key) AS count
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY collection_category
          UNION ALL
          SELECT 'completion', completion_category, COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY completion_category
          UNION ALL
          SELECT 'reaction', reaction_category, COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY reaction_category
          UNION ALL
          SELECT 'video_type', video_type_category, COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY video_type_category
          UNION ALL
          SELECT 'broadcast_status', broadcast_status_category, COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause} AND broadcast_status_category <> 'not_applicable'
          GROUP BY broadcast_status_category
          UNION ALL
          SELECT 'ai_disclosure', ai_disclosure_category, COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY ai_disclosure_category
          UNION ALL
          SELECT 'uploader_category', uploader_category_category,
                 COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY uploader_category_category
          UNION ALL
          SELECT 'note', note_presence_category, COUNT(DISTINCT count_key)
          FROM categorized
          WHERE {plugin_filter_clause}
          GROUP BY note_presence_category
        """,
        params,
    ).fetchall()
    counts = {category: 0 for category in (*VIDEO_AVAILABILITY_CATEGORIES, "removed")}
    completion_counts = {category: 0 for category in VIDEO_COMPLETION_CATEGORIES}
    reaction_counts = {
        "total": 0,
        **{category: 0 for category in VIDEO_REACTION_CATEGORIES},
    }
    video_type_counts = {
        "total": 0,
        **{category: 0 for category in VIDEO_TYPE_CATEGORIES},
    }
    broadcast_status_counts = {
        "total": 0,
        **{category: 0 for category in BROADCAST_STATUS_CATEGORIES},
    }
    ai_disclosure_counts = {
        "total": 0,
        **{category: 0 for category in AI_DISCLOSURE_CATEGORIES},
    }
    uploader_category_counts = {
        "total": 0,
        NO_UPLOADER_CATEGORY_FILTER: 0,
    }
    note_counts = {category: 0 for category in OMNI_SEARCH_NOTE_FILTERS}
    for row in count_rows:
        if row["count_type"] == "collection":
            target = counts
        elif row["count_type"] == "completion":
            target = completion_counts
        elif row["count_type"] == "reaction":
            target = reaction_counts
        elif row["count_type"] == "video_type":
            target = video_type_counts
        elif row["count_type"] == "broadcast_status":
            target = broadcast_status_counts
        elif row["count_type"] == "ai_disclosure":
            target = ai_disclosure_counts
        elif row["count_type"] == "note":
            target = note_counts
        else:
            target = uploader_category_counts
        target[row["category"]] = row["count"]
    reaction_counts["total"] = sum(
        reaction_counts[category] for category in VIDEO_REACTION_CATEGORIES
    )
    video_type_counts["total"] = sum(
        video_type_counts[category] for category in VIDEO_TYPE_CATEGORIES
    )
    broadcast_status_counts["total"] = sum(
        broadcast_status_counts[category]
        for category in BROADCAST_STATUS_CATEGORIES
    )
    ai_disclosure_counts["total"] = sum(
        ai_disclosure_counts[category]
        for category in AI_DISCLOSURE_CATEGORIES
    )
    uploader_category_counts["total"] = sum(
        count
        for category, count in uploader_category_counts.items()
        if category != "total"
    )
    distinct_total = sum(counts.values())

    filter_params = dict(params)
    native_filter_clause = _video_filter_clause(filters, filter_params, collection=True)
    if playlist_id and filters.duplicates_only:
        native_filter_clause += " AND playlist_occurrence_count > 1"

    active_video_facet_memberships = {
        str(plugin_id): {
            str(video_id).strip()
            for video_id in video_ids
            if str(video_id).strip()
        }
        for plugin_id, video_ids in matches.facets.items()
    }
    facet_rows = conn.execute(
        categorized_cte
        + f"""
          SELECT count_key, video_id
          FROM categorized
          WHERE {native_filter_clause}
        """,
        filter_params,
    ).fetchall()
    facet_video_ids = {
        str(row["count_key"]): str(row["video_id"] or "")
        for row in facet_rows
    }
    video_facet_counts = {
        plugin_id: {
            "present": sum(
                1 for video_id in facet_video_ids.values() if video_id in video_ids
            ),
            "absent": sum(
                1 for video_id in facet_video_ids.values() if video_id not in video_ids
            ),
        }
        for plugin_id, video_ids in active_video_facet_memberships.items()
    }
    rank_partition = (
        "count_key, playlist_id, position"
        if playlist_id
        else "count_key"
    )
    page_cte = categorized_cte + f""",
        filtered AS (
          SELECT *
          FROM categorized
          WHERE {native_filter_clause} AND {plugin_filter_clause}
        ),
        ranked AS (
          SELECT filtered.*,
                 ROW_NUMBER() OVER (
                   PARTITION BY {rank_partition}
                   ORDER BY
                     CASE WHEN membership_state = 'current' THEN 0 ELSE 1 END,
                     completeness_score DESC
                 ) AS candidate_rank
          FROM filtered
        )
    """
    limit = request.page.limit
    total = conn.execute(
        page_cte + "SELECT COUNT(*) FROM ranked WHERE candidate_rank = 1",
        filter_params,
    ).fetchone()[0]
    offset = request.page.offset_for(total)
    title_sql = "COALESCE(NULLIF(metadata_title, ''), title, '') COLLATE NOCASE"
    date_sql = "COALESCE(NULLIF(added_at, ''), NULLIF(first_seen_at, ''), '')" if playlist_id else "COALESCE(NULLIF(added_at, ''), metadata_upload_date, '')"
    order_by = {
        "oldest_added": (
            f"({date_sql} = ''), {date_sql}, {title_sql}, count_key"
        ),
        "most_watched": f"watch_count DESC, {title_sql}, count_key",
        "playlist_order": (
            "playlist_title COLLATE NOCASE, position, COALESCE(video_id, ''), count_key"
        ),
        "title": f"{title_sql}, count_key",
        "title_desc": f"{title_sql} DESC, count_key",
    }.get(
        request.sort,
        f"{date_sql} DESC, {title_sql} DESC, count_key",
    )
    filter_params.update({"limit": limit, "offset": offset})
    page_candidates = [
        dict(row)
        for row in conn.execute(
            page_cte
            + f"""
              SELECT *
              FROM ranked
              WHERE candidate_rank = 1
              ORDER BY {order_by}
              LIMIT :limit OFFSET :offset
            """,
            filter_params,
        )
    ]
    results = _hydrate_collection_page(
        conn, request, page_candidates, active_video_facet_memberships, active_video_search_match_memberships,
    )
    return {
        "results": results,
        "total": total,
        "distinctTotal": distinct_total,
        "matchQuery": query,
        "counts": counts,
        "completionCounts": completion_counts,
        "reactionCounts": reaction_counts,
        "videoTypeCounts": video_type_counts,
        "broadcastStatusCounts": broadcast_status_counts,
        "aiDisclosureCounts": ai_disclosure_counts,
        "uploaderCategoryCounts": uploader_category_counts,
        "noteCounts": note_counts,
        "metaCounts": {"videoPlugins": video_facet_counts},
        "duplicateCount": duplicate_count,
        "limit": limit,
        "offset": offset,
    }


def _hydrate_collection_page(
    conn: sqlite3.Connection, request: SearchRequest, page_candidates: list[dict[str, Any]],
    active_video_facet_memberships: Mapping[str, set[str]],
    active_video_search_match_memberships: Mapping[str, set[str]],
) -> list[dict[str, Any]]:
    scope = request.scope.collection
    exact_memberships = {
        (item.get("video_id") or "", index): {
            key: item.get(key)
            for key in (
                "playlist_id",
                "playlist_title",
                "position",
                "membership_state",
                "unavailable_kind",
                "source_quality",
                "match_type",
                "match_confidence",
                "added_at",
                "first_seen_at",
                "added_at_source",
                "availability",
            )
        }
        for index, item in enumerate(page_candidates)
    }
    wrappers = [_omni_result("video", 0, dict(item), matched_description=False) for item in page_candidates]
    _hydrate_omni_videos(conn, wrappers)
    _add_omni_video_links(conn, wrappers)
    results = []
    for index, wrapper in enumerate(wrappers):
        item = wrapper["item"]
        if scope == "playlist":
            item.update(exact_memberships.get((item.get("video_id") or "", index), {}))
            item["url"] = youtube_video_url(
                item.get("video_id") or "",
                item.get("playlist_id") or "",
            )
            item["playlist_url"] = youtube_playlist_url(item.get("playlist_id") or "")
        item.pop("completeness_score", None)
        item.pop("completion_category", None)
        item.pop("reaction_category", None)
        item.pop("video_type_category", None)
        item.pop("broadcast_status_category", None)
        item.pop("ai_disclosure_category", None)
        item.pop("uploader_category_category", None)
        item.pop("note_presence_category", None)
        item.pop("count_key", None)
        item.pop("playlist_occurrence_count", None)
        item.pop("candidate_rank", None)
        video_id = str(item.get("video_id") or "")
        item["pluginFacets"] = {
            plugin_id: video_id in video_ids
            for plugin_id, video_ids in active_video_facet_memberships.items()
        }
        item["pluginSearchMatches"] = sorted(
            plugin_id
            for plugin_id, video_ids in active_video_search_match_memberships.items()
            if video_id in video_ids
        )
        results.append(item)
    fields = request.fields
    if fields is None:
        fields = {"titles", "ids", "descriptions", "notes", "tags"}
        if scope != "channel":
            fields.add("channel_names")
    attach_search_hits(conn, "video", results, request.query, fields)
    return results


def _channel_subscription_category(channel: dict[str, Any]) -> str:
    return "subscribed" if int(channel.get("subscribed") or 0) else "non_subscribed"


def _channel_status_category(channel: dict[str, Any]) -> str:
    return (
        "terminated"
        if str(channel.get("status") or "").lower() in {"terminated", "deleted"}
        else "active"
    )


def channel_list_data(
    conn: sqlite3.Connection,
    *,
    query: str = "",
    categories: set[str] | None = None,
    subscribed_only: bool = False,
    sort: str = "title",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    query, excluded = split_search_query(query)
    params: dict[str, Any] = {
        "term": query.casefold(), "excluded_terms": _excluded_terms(excluded),
        "subscribed_only": int(subscribed_only),
    }
    match = _search_text_match(":term", "title", "aliases", "description", "status", "status_reason",
                               identifiers=("channel_id",))
    category_sql = """
        CASE
          WHEN lower(COALESCE(status, '')) IN ('terminated', 'deleted') THEN 'terminated'
          WHEN subscribed = 1 THEN 'subscribed'
          ELSE 'non_subscribed'
        END
    """
    filtered_cte = f"""
        WITH filtered AS (
          SELECT channels.*, {category_sql} AS list_category
          FROM channels
          WHERE (:term = '' OR {match}) {_text_exclusion(params, match)}
            AND (:subscribed_only = 0 OR subscribed = 1)
        )
    """
    count_rows = conn.execute(
        filtered_cte + "SELECT list_category, COUNT(*) AS count FROM filtered GROUP BY list_category",
        params,
    ).fetchall()
    counts = {
        key: 0 for key in ("subscribed", "non_subscribed", "terminated")
    }
    counts.update({row["list_category"]: row["count"] for row in count_rows})

    category_clause = ""
    if categories is not None:
        selected = sorted(set(categories) & set(counts))
        if selected:
            placeholders = ", ".join(f":category_{index}" for index in range(len(selected)))
            category_clause = f"WHERE list_category IN ({placeholders})"
            params.update(
                {f"category_{index}": value for index, value in enumerate(selected)}
            )
        else:
            category_clause = "WHERE 0"

    total = conn.execute(
        filtered_cte + f"SELECT COUNT(*) FROM filtered {category_clause}",
        params,
    ).fetchone()[0]
    if total and offset >= total:
        offset = ((total - 1) // limit) * limit
    order_by = {
        "title_desc": "COALESCE(NULLIF(title, ''), channel_id) COLLATE NOCASE DESC, channel_id",
        "recently_subscribed": (
            "subscribed DESC, CASE WHEN subscribed = 1 THEN rtrim(COALESCE(subscribed_at, ''), 'Z') END DESC, "
            "COALESCE(NULLIF(title, ''), channel_id) COLLATE NOCASE, channel_id"
        ),
        "newest_updated": (
            "COALESCE(subscribed_at, first_seen_at, updated_at, fetched_at, '') DESC, "
            "COALESCE(NULLIF(title, ''), channel_id) COLLATE NOCASE, channel_id"
        ),
        "oldest_updated": (
            "COALESCE(subscribed_at, first_seen_at, updated_at, fetched_at, ''), "
            "COALESCE(NULLIF(title, ''), channel_id) COLLATE NOCASE, channel_id"
        ),
    }.get(
        sort,
        "COALESCE(NULLIF(title, ''), channel_id) COLLATE NOCASE, channel_id",
    )
    params.update({"limit": limit, "offset": offset})
    rows = [
        dict(row)
        for row in conn.execute(
            filtered_cte
            + f"""
              SELECT * FROM filtered
              {category_clause}
              ORDER BY {order_by}
              LIMIT :limit OFFSET :offset
            """,
            params,
        )
    ]
    for row in rows:
        row.pop("list_category", None)
        row["preferred_reference"] = preferred_youtube_channel_reference(
            row.get("channel_id") or "",
            row.get("aliases") or "",
        )
        row["url"] = preferred_youtube_channel_url(
            row.get("channel_id") or "",
            row.get("aliases") or "",
        )
    _attach_channel_featured_channels(conn, rows)
    attach_annotations(conn, "channel", rows)
    return {
        "results": rows,
        "total": total,
        "counts": counts,
        "limit": limit,
        "offset": offset,
    }


def resolve_channel_id(conn: sqlite3.Connection, channel_reference: str) -> str:
    channel_reference = (channel_reference or "").strip()
    if not channel_reference:
        return ""
    wanted = youtube_channel_ref_from_url(channel_reference) or channel_reference
    for row in conn.execute(
        "SELECT channel_id, aliases FROM channels WHERE trim(aliases) <> ''"
    ):
        if preferred_youtube_channel_reference("", row["aliases"]).casefold() == wanted.casefold():
            return str(row["channel_id"])
    direct = conn.execute(
        "SELECT channel_id FROM channels WHERE channel_id = ?",
        (channel_reference,),
    ).fetchone()
    if direct is not None:
        return str(direct["channel_id"])
    return ""


def channel_detail_data(conn: sqlite3.Connection, channel_reference: str) -> dict[str, Any] | None:
    channel_id = resolve_channel_id(conn, channel_reference)
    if not channel_id:
        return None
    row = conn.execute("SELECT * FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["preferred_reference"] = preferred_youtube_channel_reference(
        channel_id,
        item.get("aliases") or "",
    )
    item["url"] = preferred_youtube_channel_url(channel_id, item.get("aliases") or "")
    _attach_channel_featured_channels(conn, [item])
    attach_annotations(conn, "channel", [item])
    return item


def channel_summaries_data(
    conn: sqlite3.Connection,
    channel_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    normalized_ids = list(dict.fromkeys(channel_id for channel_id in channel_ids if channel_id))
    if not normalized_ids:
        return {"channels": []}
    placeholders = ", ".join("?" for _channel_id in normalized_ids)
    rows_by_id = {
        str(row["channel_id"]): dict(row)
        for row in conn.execute(
            f"SELECT * FROM channels WHERE channel_id IN ({placeholders})",
            normalized_ids,
        )
    }
    channels = []
    for channel_id in normalized_ids:
        item = rows_by_id.get(channel_id)
        if item is None:
            continue
        item["preferred_reference"] = preferred_youtube_channel_reference(
            channel_id,
            item.get("aliases") or "",
        )
        item["url"] = preferred_youtube_channel_url(
            channel_id,
            item.get("aliases") or "",
        )
        channels.append(item)
    _attach_channel_featured_channels(conn, channels)
    attach_annotations(conn, "channel", channels)
    return {"channels": channels}


def video_detail_data(
    conn: sqlite3.Connection, video_id: str, *, history_table: str = "main.history_events",
    display_timezone: str = "UTC",
) -> dict[str, Any] | None:
    exists = conn.execute("SELECT 1 FROM videos WHERE video_id = ?", (video_id,)).fetchone()
    if exists is None:
        return None
    wrappers = [_omni_result("video", 0, {"video_id": video_id}, matched_description=False)]
    _hydrate_omni_videos(conn, wrappers, history_table=history_table, watch_zone=ZoneInfo(display_timezone))
    _add_omni_video_links(conn, wrappers)
    video = wrappers[0]["item"]
    video["url"] = youtube_video_url(video_id)
    return video


def projected_video_data(projection: Mapping[str, Any]) -> dict[str, Any]:
    video_id = str(projection.get("video_id") or "").strip()
    title = str(projection.get("title") or "").strip()
    plugin_ids = sorted(
        {
            plugin_id
            for value in projection.get("projection_plugin_ids") or ()
            if (plugin_id := str(value).strip())
        }
    )
    return {
        "video_id": video_id,
        "title": title,
        "metadata_title": title,
        "metadata_description": "",
        "metadata_thumbnail_path": "",
        "metadata_channel_thumbnail_path": "",
        "metadata_channel": "",
        "metadata_channel_id": "",
        "metadata_channel_aliases": "",
        "metadata_channel_reference": "",
        "metadata_channel_url": "",
        "metadata_duration": "",
        "metadata_upload_date": "",
        "metadata_fetch_status": "",
        "duration_text": "",
        "uploader_category": "",
        "video_type": "",
        "broadcast_status": None,
        "broadcast_started_at": None,
        "broadcast_ended_at": None,
        "broadcast_status_checked_at": None,
        "movie_rating": "",
        "movie_release_date": "",
        "movie_offer": "",
        "max_video_height": None,
        "spatial_format": None,
        "stereo_layout": None,
        "dynamic_range": None,
        "license": None,
        "location_name": None,
        "content_check_required": None,
        "content_check_reason": None,
        "ai_disclosure": None,
        "ai_disclosure_text": None,
        "auto_dubbed": None,
        "reaction": "",
        "is_playable": None,
        "availability": "",
        "playlist_count": 0,
        "playlist_links": [],
        "watch_count": 0,
        "watch_progress_percent": 0,
        "watch_resume_seconds": 0,
        "watch_dates": [],
        "latest_watch_at": "",
        "latest_youtube_ordinal": 0,
        "collection_category": "unknown",
        "availability_category": "unknown",
        "recovered_status": "",
        "archive_url": "",
        "video_file_url": "",
        "match_label": "",
        "match_note": "",
        "updated_at": "",
        "url": youtube_video_url(video_id),
        "virtual_video": True,
        "projection_plugin_ids": plugin_ids,
        "plugin_badges": [{"label": "Not in library"}],
    }


def video_summaries_data(
    conn: sqlite3.Connection,
    video_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    normalized_ids = list(dict.fromkeys(video_id for video_id in video_ids if video_id))
    wrappers = [
        _omni_result("video", 0, {"video_id": video_id}, matched_description=False)
        for video_id in normalized_ids
    ]
    _hydrate_omni_videos(conn, wrappers)
    _add_omni_video_links(conn, wrappers)
    return {
        "videos": [
            wrapper["item"]
            for wrapper in wrappers
            if "metadata_title" in wrapper["item"]
        ]
    }


OMNI_SEARCH_FIELDS = {"channel_names", "titles", "descriptions", "ids", "notes", "tags"}
OMNI_SEARCH_META_FILTERS = {
    "video": VIDEO_AVAILABILITY_CATEGORIES,
    "playlist": ("private", "public", "unlisted", "unavailable", "unknown"),
}
OMNI_SEARCH_REACTION_FILTERS = VIDEO_REACTION_CATEGORIES
OMNI_SEARCH_VIDEO_TYPE_FILTERS = VIDEO_TYPE_CATEGORIES
OMNI_SEARCH_BROADCAST_STATUS_FILTERS = BROADCAST_STATUS_CATEGORIES
OMNI_SEARCH_AI_DISCLOSURE_FILTERS = AI_DISCLOSURE_CATEGORIES
OMNI_SEARCH_COMPLETION_FILTERS = VIDEO_COMPLETION_CATEGORIES
OMNI_SEARCH_PLAYLIST_MEMBERSHIP_FILTERS = ("member", "non_member")
OMNI_SEARCH_PLAYLIST_OWNERSHIP_FILTERS = ("mine", "others", "ownership_unknown")
OMNI_SEARCH_CHANNEL_SUBSCRIPTION_FILTERS = ("subscribed", "non_subscribed")
OMNI_SEARCH_CHANNEL_NOTIFICATION_FILTERS = ("all", "personalized", "none", "unknown")
OMNI_SEARCH_CHANNEL_STATUS_FILTERS = ("active", "terminated")
OMNI_SEARCH_CLIP_OWNERSHIP_FILTERS = ("mine", "others", "ownership_unknown")
OMNI_SEARCH_NOTE_FILTERS = ("with_note", "without_note")


_CLIP_RELATIVE_AGE_RE = re.compile(
    r"^(?:clipped\s+)?(?:about\s+)?(?P<count>\d+|an?|one)\s+"
    r"(?P<unit>second|minute|hour|day|week|month|year)s?\s+ago$",
    re.IGNORECASE,
)


def _clip_relative_sort_date(label: str, observed_at: str) -> str:
    normalized = " ".join((label or "").strip().split())
    if not normalized or not observed_at:
        return ""
    try:
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    relative = normalized.casefold()
    if relative.startswith("clipped "):
        relative = relative[len("clipped ") :]
    if relative in {"today", "just now"}:
        return observed.date().isoformat()
    if relative == "yesterday":
        return (observed - timedelta(days=1)).date().isoformat()
    match = _CLIP_RELATIVE_AGE_RE.match(normalized)
    if not match:
        return ""
    raw_count = match.group("count").casefold()
    count = int(raw_count) if raw_count.isdigit() else 1
    unit = match.group("unit").casefold()
    if unit in {"month", "year"}:
        months = count * (12 if unit == "year" else 1)
        month_index = observed.year * 12 + observed.month - 1 - months
        year, zero_based_month = divmod(month_index, 12)
        month = zero_based_month + 1
        day = min(observed.day, calendar.monthrange(year, month)[1])
        return observed.date().replace(year=year, month=month, day=day).isoformat()
    seconds_per_unit = {
        "second": 1,
        "minute": 60,
        "hour": 60 * 60,
        "day": 24 * 60 * 60,
        "week": 7 * 24 * 60 * 60,
    }
    return (
        observed - timedelta(seconds=count * seconds_per_unit[unit])
    ).date().isoformat()


def _date_only_sort_at(value: str, timezone_name: str) -> str:
    if len(value) != 10:
        return value
    try:
        local_date = datetime.fromisoformat(value).date()
        zone = ZoneInfo(timezone_name or "UTC")
    except (ValueError, ZoneInfoNotFoundError):
        return value
    local_end = datetime.combine(local_date, time(23, 59, 59), tzinfo=zone)
    return local_end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _latest_playback_sort_at(watch_at: str, listen_at: str, timezone_name: str) -> str:
    watch_at = _date_only_sort_at(watch_at, timezone_name)
    return listen_at if playback_order_key(listen_at) > playback_order_key(watch_at) else watch_at


def _omni_result(
    kind: str,
    score: int,
    item: dict[str, Any],
    *,
    matched_description: bool,
    display_timezone: str = "UTC",
    latest_listen_at: str = "",
) -> dict[str, Any]:
    sort_date_fallback = False
    if kind == "video":
        title = item.get("metadata_title") or item.get("title") or ""
        latest_watch_at = item.get("latest_watch_at") or ""
        latest_activity_at = _latest_playback_sort_at(latest_watch_at, latest_listen_at, display_timezone)
        sort_date = (
            latest_activity_at
            or item.get("added_at")
            or item.get("metadata_upload_date")
            or item.get("updated_at")
            or ""
        )
        sort_date_fallback = not bool(latest_activity_at)
        watch_count = int(item.get("watch_count") or 0)
    elif kind == "clip":
        title = item.get("title") or item.get("clip_id") or ""
        clipped_at = item.get("clipped_at") or ""
        relative_sort_date = _clip_relative_sort_date(
            str(item.get("clipped_at_text") or ""),
            str(item.get("clipped_at_observed_at") or ""),
        )
        sort_date = clipped_at or relative_sort_date
        sort_date = sort_date or item.get("clipped_at_observed_at") or item.get("updated_at") or ""
        sort_date_fallback = not bool(clipped_at or relative_sort_date)
        watch_count = 0
    elif kind == "channel":
        title = item.get("title") or item.get("channel_id") or ""
        subscribed_at = item.get("subscribed_at") or ""
        first_seen_at = item.get("first_seen_at") or ""
        sort_date = subscribed_at or first_seen_at or item.get("updated_at") or item.get("fetched_at") or ""
        sort_date_fallback = not bool(subscribed_at or first_seen_at)
        watch_count = 0
    else:
        title = item.get("title") or item.get("playlist_id") or ""
        last_changed_at = item.get("last_changed_at") or ""
        sort_date = last_changed_at
        sort_date_fallback = not bool(last_changed_at)
        watch_count = 0
    return {
        "kind": kind,
        "score": score,
        "matchedDescription": matched_description,
        "item": item,
        "_title": str(title).casefold(),
        "_sort_date": str(sort_date),
        "_sort_date_fallback": sort_date_fallback,
        "_watch_count": watch_count,
        "_history_ordinal": int(item.get("latest_youtube_ordinal") or 0),
        "_feed_ordinal": int(item.get("youtube_feed_ordinal") or 0),
    }


def _sort_omni_results(results: list[dict[str, Any]], sort: str) -> None:
    if sort == "recently_subscribed":
        results.sort(key=lambda row: (row["_title"], row["item"]["channel_id"]))
        results.sort(key=lambda row: (
            row["item"]["subscribed"],
            (row["item"]["subscribed_at"] or "").removesuffix("Z") if row["item"]["subscribed"] else "",
        ), reverse=True)
        return
    kind_rank = {kind: rank for rank, kind in enumerate(OMNI_SEARCH_KIND_ORDER)}
    results.sort(key=lambda result: (result["_title"], kind_rank.get(result["kind"], 99)))
    if sort == "relevance":
        results.sort(key=lambda result: (result["score"], kind_rank.get(result["kind"], 99)))
    elif sort == "title_desc":
        results.sort(key=lambda result: result["_title"], reverse=True)
    elif sort == "newest":
        results.sort(
            key=lambda result: (
                not bool(
                    result["_history_ordinal"] or result["_feed_ordinal"]
                ),
                result["_history_ordinal"] or result["_feed_ordinal"] or 0,
            )
        )
        results.sort(key=lambda result: playback_order_key(result["_sort_date"]), reverse=True)
        results.sort(key=lambda result: result["_sort_date_fallback"])
    elif sort == "oldest":
        results.sort(
            key=lambda result: (
                not bool(result["_feed_ordinal"]),
                -result["_feed_ordinal"],
            )
        )
        results.sort(key=lambda result: playback_order_key(result["_sort_date"]))
    elif sort == "most_watched":
        results.sort(key=lambda result: result["_watch_count"], reverse=True)
    elif sort == "most_liked":
        results.sort(key=lambda result: result.get("_like_count") if result.get("_like_count") is not None else -1, reverse=True)
    elif sort == "type":
        results.sort(key=lambda result: kind_rank.get(result["kind"], 99))


def _assign_omni_meta_categories(
    conn: sqlite3.Connection,
    results: list[dict[str, Any]],
) -> None:
    playlist_categories = {
        row["playlist_id"]: (
            _playlist_availability_category(row),
            _playlist_ownership_category(row),
        )
        for row in _playlist_rows(conn)
    } if any(result["kind"] == "playlist" for result in results) else {}
    for result in results:
        if result.get("_sql_video_candidate"):
            continue
        item = result["item"]
        result["notePresence"] = annotation_presence(item)
        if result["kind"] == "video":
            availability_category = _video_availability_category(item)
            item["availability_category"] = availability_category
            category = item.get("collection_category") or availability_category
        elif result["kind"] == "clip":
            result["clipOwnership"] = (
                "ownership_unknown"
                if str(item.get("ownership") or "unknown") == "unknown"
                else str(item.get("ownership") or "unknown")
            )
            continue
        elif result["kind"] == "channel":
            result["channelSubscription"] = _channel_subscription_category(item)
            if result["channelSubscription"] == "subscribed":
                result["channelNotification"] = item.get("notification_level") or "unknown"
            result["channelStatus"] = _channel_status_category(item)
            continue
        else:
            category, ownership = playlist_categories.get(
                item.get("playlist_id") or "",
                (
                    _playlist_availability_category(item),
                    _playlist_ownership_category(item),
                ),
            )
            result["playlistOwnership"] = ownership
        result["metaCategory"] = category


def _empty_facet(*categories: str) -> dict[str, int]:
    return dict.fromkeys(("total", *categories), 0)


def _empty_meta_counts() -> dict[str, dict[str, int]]:
    return {
        "videos": _empty_facet(*OMNI_SEARCH_META_FILTERS["video"], *OMNI_SEARCH_NOTE_FILTERS),
        "playlists": _empty_facet(
            *OMNI_SEARCH_META_FILTERS["playlist"], *OMNI_SEARCH_NOTE_FILTERS, *OMNI_SEARCH_PLAYLIST_OWNERSHIP_FILTERS,
        ),
        "channels": _empty_facet(
            *OMNI_SEARCH_NOTE_FILTERS, *OMNI_SEARCH_CHANNEL_SUBSCRIPTION_FILTERS,
            *OMNI_SEARCH_CHANNEL_NOTIFICATION_FILTERS, *OMNI_SEARCH_CHANNEL_STATUS_FILTERS,
        ),
        "clips": _empty_facet(*OMNI_SEARCH_NOTE_FILTERS, *OMNI_SEARCH_CLIP_OWNERSHIP_FILTERS),
    }


def _video_reaction_category(item: Mapping[str, Any]) -> str:
    reaction = str(item.get("reaction") or "").strip().upper()
    if reaction == "LIKE":
        return "liked"
    if reaction == "DISLIKE":
        return "disliked"
    return "none"


def _video_playlist_membership_category(item: Mapping[str, Any]) -> str:
    if not item.get("video_id") or int(item.get("playlist_count") or 0) > 0:
        return "member"
    return "non_member"


def _video_uploader_category(item: Mapping[str, Any]) -> str:
    return str(item.get("uploader_category") or "").strip() or NO_UPLOADER_CATEGORY_FILTER


def _known_uploader_categories(conn: sqlite3.Connection) -> tuple[str, ...]:
    categories = {
        str(row[0]).strip()
        for row in conn.execute(
            """
            SELECT DISTINCT trim(uploader_category)
            FROM videos
            WHERE trim(uploader_category) <> ''
            """
        )
        if str(row[0]).strip()
    }
    return tuple(sorted(categories, key=str.casefold))


def _playlist_links_by_video(
    conn: sqlite3.Connection,
    video_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    links_by_video: dict[str, list[dict[str, Any]]] = {}
    if video_ids:
        placeholders = ",".join("?" for _ in video_ids)
        for row in conn.execute(
            f"""
            SELECT DISTINCT pi.video_id, pi.playlist_id, p.title, pi.membership_state
            FROM playlist_items pi
            JOIN playlists p ON p.playlist_id = pi.playlist_id
            WHERE pi.video_id IN ({placeholders})
            ORDER BY p.title COLLATE NOCASE
            """,
            video_ids,
        ):
            links_by_video.setdefault(row["video_id"], []).append(
                {
                    "playlist_id": row["playlist_id"],
                    "title": row["title"] or row["playlist_id"],
                    "removed": row["membership_state"] == "retained_unavailable",
                }
            )
    return links_by_video


def _add_video_playlist_links(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
) -> None:
    video_ids = sorted({item.get("video_id") for item in items if item.get("video_id")})
    links_by_video = _playlist_links_by_video(conn, video_ids)
    for item in items:
        item["playlist_links"] = links_by_video.get(
            item.get("video_id") or "",
            item.get("playlist_links", []),
        )


def _add_omni_video_links(conn: sqlite3.Connection, results: list[dict[str, Any]]) -> None:
    _add_video_playlist_links(
        conn,
        [result["item"] for result in results if result["kind"] == "video"],
    )


def _hydrate_video_identity(item: dict[str, Any], playlist_id: str = "") -> None:
    video_id = item.get("video_id") or ""
    item["url"] = youtube_video_url(video_id, playlist_id)
    item["metadata_channel_reference"] = preferred_youtube_channel_reference(
        item.get("metadata_channel_id") or "",
        item.get("metadata_channel_aliases") or "",
    )
    item["metadata_channel_url"] = preferred_youtube_channel_url(
        item.get("metadata_channel_id") or "",
        item.get("metadata_channel_aliases") or "",
    )
    item["watch_dates"] = [
        value for value in (item.pop("watch_dates_text", "") or "").split("|") if value
    ]
    if dates := item.pop("listen_dates_text", None):
        item["listen_dates"] = dates.split("|")


def _watch_calendar_date(value: str | None, zone: ZoneInfo) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return (parsed.astimezone(zone) if parsed.tzinfo else parsed).date().isoformat()
    except ValueError:
        return None


def _watch_timeline_range(
    conn: sqlite3.Connection, events: Sequence[Mapping[str, Any]], zone: ZoneInfo,
) -> dict[str, str] | None:
    first_day, first_exact = conn.execute("""
        SELECT (SELECT MIN(watch_date) FROM history_events WHERE watch_date > ''),
               (SELECT MIN(watched_at) FROM history_events WHERE watched_at > '')
    """).fetchone()
    first_provider_exact = min((row["watched_at"] for row in events if row["watched_at"]), default=None)
    first_provider_day = min((row["watch_date"] for row in events if row["watch_date"]), default=None)
    today = datetime.now(zone).date().isoformat()
    first = min(filter(None, (first_day, _watch_calendar_date(first_exact, zone),
                              _watch_calendar_date(first_provider_exact, zone), first_provider_day)), default=None)
    return {"start": f"{first[:4]}-01-01", "end": today} if first and first <= today else None


def _watch_dates_sql(conn: sqlite3.Connection, zone: ZoneInfo | None) -> str:
    day = "substr(watched_at, 1, 10)"
    if zone is not None:
        conn.create_function("omni_watch_day", 1, lambda value: _watch_calendar_date(value, zone), deterministic=True)
        day = "omni_watch_day(watched_at)"
    return f"GROUP_CONCAT(COALESCE(NULLIF(watch_date, ''), {day}), '|')"


def _hydrate_omni_videos(
    conn: sqlite3.Connection, results: list[dict[str, Any]], *, history_table: str = "main.history_events",
    watch_zone: ZoneInfo | None = None,
) -> None:
    video_ids = sorted(
        {
            result["item"].get("video_id")
            for result in results
            if result["kind"] == "video" and result["item"].get("video_id")
        }
    )
    if not video_ids:
        return
    placeholders = ",".join("?" for _ in video_ids)
    rows = conn.execute(
        f"""
        WITH playlist_choice AS (
          SELECT pi.*,
                 p.title AS playlist_title,
                 ROW_NUMBER() OVER (
                   PARTITION BY pi.video_id
                   ORDER BY CASE WHEN pi.membership_state = 'current' THEN 0 ELSE 1 END,
                            p.title COLLATE NOCASE,
                            pi.position
                 ) AS choice_rank
          FROM playlist_items pi
          JOIN playlists p ON p.playlist_id = pi.playlist_id
          WHERE pi.video_id IN ({placeholders})
        ),
        history_stats AS (
          SELECT video_id,
                 {WATCH_SUMMARY_SQL},
                 {_watch_dates_sql(conn, watch_zone)} AS watch_dates,
                 MAX(watch_resume_seconds) AS watch_resume_seconds
          FROM {history_table}
          WHERE video_id IN ({placeholders})
          GROUP BY video_id
        )
        SELECT COALESCE(pc.playlist_id, '') AS playlist_id,
               COALESCE(pc.position, 0) AS position,
               COALESCE(pc.membership_state, '') AS membership_state,
               COALESCE(pc.unavailable_kind, '') AS unavailable_kind,
               COALESCE(pc.source_quality, '') AS source_quality,
               COALESCE(pc.match_type, '') AS match_type,
               COALESCE(pc.match_confidence, '') AS match_confidence,
               pc.added_at,
               COALESCE(pc.playlist_title, '') AS playlist_title,
               v.video_id,
               v.title,
               COALESCE(v.channel_id, '') AS channel_id,
               COALESCE(ch.title, '') AS channel,
               v.duration_text,
               v.is_playable,
               v.availability,
               v.title AS metadata_title,
               v.description AS metadata_description,
               v.note,
               COALESCE(v.channel_id, '') AS metadata_channel_id,
               COALESCE(ch.title, '') AS metadata_channel,
               COALESCE(ch.aliases, '') AS metadata_channel_aliases,
               v.duration_text AS metadata_duration,
               v.upload_date AS metadata_upload_date,
               v.uploader_category,
               v.video_type,
               {display_broadcast_status_sql()} AS broadcast_status,
               v.broadcast_started_at,
               v.broadcast_ended_at,
               v.broadcast_status_checked_at,
               v.movie_rating,
               v.movie_release_date,
               v.movie_offer,
               v.max_video_height,
               v.spatial_format,
               v.stereo_layout,
               v.dynamic_range,
               v.license,
               v.location_name,
               v.content_check_required,
               v.content_check_reason,
               v.ai_disclosure,
               v.ai_disclosure_text,
               v.auto_dubbed,
               v.thumbnail_path AS metadata_thumbnail_path,
               COALESCE(ch.thumbnail_path, '') AS metadata_channel_thumbnail_path,
               v.fetch_status AS metadata_fetch_status,
               v.reaction,
               COALESCE(hs.watch_progress_percent, 0) AS watch_progress_percent,
               COALESCE(hs.watch_resume_seconds, 0) AS watch_resume_seconds,
               COALESCE(hs.watch_count, 0) AS watch_count,
               COALESCE(hs.watch_dates, '') AS watch_dates_text,
               COALESCE(hs.latest_watch_at, '') AS latest_watch_at,
               COALESCE(vr.archivarix_status, '') AS recovered_status,
               vr.archive_capture_at,
               vr.media_available,
               v.updated_at
        FROM videos v
        LEFT JOIN channels ch ON ch.channel_id = v.channel_id
        LEFT JOIN video_recovery vr ON vr.video_id = v.video_id
        LEFT JOIN playlist_choice pc ON pc.video_id = v.video_id AND pc.choice_rank = 1
        LEFT JOIN history_stats hs ON hs.video_id = v.video_id
        WHERE v.video_id IN ({placeholders})
        """,
        [*video_ids, *video_ids, *video_ids],
    ).fetchall()
    hydrated = {row["video_id"]: dict(row) for row in rows}
    for result in results:
        if result["kind"] != "video":
            continue
        video_id = result["item"].get("video_id") or ""
        hydrated_item = hydrated.get(video_id)
        if not hydrated_item:
            continue
        item = dict(hydrated_item)
        item["availability_category"] = _video_availability_category(item)
        if "collection_category" in result["item"]:
            item["collection_category"] = result["item"]["collection_category"]
        _hydrate_video_identity(item, item.get("playlist_id") or "")
        item["playlist_url"] = youtube_playlist_url(item.get("playlist_id") or "")
        item["archive_url"] = wayback_video_url(video_id, item.get("archive_capture_at"))
        item["video_file_url"] = archivarix_media_url(video_id) if item.get("media_available") else ""
        item["match_label"] = playlist_match_type_label(item.get("match_type") or "")
        item["match_note"] = playlist_match_type_note(item.get("match_type") or "")
        result["item"] = item
    attach_annotations(
        conn,
        "video",
        [result["item"] for result in results if result["kind"] == "video"],
    )


def _populate_omni_video_filter_table(
    conn: sqlite3.Connection,
    table_name: str,
    groups: Sequence[Collection[str]],
) -> None:
    conn.execute(f"DROP TABLE IF EXISTS temp.{table_name}")
    conn.execute(
        f"""
        CREATE TEMP TABLE {table_name}(
          filter_index INTEGER NOT NULL,
          video_id TEXT NOT NULL,
          PRIMARY KEY(video_id, filter_index)
        ) WITHOUT ROWID
        """
    )
    conn.executemany(
        f"INSERT INTO temp.{table_name}(filter_index, video_id) VALUES (?, ?)",
        (
            (filter_index, str(video_id))
            for filter_index, video_ids in enumerate(groups)
            for video_id in video_ids
        ),
    )


def _populate_omni_video_facet_table(
    conn: sqlite3.Connection,
    memberships: Mapping[str, Collection[str]],
) -> None:
    conn.execute("DROP TABLE IF EXISTS temp.omni_video_facets")
    conn.execute(
        """
        CREATE TEMP TABLE omni_video_facets(
          plugin_id TEXT NOT NULL,
          video_id TEXT NOT NULL,
          PRIMARY KEY(plugin_id, video_id)
        ) WITHOUT ROWID
        """
    )
    conn.executemany(
        "INSERT INTO temp.omni_video_facets(plugin_id, video_id) VALUES (?, ?)",
        (
            (plugin_id, str(video_id))
            for plugin_id, video_ids in memberships.items()
            for video_id in video_ids
        ),
    )


def _omni_video_sql_data(
    conn: sqlite3.Connection, request: SearchRequest, matches: ProviderMatches, playables: _PlayableMatches,
    *, params: dict[str, Any],
    has_annotation_search_matches: bool, annotation_search_match_sql: str,
    video_search_match_sql: str | None,
) -> dict[str, Any]:
    query, search_fields, sort = request.query, request.fields, request.sort
    video_source, video_channel_id = request.scope.video_source, request.scope.channel_id
    history_table = playables.history_table
    latest_listen_dates = playables.latest_listen_dates
    # Allow room for canonical candidates replaced by provider cards.
    candidate_limit = request.page.offset + request.page.limit + len(playables.provider_tracks)
    _populate_omni_video_filter_table(
        conn,
        "omni_video_included_filters",
        matches.included,
    )
    _populate_omni_video_filter_table(
        conn,
        "omni_video_excluded_filters",
        matches.excluded,
    )
    _populate_omni_video_facet_table(conn, matches.facets)

    video_title_match, video_channel_match, video_description_match = _video_text_matches(search_fields)
    video_matches = [video_title_match, video_channel_match, video_description_match]
    exclusion = _text_exclusion(params, *video_matches) + _video_exclusion(params, matches.omitted)
    if query:
        if has_annotation_search_matches:
            video_matches.append(annotation_search_match_sql)
    else:
        video_matches = ["1 = 1"]
    native_text_match = " OR ".join(f"({match})" for match in video_matches) or "0"
    if video_search_match_sql:
        video_matches.append(video_search_match_sql)
    channel_scope_clause = "AND v.channel_id = :video_channel_id" if video_channel_id else ""
    stats_scope_clause = (
        "AND video_id IN (SELECT video_id FROM videos WHERE channel_id = :video_channel_id)"
        if video_channel_id else ""
    )
    sort_date = (
        "COALESCE(NULLIF(metadata_upload_date, ''), updated_at, '')"
        if video_channel_id
        else """COALESCE(
            NULLIF(latest_activity_at, ''),
            NULLIF(added_at, ''), NULLIF(metadata_upload_date, ''), updated_at, ''
        )"""
    )
    video_title_hit = "1" if not query else video_title_match
    video_channel_hit = video_channel_match if query and "channel_names" in search_fields else "0"
    availability_sql = _video_availability_category_sql(
        video_id="video_id",
        availability="availability",
        is_playable="is_playable",
    )
    sql_params = dict(params)
    sql_params.update(
        {
            "partial_min_percent": request.video.partial_min_percent,
            "included_filter_count": len(matches.included),
            "candidate_limit": max(1, int(candidate_limit)),
            "display_timezone": request.display_timezone or "UTC",
            "video_channel_id": video_channel_id,
        }
    )
    conn.create_function(
        "omni_activity_sort_at",
        3,
        lambda video_id, watch_at, zone: _latest_playback_sort_at(watch_at, latest_listen_dates.get(video_id, ""), zone),
        deterministic=True,
    )
    conn.create_function(
        "omni_casefold",
        1,
        lambda value: str(value or "").casefold(),
        deterministic=True,
    )
    candidate_channel_join = (
        "LEFT JOIN channels ch ON ch.channel_id = v.channel_id" if query or params["excluded_terms"] else ""
    )
    video_source_clause = "1"
    if video_source == "liked":
        video_source_clause = "upper(COALESCE(v.reaction, '')) = 'LIKE'"
    elif video_source == "playlist_member":
        video_source_clause = """
            EXISTS (
              SELECT 1
              FROM playlist_items source_pi
              WHERE source_pi.video_id = v.video_id
            )
        """
    conn.execute("DROP TABLE IF EXISTS temp.omni_playlist_stats")
    conn.execute(
        f"""
        CREATE TEMP TABLE omni_playlist_stats AS
        SELECT video_id,
               MIN(COALESCE(added_at, '')) AS added_at,
               COUNT(*) AS playlist_count
        FROM playlist_items
        WHERE video_id IS NOT NULL {stats_scope_clause}
        GROUP BY video_id
        """,
        sql_params,
    )
    conn.execute(
        "CREATE UNIQUE INDEX temp.idx_omni_playlist_stats_id "
        "ON omni_playlist_stats(video_id)"
    )
    conn.execute("DROP TABLE IF EXISTS temp.omni_history_stats")
    conn.execute(
        f"""
        CREATE TEMP TABLE omni_history_stats AS
        SELECT video_id,
               {WATCH_SUMMARY_SQL},
               COALESCE(
                 9223372036854775807 - CAST(
                   substr(
                     MAX(
                       CASE WHEN youtube_ordinal IS NOT NULL THEN
                         {playback_order_sql("COALESCE(watched_at, watch_date, '')")} || char(31) ||
                         printf('%019d', 9223372036854775807 - youtube_ordinal)
                       END
                     ),
                     -19
                   ) AS INTEGER
                 ),
                 0
               ) AS latest_youtube_ordinal
        FROM {history_table}
        WHERE 1 {stats_scope_clause}
        GROUP BY video_id
        """,
        sql_params,
    )
    conn.execute(
        "CREATE UNIQUE INDEX temp.idx_omni_history_stats_id "
        "ON omni_history_stats(video_id)"
    )
    conn.execute("DROP TABLE IF EXISTS temp.omni_video_candidates")
    conn.execute(
        f"""
        CREATE TEMP TABLE omni_video_candidates AS
        WITH candidate_videos AS (
          SELECT v.video_id,
                 v.rowid AS source_order,
                 COALESCE(v.title, '') AS title,
                 COALESCE(v.upload_date, '') AS metadata_upload_date,
                 COALESCE(v.updated_at, '') AS updated_at,
                 COALESCE(v.reaction, '') AS reaction,
                 v.is_playable,
                 COALESCE(v.availability, '') AS availability,
                 COALESCE(v.uploader_category, '') AS uploader_category,
                 COALESCE(v.video_type, '') AS video_type,
                 {display_broadcast_status_sql()} AS broadcast_status,
                 v.ai_disclosure,
                 COALESCE(v.note, '') AS note,
                 CASE WHEN {video_title_hit} THEN 1 ELSE 0 END AS title_hit,
                 CASE WHEN {video_channel_hit} THEN 1 ELSE 0 END AS channel_name_hit,
                 CASE WHEN ({native_text_match}) THEN 1 ELSE 0 END AS native_text_hit,
                 CASE WHEN {video_search_match_sql or '0'} THEN 1 ELSE 0 END AS plugin_search_hit,
                 CASE WHEN {annotation_search_match_sql} THEN 1 ELSE 0 END AS annotation_search_hit
          FROM videos v
          {candidate_channel_join}
          WHERE ({' OR '.join(f'({match})' for match in video_matches) or '0'})
            {exclusion}
            AND ({video_source_clause})
            {channel_scope_clause}
        ),
        enriched AS (
          SELECT candidate.*,
                 COALESCE(ps.added_at, '') AS added_at,
                 COALESCE(ps.playlist_count, 0) AS playlist_count,
                 COALESCE(hs.watch_count, 0) AS watch_count,
                 omni_activity_sort_at(candidate.video_id, COALESCE(hs.latest_watch_at, ''),
                                       :display_timezone) AS latest_activity_at,
                 COALESCE(hs.latest_youtube_ordinal, 0) AS latest_youtube_ordinal,
                 COALESCE(hs.watch_progress_percent, 0) AS watch_progress_percent
          FROM candidate_videos candidate
          LEFT JOIN temp.omni_playlist_stats ps ON ps.video_id = candidate.video_id
          LEFT JOIN temp.omni_history_stats hs ON hs.video_id = candidate.video_id
        ),
        categorized AS (
          SELECT video_id,
                 source_order,
                 title_hit,
                 channel_name_hit,
                 native_text_hit,
                 plugin_search_hit,
                 annotation_search_hit,
                 {availability_sql} AS availability_category,
                 {_video_facet_columns(collection=False)},
                 CASE WHEN COALESCE(playlist_count, 0) > 0
                   THEN 'member' ELSE 'non_member' END AS membership_category,
                 CASE
                   WHEN title_hit = 1 THEN 0
                   WHEN channel_name_hit = 1 THEN 2
                   WHEN annotation_search_hit = 1 THEN 2
                   ELSE 3
                 END AS score,
                 watch_count,
                 CASE WHEN :video_channel_id = '' THEN latest_youtube_ordinal ELSE 0 END AS latest_youtube_ordinal,
                 CASE WHEN :video_channel_id = '' THEN latest_activity_at = ''
                   ELSE ({sort_date}) = '' END AS sort_date_fallback,
                 {sort_date} AS sort_date,
                 omni_casefold(title) AS sort_title
          FROM enriched
        )
        SELECT * FROM categorized
        """,
        sql_params,
    )
    conn.execute(
        "CREATE UNIQUE INDEX temp.idx_omni_video_candidates_id "
        "ON omni_video_candidates(video_id)"
    )

    plugin_match_clauses = []
    if matches.included:
        plugin_match_clauses.append(
            """
            (SELECT COUNT(DISTINCT included.filter_index)
             FROM temp.omni_video_included_filters included
             WHERE included.video_id = candidate.video_id) = :included_filter_count
            """
        )
    if matches.excluded:
        plugin_match_clauses.append(
            """
            NOT EXISTS (
              SELECT 1 FROM temp.omni_video_excluded_filters excluded
              WHERE excluded.video_id = candidate.video_id
            )
            """
        )
    plugin_match_clause = " AND ".join(plugin_match_clauses) or "1"
    native_filter_clause = _video_filter_clause(request.video, sql_params, collection=False)

    count_rows = conn.execute(
        f"""
        SELECT 'meta' AS count_type, availability_category AS category, COUNT(*) AS count
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY availability_category
        UNION ALL
        SELECT 'reaction', reaction_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY reaction_category
        UNION ALL
        SELECT 'completion', completion_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY completion_category
        UNION ALL
        SELECT 'membership', membership_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY membership_category
        UNION ALL
        SELECT 'video_type', video_type_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY video_type_category
        UNION ALL
        SELECT 'broadcast_status', broadcast_status_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause} AND broadcast_status_category <> 'not_applicable'
        GROUP BY broadcast_status_category
        UNION ALL
        SELECT 'ai_disclosure', ai_disclosure_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY ai_disclosure_category
        UNION ALL
        SELECT 'uploader_category', uploader_category_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY uploader_category_category
        UNION ALL
        SELECT 'note', note_presence_category, COUNT(*)
        FROM temp.omni_video_candidates candidate
        WHERE {plugin_match_clause}
        GROUP BY note_presence_category
        """,
        sql_params,
    ).fetchall()
    # SQL supplies only observed buckets. The combined facet pass owns
    # totals and zeroes, including when no native video query ran.
    counts: dict[str, dict[str, int]] = {}
    for row in count_rows:
        counts.setdefault(row["count_type"], {})[row["category"]] = int(row["count"])

    native_total = int(
        conn.execute(
            f"SELECT COUNT(*) FROM temp.omni_video_candidates candidate "
            f"WHERE {native_filter_clause}",
            sql_params,
        ).fetchone()[0]
        or 0
    )
    facet_counts = {}
    for plugin_id in matches.facets:
        facet_params = dict(sql_params)
        facet_params["facet_plugin_id"] = plugin_id
        present = int(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM temp.omni_video_candidates candidate
                WHERE {native_filter_clause}
                  AND EXISTS (
                    SELECT 1 FROM temp.omni_video_facets facet
                    WHERE facet.plugin_id = :facet_plugin_id
                      AND facet.video_id = candidate.video_id
                  )
                """,
                facet_params,
            ).fetchone()[0]
            or 0
        )
        facet_counts[plugin_id] = {
            "present": present,
            "absent": native_total - present,
        }

    filtered_total = int(
        conn.execute(
            f"SELECT COUNT(*) FROM temp.omni_video_candidates candidate "
            f"WHERE {native_filter_clause} AND {plugin_match_clause}",
            sql_params,
        ).fetchone()[0]
        or 0
    )
    order_by = {
        "relevance": "candidate.score, candidate.sort_title, candidate.source_order",
        "title": "candidate.sort_title, candidate.source_order",
        "title_desc": "candidate.sort_title DESC, candidate.source_order",
        "oldest": f"{playback_order_sql('candidate.sort_date')}, candidate.sort_title, candidate.source_order",
        "most_watched": (
            "candidate.watch_count DESC, candidate.sort_title, candidate.source_order"
        ),
        "type": "candidate.sort_title, candidate.source_order",
        "most_liked": "grouped_like_count DESC, candidate.sort_title, candidate.source_order",
    }.get(
        sort,
        f"candidate.sort_date_fallback, {playback_order_sql('candidate.sort_date')} DESC, "
        "CASE WHEN candidate.latest_youtube_ordinal = 0 THEN 1 ELSE 0 END, "
        "candidate.latest_youtube_ordinal, candidate.sort_title, candidate.source_order",
    )
    grouped_like_sql = (
        "COALESCE((SELECT match.like_count FROM temp.omni_video_search_matches match "
        "WHERE match.video_id = candidate.video_id), -1)"
        if sort == "most_liked" and video_search_match_sql
        else "-1"
    )
    rows = conn.execute(
        f"""
        SELECT candidate.*, {grouped_like_sql} AS grouped_like_count
        FROM temp.omni_video_candidates candidate
        WHERE {native_filter_clause} AND {plugin_match_clause}
        ORDER BY {order_by}
        LIMIT :candidate_limit
        """,
        sql_params,
    ).fetchall()
    results = []
    for row in rows:
        item = {
            "video_id": row["video_id"],
            "availability_category": row["availability_category"],
            "collection_category": row["availability_category"],
        }
        title_hit = bool(row["title_hit"])
        plugin_search_hit = bool(row["plugin_search_hit"])
        annotation_search_hit = bool(row["annotation_search_hit"])
        result = {
            "kind": "video",
            "metaCategory": row["availability_category"],
            "notePresence": row["note_presence_category"],
            "score": int(row["score"]),
            "matchedDescription": (
                not title_hit and not row["channel_name_hit"] and not annotation_search_hit
                and (bool(row["native_text_hit"]) if video_channel_id else not plugin_search_hit)
            ),
            "item": item,
            "_title": row["sort_title"],
            "_sort_date": row["sort_date"],
            "_sort_date_fallback": bool(row["sort_date_fallback"]),
            "_watch_count": int(row["watch_count"] or 0),
            "_like_count": row["grouped_like_count"],
            "_history_ordinal": int(row["latest_youtube_ordinal"] or 0),
            "_feed_ordinal": 0,
        }
        result["pluginSearchMatch"] = plugin_search_hit and not video_channel_id
        result["pluginSearchMatches"] = sorted(
            plugin_id
            for plugin_id, video_ids in matches.matches.items()
            if not video_channel_id and item["video_id"] in video_ids
        )
        result["_sql_video_candidate"] = True
        results.append(result)
    return {
        "results": results,
        "video_ids": {
            row[0]
            for row in conn.execute(
                "SELECT video_id FROM temp.omni_video_candidates"
            )
        },
        "filtered_total": filtered_total,
        "filtered_video_ids": {
            row[0] for row in conn.execute(
                f"SELECT video_id FROM temp.omni_video_candidates candidate "
                f"WHERE {native_filter_clause} AND {plugin_match_clause}", sql_params,
            )
        } if playables.need_filtered_ids else set(),
        "counts": counts,
        "facet_counts": facet_counts,
    }


def omni_search_data(
    conn: sqlite3.Connection,
    query: str,
    *,
    search_fields: set[str] | None = None,
    result_kinds: set[str] | None = None,
    playlist_group_key: str = "",
    playlist_id_filter: Collection[str] | None = None,
    channel_group_key: str = "",
    channel_id_filter: Collection[str] | None = None,
    video_channel_id: str = "",
    video_source: str = "",
    channel_source: str = "",
    video_meta_filters: set[str] | None = None,
    video_reaction_filters: set[str] | None = None,
    video_completion_filters: set[str] | None = None,
    video_partial_min_percent: int = 1,
    video_playlist_membership_filters: set[str] | None = None,
    video_type_filters: set[str] | None = None,
    video_broadcast_status_filters: set[str] | None = None,
    video_ai_disclosure_filters: set[str] | None = None,
    video_uploader_category_filters: set[str] | None = None,
    video_id_filters: Sequence[Collection[str]] = (),
    video_id_exclusion_filters: Sequence[Collection[str]] = (),
    video_facet_memberships: Mapping[str, Collection[str]] | None = None,
    video_search_match_ids: Collection[str] = (),
    video_search_match_memberships: Mapping[str, Collection[str]] | None = None,
    video_projections: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    clip_id_filters: Sequence[Collection[str]] = (),
    clip_id_exclusion_filters: Sequence[Collection[str]] = (),
    clip_facet_memberships: Mapping[str, Collection[str]] | None = None,
    clip_search_match_ids: Collection[str] = (),
    clip_search_match_memberships: Mapping[str, Collection[str]] | None = None,
    channel_subscription_filters: set[str] | None = None,
    channel_notification_filters: set[str] | None = None,
    channel_status_filters: set[str] | None = None,
    clip_ownership_filters: set[str] | None = None,
    video_note_filters: set[str] | None = None,
    clip_note_filters: set[str] | None = None,
    playlist_note_filters: set[str] | None = None,
    channel_note_filters: set[str] | None = None,
    playlist_meta_filters: set[str] | None = None,
    playlist_ownership_filters: set[str] | None = None,
    sort: str | None = None,
    limit: int = 100,
    offset: int = 0,
    display_timezone: str = "UTC",
    plugin_result_descriptors: Sequence[Mapping[str, Any]] = (),
    grouped_match_plugins: Collection[str] | None = None,
    plugin_history_events: list[dict[str, Any]] | None = None,
    excluded_history_plugins: Collection[str] = (),
) -> dict[str, Any]:
    """Keep the keyword API for Python callers; HTTP builds the same request directly."""
    request = SearchRequest(
        query=query, fields=search_fields, sort=sort, display_timezone=display_timezone,
        page=SearchPage(max(1, min(int(limit), 5000)), max(0, int(offset))),
        scope=SearchScope(
            kinds=result_kinds, playlist_group=playlist_group_key, channel_group=channel_group_key,
            channel_id=video_channel_id, video_source=video_source, channel_source=channel_source,
        ),
        video=VideoFilters(
            availability=video_meta_filters, reaction=video_reaction_filters, completion=video_completion_filters,
            partial_min_percent=video_partial_min_percent, membership=video_playlist_membership_filters,
            video_type=video_type_filters, broadcast_status=video_broadcast_status_filters,
            ai_disclosure=video_ai_disclosure_filters, uploader_category=video_uploader_category_filters,
            notes=video_note_filters,
        ),
        entities=EntityFilters(
            channel_subscription=channel_subscription_filters, channel_notification=channel_notification_filters,
            channel_status=channel_status_filters, channel_notes=channel_note_filters,
            clip_ownership=clip_ownership_filters, clip_notes=clip_note_filters,
            playlist_meta=playlist_meta_filters, playlist_ownership=playlist_ownership_filters,
            playlist_notes=playlist_note_filters,
        ),
    )
    evidence = SearchEvidence(
        videos=ProviderMatches(
            video_id_filters, video_id_exclusion_filters, video_facet_memberships or {},
            video_search_match_ids, video_search_match_memberships or {},
        ),
        clips=ProviderMatches(
            clip_id_filters, clip_id_exclusion_filters, clip_facet_memberships or {},
            clip_search_match_ids, clip_search_match_memberships or {},
        ),
        playlist_ids=playlist_id_filter, channel_ids=channel_id_filter, projections=video_projections or {},
        descriptors=plugin_result_descriptors, grouped_plugins=grouped_match_plugins,
        history=plugin_history_events, excluded_history=excluded_history_plugins,
    )
    return search_omni(conn, request, evidence)


def _normalize_search(request: SearchRequest, categories: Collection[str]) -> SearchRequest:
    scope = request.scope
    query = request.query.strip()
    kinds = {"video"} if scope.channel_id else _selected(scope.kinds, OMNI_SEARCH_KIND_ORDER)
    fields = _selected(request.fields, OMNI_SEARCH_FIELDS)
    if request.fields is None and scope.channel_id:
        fields.discard("channel_names")
    default = "relevance" if query and not scope.channel_id else "newest"
    allowed_sorts = CHANNEL_SEARCH_SORTS if kinds == {"channel"} else SEARCH_SORTS
    sort = request.sort if request.sort in allowed_sorts else default
    entities = request.entities
    return replace(
        request, query=query, fields=fields, sort=sort,
        scope=replace(
            scope, kinds=kinds, playlist_group=scope.playlist_group.strip(), channel_group=scope.channel_group.strip(),
            video_source=scope.video_source if scope.video_source in {"playlist_member", "liked"} else "",
            channel_source=scope.channel_source if scope.channel_source in {"subscribed", "terminated"} else "",
        ),
        video=_video_filters(request.video, collection=False, categories=categories),
        entities=EntityFilters(
            channel_subscription=_selected(entities.channel_subscription, OMNI_SEARCH_CHANNEL_SUBSCRIPTION_FILTERS),
            channel_notification=_selected(entities.channel_notification, OMNI_SEARCH_CHANNEL_NOTIFICATION_FILTERS),
            channel_status=_selected(entities.channel_status, OMNI_SEARCH_CHANNEL_STATUS_FILTERS),
            playlist_meta=_selected(entities.playlist_meta, OMNI_SEARCH_META_FILTERS["playlist"]),
            playlist_ownership=_selected(entities.playlist_ownership, OMNI_SEARCH_PLAYLIST_OWNERSHIP_FILTERS),
            clip_ownership=_selected(entities.clip_ownership, OMNI_SEARCH_CLIP_OWNERSHIP_FILTERS),
            clip_notes=_selected(entities.clip_notes, OMNI_SEARCH_NOTE_FILTERS),
            playlist_notes=_selected(entities.playlist_notes, OMNI_SEARCH_NOTE_FILTERS),
            channel_notes=_selected(entities.channel_notes, OMNI_SEARCH_NOTE_FILTERS),
        ),
    )


@dataclass(slots=True)
class _PlayableMatches:
    """Request-local indexes for grouping before the SQL limit and final page hydration."""

    history_table: str
    exclusive_providers: dict[str, dict[str, str]]
    represented_listens: dict[str, str]
    provider_tracks: dict[str, Mapping[str, Any]]
    track_activity: dict[str, list[dict[str, Any]]]
    latest_listen_dates: dict[str, str]
    grouped_matches: dict[str, set[str]]
    grouped_likes: dict[str, int]
    need_filtered_ids: bool


def _prepare_playables(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence,
) -> tuple[SearchEvidence, _PlayableMatches]:
    query = request.query
    video_channel_id = request.scope.channel_id
    grouped_match_plugins = evidence.grouped_plugins
    plugin_result_descriptors = evidence.descriptors
    video_search_match_memberships = {} if video_channel_id else evidence.videos.matches
    video_bound_descriptors = [row for row in plugin_result_descriptors if not row.get("standalone")]
    if query and video_bound_descriptors:
        memberships = {key: set(ids) for key, ids in (video_search_match_memberships or {}).items()}
        for row in video_bound_descriptors:
            memberships.setdefault(row["pluginId"], set()).add(row["video_id"])
        video_search_match_memberships = memberships
    grouped_video_matches: dict[str, set[str]] = {}
    if query:
        for plugin_id, video_ids in (video_search_match_memberships or {}).items():
            if video_channel_id or (grouped_match_plugins and plugin_id in grouped_match_plugins):
                for video_id in video_ids:
                    grouped_video_matches.setdefault(video_id, set()).add(plugin_id)
    grouped_video_likes: dict[str, int] = {}
    if video_channel_id:
        plugin_result_descriptors = ()
        video_bound_descriptors = []
    elif grouped_match_plugins:
        # Only video-bound hits join the canonical video query. Independent results stay separate.
        for row in video_bound_descriptors:
            if row["pluginId"] in grouped_match_plugins and row["like_count"] is not None:
                video_id = row["video_id"]
                grouped_video_likes[video_id] = max(grouped_video_likes.get(video_id, -1), row["like_count"])
        plugin_result_descriptors = [
            row for row in plugin_result_descriptors if row.get("standalone") or row["pluginId"] not in grouped_match_plugins
        ]
    history_table = "main.history_events"
    exclusive_providers = {}
    represented_listens = {}
    video_id_exclusion_filters = evidence.videos.excluded
    if evidence.history and "video" in request.scope.kinds:
        history_table, exclusive_providers, represented_listens = prepare_search_history(conn, evidence.history)
        if evidence.excluded_history:
            video_id_exclusion_filters = (*video_id_exclusion_filters, {
                video_id for video_id, provider in exclusive_providers.items()
                if provider["id"] in evidence.excluded_history
            })
    provider_tracks = {
        descriptor["video_id"]: descriptor for descriptor in plugin_result_descriptors
        if descriptor.get("play_count") and descriptor["video_id"] in exclusive_providers
        and exclusive_providers[descriptor["video_id"]]["id"] == descriptor["pluginId"]
    }
    # Dated listens must participate in the SQL sort before it limits video candidates.
    track_activity: dict[str, list[dict[str, Any]]] = defaultdict(list)
    latest_listen_dates: dict[str, str] = {}
    if grouped_match_plugins is not None:
        for descriptor in plugin_result_descriptors:
            video_id = descriptor["video_id"]
            if video_id and video_id not in exclusive_providers and (play_count := descriptor.get("play_count")):
                latest_at = descriptor["newest_at"]
                track_activity[video_id].append({
                    "pluginId": descriptor["pluginId"], "latest_at": latest_at, "count": play_count,
                })
                if latest_at:
                    latest_listen_dates[video_id] = max(
                        latest_listen_dates.get(video_id, ""), latest_at, key=playback_order_key,
                    )
    matches = replace(
        evidence.videos, matches=video_search_match_memberships,
        match_ids=() if video_channel_id else evidence.videos.match_ids, excluded=video_id_exclusion_filters,
    )
    need_filtered_ids = bool(
        video_bound_descriptors or provider_tracks or track_activity
        or (grouped_match_plugins and grouped_video_matches)
        or (represented_listens and plugin_result_descriptors)
    )
    return replace(evidence, videos=matches, descriptors=plugin_result_descriptors), _PlayableMatches(
        history_table, exclusive_providers, represented_listens, provider_tracks, track_activity,
        latest_listen_dates, grouped_video_matches, grouped_video_likes, need_filtered_ids,
    )


def _match_sets(matches: ProviderMatches) -> ProviderMatches:
    by_plugin = {str(key): frozenset(ids) for key, ids in matches.matches.items()}
    return ProviderMatches(
        included=tuple(frozenset(ids) for ids in matches.included),
        excluded=tuple(frozenset(ids) for ids in matches.excluded),
        facets={str(key): frozenset(ids) for key, ids in matches.facets.items()},
        match_ids=frozenset(matches.match_ids).union(*by_plugin.values()),
        matches=by_plugin, omitted=frozenset(matches.omitted),
    )


def _group_predicates(conn: sqlite3.Connection, evidence: SearchEvidence) -> tuple[str, str]:
    playlist_id_filter, channel_id_filter = evidence.playlist_ids, evidence.channel_ids
    active_playlist_id_filter = (
        None
        if playlist_id_filter is None
        else frozenset(
            playlist_id
            for value in playlist_id_filter
            if (playlist_id := str(value).strip())
        )
    )
    if active_playlist_id_filter is not None:
        conn.execute("DROP TABLE IF EXISTS temp.omni_playlist_group_filter")
        conn.execute(
            """
            CREATE TEMP TABLE omni_playlist_group_filter(
              playlist_id TEXT PRIMARY KEY
            ) WITHOUT ROWID
            """
        )
        conn.executemany(
            "INSERT INTO temp.omni_playlist_group_filter(playlist_id) VALUES (?)",
            ((playlist_id,) for playlist_id in active_playlist_id_filter),
        )
    playlist_group_filter_sql = (
        """
        EXISTS (
          SELECT 1
          FROM temp.omni_playlist_group_filter plugin_group
          WHERE plugin_group.playlist_id = p.playlist_id
        )
        """
        if active_playlist_id_filter is not None
        else """
        :playlist_group_key = ''
        OR EXISTS (
          SELECT 1
          FROM group_playlists gp
          WHERE gp.playlist_id = p.playlist_id
            AND (
              gp.group_key = :playlist_group_key
              OR gp.group_key IN (
                SELECT group_key
                FROM groups
                WHERE parent_key = :playlist_group_key
              )
            )
        )
        """
    )
    active_channel_id_filter = (
        None
        if channel_id_filter is None
        else frozenset(
            channel_id
            for value in channel_id_filter
            if (channel_id := str(value).strip())
        )
    )
    if active_channel_id_filter is not None:
        conn.execute("DROP TABLE IF EXISTS temp.omni_channel_group_filter")
        conn.execute(
            """
            CREATE TEMP TABLE omni_channel_group_filter(
              channel_id TEXT PRIMARY KEY
            ) WITHOUT ROWID
            """
        )
        conn.executemany(
            "INSERT INTO temp.omni_channel_group_filter(channel_id) VALUES (?)",
            ((channel_id,) for channel_id in active_channel_id_filter),
        )
    channel_group_filter_sql = (
        """
        EXISTS (
          SELECT 1
          FROM temp.omni_channel_group_filter plugin_group
          WHERE plugin_group.channel_id = ch.channel_id
        )
        """
        if active_channel_id_filter is not None
        else ":channel_group_key = ''"
    )
    return playlist_group_filter_sql, channel_group_filter_sql


def _search_match_tables(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence, playables: _PlayableMatches,
) -> tuple[dict[str, set[str]], dict[str, str], str | None, str | None]:
    query = request.query
    annotation_matches = annotation_search_matches(
        conn,
        query,
        search_notes="notes" in request.fields,
        search_tags="tags" in request.fields,
        entity_kinds=request.scope.kinds,
    )
    conn.execute("DROP TABLE IF EXISTS temp.omni_annotation_search_matches")
    conn.execute(
        """
        CREATE TEMP TABLE omni_annotation_search_matches(
          entity_kind TEXT NOT NULL,
          entity_id TEXT NOT NULL,
          PRIMARY KEY(entity_kind, entity_id)
        ) WITHOUT ROWID
        """
    )
    conn.executemany(
        """
        INSERT INTO temp.omni_annotation_search_matches(entity_kind, entity_id)
        VALUES (?, ?)
        """,
        (
            (entity_kind, entity_id)
            for entity_kind, entity_ids in annotation_matches.items()
            for entity_id in entity_ids
        ),
    )
    annotation_match_sql = {
        "video": (
            "EXISTS (SELECT 1 FROM temp.omni_annotation_search_matches annotation "
            "WHERE annotation.entity_kind = 'video' AND annotation.entity_id = v.video_id)"
        ),
        "clip": (
            "EXISTS (SELECT 1 FROM temp.omni_annotation_search_matches annotation "
            "WHERE annotation.entity_kind = 'clip' AND annotation.entity_id = c.clip_id)"
        ),
        "playlist": (
            "EXISTS (SELECT 1 FROM temp.omni_annotation_search_matches annotation "
            "WHERE annotation.entity_kind = 'playlist' AND annotation.entity_id = p.playlist_id)"
        ),
        "channel": (
            "EXISTS (SELECT 1 FROM temp.omni_annotation_search_matches annotation "
            "WHERE annotation.entity_kind = 'channel' AND annotation.entity_id = ch.channel_id)"
        ),
    }
    active_video_search_match_ids = evidence.videos.match_ids
    has_video_search_matches = bool(query and active_video_search_match_ids)
    if has_video_search_matches:
        conn.execute("DROP TABLE IF EXISTS temp.omni_video_search_matches")
        conn.execute(
            """
            CREATE TEMP TABLE omni_video_search_matches(
              video_id TEXT PRIMARY KEY,
              like_count INTEGER
            ) WITHOUT ROWID
            """
        )
        conn.executemany(
            "INSERT INTO temp.omni_video_search_matches(video_id, like_count) VALUES (?, ?)",
            ((video_id, playables.grouped_likes.get(video_id)) for video_id in active_video_search_match_ids),
        )
    video_search_match_sql = (
        "EXISTS (SELECT 1 FROM temp.omni_video_search_matches "
        "WHERE video_id = v.video_id)"
        if has_video_search_matches
        else None
    )
    active_clip_search_match_ids = evidence.clips.match_ids
    has_clip_search_matches = bool(query and active_clip_search_match_ids)
    if has_clip_search_matches:
        conn.execute("DROP TABLE IF EXISTS temp.omni_clip_search_matches")
        conn.execute(
            """
            CREATE TEMP TABLE omni_clip_search_matches(
              clip_id TEXT PRIMARY KEY
            ) WITHOUT ROWID
            """
        )
        conn.executemany(
            "INSERT INTO temp.omni_clip_search_matches(clip_id) VALUES (?)",
            ((clip_id,) for clip_id in active_clip_search_match_ids),
        )
    clip_search_match_sql = (
        "EXISTS (SELECT 1 FROM temp.omni_clip_search_matches "
        "WHERE clip_id = c.clip_id)"
        if has_clip_search_matches
        else None
    )
    return annotation_matches, annotation_match_sql, video_search_match_sql, clip_search_match_sql


def _clip_items(
    conn: sqlite3.Connection, where_sql: str, params: dict[str, Any], *, evidence_sql: str = "",
) -> Iterable[dict[str, Any]]:
    """Share the Clip and its source projection without paging an exact lookup."""
    for row in conn.execute(
        f"""
        SELECT c.*,
               COALESCE(owner.title, c.owner_title) AS resolved_owner_title,
               COALESCE(owner.aliases, '') AS owner_aliases,
               COALESCE(owner.thumbnail_path, c.owner_thumbnail_path) AS resolved_owner_thumbnail_path,
               COALESCE(source.title, '') AS source_video_title,
               COALESCE(source.thumbnail_path, '') AS source_thumbnail_path,
               COALESCE(source.reaction, '') AS reaction,
               COALESCE(source.uploader_category, '') AS uploader_category,
               COALESCE(source.availability, 'unknown') AS source_availability,
               source.is_playable AS source_is_playable,
               COALESCE(source.channel_id, '') AS source_channel_id,
               COALESCE(source_channel.title, '') AS source_channel_title,
               COALESCE(source_channel.aliases, '') AS source_channel_aliases,
               COALESCE(source_channel.thumbnail_path, '') AS source_channel_thumbnail_path
               {evidence_sql}
        FROM clips c
        LEFT JOIN channels owner ON owner.channel_id = c.owner_channel_id
        LEFT JOIN videos source ON source.video_id = c.source_video_id
        LEFT JOIN channels source_channel ON source_channel.channel_id = source.channel_id
        WHERE {where_sql}
        """,
        params,
    ):
        item = dict(row)
        item["video_id"] = item.get("source_video_id") or ""
        item["clipped_at_text"] = clip_age_label(item["clipped_at_text"])
        item["url"] = f"https://www.youtube.com/clip/{urllib.parse.quote(item['clip_id'])}"
        item["owner_channel_reference"] = preferred_youtube_channel_reference(
            item.get("owner_channel_id") or "",
            item.get("owner_aliases") or "",
        )
        item["owner_channel_url"] = preferred_youtube_channel_url(
            item.get("owner_channel_id") or "",
            item.get("owner_aliases") or "",
        )
        source_channel_id = str(item.get("source_channel_id") or "")
        item["source_channel_reference"] = preferred_youtube_channel_reference(
            source_channel_id,
            item.get("source_channel_aliases") or "",
        )
        item["source_channel_url"] = preferred_youtube_channel_url(
            source_channel_id,
            item.get("source_channel_aliases") or "",
        )
        yield item


def _clip_candidates(
    conn: sqlite3.Connection, request: SearchRequest, params: dict[str, Any], clips: ProviderMatches,
    *, has_annotations: bool, annotation_sql: str, clip_search_match_sql: str | None,
) -> Iterable[dict[str, Any]]:
    query = request.query
    clip_title_match = _title_or_id_match(
        ":term", request.fields, "c.title", "c.clip_id", "c.source_video_id",
    )
    clip_channel_match = _search_text_match(
        ":term", "owner.title", "c.owner_title", "owner.aliases",
        "source_channel.title", "source_channel.aliases",
    )
    clip_matches = [clip_title_match]
    if "channel_names" in request.fields:
        clip_matches.append(clip_channel_match)
    exclusion = _text_exclusion(params, *clip_matches)
    if query:
        if clip_search_match_sql:
            clip_matches.append(clip_search_match_sql)
        if has_annotations:
            clip_matches.append(annotation_sql)
    else:
        clip_matches = ["1 = 1"]
    clip_title_hit = "1" if not query else clip_title_match
    where_sql = "(" + " OR ".join(clip_matches) + ")" + exclusion
    evidence_sql = f""",
        CASE WHEN {clip_title_hit} THEN 1 ELSE 0 END AS title_hit,
        CASE WHEN {clip_search_match_sql or '0'} THEN 1 ELSE 0 END AS plugin_search_hit,
        CASE WHEN {annotation_sql} THEN 1 ELSE 0 END AS annotation_search_hit
    """
    for item in _clip_items(conn, where_sql, params, evidence_sql=evidence_sql):
        title_hit = bool(item.pop("title_hit"))
        plugin_search_hit = bool(item.pop("plugin_search_hit"))
        annotation_search_hit = bool(item.pop("annotation_search_hit"))
        result = _omni_result(
            "clip",
            1 if title_hit else 2 if annotation_search_hit else 4,
            item,
            matched_description=False,
        )
        result["pluginSearchMatch"] = plugin_search_hit
        result["pluginSearchMatches"] = sorted(
            plugin_id
            for plugin_id, clip_ids in clips.matches.items()
            if str(item.get("clip_id") or "") in clip_ids
        )
        yield result


def _playlist_candidates(
    conn: sqlite3.Connection, request: SearchRequest, params: dict[str, Any], playlist_group_filter_sql: str,
    *, has_annotations: bool, annotation_sql: str,
) -> Iterable[dict[str, Any]]:
    query = request.query
    playlist_title_match = _title_or_id_match(
        ":term", request.fields, "p.title", "p.playlist_id", "p.owner_channel_id",
    )
    playlist_channel_match = _search_text_match(":term", "owner.title", "owner.aliases")
    playlist_description_match = _search_text_match(":term", "p.description")
    playlist_matches = [playlist_title_match]
    if "channel_names" in request.fields:
        playlist_matches.append(playlist_channel_match)
    if "descriptions" in request.fields:
        playlist_matches.append(playlist_description_match)
    exclusion = _text_exclusion(params, *playlist_matches)
    if query:
        if has_annotations:
            playlist_matches.append(annotation_sql)
    else:
        playlist_matches = ["1 = 1"]
    playlist_title_hit = "1" if not query else playlist_title_match
    playlist_channel_hit = playlist_channel_match if query and "channel_names" in request.fields else "0"
    for row in conn.execute(
        f"""
        WITH {_playlist_unavailable_counts_ctes()}
        SELECT p.*,
               COALESCE(ps.video_count, 0) AS scanned_video_count,
               COALESCE(puc.unavailable_count, 0) AS unavailable_count,
               ps.scanned_at,
               COALESCE(ps.scan_status, '') AS scan_status,
               COALESCE(owner.title, '') AS owner_channel_title,
               COALESCE(owner.aliases, '') AS owner_channel_aliases,
               COALESCE(owner.thumbnail_path, '') AS owner_channel_thumbnail_path,
               COALESCE(owner.status, '') AS owner_channel_status,
               CASE WHEN {playlist_title_hit} THEN 1 ELSE 0 END AS title_hit,
               CASE WHEN {playlist_channel_hit} THEN 1 ELSE 0 END AS channel_name_hit,
               CASE WHEN {annotation_sql} THEN 1 ELSE 0 END AS annotation_search_hit
        FROM playlists p
        LEFT JOIN playlist_scans ps ON ps.playlist_id = p.playlist_id
        LEFT JOIN playlist_unavailable_counts puc
          ON puc.playlist_id = p.playlist_id
        LEFT JOIN channels owner ON owner.channel_id = p.owner_channel_id
        WHERE ({' OR '.join(f'({match})' for match in playlist_matches)})
          {exclusion}
          AND ({playlist_group_filter_sql})
        """,
        params,
    ):
        item = dict(row)
        title_hit = bool(item.pop("title_hit"))
        channel_name_hit = bool(item.pop("channel_name_hit"))
        annotation_search_hit = bool(item.pop("annotation_search_hit"))
        item["url"] = youtube_playlist_url(item.get("playlist_id") or "")
        item["owner_channel_reference"] = preferred_youtube_channel_reference(
            item.get("owner_channel_id") or "",
            item.get("owner_channel_aliases") or "",
        )
        item["owner_channel_url"] = preferred_youtube_channel_url(
            item.get("owner_channel_id") or "",
            item.get("owner_channel_aliases") or "",
        )
        yield _omni_result(
            "playlist",
            2 if title_hit else 3 if channel_name_hit or annotation_search_hit else 5,
            item,
            matched_description=not title_hit and not channel_name_hit and not annotation_search_hit,
        )


def _channel_candidates(
    conn: sqlite3.Connection, request: SearchRequest, params: dict[str, Any], channel_group_filter_sql: str,
    *, has_annotations: bool, annotation_sql: str,
) -> Iterable[dict[str, Any]]:
    query = request.query
    channel_id_match = _search_text_match(":term", identifiers=("ch.channel_id",))
    channel_name_match = _search_text_match(":term", "ch.title", "ch.aliases")
    channel_description_match = _search_text_match(":term", "ch.description", "ch.status_reason")
    channel_matches = []
    if "ids" in request.fields:
        channel_matches.append(channel_id_match)
    if "channel_names" in request.fields:
        channel_matches.append(channel_name_match)
    if "descriptions" in request.fields:
        channel_matches.append(channel_description_match)
    exclusion = _text_exclusion(params, *channel_matches)
    if query:
        if has_annotations:
            channel_matches.append(annotation_sql)
    else:
        channel_matches = ["1 = 1"]
    channel_id_hit = (
        "1" if not query else (channel_id_match if "ids" in request.fields else "0")
    )
    channel_name_hit = channel_name_match if query and "channel_names" in request.fields else "0"
    for row in conn.execute(
        f"""
        SELECT ch.*,
               CASE WHEN {channel_id_hit} OR {channel_name_hit} THEN 1 ELSE 0 END AS name_or_id_hit,
               CASE WHEN {annotation_sql} THEN 1 ELSE 0 END AS annotation_search_hit
        FROM channels ch
        WHERE ({' OR '.join(f'({match})' for match in channel_matches)})
          {exclusion}
          AND ({channel_group_filter_sql})
          AND (
            :channel_source = ''
            OR (:channel_source = 'subscribed' AND ch.subscribed = 1)
            OR (
              :channel_source = 'terminated'
              AND lower(COALESCE(ch.status, '')) IN ('terminated', 'deleted')
            )
          )
        """,
        params,
    ):
        item = dict(row)
        name_or_id_hit = bool(item.pop("name_or_id_hit"))
        annotation_search_hit = bool(item.pop("annotation_search_hit"))
        item["preferred_reference"] = preferred_youtube_channel_reference(
            item.get("channel_id") or "",
            item.get("aliases") or "",
        )
        item["url"] = preferred_youtube_channel_url(
            item.get("channel_id") or "",
            item.get("aliases") or "",
        )
        yield _omni_result(
            "channel",
            1 if name_or_id_hit else 2 if annotation_search_hit else 4,
            item,
            matched_description=not name_or_id_hit and not annotation_search_hit,
        )


def _projected_candidates(
    request: SearchRequest, evidence: SearchEvidence, playables: _PlayableMatches,
    library_video_ids: Collection[str],
) -> Iterable[dict[str, Any]]:
    query = request.query
    active_video_projections = {
        str(plugin_id): {
            str(video_id): projection
            for video_id, projection in projections.items()
            if isinstance(projection, Mapping)
        }
        for plugin_id, projections in evidence.projections.items()
        if isinstance(projections, Mapping)
    }
    projected_items: dict[str, dict[str, Any]] = {}
    for plugin_id, projections in active_video_projections.items():
        search_matches = evidence.videos.matches.get(
            plugin_id,
            frozenset(),
        )
        for video_id, projection in projections.items():
            if (
                not video_id
                or video_id in library_video_ids
                or (query and video_id not in search_matches)
            ):
                continue
            item = projected_items.get(video_id)
            if item is None:
                item = projected_video_data(projection)
                item["projection_plugin_ids"] = []
                projected_items[video_id] = item
            if not item["metadata_title"] and projection.get("title"):
                title = str(projection["title"]).strip()
                item["title"] = title
                item["metadata_title"] = title
            item["projection_plugin_ids"].append(plugin_id)
    for video_id, item in projected_items.items():
        matching_plugin_ids = sorted(
            plugin_id
            for plugin_id, video_ids in evidence.videos.matches.items()
            if video_id in video_ids
        )
        item["projection_plugin_ids"] = sorted(
            set(item["projection_plugin_ids"])
        )
        result = _omni_result(
            "video",
            3 if query else 0,
            item,
            matched_description=False,
            display_timezone=request.display_timezone,
            latest_listen_at=playables.latest_listen_dates.get(video_id, ""),
        )
        result["pluginSearchMatch"] = bool(query and matching_plugin_ids)
        result["pluginSearchMatches"] = matching_plugin_ids
        yield result


def _hidden_slot_candidates(
    conn: sqlite3.Connection, params: dict[str, Any], search_titles: bool,
) -> Iterable[dict[str, Any]]:
    match = "ytl_contains('Unavailable video', :term)"
    for row in conn.execute(
        f"""
        SELECT pi.playlist_id,
               pi.position,
               pi.membership_state,
               pi.unavailable_kind,
               pi.source_quality,
               pi.match_type,
               pi.match_confidence,
               pi.added_at,
               pi.updated_at,
               p.title AS playlist_title
        FROM playlist_items pi
        JOIN playlists p ON p.playlist_id = pi.playlist_id
        WHERE pi.video_id IS NULL
          AND {match} {_text_exclusion(params, match) if search_titles else ""}
        """,
        params,
    ):
        item = dict(row)
        item.update(
            {
                "video_id": "",
                "title": "Unavailable video",
                "metadata_title": "Unavailable video",
                "metadata_description": "",
                "metadata_thumbnail_path": "",
                "metadata_channel_thumbnail_path": "",
                "metadata_channel": "",
                "metadata_channel_id": "",
                "metadata_duration": "",
                "reaction": "",
                "is_playable": 0,
                "availability": item.get("unavailable_kind") or "unavailable",
                "playlist_count": 1,
                "watch_count": 0,
                "watch_dates": [],
                "collection_category": "unavailable",
                "availability_category": "unavailable",
                "playlist_url": youtube_playlist_url(item.get("playlist_id") or ""),
                "playlist_links": [
                    {
                        "playlist_id": item.get("playlist_id") or "",
                        "title": item.get("playlist_title") or item.get("playlist_id") or "",
                        "removed": False,
                    }
                ],
            }
        )
        item["match_label"] = playlist_match_type_label(item.get("match_type") or "")
        item["match_note"] = playlist_match_type_note(item.get("match_type") or "")
        yield _omni_result("video", 0, item, matched_description=False)


def _select_omni_candidates(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence,
    playables: _PlayableMatches, excluded: Sequence[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    query, active_search_fields, active_result_kinds = request.query, request.fields, request.scope.kinds
    video_channel_id = request.scope.channel_id
    video_source = request.scope.video_source
    params = {
        "term": query.casefold(),
        "excluded_terms": _excluded_terms(excluded),
        "playlist_group_key": request.scope.playlist_group,
        "channel_group_key": request.scope.channel_group,
        "video_source": video_source,
        "channel_source": request.scope.channel_source,
    }
    playlist_group_filter_sql, channel_group_filter_sql = _group_predicates(conn, evidence)
    annotation_matches, annotation_match_sql, video_search_match_sql, clip_search_match_sql = _search_match_tables(
        conn, request, evidence, playables,
    )
    search_titles = "titles" in active_search_fields
    search_ids = "ids" in active_search_fields
    search_channel_names = "channel_names" in active_search_fields
    search_descriptions = "descriptions" in active_search_fields
    results: list[dict[str, Any]] = []
    video_sql_data: dict[str, Any] = {
        "filtered_total": 0,
        "counts": {},
        "facet_counts": {},
    }

    if "clip" in active_result_kinds and (
        not query
        or search_titles
        or search_ids
        or search_channel_names
        or clip_search_match_sql
        or bool(annotation_matches.get("clip"))
    ):
        results.extend(_clip_candidates(
            conn, request, params, evidence.clips,
            has_annotations=bool(annotation_matches.get("clip")), annotation_sql=annotation_match_sql["clip"],
            clip_search_match_sql=clip_search_match_sql,
        ))

    if "playlist" in active_result_kinds and (
        not query or search_titles or search_ids or search_channel_names
        or search_descriptions or bool(annotation_matches.get("playlist"))
    ):
        results.extend(_playlist_candidates(
            conn, request, params, playlist_group_filter_sql,
            has_annotations=bool(annotation_matches.get("playlist")), annotation_sql=annotation_match_sql["playlist"],
        ))

    if "channel" in active_result_kinds and (
        not query or search_ids or search_channel_names or search_descriptions or bool(annotation_matches.get("channel"))
    ):
        results.extend(_channel_candidates(
            conn, request, params, channel_group_filter_sql,
            has_annotations=bool(annotation_matches.get("channel")), annotation_sql=annotation_match_sql["channel"],
        ))

    if (
        "video" in active_result_kinds
        and (
            not query
            or search_titles
            or search_ids
            or search_channel_names
            or search_descriptions
            or video_search_match_sql
            or bool(annotation_matches.get("video"))
        )
    ):
        video_sql_data = _omni_video_sql_data(
            conn, request, evidence.videos, playables, params=params,
            has_annotation_search_matches=bool(annotation_matches.get("video")),
            annotation_search_match_sql=annotation_match_sql["video"],
            video_search_match_sql=video_search_match_sql,
        )
        results.extend(video_sql_data["results"])

    if "video" in active_result_kinds and video_source == "" and not video_channel_id:
        results.extend(_projected_candidates(request, evidence, playables, video_sql_data.get("video_ids", ())))

    if (
        "video" in active_result_kinds
        and not video_channel_id
        and video_source != "liked"
        and (not query or search_titles)
    ):
        results.extend(_hidden_slot_candidates(conn, params, search_titles))
    return results, video_sql_data


def _filter_omni_candidates(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence,
    results: list[dict[str, Any]], video_sql_data: dict[str, Any], known_uploader_categories: Collection[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Native SQL videos arrive prefiltered. Apply the same selections to supplements."""
    video, entities = request.video, request.entities
    _assign_omni_meta_categories(conn, results)
    meta_counts = _empty_meta_counts()
    reaction_counts = _empty_facet(*OMNI_SEARCH_REACTION_FILTERS)
    video_type_counts = _empty_facet(*OMNI_SEARCH_VIDEO_TYPE_FILTERS)
    broadcast_status_counts = _empty_facet(*OMNI_SEARCH_BROADCAST_STATUS_FILTERS)
    ai_disclosure_counts = _empty_facet(*OMNI_SEARCH_AI_DISCLOSURE_FILTERS)
    completion_counts = _empty_facet(*OMNI_SEARCH_COMPLETION_FILTERS)
    playlist_membership_counts = _empty_facet(*OMNI_SEARCH_PLAYLIST_MEMBERSHIP_FILTERS)
    uploader_category_counts = _empty_facet(NO_UPLOADER_CATEGORY_FILTER, *known_uploader_categories)
    video_facet_counts = {
        plugin_id: {"present": 0, "absent": 0}
        for plugin_id in evidence.videos.facets
    }
    clip_facet_counts = {
        plugin_id: {"present": 0, "absent": 0}
        for plugin_id in evidence.clips.facets
    }
    filtered_results: list[dict[str, Any]] = []

    for result in results:
        kind = result["kind"]
        item = result["item"]
        native_match = False
        plugin_match = True

        if kind == "channel":
            native_match = (
                result["channelSubscription"] in entities.channel_subscription
                and (
                    "channelNotification" not in result
                    or result["channelNotification"] in entities.channel_notification
                )
                and result["channelStatus"] in entities.channel_status
                and result["notePresence"] in entities.channel_notes
            )
        elif kind == "playlist":
            native_match = (
                result["metaCategory"] in entities.playlist_meta
                and result["playlistOwnership"] in entities.playlist_ownership
                and result["notePresence"] in entities.playlist_notes
            )
        elif kind == "clip":
            clip_id = str(item.get("clip_id") or "")
            native_match = (
                result["clipOwnership"] in entities.clip_ownership
                and result["notePresence"] in entities.clip_notes
            )
            for plugin_id, clip_ids in evidence.clips.facets.items():
                if native_match:
                    facet = "present" if clip_id in clip_ids else "absent"
                    clip_facet_counts[plugin_id][facet] += 1
            plugin_match = all(
                clip_id in clip_ids for clip_ids in evidence.clips.included
            ) and all(
                clip_id not in clip_ids
                for clip_ids in evidence.clips.excluded
            )
        else:  # video
            if result.get("_sql_video_candidate"):
                filtered_results.append(result)
                continue
            video_id = str(item.get("video_id") or "")
            video_type_category = _video_type_category(item)
            broadcast_status_category = _video_broadcast_status_category(item)
            ai_disclosure_category = _video_ai_disclosure_category(item)
            reaction_category = _video_reaction_category(item)
            completion_category = _video_completion_filter_category(item, video.partial_min_percent)
            membership_category = _video_playlist_membership_category(item)
            uploader_category = _video_uploader_category(item)
            native_match = (
                video_type_category in video.video_type
                and (
                    broadcast_status_category == "not_applicable"
                    or broadcast_status_category in video.broadcast_status
                )
                and ai_disclosure_category in video.ai_disclosure
                and result["metaCategory"] in video.availability
                and reaction_category in video.reaction
                and completion_category in video.completion
                and membership_category in video.membership
                and uploader_category in video.uploader_category
                and result["notePresence"] in video.notes
            )
            for plugin_id, video_ids in evidence.videos.facets.items():
                if native_match:
                    facet = "present" if video_id in video_ids else "absent"
                    video_facet_counts[plugin_id][facet] += 1
            plugin_match = all(
                video_id in video_ids for video_ids in evidence.videos.included
            ) and all(
                video_id not in video_ids
                for video_ids in evidence.videos.excluded
            )

        if not plugin_match:
            continue

        group = meta_counts[f"{kind}s"]
        group["total"] += 1
        group[result["notePresence"]] += 1
        if kind == "channel":
            group[result["channelSubscription"]] += 1
            if "channelNotification" in result:
                group[result["channelNotification"]] += 1
            group[result["channelStatus"]] += 1
        elif kind == "playlist":
            group[result["metaCategory"]] += 1
            group[result["playlistOwnership"]] += 1
        elif kind == "clip":
            group[result["clipOwnership"]] += 1
        else:  # video
            group[result["metaCategory"]] += 1
            reaction_counts["total"] += 1
            reaction_counts[reaction_category] += 1
            video_type_counts["total"] += 1
            video_type_counts[video_type_category] += 1
            if broadcast_status_category != "not_applicable":
                broadcast_status_counts["total"] += 1
                broadcast_status_counts[broadcast_status_category] += 1
            ai_disclosure_counts["total"] += 1
            ai_disclosure_counts[ai_disclosure_category] += 1
            completion_counts["total"] += 1
            completion_counts[completion_category] += 1
            playlist_membership_counts["total"] += 1
            playlist_membership_counts[membership_category] += 1
            uploader_category_counts["total"] += 1
            uploader_category_counts.setdefault(uploader_category, 0)
            uploader_category_counts[uploader_category] += 1

        if native_match:
            filtered_results.append(result)

    sql_counts = video_sql_data.get("counts") or {}
    for name, target in (
        ("meta", meta_counts["videos"]), ("reaction", reaction_counts), ("video_type", video_type_counts),
        ("broadcast_status", broadcast_status_counts), ("ai_disclosure", ai_disclosure_counts),
        ("completion", completion_counts), ("membership", playlist_membership_counts),
        ("uploader_category", uploader_category_counts),
    ):
        for category, count in sql_counts.get(name, {}).items():
            target[category] = target.get(category, 0) + count
            target["total"] += count
    for category, count in sql_counts.get("note", {}).items():
        meta_counts["videos"][category] += count
    for plugin_id, counts in (video_sql_data.get("facet_counts") or {}).items():
        for category in ("present", "absent"):
            video_facet_counts[plugin_id][category] += counts[category]

    if video_facet_counts:
        meta_counts["videoPlugins"] = video_facet_counts
    if clip_facet_counts:
        meta_counts["clipPlugins"] = clip_facet_counts
    return filtered_results, {
        "metaCounts": meta_counts,
        "reactionCounts": reaction_counts,
        "videoTypeCounts": video_type_counts,
        "broadcastStatusCounts": broadcast_status_counts,
        "aiDisclosureCounts": ai_disclosure_counts,
        "completionCounts": completion_counts,
        "playlistMembershipCounts": playlist_membership_counts,
        "uploaderCategoryCounts": uploader_category_counts,
    }


def _group_omni_page(
    request: SearchRequest, evidence: SearchEvidence, playables: _PlayableMatches,
    filtered_results: list[dict[str, Any]], video_sql_data: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
    """Merge contributions against the full eligible population, then sort and slice once."""
    query, sort = request.query, request.sort
    provider_tracks = playables.provider_tracks
    sql_video_results = []
    other_results = []
    supplemental_video_results = []
    for result in filtered_results:
        if result.pop("_sql_video_candidate", False):
            sql_video_results.append(result)
        elif result["kind"] == "video":
            supplemental_video_results.append(result)
        else:
            other_results.append(result)
    eligible_sql_video_ids = video_sql_data.get("filtered_video_ids") or set()
    merged_tracks = eligible_sql_video_ids.intersection(provider_tracks)
    sql_video_results = [row for row in sql_video_results if row["item"]["video_id"] not in merged_tracks]
    results = [*other_results, *sql_video_results, *supplemental_video_results]
    plugin_counts: dict[str, int] = {}
    eligible_video_ids = eligible_sql_video_ids | {
        result["item"]["video_id"] for result in supplemental_video_results
    }
    if not request.scope.channel_id:
        for video_id in eligible_video_ids.intersection(playables.grouped_matches):
            for plugin_id in playables.grouped_matches[video_id]:
                plugin_counts[plugin_id] = plugin_counts.get(plugin_id, 0) + 1
    merged_video_ids = set()
    for descriptor in evidence.descriptors:
        video_id = descriptor["video_id"]
        if not descriptor.get("standalone") and (
            not query or "video" not in request.scope.kinds or video_id not in eligible_video_ids
        ):
            continue
        plugin_id = descriptor["pluginId"]
        history_id = descriptor.get("history_event_id")
        play_count = descriptor.get("play_count")
        if play_count and video_id in eligible_video_ids and video_id in playables.track_activity:
            plugin_counts[plugin_id] = plugin_counts.get(plugin_id, 0) + 1
            continue
        if not play_count and history_id and video_id in eligible_video_ids and playables.represented_listens.get(video_id) == history_id:
            if video_id not in merged_video_ids:
                plugin_counts[plugin_id] = plugin_counts.get(plugin_id, 0) + 1
                merged_video_ids.add(video_id)
            continue
        plugin_counts[plugin_id] = plugin_counts.get(plugin_id, 0) + 1
        date = descriptor["oldest_at"] if sort == "oldest" else descriptor["newest_at"]
        result = {
            "kind": "plugin", "pluginId": plugin_id, "id": descriptor["id"],
            "item": {"video_id": descriptor["video_id"], "title": descriptor["title"]},
            "score": 2, "matchedDescription": False,
            "_title": descriptor["title"].casefold(), "_sort_date": date,
            "_sort_date_fallback": not bool(date), "_like_count": descriptor["like_count"],
            "_watch_count": play_count or 0, "_history_ordinal": 0, "_feed_ordinal": descriptor.get("feed_ordinal", 0),
        }
        if play_count:
            result["item"]["play_count"] = play_count
            if video_id:
                result["trackSummary"] = {
                    "latest_at": descriptor["newest_at"], "count": play_count, "title": descriptor["title"],
                }
            if descriptor["newest_at"]:
                result["_dated_provider_track"] = True
        if video_id in merged_tracks and provider_tracks[video_id] is descriptor and descriptor["newest_at"]:
            result["kind"] = "video"
            result["_play_summary"] = (descriptor["newest_at"], play_count)
        results.append(result)
    if sort == "most_liked" and playables.grouped_likes:
        for result in results:
            if result["kind"] == "video" and (video_id := result["item"]["video_id"]) in playables.grouped_likes:
                result["_like_count"] = playables.grouped_likes[video_id]
    _sort_omni_results(results, sort)
    materialized_video_count = len(sql_video_results)
    total = (
        len(results)
        - materialized_video_count
        + int(video_sql_data["filtered_total"] or 0)
        - len(merged_tracks)
    )
    offset = request.page.offset_for(total)
    page = results[offset : offset + request.page.limit]
    counts = {
        "videos": int(video_sql_data["filtered_total"] or 0)
        + len(supplemental_video_results) - len(merged_video_ids) - len(merged_tracks),
        "clips": sum(1 for result in results if result["kind"] == "clip"),
        "playlists": sum(1 for result in results if result["kind"] == "playlist"),
        "channels": sum(1 for result in results if result["kind"] == "channel"),
    }
    if plugin_counts:
        counts["plugins"] = plugin_counts
    return page, counts, total, offset


def _hydrate_clips(
    conn: sqlite3.Connection, clips: list[dict[str, Any]], history_table: str,
    *, watch_zone: ZoneInfo | None = None,
) -> None:
    source_ids = {clip["source_video_id"] for clip in clips if clip.get("source_video_id")}
    if source_ids:
        dates = f", {_watch_dates_sql(conn, watch_zone)} AS source_watch_dates" if watch_zone else ""
        source_watches = {
            row["video_id"]: row for row in conn.execute(f"""
                SELECT video_id, COUNT(*) AS source_watch_count,
                       {LATEST_WATCH_SQL} AS source_last_watched_at {dates}
                FROM {history_table}
                WHERE video_id IN (SELECT value FROM json_each(?))
                GROUP BY video_id
            """, (json.dumps(sorted(source_ids)),))
        }
        for clip in clips:
            if summary := source_watches.get(clip.get("source_video_id")):
                clip.update(dict(summary))
    attach_annotations(conn, "clip", clips)


def _hydrate_omni_page(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence,
    playables: _PlayableMatches, page: list[dict[str, Any]], watch_zone: ZoneInfo,
) -> None:
    query, video_channel_id = request.query, request.scope.channel_id
    history_table, plugin_history_events = playables.history_table, evidence.history
    grouped_match_plugins = evidence.grouped_plugins
    _attach_playlist_collaborators(
        conn,
        [result["item"] for result in page if result["kind"] == "playlist"],
    )
    _attach_channel_featured_channels(
        conn,
        [result["item"] for result in page if result["kind"] == "channel"],
    )
    _hydrate_clips(conn, [row["item"] for row in page if row["kind"] == "clip"], history_table)
    for entity_kind in ("playlist", "channel"):
        attach_annotations(
            conn,
            entity_kind,
            [result["item"] for result in page if result["kind"] == entity_kind],
        )
    for result in page:
        video_id = str(result["item"].get("video_id") or "")
        is_track = result.get("trackSummary")
        if result["kind"] == "video" or (is_track and grouped_match_plugins is not None):
            grouped_plugins = playables.grouped_matches.get(video_id, ())
            if grouped_plugins or video_channel_id:
                result["channelMatches"] = {plugin_id: [] for plugin_id in sorted(grouped_plugins)}
                result["pluginSearchMatches"] = [
                    plugin_id for plugin_id in result.get("pluginSearchMatches", ()) if plugin_id not in grouped_plugins
                ]
        if result["kind"] == "video":
            result["pluginFacets"] = {
                plugin_id: video_id in video_ids
                for plugin_id, video_ids in evidence.videos.facets.items()
            }
        elif result["kind"] == "clip":
            clip_id = str(result["item"].get("clip_id") or "")
            result["pluginFacets"] = {
                plugin_id: clip_id in clip_ids
                for plugin_id, clip_ids in evidence.clips.facets.items()
            }
    _hydrate_omni_videos(conn, page, history_table=history_table, watch_zone=watch_zone)
    ungrouped_videos = {}
    date_targets: dict[tuple[str, str], list[str]] = {}
    for row in page:
        item = row["item"]
        if row.pop("_dated_provider_track", False):
            dates = row["watchTimelineDates"] = []
            date_targets[row["pluginId"], item["video_id"]] = dates
            if row["kind"] == "video":
                # The provider represents every native occurrence on this track.
                item.update(is_listen=True, watch_dates=[], listen_dates=dates)
        if row["kind"] != "video":
            continue
        video_id = item["video_id"]
        if activity := playables.track_activity.get(video_id):
            item["track_activity"] = activity
            for summary in activity:
                if summary["latest_at"]:
                    date_targets[summary["pluginId"], video_id] = item.setdefault("listen_dates", [])
        elif grouped_match_plugins is not None and video_id not in playables.provider_tracks:
            ungrouped_videos[video_id] = item
    for kind in OMNI_SEARCH_KIND_ORDER:
        attach_search_hits(
            conn, kind, [row["item"] for row in page if row["kind"] == kind], query, request.fields,
            legacy_video_note=bool(video_channel_id or grouped_match_plugins is not None),
        )
    _add_omni_video_links(conn, page)
    if plugin_history_events:
        videos = [row["item"] for row in page if row["kind"] == "video"]
        tracks = [row for row in page if row["kind"] == "plugin" and row.get("trackSummary")]
        providers = history_video_metadata(
            [*(item.get("video_id", "") for item in videos), *(row["item"]["video_id"] for row in tracks)],
            plugin_history_events, playables.exclusive_providers,
        )
        for item in videos:
            apply_history_metadata(item, providers.get(item.get("video_id")))
        for row in tracks:
            row["trackSummary"].update(providers.get(row["item"]["video_id"], {}))
    other_listens: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in plugin_history_events or ():
        video_id, provider = event["video_id"], event["plugin_id"]
        if provider in evidence.excluded_history:
            continue
        # A description or panel match can have listens without a matching track result.
        dates = date_targets.get((provider, video_id))
        if video_id in ungrouped_videos and event.get("is_listen"):
            other_listens[video_id].append(event)
            dates = ungrouped_videos[video_id].setdefault("listen_dates", [])
        if dates is not None and (date := occurrence_day(event, watch_zone.key)):
            dates.append(date)
    for video_id, listens in other_listens.items():
        item = ungrouped_videos[video_id]
        summaries = listen_summaries(listens)
        if video_id in playables.exclusive_providers:
            # Only a subset of the provider's listens may have native counterparts.
            summary, = summaries
            item.update(is_listen=True, watch_dates=[], watch_count=summary["count"],
                        latest_watch_at=summary["latest_at"])
        else:
            item["track_activity"] = summaries
    for result in page:
        if query and result["kind"] == "video":
            video_id = result["item"].get("video_id")
            if descriptor := playables.provider_tracks.get(video_id):
                result["_trackSearchResult"] = (descriptor["pluginId"], descriptor["id"])
        if summary := result.pop("_play_summary", None):
            result["item"]["latest_watch_at"], result["item"]["watch_count"] = summary
    for result in page:
        result.pop("_title", None)
        result.pop("_sort_date", None)
        result.pop("_sort_date_fallback", None)
        result.pop("_watch_count", None)
        result.pop("_history_ordinal", None)
        result.pop("_feed_ordinal", None)
        result.pop("_like_count", None)


def _exclude_playables(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence,
    excluded: Sequence[str], omitted: set[str],
) -> SearchEvidence:
    """Don't let a track or projection bring back an excluded canonical video."""
    contains = text_matcher()
    matches_id = text_matcher(identifier=True)
    ids = {row["video_id"] for row in evidence.descriptors if row.get("standalone") and row.get("video_id")}
    for projections in evidence.projections.values():
        ids.update(projections)
    if ids:
        params = {"ids": json.dumps(list(ids)), "excluded_terms": _excluded_terms(excluded)}
        blocked = _matches_excluded_text(*_video_text_matches(request.fields))
        omitted.update(row[0] for row in conn.execute(f"""
            SELECT v.video_id FROM videos v LEFT JOIN channels ch ON ch.channel_id = v.channel_id
            WHERE v.video_id IN (SELECT value FROM json_each(:ids)) AND {blocked}
        """, params))
    for projections in evidence.projections.values():
        for video_id, item in projections.items():
            if any(("titles" in request.fields and contains(item.get("title"), term.casefold()))
                   or ("ids" in request.fields and matches_id(video_id, term.casefold())) for term in excluded):
                omitted.add(video_id)
    return replace(
        evidence, videos=replace(evidence.videos, omitted=omitted),
        descriptors=[row for row in evidence.descriptors if row["video_id"] not in omitted],
    )


def search_omni(
    conn: sqlite3.Connection, request: SearchRequest, evidence: SearchEvidence,
) -> dict[str, Any]:
    raw_query = request.query.strip()
    positive, excluded = split_search_query(raw_query)
    categories = _known_uploader_categories(conn)
    request = _normalize_search(request, categories)
    request = replace(request, query=positive)
    omitted = _excluded_annotations(conn, excluded, request.fields, request.scope.kinds)
    omitted["video"].update(evidence.videos.omitted)
    omitted["clip"].update(evidence.clips.omitted)
    if excluded:
        evidence = _exclude_playables(conn, request, evidence, excluded, omitted["video"])
    evidence, playables = _prepare_playables(conn, request, evidence)
    evidence = replace(evidence, videos=_match_sets(evidence.videos), clips=_match_sets(evidence.clips))
    candidates, sql_videos = _select_omni_candidates(conn, request, evidence, playables, excluded)
    if excluded:
        candidates = [row for row in candidates
                      if row["item"].get(row["kind"] + "_id") not in omitted[row["kind"]]]
    eligible, facets = _filter_omni_candidates(conn, request, evidence, candidates, sql_videos, categories)
    page, counts, total, offset = _group_omni_page(request, evidence, playables, eligible, sql_videos)
    zone = ZoneInfo(request.display_timezone or "UTC")
    _hydrate_omni_page(conn, request, evidence, playables, page, zone)
    scope = request.scope
    return {
        "query": raw_query,
        "matchQuery": positive,
        "searchFields": sorted(request.fields),
        "resultKinds": sorted(scope.kinds),
        "playlistGroupKey": scope.playlist_group,
        "channelGroupKey": scope.channel_group,
        "videoSource": scope.video_source,
        "channelSource": scope.channel_source,
        "sort": request.sort,
        "limit": request.page.limit,
        "offset": offset,
        "watchTimelineRange": (
            None if scope.channel_id else _watch_timeline_range(conn, evidence.history or (), zone)
        ),
        **({"sourceVideoTotal": counts["videos"]} if scope.channel_id else {}),
        "total": total,
        "counts": counts,
        **facets,
        "results": page,
    }


def clip_detail_data(
    conn: sqlite3.Connection, clip_id: str, *, display_timezone: str = "UTC",
    playback_for: Callable[[str], tuple[str, dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    item = next(_clip_items(conn, "c.clip_id = :clip_id", {"clip_id": clip_id}), None)
    if item is None:
        return None
    table = "main.history_events"
    playback = {}
    if item.get("source_video_id") and playback_for:
        table, playback = playback_for(item["source_video_id"])
    _hydrate_clips(conn, [item], table, watch_zone=ZoneInfo(display_timezone))
    if dates := item.pop("source_watch_dates", None):
        playback["watch_dates"] = dates.split("|")
    if playback:
        item["source_playback"] = playback
    attach_search_hits(conn, "clip", [item], clip_id, {"ids"})
    item["pluginFacets"] = {}
    return item


HISTORY_SEARCH_FIELDS = {"channel_names", "titles", "descriptions", "ids"}


def _active_history_search_fields(search_fields: set[str] | None) -> set[str]:
    return HISTORY_SEARCH_FIELDS.copy() if search_fields is None else search_fields & HISTORY_SEARCH_FIELDS


def _history_filter_conditions(
    query: str,
    channel_id: str,
    search_fields: set[str] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    conditions: list[str] = []
    params: dict[str, Any] = {}
    normalized_query, excluded = split_search_query(query)
    if normalized_query or excluded:
        active_search_fields = _active_history_search_fields(search_fields)
        search_conditions: list[str] = []
        if active_search_fields & {"titles", "ids"}:
            search_conditions.append(_title_or_id_match(
                ":term", active_search_fields, "COALESCE(NULLIF(v.title, ''), he.provider_title)", "he.video_id",
            ))
        if "channel_names" in active_search_fields:
            search_conditions.append(_search_text_match(
                ":term", "COALESCE(NULLIF(ch.title, ''), he.provider_channel)", "ch.aliases",
            ))
        if "descriptions" in active_search_fields:
            search_conditions.append(_search_text_match(":term", "v.description"))
        if not search_conditions:
            conditions.append("0")
        else:
            clause = f"(:term = '' OR {' OR '.join(search_conditions)})"
            params.update(term=normalized_query.casefold(), excluded_terms=_excluded_terms(excluded))
            conditions.append(clause + _text_exclusion(params, *search_conditions))
    normalized_channel_id = channel_id.strip()
    if normalized_channel_id:
        conditions.append("v.channel_id = :channel_id")
        params["channel_id"] = normalized_channel_id
    return conditions, params


def history_search_data(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 200,
    offset: int = 0,
    channel_id: str = "",
    search_fields: set[str] | None = None,
    plugin_events: list[dict[str, Any]] | None = None,
    display_timezone: str = "UTC",
) -> dict[str, Any]:
    prepare_history(conn, plugin_events or [], display_timezone)
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    conditions, params = _history_filter_conditions(query, channel_id, search_fields)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    ordering = _history_event_order_sql()
    if plugin_events:
        ordering = "he.history_sort_order"
    availability_category_sql = _video_availability_category_sql(
        video_id="he.video_id",
        availability="v.availability",
        is_playable="v.is_playable",
    )
    filtered = conn.execute(
        f"""
        SELECT COUNT(*) AS count
        FROM browser_history_events he
        LEFT JOIN videos v ON v.video_id = he.video_id
        LEFT JOIN channels ch ON ch.channel_id = v.channel_id
        {where}
        """,
        params,
    ).fetchone()["count"]
    rows = [
        dict(row)
        for row in conn.execute(
            f"""
            WITH page_events AS MATERIALIZED (
              SELECT he.event_id, he.video_id
              FROM browser_history_events he
              LEFT JOIN videos v ON v.video_id = he.video_id
              LEFT JOIN channels ch ON ch.channel_id = v.channel_id
              {where}
              ORDER BY {ordering}
              LIMIT :limit OFFSET :offset
            ),
            page_video_ids AS MATERIALIZED (
              SELECT DISTINCT video_id FROM page_events
            ),
            counts AS MATERIALIZED (
              SELECT history.video_id,
                     COUNT(*) FILTER (WHERE NOT history.is_listen) AS watch_count,
                     COUNT(*) FILTER (WHERE history.is_listen) AS listen_count,
                     GROUP_CONCAT(COALESCE(history.watch_date, substr(history.watched_at, 1, 10)), '|')
                        FILTER (WHERE NOT history.is_listen) AS watch_dates,
                     GROUP_CONCAT(history.watch_date, '|') FILTER (WHERE history.is_listen) AS listen_dates
              FROM browser_history_events history
              JOIN page_video_ids page_video ON page_video.video_id = history.video_id
              GROUP BY history.video_id
            )
            SELECT he.event_id AS reconciled_id,
                   COALESCE(he.takeout_history_key, 'youtube') AS history_key,
                   COALESCE(he.youtube_ordinal, 0) AS position,
                   COALESCE(NULLIF(he.provider_action,''),'Watched') AS action,
                   he.plugin_id, he.provider_label, he.provider_url, he.provider_thumbnail_url, he.played_label,
                   he.provider_title, he.provider_channel, he.provider_duration, he.provider_action,
                   v.video_id IS NULL AS metadata_missing,
                   he.video_id,
                   COALESCE(v.title,'') AS title,
                   COALESCE(ch.title,'') AS channel,
                   he.watched_at,
                   he.watch_date,
                   he.source_type,
                   he.match_type,
                   he.time_precision AS time_quality,
                   he.youtube_ordinal,
                   COALESCE(he.takeout_history_key, '') AS takeout_history_key,
                   COALESCE(he.takeout_row_key, '') AS takeout_row_hash,
                   he.imported_at,
                   COALESCE(v.title,'') AS metadata_title,
                   v.description AS metadata_description,
                   COALESCE(v.channel_id, '') AS metadata_channel_id,
                   COALESCE(ch.title,'') AS metadata_channel,
                   COALESCE(ch.aliases, '') AS metadata_channel_aliases,
                   COALESCE(v.duration_text,'') AS metadata_duration,
                   COALESCE(v.upload_date, '') AS metadata_upload_date,
                   v.uploader_category,
                   v.video_type,
                   {display_broadcast_status_sql()} AS broadcast_status,
                   v.broadcast_started_at,
                   v.broadcast_ended_at,
                   v.broadcast_status_checked_at,
                   v.movie_rating,
                   v.movie_release_date,
                   v.movie_offer,
                   v.max_video_height,
                   v.spatial_format,
                   v.stereo_layout,
                   v.dynamic_range,
                   v.license,
                   v.location_name,
                   v.content_check_required,
                   v.content_check_reason,
                   v.ai_disclosure,
                   v.ai_disclosure_text,
                   v.auto_dubbed,
                   v.thumbnail_path AS metadata_thumbnail_path,
                   COALESCE(ch.thumbnail_path, '') AS metadata_channel_thumbnail_path,
                   v.reaction,
                   v.is_playable,
                   v.availability,
                   {availability_category_sql} AS availability_category,
                   COALESCE(vr.archivarix_status, '') AS recovered_status,
                   vr.archive_capture_at,
                   vr.media_available,
                   COALESCE(he.watch_progress_percent, 0) AS watch_progress_percent,
                   COALESCE(he.watch_resume_seconds, 0) AS watch_resume_seconds,
                   he.is_listen,
                   CASE WHEN he.is_listen THEN counts.listen_count ELSE counts.watch_count END AS watch_count,
                   counts.watch_dates AS watch_dates_text,
                   counts.listen_dates AS listen_dates_text,
                   v.fetch_status AS metadata_fetch_status
            FROM page_events page
            JOIN browser_history_events he ON he.event_id = page.event_id
            LEFT JOIN videos v ON v.video_id = he.video_id
            LEFT JOIN channels ch ON ch.channel_id = v.channel_id
            LEFT JOIN video_recovery vr ON vr.video_id = v.video_id
            JOIN counts ON counts.video_id = he.video_id
            ORDER BY {ordering}
            """,
            {**params, "limit": limit, "offset": offset},
        )
    ]
    _add_video_playlist_links(conn, rows)
    attach_annotations(conn, "video", rows)
    for row in rows:
        apply_history_metadata(row)
        _hydrate_video_identity(row)
        row["archive_url"] = wayback_video_url(
            row.get("video_id") or "",
            row.get("archive_capture_at"),
        )
        row["video_file_url"] = (
            archivarix_media_url(row.get("video_id") or "")
            if row.get("media_available")
            else ""
        )
        row["source_label"] = history_source_type_label(row.get("source_type") or "")
        row["time_quality_label"] = history_time_quality_label(row.get("time_quality") or "")
        row["match_label"] = history_match_type_label(row.get("match_type") or "")
        row["time_quality_note"] = history_time_quality_note(row.get("time_quality") or "")
        row["history_badges"] = [
            value
            for value in (row["time_quality_label"],)
            if value
        ]
    positive, _ = split_search_query(query)
    attach_search_hits(conn, "video", rows, positive, _active_history_search_fields(search_fields), history=True)
    totals = dict(
        conn.execute(
            """
            SELECT COUNT(*) AS watch_rows, COUNT(DISTINCT video_id) AS distinct_watch_videos
            FROM browser_history_events
            """
        ).fetchone()
    )
    return {
        "query": query,
        "channel_id": channel_id,
        "search_fields": sorted(_active_history_search_fields(search_fields)),
        "limit": limit,
        "offset": offset,
        "watch": rows,
        "totals": {**totals, "filtered_watch_rows": int(filtered or 0)},
    }


def history_activity_data(
    conn: sqlite3.Connection,
    start_date: str = "",
    end_date: str = "",
    channel_id: str = "",
    query: str = "",
    search_fields: set[str] | None = None,
    plugin_events: list[dict[str, Any]] | None = None,
    display_timezone: str = "UTC",
) -> dict[str, Any]:
    prepare_history(conn, plugin_events or [], display_timezone)
    conditions = ["COALESCE(he.watch_date, substr(he.watched_at, 1, 10)) IS NOT NULL"]
    history_conditions, params = _history_filter_conditions(query, channel_id, search_fields)
    conditions.extend(history_conditions)
    where = " AND ".join(conditions)
    daily_rows = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT COALESCE(he.watch_date, substr(he.watched_at, 1, 10)) AS watch_date,
                   COUNT(*) AS watch_count
            FROM browser_history_events he
            LEFT JOIN videos v ON v.video_id = he.video_id
            LEFT JOIN channels ch ON ch.channel_id = v.channel_id
            WHERE {where}
            GROUP BY COALESCE(he.watch_date, substr(he.watched_at, 1, 10))
            ORDER BY watch_date DESC
            """,
            params,
        )
    ]
    offset = 0
    activity: list[dict[str, Any]] = []
    for row in daily_rows:
        watch_date = row["watch_date"]
        watch_count = int(row["watch_count"] or 0)
        if (not start_date or watch_date >= start_date) and (not end_date or watch_date <= end_date):
            activity.append(
                {
                    "watch_date": watch_date,
                    "watch_count": watch_count,
                    "offset": offset,
                }
            )
        offset += watch_count
    return {
        "start_date": start_date,
        "end_date": end_date,
        "channel_id": channel_id.strip(),
        "query": query.strip(),
        "search_fields": sorted(_active_history_search_fields(search_fields)),
        "activity": activity,
    }
