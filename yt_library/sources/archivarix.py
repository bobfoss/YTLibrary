"""Archivarix search transport and result readers. No queue or database access."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import closing
import json
import re
import threading
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from ..network import network_opener
from ..request_pacing import open_with_request_pacing


_ORIGIN = "https://tube.archivarix.net"
_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
)
_QUOTA_MESSAGE = "Archivarix daily search limit reached"


class ArchivarixSearchError(OSError):
    """A search could not start or ended without a terminal result."""


class ArchivarixQuotaExceeded(RuntimeError):
    """The account has exhausted its daily search quota."""


def _headers(query: str, accept: str) -> dict[str, str]:
    return {
        "User-Agent": _BROWSER,
        "Accept": accept,
        "Referer": f"{_ORIGIN}/?q={urllib.parse.quote(query)}",
    }


def archivarix_search_deleted(
    query: str,
    page_size: int = 50,
    opener: urllib.request.OpenerDirector | None = None,
) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode(
        {"q": query, "page": "1", "pageSize": str(page_size), "status": "deleted"}
    )
    request = urllib.request.Request(f"{_ORIGIN}/api/fts?{params}", headers=_headers(query, "application/json"))
    with open_with_request_pacing(opener or network_opener(), request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    videos = payload.get("data", {}).get("videos", [])
    return videos if isinstance(videos, list) else []


def archivarix_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return True
        return "timed out" in str(reason).lower()


def archivarix_quota_message_from_text(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text or "").strip().lower()
    if "limit reached" in normalized or "searches per day" in normalized:
        return _QUOTA_MESSAGE
    return ""


def archivarix_http_error_message(exc: urllib.error.HTTPError) -> str:
    if exc.code == 429:
        return _QUOTA_MESSAGE
    try:
        body = exc.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    return archivarix_quota_message_from_text(body)


def _search_events(
    query: str,
    opener: urllib.request.OpenerDirector | None,
    *,
    request_timeout: float = 20,
    stream_timeout: float = 25,
    stop_event: threading.Event | None = None,
) -> Generator[tuple[str, str], None, None]:
    """Share a single opener across both requests. Callers own completion policy."""
    opener = opener or network_opener()
    request = urllib.request.Request(
        f"{_ORIGIN}/api/search",
        data=json.dumps({"query": query}).encode("utf-8"),
        headers={
            "User-Agent": _BROWSER,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": f"{_ORIGIN}/",
        },
        method="POST",
    )
    with open_with_request_pacing(opener, request, timeout=request_timeout) as response:
        text = response.read().decode("utf-8", "replace")
    if quota := archivarix_quota_message_from_text(text):
        raise ArchivarixQuotaExceeded(quota)
    result = json.loads(text)
    session = result.get("data") if isinstance(result, dict) else None
    endpoint = session.get("sseEndpointUrl") if isinstance(session, dict) else None
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ArchivarixSearchError("Archivarix did not provide a search stream")
    stream = urllib.request.Request(
        urllib.parse.urljoin(_ORIGIN, endpoint), headers=_headers(query, "text/event-stream"),
    )
    event = ""
    with open_with_request_pacing(opener, stream, timeout=stream_timeout) as response:
        for raw in response:
            if stop_event and stop_event.is_set():
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                event = ""
            elif line.startswith("event:"):
                event = line.partition(":")[2].strip()
            elif line.startswith("data:"):
                yield event, line.partition(":")[2].strip()


def archivarix_lookup_video(
    video_id: str,
    opener: urllib.request.OpenerDirector | None = None,
    channel_cache: dict[str, dict[str, Any]] | None = None,
    stop_event: threading.Event | None = None,
    request_timeout: int = 20,
    stream_timeout: int = 25,
) -> dict[str, Any] | None:
    if stop_event and stop_event.is_set():
        return None
    channel_cache = channel_cache if channel_cache is not None else {}
    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    resolved_channel: dict[str, Any] = {}
    events = _search_events(
        youtube_url, opener, request_timeout=request_timeout, stream_timeout=stream_timeout, stop_event=stop_event,
    )
    with closing(events):
        for event, payload_text in events:
            if event == "search:channel_resolved":
                payload = json.loads(payload_text)
                resolved_channel = archivarix_channel_recovery_fields(payload)
                continue
            if event == "search:channel_update":
                payload = json.loads(payload_text)
                resolved_channel.update(archivarix_channel_recovery_fields(payload))
                continue
            if event == "search:video":
                payload = json.loads(payload_text)
                internal_channel_id = str(payload.get("channelId") or "")
                cached_channel = channel_cache.get(internal_channel_id, {}) if internal_channel_id else {}
                channel_fields = dict(cached_channel)
                channel_fields.update({k: v for k, v in resolved_channel.items() if v})
                if internal_channel_id and channel_fields:
                    channel_cache[internal_channel_id] = channel_fields
                apply_archivarix_channel_fields(payload, channel_fields)
                if payload.get("videoId") == video_id:
                    return payload
            if event == "search:complete":
                return None
            if event == "search:error":
                quota_message = archivarix_quota_message_from_text(payload_text)
                if quota_message:
                    raise ArchivarixQuotaExceeded(quota_message)
                raise ArchivarixSearchError("Archivarix reported a search failure")
    if stop_event and stop_event.is_set():
        return None
    raise ArchivarixSearchError("Archivarix search ended before completion")


def archivarix_lookup_channel(
    channel_id: str,
    opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any]:
    if not channel_id:
        return {}
    fields: dict[str, Any] = {}
    try:
        with closing(_search_events(channel_id, opener)) as events:
            for event, payload_text in events:
                if event in {"search:channel_resolved", "search:channel_update"}:
                    payload = json.loads(payload_text)
                    fields.update({k: v for k, v in archivarix_channel_recovery_fields(payload).items() if v})
                    status = str(payload.get("channelStatus") or "").strip()
                    if status:
                        fields["channelStatus"] = status
                    internal_id = str(payload.get("id") or payload.get("internalId") or "").strip()
                    if internal_id:
                        fields["archivarixChannelId"] = internal_id
                    if fields.get("channelTitle") and fields.get("channelThumbnailUrl"):
                        return fields
                    continue
                if event == "search:video":
                    payload = json.loads(payload_text)
                    internal_id = str(payload.get("channelId") or "").strip()
                    if internal_id:
                        fields["archivarixChannelId"] = internal_id
                    return fields
                if event in {"search:complete", "search:error"}:
                    return fields
    except (ArchivarixSearchError, ArchivarixQuotaExceeded):
        # Optional identity fallback; only a recovery job can establish a quota hold.
        return {}
    return fields


def archivarix_channel_recovery_fields(payload: dict[str, Any]) -> dict[str, Any]:
    channel_id = str(payload.get("channelId") or "")
    if channel_id and not channel_id.startswith("UC"):
        channel_id = ""
    channel_url = str(payload.get("channelUrl") or "")
    if not channel_url and channel_id:
        channel_url = f"https://www.youtube.com/channel/{channel_id}"
    thumbnail_url = str(
        payload.get("thumbnailUrl")
        or payload.get("avatarLocalUrl")
        or payload.get("channelThumbnailUrl")
        or payload.get("channelAvatarLocalUrl")
        or ""
    )
    if thumbnail_url.startswith("/"):
        thumbnail_url = urllib.parse.urljoin(_ORIGIN, thumbnail_url)
    return {
        "channelTitle": str(payload.get("channelTitle") or payload.get("channel") or ""),
        "channelExternalId": channel_id,
        "channelUrl": channel_url,
        "channelThumbnailUrl": thumbnail_url,
        "archivarixChannelId": str(payload.get("archivarixChannelId") or payload.get("internalId") or ""),
        "channelDescription": str(payload.get("channelDescription") or payload.get("description") or ""),
        "channelAliases": ", ".join(str(item) for item in payload.get("channelAliases") or payload.get("aliases") or []),
    }


def apply_archivarix_channel_fields(video: dict[str, Any], channel_fields: dict[str, Any]) -> None:
    for key in ("channelTitle", "channelExternalId", "channelUrl", "channelThumbnailUrl"):
        if not video.get(key) and channel_fields.get(key):
            video[key] = channel_fields[key]
