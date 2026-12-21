"""Exercise real cache files and imports with only synthetic transport responses."""

from contextlib import closing, redirect_stdout
from dataclasses import replace
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

from tests.library_fixture import CHANNEL, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core, server, thumbnails
from yt_library.application.paths import LibraryPaths
from yt_library.config import load_config

ART = "https://example.test/image.jpg"


class ThumbnailTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = LibraryPaths.from_config(load_config(create_library(self.root / "amber")))
        self.enterContext(patch.object(server, "ROOT", self.root))
        self.get = self.enterContext(patch.object(core, "request_bytes", return_value=(b"fixture", "image/png")))
        self.opener = object()

    def test_cache_files_are_routable_with_their_own_referer_and_timeout(self) -> None:
        service = OfflineService(self.paths.config_file)
        self.addCleanup(service.shutdown)
        subject = "a test+id"
        for write, directory, name, referer in (
            (core.cache_thumbnail, self.paths.thumbnail_dir, "a_test_id.png", "playlist?list="),
            (core.cache_video_thumbnail, self.paths.video_thumbnail_dir, "a_test_id.png", "watch?v="),
            (core.cache_channel_thumbnail, self.paths.video_thumbnail_dir, "a_test_id_channel.png", "watch?v="),
        ):
            with self.subTest(writer=write.__name__):
                self.get.reset_mock()
                self.assertEqual(write(self.opener, subject, "", directory), "")
                self.get.assert_not_called()
                self.get.side_effect = TimeoutError()
                self.assertEqual(write(self.opener, subject, ART, directory), "")
                self.get.side_effect = None
                payload = write.__name__.encode()
                self.get.return_value = (payload, "image/png")
                route = write(self.opener, subject, ART, directory)
                self.assertEqual(route, directory.name + "/" + name)
                self.assertEqual((directory / name).read_bytes(), payload)
                self.get.assert_called_with(self.opener, ART, timeout=30,
                                            referer=f"https://www.youtube.com/{referer}{subject}")
                with service.request("/" + route) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), payload)

    def test_custom_channel_referer_and_mime_fallback(self) -> None:
        self.get.return_value = (b"avatar", "")
        route = core.cache_channel_thumbnail(self.opener, CHANNEL, ART, self.paths.video_thumbnail_dir,
                                             referer_url="https://example.test/clip", timeout=8)
        self.get.assert_called_once_with(self.opener, ART, timeout=8, referer="https://example.test/clip")
        self.assertEqual(route, "video_thumbs/UCexample_channel.jpg")
        self.assertEqual(thumbnails.thumbnail_extension("", "https://example.test/a.JPEG?x=2"), ".jpeg")
        self.assertEqual(thumbnails.thumbnail_extension("unknown", "https://example.test/a"), ".jpg")
        with patch.object(thumbnails.mimetypes, "guess_extension", return_value=".jpe"):
            self.assertEqual(thumbnails.thumbnail_extension("image/pjpeg", ART), ".jpg")

    def test_webp_content_overrides_jpg_url_without_system_mime_registration(self) -> None:
        self.get.return_value = (b"webp", "image/webp")
        with patch.object(thumbnails.mimetypes, "guess_extension", return_value=None):
            route = core.cache_video_thumbnail(self.opener, VIDEO, ART, self.paths.video_thumbnail_dir)
        self.assertEqual(route, f"video_thumbs/{VIDEO}.webp")
        self.assertEqual((self.paths.video_thumbnail_dir / f"{VIDEO}.webp").read_bytes(), b"webp")

    def test_configured_checkout_relative_path_can_round_trip(self) -> None:
        service = OfflineService(self.paths.config_file)
        self.addCleanup(service.shutdown)
        path = self.root / "amber" / "video_thumbs" / "id.jpg"
        path.parent.mkdir()
        path.write_bytes(b"existing")
        with service.request("/amber/video_thumbs/id.jpg") as response:
            self.assertEqual(response.read(), b"existing")

    def test_nondefault_cache_and_missing_output(self) -> None:
        folder = self.root / "other"
        self.assertEqual(core.cache_video_thumbnail(self.opener, "", ART, folder), "")
        self.assertEqual(core.cache_channel_thumbnail(self.opener, "", ART, folder), "")
        self.assertFalse(folder.exists())
        route = core.cache_video_thumbnail(self.opener, VIDEO, ART, folder)
        self.assertEqual(route, f"video_thumbs/{VIDEO}.png")
        self.assertEqual((folder / (VIDEO + ".png")).read_bytes(), b"fixture")

    def test_recovery_cache_source_order_authority_and_cancellation(self) -> None:
        folder = self.paths.archivarix_thumbnail_dir
        stop = threading.Event()
        stop.set()
        self.assertEqual(core.cache_archivarix_thumbnail("", ART, folder, self.opener), "")
        self.assertEqual(core.cache_archivarix_thumbnail(VIDEO, ART, folder, self.opener, stop_event=stop), "")
        self.get.assert_not_called()
        self.get.side_effect = [TimeoutError(), (b"", ""), (b"archive", "image/png")]
        route = core.cache_archivarix_thumbnail(VIDEO, ART, folder, self.opener, timeout=6)
        self.assertEqual(route, f"archivarix_thumbs/{VIDEO}.png")
        self.assertEqual((folder / f"{VIDEO}.png").read_bytes(), b"archive")
        self.assertEqual([c.args[1] for c in self.get.call_args_list], [
            f"https://tube.archivarix.net/media/thumbnails/ex/am/{VIDEO}.jpg",
            f"https://web.archive.org/web/0im_/https://i.ytimg.com/vi/{VIDEO}/hqdefault.jpg", ART,
        ])
        self.assertTrue(all(c.kwargs["timeout"] == 6 for c in self.get.call_args_list))
        self.get.side_effect = TimeoutError()
        self.assertEqual(core.cache_archivarix_thumbnail(VIDEO, "", folder, self.opener), "")
        self.assertEqual((folder / f"{VIDEO}.png").read_bytes(), b"archive")

    def test_recovery_paths_have_distinct_authority_and_retry_results(self) -> None:
        folder = self.paths.archivarix_thumbnail_dir
        with patch.object(core, "archivarix_lookup_video") as lookup:
            for args in ({}, {"no_api": True}):
                result = core.recover_archivarix_video(VIDEO, folder, self.opener, **args)
                self.assertEqual(result[2:], (f"archivarix_thumbs/{VIDEO}.png", "thumbnail_only", ""))
            lookup.assert_not_called()
            lookup.return_value = {"channelThumbnailUrl": ART}
            result = core.recover_archivarix_video(VIDEO, folder, self.opener, refresh_metadata=True)
            self.assertEqual(result[3:], ("found", ""))
            self.assertEqual(result[0]["channelThumbnailPath"], f"archivarix_thumbs/{VIDEO}_channel.png")
            self.get.side_effect = TimeoutError()
            lookup.return_value = {"thumbnailArchiveUrl": ART}
            result = core.recover_archivarix_video(VIDEO, folder, self.opener)
            self.assertEqual(result[1:], (ART, "", "found", ""))
            for failure, expected in (
                (core.ArchivarixQuotaExceeded("limit"), "rate_limited"), (TimeoutError(), "timeout"),
                (urllib.error.HTTPError(ART, 429, "rate", {}, BytesIO()), "rate_limited"),
                (urllib.error.HTTPError(ART, 500, "error", {}, BytesIO(b"unknown")), "error"),
                (OSError("offline"), "error"),
            ):
                with self.subTest(error=repr(failure)):
                    lookup.side_effect = failure
                    result = core.recover_archivarix_video(VIDEO, folder, self.opener)
                    self.assertEqual(result[3], expected)

    def test_recovery_cancellation_before_during_and_after_lookup(self) -> None:
        folder = self.paths.archivarix_thumbnail_dir
        stop = threading.Event()
        self.get.side_effect = TimeoutError()
        with patch.object(core, "archivarix_lookup_video") as lookup:
            stop.set()
            self.assertEqual(core.recover_archivarix_video(VIDEO, folder, self.opener, stop_event=stop)[3], "stopped")
            stop.clear()
            with patch.object(stop, "wait", return_value=True):
                self.assertEqual(core.recover_archivarix_video(
                    VIDEO, folder, self.opener, stop_event=stop, delay=2,
                )[3], "stopped")
            lookup.assert_not_called()
            lookup.side_effect = lambda *a, **k: stop.set() or {"title": "Cancelled"}
            self.assertEqual(core.recover_archivarix_video(VIDEO, folder, self.opener, stop_event=stop)[3], "stopped")
            lookup.side_effect = None
            lookup.return_value = None
            stop.clear()
            with patch.object(stop, "wait", return_value=False) as pause:
                self.assertEqual(core.recover_archivarix_video(
                    VIDEO, folder, self.opener, stop_event=stop, delay=1,
                )[3], "not_found")
                pause.assert_called_once_with(1)
            with patch.object(core.time, "sleep") as pause:
                core.recover_archivarix_video(VIDEO, folder, self.opener, delay=3)
                pause.assert_called_once_with(3)

    def test_watch_metadata_checks_session_before_downloading(self) -> None:
        with patch.object(core, "request_text", return_value='{"LOGGED_IN":false}'):
            with self.assertRaises(core.YouTubeAuthenticationError):
                core.fetch_watch_metadata(self.opener, VIDEO, self.paths.video_thumbnail_dir, require_authenticated=True)
        self.get.assert_not_called()

    def test_folder_import_writes_each_playlist_once_and_keeps_group_positions(self) -> None:
        export = self.root / "groups.json"
        export.write_text(json.dumps({"Alpha": [PLAYLIST, "PLlost"], "Beta": [PLAYLIST]}), encoding="utf-8")
        args = SimpleNamespace(db=self.paths.database, cookies=self.paths.youtube_cookies,
                               thumbs=self.paths.thumbnail_dir, pockettube=export, paths=self.paths)
        record = {
            "title": "Current", "owner": "Owner", "owner_channel_id": CHANNEL,
            "owner_thumbnail_url": ART, "thumbnail_url": ART, "description": "", "visibility": "public",
            "url": "https://example.test/playlist", "video_count": 3,
        }
        with (
            patch.object(core, "request_text", side_effect=["header", TimeoutError("offline")]) as page,
            patch.object(core, "extract_playlist_metadata", return_value=record),
            redirect_stdout(StringIO()),
        ):
            core.import_playlists(args)
        self.assertEqual(page.call_count, 2)
        with closing(core.connect(self.paths.database)) as conn:
            self.assertEqual([tuple(r) for r in conn.execute(
                "SELECT group_key, playlist_id, position FROM group_playlists ORDER BY group_key, position"
            )], [("Alpha", PLAYLIST, 0), ("Alpha", "PLlost", 1), ("Beta", PLAYLIST, 0)])
            self.assertEqual([tuple(r) for r in conn.execute(
                "SELECT playlist_id, fetch_status, thumbnail_path FROM playlists ORDER BY playlist_id"
            )], [(PLAYLIST, "ok", f"thumbs/{PLAYLIST}.png"), ("PLlost", "error", "")])
            self.assertEqual(conn.execute("SELECT thumbnail_path FROM channels WHERE channel_id=?", (CHANNEL,)).fetchone()[0],
                             f"video_thumbs/{CHANNEL}_channel.png")

    def test_different_bytes_for_the_same_url_do_not_cross_libraries(self) -> None:
        amber = OfflineService(self.paths.config_file)
        cobalt = OfflineService(create_library(self.root / "cobalt", alternate=True))
        self.addCleanup(amber.shutdown)
        self.addCleanup(cobalt.shutdown)
        with tempfile.TemporaryDirectory() as outside:
            cobalt.paths = replace(
                cobalt.paths, thumbnail_dir=Path(outside) / "collections",
                video_thumbnail_dir=Path(outside) / "art with spaces",
                archivarix_thumbnail_dir=Path(outside) / "recovery",
            )
            for service, label in ((amber, b"A"), (cobalt, b"B")):
                p = service.paths
                self.get.return_value = (label, "image/png")
                self.assertEqual(core.cache_video_thumbnail(self.opener, VIDEO, ART, p.video_thumbnail_dir),
                                 f"video_thumbs/{VIDEO}.png")
                self.assertEqual(core.cache_thumbnail(self.opener, PLAYLIST, ART, p.thumbnail_dir),
                                 f"thumbs/{PLAYLIST}.png")
                self.assertEqual(core.cache_archivarix_thumbnail(VIDEO, ART, p.archivarix_thumbnail_dir, self.opener),
                                 f"archivarix_thumbs/{VIDEO}.png")
                self.assertEqual(core.recover_archivarix_video(VIDEO, p.archivarix_thumbnail_dir, self.opener,
                                                              no_api=True)[3], "thumbnail_only")
            for route in (f"video_thumbs/{VIDEO}.png", f"thumbs/{PLAYLIST}.png", f"archivarix_thumbs/{VIDEO}.png"):
                default = self.root / route
                default.parent.mkdir(exist_ok=True)
                default.write_bytes(b"checkout")
                for service, label in ((amber, b"A"), (cobalt, b"B")):
                    for method in ("GET", "HEAD"):
                        with self.subTest(route=route, library=label, method=method):
                            with service.request("/" + route, method=method) as response:
                                self.assertEqual(response.status, 200)
                                self.assertEqual(response.getheader("Content-Length"), "1")
                                self.assertEqual(response.read(), label if method == "GET" else b"")
                    with cobalt.request("/amber/" + route) as response:
                        self.assertEqual(response.status, 404)
                self.assertEqual(default.read_bytes(), b"checkout")
            missing = self.root / "video_thumbs" / "checkout-only.jpg"
            missing.write_bytes(b"checkout")
            for service in (amber, cobalt):
                with service.request("/video_thumbs/checkout-only.jpg") as response:
                    self.assertEqual(response.status, 404)

    def test_incomplete_and_non_image_responses_do_not_replace_previous_bytes(self) -> None:
        directory = self.paths.video_thumbnail_dir
        route = core.cache_video_thumbnail(self.opener, VIDEO, ART, directory)
        self.assertEqual(route, f"video_thumbs/{VIDEO}.png")
        target = directory / (VIDEO + ".png")
        for response in ((b"", "image/png"), (b"<html>error</html>", "text/html")):
            self.get.return_value = response
            self.assertEqual(core.cache_video_thumbnail(self.opener, VIDEO, ART, directory), "")
        self.get.return_value = (b"new", "image/png")
        with patch.object(Path, "replace", side_effect=PermissionError("busy")), self.assertRaises(PermissionError):
            core.cache_video_thumbnail(self.opener, VIDEO, ART, directory)
        self.assertEqual(target.read_bytes(), b"fixture")
        self.assertEqual(list(directory.iterdir()), [target])
        self.assertEqual(core.cache_video_thumbnail(self.opener, VIDEO, ART, directory), route)
        self.assertEqual(target.read_bytes(), b"new")

    def test_import_releases_connection_on_parse_error_after_committed_group_setup(self) -> None:
        export = self.root / "groups.json"
        export.write_text(json.dumps({"Alpha": [PLAYLIST]}), encoding="utf-8")
        args = SimpleNamespace(db=self.paths.database, cookies=self.paths.youtube_cookies,
                               thumbs=self.paths.thumbnail_dir, pockettube=export, paths=self.paths)
        connection = self.enterContext(closing(core.connect(self.paths.database)))
        with (
            patch.object(core, "connect", return_value=connection),
            patch.object(core, "request_text", side_effect=ValueError("invalid input")),
            redirect_stdout(StringIO()), self.assertRaisesRegex(ValueError, "invalid input"),
        ):
            core.import_playlists(args)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        with closing(core.connect(self.paths.database)) as db:
            self.assertEqual(db.execute("SELECT group_key FROM groups").fetchone()[0], "Alpha")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM group_playlists").fetchone()[0], 0)
