"""Library-bound yt-dlp calls for playlists, plugin workers and the diagnostic probe."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import importlib.metadata
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from ..links import youtube_playlist_url
from ..network import proxy_unavailable_error, ytdlp_proxy_options
from ..request_pacing import check_http_rate_limit, reports_http_429, request_paced_youtube_dl
from .youtube_access import YouTubeAuthenticationError, YouTubeBotChallenge, youtube_bot_challenge_message


class YtdlpUnavailable(RuntimeError):
    """The extractor is not available to this installation."""


@dataclass(frozen=True, slots=True)
class YtdlpSession:
    module: Any
    cookie_file: Path | None
    proxy_url: str

    def extract(self, target: str, options: Mapping[str, Any], *, download: bool = False) -> Any:
        host_options = {
            **options,
            "cookiefile": str(self.cookie_file) if self.cookie_file else None,
            "quiet": True,
            **ytdlp_proxy_options(self.proxy_url),
        }
        with request_paced_youtube_dl(self.module, host_options) as ydl:
            return ydl.extract_info(target, download=download)


@contextmanager
def ytdlp_session(cookie_file: Path | None, proxy_url: str) -> Iterator[YtdlpSession]:
    try:
        import yt_dlp  # type: ignore
    except ImportError as exc:
        raise YtdlpUnavailable("yt-dlp is not installed") from exc
    with temporary_ytdlp_cookie_file(cookie_file) as working_cookie:
        yield YtdlpSession(yt_dlp, working_cookie, proxy_url)


@contextmanager
def temporary_ytdlp_cookie_file(cookie_file: Path | None) -> Iterator[Path | None]:
    """Give yt-dlp a disposable cookie jar so it cannot rewrite the configured export."""
    if cookie_file is None or not cookie_file.exists():
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="yt-library-ytdlp-") as temp_dir:
        working_cookie_file = Path(temp_dir) / "cookies.txt"
        shutil.copy2(cookie_file, working_cookie_file)
        yield working_cookie_file


def youtube_ytdlp_access_error(message: str, *, has_cookies: bool) -> YouTubeAuthenticationError | None:
    if reports_http_429(message):
        check_http_rate_limit(429, "yt-dlp")
    if has_cookies and "the provided youtube account cookies are no longer valid" in message.casefold():
        return YouTubeAuthenticationError("yt-dlp reports that YouTube rejected the supplied account cookies.")
    if youtube_bot_challenge_message(message):
        return YouTubeBotChallenge()
    return None


def youtube_ytdlp_probe_diagnostics(
    messages: list[str],
    *,
    succeeded: bool,
    deno_available: bool,
    ejs_available: bool,
) -> str:
    combined = "\n".join(messages)
    lowered = combined.lower()
    if "cookies are no longer valid" in lowered or "likely been rotated" in lowered:
        status = "cookies_rotated"
    elif (
        "confirm you're not a bot" in lowered
        or "confirm you’re not a bot" in lowered
        or "protect our community" in lowered
        or "captcha" in lowered
    ):
        status = "bot_challenge"
    elif (
        "login_required" in lowered
        or "login details are needed" in lowered
        or "sign in" in lowered
    ):
        status = "login_required"
    elif succeeded:
        status = "authenticated"
    else:
        status = "error"
    clients: list[str] = []
    for client in re.findall(
        r"\b([a-z][a-z0-9_]*) player response playability status",
        lowered,
    ):
        if client not in clients:
            clients.append(client)
    parts = [
        f"yt_dlp_probe={status}",
        f"deno={'available' if deno_available else 'missing'}",
        f"ejs={'available' if ejs_available else 'missing'}",
    ]
    if clients:
        parts.append(f"clients={','.join(clients)}")
    return "; ".join(parts)


def probe_youtube_authentication_ytdlp(cookie_file: Path, proxy_url: str = "") -> str:
    """Use yt-dlp's authenticated history extractor as a low-volume independent probe."""
    messages: list[str] = []

    class YtdlpProbeLogger:
        @staticmethod
        def _append(message: str) -> None:
            if len(messages) < 250:
                messages.append(str(message)[:2000])

        debug = info = warning = error = _append

    deno_available = bool(shutil.which("deno"))
    try:
        importlib.metadata.version("yt-dlp-ejs")
        ejs_available = True
    except importlib.metadata.PackageNotFoundError:
        ejs_available = False
    succeeded = False
    try:
        with ytdlp_session(cookie_file, proxy_url) as session:
            info = session.extract(":ythistory", {
                "extract_flat": "in_playlist",
                "extractor_retries": 0,
                "fragment_retries": 0,
                "logger": YtdlpProbeLogger(),
                "noprogress": True,
                "playlistend": 1,
                "retries": 0,
                "skip_download": True,
                "socket_timeout": 15,
            })
            succeeded = bool(info)
    except YtdlpUnavailable:
        return "yt_dlp_probe=unavailable; reason=not_installed"
    except Exception as exc:
        messages.append(str(exc)[:2000])
    return youtube_ytdlp_probe_diagnostics(
        messages,
        succeeded=succeeded,
        deno_available=deno_available,
        ejs_available=ejs_available,
    )


def extract_playlist_info(playlist_id: str, cookie_file: Path, proxy_url: str) -> dict[str, Any]:
    """Obtain extractor data. The playlist reader owns normalization and completeness."""
    messages: list[str] = []

    class PlaylistLogger:
        def debug(self, message: str) -> None:
            pass

        def warning(self, message: str) -> None:
            error = youtube_ytdlp_access_error(message, has_cookies=has_cookies)
            if error:
                raise error
            messages.append(message)

        error = warning

    has_cookies = False
    try:
        with ytdlp_session(cookie_file, proxy_url) as session:
            has_cookies = session.cookie_file is not None
            info = session.extract(youtube_playlist_url(playlist_id), {
                "extract_flat": "in_playlist",
                "ignoreerrors": True,
                "logger": PlaylistLogger(),
                "skip_download": True,
            })
    except (YouTubeAuthenticationError, YtdlpUnavailable):
        raise
    except Exception as exc:
        access_error = youtube_ytdlp_access_error(str(exc), has_cookies=has_cookies)
        if access_error:
            raise access_error from exc
        proxy_error = proxy_unavailable_error(exc, proxy_url)
        if proxy_error:
            raise proxy_error from exc
        raise
    if not info:
        text = "\n".join(messages).strip()
        raise RuntimeError(text or "yt-dlp returned no playlist data")
    return info
