"""Route synthetic requests through the full HTTP handler without opening a port."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import ANY, call, patch

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import __version__, annotations, core, server, workers
from yt_library.config import load_config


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

    def test_full_browser_fixture_serves_both_shells_and_all_referenced_assets(self) -> None:
        from tests.browser_fixture import fixture

        browser = fixture(self.amber)
        for path, entry in (("/search", "/index.js"), ("/admin", "/admin.js")):
            with self.subTest(path=path):
                self.assertIn(f'src="{entry}"', browser["pages"][path])
                self.assertTrue(browser["scripts"][entry])
        self.assertEqual(browser["responses"]["/api/history/search"]["totals"]["watch_rows"], 2)

    def test_admin_header_and_status_share_the_startup_build_without_changing_app_version(self) -> None:
        tag = f"v{__version__}"
        build = server.AdminVersion(f"{tag} +12 abcd123", f"12 commits ahead of {tag}")
        self.amber.admin_version = build
        with self.amber.request("/admin") as response:
            page = response.read().decode()
            self.assertIn(f'title="{build.title}" aria-label="YT Library version">{build.label}</span>', page)
            self.assertIn(f'"appVersion": "{__version__}"', page)
        with self.amber.request("/search") as response:
            page = response.read().decode()
            self.assertIn(f'aria-label="YT Library version">{tag}</span>', page)
            self.assertNotIn(build.label, page)
        for endpoint in ("service/status", "runtime/status", "status?include_logs=0&queue_limit=0"):
            with self.subTest(endpoint=endpoint):
                service = self.api(self.amber, f"/api/admin/{endpoint}")["service"]
                self.assertEqual(service["version"], __version__)
                self.assertEqual(service["versionLabel"], build.label)
                self.assertEqual(service["versionTitle"], build.title)

    def test_every_search_sort_context_survives_reload_only_in_its_library(self) -> None:
        choices = {
            "search": "oldest", "videos": "title", "clips": "oldest", "playlists": "newest",
            "channels": "recently_subscribed", "playlist-group": "title_desc", "channel-group": "recently_subscribed",
            "meta": "most_liked", "playlist": "oldest_added",
        }
        for context, value in choices.items():
            with self.subTest(context=context):
                result = self.api(self.amber, f"/api/settings/sort?context={context}&value={value}", method="POST")
                self.assertEqual(result, {"ok": True, "context": context, "sort": value})
        for context, sort in (("clips", "recently_subscribed"), ("clips", "oldest_added"),
                              ("playlist", "newest"), ("not-real", "oldest")):
            self.api(self.amber, f"/api/settings/sort?context={context}&value={sort}", status=400, method="POST")
        for service, expected in ((self.amber, choices), (self.cobalt, {})):
            self.assertEqual(load_config(service.config["_config_path"])["sort_preferences"], expected)
            with service.request("/clips") as response:
                raw = response.read().decode().split("YT_LIBRARY_CONFIG=", 1)[1]
                settings, _ = json.JSONDecoder().raw_decode(raw)
                self.assertEqual(settings["sortPreferences"], expected)
            service.request_restart.assert_not_called()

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
                scheduler = service.scheduler
                origin = "manual" if manual else "scheduled"
                cfg = service.config
                cfg["update_frequency"] = "hourly"
                seen = []

                def observe_dispatch(database, cookies, thumbs, config, manager):
                    with closing(core.connect(database)) as observer:
                        seen.append((database, cookies, thumbs, config, manager, core.worker_queue_count(observer)))
                    return {"started": True}

                with (
                    patch.object(service.dispatcher, "start", side_effect=observe_dispatch),
                    patch.object(service.plugins, "enqueue_hook", return_value=[]) as hook,
                ):
                    if manual:
                        result = self.api(service, "/api/admin/update/start", method="POST")
                        self.assertEqual(result["queue"]["source"], origin)
                    else:
                        with patch.object(server.threading, "Thread"):
                            scheduler.start(service.paths, cfg, service.plugins)
                        scheduler._next_run_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
                        with patch.object(scheduler._stop, "is_set", side_effect=[False, True]):
                            scheduler._run()
                        scheduler.stop()
                    self.assertEqual(hook.call_args_list, [
                        call(ANY, "library_update", manual=manual),
                        call(ANY, "recent_broadcast_retry", manual=False, refresh_existing=False),
                    ])
                status = scheduler.status(cfg)
                self.assertEqual(status["lastError"], "")
                self.assertEqual(status["lastResult"]["source"], origin)
                self.assertGreater(status["lastResult"]["inserted"], 0)
                self.assertEqual(seen, [(
                    *service.paths.worker_args(cfg), service.plugins, status["lastResult"]["inserted"],
                )])

    def run_due_update(self) -> None:
        cfg = self.amber.config
        cfg["update_frequency"] = "hourly"
        scheduler = self.amber.scheduler
        dispatcher = self.amber.dispatcher
        self.launch = self.enterContext(patch.object(dispatcher, "_start_background", return_value={"started": True}))
        with patch.object(server.threading, "Thread"):
            scheduler.start(self.amber.paths, cfg, self.amber.plugins)
        self.addCleanup(scheduler.stop)
        scheduler._next_run_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
        with patch.object(scheduler._stop, "is_set", side_effect=[False, True]):
            scheduler._run()

    def admin_status(self) -> dict:
        return self.api(self.amber, "/api/admin/status?queue_limit=0&include_logs=0")

    def assert_scheduled_block(self, kind: str, message: str) -> dict:
        self.launch.assert_not_called()
        status = self.admin_status()
        schedule = status["settings"]["updateSchedule"]
        self.assertFalse(status["workerQueueRunning"])
        self.assertGreater(status["workerQueueCount"], 0)
        self.assertEqual(schedule["lastResult"]["inserted"], status["workerQueueCount"])
        self.assertEqual(schedule["lastResult"]["source"], "scheduled")
        self.assertEqual(schedule["lastResult"]["queuedAt"], schedule["lastQueuedAt"])
        self.assertGreater(schedule["nextRunAt"], schedule["lastQueuedAt"])
        self.assertEqual(schedule["lastError"], message)
        self.assertEqual(schedule["lastErrorKind"], kind)
        return schedule

    def test_scheduled_youtube_hold_survives_proxy_retry_until_explicit_resume(self) -> None:
        with closing(core.connect(self.amber.database)) as conn, conn:
            core.record_cookie_auth_status(conn, "youtube", "rejected")
            hold = core.external_service_block(conn, "youtube")
        self.run_due_update()
        schedule = self.assert_scheduled_block("youtube", hold["message"])
        self.amber.scheduler.clear_resolved_start_error()
        self.assertEqual(self.admin_status()["settings"]["updateSchedule"], schedule)
        for path in ("queue/start", "proxy/retry"):
            result = self.api(self.amber, "/api/admin/" + path, method="POST")
            self.assertEqual(result["dispatcher"]["blocked_by"], "youtube")
            self.assertFalse(result["dispatcher"]["started"])
        with closing(core.connect(self.amber.database)) as conn, conn:
            core.set_external_service_block(conn, "proxy", "proxy_unavailable", "offline")
        with patch.object(workers.dispatcher, "probe_socks5_proxy", return_value=(False, "offline")):
            refused = self.api(self.amber, "/api/admin/queue/resume", method="POST")
        self.assertEqual(refused["dispatcher"]["blocked_by"], "proxy")
        self.assertEqual(self.admin_status()["youtubeBlock"], hold)
        self.assertEqual(self.admin_status()["settings"]["updateSchedule"], schedule)
        self.launch.assert_not_called()
        resumed = self.api(self.amber, "/api/admin/queue/resume", method="POST")
        self.assertTrue(resumed["dispatcher"]["started"])
        self.launch.assert_called_once()
        status = self.admin_status()
        self.assertFalse(status["youtubeBlock"]["blocked"])
        self.assertFalse(status["proxyBlock"]["blocked"])
        self.assertEqual(status["settings"]["updateSchedule"], {**schedule, "lastError": "", "lastErrorKind": ""})
        self.assertEqual(status["workerQueueCount"], schedule["lastResult"]["inserted"])

    def test_failed_proxy_probe_records_hold_and_retry_clears_only_proxy_error(self) -> None:
        self.amber.config.update(use_proxy=True, proxy="socks5h://127.0.0.1:1081")
        with patch("yt_library.network._load_socks_module") as socks:
            socks.return_value.create_connection.side_effect = ConnectionRefusedError("offline")
            self.run_due_update()
            socks.return_value.create_connection.assert_called_once()
        block = self.admin_status()["proxyBlock"]
        self.assertEqual(block["reason_code"], "proxy_unavailable")
        schedule = self.assert_scheduled_block("proxy", block["message"])
        with patch.object(workers.dispatcher, "probe_socks5_proxy", return_value=(True, "")):
            retry = self.api(self.amber, "/api/admin/proxy/retry", method="POST")
        self.assertTrue(retry["cleared"])
        self.assertTrue(retry["ok"])
        self.launch.assert_called_once()
        status = self.admin_status()
        self.assertFalse(status["proxyBlock"]["blocked"])
        self.assertEqual(status["settings"]["updateSchedule"], {**schedule, "lastError": "", "lastErrorKind": ""})
        self.assertEqual(status["workerQueueCount"], schedule["lastResult"]["inserted"])

    def test_maintenance_between_planning_and_dispatch_is_a_distinct_refusal(self) -> None:
        with patch("yt_library.plugin_installation.maintenance_pending", return_value=True):
            self.run_due_update()
            result = self.api(self.amber, "/api/admin/queue/start", method="POST")
        refusal = result["dispatcher"]
        self.assertTrue(refusal["blocked"])
        self.assertEqual(refusal["blocked_by"], "maintenance")
        schedule = self.assert_scheduled_block("maintenance", refusal["message"])
        retry = self.api(self.amber, "/api/admin/proxy/retry", method="POST")
        self.assertTrue(retry["dispatcher"]["started"])
        self.assertEqual(self.admin_status()["settings"]["updateSchedule"], schedule)

    def test_retry_race_does_not_resume_queue_but_explicit_retry_still_can(self) -> None:
        cfg = self.cobalt.config
        args = (self.cobalt.paths, cfg)
        with (
            patch.object(server, "archivarix_auto_retry_due", return_value=True),
            patch.object(self.cobalt, "dispatcher") as dispatcher,
        ):
            automatic = server.retry_archivarix_queue(*args, queue_dispatcher=dispatcher, automatic=True)
            self.assertFalse(automatic["retried"])
            dispatcher.allow_archivarix_retry.assert_not_called()
            dispatcher.start.assert_not_called()
            manual = server.retry_archivarix_queue(*args, queue_dispatcher=dispatcher, automatic=False)
            self.assertTrue(manual["retried"])
            self.assertFalse(manual["cleared"])
            dispatcher.allow_archivarix_retry.assert_called_once_with()
            dispatcher.start.assert_called_once_with(*self.cobalt.paths.worker_args(cfg))

    def test_time_based_retry_clears_only_an_older_archivarix_hold(self) -> None:
        for service in (self.amber, self.cobalt):
            with closing(core.connect(service.database)) as conn, conn:
                core.set_external_service_block(conn, "archivarix", "rate_limited", "daily limit")
                if service is self.amber:
                    conn.execute("UPDATE external_service_blocks SET blocked_at='2000-01-01T00:00:00Z'")
                else:
                    conn.execute("UPDATE external_service_blocks SET blocked_at='2099-01-01T00:00:00Z'")
        with patch.object(self.amber, "dispatcher") as dispatcher:
            for service in (self.cobalt, self.amber, self.amber):
                cfg = service.config
                result = server.retry_archivarix_queue(
                    service.paths, cfg, queue_dispatcher=service.dispatcher,
                    plugin_manager=service.plugins, automatic=True,
                )
                self.assertEqual(result["retried"], result["cleared"])
            dispatcher.allow_archivarix_retry.assert_called_once_with()
            dispatcher.start.assert_called_once_with(
                *self.amber.paths.worker_args(self.amber.config), self.amber.plugins,
            )
        for service in (self.amber, self.cobalt):
            status = self.api(service, "/api/admin/runtime/status")
            self.assertEqual(status["archivarixBlock"]["blocked"], service is self.cobalt)
