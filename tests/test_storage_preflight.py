"""No plugin loading, schema migration or file creation during library comparison."""

from __future__ import annotations

from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from yt_library.application import check_storage


class StoragePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.amber = self.config("amber")
        self.cobalt = self.config("cobalt")

    def config(self, directory: str, name: str = "library.json", **settings) -> Path:
        folder = self.root / directory
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text(json.dumps(settings), encoding="utf-8")
        return path

    def compare(self, *paths: Path, expected: int = 0) -> str:
        out = StringIO()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with chdir(self.root.parent), redirect_stdout(out), redirect_stderr(out):
            result = check_storage.main(list(map(str, paths)))
        self.assertEqual(result, expected, out.getvalue())
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)
        self.assertNotIn(str(self.root), out.getvalue())
        return out.getvalue()

    def test_separate_roots_and_disabled_pinned_plugin(self) -> None:
        self.config("amber", plugins={"example": {"enabled": False, "config": "../cobalt/data.json"}})
        self.config("cobalt", plugins={"example": True})
        self.assertIn("No overlap", self.compare(self.amber, self.cobalt))
        self.assertFalse((self.root / "cobalt" / "plugin-data").exists())

    def test_database_names_alone_do_not_isolate_sibling_configs(self) -> None:
        other = self.config("amber", "other.json", database="second.db")
        output = self.compare(self.amber, self.cobalt, other, expected=1)
        self.assertNotIn("database", output)
        self.assertNotIn("library 2", output)
        for key in ("youtube_cookies", "my_activity_cookies", "archivarix_cookies", "youtube_oauth_token",
                    "youtube_oauth_client_secrets", "thumbnail_dir", "video_thumbnail_dir", "archivarix_thumbnail_dir",
                    "takeout_dir", "plugin_data_directory"):
            self.assertIn(f"Library 1: {key} overlaps library 3: {key}", output)

    def test_cross_kind_aliases_and_nested_directories_before_creation(self) -> None:
        self.config("cobalt", database="../amber/./thumbs/data.db",
                    my_activity_cookies=str(self.amber.parent / "yt_library.sqlite3-wal"),
                    video_thumbnail_dir="../amber/video_thumbs/extra",
                    youtube_cookies="../amber/other/../library.json")
        output = self.compare(self.amber, self.cobalt, expected=1)
        for left, right in (("thumbnail_dir", "database"), ("database", "my_activity_cookies"),
                            ("video_thumbnail_dir", "video_thumbnail_dir"), ("config_file", "youtube_cookies")):
            self.assertEqual(output.count(f"Library 1: {left} overlaps library 2: {right}"), 1)
        self.assertEqual(output.count("overlaps"), 4)

    def test_explicit_plugins_share_relative_data_even_with_distinct_config_names(self) -> None:
        self.config("amber", plugins={"one": {"enabled": True, "config": "../pinned/a.json"}})
        self.config("cobalt", plugins={"two": {"enabled": True, "config": str(self.root / "pinned" / "b.json")}})
        output = self.compare(self.amber, self.cobalt, expected=1)
        self.assertEqual(output.strip(), "Library 1: plugins.one.config overlaps library 2: plugins.two.config")
        self.assertFalse((self.root / "pinned").exists())

    def test_existing_hard_links_are_the_same_state(self) -> None:
        first = self.amber.parent / "yt_cookies.txt"
        second = self.cobalt.parent / "yt_cookies.txt"
        first.write_text("synthetic only", encoding="utf-8")
        second.hardlink_to(first)
        output = self.compare(self.amber, self.cobalt, expected=1)
        self.assertIn("youtube_cookies overlaps library 2: youtube_cookies", output)
        self.assertNotIn("synthetic only", output)

    def test_incomplete_invalid_or_unreadable_inputs_cannot_pass(self) -> None:
        error = StringIO()
        with (
            patch.object(sys, "argv", ["check_storage", str(self.amber)]),
            redirect_stderr(error), self.assertRaises(SystemExit) as result,
        ):
            runpy.run_path(check_storage.__file__, run_name="__main__")
        self.assertEqual(result.exception.code, 2)
        self.assertIn("at least two", error.getvalue())
        self.assertIn("not found", self.compare(self.amber, self.root / "absent.json", expected=2))
        self.cobalt.write_text("{broken", encoding="utf-8")
        self.assertIn("Cannot inspect library 2", self.compare(self.amber, self.cobalt, expected=2))
        self.config("cobalt", plugins={"sample": {"enabled": True, "config": []}})
        self.assertIn("Cannot resolve storage", self.compare(self.amber, self.cobalt, expected=2))
