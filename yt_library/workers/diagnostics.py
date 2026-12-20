"""Shared worker diagnostics, authentication observations and history logging."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from ..core import (
    log_live_history_event,
    log_worker_event,
    youtube_cookie_diagnostics,
)
from ..sources.youtube_access import YouTubeAuthenticationError, YouTubeBotChallenge
from ..sources.ytdlp import probe_youtube_authentication_ytdlp
from ..youtube_identity import cookie_observation_key


def log_history_date_conflicts(
    conn: sqlite3.Connection,
    run_id: str,
    conflicts: list[dict[str, str]],
    *,
    worker_type: str,
) -> None:
    logger = log_live_history_event if worker_type == "history" else log_worker_event
    level = "warn" if worker_type == "history" else "video warn"
    seen: set[tuple[str, str, str]] = set()
    for conflict in conflicts:
        key = (
            conflict["video_id"],
            conflict["watch_date"],
            conflict["published_date"],
        )
        if key in seen:
            continue
        seen.add(key)
        message = (
            f"Watch date {conflict['watch_date']} predates published date "
            f"{conflict['published_date']}; retained because YouTube may republish videos."
        )
        prior = conn.execute(
            """
            SELECT 1
            FROM (
              SELECT video_id, message FROM metadata_worker_log
              UNION ALL
              SELECT video_id, message FROM live_history_worker_log
            )
            WHERE video_id = ? AND message = ?
            LIMIT 1
            """,
            (conflict["video_id"], message),
        ).fetchone()
        if not prior:
            logger(conn, run_id, level, message, conflict["video_id"])


class AuthenticationDiagnostics:
    """One short-lived diagnostic probe result per dispatcher, never an identity verdict."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple[str, str, bytes] | None = None
        self._expires = 0.0
        self._value = ""

    def probe(self, cookie_file: Path, proxy_url: str = "") -> str:
        with self._lock:
            try:
                key = cookie_observation_key(cookie_file, proxy_url)
            except OSError:
                key = (str(cookie_file.resolve()), proxy_url, b"")
            if self._key == key and time.monotonic() < self._expires:
                return self._value
            value = probe_youtube_authentication_ytdlp(cookie_file, proxy_url)
            self._key = key
            self._expires = time.monotonic() + 300
            self._value = value
            return value

    def describe(self, exc: YouTubeAuthenticationError, cookie_file: Path, proxy_url: str = "") -> str:
        parts = [
            exc.diagnostics,
            youtube_cookie_diagnostics(cookie_file),
            "" if isinstance(exc, YouTubeBotChallenge) else self.probe(cookie_file, proxy_url),
        ]
        return "YouTube authentication diagnostics: " + " | ".join(part for part in parts if part)
