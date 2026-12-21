"""Clip-page evidence describes a Clip, not its underlying video."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Literal

from ..links import youtube_channel_id_from_url


@dataclass(frozen=True, slots=True)
class ClipOwner:
    channel_id: str = ""
    title: str = ""
    thumbnail_url: str = ""
    thumbnail_path: str = ""

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> ClipOwner:
        def text(key: str) -> str:
            return str(record.get(key) or "").strip()

        return cls(
            text("owner_channel_id") or youtube_channel_id_from_url(text("owner_channel_url")),
            text("owner_title"), text("owner_thumbnail_url"), text("owner_thumbnail_path"),
        )

    def merged(self, previous: ClipOwner, fallback: tuple[str, str]) -> ClipOwner:
        """An inferred link is never authority to edit a canonical channel."""
        if self.channel_id and self.channel_id != previous.channel_id:
            return self
        if previous.channel_id and not self.channel_id:
            return previous
        title = self.title or previous.title
        owner_id = self.channel_id
        if not owner_id and (not title or title.casefold() == fallback[1]):
            owner_id = fallback[0]
        return ClipOwner(
            owner_id, title, self.thumbnail_url or previous.thumbnail_url, self.thumbnail_path or previous.thumbnail_path,
        )


def clip_bounds(start: Any, end: Any) -> tuple[int | None, int | None]:
    """Keep partial evidence. Zero is a real start, never a missing start or a valid end."""
    def milliseconds(value: Any, minimum: int) -> int | None:
        if value is None or not str(value).strip():
            return None
        number = int(str(value))
        return number if number >= minimum else None

    return milliseconds(start, 0), milliseconds(end, 1)


def clip_age_label(value: str) -> str:
    label = re.sub(r"^clipped\s+", "", " ".join(value.split()), flags=re.IGNORECASE)
    return f"Clipped {label}" if label else ""


def clip_page_availability(
    clip_id: str,
    *,
    observed_id: str,
    has_attribution: bool,
    source_video_id: str,
    status: str,
    reason: str,
) -> Literal["active", "unavailable", "unknown"]:
    if observed_id and observed_id != clip_id:
        return "unknown"
    if has_attribution and source_video_id:
        return "active"
    if status.strip().upper() in {"ERROR", "UNPLAYABLE"} and reason.strip().casefold().rstrip(".") in {
        "clip unavailable", "this clip is unavailable", "this clip is no longer available",
        "this clip was deleted", "this clip has been removed",
    }:
        return "unavailable"
    return "unknown"
