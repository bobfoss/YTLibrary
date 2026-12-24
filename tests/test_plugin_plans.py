"""Exercise plugin plans through the HTTP, lifecycle and worker entry points."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from yt_library import plugins
from yt_library.config import load_config, save_config
from yt_library.database import connect


ROUTE = "/api/admin/plugins/example/processes/collect/enqueue"
EXISTING = {"task_id": "known", "title": "Known", "priority": 6, "payload": {"previous": True}}
REFRESH = {"task_id": "known", "title": "New", "priority": -5, "subject_id": "updated",
           "payload": {"previous": False}, "outcome_scope": "new"}
ADDED = {"task_id": "additional", "title": "Additional"}


class PlanningPlugin(StatePlugin):
    worker_processes = (
        {"id": "collect", "name": "Collect", "service": "local", "hooks": ["video_scan", "recent_broadcast_retry"]},
        {"id": "other", "name": "Other", "service": "local"},
    )

    def __init__(self) -> None:
        self.plan_worker = Mock(return_value=[EXISTING])

    def run_worker(self, process, task, runtime):
        raise AssertionError("The planner must not run jobs")


class PluginPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = create_library(root / "amber")
        config = load_config(path)
        config.update(plugins={"example": True, "disabled": False})
        save_config(config)
        self.provider = PlanningPlugin()
        self.service = OfflineService(path, entry_points=(entry(self.provider),))
        self.addCleanup(self.service.shutdown)
        self.manager = self.service.plugin_manager
        self.assertEqual(self.manager.process_definition("example", "collect")["name"], "Collect")
        self.start = self.enterContext(patch.object(self.service.dispatcher, "start", return_value={"started": True}))

    def post(self, status: int = 200, url: str = ROUTE) -> dict:
        with self.service.request(url, method="POST") as response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def snapshot(self) -> tuple[list[dict], ...]:
        with closing(connect(self.service.database)) as conn:
            return tuple(
                [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("worker_queue", "worker_queue_events", "plugin_worker_log")
            )

    def seed(self) -> None:
        with closing(connect(self.service.database)) as conn, conn:
            self.manager.enqueue_process(conn, "example", "collect", manual=False)

    @staticmethod
    def incomplete_plan():
        yield REFRESH
        yield ADDED
        raise RuntimeError("late planning failure")

    def test_late_generator_error_rolls_back_insert_refresh_events_and_log_before_reply(self) -> None:
        self.seed()
        before = self.snapshot()
        self.provider.plan_worker.return_value = self.incomplete_plan()
        self.assertIn("late planning failure", self.post(400)["error"])
        self.start.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_failed_retry_rolls_back_only_plugin_tasks_and_keeps_update_dispatch(self) -> None:
        self.provider.plan_worker.return_value = self.incomplete_plan()
        self.start.return_value = {"blocked": True, "message": "check proxy settings"}
        result = self.post(url="/api/admin/update/start")
        self.start.assert_called_once()
        self.assertEqual(result["dispatcher"]["message"], "check proxy settings")
        self.assertIn("late planning failure", result["pluginQueue"][0]["error"])
        queue, events, logs = self.snapshot()
        self.assertGreater(len(queue), 0)
        self.assertEqual(len(queue), result["queue"]["inserted"])
        self.assertTrue(all(row["worker_type"] != "plugin" for row in queue))
        self.assertEqual({event["queue_id"] for event in events}, {row["queue_id"] for row in queue})
        self.assertIn("recent_broadcast_retry hook planning failed", logs[0]["message"])

    def test_provider_io_failure_uses_the_same_error_boundary_during_lazy_iteration(self) -> None:
        def failing_plan():
            yield REFRESH
            yield ADDED
            raise OSError("late failure \ud800")

        self.seed()
        before = self.snapshot()
        self.provider.plan_worker.return_value = failing_plan()
        self.assertIn("late failure", self.post(400)["error"])
        self.provider.plan_worker.side_effect = OSError("early failure \ud800")
        self.assertIn("early failure", self.post(400)["error"])
        self.start.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_rejected_task_or_limit_never_partially_commits(self) -> None:
        self.seed()
        before = self.snapshot()
        for malformed, message in (
            (None, "must be objects"), ({}, "require task_id"),
            (dict(ADDED, payload=["no"]), "payload must be an object"),
            (dict(ADDED, payload={"text": "Ω" * 32768}), "payload is too large"),
        ):
            with self.subTest(message=message):
                self.provider.plan_worker.return_value = [REFRESH, ADDED, malformed]
                self.assertIn(message, self.post(400)["error"])
                self.assertEqual(self.snapshot(), before)
        with patch.object(plugins, "PLUGIN_TASK_LIMIT", 1):
            self.provider.plan_worker.return_value = [REFRESH, ADDED]
            self.assertIn("exceeds the 1 task limit", self.post(400)["error"])
        self.start.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_lookup_and_early_plan_errors_do_not_start_work(self) -> None:
        self.assertIsNone(self.manager.process_definition("unknown", "collect"))
        for route, status in (
            (ROUTE.replace("example", "missing"), 404),
            (ROUTE.replace("collect", "absent"), 404),
            (ROUTE.replace("example", "disabled"), 400),
        ):
            self.assertIn("error", self.post(status, route))
        self.provider.plan_worker.return_value = {"not": "iterable tasks"}
        self.assertIn("iterable", self.post(400)["error"])
        self.provider.plan_worker.side_effect = OSError("offline")
        self.assertIn("planning failed", self.post(400)["error"])
        self.start.assert_not_called()
        self.assertEqual(self.snapshot(), ([], [], []))

    def test_success_commits_replans_before_dispatch_and_retains_queue_on_start_failure(self) -> None:
        self.seed()
        self.provider.plan_worker.return_value = [REFRESH, dict(ADDED, priority="not an integer")]
        observed = []

        def start(*args):
            observed.append(self.snapshot())
            return {"started": False, "blocked": True}

        self.start.side_effect = start
        result = self.post(url=ROUTE + "?id=first&id=second&manual=false")
        self.assertEqual(self.provider.plan_worker.call_args.args[2], {"manual": True, "id": ["first", "second"]})
        self.assertTrue(result["dispatcher"]["blocked"])
        self.assertEqual((result["queue"]["inserted"], result["queue"]["alreadyQueued"]), (1, 1))
        self.assertEqual(observed, [self.snapshot()])
        (known, added), events, logs = observed[0]
        self.assertEqual((known["manual"], known["priority"], known["current_title"]), (1, -5, "Known"))
        self.assertEqual((known["plugin_subject_id"], known["outcome_scope"]), ("updated", "new"))
        self.assertEqual(json.loads(known["payload_json"]), REFRESH["payload"])
        self.assertEqual(added["priority"], 0)
        self.assertEqual([event["operation"] for event in events], ["upsert"] * 3)
        self.assertEqual([log["subject_id"] for log in logs], ["known", ""])

    def test_worker_followup_uses_its_own_transaction_and_remains_automatic(self) -> None:
        self.seed()
        runtime = plugins.PluginWorkerRuntime(
            self.service.database, run_id="run", queue_id=1, plugin_id="example",
            worker_id="other", subject_id="fixture", stop_event=threading.Event(),
        )
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            runtime.enqueue_process("collect", {})
        runtime._manager = self.manager
        before = self.snapshot()
        self.provider.plan_worker.return_value = self.incomplete_plan()
        with self.assertRaisesRegex(RuntimeError, "late planning failure"):
            runtime.enqueue_process("collect", {})
        self.assertEqual(before, self.snapshot())
        self.provider.plan_worker.return_value = [ADDED]
        result = runtime.enqueue_process("collect", {"manual": True})
        self.assertEqual(result["inserted"], 1)
        self.assertFalse(self.provider.plan_worker.call_args.args[2]["manual"])
        self.assertEqual([row["manual"] for row in self.snapshot()[0]], [0, 0])
        self.start.assert_not_called()

    def test_hook_preserves_outer_writes_and_records_failure_without_partial_plan(self) -> None:
        self.seed()
        before = self.snapshot()
        self.provider.plan_worker.return_value = self.incomplete_plan()
        with closing(connect(self.service.database)) as conn, conn:
            conn.execute("UPDATE videos SET note='outer change' WHERE video_id='example0001'")
            result, = self.manager.enqueue_hook(conn, "video_scan", manual=True)
            self.assertTrue(conn.in_transaction)
            self.assertIn("late planning failure", result["error"])
        queue, events, logs = self.snapshot()
        self.assertEqual((queue, events), before[:2])
        self.assertEqual(logs[:-1], before[2])
        self.assertEqual(logs[-1]["level"], "queue error")
        with closing(connect(self.service.database)) as conn:
            self.assertEqual(conn.execute("SELECT note FROM videos WHERE video_id='example0001'").fetchone()[0],
                             "outer change")
        self.start.assert_not_called()

    def test_valid_plan_can_be_retried_after_rejection(self) -> None:
        self.provider.plan_worker.return_value = self.incomplete_plan()
        self.post(400)
        self.provider.plan_worker.return_value = [REFRESH, ADDED]
        result = self.post()
        self.assertEqual((result["queue"]["inserted"], result["queue"]["alreadyQueued"]), (2, 0))
        self.start.assert_called_once()
        queue, events, logs = self.snapshot()
        self.assertEqual((len(queue), len(events), len(logs)), (2, 2, 1))

    def test_start_exception_is_not_misreported_as_an_invalid_plan(self) -> None:
        self.start.side_effect = RuntimeError("start failed after commit")
        with self.assertRaisesRegex(RuntimeError, "start failed after commit"):
            self.post()
        queue, events, logs = self.snapshot()
        self.assertEqual((len(queue), len(events), len(logs)), (1, 1, 1))

    def test_automatic_nonrefresh_plan_never_updates_a_queued_task(self) -> None:
        self.seed()
        before = self.snapshot()
        with closing(connect(self.service.database)) as conn, conn:
            self.provider.plan_worker.return_value = [REFRESH]
            result, = self.manager.enqueue_hook(conn, "video_scan", refresh_existing=False)
            self.assertEqual((result["inserted"], result["alreadyQueued"]), (0, 1))
        self.assertEqual(before, self.snapshot())
        with closing(connect(self.service.database)) as conn, conn:
            self.provider.plan_worker.return_value = [REFRESH, ADDED]
            result, = self.manager.enqueue_hook(conn, "video_scan", refresh_existing=False)
            self.assertEqual((result["inserted"], result["alreadyQueued"]), (1, 1))
        queue, events, logs = self.snapshot()
        self.assertEqual(queue[0], before[0][0])
        self.assertEqual(len(events), 2)
        self.assertIn("video_scan: Queued 1", logs[-1]["message"])
        self.start.assert_not_called()

    def test_nonrefresh_insert_losing_a_race_leaves_the_competing_plan_intact(self) -> None:
        with closing(connect(self.service.database)) as writer, closing(connect(self.service.database)) as conn, conn:
            observed = []

            def before_write(action: int, table: str, *_: object) -> int:
                if not observed and action == sqlite3.SQLITE_INSERT and table == "worker_queue":
                    self.provider.plan_worker.return_value = [EXISTING]
                    with writer:
                        self.manager.enqueue_process(writer, "example", "collect", manual=True)
                    observed.append(self.snapshot())
                return sqlite3.SQLITE_OK

            conn.set_authorizer(before_write)
            self.provider.plan_worker.return_value = [REFRESH]
            result = self.manager.enqueue_process(conn, "example", "collect", manual=False, refresh_existing=False)
            conn.set_authorizer(None)
        self.assertEqual((result["inserted"], result["alreadyQueued"]), (0, 1))
        self.assertEqual(observed, [self.snapshot()])

    def test_repeated_id_in_one_manual_plan_keeps_one_row_and_summary_log(self) -> None:
        self.provider.plan_worker.return_value = [EXISTING, ADDED, REFRESH]
        result = self.post()["queue"]
        self.assertEqual((result["planned"], result["inserted"], result["alreadyQueued"]), (3, 2, 1))
        queue, _, logs = self.snapshot()
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0]["priority"], -5)
        self.assertEqual(queue[0]["current_title"], "Known")
        self.assertEqual([row["subject_id"] for row in logs], [""])

    def test_payload_and_scope_rejection_keeps_the_whole_plan_out_of_storage(self) -> None:
        self.seed()
        before = self.snapshot()
        for malformed in (
            dict(ADDED, payload=[]), dict(ADDED, payload=False), dict(ADDED, payload=""), dict(ADDED, payload=None),
            dict(ADDED, payload={"nested": {"value": {"not", "serializable"}}}),
            dict(ADDED, payload={"value": float("inf")}), dict(ADDED, payload={"value": float("nan")}),
            dict(ADDED, outcome_scope="x" * 81),
        ):
            with self.subTest(task=malformed):
                self.provider.plan_worker.return_value = [REFRESH, ADDED, malformed]
                self.assertIn("error", self.post(400))
                self.start.assert_not_called()
                self.assertEqual(self.snapshot(), before)

    def test_exact_size_and_scope_are_supported(self) -> None:
        payload = {"v": "x" * (65_536 - len('{"v":""}'))}
        self.provider.plan_worker.return_value = [
            dict(ADDED, outcome_scope="x" * 80, payload=payload), EXISTING, {"task_id": "empty", "payload": {}},
        ]
        self.post()
        queue, _, _ = self.snapshot()
        self.assertEqual(len(queue[0]["payload_json"].encode("utf-8")), 65_536)
        self.assertEqual(queue[0]["outcome_scope"], "x" * 80)
        self.assertEqual(json.loads(queue[1]["payload_json"]), EXISTING["payload"])
        self.assertEqual(queue[2]["payload_json"], "{}")
