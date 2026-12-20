"""Exercise body limits through the actual HTTP parser before any mutation."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import VIDEO, create_library
from tests.offline_service import OfflineService
from tests.session_fixture import netscape_cookie
from yt_library.cookie_files import MAX_COOKIE_FILE_BYTES


class RequestBodyTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = OfflineService(create_library(root / "library"))
        self.addCleanup(self.service.shutdown)
        self.service.installer = Mock(token="local-test")
        self.service.installer.maintenance.return_value = False
        self.service.installer.busy.return_value = False
        self.service.installer.supported.return_value = True
        self.route = self.enterContext(patch.object(self.service.plugins, "handle_api", return_value=(200, {"ok": True})))
        self.cookies = self.service.paths.my_activity_cookies
        self.original = netscape_cookie("myactivity.google.com")
        self.cookies.write_bytes(self.original)
        self.export = self.original.replace(b"secret-value", b"temporary")
        self.admin = {"X-YT-Library-Admin": "1", "Origin": f"http://127.0.0.1:{self.service.config['port']}"}
        self.cookie_headers = {**self.admin, "Content-Type": "text/plain; charset=utf-8"}
        self.package_headers = {**self.admin, "X-YT-Library-Token": self.service.installer.token}

    def send(self, target: str, expected: int, body: bytes, headers: dict) -> dict:
        method = "PUT" if target.startswith("annotations/") else "POST"
        with self.service.request("/api/" + target, method=method, body=body, **headers) as response:
            self.assertEqual(response.status, expected)
            payload = json.load(response)
            self.assertIn("ok" if expected < 300 else "error", payload)
            self.assertNotIn("secret-value", str(payload))
            self.assertNotIn("temporary", str(payload))
            return payload

    def assert_untouched(self) -> None:
        self.assertEqual(self.cookies.read_bytes(), self.original)
        self.route.assert_not_called()
        self.service.installer.refresh.assert_not_called()
        self.service.installer.begin.assert_not_called()
        with closing(sqlite3.connect(self.service.database)) as db:
            self.assertEqual(db.execute("SELECT note FROM videos WHERE video_id=?", (VIDEO,)).fetchone(),
                             ("Amber note 0:12",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM metadata_worker_log").fetchone(), (0,))

    def test_partial_but_parseable_bodies_never_reach_any_writer(self) -> None:
        for target, body, headers, status in [
            ("admin/cookies/google", self.export, self.cookie_headers, 400),
            ("annotations/video/" + VIDEO, b'{"note":"updated"}', {}, 400),
            ("plugins/example/save", b'{"edit":1}', {}, 400),
            ("admin/plugin-packages", b'{"action":"refresh"}', self.package_headers, 409),
        ]:
            with self.subTest(target=target):
                self.send(target, status, body, {**headers, "Content-Length": str(len(body) + 1)})
        self.assert_untouched()

    def test_correct_lengths_allow_normal_writes_including_utf8_bytes(self) -> None:
        headers = {"Content-Type": "Application/JSON; charset=UTF-8"}
        note = "Stéréo 🎵"
        data = json.dumps({"note": note}, ensure_ascii=False).encode()
        self.assertEqual(self.send("annotations/video/" + VIDEO, 200, data, headers)["note"], note)
        self.send("admin/cookies/google", 200, self.export, self.cookie_headers)
        self.assertEqual(self.cookies.read_bytes(), self.export)
        self.send("plugins/example/save", 200, b'{"edit":1}', headers)
        self.route.assert_called_once_with("example", "POST", "save", {}, {"edit": 1})
        self.send("admin/plugin-packages", 202, b'{"action":"refresh"}', {**self.package_headers, **headers})
        self.service.installer.refresh.assert_called_once_with(self.service.config)

    def test_cookie_failures_do_not_replace_file_or_record_success(self) -> None:
        for target, status, headers in [
            ("absent", 404, {}),
            ("google", 403, {"X-YT-Library-Admin": "0"}),
            ("google", 403, {"Origin": "http://localhost:18800"}),
            ("google", 403, {"Origin": "http://["}),
            ("google", 415, {"Content-Type": "text/html"}),
            ("google", 415, {"Content-Type": "text/plain-extra"}),
            ("google", 413, {"Content-Length": "oops"}),
            ("google", 413, {"Content-Length": "0"}),
            ("google", 413, {"Content-Length": str(MAX_COOKIE_FILE_BYTES + 1)}),
        ]:
            with self.subTest(status=status, headers=headers):
                self.send("admin/cookies/" + target, status, self.export, {**self.cookie_headers, **headers})
        self.assert_untouched()

    def test_invalid_text_and_incomplete_json_are_rejected_before_annotation_changes(self) -> None:
        for data, headers, status in [
            (b"{}", {"Content-Type": "application/jsonp"}, 415),
            (b"{}", {"Origin": "http://["}, 403),
            (b'{"note":"\x5cud800"}', {}, 400),
            (b'{"note":"ok","other":NaN}', {}, 400),
            (b'{"note":', {}, 400),
            (b"[" * 1100 + b"]" * 1100, {}, 400),
        ]:
            with self.subTest(prefix=data[:12], status=status):
                self.send("annotations/video/" + VIDEO, status, data, headers)
        self.assert_untouched()

    def test_package_requests_reject_missing_origin_wrong_type_and_malformed_data(self) -> None:
        for data, headers, status in [
            (b"{}", {"Origin": ""}, 403),
            (b"{}", {"Origin": "http://["}, 403),
            (b"{}", {"Content-Type": "application/jsonp"}, 409),
            (b"{" + b" " * 4096, {}, 409),
            (b"[" * 1100 + b"]" * 1100, {}, 409),
            (b'{"action": NaN}', {}, 409),
        ]:
            self.send("admin/plugin-packages", status, data, {**self.package_headers, **headers})
        self.assert_untouched()
