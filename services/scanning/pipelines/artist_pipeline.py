"""Artist-level scan pipeline.

This wraps the existing artist pipeline implementation so routes can call a
stable service function without importing old helpers directly.
"""

from __future__ import annotations

import os
from typing import Any

import structlog

from helpers.logging_config import log_unified

logger = structlog.get_logger(__name__)

#: How long a targeted artist scan waits for PostgreSQL before it is deferred.
_DB_OUTAGE_MAX_WAIT_SECONDS = float(
    os.environ.get("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "600") or 600
)


def _mark_retry(artist_name: str) -> None:
    """Close the interrupted attempt as deferred before retrying it."""
    try:
        from services.scanning.scan_history_service import record_scan

        record_scan(
            "artist",
            "deferred",
            message="Database unavailable — retrying this artist",
            artist=artist_name,
        )
    except Exception:
        pass


def _defer_artist_scan(artist_name: str, message: str) -> None:
    """Record a database outage as DEFERRED, never as a scan failure."""
    log_unified(
        f"🟦 Artist scan deferred for '{artist_name}': database unavailable "
        f"({message}) — it will retry on the next scan"
    )
    try:
        from services.popularity.progress_tracker import (
            finish as _tracker_finish,
            update as _tracker_update,
        )

        _tracker_finish(success=False)
        _tracker_update(
            stage="deferred", message="Database unavailable — scan will retry"
        )
    except Exception:
        pass
    try:
        from services.scanning.scan_state import (
            get_scan_progress_path,
            write_progress_with_current_artist,
        )

        write_progress_with_current_artist(
            get_scan_progress_path("popularity_scan"),
            "popularity_scan",
            False,
            current_artist=artist_name,
            extra={
                "status": "deferred",
                "mode": "popularity_scan",
                "message": "Database unavailable — scan will retry",
                "exit_code": 0,
            },
        )
    except Exception:
        pass
    try:
        from services.scanning.scan_history_service import record_scan

        record_scan(
            "artist",
            "deferred",
            message=f"Artist scan deferred: {message}",
            artist=artist_name,
        )
    except Exception:
        pass


def run_artist_pipeline(
    artist_name: str,
    force: bool = False,
    **scan_options: Any,
) -> Any:
    """Run the complete scan pipeline for one artist.

    Delegates to ``services.scanning.pipeline.run_artist_scan_pipeline``,
    which swallows most per-artist errors internally (a single artist must
    never abort a full library scan).  Any exception that DOES escape is a
    genuine bug — surface it with context instead of silently swallowing it.

    ⚠️ A DATABASE RESTART IS INFRASTRUCTURE, NOT THIS ARTIST'S FAILURE.
    The full-library loop already pauses and retries the same artist; the
    targeted path did not, so a Postgres restart during a targeted scan was
    recorded as ``Artist pipeline crashed`` / ``Scan failed``. Retry here too,
    and once the outage cap is reached record ``deferred`` (the album skip
    gates then retry the work) instead of a failure.
    """
    try:
        from services.scanning.pipeline import run_artist_scan_pipeline
        from db.engine import (
            DatabaseUnavailable,
            is_db_outage_active,
            wait_for_db_available,
        )
    except Exception:
        # Engine import must exist; fall back to the original single attempt.
        from services.scanning.pipeline import run_artist_scan_pipeline

        return run_artist_scan_pipeline(
            artist_name,
            force=force,
            scan_options=scan_options,
        )

    while True:
        if is_db_outage_active():
            log_unified(
                f"[SCAN_PIPELINE] Database unavailable before '{artist_name}' — "
                "pausing, then retrying"
            )
            if not wait_for_db_available(
                timeout_seconds=_DB_OUTAGE_MAX_WAIT_SECONDS
            ):
                _defer_artist_scan(
                    artist_name, "database did not recover within the wait cap"
                )
                return
        try:
            result = run_artist_scan_pipeline(
                artist_name,
                force=force,
                scan_options=scan_options,
            )
            if is_db_outage_active():
                # The pipeline swallowed the outage; retry this artist rather
                # than letting the route record a completed scan.
                _mark_retry(artist_name)
                if not wait_for_db_available(
                    timeout_seconds=_DB_OUTAGE_MAX_WAIT_SECONDS
                ):
                    _defer_artist_scan(
                        artist_name,
                        "database did not recover within the wait cap",
                    )
                    return None
                continue
            return result
        except DatabaseUnavailable as exc:
            log_unified(
                f"[SCAN_PIPELINE] Database unavailable during '{artist_name}' — "
                "pausing, then retrying the same artist"
            )
            _mark_retry(artist_name)
            if not wait_for_db_available(
                timeout_seconds=_DB_OUTAGE_MAX_WAIT_SECONDS
            ):
                _defer_artist_scan(artist_name, str(exc))
                return
            continue
        except Exception as exc:
            log_unified(f"❌ Artist scan failed for {artist_name}: {exc}")
            logger.error(
                "Artist pipeline crashed",
                artist=artist_name,
                error=str(exc),
                exc_info=True,
            )
            raise
