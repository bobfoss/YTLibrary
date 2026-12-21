"""Exercise real Admin event streams with synthetic libraries and an in-memory client."""

from collections.abc import Callable
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import CHANNEL, CLIP, PLAYLIST, VIDEO, create_library
from tests.offline_service import OfflineService
from yt_library import core, server


class Clock:
    def __init__(self, idle: int) -> None:
        self.remaining = idle
        self.elapsed = 0.0

    def monotonic(self) -> float:
        return self.elapsed

    def wait(self, interval: float) -> bool:
        if interval != 0.5:
            raise AssertionError(interval)
        if not self.remaining:
            raise ConnectionAbortedError
        self.remaining -= 1
        self.elapsed += interval
        return False


def frames(body: bytes) -> list[tuple[str, int | None, dict]]:
    result = []
    for block in body.decode().split("\n\n"):
        if not block:
            continue
        if block == ": keep-alive":
            result.append(("heartbeat", None, {}))
            continue
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        result.append((fields["event"], int(fields["id"]) if "id" in fields else None, json.loads(fields["data"])))
    return result


class AdminStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = OfflineService(create_library(self.root / "amber"))
        self.addCleanup(self.service.shutdown)
        self.db = self.enterContext(closing(core.connect(self.service.database)))

    def stream(
        self, kind: str, *, idle: int = 0, on_frame: Callable[[str], None] | None = None,
        service: OfflineService | None = None, trace: Callable[[str], None] | None = None,
        query: str = "",
    ) -> list[tuple[str, int | None, dict]]:
        service = service or self.service
        opened = []

        def connect(path: Path) -> sqlite3.Connection:
            self.assertEqual(path, service.database)
            db = core.connect(path)
            db.set_trace_callback(trace)
            opened.append(db)
            return db

        def on_write(data: bytes) -> None:
            if data.startswith(b"HTTP/"):
                return
            self.assertFalse(opened[-1].in_transaction, "No database transaction during network I/O")
            if on_frame:
                on_frame(frames(data)[0][0])

        clock = Clock(idle)
        with (
            patch.object(server, "time", clock),
            patch.object(service.stream_stop, "wait", clock.wait),
            patch.object(server, "connect", side_effect=connect),
            service.request(f"/api/admin/{kind}/events?_ytl={service.library_id}{query}",
                            on_write=on_write, **{"Last-Event-ID": "77777"}) as response,
        ):
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
            self.assertEqual(response.getheader("Cache-Control"), "no-cache, no-transform")
            self.assertEqual(response.getheader("Connection"), "keep-alive")
            self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
            body = response.read()
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
        return frames(body)

    def add_jobs(self, total: int) -> None:
        with self.db:
            self.db.executemany(
                """INSERT INTO worker_queue(subject_key, worker_type, task_type, priority, current_title, created_at, updated_at)
                   VALUES(?, 'metadata', 'video', ?, ?, '2026-07-02T00:00:00Z', ?)""",
                [(f"task:{n}", n % 3, f"Vidéo {n} 🎶\nline", f"{n // 3:04}") for n in range(total)],
            )

    def test_empty_reset_heartbeats_and_client_disconnects(self) -> None:
        self.assertEqual(self.stream("queue", idle=60), [
            ("queue_reset", 0, {"total": 0}), ("queue_ready", 0, {"total": 0}),
            ("heartbeat", None, {}), ("heartbeat", None, {}),
        ])
        self.assertEqual(self.stream("logs", idle=30), [
            ("log_reset", None, {"cursors": core.worker_log_cursors(self.db)}), ("heartbeat", None, {}),
        ])
        for kind in ("queue", "logs"):
            for failure in (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                def disconnected(_name: str) -> None:
                    raise failure

                with self.subTest(kind=kind, failure=failure):
                    self.assertEqual(self.stream(kind, on_frame=disconnected), [])

    def test_snapshot_order_and_fields_match_pages_and_targeted_dispatch_reads(self) -> None:
        self.add_jobs(251)
        with self.db:
            self.db.execute(
                """UPDATE worker_queue SET task_type='channel', channel_id=?, playlist_id=?, clip_id=?,
                       plugin_subject_id='item', outcome_scope='scope', payload_json='{"key":1}'
                   WHERE queue_id=1""", (CHANNEL, PLAYLIST, CLIP),
            )
        expected = [dict(r) for r in core.worker_queue_rows(self.db)]
        cursor = core.worker_queue_event_cursor(self.db)
        events = self.stream("queue")
        self.assertEqual(events, [
            ("queue_reset", cursor, {"total": 251}),
            ("queue_snapshot", cursor, {"total": 251, "rows": expected[:250]}),
            ("queue_snapshot", cursor, {"total": 251, "rows": expected[250:]}),
            ("queue_ready", cursor, {"total": 251}),
        ])
        selected = [251, 1, 2, 0, 1, -4, 4000]
        subset = [dict(r) for r in core.worker_queue_rows_by_id(self.db, selected)]
        self.assertEqual(subset, [r for r in expected if r["queue_id"] in selected])
        item, = [r for r in subset if r["queue_id"] == 1]
        self.assertEqual(item["known_channel_title"], "Amber Channel")
        self.assertEqual(item["known_clip_title"], "Amber excerpt")
        self.assertEqual(item["playlist_title"], "Amber collection")
        self.assertEqual((item["payload_json"], item["outcome_scope"]), ('{"key":1}', "scope"))
        self.assertEqual(core.worker_queue_rows_by_id(self.db, []), [])
        with self.service.request("/api/admin/queue?type=worker&offset=249&limit=8") as response:
            page = json.load(response)
            self.assertEqual((page["total"], page["rows"]), (251, expected[249:]))

    def test_queue_coalesces_changes_and_handles_missing_rows_across_batch_boundary(self) -> None:
        self.add_jobs(3)

        def change(name: str) -> None:
            if name == "queue_ready":
                with self.db:
                    self.db.execute("UPDATE worker_queue SET priority=8 WHERE queue_id=1")
                    self.db.execute("UPDATE worker_queue SET priority=3 WHERE queue_id=1")
                    self.db.execute("UPDATE worker_queue SET priority=0 WHERE queue_id=2")
                    self.db.execute("DELETE FROM worker_queue WHERE queue_id=2")
                    self.db.executemany("UPDATE worker_queue SET priority=? WHERE queue_id=3",
                                        [(i,) for i in range(496)])
                    self.db.execute("DELETE FROM worker_queue WHERE queue_id=3")

        events = self.stream("queue", on_frame=change)
        remaining = [dict(r) for r in core.worker_queue_rows(self.db)]
        self.assertEqual(events[-2:], [
            ("queue_delta", 503, {"upserts": remaining, "removals": [2, 3], "total": 1}),
            ("queue_delta", 504, {"upserts": [], "removals": [3], "total": 1}),
        ])
        self.assertEqual(remaining[0]["priority"], 3)
        self.assertEqual(self.stream("queue"), [
            ("queue_reset", 504, {"total": 1}),
            ("queue_snapshot", 504, {"rows": remaining, "total": 1}),
            ("queue_ready", 504, {"total": 1}),
        ])

    def test_log_stream_tracks_each_source_without_replaying_the_previous_page(self) -> None:
        with self.db:
            core.log_worker_queue_event(self.db, "info", "already displayed")
        starting = core.worker_log_cursors(self.db)

        def append(name: str) -> None:
            if name != "log_reset":
                return
            with self.db:
                self.db.executemany(
                    """INSERT INTO metadata_worker_log(created_at,level,video_id,message)
                       VALUES ('2026-06-01','info',?,?)""",
                    [(VIDEO, f"Second line\n{n} 🎵") for n in range(501)],
                )
                self.db.execute(
                    """INSERT INTO plugin_worker_log(plugin_id,worker_id,created_at,subject_id,message)
                       VALUES ('sample','scan','2026-06-01',?,'One')""", (VIDEO,),
                )
                self.db.execute(
                    "INSERT INTO playlist_scan_worker_log(created_at,playlist_id,message) VALUES ('2026-06-01',?,'Two')",
                    (PLAYLIST,),
                )
                core.log_live_history_event(self.db, "example", "info", "Three", VIDEO)
                self.db.execute(
                    """INSERT INTO placeholder_recovery_worker_log(created_at,video_id,message)
                       VALUES ('2026-06-01',?,'Four')""", (VIDEO,),
                )

        reset, page, tail = self.stream("logs", on_frame=append)
        self.assertEqual(reset, ("log_reset", None, {"cursors": starting}))
        self.assertEqual(page[:2], ("log_delta", None))
        self.assertEqual(tail[:2], ("log_delta", None))
        complete = core.worker_log_cursors(self.db)
        self.assertEqual(page[2]["cursors"], dict(complete, metadataLogs=501))
        self.assertEqual(tail[2]["cursors"], complete)
        self.assertEqual(page[2]["metadataLogs"][0]["message"], "Second line\n0 🎵")
        self.assertEqual(page[2]["playlistScanLogs"][0]["subject_title"], "Amber collection")
        self.assertEqual(tail[2]["metadataLogs"][0]["message"], "Second line\n500 🎵")
        for name, rows in core.worker_logs_after(self.db, starting, limit=1000).items():
            self.assertEqual(page[2][name] + tail[2][name], [dict(r) for r in rows])
        self.assertEqual(self.stream("logs"), [("log_reset", None, {"cursors": complete})])

    def test_log_display_delta_and_filtered_pages_share_one_row_contract(self) -> None:
        def append(event: str) -> None:
            if event != "log_reset":
                return
            with self.db:
                core.log_worker_event(self.db, "", "QUEUE debug error", "queued", VIDEO)
                core.log_worker_event(self.db, "", "clip debug warning", "clip", CLIP)
                core.log_worker_event(self.db, "", "channel", "by name", "Amber Channel")
                core.log_placeholder_recovery_event(self.db, "", "found", "archive", "absent")
                core.log_live_history_event(self.db, "", "warn", "history", "absent")
                core.log_playlist_scan_event(self.db, "", "info", "collection", PLAYLIST)
                self.db.execute(
                    """INSERT INTO plugin_worker_log(plugin_id,worker_id,created_at,subject_id,level,message)
                       VALUES ('demo','read','2026-01-01',?,'debug','plugin')""", (VIDEO,),
                )

        _, (event, _, delta) = self.stream("logs", query="&view=rows", on_frame=append)
        self.assertEqual(event, "log_delta")
        self.assertEqual(set(delta), {"rows", "cursors"})
        self.assertEqual(delta["cursors"], core.worker_log_cursors(self.db))
        self.assertEqual(len(delta["rows"]), 7)
        for source in ("all", "queue", "metadata", "history", "playlist", "clip", "placeholder", "plugin:demo"):
            for level in ("info", "warn", "error", "debug"):
                with self.subTest(source=source, level=level):
                    with self.service.request(f"/api/admin/logs?level={level}&source={source}") as response:
                        page = json.load(response)
                    visible = [
                        row for row in delta["rows"] if level in row["visible_levels"]
                        and (source == "all" or source == row["source"])
                    ]
                    self.assertEqual(page["total"], len(visible))
                    self.assertCountEqual(visible, page["rows"])

    def test_snapshot_rows_and_cursor_use_one_snapshot_while_the_other_library_is_idle(self) -> None:
        self.add_jobs(1)
        cobalt = OfflineService(create_library(self.root / "cobalt", alternate=True))
        self.addCleanup(cobalt.shutdown)
        original = [dict(r) for r in core.worker_queue_rows(self.db)]
        changed = []

        def trace(sql: str) -> None:
            if not changed and "FROM worker_queue w" in sql:
                changed.append(True)
                with self.db:
                    self.db.execute("UPDATE worker_queue SET priority=55")

        events = self.stream("queue", trace=trace)
        self.assertEqual(events[1], ("queue_snapshot", 1, {"total": 1, "rows": original}))
        self.assertEqual(events[2], ("queue_ready", 1, {"total": 1}))
        self.assertEqual(events[3][0:2], ("queue_delta", 2))
        self.assertEqual(events[3][2]["upserts"][0]["priority"], 55)
        self.assertEqual(self.stream("queue", service=cobalt), [
            ("queue_reset", 0, {"total": 0}), ("queue_ready", 0, {"total": 0}),
        ])

    def test_delta_rows_count_and_cursor_are_from_one_read(self) -> None:
        self.add_jobs(1)
        writes = []

        def change(event: str) -> None:
            if event == "queue_ready":
                with self.db:
                    self.db.execute("UPDATE worker_queue SET priority=18")

        def trace(sql: str) -> None:
            if writes or "SELECT COUNT(*) AS count FROM worker_queue" not in sql:
                return
            with self.db:
                self.db.execute("DELETE FROM worker_queue")
            writes.append("removed")

        events = self.stream("queue", trace=trace, on_frame=change)
        self.assertEqual(writes, ["removed"])
        self.assertEqual(events[-2][0:2], ("queue_delta", 2))
        self.assertEqual(events[-2][2]["total"], 1)
        self.assertEqual(events[-2][2]["upserts"][0]["priority"], 18)
        self.assertEqual(events[-1], ("queue_delta", 3, {"upserts": [], "removals": [1], "total": 0}))

    def test_queue_resets_from_a_complete_snapshot_after_event_history_is_pruned(self) -> None:
        self.add_jobs(1)
        writes = []

        def prune(event: str) -> None:
            if event == "queue_ready" and not writes:
                writes.append("pruned")
                with self.db:
                    self.db.execute("DELETE FROM worker_queue")
                    core.enqueue_metadata_item(self.db, video_id=VIDEO)
                    self.db.execute("DELETE FROM worker_queue_events WHERE event_id < 3")

        events = self.stream("queue", on_frame=prune)
        self.assertEqual(events[3:], [
            ("queue_reset", 3, {"total": 1}),
            ("queue_snapshot", 3, {"total": 1, "rows": [dict(r) for r in core.worker_queue_rows(self.db)]}),
            ("queue_ready", 3, {"total": 1}),
        ])

    def test_queue_and_log_page_counts_do_not_race_their_rows(self) -> None:
        self.add_jobs(1)
        with self.db:
            core.log_worker_queue_event(self.db, "info", "present")
        for path, marker, table in (
            ("queue?type=worker", "FROM worker_queue w", "worker_queue"),
            ("logs?source=metadata", "FROM metadata_worker_log l", "metadata_worker_log"),
        ):
            with self.subTest(path=path):
                if table == "metadata_worker_log":
                    with self.db:
                        self.db.execute("UPDATE metadata_worker_log SET level='info'")
                changes = []

                def trace(sql: str) -> None:
                    if marker in sql and "GROUP BY" not in sql and not changes:
                        with self.db:
                            self.db.execute(f"DELETE FROM {table}")
                        changes.append(True)

                def traced(database: Path) -> sqlite3.Connection:
                    conn = core.connect(database)
                    conn.set_trace_callback(trace)
                    return conn

                with patch.object(server, "connect", side_effect=traced):
                    with self.service.request("/api/admin/" + path) as response:
                        page = json.load(response)
                self.assertEqual(changes, [True])
                self.assertEqual((page["total"], len(page["rows"])), (1, 1))
                with self.service.request("/api/admin/" + path) as response:
                    empty = json.load(response)
                self.assertEqual((empty["total"], empty["rows"]), (0, []))

    def test_runtime_shutdown_ends_its_own_streams_and_releases_connections(self) -> None:
        self.add_jobs(251)
        other = OfflineService(create_library(self.root / "cobalt", alternate=True))
        self.addCleanup(other.shutdown)

        def stop_queue(event: str) -> None:
            if event == "queue_snapshot":
                self.service.shutdown()

        events = self.stream("queue", on_frame=stop_queue)
        self.assertEqual([name for name, _, _ in events], ["queue_reset", "queue_snapshot"])
        self.assertTrue(self.service.stream_stop.is_set())
        self.assertFalse(other.stream_stop.is_set())
        self.assertEqual(self.stream("logs"), [])
        events = self.stream("logs", service=other, on_frame=lambda _name: other.shutdown())
        self.assertEqual([name for name, _, _ in events], ["log_reset"])
        self.assertTrue(other.stream_stop.is_set())

    def test_log_batch_reads_all_sources_before_advancing_to_newer_writes(self) -> None:
        writes = []

        def change(event: str) -> None:
            if event == "log_reset":
                with self.db:
                    core.log_worker_queue_event(self.db, "info", "first")

        def trace(sql: str) -> None:
            if writes or "FROM playlist_scan_worker_log l" not in sql:
                return
            with self.db:
                core.log_worker_queue_event(self.db, "info", "next")
                core.log_playlist_scan_event(self.db, "run", "info", "related")
            writes.append("concurrent insert")

        _, first, second = self.stream("logs", on_frame=change, trace=trace)
        self.assertEqual(writes, ["concurrent insert"])
        self.assertEqual([row["message"] for row in first[2]["metadataLogs"]], ["first"])
        self.assertEqual(first[2]["playlistScanLogs"], [])
        self.assertEqual([row["message"] for row in second[2]["metadataLogs"]], ["next"])
        self.assertEqual([row["message"] for row in second[2]["playlistScanLogs"]], ["related"])
