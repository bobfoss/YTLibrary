"""Collect exact YouTube watch events from the signed-in Google My Activity page."""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator

from ..cookie_files import (
    CookieFileVersion, cookie_version, matches_cookie_domain, read_netscape_jar, save_rotated_cookies,
)
from ..network import read_response_bytes, socks5_proxy_handlers
from ..request_pacing import open_with_request_pacing


MY_ACTIVITY_ORIGIN = "https://myactivity.google.com"
MY_ACTIVITY_YOUTUBE_PATH = "/product/youtube?hl=en"
MY_ACTIVITY_YOUTUBE_URL = MY_ACTIVITY_ORIGIN + MY_ACTIVITY_YOUTUBE_PATH
MY_ACTIVITY_CONTINUATION_PATH = "/_/FootprintsMyactivityUi/data/batchexecute"
_CALLBACK_MARKER = "AF_initDataCallback("
_DATA_PATTERN = re.compile(r"\bdata\s*:\s*")
_CALLBACK_KEY_PATTERN = re.compile(r"\bkey\s*:\s*['\"]([^'\"]+)['\"]")
_WIZ_GLOBAL_PATTERN = re.compile(r"\bWIZ_global_data\s*=\s*")
_REQUEST_PATTERN = re.compile(r"\brequest\s*:\s*")
_MIN_ACTIVITY_TIMESTAMP_US = 946_684_800_000_000
_MAX_ACTIVITY_TIMESTAMP_US = 4_102_444_800_000_000


class MyActivityError(RuntimeError):
    """Base class for actionable My Activity collection failures."""


class MyActivityAuthenticationError(MyActivityError):
    """The export is unusable or Google explicitly requested a new sign-in."""


@dataclass(frozen=True)
class MyActivityPage:
    events: list[MyActivityWatchEvent]
    subscription_events: list[MyActivitySubscriptionEvent]
    continuation_token: str
    activity_records: int
    record_ids: frozenset[str]


@dataclass(frozen=True)
class MyActivitySession:
    rpc_id: str
    request_template: list[Any]
    f_sid: str
    bl: str
    at: str


@dataclass(frozen=True)
class MyActivityHttpSession:
    opener: Any
    cookie_jar: http.cookiejar.MozillaCookieJar
    cookie_path: Path
    original_version: CookieFileVersion


@dataclass(frozen=True)
class MyActivityWatchEvent:
    event_id: str
    video_id: str
    watched_at: str
    title: str
    url: str
    source: str = "google_my_activity"


@dataclass(frozen=True)
class MyActivitySubscriptionEvent:
    event_id: str
    channel_id: str
    subscribed_at: str
    title: str
    url: str
    source: str = "google_my_activity"


def _balanced_json_value(text: str, start: int) -> tuple[str, int]:
    while start < len(text) and text[start].isspace():
        start += 1
    if start >= len(text) or text[start] not in "[{":
        raise MyActivityError("My Activity callback did not contain a JSON object or array")

    opening = text[start]
    closing = "]" if opening == "[" else "}"
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return text[start : index + 1], index + 1
    raise MyActivityError("My Activity callback contained an incomplete JSON value")


def _callback_entries(page_text: str) -> Iterator[tuple[str, Any]]:
    search_from = 0
    while True:
        callback_at = page_text.find(_CALLBACK_MARKER, search_from)
        if callback_at < 0:
            return
        header_start = callback_at + len(_CALLBACK_MARKER)
        header = page_text[header_start : header_start + 500]
        key_match = _CALLBACK_KEY_PATTERN.search(header)
        data_match = _DATA_PATTERN.search(header)
        search_from = header_start
        if not key_match or not data_match:
            continue
        value_start = header_start + data_match.end()
        try:
            raw_value, search_from = _balanced_json_value(page_text, value_start)
            yield key_match.group(1), json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise MyActivityError(
                f"My Activity callback data was not valid JSON: {exc.msg}"
            ) from exc


def _nested_lists(value: Any) -> Iterator[list[Any]]:
    stack = [value]
    while stack:
        current = stack.pop()
        if not isinstance(current, list):
            continue
        yield current
        stack.extend(reversed(current))


def _string_leaves(value: Any) -> Iterator[str]:
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            yield current
        elif isinstance(current, list):
            stack.extend(reversed(current))


def _youtube_video_id(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if hostname == "youtu.be":
        return parsed.path.strip("/").split("/", 1)[0]
    if hostname == "youtube.com" or hostname.endswith(".youtube.com"):
        return urllib.parse.parse_qs(parsed.query).get("v", [""])[0]
    return ""


def _youtube_channel_id(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host.endswith(("youtube.com", "youtu.be")):
        return ""
    parts = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "channel" and parts[1].startswith("UC"):
        return parts[1]
    if parts and parts[0].startswith("@"):
        return parts[0]
    if len(parts) >= 2 and parts[0] in {"c", "user"}:
        return f"{parts[0]}/{parts[1]}"
    return ""


def _activity_timestamp(timestamp_us: int) -> str:
    seconds, microseconds = divmod(timestamp_us, 1_000_000)
    value = datetime.fromtimestamp(seconds, timezone.utc).replace(
        microsecond=microseconds
    )
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _activity_event_id(kind: str, subject_id: str, occurred_at: str) -> str:
    payload = f"{kind}\x1f{subject_id}\x1f{occurred_at}"
    digest = hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()
    return f"my_activity:{digest}"


def _normalized_text(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-16", errors="surrogatepass").decode(
            "utf-16", errors="replace"
        )
    return value


def _record_action(record: list[Any]) -> tuple[int, list[str]] | None:
    if len(record) <= 9:
        return None
    timestamp_us, action = record[4], record[9]
    if (
        isinstance(timestamp_us, bool)
        or not isinstance(timestamp_us, int)
        or not (_MIN_ACTIVITY_TIMESTAMP_US <= timestamp_us <= _MAX_ACTIVITY_TIMESTAMP_US)
        or not isinstance(action, list)
    ):
        return None
    return timestamp_us, list(_string_leaves(action))


def _action_target(
    values: list[str], extract: Callable[[str], str],
) -> tuple[str, str]:
    for value in values:
        if value.startswith(("https://", "http://")) and (subject := extract(value)):
            return value, subject
    return "", ""


def _watch_event(timestamp_us: int, values: list[str]) -> MyActivityWatchEvent | None:
    if not any(value.casefold() == "watched" for value in values):
        return None
    url, video_id = _action_target(values, _youtube_video_id)
    if not video_id:
        return None
    title = next(
        (
            value
            for value in values
            if value != url and value.casefold() != "watched"
        ),
        "",
    )
    watched_at = _activity_timestamp(timestamp_us)
    return MyActivityWatchEvent(
        event_id=_activity_event_id("watch", video_id, watched_at),
        video_id=video_id,
        watched_at=watched_at,
        title=_normalized_text(title),
        url=_normalized_text(url),
    )


def _subscription_event(timestamp_us: int, values: list[str]) -> MyActivitySubscriptionEvent | None:
    action_values = {
        value.casefold().rstrip(":")
        for value in values
        if not value.startswith(("https://", "http://"))
    }
    if not any(
        value == "subscribed to" or value.startswith("subscribed to ")
        for value in action_values
    ):
        return None
    url, channel_id = _action_target(values, _youtube_channel_id)
    if not channel_id:
        return None
    title = next(
        (
            value
            for value in values
            if value != url
            and not value.casefold().rstrip(":").startswith("subscribed to")
            and not value.startswith(("https://", "http://"))
        ),
        "",
    )
    subscribed_at = _activity_timestamp(timestamp_us)
    return MyActivitySubscriptionEvent(
        event_id=_activity_event_id("subscription", channel_id, subscribed_at),
        channel_id=channel_id,
        subscribed_at=subscribed_at,
        title=_normalized_text(title),
        url=_normalized_text(url),
    )


def _ordered_events(
    watches: Iterable[MyActivityWatchEvent],
    subscriptions: Iterable[MyActivitySubscriptionEvent],
) -> tuple[list[MyActivityWatchEvent], list[MyActivitySubscriptionEvent]]:
    """Later evidence for the same occurrence wins; use stable newest-first ordering."""
    by_watch = {event.event_id: event for event in watches}
    by_subscription = {event.event_id: event for event in subscriptions}
    return (
        sorted(by_watch.values(), key=lambda event: (event.watched_at, event.event_id), reverse=True),
        sorted(by_subscription.values(), key=lambda event: (event.subscribed_at, event.event_id), reverse=True),
    )


def activity_events(
    pages: Sequence[MyActivityPage],
) -> tuple[list[MyActivityWatchEvent], list[MyActivitySubscriptionEvent]]:
    return _ordered_events(
        (event for page in pages for event in page.events),
        (event for page in pages for event in page.subscription_events),
    )


def _record_id(record: Any) -> str:
    if not isinstance(record, list) or len(record) <= 5:
        return ""
    token = record[5]
    if not isinstance(token, str) or not token:
        return ""
    # Google can reuse a token across distinct YouTube and Music occurrences.
    timestamp = record[4]
    identity = json.dumps([token, timestamp], separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()


def _activity_page_from_payload(payload: Any) -> MyActivityPage:
    if payload == []:
        payload = [None, None]
    if (
        not isinstance(payload, list)
        or len(payload) < 2
        or payload[0] is not None
        and not isinstance(payload[0], list)
        or payload[1] is not None
        and not isinstance(payload[1], str)
    ):
        raise MyActivityError("My Activity returned an unexpected activity-page shape")

    records = payload[0] or []
    record_ids = frozenset(
        record_id for record in records if (record_id := _record_id(record))
    )
    if len(record_ids) != len(records):
        raise MyActivityError(
            "My Activity returned activity rows with missing or duplicate stable tokens"
        )

    watches = []
    subscriptions = []
    for record in records:
        action = _record_action(record)
        if action is None:
            continue
        if event := _watch_event(*action):
            watches.append(event)
        if subscription := _subscription_event(*action):
            subscriptions.append(subscription)

    events, subscription_events = _ordered_events(watches, subscriptions)
    return MyActivityPage(
        events=events,
        subscription_events=subscription_events,
        continuation_token=payload[1] or "",
        activity_records=len(records),
        record_ids=record_ids,
    )


def parse_saved_activity_page(
    page_text: str,
    *,
    require_watch_events: bool = False,
) -> MyActivityPage:
    found_callback = False
    for _, payload in _callback_entries(page_text):
        found_callback = True
        try:
            page = _activity_page_from_payload(payload)
        except MyActivityError:
            continue
        if page.record_ids and (page.events or not require_watch_events):
            return page
    if not found_callback:
        raise MyActivityError(
            "No My Activity bootstrap payload was found; the cookies may be expired "
            "or Google may have changed the page"
        )
    if require_watch_events:
        raise MyActivityError(
            "The My Activity bootstrap payload contained no YouTube watch events"
        )
    raise MyActivityError("The My Activity bootstrap payload contained no activity rows")


def parse_my_activity_watch_events(page_text: str) -> list[MyActivityWatchEvent]:
    """Parse exact watched-event records from My Activity bootstrap callbacks."""

    return parse_saved_activity_page(page_text, require_watch_events=True).events


def parse_my_activity_subscription_events(
    page_text: str,
) -> list[MyActivitySubscriptionEvent]:
    """Parse exact channel-subscription records from My Activity callbacks."""

    return parse_saved_activity_page(page_text).subscription_events


def _data_service_request(page_text: str, data_key: str) -> tuple[str, list[Any]]:
    pattern = re.compile(
        rf"['\"]?{re.escape(data_key)}['\"]?\s*:\s*\{{\s*"
        rf"id\s*:\s*['\"]([^'\"]+)['\"]"
    )
    match = pattern.search(page_text)
    if not match:
        raise MyActivityError("My Activity did not expose its history RPC metadata")
    request_match = _REQUEST_PATTERN.search(page_text, match.end(), match.end() + 2000)
    if not request_match:
        raise MyActivityError("My Activity history RPC metadata had no request template")
    raw_request, _ = _balanced_json_value(page_text, request_match.end())
    try:
        request_template = json.loads(raw_request)
    except json.JSONDecodeError as exc:
        raise MyActivityError("My Activity history request template was invalid") from exc
    if (
        not isinstance(request_template, list)
        or len(request_template) < 2
        or request_template[1] is not None
    ):
        raise MyActivityError("My Activity history request template changed shape")
    if "youtube" not in set(_string_leaves(request_template)):
        raise MyActivityError("My Activity history request no longer targets YouTube")
    return match.group(1), request_template


def _wiz_global_data(page_text: str) -> dict[str, Any]:
    match = _WIZ_GLOBAL_PATTERN.search(page_text)
    if not match:
        raise MyActivityError("My Activity did not expose its signed-in RPC session data")
    raw_value, _ = _balanced_json_value(page_text, match.end())
    try:
        value = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise MyActivityError("My Activity RPC session data was invalid") from exc
    if not isinstance(value, dict):
        raise MyActivityError("My Activity RPC session data changed shape")
    return value


def _check_login_shell(text: str) -> None:
    if re.search(r"""(?:^|https://accounts\.google\.com/)ServiceLogin(?:$|[?/#'"])""", text.strip()):
        raise MyActivityAuthenticationError(
            "Google returned a signed-out My Activity shell; refresh the google.com cookie export"
        )


def parse_my_activity_bootstrap(
    page_text: str,
    *,
    allow_empty: bool = False,
) -> tuple[MyActivityPage, MyActivitySession]:
    """Parse the first activity page and the dynamic continuation parameters."""

    page = None
    rpc_id = ""
    request_template: list[Any] = []
    for data_key, payload in _callback_entries(page_text):
        try:
            candidate_page = _activity_page_from_payload(payload)
            candidate_rpc_id, candidate_request = _data_service_request(
                page_text,
                data_key,
            )
        except MyActivityError:
            continue
        if not candidate_page.record_ids and not allow_empty:
            continue
        page = candidate_page
        rpc_id = candidate_rpc_id
        request_template = candidate_request
        break
    if page is None:
        _check_login_shell(page_text)
        raise MyActivityError(
            "My Activity did not expose a YouTube activity page with continuation metadata"
        )
    wiz_data = _wiz_global_data(page_text)
    values = {name: wiz_data.get(name) for name in ("FdrFJe", "cfb2h", "SNlM0e")}
    if not all(isinstance(value, str) and value for value in values.values()):
        raise MyActivityError("My Activity signed-in RPC session data was incomplete")
    return page, MyActivitySession(
        rpc_id=rpc_id,
        request_template=request_template,
        f_sid=values["FdrFJe"],
        bl=values["cfb2h"],
        at=values["SNlM0e"],
    )


def parse_my_activity_continuation_response(
    response_text: str,
    rpc_id: str,
) -> MyActivityPage:
    """Parse Google's framed batchexecute response for one history page."""

    text = response_text
    if text.startswith(")]}'"):
        newline_at = text.find("\n")
        text = text[newline_at + 1 :] if newline_at >= 0 else ""
    for line in text.splitlines():
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            continue
        for row in _nested_lists(frame):
            if (
                len(row) >= 3
                and row[0] == "wrb.fr"
                and row[1] == rpc_id
                and isinstance(row[2], str)
            ):
                try:
                    payload = json.loads(row[2])
                except json.JSONDecodeError as exc:
                    raise MyActivityError(
                        "My Activity continuation payload was invalid JSON"
                    ) from exc
                return _activity_page_from_payload(payload)
    _check_login_shell(response_text)
    raise MyActivityError("My Activity continuation response contained no history data")


def _my_activity_opener(
    cookie_path: Path,
    proxy_url: str = "",
) -> MyActivityHttpSession:
    if not cookie_path.is_file():
        raise MyActivityAuthenticationError(f"My Activity cookie file not found: {cookie_path}")
    try:
        version = cookie_version(cookie_path)
        cookie_jar = read_netscape_jar(cookie_path, include_expired=False)
        if version != cookie_version(cookie_path):
            raise MyActivityError("My Activity cookies changed while loading; retry with the current export")
    except http.cookiejar.LoadError as exc:
        raise MyActivityAuthenticationError("Invalid Netscape-format My Activity cookies") from exc
    except OSError as exc:
        raise MyActivityError("Could not read My Activity cookies; retry when the export is accessible") from exc
    if not any(matches_cookie_domain(cookie.domain, ("google.com",)) for cookie in cookie_jar):
        raise MyActivityAuthenticationError(
            "The My Activity cookie export contains no google.com cookies; "
            "a youtube.com-only export cannot authenticate this page"
        )
    return MyActivityHttpSession(
        opener=urllib.request.build_opener(
            *socks5_proxy_handlers(proxy_url),
            urllib.request.HTTPCookieProcessor(cookie_jar)
        ),
        cookie_jar=cookie_jar,
        cookie_path=cookie_path,
        original_version=version,
    )


def _save_refreshed_cookies(session: MyActivityHttpSession) -> bool:
    """Persist server-issued cookie rotation without overwriting a newer Admin upload."""

    return save_rotated_cookies(session.cookie_jar, session.cookie_path, session.original_version)


def _request_headers() -> dict[str, str]:
    return {
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/138.0.0.0 Safari/537.36"
        ),
    }


def _check_activity_origin(url: str) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
        secure = parsed.scheme == "https" and parsed.port in (None, 443)
    except ValueError as exc:
        raise MyActivityError("Invalid My Activity response location") from exc
    if secure and parsed.hostname == "accounts.google.com":
        raise MyActivityAuthenticationError(
            "Google redirected the My Activity request to sign-in; refresh the cookie export"
        )
    if not secure or parsed.hostname != "myactivity.google.com":
        raise MyActivityError("Unexpected My Activity response location")


def request_activity_text(
    opener: Any,
    request: urllib.request.Request,
    *,
    timeout: float,
    max_bytes: int | None = None,
) -> str:
    label = "Google My Activity continuation" if request.data is not None else "Google My Activity"
    try:
        with open_with_request_pacing(opener, request, timeout=timeout) as response:
            _check_activity_origin(response.geturl())
            data = read_response_bytes(response, max_bytes=max_bytes)
            charset = response.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as exc:
        exc.close()
        raise MyActivityError(f"{label} request failed with HTTP {exc.code}") from exc
    except OSError as exc:
        raise MyActivityError(f"Could not fetch {label}: {exc}") from exc
    try:
        return data.decode(charset, errors="replace")
    except LookupError as exc:
        raise MyActivityError(f"{label} returned an unsupported encoding") from exc


def _fetch_my_activity_page(opener: Any, *, timeout: float) -> str:
    request = urllib.request.Request(MY_ACTIVITY_YOUTUBE_URL, headers=_request_headers())
    return request_activity_text(opener, request, timeout=timeout)


def activity_continuation_form(
    session: MyActivitySession, continuation_token: str, *, page_size: int | None = None,
) -> tuple[str, dict[str, str]]:
    request_arguments = session.request_template.copy()
    request_arguments[1] = continuation_token
    if page_size is not None:
        if len(request_arguments) < 3:
            raise MyActivityError("My Activity history request has no page-size field")
        request_arguments[2] = page_size
    rpc_envelope = [[[
        session.rpc_id,
        json.dumps(request_arguments, ensure_ascii=False, separators=(",", ":")),
        None,
        "generic",
    ]]]
    query = urllib.parse.urlencode(
        {
            "rpcids": session.rpc_id,
            "source-path": "/product/youtube",
            "f.sid": session.f_sid,
            "bl": session.bl,
            "hl": "en",
            "_reqid": str(int(time.time() * 1000) % 1_000_000),
            "rt": "c",
        }
    )
    return f"{MY_ACTIVITY_CONTINUATION_PATH}?{query}", {
        "f.req": json.dumps(rpc_envelope, ensure_ascii=False, separators=(",", ":")),
        "at": session.at,
    }


def _continuation_request(
    session: MyActivitySession,
    continuation_token: str,
) -> urllib.request.Request:
    path, fields = activity_continuation_form(session, continuation_token)
    return urllib.request.Request(
        MY_ACTIVITY_ORIGIN + path,
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        method="POST",
        headers={
            **_request_headers(),
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Origin": MY_ACTIVITY_ORIGIN,
            "Referer": MY_ACTIVITY_YOUTUBE_URL,
            "X-Same-Domain": "1",
        },
    )


def _fetch_my_activity_continuation(
    opener: Any,
    session: MyActivitySession,
    continuation_token: str,
    *,
    timeout: float,
) -> MyActivityPage:
    request = _continuation_request(session, continuation_token)
    text = request_activity_text(opener, request, timeout=timeout)
    return parse_my_activity_continuation_response(text, session.rpc_id)


def iter_activity_pages(
    first_page: MyActivityPage,
    fetch_next: Callable[[str], MyActivityPage],
) -> Iterator[MyActivityPage]:
    """Check progress before publishing a page, without prefetching the next one."""
    seen_record_ids = set(first_page.record_ids)
    seen_tokens: set[str] = set()
    page = first_page
    yield page
    while token := page.continuation_token:
        seen_tokens.add(token)
        page = fetch_next(token)
        if page.continuation_token in seen_tokens:
            raise MyActivityError("My Activity returned a continuation loop; collection stopped")
        if page.activity_records and page.record_ids.issubset(seen_record_ids):
            raise MyActivityError("My Activity continuation returned no new activity records; collection stopped")
        if page.continuation_token and not page.activity_records:
            raise MyActivityError("My Activity returned an empty non-terminal continuation page")
        seen_record_ids.update(page.record_ids)
        yield page


def _follow_my_activity_continuations(
    first_page: MyActivityPage,
    fetch_next: Callable[[str], MyActivityPage],
    *,
    max_pages: int,
) -> list[MyActivityPage]:
    if max_pages < 1:
        raise MyActivityError("--max-pages must be at least 1")
    return list(islice(iter_activity_pages(first_page, fetch_next), max_pages))


def fetch_my_activity_pages(
    cookie_path: Path,
    *,
    max_pages: int = 1,
    timeout: float = 30.0,
    proxy_url: str = "",
) -> list[MyActivityPage]:
    """Fetch a bounded sequence of signed-in My Activity history pages."""

    http_session = _my_activity_opener(cookie_path, proxy_url)
    page_text = _fetch_my_activity_page(http_session.opener, timeout=timeout)
    first_page, session = parse_my_activity_bootstrap(page_text)
    pages = _follow_my_activity_continuations(
        first_page,
        lambda token: _fetch_my_activity_continuation(
            http_session.opener,
            session,
            token,
            timeout=timeout,
        ),
        max_pages=max_pages,
    )
    _save_refreshed_cookies(http_session)
    return pages
