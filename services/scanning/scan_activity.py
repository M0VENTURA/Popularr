"""Read-only "is a scan running?" helpers for BACKGROUND MusicBrainz work.

The metadata heal, queue release matching and the scan itself all share the
deployment-wide 1 req/s MusicBrainz budget (``services.infrastructure.
api_rate_limiter``). A background caller that keeps working during a scan
consumes that budget, so the scan's release lookups queue behind it — and the
combined traffic is what pushes MusicBrainz into 503s and opens the circuit
breaker mid-scan.

The scan rows live in ``scan_states``, the same state /api/scan-progress serves,
so this module needs no new storage. It is deliberately read-only: a background
worker must never clear a scan row it does not own.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

#: Scans that use MusicBrainz, or that must be allowed to finish without a
#: background MB caller competing for the shared budget. ``navidrome_scan`` is
#: included because it can run for a long time and its import is the work the
#: user is waiting on; ``essentia_mood_scan`` is not an MB consumer and is
#: deliberately absent.
SCAN_TYPES = (
    "full_scan",
    "library",
    "library_scan",
    "popularity_scan",
    "metadata_lookup_scan",
    "genre_scan",
    "navidrome_scan",
    "singles_scan",
    "combined_scan",
)

#: An ``is_running`` row that has not been refreshed for this long is a
#: leftover from a crashed worker, not a live scan. Every pipeline writes
#: progress far more often than this (album boundaries, stage changes); the
#: generous window is only there so a long remote-scan wait is not mistaken
#: for a dead row.
STALE_AFTER_SECONDS = 6 * 60 * 60


def _state_is_fresh(state: dict) -> bool:
    session_id = state.get("session_id")
    if session_id:
        from services.scanning.scan_session_service import session_is_live

        return session_is_live(str(session_id))
    raw = state.get("last_updated")
    if not raw:
        # No timestamp is no evidence of life — the same rule as
        # ``scan_state.scan_state_is_live`` (the two used to disagree).
        return False
    try:
        stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - stamp) <= timedelta(
            seconds=STALE_AFTER_SECONDS
        )
    except Exception:
        return False


def active_scan_types(*, scan_types: tuple[str, ...] = SCAN_TYPES) -> set[str]:
    """The currently-running scan types among ``scan_types``.

    A DB read failure returns nothing rather than raising: this is a
    best-effort background gate, and the worker's own DB handling is the
    authority for a genuine outage.
    """
    from services.scanning.scan_state import (
        get_scan_progress_path,
        read_progress_file,
    )

    active: set[str] = set()
    for scan_type in scan_types:
        try:
            state = read_progress_file(get_scan_progress_path(scan_type))
        except Exception:
            continue
        if state.get("is_running") and _state_is_fresh(state):
            active.add(scan_type)
    return active


def scan_is_running(*, scan_types: tuple[str, ...] = SCAN_TYPES) -> bool:
    """True when any of ``scan_types`` is running and fresh."""
    return bool(active_scan_types(scan_types=scan_types))


def wait_for_scans_to_finish(
    *,
    timeout_seconds: float | None = None,
    poll_seconds: float = 15.0,
    scan_types: tuple[str, ...] = SCAN_TYPES,
) -> bool:
    """Block until no scan is running, or ``timeout_seconds`` elapses.

    Returns True when the gate is clear, False on timeout. The scan always wins:
    a background caller that times out should skip its pass rather than start
    competing for the MusicBrainz budget.
    """
    deadline = (
        None
        if timeout_seconds is None
        else time.monotonic() + max(0.0, float(timeout_seconds))
    )
    while scan_is_running(scan_types=scan_types):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(max(0.25, float(poll_seconds)))
    return True
