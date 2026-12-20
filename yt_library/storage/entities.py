"""Persist video and channel observations without owning acquisition or commit."""

from __future__ import annotations

import sqlite3

from ..library.videos import VideoObservation, merge_video
from ..links import reject_clip_id_as_video, youtube_channel_id_from_url
from ..time_utils import utc_now
from . import begin_write


def merge_channel_value(existing: str, incoming: str) -> str:
    return incoming if incoming else existing


def earliest_timestamp(*values: str | None) -> str:
    return min((str(value).strip() for value in values if str(value or "").strip()), default="")


def channel_id_for_write(channel_id: str, url: str) -> str:
    return (channel_id or "").strip() or youtube_channel_id_from_url(url)


def upsert_channel(
    conn: sqlite3.Connection,
    channel_id: str,
    *,
    title: str = "",
    url: str = "",
    description: str = "",
    aliases: str = "",
    thumbnail_url: str = "",
    thumbnail_path: str = "",
    archivarix_channel_id: str = "",
    status: str = "",
    status_reason: str = "",
    replace_aliases: bool = False,
    replace_status: bool = False,
    fetch_status: str = "",
    fetch_error: str = "",
    first_seen_at: str | None = None,
    fetched_at: str | None = None,
    source: str = "",
    updated_at: str | None = None,
) -> str:
    channel_id = channel_id_for_write(channel_id, url)
    if not channel_id:
        return ""
    begin_write(conn)
    now = updated_at or utc_now()
    existing = conn.execute("SELECT * FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
    if existing:
        merged_aliases = aliases if replace_aliases else merge_channel_value(existing["aliases"], aliases)
        merged_status = status if replace_status else existing["status"]
        merged_status_reason = status_reason if replace_status else existing["status_reason"]
        conn.execute(
            """
            UPDATE channels
            SET title = ?,
                description = ?,
                aliases = ?,
                thumbnail_url = ?,
                thumbnail_path = ?,
                archivarix_channel_id = ?,
                status = ?,
                status_reason = ?,
                fetch_status = ?,
                fetch_error = ?,
                first_seen_at = ?,
                fetched_at = ?,
                metadata_source = ?,
                updated_at = ?
            WHERE channel_id = ?
            """,
            (
                merge_channel_value(existing["title"], title),
                merge_channel_value(existing["description"], description),
                merged_aliases,
                merge_channel_value(existing["thumbnail_url"], thumbnail_url),
                merge_channel_value(existing["thumbnail_path"], thumbnail_path),
                merge_channel_value(existing["archivarix_channel_id"], archivarix_channel_id),
                merged_status,
                merged_status_reason,
                merge_channel_value(existing["fetch_status"], fetch_status),
                fetch_error if fetch_status else existing["fetch_error"],
                earliest_timestamp(existing["first_seen_at"], first_seen_at) or None,
                fetched_at or existing["fetched_at"],
                merge_channel_value(existing["metadata_source"], source),
                now,
                channel_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO channels(
              channel_id, title, description, aliases, thumbnail_url, thumbnail_path,
              archivarix_channel_id, status, status_reason, fetch_status, fetch_error,
              first_seen_at, fetched_at, metadata_source, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                channel_id,
                title,
                description,
                aliases,
                thumbnail_url,
                thumbnail_path,
                archivarix_channel_id,
                status,
                status_reason,
                fetch_status,
                fetch_error,
                first_seen_at,
                fetched_at,
                source,
                now,
            ),
        )
    return channel_id


def upsert_video(
    conn: sqlite3.Connection,
    video_id: str,
    *,
    title: str = "",
    description: str = "",
    channel_id: str = "",
    channel_title: str = "",
    channel_url: str = "",
    duration_text: str = "",
    view_count: str = "",
    upload_date: str = "",
    uploader_category: str = "",
    video_type: str = "",
    broadcast_status: str | None = None,
    broadcast_started_at: str | None = None,
    broadcast_ended_at: str | None = None,
    broadcast_status_checked_at: str | None = None,
    movie_rating: str = "",
    movie_release_date: str = "",
    movie_offer: str = "",
    max_video_height: int | None = None,
    spatial_format: str | None = None,
    stereo_layout: str | None = None,
    dynamic_range: str | None = None,
    license: str | None = None,
    location_name: str | None = None,
    content_check_required: bool | int | None = None,
    content_check_reason: str | None = None,
    ai_disclosure: bool | int | None = None,
    ai_disclosure_text: str | None = None,
    auto_dubbed: bool | int | None = None,
    thumbnail_url: str = "",
    thumbnail_path: str = "",
    reaction: str = "",
    is_playable: bool | int | None = None,
    availability: str = "",
    source: str = "",
    fetch_status: str = "",
    fetch_error: str = "",
    fetched_at: str | None = None,
    checked_at: str | None = None,
    updated_at: str | None = None,
) -> str:
    video_id = (video_id or "").strip()
    if not video_id:
        return ""
    reject_clip_id_as_video(video_id)
    begin_write(conn)
    now = updated_at or utc_now()
    channel_id = upsert_channel(
        conn,
        channel_id,
        title=channel_title,
        url=channel_url,
        source=source,
        updated_at=now,
    ) or None
    existing = conn.execute("SELECT * FROM videos WHERE video_id = ?", (video_id,)).fetchone()
    observation = VideoObservation(
        title=title, description=description, channel_id=channel_id,
        duration_text=duration_text, view_count=view_count, upload_date=upload_date,
        uploader_category=uploader_category, video_type=video_type,
        broadcast_status=broadcast_status, broadcast_started_at=broadcast_started_at,
        broadcast_ended_at=broadcast_ended_at, broadcast_status_checked_at=broadcast_status_checked_at,
        movie_rating=movie_rating, movie_release_date=movie_release_date, movie_offer=movie_offer,
        max_video_height=max_video_height, spatial_format=spatial_format, stereo_layout=stereo_layout,
        dynamic_range=dynamic_range, license=license, location_name=location_name,
        content_check_required=content_check_required, content_check_reason=content_check_reason,
        ai_disclosure=ai_disclosure, ai_disclosure_text=ai_disclosure_text, auto_dubbed=auto_dubbed,
        thumbnail_url=thumbnail_url, thumbnail_path=thumbnail_path, reaction=reaction,
        is_playable=is_playable, availability=availability, source=source,
        fetch_status=fetch_status, fetch_error=fetch_error, fetched_at=fetched_at, checked_at=checked_at,
    )
    values = merge_video(video_id, dict(existing) if existing else {}, observation, now)
    # Only the policy's fixed output keys are column names, never source payload keys.
    if existing:
        assignments = ", ".join(f"{key}=:{key}" for key in values)
        statement = f"UPDATE videos SET {assignments} WHERE video_id=:video_id"
    else:
        columns = ", ".join(values)
        placeholders = ", ".join(f":{key}" for key in values)
        statement = f"INSERT INTO videos(video_id, {columns}) VALUES (:video_id, {placeholders})"
    conn.execute(statement, dict(values, video_id=video_id))
    return video_id
