"""Exercise real library HTTP parsing and serialization without a listening socket."""

from collections.abc import Callable
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from yt_library import server
from yt_library.application.paths import LIBRARY_ID_HEADER, LibraryPaths
from yt_library.config import load_config


class _QuietHandler(server.LibraryHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


class OfflineService(server.LibraryRuntime):
    def __init__(self, config_file: Path, *, entry_points: tuple[Any, ...] = ()) -> None:
        self.config = load_config(config_file)
        paths = LibraryPaths.from_config(self.config)
        self.library_id = paths.routing_id()
        self.admin_version = server.AdminVersion()
        self.database = paths.database
        super().__init__(paths, self.config, entry_points=entry_points)
        self.plugins = self.plugin_manager
        self.installer = None
        self.request_restart = Mock(side_effect=AssertionError("Unexpected restart"))

    def request(
        self, path: str, *, method: str = "GET", body: bytes = b"",
        on_write: Callable[[bytes], None] | None = None, **headers: str,
    ) -> HTTPResponse:
        """A library-aware test client. Use raw_request to test actual wire headers."""
        if method not in {"GET", "HEAD"} and not any(key.lower() == LIBRARY_ID_HEADER.lower() for key in headers):
            headers[LIBRARY_ID_HEADER] = self.library_id
        return self.raw_request(path, method=method, body=body, on_write=on_write, **headers)

    def raw_request(
        self, path: str, *, method: str = "GET", body: bytes = b"",
        on_write: Callable[[bytes], None] | None = None, **headers: str,
    ) -> HTTPResponse:
        fields = {
            "Host": f"127.0.0.1:{self.config['port']}", "Connection": "close",
            "Content-Length": str(len(body)), "Content-Type": "application/json", **headers,
        }
        head = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in fields.items())]
        request = Mock()
        request.makefile.return_value = BytesIO(("\r\n".join(head) + "\r\n\r\n").encode() + body)
        reply = BytesIO()

        def send(data: bytes) -> None:
            if on_write is not None:
                on_write(data)
            reply.write(data)

        request.sendall.side_effect = send
        _QuietHandler(
            request, ("127.0.0.1", 12000), Mock(), directory=str(self.database.parent),
            runtime=self, library_id=self.library_id,
            admin_version=self.admin_version,
            service_started_at="2026-07-02T12:00:00Z", restart_pending=lambda: False,
            request_restart=self.request_restart, plugin_installer=self.installer,
        )
        reply.seek(0)
        response = HTTPResponse(Mock(makefile=Mock(return_value=reply)), method=method)
        response.begin()
        return response
