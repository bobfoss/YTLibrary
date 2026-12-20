"""Read-only review of production behavior using only throwaway synthetic databases."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from tests.library_fixture import VIDEO, create_library
from yt_library import annotations, core
from yt_library.config import config_path, load_config


def transaction(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE channels SET title = 'changed'")
    annotations.save_entity_annotation(conn, "video", VIDEO, "changed", [])
    conn.rollback()
    title = conn.execute("SELECT title FROM channels").fetchone()[0]
    print("R3 caller change survived rollback:", title == "changed")


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        config = load_config(create_library(Path(directory) / "transaction"))
        with closing(core.connect(config_path(config, "database"))) as conn:
            transaction(conn)


if __name__ == "__main__":
    main()
