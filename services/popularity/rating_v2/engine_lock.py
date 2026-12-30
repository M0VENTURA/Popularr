"""Cross-process single-flight lock for Rating Engine V2 jobs.

Preview, apply and scan-boundary Rating V2 passes all load and rate the WHOLE
catalogue for age cohorts and artist percentiles.  The in-process guard in
``jobs`` could not see a job running in another Hypercorn worker (or a scan's
finalise pass), so two/three full 70k-track passes ran at once, rewriting the
same diagnostics and starving each other's database writes.

An exclusive non-blocking advisory file lock in the shared state directory
serialises every Rating V2 engine run across processes.  The kernel releases it
when the holding process exits, so a crash cannot wedge the engine.
"""

from __future__ import annotations

import contextlib
import os
import threading
from typing import Any, Iterator

try:  # POSIX (the Linux container)
    import fcntl
except ImportError:  # pragma: no cover - Windows development/tests
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

_STATE_LOCK = threading.Lock()
_HELD = False
_HANDLE: Any = None


def _lock_path() -> str:
    try:
        from helpers.config_helpers import get_state_directory

        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, "rating_v2_engine.lock")


def try_acquire_rating_v2_engine() -> bool:
    """Try to take the process-wide/cross-process engine slot without waiting."""
    global _HELD, _HANDLE
    with _STATE_LOCK:
        if _HELD:
            return False
    path = _lock_path()
    handle = None
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        handle = open(path, "a+b")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()
        return False
    except Exception:
        # State directory unavailable: fail open so a test/dev environment
        # without writable state still runs (same policy as leader_lock).
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()
            handle = None
    try:
        if handle is not None:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n".encode("ascii"))
            handle.flush()
    except Exception:
        pass
    with _STATE_LOCK:
        if _HELD:
            if handle is not None:
                with contextlib.suppress(Exception):
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    handle.close()
            return False
        _HELD = True
        _HANDLE = handle
    return True


def release_rating_v2_engine() -> None:
    """Release the engine slot if this process holds it."""
    global _HELD, _HANDLE
    with _STATE_LOCK:
        if not _HELD:
            return
        handle = _HANDLE
        _HANDLE = None
        _HELD = False
    if handle is None:
        return
    with contextlib.suppress(Exception):
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


@contextlib.contextmanager
def rating_v2_engine_lock() -> Iterator[bool]:
    acquired = try_acquire_rating_v2_engine()
    try:
        yield acquired
    finally:
        if acquired:
            release_rating_v2_engine()


def reset_for_tests() -> None:
    release_rating_v2_engine()
