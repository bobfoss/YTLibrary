"""Stable library-relative thumbnail URLs and their local file boundary."""

from __future__ import annotations

from enum import StrEnum
import mimetypes
from pathlib import Path
import re
import tempfile
import urllib.parse

from .application.paths import LibraryPaths


class ThumbnailKind(StrEnum):
    PLAYLIST = "thumbs"
    VIDEO = "video_thumbs"
    ARCHIVE = "archivarix_thumbs"


THUMBNAIL_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
}


def thumbnail_extension(content_type: str, url: str) -> str:
    for extension, media_type in THUMBNAIL_CONTENT_TYPES.items():
        if media_type == content_type:
            return extension
    guessed = mimetypes.guess_extension(content_type) if content_type else None
    if guessed:
        return ".jpg" if guessed == ".jpe" else guessed
    suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
    return suffix if suffix in THUMBNAIL_CONTENT_TYPES else ".jpg"


def store_thumbnail(
    directory: Path,
    kind: ThumbnailKind,
    stem: str,
    body: bytes,
    content_type: str,
    url: str,
) -> str:
    """Finish writing before replacing a previous image. Persist no filesystem path."""
    extension = thumbnail_extension(content_type, url)
    if not body or extension not in THUMBNAIL_CONTENT_TYPES:
        return ""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem) + extension
    directory.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(dir=directory, delete=False)
    staging = Path(temporary.name)
    try:
        with temporary:
            temporary.write(body)
        staging.replace(directory / name)
    finally:
        staging.unlink(missing_ok=True)
    return f"{kind}/{name}"


def resolve_thumbnail(path: str, paths: LibraryPaths, checkout: Path) -> str:
    """GET and HEAD accept only flat image names inside this library's caches."""
    relative = urllib.parse.unquote(urllib.parse.urlsplit(path).path).removeprefix("/")
    folder, _, name = relative.rpartition("/")
    if (not folder or "\\" in folder or ":" in folder or "\0" in folder
            or any(part in {"", ".", ".."} for part in folder.split("/"))
            or not re.fullmatch(r"[A-Za-z0-9_.-]+\.[a-zA-Z]+", name)
            or Path(name).suffix.lower() not in THUMBNAIL_CONTENT_TYPES):
        return ""
    caches: dict[str, Path] = {
        ThumbnailKind.PLAYLIST: paths.thumbnail_dir,
        ThumbnailKind.VIDEO: paths.video_thumbnail_dir,
        ThumbnailKind.ARCHIVE: paths.archivarix_thumbnail_dir,
    }
    directory = caches.get(folder)
    if directory is None:
        # Older rows can use checkout-relative names of explicitly configured folders.
        directory = checkout / folder
        if directory not in caches.values():
            return ""
    try:
        target = (directory / name).resolve(strict=True)
        if (target.parent != directory.resolve() or not target.is_file()
                or target.is_relative_to((checkout / ".plugin-manager").resolve())
                or target.is_relative_to(paths.plugin_data_directory.resolve())):
            return ""
    except (OSError, RuntimeError, ValueError):
        return ""
    return str(target)
