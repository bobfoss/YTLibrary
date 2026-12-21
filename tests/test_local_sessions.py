"""Exercise local export interpretation and remote checks without any network access."""

import http.cookiejar
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from tests.session_fixture import netscape_cookie
from yt_library import core
from yt_library.sources import my_activity
from yt_library.cookie_files import cookie_file_status
from yt_library.network import ProxyUnavailableError


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "synthetic.txt"

    def test_youtube_local_check_and_diagnostics_share_eligible_domains(self) -> None:
        for domain, accepted in (
            ("youtube.com", True), ("music.youtube.com", True), ("google.com", True),
            ("accounts.google.com", True), ("other-youtube.com", False), ("other-google.com", False),
            ("youtube.com.example.test", False),
        ):
            with self.subTest(domain=domain):
                self.path.write_bytes(netscape_cookie(domain))
                self.assertEqual(core.youtube_session_status(self.path).valid, accepted)
                self.assertEqual(len(core.youtube_auth_cookies(self.path)), int(accepted))
                self.assertIn(f"auth_cookies={int(accepted)};", core.youtube_cookie_diagnostics(self.path))
                status = cookie_file_status(self.path, ("youtube.com", "google.com"))
                self.assertEqual(status["valid"], accepted)

    def test_archive_and_activity_respect_domain_boundaries(self) -> None:
        for domain, valid in (
            ("tube.archivarix.net", True), ("archivarix.net", True), ("other-archivarix.net", False),
        ):
            with self.subTest(domain=domain):
                self.path.write_bytes(netscape_cookie(domain).replace(b"SID", b"__Secure-better-auth.session_token"))
                self.assertEqual(core.archivarix_session_status(self.path).valid, valid)
        self.path.write_bytes(netscape_cookie("other-google.com"))
        with self.assertRaisesRegex(my_activity.MyActivityError, "no google.com"):
            my_activity._my_activity_opener(self.path)

    def test_missing_file_stays_missing_and_bad_file_is_unreadable(self) -> None:
        self.assertFalse(core.youtube_session_status(self.path).valid)
        with core.temporary_ytdlp_cookie_file(self.path) as working_copy:
            self.assertIsNone(working_copy)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"not-an-export")
        for check in (core.youtube_session_status, core.archivarix_session_status):
            result = check(self.path)
            self.assertEqual(result.status, "error")
            self.assertIn("could not be read", result.message)
        self.assertIn("unreadable", core.youtube_cookie_diagnostics(self.path))

    def test_legacy_header_prefix_is_accepted_only_for_local_session_reads(self) -> None:
        original = b"preface\n" + netscape_cookie("youtube.com")
        self.path.write_bytes(original)
        self.assertTrue(core.youtube_session_status(self.path).valid)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(cookie_file_status(self.path, ("youtube.com",))["valid"])
        with core.temporary_ytdlp_cookie_file(self.path) as working_copy:
            self.assertEqual(working_copy.read_bytes(), original)
            working_copy.write_bytes(b"modified")
        self.assertFalse(working_copy.exists())
        self.assertEqual(self.path.read_bytes(), original)
        with self.assertWarns(UserWarning), self.assertRaises(http.cookiejar.LoadError) as error:
            self.path.write_bytes(original + b"malformed-synthetic-row\n")
            core.load_cookie_jar(self.path)
        self.assertNotIn("malformed-synthetic-row", str(error.exception))

    def test_jar_bound_to_opener_and_local_check_make_no_requests(self) -> None:
        self.path.write_bytes(netscape_cookie("youtube.com"))
        with patch.object(core, "request_text") as request:
            self.assertTrue(core.youtube_session_status(self.path).valid)
            request.assert_not_called()
        opener = core.load_cookie_opener(self.path)
        jar = core.opener_cookie_jar(opener)
        self.assertEqual(core.cookie_value(jar, ("SID",)), "secret-value")
        self.assertEqual(core.cookie_value(jar, ("missing",)), "")
        self.assertIsNone(core.opener_cookie_jar(core.network_opener()))

    def test_remote_check_distinguishes_transport_problem_and_proxy_hold(self) -> None:
        self.path.write_bytes(netscape_cookie("youtube.com"))
        with patch.object(core, "request_text") as request:
            request.side_effect = urllib.error.URLError("offline")
            check = core.youtube_session_status(self.path, verify_remote=True)
            self.assertEqual(check.status, "error")
            self.assertIn("offline", check.message)
            request.side_effect = ConnectionRefusedError()
            with self.assertRaises(ProxyUnavailableError):
                core.youtube_session_status(self.path, verify_remote=True, proxy_url="socks5://localhost:9876")

    def test_remote_verification_uses_the_configured_export_for_history(self) -> None:
        self.path.write_bytes(netscape_cookie("youtube.com"))
        with patch.object(core, "request_text", return_value='{"LOGGED_IN":true} ServiceLogin') as request:
            self.assertEqual(core.youtube_session_status(self.path, verify_remote=True), core.SessionCheck("valid"))
        opener, url = request.call_args.args
        self.assertEqual(url, "https://www.youtube.com/feed/history")
        jar = core.opener_cookie_jar(opener)
        self.assertEqual(Path(jar.filename), self.path)
