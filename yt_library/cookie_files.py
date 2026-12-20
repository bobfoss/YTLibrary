"""Safe inspection and replacement of local Netscape cookie files."""

from __future__ import annotations

import hashlib
import http.cookiejar
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class CookieServiceConfig:
    config_key: str
    label: str
    expected_domains: tuple[str, ...]


COOKIE_CONFIG = {
    "youtube": CookieServiceConfig(
        "youtube_cookies",
        "YouTube",
        ("youtube.com",),
    ),
    "google": CookieServiceConfig(
        "my_activity_cookies",
        "Google My Activity",
        ("myactivity.google.com",),
    ),
    "archivarix": CookieServiceConfig(
        "archivarix_cookies",
        "Archivarix",
        ("archivarix.net",),
    ),
}


class CookieFileError(ValueError):
    """Raised when a proposed cookie file is missing or invalid."""


# Only the final check and replacement are serialized, never an HTTP request or jar save.
_PUBLISH_LOCK = threading.Lock()


@dataclass(frozen=True)
class CookieFileVersion:
    file_id: int
    modified_ns: int
    digest: bytes = field(repr=False)


def cookie_content_digest(path: Path) -> bytes:
    return hashlib.sha256(path.read_bytes()).digest()


def cookie_version(path: Path) -> CookieFileVersion:
    info = path.stat()
    return CookieFileVersion(info.st_ino, info.st_mtime_ns, cookie_content_digest(path))


def _publish_cookie_file(
    staged: Path,
    target: Path,
    *,
    expected: CookieFileVersion | None = None,
) -> bool:
    """Admin replaces unconditionally; a session may replace only its original export."""
    with _PUBLISH_LOCK:
        if expected is not None:
            try:
                if cookie_version(target) != expected:
                    return False
            except OSError:
                return False
        os.replace(staged, target)
        return True

def save_rotated_cookies(
    jar: http.cookiejar.MozillaCookieJar, path: Path, version: CookieFileVersion,
) -> bool:
    """Do not recreate an export or parent removed while the session was active."""
    if not path.is_file():
        return False
    with _stage_cookie_file(path) as staged:
        jar.save(str(staged), ignore_discard=True, ignore_expires=False)
        return _publish_cookie_file(staged, path, expected=version)


@contextmanager
def _stage_cookie_file(path: Path) -> Iterator[Path]:
    with tempfile.NamedTemporaryFile(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False,
    ) as handle:
        staged = Path(handle.name)
    try:
        yield staged
    finally:
        staged.unlink(missing_ok=True)

def load_netscape_jar(
    path: Path, *, include_expired: bool,
) -> http.cookiejar.MozillaCookieJar:
    jar = http.cookiejar.MozillaCookieJar(str(path))
    try:
        jar.load(ignore_discard=True, ignore_expires=include_expired)
    except (http.cookiejar.LoadError, UnicodeError):
        # LoadError can contain the entire malformed row.
        raise CookieFileError("Invalid Netscape cookie file.") from None
    except OSError as exc:
        raise CookieFileError(f"Could not read cookie file: {exc}") from exc
    return jar


def _matches_expected_domain(domain: str, expected_domains: tuple[str, ...]) -> bool:
    normalized = domain.lstrip(".").casefold()
    return any(
        normalized == expected.casefold()
        or normalized.endswith("." + expected.casefold())
        for expected in expected_domains
    )


def _detected_cookie_services(path: Path, expected_kind: str) -> list[str]:
    jar = load_netscape_jar(path, include_expired=True)
    return [
        service.label
        for kind, service in COOKIE_CONFIG.items()
        if kind != expected_kind
        and any(
            _matches_expected_domain(cookie.domain, service.expected_domains)
            for cookie in jar
        )
    ]


def _cookie_service_error(path: Path, expected_kind: str) -> str:
    expected = COOKIE_CONFIG[expected_kind]
    detected = _detected_cookie_services(path, expected_kind)
    if detected:
        return (
            f"Cookie export appears to belong to {detected[0]}, "
            f"not {expected.label}."
        )
    expected_hosts = " or ".join(expected.expected_domains)
    return (
        f"Cookie export does not look like it belongs to {expected.label}. "
        f"Expected at least one cookie scoped to {expected_hosts}."
    )


def cookie_file_status(
    path: Path,
    expected_domains: tuple[str, ...],
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "configuredPath": str(path),
        "exists": path.is_file(),
        "valid": False,
        "cookieCount": 0,
        "matchingCookieCount": 0,
        "unexpiredMatchingCookieCount": 0,
        "expiredMatchingCookieCount": 0,
        "modifiedAt": "",
        "message": "Cookie file has not been provided.",
    }
    if not path.is_file():
        return status
    try:
        status["modifiedAt"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(path.stat().st_mtime),
        )
        jar = load_netscape_jar(path, include_expired=True)
    except (CookieFileError, OSError) as exc:
        status["message"] = str(exc)
        return status
    now = time.time()
    matching = [
        cookie
        for cookie in jar
        if _matches_expected_domain(cookie.domain, expected_domains)
    ]
    unexpired = [
        cookie
        for cookie in matching
        if cookie.expires is None or cookie.expires > now
    ]
    status.update(
        {
            "valid": bool(matching),
            "cookieCount": len(jar),
            "matchingCookieCount": len(matching),
            "unexpiredMatchingCookieCount": len(unexpired),
            "expiredMatchingCookieCount": len(matching) - len(unexpired),
        }
    )
    if not matching:
        status["message"] = "The file contains no cookies for the expected service."
    elif not unexpired:
        status["message"] = "All matching cookies with expiry dates have expired."
    else:
        status["message"] = "Cookie file is present and contains matching cookies."
    return status


def replace_cookie_file(
    path: Path,
    value: bytes,
    expected_domains: tuple[str, ...],
    *,
    expected_kind: str = "",
) -> dict[str, Any]:
    if not value:
        raise CookieFileError("Cookie file content is empty.")
    if len(value) > MAX_COOKIE_FILE_BYTES:
        raise CookieFileError("Cookie file is larger than 2 MiB.")
    try:
        text = value.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CookieFileError("Cookie file must be UTF-8 text.") from exc
    if "# Netscape HTTP Cookie File" not in text[:512]:
        raise CookieFileError("Expected a Netscape HTTP Cookie File export.")

    path.parent.mkdir(parents=True, exist_ok=True)
    with _stage_cookie_file(path) as temp_path:
        if not text.endswith("\n"):
            text += "\n"
        temp_path.write_text(text, encoding="utf-8", newline="\n")
        status = cookie_file_status(temp_path, expected_domains)
        if not status["valid"]:
            message = (
                _cookie_service_error(temp_path, expected_kind)
                if expected_kind in COOKIE_CONFIG
                else status["message"]
            )
            raise CookieFileError(message)
        _publish_cookie_file(temp_path, path)
    return cookie_file_status(path, expected_domains)
