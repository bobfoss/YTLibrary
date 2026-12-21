"""Shared pacing for outbound YouTube and Archivarix requests."""

from __future__ import annotations

import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from .config import configured_dispatch_mode, configured_request_delay_range


class QueueRateLimitStop(BaseException):
    """Cancel queued work through extractor retries and optional metadata fallbacks."""


_stop_on_429 = ContextVar("stop_on_http_429", default=False)
queue_rate_limit_stop = ContextVar[Callable[[], None] | None]("queue_rate_limit_stop", default=None)


@contextmanager
def stop_on_http_429() -> Iterator[None]:
    token = _stop_on_429.set(True)
    try:
        yield
    finally:
        _stop_on_429.reset(token)


def check_http_rate_limit(status: int | None, source: str, close: Callable[[], None] | None = None) -> None:
    if status == 429 and _stop_on_429.get():
        try:
            if close is not None:
                close()
        finally:
            raise QueueRateLimitStop(f"{source} returned HTTP 429 (Too Many Requests).")


def reports_http_429(message: str) -> bool:
    return bool(re.search(r"\bHTTP(?:/\d+(?:\.\d+)?| Error| status(?: code)?)?[: ]+429\b", message, re.IGNORECASE))


class RequestPacer:
    """Coordinate randomized request spacing across concurrent workers."""

    def __init__(
        self,
        minimum_delay: float = 0.0,
        maximum_delay: float = 0.0,
        *,
        monotonic=time.monotonic,
        sleep: Callable[[float], object] | None = None,
        uniform=random.uniform,
    ) -> None:
        self._condition = threading.Condition()
        self._monotonic = monotonic
        self._sleep = sleep or self._condition.wait
        self._uniform = uniform
        self._next_request_at: float | None = None
        self.configure(minimum_delay, maximum_delay)

    def configure(self, minimum_delay: float, maximum_delay: float) -> None:
        """Honor an existing reservation while throttled; release everyone when disabled."""
        with self._condition:
            self.minimum_delay = max(0.0, minimum_delay)
            self.maximum_delay = max(self.minimum_delay, maximum_delay)
            if self.maximum_delay == 0:
                self._next_request_at = None
                self._condition.notify_all()

    def wait(self) -> None:
        with self._condition:
            while self.maximum_delay > 0:
                now = self._monotonic()
                if self._next_request_at is None or now >= self._next_request_at:
                    self._next_request_at = now + self._uniform(self.minimum_delay, self.maximum_delay)
                    return
                self._sleep(self._next_request_at - now)


_YOUTUBE_REQUEST_HOSTS = (
    "youtube.com",
    "youtube-nocookie.com",
    "youtu.be",
    "ytimg.com",
    "googlevideo.com",
    "yt3.ggpht.com",
    "yt3.googleusercontent.com",
)
_ARCHIVARIX_REQUEST_HOSTS = (
    "archivarix.net",
    "web.archive.org",
)
_request_pacer = RequestPacer()


def configure_request_pacing(config: dict[str, Any]) -> None:
    if configured_dispatch_mode(config) == "throttle":
        _request_pacer.configure(*configured_request_delay_range(config))
    else:
        _request_pacer.configure(0.0, 0.0)


def pace_outbound_request() -> None:
    """Apply the shared process budget at a request boundary."""

    _request_pacer.wait()


def request_url_matches_hosts(url: str, hosts: tuple[str, ...]) -> bool:
    hostname = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    return any(hostname == host or hostname.endswith(f".{host}") for host in hosts)


def is_youtube_request_url(url: str) -> bool:
    return request_url_matches_hosts(url, _YOUTUBE_REQUEST_HOSTS)


def is_archivarix_request_url(url: str) -> bool:
    return request_url_matches_hosts(url, _ARCHIVARIX_REQUEST_HOSTS)


def open_with_request_pacing(
    opener: urllib.request.OpenerDirector,
    request: urllib.request.Request,
    *,
    timeout: float,
) -> Any:
    if is_youtube_request_url(request.full_url) or is_archivarix_request_url(
        request.full_url
    ):
        pace_outbound_request()
    source = urllib.parse.urlsplit(request.full_url).hostname or "Remote server"
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        check_http_rate_limit(exc.code, source, exc.close)
        raise
    check_http_rate_limit(getattr(response, "status", None), source, getattr(response, "close", None))
    return response


def request_paced_youtube_dl(
    yt_dlp_module: Any,
    options: dict[str, Any],
) -> Any:
    class RequestPacedYoutubeDL(yt_dlp_module.YoutubeDL):
        def urlopen(self, req: Any) -> Any:
            pace_outbound_request()
            try:
                response = super().urlopen(req)
            except Exception as exc:
                check_http_rate_limit(getattr(exc, "status", None), "yt-dlp", getattr(exc, "close", None))
                raise
            # Some extractors request the HTTP error response as ordinary data.
            check_http_rate_limit(getattr(response, "status", None), "yt-dlp", getattr(response, "close", None))
            return response

    return RequestPacedYoutubeDL(options)
