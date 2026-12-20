"""Render both shells and read real, local response shapes for the DOM tests."""

from html.parser import HTMLParser
import json
from pathlib import Path
import tempfile

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.test_library_routes import OfflineService


class ScriptSources(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and (src := dict(attrs).get("src")):
            self.sources.add(src)


def fixture(service: OfflineService) -> dict:
    def get(path: str) -> str:
        with service.request(path) as response:
            if response.status != 200:
                raise ValueError(f"{path}: {response.status}")
            return response.read().decode("utf-8")

    pages = {path: get(path) for path in ("/search", "/admin")}
    scripts = ScriptSources()
    for page in pages.values():
        scripts.feed(page)
    paths = [
        "bootstrap", "search?kinds=video&q=session&group_video_matches=1",
        "history/search", "history/activity?start=2026-01-01&end=2026-12-31",
        f"videos/{VIDEO}", f"clips/{CLIP}", f"channels/{CHANNEL}",
        f"channels/{CHANNEL}/videos", f"channels/{CHANNEL}/playlists",
        f"playlists/{PLAYLIST}", f"playlists/{PLAYLIST}/videos",
        "admin/status?queue_limit=0&include_logs=0", "admin/runtime/status",
        "admin/cookies/status", "admin/logs?limit=10",
    ]
    return {
        "pages": pages,
        "scripts": {src: get(src) for src in scripts.sources},
        "responses": {"/api/" + path.split("?")[0]: json.loads(get("/api/" + path)) for path in paths},
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        app = OfflineService(create_library(Path(directory) / "example"))
        try:
            print(json.dumps(fixture(app)))
        finally:
            app.plugins.shutdown()
