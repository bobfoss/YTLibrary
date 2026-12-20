"""Check the boundary between pure observations, SQLite writes and acquisition."""

from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tests.support import migrated_connection
from yt_library import core
from yt_library.storage import entities


class EntityStorageTests(unittest.TestCase):
    def test_writers_load_without_acquisition_configuration_or_database_selection(self) -> None:
        code = """
import sys
from yt_library.storage import entities
for layer in ("core", "cli", "workers", "plugins", "server", "sources", "config", "network", "broadcasts", "database"):
    assert "yt_library." + layer not in sys.modules, layer
from yt_library import core, plugins, links
assert plugins.upsert_video is core.upsert_video is entities.upsert_video
assert core.upsert_channel is entities.upsert_channel
assert core.is_youtube_clip_id is links.is_youtube_clip_id
assert core.reject_clip_id_as_video is links.reject_clip_id_as_video
"""
        subprocess.run([sys.executable, "-B", "-c", code], check=True, timeout=15)

    def test_rollback_keeps_video_and_channel_together_in_only_the_selected_library(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        amber = self.enterContext(closing(migrated_connection(root / "amber.sqlite3")))
        cobalt = self.enterContext(closing(migrated_connection(root / "cobalt.sqlite3")))
        channel = "UC" + "x" * 22
        video = "abcdefghijk"
        with amber:
            entities.upsert_channel(amber, channel, title="First", status="terminated", status_reason="Closed",
                                    replace_status=True)
        amber.execute("BEGIN IMMEDIATE")
        entities.upsert_video(amber, video, title="Amber", channel_url="https://youtube.com/channel/" + channel,
                              channel_title="Second", source="youtube")
        with cobalt:
            core.upsert_video(cobalt, video, title="Cobalt", channel_id=channel, channel_title="Other")
        channel_query = "SELECT title, status, status_reason FROM channels"
        self.assertEqual(tuple(amber.execute(channel_query).fetchone()), ("Second", "terminated", "Closed"))
        self.assertEqual(amber.execute("SELECT channel_id FROM videos").fetchone()[0], channel)
        amber.rollback()
        self.assertEqual(tuple(amber.execute(channel_query).fetchone()), ("First", "terminated", "Closed"))
        self.assertIsNone(amber.execute("SELECT * FROM videos").fetchone())
        self.assertEqual(tuple(cobalt.execute(channel_query).fetchone()), ("Other", "", ""))
        self.assertEqual(cobalt.execute("SELECT title FROM videos").fetchone()[0], "Cobalt")

    def test_non_authoritative_writers_protect_reactions_and_channel_status_until_commit(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "events.sqlite3"
        owner = self.enterContext(closing(migrated_connection(path)))
        competing = self.enterContext(closing(core.connect(path)))
        competing.execute("PRAGMA busy_timeout=0")
        channel = "UC" + "x" * 22
        video = "abcdefghijk"
        with owner:
            entities.upsert_channel(owner, channel, status="terminated", status_reason="Closed", replace_status=True)
            entities.upsert_video(owner, video, reaction="LIKE", source="youtube")
        for subject, write, key, observation in (
            ("video", entities.upsert_video, video, {"reaction": "INDIFFERENT", "source": "metadata"}),
            ("channel", entities.upsert_channel, channel, {"replace_status": True}),
        ):
            with self.subTest(subject=subject):
                attempts = []

                def observe(statement: str) -> None:
                    if attempts or not statement.strip().startswith("SELECT"):
                        return
                    try:
                        with competing:
                            write(competing, key, **observation)
                    except sqlite3.OperationalError as exc:
                        attempts.append(exc.sqlite_errorcode)
                    else:
                        attempts.append("committed")

                owner.set_trace_callback(observe)
                try:
                    with owner:
                        write(owner, key, title="Discovered")
                finally:
                    owner.set_trace_callback(None)
                self.assertEqual(attempts, [sqlite3.SQLITE_BUSY])
                with competing:
                    write(competing, key, **observation)
                with owner:
                    write(owner, key, title="Again")
        self.assertEqual(tuple(owner.execute("SELECT title, reaction FROM videos").fetchone()),
                         ("Discovered", "INDIFFERENT"))
        self.assertEqual(tuple(owner.execute("SELECT title, status, status_reason FROM channels").fetchone()), ("Again", "", ""))

    def test_invalid_subjects_do_not_start_a_write(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "library.sqlite3"
        conn = self.enterContext(closing(migrated_connection(path)))
        self.assertEqual(entities.upsert_channel(conn, "  "), "")
        self.assertEqual(entities.upsert_video(conn, ""), "")
        with self.assertRaisesRegex(ValueError, "clip IDs"):
            entities.upsert_video(conn, "Ugk0123456789012345")
        self.assertFalse(conn.in_transaction)
