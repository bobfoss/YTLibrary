"""Test a trusted, maintainer-built plugin in a disposable install/data directory.

Unlike inspection this intentionally executes the selected wheel's code. Never
use it as a security sandbox or on an untrusted downloaded package.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from yt_library.plugin_packages import inspect_wheel  # noqa: E402


PROBE = r'''
import importlib.metadata
import inspect
import json
from pathlib import Path
import sys

target, data = map(Path, sys.argv[1:3])
sys.path[:0] = [str(target), sys.argv[3]]
from yt_library.plugins import PluginManager

dist, = importlib.metadata.distributions(path=[str(target)])
entry, = [e for e in dist.entry_points if e.group == "yt_library.plugins"]
module_path = Path(inspect.getfile(importlib.import_module(entry.module))).resolve()
assert module_path.is_relative_to(target.resolve()), module_path
manifest = json.loads((module_path.parent / "ytl-plugin.json").read_text())
assert manifest["id"] == entry.name
assert dist.metadata["License-Expression"] == "GPL-3.0-or-later"
config = data / "config.json"
config.write_text(json.dumps(manifest["config_template"]), encoding="utf-8")
before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
manager = PluginManager({"_config_path": str(data / "host.json"),
                         "plugins": {entry.name: {"enabled": True, "config": str(config)}}},
                        entry_points=[entry])
try:
    status, = manager.statuses()
    assert "pluginStatus" in status and status["state"] not in {"error", "stopped"}, status
    assert status["version"] == dist.version
    assert status["apiVersion"] == manifest["plugin_api_version"]
    assert status["requiredHostFeatures"] == manifest["required_host_features"]
    assert manifest["browser_api_version"] == (2 if status.get("browserAssets") else None)
    for asset in status.get("browserAssets", ()):
        assert (module_path.parent / asset["path"]).is_file(), asset
finally:
    manager.shutdown()
after = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
assert before == after, "Plugin wrote runtime state into its installed package"
assert config.exists()
print(json.dumps({"id": entry.name, "version": dist.version, "fresh_start": "ok", "package_files_unchanged": True}))
'''


def smoke_wheel(path: Path) -> None:
    inspect_wheel(path)
    with tempfile.TemporaryDirectory(prefix="ytl-plugin-smoke-") as temporary:
        root = Path(temporary)
        target = root / "installed"
        data = root / "data"
        data.mkdir()
        subprocess.run([sys.executable, "-m", "pip", "--isolated", "install", "--quiet", "--no-index",
                        "--no-deps", "--target", str(target), str(path.resolve())], check=True)
        # -I removes the checkout/PYTHONPATH, while -B avoids package bytecode writes.
        # Dependencies come from the maintainer environment; the plugin itself
        # must load from the temporary wheel target, verified in the probe.
        host = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, "-I", "-B", "-c", PROBE, str(target), str(data), str(host)],
                       cwd=root, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    smoke_wheel(args.wheel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
