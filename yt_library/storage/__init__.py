"""SQLite write adapters. Work on the caller's connection without choosing a library."""

import sqlite3


def begin_write(conn: sqlite3.Connection) -> None:
    """Reserve the writer before reading mutable state, or join the caller's transaction."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
