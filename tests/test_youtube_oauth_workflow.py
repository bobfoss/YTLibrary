"""Credential lifecycle with synthetic files, fake Google services and no user interaction."""

from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from yt_library import youtube_data_api as api
from yt_library.request_pacing import QueueRateLimitStop, stop_on_http_429


class FakeRequest:
    def __init__(self, session=None):
        self.session = session

    def __call__(self, *args, **kwargs):
        return SimpleNamespace(status=kwargs["response_status"])


class OAuthWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.root / "desktop.json"
        self.client.write_text("{}", encoding="utf-8")
        self.token = self.root / "state" / "token.json"
        self.token.parent.mkdir()
        self.token.write_bytes(b"fixture")
        self.credentials = Mock(valid=True, expired=False, refresh_token="synthetic")
        self.credentials.to_json.return_value = '{"label":"mock"}'
        self.loader = Mock()
        self.loader.from_authorized_user_file.return_value = self.credentials
        self.flow = Mock()
        self.consent = self.flow.from_client_secrets_file.return_value.run_local_server
        self.consent.return_value = self.credentials
        self.build = Mock()
        self.deps = self.enterContext(patch.object(
            api, "_google_dependencies", return_value=(FakeRequest, self.loader, self.flow, self.build),
        ))

    def test_missing_paths_and_dependencies_report_setup_without_consent(self) -> None:
        with self.assertRaisesRegex(api.YouTubeDataApiNotConfigured, "client-secret"):
            api.authorize_youtube_data_api(self.root / "missing", self.token)
        with self.assertRaisesRegex(api.YouTubeDataApiNotConfigured, "token is missing"):
            api.build_youtube_data_service(self.client, self.root / "missing")
        self.consent.assert_not_called()
        self.loader.from_authorized_user_file.assert_not_called()

    def test_explicit_consent_uses_read_only_scope_and_saves_exactly_one_newline(self) -> None:
        for suffix in ("", "\n"):
            self.credentials.to_json.return_value = '{"status":"ok"}' + suffix
            target = self.root / "new" / "nested.json"
            self.assertEqual(api.authorize_youtube_data_api(self.client, target), target)
            self.assertEqual(target.read_bytes(), b'{"status":"ok"}\n')
            self.assertEqual(list(target.parent.iterdir()), [target])
        self.flow.from_client_secrets_file.assert_called_with(str(self.client), [api.YOUTUBE_READONLY_SCOPE])
        self.consent.assert_called_with(port=0, open_browser=True)

    def test_write_failure_keeps_previous_file_and_cleans_temp(self) -> None:
        with patch.object(api.os, "replace", side_effect=PermissionError("blocked")):
            with self.assertRaisesRegex(PermissionError, "blocked"):
                api.authorize_youtube_data_api(self.client, self.token)
        self.assertEqual(self.token.read_bytes(), b"fixture")
        self.assertEqual(list(self.token.parent.iterdir()), [self.token])

    def test_parse_consent_refresh_and_build_errors_never_display_private_details(self) -> None:
        for failure, operation, kind, expected in (
            (self.loader.from_authorized_user_file, api.build_youtube_data_service, api.YouTubeDataApiAuthenticationError, "load"),
            (self.consent, api.authorize_youtube_data_api, api.YouTubeDataApiAuthenticationError, "authorization"),
            (self.build, api.build_youtube_data_service, api.YouTubeDataApiError, "initialize"),
            (self.credentials.refresh, api.build_youtube_data_service, api.YouTubeDataApiAuthenticationError, "refresh"),
        ):
            with self.subTest(expected=expected):
                self.credentials.expired = failure is self.credentials.refresh
                failure.side_effect = ValueError("private provider content")
                try:
                    with self.assertRaisesRegex(kind, expected) as raised:
                        operation(self.client, self.token)
                    self.assertNotIn("private provider content", str(raised.exception))
                    self.assertEqual(self.token.read_bytes(), b"fixture")
                finally:
                    failure.side_effect = None

    def test_invalid_consent_keeps_the_existing_grant(self) -> None:
        self.credentials.valid = False
        with self.assertRaisesRegex(api.YouTubeDataApiAuthenticationError, "no longer valid"):
            api.authorize_youtube_data_api(self.client, self.token)
        self.assertEqual(self.token.read_bytes(), b"fixture")

    def test_refresh_checks_validity_before_replacing_the_saved_token(self) -> None:
        self.credentials.expired = True
        self.credentials.valid = False
        for refresh_token in ("synthetic", None):
            with self.subTest(refreshable=bool(refresh_token)):
                self.credentials.refresh_token = refresh_token
                with self.assertRaisesRegex(api.YouTubeDataApiAuthenticationError, "no longer valid"):
                    api.build_youtube_data_service(self.client, self.token)
                self.assertEqual(self.token.read_bytes(), b"fixture")
        self.credentials.refresh.assert_called_once()
        self.build.assert_not_called()

    def test_direct_and_proxied_refresh_check_rate_limits_and_reuse_one_grant(self) -> None:
        self.credentials.expired = True
        proxy = "socks5h://test:synthetic@proxy.invalid:1080"
        self.credentials.refresh.side_effect = lambda request: request(response_status=200)
        for address in ("", proxy):
            with (
                self.subTest(address=address),
                patch("requests.Session") as session,
                patch("httplib2.Http") as http,
                patch("google_auth_httplib2.AuthorizedHttp") as authorized,
            ):
                self.assertIs(api.build_youtube_data_service(self.client, self.token, address), self.build.return_value)
                self.loader.from_authorized_user_file.assert_called_with(str(self.token), [api.YOUTUBE_READONLY_SCOPE])
                self.assertEqual(self.token.read_bytes(), b'{"label":"mock"}\n')
                self.assertEqual(http.call_args.kwargs["timeout"], 30)
                request = self.credentials.refresh.call_args.args[0]
                if address:
                    wrapped = session.return_value
                    self.assertIs(request.session, wrapped.__enter__.return_value)
                    self.assertIs(request.session.trust_env, False)
                    request.session.proxies.update.assert_called_once_with({"http": address, "https": address})
                    wrapped.__exit__.assert_called_once()
                    info = http.call_args.kwargs["proxy_info"]
                    self.assertEqual((info.proxy_host, info.proxy_port, info.proxy_rdns), ("proxy.invalid", 1080, True))
                else:
                    session.assert_not_called()
                    self.assertIsNone(request.session)
                authorized.assert_called_once_with(self.credentials, http=http.return_value)
                self.build.assert_called_with("youtube", "v3", http=authorized.return_value, cache_discovery=False)
        self.consent.assert_not_called()

    def test_refresh_429_interrupts_without_overwriting_or_building_a_service(self) -> None:
        self.credentials.expired = True
        self.credentials.refresh.side_effect = lambda request: request(response_status=429)
        with stop_on_http_429(), self.assertRaisesRegex(QueueRateLimitStop, "Google OAuth"):
            api.build_youtube_data_service(self.client, self.token)
        self.assertEqual(self.token.read_bytes(), b"fixture")
        self.build.assert_not_called()

    def test_usable_grant_without_expiry_is_not_refreshed_or_rewritten(self) -> None:
        self.credentials.expiry = None
        status = api.youtube_oauth_status(self.token, enabled=True)
        self.assertEqual((status["status"], status["expiresAt"]), ("ready", ""))
        self.assertIs(api.build_youtube_data_service(self.client, self.token), self.build.return_value)
        self.credentials.refresh.assert_not_called()
        self.consent.assert_not_called()
        self.assertEqual(self.token.read_bytes(), b"fixture")

    def test_no_proxy_or_credential_io_for_invalid_proxy(self) -> None:
        for url in ("   ", "http://not-supported.invalid", "socks5h://proxy.invalid:0"):
            with self.subTest(url=url), self.assertRaisesRegex(api.YouTubeDataApiError, "proxy"):
                api.build_youtube_data_service(self.client, self.token, url)
        self.loader.from_authorized_user_file.assert_not_called()
        self.build.assert_not_called()


class DependencyTests(unittest.TestCase):
    def test_missing_dependencies_are_reported_as_a_setup_issue(self) -> None:
        with patch.dict(sys.modules, {"google_auth_oauthlib.flow": None}):
            with self.assertRaisesRegex(api.YouTubeDataApiNotConfigured, "dependencies"):
                api._google_dependencies()
