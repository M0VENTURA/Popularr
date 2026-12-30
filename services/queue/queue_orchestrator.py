"""Queue orchestration service.

Background-processing orchestration layer for the download queue.

Responsibilities:
    - Find queue items ready for processing.
    - Claim items safely (avoids double-processing).
    - Delegate to downloads/queue services.
    - Run lightweight periodic maintenance hooks.
    - Return consistent service-style responses.

Fairness (why this changed)
---------------------------
The ready list used to include 'queued' rows still waiting on their retry
time, ordered oldest first, and the batch was cut to the free in-flight slots
BEFORE any claim. Every slot went to old rows the claim then refused (409,
counted as "failed"), so newer items never started and the old ones were
retried the moment their wait ended. Now:

* the repository returns only claimable rows, OLDEST DUE FIRST — ordering by
  fewest attempts first starved every backed-off/pending_release row behind an
  endless stream of freshly added ones (older tracks never retried while only
  new ones downloaded);
* a refused claim is a SKIP that uses no slot, and the batch keeps going
  until the free slots are filled with items that actually START;
* an item is marked failed here only when the processor left it in the claim
  status, so attempts are not counted twice.
"""

from __future__ import annotations

import importlib
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional

import structlog

from db.repositories import queue as queue_repository
from helpers.normalization_service import normalise_result
from helpers.response_helpers import _fail, _ok
from services.queue.queue_config import _SLSKD_INTER_ITEM_DELAY_SECONDS

logger = structlog.get_logger(__name__)

MAX_IN_FLIGHT = 15


# =============================================================================
# TYPES
# =============================================================================

ProcessorFunc = Callable[[dict[str, Any]], Any]
MaintenanceFunc = Callable[[], Any]


@dataclass(frozen=True)
class ProcessorCandidate:
    module: str
    function: str


@dataclass(frozen=True)
class MaintenanceCandidate:
    module: str
    function: str


# =============================================================================
# CONFIG
# =============================================================================

CLAIM_STATUS = "searching"

DO_NOT_PROCESS_STATUSES = {
    "completed",
    "imported",
    "deleted",
    "failed",
    "unmatched",
    "in_collection",
    "matched",
}

PROCESSOR_CANDIDATES: tuple[ProcessorCandidate, ...] = (
    ProcessorCandidate(
        "services.downloads.download_processing_service",
        "process_queue_item",
    ),
    ProcessorCandidate(
        "services.downloads.download_processing_service",
        "process_download_queue_item",
    ),
    ProcessorCandidate(
        "services.queue.queue_processing_worker_service",
        "process_queue_item",
    ),
)

MAINTENANCE_CANDIDATES: tuple[MaintenanceCandidate, ...] = (
    MaintenanceCandidate(
        "services.downloads.download_retry_service",
        "retry_due_items",
    ),
    MaintenanceCandidate(
        "services.downloads.download_scan_service",
        "check_completed_downloads",
    ),
    # The reaper must see the row while it is still 'downloading' — it records
    # the rejected (peer, file) candidate and the no-progress reason on that row
    # before failing it. Running it after ``cleanup_stuck_items`` meant the blind
    # reset had already hidden the owning row, so the same dead peer could be
    # selected again on the retry search.
    MaintenanceCandidate(
        "services.downloads.slskd_reaper_service",
        "reap_stalled_transfers",
    ),
    # ⚠️ BEFORE ``cleanup_stale_downloads``, not after.
    #
    # That hook walks the downloads tree and reads every audio file's tags; the
    # report measured a 44s average and a 12-minute peak, and a hook that times
    # out is skipped for 600s (``_MAINTENANCE_HOOK_RETRY_SECONDS``). Running the
    # cheap DB-only stuck sweep after it meant a slow filesystem could postpone
    # the very job that clears stuck queue items — the reported "nine queue items
    # have been downloading with no further progress for about 3 days".
    MaintenanceCandidate(
        "services.queue.queue_cleanup_service",
        "cleanup_stuck_items",
    ),
    # Queue rows whose track already landed on the target album should settle
    # immediately instead of waiting for their next weekly retry/backoff slot.
    MaintenanceCandidate(
        "services.downloads.library_copy_service",
        "reconcile_queue_items_in_target_album",
    ),
    MaintenanceCandidate(
        "services.downloads.cleanup_engine_service",
        "cleanup_stale_downloads",
    ),
    # Adds landed tracks to the playlist they were queued for ("Download Missing"
    # stores metadata.playlist_target). Runs here — OUTSIDE the Navidrome import —
    # because a playlist write is deferred while an import runs.
    MaintenanceCandidate(
        "services.playlists.playlist_pending_additions_service",
        "apply_pending_playlist_additions",
    ),
)

#: Substrings that identify a DATABASE outage (the log shows DNS failures for
#: ``popularr-postgres``, "shutting down", "recovery mode" and "not yet
#: accepting connections"). Used to skip the rest of a cycle instead of
#: running every hook into the same error.
_DB_OUTAGE_MARKERS: tuple[str, ...] = (
    "operationalerror",
    "database unavailable",
    "could not translate host name",
    "connection refused",
    "the database system is",
    "server closed the connection",
    "timeout expired",
    "could not connect",
    "connection to server",
)

#: A maintenance hook that blocks for ever would hold the cross-process queue
#: cycle lock for ever, starving the standalone worker. The hooks are
#: best-effort by contract, so a timeout skips the hook and lets the batch run.
_MAINTENANCE_HOOK_TIMEOUT_SECONDS = float(
    os.getenv("QUEUE_MAINTENANCE_HOOK_TIMEOUT_SECONDS", "120")
)

#: A hook that timed out is not re-run for this long. Without it, a hook that
#: hangs for ever would leak one thread on EVERY cycle.
_MAINTENANCE_HOOK_RETRY_SECONDS = float(
    os.getenv("QUEUE_MAINTENANCE_HOOK_RETRY_SECONDS", "600")
)
_STUCK_MAINTENANCE_HOOKS: dict[str, float] = {}

#: hook name -> the still-running Future of a previous attempt.
#:
#: A timed-out hook CANNOT be cancelled: ``Future.cancel()`` only stops work
#: that has not started, and ``executor.shutdown(wait=False)`` leaves the
#: running thread alive. The old code created a fresh executor per hook, so a
#: hung hook both leaked a thread and could be started AGAIN on the next cycle
#: while its previous run was still scanning the filesystem. Track the future
#: and skip the hook until it actually finishes.
_RUNNING_MAINTENANCE_HOOKS: dict[str, Any] = {}
_MAINTENANCE_EXECUTOR: Any = None


def _maintenance_executor() -> Any:
    """One shared executor; timing out a hook must not leak its pool."""
    global _MAINTENANCE_EXECUTOR
    if _MAINTENANCE_EXECUTOR is None:
        from concurrent.futures import ThreadPoolExecutor

        _MAINTENANCE_EXECUTOR = ThreadPoolExecutor(
            max_workers=max(1, len(MAINTENANCE_CANDIDATES)),
            thread_name_prefix="queue-maint",
        )
    return _MAINTENANCE_EXECUTOR


def is_db_outage_error(error: Any) -> bool:
    """True when ``error`` (exception or message) looks like a lost database."""
    text_value = str(error or "").lower()
    if not text_value:
        return False
    return any(marker in text_value for marker in _DB_OUTAGE_MARKERS)


def database_available() -> bool:
    """Cheap probe: can the database answer a trivial query right now?"""
    try:
        from sqlalchemy import text

        from db.engine import db_session

        with db_session() as session:
            session.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.debug("Database probe failed", error=str(exc))
        return False


# =============================================================================
# DYNAMIC SERVICE RESOLUTION
# =============================================================================

def _load_callable(module_name: str, function_name: str) -> Callable[..., Any] | None:
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        logger.debug("Optional module unavailable", module=module_name, error=str(exc))
        return None

    func = getattr(module, function_name, None)
    if not callable(func):
        logger.debug("Optional function unavailable", module=module_name, function=function_name)
        return None

    return func


def _resolve_processor() -> ProcessorFunc | None:
    for candidate in PROCESSOR_CANDIDATES:
        func = _load_callable(candidate.module, candidate.function)
        if callable(func):
            logger.debug(
                "Using resolved queue processor",
                module=candidate.module,
                function=candidate.function,
            )
            return func
    return None


def _iter_maintenance_hooks() -> Iterable[MaintenanceFunc]:
    for candidate in MAINTENANCE_CANDIDATES:
        func = _load_callable(candidate.module, candidate.function)
        if callable(func):
            yield func


def _run_maintenance_hook(hook: MaintenanceFunc) -> Any:
    """Run a download-queue maintenance hook at the download-queue priority tier.

    These run on the maintenance executor's worker threads, where ContextVars
    are NOT inherited from the submitting thread. Without setting the tier here,
    every MusicBrainz lookup made by check_completed_downloads / metadata
    completion logged and queued as background priority 3 instead of the
    download-queue tier 2.
    """
    from services.foreground_priority import PRIORITY_DOWNLOAD_QUEUE, priority_mode

    with priority_mode(PRIORITY_DOWNLOAD_QUEUE):
        return hook()


# =============================================================================
# ITEM NORMALISATION
# =============================================================================

def _as_dict(item: Mapping[str, Any] | Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)

    if hasattr(item, "keys"):
        try:
            return {key: item[key] for key in item.keys()}
        except Exception:
            pass

    try:
        return dict(item)
    except Exception:
        return {}


def _item_id(item: Mapping[str, Any]) -> Optional[int]:
    raw_id = item.get("id")
    if raw_id is None:
        raw_id = item.get("queue_id")

    if raw_id is None:
        return None

    if isinstance(raw_id, int):
        return raw_id

    if isinstance(raw_id, str):
        raw_id = raw_id.strip()
        if not raw_id:
            return None

    try:
        return int(raw_id)
    except (TypeError, ValueError):
        return None


def _item_status(item: Mapping[str, Any]) -> str:
    return str(item.get("status") or "").strip().lower()


def _should_process(item: Mapping[str, Any]) -> bool:
    item_id = _item_id(item)
    if item_id is None:
        return False

    status = _item_status(item)
    if status in DO_NOT_PROCESS_STATUSES:
        return False

    return True


# =============================================================================
# REPOSITORY ADAPTERS
# =============================================================================

def _get_ready_items(limit: int) -> list[dict[str, Any]]:
    items = queue_repository.get_ready_for_processing(limit) or []
    return [_as_dict(item) for item in items]


def _claim_item(item: Mapping[str, Any]) -> dict[str, Any] | None:
    queue_id = _item_id(item)
    if not queue_id:
        return None

    claim_func = getattr(queue_repository, "claim_queue_item", None)
    if callable(claim_func):
        claimed = claim_func(queue_id, status=CLAIM_STATUS)
        return _as_dict(claimed) if claimed else None

    claim_func = getattr(queue_repository, "claim_for_processing", None)
    if callable(claim_func):
        claimed = claim_func(queue_id, status=CLAIM_STATUS)
        return _as_dict(claimed) if claimed else None

    update_func = getattr(queue_repository, "update_queue_item", None)
    if callable(update_func):
        updated = update_func(queue_id, status=CLAIM_STATUS)
        return _as_dict(updated) if updated else None

    logger.error("No repository claim/update function available", queue_id=queue_id)
    return None


def _still_claimed(queue_id: int) -> bool:
    """Is the row still in the claim status (the processor set no outcome)?

    Fails CLOSED (False): when the status cannot be read we do not know the
    processor left it alone, and marking it failed then could count an
    attempt twice or push a live transfer back to 'queued'. A row genuinely
    left in 'searching' is reset by ``cleanup_stuck_items`` anyway.
    """
    try:
        return bool(queue_repository.item_has_status(int(queue_id), CLAIM_STATUS))
    except Exception:
        return False


def _mark_failed(
    item: Mapping[str, Any],
    reason: str,
    *,
    clear_file_path: bool = False,
) -> dict[str, Any] | None:
    queue_id = _item_id(item)
    if not queue_id:
        return None

    try:
        failed = queue_repository.mark_failed(
            int(queue_id),
            str(reason or "Queue item processor failed"),
        )
        if failed and clear_file_path:
            queue_repository.update_queue_item(int(queue_id), file_path=None)
        return _as_dict(failed) if failed else None
    except Exception:
        logger.exception("Failed to mark queue item as failed", queue_id=queue_id)
        return None


# =============================================================================
# PROCESSING
# =============================================================================

def process_queue_item(
    item: Mapping[str, Any],
    processor: ProcessorFunc | None = None,
) -> tuple[dict[str, Any], int]:
    """Process one queue item."""
    raw_item = _as_dict(item)
    queue_id = _item_id(raw_item)

    if not queue_id:
        return _fail("Queue item has no id", 400, item=raw_item)

    if not _should_process(raw_item):
        return _ok(
            skipped=True,
            queue_id=queue_id,
            reason="Item is not eligible for processing",
            status=_item_status(raw_item),
        )

    resolved_processor = processor or _resolve_processor()
    if resolved_processor is None:
        return _fail(
            "No migrated queue item processor is available",
            501,
            queue_id=queue_id,
            hint=(
                "Add a process_queue_item(item) function to "
                "services.downloads.download_processing_service or update "
                "PROCESSOR_CANDIDATES in services.queue.queue_orchestrator."
            ),
        )

    claimed = _claim_item(raw_item)
    if not claimed:
        # During a database restart the breaker is open: end the batch with the
        # outage signal instead of reporting 50 "not_claimable" skips while each
        # repository call logs its own failure.
        try:
            from db.engine import is_db_outage_active

            if is_db_outage_active():
                return _fail(
                    "Database unavailable",
                    503,
                    queue_id=queue_id,
                    db_outage=True,
                )
        except Exception:
            pass
        # Another driver took it, or its retry time has not arrived yet. Not a
        # failure: reporting it as one (409) made a batch that started nothing
        # look like real work, and it used up a slot.
        return _ok(skipped=True, queue_id=queue_id, reason="not_claimable")

    return _process_claimed_item(claimed, resolved_processor)


def _process_claimed_item(
    claimed: dict[str, Any],
    resolved_processor: ProcessorFunc,
) -> tuple[dict[str, Any], int]:
    """Run the processor for an item the caller already claimed."""
    queue_id = _item_id(claimed)
    try:
        from services.foreground_priority import (
            PRIORITY_DOWNLOAD_QUEUE,
            priority_mode,
        )

        with priority_mode(PRIORITY_DOWNLOAD_QUEUE):
            result = resolved_processor(claimed)
        payload, status = normalise_result(result)
        payload.setdefault("queue_id", queue_id)

        # The pipeline normally records its own outcome (downloading,
        # backed_off, mark_failed…). Only a row it left in the CLAIM status is
        # marked failed here — so an attempt is never counted twice, and a live
        # transfer is never pushed back to 'queued'. The old check also ignored
        # every failure below HTTP 500, leaving those rows in 'searching' until
        # the stuck cleanup reset them.
        failed = (status >= 400 or payload.get("success") is False) and not payload.get("skipped")
        if failed and _still_claimed(queue_id):
            _mark_failed(claimed, payload.get("error") or "Queue item processor failed")

        return payload, status

    except Exception as exc:
        logger.exception("Queue item processing failed", queue_id=queue_id, error=str(exc))
        if _still_claimed(queue_id):
            _mark_failed(claimed, str(exc))
        try:
            from services.queue.queue_diagnostics_service import log_queue_event
            log_queue_event(
                "failed",
                f"{str(claimed.get('artist') or '')} - {str(claimed.get('title') or '')} → processing failed: {exc}",
                queue_id=queue_id,
            )
        except Exception:
            pass
        return _fail(str(exc), 500, queue_id=queue_id)


def process_next_batch(
    limit: int = 50,
    *,
    inter_item_delay_seconds: float | None = None,
    max_in_flight: int | None = None,
    use_cycle_lock: bool = True,
) -> tuple[dict[str, Any], int]:
    """Process a batch of ready queue items.

    ``limit`` is how many ready rows are FETCHED; at most the free in-flight
    slots are STARTED. Fetching more than the slots lets a refused claim be
    skipped without wasting the slot.
    """
    started_at = time.time()

    try:
        limit = max(1, int(limit or 50))
    except (TypeError, ValueError):
        limit = 50

    if inter_item_delay_seconds is None:
        inter_item_delay_seconds = _SLSKD_INTER_ITEM_DELAY_SECONDS

    if max_in_flight is None:
        max_in_flight = _resolve_max_in_flight()

    try:
        processor = _resolve_processor()
        if processor is None:
            return _fail(
                "No migrated queue item processor is available",
                501,
                hint=(
                    "Create services.downloads.download_processing_service."
                    "process_queue_item(item), or adjust PROCESSOR_CANDIDATES."
                ),
            )

        def _claim_phase() -> dict[str, Any]:
            """Selection + conditional claim ONLY (runs under the cycle lock)."""
            try:
                from db.engine import is_db_outage_active

                if is_db_outage_active():
                    return {
                        "early": _fail(
                            "Database unavailable",
                            503,
                            db_outage=True,
                            throttled=True,
                            more_ready=False,
                            elapsed_seconds=round(time.time() - started_at, 3),
                        )
                    }
            except Exception:
                pass

            available_slots = _available_in_flight_slots(max_in_flight)
            if available_slots <= 0:
                # Every slot is busy: do not even fetch. Waiting is correct —
                # but SAY SO when work is waiting, otherwise the queue looks
                # silently dead ("no search attempts since the restart").
                try:
                    _ready_waiting = int(
                        queue_repository.count_ready_for_processing() or 0
                    )
                except Exception:
                    _ready_waiting = 0
                if _ready_waiting:
                    _log_in_flight_saturation(max_in_flight, _ready_waiting)
                return {
                    "early": _ok(
                        total=0,
                        processed=0,
                        succeeded=0,
                        skipped=0,
                        failed=0,
                        throttled=True,
                        more_ready=False,
                        elapsed_seconds=round(time.time() - started_at, 3),
                        results=[],
                    )
                }

            items = _get_ready_items(limit)
            if not items:
                return {
                    "early": _ok(
                        total=0,
                        processed=0,
                        succeeded=0,
                        skipped=0,
                        failed=0,
                        throttled=False,
                        more_ready=False,
                        elapsed_seconds=round(time.time() - started_at, 3),
                        results=[],
                    )
                }

            outcomes, reached_end = _claim_batch_items(
                items, available_slots=available_slots
            )
            return {
                "outcomes": outcomes,
                "reached_end": reached_end,
                "fetched_count": len(items),
                "max_to_start": available_slots,
            }

        if use_cycle_lock:
            from services.queue.queue_lock import queue_cycle_lock

            with queue_cycle_lock() as acquired:
                if acquired is False:
                    # DEBUG: with the standalone worker AND the scheduler
                    # thread both driving cycles, this fires for every other
                    # driver on every tick. It is expected contention.
                    logger.debug("Another queue cycle holds the lock — skipping batch")
                    return _ok(
                        total=0,
                        processed=0,
                        succeeded=0,
                        skipped=0,
                        failed=0,
                        throttled=True,
                        more_ready=False,
                        reason="Another queue cycle is running",
                        elapsed_seconds=round(time.time() - started_at, 3),
                        results=[],
                    )
                phase = _claim_phase()
        else:
            phase = _claim_phase()

        if "early" in phase:
            return phase["early"]

        # Lock released: claimed items are processed OUTSIDE the cycle lock so
        # one slow search/download never blocks every other driver.
        return _process_batch(
            outcomes=phase["outcomes"],
            processor=processor,
            inter_item_delay_seconds=inter_item_delay_seconds,
            started_at=started_at,
            max_to_start=phase["max_to_start"],
            fetch_limit=limit,
            reached_end=phase["reached_end"],
            fetched_count=phase["fetched_count"],
        )

    except Exception as exc:
        logger.exception("process_next_batch failed", error=str(exc))
        return _fail(str(exc), 500, db_outage=is_db_outage_error(exc))


def _resolve_max_in_flight() -> int:
    try:
        env_value = int(os.getenv("QUEUE_MAX_IN_FLIGHT") or 0)
        if env_value > 0:
            return env_value
    except (TypeError, ValueError):
        pass
    try:
        from helpers.config_helpers import get_queue_worker_config
        return int(get_queue_worker_config().get("max_in_flight") or MAX_IN_FLIGHT)
    except Exception:
        return MAX_IN_FLIGHT


_LAST_INFLIGHT_WARNING_AT = 0.0
_INFLIGHT_WARNING_INTERVAL_SECONDS = 300.0


def _log_in_flight_saturation(max_in_flight: int, ready: int) -> None:
    """Surface — in the activity log — why a full queue is starting nothing."""
    global _LAST_INFLIGHT_WARNING_AT
    now = time.monotonic()
    if now - _LAST_INFLIGHT_WARNING_AT < _INFLIGHT_WARNING_INTERVAL_SECONDS:
        return
    _LAST_INFLIGHT_WARNING_AT = now
    try:
        counts = queue_repository.get_queue_status_counts()
    except Exception:
        counts = {}
    searching = int(counts.get("searching", 0) or 0)
    downloading = int(counts.get("downloading", 0) or 0)
    logger.warning(
        "Queue has ready items but no free in-flight slots",
        ready=ready,
        searching=searching,
        downloading=downloading,
        max_in_flight=max_in_flight,
    )
    try:
        from services.queue.queue_diagnostics_service import log_queue_event

        log_queue_event(
            "throttled",
            f"{ready} queue item(s) ready but every in-flight slot is busy "
            f"(searching={searching}, downloading={downloading}, "
            f"max={max_in_flight})",
        )
    except Exception:
        pass


def _available_in_flight_slots(max_in_flight: int) -> int:
    try:
        counts = queue_repository.get_queue_status_counts()
        in_flight = int(counts.get("searching", 0) or 0) + int(
            counts.get("downloading", 0) or 0
        )
        return max(0, int(max_in_flight) - in_flight)
    except Exception as exc:
        logger.debug("In-flight slot check failed", error=str(exc))
        return max_in_flight


_ITEM_PROCESS_TIMEOUT_SECONDS = float(
    os.getenv("QUEUE_ITEM_PROCESS_TIMEOUT_SECONDS", "1800") or 0
)


def _process_item_with_timeout(
    item: dict[str, Any],
    *,
    processor: ProcessorFunc,
) -> tuple[dict[str, Any], int]:
    """Run one ALREADY-CLAIMED queue item with a bounded wall-clock timeout.

    Claiming happens inside the narrow cycle lock; this runs outside it, so a
    slow search/download no longer blocks every other worker.
    """
    timeout = _ITEM_PROCESS_TIMEOUT_SECONDS
    if timeout <= 0:
        return _process_claimed_item(item, processor)
    box: dict[str, Any] = {}
    done = threading.Event()

    def _run() -> None:
        try:
            box["result"] = _process_claimed_item(item, processor)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(
        target=_run,
        name=f"queue-item-{(item or {}).get('id', '?')}",
        daemon=True,
    )
    worker.start()
    if not done.wait(timeout):
        raise TimeoutError(
            f"queue item processing exceeded {timeout:.0f}s"
        )
    if "error" in box:
        raise box["error"]
    return box.get("result", ({}, 500))


def _claim_batch_items(
    items: list[dict[str, Any]], *, available_slots: int
) -> tuple[list[dict[str, Any]], bool]:
    """Selection + conditional claim outcomes for one fetched batch.

    Called while the queue cycle lock is held. Every outcome is either an
    already-claimed row (processed outside the lock) or a pre-resolved result
    for an item that was skipped/refused during claiming.
    """
    outcomes: list[dict[str, Any]] = []
    started = 0
    reached_end = True
    for item in items:
        if started >= available_slots:
            reached_end = False
            break
        raw_item = _as_dict(item)
        queue_id = _item_id(raw_item)
        if not queue_id:
            fail_payload, fail_status = _fail(
                "Queue item has no id", 400, item=raw_item
            )
            outcomes.append({
                "kind": "result",
                "queue_id": None,
                "payload": fail_payload,
                "status": fail_status,
            })
            started += 1
            continue
        if not _should_process(raw_item):
            ok_payload, ok_status = _ok(
                skipped=True,
                queue_id=queue_id,
                reason="Item is not eligible for processing",
                status=_item_status(raw_item),
            )
            outcomes.append({
                "kind": "result",
                "queue_id": queue_id,
                "payload": ok_payload,
                "status": ok_status,
            })
            continue
        claimed = _claim_item(raw_item)
        if not claimed:
            ok_payload, ok_status = _ok(
                skipped=True, queue_id=queue_id, reason="not_claimable"
            )
            outcomes.append({
                "kind": "result",
                "queue_id": queue_id,
                "payload": ok_payload,
                "status": ok_status,
            })
            continue
        outcomes.append({
            "kind": "claimed",
            "queue_id": queue_id,
            "item": dict(claimed),
        })
        started += 1
    return outcomes, reached_end


def _process_batch(
    *,
    outcomes: list[dict[str, Any]],
    processor: ProcessorFunc,
    inter_item_delay_seconds: float | None,
    started_at: float,
    max_to_start: int | None = None,
    fetch_limit: int | None = None,
    reached_end: bool = True,
    fetched_count: int | None = None,
) -> tuple[dict[str, Any], int]:
    processed = 0
    succeeded = 0
    skipped = 0
    failed = 0
    started = 0
    reached_end = bool(reached_end)
    results: list[dict[str, Any]] = []
    total_fetched = int(fetched_count) if fetched_count is not None else len(outcomes)

    for index, outcome in enumerate(outcomes):
        if max_to_start is not None and started >= max_to_start:
            reached_end = False
            break

        queue_id = outcome.get("queue_id")

        try:
            if outcome.get("kind") == "result":
                payload = outcome.get("payload") or {}
                status = int(outcome.get("status") or 200)
            else:
                item = outcome.get("item") or {}
                queue_id = _item_id(item) or queue_id
                payload, status = _process_item_with_timeout(
                    item, processor=processor
                )

            if payload.get("skipped"):
                # A skip used no slot and did no network work: no delay, and it
                # does not count toward ``max_to_start``.
                skipped += 1
                results.append({
                    "queue_id": queue_id,
                    "status_code": status,
                    "success": True,
                    "skipped": True,
                    "reason": payload.get("reason"),
                    "error": None,
                })
                continue

            processed += 1
            started += 1

            if status < 400 and payload.get("success", True):
                succeeded += 1
            else:
                failed += 1

            results.append({
                "queue_id": queue_id,
                "status_code": status,
                "success": payload.get("success", status < 400),
                "skipped": False,
                "error": payload.get("error"),
            })

            # A lost database ends the batch: every remaining item would fail
            # the same way, and marking them failed would also fail.
            if is_db_outage_error(payload.get("error")):
                logger.warning("Database unavailable — ending queue batch early", queue_id=queue_id)
                reached_end = False
                break

        except Exception as exc:
            logger.exception("Unhandled batch item failure", queue_id=queue_id, error=str(exc))
            failed += 1
            started += 1

            _failed_item = outcome.get("item") or {"id": queue_id}
            if queue_id and _still_claimed(queue_id):
                _mark_failed(_failed_item, str(exc))

            results.append({
                "queue_id": queue_id,
                "status_code": 500,
                "success": False,
                "error": str(exc),
            })
            if is_db_outage_error(exc):
                reached_end = False
                break

        if (
            inter_item_delay_seconds
            and inter_item_delay_seconds > 0
            and index < len(outcomes) - 1
        ):
            time.sleep(float(inter_item_delay_seconds))

    elapsed_seconds = round(time.time() - started_at, 3)

    if total_fetched and processed == 0 and skipped:
        logger.warning(
            "Queue cycle fetched ready items but started none",
            fetched=total_fetched,
            skipped=skipped,
            reached_end=reached_end,
        )

    # More rows may be waiting when the fetch was full and every fetched row
    # was consumed (skipped or started) without filling the slots. The worker
    # uses this to run the next cycle straight away instead of sleeping.
    more_ready = bool(
        reached_end
        and fetch_limit is not None
        and total_fetched >= fetch_limit
        and (max_to_start is None or started < max_to_start)
    )

    return _ok(
        total=total_fetched,
        processed=processed,
        succeeded=succeeded,
        skipped=skipped,
        failed=failed,
        started=started,
        more_ready=more_ready,
        elapsed_seconds=elapsed_seconds,
        results=results,
    )


# =============================================================================
# MAINTENANCE
# =============================================================================

def run_maintenance() -> tuple[dict[str, Any], int]:
    """Run optional queue/download maintenance hooks.

    Stops at the first DATABASE-outage failure: the remaining hooks would hit
    the same error (the log shows every hook failing in turn during each
    Postgres restart), which only adds noise and slows recovery.
    """
    results: list[dict[str, Any]] = []
    db_outage = False

    from concurrent.futures import TimeoutError as FuturesTimeoutError

    for hook in _iter_maintenance_hooks():
        hook_name = f"{hook.__module__}.{hook.__name__}"

        # A previous attempt that timed out may STILL be running — a running
        # Future cannot be cancelled. Never start a second copy of the same
        # hook while it is alive: that is how timed-out scans overlapped.
        _running = _RUNNING_MAINTENANCE_HOOKS.get(hook_name)
        if _running is not None:
            if not _running.done():
                results.append({
                    "hook": hook_name,
                    "status_code": 504,
                    "success": False,
                    "error": "skipped: previous run is still active",
                })
                continue
            _RUNNING_MAINTENANCE_HOOKS.pop(hook_name, None)

        _retry_at = _STUCK_MAINTENANCE_HOOKS.get(hook_name, 0.0)
        if _retry_at > time.monotonic():
            results.append({
                "hook": hook_name,
                "status_code": 504,
                "success": False,
                "error": (
                    "skipped: previous attempt timed out; retrying in "
                    f"{int(_retry_at - time.monotonic())}s"
                ),
            })
            continue
        future = _maintenance_executor().submit(_run_maintenance_hook, hook)
        _RUNNING_MAINTENANCE_HOOKS[hook_name] = future
        try:
            result = future.result(timeout=_MAINTENANCE_HOOK_TIMEOUT_SECONDS)
            _RUNNING_MAINTENANCE_HOOKS.pop(hook_name, None)
            _STUCK_MAINTENANCE_HOOKS.pop(hook_name, None)
            payload, status = normalise_result(result)
            error = payload.get("error")
            results.append({
                "hook": hook_name,
                "status_code": status,
                "success": payload.get("success", status < 400) and not error,
                "error": error,
            })
            if is_db_outage_error(error):
                db_outage = True
                break
        except FuturesTimeoutError:
            # ⚠️ Do NOT wait for the hook: it is why the cycle lock was stuck.
            # The worker may still be running, so it stays in
            # _RUNNING_MAINTENANCE_HOOKS and a later cycle will skip it until
            # it actually finishes.
            _STUCK_MAINTENANCE_HOOKS[hook_name] = (
                time.monotonic() + _MAINTENANCE_HOOK_RETRY_SECONDS
            )
            logger.warning(
                "Maintenance hook timed out — continuing with the queue batch",
                hook=hook_name,
                timeout_seconds=_MAINTENANCE_HOOK_TIMEOUT_SECONDS,
                still_running=True,
            )
            results.append({
                "hook": hook_name,
                "status_code": 504,
                "success": False,
                "error": f"timed out after {_MAINTENANCE_HOOK_TIMEOUT_SECONDS:.0f}s",
            })
        except Exception as exc:
            _RUNNING_MAINTENANCE_HOOKS.pop(hook_name, None)
            _STUCK_MAINTENANCE_HOOKS.pop(hook_name, None)
            if is_db_outage_error(exc):
                logger.warning("Maintenance hook hit a database outage", hook=hook_name)
                db_outage = True
            else:
                logger.exception("Maintenance hook failed", hook=hook_name, error=str(exc))
            results.append({
                "hook": hook_name,
                "status_code": 500,
                "success": False,
                "error": str(exc),
            })
            if db_outage:
                break

    failures = [row for row in results if not row.get("success")]

    return _ok(
        hooks=len(results),
        failures=len(failures),
        db_outage=db_outage,
        results=results,
    )


def process_cycle(
    *,
    batch_size: int = 50,
    run_maintenance_hooks: bool = True,
) -> tuple[dict[str, Any], int]:
    """Full worker cycle (optional maintenance + queue batch processing).

    Maintenance runs under its OWN lock (``queue_maintenance_lock``) so the
    standalone worker and the APScheduler thread never both reconcile the same
    transfer, while a slow maintenance hook cannot serialize the batch. The
    batch itself holds the cycle lock only for selection + claiming; the
    claimed items are processed outside the lock.

    A database outage found by maintenance ends the cycle before the batch:
    the batch would only fail every item against the same missing database.
    """
    from services.queue.queue_lock import queue_maintenance_lock

    maintenance_payload: dict[str, Any] | None = None
    if run_maintenance_hooks:
        with queue_maintenance_lock() as acquired:
            if acquired is False:
                logger.debug(
                    "Another queue cycle holds the maintenance lock — skipping maintenance"
                )
            else:
                maintenance_payload, _ = run_maintenance()
                if (maintenance_payload or {}).get("db_outage"):
                    return _fail(
                        "Database unavailable",
                        503,
                        db_outage=True,
                        more_ready=False,
                        maintenance=maintenance_payload,
                    )

    batch_payload, batch_status = process_next_batch(
        batch_size, use_cycle_lock=True
    )
    batch_payload["maintenance"] = maintenance_payload
    return batch_payload, batch_status
