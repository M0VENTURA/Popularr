"""Legacy compatibility facade over the DB-backed scan lease registry.

Historically this module held a host-local advisory file lock for the lifetime
of a scan. Mutual exclusion now lives in ``scan_leases`` (see
``services.scanning.scan_session_service``), shared across every worker and
host. This module keeps the old function names for callers/tests that have not
migrated to session claims yet; the process-local ``_handles`` map only records
which session id *this* process must release.
"""

from __future__ import annotations

import threading
from typing import Any

from services.scanning.scan_session_service import (
    claim_legacy_lock,
    release_scan_session,
)

_DEFAULT_LOCK = "global"
_handles: dict[str, Any] = {}
_guard = threading.Lock()


def try_acquire_scan_lock(name: str = _DEFAULT_LOCK) -> bool:
    """Claim the named scan-family lease; False when another session holds it."""
    key = str(name or _DEFAULT_LOCK)
    with _guard:
        if key in _handles:
            return False
        session_id = claim_legacy_lock(key)
        if not session_id:
            return False
        _handles[key] = session_id
        return True


def release_scan_lock(name: str = _DEFAULT_LOCK) -> None:
    """Release the named lease if this process holds it. Safe to call twice."""
    key = str(name or _DEFAULT_LOCK)
    with _guard:
        session_id = _handles.pop(key, None)
    if session_id:
        release_scan_session(session_id)


def try_acquire_scan_start_lock() -> bool:
    """Try to become THE running global scan. False if another holds it."""
    return try_acquire_scan_lock(_DEFAULT_LOCK)


def release_scan_start_lock() -> None:
    """Release the global scan-family lease."""
    release_scan_lock(_DEFAULT_LOCK)
