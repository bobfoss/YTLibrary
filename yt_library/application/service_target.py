"""Resolve the service endpoint and routing precondition without loading the server."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CONFIG, read_config_values
from .paths import LibraryPaths


@dataclass(frozen=True, slots=True)
class ServiceTarget:
    host: str
    port: int
    library_id: str
    database: Path

    @property
    def address(self) -> str:
        host = self.host
        if host in {"0.0.0.0", "::", "[::]"}:
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{host}:{self.port}"

    @property
    def base_url(self) -> str:
        return "http://" + self.address

    @classmethod
    def from_config(cls, config: dict[str, Any], paths: LibraryPaths) -> ServiceTarget:
        host = str(config.get("host") or "").strip() or DEFAULT_CONFIG["host"]
        port = config.get("port")
        return cls(
            host, int(DEFAULT_CONFIG["port"] if port in (None, "") else port),
            paths.routing_id(), paths.database.resolve(),
        )

    @classmethod
    def load(cls, path: Path) -> ServiceTarget:
        # Status and stop still need the listener when unrelated preferences are invalid.
        values = read_config_values(path) or {}
        config = dict(DEFAULT_CONFIG, _config_path=str(path.absolute()))
        for key in ("host", "port", "database"):
            if values.get(key) is not None:
                config[key] = values[key]
        return cls.from_config(config, LibraryPaths.from_config(config))
