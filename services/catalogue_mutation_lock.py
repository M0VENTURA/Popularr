"""One cross-process catalogue mutation lock.

Serialises operations that rewrite library identity/tags/ratings/genres or
publish playlists: Navidrome import, Rating V2 apply, genre apply, file-tag
writes, destructive cleanup and playlist publishing.

Re-entrant WITHIN one process/thread (safe for apply -> publish nesting) and an
exclusive advisory file lock ACROSS processes. A second process waits or, when
``nonblocking`` is used, receives ``False`` instead of racing.
"""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
from contextlib import contextmanager
from functools import wraps
from typing import Any, Callable, Iterator

from helpers.config_helpers import get_state_directory
from services.foreground_priority import is_foreground

_PROCESS_LOCK = threading.RLock()
_STATE = threading.local()
_PRIORITY_COND = threading.Condition()
_FG_WAITERS = 0
_FG_HOLDERS = 0
_HELD_BY_PROCESS = ""
_HELD_BY_PROCESS_LOCK = threading.Lock()


def process_holds_catalogue_lock(reason: str | None = None) -> bool:
    """True when this PROCESS already holds the cross-process lock.

    Worker threads inside a locked operation (for example a Navidrome import's
    album cleanup pool) cannot re-enter the owner thread's RLock, yet the
    process already owns the exclusive file lock. Asking here avoids a 30s
    timeout per worker while keeping unrelated processes serialized.
    """
    with _HELD_BY_PROCESS_LOCK:
        held = _HELD_BY_PROCESS
    if not held:
        return False
    return reason is None or held == reason


def _set_process_lock_reason(reason: str) -> None:
    global _HELD_BY_PROCESS
    with _HELD_BY_PROCESS_LOCK:
        _HELD_BY_PROCESS = str(reason or "")


def _clear_process_lock_reason(reason: str) -> None:
    global _HELD_BY_PROCESS
    with _HELD_BY_PROCESS_LOCK:
        if _HELD_BY_PROCESS == str(reason or ""):
            _HELD_BY_PROCESS = ""


@contextmanager
def _priority_process_lock(timeout: float | None = None) -> Iterator[bool]:
    """Prefer page work over queued background mutations in this process.

    ``timeout`` bounds the wait so a caller can fail fast instead of parking
    forever behind a stuck holder. Yields whether the lock was acquired.
    """
    global _FG_WAITERS, _FG_HOLDERS
    deadline = time.monotonic() + timeout if timeout is not None else None

    def _acquire_remaining() -> bool:
        if deadline is None:
            _PROCESS_LOCK.acquire()
            return True
        return bool(_PROCESS_LOCK.acquire(timeout=max(0.0, deadline - time.monotonic())))

    if int(getattr(_STATE, "depth", 0) or 0) > 0:
        acquired = _acquire_remaining()
        try:
            yield acquired
        finally:
            if acquired:
                _PROCESS_LOCK.release()
        return

    foreground = is_foreground()
    if not foreground:
        with _PRIORITY_COND:
            while _FG_WAITERS > 0 or _FG_HOLDERS > 0:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    _PRIORITY_COND.wait(min(0.05, remaining))
                else:
                    _PRIORITY_COND.wait(0.05)
            blocked_by_fg = bool(_FG_WAITERS > 0 or _FG_HOLDERS > 0)
        if blocked_by_fg and deadline is not None and time.monotonic() >= deadline:
            yield False
            return
        acquired = _acquire_remaining()
        try:
            yield acquired
        finally:
            if acquired:
                _PROCESS_LOCK.release()
        return

    with _PRIORITY_COND:
        _FG_WAITERS += 1
    acquired = False
    try:
        acquired = _acquire_remaining()
    finally:
        with _PRIORITY_COND:
            _FG_WAITERS = max(0, _FG_WAITERS - 1)
            if acquired:
                _FG_HOLDERS += 1
            _PRIORITY_COND.notify_all()
    if not acquired:
        yield False
        return
    try:
        yield True
    finally:
        with _PRIORITY_COND:
            _FG_HOLDERS = max(0, _FG_HOLDERS - 1)
            _PRIORITY_COND.notify_all()
        _PROCESS_LOCK.release()


def _lock_path() -> str:
    try:
        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, "catalogue_mutation.lock")


def _meta_path() -> str:
    return f"{_lock_path()}.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def catalogue_lock_status() -> dict[str, Any]:
    """Holder metadata for the UI, with dead-process cleanup."""
    try:
        with open(_meta_path(), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return {"held": False}
    pid = int(payload.get("pid") or 0)
    if pid and not _pid_alive(pid):
        try:
            os.unlink(_meta_path())
        except OSError:
            pass
        return {"held": False, "stale_pid": pid}
    job = str(payload.get("job") or "")
    # A stopped/failed import leaves metadata behind even though its thread is
    # gone. The import gate is the authoritative liveness signal.
    if job == "navidrome_import":
        try:
            from services.navidrome.import_gate import (
                clear_stale_import_state,
                is_import_running_uncached,
            )

            clear_stale_import_state()
            if not is_import_running_uncached():
                try:
                    os.unlink(_meta_path())
                except OSError:
                    pass
                return {"held": False, "stale_job": job}
        except Exception:
            pass
    return {
        "held": True,
        "pid": pid,
        "job": job or None,
        "held_since": payload.get("held_since"),
    }


def _write_meta(reason: str) -> None:
    caller = ""
    try:
        stack = traceback.extract_stack(limit=5)
        if len(stack) >= 2:
            last = stack[-2]
            caller = f"{last.filename}:{last.lineno} in {last.name}"
    except Exception:
        caller = ""
    try:
        with open(_meta_path(), "w", encoding="utf-8") as handle:
            json.dump({
                "pid": os.getpid(),
                "job": reason,
                "held_since": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "thread": threading.current_thread().name,
                "thread_id": threading.get_ident(),
                "caller": caller,
            }, handle)
    except Exception:
        pass


def force_release_stale_lock(*, force: bool = False) -> dict[str, Any]:
    """Remove stale holder metadata; never breaks a live OS file lock.

    ``force=True`` clears the metadata even when it still looks live. Use only
    after the job has been stopped; the OS file lock itself is released by the
    owning process/thread and cannot be broken safely here.
    """
    status = catalogue_lock_status()
    if status.get("held") and not force:
        return {"released": False, "reason": "lock is live", **status}
    try:
        os.unlink(_meta_path())
    except OSError:
        pass
    return {"released": True, "forced": bool(force)}


def _try_exclusive_file_lock(handle: Any) -> bool:
    try:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except ImportError:
        import msvcrt

        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    except OSError:
        return False


def _unlock_file(handle: Any) -> None:
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except ImportError:
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


@contextmanager
def catalogue_mutation_lock(
    reason: str,
    *,
    nonblocking: bool = False,
    timeout: float | None = 30.0,
) -> Iterator[bool]:
    """Acquire the cross-process catalogue lock with bounded waiting.

    Lock-acquisition polling sleeps happen OUTSIDE ``_priority_process_lock`` so
    a blocked background mutation never starves page/foreground work. Once the
    lock cannot be acquired within the finite timeout the caller gets ``False``
    immediately (fail fast) and must release/skip rather than retrying inline.
    """
    depth = int(getattr(_STATE, "depth", 0) or 0)
    if depth:
        with _priority_process_lock(timeout=0.0 if nonblocking else None) as got_proc:
            if not got_proc:
                yield False
                return
            _STATE.depth = depth + 1
            try:
                yield True
            finally:
                _STATE.depth = depth
        return

    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    wait_started = time.monotonic()
    handle = None
    acquired = False
    try:
        path = _lock_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        handle = open(path, "a+")
    except Exception:
        handle = None

    while True:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        if nonblocking:
            proc_timeout = 0.0
        elif remaining is None:
            proc_timeout = None
        else:
            if remaining <= 0:
                break
            proc_timeout = remaining
        with _priority_process_lock(timeout=proc_timeout) as got_proc:
            if not got_proc:
                break
            if handle is None:
                # Filesystem unavailable: keep the in-process guard semantics.
                acquired = True
            else:
                acquired = _try_exclusive_file_lock(handle)
            if acquired:
                waited = time.monotonic() - wait_started
                if waited >= 5.0:
                    try:
                        import structlog

                        structlog.get_logger(__name__).warning(
                            "Catalogue mutation lock acquisition was slow",
                            reason=reason,
                            waited_seconds=round(waited, 1),
                            holder=catalogue_lock_status(),
                        )
                    except Exception:
                        pass
                _write_meta(reason)
                _STATE.depth = 1
                _set_process_lock_reason(reason)
                try:
                    yield True
                finally:
                    _STATE.depth = 0
                    _clear_process_lock_reason(reason)
                    try:
                        os.unlink(_meta_path())
                    except OSError:
                        pass
                    if handle is not None:
                        _unlock_file(handle)
                return
        # File lock is held by another process. Sleep OUTSIDE the process lock
        # so foreground page work can proceed while we wait.
        if nonblocking:
            break
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.2, max(0.01, left)))
        else:
            time.sleep(0.2)

    if handle is not None:
        try:
            handle.close()
        except Exception:
            pass
    try:
        import structlog

        if nonblocking:
            structlog.get_logger(__name__).debug(
                "Catalogue mutation lock busy — deferring",
                reason=reason,
                holder=catalogue_lock_status(),
            )
        else:
            structlog.get_logger(__name__).warning(
                "Catalogue mutation lock timed out — failing fast",
                reason=reason,
                waited_seconds=round(time.monotonic() - wait_started, 1),
                nonblocking=False,
                holder=catalogue_lock_status(),
            )
    except Exception:
        pass
    yield False


def locked(reason: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with catalogue_mutation_lock(reason) as acquired:
                if not acquired:
                    try:
                        import structlog

                        structlog.get_logger(__name__).warning(
                            "Catalogue mutation lock timed out — skipping mutation",
                            reason=reason,
                        )
                    except Exception:
                        pass
                    return None
                return fn(*args, **kwargs)

        return wrapper

    return decorator
