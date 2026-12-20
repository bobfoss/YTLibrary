"""Build and interpret public YouTube and recovery links without acquiring metadata."""

from __future__ import annotations

import html
import re
import urllib.parse


def is_youtube_clip_id(value: str) -> bool:
    candidate = (value or "").strip().rstrip(",")
    return len(candidate) != 11 and bool(
        re.fullmatch(r"Ugk[A-Za-z0-9_-]+", candidate)
    )


def reject_clip_id_as_video(video_id: str) -> None:
    if is_youtube_clip_id(video_id):
        raise ValueError("YouTube clip IDs cannot be stored or queued as video IDs")


def youtube_channel_id_from_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    found = re.search(r"(?:youtube\.com|youtu\.be)/(?:channel/)?(UC[A-Za-z0-9_-]{20,})", value)
    if found:
        return found.group(1)
    found = re.search(r"(?:^|[/?&=])(UC[A-Za-z0-9_-]{20,})(?:$|[/?&#])", value)
    return found.group(1) if found else ""


def is_canonical_youtube_channel_id(value: str) -> bool:
    return bool(
        re.fullmatch(r"(?:UC|HC)[A-Za-z0-9_-]{20,}", (value or "").strip())
    )


def youtube_channel_url(channel_id: str) -> str:
    channel_id = (channel_id or "").strip()
    if not channel_id:
        return ""
    if channel_id.startswith(("http://", "https://")):
        return channel_id
    if channel_id.startswith("@"):
        return f"https://www.youtube.com/{channel_id}"
    if channel_id.startswith(("c/", "user/")):
        return f"https://www.youtube.com/{channel_id}"
    return f"https://www.youtube.com/channel/{channel_id}"


def first_channel_alias(aliases: str) -> str:
    alias = next(
        (value.strip() for value in (aliases or "").split(",") if value.strip()),
        "",
    )
    lower_alias = alias.casefold()
    for prefix in (
        "https://www.youtube.com/",
        "http://www.youtube.com/",
        "https://youtube.com/",
        "http://youtube.com/",
        "www.youtube.com/",
        "youtube.com/",
    ):
        if lower_alias.startswith(prefix):
            alias = alias[len(prefix) :]
            break
    return alias


def preferred_youtube_channel_reference(channel_id: str, aliases: str = "") -> str:
    return first_channel_alias(aliases) or (channel_id or "").strip()


def preferred_youtube_channel_url(channel_id: str, aliases: str = "") -> str:
    return youtube_channel_url(preferred_youtube_channel_reference(channel_id, aliases))


def youtube_video_url(video_id: str, playlist_id: str = "") -> str:
    video_id = (video_id or "").strip()
    if not video_id:
        return ""
    url = f"https://www.youtube.com/watch?v={urllib.parse.quote(video_id)}"
    if playlist_id:
        url += f"&list={urllib.parse.quote(playlist_id)}"
    return url


def youtube_playlist_url(playlist_id: str) -> str:
    playlist_id = (playlist_id or "").strip()
    return f"https://www.youtube.com/playlist?list={urllib.parse.quote(playlist_id)}" if playlist_id else ""


def archivarix_media_url(video_id: str) -> str:
    return (
        f"https://web.archive.org/web/2oe_/http://wayback-fakeurl.archive.org/yt/{video_id}"
        if video_id
        else ""
    )


def wayback_video_url(video_id: str, capture_at: str | None) -> str:
    if not video_id or not capture_at:
        return ""
    stamp = re.sub(r"[^0-9]", "", capture_at)[:14]
    return f"https://web.archive.org/web/{stamp}/{youtube_video_url(video_id)}" if len(stamp) == 14 else ""


def youtube_channel_ref_from_url(value: str) -> str:
    value = html.unescape((value or "").strip())
    channel_id = youtube_channel_id_from_url(value)
    if channel_id:
        return channel_id
    parsed = urllib.parse.urlparse(value)
    path = parsed.path if parsed.scheme or parsed.netloc else value
    parts = [part for part in path.strip("/").split("/") if part]
    if not parts:
        return ""
    if parts[0].startswith("@"):
        return parts[0]
    if parts[0] in {"c", "user"} and len(parts) > 1:
        return f"{parts[0]}/{parts[1]}"
    return ""


def absolute_url(value: str) -> str:
    value = (value or "").strip()
    if value.startswith("//"):
        return f"https:{value}"
    return value


def youtube_path_url(value: str) -> str:
    if not value:
        return ""
    if value.startswith("http://") or value.startswith("https://"):
        if value.startswith("http://www.youtube.com/") or value.startswith("http://youtube.com/"):
            return "https://" + value[len("http://") :]
        return value
    if value.startswith("/"):
        return f"https://www.youtube.com{value}"
    return ""


def extract_video_id(value: str) -> str:
    parsed = urllib.parse.urlparse(html.unescape(value))
    if parsed.netloc.endswith("youtube.com") and parsed.path == "/watch":
        return (urllib.parse.parse_qs(parsed.query).get("v") or [""])[0]
    if parsed.netloc.endswith("youtube.com") and parsed.path.startswith(("/shorts/", "/embed/")):
        return parsed.path.strip("/").split("/", 1)[1].split("/", 1)[0]
    if parsed.netloc == "youtu.be":
        return parsed.path.strip("/")
    return ""
