"""Exercise the on-disk migration owner, including interrupted upgrades and retries."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from yt_library import database


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.sqlite3"

    def snapshot(self) -> tuple:
        with closing(sqlite3.connect(self.path)) as conn:
            return tuple(conn.execute(sql).fetchall() for sql in (
                "SELECT name, sql FROM sqlite_master ORDER BY name",
                "SELECT * FROM schema_migrations ORDER BY version",
                "SELECT * FROM videos ORDER BY video_id",
                "SELECT * FROM worker_queue ORDER BY queue_id",
                "SELECT * FROM worker_queue_events ORDER BY event_id",
                "SELECT * FROM entity_note_fts ORDER BY rowid",
            ))

    def test_failure_after_multiple_scripts_preserves_database_then_retry_upgrades_once(self) -> None:
        database.migrate_database(self.path)
        with closing(database.connect(self.path)) as conn, conn:
            conn.executescript("""
                DELETE FROM schema_migrations WHERE version > 29;
                ALTER TABLE worker_queue DROP COLUMN outcome_scope;
                INSERT INTO worker_queue(subject_key, worker_type, created_at, updated_at)
                    VALUES ('task', 'plugin', 'before', 'before');
                INSERT INTO videos(video_id, note) VALUES ('item', 'saved note');
                DELETE FROM entity_note_fts;
                DROP INDEX idx_metadata_worker_log_created;
                CREATE TRIGGER stop_upgrade BEFORE INSERT ON schema_migrations
                    WHEN NEW.version = 39 BEGIN SELECT RAISE(ABORT, 'late failure'); END;
            """)
        before = self.snapshot()
        self.assertEqual(before[1][-1][0], 29)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "late failure"):
            database.migrate_database(self.path)
        self.assertEqual(self.snapshot(), before)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TRIGGER stop_upgrade")
        database.migrate_database(self.path)
        after = self.snapshot()
        self.assertEqual(after[1][-1][0], database.SCHEMA_VERSION)
        self.assertEqual(after[2], before[2])
        self.assertEqual(after[4], before[4])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT subject_key, outcome_scope FROM worker_queue").fetchall(),
                             [("task", "")])
            self.assertEqual(conn.execute("SELECT entity_id FROM entity_note_fts WHERE entity_note_fts MATCH 'saved'").fetchall(),
                             [("item",)])
            self.assertIn("idx_metadata_worker_log_created", dict(after[0]))
            self.assertFalse(conn.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        database.migrate_database(self.path)
        self.assertEqual(self.snapshot(), after)

    def test_fresh_failure_rolls_back_ddl_data_and_triggers_and_closes_connection(self) -> None:
        conn = database.connect(self.path)
        schema = database.SCHEMA + """
            INSERT INTO videos(video_id, note) VALUES ('v', 'semicolons; inside strings');
            INSERT INTO no_such_table VALUES (0);
        """
        with patch.object(database, "connect", return_value=conn), patch.object(database, "SCHEMA", schema):
            with self.assertRaisesRegex(sqlite3.OperationalError, "no_such_table"):
                database.migrate_database(self.path)
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        with closing(sqlite3.connect(self.path)) as check:
            self.assertFalse(check.execute("SELECT name FROM sqlite_master").fetchall())
        database.migrate_database(self.path)
        with closing(sqlite3.connect(self.path)) as check, check:
            check.execute("INSERT INTO videos(video_id, note) VALUES ('v', 'retry')")
            self.assertEqual(check.execute("SELECT note FROM entity_note_fts").fetchall(), [("retry",)])

    def test_newer_database_is_rejected_without_writes(self) -> None:
        database.migrate_database(self.path)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (database.SCHEMA_VERSION + 1,))
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "newer than"):
            database.migrate_database(self.path)
        self.assertEqual(self.snapshot(), before)

    def test_current_version_opens_without_taking_writer(self) -> None:
        database.migrate_database(self.path)
        with closing(database.connect(self.path)) as writer, writer:
            database.begin_write(writer)
            reader = database.connect(self.path)
            reader.execute("PRAGMA busy_timeout=0")
            with patch.object(database, "connect", return_value=reader):
                database.migrate_database(self.path)
            self.assertTrue(writer.in_transaction)

    def test_version_rechecked_after_a_second_process_finishes_upgrade(self) -> None:
        database.migrate_database(self.path)
        with closing(database.connect(self.path)) as other, other:
            other.execute("DELETE FROM schema_migrations WHERE version >= 40")
        begin = database.begin_write

        connect = database.connect

        def other_process_first(conn: sqlite3.Connection) -> None:
            with closing(connect(self.path)) as other, other:
                other.execute("INSERT INTO schema_migrations(version) VALUES (?)", (database.SCHEMA_VERSION,))
            begin(conn)

        reader = connect(self.path)
        statements = []
        reader.set_trace_callback(statements.append)
        with patch.object(database, "connect", return_value=reader), \
                patch.object(database, "begin_write", side_effect=other_process_first):
            database.migrate_database(self.path)
        self.assertIn("BEGIN IMMEDIATE", statements)
        self.assertEqual(sum("MAX(version)" in sql for sql in statements), 2)
        self.assertFalse(any("CREATE TABLE" in sql or "INSERT" in sql for sql in statements))

    def test_sql_blocks_keep_quoted_semicolons_trigger_bodies_and_unterminated_tail(self) -> None:
        with closing(database.connect(self.path)) as conn:
            database.begin_write(conn)
            database._migration_script(conn, """
                CREATE TABLE a(data TEXT); CREATE TABLE b(data TEXT);
                CREATE TRIGGER t AFTER INSERT ON a BEGIN
                    INSERT INTO b VALUES ('one;two');
                    INSERT INTO b VALUES (NEW.data);
                END;
                -- a semicolon; in a comment
                INSERT INTO a VALUES ('three')
            """)
            self.assertEqual([row[0] for row in conn.execute("SELECT * FROM b")], ["one;two", "three"])
            self.assertTrue(conn.in_transaction)
            conn.rollback()
            self.assertFalse(conn.execute("SELECT name FROM sqlite_master").fetchall())

    def test_missing_upgrade_step_cannot_claim_an_unimplemented_schema_version(self) -> None:
        database.migrate_database(self.path)
        before = self.snapshot()
        with patch.object(database, "SCHEMA_VERSION", database.SCHEMA_VERSION + 1):
            with self.assertRaisesRegex(RuntimeError, "did not reach"):
                database.migrate_database(self.path)
        self.assertEqual(self.snapshot(), before)
