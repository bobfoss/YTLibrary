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

from ..links import is_canonical_youtube_channel_id, youtube_channel_id_from_url, youtube_channel_url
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


def _event_payload(text: str) -> dict[str, Any]:
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ArchivarixSearchError("Invalid Archivarix search event")
    return payload


def _compatible_channels(*records: dict[str, Any]) -> bool:
    """Compare like IDs only: an archive row ID is not a YouTube channel ID."""
    external = set()
    internal = set()
    for row in records:
        external.add(str(row.get("channelExternalId") or "").strip())
        external.add(youtube_channel_id_from_url(str(row.get("channelUrl") or "")))
        internal.add(str(row.get("archivarixChannelId") or "").strip())
    return len(external - {""}) <= 1 and len(internal - {""}) <= 1


def _video_channel_ids(video: dict[str, Any]) -> dict[str, str]:
    channel_id = str(video.get("channelId") or "").strip()
    external = str(video.get("channelExternalId") or "").strip()
    if is_canonical_youtube_channel_id(channel_id):
        external = external or channel_id
        channel_id = ""
    return {
        "archivarixChannelId": channel_id,
        "channelExternalId": external,
        "channelUrl": str(video.get("channelUrl") or ""),
    }


def _channel_event(text: str) -> dict[str, str]:
    fields = archivarix_channel_recovery_fields(_event_payload(text))
    return {key: value for key, value in fields.items() if value.strip()}


def _attach_channel(
    video: dict[str, Any],
    resolved: dict[str, str],
    cache: dict[str, dict[str, Any]],
) -> None:
    identity = _video_channel_ids(video)
    internal = identity["archivarixChannelId"]
    cached = cache.get(internal, {}) if internal else {}
    fields = resolved if _compatible_channels(identity, resolved) else {}
    # Do not let a resolution without an archive ID follow every video in the stream.
    if fields and internal:
        resolved.setdefault("archivarixChannelId", internal)
    if _compatible_channels(identity, fields, cached):
        fields = {**cached, **fields}
    if fields and internal:
        cache[internal] = fields
    apply_archivarix_channel_fields(video, fields)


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
    resolved_channel: dict[str, str] = {}
    events = _search_events(
        youtube_url, opener, request_timeout=request_timeout, stream_timeout=stream_timeout, stop_event=stop_event,
    )
    with closing(events):
        for event, payload_text in events:
            if event == "search:channel_resolved":
                resolved_channel = _channel_event(payload_text)
                continue
            if event == "search:channel_update":
                update = _channel_event(payload_text)
                if _compatible_channels(resolved_channel, update):
                    resolved_channel.update(update)
                continue
            if event == "search:video":
                payload = _event_payload(payload_text)
                if not isinstance(payload.get("videoId"), str) or not payload["videoId"].strip():
                    raise ArchivarixSearchError("Missing video ID in Archivarix result")
                _attach_channel(payload, resolved_channel, channel_cache)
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
    expected = channel_id if is_canonical_youtube_channel_id(channel_id) else youtube_channel_id_from_url(channel_id)
    target = {"channelExternalId": expected}
    fields: dict[str, str] = {}
    accepting_updates = True
    try:
        with closing(_search_events(channel_id, opener)) as events:
            for event, payload_text in events:
                if event == "search:channel_resolved":
                    incoming = _channel_event(payload_text)
                    accepting_updates = _compatible_channels(target, fields, incoming)
                    if accepting_updates:
                        fields.update(incoming)
                elif event == "search:channel_update" and accepting_updates:
                    incoming = _channel_event(payload_text)
                    if _compatible_channels(target, fields, incoming):
                        fields.update(incoming)
                elif event == "search:video" and accepting_updates:
                    identity = _video_channel_ids(_event_payload(payload_text))
                    if identity["archivarixChannelId"] and _compatible_channels(target, fields, identity):
                        fields["archivarixChannelId"] = identity["archivarixChannelId"]
                    return fields
                elif event in {"search:complete", "search:error"}:
                    return fields
                if fields.get("channelTitle") and fields.get("channelThumbnailUrl"):
                    return fields
    except (ArchivarixSearchError, ArchivarixQuotaExceeded):
        # Optional identity fallback; only a recovery job can establish a quota hold.
        return {}
    return fields


def archivarix_channel_recovery_fields(payload: dict[str, Any]) -> dict[str, str]:
    channel_id = str(payload.get("channelExternalId") or payload.get("channelId") or "").strip()
    if not channel_id.startswith(("UC", "HC")):
        channel_id = ""
    channel_url = str(payload.get("channelUrl") or "").strip() or youtube_channel_url(channel_id)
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
        "archivarixChannelId": str(
            payload.get("id") or payload.get("internalId") or payload.get("archivarixChannelId") or ""
        ).strip(),
        "channelStatus": str(payload.get("channelStatus") or "").strip(),
        "channelDescription": str(payload.get("channelDescription") or payload.get("description") or ""),
        "channelAliases": ", ".join(str(item) for item in payload.get("channelAliases") or payload.get("aliases") or []),
    }


def apply_archivarix_channel_fields(video: dict[str, Any], channel_fields: dict[str, Any]) -> None:
    for key in ("channelTitle", "channelExternalId", "channelUrl", "channelThumbnailUrl"):
        if not video.get(key) and channel_fields.get(key):
            video[key] = channel_fields[key]
