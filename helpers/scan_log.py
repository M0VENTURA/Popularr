"""Unified scan-log events, heartbeat, warning aggregation and result blocks.

This is the presentation layer for the scan log. It deliberately does NOT change
any matching/scoring/genre/playlist rule; it only gives the pipeline one place
to emit a stable event name, structured context and readable wording.

Normal level (INFO) answers: what is running, what completed, what was saved and
which playlists changed. ``log_scan_detail`` keeps the decision evidence in
DEBUG, next to the progress line it belongs to.
"""

from __future__ import annotations

import re
import sys
import threading
import time
import traceback
from typing import Any, Callable

import structlog

logger = structlog.get_logger(__name__)

#: Context keys whose VALUES are never written to the log.
_SENSITIVE_KEY_RE = re.compile(
    r"token|password|secret|api[_-]?key|authorization|cookie|session", re.I
)
_URL_CREDENTIALS_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_INLINE_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|token|secret|api[_-]?key)\s*[=:]\s*\S+"
)


def _redact_inline(text: str) -> str:
    text = _URL_CREDENTIALS_RE.sub("://***@", text)
    return _INLINE_SECRET_RE.sub(lambda m: f"{m.group(1)}=***", text)

_INFO = "info"
_WARN = "warn"
_ERROR = "error"
_DEBUG = "debug"


def _safe_value(value: Any) -> str:
    text = repr(value) if isinstance(value, str) else str(value)
    if len(text) > 300:
        text = text[:297] + "..."
    text = _redact_inline(text)
    return text.replace("\n", " ").replace("\r", " ")


def _context_suffix(event: str, context: dict[str, Any]) -> str:
    parts: list[str] = []
    if event:
        parts.append(f"event={event}")
    for key, value in context.items():
        if value is None or value == "":
            continue
        name = str(key)
        if _SENSITIVE_KEY_RE.search(name):
            value = "***"
        parts.append(f"{name}={_safe_value(value)}")
    return " (" + ", ".join(parts) + ")" if parts else ""


def log_event(
    event: str,
    message: str,
    *,
    level: str = _INFO,
    debug: bool = False,
    include_context: bool = True,
    **context: Any,
) -> None:
    """Emit one stable scan event, fail-safe.

    ``debug=True`` routes to ``log_scan_detail`` (DEBUG only). INFO/WARN/ERROR
    lines go to the unified log with a bracketed severity prefix; the event name
    and context ride at the end so the file stays greppable and readable.
    Lifecycle events can pass ``include_context=False`` to keep the user-facing
    scan narrative concise while retaining the event identifier.
    """
    try:
        from helpers.logging_config import (
            log_scan_detail,
            log_unified,
            log_unified_level,
        )

        prefix = "[SCAN]"
        if debug:
            prefix += " [DEBUG]"
        elif level == _WARN:
            prefix += " [WARN]"
        elif level == _ERROR:
            prefix += " [ERROR]"
        if include_context:
            suffix = _context_suffix(event, context)
        elif event:
            suffix = f" (event={event})"
        else:
            suffix = ""
        line = f"{prefix} {message}{suffix}"
        if debug:
            log_scan_detail(line)
        elif level == _INFO:
            log_unified(line)
        else:
            log_unified_level(line, level=level)
    except Exception as exc:  # logging must never break a scan
        logger.debug(
            "Scan event emit failed",
            scan_event=event,
            error=str(exc),
        )


def log_evidence(event: str, message: str, **context: Any) -> None:
    """Shorthand for a DEBUG decision-evidence line."""
    log_event(event, message, debug=True, **context)


# ---------------------------------------------------------------------------
# Lifecycle helpers
# ---------------------------------------------------------------------------

def scan_started(
    *,
    scope: str,
    mode: str,
    albums: int,
    tracks: int,
    scan_id: str,
    force: bool = False,
) -> None:
    mode_label = str(mode or "Scan").strip()
    scope_text = str(scope or "library").strip()
    details: list[str] = []
    if int(albums or 0):
        details.append(f"{int(albums or 0)} album(s)")
    if int(tracks or 0):
        details.append(f"{int(tracks or 0)} track(s)")
    detail_text = f" · {' · '.join(details)}" if details else ""
    log_event(
        "scan.started",
        f"🎵 Starting {mode_label}: {scope_text}{detail_text}",
        include_context=False,
        mode=mode_label,
        albums=int(albums or 0),
        tracks=int(tracks or 0),
        scan_id=scan_id,
        force=bool(force),
    )


def album_started(
    *,
    index: int,
    total: int,
    album: str,
    tracks: int,
    artist: str = "",
) -> None:
    artist_text = str(artist or "").strip()
    album_text = str(album or "").strip()
    if artist_text and not album_text:
        label = artist_text
    elif artist_text and artist_text.casefold() not in album_text.casefold():
        label = f"{artist_text} — {album_text}"
    else:
        label = album_text
    log_event(
        "album.started",
        f"🎵 [{int(index or 0)}/{int(total or 0)}] {label} · {int(tracks or 0)} tracks",
        include_context=False,
        artist=artist or None,
    )


def track_started(
    title: str,
    *,
    artist: str = "",
    album: str = "",
    track_id: str = "",
    config: dict[str, Any] | None = None,
) -> None:
    cfg = config or _logging_config()
    if not cfg["progress"]["show_track_starts"]:
        return
    artist_text = str(artist or "").strip()
    suffix = f" — {artist_text}" if artist_text else ""
    log_event(
        "track.started",
        f"Checking: {title}{suffix}",
        include_context=False,
        artist=artist or None,
        album=album or None,
        track_id=track_id or None,
    )


def track_checked(
    *,
    index: int,
    total: int,
    title: str,
    preserved: bool = False,
    score: float | None = None,
    lastfm_score: float | None = None,
    listenbrainz_score: float | None = None,
    track_id: str = "",
    config: dict[str, Any] | None = None,
) -> None:
    cfg = config or _logging_config()
    if cfg["progress"]["show_track_completions"]:
        verb = "Preserved" if preserved else "Checked"
        suffix = " · popularity frozen" if preserved else ""
        log_event(
            "track.preserved" if preserved else "track.checked",
            f"{verb} {int(index or 0)}/{int(total or 0)}: {title}{suffix}",
            include_context=False,
            track_id=track_id or None,
        )
    # Provisional values are DEBUG only — they are pre-reconciliation.
    log_evidence(
        "track.provisional_score",
        f"Provisional score: {title}",
        score=score,
        lastfm_score=lastfm_score,
        listenbrainz_score=listenbrainz_score,
        track_id=track_id or None,
    )


def scan_completed(
    *,
    scope: str,
    outcome: str,
    albums: int,
    tracks: int,
    preserved: int = 0,
    failed: int = 0,
    skipped: int = 0,
    duration_s: float | None = None,
    playlists: dict[str, int] | None = None,
) -> None:
    from helpers.scan_report import format_duration

    outcome = str(outcome or "completed")
    duration = (
        f" in {format_duration(duration_s)}" if duration_s is not None else ""
    )
    lines = [f"Finished: {scope or 'library'}{duration} — {outcome}"]
    lines.append(
        f"  {int(albums or 0)} albums · {int(tracks or 0)} tracks processed · "
        f"{int(preserved or 0)} preserved · {int(skipped or 0)} skipped · "
        f"{int(failed or 0)} failed"
    )
    if playlists:
        lines.append(
            "  Playlists: "
            f"{int(playlists.get('created') or 0)} created · "
            f"{int(playlists.get('updated') or 0)} updated · "
            f"{int(playlists.get('unchanged') or 0)} unchanged · "
            f"{int(playlists.get('skipped') or 0)} skipped · "
            f"{int(playlists.get('partial') or 0)} partial · "
            f"{int(playlists.get('failed') or 0)} failed"
        )
    for index, line in enumerate(lines):
        log_event(
            "scan.completed",
            line,
            outcome=outcome if index == 0 else None,
        )


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------

def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


class ScanHeartbeat:
    """One coordinator heartbeat for quiet, long-running work.

    Emits after ``heartbeat_seconds`` without ``touch()``, repeating while the
    operation remains active. ``quiet`` is measured from the last REAL progress,
    so a frozen scan reports a growing interval instead of resetting to the
    heartbeat period on every line (the 17-hour "no new result for 15s" bug).

    Stall watchdog: after ``stall_warn_seconds`` (default 600) it logs ONE
    WARNING with the current activity and a stack dump; after
    ``stall_cancel_seconds`` (default 1800) it logs a final WARNING, dumps the
    stacks and invokes ``on_stall_cancel(label)`` so the caller can abandon the
    album and release its slot. ``stop()`` is safe from any thread and from the
    completion/cancellation/failure paths.

    ``quiet`` is the time since the last visible progress; ``total`` is the
    lifetime of this heartbeat. They are reported separately because the old
    line labelled the quiet interval as "elapsed", so a scan that had run for
    minutes appeared to reset to 15s on every heartbeat.
    """

    def __init__(
        self,
        *,
        interval: float | None = None,
        activity: Callable[[], str | None] | str | None = None,
        config: dict[str, Any] | None = None,
        stall_warn_seconds: float | None = None,
        stall_cancel_seconds: float | None = None,
        on_stall_cancel: Callable[[str], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        session_id: str | None = None,
    ):
        cfg = config or _logging_config()
        self._interval = max(
            1.0, float(interval or cfg["progress"]["heartbeat_seconds"] or 15)
        )
        self._activity = activity
        self._started_at = time.monotonic()
        self._last_progress = self._started_at
        self._last_heartbeat = self._started_at
        # Resolve the scan session while still on the scan's thread (the
        # heartbeat thread does not inherit contextvars).
        if session_id:
            self._session_id = session_id
        else:
            try:
                from services.scanning.scan_session_service import (
                    current_scan_session_id,
                )

                self._session_id = current_scan_session_id()
            except Exception:
                self._session_id = None
        self._last_session_heartbeat = self._started_at
        self._lease_lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: Stall watchdog. ``quiet`` is measured from the last REAL progress
        #: (``touch()``), never from the last heartbeat.
        self._stall_warn = float(
            stall_warn_seconds if stall_warn_seconds is not None else 600.0
        )
        self._stall_cancel = float(
            stall_cancel_seconds if stall_cancel_seconds is not None else 1800.0
        )
        self._on_stall_cancel = on_stall_cancel
        self._on_stop = on_stop
        self._stopped = False
        self._warned = False
        self._cancelled = False

    def set_activity(self, activity: Callable[[], str | None] | str | None) -> None:
        with self._lock:
            self._activity = activity

    def get_activity(self) -> Callable[[], str | None] | str | None:
        with self._lock:
            return self._activity

    def touch(self) -> None:
        now = time.monotonic()
        self._last_progress = now
        self._last_heartbeat = now
        self._warned = False
        self._cancelled = False

    def start(self) -> "ScanHeartbeat":
        if self._thread and self._thread.is_alive():
            return self
        self.touch()
        self._thread = threading.Thread(
            target=self._run, name="scan-heartbeat", daemon=True
        )
        self._thread.start()
        return self

    @staticmethod
    def dump_stacks() -> list[str]:
        """Log one aggregated blocking-frame snapshot for every thread."""
        frames = sys._current_frames()
        tops: list[str] = []
        for thread in threading.enumerate():
            frame = frames.get(thread.ident)
            if frame is None:
                continue
            stack = traceback.extract_stack(frame)
            if not stack:
                continue
            last = stack[-1]
            where = f"{last.filename}:{last.lineno} in {last.name}"
            tops.append(f"{thread.name} @ {where}")
        if tops:
            summary = "; ".join(tops[:8])
            if len(tops) > 8:
                summary += f"; +{len(tops) - 8} more"
            log_event(
                "scan.stall_stack",
                f"blocked threads ({len(tops)}): {summary}",
                level=_WARN,
                blocked=len(tops),
            )
        return tops

    def _heartbeat_interval_for(self, quiet: float) -> float:
        """Throttle repeat heartbeats during a long quiet period.

        Short quiet periods keep the configured cadence; once a stall is minutes
        long, emitting every 15s produces hundreds of identical lines. The
        stall_warn/stall_cancel checks still run every loop.
        """
        if quiet < 60.0:
            return self._interval
        if quiet < 300.0:
            return max(self._interval, 60.0)
        if quiet < 900.0:
            return max(self._interval, 120.0)
        return max(self._interval, 300.0)

    def _heartbeat_session_if_due(self) -> None:
        """Renew the DB scan-session lease independent of progress writes."""
        if not self._session_id:
            return
        now = time.monotonic()
        if now - self._last_session_heartbeat < self._interval:
            return
        self._last_session_heartbeat = now
        try:
            from services.scanning.scan_session_service import (
                heartbeat_scan_session,
            )

            owned = heartbeat_scan_session(self._session_id, force=True)
        except Exception:
            return
        if owned is False and not self._lease_lost:
            self._lease_lost = True
            log_event(
                "scan.lease_lost",
                "Scan session lease was reclaimed — stopping this run",
                level=_WARN,
                session_id=self._session_id,
            )
            callback = self._on_stall_cancel
            if callback is not None:
                try:
                    callback("lease lost")
                except Exception:
                    logger.warning("scan.lease_lost_callback_failed")

    def _run(self) -> None:
        wait_for = max(0.2, self._interval / 2.0)
        while not self._stop.wait(wait_for):
            self._heartbeat_session_if_due()
            quiet = time.monotonic() - self._last_progress
            with self._lock:
                activity = self._activity
            try:
                label = activity() if callable(activity) else activity
            except Exception:
                label = None
            label = str(label or "working")
            if not label.lower().startswith(("waiting", "checking", "still")):
                label = f"checking {label}"
            total = time.monotonic() - self._started_at

            # ── 30 min: cancel this album, release the slot, continue ────────
            if quiet >= self._stall_cancel and not self._cancelled:
                self._cancelled = True
                self.dump_stacks()
                log_event(
                    "scan.stalled",
                    f"STALLED for {_format_elapsed(quiet)} at {label} — "
                    "cancelling this album and continuing",
                    level=_WARN,
                    quiet_seconds=round(quiet, 1),
                    elapsed_seconds=round(total, 1),
                    activity=label,
                )
                callback = self._on_stall_cancel
                if callback is not None:
                    try:
                        callback(label)
                    except Exception:
                        logger.warning("scan.stall_cancel_callback_failed")
                return

            # ── 10 min: warn once, dump the stuck stacks ─────────────────────
            if quiet >= self._stall_warn and not self._warned:
                self._warned = True
                self.dump_stacks()
                log_event(
                    "scan.stall_warning",
                    f"No result for {_format_elapsed(quiet)} at {label} — still "
                    f"running, will cancel at {_format_elapsed(self._stall_cancel)}",
                    level=_WARN,
                    quiet_seconds=round(quiet, 1),
                    elapsed_seconds=round(total, 1),
                    activity=label,
                )

            threshold = self._heartbeat_interval_for(quiet)
            if time.monotonic() - self._last_heartbeat < threshold:
                continue
            log_event(
                "scan.heartbeat",
                f"Still {label}... · no new result for {int(quiet)}s "
                f"· total elapsed {_format_elapsed(total)}",
                quiet_seconds=round(quiet, 1),
                elapsed_seconds=round(total, 1),
                activity=label,
            )
            self._last_heartbeat = time.monotonic()
            # ⚠️ DO NOT reset ``_last_progress`` here. That was the bug: every
            # heartbeat restarted the quiet clock, so a scan frozen for 17 hours
            # reported "no new result for 15s" on every line.

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.2, min(2.0, self._interval)))
        #: Runs exactly once, on every exit path (completion, cancel, failure).
        if self._on_stop is not None:
            try:
                self._on_stop()
            except Exception:
                logger.warning("scan.on_stop_callback_failed")


# ---------------------------------------------------------------------------
# Warning aggregation
# ---------------------------------------------------------------------------

class WarningAggregator:
    """Keep the first detailed warning, aggregate repeats, report recovery."""

    def __init__(self, *, every: int = 20):
        self._every = max(1, int(every or 20))
        self._counts: dict[str, int] = {}
        self._messages: dict[str, str] = {}
        self._lock = threading.Lock()

    def warn(self, key: str, message: str, **context: Any) -> None:
        with self._lock:
            count = self._counts.get(key, 0) + 1
            self._counts[key] = count
            self._messages.setdefault(key, message)
        if count == 1:
            log_event(key, message, level=_WARN, **context)
        elif count % self._every == 0:
            log_event(
                key,
                f"{message} · repeated {count} times (intermediate repeats suppressed)",
                level=_WARN,
                **context,
            )

    def recovered(self, key: str, message: str, **context: Any) -> None:
        with self._lock:
            count = self._counts.pop(key, 0)
            self._messages.pop(key, None)
        if count:
            log_event(key, f"{message} · recovered after {count} warning(s)", **context)

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()
            self._messages.clear()

    def summary(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def emit_summary(self) -> dict[str, int]:
        with self._lock:
            pending = list(self._counts.items())
            messages = dict(self._messages)
        for key, count in pending:
            log_event(
                key,
                f"{messages.get(key, key)} · {count} occurrence(s) unresolved",
                level=_WARN,
                occurrences=count,
            )
        return dict(pending)


#: Scan-wide warning aggregator: repeated database/provider failures keep the
#: first detail, report periodic affected counts and a final unresolved total.
SCAN_WARNINGS = WarningAggregator()


# ---------------------------------------------------------------------------
# Playlist outcomes
# ---------------------------------------------------------------------------

_PLAYLIST_TALLY: dict[str, int] = {
    "created": 0,
    "updated": 0,
    "unchanged": 0,
    "skipped": 0,
    "partial": 0,
    "failed": 0,
    #: Written, but NOT read back (a Navidrome timeout). Distinct from failed:
    #: the write very likely succeeded and we simply could not confirm it.
    "unverified": 0,
}
_PLAYLIST_LOCK = threading.Lock()
_PLAYLIST_BATCH = threading.local()


def set_playlist_batch(enabled: bool) -> None:
    """Mark the current thread as a batch refresh (summary, not per-name)."""
    _PLAYLIST_BATCH.enabled = bool(enabled)


def in_playlist_batch() -> bool:
    return bool(getattr(_PLAYLIST_BATCH, "enabled", False))


def reset_playlist_outcomes() -> None:
    with _PLAYLIST_LOCK:
        for key in _PLAYLIST_TALLY:
            _PLAYLIST_TALLY[key] = 0


def playlist_outcome_summary() -> dict[str, int]:
    with _PLAYLIST_LOCK:
        return dict(_PLAYLIST_TALLY)


def emit_playlist_summary(*, config: dict[str, Any] | None = None) -> dict[str, int]:
    counts = playlist_outcome_summary()
    if any(int(v or 0) for v in counts.values()):
        log_event(
            "playlist.summary",
            "Playlist refresh complete: "
            f"{counts['created']} created · {counts['updated']} updated · "
            f"{counts['unchanged']} unchanged · {counts['skipped']} skipped · "
            f"{counts['partial']} partial · {counts['failed']} failed · "
            f"{counts.get('unverified', 0)} unverified",
            **counts,
        )
    return counts


def playlist_outcome(
    name: str,
    sync_res: dict[str, Any] | None,
    *,
    track_count: int = 0,
    config: dict[str, Any] | None = None,
) -> str:
    """Record and report one playlist sync result. Returns the outcome name."""
    cfg = config or _logging_config()
    res = sync_res or {}
    created = int(res.get("created") or 0)
    updated = int(res.get("updated") or 0)
    skipped = int(res.get("skipped") or 0)
    failed = int(res.get("failed") or 0)
    partial = int(res.get("partial") or 0)
    unverified = int(res.get("unverified") or 0)
    unresolved = len(res.get("unresolved_ids") or [])

    if failed:
        outcome = "failed"
    elif created:
        outcome = "created"
    elif updated:
        outcome = "updated"
    elif skipped:
        outcome = "skipped"
    elif partial:
        # In sync with its RESOLVED subset, but known-unresolved IDs are
        # awaiting a Navidrome import. This is NOT a server rejection: the
        # old mapping reported every such playlist as `failed` on every scan.
        outcome = "partial"
    elif unverified:
        # ⚠️ WRITTEN BUT NOT READ BACK. A Navidrome read timeout is not a write
        # failure — folding it into `failed` (via stored_ids=None → FAILED)
        # produced "requested=300 stored=0 missing=300" for hundreds of playlists
        # and buried the real failures.
        outcome = "unverified"
    else:
        outcome = "unchanged"

    with _PLAYLIST_LOCK:
        _PLAYLIST_TALLY[outcome] = _PLAYLIST_TALLY.get(outcome, 0) + 1

    count = f" · {int(track_count or 0)} tracks" if track_count else ""
    if outcome == "created":
        if cfg["playlists"]["show_created"]:
            log_event(
                "playlist.created",
                f'Created playlist: "{name}"{count}',
                track_count=int(track_count or 0),
            )
        else:
            log_evidence(
                "playlist.created", f'Created playlist: "{name}"{count}'
            )
    elif outcome == "failed":
        reason = f"{failed} client failure(s)"
        if cfg["playlists"]["show_failed"]:
            log_event(
                "playlist.failed",
                f'Could not update playlist: "{name}" · Reason: {reason}',
                level=_WARN,
                failed=failed,
            )
        else:
            log_evidence(
                "playlist.failed",
                f'Could not update playlist: "{name}" · Reason: {reason}',
            )
    elif outcome == "partial":
        # Debug evidence, not a WARN: the playlist matches its resolvable
        # subset and is waiting for Navidrome to index the missing track(s).
        detail = (
            f" · {unresolved} track(s) awaiting Navidrome import"
            if unresolved
            else ""
        )
        log_evidence(
            "playlist.partial",
            f'Playlist partially synced: "{name}"{count}{detail}',
            unresolved=unresolved,
        )
    elif outcome == "unverified":
        # Evidence, not a WARN: the write went through and only the READBACK
        # failed (a server timeout). Warning here drowned the real failures.
        log_evidence(
            "playlist.unverified",
            f'Playlist written but not verified: "{name}"{count} · the server '
            f"could not be read back, so its contents are unknown",
        )
    elif outcome == "updated":
        # A batch refresh (scan/global rebuild) reports one summary; a single
        # manual Regenerate names the playlist it changed.
        if cfg["playlists"]["show_updated"] and not in_playlist_batch():
            log_event(
                "playlist.updated",
                f'Updated playlist: "{name}"{count}',
                track_count=int(track_count or 0),
            )
        else:
            log_evidence(
                "playlist.updated", f'Updated playlist: "{name}"{count}'
            )
    elif outcome == "skipped":
        log_evidence("playlist.skipped", f'Skipped playlist: "{name}"{count}')
    else:
        if cfg["playlists"]["show_unchanged_individually"]:
            log_event("playlist.unchanged", f'Playlist unchanged: "{name}"')
        else:
            log_evidence("playlist.unchanged", f'Playlist unchanged: "{name}"')
    return outcome


# ---------------------------------------------------------------------------
# Final results / genres
# ---------------------------------------------------------------------------

def _row_genres(row: dict[str, Any]) -> list[str]:
    raw = row.get("genres")
    if isinstance(raw, (list, tuple, set)):
        values = [str(v).strip() for v in raw]
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        if text.startswith("[") and text.endswith("]"):
            try:
                import json

                parsed = json.loads(text)
                values = (
                    [str(v).strip() for v in parsed]
                    if isinstance(parsed, list)
                    else [text]
                )
            except Exception:
                values = [part.strip() for part in text.split(",")]
        else:
            values = [part.strip() for part in text.split(",")]
    out: list[str] = []
    for value in values:
        if value and value.casefold() not in {v.casefold() for v in out}:
            out.append(value)
    return out


def _genre_text(genres: list[str]) -> str:
    return ", ".join(genres)


def album_final_results(
    album: str,
    rows: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    show_genres: bool | None = None,
    show_ratings: bool = True,
) -> None:
    """Emit the one authoritative per-album result block.

    Ratings are finalised values. Genre display collapses to a shared list when
    every row agrees, otherwise an album default plus accurate per-track
    exceptions; unresolved rows are called out rather than implied to inherit.
    """
    try:
        from helpers.logging_config import log_unified

        cfg = (config or _logging_config())["results"]
        if not rows:
            return
        ordered = sorted(
            rows,
            key=lambda r: (
                -int(r.get("stars") or 0),
                -float(r.get("final_score") or r.get("popularity_score") or 0),
                str(r.get("title") or "").casefold(),
            ),
        )

        def _emit_lines(lines: list[str]) -> None:
            for line in lines:
                # The Scan panel's filter keys off bracketed scan prefixes; keep
                # every presentation line visible there without changing it.
                log_unified(f"[SCAN] {line}" if line else "[SCAN]")

        lines: list[str] = []
        if cfg["show_final_ratings"] and show_ratings:
            star_counts: dict[int, int] = {}
            for row in ordered:
                stars = int(row.get("stars") or 0)
                star_counts[stars] = star_counts.get(stars, 0) + 1
            distribution = " | ".join(
                f"{stars}★: {star_counts.get(stars, 0)}"
                for stars in (5, 4, 3, 2, 1)
            )
            lines = [
                "",
                f"Final results: {album}",
                f"Distribution: {distribution}",
                "",
            ]
            for row in ordered:
                title = str(row.get("title") or "?")
                stars = int(row.get("stars") or 0)
                score = float(
                    row.get("final_score") or row.get("popularity_score") or 0
                )
                flags: list[str] = []
                if row.get("popularity_frozen") or row.get("_frozen"):
                    flags.append("preserved")
                suffix = f" · {', '.join(flags)}" if flags else ""
                lines.append(f"  {stars}★  {score:5.1f}  {title}{suffix}")
                if (
                    cfg["genre_display"] == "per_track"
                    and cfg["show_final_genres"]
                ):
                    lines.append(
                        "          Genres: "
                        f"{_genre_text(_row_genres(row)) or 'none resolved'}"
                    )
            _emit_lines(lines)
            log_event(
                "album.final_results",
                f"⭐ Star ratings finalised for {album} — {len(ordered)} tracks",
                include_context=False,
                tracks=len(ordered),
            )

        if (
            show_genres is False
            or not cfg["show_final_genres"]
            or cfg["genre_display"] == "none"
            or cfg["genre_display"] == "per_track"
        ):
            return
        genre_lines: list[str] = []
        genre_sets = [_row_genres(row) for row in ordered]
        non_empty = [g for g in genre_sets if g]
        if not non_empty:
            genre_lines.append("Final genres: none resolved")
        else:
            texts = [_genre_text(g) for g in non_empty]
            if len(set(texts)) == 1 and all(
                _genre_text(g) == texts[0] for g in genre_sets if g
            ):
                genre_lines.append(
                    f"Final genres for all {len(ordered)} tracks: {texts[0]}"
                )
            else:
                counts: dict[str, int] = {}
                for text in texts:
                    counts[text] = counts.get(text, 0) + 1
                default = max(counts, key=counts.get)
                genre_lines.append(f"Album genre defaults: {default}")
                exceptions: list[str] = []
                for row, genres in zip(ordered, genre_sets):
                    text = _genre_text(genres)
                    if text == default:
                        continue
                    exceptions.append(
                        f"  {row.get('title') or '?'}: "
                        f"{text or 'no genres resolved'}"
                    )
                if exceptions:
                    genre_lines.append("Track genre differences:")
                    genre_lines.extend(exceptions)
        _emit_lines(genre_lines)
    except Exception as exc:
        logger.debug("Final results block failed", album=album, error=str(exc))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _logging_config() -> dict[str, Any]:
    try:
        from helpers.config_helpers import get_scan_logging_config

        return get_scan_logging_config()
    except Exception:
        return {
            "progress": {
                "show_track_starts": False,
                "show_track_completions": False,
                "heartbeat_seconds": 15,
            },
            "results": {
                "show_final_ratings": True,
                "show_final_genres": True,
                "genre_display": "defaults_with_exceptions",
                "show_provisional_scores": False,
            },
            "playlists": {
                "show_created": True,
                "show_updated": True,
                "show_failed": True,
                "show_unchanged_individually": False,
            },
            "diagnostics": {"provider_payloads": False},
        }
