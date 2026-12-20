"""Render both shells and read real, local response shapes for the DOM tests."""

from contextlib import closing
from html.parser import HTMLParser
import json
from pathlib import Path
import tempfile

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core
from yt_library.admin_events import LogEvents


def admin_logs(service: OfflineService) -> dict:
    stream = LogEvents(display_rows=True)
    with closing(core.connect(service.database)) as db:
        stream.poll(db)
        with db:
            core.log_worker_event(db, "", "QUEUE debug error", "queue changed", VIDEO)
            core.log_worker_event(db, "", "clip warning", "clip changed", CLIP)
            core.log_worker_event(db, "", "channel", f"channel changed (via {CHANNEL})", CHANNEL)
            core.log_playlist_scan_event(db, "", "debug", "playlist changed", PLAYLIST)
            core.log_live_history_event(db, "", "info", "history changed", "missing")
            core.log_placeholder_recovery_event(db, "", "found", "archive changed", "absent")
            db.execute(
                """INSERT INTO plugin_worker_log(plugin_id,worker_id,created_at,subject_id,level,message)
                   VALUES ('example','fetch','2026-01-01',?,'WARN debug','plugin changed')""", (VIDEO,),
            )
        event, = stream.poll(db)
        return {"delta": event.payload, "pages": {
            level: core.worker_log_page(db, severity=level)[0] for level in ("info", "warn", "error", "debug")
        }}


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
        "logs": admin_logs(service),
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        app = OfflineService(create_library(Path(directory) / "example"))
        try:
            print(json.dumps(fixture(app)))
        finally:
            app.plugins.shutdown()
