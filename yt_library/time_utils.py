"""UTC timestamp and local calendar helpers shared across persistence and runtime code."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_DISPLAY_TIMEZONE = "UTC"


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def utc_days_ago(days: int) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(days=max(days, 0))
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_utc_timestamp(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def valid_timezone_name(value: str) -> bool:
    try:
        ZoneInfo((value or "").strip())
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def local_date_for_utc_instant(value: str, timezone_name: str) -> str:
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        zone = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return value[:10]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(zone).date().isoformat()
