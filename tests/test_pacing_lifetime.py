"""Prove that every transport honors a single, reconfigurable process budget."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.request

from tests.library_fixture import create_library
from tests.offline_service import OfflineService
from yt_library import request_pacing as pacing


def throttle(delay: float) -> dict:
    return {"dispatch_mode": "throttle", "request_delay_min_seconds": delay, "request_delay_max_seconds": delay}


class PacingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 0.0
        self.sleeps = []
        self.gate = pacing.RequestPacer(monotonic=lambda: self.now, sleep=self.advance)
        self.enterContext(patch.object(pacing, "_request_pacer", self.gate))

    def advance(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def test_saving_dispatch_settings_inside_an_interval_does_not_bypass_the_gate(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service = OfflineService(create_library(root / "a"))
        self.addCleanup(service.shutdown)
        pacing.configure_request_pacing(throttle(6))
        pacing.pace_outbound_request()
        self.now = 1
        endpoint = (
            "/api/admin/dispatch-settings?dispatch_mode=throttle&job_dispatch_delay_seconds=1"
            "&request_delay_min_seconds=6&request_delay_max_seconds=6&youtube_max_in_flight=2&archivarix_max_in_flight=1"
        )
        with service.request(endpoint, method="POST") as response:
            self.assertEqual(response.status, 200)
        pacing.pace_outbound_request()
        self.assertEqual(self.sleeps, [5])
        self.assertEqual(self.now, 6)

    def test_changed_range_applies_after_the_outstanding_interval_to_all_transports(self) -> None:
        pacing.configure_request_pacing(throttle(5))
        pacing.open_with_request_pacing(Mock(), urllib.request.Request("https://youtube.com/api"), timeout=1)
        self.now = 2
        pacing.configure_request_pacing(throttle(9))
        class FakeYoutubeDL:
            def __init__(self, options: dict) -> None:
                pass

            def urlopen(self, request: str) -> SimpleNamespace:
                return SimpleNamespace(status=200)

        pacing.request_paced_youtube_dl(SimpleNamespace(YoutubeDL=FakeYoutubeDL), {}).urlopen("test")
        pacing.open_with_request_pacing(Mock(), urllib.request.Request("https://tube.archivarix.net"), timeout=1)
        pacing.pace_outbound_request()
        self.assertEqual(self.sleeps, [3, 9, 9])
        self.now = 50
        pacing.pace_outbound_request()
        self.assertEqual(self.now, 50)

    def test_delay_mode_discards_the_interval_and_reactivation_starts_fresh(self) -> None:
        for off in ({"dispatch_mode": "delay"}, throttle(0)):
            pacing.configure_request_pacing(throttle(10))
            pacing.pace_outbound_request()
            pacing.configure_request_pacing(off)
            pacing.pace_outbound_request()
            self.assertFalse(self.sleeps)

    def test_disabling_throttle_wakes_workers_and_config_changes_do_not_start_another_lane(self) -> None:
        gate = pacing.RequestPacer(60, 60)
        gate.wait()
        waiting = threading.Event()
        with patch.object(pacing, "_request_pacer", gate):
            original = gate._sleep

            def observe(delay):
                waiting.set()
                return original(delay)

            with patch.object(gate, "_sleep", observe), ThreadPoolExecutor(max_workers=3) as pool:
                workers = []
                try:
                    for _ in range(3):
                        waiting.clear()
                        workers.append(pool.submit(pacing.pace_outbound_request))
                        self.assertTrue(waiting.wait(2))
                        pacing.configure_request_pacing(throttle(7))
                        self.assertFalse(any(worker.done() for worker in workers))
                finally:
                    gate.configure(0, 0)
                for worker in workers:
                    worker.result(timeout=2)

    def test_simultaneous_workers_take_distinct_slots_even_with_repeated_saves(self) -> None:
        ready = threading.Barrier(8)

        def start() -> None:
            ready.wait(timeout=5)
            pacing.configure_request_pacing(throttle(3))
            pacing.pace_outbound_request()

        with ThreadPoolExecutor(max_workers=8) as pool:
            workers = [pool.submit(start) for _ in range(8)]
            for worker in workers:
                worker.result(timeout=6)
        self.assertEqual(self.sleeps, [3] * 7)
        self.assertEqual(self.now, 21)

    def test_early_wakeup_rechecks_remaining_delay_before_granting_a_slot(self) -> None:
        def early(seconds: float) -> None:
            self.advance(min(seconds, 2))

        gate = pacing.RequestPacer(5, 1, monotonic=lambda: self.now, sleep=early)
        gate.wait()
        gate.wait()
        self.assertEqual(self.sleeps, [2, 2, 1])
