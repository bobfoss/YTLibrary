"""Bounded host-owned authenticated transport for optional plugins."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
import http.cookiejar
import json
import re
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator, Mapping, NoReturn, Protocol

from .core import YouTubeAuthenticationError, check_youtube_challenge_page
from .my_activity import MyActivityError, _my_activity_opener, _request_headers, _save_refreshed_cookies
from .network import ResponseTooLargeError, read_response_bytes, socks5_proxy_handlers
from .request_pacing import open_with_request_pacing


class PluginAuthenticationError(RuntimeError):
    """A configured authenticated source needs new credentials, not a retry."""

    authentication_required = True


def require_youtube_session(response: object) -> None:
    """Only an explicit sign-out is evidence of rejected YouTube credentials."""
    from .core import walk

    if not isinstance(response, dict):
        raise RuntimeError("YouTube request failed; saved data has been retained")
    if any(node.get("loggedOut") is True for node in walk(response)):
        raise YouTubeAuthenticationError("YouTube session is signed out; refresh the cookie export")


PLUGIN_YOUTUBE_PAGE_BYTES = 16 * 1024 * 1024
PLUGIN_YOUTUBE_REQUEST_BYTES = 64 * 1024
PLUGIN_YOUTUBE_RESPONSE_BYTES = 16 * 1024 * 1024
YOUTUBE_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


@contextmanager
def _describe_oversize(label: str) -> Iterator[None]:
    """Preserve the session-specific messages for the shared reader's limit."""
    try:
        yield
    except ResponseTooLargeError as exc:
        raise RuntimeError(f"{label} exceeds 16 MiB") from exc


class _SessionWorker(Protocol):
    def _interrupt_access_failure(self, failure: YouTubeAuthenticationError) -> NoReturn: ...


current_youtube_worker = ContextVar[_SessionWorker | None]("youtube_worker", default=None)


@contextmanager
def worker_youtube_session() -> Iterator[None]:
    try:
        yield
    except YouTubeAuthenticationError as exc:
        runtime = current_youtube_worker.get()
        if runtime is not None:
            runtime._interrupt_access_failure(exc)
        raise


class PluginYoutubeSession:
    """Authenticated, video-bound YouTube transport without exposed cookies."""

    def __init__(
        self,
        *,
        video_id: str,
        initial_data: dict[str, Any],
        opener: urllib.request.OpenerDirector,
        cookie_jar: http.cookiejar.CookieJar,
        api_key: str,
        client_version: str,
        client_context: dict[str, Any],
        referer: str,
    ) -> None:
        self.video_id = video_id
        self._initial_data = copy.deepcopy(initial_data)
        self._opener = opener
        self._cookie_jar = cookie_jar
        self._api_key = api_key
        self._client_version = client_version
        self._client_context = copy.deepcopy(client_context)
        self._referer = referer
        self._request_lock = threading.Lock()

    @property
    def initial_data(self) -> dict[str, Any]:
        return copy.deepcopy(self._initial_data)

    def request_json(
        self,
        api_path: str,
        payload: Mapping[str, Any],
        *,
        click_tracking_params: str = "",
    ) -> dict[str, Any]:
        """Submit one bounded request with host-owned authentication and no retries."""

        if api_path not in {"get_panel", "next"}:
            raise ValueError(f"Unsupported plugin YouTube API path: {api_path}")
        if not isinstance(payload, Mapping):
            raise TypeError("Plugin YouTube request payload must be an object")
        if "context" in payload:
            raise ValueError("Plugin YouTube request context is host-owned")
        tracking = str(click_tracking_params or "")
        if len(tracking.encode("utf-8")) > 16 * 1024:
            raise ValueError("Plugin YouTube click tracking exceeds 16 KiB")
        context = copy.deepcopy(self._client_context)
        if tracking:
            context["clickTracking"] = {"clickTrackingParams": tracking}
        request_payload = {"context": context, **dict(payload)}
        encoded = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
        if len(encoded) > PLUGIN_YOUTUBE_REQUEST_BYTES:
            raise ValueError("Plugin YouTube request exceeds 64 KiB")

        from .core import request_youtubei_json

        with worker_youtube_session(), self._request_lock, _describe_oversize("Plugin YouTube response"):
            response = request_youtubei_json(
                self._opener,
                self._cookie_jar,
                self._api_key,
                encoded,
                self._referer,
                self._client_version,
                api_path=api_path,
                max_bytes=PLUGIN_YOUTUBE_RESPONSE_BYTES,
            )
            require_youtube_session(response)
        response_size = len(
            json.dumps(response, ensure_ascii=False).encode("utf-8")
        )
        if response_size > PLUGIN_YOUTUBE_RESPONSE_BYTES:
            raise RuntimeError("Plugin YouTube response exceeds 16 MiB")
        return response


def open_youtube_session(
    cookie_file: Path,
    proxy_url: str,
    video_id: str,
    comment_id: str = "",
) -> PluginYoutubeSession:
    normalized_video_id = str(video_id or "").strip()
    if not YOUTUBE_VIDEO_ID.fullmatch(normalized_video_id):
        raise ValueError(
            f"Expected an 11-character YouTube video ID: {normalized_video_id}"
        )
    if not cookie_file.exists():
        raise RuntimeError("Configured YouTube cookie file is unavailable")

    from .core import (
        extract_json_assignment,
        extract_ytcfg,
        load_cookie_jar,
        request_bytes,
        youtube_authentication_error,
        youtube_page_is_authenticated,
        youtube_web_context,
    )

    jar = load_cookie_jar(cookie_file)
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        *socks5_proxy_handlers(proxy_url),
    )
    referer = "https://www.youtube.com/watch?v=" + normalized_video_id
    if comment_id:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,250}", comment_id):
            raise ValueError("Invalid highlighted item ID")
        referer += "&lc=" + urllib.parse.quote(comment_id)
    with _describe_oversize("YouTube watch page"):
        page_body, _content_type = request_bytes(opener, referer, timeout=30, max_bytes=PLUGIN_YOUTUBE_PAGE_BYTES)
    page = page_body.decode("utf-8", "replace")
    check_youtube_challenge_page(page)
    if not youtube_page_is_authenticated(page):
        raise youtube_authentication_error(page, "plugin video session")
    config = extract_ytcfg(page)
    api_key = str(config.get("INNERTUBE_API_KEY") or "")
    client_version = str(config.get("INNERTUBE_CLIENT_VERSION") or "")
    initial_data = extract_json_assignment(page, "ytInitialData")
    if not api_key or not client_version or not initial_data:
        raise RuntimeError("YouTube watch page is missing required session data")
    initial_data_size = len(
        json.dumps(initial_data, ensure_ascii=False).encode("utf-8")
    )
    if initial_data_size > PLUGIN_YOUTUBE_RESPONSE_BYTES:
        raise RuntimeError("YouTube initial data exceeds 16 MiB")
    return PluginYoutubeSession(
        video_id=normalized_video_id,
        initial_data=initial_data,
        opener=opener,
        cookie_jar=jar,
        api_key=api_key,
        client_version=client_version,
        client_context=youtube_web_context(config),
        referer=referer,
    )



class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise RuntimeError("YouTube browse session requires a refreshed cookie export")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PluginYoutubeBrowseSession:
    """Bounded browse-only transport; authentication and origin policy stay in YTL."""

    MAX_BYTES = 16 * 1024 * 1024
    ORIGINS = {"https://www.youtube.com", "https://music.youtube.com"}
    USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"

    def __init__(self, cookie_file: Path, proxy_url: str, origin: str) -> None:
        if origin not in self.ORIGINS:
            raise ValueError("Unsupported YouTube browse origin")
        from .core import load_cookie_jar, youtube_page_is_authenticated

        self._origin = origin
        self._lock = threading.Lock()
        self._jar = load_cookie_jar(cookie_file)
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar), _SameOriginRedirect(), *socks5_proxy_handlers(proxy_url),
        )
        page = self._read(urllib.request.Request(origin + "/", headers={
            "User-Agent": self.USER_AGENT, "Accept-Language": "en-US,en;q=0.9",
        })).decode("utf-8", "replace")
        check_youtube_challenge_page(page)
        if not youtube_page_is_authenticated(page):
            raise YouTubeAuthenticationError("YouTube browse session is signed out; refresh the YouTube cookie export")
        config = {}
        for match in re.finditer(r"ytcfg.set\(\s*(\{)", page):
            try:
                config.update(json.JSONDecoder().raw_decode(page[match.start(1):])[0])
            except ValueError:
                continue
        context = config.get("INNERTUBE_CONTEXT") or {}
        if not context.get("client", {}).get("clientVersion") or not config.get("INNERTUBE_CONTEXT_CLIENT_NAME"):
            raise RuntimeError("YouTube browse page is missing client configuration")
        self._config = config
        self._context = copy.deepcopy(context)
        self._context["client"]["hl"] = "en"

    def _read(self, request: urllib.request.Request) -> bytes:
        with open_with_request_pacing(self._opener, request, timeout=30) as response:
            if urllib.parse.urlsplit(response.geturl()).netloc != urllib.parse.urlsplit(self._origin).netloc:
                raise RuntimeError("YouTube browse session requires a refreshed cookie export")
            with _describe_oversize("YouTube browse response"):
                return read_response_bytes(response, max_bytes=self.MAX_BYTES)

    def browse(self, *, browse_id: str = "", continuation: str = "") -> dict:
        from .core import check_youtube_challenge_response, sapisid_auth_header

        if bool(browse_id) == bool(continuation):
            raise ValueError("Supply either a browse ID or a continuation")
        payload = {"context": self._context, **({"browseId": browse_id} if browse_id else {"continuation": continuation})}
        body = json.dumps(payload).encode("utf-8")
        if len(body) > 65536:
            raise ValueError("YouTube browse request exceeds 64 KiB")
        with self._lock:
            headers = {
                "Content-Type": "application/json", "Origin": self._origin, "X-Origin": self._origin,
                "Referer": self._origin + "/", "User-Agent": self.USER_AGENT,
                "X-Youtube-Client-Name": str(self._config["INNERTUBE_CONTEXT_CLIENT_NAME"]),
                "X-Youtube-Client-Version": self._context["client"]["clientVersion"],
                "Authorization": sapisid_auth_header(self._jar, self._origin),
            }
            if "SESSION_INDEX" in self._config:
                headers["X-Goog-AuthUser"] = str(self._config["SESSION_INDEX"])
            if self._config.get("DELEGATED_SESSION_ID"):
                headers["X-Goog-PageId"] = self._config["DELEGATED_SESSION_ID"]
            url = self._origin + "/youtubei/v1/browse?key=" + urllib.parse.quote(self._config.get("INNERTUBE_API_KEY", ""))
            response = json.loads(self._read(urllib.request.Request(url, data=body, headers=headers)))
        with worker_youtube_session():
            if isinstance(response, dict):
                check_youtube_challenge_response(response)
            require_youtube_session(response)
            if response.get("error"):
                raise RuntimeError("YouTube browse request failed; saved data has been retained")
        return response


class PluginMyActivitySession:
    """Keep cookie ownership, proxy policy and response limits in the host."""

    def __init__(self, cookie_file: Path, proxy_url: str) -> None:
        try:
            self._session = _my_activity_opener(cookie_file, proxy_url)
        except MyActivityError:
            raise PluginAuthenticationError("My Activity requires a valid Google cookie export") from None
        self._lock = threading.Lock()

    def request_text(self, path: str, fields: Mapping[str, str] | None = None) -> str:
        parsed = urllib.parse.urlsplit(path)
        if parsed.scheme or parsed.netloc or not path.startswith("/") or "\\" in path:
            raise ValueError("My Activity requests must use a relative service path")
        if fields is None:
            allowed = parsed.path == "/page" or parsed.path.startswith("/product/")
        else:
            allowed = parsed.path == "/_/FootprintsMyactivityUi/data/batchexecute"
        if not allowed:
            raise ValueError("Unsupported My Activity request path")
        body = urllib.parse.urlencode(dict(fields)).encode() if fields is not None else None
        if body is not None and len(body) > 65536:
            raise ValueError("My Activity request exceeds 64 KiB")
        request = urllib.request.Request(
            "https://myactivity.google.com" + path,
            data=body,
            headers={
                **_request_headers(),
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Origin": "https://myactivity.google.com",
                "Referer": "https://myactivity.google.com/",
                "X-Same-Domain": "1",
            },
        )
        with self._lock, open_with_request_pacing(self._session.opener, request, timeout=30) as response:
            if urllib.parse.urlsplit(response.geturl()).hostname != "myactivity.google.com":
                raise PluginAuthenticationError("My Activity requires a refreshed Google cookie export")
            with _describe_oversize("My Activity response"):
                data = read_response_bytes(response, max_bytes=16 * 1024 * 1024)
        return data.decode("utf-8", "replace")

    def __enter__(self) -> PluginMyActivitySession:
        return self

    def youtube_watch_pages(self) -> Iterator[dict[str, Any]]:
        """Yield bounded exact-watch projections; callers own selection and storage."""
        from dataclasses import asdict, replace
        from .my_activity import (
            parse_my_activity_bootstrap, parse_my_activity_continuation_response,
            _continuation_request,
        )

        try:
            page, session = parse_my_activity_bootstrap(self.request_text("/product/youtube?hl=en"), allow_empty=True)
        except MyActivityError as exc:
            if "signed-out" in str(exc):
                raise PluginAuthenticationError("My Activity requires a refreshed Google cookie export") from None
            raise
        template = copy.deepcopy(session.request_template)
        template[2] = 1000
        session = replace(session, request_template=template)
        seen = set()
        while True:
            yield {"events": [asdict(event) for event in page.events],
                   "complete": not bool(page.continuation_token), "activityRecords": page.activity_records}
            token = page.continuation_token
            if not token:
                return
            if token in seen:
                raise RuntimeError("My Activity repeated a continuation; history remains incomplete")
            seen.add(token)
            request = _continuation_request(session, token)
            parsed = urllib.parse.urlsplit(request.full_url)
            fields = {key: values[0] for key, values in urllib.parse.parse_qs(request.data.decode()).items()}
            page = parse_my_activity_continuation_response(
                self.request_text(parsed.path + "?" + parsed.query, fields), session.rpc_id,
            )

    def __exit__(self, *_args: object) -> None:
        _save_refreshed_cookies(self._session)
