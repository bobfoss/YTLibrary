"""Lifecycle and coordinated suspension for background workers."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextvars import copy_context
from typing import Any

from ..core import external_service_block, log_worker_queue_event, set_external_service_block
from ..network import ProxyUnavailableError


def record_proxy_hold(
    conn: sqlite3.Connection,
    worker: "_ThreadWorkerLifecycle",
    exc: ProxyUnavailableError,
    *,
    run_id: str = "",
    queue_id: int = 0,
) -> str:
    message = str(exc) or "The configured SOCKS5 proxy is unavailable"
    existing_block = external_service_block(conn, "proxy")
    worker._set_proxy_block_reason(message)
    set_external_service_block(
        conn,
        "proxy",
        "proxy_unavailable",
        message,
        run_id=run_id,
        queue_id=queue_id,
    )
    if not existing_block["blocked"]:
        log_worker_queue_event(
            conn,
            "error",
            (
                "Worker queue paused because the configured proxy is unavailable; "
                f"pending items were retained. {message}"
            ),
            run_id=run_id,
        )
    return message


class _ThreadWorkerLifecycle:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._run_id = ""
        self._blocked_reason = ""
        self._proxy_block_reason = ""

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread and self._thread.is_alive()) and not self._stop.is_set()

    def is_stopping(self) -> bool:
        with self._lock:
            return self._stop.is_set() and bool(self._thread and self._thread.is_alive())

    def is_alive(self) -> bool:
        with self._lock:
            return bool(self._thread and self._thread.is_alive())

    def blocked_reason(self) -> str:
        with self._lock:
            return self._blocked_reason

    def _set_blocked_reason(self, reason: str) -> None:
        with self._lock:
            self._blocked_reason = reason

    def proxy_block_reason(self) -> str:
        with self._lock:
            return self._proxy_block_reason

    def _set_proxy_block_reason(self, reason: str) -> None:
        with self._lock:
            self._proxy_block_reason = reason

    def _start_background(
        self,
        target: Callable[..., None],
        args_factory: Callable[[str], tuple[Any, ...]],
        *,
        started_message: str,
        already_running_message: str,
        create_run_id: bool = True,
        reset_blocked_reason: bool = False,
        before_start: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._thread and self._thread.is_alive():
                result = {"started": False, "message": already_running_message}
                if create_run_id:
                    result["run_id"] = self._run_id
                return result
            self._stop.clear()
            self._proxy_block_reason = ""
            if reset_blocked_reason:
                self._blocked_reason = ""
            if create_run_id:
                self._run_id = uuid.uuid4().hex
            if before_start:
                before_start()
            self._thread = threading.Thread(
                target=copy_context().run,
                args=(target, *args_factory(self._run_id)),
                daemon=True,
            )
            self._thread.start()
            result = {"started": True, "message": started_message}
            if create_run_id:
                result["run_id"] = self._run_id
            return result

    def _request_stop(
        self,
        *,
        not_running_message: str,
        requested_message: str,
        include_run_id: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if not self._thread or not self._thread.is_alive():
                return {"stopping": False, "message": not_running_message}
            self._stop.set()
            result = {"stopping": True, "message": requested_message}
            if include_run_id:
                result["run_id"] = self._run_id
            return result
