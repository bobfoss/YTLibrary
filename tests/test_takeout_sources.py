"""Exercise Takeout discovery and parsing independently of personal exports."""

from __future__ import annotations

import argparse
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from tests.support import migrated_connection
from yt_library import core
from yt_library.sources.takeout import TakeoutSourceError


CHANNEL = "UCabcdefghijklmnopqrstuv"
VIDEO = "example0001"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"
HTML = (
    'Viewed&nbsp;<a href="https://example.test/">Other</a><br>Some time<br>'
    f'Watched <a href="{WATCH}&amp;t=5">Song <b>&amp; More</b></a><br>'
    f'<a href="https://www.youtube.com/channel/{CHANNEL}">A &amp; B</a><br>'
    'Dec 3, 2025, 3:05:06 PM PST<br>'
)


class TakeoutReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def zip(self, name: str, entries: dict[str, str]) -> Path:
        path = self.root / name
        with zipfile.ZipFile(path, "w") as archive:
            for key, text in entries.items():
                archive.writestr("Takeout/YouTube/" + key, text)
        return path

    def test_html_parsing_rejects_non_video_links_and_normalizes_channels_and_time(self) -> None:
        rows = core.parse_takeout_watch_history_text(HTML + f'Viewed <a href="{WATCH}">Title</a><br>time<br>')
        self.assertEqual(rows[0], {
            "video_id": VIDEO, "url": WATCH + "&t=5", "title": "Song & More",
            "channel_id": CHANNEL, "channel": "A & B", "channel_url": f"https://www.youtube.com/channel/{CHANNEL}",
            "watched_at": "Dec 3, 2025, 3:05:06 PM PST",
        })
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["channel"], "")
        self.assertEqual(core.takeout_watch_datetime(rows[0]["watched_at"]), "2025-12-03T23:05:06Z")
        self.assertEqual(core.takeout_watch_datetime("December 3, 2025, 3:05:06 PM UTC"), "2025-12-03T15:05:06Z")
        self.assertEqual(core.takeout_watch_datetime("2025-12-03T11:30:00.145+07:00"), "2025-12-03T04:30:00Z")
        for invalid in ("", "no timestamp", "no date PST", "Dec 3, 2025, 3:05:06 PM XYZ"):
            self.assertEqual(core.takeout_watch_datetime(invalid), "")

    def test_json_history_ignores_malformed_nonvideo_and_missing_subtitles(self) -> None:
        self.assertEqual(core.parse_takeout_watch_history_text("[not json"), [])
        text = json.dumps([None, {"titleUrl": "https://example.test/"}, {
            "titleUrl": WATCH, "title": "Watched Song", "time": "2025-12-03T00:00:01Z", "subtitles": "bad",
        }, {"titleUrl": WATCH, "subtitles": [{"name": "Host", "url": "https://youtube.com/@"}]}])
        rows = core.parse_takeout_watch_history_text(text)
        self.assertEqual([r["channel"] for r in rows], ["", "Host"])
        self.assertEqual([r["title"] for r in rows], ["Song", ""])

    def test_archive_key_override_and_order_prefer_json_over_html(self) -> None:
        latest = self.zip("takeout-20260102T000000Z.zip", {"history/watch-history.html": HTML})
        oldest = self.zip("takeout-20260101T000000Z.zip", {
            "history/watch-history.json": "[]", "history/watch-history.html": "ignored",
        })
        self.assertEqual(core.load_takeout_history_sources(self.root), [
            (oldest, "20260101T000000Z", "[]"), (latest, "20260102T000000Z", HTML),
        ])
        self.assertEqual(core.load_takeout_history_sources(self.root, "override"), [(latest, "override", HTML)])
        self.assertEqual(core.load_takeout_history_sources(oldest), [(oldest, "20260101T000000Z", "[]")])

    def test_nonstandard_zip_names_require_a_key_and_a_history_source(self) -> None:
        no_key = self.zip("custom.zip", {"history/watch-history.json": "[]"})
        missing = self.zip("empty.zip", {})
        with self.assertRaisesRegex(TakeoutSourceError, "Could not derive Takeout history key"):
            core.load_takeout_history_source(no_key)
        with self.assertRaisesRegex(TakeoutSourceError, "watch history file not found"):
            core.load_takeout_history_source(missing, "custom")
        self.assertEqual(core.load_takeout_history_sources(no_key, "custom"), [(no_key, "custom", "[]")])

    def test_extracted_history_can_be_imported_and_repeated(self) -> None:
        directory = self.root / "extracted"
        self.assertEqual(core.find_takeout_zips(directory), [])
        with self.assertRaisesRegex(TakeoutSourceError, "watch history file not found"):
            core.load_takeout_history_source(directory)
        (directory / "history").mkdir(parents=True)
        (directory / "history" / "watch-history.html").write_text(HTML, encoding="utf-8")
        self.assertEqual(core.load_takeout_history_sources(directory), [(None, "extracted", HTML)])
        self.assertEqual(core.load_takeout_history_sources(directory, "mine"), [(None, "mine", HTML)])
        db = self.root / "library.sqlite3"
        args = argparse.Namespace(takeout=directory, db=db)
        with closing(migrated_connection(db)) as conn, redirect_stdout(StringIO()):
            self.assertEqual(core.import_history(args)["inserted_watch_rows"], 1)
            self.assertEqual(core.import_history(args)["duplicate_watch_rows"], 1)
            self.assertEqual(tuple(conn.execute("SELECT video_id, watched_at FROM history_events").fetchone()),
                             (VIDEO, "2025-12-03T23:05:06Z"))

    def test_subscriptions_use_first_usable_archive_and_derive_missing_ids_from_links(self) -> None:
        def write(index: int, text: str) -> None:
            self.zip(f"takeout-2026010{index}T000000Z.zip", {"subscriptions/subscriptions.csv": text})

        write(1, "Channel ID,Channel URL\n,https://example.test/\n")
        url = "https://www.youtube.com/channel/" + CHANNEL
        write(2, f"Channel ID,Channel URL,Channel Title\n,{url},First\n")
        write(3, f"Channel Id,Channel Url,Channel Title\n{CHANNEL},,Later\n")
        self.assertEqual(core.load_takeout_subscriptions(self.root), [
            {"channel_id": CHANNEL, "channel_url": url, "title": "First"},
        ])
