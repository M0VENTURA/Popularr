"""Process-wide cap on concurrently-running scan workers.

WHY THIS EXISTS
---------------
Each popularity scan runs in its own thread (the WebUI worker, the scheduler
job, or an abandoned artist that was told to unwind but has not yet reached a
checkpoint). Every one of those threads opens its own DB-pool connections and
runs its own provider HTTP calls. On a large library a handful of overlapping
scans is enough to exhaust PostgreSQL's connection slots and drive it into the
memory pressure that produced the repeated ``terminated abnormally`` crashes
reported on 10 Dec.

``run_popularity_scan`` is the single funnel every popularity scan passes
through (targeted artist/album scans, the scheduled scan, and each artist of the
full-library scan), so acquiring one slot there caps real scan work at
``max_concurrent_scans`` regardless of who started it.

The slot is held for the WHOLE scan, including an abandoned worker that ignores
cancellation. That is deliberate: an abandoned-but-still-running worker is
exactly the resource this exists to bound. The acquisition waits a bounded time
and then fails loudly instead of piling another scan onto an already saturated
process.

CONFIG
------
``features.max_concurrent_scans`` in ``config.yaml`` (Config page ▸ Features),
default ``2``. ``POPULARR_MAX_CONCURRENT_SCANS`` overrides it for a deployment
whose workers need a different cap.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Iterable

import structlog

logger = structlog.get_logger(__name__)

#: How many scan workers may run at once when nothing is configured.
DEFAULT_MAX_CONCURRENT_SCANS = 1

#: Never let the cap collapse to "no scans" or grow without bound.
_MIN_CONCURRENT_SCANS = 1
_MAX_CONCURRENT_SCANS = 16

#: How long a scan waits for a free slot before giving up. Long enough to ride
#: out a normal scan, short enough that a leaked worker cannot wedge the
#: scheduler thread for ever.
DEFAULT_SLOT_WAIT_SECONDS = 600.0

_SEMAPHORE_LOCK = threading.Lock()
_SEMAPHORE: threading.BoundedSemaphore | None = None
_SEMAPHORE_SIZE: int = 0


class ScanConcurrencyError(RuntimeError):
    """Raised when the concurrent-scan cap cannot be satisfied in time."""


def _configured_cap() -> int:
    override = str(os.environ.get("POPULARR_MAX_CONCURRENT_SCANS") or "").strip()
    if override:
        try:
            return max(_MIN_CONCURRENT_SCANS, min(int(float(override)), _MAX_CONCURRENT_SCANS))
        except (TypeError, ValueError):
            pass
    try:
        from helpers.config_helpers import get_feature

        value = int(
            get_feature(
                "max_concurrent_scans", DEFAULT_MAX_CONCURRENT_SCANS
            )
            or DEFAULT_MAX_CONCURRENT_SCANS
        )
    except Exception:
        value = DEFAULT_MAX_CONCURRENT_SCANS
    return max(_MIN_CONCURRENT_SCANS, min(value, _MAX_CONCURRENT_SCANS))


def max_concurrent_scans() -> int:
    """The effective cap (env override → config → default), clamped."""
    return _configured_cap()


def _slot_wait_seconds() -> float:
    raw = str(os.environ.get("POPULARR_SCAN_SLOT_WAIT_SECONDS") or "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except (TypeError, ValueError):
            pass
    return DEFAULT_SLOT_WAIT_SECONDS


def _semaphore() -> threading.BoundedSemaphore:
    """Build the process-wide semaphore on first use.

    Deliberately NOT rebuilt when the config changes mid-process: resizing a
    semaphore that threads are already blocked on would strand the old waiters.
    A config change takes effect on the next process start, which is the same
    contract every other worker-pool size in this app has.
    """
    global _SEMAPHORE, _SEMAPHORE_SIZE
    with _SEMAPHORE_LOCK:
        if _SEMAPHORE is None:
            _SEMAPHORE_SIZE = _configured_cap()
            _SEMAPHORE = threading.BoundedSemaphore(_SEMAPHORE_SIZE)
            logger.debug(
                "Concurrent scan cap initialised",
                max_concurrent_scans=_SEMAPHORE_SIZE,
            )
        return _SEMAPHORE


@contextmanager
def scan_slot(label: str = "scan") -> Iterable[None]:
    """Hold one of the ``max_concurrent_scans`` slots for a scan.

    Raises :class:`ScanConcurrencyError` when no slot frees up within the wait
    window, so the caller fails fast (and visibly) instead of opening another
    set of DB connections into an already saturated database.
    """
    semaphore = _semaphore()
    wait = _slot_wait_seconds()
    if not semaphore.acquire(timeout=wait):
        logger.error(
            "Concurrent scan limit reached — refusing to start another scan",
            label=label,
            max_concurrent_scans=_SEMAPHORE_SIZE,
            waited_seconds=wait,
        )
        raise ScanConcurrencyError(
            f"Refusing to start '{label}': {_SEMAPHORE_SIZE} scan(s) are already "
            f"running and no slot freed within {wait:.0f}s. Wait for the "
            "running scan(s) to finish, or raise features.max_concurrent_scans."
        )
    try:
        yield
    finally:
        try:
            semaphore.release()
        except ValueError:  # pragma: no cover - defensive, over-release
            logger.warning("Scan concurrency slot over-released", label=label)


def reset_for_tests() -> None:
    """Drop the semaphore so a test can rebuild it with a different cap."""
    global _SEMAPHORE, _SEMAPHORE_SIZE
    with _SEMAPHORE_LOCK:
        _SEMAPHORE = None
        _SEMAPHORE_SIZE = 0
