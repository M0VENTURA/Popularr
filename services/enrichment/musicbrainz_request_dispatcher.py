"""DB-backed priority dispatcher for MusicBrainz HTTP requests.

Every MusicBrainz request is inserted into ``musicbrainz_request_queue`` with a
priority tier (1 = WebUI, 2 = download queue, 3 = background scan, 4 = lowest
optional background release discovery).  A daemon
dispatcher per process claims the highest-priority pending row and executes it
through the shared MusicBrainz client, which enforces the cross-process 1 req/s
rate limiter and circuit breaker.  Callers block on the request row result.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows development/tests
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from db.repositories import musicbrainz_request_queue as repo

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_STOP = threading.Event()
_WAITERS_LOCK = threading.Lock()
_WAITERS: dict[str, threading.Event] = {}
_AVAILABLE: bool | None = None
_AVAILABLE_AT = 0.0
_AVAILABLE_TTL_SECONDS = 1.0
_LAST_CLEANUP_AT = 0.0
_LEADER_HANDLE: Any = None
#: How long a non-leader process waits before re-checking the dispatcher lock.
#: Only ONE process may claim/execute queue rows: every process used to run a
#: dispatcher that polled `peek_next_pending` + `claim_request` every 100ms,
#: multiplying the DB load (and the advisory-lock contention behind the
#: "MusicBrainz queue claim was slow" warnings) by the worker count.
_LEADER_RETRY_SECONDS = 0.5
#: Idle poll interval once this process owns the dispatcher slot.
_IDLE_POLL_SECONDS = 0.25
#: True while the dispatcher is executing a request it has already claimed.
#: The queue claim is the deployment-wide execution slot, so the HTTP client
#: must not block inside that slot waiting for the shared priority turn or a
#: circuit-breaker window: doing so stalls every other queued request (a 40+
#: minute stall in the reported scan). Priority is decided at claim time by
#: ``peek_next_pending``; a breaker-delayed background request is not claimed
#: at all (see ``process_next_request``).
_QUEUE_DISPATCHED: ContextVar[bool] = ContextVar(
    "musicbrainz_queue_dispatched", default=False
)


def is_queue_dispatched() -> bool:
    try:
        return bool(_QUEUE_DISPATCHED.get())
    except Exception:
        return False


@contextmanager
def _queue_dispatched_scope():
    token = _QUEUE_DISPATCHED.set(True)
    try:
        yield
    finally:
        _QUEUE_DISPATCHED.reset(token)


def _env_disabled() -> bool:
    return str(os.getenv("MUSICBRAINZ_REQUEST_QUEUE", "1")).strip().lower() in {
        "0", "false", "no", "off",
    }


def queue_available(*, refresh: bool = False) -> bool:
    global _AVAILABLE, _AVAILABLE_AT
    if _env_disabled():
        return False
    now = time.monotonic()
    if not refresh and _AVAILABLE is True:
        return True
    if not refresh and _AVAILABLE is not None and (now - _AVAILABLE_AT) < _AVAILABLE_TTL_SECONDS:
        return bool(_AVAILABLE)
    _AVAILABLE = repo.table_available()
    _AVAILABLE_AT = now
    return bool(_AVAILABLE)


def reset_for_tests() -> None:
    global _AVAILABLE, _AVAILABLE_AT, _THREAD, _LAST_CLEANUP_AT
    _STOP.set()
    thread = _THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    with _LOCK:
        _THREAD = None
    with _WAITERS_LOCK:
        _WAITERS.clear()
    _release_dispatcher_leader()
    _AVAILABLE = None
    _AVAILABLE_AT = 0.0
    _LAST_CLEANUP_AT = 0.0


def _dispatcher_lock_path() -> str:
    try:
        from helpers.config_helpers import get_state_directory

        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, "musicbrainz_dispatcher.lock")


def _try_become_dispatcher_leader() -> bool:
    """Return True when this process owns the single queue-dispatch slot.

    An advisory file lock in the shared state directory; the kernel releases it
    when a crashed process exits so another worker can take over. If the lock
    file cannot be used (read-only state dir), fail open and let this process
    dispatch exactly as before.
    """
    global _LEADER_HANDLE
    if _LEADER_HANDLE is not None:
        return True
    path = _dispatcher_lock_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        handle = open(path, "a+b")
    except Exception:
        return True
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        try:
            handle.close()
        except Exception:
            pass
        return False
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n".encode("ascii"))
        handle.flush()
    except Exception:
        pass
    _LEADER_HANDLE = handle
    return True


def _release_dispatcher_leader() -> None:
    global _LEADER_HANDLE
    handle, _LEADER_HANDLE = _LEADER_HANDLE, None
    if handle is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


def stop_dispatcher(timeout: float = 2.0) -> None:
    _STOP.set()
    thread = _THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def _signal(request_id: str) -> None:
    with _WAITERS_LOCK:
        event = _WAITERS.get(request_id)
    if event is not None:
        event.set()


def _register_waiter(request_id: str) -> threading.Event:
    event = threading.Event()
    with _WAITERS_LOCK:
        _WAITERS[request_id] = event
    return event


def _unregister_waiter(request_id: str) -> None:
    with _WAITERS_LOCK:
        _WAITERS.pop(request_id, None)


def _ensure_worker() -> None:
    global _THREAD
    if _THREAD is not None and _THREAD.is_alive():
        return
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        _STOP.clear()
        _THREAD = threading.Thread(
            target=_run_dispatcher,
            name="musicbrainz-request-dispatcher",
            daemon=True,
        )
        _THREAD.start()


def _cleanup_if_due() -> None:
    global _LAST_CLEANUP_AT
    now = time.monotonic()
    if now - _LAST_CLEANUP_AT < 60.0:
        return
    _LAST_CLEANUP_AT = now
    cutoff = (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    repo.cleanup_old_rows(cutoff)


def _watch_cancelled_row(request_id: str, stop: threading.Event, token) -> None:
    while not stop.is_set():
        try:
            row = repo.get_request(request_id)
            if row is None:
                return
            status = str(row.get("status") or "").lower()
            if status not in ("pending", "running"):
                token.set()
                return
        except Exception:
            pass
        stop.wait(1.0)


def process_next_request(client=None) -> bool:
    """Claim and execute one pending request. Returns False when none was run."""
    if not queue_available():
        return False
    row = repo.peek_next_pending()
    if not row:
        return False
    priority = int(row.get("priority") or 3)
    if priority > 1:
        try:
            from services.musicbrainz_priority import foreground_scope_active

            if foreground_scope_active():
                _STOP.wait(0.25)
                return False
        except Exception:
            pass
        try:
            from api_clients.musicbrainz_http import _breaker_open, circuit_remaining_seconds
        except Exception:
            _breaker_open = None  # type: ignore[assignment]
            circuit_remaining_seconds = None  # type: ignore[assignment]
        if callable(_breaker_open) and _breaker_open():
            remaining = 0.0
            if callable(circuit_remaining_seconds):
                try:
                    remaining = float(circuit_remaining_seconds() or 0.0)
                except Exception:
                    remaining = 0.0
            _STOP.wait(min(0.25, max(0.05, remaining)))
            return False
    request_id = str(row.get("request_id") or "")
    if not request_id or not repo.claim_request(request_id):
        return False

    if client is None:
        from services.enrichment.musicbrainz_service import get_shared_mb_client

        client = get_shared_mb_client()
    endpoint = str(row.get("endpoint") or "")
    raw_params = row.get("params")
    try:
        params = json.loads(raw_params) if isinstance(raw_params, str) and raw_params else (
            raw_params if isinstance(raw_params, dict) else None
        )
    except Exception:
        params = None
    timeout = row.get("timeout")
    from services.scan_work_cancel import CancelToken, bind_cancel_token

    token = CancelToken()
    watch_stop = threading.Event()
    watcher = threading.Thread(
        target=_watch_cancelled_row,
        args=(request_id, watch_stop, token),
        name=f"mb-request-watch-{request_id[:8]}",
        daemon=True,
    )
    watcher.start()
    try:
        from services.foreground_priority import priority_mode

        with bind_cancel_token(token), priority_mode(priority), _queue_dispatched_scope():
            from api_clients.musicbrainz_http import musicbrainz_lookup_id_scope

            with musicbrainz_lookup_id_scope(request_id):
                result = client._get_direct(endpoint, params=params, timeout=timeout)
        payload = result if isinstance(result, dict) else {}
        try:
            result_json = json.dumps(payload, default=str)
        except Exception as exc:
            logger.warning(
                "MusicBrainz queue result serialization failed",
                extra={"request_id": request_id, "error": str(exc)},
            )
            result_json = "{}"
            payload = {}
        if not repo.complete_request(request_id, result_json):
            logger.warning(
                "MusicBrainz queue completion failed; forcing completion",
                extra={"request_id": request_id},
            )
            if not repo.force_complete_request(request_id, result_json):
                repo.force_complete_request(
                    request_id,
                    "{}",
                    error="queue completion payload could not be stored",
                )
    except BaseException as exc:
        try:
            from api_clients.musicbrainz_http import MusicBrainzQueueDeferred

            deferred = isinstance(exc, MusicBrainzQueueDeferred)
        except Exception:
            deferred = False
        try:
            if deferred:
                repo.requeue_request(request_id)
            else:
                err = f"{type(exc).__name__}: {exc}"
                if not repo.complete_request(request_id, "{}", error=err):
                    repo.force_complete_request(request_id, "{}", error=err)
        except Exception:
            pass
    finally:
        try:
            from api_clients.musicbrainz_http import flush_deferred_lookup_outcome

            flush_deferred_lookup_outcome()
        except Exception:
            pass
        _signal(request_id)
        watch_stop.set()
        watcher.join(timeout=0.5)
        _cleanup_if_due()
    return True


def _run_dispatcher() -> None:
    try:
        while not _STOP.is_set():
            try:
                if not queue_available():
                    _STOP.wait(0.25)
                    continue
                if not _try_become_dispatcher_leader():
                    _STOP.wait(_LEADER_RETRY_SECONDS)
                    continue
                _cleanup_if_due()
                did_work = process_next_request()
                if not did_work:
                    _STOP.wait(_IDLE_POLL_SECONDS)
            except Exception as exc:
                logger.debug("MusicBrainz dispatcher loop error: %s", exc)
                _STOP.wait(0.25)
    finally:
        _release_dispatcher_leader()


def _max_wait_seconds(timeout: float | None) -> float:
    try:
        configured = float(
            os.getenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", "3600") or 0
        )
    except Exception:
        configured = 3600.0
    return max(10.0, configured, float(timeout or 0.0) + 60.0)


def _queue_wait_status(
    row: dict | None,
    read_ok: bool,
    previous: str = "",
) -> str:
    if not read_ok:
        return "unreadable"
    if row is None:
        return "missing"
    return str(row.get("status") or "").strip().lower() or previous or "pending"


def submit_and_wait(
    client,
    endpoint: str,
    *,
    params: dict | None = None,
    timeout: float | None = None,
    request_id: str | None = None,
) -> dict:
    from services.foreground_priority import (
        PRIORITY_BACKGROUND_SCAN,
        PRIORITY_WEBUI,
        current_priority,
    )
    from services.scan_work_cancel import ScanWorkCancelled, check_cancelled

    check_cancelled()
    wait_started = time.monotonic()
    priority = int(current_priority())

    def _log_wait_outcome(outcome: str, *, error: str | None = None) -> None:
        try:
            from api_clients.musicbrainz_http import (
                log_musicbrainz_lookup_outcome,
            )

            log_musicbrainz_lookup_outcome(
                request_id=request_id or "-",
                outcome=outcome,
                endpoint=str(endpoint or ""),
                params=params,
                priority=priority,
                started=wait_started,
                error=error,
            )
        except Exception:
            pass

    def _direct_with_id() -> dict:
        from api_clients.musicbrainz_http import musicbrainz_lookup_id_scope

        with musicbrainz_lookup_id_scope(request_id or ""):
            return client._get_direct(endpoint, params=params, timeout=timeout)

    # ⭐ A BACKGROUND LOOKUP FAILS FAST WHILE THE BREAKER IS OPEN — IT DOES NOT
    # WAIT OUT THE COOLDOWN.
    #
    # The dispatcher refuses to claim a background (priority 3+) row while the
    # breaker is open, so a queued background caller on the single global slot
    # sat there for the whole 10/30/60s window and then usually failed again —
    # the reported 30s-per-track scan (`[MB] call still running section=
    # 'recording.get' elapsed_s=30.8`). WebUI (tier 1) and the download queue
    # (tier 2) are user-facing and keep waiting/probing; a background scan
    # instead gets an empty answer with a RECORDED DROP (``_record_circuit_drop``),
    # which is the signal ``track_stage`` / ``_execute_track_jobs_safely`` use
    # to mark the track dropped so the orchestrator parks the album and retries
    # it later (``services.enrichment.musicbrainz_retry_queue``).
    def _background_breaker_open() -> bool:
        if priority < PRIORITY_BACKGROUND_SCAN:
            return False
        try:
            from api_clients.musicbrainz_http import _breaker_open

            return bool(callable(_breaker_open) and _breaker_open())
        except Exception:
            return False

    def _background_dropped() -> dict:
        try:
            from api_clients.musicbrainz_http import _record_circuit_drop

            _record_circuit_drop()
        except Exception:
            pass
        _log_wait_outcome("dropped_breaker")
        return {}

    request_id = request_id or uuid.uuid4().hex
    params_json = json.dumps(params or {}, default=str, sort_keys=True)
    endpoint_text = str(endpoint or "")

    if _background_breaker_open():
        return _background_dropped()

    # ⭐ COALESCE identical in-flight lookups onto ONE queue execution.
    #
    # Concurrent callers (several track workers, an artist page + scan, etc.)
    # otherwise enqueue the same endpoint/params several times and queue behind
    # the single MusicBrainz slot, multiplying outage delays. Join a live row
    # when one exists; promote it if this caller is more urgent. A joined
    # waiter must NOT cancel the shared row on its own timeout/cancellation.
    existing = repo.find_inflight_duplicate(endpoint_text, params_json)
    owns_request = True
    joined_existing = bool(
        existing and existing.get("request_id") and existing.get("request_id") != request_id
    )
    if joined_existing:
        # A foreground caller must not wait behind a BACKGROUND row that is
        # already running; run directly (the shared rate limiter still applies)
        # instead of joining a long claim.
        try:
            _existing_status = str(existing.get("status") or "").lower()
            _existing_priority = int(existing.get("priority") or 3)
        except (TypeError, ValueError):
            _existing_status, _existing_priority = "", 3
        if priority < _existing_priority and _existing_status == "running":
            logger.debug(
                "Foreground MusicBrainz request bypassing a running background row"
            )
            return _direct_with_id()
        request_id = str(existing["request_id"])
        owns_request = False
        try:
            if priority < _existing_priority:
                repo.promote_request_priority(request_id, priority)
        except Exception:
            pass
        # Polling wakes every 0.25s regardless; don't overwrite another
        # waiter's event registration for the shared request id.
        event = threading.Event()
        _ensure_worker()
    else:
        if priority == PRIORITY_WEBUI:
            _blocked_by_background = repo.running_request_exists()
            if not _blocked_by_background:
                _next_pending = repo.peek_next_pending() or {}
                try:
                    _blocked_by_background = (
                        int(_next_pending.get("priority") or 3) > priority
                    )
                except (TypeError, ValueError):
                    _blocked_by_background = False
            if _blocked_by_background:
                # A foreground page/search action must not sit behind the single
                # claimed background request (e.g. a slow release.fetch_metadata
                # waiting on a provider timeout), nor behind a background row
                # that is about to be claimed. Run it directly instead: the
                # shared rate limiter and foreground turn gate still apply, and
                # the queued background row keeps its place.
                logger.debug(
                    "Foreground MusicBrainz request bypassing queue while background work is queued"
                )
                return _direct_with_id()
        event = _register_waiter(request_id)
        _ensure_worker()
        inserted = repo.enqueue(
            request_id,
            priority=priority,
            endpoint=endpoint_text,
            params=params_json,
            timeout=float(timeout) if timeout is not None else None,
        )
        if not inserted:
            _unregister_waiter(request_id)
            return _direct_with_id()
    deadline = time.monotonic() + _max_wait_seconds(timeout)
    wait_logged_at = wait_started

    def _decode_done(raw: Any) -> dict[str, Any]:
        try:
            decoded = json.loads(raw) if isinstance(raw, str) and raw else {}
        except Exception:
            decoded = {}
        return decoded if isinstance(decoded, dict) else {}

    try:
        while True:
            check_cancelled()
            row, read_ok = repo.try_get_request(request_id)
            status = _queue_wait_status(row, read_ok)
            if row is not None:
                if status == "done":
                    return _decode_done(row.get("result"))
                if status in ("failed", "cancelled"):
                    _log_wait_outcome(
                        f"queue_{status}",
                        error=str(row.get("error") or "") or None,
                    )
                    return {}
                if status == "running" and repo.running_row_is_stale(row):
                    try:
                        from api_clients.musicbrainz_http import _record_circuit_drop

                        _record_circuit_drop()
                    except Exception:
                        pass
                    _log_wait_outcome(
                        "queue_stale_running",
                        error="running request outlived its execution lease",
                    )
                    return {}
            if status == "pending" and _background_breaker_open():
                # The breaker opened after this row was queued. The dispatcher
                # will not claim a background row until it closes, so stop
                # holding the scan's worker on it. A claimed ('running') row is
                # left alone — the dispatcher will run or defer it itself.
                if owns_request:
                    repo.cancel_request(request_id)
                return _background_dropped()
            now = time.monotonic()
            if now >= deadline:
                if owns_request:
                    repo.cancel_request(request_id)
                _log_wait_outcome("queue_timeout")
                return {}
            if now - wait_logged_at >= 30.0:
                wait_logged_at = now
                try:
                    fresh, fresh_ok = repo.try_get_request(request_id)
                    status = _queue_wait_status(fresh, fresh_ok, status)
                    if fresh is not None:
                        fresh_status = status
                        if fresh_status == "done":
                            return _decode_done(fresh.get("result"))
                        if fresh_status in ("failed", "cancelled"):
                            _log_wait_outcome(
                                f"queue_{fresh_status}",
                                error=str(fresh.get("error") or "") or None,
                            )
                            return {}
                except Exception:
                    status = "unreadable"
                try:
                    from api_clients.musicbrainz_http import circuit_remaining_seconds
                    from helpers.logging_config import log_musicbrainz

                    _active = repo.running_request() or {}
                    _breaker_s = 0.0
                    try:
                        _breaker_s = round(float(circuit_remaining_seconds() or 0.0), 1)
                    except Exception:
                        _breaker_s = 0.0
                    log_musicbrainz(
                        "[MB] lookup waiting in queue",
                        id=request_id,
                        endpoint=endpoint_text,
                        priority=priority,
                        elapsed_s=round(now - wait_started, 1),
                        status=status or "unknown",
                        running=bool(_active),
                        breaker_remaining_s=_breaker_s,
                        running_id=_active.get("request_id") or "",
                        running_endpoint=_active.get("endpoint") or "",
                        running_priority=_active.get("priority"),
                        running_since=_active.get("started_at") or "",
                    )
                except Exception:
                    pass
            # Cross-process waiters poll the request row; keep this at 1s so
            # dozens of queued lookups do not add hundreds of reads per second
            # to an already-busy database. Same-process waiters are woken
            # immediately by _signal().
            event.wait(min(1.0, max(0.01, deadline - now)))
    except ScanWorkCancelled:
        if owns_request:
            repo.cancel_request(request_id)
        raise
    finally:
        if owns_request:
            _unregister_waiter(request_id)
