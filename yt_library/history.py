"""History evidence identity and presentation."""


# A trailing 'Z' sorts after '.', making a whole second appear newer than
# any fraction of it. Use a lower terminator during MAX and return the
# original spelling, including date-only and NULL observations.
LATEST_WATCH_SQL = "replace(MAX(replace(COALESCE(watched_at, watch_date), 'Z', '!')), '!', 'Z')"
WATCH_SUMMARY_SQL = f"""COUNT(*) AS watch_count,
    COALESCE({LATEST_WATCH_SQL}, '') AS latest_watch_at,
    MAX(watch_progress_percent) AS watch_progress_percent"""


def playback_order_key(value: str) -> str:
    """Compare UTC seconds plus significant fractional digits, or the date alone."""
    return value[:19] + value[19:].rstrip("Z0.")


def playback_order_sql(value: str) -> str:
    """SQLite counterpart for ordering before pagination and reconciliation."""
    return f"(substr({value}, 1, 19) || rtrim(substr({value}, 20), 'Z0.'))"


HISTORY_SOURCE_TYPE_LABELS = {
    "takeout_my_activity_youtube": "Takeout + My Activity + YouTube",
    "takeout_my_activity": "Takeout + My Activity",
    "takeout_youtube": "Takeout + YouTube",
    "my_activity_youtube": "My Activity + YouTube",
    "my_activity": "My Activity",
    "takeout": "Takeout",
    "youtube": "YouTube",
}
HISTORY_MATCH_TYPE_LABELS = {
    "video_id_time_date": "matched by video/time and video/date",
    "video_id_time": "matched by video/time",
    "video_id_date": "matched by video/date",
    "my_activity_only": "My Activity only",
    "takeout_only": "Takeout only",
    "youtube_only": "YouTube only",
}
HISTORY_TIME_QUALITY_LABELS = {
    "exact": "exact time",
    "date_only": "date only",
    "unknown": "time unknown",
}
HISTORY_TIME_QUALITY_NOTES = {
    "unknown": "YouTube history entry had no watch date; observed_at is fetch time",
}


def history_source_type_label(source_type: str) -> str:
    return HISTORY_SOURCE_TYPE_LABELS.get(source_type or "", source_type or "")


def history_match_type_label(match_type: str) -> str:
    return HISTORY_MATCH_TYPE_LABELS.get(match_type or "", match_type or "")


def history_time_quality_label(time_quality: str) -> str:
    return HISTORY_TIME_QUALITY_LABELS.get(time_quality or "", time_quality or "")


def history_time_quality_note(time_quality: str) -> str:
    return HISTORY_TIME_QUALITY_NOTES.get(time_quality or "", "")


def history_source_type_for_identity(
    my_activity_event_id: str | None,
    takeout_history_key: str | None,
    youtube_ordinal: int | None,
) -> str:
    has_my_activity = bool(my_activity_event_id)
    has_takeout = bool(takeout_history_key)
    has_youtube = youtube_ordinal is not None
    if has_my_activity and has_takeout and has_youtube:
        return "takeout_my_activity_youtube"
    if has_my_activity and has_takeout:
        return "takeout_my_activity"
    if has_my_activity and has_youtube:
        return "my_activity_youtube"
    if has_takeout and has_youtube:
        return "takeout_youtube"
    if has_my_activity:
        return "my_activity"
    if has_takeout:
        return "takeout"
    return "youtube"


def history_match_type_for_identity(
    my_activity_event_id: str | None,
    takeout_history_key: str | None,
    youtube_ordinal: int | None,
) -> str:
    has_my_activity = bool(my_activity_event_id)
    has_takeout = bool(takeout_history_key)
    has_youtube = youtube_ordinal is not None
    if has_my_activity and has_takeout and has_youtube:
        return "video_id_time_date"
    if has_my_activity and has_takeout:
        return "video_id_time"
    if has_youtube and (has_my_activity or has_takeout):
        return "video_id_date"
    if has_my_activity:
        return "my_activity_only"
    if has_takeout:
        return "takeout_only"
    return "youtube_only"
