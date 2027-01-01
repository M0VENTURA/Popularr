"""Request-scoped priority markers for user-facing and background work.

Browser requests run with this ContextVar set to True. Background scan, queue
and scheduler threads do not inherit the request context, so they see False.

MusicBrainz requests are scheduled in tiers:
    1. WebUI tasks (browser requests)
    2. Download queue tasks
    3. Background scans / maintenance
    4. Background release discovery (optional new-release finder)

The tier is carried by a ContextVar so a download-queue worker can mark its
whole cycle as tier 2 while WebUI requests stay tier 1.  Tier 4 is used only
when a background task (current tier 3) performs new-release discovery, so an
optional discovery run yields behind ordinary scan work.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

PRIORITY_WEBUI = 1
PRIORITY_DOWNLOAD_QUEUE = 2
PRIORITY_BACKGROUND_SCAN = 3
PRIORITY_BACKGROUND_RELEASE_DISCOVERY = 4

_FOREGROUND: ContextVar[bool] = ContextVar("popularr_foreground", default=False)
_PRIORITY: ContextVar[int] = ContextVar(
    "popularr_musicbrainz_priority", default=PRIORITY_BACKGROUND_SCAN
)
_FOREGROUND_SCOPE: ContextVar[str] = ContextVar(
    "popularr_foreground_scope", default=""
)
#: When True, a browser request's MusicBrainz lookups keep their WebUI turn
#: priority but do NOT publish the global foreground lease that pauses every
#: background (scan / cover-detection) queue row. See ``without_foreground_lease``.
_FOREGROUND_LEASE_SUPPRESSED: ContextVar[bool] = ContextVar(
    "popularr_foreground_lease_suppressed", default=False
)


def is_foreground() -> bool:
    try:
        return bool(_FOREGROUND.get())
    except Exception:
        return False


def set_foreground(enabled: bool = True) -> Token[bool]:
    return _FOREGROUND.set(bool(enabled))


def reset_foreground(token: Token[bool]) -> None:
    try:
        _FOREGROUND.reset(token)
    except Exception:
        pass


def current_priority() -> int:
    """Numeric MusicBrainz scheduling tier for the current execution context."""
    if is_foreground():
        return PRIORITY_WEBUI
    try:
        return int(_PRIORITY.get() or PRIORITY_BACKGROUND_SCAN)
    except Exception:
        return PRIORITY_BACKGROUND_SCAN


@contextmanager
def priority_mode(priority: int = PRIORITY_BACKGROUND_SCAN) -> Iterator[None]:
    token = _PRIORITY.set(int(priority))
    try:
        yield
    finally:
        try:
            _PRIORITY.reset(token)
        except Exception:
            pass


@contextmanager
def lowest_priority_if_background() -> Iterator[None]:
    """Yield at tier 4 for optional discovery started by background work.

    A WebUI request (tier 1) and a download-queue worker (tier 2) keep their
    own priority: the user is waiting on those.  Only ordinary background work
    (tier 3) drops to the lowest tier, so discovery yields behind popularity
    scans and other maintenance.
    """
    if current_priority() == PRIORITY_BACKGROUND_SCAN:
        with priority_mode(PRIORITY_BACKGROUND_RELEASE_DISCOVERY):
            yield
        return
    yield


def begin_foreground_request_scope() -> str:
    """Start a browser-request lifetime scope; returns its shared-state token.

    The shared lease is only published lazily when the request first touches
    MusicBrainz, so opening the dashboard does not pause background work.
    """
    token = uuid.uuid4().hex
    _FOREGROUND_SCOPE.set(token)
    return token


def current_foreground_request_token() -> str:
    try:
        return str(_FOREGROUND_SCOPE.get() or "")
    except Exception:
        return ""


def end_foreground_request_scope(
    token: str | None = None, *, grace_seconds: float = 0.0
) -> None:
    token = str(token or "").strip()
    if not token:
        token = current_foreground_request_token()
    _FOREGROUND_SCOPE.set("")
    if not token:
        return
    try:
        from services.musicbrainz_priority import release_foreground_scope

        release_foreground_scope(token, grace_seconds=grace_seconds)
    except Exception:
        pass


def foreground_lease_suppressed() -> bool:
    """True inside ``without_foreground_lease()``."""
    try:
        return bool(_FOREGROUND_LEASE_SUPPRESSED.get())
    except Exception:
        return False


@contextmanager
def without_foreground_lease() -> Iterator[None]:
    """Keep WebUI turn priority but do not PAUSE background MusicBrainz work.

    ⚠️ PAGES THAT LOOK UP MUSICBRAINZ ON LOAD MUST NOT PARK THE SCAN.

    Reported (musicbrainz log): priority-3 cover-detection / scan lookups sat
    ``pending`` 30-60 s with ``running=False`` and ``breaker_remaining_s=0.0``
    — the queue was idle, not busy. The dispatcher refuses to claim any
    priority>1 row while ``foreground_scope_active()`` is true, and every
    browser request that touches MusicBrainz publishes that lease for its
    lifetime + 5 s grace. The album page's ``album_duration_checks`` runs two
    MusicBrainz lookups on EVERY page load, so simply browsing albums parked
    the scan for as long as the pages kept loading.

    Inside this scope the lookups stay tier 1 (they still win every scheduling
    turn over background work) but no global foreground lease is published, so
    the dispatcher can keep claiming background rows in between.
    """
    token = _FOREGROUND_LEASE_SUPPRESSED.set(True)
    try:
        yield
    finally:
        try:
            _FOREGROUND_LEASE_SUPPRESSED.reset(token)
        except Exception:
            pass


@contextmanager
def foreground_mode(enabled: bool = True) -> Iterator[None]:
    token = set_foreground(enabled)
    try:
        yield
    finally:
        reset_foreground(token)
