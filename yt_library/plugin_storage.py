"""Library-relative configuration for hosted plugins, independent of package location."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .config import config_path


def atomic_json(path: Path, value: Any, *, create_only: bool = False, max_bytes: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            if max_bytes is not None and os.fstat(stream.fileno()).st_size > max_bytes:
                raise ValueError(f"JSON document exceeds size limit: {path.name}")
            os.fsync(stream.fileno())
        if create_only:
            # Publish a complete file without replacing a concurrent first writer.
            try:
                os.link(temporary, path)
            except FileExistsError:
                if not path.is_file():
                    raise
        else:
            os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def plugin_config_path(config: dict[str, Any], plugin_id: str, settings: dict[str, Any]) -> str:
    """Keep explicit paths as supplied, including host-relative overrides."""
    explicit = settings.get("config")
    if explicit is not None and not isinstance(explicit, str):
        raise ValueError("Plugin config must be a file path")
    if explicit and explicit.strip():
        return explicit
    directory = config_path(config, "plugin_data_directory")
    return str(directory / plugin_id / "config.json")


def hosted_plugin_settings(
    config: dict[str, Any],
    plugin_id: str,
    settings: dict[str, Any],
    *,
    template: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Provision only implicit paths, after the caller has validated the plugin ID."""
    path = plugin_config_path(config, plugin_id, settings)
    if settings.get("config") != path and config.get("_config_path"):
        target = Path(path)
        if not target.is_file():
            atomic_json(target, template or {}, create_only=True)
    return {**settings, "config": path}
