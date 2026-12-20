"""Exercise real Admin uploads and cookie rotation using only temporary exports."""

import http.cookiejar
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from tests.session_fixture import netscape_cookie
from tests.activity_fixture import activity_record, bootstrap_page
from yt_library.sources import my_activity as activity
from yt_library.cookie_files import replace_cookie_file
from yt_library.plugin_transport import PluginMyActivitySession


DOMAIN = "myactivity.google.com"
ORIGINAL = netscape_cookie(DOMAIN)
UPDATED = ORIGINAL.replace(b"secret-value", b"fresh-upload")


class ActivityRotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "google.txt"
        self.path.write_bytes(ORIGINAL)

    def upload(self) -> None:
        replace_cookie_file(self.path, UPDATED, (DOMAIN,), expected_kind="google")

    def assert_upload_retained(self) -> None:
        self.assertEqual(self.path.read_bytes(), UPDATED)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_upload_between_load_and_opener_construction_wins(self) -> None:
        with patch("urllib.request.build_opener", side_effect=lambda *_: self.upload()):
            session = activity._my_activity_opener(self.path)
        self.assertFalse(activity._save_refreshed_cookies(session))
        self.assert_upload_retained()

    def test_export_replaced_during_parse_does_not_start_a_session(self) -> None:
        load = http.cookiejar.MozillaCookieJar.load

        def loading(jar, **kwargs):
            load(jar, **kwargs)
            self.path.write_bytes(UPDATED)

        with patch.object(http.cookiejar.MozillaCookieJar, "load", new=loading):
            with self.assertRaisesRegex(activity.MyActivityError, "changed"):
                activity._my_activity_opener(self.path)
        self.assert_upload_retained()

    def test_plugin_exit_does_not_undo_same_timestamp_replacement(self) -> None:
        stamp = self.path.stat().st_mtime_ns
        with PluginMyActivitySession(self.path, ""):
            self.path.write_bytes(UPDATED)
            os.utime(self.path, ns=(stamp, stamp))
        self.assert_upload_retained()

    def test_admin_upload_during_worker_serialization_wins(self) -> None:
        service = OfflineService(create_library(self.root / "amber"))
        self.addCleanup(service.shutdown)
        self.path = service.paths.my_activity_cookies
        self.path.write_bytes(ORIGINAL)
        save = http.cookiejar.MozillaCookieJar.save

        def upload_during_save(jar, filename, **kwargs):
            save(jar, filename, **kwargs)
            with service.request(
                "/api/admin/cookies/google", method="POST", body=UPDATED,
                **{"X-YT-Library-Admin": "1", "Content-Type": "text/plain"},
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertNotIn(b"fresh-upload", response.read())

        record = activity_record(
            1_785_376_234_140_162, "id", "Item", "Watched", "https://www.youtube.com/watch?v=abcdefghijk",
        )
        with patch.object(activity, "_fetch_my_activity_page", return_value=bootstrap_page(record)), \
                patch.object(http.cookiejar.MozillaCookieJar, "save", new=upload_during_save):
            pages = activity.fetch_my_activity_pages(self.path)
        self.assertEqual(len(pages[0].events), 1)
        self.assert_upload_retained()

    def test_first_rotation_wins_and_other_library_is_independent(self) -> None:
        other = self.root / "other.txt"
        other.write_bytes(ORIGINAL)
        first, second, sibling = [activity._my_activity_opener(p) for p in (self.path, self.path, other)]
        for session, value in ((first, "first"), (second, "second"), (sibling, "sibling")):
            next(iter(session.cookie_jar)).value = value
        self.assertTrue(activity._save_refreshed_cookies(first))
        self.assertTrue(activity._save_refreshed_cookies(sibling))
        self.assertFalse(activity._save_refreshed_cookies(second))
        self.assertIn(b"\tfirst", self.path.read_bytes())
        self.assertNotIn(b"second", self.path.read_bytes())
        self.assertIn(b"\tsibling", other.read_bytes())

    def test_removed_export_is_not_recreated_before_or_during_save(self) -> None:
        for step in ("before", "during"):
            with self.subTest(step=step):
                self.path.write_bytes(ORIGINAL)
                session = activity._my_activity_opener(self.path)
                if step == "before":
                    self.path.unlink()
                with patch.object(session.cookie_jar, "save", side_effect=lambda *a, **kw: self.path.unlink()):
                    self.assertFalse(activity._save_refreshed_cookies(session))
                self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_staging_or_replace_leaves_no_partial_export(self) -> None:
        session = activity._my_activity_opener(self.path)

        def fail(filename: str, **kwargs):
            Path(filename).write_bytes(b"partial")
            raise OSError("interrupted")

        for failure in (
            patch.object(session.cookie_jar, "save", side_effect=fail),
            patch("yt_library.cookie_files.os.replace", side_effect=OSError("interrupted")),
        ):
            with self.subTest(failure=failure), failure, self.assertRaisesRegex(OSError, "interrupted"):
                activity._save_refreshed_cookies(session)
            self.assertEqual(self.path.read_bytes(), ORIGINAL)
            self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_bad_or_expired_file_never_builds_opener_or_echoes_file_contents(self) -> None:
        with patch("urllib.request.build_opener") as build:
            self.path.unlink()
            with self.assertRaisesRegex(activity.MyActivityError, "not found"):
                activity._my_activity_opener(self.path)
            for content, message in (
                (b"invalid", "Netscape"),
                (netscape_cookie("youtube.com"), "no google.com"),
                (netscape_cookie(DOMAIN, expires=1), "no google.com"),
            ):
                self.path.write_bytes(content)
                with self.subTest(message=message), self.assertRaisesRegex(activity.MyActivityError, message):
                    activity._my_activity_opener(self.path)
            self.path.write_bytes(ORIGINAL + b"malformed-synthetic-row\n")
            with self.assertWarns(UserWarning), self.assertRaises(activity.MyActivityError) as error:
                activity._my_activity_opener(self.path)
            self.assertNotIn("malformed-synthetic-row", str(error.exception))
            build.assert_not_called()
