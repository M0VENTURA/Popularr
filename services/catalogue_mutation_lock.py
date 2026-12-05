"""One cross-process catalogue mutation lock.

Serialises operations that rewrite library identity/tags/ratings/genres or
publish playlists: Navidrome import, Rating V2 apply, genre apply, file-tag
writes, destructive cleanup and playlist publishing.

Re-entrant WITHIN one process/thread (safe for apply -> publish nesting) and an
exclusive advisory file lock ACROSS processes. A second process waits or, when
``nonblocking`` is used, receives ``False`` instead of racing.
"""

from __future__ import annotations

import os
import threading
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


@contextmanager
def catalogue_mutation_lock(
    reason: str,
    *,
    nonblocking: bool = False,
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
            try:
                import fcntl

                fcntl.flock(
                    handle.fileno(),
                    fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0),
                )
                acquired = True
            except ImportError:
                import msvcrt

                mode = msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK
                msvcrt.locking(handle.fileno(), mode, 1)
                acquired = True
            except OSError:
                acquired = False
        except Exception:
            # Filesystem without locking: the process lock still serialises the
            # common single-worker case.
            acquired = True
        if nonblocking and not acquired:
            if handle:
                handle.close()
            yield False
            return
        _STATE.depth = 1
        try:
            yield True
        finally:
            _STATE.depth = 0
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
