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
import uuid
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

# Waiters are served strictly in arrival order so a repeatedly re-acquiring
# writer (Navidrome import) cannot starve a waiting playlist publish or rating
# apply, and vice versa. Interactive foreground work is the one exception: it
# may jump ahead of background waiters. These tiers record intent and decide
# that foreground distinction; they do not let late arrivals barge the queue.
PRIORITY_LOW = 10
PRIORITY_NORMAL = 50
PRIORITY_HIGH = 80
PRIORITY_FOREGROUND = 1000

_REASON_PRIORITIES: dict[str, int] = {
    "navidrome_import": PRIORITY_LOW,
    "destructive_cleanup": PRIORITY_LOW,
    "playlist_publish": PRIORITY_HIGH,
    "rating_v2_apply": PRIORITY_HIGH,
    "genre_playlist_apply": PRIORITY_HIGH,
    "file_tag_write": PRIORITY_HIGH,
}

# Polling cadence while queued. The queue intent files are refreshed so a
# crashed waiter cannot wedge the queue, and are treated as abandoned once
# their mtime is older than _INTENT_STALE_SECONDS.
_POLL_SECONDS = 0.05
_INTENT_REFRESH_SECONDS = 1.0
_INTENT_STALE_SECONDS = 8.0


def _effective_priority(reason: str, explicit: int | None) -> int:
    if explicit is None:
        priority = _REASON_PRIORITIES.get(str(reason or ""), PRIORITY_NORMAL)
    else:
        priority = int(explicit)
    if is_foreground():
        priority = max(priority, PRIORITY_FOREGROUND)
    return priority


def _intents_dir() -> str:
    return f"{_lock_path()}.waiters"


def _new_intent_token() -> str:
    return f"{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex}"


def _intent_rank(priority: int, requested_at: int, token: str) -> tuple[int, int, str]:
    """Sort key: head of the queue sorts first.

    Waiters are served strictly in arrival order (no barging) so neither the
    Navidrome import nor the scan can starve the other. Interactive foreground
    work is the one exception: it may jump ahead of background waiters.
    """
    bucket = 0 if int(priority) >= PRIORITY_FOREGROUND else 1
    return (bucket, int(requested_at), str(token))


def _read_intents(*, exclude_token: str = "") -> list[dict[str, Any]]:
    """Live waiter intents, pruning abandoned or unreadable entries."""
    directory = _intents_dir()
    now = time.time()
    rows: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return rows
    except OSError:
        return rows
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        path = entry.path
        if not entry.name.endswith(".json"):
            if now - mtime > _INTENT_STALE_SECONDS:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        if now - mtime > _INTENT_STALE_SECONDS:
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (FileNotFoundError, OSError):
            continue
        except Exception:
            continue
        token = str(payload.get("token") or "")
        if not token or token == exclude_token:
            continue
        try:
            priority = int(payload.get("priority"))
            requested_at = int(payload.get("requested_at"))
        except (TypeError, ValueError):
            continue
        rows.append({
            "path": path,
            "token": token,
            "priority": priority,
            "requested_at": requested_at,
        })
    return rows


def _register_intent(reason: str, priority: int, token: str) -> dict[str, Any] | None:
    try:
        directory = _intents_dir()
        os.makedirs(directory, exist_ok=True)
        payload = {
            "token": token,
            "priority": int(priority),
            "requested_at": time.time_ns(),
            "pid": os.getpid(),
            "thread": threading.current_thread().name,
            "reason": str(reason or ""),
        }
        path = os.path.join(directory, f"{token}.json")
        tmp = f"{path}.{uuid.uuid4().hex}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)
        return {**payload, "path": path}
    except Exception:
        return None


def _remove_intent(intent: dict[str, Any] | None) -> None:
    if not intent:
        return
    try:
        os.unlink(str(intent.get("path") or ""))
    except OSError:
        pass


def _touch_intent(intent: dict[str, Any]) -> None:
    try:
        os.utime(str(intent.get("path") or ""), None)
    except OSError:
        pass


def _has_ahead_waiter(
    priority: int,
    token: str,
    my_rank: tuple[int, int, str] | None,
) -> bool:
    """True when another live waiter should acquire the lock before us.

    Newcomers queue behind any existing waiter (foreground aside) — that is
    what stops a fresh acquirer from barging in front of a waiter every time
    the lock is released. Queued callers compare full arrival rank.
    """
    my_bucket = 0 if int(priority) >= PRIORITY_FOREGROUND else 1
    for row in _read_intents(exclude_token=token):
        other_bucket = 0 if row["priority"] >= PRIORITY_FOREGROUND else 1
        if my_rank is None:
            if other_bucket <= my_bucket:
                return True
        elif _intent_rank(row["priority"], row["requested_at"], row["token"]) < my_rank:
            return True
    return False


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
    if os.name == "nt":
        # ⚠️ os.kill(pid, 0) on Windows sends CTRL_C_EVENT to the process
        # group, which raises KeyboardInterrupt in the waiter/main thread —
        # not a liveness check. Query the process handle instead.
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            process_query_limited_information = 0x1000
            handle = kernel32.OpenProcess(
                process_query_limited_information, False, int(pid)
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return int(exit_code.value) == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def catalogue_lock_status(*, validate_liveness: bool = True) -> dict[str, Any]:
    """Holder metadata for the UI, with dead-process cleanup."""
    try:
        with open(_meta_path(), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return {"held": False}
    pid = int(payload.get("pid") or 0)
    if validate_liveness and pid and not _pid_alive(pid):
        try:
            os.unlink(_meta_path())
        except OSError:
            pass
        return {"held": False, "stale_pid": pid}
    job = str(payload.get("job") or "")
    # A stopped/failed import leaves metadata behind even though its thread is
    # gone. The import gate is the authoritative liveness signal.
    if validate_liveness and job == "navidrome_import":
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
        "caller": payload.get("caller"),
        "operation": payload.get("operation"),
        "thread": payload.get("thread"),
    }


def _write_meta(reason: str, *, operation: str = "") -> None:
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
                "operation": operation or "",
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
    priority: int | None = None,
    operation: str = "",
) -> Iterator[bool]:
    """Acquire the cross-process catalogue lock with bounded, fair waiting.

    Waiters publish an intent file (arrival order) in ``<lock>.waiters/``.
    Every acquirer — including one that has just released the lock — yields to
    the queued head instead of barging, so a continuously writing Navidrome
    import cannot starve a waiting playlist publish or rating apply, and the
    scan cannot starve the import's queued writes either. Foreground page work
    may jump ahead of background waiters.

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
    effective_priority = _effective_priority(reason, priority)
    intent_token = _new_intent_token()
    intent: dict[str, Any] | None = None
    last_intent_touch = 0.0
    last_holder_seen: dict[str, Any] | None = None
    last_holder_sample = 0.0
    handle = None
    acquired = False
    try:
        path = _lock_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        handle = open(path, "a+")
    except Exception:
        handle = None

    def _refresh_intent() -> None:
        nonlocal last_intent_touch
        if intent is None:
            return
        now = time.monotonic()
        if now - last_intent_touch < _INTENT_REFRESH_SECONDS:
            return
        _touch_intent(intent)
        last_intent_touch = now

    try:
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not nonblocking:
                if intent is None:
                    if _has_ahead_waiter(effective_priority, intent_token, None):
                        intent = _register_intent(reason, effective_priority, intent_token)
                        last_intent_touch = time.monotonic()
                        if intent is not None:
                            if remaining is not None and remaining <= 0:
                                break
                            continue
                else:
                    _refresh_intent()
                    my_rank = _intent_rank(
                        intent["priority"], intent["requested_at"], intent["token"]
                    )
                    if _has_ahead_waiter(effective_priority, intent_token, my_rank):
                        if remaining is not None and remaining <= 0:
                            break
                        delay = _POLL_SECONDS * 2
                        if remaining is not None:
                            delay = min(delay, max(0.01, remaining))
                        time.sleep(delay)
                        continue

            if nonblocking:
                proc_timeout = 0.0
            elif intent is None:
                # ⚠️ NEVER BLOCK BEFORE REGISTERING INTENT. Waiting on the
                # process RLock for 0.25s first left a window where this caller
                # was invisible to later arrivals: they passed the queue check,
                # queued on the same RLock, and raced past this waiter (the
                # log's 5-30s slow acquisitions with a "missing" holder). A
                # non-blocking first attempt either wins immediately or
                # registers its place on the very next iteration.
                proc_timeout = 0.0
            elif remaining is None:
                proc_timeout = _POLL_SECONDS * 5
            else:
                if remaining <= 0:
                    break
                proc_timeout = min(_POLL_SECONDS * 5, remaining)
            with _priority_process_lock(timeout=proc_timeout) as got_proc:
                if got_proc:
                    if handle is None:
                        # Filesystem unavailable: keep the in-process guard semantics.
                        acquired = True
                    else:
                        acquired = _try_exclusive_file_lock(handle)
                    if acquired:
                        if intent is not None:
                            _remove_intent(intent)
                            intent = None
                        waited = time.monotonic() - wait_started
                        if waited >= 5.0:
                            try:
                                import structlog

                                # The previous holder usually unlinks its metadata
                                # just before this acquisition succeeds, so asking
                                # right now always says held=False. Report the
                                # holder we actually observed while waiting.
                                _holder = last_holder_seen or catalogue_lock_status()
                                structlog.get_logger(__name__).warning(
                                    "Catalogue mutation lock acquisition was slow",
                                    reason=reason,
                                    waited_seconds=round(waited, 1),
                                    holder=_holder,
                                )
                            except Exception:
                                pass
                        _write_meta(reason, operation=operation)
                        _STATE.depth = 1
                        _set_process_lock_reason(reason)
                        held_started = time.monotonic()
                        try:
                            yield True
                        finally:
                            held_for = time.monotonic() - held_started
                            _STATE.depth = 0
                            _clear_process_lock_reason(reason)
                            try:
                                os.unlink(_meta_path())
                            except OSError:
                                pass
                            if handle is not None:
                                _unlock_file(handle)
                            if held_for >= 30.0:
                                try:
                                    import structlog

                                    structlog.get_logger(__name__).warning(
                                        "Catalogue mutation lock held for a long time",
                                        reason=reason,
                                        operation=operation or None,
                                        held_seconds=round(held_for, 1),
                                    )
                                except Exception:
                                    pass
                        return
            # File lock is held by another process. Register our place, then
            # sleep OUTSIDE the process lock so foreground work can proceed.
            if nonblocking:
                break
            now_mono = time.monotonic()
            if now_mono - last_holder_sample >= 1.0:
                last_holder_sample = now_mono
                try:
                    _status = catalogue_lock_status(validate_liveness=False)
                    if _status.get("held"):
                        last_holder_seen = _status
                except Exception:
                    pass
            if intent is None:
                intent = _register_intent(reason, effective_priority, intent_token)
                last_intent_touch = time.monotonic()
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                time.sleep(min(_POLL_SECONDS, max(0.01, left)))
            else:
                time.sleep(_POLL_SECONDS)
    finally:
        if intent is not None:
            _remove_intent(intent)
            intent = None
        if handle is not None and not acquired:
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
                holder=last_holder_seen or catalogue_lock_status(),
            )
    except Exception:
        pass
    yield False


def locked(
    reason: str,
    *,
    timeout: float | None = 30.0,
    priority: int | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with catalogue_mutation_lock(
                reason, timeout=timeout, priority=priority
            ) as acquired:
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
