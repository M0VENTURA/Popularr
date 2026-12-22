"""Cooperative cancellation for bounded scan work.

``_bounded_call_report`` joins a worker thread with a budget and then abandons
it.  Without a cancellation signal the abandoned thread keeps running provider
calls, waiting out MusicBrainz breaker windows, and reopening the breaker while
the scan has already moved on.  This token propagates from the bounded call to
nested bounded calls and is checked by provider wait/retry loops.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator


class ScanWorkCancelled(BaseException):
    """Raised to unwind an abandoned bounded scan worker."""


class CancelToken:
    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._children: list["CancelToken"] = []
        self._parent: "CancelToken | None" = None

    def is_set(self) -> bool:
        return self._event.is_set() or bool(self._parent and self._parent.is_set())

    def set(self) -> None:
        self._event.set()
        with self._lock:
            children = list(self._children)
        for child in children:
            child.set()

    def link_parent(self, parent: "CancelToken") -> None:
        self._parent = parent
        if parent.is_set():
            self._event.set()
            return
        with parent._lock:
            if not parent.is_set():
                parent._children.append(self)
                return
        self._event.set()

    def wait(self, timeout: float) -> bool:
        if self.is_set():
            return True
        return self._event.wait(max(0.0, float(timeout or 0.0)))


_CURRENT_TOKEN: ContextVar[CancelToken | None] = ContextVar(
    "popularr_scan_work_cancel", default=None
)


def current_cancel_token() -> CancelToken | None:
    try:
        return _CURRENT_TOKEN.get()
    except Exception:
        return None


def create_child_cancel_token() -> CancelToken:
    token = CancelToken()
    parent = current_cancel_token()
    if parent is not None:
        token.link_parent(parent)
    return token


@contextmanager
def bind_cancel_token(token: CancelToken | None) -> Iterator[None]:
    reset = _CURRENT_TOKEN.set(token)
    try:
        yield
    finally:
        _CURRENT_TOKEN.reset(reset)


def is_cancelled() -> bool:
    token = current_cancel_token()
    return bool(token and token.is_set())


def check_cancelled() -> None:
    token = current_cancel_token()
    if token is not None and token.is_set():
        raise ScanWorkCancelled("bounded scan section was abandoned")


def wait_unless_cancelled(seconds: float) -> bool:
    """Sleep, waking early with ``ScanWorkCancelled`` when cancelled."""
    token = current_cancel_token()
    if token is None:
        time.sleep(max(0.0, float(seconds or 0.0)))
        return False
    if token.wait(max(0.0, float(seconds or 0.0))):
        raise ScanWorkCancelled("bounded scan section was abandoned")
    return False
