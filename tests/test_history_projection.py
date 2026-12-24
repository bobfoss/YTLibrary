from pathlib import Path
import tempfile
import unittest
import urllib.parse
from unittest.mock import Mock
from yt_library import server

from yt_library.history import history_match_type_for_identity, history_source_type_for_identity
from yt_library.history_projection import exclusive_history_providers, normalize_events, prepare_search_history
from yt_library.plugins import PluginManager
from yt_library.queries import history_activity_data, history_search_data, omni_search_data
from tests.support import migrated_connection
from tests.test_plugins import FakeEntryPoint, FakePlugin


class HistoryIdentityTests(unittest.TestCase):
    def test_every_evidence_combination_including_zero_ordinal(self) -> None:
        for identity, source, match in (
            (("A", "T", 0), "takeout_my_activity_youtube", "video_id_time_date"),
            (("A", "T", None), "takeout_my_activity", "video_id_time"),
            (("A", None, 0), "my_activity_youtube", "video_id_date"),
            ((None, "T", 0), "takeout_youtube", "video_id_date"),
            (("A", None, None), "my_activity", "my_activity_only"),
            ((None, "T", None), "takeout", "takeout_only"),
            ((None, None, 0), "youtube", "youtube_only"),
        ):
            with self.subTest(identity=identity):
                self.assertEqual(history_source_type_for_identity(*identity), source)
                self.assertEqual(history_match_type_for_identity(*identity), match)


class HistoryProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.conn = migrated_connection(Path(self.temp.name) / "test.sqlite3")
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO channels(channel_id,title) VALUES ('UCtest','Uploader')")
        self.conn.execute("INSERT INTO videos(video_id,title,channel_id) VALUES ('abcdefghijk','Canonical song','UCtest')")
        self.conn.executemany("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision,youtube_ordinal)
            VALUES (?,'abcdefghijk',?,?,?,?)""", [
                ('existing', '2026-11-23T01:00:00Z', '2026-11-22', 'exact', 1),
                ('later', '2026-11-23T03:00:00Z', '2026-11-22', 'exact', 0),
                ('date-only', None, '2026-11-21', 'date_only', 2)])
        self.events = normalize_events('music', [
            self.event('same', '2026-11-23T01:00:00.000000Z'),
            self.event('between', '2026-11-23T02:00:00Z'),
            self.event('missing', '2026-11-23T00:30:00Z', video_id='12345678901', title='Unindexed song', channel='Artist'),
        ])

    def event(self, identity, timestamp=None, **kwargs):
        return {'id': identity, 'video_id': 'abcdefghijk', 'watched_at': timestamp,
                'label': 'Music', 'action': 'Listened', **kwargs}

    def search(self, **kwargs):
        return history_search_data(self.conn, kwargs.pop('query', ''), plugin_events=self.events,
                                   display_timezone='America/Los_Angeles', **kwargs)

    def test_combined_order_overlap_metadata_missing_video_and_read_only_storage(self):
        result = self.search()
        self.assertEqual([r['reconciled_id'] for r in result['watch']],
                         ['later', 'plugin:music:between', 'existing', 'plugin:music:missing', 'date-only'])
        self.assertEqual(result['totals']['watch_rows'], 5)
        self.assertEqual(result['watch'][2]['action'], 'Listened')
        self.assertEqual(result['watch'][2]['provider_label'], 'Music')
        self.assertEqual(result['watch'][2]['metadata_title'], 'Canonical song')
        self.assertEqual(result['watch'][3]['metadata_title'], 'Unindexed song')
        self.assertEqual(result['watch'][3]['availability_category'], 'unknown')
        self.assertEqual(result['watch'][3]['watch_date'], '2026-11-22')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM history_events').fetchone()[0], 3)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 1)
        self.assertEqual(history_search_data(self.conn, '')['totals']['watch_rows'], 3)

    def test_pagination_search_channels_and_heatmap_offsets_share_merged_universe(self):
        self.assertEqual(self.search(limit=1, offset=1)['watch'][0]['reconciled_id'], 'plugin:music:between')
        self.assertEqual(self.search(query='Artist')['totals']['filtered_watch_rows'], 1)
        self.assertEqual(self.search(query='Unindexed', search_fields={'descriptions'})['watch'], [])
        self.assertEqual(self.search(channel_id='UCtest')['totals']['filtered_watch_rows'], 4)
        data = history_activity_data(self.conn, plugin_events=self.events, display_timezone='America/Los_Angeles')
        self.assertEqual(data['activity'], [{'watch_date': '2026-11-22', 'watch_count': 4, 'offset': 0},
                                            {'watch_date': '2026-11-21', 'watch_count': 1, 'offset': 4}])
        for day in data['activity']:
            self.assertEqual(self.search(limit=1, offset=day['offset'])['watch'][0]['watch_date'], day['watch_date'])

    def test_repeated_same_instant_is_not_collapsed_and_coarse_feed_stays_undated(self):
        self.events += normalize_events('music', [self.event('repeat', '2026-11-23T01:00:00Z'),
                                                self.event('feed', played_label='Last week')])
        result = self.search()
        self.assertEqual(result['totals']['watch_rows'], 7)
        self.assertEqual(result['watch'][-1]['played_label'], 'Last week')
        self.assertIsNone(result['watch'][-1]['watched_at'])
        self.assertIsNone(result['watch'][-1]['watch_date'])
        self.assertEqual(sum(day['watch_count'] for day in history_activity_data(
            self.conn, plugin_events=self.events, display_timezone='America/Los_Angeles')['activity']), 6)

    def test_history_marks_split_reconciled_watches_and_listens_before_paging(self):
        self.events = normalize_events('example', [
            self.event('one', '2026-11-23T01:00:00Z', is_listen=True),
            self.event('repeat', '2026-11-23T01:00:00Z', is_listen=True),
            self.event('feed', played_label='Last week', is_listen=True),
        ])
        rows = self.search()['watch']
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertCountEqual(row['watch_dates'], ['2026-11-21', '2026-11-22'])
            self.assertEqual(row['listen_dates'], ['2026-11-22'] * 2)
            self.assertEqual(row['watch_count'], 3 if row['is_listen'] else 2)
        scoped = self.search(channel_id='UCtest', limit=1, offset=1)['watch'][0]
        self.assertEqual(scoped['listen_dates'], rows[0]['listen_dates'])

    def test_identity_matches_are_reserved_and_keep_occurrence_progress(self):
        self.conn.execute("INSERT INTO my_activity_watch_events(event_id,video_id,watched_at) VALUES ('shared','abcdefghijk','2026-11-23T01:00:00Z')")
        self.conn.execute("UPDATE history_events SET my_activity_event_id='shared',watch_progress_percent=75 WHERE event_id='existing'")
        self.events = normalize_events('music', [self.event('time', '2026-11-23T01:00:00Z'),
            self.event('identity', '2026-11-23T01:00:00Z', activity_id='shared')])
        rows = self.search()['watch']
        existing = next(row for row in rows if row['reconciled_id'] == 'existing')
        self.assertEqual(existing['watch_progress_percent'], 75)
        self.assertEqual(existing['provider_label'], 'Music')
        self.assertIn('plugin:music:time', {row['reconciled_id'] for row in rows})
        self.assertNotIn('plugin:music:identity', {row['reconciled_id'] for row in rows})

    def test_fractional_seconds_sort_after_whole_second_and_midnight_is_local(self):
        self.events = normalize_events('music', [self.event('fraction', '2026-11-23T03:00:00.000001Z'),
                                               self.event('midnight', '2026-11-23T08:00:00Z')])
        rows = self.search()['watch']
        self.assertEqual([row['reconciled_id'] for row in rows[:3]], ['plugin:music:midnight', 'plugin:music:fraction', 'later'])
        self.assertEqual(rows[0]['watch_date'], '2026-11-23')
        self.assertEqual(rows[1]['watch_date'], '2026-11-22')

    def test_music_interleaves_with_mixed_precision_native_order_before_pagination(self):
        self.conn.execute('DELETE FROM history_events')
        self.conn.executemany("""INSERT INTO history_events
            (event_id,video_id,watched_at,watch_date,time_precision,youtube_ordinal)
            VALUES (?,'abcdefghijk',?,'2026-11-22',?,?)""", [
                ('leading', None, 'date_only', 1),
                ('newer', '2026-11-22T21:00:00Z', 'exact', 2),
                ('middle', None, 'date_only', 3),
                ('older', '2026-11-22T19:00:00Z', 'exact', 4),
                ('trailing', None, 'date_only', 5)])
        self.events = normalize_events('music', [
            self.event('new', '2026-11-22T22:00:00Z'),
            self.event('middle', '2026-11-22T20:00:00Z'),
            self.event('old', '2026-11-22T18:00:00Z')])
        expected = ['leading', 'plugin:music:new', 'newer', 'middle',
                    'plugin:music:middle', 'older', 'trailing', 'plugin:music:old']
        rows = self.search()['watch']
        self.assertEqual([row['reconciled_id'] for row in rows], expected)
        self.assertTrue(all(row['watched_at'] is None for row in rows
                            if row['reconciled_id'] in {'leading', 'middle', 'trailing'}))
        paged = [row['reconciled_id'] for offset in range(0, 8, 2)
                 for row in self.search(limit=2, offset=offset)['watch']]
        self.assertEqual(paged, expected)
        self.assertEqual(self.search(query='Canonical')['totals']['filtered_watch_rows'], 8)

    def test_conflicting_timestamps_do_not_reverse_known_native_sequence(self):
        self.conn.execute("UPDATE history_events SET watched_at='2026-11-23T04:00:00Z' WHERE event_id='existing'")
        self.events = normalize_events('music', [self.event('between', '2026-11-23T03:30:00Z')])
        self.assertEqual([row['reconciled_id'] for row in self.search()['watch']],
                         ['later', 'existing', 'plugin:music:between', 'date-only'])

    def test_normalization_rejects_ambiguous_time_ids_and_unsafe_links(self):
        for row in [self.event('bad', '2026-11-22T12:00:00'), self.event('bad', video_id='invalid'),
                    self.event('bad', url='javascript:alert(1)'), self.event('bad', watch_date='2026-13-01'),
                    self.event('bad', watch_date='2026-1-2')]:
            with self.assertRaises(ValueError):
                normalize_events('music', [row])
        with self.assertRaises(ValueError):
            normalize_events('music', [self.event('same'), self.event('same')])

    def test_provider_identity_needs_a_label_and_date_only_matches_have_no_exact_listen(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id<>'date-only'")
        self.conn.execute("INSERT INTO my_activity_watch_events(event_id,video_id,watched_at) VALUES ('a','abcdefghijk','2026-11-21T13:00:00Z')")
        self.conn.execute("UPDATE history_events SET my_activity_event_id='a' WHERE event_id='date-only'")
        events = normalize_events("example", [
            self.event("date", activity_id="a", watch_date="2026-11-21"),
            self.event("unidentified", video_id=""), self.event("unlabelled", video_id="12345678901", label=""),
        ])
        _, providers, represented = prepare_search_history(self.conn, events)
        self.assertEqual(providers, {"abcdefghijk": {"id": "example", "label": "Music"}})
        self.assertEqual(represented, {})

    def test_search_labels_exclusive_provider_history_using_shared_matching(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id<>'existing'")
        data = omni_search_data(self.conn, 'Canonical', plugin_history_events=self.events)
        item = data['results'][0]['item']
        self.assertEqual(item['history_provider'], {'id': 'music', 'label': 'Music'})
        self.assertEqual(item['video_id'], 'abcdefghijk')
        self.assertEqual(item['watch_count'], 1)
        self.assertEqual(self.search()['watch'][1]['provider_label'], 'Music')
        self.assertNotIn('history_provider', omni_search_data(self.conn, 'Canonical')['results'][0]['item'])

    def test_search_keeps_native_label_for_mixed_or_unmatched_occurrences(self):
        def provider():
            return omni_search_data(self.conn, '', plugin_history_events=self.events)['results'][0]['item'].get('history_provider')
        self.assertIsNone(provider())
        self.conn.execute("DELETE FROM history_events WHERE event_id='later'")
        self.assertIsNone(provider())  # Date-only native watch cannot be assumed to be a listen.
        self.conn.execute("DELETE FROM history_events WHERE event_id='date-only'")
        self.conn.execute("INSERT INTO history_events(event_id,video_id,watched_at,time_precision) VALUES ('repeat','abcdefghijk','2026-11-23T01:00:00Z','exact')")
        self.assertIsNone(provider())  # One listen matches only one native occurrence.
        self.events += normalize_events('music', [self.event('repeat', '2026-11-23T01:00:00Z')])
        self.assertEqual(provider()['label'], 'Music')

    def test_omni_search_recognizes_listens_when_only_the_video_description_matches(self):
        self.conn.execute("UPDATE videos SET description='Unique phrase' WHERE video_id='abcdefghijk'")
        events = normalize_events('example', [self.event('one', '2026-11-23T01:00:00Z', is_listen=True)])
        options = dict(search_fields={'descriptions'}, plugin_history_events=events, grouped_match_plugins=set())

        def search(**overrides):
            page = omni_search_data(self.conn, 'Unique phrase', **{**options, **overrides})
            self.assertEqual(page['total'], 1)
            return page['results'][0]['item']

        item = search()
        self.assertEqual(item['track_activity'], [
            {'pluginId': 'example', 'latest_at': '2026-11-23T01:00:00.000000Z', 'count': 1},
        ])
        self.assertEqual(item['watch_count'], 2)
        self.assertNotIn('history_provider', item)
        self.assertEqual(search(display_timezone='America/Los_Angeles')['listen_dates'], ['2026-11-22'])
        self.assertNotIn('listen_dates', search(excluded_history_plugins={'example'}))
        self.assertNotIn('track_activity', search(excluded_history_plugins={'example'}))
        self.assertNotIn('track_activity', search(grouped_match_plugins=None))
        self.assertNotIn('track_activity', search(plugin_history_events=self.events))

        self.conn.execute("DELETE FROM history_events WHERE event_id <> 'existing'")
        events.extend(normalize_events('example', [self.event('two', '2026-11-24T02:00:00Z', is_listen=True)]))
        track = search(display_timezone='America/Los_Angeles')
        self.assertTrue(track['is_listen'])
        self.assertEqual(track['watch_dates'], [])
        self.assertEqual(track['listen_dates'], ['2026-11-22', '2026-11-23'])
        self.assertEqual(track['watch_count'], 2)
        self.assertEqual(track['latest_watch_at'], '2026-11-24T02:00:00.000000Z')

    def test_track_provider_can_batch_native_watches_without_duplicate_listens(self):
        self.conn.execute("UPDATE history_events SET watch_progress_percent=65 WHERE event_id='later'")
        self.conn.execute("UPDATE history_events SET watch_progress_percent=100 WHERE event_id='existing'")
        self.conn.execute("INSERT INTO videos(video_id, title) VALUES ('12345678901', 'Only listens')")
        self.conn.execute("""INSERT INTO history_events(event_id, video_id, watched_at, time_precision)
            VALUES ('only', '12345678901', '2026-11-23T02:00:00Z', 'exact')""")
        self.conn.commit()
        plugin = FakePlugin()
        PluginManager({'plugins': {'subtitles': {'enabled': True}}},
                      db_path=Path(self.temp.name) / 'test.sqlite3', entry_points=[FakeEntryPoint(lambda: plugin)])
        self.assertIn('library_watch_summaries_v1', plugin.context.host_features)
        watches = plugin.context.library_watch_summaries([
            self.event('one', '2026-11-23T01:00:00.000000Z'),
            self.event('two', '2026-11-23T02:00:00Z', video_id='12345678901'),
            self.event('unknown', video_id='unindexed01'),
        ])
        self.assertCountEqual(watches['abcdefghijk'].pop('watch_dates'), ['2026-11-21', '2026-11-22'])
        self.assertEqual(watches, {'abcdefghijk': {
            'video_id': 'abcdefghijk', 'watch_count': 2, 'latest_watch_at': '2026-11-23T03:00:00Z',
            'watch_progress_percent': 65,
        }})
        self.assertEqual(plugin.context.library_watch_summaries([]), {})
        self.assertEqual(plugin.context.library_watch_summaries([self.event("absent", video_id="unindexed01")]), {})
        with self.assertRaises(ValueError):
            plugin.context.library_watch_summaries([self.event('bad', video_id='invalid')])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM history_events').fetchone()[0], 4)

    def test_mixed_search_ranks_and_summarizes_only_actual_native_watches(self):
        watch_at = '2026-11-29T23:26:18Z'
        listen_at = '2026-11-30T16:51:53.743701Z'
        self.conn.execute("UPDATE history_events SET watched_at=?,watch_date='2026-11-29' WHERE event_id='existing'", (watch_at,))
        self.conn.execute(
            "INSERT INTO my_activity_watch_events(event_id,video_id,watched_at) VALUES ('shared','abcdefghijk',?)",
            (listen_at,),
        )
        self.conn.execute("""UPDATE history_events SET watched_at=?,watch_date='2026-11-30',
            my_activity_event_id='shared',watch_progress_percent=100 WHERE event_id='later'""", (listen_at,))
        self.conn.execute("INSERT INTO videos(video_id,title) VALUES ('native00001','Native video')")
        self.conn.execute("""INSERT INTO history_events(event_id,video_id,watched_at,watch_date,time_precision)
            VALUES ('other','native00001','2026-11-30T01:00:00Z','2026-11-29','exact')""")
        self.events = normalize_events('music', [self.event('shared', listen_at, activity_id='shared')])
        descriptor = dict(id='activity:shared', pluginId='music', standalone=True, video_id='abcdefghijk',
                          history_event_id='plugin:music:shared', play_count=1,
                          title='Canonical song', newest_at=listen_at, oldest_at=listen_at, like_count=None)
        options = dict(plugin_history_events=self.events, sort='newest', result_kinds={'video'}, limit=1)
        first, second, third = [omni_search_data(self.conn, '', offset=offset,
            plugin_result_descriptors=[descriptor], **options)['results'][0] for offset in range(3)]
        self.assertEqual(first['pluginId'], 'music')
        self.assertEqual(first['item']['play_count'], 1)
        self.assertEqual(second['item']['video_id'], 'native00001')
        item = third['item']
        self.assertEqual(item['video_id'], 'abcdefghijk')
        self.assertEqual(item['latest_watch_at'], watch_at)
        self.assertEqual(item['watch_count'], 2)
        self.assertCountEqual(item['watch_dates'], ['2026-11-29', '2026-11-21'])
        self.assertEqual(item['watch_progress_percent'], 0)
        grouped = {**options, 'grouped_match_plugins': set(), 'plugin_result_descriptors': [descriptor]}
        for sort, expected in (
            ('newest', ['abcdefghijk', 'native00001']),
            (None, ['abcdefghijk', 'native00001']),
            ('oldest', ['native00001', 'abcdefghijk']),
        ):
            with self.subTest(sort=sort):
                pages = [omni_search_data(self.conn, '', **{**grouped, 'sort': sort, 'offset': offset})
                         for offset in range(2)]
                self.assertEqual([page['total'] for page in pages], [2, 2])
                self.assertEqual([page['results'][0]['item']['video_id'] for page in pages], expected)
                merged = pages[expected.index('abcdefghijk')]['results'][0]['item']
                self.assertEqual(merged['latest_watch_at'], watch_at)
                self.assertEqual(merged['watch_count'], 2)
                self.assertCountEqual(merged['watch_dates'], ['2026-11-29', '2026-11-21'])
                self.assertEqual(merged['listen_dates'], ['2026-11-30'])
                self.assertEqual(merged['track_activity'], [{'pluginId': 'music', 'latest_at': listen_at, 'count': 1}])
        for earlier in ('2026-11-29T20:00:00Z', ''):
            with self.subTest(earlier=earlier):
                page = omni_search_data(self.conn, '', **{**grouped, 'plugin_result_descriptors': [
                    dict(descriptor, newest_at=earlier, oldest_at=earlier),
                ]})
                self.assertEqual(page['results'][0]['item']['video_id'], 'native00001')
        off = omni_search_data(self.conn, '', offset=1, excluded_history_plugins={'music'}, **options)
        self.assertEqual(off['results'][0]['item']['latest_watch_at'], watch_at)
        target_history = [row for row in self.search()['watch'] if row['video_id'] == 'abcdefghijk']
        self.assertEqual([row['action'] for row in target_history], ['Listened', 'Watched', 'Watched'])
        self.conn.execute("UPDATE history_events SET watched_at='2026-12-01T00:00:00Z' WHERE event_id='existing'")
        self.conn.execute("UPDATE history_events SET watched_at='2026-11-30T19:00:00Z' WHERE event_id='other'")
        page = omni_search_data(self.conn, '', **grouped)
        self.assertEqual(page['results'][0]['item']['video_id'], 'abcdefghijk')

    def test_search_keeps_one_rich_music_card_for_the_same_latest_listen(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id='date-only'")
        self.events = normalize_events('music', [
            self.event('earlier', '2026-11-23T01:00:00Z'),
            self.event('latest', '2026-11-23T03:00:00Z'),
            self.event('same-time-repeat', '2026-11-23T03:00:00Z'),
        ])
        descriptors = [dict(id=row['event_id'], history_event_id=row['event_id'], pluginId='music',
            standalone=True, video_id=row['video_id'], title='Canonical song', like_count=None,
            newest_at=row['watched_at'], oldest_at=row['watched_at']) for row in self.events]
        options = dict(plugin_history_events=self.events, plugin_result_descriptors=descriptors,
                       sort='newest', limit=1)
        pages = [omni_search_data(self.conn, '', result_kinds={'video'}, offset=offset, **options)
                 for offset in range(3)]
        self.assertEqual([page['total'] for page in pages], [3, 3, 3])
        self.assertCountEqual([page['results'][0].get('id') for page in pages[:2]],
                              [None, 'plugin:music:same-time-repeat'])
        self.assertEqual(pages[2]['results'][0]['id'], 'plugin:music:earlier')
        self.assertEqual(pages[0]['counts']['plugins'], {'music': 3})
        self.assertEqual(pages[0]['counts']['videos'], 0)
        item = next(page['results'][0]['item'] for page in pages if page['results'][0]['kind'] == 'video')
        self.assertEqual(item['history_provider']['id'], 'music')
        self.assertEqual(item['watch_count'], 2)
        self.assertEqual(item['metadata_channel'], 'Uploader')

        filtered = omni_search_data(self.conn, '', result_kinds={'video'}, video_reaction_filters=set(), **options)
        self.assertEqual(filtered['total'], 3)
        self.assertEqual(filtered['results'][0]['kind'], 'plugin')
        only_music = omni_search_data(self.conn, '', result_kinds=set(), **options)
        self.assertEqual(only_music['total'], 3)
        self.assertEqual(only_music['results'][0]['kind'], 'plugin')

    def test_grouped_music_search_uses_provider_summary_even_when_latest_is_missing_from_core(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id<>'existing'")
        self.conn.execute("INSERT INTO videos(video_id,title) VALUES ('native00001','Native video')")
        self.conn.execute("""INSERT INTO history_events(event_id,video_id,watched_at,time_precision)
            VALUES ('other','native00001','2026-11-29T01:00:00Z','exact')""")
        latest = '2026-11-30T01:00:00.000000Z'
        self.events = normalize_events('music', [self.event('first', '2026-11-23T01:00:00Z'), self.event('latest', latest)])
        track = dict(id='track', pluginId='music', standalone=True, video_id='abcdefghijk',
                     title='Canonical song', newest_at=latest, oldest_at=latest, like_count=None, play_count=2)
        options = dict(plugin_result_descriptors=[track], plugin_history_events=self.events,
                       result_kinds={'video'}, sort='newest', limit=1)
        first = omni_search_data(self.conn, '', **options)
        card = first['results'][0]['item']
        self.assertEqual(card['video_id'], 'abcdefghijk')
        self.assertEqual(card['metadata_channel'], 'Uploader')
        self.assertEqual(card['history_provider']['id'], 'music')
        self.assertEqual(card['latest_watch_at'], latest)
        self.assertEqual(card['watch_count'], 2)
        self.assertEqual(first['results'][0]['watchTimelineDates'], ['2026-11-23', '2026-11-30'])
        self.assertEqual(card['watch_dates'], [])
        self.assertEqual(card['listen_dates'], first['results'][0]['watchTimelineDates'])
        self.assertEqual(first['total'], 2)
        self.assertEqual(first['counts']['plugins'], {'music': 1})
        self.assertEqual(omni_search_data(self.conn, '', offset=1, **options)['results'][0]['item']['video_id'], 'native00001')

    def test_search_watch_timeline_range_is_library_wide_and_uses_local_days(self):
        self.conn.execute("INSERT INTO videos(video_id,title) VALUES ('older000001','Old fixture')")
        self.conn.execute("""INSERT INTO history_events(event_id,video_id,watched_at,time_precision)
            VALUES ('oldest','older000001','2021-01-01T07:30:00Z','exact')""")
        options = dict(result_kinds={'video'}, display_timezone='America/Los_Angeles')
        matching = omni_search_data(self.conn, 'Old fixture', **options)
        other = omni_search_data(self.conn, 'Canonical', **options)
        self.assertEqual(matching['watchTimelineRange'], other['watchTimelineRange'])
        self.assertEqual(matching['watchTimelineRange']['start'], '2020-01-01')
        self.assertEqual(matching['results'][0]['item']['watch_dates'], ['2020-12-31'])

    def test_disabled_history_provider_excludes_canonical_cards_before_pagination(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id<>'existing'")
        self.conn.execute("INSERT INTO videos(video_id,title) VALUES ('native00001','Native video')")
        options = dict(plugin_history_events=self.events, result_kinds={'video'}, limit=1)
        self.assertEqual(omni_search_data(self.conn, '', **options)['total'], 2)
        hidden = omni_search_data(self.conn, '', excluded_history_plugins={'music'}, **options)
        self.assertEqual(hidden['total'], 1)
        self.assertEqual(hidden['counts']['videos'], 1)
        self.assertEqual(hidden['results'][0]['item']['video_id'], 'native00001')
        clamped = omni_search_data(self.conn, '', offset=1,
            excluded_history_plugins={'music'}, **options)
        self.assertEqual(clamped['offset'], 0)
        self.assertEqual(clamped['results'][0]['item']['video_id'], 'native00001')
        self.assertEqual(omni_search_data(self.conn, 'Canonical',
            excluded_history_plugins={'music'}, **options)['total'], 0)
        self.assertEqual(omni_search_data(self.conn, '',
            excluded_history_plugins={'unrelated'}, **options)['total'], 2)
        self.conn.execute("INSERT INTO history_events(event_id,video_id,watched_at,time_precision) VALUES ('native','abcdefghijk','2026-11-23T05:00:00Z','exact')")
        self.assertEqual(omni_search_data(self.conn, '',
            excluded_history_plugins={'music'}, **options)['total'], 2)

    def test_search_provider_label_reserves_activity_identity_and_handles_feed_only(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id='date-only'")
        self.conn.execute("INSERT INTO my_activity_watch_events(event_id,video_id,watched_at) VALUES ('shared','abcdefghijk','2026-11-23T01:00:00Z')")
        self.conn.execute("UPDATE history_events SET my_activity_event_id='shared' WHERE event_id='existing'")
        events = normalize_events('music', [self.event('time', '2026-11-23T03:00:00Z'),
            self.event('identity', '2026-11-23T03:00:00Z', activity_id='shared')])
        item = omni_search_data(self.conn, '', plugin_history_events=events)['results'][0]['item']
        self.assertEqual(item['history_provider']['label'], 'Music')
        self.conn.execute('DELETE FROM history_events')
        events = normalize_events('music', [self.event('feed', played_label='Last week')])
        item = omni_search_data(self.conn, '', plugin_history_events=events)['results'][0]['item']
        self.assertEqual(item['history_provider']['label'], 'Music')
        self.assertEqual(item['watch_count'], 0)
        events += normalize_events('other', [self.event('other', label='Other')])
        self.assertNotIn('history_provider', omni_search_data(self.conn, '', plugin_history_events=events)['results'][0]['item'])
        unidentified = normalize_events('music', [self.event('unavailable', video_id='')])
        self.assertEqual(exclusive_history_providers(self.conn, [''], unidentified), {})

    def video_detail(self, plugin, path='/api/videos/abcdefghijk'):
        self.conn.commit()
        handler = object.__new__(server.LibraryHandler)
        handler.config_data = {'display_timezone': 'America/Los_Angeles'}
        handler.db_path = Path(self.temp.name) / 'test.sqlite3'
        handler.plugin_manager = PluginManager({'plugins': {'subtitles': {'enabled': True}}},
            entry_points=[FakeEntryPoint(lambda: plugin)])
        handler.send_json = Mock()
        handler._handle_library_get(urllib.parse.urlparse(path))
        return handler.send_json.call_args.args[0]

    def test_details_share_search_calendar_and_reconcile_clip_source_activity(self):
        self.conn.execute("INSERT INTO clips(clip_id,source_video_id) VALUES ('UgkxExampleClip','abcdefghijk')")
        self.conn.execute("""INSERT INTO history_events(event_id,video_id,watched_at,time_precision)
            VALUES ('new-year','abcdefghijk','2021-01-01T07:30:00Z','exact')""")
        plugin = FakePlugin()
        listens = [self.event('old', '2019-01-01T00:01:00Z'), self.event('duplicate', '2026-11-23T01:00:00Z')]
        plugin.history_occurrences = Mock(return_value=listens)
        plugin.video_listen_occurrences = Mock(return_value=listens)
        bootstrap = self.video_detail(plugin, '/api/bootstrap')
        search = omni_search_data(self.conn, '', plugin_history_events=normalize_events('subtitles', listens),
                                  display_timezone='America/Los_Angeles')
        self.assertEqual(bootstrap['watchTimelineRange'], search['watchTimelineRange'])
        self.assertEqual(bootstrap['watchTimelineRange']['start'], '2018-01-01')
        video = self.video_detail(plugin)
        clip = self.video_detail(plugin, '/api/clips/UgkxExampleClip')
        plugin.history_occurrences.assert_called_once_with()
        self.assertEqual(plugin.video_listen_occurrences.call_count, 2)
        plugin.video_listen_occurrences.assert_called_with('abcdefghijk')
        self.assertEqual(clip['source_watch_count'], 3)
        self.assertCountEqual(video['watch_dates'], ['2020-12-31', '2026-11-21', '2026-11-22'])
        self.assertCountEqual(video['listen_dates'], ['2018-12-31', '2026-11-22'])
        for key in ('watch_dates', 'listen_dates', 'track_activity'):
            self.assertCountEqual(clip['source_playback'][key], video[key])

    def test_video_detail_separates_listens_and_only_counts_unmatched_watches(self):
        self.conn.execute("""INSERT INTO my_activity_watch_events(event_id,video_id,watched_at)
            VALUES ('shared','abcdefghijk','2026-11-23T04:00:00Z')""")
        self.conn.execute("""UPDATE history_events SET my_activity_event_id='shared',
            watch_progress_percent=100, watch_resume_seconds=30 WHERE event_id='later'""")
        plugin = FakePlugin()
        plugin.history_occurrences = Mock(side_effect=AssertionError('No full history scan'))
        plugin.video_listen_occurrences = Mock(return_value=[
            self.event('identity', '2026-11-23T04:00:00Z', activity_id='shared'),
            self.event('time', '2026-11-23T01:00:00.000000Z'),
            self.event('repeat', '2026-11-23T01:00:00Z'),
        ])
        item = self.video_detail(plugin)
        plugin.history_occurrences.assert_not_called()
        plugin.video_listen_occurrences.assert_called_once_with('abcdefghijk')
        self.assertEqual(item['track_activity'], [
            {'pluginId': 'subtitles', 'latest_at': '2026-11-23T04:00:00.000000Z', 'count': 3},
        ])
        self.assertEqual(item['watch_count'], 1)
        self.assertEqual(item['latest_watch_at'], '2026-11-21')
        self.assertEqual(item['watch_dates'], ['2026-11-21'])
        self.assertEqual(item['listen_dates'], ['2026-11-22'] * 3)
        self.assertEqual((item['watch_progress_percent'], item['watch_resume_seconds']), (0, 0))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM history_events').fetchone()[0], 3)

        self.conn.execute("DELETE FROM history_events WHERE event_id='date-only'")
        item = self.video_detail(plugin)
        self.assertEqual((item['watch_count'], item['latest_watch_at'], item['watch_dates']), (0, '', []))
        self.assertEqual(item['track_activity'][0]['count'], 3)
        self.assertNotIn('history_provider', item)

    def test_video_detail_keeps_watches_for_undated_missing_or_invalid_listens(self):
        plugin = FakePlugin()
        plugin.history_occurrences = Mock(return_value=[self.event('other', '2026-11-23T01:00:00Z')])
        item = self.video_detail(plugin)
        self.assertNotIn('track_activity', item)
        plugin.history_occurrences.assert_not_called()
        plugin.video_listen_occurrences = lambda video_id: [self.event('feed')]
        item = self.video_detail(plugin)
        self.assertEqual(item['track_activity'][0], {'pluginId': 'subtitles', 'latest_at': '', 'count': 1})
        self.assertEqual(item['listen_dates'], [])
        self.assertEqual(item['watch_count'], 3)
        plugin.video_listen_occurrences = lambda video_id: [
            self.event('match', '2026-11-23T01:00:00Z'), self.event('wrong', video_id='12345678901')]
        item = self.video_detail(plugin)
        self.assertNotIn('track_activity', item)
        self.assertEqual(item['pluginErrors'][0]['id'], 'subtitles')
        self.assertEqual(item['watch_count'], 3)

    def test_search_route_passes_enabled_history_providers(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id<>'existing'")
        self.conn.commit()
        plugin = FakePlugin()
        plugin.history_occurrences = lambda: [self.event('same', '2026-11-23T01:00:00Z')]
        handler = object.__new__(server.LibraryHandler)
        handler.db_path = Path(self.temp.name) / 'test.sqlite3'
        handler.config_data = {}
        handler.plugin_manager = PluginManager({'plugins': {'subtitles': {'enabled': True}}},
            entry_points=[FakeEntryPoint(lambda: plugin)])
        handler.send_json = Mock()
        handler._handle_library_get(urllib.parse.urlparse('/api/search?q=Canonical'))
        item = handler.send_json.call_args.args[0]['results'][0]['item']
        self.assertEqual(item['history_provider'], {'id': 'subtitles', 'label': 'Music'})
        handler._handle_library_get(urllib.parse.urlparse(
            '/api/search?q=Canonical&exclude_history_plugin=unrelated&exclude_history_plugin=subtitles'))
        self.assertEqual(handler.send_json.call_args.args[0]['total'], 0)

    def test_search_and_history_share_provider_metadata_with_canonical_precedence(self):
        self.conn.execute("DELETE FROM history_events WHERE event_id<>'existing'")
        self.conn.execute("UPDATE videos SET title='',channel_id=NULL,duration_text='' WHERE video_id='abcdefghijk'")
        self.events = normalize_events('music', [self.event('same', '2026-11-23T01:00:00Z',
            title='Provider title', channel='Artist', duration='3:31',
            thumbnail_url='https://example.test/art.jpg', url='https://music.youtube.com/watch?v=abcdefghijk')])

        def cards():
            return (omni_search_data(self.conn, '', plugin_history_events=self.events)['results'][0]['item'],
                    self.search()['watch'][0])

        search, history = cards()
        for key, expected in {'metadata_title': 'Provider title', 'metadata_channel': 'Artist',
                              'metadata_duration': '3:31', 'provider_thumbnail_url': 'https://example.test/art.jpg',
                              'provider_action': 'Listened', 'provider_label': 'Music'}.items():
            self.assertEqual(search[key], expected)
            self.assertEqual(history[key], expected)
        self.conn.execute("UPDATE videos SET title='Canonical',channel_id='UCtest',duration_text='3:30',thumbnail_path='thumbs/local.jpg'")
        search, history = cards()
        for key, expected in {'metadata_title': 'Canonical', 'metadata_channel': 'Uploader',
                              'metadata_duration': '3:30', 'metadata_thumbnail_path': 'thumbs/local.jpg'}.items():
            self.assertEqual(search[key], expected)
            self.assertEqual(history[key], expected)
        self.conn.execute("INSERT INTO history_events(event_id,video_id,time_precision) VALUES ('native','abcdefghijk','unknown')")
        search, _ = cards()
        self.assertNotIn('provider_label', search)
        self.assertNotIn('provider_url', search)
        self.assertEqual(search['provider_thumbnail_url'], 'https://example.test/art.jpg')
        self.assertNotIn('provider_thumbnail_url', omni_search_data(self.conn, '')['results'][0]['item'])

    def test_http_list_and_activity_share_projection_and_surface_errors(self):
        self.conn.commit()
        handler = object.__new__(server.LibraryHandler)
        handler.db_path = Path(self.temp.name) / "test.sqlite3"
        handler.config_data = {"display_timezone": "America/Los_Angeles"}
        handler.plugin_manager = Mock()
        handler.plugin_manager.history_occurrences.return_value = {"events": self.events, "errors": []}
        handler.send_json = Mock()
        handler._handle_library_get(urllib.parse.urlparse("/api/history/search?limit=1&offset=1"))
        data = handler.send_json.call_args.args[0]
        self.assertEqual(data['watch'][0]['reconciled_id'], 'plugin:music:between')
        self.assertEqual(data['totals']['watch_rows'], 5)
        handler._handle_library_get(urllib.parse.urlparse("/api/history/activity"))
        self.assertEqual(sum(day['watch_count'] for day in handler.send_json.call_args.args[0]['activity']), 5)
        handler.plugin_manager.history_occurrences.return_value = {"events": [], "errors": [{"id": "music", "message": "Unavailable"}]}
        handler._handle_library_get(urllib.parse.urlparse("/api/history/search?limit=1"))
        data = handler.send_json.call_args.args[0]
        self.assertEqual(data['totals']['watch_rows'], 3)
        self.assertEqual(data['pluginErrors'][0]['id'], 'music')

    def test_optional_provider_isolation_and_disabled_plugins(self):
        plugin = FakePlugin()
        plugin.history_occurrences = lambda: [self.event('one', '2026-11-22T12:00:00Z')]
        manager = PluginManager({'plugins': {'subtitles': {'enabled': True}}},
                                entry_points=[FakeEntryPoint(lambda: plugin)])
        self.assertEqual(len(manager.history_occurrences()['events']), 1)
        plugin.history_occurrences = lambda: [self.event('bad', 'invalid')]
        result = manager.history_occurrences()
        self.assertEqual(result['events'], [])
        self.assertEqual(result['errors'][0]['id'], 'subtitles')
        disabled = PluginManager({'plugins': {'subtitles': {'enabled': False}}},
                                 entry_points=[FakeEntryPoint(lambda: plugin)])
        self.assertEqual(disabled.history_occurrences(), {'events': [], 'errors': []})
