"""Cooperative cancellation for ONE artist inside a full-library scan.

WHY THIS EXISTS
---------------
``_bounded_call_report`` runs each artist's pipeline on a daemon thread and
``join``s it with a wall-clock budget:

    thread.start()
    thread.join(timeout=seconds)
    if thread.is_alive():
        return {"abandoned": True, ...}   # <-- the thread is STILL RUNNING

The loop then moves to the next artist, so the abandoned worker keeps going.
That is pure downside: the artist is reported as skipped, yet it continues
consuming the DB connection pool, the shared HTTP rate limiter and CPU —
which makes the NEXT artist more likely to time out too. Probed with the real
``_bounded_call_report``: 8 slow artists produced 8 concurrent pipelines with
7 still alive after the loop finished.

WAITING IS NOT THE FIX
----------------------
"A genuinely hung call never returns", so ``join``ing without a timeout would
reintroduce the frozen scan the budget exists to prevent. The fix is to tell
the orphan to STOP at its next safe checkpoint, and to bound how many orphans
can pile up if it never reaches one.

WHY A SEPARATE REGISTRY (and not the existing stop flag)
--------------------------------------------------------
``scan_state.is_stop_requested`` is the USER's Stop button: it halts the whole
scan. Reusing it would make abandoning one artist abort all 58. This registry
is per-artist and internal, so cancelling the straggler never touches the
user's intent.

The check site is the album loop in ``run_scan`` — the same boundary the user
stop flag already uses. That is the coarsest safe point where in-flight work
for the current album has completed and the next album has not started, so
unwinding there cannot corrupt the DB or leave a half-written album.
"""

from __future__ import annotations

import threading
from typing import Any

__all__ = [
    "begin_scan",
    "current_epoch",
    "request_cancel",
    "is_cancelled",
    "clear_artist",
    "reset",
    "cancelled_artists",
    "register_cancel_token",
    "unregister_cancel_token",
]

#: Guard for every piece of shared state below.
_LOCK = threading.Lock()

#: Normalised artist keys cancelled in the CURRENT scan.
_cancelled: set[str] = set()

#: Work-cancel tokens (``services.scan_work_cancel.CancelToken``) bound to an
#: artist's running pipeline. ``request_cancel`` sets them so a worker blocked
#: inside a provider wait (MusicBrainz queue poll, breaker delay, retry sleep)
#: unwinds instead of waiting out the whole breaker window — the stall watchdog
#: cancels an artist precisely when it is stuck in one of those waits.
_ARTIST_TOKENS: dict[str, set[Any]] = {}

#: Bumped by ``begin_scan``. Cancellations carry the epoch they were raised
#: in, so a straggler from a previous scan cannot cancel a same-named artist
#: in a new one (artist names repeat across runs; a stale event must not leak).
_epoch: int = 0


def _key(artist: str | None) -> str:
    """Normalise an artist for comparison (case/punctuation-insensitive)."""
    return str(artist or "").strip().casefold()


def register_cancel_token(artist: str | None, token: Any) -> None:
    """Attach a work-cancel token to *artist* for the current scan.

    If the artist is ALREADY cancelled, the token is set immediately so a
    worker that registers late still unwinds at its next checkpoint.
    """
    key = _key(artist)
    if not key or token is None:
        return
    with _LOCK:
        _ARTIST_TOKENS.setdefault(key, set()).add(token)
        cancelled_now = key in _cancelled
    if cancelled_now:
        try:
            token.set()
        except Exception:
            pass


def unregister_cancel_token(artist: str | None, token: Any) -> None:
    """Detach a token once its artist pipeline has finished."""
    key = _key(artist)
    if not key or token is None:
        return
    with _LOCK:
        tokens = _ARTIST_TOKENS.get(key)
        if tokens is None:
            return
        tokens.discard(token)
        if not tokens:
            _ARTIST_TOKENS.pop(key, None)


def begin_scan() -> int:
    """Start a new scan generation, clearing any previous cancellations.

    Returns the new epoch. Call once when a full-library scan starts, so
    cancellations from a previous run cannot bleed into this one.
    """
    global _epoch
    with _LOCK:
        _epoch += 1
        _cancelled.clear()
        _ARTIST_TOKENS.clear()
        return _epoch


def current_epoch() -> int:
    """Return the current scan generation without changing it."""
    with _LOCK:
        return _epoch


def request_cancel(artist: str | None, epoch: int | None = None) -> bool:
    """Ask the pipeline for *artist* to stop at its next checkpoint.

    Returns True when the request was recorded. ``epoch`` is the value
    :func:`begin_scan` returned for the scan this artist belongs to; when
    supplied it must still be current, so a late straggler cannot cancel an
    artist in a newer scan. Pass ``None`` to always record.

    Registered work-cancel tokens are set as well, so a worker blocked in a
    cancellable wait wakes immediately instead of waiting out a breaker window.
    """
    key = _key(artist)
    if not key:
        return False
    with _LOCK:
        if epoch is not None and epoch != _epoch:
            return False
        _cancelled.add(key)
        tokens = tuple(_ARTIST_TOKENS.get(key) or ())
    for token in tokens:
        try:
            token.set()
        except Exception:
            pass
    return True


def is_cancelled(artist: str | None) -> bool:
    """True when *artist* has been asked to stop in the current scan."""
    key = _key(artist)
    if not key:
        return False
    with _LOCK:
        return key in _cancelled


def clear_artist(artist: str | None) -> None:
    """Forget one artist's cancellation (its worker has unwound)."""
    key = _key(artist)
    if not key:
        return
    with _LOCK:
        _cancelled.discard(key)


def cancelled_artists() -> set[str]:
    """Snapshot of the currently-cancelled artist keys (diagnostics/tests)."""
    with _LOCK:
        return set(_cancelled)


def reset() -> None:
    """Drop all cancellation state and the epoch (tests, hard resets)."""
    global _epoch
    with _LOCK:
        _cancelled.clear()
        _ARTIST_TOKENS.clear()
        _epoch = 0
