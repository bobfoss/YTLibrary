"""A minimal provider with independent SQLite state in its hosted config directory."""

from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from yt_library.plugins import PLUGIN_API_VERSION


class StatePlugin:
    plugin_id = "example"
    plugin_api_version = PLUGIN_API_VERSION
    browser_page = {"label": "Report", "path": "/reports"}

    def start(self, context) -> None:
        self.context = context
        self.path = context.resolve_path(context.plugin_config["config"])
        own = json.loads(self.path.read_text(encoding="utf-8"))
        self.database = self.path.parent / own.get("database", "state.sqlite3")
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS markers(id TEXT PRIMARY KEY, label TEXT)")

    def mark(self, label: str) -> None:
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("INSERT INTO markers VALUES('same', ?)", (label,))

    def status(self) -> dict:
        with closing(sqlite3.connect(self.database)) as conn:
            row = conn.execute("SELECT label FROM markers WHERE id='same'").fetchone()
        return {"state": "ready", "label": row[0] if row else ""}

    def shutdown(self) -> None:
        pass


def entry(plugin: StatePlugin) -> SimpleNamespace:
    return SimpleNamespace(name=plugin.plugin_id, load=Mock(return_value=lambda: plugin))
