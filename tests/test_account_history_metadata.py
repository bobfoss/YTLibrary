from pathlib import Path
from contextlib import ExitStack
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from yt_library import core, workers
from yt_library.config import load_config
from tests.support import migrated_connection


class AccountHistoryMetadataTests(unittest.TestCase):
    def test_sync_queues_new_watches_once_and_preserves_existing_history_progress(self):
        with TemporaryDirectory() as directory, ExitStack() as resources:
            root = Path(directory)
            db_path = root / 'library.sqlite3'
            config = load_config(root / 'config.json')
            (root / 'my_activity_cookies.txt').write_text('test-only')
            conn = migrated_connection(db_path)
            resources.callback(conn.close)

            def event(identity, video_id, instant):
                return SimpleNamespace(event_id=identity, video_id=video_id, watched_at=instant,
                                       title='Track', url=f'https://music.youtube.com/watch?v={video_id}')

            known = event('known', 'abcdefghijk', '2026-11-20T10:00:00Z')
            fresh = event('fresh', '12345678901', '2026-11-23T10:00:00Z')
            repeat = event('repeat', '12345678901', '2026-11-23T11:00:00Z')
            with conn:
                core.save_my_activity_events(conn, [known], [], 'UTC')
                conn.execute("UPDATE history_events SET watch_progress_percent=75 WHERE event_id='known'")
            page = SimpleNamespace(events=[known, fresh, repeat], subscription_events=[])

            def sync():
                with conn:
                    core.enqueue_account_sync_task(conn, manual=True)
                queue_id = conn.execute("SELECT queue_id FROM worker_queue WHERE subject_key='account:sync'").fetchone()[0]
                with patch('yt_library.workers.account.fetch_my_activity_pages', return_value=[page]):
                    return workers.account.run_optional_account_sync(db_path, config, 'UTC', queue_id)

            self.assertTrue(sync()['completed'])
            rows = conn.execute('SELECT queue_id,video_id,worker_type FROM worker_queue').fetchall()
            self.assertEqual([(row['video_id'], row['worker_type']) for row in rows],
                             [('12345678901', 'metadata')])
            self.assertEqual(conn.execute("SELECT watch_progress_percent FROM history_events WHERE event_id='known'").fetchone()[0], 75)
            self.assertEqual(conn.execute("SELECT MAX(watch_progress_percent) FROM history_events WHERE video_id='12345678901'").fetchone()[0], 0)
            with conn:
                core.remove_worker_queue_entry(conn, rows[0]['queue_id'])
            self.assertTrue(sync()['completed'])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM worker_queue').fetchone()[0], 0)
            page.events.append(event('new-repeat', '12345678901', '2026-11-23T12:00:00Z'))
            self.assertTrue(sync()['completed'])
            self.assertEqual(conn.execute('SELECT video_id FROM worker_queue').fetchone()[0], '12345678901')
