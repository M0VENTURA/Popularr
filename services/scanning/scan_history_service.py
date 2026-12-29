"""Scan history query and recording service.

Provides read/write access to the ``scan_history`` table for WebUI dashboard
display and for recording scan events.

Key Functions:
    - record_scan(): Insert a scan event (start, complete, or failure).
    - get_recent_album_scans(): Fetch recent scan records with timestamps.

Architecture:
    Query and mutation layer for scan_history.  Pipeline code should call
    ``record_scan()`` at start and completion so the dashboard always has
    up-to-date data.
"""

from datetime import datetime, timedelta, timezone
import threading
import time

from sqlalchemy import text
import structlog

from db.engine import db_session

logger = structlog.get_logger(__name__)

#: ``{(scan_type, artist_key, album_key): last_completed_at}`` for the WHOLE
#: library, loaded once per scan instead of probed per album.
#:
#: ⚠️ THE WHOLE POINT OF THE PROJECTION. ``was_album_scanned`` ran 1-3 times per
#: album against ``scan_history`` — ~5,500-16,000 queries on a 5,526-album
#: library, each of which may seq-scan an unbounded table. One read of a small
#: table replaces all of them.
_STATE_CACHE: dict[tuple[str, str, str], datetime] | None = None
_STATE_AT: float = 0.0
_STATE_LOCK = threading.Lock()

#: How long the loaded map is trusted. Short: other workers write completions
#: too, and a stale map would re-scan an album that just finished. The
#: write-through in ``_upsert_album_scan_state`` covers this process.
_STATE_TTL_SECONDS = 120.0

#: Set when ``album_scan_state`` does not exist yet (pre-migration), so the
#: helper falls back to the historical SQL instead of raising per album.
#:
#: ⚠️ DELIBERATELY NOT DETECTED BY REFLECTION. ``inspect(bind).has_table`` opens
#: a connection of its own; in the test harness (in-memory SQLite) a foreign
#: connection can see a DIFFERENT, empty database, so it reported the table as
#: missing while a direct query found it — and running it mid-transaction
#: discarded an uncommitted ``scan_history`` INSERT. The table is created by
#: ``TABLES_TO_ENSURE`` on every boot and by migration 057, so "present" is the
#: right default; a true absence is learned from the first failing statement.
_STATE_TABLE_MISSING = False


def _as_datetime(value: object) -> datetime | None:
    """Coerce a timestamp read through ``text()`` into a ``datetime``.

    ⚠️ ``text()`` HAS NO COLUMN TYPES, so the raw driver value comes back
    unchanged: on SQLite a TIMESTAMP is a STRING. A plain ``isinstance(v,
    datetime)`` therefore discarded every row and the loaded map was always
    empty — the projection was written and then ignored.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        text_value = value.strip().replace("Z", "")
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                return datetime.strptime(text_value, fmt)
            except ValueError:
                continue
    return None


def invalidate_album_scan_state() -> None:
    """Drop the cached map. Called when a scan session starts or config changes."""
    global _STATE_CACHE, _STATE_AT
    with _STATE_LOCK:
        _STATE_CACHE = None
        _STATE_AT = 0.0


def album_scan_state() -> dict[tuple[str, str, str], datetime] | None:
    """The whole ``album_scan_state`` map, cached for ``_STATE_TTL_SECONDS``.

    ``None`` means "could not read it" (table absent, database down) — the
    caller then falls back to the historical per-album query. An EMPTY DICT is a
    real answer ("nothing has been scanned yet") and must NOT trigger that
    fallback, or a fresh library would probe ``scan_history`` for every album,
    which is exactly the cost this replaced.
    """
    global _STATE_CACHE, _STATE_AT, _STATE_TABLE_MISSING

    now = time.monotonic()
    with _STATE_LOCK:
        if _STATE_CACHE is not None and (now - _STATE_AT) < _STATE_TTL_SECONDS:
            return _STATE_CACHE
    if _STATE_TABLE_MISSING:
        return None

    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT scan_type, artist_key, album_key, last_scanned_at "
                    "FROM album_scan_state"
                )
            ).fetchall() or []
    except Exception as exc:
        message = str(exc).lower()
        if "album_scan_state" in message and (
            "does not exist" in message or "no such table" in message
        ):
            # Pre-migration deployment: remember and use the SQL fallback.
            _STATE_TABLE_MISSING = True
            logger.warning(
                "album_scan_state is missing — falling back to per-album history "
                "queries (run the migration to restore the fast path)"
            )
            return None
        if _is_outage_error(exc):
            logger.debug("album_scan_state not loaded — database unavailable")
            return None
        logger.exception("album_scan_state load failed", error=str(exc))
        return None

    state: dict[tuple[str, str, str], datetime] = {}
    for scan_type, artist_key, album_key, when in rows:
        parsed = _as_datetime(when)
        if scan_type and artist_key and album_key and parsed is not None:
            state[(str(scan_type), str(artist_key), str(album_key))] = parsed
    with _STATE_LOCK:
        _STATE_CACHE = state
        _STATE_AT = time.monotonic()
    return state


def scanned_within(
    state: dict[tuple[str, str, str], datetime],
    scan_type: str,
    artist: str | None,
    album: str | None,
    days: int,
    *,
    now: datetime | None = None,
) -> bool:
    """True when the map says this album completed within ``days`` days.

    The in-memory equivalent of ``was_album_scanned``: same rules (no artist/
    album or ``days <= 0`` is False; only a COMPLETED scan counts).
    """
    if days <= 0:
        return False
    artist_key = _album_key(artist)
    album_key = _album_key(album)
    if not artist_key or not album_key:
        return False
    when = state.get((scan_type, artist_key, album_key))
    if not isinstance(when, datetime):
        return False
    reference = now or datetime.now(timezone.utc).replace(tzinfo=None)
    return when > reference - timedelta(days=int(days))


def _album_key(value: str | None) -> str:
    """Identity key for an album/artist name, matching the tolerant lookup.

    ``was_album_scanned`` used to compare with ``LOWER(COALESCE(...))`` in SQL;
    the projection stores this key instead, so the two spellings of one album
    update ONE row rather than creating two.
    """
    return str(value or "").strip().casefold()


def _upsert_album_scan_state(
    session, scan_type: str, artist: str | None, album: str | None,
    *, status: str,
) -> None:
    """Project a COMPLETED album scan into ``album_scan_state``.

    ⚠️ ONLY ``completed`` ADVANCES ``last_scanned_at``. A started or failed row
    must not make an album look "recently scanned": ``was_album_scanned`` has
    always required ``status = 'completed'``, and skipping an album because a
    previous attempt CRASHED would silently leave it unscanned forever.
    """
    if status != "completed":
        return
    artist_key = _album_key(artist)
    album_key = _album_key(album)
    if not artist_key or not album_key:
        return
    # ⚠️ A deployment without migration 057 must not take a failing statement
    # per album. The flag is learned once (see _project_completion).
    if _STATE_TABLE_MISSING:
        return
    now = datetime.utcnow()
    session.execute(
        text("""
            INSERT INTO album_scan_state
                (scan_type, artist_key, album_key, artist, album,
                 last_status, last_scanned_at, updated_at)
            VALUES
                (:scan_type, :artist_key, :album_key, :artist, :album,
                 'completed', :now, :now)
            ON CONFLICT (scan_type, artist_key, album_key) DO UPDATE
                SET artist = EXCLUDED.artist,
                    album = EXCLUDED.album,
                    last_status = 'completed',
                    last_scanned_at = EXCLUDED.last_scanned_at,
                    updated_at = EXCLUDED.updated_at
        """),
        {
            "scan_type": scan_type,
            "artist_key": artist_key,
            "album_key": album_key,
            "artist": artist,
            "album": album,
            "now": now,
        },
    )
    # Write-through, so THIS process sees its own completion immediately even
    # though the shared cache is TTL-based.
    with _STATE_LOCK:
        if _STATE_CACHE is not None:
            _STATE_CACHE[(scan_type, artist_key, album_key)] = now


def _is_outage_error(exc: BaseException) -> bool:
    """True when *exc* is the shared database-outage condition, not a real bug."""
    try:
        from db.engine import is_db_outage_active

        if is_db_outage_active():
            return True
    except Exception:
        pass
    text = str(exc).lower()
    return "database unavailable" in text or "recovering from a restart" in text


def record_scan(
    scan_type: str,
    status: str,
    message: str = "",
    artist: str | None = None,
    album: str | None = None,
    started_at: datetime | None = None,
    session_id: str | None = None,
) -> None:
    """Record a scan event in the scan_history table.

    Args:
        scan_type: Type of scan (e.g. 'full', 'artist', 'popularity', 'navidrome').
        status: 'started', 'completed', 'failed', 'deferred', 'partial',
            'stopped', or 'skipped'.
        message: Human-readable description or error message.
        artist: Optional artist name this scan was for.
        album: Optional album name this scan was for.
        started_at: When the scan started.  If omitted, defaults to now.
        session_id: Owning scan session. Defaults to the bound session context;
            completion is matched by session id so overlapping runs of the same
            scan type never update each other's history rows.
    """
    from services.scanning.scan_session_service import current_scan_session_id

    sid = session_id or current_scan_session_id()
    try:
        with db_session() as session:
            if status == "started":
                session.execute(
                    text("""
                        INSERT INTO scan_history
                            (scan_type, status, message, artist, album, started_at, session_id)
                        VALUES (:scan_type, 'started', :message, :artist, :album, :started_at, :session_id)
                    """),
                    {
                        "scan_type": scan_type,
                        "message": message,
                        "artist": artist,
                        "album": album,
                        "started_at": started_at or datetime.utcnow(),
                        "session_id": sid,
                    },
                )
            else:
                # Find the most recent 'started' row for this session (or the
                # legacy row when no session is bound).
                #
                # ``duration_seconds`` is computed here rather than with
                # ``EXTRACT(EPOCH FROM ...)``: that is PostgreSQL-only, and the
                # SQLite test suite cannot even PARSE it (``FROM`` is reserved),
                # so the completion path was never exercised. Same reasoning as
                # ``was_album_scanned`` below. Two statements also make
                # ``rowcount`` meaningful on every dialect.
                completed_at = datetime.utcnow()
                target = None
                if sid:
                    target = session.execute(
                        text("""
                            SELECT id, started_at FROM scan_history
                            WHERE session_id = :session_id
                              AND status = 'started'
                            ORDER BY started_at DESC NULLS LAST, id DESC
                            LIMIT 1
                        """),
                        {"session_id": sid},
                    ).fetchone()
                if target is None:
                    target = session.execute(
                        text("""
                            SELECT id, started_at FROM scan_history
                            WHERE scan_type = :scan_type
                              AND (artist IS NOT DISTINCT FROM :artist)
                              AND status = 'started'
                              AND session_id IS NULL
                            ORDER BY started_at DESC NULLS LAST, id DESC
                            LIMIT 1
                        """),
                        {"scan_type": scan_type, "artist": artist},
                    ).fetchone()

                updated = None
                if target is not None:
                    duration_seconds: float | None = None
                    _started = target[1]
                    if isinstance(_started, datetime):
                        duration_seconds = (completed_at - _started).total_seconds()
                    updated = session.execute(
                        text("""
                            UPDATE scan_history
                            SET status = :status,
                                message = :message,
                                completed_at = :completed_at,
                                duration_seconds = :duration_seconds
                            WHERE id = :id
                        """),
                        {
                            "id": target[0],
                            "status": status,
                            "message": message,
                            "completed_at": completed_at,
                            "duration_seconds": duration_seconds,
                        },
                    )
                # If NO matching 'started' row exists (e.g. the scan was
                # launched by a path that never recorded 'started', or the
                # started row was written with a different artist), INSERT the
                # completion as its own row so the scan history is never
                # silently lost.  The dashboard renders any non-failed
                # _SCAN_SESSION_ row as a completed session.
                if updated is None or updated.rowcount == 0:
                    session.execute(
                        text("""
                            INSERT INTO scan_history
                                (scan_type, status, message, artist, album, started_at, completed_at, session_id)
                            VALUES (:scan_type, :status, :message, :artist, :album,
                                    :completed_at, :completed_at, :session_id)
                        """),
                        {
                            "scan_type": scan_type,
                            "status": status,
                            "message": message,
                            "artist": artist,
                            "album": album,
                            "completed_at": datetime.utcnow(),
                            "session_id": sid,
                        },
                    )
    except Exception as exc:
        if _is_outage_error(exc):
            # Expected while the DB breaker is open; the scan aborts at the
            # next album boundary. A traceback per album told the operator
            # nothing they could act on.
            logger.debug(
                "Scan history not recorded — database unavailable",
                scan_type=scan_type, status=status, error=str(exc),
            )
            return
        logger.exception(
            "Failed to record scan history",
            scan_type=scan_type,
            status=status,
            error=str(exc),
        )

    # ⭐⭐ PROJECT THE COMPLETION FOR THE SKIP GATES — IN ITS OWN TRANSACTION.
    #
    # ``album_scan_state`` is what ``was_album_scanned`` reads, so it has to be
    # maintained on the same event that records the history row, or the two
    # disagree and an album is skipped for a scan that never finished (or
    # re-scanned for one that did).
    #
    # ⚠️⚠️ NOT IN THE SAME TRANSACTION. ``_album_scan_table_exists`` reflects the
    # schema (``inspect(...).has_table``), and running that while the history
    # INSERT is still uncommitted DESTROYED the INSERT: the reflection opens its
    # own connection and the pending row was lost, so ``record_scan`` silently
    # recorded NOTHING. Committing the history first and then upserting keeps the
    # history write safe from anything the projection does.
    _project_completion(scan_type, artist, album, status=status)


def _project_completion(
    scan_type: str, artist: str | None, album: str | None, *, status: str
) -> None:
    """Upsert the skip-gate projection in its OWN transaction. Never raises."""
    if status != "completed":
        # Only a COMPLETED scan may make an album look recently scanned.
        return
    if not artist or not album:
        return
    try:
        with db_session() as session:
            _upsert_album_scan_state(
                session, scan_type, artist, album, status=status
            )
    except Exception as exc:
        global _STATE_TABLE_MISSING
        message = str(exc).lower()
        if "album_scan_state" in message and (
            "does not exist" in message or "no such table" in message
        ):
            # Pre-migration deployment. Remember it so the next completion does
            # not pay for the same failing statement, and stop projecting.
            _STATE_TABLE_MISSING = True
            logger.warning(
                "album_scan_state is missing — the skip-gate projection is off "
                "until migration 057 is applied"
            )
            return
        if _is_outage_error(exc):
            logger.debug(
                "album_scan_state projection skipped — database unavailable",
                scan_type=scan_type, artist=artist, album=album,
            )
            return
        # Non-fatal: the history row is the record of truth, and the next
        # successful run repairs the projection.
        logger.debug(
            "album_scan_state projection failed",
            scan_type=scan_type, artist=artist, album=album, error=str(exc),
        )


#: Message recorded on a scan that was still ``started`` when the process came
#: back up. The scan's worker died with the process (or the database), so its
#: normal completion path never ran.
ORPHANED_SCAN_MESSAGE = "scan failed: process/DB restart (no completion recorded)"


def fail_orphaned_started_scans(
    reason: str = ORPHANED_SCAN_MESSAGE,
    only_sessions: set[str] | None = None,
) -> int:
    """Mark every ``started`` scan_history row FAILED after a restart.

    WHY THIS EXISTS
    ---------------
    ``reset_stale_scan_states`` already cleared the ``scan_states`` "is a scan
    running?" flag on a crash/reboot, but the ``scan_history`` rows it left
    behind stayed ``started`` for ever. The dashboard renders any non-failed
    ``_SCAN_SESSION_`` group as "completed", so a scan killed by a database
    restart (the reported Corrs / Creepshow / Dark Element runs that stopped at
    14:02:26) looked like a completed scan with no completion line — and the
    history had no evidence it was interrupted.

    REQUEUE / RESUME SEMANTICS
    --------------------------
    Marking the row ``failed`` is what requeues the work. Every skip gate
    (``was_album_scanned`` and the ``album_scan_state`` projection) only treats
    ``status = 'completed'`` as done, so a failed album is picked up by the next
    scan automatically. Nothing else needs to be inserted: the queue for a scan
    is "everything not completed", derived from the library, not a table.

    Only rows that are STILL ``started`` are touched, so this is idempotent and
    safe to call from every worker on boot. Called before any scan can start.

    Returns the number of rows resolved.
    """
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT id, started_at, message, scan_type, artist, session_id "
                    "FROM scan_history WHERE status = 'started'"
                )
            ).fetchall() or []
            if not rows:
                return 0
            completed_at = datetime.utcnow()
            updated = 0
            deferred = 0
            failed = 0
            for row in rows:
                scan_id, started_at, message, scan_type = (
                    row[0], row[1], row[2], row[3],
                )
                row_session = row[5] if len(row) > 5 else None
                if only_sessions is not None and row_session not in only_sessions:
                    continue
                duration_seconds = None
                if isinstance(started_at, datetime):
                    duration_seconds = max(
                        0.0, (completed_at - started_at).total_seconds()
                    )
                base = str(message or "").strip()
                # ⭐ A NAVIDROME IMPORT IS A RETRYABLE SESSION, NOT A FAILED SCAN.
                #
                # It has no per-album skip gate to requeue: an interrupted run is
                # picked up by the next import because the successful-import
                # checkpoint never advanced. Recording it as `failed` painted the
                # dashboard red after every process/DB restart, which is
                # infrastructure, not a bad import.
                _type = str(scan_type or "").strip().lower()
                if _type in {"navidrome", "navidrome_scan"}:
                    _status = "deferred"
                    _row_reason = (
                        "Navidrome import interrupted by a process/DB restart; "
                        "it will retry"
                    )
                    deferred += 1
                else:
                    _status = "failed"
                    _row_reason = reason
                    failed += 1
                row_message = f"{base} · {_row_reason}" if base else _row_reason
                session.execute(
                    text(
                        "UPDATE scan_history SET status = :status, message = :message, "
                        "completed_at = :completed_at, duration_seconds = :duration "
                        "WHERE id = :id"
                    ),
                    {
                        "id": scan_id,
                        "status": _status,
                        "message": row_message,
                        "completed_at": completed_at,
                        "duration": duration_seconds,
                    },
                )
                updated += 1
            session.commit()
            if updated:
                logger.warning(
                    "Resolved orphaned scan history rows after restart",
                    count=updated,
                    failed=failed,
                    deferred=deferred,
                    reason=reason,
                )
            return updated
    except Exception as exc:
        if _is_outage_error(exc):
            logger.debug("Orphaned scan history not marked — database unavailable")
            return 0
        logger.warning("Could not mark orphaned scan history rows", error=str(exc))
        return 0


def get_recent_album_scans(limit: int = 50):
    with db_session() as session:
        # NULLS LAST: legacy rows (created under the old ``scan_timestamp``
        # schema) may have NULL ``started_at`` and would otherwise float to the
        # top of a DESC ordering and hide real entries.
        result = session.execute(text("""
            SELECT *
            FROM scan_history
            ORDER BY started_at DESC NULLS LAST, id DESC
            LIMIT :limit
        """), {"limit": limit})

        cols = list(result.keys())

        def _to_iso(value) -> str | None:
            if isinstance(value, datetime):
                return value.isoformat() + ("Z" if value.tzinfo is None else "")
            return value

        scans = []
        for row in result.fetchall() or []:
            record = dict(zip(cols, row))

            # Resolve the best-available timestamp: modern ``started_at``,
            # then legacy ``scan_timestamp`` (kept from old deployments), then
            # ``completed_at``. Exposed as BOTH ``scan_timestamp`` (legacy
            # frontend key) and ``started_at`` so the dashboard always has a
            # parseable value.
            resolved = (
                record.get("started_at")
                or record.get("scan_timestamp")
                or record.get("timestamp")
                or record.get("completed_at")
            )
            resolved_iso = _to_iso(resolved)
            record["scan_timestamp"] = resolved_iso
            if record.get("started_at") is None:
                record["started_at"] = resolved_iso

            # Serialize every datetime value as ISO-8601 so the dashboard JS
            # can parse them (avoids Quart's default RFC 1123 serialization).
            for col in ("started_at", "completed_at", "scan_timestamp", "timestamp"):
                if col in record:
                    record[col] = _to_iso(record.get(col))

            scans.append(record)
        return scans


def was_album_scanned(artist: str, album: str, scan_type: str, days: int = 7) -> bool:
    """Return True when an album was successfully scanned within ``days`` days.

    ⭐ ANSWERED FROM ``album_scan_state`` — ONE CACHED READ FOR THE WHOLE SCAN.

    ⚠️ THIS USED TO PROBE ``scan_history`` PER ALBUM, 1-3 TIMES. The function's
    own note recorded the cost: the tolerant match wraps artist/album in
    ``LOWER(COALESCE(...))``, which cannot use ``idx_scan_history_scope``, so on
    a grown (unbounded) table the planner may seq-scan it for EVERY album —
    "~45s of dead time between an album's header line and its first track". At
    5,526 albums this was ~5,500-16,000 queries to decide what to skip.

    The projection table holds exactly "last COMPLETED scan per (scan_type,
    artist, album)", so the first call in a scan loads it once (``album_scan_state
    ()``) and every later call is a dict lookup. The historical query remains as
    a fallback for a pre-migration deployment, so behaviour never changes.
    """
    if not artist or not album or days <= 0:
        return False

    state = album_scan_state()
    if state is not None:
        return scanned_within(state, scan_type, artist, album, days)

    # ---- fallback: the table is absent (pre-migration) or unavailable ------
    # Unchanged behaviour; only reached when the fast path cannot answer.
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=int(days))
    params = {
        "scan_type": scan_type,
        "artist": artist,
        "album": album,
        "cutoff": cutoff,
    }
    try:
        with db_session() as session:
            exact = session.execute(
                text("""
                    SELECT 1 FROM scan_history
                    WHERE scan_type = :scan_type
                      AND artist = :artist
                      AND album = :album
                      AND status = 'completed'
                      AND started_at > :cutoff
                    LIMIT 1
                """),
                params,
            ).fetchone()
            if exact is not None:
                return True

            tolerant = session.execute(
                text("""
                    SELECT 1 FROM scan_history
                    WHERE scan_type = :scan_type
                      AND LOWER(COALESCE(artist, '')) = LOWER(:artist)
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                      AND status = 'completed'
                      AND started_at > :cutoff
                    LIMIT 1
                """),
                params,
            ).fetchone()
            return tolerant is not None
    except Exception as exc:
        if _is_outage_error(exc):
            logger.debug(
                "was_album_scanned skipped — database unavailable",
                artist=artist, album=album, scan_type=scan_type,
            )
            return False
        logger.exception(
            "was_album_scanned query failed",
            artist=artist,
            album=album,
            scan_type=scan_type,
            error=str(exc),
        )
        return False