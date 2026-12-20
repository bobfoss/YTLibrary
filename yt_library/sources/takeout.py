"""Read Takeout exports without choosing how to update a library."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import csv
from dataclasses import dataclass
from datetime import datetime
import html
import io
import json
from pathlib import Path
import re
from typing import Any
import zipfile
import zlib

from ..library.videos import video_title_or_blank
from ..links import extract_video_id, youtube_channel_id_from_url
from ..time_utils import normalize_utc_timestamp


class TakeoutSourceError(ValueError):
    """An invalid or incomplete export, suitable for reporting to the operator."""


@contextmanager
def open_archive(path: Path) -> Iterator[zipfile.ZipFile]:
    try:
        with zipfile.ZipFile(path) as archive:
            yield archive
    except (zipfile.BadZipFile, EOFError, zlib.error, csv.Error) as exc:
        raise TakeoutSourceError(f"Invalid or incomplete Takeout archive: {path.name}") from exc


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


TZ_OFFSETS = {
    "UTC": "+00:00",
    "GMT": "+00:00",
    "PST": "-08:00",
    "PDT": "-07:00",
    "MST": "-07:00",
    "MDT": "-06:00",
    "CST": "-06:00",
    "CDT": "-05:00",
    "EST": "-05:00",
    "EDT": "-04:00",
}


def takeout_watch_datetime(watched_at: str) -> str:
    cleaned = re.sub(r"\s+", " ", watched_at).strip()
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})$", cleaned)
    if iso_match:
        offset = "+00:00" if iso_match.group(3) == "Z" else iso_match.group(3)
        return normalize_utc_timestamp(f"{iso_match.group(1)}T{iso_match.group(2)}{offset}")
    match = re.match(r"^(.*)\s+([A-Z]{2,5})$", cleaned)
    if not match:
        return ""
    datetime_text, tz_name = match.groups()
    offset = TZ_OFFSETS.get(tz_name)
    if not offset:
        return ""
    for fmt in ("%b %d, %Y, %I:%M:%S %p", "%B %d, %Y, %I:%M:%S %p"):
        try:
            parsed = datetime.strptime(datetime_text, fmt)
            return normalize_utc_timestamp(parsed.strftime("%Y-%m-%dT%H:%M:%S") + offset)
        except ValueError:
            continue
    return ""


def strip_html_fragment(value: str) -> str:
    value = re.sub(r"<[^>]+>", "", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def parse_takeout_watch_history_text(text: str) -> list[dict[str, str]]:
    stripped = text.lstrip()
    if stripped.startswith("["):
        rows: list[dict[str, str]] = []
        try:
            records = json.loads(text)
        except json.JSONDecodeError:
            records = []
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict):
                continue
            url = str(record.get("titleUrl") or "")
            video_id = extract_video_id(url)
            if not video_id:
                continue
            title = str(record.get("title") or "").strip()
            title = re.sub(r"^Watched\s+", "", title, flags=re.I).strip()
            subtitles = record.get("subtitles") if isinstance(record.get("subtitles"), list) else []
            channel = ""
            channel_url = ""
            if subtitles and isinstance(subtitles[0], dict):
                channel = str(subtitles[0].get("name") or "")
                channel_url = str(subtitles[0].get("url") or "")
            rows.append(
                {
                    "url": url,
                    "video_id": video_id,
                    "title": video_title_or_blank(title, video_id),
                    "channel_id": youtube_channel_id_from_url(channel_url),
                    "channel_url": channel_url,
                    "channel": channel,
                    "watched_at": str(record.get("time") or ""),
                }
            )
        return rows

    action = r"(Watched|Viewed)"
    sep = r"(?:\s|&nbsp;|\xa0)*"
    anchor = r'<a href="([^"]+)">(.*?)</a>'
    pattern = re.compile(
        action + sep + anchor + r"<br>(?:" + anchor + r"<br>)?([^<]+)<br>",
        re.IGNORECASE | re.DOTALL,
    )
    rows: list[dict[str, str]] = []
    for match in pattern.finditer(text):
        url = html.unescape(match.group(2))
        video_id = extract_video_id(url)
        if not video_id:
            continue
        rows.append(
            {
                "url": url,
                "video_id": video_id,
                "title": strip_html_fragment(match.group(3)),
                "channel_id": youtube_channel_id_from_url(html.unescape(match.group(4) or "")),
                "channel_url": html.unescape(match.group(4) or ""),
                "channel": strip_html_fragment(match.group(5) or ""),
                "watched_at": strip_html_fragment(match.group(6)),
            }
        )
    return rows


def takeout_key_from_path(path: Path) -> str:
    found = re.search(r"takeout-([0-9]{8}T[0-9]{6}Z)", path.name, re.I)
    if found:
        return found.group(1)
    return ""


def find_takeout_zips(path: Path) -> list[Path]:
    if path.is_file() and path.suffix.lower() == ".zip":
        return [path]
    if path.is_dir():
        return sorted(path.glob("takeout-*.zip"), key=lambda item: takeout_key_from_path(item) or item.name)
    return []


def find_takeout_zip(path: Path) -> Path | None:
    zips = find_takeout_zips(path)
    return zips[-1] if zips else None


def load_takeout_subscriptions(takeout_path: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for zip_path in find_takeout_zips(takeout_path):
        with open_archive(zip_path) as zf:
            text = read_zip_member_text(zf, "subscriptions/subscriptions.csv")
        if not text:
            continue
        for row in csv.DictReader(io.StringIO(text)):
            channel_id = (row.get("Channel Id") or row.get("Channel ID") or "").strip()
            channel_url = (row.get("Channel Url") or row.get("Channel URL") or "").strip()
            if not channel_id:
                channel_id = youtube_channel_id_from_url(channel_url)
            if not channel_id:
                continue
            rows.append(
                {
                    "channel_id": channel_id,
                    "channel_url": channel_url,
                    "title": (row.get("Channel Title") or "").strip(),
                }
            )
        if rows:
            break
    return rows


def load_takeout_history_source(takeout_path: Path, requested_key: str = "") -> tuple[str, str]:
    zip_path = find_takeout_zip(takeout_path)
    if zip_path:
        history_key = requested_key or takeout_key_from_path(zip_path)
        with open_archive(zip_path) as zf:
            watch_text = read_zip_member_text(zf, "history/watch-history.json")
            if not watch_text:
                watch_text = read_zip_member_text(zf, "history/watch-history.html")
        if not watch_text:
            raise TakeoutSourceError(f"Takeout watch history file not found in {zip_path}")
        if not history_key:
            raise TakeoutSourceError(f"Could not derive Takeout history key from {zip_path.name}")
        return history_key, watch_text

    history_dir = takeout_path / "history"
    watch_file = history_dir / "watch-history.html"
    if not watch_file.exists():
        raise TakeoutSourceError(f"Takeout watch history file not found in {history_dir}")
    history_key = requested_key or takeout_key_from_path(takeout_path) or takeout_path.name
    watch_text = watch_file.read_text(encoding="utf-8", errors="replace")
    return history_key, watch_text


def load_takeout_history_sources(takeout_path: Path, requested_key: str = "") -> list[tuple[Path | None, str, str]]:
    if requested_key:
        source_zip = find_takeout_zip(takeout_path)
        source_path = source_zip or takeout_path
        history_key, watch_text = load_takeout_history_source(source_path, requested_key)
        return [(source_zip, history_key, watch_text)]
    zips = find_takeout_zips(takeout_path)
    if zips:
        sources = []
        for zip_path in zips:
            history_key, watch_text = load_takeout_history_source(zip_path, "")
            sources.append((zip_path, history_key, watch_text))
        return sources
    history_key, watch_text = load_takeout_history_source(takeout_path, "")
    return [(None, history_key, watch_text)]
