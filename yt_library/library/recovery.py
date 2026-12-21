"""Independent archive evidence. No YouTube availability verdict is derived here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any


def archive_capture_timestamp(url: str) -> str | None:
    match = re.search(r"/web/(\d{14})", url or "")
    if not match:
        return None
    parsed = datetime.strptime(match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    return parsed.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class RecoveryObservation:
    status: str
    channel_id: str
    capture_at: str | None
    media_available: int | None

    @classmethod
    def from_result(
        cls, video: dict[str, Any], search_status: str, *, media_checked: bool = True,
    ) -> RecoveryObservation:
        status = "NOT_FOUND" if search_status == "not_found" else video.get("status") or ""
        channel_id = str(video.get("channelId") or "")
        # Only a full result distinguishes confirmed absence from an unchecked URL.
        media_available = None
        if search_status == "found" and media_checked:
            media_available = int(bool(str(video.get("videoFileUrl") or "").strip()))
        return cls(
            status, "" if channel_id.startswith("UC") else channel_id,
            archive_capture_timestamp(str(video.get("archiveUrl") or "")), media_available,
        )
