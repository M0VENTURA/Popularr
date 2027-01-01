"""Cross-process priority scheduler for MusicBrainz work.

The app runs multiple Hypercorn workers plus a standalone queue worker, so an
in-process condition variable cannot stop a background scan in another process
from competing with a WebUI lookup.  This module keeps a tiny shared state file
in the runtime-state directory and hands out MusicBrainz request turns by tier:

    1 = WebUI (interactive page/search/metadata review)
    2 = Download Queue worker tasks
    3 = Background scanning / maintenance
    4 = Background release discovery (lowest — optional new-release finder)

Higher tiers take precedence.  A request in a higher tier waits for the current
lower-tier request(s) to finish, then runs before any more lower-tier work can
start; a WebUI request also publishes a request-scoped lease so the background
tier stays paused for the whole WebUI operation (including between sequential
MusicBrainz calls).

The state file is only touched under an advisory file lock, and entries carry
a PID + expiry so a crashed worker cannot wedge the queue.  If the shared file
cannot be used, callers fall back to the existing in-process gate.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import uuid
from typing import Any, Iterator

import structlog

try:  # POSIX (the Linux container)
    import fcntl
except ImportError:  # pragma: no cover - Windows development/tests
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

logger = structlog.get_logger(__name__)

STATE_FILE_NAME = "musicbrainz_priority.json"
STATE_FILE_ENV = "MUSICBRAINZ_PRIORITY_STATE_FILE"
BREAKER_FILE_NAME = "musicbrainz_breaker.json"
BREAKER_FILE_ENV = "MUSICBRAINZ_BREAKER_STATE_FILE"

#: How long a foreground request lease survives without a refresh.
_FOREGROUND_LEASE_TTL_SECONDS = 600.0
#: How long a single scheduled HTTP request may hold an active entry.
_ACTIVE_TURN_TTL_SECONDS = 180.0

_STATE_LOCK = threading.RLock()
_LOCK_WARNED = False


def state_file_path() -> str:
    override = str(os.environ.get(STATE_FILE_ENV) or "").strip()
    if override:
        return override
    try:
        from helpers.config_helpers import get_state_directory

        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, STATE_FILE_NAME)


def breaker_state_file_path() -> str:
    override = str(os.environ.get(BREAKER_FILE_ENV) or "").strip()
    if override:
        return override
    try:
        from helpers.config_helpers import get_state_directory

        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, BREAKER_FILE_NAME)


def read_breaker_open_until() -> tuple[float, int]:
    """Return the shared ``(open_until_epoch, owner_pid)`` breaker deadline."""
    path = breaker_state_file_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return 0.0, 0
        return max(0.0, float(payload.get("open_until") or 0.0)), int(
            payload.get("pid") or 0
        )
    except Exception:
        return 0.0, 0


def _write_breaker_deadline(until_epoch: float, pid: int) -> None:
    path = breaker_state_file_path()
    with _shared_file_lock(path + ".lock") as acquired:
        if not acquired:
            return
        try:
            _write_state(
                path,
                {
                    "open_until": max(0.0, float(until_epoch or 0.0)),
                    "pid": int(pid or 0),
                    "updated": time.time(),
                },
            )
        except Exception:
            pass


def publish_breaker_open_until(until_epoch: float) -> None:
    """Publish the breaker deadline, keeping a longer live deadline elsewhere."""
    until_epoch = float(until_epoch or 0.0)
    if until_epoch <= time.time():
        return
    path = breaker_state_file_path()
    now = time.time()
    pid = os.getpid()
    with _shared_file_lock(path + ".lock") as acquired:
        if not acquired:
            return
        current = 0.0
        current_pid = 0
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict):
                current = max(0.0, float(payload.get("open_until") or 0.0))
                current_pid = int(payload.get("pid") or 0)
        except Exception:
            pass
        if current > until_epoch and current > now:
            return
        try:
            _write_state(
                path,
                {"open_until": until_epoch, "pid": pid, "updated": now},
            )
        except Exception:
            pass


def clear_shared_breaker_until(*, force: bool = False) -> None:
    """Clear the shared breaker deadline.

    Normal callers only clear a deadline this process owns, so one worker
    cannot erase another live worker's open window. A validated provider
    response is different evidence: it proves MusicBrainz is reachable now, so
    ``_close_breaker`` passes ``force=True`` to close a breaker another process
    published as well.
    """
    path = breaker_state_file_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return
        owner = int(payload.get("pid") or 0)
        until = float(payload.get("open_until") or 0.0)
    except Exception:
        return
    if not force and owner not in (0, os.getpid()) and until > time.time():
        return
    _write_breaker_deadline(0.0, 0)


@contextlib.contextmanager
def _shared_file_lock(lock_path: str) -> Iterator[bool]:
    """Serialize state read/modify/write across threads AND processes."""
    global _LOCK_WARNED
    acquired = False
    handle = None
    with _STATE_LOCK:
        try:
            parent = os.path.dirname(lock_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            handle = open(lock_path, "a+b")
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                acquired = True
            elif msvcrt is not None:  # pragma: no cover - Windows
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                acquired = True
            else:
                acquired = False
        except Exception as exc:
            if not _LOCK_WARNED:
                _LOCK_WARNED = True
                logger.warning(
                    "MusicBrainz priority lock unavailable; using in-process scheduling only",
                    lock=lock_path,
                    error=str(exc),
                )
            acquired = False
            if handle is not None:
                with contextlib.suppress(Exception):
                    handle.close()
                handle = None
        try:
            yield acquired
        finally:
            if handle is not None:
                with contextlib.suppress(Exception):
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                with contextlib.suppress(Exception):
                    handle.close()


def _read_state(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict):
            for section in ("foreground", "active", "waiting"):
                if not isinstance(payload.get(section), dict):
                    payload[section] = {}
            return payload
    except Exception:
        pass
    return {"foreground": {}, "active": {}, "waiting": {}}


def _write_state(path: str, state: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(Exception):
            os.unlink(tmp)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # Expiry (not liveness) cleans stale entries on Windows.
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True


def _prune_state(state: dict[str, Any], now: float) -> None:
    for section in ("foreground", "active", "waiting"):
        entries = state.setdefault(section, {})
        if not isinstance(entries, dict):
            state[section] = {}
            continue
        for key, entry in list(entries.items()):
            if not isinstance(entry, dict):
                entries.pop(key, None)
                continue
            try:
                expires = float(entry.get("expires") or 0.0)
            except (TypeError, ValueError):
                expires = 0.0
            try:
                pid = int(entry.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            if (expires and expires <= now) or (pid and not _pid_alive(pid)):
                entries.pop(key, None)


def register_foreground_scope(
    token: str, *, ttl_seconds: float = _FOREGROUND_LEASE_TTL_SECONDS
) -> bool:
    """Publish a WebUI request lease; lower tiers pause while it exists."""
    token = str(token or "").strip()
    if not token:
        return False
    path = state_file_path()
    with _shared_file_lock(path + ".lock") as acquired:
        if not acquired:
            return False
        now = time.time()
        state = _read_state(path)
        _prune_state(state, now)
        state["foreground"][token] = {
            "pid": os.getpid(),
            "expires": now + max(1.0, float(ttl_seconds)),
        }
        _write_state(path, state)
        return True


def release_foreground_scope(token: str, *, grace_seconds: float = 0.0) -> None:
    token = str(token or "").strip()
    if not token:
        return
    path = state_file_path()
    with _shared_file_lock(path + ".lock") as acquired:
        if not acquired:
            return
        state = _read_state(path)
        if token in state.get("foreground", {}):
            if grace_seconds and float(grace_seconds) > 0:
                state["foreground"][token] = {
                    "pid": os.getpid(),
                    "expires": time.time() + float(grace_seconds),
                }
            else:
                state["foreground"].pop(token, None)
            _write_state(path, state)


def foreground_scope_active() -> bool:
    """True while any browser/foreground request lease is live."""
    path = state_file_path()
    with _shared_file_lock(path + ".lock") as acquired:
        if not acquired:
            return False
        now = time.time()
        state = _read_state(path)
        _prune_state(state, now)
        return any(
            isinstance(entry, dict) and float(entry.get("expires") or 0.0) > now
            for entry in (state.get("foreground") or {}).values()
        )


def wait_while_foreground_active(
    *,
    max_wait_seconds: float = 120.0,
    poll_seconds: float = 0.2,
) -> float:
    """Pause background work while a WebUI MusicBrainz lookup is running.

    A browser request that touches MusicBrainz publishes a foreground lease for
    its lifetime (see ``register_foreground_scope`` and the HTTP client's
    ``_publish_foreground_request_lease``); the lease is released when the
    request ends, plus a short grace for the next request of the same UI action.
    Background scans call this at an album/artist boundary so they STOP starting
    new work while the user is looking something up — the scan's own
    MusicBrainz turns are gated by the same lease, and this also keeps the rest
    of the scan out of the way so the lookup is instant and the scan cannot
    re-open the circuit breaker underneath it.

    Returns the seconds waited. Never raises and is bounded by
    ``max_wait_seconds`` so a leaked lease can never wedge a scan; a cancelled
    scan work token stops the wait early (the caller's own stop/cancel checks
    then unwind normally).
    """
    waited = 0.0
    if max_wait_seconds <= 0:
        return 0.0
    started = time.monotonic()
    try:
        from services.scan_work_cancel import current_cancel_token
    except Exception:
        current_cancel_token = None  # type: ignore[assignment]
    while True:
        try:
            active = foreground_scope_active()
        except Exception:
            return waited
        if not active:
            return waited
        elapsed = time.monotonic() - started
        if elapsed >= max_wait_seconds:
            return waited
        step = min(poll_seconds, max(0.05, max_wait_seconds - elapsed))
        token = None
        if current_cancel_token is not None:
            try:
                token = current_cancel_token()
            except Exception:
                token = None
        if token is not None:
            if token.is_set():
                return waited
            token.wait(step)
        else:
            time.sleep(step)
        waited = time.monotonic() - started


def acquire_turn(
    priority: int,
    *,
    ttl_seconds: float = _ACTIVE_TURN_TTL_SECONDS,
) -> str | None:
    """Wait for a MusicBrainz request turn at *priority* (1 highest).

    Returns an active-turn token to release with :func:`release_turn`, or
    ``None`` when the shared state file is unavailable (caller then relies on
    the in-process gate only).
    """
    priority = max(1, int(priority or 3))
    pid = os.getpid()
    call_id = f"{pid}:{threading.get_ident()}:{uuid.uuid4().hex}"
    path = state_file_path()
    from services.scan_work_cancel import check_cancelled, wait_unless_cancelled

    try:
        while True:
            check_cancelled()
            with _shared_file_lock(path + ".lock") as acquired:
                if not acquired:
                    return None
                now = time.time()
                state = _read_state(path)
                _prune_state(state, now)
                waiting = state["waiting"]
                active = state["active"]
                foreground = state["foreground"]

                waiting[call_id] = {
                    "priority": priority,
                    "pid": pid,
                    "expires": now + max(1.0, float(ttl_seconds)),
                }

                active_priorities = {
                    int(entry.get("priority") or 3)
                    for entry in active.values()
                    if isinstance(entry, dict)
                }
                higher_waiting = any(
                    int(entry.get("priority") or 3) < priority
                    for key, entry in waiting.items()
                    if key != call_id and isinstance(entry, dict)
                )
                blocked = (
                    (bool(active_priorities) and active_priorities != {priority})
                    or higher_waiting
                    or (bool(foreground) and priority > 1)
                )

                if not blocked:
                    waiting.pop(call_id, None)
                    active[call_id] = {
                        "priority": priority,
                        "pid": pid,
                        "expires": now + max(1.0, float(ttl_seconds)),
                    }
                _write_state(path, state)
                if not blocked:
                    return call_id

            wait_unless_cancelled(0.05)
    except BaseException:
        try:
            with _shared_file_lock(path + ".lock") as acquired:
                if acquired:
                    state = _read_state(path)
                    if state.get("waiting", {}).pop(call_id, None) is not None:
                        _write_state(path, state)
        except Exception:
            pass
        raise


def release_turn(token: str | None) -> None:
    token = str(token or "").strip()
    if not token:
        return
    path = state_file_path()
    with _shared_file_lock(path + ".lock") as acquired:
        if not acquired:
            return
        state = _read_state(path)
        if token in state.get("active", {}):
            state["active"].pop(token, None)
            _write_state(path, state)


def reset_priority_state() -> None:
    """Clear the shared state file (tests / diagnostics)."""
    path = state_file_path()
    with _shared_file_lock(path + ".lock") as acquired:
        if acquired:
            _write_state(path, {"foreground": {}, "active": {}, "waiting": {}})
