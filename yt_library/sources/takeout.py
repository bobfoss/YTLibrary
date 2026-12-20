"""Read Takeout exports without choosing how to update a library."""

from __future__ import annotations

from collections.abc import Iterator
import csv
from dataclasses import dataclass
import io
from pathlib import Path
import re
from typing import Any
import zipfile

from ..time_utils import normalize_utc_timestamp


def normalized_playlist_title(value: str) -> str:
    return re.sub(r"\(\d+\)$", "", value).strip()


@dataclass(frozen=True, slots=True)
class ExportedPlaylist:
    playlist_id: str
    title: str
    visibility: str


def playlist_headers(text: str) -> list[ExportedPlaylist]:
    return [
        ExportedPlaylist(
            (row.get("Playlist ID") or "").strip(),
            (row.get("Playlist Title (Original)") or "").strip(),
            (row.get("Playlist Visibility") or "").strip(),
        )
        for row in csv.DictReader(io.StringIO(text.removeprefix("\ufeff"), newline=""))
    ]


@dataclass(frozen=True, slots=True)
class PlaylistFile:
    title: str
    path: Path | zipfile.Path

    def match(self, by_title: dict[str, ExportedPlaylist]) -> ExportedPlaylist | None:
        title = self.title.casefold()
        match = by_title.get(title) or by_title.get(title.replace("_", "/"))
        if not match and title.endswith("_"):
            match = by_title.get(title[:-1] + "?")
        return match

    def members(self) -> list[dict[str, Any]]:
        errors = "strict" if isinstance(self.path, Path) else "replace"
        with self.path.open("r", encoding="utf-8-sig", errors=errors, newline="") as stream:
            result = []
            for position, row in enumerate(csv.DictReader(stream), 1):
                video_id = (row.get("Video ID") or "").strip()
                if not video_id:
                    continue
                try:
                    added_at = normalize_utc_timestamp(row.get("Playlist Video Creation Timestamp") or "")
                except ValueError:
                    added_at = ""
                result.append({
                    "video_id": video_id, "position": position, "source_quality": "takeout",
                    "added_at": added_at or None, "added_at_source": "takeout",
                })
            return result


def extracted_playlists(directory: Path) -> Iterator[PlaylistFile]:
    for path in sorted(directory.glob("*-videos.csv")):
        yield PlaylistFile(normalized_playlist_title(path.name[:-len("-videos.csv")]), path)


def archived_playlists(archive: zipfile.ZipFile) -> Iterator[PlaylistFile]:
    for name in archive.namelist():
        normalized = name.replace("\\", "/")
        if not normalized.lower().endswith("-videos.csv") or "/playlists/" not in "/" + normalized.lower():
            continue
        filename = normalized.rsplit("/", 1)[-1]
        yield PlaylistFile(normalized_playlist_title(filename[:-len("-videos.csv")]), zipfile.Path(archive, name))


def read_zip_member_text(zf: zipfile.ZipFile, suffix: str) -> str:
    normalized_suffix = suffix.replace("\\", "/").lower()
    for name in zf.namelist():
        if name.replace("\\", "/").lower().endswith(normalized_suffix):
            return zf.read(name).decode("utf-8", "replace")
    return ""
