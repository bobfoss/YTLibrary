"""Channel page authority, including confirmed removal of old account facts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def normalize_channel_notification_level(value: str) -> str:
    normalized = str(value or "").strip().upper()
    normalized = normalized.removeprefix("SUBSCRIPTION_NOTIFICATION_STATE_")
    return {
        "ALL": "all",
        "OCCASIONAL": "personalized",
        "PERSONALIZED": "personalized",
        "NONE": "none",
        "OFF": "none",
    }.get(normalized, "")


def merge_channel_metadata(
    primary: dict[str, Any],
    fallback: dict[str, Any],
) -> dict[str, Any]:
    subscribed = primary.get("channel_subscribed", "")
    if subscribed not in {"0", "1"}:
        subscribed = fallback.get("channel_subscribed", "")
    notification_level = normalize_channel_notification_level(
        primary.get("channel_notification_level", "")
    )
    if not notification_level:
        notification_level = normalize_channel_notification_level(
            fallback.get("channel_notification_level", "")
        )
    primary_status_observed = bool(primary.get("channel_status_observed"))

    def status_field(key: str) -> str:
        value = primary.get(key)
        if not primary_status_observed:
            value = value or fallback.get(key)
        return str(value or "").strip()

    return {
        "channel_id": primary.get("channel_id", "") or fallback.get("channel_id", ""),
        "channel": primary.get("channel", "") or fallback.get("channel", ""),
        "channel_url": primary.get("channel_url", "") or fallback.get("channel_url", ""),
        "channel_description": primary.get("channel_description", "") or fallback.get("channel_description", ""),
        "channel_aliases": (
            primary.get("channel_aliases", "")
            if primary.get("channel_aliases_observed")
            else primary.get("channel_aliases", "") or fallback.get("channel_aliases", "")
        ),
        "channel_aliases_observed": bool(primary.get("channel_aliases_observed")),
        "channel_featured_channels": (
            primary.get("channel_featured_channels", [])
            if primary.get("channel_featured_channels_observed")
            else primary.get("channel_featured_channels", [])
            or fallback.get("channel_featured_channels", [])
        ),
        "channel_featured_channels_observed": bool(
            primary.get("channel_featured_channels_observed")
        ),
        "channel_thumbnail_url": primary.get("channel_thumbnail_url", "") or fallback.get("channel_thumbnail_url", ""),
        "channel_status": status_field("channel_status"),
        "channel_status_reason": status_field("channel_status_reason"),
        "channel_status_observed": primary_status_observed,
        "channel_subscribed": subscribed if subscribed in {"0", "1"} else "",
        "channel_notification_level": notification_level,
        "archivarix_channel_id": primary.get("archivarix_channel_id", "") or fallback.get("archivarix_channel_id", ""),
    }


def channel_identity(metadata: dict[str, Any]) -> dict[str, str]:
    """Incidental evidence can seed a new row, not clear an existing channel verdict."""
    return {
        "channel_id": metadata.get("channel_id", ""),
        "title": metadata.get("channel", ""),
        "url": metadata.get("channel_url", ""),
        "description": metadata.get("channel_description", ""),
        "aliases": metadata.get("channel_aliases", ""),
        "thumbnail_url": metadata.get("channel_thumbnail_url", ""),
        "thumbnail_path": metadata.get("channel_thumbnail_path", ""),
        "archivarix_channel_id": metadata.get("archivarix_channel_id", ""),
        "status": metadata.get("channel_status", ""),
        "status_reason": metadata.get("channel_status_reason", ""),
    }


@dataclass(frozen=True, slots=True)
class ChannelPageObservation:
    """None means unobserved; an empty level or sequence is an authoritative clear."""

    replace_aliases: bool
    replace_status: bool
    subscribed: int | None
    notification_level: str | None
    featured: tuple[tuple[str, str, str, int], ...] | None

    @classmethod
    def from_metadata(
        cls, metadata: dict[str, Any], channel_id: str, status: str,
    ) -> ChannelPageObservation:
        if status != "ok" or not channel_id:
            return cls(False, False, None, None, None)

        value = str(metadata.get("channel_subscribed") or "").strip()
        subscribed = int(value) if value in {"0", "1"} else None
        level = None
        if subscribed == 0:
            level = ""
        elif subscribed == 1:
            level = normalize_channel_notification_level(metadata.get("channel_notification_level", "")) or None

        featured = None
        if metadata.get("channel_featured_channels_observed"):
            seen = {channel_id}
            rows = []
            for position, item in enumerate(metadata.get("channel_featured_channels") or []):
                if not isinstance(item, dict):
                    continue
                key = str(item.get("channel_id") or "").strip()
                if not key.startswith("UC") or key in seen:
                    continue
                seen.add(key)
                rows.append((key, str(item.get("title") or "").strip(),
                             str(item.get("channel_reference") or "").strip(), position))
            featured = tuple(rows)
        return cls(bool(metadata.get("channel_aliases_observed")), bool(metadata.get("channel_status_observed")),
                   subscribed, level, featured)
