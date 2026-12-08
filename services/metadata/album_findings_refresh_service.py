"""Re-derive an album's local findings after a download import.

WHY THIS EXISTS
---------------
When a downloaded track lands, the album's LOCAL facts go stale:

  * a duplicate that only appeared once the copy arrived has no Keep/Delete
    verdict until something asks again;
  * the missing-track list still contains the track that was just imported.

Both are cheap, DATABASE-ONLY reads (``find_duplicate_tracks`` and the heal in
``get_missing_tracks_from_db``), which is why this exists instead of running the
full ``run_album_pipeline``:

    * the album pipeline starts with a NAVIDROME IMPORT, and Navidrome only
      learns about a new file when IT re-scans. Triggering it immediately after
      an import therefore usually matches nothing and logs
      "No album matched the filter" — a scan that silently does nothing.
    * it costs a MusicBrainz import + popularity scoring + album-type lookup per
      track, when all that is wanted is the badge.

⚠️ ``find_duplicate_tracks`` is NOT entirely network-free: when a duplicate
group exists and the release's own track length is not already stored, it
fetches the release tracklist to settle which copy is the right length. That is
one cached request per album, not per track, and it is the same request the
album page would make.

DEBOUNCING
----------
An album import is N tracks, so this is called N times. A refresh per track
would re-score the whole album N times. Instead one ``threading.Timer`` per
album is reset on each call, so only the LAST track of a burst triggers the
work — the same "latest wins" coalescing ``album_file_sync_service`` uses for
album saves, expressed as a debounce because there is no payload to replace.

The map is process-local, which is harmless here: two workers each scheduling a
refresh means the work runs twice, not that it runs wrong. Everything it reads
and writes is idempotent.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

__all__ = ["schedule_album_findings_refresh", "refresh_album_findings"]

#: How long to wait after the LAST import for this album before refreshing.
#: Long enough that a multi-track import collapses into one run; short enough
#: that the badge is there by the time the user looks.
DEBOUNCE_SECONDS = 20.0

_state_lock = threading.Lock()

#: album key -> the pending timer.
_timers: dict[tuple[str, str], threading.Timer] = {}

#: album key -> monotonic time of the last completed refresh (for the log).
_last_run: dict[tuple[str, str], float] = {}


def _key(artist: str, album: str) -> tuple[str, str]:
    return (str(artist or "").strip().casefold(), str(album or "").strip().casefold())


def refresh_album_findings(artist: str, album: str) -> dict[str, Any]:
    """Recompute the album's duplicate verdicts and heal its missing list.

    Database-only. Never raises: a failure here must not affect the import that
    scheduled it.
    """
    artist = str(artist or "").strip()
    album = str(album or "").strip()
    stats: dict[str, Any] = {"duplicates": 0, "missing_healed": None}
    if not artist or not album:
        return stats

    started = time.monotonic()
    try:
        from services.metadata.album_missing_service import (
            find_duplicate_tracks,
            get_missing_tracks_from_db,
        )

        # 1. Duplicate verdicts. This function persists the recommendation onto
        #    every row, which is what makes the badge appear without the page
        #    having to re-score the album.
        try:
            found = find_duplicate_tracks(artist, album) or {}
            groups = found.get("duplicates") or []
            stats["duplicates"] = len(groups)
        except Exception as exc:
            logger.debug(
                "Duplicate refresh after import failed",
                artist=artist, album=album, error=str(exc),
            )

        # 2. The missing list still contains the track just imported. This
        #    reader heals against the library and deletes the rows it proves are
        #    now owned.
        try:
            before = stats.get("missing_remaining")
            after = get_missing_tracks_from_db(artist, album) or {}
            stats["missing_remaining"] = len(after.get("missing") or [])
            if before is not None:
                stats["missing_healed"] = int(before) - int(stats["missing_remaining"])
        except Exception as exc:
            logger.debug(
                "Missing-list refresh after import failed",
                artist=artist, album=album, error=str(exc),
            )

        elapsed = time.monotonic() - started
        with _state_lock:
            _last_run[_key(artist, album)] = time.monotonic()
        logger.info(
            "Album findings refreshed after import",
            artist=artist,
            album=album,
            duplicate_groups=stats["duplicates"],
            missing_remaining=stats.get("missing_remaining"),
            seconds=round(elapsed, 2),
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug(
            "Album findings refresh failed",
            artist=artist, album=album, error=str(exc),
        )
    return stats


def _fire(artist: str, album: str) -> None:
    key = _key(artist, album)
    with _state_lock:
        _timers.pop(key, None)
    try:
        refresh_album_findings(artist, album)
    except Exception:
        pass


def schedule_album_findings_refresh(artist: str, album: str) -> bool:
    """Debounce a findings refresh for one album. Returns True when scheduled.

    Call after a download import lands. Repeated calls for the same album reset
    the timer, so a 20-track import runs the refresh ONCE, after the last track.
    """
    artist = str(artist or "").strip()
    album = str(album or "").strip()
    if not artist or not album:
        return False
    try:
        key = _key(artist, album)
        with _state_lock:
            existing = _timers.pop(key, None)
            if existing is not None:
                existing.cancel()
            timer = threading.Timer(
                DEBOUNCE_SECONDS, _fire, args=(artist, album)
            )
            timer.daemon = True
            _timers[key] = timer
            timer.start()
        return True
    except Exception as exc:
        logger.debug(
            "Could not schedule album findings refresh",
            artist=artist, album=album, error=str(exc),
        )
        return False


def cancel_pending_refreshes() -> None:
    """Cancel every scheduled refresh (test/teardown helper)."""
    with _state_lock:
        for timer in _timers.values():
            try:
                timer.cancel()
            except Exception:
                pass
        _timers.clear()
