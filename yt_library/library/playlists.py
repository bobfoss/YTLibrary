"""Playlist header and membership evidence, separate from database operations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import re
from typing import Any


PLAYLIST_MATCH_TYPE_LABELS = {
    "ambiguous_hidden_candidate": "Takeout candidate",
    "ambiguous_hidden_slot": "hidden slot",
    "inferred_hidden_slot": "restored from Takeout",
}
PLAYLIST_MATCH_TYPE_NOTES = {
    "ambiguous_hidden_candidate": "missing from current playable scan; hidden slot mapping is ambiguous",
    "ambiguous_hidden_slot": "current hidden slot has no exposed video ID",
    "inferred_hidden_slot": "matched hidden current slot to missing Takeout video by ordered equal counts",
}


def playlist_match_type_note(match_type: str) -> str:
    return PLAYLIST_MATCH_TYPE_NOTES.get(match_type or "", "")


def playlist_match_type_label(match_type: str) -> str:
    return PLAYLIST_MATCH_TYPE_LABELS.get(match_type or "", "")


def merge_youtube_playlist_updated_date(
    existing_date: str | None,
    observed_date: str | None,
    observed_text: str = "",
) -> str:
    existing = str(existing_date or "").strip()
    observed = str(observed_date or "").strip()
    if not observed:
        return existing
    if not existing or observed >= existing:
        return observed

    relative = re.fullmatch(
        r"(?:last\s+)?updated\s+(?:today|yesterday|\d+\s+days?\s+ago)",
        re.sub(r"\s+", " ", observed_text or "").strip(),
        re.I,
    )
    if not relative:
        return existing
    try:
        is_rollover_correction = (
            date.fromisoformat(existing) - date.fromisoformat(observed)
            == timedelta(days=1)
        )
    except ValueError:
        return existing
    return observed if is_rollover_correction else existing


@dataclass(frozen=True, slots=True)
class Collaborator:
    position: int
    channel_id: str
    title: str
    thumbnail_url: str
    thumbnail_path: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PlaylistHeader:
    """None preserves an unobserved count or collaborator list; zero and () replace."""

    title: str
    description: str
    visibility: str
    owner: str
    owner_channel_id: str
    owner_thumbnail_url: str
    owner_thumbnail_path: str
    thumbnail_url: str
    thumbnail_path: str
    youtube_updated_date: str
    video_count: int | None
    collaborators: tuple[Collaborator, ...] | None

    @classmethod
    def from_metadata(
        cls, metadata: dict[str, Any], previous_date: str | None, *, video_count: int | None,
    ) -> PlaylistHeader:
        def text(key: str) -> str:
            return str(metadata.get(key) or "").strip()

        owner_id = text("owner_channel_id")
        collaborators = None
        if metadata.get("collaborators_authoritative"):
            seen = {owner_id}
            rows = []
            for position, item in enumerate(metadata.get("collaborators") or []):
                if not isinstance(item, dict):
                    continue
                channel_id = str(item.get("channel_id") or "").strip()
                if not channel_id or channel_id in seen:
                    continue
                seen.add(channel_id)
                rows.append(Collaborator(
                    position, channel_id, str(item.get("title") or "").strip(),
                    str(item.get("thumbnail_url") or "").strip(),
                    str(item.get("thumbnail_path") or "").strip(),
                ))
            collaborators = tuple(rows)
        return cls(
            title=text("title"), description=text("description"), visibility=text("visibility"),
            owner=text("owner"), owner_channel_id=owner_id,
            owner_thumbnail_url=text("owner_thumbnail_url"), owner_thumbnail_path=text("owner_thumbnail_path"),
            thumbnail_url=text("thumbnail_url"), thumbnail_path=text("thumbnail_path"),
            youtube_updated_date=merge_youtube_playlist_updated_date(
                previous_date, text("youtube_updated_date"), text("youtube_updated_text"),
            ),
            video_count=video_count, collaborators=collaborators,
        )


def membership_is_complete(status: str, reported_count: int | None, exposed_count: int) -> bool:
    return status == "ok" and (reported_count is None or int(reported_count) == exposed_count)


def playlist_ownership(
    owner_channel_id: str, owner_name: str, existing: str, library_owner: tuple[str, str],
    *, previous_owner_id: str = "",
) -> str:
    owner_channel_id = (owner_channel_id or "").strip()
    owner_name = (owner_name or "").strip().casefold()
    if not owner_channel_id and not owner_name:
        return existing if existing in {"mine", "others", "unknown"} else "unknown"
    library_channel_id, library_owner_name = library_owner
    # A sparse refresh retains the stored ID. Handles and custom URL paths
    # can describe the same channel as a UC ID, so compare like with like.
    owner_id = owner_channel_id or previous_owner_id
    if library_channel_id and owner_id:
        if owner_id == library_channel_id:
            return "mine"
        if owner_id.startswith(("UC", "HC")) and library_channel_id.startswith(("UC", "HC")):
            return "others"
    return "mine" if library_owner_name and owner_name == library_owner_name else "others"
