"""Read-only comparison of the host-owned locations in library configurations."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, fields
from itertools import combinations
from pathlib import Path
import sys
from typing import Any

from yt_library.application.paths import LibraryPaths
from yt_library.config import configured_plugins, load_config
from yt_library.plugin_storage import plugin_config_path


@dataclass(frozen=True, slots=True)
class _Location:
    name: str
    path: Path
    identity: tuple[int, int] | None

    @classmethod
    def inspect(cls, name: str, path: Path) -> _Location:
        resolved = path.resolve()
        try:
            info = resolved.stat()
        except FileNotFoundError:
            return cls(name, resolved, None)
        return cls(name, resolved, (info.st_dev, info.st_ino) if info.st_ino else None)

    def overlaps(self, other: _Location) -> bool:
        return (
            self.path.is_relative_to(other.path)
            or other.path.is_relative_to(self.path)
            or (self.identity is not None and self.identity == other.identity)
        )


def _locations(config: dict[str, Any]) -> list[_Location]:
    paths = LibraryPaths.from_config(config)
    locations = [_Location.inspect(field.name, getattr(paths, field.name)) for field in fields(paths)]
    for suffix in ("-wal", "-shm", "-journal"):
        locations.append(_Location.inspect("database", Path(str(paths.database) + suffix)))
    for plugin_id, settings in configured_plugins(config).items():
        if not settings["enabled"]:
            continue
        config_file = Path(plugin_config_path(config, plugin_id, settings))
        path = paths.config_file.parent / config_file
        key = f"plugins.{plugin_id}.config"
        locations.append(_Location.inspect(key, path))
        # Relative plugin-owned data is based at the plugin config's directory.
        locations.append(_Location.inspect(key, path.parent))
    return locations


def storage_conflicts(configs: list[dict[str, Any]]) -> list[tuple[int, str, int, str]]:
    """Report each overlap once, in one-based input order. Do not provision anything."""
    libraries = [_locations(config) for config in configs]
    return sorted({
        (i, a.name, j, b.name)
        for (i, left), (j, right) in combinations(enumerate(libraries, 1), 2)
        for a in left for b in right if a.overlaps(b)
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configs", nargs="+", type=Path, metavar="CONFIG")
    configs = parser.parse_args(argv).configs
    if len(configs) < 2:
        parser.error("Supply at least two existing library configuration files.")
    settings = []
    for index, path in enumerate(configs, 1):
        try:
            if not path.is_file():
                print(f"Library {index}: configuration file not found.", file=sys.stderr)
                return 2
            settings.append(load_config(path))
        except (OSError, ValueError, TypeError, RuntimeError):
            print(f"Cannot inspect library {index}; check its configuration and locations.", file=sys.stderr)
            return 2
    try:
        conflicts = storage_conflicts(settings)
    except (OSError, ValueError, TypeError, RuntimeError):
        print("Cannot resolve storage; check the configured paths.", file=sys.stderr)
        return 2
    for i, a, j, b in conflicts:
        print(f"Library {i}: {a} overlaps library {j}: {b}")
    if not conflicts:
        print("No overlap detected in host-known locations. Verify plugin-private paths separately.")
    return int(bool(conflicts))


if __name__ == "__main__":
    raise SystemExit(main())
