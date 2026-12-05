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
from contextlib import contextmanager
from functools import wraps
from typing import Any, Callable, Iterator

from helpers.config_helpers import get_state_directory

_PROCESS_LOCK = threading.RLock()
_STATE = threading.local()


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
    return {
        "held": True,
        "pid": pid,
        "job": payload.get("job"),
        "held_since": payload.get("held_since"),
    }


def _write_meta(reason: str) -> None:
    try:
        with open(_meta_path(), "w", encoding="utf-8") as handle:
            json.dump({
                "pid": os.getpid(),
                "job": reason,
                "held_since": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, handle)
    except Exception:
        pass


@contextmanager
def catalogue_mutation_lock(
    reason: str,
    *,
    nonblocking: bool = False,
    timeout: float | None = 30.0,
) -> Iterator[bool]:
    with _PROCESS_LOCK:
        depth = int(getattr(_STATE, "depth", 0) or 0)
        if depth:
            _STATE.depth = depth + 1
            try:
                yield True
            finally:
                _STATE.depth = depth
            return
        handle = None
        acquired = False
        try:
            path = _lock_path()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            handle = open(path, "a+")
            deadline = time.monotonic() + float(timeout) if timeout is not None else None
            while True:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except ImportError:
                    import msvcrt

                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        acquired = True
                    except OSError:
                        acquired = False
                except OSError:
                    acquired = False
                if acquired or nonblocking or deadline is None or time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
        except Exception:
            acquired = True
        if not acquired:
            if handle:
                handle.close()
            yield False
            return
        _write_meta(reason)
        _STATE.depth = 1
        try:
            yield True
        finally:
            _STATE.depth = 0
            try:
                os.unlink(_meta_path())
            except OSError:
                pass
            try:
                if handle is not None:
                    try:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except ImportError:
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    handle.close()
            except Exception:
                pass


def locked(reason: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with catalogue_mutation_lock(reason):
                return fn(*args, **kwargs)

        return wrapper

    return decorator
