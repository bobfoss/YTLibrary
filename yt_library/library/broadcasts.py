"""Current broadcast evidence and the distinct archive display projection."""

from typing import Any


def effective_broadcast_status(
    status: str | None, availability: str, is_playable: Any
) -> str | None:
    availability = (availability or "").strip().lower()
    unavailable = (
        is_playable == 0
        and availability not in {"public", "unlisted", "subscriber_only"}
    ) or (
        availability
        in {
            "deleted",
            "removed",
            "unavailable",
            "needs_auth",
            "premium_only",
            "private",
        }
        and not (availability == "private" and is_playable == 1)
    )
    return None if status in {"live", "upcoming"} and unavailable else status


def effective_broadcast_status_sql(alias: str = "v") -> str:
    prefix = f"{alias}." if alias else ""
    return f"""CASE WHEN {prefix}broadcast_status IN ('live', 'upcoming') AND (
      ({prefix}is_playable = 0 AND lower(COALESCE({prefix}availability, '')) NOT IN ('public', 'unlisted', 'subscriber_only')) OR (
        lower(COALESCE({prefix}availability, '')) IN
          ('deleted', 'removed', 'unavailable', 'needs_auth', 'premium_only', 'private')
        AND NOT (lower(COALESCE({prefix}availability, '')) = 'private'
                 AND COALESCE({prefix}is_playable, 0) = 1)
      )) THEN NULL ELSE {prefix}broadcast_status END"""


def display_broadcast_status_sql(alias: str = "v") -> str:
    return f"""CASE
      WHEN {alias}.video_type = 'livestream'
        AND COALESCE({alias}.broadcast_status, '') <> 'ended'
        AND {alias}.availability IN ('unavailable', 'deleted', 'removed')
        AND {alias}.is_playable IS NOT 1
        AND EXISTS (
          SELECT 1 FROM video_recovery AS recovery
          WHERE recovery.video_id = {alias}.video_id
            AND (recovery.search_status IN ('found', 'not_found')
                 OR recovery.archivarix_status <> ''
                 OR recovery.media_available IS NOT NULL)
        ) THEN 'ended'
      ELSE {effective_broadcast_status_sql(alias)} END"""
