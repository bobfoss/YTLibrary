"""Exercise HTTP and HTTPS proxy transports without a network, local proxy or credentials."""

from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from yt_library import network, server


PROXY = "socks5h://proxy.invalid:1080"


class ProxyTests(unittest.TestCase):
    def test_proxy_port_range_matches_browser_and_failed_settings_leave_config_intact(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = create_library(root / "library")
        host = OfflineService(path)
        self.addCleanup(host.shutdown)
        stored = path.read_bytes()
        for port in ("not-a-port", "65536", "0"):
            with self.subTest(port=port):
                url = f"socks5://proxy.invalid:{port}"
                with self.assertRaisesRegex(ValueError, "valid port"):
                    network.ytdlp_proxy_options(url)
                with host.request("/api/admin/settings?proxy=" + url + "&use_proxy=1", method="POST") as response:
                    self.assertEqual(response.status, 400)
                    self.assertIn("valid port", json.load(response)["error"])
                self.assertEqual(path.read_bytes(), stored)
                self.assertFalse(host.config["use_proxy"])
                host.request_restart.assert_not_called()
        for port in (1, 65535):
            url = f"socks5://proxy.invalid:{port}"
            self.assertEqual(network.ytdlp_proxy_options(url), {"proxy": url})

    def test_transport_keeps_destination_tls_host_and_only_tunnels_when_requested(self) -> None:
        proxy = network.parse_socks5_proxy_url(PROXY)
        for secure in (True, False):
            for tunnel in (True, False):
                with self.subTest(secure=secure, tunnel=tunnel):
                    module = Mock(SOCKS5=2)
                    cls = network._Socks5HTTPSConnection if secure else network._Socks5HTTPConnection
                    connection = cls("first.invalid", socks_module=module, proxy=proxy, timeout=7)
                    self.addCleanup(connection.close)
                    connection._context = context = Mock()
                    connection._tunnel = Mock()
                    if tunnel:
                        connection.set_tunnel("second.invalid")
                    connection.connect()
                    module.create_connection.assert_called_once_with(
                        ("first.invalid", 443 if secure else 80), timeout=7, source_address=None,
                        proxy_type=2, proxy_addr="proxy.invalid", proxy_port=1080, proxy_rdns=True,
                        proxy_username=None, proxy_password=None,
                    )
                    self.assertEqual(connection._tunnel.call_count, int(tunnel))
                    raw = module.create_connection.return_value
                    if secure:
                        context.wrap_socket.assert_called_once_with(
                            raw, server_hostname="second.invalid" if tunnel else "first.invalid",
                        )
                        self.assertIs(connection.sock, context.wrap_socket.return_value)
                    else:
                        context.wrap_socket.assert_not_called()
                        self.assertIs(connection.sock, raw)

    def test_http_handler_passes_its_own_connection_and_request(self) -> None:
        handler = network._Socks5HTTPHandler(Mock(), network.parse_socks5_proxy_url(PROXY))
        request = urllib.request.Request("http://service.invalid/path")
        with patch.object(handler, "do_open", return_value="response") as do_open:
            self.assertEqual(handler.http_open(request), "response")
            do_open.assert_called_once_with(handler._connection, request)

    def test_nested_failure_handles_cycles_and_removes_the_full_user_info(self) -> None:
        proxy_error = type("ProxyError", (OSError,), {"__module__": "socks"})
        remote = type("RemoteFailure", (proxy_error,), {})("unreachable")
        inner = urllib.error.URLError(remote)
        outer = RuntimeError("socks5h://reader:synthetic@fragment@proxy.invalid:1080", inner)
        inner.__context__ = outer
        outer.__cause__ = inner
        result = network.proxy_unavailable_error(outer, PROXY)
        self.assertIsInstance(result, network.ProxyUnavailableError)
        self.assertIn("socks5h://proxy.invalid:1080", str(result))
        for text in ("reader", "synthetic", "fragment"):
            self.assertNotIn(text, str(result))
        unrelated = RuntimeError("timeout")
        nested = RuntimeError(unrelated)
        unrelated.__context__ = nested
        self.assertIsNone(network.proxy_unavailable_error(unrelated, PROXY))

    def test_redaction_covers_encoded_and_unescaped_delimiters_without_hiding_another_endpoint(self) -> None:
        for userinfo in ("user:pass%20word", "user:pass word", "user:pass@word", "user:pass@word@", "user:p@ss word"):
            with self.subTest(userinfo=userinfo):
                error = network.ProxyUnavailableError(
                    f"SOCKS5H://{userinfo}@one.invalid:1081 / socks5://other:value@two.invalid:1082"
                )
                self.assertEqual(str(network.proxy_unavailable_error(error, PROXY)),
                                 "SOCKS5H://one.invalid:1081 / socks5://two.invalid:1082")
        for source, expected in (
            (PROXY, PROXY),
            ("socks5h://reader:pass@[::1]:1080", "socks5h://[::1]:1080"),
            ("socks5h://reader:pass@host.invalid", "socks5h://host.invalid"),
        ):
            suffix = " failed for sample@example.invalid"
            error = network.ProxyUnavailableError(source + suffix)
            self.assertEqual(str(network.proxy_unavailable_error(error, PROXY)), expected + suffix)

    def test_access_log_omits_proxy_drafts_on_rejection_as_well_as_success(self) -> None:
        handler = object.__new__(server.LibraryHandler)
        handler.command, handler.request_version = "POST", "HTTP/1.1"
        handler.path = "/api/admin/settings?proxy=socks5h%3A%2F%2Fexample%3Avalue%40host.invalid%3A1080"
        handler.requestline = f"{handler.command} {handler.path} {handler.request_version}"
        with redirect_stderr(StringIO()) as output:
            handler.log_request(200, 20)
            handler.log_request(400, 15)
        text = output.getvalue()
        self.assertIn('"POST /api/admin/settings HTTP/1.1" 200 20', text)
        self.assertIn('"POST /api/admin/settings HTTP/1.1" 400 15', text)
        self.assertNotIn("proxy=", text)
        self.assertNotIn("value", text)

    def test_target_error_keeps_its_type_but_an_unsuccessful_probe_blocks_start(self) -> None:
        module = Mock(SOCKS5=2)
        failure = TimeoutError(" request \n timed out ")
        module.create_connection.side_effect = failure
        connection = network._Socks5HTTPConnection(
            "first.invalid", socks_module=module, proxy=network.parse_socks5_proxy_url(PROXY),
        )
        with self.assertRaises(TimeoutError) as raised:
            connection.connect()
        self.assertIs(raised.exception, failure)
        with patch.object(network, "_load_socks_module", return_value=module):
            success, reason = network.probe_socks5_proxy(PROXY, target_host="first.invalid")
        self.assertFalse(success)
        self.assertEqual(reason, "SOCKS5 proxy proxy.invalid:1080 is unavailable: request timed out")
        self.assertEqual(module.create_connection.call_count, 2)

    def test_failed_probe_cleanup_does_not_escape_the_dispatcher_start_check(self) -> None:
        module = Mock(SOCKS5=2)
        close = module.create_connection.return_value.close
        close.side_effect = ConnectionResetError("reset on close")
        with patch.object(network, "_load_socks_module", return_value=module):
            self.assertEqual(network.probe_socks5_proxy(""), (True, ""))
            module.create_connection.assert_not_called()
            success, reason = network.probe_socks5_proxy(PROXY)
        self.assertFalse(success)
        self.assertIn("reset on close", reason)
        close.assert_called_once_with()
