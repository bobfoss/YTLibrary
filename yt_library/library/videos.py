"""Canonical video decisions. No connection, network, clock or library-global state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any

from ..broadcasts import effective_broadcast_status
from .playlists import PLAYLIST_MATCH_TYPE_NOTES


VIDEO_SOURCE_PRIORITY = {
    "": 0,
    "archivarix": 10,
    "takeout": 20,
    "my_activity": 25,
    "youtube_history": 30,
    "playlist": 40,
    "youtube_data_api": 45,
    "youtube": 50,
    "metadata": 50,
}


def video_availability_from_youtube_status(status: str) -> str:
    status = (status or "").strip()
    status_upper = status.upper()
    if status_upper == "LIVE":
        return "public"
    if status_upper == "NOT_FOUND" or status_upper.startswith("DELETED_"):
        return "unavailable"
    return ""


def normalize_video_availability(
    video_id: str,
    availability: str = "",
    is_playable: bool | int | None = None,
    youtube_status: str = "",
) -> str:
    if not video_id:
        return "unknown"
    availability = (availability or "").strip()
    legacy_note_values = {
        "Takeout candidate; current hidden slot match is ambiguous",
        *PLAYLIST_MATCH_TYPE_NOTES.values(),
    }
    if availability in legacy_note_values:
        availability = ""
    lowered = availability.lower()
    if lowered == "unavailable video is hidden":
        return "unavailable"
    if lowered == "live":
        return "public"
    if availability:
        return lowered
    status_availability = video_availability_from_youtube_status(youtube_status)
    if status_availability:
        return status_availability
    if is_playable:
        return "public"
    if is_playable is False or is_playable == 0:
        return "unavailable"
    return "unknown"


def video_availability_category(item: Mapping[str, Any]) -> str:
    if not item.get("video_id"):
        return "unavailable"
    availability = str(item.get("availability") or "").strip().lower()
    if availability == "subscriber_only":
        return "members_only"
    if availability in {"public", "unlisted"}:
        return availability
    if availability == "private":
        return (
            "private"
            if item.get("is_playable") is True or item.get("is_playable") == 1
            else "unavailable"
        )
    if availability in {
        "deleted",
        "removed",
        "unavailable",
        "needs_auth",
        "premium_only",
    }:
        return "unavailable"
    if item.get("is_playable") is True or item.get("is_playable") == 1:
        return "public"
    if item.get("is_playable") is False or item.get("is_playable") == 0:
        return "unavailable"
    return "unknown"


def video_availability_category_sql(
    *,
    video_id: str = "video_id",
    availability: str = "availability",
    is_playable: str = "is_playable",
) -> str:
    return f"""
        CASE
          WHEN COALESCE({video_id}, '') = '' THEN 'unavailable'
          WHEN lower(COALESCE({availability}, '')) = 'subscriber_only'
            THEN 'members_only'
          WHEN lower(COALESCE({availability}, '')) IN ('public', 'unlisted')
            THEN lower({availability})
          WHEN lower(COALESCE({availability}, '')) = 'private'
           AND {is_playable} = 1
            THEN 'private'
          WHEN lower(COALESCE({availability}, '')) IN (
            'private', 'deleted', 'removed', 'unavailable', 'needs_auth', 'premium_only'
          ) THEN 'unavailable'
          WHEN {is_playable} = 1 THEN 'public'
          WHEN {is_playable} = 0 THEN 'unavailable'
          ELSE 'unknown'
        END
    """



def watch_playability_value(metadata: dict[str, Any]) -> int | None:
    status = str(metadata.get("playability_status") or metadata.get("yt_status") or "").strip().upper()
    if not status:
        return None
    status = status.split(":", 1)[0].strip()
    if status == "OK":
        return 1
    if status in {"ERROR", "UNPLAYABLE", "LOGIN_REQUIRED", "LIVE_STREAM_OFFLINE"}:
        return 0
    return None


def storable_watch_playability_value(metadata: dict[str, Any]) -> int | None:
    playability = watch_playability_value(metadata)
    if playability != 0:
        return playability
    if (metadata.get("availability") or "").strip():
        return playability
    return None


def useful_video_title(value: str, video_id: str = "") -> bool:
    title = (value or "").strip()
    if title == (video_id or "").strip():
        return False
    if re.match(
        r"^(?:https?://)?(?:www\.)?(?:youtube\.com/watch(?:\?|$)|youtu\.be/)",
        title,
        re.IGNORECASE,
    ):
        return False
    return title.lower().strip("[]() ") not in {
        "",
        "youtube",
        "- youtube",
        "deleted video",
        "private video",
        "unavailable video",
    }


def video_title_or_blank(value: Any, video_id: str = "") -> str:
    title = str(value or "").strip()
    return title if useful_video_title(title, video_id) else ""


@dataclass(frozen=True, slots=True)
class WatchAvailability:
    """An inconclusive response supplies neither a verdict nor playability."""

    availability: str
    is_playable: int | None

    @classmethod
    def from_metadata(cls, metadata: dict[str, Any]) -> WatchAvailability:
        playability = storable_watch_playability_value(metadata)
        value = metadata.get("availability", "")
        status = metadata.get("yt_status", "")
        if playability is None and not (value or "").strip() and not video_availability_from_youtube_status(status):
            return cls("", None)
        return cls(normalize_video_availability(metadata.get("video_id", ""), value, playability, status), playability)


@dataclass(frozen=True, slots=True, kw_only=True)
class VideoObservation:
    """Fields supplied by one source, before comparison with the current video."""

    title: str = ""
    description: str = ""
    channel_id: str | None = None
    duration_text: str = ""
    view_count: str = ""
    upload_date: str = ""
    uploader_category: str = ""
    video_type: str = ""
    broadcast_status: str | None = None
    broadcast_started_at: str | None = None
    broadcast_ended_at: str | None = None
    broadcast_status_checked_at: str | None = None
    movie_rating: str = ""
    movie_release_date: str = ""
    movie_offer: str = ""
    max_video_height: int | None = None
    spatial_format: str | None = None
    stereo_layout: str | None = None
    dynamic_range: str | None = None
    license: str | None = None
    location_name: str | None = None
    content_check_required: bool | int | None = None
    content_check_reason: str | None = None
    ai_disclosure: bool | int | None = None
    ai_disclosure_text: str | None = None
    auto_dubbed: bool | int | None = None
    thumbnail_url: str = ""
    thumbnail_path: str = ""
    reaction: str = ""
    is_playable: bool | int | None = None
    availability: str = ""
    source: str = ""
    fetch_status: str = ""
    fetch_error: str = ""
    fetched_at: str | None = None
    checked_at: str | None = None


def merge_video(
    video_id: str, existing: Mapping[str, Any], incoming: VideoObservation, now: str,
) -> dict[str, Any]:
    """Resolve a canonical update. Identity priority does not confer playability authority."""
    source = incoming.source
    authoritative = VIDEO_SOURCE_PRIORITY.get(source, 0) >= VIDEO_SOURCE_PRIORITY.get(existing.get("metadata_source"), 0)

    def text(name: str, value: str) -> str:
        value = (value or "").strip()
        return (value if authoritative else "") or existing.get(name, "") or value

    def movie(name: str, value: str) -> str:
        if authoritative and incoming.video_type and incoming.video_type != "movie":
            return ""
        return text(name, value)

    def observed(name: str, value: Any) -> Any:
        previous = existing.get(name)
        if value is None:
            return previous
        if authoritative:
            return value.strip() if isinstance(value, str) else value
        return previous if previous is not None else value

    def broadcast_time(name: str, value: str | None) -> str | None:
        if incoming.broadcast_status is None:
            return existing.get(name)
        if authoritative and incoming.broadcast_status == "":
            return ""
        if value is None:
            return existing.get(name)
        return text(name, value)

    def reason(name: str, flag: bool | int | None, value: str | None) -> str | None:
        if flag is None:
            return existing.get(name)
        if not flag:
            return ""
        return observed(name, str(value or "").strip())

    old_title = video_title_or_blank(existing.get("title"), video_id)
    title = video_title_or_blank(incoming.title, video_id)
    channel_id = incoming.channel_id
    playability = incoming.is_playable if source != "archivarix" else None
    availability = incoming.availability if source != "archivarix" else ""
    playable = int(bool(playability)) if playability is not None else existing.get("is_playable")
    if not availability and existing and playability is None:
        availability = existing["availability"]
    else:
        availability = normalize_video_availability(video_id, availability, playable)

    return {
        "title": (title if authoritative else "") or old_title or title,
        "description": text("description", incoming.description),
        "channel_id": (channel_id if authoritative else None) or existing.get("channel_id") or channel_id,
        "duration_text": text("duration_text", incoming.duration_text),
        "view_count": text("view_count", str(incoming.view_count or "")),
        "upload_date": text("upload_date", incoming.upload_date),
        "uploader_category": text("uploader_category", incoming.uploader_category),
        "video_type": text("video_type", incoming.video_type),
        "broadcast_status": effective_broadcast_status(
            observed("broadcast_status", incoming.broadcast_status), availability, playable,
        ),
        "broadcast_started_at": broadcast_time("broadcast_started_at", incoming.broadcast_started_at),
        "broadcast_ended_at": broadcast_time("broadcast_ended_at", incoming.broadcast_ended_at),
        "broadcast_status_checked_at": observed(
            "broadcast_status_checked_at",
            incoming.broadcast_status_checked_at if incoming.broadcast_status is not None else None,
        ),
        "movie_rating": movie("movie_rating", incoming.movie_rating),
        "movie_release_date": movie("movie_release_date", incoming.movie_release_date),
        "movie_offer": movie("movie_offer", incoming.movie_offer),
        "max_video_height": observed("max_video_height", incoming.max_video_height),
        "spatial_format": observed("spatial_format", incoming.spatial_format),
        "stereo_layout": observed("stereo_layout", incoming.stereo_layout),
        "dynamic_range": observed("dynamic_range", incoming.dynamic_range),
        "license": observed("license", incoming.license),
        "location_name": observed("location_name", incoming.location_name),
        "content_check_required": observed("content_check_required", _flag(incoming.content_check_required)),
        "content_check_reason": reason("content_check_reason", incoming.content_check_required, incoming.content_check_reason),
        "ai_disclosure": observed("ai_disclosure", _flag(incoming.ai_disclosure)),
        "ai_disclosure_text": reason("ai_disclosure_text", incoming.ai_disclosure, incoming.ai_disclosure_text),
        "auto_dubbed": observed("auto_dubbed", _flag(incoming.auto_dubbed)),
        "thumbnail_url": text("thumbnail_url", incoming.thumbnail_url),
        "thumbnail_path": text("thumbnail_path", incoming.thumbnail_path),
        "reaction": text("reaction", incoming.reaction),
        "is_playable": playable,
        "availability": availability,
        "metadata_source": source if authoritative and source else existing.get("metadata_source", source),
        "fetch_status": incoming.fetch_status or existing.get("fetch_status", ""),
        "fetch_error": incoming.fetch_error if incoming.fetch_status else existing.get("fetch_error", ""),
        "fetched_at": incoming.fetched_at or existing.get("fetched_at"),
        "last_seen_available_at": now if playability else existing.get("last_seen_available_at"),
        "last_checked_at": incoming.checked_at or existing.get("last_checked_at"),
        "updated_at": now,
    }


def _flag(value: bool | int | None) -> int | None:
    return int(bool(value)) if value is not None else None
