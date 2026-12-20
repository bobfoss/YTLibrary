"""Account observations belong to the library, independent of plugin availability."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from tests.test_cookie_files import netscape_cookie
from tests.test_youtube_identity import CHANNEL, SECOND, page
from yt_library.config import load_config, save_config


class LibraryAccountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.lookup = self.enterContext(patch("yt_library.youtube_identity.request_bytes"))
        self.proxy = self.enterContext(patch("yt_library.youtube_identity.socks5_proxy_handlers", return_value=[]))

    def library(self, name: str, *providers: StatePlugin, proxy: str = "") -> OfflineService:
        path = create_library(self.root / name)
        config = load_config(path)
        config.update(
            proxy=proxy, use_proxy=bool(proxy),
            plugins={p.plugin_id: {"enabled": True} for p in providers},
        )
        save_config(config)
        runtime = OfflineService(path, entry_points=tuple(entry(p) for p in providers))
        self.addCleanup(runtime.shutdown)
        self.assertEqual([s["state"] for s in runtime.plugins.statuses()], ["ready"] * len(providers),
                         runtime.plugins.statuses())
        runtime.paths.youtube_cookies.write_bytes(netscape_cookie("youtube.com"))
        return runtime

    def test_no_provider_is_needed_and_success_does_not_enroll_an_account(self) -> None:
        runtime = self.library("amber")
        self.lookup.assert_not_called()
        original = runtime.paths.config_file.read_bytes()
        self.lookup.return_value = page()
        identity = runtime.youtube_account_identity()
        self.assertEqual(set(identity), {"channel_id", "checked_at"})
        self.assertEqual(identity["channel_id"], CHANNEL)
        self.assertEqual(runtime.paths.config_file.read_bytes(), original)
        with runtime.request("/api/admin/runtime/status") as response:
            status = json.load(response)
            self.assertNotIn(CHANNEL, json.dumps(status))
            self.assertEqual(status["service"]["libraryId"], runtime.library_id)

    def test_two_plugins_and_the_runtime_share_one_lookup_but_another_library_does_not(self) -> None:
        first, second, other = StatePlugin(), StatePlugin(), StatePlugin()
        second.plugin_id = "other"
        second.browser_page = {"label": "Other", "path": "/other"}
        proxy = "socks5h://localhost:1010"
        amber = self.library("amber", first, second, proxy=proxy)
        cobalt = self.library("cobalt", other)
        arrived, release = threading.Event(), threading.Event()

        def fetch(*args, **kwargs):
            if threading.current_thread().name.startswith("amber"):
                arrived.set()
                self.assertTrue(release.wait(5))
                return page()
            return page(SECOND)

        self.lookup.assert_not_called()
        self.lookup.side_effect = fetch
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="amber") as pool:
            futures = [pool.submit(call) for call in (
                first.context.youtube_account_identity, second.context.youtube_account_identity,
                amber.youtube_account_identity,
            )]
            try:
                self.assertTrue(arrived.wait(5))
                self.assertEqual(other.context.youtube_account_identity()["channel_id"], SECOND)
            finally:
                release.set()
            results = [future.result(timeout=5) for future in futures]
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual([call.args for call in self.proxy.call_args_list], [(proxy,), ("",)])
        self.assertEqual([r["channel_id"] for r in results], [CHANNEL] * 3)
        self.assertEqual(len({id(r) for r in results}), 3)
        results[0]["channel_id"] = "changed caller copy"
        self.assertEqual(amber.youtube_account_identity()["channel_id"], CHANNEL)
        self.assertEqual(cobalt.youtube_account_identity()["channel_id"], SECOND)
        self.assertEqual(self.lookup.call_count, 2)

    def test_admin_rotation_invalidates_success_and_negative_cache_only_in_that_library(self) -> None:
        a, b = StatePlugin(), StatePlugin()
        amber, cobalt = self.library("amber", a), self.library("cobalt", b)
        self.lookup.side_effect = [page(), page(SECOND), OSError("private fixture"), page(SECOND)]
        self.assertEqual(a.context.youtube_account_identity()["channel_id"], CHANNEL)
        self.assertEqual(b.context.youtube_account_identity()["channel_id"], SECOND)
        for value in (b"first rotation", b"second rotation"):
            body = netscape_cookie("youtube.com").replace(b"secret-value", value)
            with amber.request("/api/admin/cookies/youtube", method="POST", body=body,
                               **{"Content-Type": "text/plain", "X-YT-Library-Admin": "1"}) as response:
                self.assertEqual(response.status, 200)
            if value == b"first rotation":
                for lookup in (amber.youtube_account_identity, a.context.youtube_account_identity):
                    with self.assertRaisesRegex(RuntimeError, "identity is unavailable") as failed:
                        lookup()
                    self.assertNotIn("private fixture", str(failed.exception))
                self.assertEqual(self.lookup.call_count, 3)
            else:
                self.assertEqual(a.context.youtube_account_identity()["channel_id"], SECOND)
                self.assertEqual(amber.youtube_account_identity()["channel_id"], SECOND)
            self.assertEqual(b.context.youtube_account_identity()["channel_id"], SECOND)
            self.assertEqual(cobalt.paths.youtube_cookies.read_bytes(), netscape_cookie("youtube.com"))
        self.assertEqual(self.lookup.call_count, 4)
