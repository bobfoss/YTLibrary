"""Host transport tests with real session construction and offline response streams."""

from contextlib import closing
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.request

from tests.library_fixture import VIDEO, create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from tests.test_cookie_files import netscape_cookie
from tests.test_my_activity import activity_record, bootstrap_page
from yt_library import core, my_activity, network, plugin_transport, plugins
from yt_library.config import load_config, save_config


YT = "https://www.youtube.com"
MUSIC = "https://music.youtube.com"
ACTIVITY = "https://myactivity.google.com"


class Response(BytesIO):
    status = 200

    def __init__(self, body: str | bytes, url: str = YT) -> None:
        super().__init__(body.encode() if isinstance(body, str) else body)
        self.headers = Message()
        self.headers["Content-Type"] = "text/html; charset=utf-8"
        self.url = url
        self.read_sizes = []

    def geturl(self) -> str:
        return self.url

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


def watch_page(title: str = "Demo") -> str:
    config = {"LOGGED_IN": True, "INNERTUBE_CLIENT_VERSION": "1", "INNERTUBE_API_KEY": "demo key"}
    initial = {"videoDetails": {"title": title}}
    return f"ytcfg.set({json.dumps(config)});var ytInitialData = {json.dumps(initial)};"


def browse_page() -> str:
    config = {
        "LOGGED_IN": True, "INNERTUBE_CONTEXT_CLIENT_NAME": 67, "INNERTUBE_API_KEY": "test",
        "INNERTUBE_CONTEXT": {"client": {"clientVersion": "2", "hl": "fr"}},
    }
    return "ytcfg.set({malformed});ytcfg.set(" + json.dumps(config) + ");"

class SessionImportTests(unittest.TestCase):
    def test_transport_import_does_not_bootstrap_plugin_host_and_legacy_class_is_identical(self) -> None:
        script = """
import sys
from yt_library import plugin_transport
assert 'yt_library.plugins' not in sys.modules
assert 'yt_library.server' not in sys.modules
from yt_library.plugins import PluginYoutubeSession
assert PluginYoutubeSession is plugin_transport.PluginYoutubeSession
"""
        subprocess.run([sys.executable, "-B", "-c", script], timeout=15, check=True)


class TransportTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.youtube = root / "youtube.txt"
        self.google = root / "google.txt"
        self.youtube.write_bytes(netscape_cookie("youtube.com"))
        self.google.write_bytes(netscape_cookie("google.com"))
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        self.build = self.enterContext(patch("urllib.request.build_opener", return_value=self.opener))
        self.pace = self.enterContext(patch("yt_library.request_pacing.pace_outbound_request"))

    def watch(self, *, video_id=VIDEO, comment_id=""):
        return plugin_transport.open_youtube_session(self.youtube, "", video_id, comment_id)

    def browse(self, origin=YT):
        return plugin_transport.PluginYoutubeBrowseSession(self.youtube, "", origin)

    def activity(self):
        return plugin_transport.PluginMyActivitySession(self.google, "")

    def sent(self) -> list[urllib.request.Request]:
        return [call.args[0] for call in self.opener.open.call_args_list]

    def test_highlight_and_panel_share_host_session_without_mutating_the_source(self) -> None:
        page = Response(watch_page())
        panel = Response('{"panel":"demo"}')
        followup = Response('{"next":"yes"}')
        self.opener.open.side_effect = [page, panel, followup]
        session = self.watch(comment_id="highlight.reply")
        copy = session.initial_data
        copy["videoDetails"]["title"] = "changed"
        self.assertEqual(session.initial_data["videoDetails"]["title"], "Demo")
        with patch.object(core, "sapisid_auth_header", return_value="fixture"):
            self.assertEqual(session.request_json("get_panel", {"item": 1}, click_tracking_params="test"),
                             {"panel": "demo"})
        self.assertEqual(session.request_json("next", {"continuation": "two"}), {"next": "yes"})
        first, second, third = self.sent()
        self.assertEqual(first.full_url, YT + "/watch?v=example0001&lc=highlight.reply")
        self.assertEqual(second.full_url, YT + "/youtubei/v1/get_panel?key=demo%20key")
        self.assertEqual(second.get_header("Referer"), first.full_url)
        self.assertEqual(second.get_header("Authorization"), "fixture")
        self.assertIsNone(third.get_header("Authorization"))
        self.assertIn("clickTracking", json.loads(second.data)["context"])
        self.assertNotIn("clickTracking", json.loads(third.data)["context"])
        self.assertEqual(self.pace.call_count, 3)
        self.assertTrue(all(r.closed for r in (page, panel, followup)))

    def test_watch_setup_validates_ids_and_gates_missing_files_and_unusable_pages(self) -> None:
        with self.assertRaisesRegex(ValueError, "11-character"):
            self.watch(video_id="bad")
        with self.assertRaisesRegex(ValueError, "highlighted"):
            self.watch(comment_id="invalid id")
        self.opener.open.assert_not_called()
        self.opener.open.side_effect = [
            Response('ytcfg.set({"LOGGED_IN":false});'),
            Response('ytcfg.set({"LOGGED_IN":true});'),
            Response(watch_page()),
            Response(watch_page()),
        ]
        with self.assertRaises(core.YouTubeAuthenticationError):
            self.watch()
        with self.assertRaisesRegex(RuntimeError, "missing required"):
            self.watch()
        with patch.object(plugin_transport, "PLUGIN_YOUTUBE_PAGE_BYTES", 10), self.assertRaisesRegex(RuntimeError, "watch page"):
            self.watch()
        with patch.object(plugin_transport, "PLUGIN_YOUTUBE_RESPONSE_BYTES", 10), self.assertRaisesRegex(RuntimeError, "initial data"):
            self.watch()
        self.youtube = self.youtube.with_name("missing")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.watch()
        self.assertEqual(self.pace.call_count, 4)

    def test_session_limits_are_bytes_and_invalid_inputs_never_leave_the_host(self) -> None:
        self.opener.open.side_effect = [Response(watch_page()), Response('{"test":true}'), Response('{"x":1}')]
        session = self.watch()
        with self.assertRaisesRegex(TypeError, "object"):
            session.request_json("next", [])
        with self.assertRaisesRegex(ValueError, "click tracking"):
            session.request_json("next", {}, click_tracking_params="é" * 8300)
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            session.request_json("next", {"opaque": "é" * 33000})
        self.assertEqual(self.pace.call_count, 1)
        with patch.object(plugin_transport, "PLUGIN_YOUTUBE_RESPONSE_BYTES", 10), self.assertRaisesRegex(RuntimeError, "response"):
            session.request_json("next", {})
        with patch.object(plugin_transport, "PLUGIN_YOUTUBE_RESPONSE_BYTES", 7), self.assertRaisesRegex(RuntimeError, "response"):
            session.request_json("next", {})
        self.assertEqual(self.pace.call_count, 3)

    def test_wire_uses_the_same_utf8_payload_that_was_checked(self) -> None:
        page = Response(watch_page())
        reply = Response("{}")
        self.opener.open.side_effect = [page, reply]
        title = "é" * 15000
        self.watch().request_json("next", {"title": title})
        body = self.sent()[1].data
        self.assertLessEqual(len(body), 64 * 1024)
        self.assertEqual(json.loads(body)["title"], title)
        self.assertEqual(page.read_sizes, [16 * 1024 * 1024 + 1])
        self.assertEqual(reply.read_sizes, [16 * 1024 * 1024 + 1])

    def test_request_and_response_limits_include_the_boundary_and_reject_one_byte_over(self) -> None:
        page = Response(watch_page())
        reply = Response(b'{"x": 1}')
        oversized = Response(b'{"x": 1}   ')
        self.opener.open.side_effect = [page, reply, oversized]
        with patch.object(plugin_transport, "PLUGIN_YOUTUBE_PAGE_BYTES", len(watch_page())):
            session = self.watch()
        context = {"client": {"clientName": "WEB", "clientVersion": "1", "visitorData": ""}}
        room = 64 * 1024 - len(json.dumps({"context": context, "value": ""}).encode())
        with patch.object(plugin_transport, "PLUGIN_YOUTUBE_RESPONSE_BYTES", 8):
            self.assertEqual(session.request_json("next", {"value": "x" * room}), {"x": 1})
            self.assertEqual(len(self.sent()[-1].data), 64 * 1024)
            with self.assertRaisesRegex(ValueError, "64 KiB"):
                session.request_json("next", {"value": "x" * (room + 1)})
            with self.assertRaisesRegex(RuntimeError, "response"):
                session.request_json("get_panel", {})
        self.assertEqual(reply.read_sizes, [9])
        self.assertEqual(oversized.read_sizes, [9])
        self.assertTrue(reply.closed and oversized.closed)
        self.assertEqual(self.pace.call_count, 3)

    def test_core_get_referer_and_non_object_api_results_preserve_caller_contract(self) -> None:
        with Response("unused") as response, self.assertRaises(ValueError):
            network.read_response_bytes(response, max_bytes=-1)
        self.assertEqual(response.read_sizes, [])
        self.opener.open.side_effect = [Response(b"bytes"), Response("[]")]
        self.assertEqual(core.request_bytes(self.opener, YT + "/test", referer=YT), (b"bytes", "text/html"))
        self.assertEqual(self.sent()[0].get_header("Referer"), YT)
        self.assertEqual(core.request_youtubei_json(self.opener, [], "key", {}, YT, "1"), [])
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            core.request_youtubei_json(self.opener, [], "key", {}, YT, "1", api_path="unknown")
        self.assertEqual(self.pace.call_count, 2)

    def test_browse_uses_matching_origin_and_independent_client_context(self) -> None:
        redirect = plugin_transport._SameOriginRedirect().redirect_request(
            urllib.request.Request(YT + "/"), None, 302, "redirect", {}, YT + "/home",
        )
        self.assertEqual(redirect.full_url, YT + "/home")
        for origin in (YT, MUSIC):
            with self.subTest(origin=origin):
                responses = [Response(browse_page(), origin), Response('{"items":[]}', origin)]
                self.opener.open.side_effect = responses
                session = self.browse(origin)
                result = session.browse(continuation="opaque")
                self.assertEqual(result, {"items": []})
                page, follow = self.sent()[-2:]
                self.assertEqual(page.full_url, origin + "/")
                self.assertEqual(follow.full_url, origin + "/youtubei/v1/browse?key=test")
                self.assertEqual(follow.get_header("Origin"), origin)
                self.assertIsNone(follow.get_header("X-goog-authuser"))
                self.assertIsNone(follow.get_header("X-goog-pageid"))
                self.assertEqual(json.loads(follow.data), {
                    "context": {"client": {"clientVersion": "2", "hl": "en"}}, "continuation": "opaque",
                })
                self.assertTrue(all(r.closed for r in responses))
        self.assertEqual(self.pace.call_count, 4)

    def test_browse_failures_close_the_response_and_never_retry(self) -> None:
        for response, error in (
            (Response("redirect", MUSIC), "refreshed cookie"),
            (Response("signed out"), "signed out"),
            (Response('ytcfg.set({"LOGGED_IN":true});'), "client configuration"),
        ):
            with self.subTest(error=error):
                self.opener.open.return_value = response
                with self.assertRaisesRegex(RuntimeError, error):
                    self.browse()
                self.assertTrue(response.closed)
        with patch.object(plugin_transport.PluginYoutubeBrowseSession, "MAX_BYTES", 5):
            self.opener.open.return_value = too_large = Response("123456789")
            with self.assertRaisesRegex(RuntimeError, "16 MiB"):
                self.browse()
            self.assertEqual(too_large.read_sizes, [6])
            self.assertTrue(too_large.closed)
        self.opener.open.side_effect = [Response(browse_page()), Response("[]"), Response('{"error":{"code":500}}')]
        session = self.browse()
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "retained"):
                session.browse(browse_id="host")
        self.assertEqual(self.opener.open.call_count, 7)

    def test_activity_get_post_and_rotation_stay_inside_the_session(self) -> None:
        rpc = "/_/FootprintsMyactivityUi/data/batchexecute"
        responses = [Response("hello", ACTIVITY), Response("done", ACTIVITY)]
        self.opener.open.side_effect = responses
        with patch.object(plugin_transport, "_save_refreshed_cookies") as save:
            with self.activity() as session:
                self.assertEqual(session.request_text("/page"), "hello")
                self.assertEqual(session.request_text(rpc, {"opaque": "a b"}), "done")
                with self.assertRaisesRegex(ValueError, "64 KiB"):
                    session.request_text(rpc, {"opaque": "x" * 65536})
                save.assert_not_called()
            save.assert_called_once_with(session._session)
        first, second = self.sent()
        self.assertEqual(first.full_url, ACTIVITY + "/page")
        self.assertIsNone(first.data)
        self.assertEqual(second.full_url, ACTIVITY + rpc)
        self.assertEqual(second.data, b"opaque=a+b")
        self.assertTrue(all(r.closed for r in responses))

    def test_activity_rejects_missing_sessions_cross_origin_and_large_responses(self) -> None:
        with self.assertRaisesRegex(plugin_transport.PluginAuthenticationError, "valid Google"):
            plugin_transport.PluginMyActivitySession(self.google.with_name("missing"), "")
        other = Response("", "https://accounts.google.com/")
        large = Response(b"x" * (16 * 1024 * 1024 + 1), ACTIVITY)
        self.opener.open.side_effect = [other, large]
        session = self.activity()
        with self.assertRaisesRegex(plugin_transport.PluginAuthenticationError, "refreshed"):
            session.request_text("/product/youtube")
        self.assertEqual(other.read_sizes, [])
        with self.assertRaisesRegex(RuntimeError, "16 MiB"):
            session.request_text("/page")
        self.assertEqual(large.read_sizes, [16 * 1024 * 1024 + 1])
        self.assertTrue(large.closed and other.closed)

    def test_activity_signed_out_malformed_and_repeated_page_have_distinct_failures(self) -> None:
        record = activity_record(1_785_376_234_140_162, "token", "Song", "Watched", YT + "/watch?v=" + VIDEO)
        repeated = json.dumps([["wrb.fr", "rpc-id", json.dumps([[record], "opaque-continuation"]), None]])
        self.opener.open.side_effect = [
            Response("ServiceLogin", ACTIVITY), Response("unrelated", ACTIVITY),
            Response(bootstrap_page(record), ACTIVITY), Response(repeated, ACTIVITY),
        ]
        session = self.activity()
        with self.assertRaisesRegex(plugin_transport.PluginAuthenticationError, "refreshed"):
            next(session.youtube_watch_pages())
        with self.assertRaisesRegex(my_activity.MyActivityError, "did not expose"):
            next(session.youtube_watch_pages())
        pages = session.youtube_watch_pages()
        for _ in range(2):
            self.assertFalse(next(pages)["complete"])
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            next(pages)
        self.assertEqual(self.opener.open.call_count, 4)


class SessionPlugin(StatePlugin):
    worker_processes = [{"id": "sample", "name": "Sample", "service": "youtube"}]

    def plan_worker(self, process, context, params):
        yield {"task_id": VIDEO, "video_id": VIDEO}

    def run_worker(self, process, task, runtime):
        if self.mode == "browse":
            self.context.youtube_browse_session().browse(browse_id="test")
        else:
            self.context.youtube_video_session(task["video_id"]).request_json(self.mode, {"continuation": "test"})
        return {"processed": 1}


class SessionQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        self.enterContext(patch("urllib.request.build_opener", return_value=self.opener))
        self.enterContext(patch("yt_library.request_pacing.pace_outbound_request"))

    def setup_library(self, name: str, mode: str = "browse") -> OfflineService:
        path = create_library(self.root / name)
        cfg = load_config(path)
        cfg.update(plugins={"example": True})
        save_config(cfg)
        provider = SessionPlugin()
        provider.mode = mode
        service = OfflineService(path, entry_points=(entry(provider),))
        self.addCleanup(service.shutdown)
        service.paths.youtube_cookies.write_bytes(netscape_cookie("youtube.com"))
        with closing(core.connect(service.database)) as conn, conn:
            core.record_cookie_auth_status(conn, "youtube", "valid", checked_at="2026-01-02T03:04:05Z")
            service.plugin_manager.enqueue_process(conn, "example", "sample", {}, manual=True)
        return service

    def run_task(self, service, conn, mode: str, body: dict | list) -> tuple[str, str]:
        row = dict(conn.execute("SELECT * FROM worker_queue").fetchone())
        page = browse_page() if mode == "browse" else watch_page()
        self.opener.open.side_effect = [Response(page), Response(json.dumps(body))]
        self.opener.open.reset_mock()
        worker = plugins.PluginTaskWorker()
        result = worker.start(service.database, service.plugin_manager, row)
        worker._thread.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.opener.open.call_count, 2)
        run = conn.execute("SELECT status, outcome, finished_at FROM plugin_worker_runs WHERE run_id=?",
                           (result["run_id"],)).fetchone()
        self.assertTrue(run["finished_at"])
        return run["status"], run["outcome"]

    def test_session_rejections_keep_the_same_job_and_only_hold_its_library(self) -> None:
        sibling = self.setup_library("sibling")
        for mode in ("browse", "next", "get_panel"):
            for reason, body in (
                ("cookies_rejected", {"responseContext": {"mainAppWebResponseContext": {"loggedOut": True}}}),
                ("short", {"responseContext": {"loggedOut": True}}),
                ("bot_challenge", {"error": {"message": "Sign in to confirm you're not a bot."}}),
            ):
                with self.subTest(mode=mode, response=reason):
                    service = self.setup_library(f"{mode}-{reason}", mode)
                    with closing(core.connect(service.database)) as conn:
                        before = dict(conn.execute("SELECT * FROM worker_queue").fetchone())
                        self.assertEqual(self.run_task(service, conn, mode, body), ("interrupted", "cancelled"))
                        self.assertEqual(dict(conn.execute("SELECT * FROM worker_queue").fetchone()), before)
                        block = core.external_service_block(conn, "youtube")
                        challenge = reason == "bot_challenge"
                        self.assertEqual(block["reason_code"], "bot_challenge" if challenge else "cookies_rejected")
                        cookie = core.cookie_auth_statuses(conn)["youtube"]
                        self.assertEqual(cookie["status"], "valid" if challenge else "rejected")
                        self.assertEqual(cookie["last_valid_at"], "2026-01-02T03:04:05Z")
                        with conn:
                            core.clear_external_service_block(conn, "youtube")
                        self.assertEqual(self.run_task(service, conn, mode, {"responseContext": {"loggedOut": False}}),
                                         ("complete", "complete"))
                        self.assertEqual(core.worker_queue_count(conn), 0)
        status = core.admin_runtime_status(sibling.database)
        self.assertFalse(status["youtubeBlock"]["blocked"])
        self.assertEqual(status["workerQueueCount"], 1)

    def test_non_object_response_is_an_ordinary_worker_failure_not_a_hold(self) -> None:
        for mode in ("browse", "next", "get_panel"):
            with self.subTest(mode=mode):
                service = self.setup_library(mode, mode)
                with closing(core.connect(service.database)) as conn:
                    self.assertEqual(self.run_task(service, conn, mode, []), ("error", "worker_error"))
                    self.assertFalse(core.external_service_block(conn, "youtube")["blocked"])
                    self.assertEqual(core.cookie_auth_statuses(conn)["youtube"]["status"], "valid")
                    self.assertEqual(core.worker_queue_count(conn), 0)
