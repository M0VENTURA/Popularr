"""
Navidrome import-only scan pipeline.

Uses scan_state as the single source of truth for:
- progress
- stop requests
- checkpoints
"""

from __future__ import annotations

import concurrent.futures
import inspect
import os
import threading
import time
from datetime import datetime, timezone

from db.engine import (
    DatabaseUnavailable,
    db_session,
    wait_for_db_available,
)
from sqlalchemy import text
from typing import Any, Callable

import structlog

from helpers.logging_config import log_unified
from services.scanning.scan_history_service import record_scan
from services.scanning.navidrome_import import (
    reset_album_dedupe,
    scan_artist_to_db,
)
from services.scanning.scan_state import (
    clear_scan_checkpoint,
    clear_stop_request,
    get_scan_checkpoint_path,
    get_scan_progress_path,
    is_stop_requested,
    load_scan_checkpoint,
    save_artist_scan_checkpoint,
    write_progress_with_current_artist,
)

logger = structlog.get_logger("popularr.navidrome_import")

# Default worker count for parallel artist import.
#
# ⚠️ KEEP THIS LOW. Each artist worker fetches its album tracklists with up to
# ``navidrome.album_fetch_workers`` (default 6) threads, so 4 artists could put
# 16 concurrent requests on a SQLite-backed Navidrome. The reported burst drove
# `Fetched X album(s)` from 0.0s to 6.7–9.8s. Two artists (2 × 4 = 8 requests)
# keeps the import moving without the stall. Overridable via env/config.
_PARALLEL_WORKERS = max(
    1, min(4, int(os.environ.get("POPULARLR_IMPORT_WORKERS", "2")))
)

SCAN_FRESHNESS_GRACE_SECONDS = 30.0 * 60.0


def _import_artist_with_db_wait(
    scan_fn: Callable[[], Any],
    *,
    artist_name: str,
    progress_file: str | None,
    stop_flag: list[bool] | None = None,
    max_wait_seconds: float = 30 * 60,
) -> Any:
    """Run one artist's import, PAUSING while the database is unavailable.

    ⭐ A DATABASE RESTART IS INFRASTRUCTURE, NOT THIS ARTIST'S FAILURE.

    ``db.engine`` raises ``DatabaseUnavailable`` while PostgreSQL recovers. The
    import used to record that as a failed artist, so the dashboard showed a red
    "Failed" badge for a run that would succeed seconds later. Wait for the
    breaker and retry the artist instead; only a stop request or the wait cap
    aborts, and the caller then records a deferred/partial state — never a plain
    failure.
    """
    started = time.monotonic()
    while True:
        try:
            return scan_fn()
        except DatabaseUnavailable as exc:
            if (stop_flag and stop_flag[0]) or (
                progress_file and is_stop_requested(progress_file)
            ):
                raise
            if (time.monotonic() - started) >= max_wait_seconds:
                raise
            wait = max(
                1.0,
                min(float(getattr(exc, "retry_after", 0.0) or 0.0) or 5.0, 60.0),
            )
            log_unified(
                f"[NAVIDROME_IMPORT] Database unavailable while importing "
                f"'{artist_name}' — pausing {wait:.0f}s, then retrying"
            )
            # Returns when the breaker closes or the sleep elapses. A still-open
            # breaker makes the retry raise again and the loop waits once more.
            wait_for_db_available(timeout_seconds=wait, poll_seconds=1.0)
            if (stop_flag and stop_flag[0]) or (
                progress_file and is_stop_requested(progress_file)
            ):
                raise


def _epoch(value: Any) -> float | None:
    """Epoch seconds for a Navidrome/DB timestamp, or None when unparseable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        return float(value)
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _recent_scan_is_current(
    status: Any,
    latest_write_epoch: float | None,
    *,
    grace_seconds: float = SCAN_FRESHNESS_GRACE_SECONDS,
    now: float | None = None,
) -> bool:
    if not isinstance(status, dict):
        return False
    if not status.get("success") or status.get("scanning"):
        return False
    last_scan = _epoch(status.get("lastScan"))
    if last_scan is None:
        return False
    current = time.time() if now is None else now
    age = current - last_scan
    if age > grace_seconds or age < -300:
        return False
    if latest_write_epoch is None:
        return True
    try:
        return last_scan >= float(latest_write_epoch)
    except (TypeError, ValueError):
        return False


def _supports_scan_grace(trigger: Any) -> bool:
    try:
        params = inspect.signature(trigger).parameters
    except (TypeError, ValueError):
        return False
    if "latest_write_epoch" in params and "reuse_recent_seconds" in params:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in params.values()
    )


def _latest_dirty_local_write_epoch() -> float | None:
    """Newest local tag write among dirty rows, or None."""
    try:
        with db_session() as session:
            value = session.execute(
                text(
                    "SELECT MAX(local_tags_written_at) FROM tracks "
                    "WHERE COALESCE(metadata_dirty_for_navidrome, FALSE) = TRUE"
                )
            ).scalar()
        return _epoch(value)
    except Exception:
        return None


def _skip_scan_after_local_write_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config

        return bool(
            (get_config().get("navidrome") or {}).get(
                "skip_scan_after_local_write", True
            )
        )
    except Exception:
        return True


def sync_remote_navidrome_before_import(
    nav_client: Any,
    *,
    checkpoint_file: str | None = None,
    use_dirty_state: bool = False,
    force: bool = False,
    album_filter: str | None = None,
    status_out: dict[str, Any] | None = None,
) -> bool:
    """Ensure Navidrome has ingested local file changes, VERIFIED.

    Direct callers (and older call sites) get the original behaviour: one
    drain-and-wait scan. The import passes ``use_dirty_state=True`` so it only
    starts a scan when there is a durable reason to (dirty local corrections or
    no successful-import checkpoint yet). If no scan is needed it still proves
    the server is reachable/current; otherwise it refuses the import.

    ⚠️ The return value matters: when False the import MUST NOT read Navidrome.
    An unverified scan can expose the OLD indexed metadata, and the upsert
    would then overwrite the correction Popularr just saved.
    """
    if not nav_client:
        return True  # no client configured — nothing to sync, nothing to verify

    latest_write_epoch: float | None = None
    album_scope = str(album_filter or "").strip()

    if use_dirty_state and not force:
        try:
            from services.scanning.navidrome_rescan_service import (
                consume_rescan_required,
                is_rescan_required,
            )
            from services.scanning.reconciliation import (
                has_dirty_navidrome_metadata,
                latest_local_tag_write_epoch,
            )
            from services.scanning.scan_state import load_scan_checkpoint

            if album_scope:
                from services.scanning.reconciliation import (
                    has_dirty_navidrome_metadata_for_album,
                    latest_local_tag_write_epoch_for_album,
                )

                latest_local_write = latest_local_tag_write_epoch_for_album(
                    album_scope
                )
                dirty_metadata = has_dirty_navidrome_metadata_for_album(album_scope)
                rescan_required = False
            else:
                latest_local_write = latest_local_tag_write_epoch()
                dirty_metadata = has_dirty_navidrome_metadata()
                rescan_required = is_rescan_required()

            checkpoint = (
                load_scan_checkpoint(checkpoint_file)
                if checkpoint_file
                else {}
            )
            has_successful_import = bool(
                checkpoint.get("last_successful_import_ts")
            )
            # ⭐ A RECENT LOCAL WRITE IS ENOUGH, EVEN AFTER THE PENDING FLAG IS
            # RETIRED. The album save clears ``metadata_dirty_for_navidrome``
            # once its files are on disk (so the page stops showing "pending"),
            # but Navidrome may not have scanned those files yet. Reading its
            # index now would import the PRE-save values — the exact revert this
            # gate exists to prevent. ``local_tags_written_at`` survives the
            # clear, so it is what the freshness comparison uses.
            latest_write_epoch = latest_local_write
            local_write_unimported = bool(
                has_successful_import
                and latest_local_write is not None
                and latest_local_write
                > (_epoch(checkpoint.get("last_successful_import_ts")) or 0.0)
            )
            dirty = bool(
                dirty_metadata
                or rescan_required
                or local_write_unimported
            )
            if dirty and _skip_scan_after_local_write_enabled():
                # Dirty rows do not mean Navidrome has not scanned since the
                # write. Re-triggering a full library scan on every import is
                # what made repeated imports slow. If the last completed scan
                # is at/after the newest local tag write, read that verified
                # state instead.
                status = nav_client.get_scan_status()
                latest_write = latest_local_write
                last_scan = _epoch(status.get("lastScan"))
                if (
                    status.get("success")
                    and not status.get("scanning")
                    and latest_write is not None
                    and last_scan is not None
                    and last_scan >= latest_write
                ):
                    if not album_scope:
                        consume_rescan_required()
                    logger.info(
                        "Navidrome already scanned after the latest local tag write",
                        last_scan=status.get("lastScan"),
                        latest_local_write=latest_write,
                    )
                    log_unified(
                        "Navidrome Import - Navidrome already scanned after the "
                        "latest local write; using that verified state"
                    )
                    return True
            if not dirty and has_successful_import:
                status = nav_client.get_scan_status()
                last_scan = _epoch(status.get("lastScan"))
                # ⚠️ "No dirty rows" is NOT the same as "Navidrome has read the
                # latest files". The album save retires the dirty flag as soon
                # as its files are on disk, and the rescan flag is consumed when
                # the scan is requested — so this branch could return True while
                # Navidrome's last completed scan still PREDATES the write. The
                # import then read the pre-save tags, wrote the old release id
                # back to the DB, and the next file-tag sync split the album
                # again ("merges in Navidrome, reverts ~30 minutes later").
                stale_vs_local_write = bool(
                    latest_local_write is not None
                    and (
                        last_scan is None
                        or last_scan < latest_local_write
                    )
                )
                if (
                    status.get("success")
                    and not status.get("scanning")
                    and not stale_vs_local_write
                ):
                    logger.info(
                        "Navidrome import freshness already established — no new scan needed"
                    )
                    log_unified(
                        "Navidrome Import - Using current verified Navidrome state "
                        "(no metadata changes pending)"
                    )
                    return True
                if status.get("scanning"):
                    # ⚠️ A RUNNING SCAN IS NOT A REASON TO GIVE UP.
                    #
                    # Reported: *"the Navidrome import doesn't seem to be
                    # happening while another scan is happening anymore."*
                    #
                    # This branch used to fall through to the deferral below,
                    # which aborted the ENTIRE import whenever Navidrome reported
                    # ``scanning``. A popularity/full scan requests a rescan at
                    # the end and holds a 300 s cooldown, so Navidrome was almost
                    # always still scanning — and the import then deferred, every
                    # time, without importing anything.
                    #
                    # ``trigger_and_wait_for_scan`` below already DRAINS a running
                    # scan (its Phase 1 waits for ``scanning == False`` before
                    # requesting its own), so the correct behaviour is to let the
                    # import continue and wait, not to abandon it.
                    logger.info(
                        "Navidrome is scanning — the import will wait for it to finish"
                    )
                    log_unified(
                        "Navidrome Import - Navidrome is scanning; waiting for it to "
                        "finish before importing (not deferring)"
                    )
                if stale_vs_local_write and not status.get("scanning"):
                    # Idle but behind our newest write: scan instead of reading
                    # stale metadata. Falls through to the verified scan below.
                    logger.warning(
                        "Navidrome last scan predates the newest local tag write — "
                        "forcing a scan before import",
                        last_scan=status.get("lastScan"),
                        latest_local_write=latest_local_write,
                    )
                    log_unified(
                        "Navidrome Import - Navidrome has not scanned the latest "
                        "local tag writes; scanning before import"
                    )
            if not album_scope:
                consume_rescan_required()
        except Exception as exc:
            logger.warning(
                "Navidrome import freshness pre-check failed — refusing to import stale state",
                error=str(exc),
            )
            return False

    grace_seconds = (
        SCAN_FRESHNESS_GRACE_SECONDS if use_dirty_state and not force else 0.0
    )
    if hasattr(nav_client, "get_scan_status"):
        try:
            status_now = nav_client.get_scan_status()
            if isinstance(status_now, dict) and status_now.get("success") is False:
                if isinstance(status_out, dict):
                    status_out.update({
                        "soft_defer": True,
                        "reason": "Navidrome scan status unavailable",
                    })
                logger.info(
                    "Navidrome scan status unavailable — deferring import "
                    "without forcing another scan",
                    error=status_now.get("error"),
                    timeout=status_now.get("timeout"),
                )
                log_unified(
                    "Navidrome Import - Navidrome scan status unavailable; "
                    "deferring without forcing another scan"
                )
                return False
            if (
                isinstance(status_now, dict)
                and status_now.get("scanning")
                and str(status_now.get("scanType") or "").strip().lower()
                == "quick-selective"
            ):
                if isinstance(status_out, dict):
                    status_out.update({
                        "soft_defer": True,
                        "reason": "Navidrome quick-selective watcher scan in progress",
                    })
                logger.info(
                    "Navidrome quick-selective watcher scan in progress — "
                    "deferring import without forcing another scan",
                    last_scan=status_now.get("lastScan"),
                    scan_type=status_now.get("scanType"),
                )
                log_unified(
                    "Navidrome Import - Navidrome quick-selective watcher scan "
                    "is in progress; deferring without forcing another scan"
                )
                return False
            if (
                use_dirty_state
                and not force
                and _recent_scan_is_current(
                    status_now,
                    latest_write_epoch,
                    grace_seconds=grace_seconds,
                )
            ):
                if not album_scope:
                    try:
                        from services.scanning.navidrome_rescan_service import (
                            consume_rescan_required,
                        )

                        consume_rescan_required()
                    except Exception:
                        pass
                logger.info(
                    "Navidrome already scanned recently and no newer local writes "
                    "— skipping forced rescan",
                    last_scan=status_now.get("lastScan"),
                    latest_write_epoch=latest_write_epoch,
                    grace_seconds=grace_seconds,
                )
                log_unified(
                    "Navidrome Import - Navidrome already scanned within "
                    f"{int(grace_seconds // 60)} minutes and no newer local "
                    "writes; skipping forced scan"
                )
                return True
        except Exception as exc:
            logger.debug(
                "Navidrome recent-scan freshness pre-check failed",
                error=str(exc),
            )

    try:
        log_unified("Navidrome Import - Triggering remote Navidrome scan (waiting for completion)…")
        if _supports_scan_grace(nav_client.trigger_and_wait_for_scan):
            remote_sync_ok = bool(
                nav_client.trigger_and_wait_for_scan(
                    latest_write_epoch=latest_write_epoch,
                    reuse_recent_seconds=grace_seconds,
                )
            )
        else:
            remote_sync_ok = bool(nav_client.trigger_and_wait_for_scan())
        if remote_sync_ok:
            log_unified("Navidrome Import - Remote Navidrome scan finished")
        else:
            log_unified(
                "⚠️ Navidrome Import DEFERRED - Remote Navidrome scan FAILED or "
                "timed out. Navidrome may serve STALE metadata, so this import "
                "will NOT run and existing local metadata is preserved. Check "
                "that the Navidrome user is an admin (startScan requires admin) "
                "and that Navidrome can scan."
            )
            logger.warning(
                "Navidrome import deferred — remote scan not verified; "
                "stale rows cannot overwrite local metadata"
            )
        return remote_sync_ok
    except Exception as exc:
        logger.warning(
            "Remote Navidrome sync failed — import deferred",
            error=str(exc),
        )
        log_unified(
            f"⚠️ Navidrome Import DEFERRED - Remote scan error: {exc}. "
            "Existing local metadata is preserved."
        )
        return False


def ensure_navidrome_import_freshness(checkpoint_file: str | None = None) -> bool:
    """Prove Navidrome is current ONCE, for a scan that imports many artists.

    ``scan_artist_to_db`` verifies freshness when the caller does not vouch for
    it, and the dirty test is GLOBAL — one row with
    ``metadata_dirty_for_navidrome`` makes every per-artist import trigger
    ``trigger_and_wait_for_scan``. In a full scan that turned one pending
    correction into a Navidrome scan-and-wait per artist. The orchestrator now
    calls this once and passes ``freshness_verified=True`` down.

    Returns False when freshness could not be verified; the caller must then
    fall back to per-artist verification (None), never to the unverified path.
    """
    from services.scanning.navidrome_import import _get_fallback_client

    client = _get_fallback_client()
    if client is None:
        # No Navidrome configured — nothing to verify, nothing to import.
        return True
    return sync_remote_navidrome_before_import(
        client,
        checkpoint_file=checkpoint_file,
        use_dirty_state=True,
    )


# ⚠️ Do NOT wrap the whole import in the catalogue mutation lock. An import can
# run for hours; holding the lock for that long starved every concurrent scan
# write (file tags, V2 rating apply, playlist publishing each timed out after
# 30s). `navidrome_import._import_write_guard` takes the "navidrome_import"
# lock briefly around each actual DB write instead.
def run_navidrome_import_scan(
    *,
    mode: str = "all",
    restart_requested: bool = False,
    progress_file: str | None = None,
    checkpoint_file: str | None = None,
) -> None:

    progress_file = progress_file or get_scan_progress_path("navidrome_scan")
    checkpoint_file = checkpoint_file or get_scan_checkpoint_path("navidrome_scan")

    force_rescan = mode in {"force", "resume_force"}
    filter_missing = mode == "missing"
    workers = _PARALLEL_WORKERS if not force_rescan else 1  # serial for force scans

    try:
        record_scan("navidrome", "started", message=f"Navidrome import (mode={mode})")
    except Exception as exc:
        # The import itself waits for the database (artist-level pause); a
        # history write must not abort it before it starts.
        logger.warning("Could not record Navidrome import start", error=str(exc))

    try:
        # One authoritative import at a time. The progress file is the existing
        # cross-process signal (web workers + standalone queue worker).
        #
        # ⚠️⚠️ A STALE ROW MUST NOT BE ABLE TO BLOCK EVERY FUTURE IMPORT.
        #
        # This check reads the SAME state the import is about to write. When a
        # server restart killed an import mid-flight, the row kept
        # ``is_running=True``; ``reset_stale_scan_states`` clears that at
        # startup, but if it did not run (a worker that booted before the row
        # existed, a crash during shutdown, a row written by a process that then
        # died) the stale flag survived — and then THIS guard refused every new
        # import, forever, with "another import is already running". That is the
        # reported "the navidrome import halted during a server restart, but it
        # still thinks it's going to and won't allow a second one to start".
        #
        # The guard asks "is a DIFFERENT import running?", so it must verify the
        # claim rather than trust a flag: a row whose owner process is gone is
        # not an import. ``clear_stale_import_state`` does that check and clears
        # the row when nothing is behind it.
        try:
            from services.navidrome.import_gate import (
                clear_stale_import_state,
                is_import_running_uncached,
            )

            clear_stale_import_state()
            if is_import_running_uncached():
                logger.warning("Navidrome import already running — not starting a second")
                log_unified("Navidrome Import - skipped (another import is already running)")
                record_scan(
                    "navidrome",
                    "skipped",
                    message="Navidrome import skipped: another import is already running",
                )
                return
        except Exception:
            pass  # fail open only for the guard read; the import itself still runs

        # A full-library Rating V2 preview/apply rewrites the same tracks table
        # in batches. Running both at once saturates the DB pool and stretches
        # every import write guard into 30-45s lock holds, while the import can
        # change IDs mid-preview. Let the rating job finish; the next scheduled
        # import will pick up the same Navidrome scan marker.
        try:
            from services.popularity.rating_v2.jobs import is_rating_v2_running

            if is_rating_v2_running():
                logger.warning(
                    "Rating V2 job is running — deferring Navidrome import"
                )
                log_unified(
                    "Navidrome Import - skipped (Rating V2 preview/apply is running)"
                )
                record_scan(
                    "navidrome",
                    "skipped",
                    message="Navidrome import deferred: Rating V2 job is running",
                )
                return
        except Exception:
            pass

        os.environ["SPTNR_SKIP_SINGLES"] = "1"

        if restart_requested:
            clear_scan_checkpoint(checkpoint_file)

        clear_stop_request(progress_file)

        # Capture the delta watermark at the START of the run. Changes made
        # while this import is running must be visible to the NEXT delta;
        # stamping at the end excluded them from both runs.
        _import_watermark_started_at = datetime.now().isoformat()

        write_progress_with_current_artist(
            progress_file,
            "navidrome_scan",
            True,
            extra={"status": "starting", "mode": mode},
        )

        # Build client
        from api_clients.navidrome import NavidromeClient
        from helpers.config_helpers import get_navidrome_config

        nav_config = get_navidrome_config()
        nav_client = None
        if nav_config:
            nav_client = NavidromeClient(
                base_url=nav_config.get("base_url"),
                username=nav_config.get("user"),
                password=nav_config.get("pass"),
                # ⚠️ THIS client is exempt from the import gate. The import
                # defers other work's incidental Subsonic traffic while it runs
                # (see services/navidrome/import_gate), so the import's own
                # client must be marked or it would defer ITSELF — every
                # getArtists/getAlbum returning {} and the import silently
                # discovering nothing.
                is_import=True,
            )

        # ── Remote Navidrome sync BEFORE the import ───────────────────────
        # Verified drain-and-wait. The import only asks for a scan when local
        # metadata is dirty or no successful-import checkpoint exists yet.
        remote_sync_ok = sync_remote_navidrome_before_import(
            nav_client,
            checkpoint_file=checkpoint_file,
            use_dirty_state=True,
            force=force_rescan,
        )
        if not remote_sync_ok:
            # FAIL SAFE: never import an unverified Navidrome view. Existing
            # local metadata is known-good and the checkpoint must not move.
            write_progress_with_current_artist(
                progress_file,
                "navidrome_scan",
                False,
                extra={
                    "status": "deferred",
                    "message": "Remote Navidrome scan could not be verified",
                    "reason": "remote scan not verified",
                    "exit_code": 0,
                },
            )
            log_unified(
                "Navidrome Import - DEFERRED (remote scan not verified); "
                "local metadata preserved and import checkpoint unchanged"
            )
            record_scan(
                "navidrome",
                "deferred",
                message="Navidrome import deferred: remote scan not verified",
            )
            return

        try:
            from services.scanning.reconciliation import (
                has_dirty_navidrome_metadata,
            )

            _metadata_dirty = bool(has_dirty_navidrome_metadata())
        except Exception:
            # Unknown is not "clean": force the full/reconciling path.
            _metadata_dirty = True

        checkpoint = load_scan_checkpoint(checkpoint_file)

        # Check scan marker — skip if nothing changed since the last SUCCESSFUL
        # import. Dirty local metadata forbids the skip: the import still has
        # to observe/confirm the corrected values.
        current_marker: int | None = None
        current_last_scan: Any = None
        if nav_client and not force_rescan and not _metadata_dirty:
            try:
                scan_status = nav_client.get_scan_status()
                if scan_status.get("success"):
                    current_marker = scan_status.get("count")
                    current_last_scan = scan_status.get("lastScan")
                    last_marker = checkpoint.get("last_successful_import_marker")
                    last_scan_ts = checkpoint.get("last_successful_import_ts")

                    # Skip only when BOTH the file-count marker and the last
                    # Navidrome scan timestamp are unchanged.
                    marker_unchanged = last_marker is not None and current_marker == last_marker
                    scan_unchanged = (
                        last_scan_ts is not None
                        and current_last_scan is not None
                        and str(last_scan_ts) == str(current_last_scan)
                    )
                    if marker_unchanged and scan_unchanged:
                        # Double-check: if DB has no tracks, don't skip
                        _db_has_tracks = True
                        try:
                            from db.engine import db_session
                            from sqlalchemy import text as sa_text
                            with db_session() as session:
                                _count = session.execute(sa_text("SELECT COUNT(*) FROM tracks")).scalar() or 0
                                _db_has_tracks = _count > 0
                        except Exception:
                            pass
                        if not _db_has_tracks:
                            logger.info("DB empty despite marker — forcing import")
                        else:
                            logger.info(
                                "Navidrome scan marker unchanged — skipping, nothing to import",
                                marker=current_marker,
                            )
                            write_progress_with_current_artist(
                                progress_file,
                                "navidrome_scan",
                                False,
                                extra={
                                    "status": "skipped",
                                    "message": "No new tracks since last successful import",
                                    "exit_code": 0,
                                },
                            )
                            log_unified("Navidrome Import - Skipped (no changes)")
                            return
            except Exception as exc:
                logger.debug("Could not check scan marker", error=str(exc))

        # The per-album fast-skip state stores the Navidrome scan marker. Fetch
        # it even when dirty metadata prevented the marker-based whole-import
        # skip above; an empty marker simply disables the per-album fast path.
        if nav_client and current_last_scan is None:
            try:
                _status = nav_client.get_scan_status()
                if _status.get("success"):
                    current_last_scan = _status.get("lastScan")
                    current_marker = _status.get("count")
            except Exception as exc:
                logger.debug("Could not read scan marker for album state", error=str(exc))
        _scan_marker = (
            str(current_last_scan) if current_last_scan not in (None, "") else ""
        )

        # Build artist index
        artist_map: dict[str, dict[str, Any]] = {}
        if nav_client:
            try:
                # Delta scan: only import artists whose albums/songs changed
                # since the previous SUCCESSFUL import. There is deliberately
                # NO fallback to the scan that just completed — that timestamp
                # describes the wrong baseline and can exclude the very changes
                # this import is meant to read.
                delta_since = None
                # A dirty local correction is not a reason to re-read every
                # unchanged artist. The correction is preserved in the DB and
                # will be confirmed when Navidrome actually changes; using the
                # delta index here avoids a full-library tracklist crawl on
                # every import while dirty rows exist.
                if not force_rescan:
                    delta_since = (
                    checkpoint.get("last_import_watermark_at")
                    or checkpoint.get("last_successful_import_ts")
                )

                if not force_rescan and delta_since is not None:
                    try:
                        from services.scanning.navidrome_service import build_delta_artist_index
                        delta_map = build_delta_artist_index(
                            nav_client,
                            delta_since,
                            page_size=int(os.environ.get("POPULARLR_IMPORT_PAGE_SIZE", "200")),
                        )
                        if delta_map:
                            artist_map = delta_map
                            logger.info(
                                "Navidrome delta index built",
                                changed_artists=len(delta_map),
                                since=delta_since,
                            )
                            log_unified(
                                f"Navidrome Import - Delta mode: {len(delta_map)} changed artists "
                                f"since {delta_since}"
                            )
                    except Exception as exc:
                        logger.warning(
                            "Delta artist index failed — falling back to full index",
                            error=str(exc),
                        )

                if not artist_map:
                    artist_map = nav_client.build_artist_index() or {}
            except Exception as exc:
                logger.error("Failed to build artist index", error=str(exc))

        artists = list(artist_map.items())
        total = len(artists)
        reset_album_dedupe()
        logger.info(
            "Navidrome import starting",
            artist_count=total,
            workers=workers,
        )

        start_index = 0

        if mode in {"resume", "resume_force"}:
            checkpoint = load_scan_checkpoint(checkpoint_file)
            last_artist = checkpoint.get("last_scanned_artist")

            if last_artist:
                for idx, (artist_name, _) in enumerate(artists):
                    if artist_name == last_artist:
                        start_index = idx + 1
                        break

        # ------------------------------------------------------------------
        # Parallel artist processing
        # ------------------------------------------------------------------
        _progress_lock = threading.Lock()
        _processed_count = [0]  # mutable for closure
        _stop_requested = [False]
        _cancelled = [False]
        _import_success = [True]
        #: Set when an artist import hit ``DatabaseUnavailable`` beyond the wait
        #: cap. The run is then DEFERRED/retryable, not a plain failure.
        _db_deferred = [False]
        #: Read-only counters for the delta run. The delta source
        #: (``getIndexes(ifModifiedSince)``) returns the FULL artist index after
        #: any scan, so a run can "consider" the whole library; these counters
        #: show how much of that was real re-import work versus a cheap skip.
        _run_stats = {"albums_skipped": 0, "albums_reimported": 0, "metadata_conflicts": 0}

        def _process_one(artist_name: str, info: dict[str, Any]) -> bool:
            """Import one artist. Returns True when it completed successfully."""
            if _stop_requested[0] or _db_deferred[0]:
                return False

            artist_id = info.get("id") if isinstance(info, dict) else None
            if not artist_id:
                return False

            _artist_ok = True
            try:
                _artist_result = _import_artist_with_db_wait(
                    lambda: scan_artist_to_db(
                        artist_name,
                        artist_id,
                        verbose=False,
                        force=force_rescan,
                        filter_missing=filter_missing,
                        diff_mode=not force_rescan and not _metadata_dirty,
                        client=nav_client,
                        freshness_verified=True,
                        dedupe_albums=True,
                        scan_marker=_scan_marker,
                    ),
                    artist_name=artist_name,
                    progress_file=progress_file,
                    stop_flag=_stop_requested,
                )
            except DatabaseUnavailable:
                if _cancelled[0] or is_stop_requested(progress_file):
                    return False
                if _db_deferred[0]:
                    return False
                # The outage outlasted the pause cap. This is not the artist's
                # failure: record the RUN as deferred and stop queueing more
                # artists into the unavailable database.
                _db_deferred[0] = True
                _import_success[0] = False
                _stop_requested[0] = True
                logger.warning(
                    "Artist import deferred — database unavailable beyond the "
                    "wait cap",
                    artist=artist_name,
                )
                return False
            if isinstance(_artist_result, dict):
                if _artist_result.get("success") is False:
                    _reason = _artist_result.get("reason")
                    # ⚠️ "NO ALBUMS FOR A KNOWN ARTIST" IS A PER-ARTIST DATA
                    # CONDITION, NOT A FAILED IMPORT. ``scan_artist_to_db``
                    # returns this when Navidrome's album fetch comes back empty
                    # for an artist the DB already holds (a rename, a transient
                    # API miss, a de-duplicated VA view). Treating it as a
                    # whole-run failure froze the successful-import checkpoint,
                    # so the delta baseline never advanced and every run restarted
                    # the same large artist set. The existing rows are preserved;
                    # a later scan simply reconsiders the artist. Only a genuine
                    # exception-driven failure blocks the watermark.
                    if _reason == "no_albums_for_known_artist":
                        logger.warning(
                            "Artist returned no Navidrome albums — rows preserved; "
                            "not blocking the successful-import checkpoint",
                            artist=artist_name,
                            reason=_reason,
                        )
                    else:
                        _artist_ok = False
                        _import_success[0] = False
                        logger.warning(
                            "Artist import did not complete — successful-import "
                            "checkpoint will not advance",
                            artist=artist_name,
                            reason=_reason,
                        )
                if int(_artist_result.get("metadata_conflicts") or 0) > 0:
                    # A preserved local correction is NOT a failed import: the
                    # verified Navidrome state was read and the dirty rows stay
                    # protected. Blocking the checkpoint here made every later
                    # import re-read the same artists forever (the reported
                    # repeated conflict/import loop).
                    logger.warning(
                        "Artist import preserved local corrections; checkpoint "
                        "advances, rows remain dirty until Navidrome confirms",
                        artist=artist_name,
                        conflicts=_artist_result.get("metadata_conflicts"),
                    )

            with _progress_lock:
                _processed_count[0] += 1
                idx = _processed_count[0]
                pct = int((idx / total) * 100) if total else 0
                if isinstance(_artist_result, dict):
                    _run_stats["albums_skipped"] += int(
                        _artist_result.get("albums_skipped") or 0
                    )
                    _run_stats["albums_reimported"] += int(
                        _artist_result.get("albums_reimported") or 0
                    )
                    _run_stats["metadata_conflicts"] += int(
                        _artist_result.get("metadata_conflicts") or 0
                    )

                write_progress_with_current_artist(
                    progress_file,
                    "navidrome_scan",
                    True,
                    current_artist=artist_name,
                    extra={
                        "status": "running",
                        "job_status": "RUNNING",
                        "processed_artists": idx,
                        "total_artists": total,
                        "percent_complete": pct,
                    },
                )
            return _artist_ok

        if workers > 1 and total > 1:
            # Parallel mode. Checkpoint only the CONTIGUOUS completed prefix:
            # completion order is nondeterministic, so saving whichever artist
            # finished last could skip a slow/failed earlier artist on resume.
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(_process_one, name, info): (idx, name)
                    for idx, (name, info) in enumerate(
                        artists[start_index:], start=start_index
                    )
                }
                _completed_indices: set[int] = set()
                _next_checkpoint_idx = start_index
                for future in concurrent.futures.as_completed(futures):
                    if is_stop_requested(progress_file):
                        _stop_requested[0] = True
                        _cancelled[0] = True
                        _import_success[0] = False
                        for f in futures:
                            f.cancel()
                        break
                    if _db_deferred[0]:
                        for f in futures:
                            if not f.running():
                                f.cancel()
                    _artist_ok = False
                    try:
                        _artist_ok = bool(future.result())
                    except concurrent.futures.CancelledError:
                        continue
                    except Exception as exc:
                        _import_success[0] = False
                        logger.error("Artist import failed", error=str(exc))
                    if not _artist_ok and not (
                        _db_deferred[0] or _cancelled[0] or _stop_requested[0]
                    ):
                        _import_success[0] = False
                    _idx, _name = futures[future]
                    if _artist_ok:
                        _completed_indices.add(_idx)
                        while _next_checkpoint_idx in _completed_indices:
                            save_artist_scan_checkpoint(
                                artists[_next_checkpoint_idx][0],
                                checkpoint_path=checkpoint_file,
                            )
                            _completed_indices.discard(_next_checkpoint_idx)
                            _next_checkpoint_idx += 1
        else:
            # Serial mode (resume or forced)
            for index, (artist_name, info) in enumerate(
                artists[start_index:], start=start_index + 1
            ):
                if is_stop_requested(progress_file):
                    _import_success[0] = False
                    _cancelled[0] = True
                    break
                try:
                    _artist_ok = bool(_process_one(artist_name, info))
                    if _artist_ok:
                        save_artist_scan_checkpoint(
                            artist_name,
                            checkpoint_path=checkpoint_file,
                        )
                    else:
                        if not (_db_deferred[0] or _cancelled[0]):
                            _import_success[0] = False
                        logger.error(
                            "Artist import did not complete — stopping before later artists",
                            artist=artist_name,
                        )
                        break
                except Exception as exc:
                    # ONE artist's genuine failure makes the run PARTIAL, not
                    # FAILED: the other artists imported successfully.
                    _import_success[0] = False
                    logger.error(
                        "Artist import failed",
                        artist=artist_name,
                        error=str(exc),
                    )
                    break
                if _db_deferred[0]:
                    break

        # Read-only delta summary. A large "considered" count is NOT the same as
        # a large amount of work: most albums are skipped unchanged once the
        # fingerprint is stable. This line makes the difference measurable before
        # anyone changes the delta source.
        log_unified(
            f"[NAVIDROME_IMPORT] Delta run: {total} artist(s) considered · "
            f"{_run_stats['albums_reimported']} album(s) re-imported · "
            f"{_run_stats['albums_skipped']} album(s) skipped unchanged · "
            f"{_run_stats['metadata_conflicts']} preserved conflict(s)"
        )
        logger.info(
            "Navidrome import run summary",
            artists_considered=total,
            albums_reimported=_run_stats["albums_reimported"],
            albums_skipped=_run_stats["albums_skipped"],
            metadata_conflicts=_run_stats["metadata_conflicts"],
        )
        # Read-only: where the CALLS went. This is the number that decides
        # whether a native-API/bulk-read migration is worth it — a full-index
        # "delta" shows up here as thousands of getAlbum calls, not as slow code.
        try:
            _api_summary = (
                nav_client.format_api_call_stats() if nav_client is not None else ""
            )
            if _api_summary:
                log_unified(f"[NAVIDROME_IMPORT] Navidrome API: {_api_summary}")
                logger.info("Navidrome API call summary", summary=_api_summary)
        except Exception as _stats_exc:
            logger.debug("Navidrome API summary failed", error=str(_stats_exc))

        if not _import_success[0]:
            if _cancelled[0]:
                _status, _job_status = "stopped", "CANCELLED"
                _message = "Import cancelled by user"
            elif _db_deferred[0]:
                # Every unprocessed artist was blocked by the database, not by
                # its own data. Retryable — do NOT paint the run red.
                _status, _job_status = "deferred", "DEFERRED"
                _message = (
                    "Navidrome import paused — the database was unavailable; "
                    "it will retry"
                )
            else:
                _status, _job_status = "partial", "PARTIAL_FAILURE"
                _message = "One or more artist imports failed"
            write_progress_with_current_artist(
                progress_file,
                "navidrome_scan",
                False,
                extra={
                    "status": _status,
                    "job_status": _job_status,
                    "message": _message,
                    "exit_code": 1,
                },
            )
            log_unified(
                f"Navidrome Import - {_status.upper()}; checkpoint NOT advanced "
                "so the next run retries the incomplete reconciliation"
            )
            try:
                record_scan("navidrome", _status, message=_message)
            except Exception as exc:
                # Recording the outcome must not turn it into a failure.
                logger.warning(
                    "Could not record Navidrome import status",
                    status=_status,
                    error=str(exc),
                )
            return

        clear_scan_checkpoint(checkpoint_file)

        # Save the SUCCESSFUL-import checkpoint. The marker/timestamp describe
        # the last completed and committed import, never a scan that merely ran.
        if nav_client and not force_rescan:
            try:
                if current_marker is None or current_last_scan is None:
                    scan_status = nav_client.get_scan_status()
                    if current_marker is None:
                        current_marker = scan_status.get("count")
                    if current_last_scan is None:
                        current_last_scan = scan_status.get("lastScan")

                marker_extra: dict[str, Any] = {}
                if current_marker is not None:
                    marker_extra["last_successful_import_marker"] = current_marker
                    marker_extra["scan_marker"] = current_marker
                if current_last_scan is not None:
                    marker_extra["last_successful_import_ts"] = str(current_last_scan)
                    marker_extra["last_scan_ts"] = str(current_last_scan)
                marker_extra["last_successful_import_at"] = datetime.now().isoformat()
                # Advance an independent wall-clock watermark after a COMMITTED
                # import. Navidrome's lastScan does not move when its own scan
                # fails/defer, which made every run re-read the same delta
                # window forever. The server scan timestamp is still stored for
                # the unchanged-skip check.
                marker_extra["last_import_watermark_at"] = _import_watermark_started_at
                if current_last_scan is not None:
                    marker_extra["last_navidrome_scan_ts"] = str(current_last_scan)

                # A successful import makes previously rejected playlist IDs
                # worth retrying: the mapping may have been refreshed.
                try:
                    from services.playlists.song_id_reconciliation import (
                        clear_playlist_song_rejections,
                        server_key,
                    )

                    clear_playlist_song_rejections(server_key(nav_client))
                except Exception as exc:
                    logger.debug("Playlist rejection retry reset failed", error=str(exc))

                if marker_extra:
                    save_artist_scan_checkpoint(
                        "__marker__",
                        checkpoint_path=checkpoint_file,
                        extra=marker_extra,
                    )
            except Exception as exc:
                logger.debug("Could not save successful-import checkpoint", error=str(exc))

        write_progress_with_current_artist(
            progress_file,
            "navidrome_scan",
            False,
            extra={"status": "complete", "job_status": "COMPLETED", "exit_code": 0},
        )

        log_unified("Navidrome Import - Complete")
        record_scan("navidrome", "completed", message="Navidrome import complete")

    except DatabaseUnavailable as exc:
        # INFRASTRUCTURE, not an import failure. Defer (retryable) so the
        # dashboard says "Deferred" instead of a red "Failed".
        logger.warning(
            "Navidrome import deferred — database unavailable", error=str(exc)
        )
        write_progress_with_current_artist(
            progress_file,
            "navidrome_scan",
            False,
            extra={
                "status": "deferred",
                "job_status": "DEFERRED",
                "message": f"Database unavailable: {exc}",
                "exit_code": 1,
            },
        )
        try:
            record_scan(
                "navidrome",
                "deferred",
                message=f"Navidrome import deferred — database unavailable: {exc}",
            )
        except Exception as record_exc:
            logger.warning(
                "Could not record deferred Navidrome import", error=str(record_exc)
            )
        return
    except Exception as exc:
        logger.exception("Navidrome import scan failed", error=str(exc))
        record_scan("navidrome", "failed", message=f"Navidrome import failed: {exc}")

        write_progress_with_current_artist(
            progress_file,
            "navidrome_scan",
            False,
            extra={"status": "error", "job_status": "FAILED", "error": str(exc), "exit_code": 1},
        )
        raise

    finally:
        os.environ.pop("SPTNR_SKIP_SINGLES", None)