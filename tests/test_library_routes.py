"""Route synthetic requests through the full HTTP handler without opening a port."""

from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPResponse
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from yt_library import annotations, core, server
from yt_library.config import ConfigStore, config_path, load_config
from yt_library.plugins import PluginManager


class OfflineService:
    def __init__(self, config_file: Path) -> None:
        self.config = load_config(config_file)
        self.store = ConfigStore(self.config)
        self.database = config_path(self.config, "database")
        self.plugins = PluginManager(self.config, db_path=self.database, entry_points=[])

    def request(self, path: str, *, method: str = "GET", body: bytes = b"", **headers: str) -> HTTPResponse:
        fields = {
            "Host": f"127.0.0.1:{self.config['port']}", "Connection": "close",
            "Content-Length": str(len(body)), "Content-Type": "application/json", **headers,
        }
        head = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in fields.items())]
        request = Mock()
        request.makefile.return_value = BytesIO(("\r\n".join(head) + "\r\n\r\n").encode() + body)
        reply = BytesIO()
        request.sendall.side_effect = reply.write
        with patch.object(server.LibraryHandler, "log_message"):
            server.LibraryHandler(
                request, ("127.0.0.1", 12000), Mock(), directory=str(self.database.parent),
                db_path=self.database, config_data=self.config, config_store=self.store,
                cookie_file=config_path(self.config, "youtube_cookies"),
                video_thumbs=config_path(self.config, "video_thumbnail_dir"),
                takeout_dir=config_path(self.config, "takeout_dir"), plugin_manager=self.plugins,
                service_started_at="2026-07-02T12:00:00Z", restart_pending=lambda: False,
                request_restart=Mock(side_effect=AssertionError("Unexpected restart")),
            )
        reply.seek(0)
        response = HTTPResponse(Mock(makefile=Mock(return_value=reply)), method=method)
        response.begin()
        return response


class LibraryRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.amber = OfflineService(create_library(root / "a"))
        self.addCleanup(self.amber.plugins.shutdown)
        self.cobalt = OfflineService(create_library(root / "b", alternate=True))
        self.addCleanup(self.cobalt.plugins.shutdown)

    def api(self, service: OfflineService, path: str, *, status: int = 200, **kwargs) -> dict:
        with service.request(path, **kwargs) as response:
            self.assertEqual(response.status, status, path)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.headers.get_content_type(), "application/json")
            return json.load(response)

    def test_identical_ids_agree_with_facets_detail_membership_and_history(self) -> None:
        for service, label, category, watches in (
            (self.amber, "Amber", "public", 2), (self.cobalt, "Cobalt", "unlisted", 1),
        ):
            with self.subTest(library=label):
                result = self.api(service, "/api/search?kinds=video&q=session")
                self.assertEqual(result["total"], 1)
                self.assertEqual(result["metaCounts"]["videos"][category], 1)
                card = result["results"][0]["item"]
                detail = self.api(service, f"/api/videos/{VIDEO}?match_note={label}")
                for row in (card, detail):
                    self.assertEqual((row["video_id"], row["availability_category"]), (VIDEO, category))
                    self.assertEqual(row["recovered_status"], "DELETED_FULL_META")
                self.assertEqual(detail["matchedNote"], f"<mark>{label}</mark> note 0:12")
                self.assertEqual(detail["searchHits"][0]["field"], "notes")
                members = self.api(service, f"/api/playlists/{PLAYLIST}/videos")
                playlist = self.api(service, f"/api/playlists/{PLAYLIST}")
                self.assertEqual((members["total"], members["distinctTotal"]), (5, 4))
                self.assertEqual(members["counts"][category], 1)
                self.assertEqual(members["counts"]["members_only"], 1)
                self.assertEqual(members["counts"]["unavailable"], 2)
                self.assertEqual(playlist["unavailable_count"], 2)
                last = self.api(service, f"/api/playlists/{PLAYLIST}/videos?limit=2&offset=200")
                self.assertEqual((last["offset"], len(last["results"])), (4, 1))
                self.assertEqual(last["counts"], members["counts"])
                self.assertEqual(self.api(service, f"/api/clips/{CLIP}")["title"], f"{label} excerpt")
                self.assertEqual(self.api(service, f"/api/channels/{CHANNEL}")["title"], f"{label} Channel")
                page = self.api(service, "/api/history/search?limit=1")
                self.assertEqual(page["totals"]["watch_rows"], watches)
                self.assertEqual(page["totals"]["distinct_watch_videos"], 1)
                self.assertEqual(page["watch"][0]["availability_category"], category)
                second = self.api(service, "/api/history/search?limit=1&offset=1")
                self.assertEqual(len(second["watch"]), watches - 1)

    def test_note_edit_round_trips_and_reindexes_only_the_selected_library(self) -> None:
        for kind, key in (("channel", CHANNEL), ("playlist", PLAYLIST), ("clip", CLIP), ("video", VIDEO)):
            with self.subTest(kind=kind):
                route = f"/api/annotations/{kind}/{key}"
                query = f"/api/search?q=needle&kinds={kind}&search_fields=notes"
                body = json.dumps({"note": "  needle  ", "tags": ["First", "first", " SECOND "]}).encode()
                result = self.api(self.amber, route, method="PUT", body=body)
                self.assertEqual(result["tags"], ["First", "SECOND"])
                self.assertEqual(self.api(self.amber, f"/api/{kind}s/{key}")["note"], "needle")
                self.assertEqual(self.api(self.amber, query)["total"], 1)
                self.assertEqual(self.api(self.cobalt, query)["total"], 0)
                self.api(self.amber, route, method="PUT", body=b'{"note":"","tags":[]}')
                self.assertEqual(self.api(self.amber, query)["total"], 0)
        self.assertEqual(self.api(self.cobalt, f"/api/videos/{VIDEO}")["note"], "Cobalt note 0:12")

    def test_failed_put_can_roll_back_after_annotation_save_returns(self) -> None:
        def fail_after_save(
            conn: sqlite3.Connection, kind: str, key: str, *, note: str, tags: list[str],
        ) -> None:
            annotations.save_entity_annotation(conn, kind, key, note, tags)
            raise ValueError("late request failure")

        with patch.object(server, "save_entity_annotation", side_effect=fail_after_save):
            result = self.api(
                self.amber, f"/api/annotations/video/{VIDEO}", method="PUT",
                body=b'{"note":"uncommitted","tags":["Temporary"]}', status=400,
            )
        self.assertEqual(result["error"], "late request failure")
        detail = self.api(self.amber, f"/api/videos/{VIDEO}")
        self.assertEqual((detail["note"], detail["tags"]), ("Amber note 0:12", ["Amber"]))
        self.assertEqual(self.api(self.amber, "/api/search?q=uncommitted&search_fields=notes")["total"], 0)

    def test_bad_requests_cannot_replace_a_note_or_its_tags(self) -> None:
        route = f"/api/annotations/video/{VIDEO}"
        view = f"/api/videos/{VIDEO}"
        before = self.api(self.amber, view)
        for status, body, headers in (
            (415, b"{}", {"Content-Type": "text/plain"}),
            (403, b"{}", {"Origin": "http://127.0.0.1:18766"}),
            (413, b"", {}), (413, b"{}", {"Content-Length": "invalid"}),
            (413, b"{}", {"Content-Length": "131073"}),
            (400, b"invalid", {}), (400, b"[]", {}), (400, b'{"tags":[5]}', {}),
            (400, b'{"tags":["  "]}', {}),
            (400, json.dumps({"note": "n" * (annotations.MAX_NOTE_LENGTH + 1)}).encode(), {}),
            (400, json.dumps({"tags": ["t" * (annotations.MAX_TAG_LENGTH + 1)]}).encode(), {}),
            (400, json.dumps({"tags": list(map(str, range(annotations.MAX_TAGS_PER_ENTITY + 1)))}).encode(), {}),
        ):
            with self.subTest(status=status, headers=headers, length=len(body)):
                self.api(self.amber, route, method="PUT", body=body, status=status, **headers)
        for invalid in ("track/missing", "video/absent"):
            self.api(self.amber, "/api/annotations/" + invalid, method="PUT", body=b"{}", status=404)
        after = self.api(self.amber, view)
        self.assertEqual((after["note"], after["tags"]), (before["note"], before["tags"]))

    def test_queue_hold_and_admin_summaries_use_the_requested_database(self) -> None:
        with closing(core.connect(self.amber.database)) as conn, conn:
            core.enqueue_metadata_item(conn, video_id=VIDEO, manual=True)
            core.record_cookie_auth_status(conn, "youtube", "rejected")
        for service, count in ((self.amber, 1), (self.cobalt, 0), (self.amber, 1)):
            for endpoint in ("status?queue_limit=0&include_logs=0", "runtime/status"):
                status = self.api(service, "/api/admin/" + endpoint)
                self.assertEqual(status["service"]["status"], "running")
                self.assertEqual(status["workerQueueCount"], count)
                self.assertEqual(status["youtubeBlock"]["blocked"], bool(count))

    def test_manual_and_scheduled_updates_commit_before_dispatch_and_preserve_hook_origin(self) -> None:
        for service, manual in ((self.amber, True), (self.cobalt, False)):
            with self.subTest(manual=manual):
                scheduler = server.UpdateScheduler()
                origin = "manual" if manual else "scheduled"
                cfg = service.config
                cfg["update_frequency"] = "hourly"
                seen = []

                def observe_dispatch(database, cookies, thumbs, config, manager):
                    with closing(core.connect(database)) as observer:
                        seen.append((database, cookies, thumbs, config, manager, core.worker_queue_count(observer)))
                    return {"started": True}

                with (
                    patch.object(server, "UPDATE_SCHEDULER", scheduler),
                    patch.object(server.WORKER_QUEUE_DISPATCHER, "start", side_effect=observe_dispatch),
                    patch.object(service.plugins, "enqueue_hook", return_value=[]) as hook,
                ):
                    if manual:
                        result = self.api(service, "/api/admin/update/start", method="POST")
                        self.assertEqual(result["queue"]["source"], origin)
                    else:
                        with patch.object(server.threading, "Thread"):
                            scheduler.start(
                                service.database, config_path(cfg, "youtube_cookies"),
                                config_path(cfg, "video_thumbnail_dir"), cfg, service.plugins,
                            )
                        scheduler._next_run_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
                        with patch.object(scheduler._stop, "is_set", side_effect=[False, True]):
                            scheduler._run()
                        scheduler.stop()
                    hook.assert_called_once_with(ANY, "library_update", manual=manual)
                status = scheduler.status(cfg)
                self.assertEqual(status["lastError"], "")
                self.assertEqual(status["lastResult"]["source"], origin)
                self.assertGreater(status["lastResult"]["inserted"], 0)
                self.assertEqual(seen, [(
                    service.database, config_path(cfg, "youtube_cookies"), config_path(cfg, "video_thumbnail_dir"),
                    cfg, service.plugins, status["lastResult"]["inserted"],
                )])

    def test_retry_race_does_not_resume_queue_but_explicit_retry_still_can(self) -> None:
        cfg = self.cobalt.config
        args = (self.cobalt.database, config_path(cfg, "youtube_cookies"), config_path(cfg, "video_thumbnail_dir"), cfg)
        with (
            patch.object(server, "archivarix_auto_retry_due", return_value=True),
            patch.object(server, "WORKER_QUEUE_DISPATCHER") as dispatcher,
        ):
            automatic = server.retry_archivarix_queue(*args, automatic=True)
            self.assertFalse(automatic["retried"])
            dispatcher.allow_archivarix_retry.assert_not_called()
            dispatcher.start.assert_not_called()
            manual = server.retry_archivarix_queue(*args, automatic=False)
            self.assertTrue(manual["retried"])
            self.assertFalse(manual["cleared"])
            dispatcher.allow_archivarix_retry.assert_called_once_with()
            dispatcher.start.assert_called_once_with(*args)

    def test_time_based_retry_clears_only_an_older_archivarix_hold(self) -> None:
        for service in (self.amber, self.cobalt):
            with closing(core.connect(service.database)) as conn, conn:
                core.set_external_service_block(conn, "archivarix", "rate_limited", "daily limit")
                if service is self.amber:
                    conn.execute("UPDATE external_service_blocks SET blocked_at='2000-01-01T00:00:00Z'")
                else:
                    conn.execute("UPDATE external_service_blocks SET blocked_at='2099-01-01T00:00:00Z'")
        with patch.object(server, "WORKER_QUEUE_DISPATCHER") as dispatcher:
            for service in (self.cobalt, self.amber, self.amber):
                cfg = service.config
                result = server.retry_archivarix_queue(
                    service.database, config_path(cfg, "youtube_cookies"), config_path(cfg, "video_thumbnail_dir"),
                    cfg, plugin_manager=service.plugins, automatic=True,
                )
                self.assertEqual(result["retried"], result["cleared"])
            dispatcher.allow_archivarix_retry.assert_called_once_with()
            dispatcher.start.assert_called_once_with(
                self.amber.database, config_path(self.amber.config, "youtube_cookies"),
                config_path(self.amber.config, "video_thumbnail_dir"), self.amber.config, self.amber.plugins,
            )
        for service in (self.amber, self.cobalt):
            status = self.api(service, "/api/admin/runtime/status")
            self.assertEqual(status["archivarixBlock"]["blocked"], service is self.cobalt)
