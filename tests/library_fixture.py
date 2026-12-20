"""Offline, synthetic libraries for regression tests and disposable manual QA."""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path

from yt_library.annotations import save_entity_annotation
from yt_library.config import config_path, ensure_config_file, load_config
from yt_library.database import connect, migrate_database


VIDEO = "example0001"
PLAYLIST = "PLexample"
CHANNEL = "UCexample"
CLIP = "UgkxExampleClip"


def create_library(root: Path, *, alternate: bool = False) -> Path:
    """Require a new directory. Never seed a supplied config or existing database."""
    root.mkdir(parents=True, exist_ok=False)
    path = root / "yt_library.config.json"
    config = load_config(path)
    config.update(
        host="127.0.0.1", port=18766 if alternate else 18765,
        display_timezone="UTC", update_frequency="off", archivarix_auto_retry=False,
        plugins={}, use_proxy=False, youtube_data_api_enabled=False,
    )
    ensure_config_file(config)
    database = config_path(config, "database")
    migrate_database(database)
    label = "Cobalt" if alternate else "Amber"
    with closing(connect(database)) as conn, conn:
        conn.execute(
            "INSERT INTO channels(channel_id, title, subscribed) VALUES (?, ?, ?)",
            (CHANNEL, f"{label} Channel", int(not alternate)),
        )
        conn.execute(
            """INSERT INTO playlists(playlist_id, title, owner_channel_id, ownership, in_library, video_count)
               VALUES (?, ?, ?, 'mine', 1, 5)""",
            (PLAYLIST, f"{label} collection", CHANNEL),
        )
        conn.executemany(
            """INSERT INTO videos(video_id, title, availability, is_playable, reaction, channel_id, video_type)
               VALUES (?, ?, ?, ?, ?, ?, 'video')""",
            [
                (VIDEO, f"{label} session", "unlisted" if alternate else "public", 1,
                 "DISLIKE" if alternate else "LIKE", CHANNEL),
                ("example0002", "Members", "subscriber_only", 0, "", CHANNEL),
                ("example0003", "Lost", "unavailable", 0, "", CHANNEL),
            ],
        )
        conn.executemany(
            """INSERT INTO playlist_items(playlist_id, position, video_id, membership_state)
               VALUES (?, ?, ?, ?)""",
            [(PLAYLIST, position, video, state) for position, (video, state) in enumerate([
                (VIDEO, "current"), ("example0002", "current"), ("example0003", "retained_unavailable"),
                (VIDEO, "current"), (None, "unresolved_unavailable"),
            ], start=1)],
        )
        conn.execute(
            """INSERT INTO clips(clip_id, title, source_video_id, start_ms, end_ms, availability)
               VALUES (?, ?, ?, 5000, 15000, 'active')""",
            (CLIP, f"{label} excerpt", VIDEO),
        )
        conn.execute(
            """INSERT INTO video_recovery(video_id, archivarix_status, search_status, media_available)
               VALUES (?, 'DELETED_FULL_META', 'found', 0)""",
            (VIDEO,),
        )
        conn.execute(
            """INSERT INTO history_events(event_id, video_id, watched_at, watch_date,
                       time_precision, source_type, watch_progress_percent)
               VALUES ('latest', ?, '2026-07-02T12:00:00Z', '2026-07-02', 'exact', 'my_activity', ?)""",
            (VIDEO, 25 if alternate else 90),
        )
        if not alternate:
            conn.execute(
                """INSERT INTO history_events(event_id, video_id, watch_date, time_precision,
                          source_type, youtube_ordinal, watch_progress_percent)
                   VALUES ('earlier', ?, '2026-07-01', 'date_only', 'youtube', 0, 40)""",
                (VIDEO,),
            )
    with closing(connect(database)) as conn, conn:
        save_entity_annotation(conn, "video", VIDEO, f"{label} note 0:12", [label])
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="A new directory; never overwrites existing data")
    target = parser.parse_args().directory.resolve()
    target.mkdir(parents=True, exist_ok=False)
    for name in ("amber", "cobalt"):
        print(create_library(target / name, alternate=name == "cobalt"))


if __name__ == "__main__":
    main()
