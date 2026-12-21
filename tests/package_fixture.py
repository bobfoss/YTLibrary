"""Disposable plugin artifacts. Merely inspecting a wheel must never load its code."""

import json
from pathlib import Path
import zipfile

from yt_library import plugin_packages as packages


class WheelFixture:
    def __init__(self, root: Path, version: str = "1.2.3") -> None:
        self.version = version
        self.wheel = root / f"yt_example-{version}-py3-none-any.whl"
        self.manifest = {
            "schema_version": 1, "id": "example", "plugin_api_version": 2,
            "browser_api_version": None, "required_host_features": [], "config_template": {},
        }
        self.files = {
            "yt_example/plugin.py": b"raise RuntimeError('Inspection must never import code')\n",
            "yt_example/ytl-plugin.json": json.dumps(self.manifest).encode(),
            f"yt_example-{version}.dist-info/METADATA": (
                b"Metadata-Version: 2.4\nName: yt-example\nVersion: " + version.encode() + b"\n"
                b"License-Expression: GPL-3.0-or-later\nRequires-Python: >=3.12\n"
                b"Requires-Dist: example-dependency>=1\n\n"
            ),
            f"yt_example-{version}.dist-info/entry_points.txt": b"[yt_library.plugins]\nexample = yt_example.plugin:Plugin\n",
            f"yt_example-{version}.dist-info/licenses/LICENSE": b"Test fixture: END OF TERMS AND CONDITIONS\n",
        }
        self.write_wheel()
        self.release = {
            "version": version, "tag": f"v{version}", "commit": "a" * 40,
            "release_url": f"https://github.com/example/yt-example/releases/tag/v{version}",
            "license": "GPL-3.0-or-later", "requires_python": ">=3.12",
            "plugin_api_version": 2, "browser_api_version": None, "required_host_features": [],
            "dependencies": ["example-dependency>=1"],
            "wheel": self.artifact(self.wheel.name, self.wheel.stat().st_size, packages.sha256(self.wheel)),
            "source": self.artifact(f"yt_example-{version}.tar.gz", 100, "b" * 64),
        }
        self.plugin = {"id": "example", "name": "Example", "description": "Generic fixture",
                       "distribution": "yt-example", "repository_url": "https://github.com/example/yt-example",
                       "releases": [self.release]}
        self.catalog = {"schema_version": 1, "plugins": [self.plugin]}

    def artifact(self, filename: str, size: int, sha256: str) -> dict:
        return {"filename": filename, "size": size, "sha256": sha256,
                "url": f"https://github.com/example/yt-example/releases/download/v{self.version}/{filename}"}

    def write_wheel(self) -> None:
        with zipfile.ZipFile(self.wheel, "w") as archive:
            for name, content in self.files.items():
                info = zipfile.ZipInfo()
                info.filename = name
                archive.writestr(info, content)
