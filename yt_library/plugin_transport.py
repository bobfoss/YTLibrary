"""Bounded host-owned authenticated transport for optional plugins."""

from __future__ import annotations

import copy
import json
import re
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator, Mapping

from .my_activity import MyActivityError, _my_activity_opener, _request_headers, _save_refreshed_cookies
from .request_pacing import open_with_request_pacing


class PluginAuthenticationError(RuntimeError):
    """A configured authenticated source needs new credentials, not a retry."""

    authentication_required = True


def require_youtube_session(response: object) -> None:
    """Only an explicit sign-out is evidence of rejected YouTube credentials."""
    from .core import YouTubeAuthenticationError, walk

    if not isinstance(response, dict):
        raise RuntimeError("YouTube request failed; saved data has been retained")
    if any(node.get("loggedOut") is True for node in walk(response)):
        raise YouTubeAuthenticationError("YouTube session is signed out; refresh the cookie export")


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
        from .core import YouTubeAuthenticationError, check_youtube_challenge_page, load_cookie_jar, youtube_page_is_authenticated
        from .network import socks5_proxy_handlers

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
            body = response.read(self.MAX_BYTES + 1)
        if len(body) > self.MAX_BYTES:
            raise RuntimeError("YouTube browse response exceeds 16 MiB")
        return body

    def browse(self, *, browse_id: str = "", continuation: str = "") -> dict:
        from .core import check_youtube_challenge_response, sapisid_auth_header
        from .plugins import _worker_youtube_session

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
        with _worker_youtube_session():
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
            data = response.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise RuntimeError("My Activity response exceeds 16 MiB")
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
