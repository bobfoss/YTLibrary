"""UTC timestamp helpers shared across persistence and runtime code."""

from datetime import datetime, timedelta, timezone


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
