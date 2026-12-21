"""Round-trip the public link formats used by readers, queries and imports."""

import subprocess
import sys
import unittest

from yt_library import core


class LinkTests(unittest.TestCase):
    def test_queries_can_load_without_importing_the_application_or_its_database(self) -> None:
        script = """
import sys
from yt_library import queries
assert queries.youtube_video_url("abc").endswith("?v=abc")
for layer in ("core", "workers", "server", "database", "network", "broadcasts", "config", "storage"):
    assert "yt_library." + layer not in sys.modules, layer
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_direct_links_keep_canonical_channel_identity_and_aliases_distinct(self) -> None:
        channel = "UCabcdefghijklmnopqrstuv"
        canonical = f"https://www.youtube.com/channel/{channel}"
        self.assertEqual(core.youtube_channel_id_from_url(canonical), channel)
        self.assertTrue(core.is_canonical_youtube_channel_id(channel))
        self.assertFalse(core.is_canonical_youtube_channel_id("@first"))
        for value, expected in (
            (channel, canonical), ("user/name", "https://www.youtube.com/user/name"),
            ("c/Music", "https://www.youtube.com/c/Music"), ("@first", "https://www.youtube.com/@first"),
            (canonical, canonical), ("", ""),
        ):
            with self.subTest(value=value):
                self.assertEqual(core.youtube_channel_url(value), expected)
                self.assertEqual(core.youtube_channel_ref_from_url(expected), channel if value == canonical else value)
        self.assertEqual(core.youtube_channel_ref_from_url("https://youtube.com/watch?v=example0001"), "")
        self.assertEqual(core.preferred_youtube_channel_url(channel, " , youtube.com/@first, @second"),
                         "https://www.youtube.com/@first")
        self.assertEqual(core.preferred_youtube_channel_url(channel), canonical)
        self.assertEqual(core.youtube_channel_id_from_url("https://www.youtube.com/@first"), "")
        self.assertEqual(core.youtube_channel_id_from_url(f"?id={channel}&a=1"), channel)
        self.assertEqual(core.youtube_channel_id_from_url(""), "")

    def test_watch_playlist_and_archive_links(self) -> None:
        video = "-test123abc"
        watch = f"https://www.youtube.com/watch?v={video}"
        self.assertEqual(core.youtube_video_url(video, "PL 1"), watch + "&list=PL%201")
        self.assertEqual(core.youtube_playlist_url("PL 1"), "https://www.youtube.com/playlist?list=PL%201")
        self.assertEqual(core.youtube_video_url(""), "")
        self.assertEqual(core.youtube_playlist_url(""), "")
        for link in (watch, "https://youtu.be/" + video, f"https://youtube.com/shorts/{video}/",
                     f"https://youtube.com/embed/{video}?rel=0"):
            self.assertEqual(core.extract_video_id(link), video)
        self.assertEqual(core.extract_video_id("no watch link"), "")
        self.assertTrue(core.archivarix_media_url(video).endswith("/yt/" + video))
        self.assertEqual(core.archivarix_media_url(""), "")
        for capture in (None, "", "2025-07-08"):
            self.assertEqual(core.wayback_video_url(video, capture), "")
        self.assertEqual(core.wayback_video_url(video, "2025-07-08T06:00:01Z"),
                         f"https://web.archive.org/web/20250708060001/{watch}")

    def test_relative_paths_and_external_media_urls_do_not_share_join_rules(self) -> None:
        self.assertEqual(core.absolute_url(" //media.example.test/item "), "https://media.example.test/item")
        self.assertEqual(core.absolute_url("/relative"), "/relative")
        for source, expected in (
            ("http://www.youtube.com/me", "https://www.youtube.com/me"),
            ("http://youtube.com/user/a", "https://youtube.com/user/a"),
            ("https://youtube.com/@me", "https://youtube.com/@me"),
            ("http://example.test/image", "http://example.test/image"),
            ("/feed", "https://www.youtube.com/feed"), ("relative", ""), ("", ""),
        ):
            self.assertEqual(core.youtube_path_url(source), expected)
