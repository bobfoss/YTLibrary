"""Resolve library locations without changing the settings saved to disk."""

from __future__ import annotations

from dataclasses import dataclass, fields
import hashlib
import os
from pathlib import Path
from typing import Any

from ..config import config_path


QUEUE_ID_HEADER = "X-YT-Library-Id"
BOUND_QUEUE_START = "/api/admin/queue/start-bound"


@dataclass(frozen=True, slots=True)
class LibraryPaths:
    config_file: Path
    database: Path
    youtube_cookies: Path
    my_activity_cookies: Path
    archivarix_cookies: Path
    youtube_oauth_client_secrets: Path
    youtube_oauth_token: Path
    thumbnail_dir: Path
    video_thumbnail_dir: Path
    archivarix_thumbnail_dir: Path
    takeout_dir: Path
    plugin_data_directory: Path

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> LibraryPaths:
        return cls(
            config_file=Path(config["_config_path"]).resolve(),
            **{field.name: config_path(config, field.name) for field in fields(cls) if field.name != "config_file"},
        )

    def queue_identity(self) -> str:
        """Opaque routing check, not an account identifier or authorization token."""
        locations = (os.path.normcase(path.resolve()) for path in (self.config_file, self.database))
        return hashlib.sha256("\0".join(locations).encode("utf-8")).hexdigest()

    def worker_args(self, config: dict[str, Any]) -> tuple[Path, Path, Path, dict[str, Any]]:
        """Snapshot live settings with bound locations, without writing overrides to preferences."""
        settings = dict(config, _config_path=str(self.config_file))
        for field in fields(self):
            if field.name != "config_file":
                settings[field.name] = str(getattr(self, field.name))
        return self.database, self.youtube_cookies, self.video_thumbnail_dir, settings
