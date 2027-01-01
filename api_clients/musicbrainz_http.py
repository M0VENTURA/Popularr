"""Low-level MusicBrainz HTTP client.

Strictly adheres to MusicBrainz API Rules:
1. Hard 1 request/sec global limit via thread-locked turnstile.
2. Compliant User-Agent with version and contact URL.
3. Exponential backoff on 429/503 responses (handled by http_utils).
4. Aggressive, thread-safe in-memory caching to minimize server load.
"""

from __future__ import annotations

import inspect
import json
import os
import random
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, Iterator

import httpx
import structlog

from api_clients import musicbrainz_cache_store as _cache_store
from helpers.logging_config import log_musicbrainz
from services.foreground_priority import (
    PRIORITY_WEBUI,
    current_foreground_request_token,
    current_priority,
    foreground_lease_suppressed,
)
from services.musicbrainz_priority import (
    acquire_turn as _acquire_shared_turn,
    clear_shared_breaker_until as _clear_shared_breaker_until,
    publish_breaker_open_until as _publish_shared_breaker_until,
    read_breaker_open_until as _read_shared_breaker_until,
    register_foreground_scope as _register_foreground_scope,
    release_foreground_scope as _release_foreground_scope,
    release_turn as _release_shared_turn,
)
from services.infrastructure.api_rate_limiter import get_rate_limiter

logger = structlog.get_logger(__name__)


class MusicBrainzQueueDeferred(Exception):
    """A claimed queue request was not executed because the breaker opened.

    The dispatcher catches this and returns the row to ``pending`` instead of
    completing it as an empty answer, so waiters keep waiting and the lookup
    runs once the breaker closes.
    """


def get_version() -> str:
    try:
        version_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), "VERSION")
        with open(version_file, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except Exception:
        return "2.0.0-alpha"


USER_AGENT = f"Popularr/{get_version()} ( https://github.com/M0VENTURA/Popularr )"


def get_user_agent() -> str:
    """Configured MusicBrainz User-Agent, falling back to the app default."""
    try:
        from helpers.config_helpers import get_musicbrainz_user_agent

        configured = str(get_musicbrainz_user_agent() or "").strip()
        if configured:
            return configured
    except Exception:
        pass
    return USER_AGENT


_LOOKUP_CONTEXT: ContextVar[dict[str, Any]] = ContextVar(
    "musicbrainz_lookup_context", default={}
)
_ACTIVE_LOOKUP_ID: ContextVar[str] = ContextVar(
    "musicbrainz_lookup_id", default=""
)
_DEFERRED_LOOKUP_OUTCOME: ContextVar[dict[str, Any] | None] = ContextVar(
    "musicbrainz_deferred_lookup_outcome", default=None
)
_LAST_LOOKUP_OUTCOME: ContextVar[dict[str, Any] | None] = ContextVar(
    "musicbrainz_last_lookup_outcome", default=None
)


def last_lookup_outcome() -> dict[str, Any]:
    """Outcome metadata for the most recent HTTP lookup in this context."""
    try:
        return dict(_LAST_LOOKUP_OUTCOME.get() or {})
    except Exception:
        return {}


def clear_last_lookup_outcome() -> None:
    try:
        _LAST_LOOKUP_OUTCOME.set(None)
    except Exception:
        pass


_LOOKUP_CONTEXT_SKIP_MODULES = frozenset({
    "api_clients.musicbrainz_http",
    "services.enrichment.musicbrainz_request_dispatcher",
    "services.enrichment.musicbrainz_service",
})
_LOOKUP_WARNING_OUTCOMES = frozenset({
    "dropped_breaker",
    "dropped_recent_failure",
    "error",
    "failed",
    "http_5xx",
    "http_client_error",
    "http_error",
    "queue_failed",
    "queue_timeout",
    "transport_error",
})


@contextmanager
def bind_musicbrainz_lookup_context(
    section: str, context: dict[str, Any] | None = None
) -> Iterator[None]:
    """Attach the calling section/context to every MusicBrainz lookup it makes."""
    data = {"section": section}
    for key, value in (context or {}).items():
        if value is not None and value != "":
            data[str(key)] = value
    token = _LOOKUP_CONTEXT.set(data)
    try:
        yield
    finally:
        _LOOKUP_CONTEXT.reset(token)


def current_musicbrainz_lookup_context() -> dict[str, Any]:
    try:
        return dict(_LOOKUP_CONTEXT.get() or {})
    except Exception:
        return {}


@contextmanager
def musicbrainz_lookup_id_scope(request_id: str) -> Iterator[None]:
    token = _ACTIVE_LOOKUP_ID.set(str(request_id or ""))
    try:
        yield
    finally:
        _ACTIVE_LOOKUP_ID.reset(token)


def _current_musicbrainz_lookup_id() -> str:
    try:
        return str(_ACTIVE_LOOKUP_ID.get() or "")
    except Exception:
        return ""


def _lookup_caller() -> str:
    """The nearest non-MusicBrainz stack frame, e.g. album_import:1506."""
    try:
        frame = inspect.currentframe()
        if frame is not None:
            frame = frame.f_back
        fallback = ""
        while frame is not None:
            module = str(frame.f_globals.get("__name__") or "")
            function = str(frame.f_code.co_name or "")
            location = f"{module}.{function}:{frame.f_lineno}"
            if not fallback and module != __name__:
                fallback = location
            if module not in _LOOKUP_CONTEXT_SKIP_MODULES:
                return location
            frame = frame.f_back
        return fallback
    except Exception:
        return ""


def _lookup_context_fields() -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in current_musicbrainz_lookup_context().items():
        if value is None or value == "":
            continue
        fields[str(key)] = value
    return fields


def _compact_params(params: dict[str, Any] | None) -> dict[str, Any]:
    return {
        str(key): value
        for key, value in (params or {}).items()
        if key != "fmt" and value is not None
    }


def _lookup_result_count(payload: Any) -> int:
    if not isinstance(payload, dict) or not payload:
        return 0
    # A single-release response has ``media`` at the top level. Check it FIRST:
    # release payloads can also carry an empty ``genres: []`` list, and the
    # old loop returned that 0 before ever reaching the tracklist — every
    # successful ``release/{id}`` fetch logged ``results=0``.
    media = payload.get("media")
    if isinstance(media, list):
        total = 0
        for medium in media:
            if not isinstance(medium, dict):
                continue
            tracks = medium.get("tracks")
            if isinstance(tracks, list):
                total += len(tracks)
            else:
                try:
                    total += int(medium.get("track-count") or 0)
                except (TypeError, ValueError):
                    pass
        return total
    search_keys = (
        "releases", "release-groups", "recordings", "artists", "works",
        "labels", "places", "events", "series", "areas", "genres",
        "instruments",
    )
    for key in search_keys:
        value = payload.get(key)
        if isinstance(value, list) and value:
            return len(value)
    if any(key in payload for key in search_keys):
        return 0
    if payload.get("id"):
        return 1
    return len(payload)


def _lookup_queue_dispatched() -> bool:
    try:
        from services.enrichment.musicbrainz_request_dispatcher import (
            is_queue_dispatched,
        )

        return bool(is_queue_dispatched())
    except Exception:
        return False


def _log_lookup_requested(
    *,
    request_id: str,
    mode: str,
    endpoint: str,
    params: dict[str, Any] | None,
    priority: int,
    caller: str = "",
) -> None:
    fields: dict[str, Any] = {
        "id": request_id,
        "mode": mode,
        "priority": priority,
        "endpoint": endpoint,
        "params": _compact_params(params),
    }
    if caller:
        fields["caller"] = caller
    for key, value in _lookup_context_fields().items():
        fields.setdefault(key, value)
    log_musicbrainz("[MB] lookup requested", **fields)


def log_musicbrainz_lookup_outcome(
    *,
    request_id: str,
    outcome: str,
    endpoint: str,
    params: dict[str, Any] | None,
    priority: int,
    started: float,
    status_code: int | None = None,
    result_count: int | None = None,
    error: str | None = None,
    caller: str | None = None,
) -> None:
    fields: dict[str, Any] = {
        "id": request_id or "-",
        "outcome": outcome,
        "priority": priority,
        "endpoint": endpoint,
        "params": _compact_params(params),
        "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
    }
    if status_code is not None:
        fields["status"] = int(status_code)
    if result_count is not None:
        fields["results"] = int(result_count)
    if error:
        fields["error"] = str(error)[:300]
    if caller is None and not _lookup_queue_dispatched():
        caller = _lookup_caller()
    if caller:
        fields["caller"] = caller
    for key, value in _lookup_context_fields().items():
        fields.setdefault(key, value)
    if _lookup_queue_dispatched():
        _DEFERRED_LOOKUP_OUTCOME.set(fields)
        return
    _emit_lookup_outcome_fields(fields)


def _emit_lookup_outcome_fields(fields: dict[str, Any]) -> None:
    outcome = str(fields.get("outcome") or "")
    try:
        _record_lookup_stat(outcome, str(fields.get("endpoint") or ""))
    except Exception:
        pass
    level = "warning" if outcome in _LOOKUP_WARNING_OUTCOMES else "info"
    log_musicbrainz("[MB] lookup result", level=level, **fields)


#: Per-process MusicBrainz lookup accounting (outcomes / endpoint families).
#: Surfaced as ONE summary line per scan — the raw musicbrainz trace is
#: searchable but has no aggregate, so the heaviest callers and the cache /
#: coalescing effect had to be counted by hand.
_LOOKUP_STATS_LOCK = threading.Lock()
_LOOKUP_STATS: dict[str, Any] = {"total": 0, "by_outcome": {}, "by_endpoint": {}}


def _lookup_endpoint_family(endpoint: str) -> str:
    text = str(endpoint or "").strip().strip("/")
    if not text:
        return "unknown"
    family = text.split("/", 1)[0].split("?", 1)[0].strip().lower()
    return family or "unknown"


def _record_lookup_stat(outcome: str, endpoint: str) -> None:
    key = str(outcome or "unknown")
    family = _lookup_endpoint_family(endpoint)
    with _LOOKUP_STATS_LOCK:
        _LOOKUP_STATS["total"] = int(_LOOKUP_STATS.get("total") or 0) + 1
        by_outcome = _LOOKUP_STATS.setdefault("by_outcome", {})
        by_outcome[key] = int(by_outcome.get(key) or 0) + 1
        by_endpoint = _LOOKUP_STATS.setdefault("by_endpoint", {})
        by_endpoint[family] = int(by_endpoint.get(family) or 0) + 1
    # Mirror into the shared store: a queue-dispatched lookup logs its outcome
    # in whichever process OWNS the dispatcher slot, not the scan process, so
    # only the shared counters give the scan a true total.
    try:
        _cache_store.increment_many(
            ("lookup:total", f"lookup:outcome:{key}", f"lookup:endpoint:{family}")
        )
    except Exception:
        pass


def _record_detail_cache_hit(endpoint: str) -> None:
    """Count a detail-cache hit as a ``cache`` lookup outcome.

    ``get_release`` / ``get_release_group`` / ``get_recording`` / ``get_work``
    and the browse / ISRC caches answer from an ``_LruCache`` without reaching
    ``get()``, so their hits were INVISIBLE to the per-scan summary: a scan that
    served every release from cache still printed ``cache=0`` (the counter only
    saw the ETag cache in ``_lookup``). Counting them keeps
    ``total = network + etag cache + detail cache`` honest.
    """
    try:
        _record_lookup_stat("cache", endpoint)
    except Exception:
        pass


def _parse_shared_counter_rows(rows: dict[str, int]) -> dict[str, Any]:
    total = 0
    by_outcome: dict[str, int] = {}
    by_endpoint: dict[str, int] = {}
    for name, value in (rows or {}).items():
        suffix = name.split("lookup:", 1)[-1]
        if suffix == "total":
            total = int(value or 0)
        elif suffix.startswith("outcome:"):
            by_outcome[suffix[len("outcome:") :]] = int(value or 0)
        elif suffix.startswith("endpoint:"):
            by_endpoint[suffix[len("endpoint:") :]] = int(value or 0)
    return {"total": total, "by_outcome": by_outcome, "by_endpoint": by_endpoint}


def lookup_stats_snapshot(*, reset: bool = False) -> dict[str, Any]:
    """Return the MusicBrainz lookup counters (cross-process when the store is up).

    The outcome counters live in the shared SQLite store keyed ``lookup:*``; the
    breaker counters under ``breaker:*``. ``reset=True`` returns and clears the
    shared counters (used once per scan) as well as the in-process fallback.
    """
    shared_rows: dict[str, int] | None = None
    shared_breaker: dict[str, int] | None = None
    try:
        shared_rows = (
            _cache_store.reset_and_read_counters("lookup:")
            if reset
            else _cache_store.read_counters("lookup:")
        )
    except Exception:
        shared_rows = None
    try:
        shared_breaker = (
            _cache_store.reset_and_read_counters("breaker:")
            if reset
            else _cache_store.read_counters("breaker:")
        )
    except Exception:
        shared_breaker = None

    with _LOOKUP_STATS_LOCK:
        local_snapshot = {
            "total": int(_LOOKUP_STATS.get("total") or 0),
            "by_outcome": dict(_LOOKUP_STATS.get("by_outcome") or {}),
            "by_endpoint": dict(_LOOKUP_STATS.get("by_endpoint") or {}),
        }
        if reset:
            _LOOKUP_STATS["total"] = 0
            _LOOKUP_STATS["by_outcome"] = {}
            _LOOKUP_STATS["by_endpoint"] = {}

    if shared_rows:
        snapshot = _parse_shared_counter_rows(shared_rows)
    else:
        snapshot = local_snapshot

    breaker_opens = int(_CIRCUIT_OPEN_COUNT)
    breaker_drops = int(_CIRCUIT_DROP_COUNT)
    if shared_breaker:
        breaker_opens = int(shared_breaker.get("breaker:opens") or breaker_opens)
        breaker_drops = int(shared_breaker.get("breaker:drops") or breaker_drops)

    snapshot["breaker_opens"] = breaker_opens
    snapshot["breaker_drops"] = breaker_drops
    return snapshot


def flush_deferred_lookup_outcome() -> None:
    fields = _DEFERRED_LOOKUP_OUTCOME.get()
    _DEFERRED_LOOKUP_OUTCOME.set(None)
    if isinstance(fields, dict):
        _emit_lookup_outcome_fields(fields)


MUSICBRAINZ_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

def _is_valid_mbid(mbid: str) -> bool:
    return bool(mbid) and bool(MUSICBRAINZ_UUID_RE.match(str(mbid).strip()))

try:
    _rate_limiter = get_rate_limiter()
except Exception:
    _rate_limiter = None


def escape_lucene_special_chars(text: str) -> str:
    special_chars = ['+', '-', '!', '(', ')', '{', '}', '[', ']', '^', '"', '~', '*', '?', ':', '\\', '/']
    escaped = (text or "").replace('\\', '\\\\')
    for char in special_chars:
        if char != '\\':
            escaped = escaped.replace(char, '\\' + char)
    return escaped


_THROTTLE_LOCK = threading.Lock()
_LAST_MB_REQUEST_TIME = 0.0

_CIRCUIT_LOCK = threading.Lock()
_CIRCUIT_OPEN_UNTIL = 0.0
#: One slow/heavy release fetch must not trip a global breaker. MusicBrainz
#: overload usually shows up as repeated read timeouts; require that pattern.
_TRANSPORT_FAILURE_THRESHOLD = 3
_TRANSPORT_FAILURES = 0
#: A single 503/500 is usually a transient overloaded request; the provider
#: frequently answers the next request normally. Trip the global breaker only
#: after a consecutive run of 5xx responses.
_HTTP_FAILURE_THRESHOLD = 3
_HTTP_FAILURES = 0
#: Sustained overload can interleave 5xx responses with successful requests,
#: resetting the consecutive counter while the provider is still unhealthy.
#: Also open after this many 5xx responses inside the rolling window.
_HTTP_FAILURE_WINDOW_SECONDS = 180.0
_HTTP_FAILURE_WINDOW_THRESHOLD = 5
_HTTP_FAILURE_EVENTS: list[float] = []
#: Cooldown ladder for provider failures. Bounded by MusicBrainz's rate-limit
#: guidance: the shared limiter already enforces 1 req/s, and a rate-limit
#: block is seconds, not minutes. A server ``Retry-After`` header longer than
#: this ladder value is honoured verbatim (cap 60s); a SHORTER one (such as the
#: ``Retry-After: 1`` MusicBrainz can send while overloaded) does not shrink the
#: breaker below the ladder — the ladder is used and advanced instead.
_CIRCUIT_BACKOFF_SECONDS = (10.0, 30.0, 60.0, 120.0, 300.0)
_CIRCUIT_LEVEL = 0
_CIRCUIT_OPEN_COUNT = 0
_CIRCUIT_LAST_WARNING_AT = 0.0
_CIRCUIT_WARNING_INTERVAL = 300.0
#: When the breaker last OPENED (monotonic). Used to keep the escalation level
#: across brief recoveries: in a sustained ~50 %-503 outage a single success
#: closes the breaker and used to reset the ladder to 10s, so the client
#: oscillated 10s-open / few requests / 10s-open for hours. The level resets
#: only after this many seconds with no open at all.
_CIRCUIT_LAST_OPEN_AT = 0.0
_CIRCUIT_RECOVERY_WINDOW_SECONDS = 300.0
#: Shared breaker state cache. Other processes publish their open deadline;
#: refresh at most twice per second instead of locking a file per request.
_SHARED_BREAKER_CACHE_EPOCH = 0.0
_SHARED_BREAKER_CACHE_AT = 0.0
_SHARED_BREAKER_CACHE_TTL = 0.5
#: Requests dropped because the breaker was open. Callers that can degrade
#: gracefully (cover detection) read this before/after a pass so they can say
#: "incomplete due to provider outage" instead of reporting a confident zero.
_CIRCUIT_DROP_COUNT = 0
#: Per-THREAD breaker drops. The track phase runs one track per worker thread;
#: this attributes a drop to the track that was being processed instead of the
#: process-wide count (which would mark every concurrent track).
_THREAD_DROP_COUNT = threading.local()

#: Foreground (page/search/apply) work takes precedence over background scans.
#: A foreground call lets an already-in-flight background HTTP attempt finish
#: (it cannot be interrupted safely), then runs before any queued background
#: request. Background callers block at this gate while foreground work is
#: waiting or active, so they do not consume throttle slots or open the breaker.
_PRIORITY_COND = threading.Condition()
_FG_WAITING = 0
_FG_ACTIVE = 0
_BG_INFLIGHT = 0


@contextmanager
def _priority_turn(
    foreground: bool = False,
    priority: int | None = None,
) -> Iterator[None]:
    """Hold one scheduled MusicBrainz request turn.

    Priority 1 = WebUI, 2 = download queue, 3 = background scan.  The in-process
    condition preserves the existing fast gate; the shared state-file scheduler
    adds cross-process priority and pauses lower tiers for a whole WebUI task.
    """
    global _FG_WAITING, _FG_ACTIVE, _BG_INFLIGHT
    if priority is None:
        priority = PRIORITY_WEBUI if foreground else 3
    foreground = priority == PRIORITY_WEBUI
    ephemeral_scope = ""
    # ⚠️ A page-load lookup may keep its WebUI turn priority WITHOUT pausing
    # the background queue (``without_foreground_lease`` — the album page's
    # duration check runs on every load and used to park the scan for as long
    # as the pages kept loading). The turn scheduler still orders this request
    # first; only the global lease is skipped.
    if foreground and not foreground_lease_suppressed():
        request_token = current_foreground_request_token()
        if request_token:
            _register_foreground_scope(request_token)
        else:
            ephemeral_scope = f"fg-http:{os.getpid()}:{threading.get_ident()}:{time.time_ns()}"
            _register_foreground_scope(ephemeral_scope)

    # ⭐ THE SHARED TURN SCHEDULER IS THE SINGLE ORDERING AUTHORITY.
    #
    # ``musicbrainz_priority.acquire_turn`` already enforces the whole policy
    # across processes: a priority-1 request waits for an in-flight background
    # turn (``active_priorities != {priority}``), a background request waits
    # while any foreground scope/waiting turn is live, and higher-priority
    # waiters go first. The in-process ``_PRIORITY_COND`` gate duplicated that
    # from the previous layer; it is now used ONLY as the fallback when the
    # shared state file is unavailable (``acquire_turn`` returned ``None``).
    shared_turn: str | None = None
    try:
        shared_turn = _acquire_shared_turn(priority)
    except BaseException:
        if ephemeral_scope:
            try:
                _release_foreground_scope(ephemeral_scope)
            except Exception:
                pass
        raise

    local_foreground = False
    local_background = False
    if shared_turn is None:
        if foreground:
            with _PRIORITY_COND:
                _FG_WAITING += 1
            try:
                with _PRIORITY_COND:
                    while _BG_INFLIGHT > 0:
                        from services.scan_work_cancel import check_cancelled

                        check_cancelled()
                        _PRIORITY_COND.wait(0.05)
                    _FG_WAITING = max(0, _FG_WAITING - 1)
                    _FG_ACTIVE += 1
                    local_foreground = True
            except BaseException:
                with _PRIORITY_COND:
                    if not local_foreground:
                        _FG_WAITING = max(0, _FG_WAITING - 1)
                        _PRIORITY_COND.notify_all()
                if ephemeral_scope:
                    try:
                        _release_foreground_scope(ephemeral_scope)
                    except Exception:
                        pass
                raise
        else:
            from services.scan_work_cancel import check_cancelled

            with _PRIORITY_COND:
                while _FG_WAITING > 0 or _FG_ACTIVE > 0:
                    check_cancelled()
                    _PRIORITY_COND.wait(0.1)
                _BG_INFLIGHT += 1
                local_background = True

    try:
        yield
    finally:
        if local_foreground:
            with _PRIORITY_COND:
                _FG_ACTIVE = max(0, _FG_ACTIVE - 1)
                _PRIORITY_COND.notify_all()
        elif local_background:
            with _PRIORITY_COND:
                _BG_INFLIGHT = max(0, _BG_INFLIGHT - 1)
                _PRIORITY_COND.notify_all()
        _release_shared_turn(shared_turn)
        if ephemeral_scope:
            try:
                _release_foreground_scope(ephemeral_scope)
            except Exception:
                pass


def _publish_foreground_request_lease() -> None:
    """Publish the WebUI request's foreground lease as soon as it touches MusicBrainz.

    ⚠️ THE QUEUED PATH NEVER PUBLISHED THE LEASE.

    ``_priority_turn`` registers the lease for the DIRECT request path, but a
    queued WebUI lookup skips that turn (the queue dispatcher executes the
    row), so ``foreground_scope_active()`` stayed False for the whole browser
    request. The background scan was therefore NOT paused between the UI's
    sequential MusicBrainz calls: its rows were claimed again straight away,
    kept competing for the shared 1 req/s slot and could re-open the circuit
    breaker underneath the lookup — the reported "UI lookups are slow / hit the
    circuit breaker while a scan is running".

    Registering here (at the top of ``get``) covers every path: queued, direct
    and cache-hit. The lease is released by the request teardown
    (``end_foreground_request_scope``) with a short grace. Only a real
    browser-request token is published — a bare ``foreground_mode(True)`` has
    no request lifetime to tie the lease to, and ``_priority_turn`` already
    handles its ephemeral scope per turn.
    """
    try:
        if foreground_lease_suppressed():
            return
        request_token = current_foreground_request_token()
        if request_token:
            _register_foreground_scope(request_token)
    except Exception:
        pass


@contextmanager
def _scheduled_turn(foreground: bool, priority: int) -> Iterator[None]:
    """Wait for any breaker delay outside the turn, then hold a priority turn.

    Background work is DELAYED while the breaker is open, never dropped.  A
    WebUI task still probes through a breaker opened by background traffic; a
    successful probe closes it.
    """
    from services.scan_work_cancel import check_cancelled, wait_unless_cancelled

    while True:
        check_cancelled()
        if not foreground and _breaker_open():
            remaining = circuit_remaining_seconds()
            logger.debug(
                "MusicBrainz request delayed while breaker is open",
                remaining_seconds=round(remaining, 2),
                priority=priority,
            )
            wait_unless_cancelled(min(1.0, max(0.05, remaining)))
            continue
        turn = _priority_turn(foreground, priority)
        turn.__enter__()
        if foreground or not _breaker_open():
            break
        # The breaker reopened while this request waited for its turn.  Release
        # the turn so a WebUI task is not blocked behind a sleeping background
        # request, then wait for the breaker window outside the scheduler.
        turn.__exit__(None, None, None)
    try:
        yield
    finally:
        turn.__exit__(None, None, None)


def _shared_breaker_remaining() -> float:
    """Remaining shared breaker delay published by ANOTHER process."""
    global _SHARED_BREAKER_CACHE_EPOCH, _SHARED_BREAKER_CACHE_AT
    now_mono = time.monotonic()
    with _CIRCUIT_LOCK:
        fresh = (
            _SHARED_BREAKER_CACHE_AT > 0.0
            and (now_mono - _SHARED_BREAKER_CACHE_AT) < _SHARED_BREAKER_CACHE_TTL
        )
        cached_epoch = _SHARED_BREAKER_CACHE_EPOCH
    if not fresh:
        cached_epoch = 0.0
        try:
            until_epoch, owner_pid = _read_shared_breaker_until()
            if owner_pid != os.getpid() and until_epoch > time.time():
                cached_epoch = until_epoch
        except Exception:
            cached_epoch = 0.0
        with _CIRCUIT_LOCK:
            _SHARED_BREAKER_CACHE_EPOCH = cached_epoch
            _SHARED_BREAKER_CACHE_AT = now_mono
    return max(0.0, cached_epoch - time.time())


def _publish_local_breaker_open(open_until_mono: float) -> None:
    try:
        remaining = max(0.0, float(open_until_mono or 0.0) - time.monotonic())
        if remaining > 0:
            # Small per-process jitter avoids every worker probing at the exact
            # same moment when the shared cooldown expires.
            _publish_shared_breaker_until(
                time.time() + remaining + random.uniform(0.0, 1.0)
            )
    except Exception:
        pass


def _breaker_open() -> bool:
    with _CIRCUIT_LOCK:
        local_open = time.monotonic() < _CIRCUIT_OPEN_UNTIL
    if local_open:
        return True
    return _shared_breaker_remaining() > 0.0


def _record_circuit_drop() -> None:
    global _CIRCUIT_DROP_COUNT
    with _CIRCUIT_LOCK:
        _CIRCUIT_DROP_COUNT += 1
    _THREAD_DROP_COUNT.count = int(getattr(_THREAD_DROP_COUNT, "count", 0) or 0) + 1
    try:
        _cache_store.increment("breaker:drops")
    except Exception:
        pass


def _open_circuit_locked(
    *,
    escalate: bool = True,
    retry_after: float | None = None,
) -> tuple[float, float, bool, int]:
    """Open/escalate the breaker while ``_CIRCUIT_LOCK`` is held.

    Returns ``(open_until, cooldown_seconds, should_warn, open_count)``.
    ``retry_after`` (from the provider's ``Retry-After`` header) is honoured as
    a MINIMUM when it is at least the local ladder value; a shorter value (e.g.
    MusicBrainz sending ``Retry-After: 1`` during an overload) falls back to the
    escalation ladder and advances it, so the breaker is never a 1-second no-op
    that lets every call reach the overloaded server. ``escalate=False`` opens
    at the base cooldown without advancing the ladder (used for foreground page
    probes).
    """
    global _CIRCUIT_OPEN_UNTIL, _CIRCUIT_LEVEL, _CIRCUIT_OPEN_COUNT
    global _CIRCUIT_LAST_WARNING_AT, _CIRCUIT_LAST_OPEN_AT
    now = time.monotonic()
    _recent_outage = bool(
        _CIRCUIT_LAST_OPEN_AT > 0.0
        and (now - _CIRCUIT_LAST_OPEN_AT) < _CIRCUIT_RECOVERY_WINDOW_SECONDS
    )
    if _CIRCUIT_OPEN_UNTIL <= 0.0 and not _recent_outage:
        # A fresh outage (or a manually reset/test breaker) starts its ladder
        # from the top. During a sustained outage the level is KEPT across the
        # brief recoveries that close the breaker.
        _CIRCUIT_LEVEL = 0
    was_open = now < _CIRCUIT_OPEN_UNTIL
    level = min(_CIRCUIT_LEVEL, len(_CIRCUIT_BACKOFF_SECONDS) - 1) if escalate else 0
    ladder_cooldown = float(_CIRCUIT_BACKOFF_SECONDS[level])
    server_wait = None
    if retry_after is not None and float(retry_after) > 0:
        server_wait = max(1.0, min(float(retry_after), 60.0))
    if server_wait is not None and server_wait >= ladder_cooldown:
        cooldown = server_wait
    else:
        cooldown = ladder_cooldown
        if escalate:
            _CIRCUIT_LEVEL = min(level + 1, len(_CIRCUIT_BACKOFF_SECONDS) - 1)
    _CIRCUIT_OPEN_UNTIL = max(_CIRCUIT_OPEN_UNTIL, now + cooldown)
    _CIRCUIT_LAST_OPEN_AT = now
    _CIRCUIT_OPEN_COUNT += 1
    should_warn = (
        not was_open
        or (now - _CIRCUIT_LAST_WARNING_AT) >= _CIRCUIT_WARNING_INTERVAL
    )
    if should_warn:
        _CIRCUIT_LAST_WARNING_AT = now
    try:
        _cache_store.increment("breaker:opens")
    except Exception:
        pass
    return _CIRCUIT_OPEN_UNTIL, cooldown, should_warn, _CIRCUIT_OPEN_COUNT


def _close_breaker() -> None:
    global _CIRCUIT_OPEN_UNTIL, _CIRCUIT_LEVEL, _CIRCUIT_LAST_WARNING_AT
    global _HTTP_FAILURES
    global _SHARED_BREAKER_CACHE_EPOCH, _SHARED_BREAKER_CACHE_AT
    with _CIRCUIT_LOCK:
        now = time.monotonic()
        # Keep the escalation level through a recovery that happens soon after
        # an open: in a sustained outage one success closes the breaker and
        # resetting the ladder here made every reopen a 10 s window again.
        if (
            _CIRCUIT_LAST_OPEN_AT <= 0.0
            or (now - _CIRCUIT_LAST_OPEN_AT) >= _CIRCUIT_RECOVERY_WINDOW_SECONDS
        ):
            _CIRCUIT_LEVEL = 0
        _CIRCUIT_OPEN_UNTIL = 0.0
        _CIRCUIT_LAST_WARNING_AT = 0.0
        _HTTP_FAILURES = 0
        # Drop any cached shared deadline immediately: the request that just
        # succeeded proves the provider is reachable, and a stale local cache
        # would otherwise keep is_available() false for up to the cache TTL.
        _SHARED_BREAKER_CACHE_EPOCH = 0.0
        _SHARED_BREAKER_CACHE_AT = 0.0
    # Always clear the shared file, even when the local breaker was not the one
    # that opened: a WebUI process probing through a breaker published by the
    # queue/scan worker must be able to close it on a successful response.
    try:
        _clear_shared_breaker_until(force=True)
    except Exception:
        pass
    _clear_recent_failures()


#: Recently FAILED transient lookups, keyed by endpoint + canonical params.
#:
#: Consulted ONLY while the circuit breaker is open, and only for non-foreground
#: callers: a burst of callers re-asking the same entity that just got a
#: 5xx/timeout (the reported recording.get from track_stage, single_detection
#: and _recording_genres for the same MBID) gets an immediate recorded drop
#: instead of paying the 1 req/s slot again. While the breaker is CLOSED the
#: memo is ignored (a retry hits the wire), and a successful response clears it.
#:
#: The TTL must OUTLAST the longest breaker window: the memo is only read while
#: the breaker is open and is cleared when it closes (from any process), so a
#: 20 s memo expired halfway through a 300 s escalated hold and let the same
#: entity be re-attempted inside the same outage. Tied to the top of the ladder.
_RECENT_FAILURE_TTL_SECONDS = max(_CIRCUIT_BACKOFF_SECONDS) + 5.0
_RECENT_FAILURE_LOCK = threading.Lock()
_RECENT_FAILURES: dict[str, float] = {}
_RECENT_FAILURE_NAMESPACE = "recent_failure"
_RECENT_FAILURE_OUTCOMES = frozenset({
    "http_5xx", "transport_error", "queue_timeout", "dropped_breaker", "error",
})


def _recent_failure_key(endpoint: str, params: dict[str, Any] | None) -> str:
    canonical = dict(params or {})
    inc = canonical.get("inc")
    if isinstance(inc, str) and "+" in inc:
        canonical["inc"] = "+".join(
            sorted({part.strip() for part in inc.split("+") if part.strip()})
        )
    return f"{endpoint}::{json.dumps(canonical, default=str, sort_keys=True)}"


def _mark_recent_failure(endpoint: str, params: dict[str, Any] | None) -> None:
    key = _recent_failure_key(endpoint, params)
    now = time.monotonic()
    with _RECENT_FAILURE_LOCK:
        _RECENT_FAILURES[key] = now
        if len(_RECENT_FAILURES) > 2000:
            cutoff = now - _RECENT_FAILURE_TTL_SECONDS
            for stale_key, stamped in list(_RECENT_FAILURES.items()):
                if stamped < cutoff:
                    _RECENT_FAILURES.pop(stale_key, None)
    try:
        _cache_store.set(_RECENT_FAILURE_NAMESPACE, key, True)
    except Exception:
        pass


def _recent_failure_seen(endpoint: str, params: dict[str, Any] | None) -> bool:
    key = _recent_failure_key(endpoint, params)
    now = time.monotonic()
    with _RECENT_FAILURE_LOCK:
        stamped = _RECENT_FAILURES.get(key)
        if stamped is not None:
            if (now - stamped) <= _RECENT_FAILURE_TTL_SECONDS:
                return True
            _RECENT_FAILURES.pop(key, None)
    try:
        return (
            _cache_store.get(
                _RECENT_FAILURE_NAMESPACE,
                key,
                max_age_seconds=_RECENT_FAILURE_TTL_SECONDS,
            )
            is not None
        )
    except Exception:
        return False


def _clear_recent_failures() -> None:
    with _RECENT_FAILURE_LOCK:
        _RECENT_FAILURES.clear()
    try:
        _cache_store.clear(_RECENT_FAILURE_NAMESPACE)
    except Exception:
        pass


def circuit_drop_count() -> int:
    """Number of MusicBrainz requests dropped by the open circuit breaker."""
    return _CIRCUIT_DROP_COUNT


def thread_circuit_drop_count() -> int:
    """Breaker drops observed by the CURRENT thread since its last reset."""
    return int(getattr(_THREAD_DROP_COUNT, "count", 0) or 0)


def reset_thread_circuit_drop_count() -> None:
    """Start a fresh per-thread drop count (one track's work)."""
    _THREAD_DROP_COUNT.count = 0


def _reset_transport_failures() -> None:
    """A reachable MusicBrainz breaks the consecutive-timeout run."""
    global _TRANSPORT_FAILURES
    with _CIRCUIT_LOCK:
        _TRANSPORT_FAILURES = 0


def _reset_http_failures() -> None:
    """A non-5xx response breaks the consecutive-5xx run.

    The rolling window is deliberately NOT cleared here: a 4xx or other
    non-5xx response is not evidence that MusicBrainz is healthy, and clearing
    it let interleaved 404s erase the overload history before the breaker could
    trip. The window clears only when the breaker actually opens.
    """
    global _HTTP_FAILURES
    with _CIRCUIT_LOCK:
        _HTTP_FAILURES = 0


def _record_transport_failure(
    endpoint: str, exc: BaseException, *, foreground: bool = False
) -> bool:
    """Count one transport failure; open the breaker only on a run of them.

    Returns True when this failure opened the breaker. A lone read timeout on a
    heavy release fetch is normal and must not block searches/matching for 60s.
    Foreground failures can open the base 60s window but never advance the
    escalated backoff ladder.
    """
    global _TRANSPORT_FAILURES, _CIRCUIT_OPEN_UNTIL
    with _CIRCUIT_LOCK:
        _TRANSPORT_FAILURES += 1
        count = _TRANSPORT_FAILURES
        if count < max(1, int(_TRANSPORT_FAILURE_THRESHOLD)):
            logger.debug(
                "MusicBrainz transport failure; breaker not opened yet",
                endpoint=endpoint,
                consecutive=count,
                threshold=_TRANSPORT_FAILURE_THRESHOLD,
                error=str(exc),
            )
            return False
        _TRANSPORT_FAILURES = 0
        _, cooldown, should_warn, open_count = _open_circuit_locked(
            escalate=not foreground
        )
        _open_until = _CIRCUIT_OPEN_UNTIL
    _publish_local_breaker_open(_open_until)
    if should_warn:
        logger.warning(
            "MusicBrainz timed out repeatedly. Circuit breaker open.",
            endpoint=endpoint,
            cooldown_seconds=cooldown,
            open_count=open_count,
        )
    else:
        logger.debug(
            "MusicBrainz timeout while breaker already open",
            endpoint=endpoint,
            cooldown_seconds=cooldown,
            open_count=open_count,
        )
    return True


def circuit_remaining_seconds() -> float:
    """Seconds until the circuit breaker closes (0 when it is closed).

    Scan orchestration uses this to PAUSE on a provider outage instead of
    walking an album whose MusicBrainz calls would all be dropped. Includes a
    breaker opened by another process so every worker honours one outage.
    """
    with _CIRCUIT_LOCK:
        local_remaining = max(0.0, _CIRCUIT_OPEN_UNTIL - time.monotonic())
    return max(local_remaining, _shared_breaker_remaining())


def circuit_reset_at() -> float:
    """Unix epoch timestamp when the breaker closes (0.0 when already closed)."""
    remaining = circuit_remaining_seconds()
    if remaining <= 0:
        return 0.0
    return time.time() + remaining


def breaker_reset_at() -> float:
    """Alias used by retry workers deciding when MusicBrainz is safe again."""
    return circuit_reset_at()

#: ONE include set for every recording lookup. ``get_recording`` fetches this
#: superset for any request it covers and caches it under the MBID alone, so
#: the metadata scan, the album batch and the cover pass share ONE request per
#: recording instead of each paying ~1.2 s for its own include variant.
#: ``work-level-rels`` brings each work's composer/lyricist into the
#: recording's work relation (writers for the cover detector's writer step).
#:
#: ⚠️ ``isrcs`` IS INCLUDED ON PURPOSE. The ISRC is a RECORDING-level fact, and
#: a download import that has only a recording MBID (a single-track Soulseek
#: download, no release) has no other route to it: the release-tracklist fill
#: in ``download_completion_service._apply_stored_metadata`` is gated on
#: ``release_mbid``. Without this the imported track showed an empty ISRC even
#: though one request could have supplied it.
_RECORDING_INC_SUPERSET = (
    "artist-credits+releases+release-groups+work-rels+work-level-rels"
    "+recording-rels+artist-rels+genres+tags+isrcs"
)
_RECORDING_INC_TOKENS = frozenset(_RECORDING_INC_SUPERSET.split("+"))

#: Include set for the ALBUM relation lookup in ``get_recordings_bulk``: every
#: track's recording-level relations (incl. "cover recording of" and "remix
#: of") and each work's writers, for the whole release in ONE request.
_RELEASE_RELATIONS_INC = (
    "recordings+artist-credits+recording-level-rels+work-rels"
    "+work-level-rels+artist-rels+recording-rels"
)

#: Include set for work lookups (composer/lyricist/writer relations).
_WORK_INC_DEFAULT = "artist-rels"
#: Every work include the cover detector asks for. It requests ``work-rels`` in
#: one pass and ``artist-rels`` in another for the SAME work, which used to be
#: two rate-limited fetches; subsets now fold onto this union.
_WORK_INC_FULL = "artist-rels+work-rels"
_WORK_INC_TOKENS = frozenset(_WORK_INC_FULL.split("+"))
_ISRC_INC_SUPERSET = "artist-credits+releases+work-rels"
#: Every include any album-release caller needs, in ONE request.
#:
#: The tracklist pass, the album batch, missing tracks, the proposal builder and the
#: cover check each asked for a different subset of these. Because the detail cache is
#: keyed on ``mbid::inc``, that meant the same release was downloaded two to four times
#: per scan (and again for its recording relations). ``get_release`` now folds any
#: subset of these tokens onto this canonical set, so every caller shares one cache
#: entry and one wire request.
_RELEASE_INC_FULL = (
    "recordings+artist-credits+release-groups+media+labels+work-rels"
    "+recording-level-rels+work-level-rels+artist-rels+genres+isrcs+recording-rels"
)
_RELEASE_INC_TOKENS = frozenset(_RELEASE_INC_FULL.split("+"))
#: Historical default include. Kept as the name external code imports; it is a subset
#: of ``_RELEASE_INC_FULL`` and therefore resolves to the same cached request.
_RELEASE_INC_SUPERSET = _RELEASE_INC_FULL


#: Default lifetime of an entry in the shared (cross-process) cache store.
#: The in-process LRUs used to live for the process lifetime; a persistent
#: store needs an expiry so a MusicBrainz payload edited months ago is not
#: served forever (the ETag layer keeps its own 1 h revalidation window on top).
_SHARED_CACHE_TTL_SECONDS = 6 * 3600.0


class _LruCache:
    """Thread-safe, size-bounded LRU cache using fast JSON serialization instead of deepcopy.

    ⚠️ IT IS LAYERED OVER THE CROSS-PROCESS STORE (``musicbrainz_cache_store``).
    A miss in this process's LRU is answered from the shared SQLite store (and
    populates the LRU); every ``set`` is mirrored there. The app runs several
    WebUI workers + the queue worker + the scan process, and each used to
    re-fetch the same release/recording. With no namespace (or the store
    unavailable) it behaves exactly like the old process-local LRU.

    Wall-clock translation: entries that embed a ``time.monotonic()`` stamp
    (the ETag / 404 caches) are stored with the equivalent epoch time and
    translated back on load, so the caller's age arithmetic works across
    processes and across a host reboot.
    """

    def __init__(
        self,
        max_size: int,
        *,
        namespace: str = "",
        shared_ttl_seconds: float = _SHARED_CACHE_TTL_SECONDS,
        ts_index: int | None = None,
        scalar_ts: bool = False,
    ):
        self._data: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()
        self._max_size = max_size
        self._namespace = str(namespace or "")
        self._shared_ttl = float(shared_ttl_seconds)
        self._ts_index = ts_index
        self._scalar_ts = bool(scalar_ts)

    def _to_shared(self, value: Any) -> Any:
        if self._ts_index is not None and isinstance(value, (list, tuple)) and len(value) > self._ts_index:
            converted = list(value)
            stamp = float(converted[self._ts_index] or 0.0)
            converted[self._ts_index] = (
                time.time() - (time.monotonic() - stamp) if stamp else 0.0
            )
            return converted
        if self._scalar_ts:
            stamp = float(value or 0.0)
            return time.time() - (time.monotonic() - stamp) if stamp else 0.0
        return value

    def _from_shared(self, value: Any) -> Any:
        if self._ts_index is not None and isinstance(value, (list, tuple)) and len(value) > self._ts_index:
            converted = list(value)
            stamp = float(converted[self._ts_index] or 0.0)
            converted[self._ts_index] = (
                time.monotonic() - (time.time() - stamp) if stamp else 0.0
            )
            return converted
        if self._scalar_ts:
            stamp = float(value or 0.0)
            return time.monotonic() - (time.time() - stamp) if stamp else 0.0
        return value

    def get(self, key: str) -> Any:
        raw = None
        with self._lock:
            raw = self._data.get(key)
            if raw is not None:
                self._data.move_to_end(key)
        if raw is not None:
            try:
                return json.loads(raw)
            except Exception:
                pass
        if self._namespace:
            shared = _cache_store.get(
                self._namespace, key, max_age_seconds=self._shared_ttl
            )
            if shared is not None:
                try:
                    local_value = self._from_shared(shared)
                    self.set(key, local_value)
                    return local_value
                except Exception:
                    return None
        return None

    def set(self, key: str, value: Any) -> None:
        encoded = json.dumps(value)
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = encoded
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)
        if self._namespace:
            try:
                _cache_store.set(
                    self._namespace,
                    key,
                    self._to_shared(value),
                    max_entries=self._max_size,
                )
            except Exception:
                pass

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
        if self._namespace:
            try:
                _cache_store.clear(self._namespace)
            except Exception:
                pass


_RECORDING_DETAIL_CACHE = _LruCache(max_size=4000, namespace="recording_detail")
_ISRC_LOOKUP_CACHE = _LruCache(max_size=2000, namespace="isrc_lookup")
_RELEASE_DETAIL_CACHE = _LruCache(max_size=2000, namespace="release_detail")
_RELEASE_GROUP_DETAIL_CACHE = _LruCache(max_size=2000, namespace="release_group_detail")
#: Browse-by-release-group pages. `resolve_release_id`, the edition picker and the
#: missing-track pass all browse the SAME group; without this each paid a request.
_RELEASE_BROWSE_CACHE = _LruCache(max_size=1000, namespace="release_browse")
_WORK_DETAIL_CACHE = _LruCache(max_size=4000, namespace="work_detail")
#: A work's recordings (the cover detector's candidate set for the original).
#: Several covers of one song in one scan used to browse it once each.
_WORK_RECORDINGS_CACHE = _LruCache(max_size=2000, namespace="work_recordings")
#: Conditional-GET layer (audit G7): endpoint+params -> [etag, payload].
#: MusicBrainz honours If-None-Match, so an identical request revalidates
#: with a ~300-byte exchange instead of re-downloading the body. The key
#: includes EVERY query param (sorted), so two different queries can never
#: collide onto one payload.
_ETAG_CACHE = _LruCache(
    max_size=2000, namespace="etag", ts_index=2, shared_ttl_seconds=2 * 3600.0
)
#: Confirmed HTTP 404 lookups, keyed like the ETag cache. A missing MBID does
#: not start existing between two tracks of the same scan; re-asking costs a
#: scarce 1 req/s MusicBrainz slot for the same answer.
_NOT_FOUND_CACHE = _LruCache(
    max_size=2000, namespace="not_found", scalar_ts=True, shared_ttl_seconds=6 * 3600.0
)


def _etag_cache_key(endpoint: str, params: dict[str, Any] | None) -> str:
    query = params or {}
    return "etag::" + endpoint + "::" + "&".join(
        f"{k}={query[k]}" for k in sorted(query)
    )


def _lookup_cache_keys(endpoint: str, params: dict[str, Any] | None) -> list[str]:
    query = dict(params or {})
    keys = [_etag_cache_key(endpoint, query)]
    if "fmt" in query:
        alternate = _etag_cache_key(
            endpoint, {k: v for k, v in query.items() if k != "fmt"}
        )
        if alternate not in keys:
            keys.append(alternate)
    return keys


def _strict_throttle() -> None:
    global _LAST_MB_REQUEST_TIME

    if _rate_limiter:
        try:
            _rate_limiter.throttle_musicbrainz()
            return
        except Exception as exc:
            logger.debug("External MusicBrainz rate limiter failed, using local fallback", error=str(exc))

    sleep_time = 0.0
    with _THROTTLE_LOCK:
        now = time.monotonic()
        elapsed = now - _LAST_MB_REQUEST_TIME
        if elapsed < 1.2:
            sleep_time = 1.2 - elapsed
            _LAST_MB_REQUEST_TIME = now + sleep_time
        else:
            _LAST_MB_REQUEST_TIME = now
            
    if sleep_time > 0:
        time.sleep(sleep_time)


def _defer_musicbrainz_slot(seconds: Any) -> None:
    """Honour a ``Retry-After`` on a 503/429: hold the shared slot back.

    MusicBrainz asks clients to WAIT the ``Retry-After`` seconds after a 503
    before sending the next request. That delay was only applied when the
    failure also tripped the circuit breaker, so a sub-threshold 503 (or a
    WebUI probe while the breaker was already open) was followed up at the
    normal 1 req/s pace — which keeps a rate-limited IP being declined. The
    shared slot is pushed forward so EVERY process waits, not just this one.
    """
    try:
        delay = float(seconds or 0.0)
    except (TypeError, ValueError):
        return
    if delay <= 0:
        return
    delay = min(delay, 60.0)
    try:
        limiter = _rate_limiter
        defer = getattr(limiter, "defer_musicbrainz", None)
        if callable(defer):
            defer(delay)
    except Exception:
        pass


_mb_session_lock = threading.Lock()
_mb_default_session: Any = None


def _musicbrainz_default_session() -> Any:
    """The single-attempt httpx session used when the caller passes none."""
    global _mb_default_session
    if _mb_default_session is None:
        with _mb_session_lock:
            if _mb_default_session is None:
                from api_clients.http_utils import create_retry_client

                _mb_default_session = create_retry_client(
                    retries=0,
                    backoff=0.5,
                    status_forcelist=(429, 500, 502, 503, 504),
                )
    return _mb_default_session


class MusicBrainzHttpClient:
    def __init__(self, http_session: Any = None, enabled: bool = True):
        # ⚠️ THE DEFAULT IS A SINGLE-ATTEMPT SESSION, NOT A RETRYING ONE.
        #
        # MusicBrainz is the only provider that answers an overload with 503,
        # and the circuit breaker below is the correct response to that. The
        # old one-retry session (``timeout_safe_session``) spent a second
        # rate-limited slot on every 503 — at the measured ~50 % 503 rate that
        # was 1.5 request slots per logical lookup, and a transport retry only
        # re-hit the overload before the breaker could react. The retry now
        # lives where the outage is understood: the breaker (escalating 10→300 s
        # and shared across processes), the recent-failure memo, the queue
        # dispatcher's coalescing, and the scan's wait-then-retry of dropped
        # tracks. A caller-supplied session still wins.
        self.session = http_session or _musicbrainz_default_session()
        self.enabled = enabled
        self.base_url = "https://musicbrainz.org/ws/2/"
        self.user_agent = get_user_agent()
        self.headers = {"User-Agent": self.user_agent, "Accept": "application/json"}

    def clear_caches(self) -> None:
        _RECORDING_DETAIL_CACHE.clear()
        _ISRC_LOOKUP_CACHE.clear()
        _RELEASE_DETAIL_CACHE.clear()
        _RELEASE_GROUP_DETAIL_CACHE.clear()
        _RELEASE_BROWSE_CACHE.clear()
        _WORK_DETAIL_CACHE.clear()
        _WORK_RECORDINGS_CACHE.clear()
        _ETAG_CACHE.clear()
        _NOT_FOUND_CACHE.clear()

    def is_available(self) -> bool:
        return not _breaker_open()

    #: Per-ATTEMPT read timeout for one MusicBrainz request.
    #:
    #: ⚠️⚠️ 30s WAS MORE THAN A WHOLE ALBUM'S BUDGET, AND THAT IS WHY SCANS STALLED.
    #:
    #: The MusicBrainz session is single-attempt (see
    #: ``_musicbrainz_default_session``), so one logical call is ONE HTTP
    #: attempt. Before that it was two (a one-retry session), which cost up to
    #: 60s for a single call — and the per-album budget
    #: (``popularity.track_timeout_seconds``, default 30s) applied to the
    #: ``enrich_album`` phase is also 30s. The budget maths that motivated the
    #: proportional timeout was:
    #:
    #:     MusicBrainz call, fully retried : 2 x 30s = 60s
    #:     enrich_album budget            :        30s
    #:
    #: Measured in the reported log: every album consumed its whole budget inside
    #: MusicBrainz timeouts and was then abandoned —
    #:
    #:     [SCAN] section abandoned (timeout) section='enrich_album'
    #:         elapsed_s=120.009 budget_seconds=120.0
    #:
    #: ⚠️⚠️⚠️ AND THEN A FLAT 10s BROKE MUSICBRAINZ ENTIRELY — DO NOT REPEAT THIS.
    #:
    #: Cutting every request to a flat 10s assumed all MusicBrainz calls are alike.
    #: They are not. A release fetch carries up to TWELVE includes
    #: (``_RELEASE_INC_FULL``: recordings + artist-credits + release-groups + media
    #: + labels + work-rels + recording-level-rels + work-level-rels + artist-rels
    #: + genres + isrcs + recording-rels) and
    #: returns a very large payload that MusicBrainz legitimately takes 20-40s to
    #: assemble. At 10s EVERY such fetch timed out on all four attempts, which is
    #: the reported "musicbrainz is no longer connecting at all" — the whole
    #: deployment stopped resolving releases while searches stayed fast.
    #
    # So the timeout is now proportional to the WORK the request asks for: a
    # search (no includes) stays fast, a heavy release fetch gets back the 30s it
    # always needed. ``_timeout_for_params`` computes it. See also the host
    # cooldown, which is the correct mechanism for an OUTAGE — a short timeout is
    # not.
    _LIGHT_TIMEOUT_SECONDS = 10.0
    #: Extra allowance per ``inc=`` include. A release fetch is the expensive
    #: case; each relation/genre/ISRC bundle adds real server-side assembly work.
    _TIMEOUT_PER_INCLUDE_SECONDS = 3.0
    #: Ceiling. ``_RELEASE_INC_FULL`` has 12 includes, so the arithmetic
    #: (10 + 12×3) would allow 46s; the ceiling keeps a release fetch at the 30s
    #: that was known to work before. This is the value that must NOT grow — a
    #: longer per-attempt timeout re-opens the original stall.
    _MAX_TIMEOUT_SECONDS = 30.0

    @classmethod
    def _timeout_for_params(cls, params: dict[str, Any] | None) -> float:
        """Per-attempt timeout sized to the payload this request will build."""
        inc = str((params or {}).get("inc") or "")
        includes = len([part for part in inc.split("+") if part.strip()])
        return min(
            cls._MAX_TIMEOUT_SECONDS,
            cls._LIGHT_TIMEOUT_SECONDS + includes * cls._TIMEOUT_PER_INCLUDE_SECONDS,
        )

    #: How long a payload may be served from the ETag cache WITHOUT asking
    #: MusicBrainz to revalidate it.
    #:
    #: ⚠️⚠️ THE CONDITIONAL-GET LAYER WAS COSTING A THROTTLE SLOT EVERY TIME.
    #:
    #: MusicBrainz honours ``If-None-Match``, so the existing code sends a
    #: revalidation and gets a ~300-byte 304 instead of the whole body. That
    #: saves BANDWIDTH but not the two costs that actually bound a scan:
    #:
    #:   * a request, which must claim the shared 1-req/s slot (4 workers +
    #:     queue worker share one budget = 3,600 requests/hour ceiling), and
    #:   * a network round trip that can sit through ``read_timeout``.
    #:
    #: A release group's tracklist does not change minute to minute, and a scan
    #: re-reads the same release many times (the album type search, the release
    #: fetch, the comparison, the missing-track pass all resolve the same MBIDs).
    #: Revalidating each of those spends slots to be told "unchanged".
    #:
    #: Inside this window the cached payload is returned with NO request and NO
    #: throttle. Outside it, the old revalidate-and-refresh behaviour resumes, so
    #: a genuinely edited release is still picked up on the next pass.
    #:
    #: One hour is chosen against the scan cadence: a periodic scan runs every few
    #: hours, so this collapses the repeat lookups WITHIN one run (the expensive
    #: part) without ever hiding a change across runs.
    _ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS = 3600.0
    #: How long a confirmed 404 is remembered without a request.
    _NOT_FOUND_TTL_SECONDS = 6 * 3600.0

    def get(self, endpoint: str, *, params: dict[str, Any] | None = None,
            timeout: float | None = None) -> dict[str, Any]:
        """Queue a MusicBrainz GET through the cross-process priority queue.

        Falls back to a direct request when the queue table has not been
        migrated or queueing is disabled (``MUSICBRAINZ_REQUEST_QUEUE=0``).
        Every logical lookup is traced in ``musicbrainz.log`` with its caller,
        section context and outcome.
        """
        lookup_id = uuid.uuid4().hex
        lookup_started = time.monotonic()
        priority = int(current_priority())
        if priority == PRIORITY_WEBUI:
            _publish_foreground_request_lease()
        params = dict(params or {})
        params.setdefault("fmt", "json")
        queue_module = None
        if self.enabled:
            try:
                from services.enrichment import musicbrainz_request_dispatcher as _mq

                if _mq.queue_available():
                    queue_module = _mq
            except Exception as exc:
                logger.debug(
                    "MusicBrainz request queue unavailable; using direct call",
                    endpoint=endpoint,
                    error=str(exc),
                )
        _log_lookup_requested(
            request_id=lookup_id,
            mode="queue" if queue_module is not None else "direct",
            endpoint=endpoint,
            params=params,
            priority=priority,
            caller=_lookup_caller(),
        )
        if self.enabled:
            try:
                _cache_keys = _lookup_cache_keys(endpoint, params)
                _not_found_at = None
                for _cache_key in _cache_keys:
                    _not_found_at = _NOT_FOUND_CACHE.get(_cache_key)
                    if _not_found_at is not None:
                        break
                if _not_found_at is not None:
                    _not_found_age = time.monotonic() - float(_not_found_at or 0.0)
                    if _not_found_age < self._NOT_FOUND_TTL_SECONDS:
                        log_musicbrainz_lookup_outcome(
                            request_id=lookup_id,
                            outcome="cache_not_found",
                            endpoint=endpoint,
                            params=params,
                            priority=priority,
                            started=lookup_started,
                            status_code=404,
                            result_count=0,
                        )
                        return {}
                _cache_entry = None
                for _cache_key in _cache_keys:
                    _cache_entry = _ETAG_CACHE.get(_cache_key)
                    if _cache_entry is not None:
                        break
                if isinstance(_cache_entry, (list, tuple)) and len(_cache_entry) >= 3:
                    _cached_at = float(_cache_entry[2] or 0.0)
                    _age = time.monotonic() - _cached_at
                    _breaker_was_open = _breaker_open()
                    _foreground = priority == PRIORITY_WEBUI
                    if (
                        _cached_at
                        and _age < self._ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS
                        and not (_breaker_was_open and _foreground)
                    ):
                        _payload = (
                            _cache_entry[1]
                            if isinstance(_cache_entry[1], dict)
                            else {}
                        )
                        log_musicbrainz_lookup_outcome(
                            request_id=lookup_id,
                            outcome=(
                                "cache_breaker" if _breaker_was_open else "cache"
                            ),
                            endpoint=endpoint,
                            params=params,
                            priority=priority,
                            started=lookup_started,
                            result_count=_lookup_result_count(_payload),
                        )
                        return _payload
            except Exception:
                pass
        # ⭐ A BACKGROUND LOOKUP FOR AN ENTITY THAT JUST FAILED WHILE THE BREAKER
        # IS OPEN IS DROPPED IMMEDIATELY (recorded as a circuit drop so the scan
        # retries it after waiting). The breaker being OPEN is the gate: when it
        # closes the memo is ignored and the retry reaches MusicBrainz.
        if priority > PRIORITY_WEBUI:
            try:
                if _breaker_open() and _recent_failure_seen(endpoint, params):
                    _record_circuit_drop()
                    log_musicbrainz_lookup_outcome(
                        request_id=lookup_id,
                        outcome="dropped_recent_failure",
                        endpoint=endpoint,
                        params=params,
                        priority=priority,
                        started=lookup_started,
                    )
                    return {}
            except Exception:
                pass
        if queue_module is not None:
            try:
                return queue_module.submit_and_wait(
                    self, endpoint, params=params, timeout=timeout,
                    request_id=lookup_id,
                )
            except Exception as exc:
                logger.debug(
                    "MusicBrainz request queue unavailable; using direct call",
                    endpoint=endpoint,
                    error=str(exc),
                )
        try:
            with musicbrainz_lookup_id_scope(lookup_id):
                return self._get_direct(endpoint, params=params, timeout=timeout)
        except BaseException as exc:
            outcome = (
                "cancelled"
                if "cancel" in type(exc).__name__.lower()
                else "failed"
            )
            log_musicbrainz_lookup_outcome(
                request_id=lookup_id,
                outcome=outcome,
                endpoint=endpoint,
                params=params,
                priority=priority,
                started=lookup_started,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise

    def _get_direct(self, endpoint: str, *, params: dict[str, Any] | None = None,
                    timeout: float | None = None) -> dict[str, Any]:
        global _CIRCUIT_OPEN_UNTIL, _HTTP_FAILURES

        from services.scan_work_cancel import check_cancelled, wait_unless_cancelled

        check_cancelled()
        lookup_started = time.monotonic()
        lookup_id = _current_musicbrainz_lookup_id() or "-"
        lookup_caller = "" if _lookup_queue_dispatched() else _lookup_caller()

        def _finish(
            payload: dict[str, Any],
            outcome: str,
            *,
            status_code: int | None = None,
            error: str | None = None,
        ) -> dict[str, Any]:
            _LAST_LOOKUP_OUTCOME.set({
                "outcome": outcome,
                "status_code": status_code,
                "error": error,
            })
            log_musicbrainz_lookup_outcome(
                request_id=lookup_id,
                outcome=outcome,
                endpoint=endpoint,
                params=params,
                priority=int(current_priority()),
                started=lookup_started,
                status_code=status_code,
                result_count=_lookup_result_count(payload),
                error=error,
                caller=lookup_caller,
            )
            if outcome in _RECENT_FAILURE_OUTCOMES:
                _mark_recent_failure(endpoint, params)
            return payload

        if not self.enabled:
            return _finish({}, "disabled")

        # ⚠️ SIZE THE TIMEOUT TO THE REQUEST. ``params`` is not available as a
        # keyword here, so the caller-supplied ``timeout`` still wins — but when
        # none is given, the include count decides. A flat 10s timed out every
        # heavy release fetch (reported as "musicbrainz is no longer connecting").
        if timeout is None:
            timeout = self._timeout_for_params(params)

        priority = current_priority()
        foreground = priority == PRIORITY_WEBUI
        _breaker_was_open = _breaker_open()
        if _breaker_was_open:
            # A payload confirmed recently is still valid — serve it rather than
            # delaying a background request whose answer we already hold. A
            # foreground page/search action probes through the open breaker
            # instead, so a healthy provider immediately clears the shared
            # deadline and the user sees current results rather than a stale
            # cache-only banner.
            _cache_entry = _ETAG_CACHE.get(_etag_cache_key(endpoint, params or {}))
            if isinstance(_cache_entry, list) and len(_cache_entry) == 3:
                _cache_age = time.monotonic() - float(_cache_entry[2] or 0.0)
                if (
                    _cache_age < self._ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS
                    and not foreground
                ):
                    logger.debug(
                        "MusicBrainz served from cache while the breaker is open",
                        endpoint=endpoint,
                    )
                    _cached_payload = _cache_entry[1]
                    return _finish(
                        _cached_payload if isinstance(_cached_payload, dict) else {},
                        "cache_breaker",
                    )
            if foreground:
                # Foreground page work probes through a breaker opened by
                # background traffic; a success closes it, and background tasks
                # are delayed (not dropped) by _scheduled_turn.
                logger.debug(
                    "Foreground MusicBrainz request probing through open breaker",
                    endpoint=endpoint,
                )
            else:
                logger.debug(
                    "MusicBrainz request delayed until breaker closes",
                    endpoint=endpoint,
                    priority=priority,
                )

        url = f"{self.base_url}{endpoint.lstrip('/')}"
        query_params = dict(params or {})
        query_params.setdefault("fmt", "json")

        # ⭐ SERVE A RECENTLY-CONFIRMED PAYLOAD WITHOUT A REQUEST.
        #
        # The conditional-GET layer below saves bandwidth but NOT the two costs
        # that bound a scan: the shared 1-req/s throttle slot and the round trip
        # (which can sit through ``read_timeout``). A scan re-reads the same
        # release many times — the album-type search, the release fetch, the
        # comparison and the missing-track pass all resolve the same MBIDs — so
        # every one of those was spending a slot to be told "unchanged".
        #
        # Inside ``_ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS`` the payload is
        # returned immediately. Outside it the original revalidate-and-refresh
        # path runs, so a genuinely edited release is still picked up.
        _etag_key = _etag_cache_key(endpoint, query_params)
        _cached_entry = _ETAG_CACHE.get(_etag_key)
        if isinstance(_cached_entry, list) and len(_cached_entry) == 3:
            _cached_at = float(_cached_entry[2] or 0.0)
            if (
                _cached_at
                and (time.monotonic() - _cached_at)
                < self._ETAG_SERVE_WITHOUT_REVALIDATING_SECONDS
                and not (_breaker_was_open and foreground)
            ):
                logger.debug(
                    "MusicBrainz served from cache without revalidating",
                    endpoint=endpoint,
                )
                _reset_transport_failures()
                _fresh_payload = _cached_entry[1]
                return _finish(
                    _fresh_payload if isinstance(_fresh_payload, dict) else {},
                    "cache",
                )

        _queue_dispatched = False
        try:
            from services.enrichment.musicbrainz_request_dispatcher import (
                is_queue_dispatched as _is_queue_dispatched,
            )

            _queue_dispatched = bool(_is_queue_dispatched())
        except Exception:
            _queue_dispatched = False
        if _queue_dispatched and not foreground and _breaker_open():
            # ⚠️ A CLAIMED QUEUE REQUEST MUST NOT WAIT OUT THE BREAKER.
            #
            # The queue claim is the deployment-wide single execution slot
            # (``claim_request`` allows only one 'running' row globally). A
            # claimed background request that goes to sleep inside
            # ``_scheduled_turn`` waiting for the breaker holds that slot for
            # the whole outage, starving every other queued request — the
            # reported 40+ minute stalls (``compare.direct_release_get`` and
            # the scan's release fetch both waited behind one claimed row).
            # Release the slot with the same dropped-payload contract a 5xx
            # uses; the caller's retry/breaker handling owns the outage, and
            # ``process_next_request`` will not claim background rows again
            # until the breaker is closed.
            logger.debug(
                "MusicBrainz request deferred after queue claim — breaker open",
                endpoint=endpoint,
                priority=priority,
            )
            if lookup_id and lookup_id != "-":
                # The dispatcher puts this row back to pending; it WILL be
                # answered once the breaker closes, so it is not a dropped
                # provider answer and must not trip the drop-counter contract.
                _finish({}, "queue_deferred_breaker")
                raise MusicBrainzQueueDeferred(
                    "circuit breaker opened before the queued request ran"
                )
            _record_circuit_drop()
            return _finish({}, "dropped_breaker")

        # Conditional-GET (audit G7): revalidate an identical request with
        # If-None-Match instead of re-downloading the body. The cache entry is a
        # 3-tuple [etag, payload, cached_at]; a legacy 2-tuple is still accepted
        # so an entry written before the timestamp existed keeps working.
        _req_headers = self.headers
        if (
            isinstance(_cached_entry, (list, tuple))
            and len(_cached_entry) >= 2
            and str(_cached_entry[0] or "").strip()
        ):
            _req_headers = {**self.headers, "If-None-Match": str(_cached_entry[0])}

        max_retries = 3
        for attempt in range(max_retries):
            check_cancelled()
            try:
                # A queue-dispatched request already owns the single global
                # execution slot, so the shared priority turn/breaker wait is
                # skipped there (see the drop check above). Non-queued callers
                # keep the turnstile + breaker delay unchanged.
                _turn = (
                    nullcontext()
                    if _queue_dispatched
                    else _scheduled_turn(foreground, priority)
                )
                with _turn:
                    _strict_throttle()
                    check_cancelled()
                    response = self.session.get(
                        url,
                        params=query_params,
                        headers=_req_headers,
                        timeout=timeout,
                    )
                    check_cancelled()

                # ⭐ A REDIRECT HOP IS A REQUEST TOO.
                #
                # MusicBrainz 301-redirects merged MBIDs and httpx follows them
                # automatically — so the hop reached the wire with NO slot in
                # the shared limiter (two requests inside one second against the
                # 1 req/s budget). The budget is per REQUEST, not per call, so
                # reserve a slot for each hop that was followed.
                _hops = len(getattr(response, "history", None) or ())
                for _ in range(_hops):
                    _strict_throttle()

                # 304 MUST be handled BEFORE raise_for_status(): httpx (0.28+)
                # raises HTTPStatusError for a 3xx "Redirect response '304
                # Not Modified'" even with follow_redirects=True, so the
                # conditional-GET layer below was UNREACHABLE — every
                # revalidation logged "request failed permanently" and
                # returned {} (discarding the cached payload it existed to
                # reuse).
                if response.status_code == 304:
                    if isinstance(_cached_entry, (list, tuple)) and len(_cached_entry) >= 2:
                        logger.debug(
                            "MusicBrainz conditional GET hit (304)",
                            endpoint=endpoint,
                        )
                        _fresh_payload = _cached_entry[1]
                        # ⭐ REFRESH THE TIMESTAMP. A revalidation that comes back
                        # 304 has just CONFIRMED the payload is still current, so
                        # the next lookup should be served straight from cache
                        # rather than paying another throttle slot to re-check.
                        _reset_transport_failures()
                        _close_breaker()
                        if isinstance(_fresh_payload, dict):
                            _ETAG_CACHE.set(
                                _etag_key,
                                [
                                    str(_cached_entry[0] or ""),
                                    _fresh_payload,
                                    time.monotonic(),
                                ],
                            )
                        return _finish(
                            _fresh_payload if isinstance(_fresh_payload, dict) else {},
                            "cache_304",
                            status_code=304,
                        )
                    # A 304 with no cached body is unusable and cannot be
                    # recovered by retrying; return before raise_for_status()
                    # so the log stays honest (a 304 is not a failure).
                    _reset_transport_failures()
                    _close_breaker()
                    logger.debug(
                        "MusicBrainz 304 with no cached body; treating as miss",
                        endpoint=endpoint,
                    )
                    return _finish({}, "empty_304", status_code=304)

                response.raise_for_status()
                if str(response.url.path) != str(httpx.URL(url).path):
                    # Merged entities 301 to their new location; the redirect
                    # is now followed (create_retry_client), but record it so
                    # the stored MBID's obsolescence is visible in the logs.
                    logger.info(
                        "MusicBrainz endpoint redirected (merged MBID)",
                        endpoint=endpoint,
                        resolved_path=str(response.url.path),
                    )
                _reset_transport_failures()
                _close_breaker()
                payload = response.json()
                _etag = str(response.headers.get("etag") or "").strip()
                if _etag and isinstance(payload, dict):
                    # The third element is WHEN this was confirmed, so the
                    # fresh-serve check above can skip the next revalidation.
                    _ETAG_CACHE.set(_etag_key, [_etag, payload, time.monotonic()])
                return _finish(
                    payload if isinstance(payload, dict) else {},
                    "ok",
                    status_code=response.status_code,
                )
                
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429:
                    # Rate limiting is transient overload, not a permanent
                    # client error. Open/cooldown the breaker and record a drop
                    # so callers do not cache an empty answer as truth.
                    _reset_transport_failures()
                    _retry_after_value = None
                    try:
                        from api_clients.http_utils import parse_retry_after

                        _retry_after_value = parse_retry_after(
                            exc.response.headers.get("Retry-After"), default=None
                        )
                    except Exception:
                        _retry_after_value = None
                    with _CIRCUIT_LOCK:
                        _circuit_until, _cooldown, _should_warn, _open_count = (
                            _open_circuit_locked(
                                escalate=not foreground,
                                retry_after=_retry_after_value,
                            )
                        )
                        _circuit_until = _CIRCUIT_OPEN_UNTIL
                    _publish_local_breaker_open(_circuit_until)
                    _defer_musicbrainz_slot(_retry_after_value)
                    _record_circuit_drop()
                    logger.warning(
                        "MusicBrainz rate limited (429). Circuit breaker open.",
                        endpoint=endpoint,
                        cooldown_seconds=_cooldown,
                        open_count=_open_count,
                    )
                    return _finish({}, "http_429", status_code=429)
                if exc.response.status_code in (500, 502, 503, 504):
                    # ⚠️⚠️ DO NOT RETRY HERE.
                    #
                    # The MusicBrainz session is single-attempt, so this is the
                    # first and only attempt for this call; looping here again
                    # multiplied the cost and, worse, each
                    # inner attempt can sit through a ``read_timeout=30s`` — so
                    # ONE call could burn a whole album's budget and still fail:
                    #
                    #     [SCAN] section abandoned (timeout)
                    #         section='enrich_album' budget_seconds=120.0
                    #
                    # A 5xx from MusicBrainz means the server is overloaded. The
                    # answer is to STOP ASKING, which is what the circuit breaker
                    # below does — not to ask again.
                    _reset_transport_failures()
                    _cooldown = 0.0
                    _should_warn = False
                    _open_count = 0
                    _http_failure_count = 0
                    _http_threshold = max(1, int(_HTTP_FAILURE_THRESHOLD))
                    _triggers_breaker = False
                    _circuit_until = _CIRCUIT_OPEN_UNTIL
                    _retry_after_value = None
                    try:
                        from api_clients.http_utils import parse_retry_after

                        _retry_after_value = parse_retry_after(
                            exc.response.headers.get("Retry-After"), default=None
                        )
                    except Exception:
                        _retry_after_value = None
                    with _CIRCUIT_LOCK:
                        _HTTP_FAILURES += 1
                        _http_failure_count = _HTTP_FAILURES
                        _now_mono = time.monotonic()
                        _HTTP_FAILURE_EVENTS[:] = [
                            ts for ts in _HTTP_FAILURE_EVENTS
                            if (_now_mono - ts) <= _HTTP_FAILURE_WINDOW_SECONDS
                        ]
                        _HTTP_FAILURE_EVENTS.append(_now_mono)
                        _window_failure_count = len(_HTTP_FAILURE_EVENTS)
                        _window_threshold = max(
                            2, int(_HTTP_FAILURE_WINDOW_THRESHOLD)
                        )
                        _window_tripped = (
                            _window_failure_count >= _window_threshold
                        )
                        if _http_failure_count >= _http_threshold or _window_tripped:
                            _HTTP_FAILURES = 0
                            _HTTP_FAILURE_EVENTS.clear()
                            _triggers_breaker = True
                            if not (_breaker_was_open and foreground):
                                _circuit_until, _cooldown, _should_warn, _open_count = (
                                    _open_circuit_locked(
                                        escalate=not foreground,
                                        retry_after=_retry_after_value,
                                    )
                                )
                                _circuit_until = _CIRCUIT_OPEN_UNTIL
                    if _triggers_breaker and not (_breaker_was_open and foreground):
                        _publish_local_breaker_open(_circuit_until)
                    elif not (_breaker_was_open and foreground):
                        logger.debug(
                            "MusicBrainz 5xx; circuit breaker not opened yet",
                            endpoint=endpoint,
                            status_code=exc.response.status_code,
                            consecutive=_http_failure_count,
                            window_failures=_window_failure_count,
                            threshold=_http_threshold,
                        )
                    else:
                        # A WebUI probe failing while the breaker is ALREADY
                        # open must not extend/escalate the shared cooldown: a
                        # user search during a background outage would otherwise
                        # turn a 60s breaker into a 300s one.
                        logger.debug(
                            "Foreground probe failed while breaker already open; "
                            "keeping existing cooldown",
                            endpoint=endpoint,
                            status_code=exc.response.status_code,
                        )
                    # ⭐ A 503 WITH ``Retry-After`` IS AN INSTRUCTION TO WAIT —
                    # whether or not the failures also tripped the breaker here.
                    _defer_musicbrainz_slot(_retry_after_value)
                    # The request that got a 5xx did not get an answer. Callers
                    # read the drop counter to avoid stamping a confirmed miss /
                    # cover check for a request the provider never answered.
                    _record_circuit_drop()
                    if _should_warn:
                        logger.warning(
                            "MusicBrainz overloaded (5xx). Circuit breaker open.",
                            endpoint=endpoint,
                            status_code=exc.response.status_code,
                            cooldown_seconds=_cooldown,
                            open_count=_open_count,
                        )
                    elif _triggers_breaker:
                        logger.debug(
                            "MusicBrainz still overloaded; breaker already open",
                            endpoint=endpoint,
                            status_code=exc.response.status_code,
                            cooldown_seconds=_cooldown,
                            open_count=_open_count,
                        )
                    return _finish(
                        {}, "http_5xx", status_code=exc.response.status_code,
                    )
                    
                if exc.response.status_code in (400, 404):
                    _reset_transport_failures()
                    _reset_http_failures()
                    if exc.response.status_code == 404:
                        try:
                            _NOT_FOUND_CACHE.set(_etag_key, time.monotonic())
                        except Exception:
                            pass
                    logger.debug(
                        "MusicBrainz request not found (permanent)",
                        endpoint=endpoint,
                        status_code=exc.response.status_code,
                        error=str(exc),
                    )
                    outcome = (
                        "not_found"
                        if exc.response.status_code == 404
                        else "http_client_error"
                    )
                else:
                    _reset_http_failures()
                    logger.warning(
                        "MusicBrainz request failed permanently",
                        endpoint=endpoint,
                        status_code=exc.response.status_code,
                        error=str(exc),
                    )
                    outcome = "http_error"
                return _finish(
                    {},
                    outcome,
                    status_code=exc.response.status_code,
                    error=str(exc),
                )
            except Exception as exc:
                # ⚠️ DO NOT RETRY A TRANSPORT FAILURE HERE.
                #
                # The MusicBrainz session is single-attempt; looping here used
                # to multiply the attempts: during the reported resolver outage
                # every track paid several DNS lookups, logged a stack of
                # ``[HTTP-TRACE]`` lines, and burned the scan budget with no
                # extra chance of success. Hand the failure to the caller /
                # per-host cooldown instead of re-running the whole retry stack.
                if isinstance(exc, httpx.TransportError):
                    logger.warning(
                        "MusicBrainz request failed after transport retries",
                        endpoint=endpoint,
                        error=str(exc),
                    )
                    if foreground and _breaker_was_open:
                        # A user search must not keep extending/escalating an
                        # already-open background breaker into a long hold.
                        logger.debug(
                            "Foreground transport failure while breaker already open; "
                            "keeping existing cooldown",
                            endpoint=endpoint,
                            error=str(exc),
                        )
                        return _finish({}, "transport_error", error=str(exc))
                    # ⚠️ REPEATED TIMEOUTS, NOT ONE. A single heavy release
                    # fetch timing out is normal; opening on it blocked every
                    # search/match for 60s. A run of transport failures is the
                    # overload signal.
                    if _record_transport_failure(endpoint, exc, foreground=foreground):
                        _record_circuit_drop()
                        logger.debug(
                            "MusicBrainz timeout opened circuit breaker",
                            endpoint=endpoint,
                            threshold=_TRANSPORT_FAILURE_THRESHOLD,
                            error=str(exc),
                        )
                    return _finish({}, "transport_error", error=str(exc))
                if attempt < max_retries - 1:
                    wait_unless_cancelled(2 ** (attempt + 1))
                    continue
                logger.warning("MusicBrainz request failed permanently after retries", endpoint=endpoint, error=str(exc))
                return _finish({}, "error", error=str(exc))
        return _finish({}, "empty")

    def search_release_groups(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        payload = self.get("release-group/", params={"query": query, "fmt": "json", "limit": max(1, min(limit, 100))})
        return payload.get("release-groups", []) if isinstance(payload.get("release-groups"), list) else []

    def search_releases(self, query: str, limit: int = 10, inc: str = "") -> list[dict[str, Any]]:
        params = {"query": query, "fmt": "json", "limit": max(1, min(limit, 100))}
        if inc:
            params["inc"] = inc
        payload = self.get("release/", params=params)
        return payload.get("releases", []) if isinstance(payload.get("releases"), list) else []

    def search_recordings(self, query: str, limit: int = 10, inc: str = "") -> list[dict[str, Any]]:
        params = {"query": query, "fmt": "json", "limit": max(1, min(limit, 100))}
        if inc:
            params["inc"] = inc
        payload = self.get("recording/", params=params)
        return payload.get("recordings", []) if isinstance(payload.get("recordings"), list) else []

    def search_artists(self, query: str, limit: int = 10, inc: str = "") -> list[dict[str, Any]]:
        params = {"query": query, "fmt": "json", "limit": max(1, min(limit, 100))}
        if inc:
            params["inc"] = inc
        payload = self.get("artist/", params=params)
        return payload.get("artists", []) if isinstance(payload.get("artists"), list) else []

    def get_artist_country(self, artist: str) -> str:
        if not self.enabled or not artist:
            return ""
        try:
            results = self.search_artists(
                f'artist:"{escape_lucene_special_chars(artist)}"',
                limit=1,
                inc="area",
            )
            if not results:
                return ""
            data = results[0]
            return (
                (data.get("area") or {}).get("name")
                or (data.get("begin-area") or {}).get("name")
                or ""
            )
        except Exception:
            return ""

    def get_release(self, release_mbid: str, inc: str | None = None, timeout: float | None = None) -> dict[str, Any]:
        """One release, fetched ONCE per process for every covered include.

        Mirrors ``get_recording``: any ``inc`` whose tokens all lie inside
        ``_RELEASE_INC_FULL`` is answered from a single canonical fetch. Callers
        that use different include sets for the same release used to each pay a
        separate rate-limited request; the tracklist, the album batch, the
        missing-track pass and the proposal builder now share one.

        An EMPTY ``inc`` is not folded: ``resolve_release_id`` uses it purely as an
        existence check and must not download the full payload to answer it.
        """
        if not _is_valid_mbid(release_mbid):
            return {}

        requested = _RELEASE_INC_FULL if inc is None else str(inc or "")
        tokens = {t for t in requested.split("+") if t}
        actual_inc = (
            _RELEASE_INC_FULL if tokens and tokens <= _RELEASE_INC_TOKENS else requested
        )
        cache_key = f"{release_mbid}::{actual_inc}"

        cached = _RELEASE_DETAIL_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit(f"release/{release_mbid}")
            return cached

        params = {"fmt": "json"}
        if actual_inc:
            params["inc"] = actual_inc
            
        data = self.get(f"release/{release_mbid}", params=params, timeout=timeout)
        if data:
            _RELEASE_DETAIL_CACHE.set(cache_key, data)
        return data

    def get_release_group(self, release_group_mbid: str, inc: str = "", timeout: float | None = None) -> dict[str, Any]:
        """One release group, cached per include set.

        The track stage asks for ``genres+tags`` once per release group with no
        client-level cache behind it, so a genre pass paid one request per group
        every scan. The ETag layer would revalidate; this avoids the request.
        """
        if not _is_valid_mbid(release_group_mbid):
            return {}
        actual_inc = str(inc or "")
        cache_key = f"{release_group_mbid}::{actual_inc}"
        cached = _RELEASE_GROUP_DETAIL_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit(f"release-group/{release_group_mbid}")
            return cached
        params: dict[str, Any] = {"fmt": "json"}
        if actual_inc:
            params["inc"] = actual_inc
        data = self.get(f"release-group/{release_group_mbid}", params=params, timeout=timeout)
        if data:
            _RELEASE_GROUP_DETAIL_CACHE.set(cache_key, data)
        return data

    def get_recording(self, recording_mbid: str, inc: str | None = None, timeout: float | None = None) -> dict[str, Any]:
        """One recording, fetched ONCE per process for every covered include.

        Any ``inc`` whose parts all lie inside ``_RECORDING_INC_SUPERSET`` is
        answered from a single superset fetch cached under the MBID — callers
        asking for "work-rels+recording-rels+…" and "artist-credits+…+genres"
        used to each cost their own rate-limited request for the same
        recording. An ``inc`` outside the superset is fetched as asked.
        """
        if not _is_valid_mbid(recording_mbid):
            return {}
        requested = _RECORDING_INC_SUPERSET if inc is None else str(inc or "")
        tokens = {t for t in requested.split("+") if t}
        actual_inc = (
            _RECORDING_INC_SUPERSET if tokens <= _RECORDING_INC_TOKENS else requested
        )
        cache_key = f"{recording_mbid}::{actual_inc}"
        cached = _RECORDING_DETAIL_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit(f"recording/{recording_mbid}")
            return cached
        params = {"fmt": "json"}
        if actual_inc:
            params["inc"] = actual_inc
        data = self.get(f"recording/{recording_mbid}", params=params, timeout=timeout)
        if data:
            _RECORDING_DETAIL_CACHE.set(cache_key, data)
        return data

    def get_recording_exact(
        self,
        recording_mbid: str,
        inc: str = "",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """One recording with ONLY the requested includes (no superset fold).

        The cover detector checks many candidate recordings of one work and
        only needs ``artist-credits+releases+work-rels`` for them. Folding that
        onto the full superset (genres, tags, isrcs, artist-rels, ...) made
        every candidate fetch a heavy MusicBrainz request, which dominated the
        album pass and frequently timed out. This path keeps the same cache but
        sends the narrow include set.
        """
        if not _is_valid_mbid(recording_mbid):
            return {}
        actual_inc = str(inc or "")
        cache_key = f"{recording_mbid}::{actual_inc}::exact"
        cached = _RECORDING_DETAIL_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit(f"recording/{recording_mbid}")
            return cached
        params = {"fmt": "json"}
        if actual_inc:
            params["inc"] = actual_inc
        data = self.get(f"recording/{recording_mbid}", params=params, timeout=timeout)
        if data:
            _RECORDING_DETAIL_CACHE.set(cache_key, data)
        return data

    def get_work(self, work_mbid: str, inc: str = _WORK_INC_DEFAULT, timeout: float | None = None) -> dict[str, Any]:
        """One work (song), cached. Used for writer credits.

        Did not exist on this client, so the cover detector's writer fallback
        (``self.mb.get_work``) raised AttributeError and silently did nothing.
        """
        if not _is_valid_mbid(work_mbid):
            return {}
        requested = inc if inc is not None else _WORK_INC_DEFAULT
        tokens = {t for t in requested.split("+") if t}
        actual_inc = (
            _WORK_INC_FULL if tokens and tokens <= _WORK_INC_TOKENS else requested
        )
        cache_key = f"{work_mbid}::{actual_inc}"
        cached = _WORK_DETAIL_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit(f"work/{work_mbid}")
            return cached
        params = {"fmt": "json"}
        if actual_inc:
            params["inc"] = actual_inc
        data = self.get(f"work/{work_mbid}", params=params, timeout=timeout)
        if data:
            _WORK_DETAIL_CACHE.set(cache_key, data)
        return data

    def get_recordings_bulk(
        self,
        recording_mbids: list[str],
        inc: str = "",
        timeout: float | None = None,
        *,
        release_mbid: str | None = None,
    ) -> dict[str, Any]:
        """Many recordings in (usually) TWO requests, WITH their relations.

        1. One search (``rid:(… OR …)``) for titles, credits and releases.
        2. ⭐ One RELEASE lookup with recording- and work-level relations,
           merged into each matching recording.

        Step 2 is new. A search result carries NO relations, so the album
        batch never had a work id, a "cover recording of" marker or a writer
        — the cover detector's work step (one request, settles a track
        outright) had nothing to use, and every track fell through to
        per-recording fetches at ~1.2 s each. The release is ``release_mbid``
        when the caller knows it, otherwise the release most of the found
        recordings appear on. When step 2 fails, step 1's results are
        returned exactly as before.
        """
        valid_ids = [m for m in recording_mbids if _is_valid_mbid(m)]
        if not valid_ids:
            return {}
        mbid_string = " OR ".join(valid_ids)
        params = {
            "fmt": "json",
            "query": f"rid:({mbid_string})",
            "limit": min(100, len(valid_ids)),
        }
        if inc:
            params["inc"] = inc
        data = self.get("recording/", params=params, timeout=timeout)
        recordings = [r for r in (data.get("recordings", []) if data else []) if isinstance(r, dict)]

        try:
            target_release = str(release_mbid or "").strip() or self._dominant_release(recordings)
            if target_release:
                relations = self._release_recording_relations(target_release, timeout=timeout)
                if relations:
                    merged = 0
                    for rec in recordings:
                        rels = relations.get(str(rec.get("id") or ""))
                        if rels and not rec.get("relations"):
                            rec["relations"] = rels
                            merged += 1
                    logger.debug(
                        "MusicBrainz bulk relations merged from release",
                        release_mbid=target_release,
                        merged=merged,
                        recordings=len(recordings),
                    )
        except Exception as exc:
            logger.debug("MusicBrainz bulk relation merge failed", error=str(exc))

        return {"recordings": recordings}

    @staticmethod
    def _dominant_release(recordings: list[dict[str, Any]]) -> str:
        """The release that the most of these recordings appear on."""
        counts: dict[str, int] = {}
        for rec in recordings or []:
            seen: set[str] = set()
            for rel in rec.get("releases") or []:
                rid = str((rel or {}).get("id") or "").strip()
                if rid and rid not in seen:
                    seen.add(rid)
                    counts[rid] = counts.get(rid, 0) + 1
        if not counts:
            return ""
        # Most recordings first, then the id for a stable choice.
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]

    def _release_recording_relations(
        self, release_mbid: str, timeout: float | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """``{recording_id: relations}`` for every track of one release."""
        release = self.get_release(release_mbid, inc=_RELEASE_RELATIONS_INC, timeout=timeout)
        out: dict[str, list[dict[str, Any]]] = {}
        for medium in (release or {}).get("media") or []:
            for track in (medium or {}).get("tracks") or []:
                rec = (track or {}).get("recording") or {}
                rid = str(rec.get("id") or "").strip()
                rels = rec.get("relations")
                if rid and isinstance(rels, list) and rels:
                    out[rid] = rels
        return out

    def get_artist(self, artist_mbid: str, inc: str = "", timeout: float | None = None) -> dict[str, Any]:
        if not _is_valid_mbid(artist_mbid):
            return {}
        params = {"fmt": "json"}
        if inc:
            params["inc"] = inc
        return self.get(f"artist/{artist_mbid}", params=params, timeout=timeout)

    def get_artist_members(self, artist_mbid: str, timeout: float | None = None) -> list[dict[str, Any]]:
        if not self.enabled or not artist_mbid:
            return []
        try:
            data = self.get_artist(artist_mbid, inc="artist-rels", timeout=timeout)
            relations = data.get("relations", [])
            members = []
            allowed_types = {"member of band", "member", "has member", "founder", "co-founder"}
            for rel in relations:
                rtype = rel.get("type", "").lower()
                if rtype not in allowed_types:
                    continue
                target = rel.get("artist", {})
                if not target or not target.get("name"):
                    continue
                members.append({
                    "name": target.get("name"),
                    "relation_type": rtype,
                    "begin": rel.get("begin", ""),
                    "end": rel.get("end", ""),
                    "ended": rel.get("ended", False),
                    "attributes": rel.get("attributes", []),
                })
            return members
        except Exception:
            return []

    def browse_releases_for_group(self, release_group_mbid: str, inc: str = "media", limit: int = 50) -> list[dict[str, Any]]:
        """One page of a group's releases, cached.

        ⭐ THIS HAD NO CACHE AT ALL, AND TWO CALLERS BYPASSED THE SERVICE ONE.

        ``resolve_release_id`` and ``get_release_group_releases`` call this
        directly, so the per-album edition check browsed the same release group
        two or three times per scan (and again on the next scan).
        """
        if not release_group_mbid:
            return []
        cache_key = f"{release_group_mbid}::{inc}::{int(limit)}"
        cached = _RELEASE_BROWSE_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit("release")
            return cached
        payload = self.get("release", params={"fmt": "json", "release-group": release_group_mbid, "inc": inc, "limit": limit})
        releases = payload.get("releases", []) if isinstance(payload.get("releases"), list) else []
        if releases:
            _RELEASE_BROWSE_CACHE.set(cache_key, releases)
        return releases

    def browse_work_recordings(
        self,
        work_mbid: str,
        inc: str = "artist-credits",
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """One page of a work's recordings, cached per page.

        ``offset`` pages past the first 100: a famous song has hundreds of
        recordings in no fixed order, so the original is often not on page 1.

        ⚠️ If the request comes back EMPTY with an include other than
        ``artist-credits``, it is retried once with ``artist-credits`` only.
        A browse that rejects one include (HTTP 400) returns nothing at all,
        which made the cover detector's whole work-recording path silently
        find nothing ("pages=1 | result=none" on songs with hundreds of
        recordings). Recordings carry ``first-release-date`` either way.
        """
        if not self.enabled or not work_mbid:
            return []
        offset = max(0, int(offset or 0))
        page = min(limit, 100)
        cache_key = f"{work_mbid}::{inc}::{page}::{offset}"
        cached = _WORK_RECORDINGS_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit("recording")
            return cached

        def _fetch(include: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            params: dict[str, Any] = {"fmt": "json", "work": work_mbid, "limit": page}
            if offset:
                params["offset"] = offset
            if include:
                params["inc"] = include
            payload = self.get("recording", params=params)
            recs = payload.get("recordings", []) if isinstance(payload.get("recordings"), list) else []
            return payload, recs

        payload, recordings = _fetch(inc)
        if not recordings and inc and inc != "artist-credits":
            logger.debug(
                "MusicBrainz work browse returned nothing — retrying with artist-credits only",
                work_mbid=work_mbid,
                inc=inc,
                offset=offset,
            )
            payload, recordings = _fetch("artist-credits")
        # Only a real answer is cached; an empty one may be a failed request.
        if payload and recordings:
            _WORK_RECORDINGS_CACHE.set(cache_key, recordings)
        return recordings

    def browse_artist_releases(self, artist_mbid: str, inc: str = "", limit: int = 25, offset: int = 0) -> dict[str, Any]:
        params = {"fmt": "json", "artist": artist_mbid, "limit": min(limit, 100), "offset": offset}
        if inc:
            params["inc"] = inc
        payload = self.get("release", params=params)
        return {
            "releases": payload.get("releases", []) or [],
            "release_count": payload.get("release-count", 0) or 0,
            "release_offset": payload.get("release-offset", offset) or offset,
        }

    def browse_artist_release_groups(self, artist_mbid: str, inc: str = "", limit: int = 25, offset: int = 0) -> dict[str, Any]:
        params = {"fmt": "json", "artist": artist_mbid, "limit": min(limit, 100), "offset": offset}
        if inc:
            params["inc"] = inc
        payload = self.get("release-group", params=params)
        return {
            "release_groups": payload.get("release-groups", []) or [],
            "release_group_count": payload.get("release-group-count", 0) or 0,
            "release_group_offset": payload.get("release-group-offset", offset) or offset,
        }

    def lookup_by_isrc(self, isrc: str, inc: str = "") -> list[dict[str, Any]]:
        if not isrc:
            return []
            
        clean_isrc = str(isrc).strip().strip("{}[]").upper()
        if not clean_isrc:
            return []

        actual_inc = str(inc or _ISRC_INC_SUPERSET)
        cache_key = f"{clean_isrc}::{actual_inc}"
        cached = _ISRC_LOOKUP_CACHE.get(cache_key)
        if cached is not None:
            _record_detail_cache_hit(f"isrc/{clean_isrc}")
            return cached

        params = {"fmt": "json", "inc": actual_inc}

        clear_last_lookup_outcome()
        payload = self.get(f"isrc/{clean_isrc}", params=params)
        outcome = str(last_lookup_outcome().get("outcome") or "")
        recordings = payload.get("recordings", []) if isinstance(payload.get("recordings"), list) else []

        # Only a real answer may be cached. 5xx/429/breaker/transport drops
        # return {} and must be retried on the next call instead of turning a
        # provider outage into a permanent "this ISRC has no recordings".
        if outcome in {"ok", "cache_304", "not_found", "empty_304"}:
            _ISRC_LOOKUP_CACHE.set(cache_key, recordings)
        return recordings

    def search_recordings_with_genres(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        return self.search_recordings(query, limit=limit, inc="genres")
