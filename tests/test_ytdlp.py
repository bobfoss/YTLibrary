"""Cover the three host-owned yt-dlp entry points with no external dependencies."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.library_fixture import PLAYLIST, VIDEO
from yt_library import core, plugins, request_pacing
from yt_library.network import ProxyUnavailableError


PROXY = "socks5h://127.0.0.1:1099"
COOKIE_ERROR = "The provided YouTube account cookies are no longer valid"
CHALLENGE = "Sign in to confirm you’re not a bot"


class YtdlpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cookie = self.root / "example.txt"
        self.cookie.write_bytes(b"example")
        self.stop = threading.Event()
        self.pace = self.enterContext(patch.object(request_pacing, "pace_outbound_request"))
        self.calls = []
        self.result = {"id": VIDEO}
        self.callbacks = []
        self.failure = None
        self.closed = 0
        self.deno = self.enterContext(patch("shutil.which", return_value="deno"))
        self.ejs = self.enterContext(patch("importlib.metadata.version", return_value="1"))
        fixture = self

        class Extractor:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *_):
                fixture.closed += 1

            def urlopen(self, url):
                return SimpleNamespace(status=200)

            def extract_info(self, url, *, download):
                self.urlopen(url)
                fixture.calls.append((url, download, self.options))
                if self.options["cookiefile"]:
                    working = Path(self.options["cookiefile"])
                    fixture.assertNotEqual(working, fixture.cookie)
                    fixture.assertEqual(working.read_bytes(), fixture.cookie.read_bytes())
                    working.write_bytes(b"updated")
                for callback in fixture.callbacks:
                    callback(self.options)
                if fixture.failure:
                    raise fixture.failure
                return fixture.result

        self.enterContext(patch.dict(sys.modules, {"yt_dlp": SimpleNamespace(YoutubeDL=Extractor)}))

    def tearDown(self) -> None:
        self.assertEqual(self.cookie.read_bytes(), b"example")
        self.assertEqual(self.closed, len(self.calls))
        self.assertEqual(self.pace.call_count, len(self.calls))
        for _, _, options in self.calls:
            if options["cookiefile"]:
                self.assertFalse(Path(options["cookiefile"]).exists())
            self.assertTrue(options["quiet"])

    def runtime(self, *, service="youtube", cookie=None) -> plugins.PluginWorkerRuntime:
        return plugins.PluginWorkerRuntime(
            self.root / "unused", run_id="test", queue_id=1, plugin_id="example", worker_id="fetch",
            subject_id=VIDEO, stop_event=self.stop, service=service, cookie_file=cookie, proxy_url=PROXY,
        )

    def scan(self, cookie=None, proxy=PROXY):
        return core.scan_playlist_ytdlp(PLAYLIST, cookie or self.cookie, proxy)

    def test_three_entry_points_share_pacing_temporary_cookies_and_proxy_but_not_options(self) -> None:
        self.result = {"title": "Playlist", "playlist_count": 1, "entries": [{"id": VIDEO}]}
        self.scan()
        self.assertIn("yt_dlp_probe=authenticated", core.probe_youtube_authentication_ytdlp(self.cookie, PROXY))
        options = {"skip_download": True}
        self.assertEqual(self.runtime(cookie=self.cookie).run_youtube_ytdlp(VIDEO, options, download=True), self.result)
        self.assertEqual(options, {"skip_download": True})
        playlist, probe, plugin = self.calls
        self.assertEqual(playlist[:2], (f"https://www.youtube.com/playlist?list={PLAYLIST}", False))
        self.assertEqual(probe[:2], (":ythistory", False))
        self.assertEqual(plugin[:2], (f"https://www.youtube.com/watch?v={VIDEO}", True))
        self.assertEqual(len({item[2]["cookiefile"] for item in self.calls}), 3)
        for _, _, settings in self.calls:
            self.assertEqual(settings["proxy"], PROXY)
            self.assertTrue(settings["skip_download"])
        self.assertTrue(playlist[2]["ignoreerrors"])
        self.assertEqual(playlist[2]["extract_flat"], "in_playlist")
        self.assertEqual([probe[2][k] for k in ("retries", "fragment_retries", "extractor_retries", "playlistend")],
                         [0, 0, 0, 1])
        self.assertEqual([plugin[2][k] for k in ("retries", "fragment_retries", "extractor_retries")], [2, 3, 2])
        self.assertEqual(plugin[2]["socket_timeout"], 30)
        self.assertEqual(probe[2]["socket_timeout"], 15)

    def test_playlist_keeps_repeated_entries_and_does_not_invent_a_positive_observation(self) -> None:
        channel_id = "UC" + "a" * 22
        self.result = {"title": "Collection", "uploader": "Uploader", "webpage_url": "supplied playlist",
                       "playlist_count": 4, "entries": [
            {"id": VIDEO, "title": "First", "duration": 89, "uploader": "Channel",
             "uploader_url": f"https://www.youtube.com/channel/{channel_id}", "webpage_url": "supplied"},
            {"id": VIDEO, "channel_id": channel_id, "title": VIDEO, "availability": "subscriber_only"},
            None, {},
            {"url": "example0002", "title": "[Deleted video]", "availability": "deleted"},
            {"id": "example0003", "availability": "private", "is_playable": True},
        ]}
        rows, metadata = self.scan(self.root / "missing", "")
        self.assertIsNone(self.calls[0][2]["cookiefile"])
        self.assertEqual(metadata["video_count"], 4)
        self.assertEqual(metadata["owner"], "Uploader")
        self.assertEqual(metadata["url"], "supplied playlist")
        self.assertEqual([r["video_id"] for r in rows], [VIDEO, VIDEO, "example0002", "example0003"])
        self.assertEqual([r["is_playable"] for r in rows], [None, 0, 0, 1])
        self.assertEqual([core.video_availability_category(row) for row in rows],
                         ["public", "members_only", "unavailable", "private"])
        self.assertEqual((rows[0]["duration_text"], rows[0]["channel_id"], rows[0]["url"]),
                         ("1:29", channel_id, "supplied"))
        self.assertEqual(rows[1]["title"], "")
        self.assertEqual(rows[1]["url"], f"https://www.youtube.com/watch?v={VIDEO}&list={PLAYLIST}")

    def test_playlist_empty_failure_and_authentication_paths(self) -> None:
        self.result = None
        with self.assertRaisesRegex(RuntimeError, "no playlist data"):
            self.scan()
        self.callbacks = [
            lambda opts: opts["logger"].debug("ignored"),
            lambda opts: opts["logger"].warning("first warning"),
            lambda opts: opts["logger"].error("last error"),
        ]
        with self.assertRaisesRegex(RuntimeError, "first warning\nlast error"):
            self.scan()
        self.callbacks = [lambda opts: opts["logger"].warning(COOKIE_ERROR)]
        with self.assertRaises(core.YouTubeAuthenticationError):
            self.scan()
        self.callbacks.clear()
        for message, expected in (
            (CHALLENGE, core.YouTubeBotChallenge), (COOKIE_ERROR, core.YouTubeAuthenticationError),
            ("Error connecting to SOCKS5 proxy", ProxyUnavailableError), ("generic failure", ValueError),
        ):
            self.failure = ValueError(message)
            with self.subTest(message=message), self.assertRaises(expected):
                self.scan()
        self.failure = ValueError(COOKIE_ERROR)
        with self.assertRaises(ValueError):
            self.scan(self.root / "missing")

    def test_queue_http_stop_is_not_a_plugin_or_playlist_error(self) -> None:
        self.failure = RuntimeError("HTTP Error 429: Too Many Requests")
        with request_pacing.stop_on_http_429():
            with self.assertRaises(request_pacing.QueueRateLimitStop):
                self.scan()
            with self.assertRaises(request_pacing.QueueRateLimitStop):
                self.runtime().run_youtube_ytdlp(VIDEO, {}, download=False)

    def test_playlist_errors_are_classified_against_the_cookie_copy_used_at_launch(self) -> None:
        path = self.root / "rotating"
        self.failure = ValueError(COOKIE_ERROR)
        self.callbacks = [lambda _: path.write_bytes(b"example")]
        with self.assertRaises(ValueError):
            self.scan(path)
        self.callbacks = [lambda _: path.rename(self.root / "retired")]
        with self.assertRaises(core.YouTubeAuthenticationError):
            self.scan(path)

    def test_optional_dependency_is_diagnostic_only_for_the_probe(self) -> None:
        with patch.dict(sys.modules, {"yt_dlp": None}):
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                self.scan()
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                self.runtime().run_youtube_ytdlp(VIDEO, {}, download=False)
            self.assertEqual(core.probe_youtube_authentication_ytdlp(self.cookie),
                             "yt_dlp_probe=unavailable; reason=not_installed")
        self.assertFalse(self.calls)

    def test_probe_caps_messages_and_reports_only_normalized_diagnostics(self) -> None:
        self.deno.return_value = None
        self.ejs.side_effect = importlib.metadata.PackageNotFoundError()
        self.callbacks = [
            lambda opts: opts["logger"].debug("web player response playability status"),
            lambda opts: opts["logger"].info("web player response playability status"),
            lambda opts: opts["logger"].warning("login_required"),
            lambda opts: opts["logger"].error("internal details"),
        ]
        self.callbacks.extend([lambda opts: opts["logger"].debug("message")] * 250)
        self.callbacks.append(lambda opts: opts["logger"].error(COOKIE_ERROR))
        self.assertEqual(core.probe_youtube_authentication_ytdlp(self.root / "none"),
                         "yt_dlp_probe=login_required; deno=missing; ejs=missing; clients=web")
        self.callbacks.clear()
        self.failure = OSError("network unavailable")
        self.assertEqual(core.probe_youtube_authentication_ytdlp(self.cookie),
                         "yt_dlp_probe=error; deno=missing; ejs=missing")

    def test_plugin_requests_validate_before_opening_the_extractor(self) -> None:
        runtime = self.runtime()
        with self.assertRaises(RuntimeError):
            self.runtime(service="local").run_youtube_ytdlp(VIDEO, {}, download=False)
        for video_id, options, error in (("bad", {}, ValueError), (VIDEO, [], TypeError)):
            with self.assertRaises(error):
                runtime.run_youtube_ytdlp(video_id, options, download=False)
        for key in plugins.PLUGIN_YTDLP_HOST_OPTIONS:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "host policy"):
                runtime.run_youtube_ytdlp(VIDEO, {key: "override"}, download=False)
        self.stop.set()
        with self.assertRaisesRegex(plugins.PluginWorkerStopped, "before"):
            runtime.run_youtube_ytdlp(VIDEO, {}, download=False)
        self.assertFalse(self.calls)

    def test_plugin_progress_logging_and_missing_information(self) -> None:
        runtime = self.runtime()
        self.callbacks = [
            lambda opts: opts["logger"].info("[download] Destination: example"),
            lambda opts: opts["logger"].debug("unrelated"),
            lambda opts: opts["logger"].warning("warning"),
            lambda opts: opts["logger"].error("failed"),
            lambda opts: opts["progress_hooks"][0]({}),
        ]
        self.result = None
        with patch.object(runtime, "log") as log, self.assertRaisesRegex(RuntimeError, "no video information"):
            runtime.run_youtube_ytdlp(VIDEO, {}, download=False)
        self.assertEqual([call.args for call in log.call_args_list], [
            ("debug", "[download] Destination: example"), ("warn", "warning"), ("error", "failed"),
        ])

    def test_plugin_cancellation_before_error_and_after_success_closes_the_extractor(self) -> None:
        self.callbacks = [lambda opts: self.stop.set()]
        runtime = self.runtime(cookie=self.cookie)
        for failure, message in ((RuntimeError("network failure"), "during"), (None, "after")):
            self.stop.clear()
            self.failure = failure
            with self.assertRaisesRegex(plugins.PluginWorkerStopped, message):
                runtime.run_youtube_ytdlp(VIDEO, {}, download=False)
        self.stop.clear()
        self.callbacks.clear()
        self.failure = RuntimeError("not a cancellation")
        with self.assertRaisesRegex(RuntimeError, "not a cancellation"):
            runtime.run_youtube_ytdlp(VIDEO, {}, download=False)
