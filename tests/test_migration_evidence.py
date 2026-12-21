"""Prior-schema fixtures for migration policies that depend on row evidence."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from yt_library import database


class LegacyEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "legacy.sqlite3"

    def seed(self, version: int, sql: str) -> None:
        with closing(database.connect(self.path)) as conn, conn:
            conn.executescript(database.SCHEMA)
            conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (version,))
            conn.executescript(sql)

    def upgrade(self) -> sqlite3.Connection:
        database.migrate_database(self.path)
        db = self.enterContext(closing(sqlite3.connect(self.path)))
        self.assertEqual(db.execute("SELECT MAX(version) FROM schema_migrations").fetchone(),
                         (database.SCHEMA_VERSION,))
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        return db

    def test_v19_matching_display_name_does_not_delete_another_owners_playlist(self) -> None:
        self.seed(19, """
            ALTER TABLE playlists RENAME COLUMN in_library TO is_library_playlist;
            INSERT INTO channels(channel_id,title) VALUES ('UCmine','Same name'),('UCother','Same name');
            INSERT INTO playlists(playlist_id,owner_channel_id,is_library_playlist,fetch_status) VALUES
                ('mine1','UCmine',1,'ok'), ('mine2','UCmine',1,'removed'),
                ('foreign','UCother',1,'removed'), ('unknown',NULL,0,'ok'),
                ('exported','UCother',0,'ok');
            INSERT INTO videos(video_id) VALUES ('keptvideo01'), ('keptvideo02');
            INSERT INTO playlist_items(playlist_id,position,video_id) VALUES ('foreign',1,'keptvideo01');
            INSERT INTO playlist_items(playlist_id,position,video_id,source_quality)
                VALUES ('exported',1,'keptvideo02','takeout');
            INSERT INTO playlist_scans(playlist_id,scanned_at,scan_status) VALUES ('foreign','2025-01-01','removed');
        """)
        db = self.upgrade()
        self.assertEqual(db.execute(
            "SELECT playlist_id, ownership, fetch_status FROM playlists ORDER BY playlist_id"
        ).fetchall(), [("exported", "mine", "ok"), ("foreign", "others", "unavailable"),
                       ("mine1", "mine", "ok"), ("unknown", "unknown", "ok")])
        self.assertEqual(db.execute("SELECT playlist_id, scan_status FROM playlist_scans").fetchall(),
                         [("foreign", "unavailable")])
        self.assertEqual(db.execute("SELECT playlist_id, video_id FROM playlist_items ORDER BY playlist_id").fetchall(),
                         [("exported", "keptvideo02"), ("foreign", "keptvideo01")])
        self.assertEqual(db.execute("SELECT playlist_id, reason FROM playlist_tombstones").fetchall(),
                         [("mine2", "authenticated_missing")])

    def test_v13_repeated_activity_detaches_other_sources_and_merges_subscriptions(self) -> None:
        self.seed(13, """
            DROP INDEX idx_my_activity_watch_occurrence;
            DROP INDEX idx_my_activity_subscription_occurrence;
            INSERT INTO videos(video_id) VALUES ('video');
            INSERT INTO channels(channel_id) VALUES ('channel');
            INSERT INTO my_activity_watch_events(event_id,video_id,watched_at,observed_title) VALUES
                ('original','video','2025-01-01T01:00:00Z',''),
                ('repeat','video','2025-01-01T01:00:00Z','Recorded'),
                ('unlinked','video','2025-01-01T01:00:00Z','');
            INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision,
                                       youtube_ordinal,my_activity_event_id,takeout_history_key) VALUES
                ('keep','video','2025-01-01T01:00:00Z','2025-01-01','exact',1,'original','key'),
                ('other','video','2025-01-01T01:00:00Z','2025-01-01','exact',2,'repeat',NULL),
                ('my_activity:lost','video','2025-01-01T01:00:00Z',NULL,'exact',NULL,NULL,NULL),
                ('my_activity:extra','video','2025-01-01T01:00:00Z',NULL,'exact',NULL,NULL,'key2');
            INSERT INTO my_activity_subscription_events(
                event_id,channel_id,subscribed_at,observed_title,observed_url,collected_at,updated_at
            ) VALUES ('first','channel','2024-01-01','Title','','2025-02-01','2025-04-01'),
                     ('second','channel','2024-01-01','','url','2025-03-01','2025-05-01'),
                     ('other','channel','2024-02-01','Next','url2','2025-02-01','2025-02-01');
        """)
        db = self.upgrade()
        self.assertEqual(db.execute("SELECT event_id, observed_title FROM my_activity_watch_events").fetchall(),
                         [("original", "Recorded")])
        self.assertEqual(db.execute(
            "SELECT event_id, my_activity_event_id, watched_at, time_precision FROM history_events ORDER BY event_id"
        ).fetchall(), [
            ("keep", "original", "2025-01-01T01:00:00Z", "exact"),
            ("my_activity:extra", None, "2025-01-01T01:00:00Z", "exact"),
            ("other", None, None, "date_only"),
        ])
        self.assertEqual(db.execute(
            "SELECT source_type, match_type FROM history_events WHERE my_activity_event_id IS NULL ORDER BY event_id"
        ).fetchall(), [("takeout", "takeout_only"), ("youtube", "youtube_only")])
        self.assertEqual(db.execute(
            "SELECT event_id, observed_title, observed_url, collected_at, updated_at "
            "FROM my_activity_subscription_events ORDER BY event_id"
        ).fetchall(), [("first", "Title", "url", "2025-02-01", "2025-05-01"),
                       ("other", "Next", "url2", "2025-02-01", "2025-02-01")])

    def test_v12_adds_early_columns_and_links_legacy_activity(self) -> None:
        self.seed(12, """
            DROP INDEX idx_history_my_activity_event;
            ALTER TABLE history_events DROP COLUMN my_activity_event_id;
            ALTER TABLE channels DROP COLUMN subscribed_at;
            ALTER TABLE channels DROP COLUMN subscribed_at_source;
            ALTER TABLE playlists DROP COLUMN created_at;
            INSERT INTO channels(channel_id,title) VALUES ('UCowner','Owner');
            INSERT INTO playlists(playlist_id,title) VALUES ('PLmine','Saved');
            INSERT INTO videos(video_id,title) VALUES ('testvideo01','History');
            INSERT INTO history_events(event_id,video_id,watched_at,time_precision)
                VALUES ('my_activity:view','testvideo01','2025-02-01T15:00:00Z','exact');
        """)
        db = self.upgrade()
        self.assertEqual(db.execute("SELECT title, subscribed_at, subscribed_at_source FROM channels").fetchall(),
                         [("Owner", None, "")])
        self.assertEqual(db.execute("SELECT title, created_at FROM playlists").fetchall(), [("Saved", None)])
        self.assertEqual(db.execute(
            "SELECT h.event_id, a.observed_title FROM history_events h "
            "JOIN my_activity_watch_events a ON a.event_id=h.my_activity_event_id"
        ).fetchall(), [("my_activity:view", "History")])

        self.assertIn(("my_activity_watch_events", "my_activity_event_id", "event_id"),
                      [row[2:5] for row in db.execute("PRAGMA foreign_key_list(history_events)")])
        db.execute("PRAGMA foreign_keys = ON")
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("DELETE FROM my_activity_watch_events")

    def test_unversioned_existing_tables_are_ready_before_schema_indexes(self) -> None:
        self.seed(0, """
            DELETE FROM schema_migrations;
            DROP INDEX idx_history_my_activity_event;
            ALTER TABLE history_events DROP COLUMN my_activity_event_id;
            DROP INDEX idx_clips_feed_ordinal;
            ALTER TABLE clips DROP COLUMN youtube_feed_ordinal;
            INSERT INTO clips(clip_id, title) VALUES ('clip', 'Saved clip');
        """)
        db = self.upgrade()
        self.assertEqual(db.execute("SELECT title, youtube_feed_ordinal FROM clips").fetchall(),
                         [("Saved clip", None)])
        for name, column in (("idx_history_my_activity_event", "my_activity_event_id"),
                             ("idx_clips_feed_ordinal", "youtube_feed_ordinal")):
            self.assertEqual([row[2] for row in db.execute(f"PRAGMA index_info({name})")], [column])
