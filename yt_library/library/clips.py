"""Clip-page evidence describes a Clip, not its underlying video."""

import re
from typing import Literal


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
