"""Read-only review of production behavior using only throwaway synthetic databases."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from tests.library_fixture import PLAYLIST, VIDEO, create_library
from yt_library import annotations, cli, core
from yt_library.config import config_path, load_config


def removal(conn: sqlite3.Connection, ownership: str) -> None:
    with conn:
        conn.execute("UPDATE playlists SET ownership = ?", (ownership,))
    annotations.save_entity_annotation(conn, "playlist", PLAYLIST, "playlist note", ["Playlist"])
    annotations.save_entity_annotation(conn, "video", "example0002", "video note", [])
    annotations.save_entity_annotation(conn, "video", "example0003", "", ["Video"])
    with conn:
        core.reconcile_missing_library_playlists(conn, {"different-playlist"})
        if ownership == "others":
            core.save_playlist_scan(
                conn, PLAYLIST, [{"video_id": VIDEO}], "ok", "", {"owner_channel_id": "UCother"},
            )
    print("R1", ownership, "retained:", {
        label: annotations.annotation_for_entity(conn, kind, key) is not None
        for label, kind, key in (
            ("playlist", "playlist", PLAYLIST), ("note-only", "video", "example0002"),
            ("tag-only", "video", "example0003"), ("watched control", "video", VIDEO),
        )
    })


def completion(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(
            """INSERT INTO playlist_scans(playlist_id, scanned_at, scan_status, scan_error)
               VALUES (?, '2026-07-02T00:00:00Z', 'error', 'synthetic error')""", (PLAYLIST,),
        )
    try:
        print("R2", cli._queued_task_status(
            conn, {"worker_type": "playlist", "subject_id": PLAYLIST, "label": "synthetic"},
        ))
    except sqlite3.OperationalError as exc:
        print("R2", type(exc).__name__, str(exc))


def transaction(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE channels SET title = 'changed'")
    annotations.save_entity_annotation(conn, "video", VIDEO, "changed", [])
    conn.rollback()
    title = conn.execute("SELECT title FROM channels").fetchone()[0]
    print("R3 caller change survived rollback:", title == "changed")


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        for name in ("mine", "others", "completion", "transaction"):
            config = load_config(create_library(Path(directory) / name))
            with closing(core.connect(config_path(config, "database"))) as conn:
                if name == "completion":
                    completion(conn)
                elif name == "transaction":
                    transaction(conn)
                else:
                    removal(conn, name)


if __name__ == "__main__":
    main()
