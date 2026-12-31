"""Resumable Navidrome rating push queue.

The DB rating is authoritative and is committed first. Pushing it to Navidrome
is a separate, retryable side effect: a server timeout leaves a tracked backlog
instead of failing the rating apply.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import bindparam, text

from db.engine import db_session

logger = logging.getLogger(__name__)

TABLE = "rating_push_queue"


def _ensure_table() -> None:
    with db_session() as session:
        session.execute(text(
            f"CREATE TABLE IF NOT EXISTS {TABLE} ("
            " track_id TEXT PRIMARY KEY, stars INTEGER NOT NULL,"
            " status TEXT NOT NULL, attempts INTEGER DEFAULT 0,"
            " last_error TEXT, next_attempt_at TIMESTAMP, updated_at TIMESTAMP)"
        ))
        session.commit()


def enqueue_many(items: Iterable[tuple[str, int]]) -> int:
    values = [
        {"id": str(tid), "stars": int(stars)}
        for tid, stars in items if str(tid or "").strip()
    ]
    if not values:
        return 0
    _ensure_table()
    with db_session() as session:
        session.execute(
            text(
                f"INSERT INTO {TABLE} (track_id, stars, status, attempts,"
                " next_attempt_at, updated_at)"
                " VALUES (:id, :stars, 'pending', 0, :now, :now)"
                " ON CONFLICT (track_id) DO UPDATE SET stars = EXCLUDED.stars,"
                " status = 'pending', last_error = NULL,"
                " next_attempt_at = EXCLUDED.next_attempt_at,"
                " updated_at = EXCLUDED.updated_at"
            ),
            [{**row, "now": datetime.now()} for row in values],
        )
        session.commit()
    return len(values)


def _retry_delay(attempts: int, error: str) -> timedelta:
    lowered = str(error or "").casefold()
    base = 30
    if "readtimeout" in lowered or "timed out" in lowered:
        base = 60
    elif "database is locked" in lowered or "lock" in lowered:
        base = 15
    return timedelta(seconds=min(base * (2 ** min(attempts, 4)), 1800))


def _navidrome_scan_pause_reason(clients: list[Any]) -> str:
    pause_reason = ""
    for client in clients or []:
        getter = getattr(client, "get_scan_status", None)
        if not callable(getter):
            continue
        try:
            try:
                status = getter(timeout=5)
            except TypeError:
                status = getter()
        except Exception as exc:
            pause_reason = f"Navidrome scan status unavailable ({type(exc).__name__})"
            continue
        if not isinstance(status, dict):
            continue
        if status.get("scanning"):
            return "Navidrome scan in progress"
        if status.get("success") is False:
            pause_reason = (
                "Navidrome scan status unavailable "
                f"({status.get('error') or 'timed out'})"
            )
    return pause_reason


def drain(limit: int = 200, workers: int = 1) -> dict[str, int]:
    """Push due ratings; never raises for a per-track server failure.

    Processes rows in small sequential waves.  A transport/timeout/import
    failure stops the drain at that wave and defers the remaining due rows, so
    a slow or busy Navidrome is not hammered with hundreds of timed-out
    ``setRating`` calls per cycle (reported: 200 calls/run, all ReadTimeout,
    a 12k backlog that never moved).
    """
    _ensure_table()
    # The import gate answers "deferred" for every non-import Navidrome call
    # while a Navidrome import runs. Draining then is pure churn: every row
    # would be rewritten as a failed retry (and burn its attempt counter and
    # backoff) even though nothing was rejected. Leave them pending and try
    # again after the import finishes.
    try:
        from services.navidrome.import_gate import is_import_running

        if is_import_running():
            return {
                "pushed": 0,
                "retry": 0,
                "failed": 0,
                "deferred": 0,
                "backlog": backlog_count(),
            }
    except Exception:
        pass
    now = datetime.now()
    with db_session() as session:
        rows = session.execute(
            text(
                f"SELECT track_id, stars, attempts FROM {TABLE}"
                " WHERE status IN ('pending', 'retry')"
                " AND (next_attempt_at IS NULL OR next_attempt_at <= :now)"
                " ORDER BY updated_at LIMIT :limit"
            ),
            {"now": now, "limit": int(limit)},
        ).fetchall() or []
    if not rows:
        return {
            "pushed": 0,
            "retry": 0,
            "failed": 0,
            "deferred": 0,
            "backlog": backlog_count(),
        }
    try:
        from services.navidrome.rating_sync_service import (
            get_rating_sync_clients,
            rating_status_for_track,
        )

        clients = list(get_rating_sync_clients() or [])
    except Exception as exc:
        logger.warning("Rating push clients unavailable: %s", exc)
        clients = []

    scan_pause = _navidrome_scan_pause_reason(clients)
    if scan_pause:
        logger.info("Rating push drain paused — %s", scan_pause)
        return {
            "pushed": 0,
            "retry": 0,
            "failed": 0,
            "deferred": 0,
            "backlog": backlog_count(),
        }

    def _one(item: tuple[str, int, int]) -> tuple[str, int, int, str, str]:
        track_id, stars, attempts = item
        if not clients:
            return str(track_id), int(stars), int(attempts), "retry", "navidrome unavailable"
        try:
            status = rating_status_for_track(clients, str(track_id), int(stars))
            return str(track_id), int(stars), int(attempts), status, ""
        except Exception as exc:
            return str(track_id), int(stars), int(attempts), "retry", str(exc)

    from concurrent.futures import ThreadPoolExecutor

    effective_workers = max(1, min(int(workers or 1), 8))
    outcomes: list[tuple[str, int, int, str, str]] = []
    stop_error = ""
    stopped = False
    with ThreadPoolExecutor(
        max_workers=effective_workers,
        thread_name_prefix="rating-push",
    ) as pool:
        for start in range(0, len(rows), effective_workers):
            wave = rows[start:start + effective_workers]
            wave_outcomes = list(pool.map(_one, wave))
            outcomes.extend(wave_outcomes)
            for _tid, _stars, _attempts, status, error in wave_outcomes:
                if status in ("retry", "deferred", "failed"):
                    stopped = True
                    stop_error = str(error or "")
                    if status == "deferred":
                        stop_error = stop_error or "deferred: Navidrome import in progress"
                    break
            if stopped:
                break

    pushed = retry = failed = deferred = 0
    with db_session() as session:
        for track_id, stars, attempts, status, error in outcomes:
            if status == "ok":
                session.execute(
                    text(f"DELETE FROM {TABLE} WHERE track_id = :id"),
                    {"id": track_id},
                )
                pushed += 1
            elif status == "not_found":
                session.execute(
                    text(
                        f"UPDATE {TABLE} SET status = 'failed', attempts = attempts + 1,"
                        " last_error = :err, updated_at = :now WHERE track_id = :id"
                    ),
                    {"id": track_id, "err": "not_found", "now": datetime.now()},
                )
                failed += 1
            elif status == "deferred":
                # The import gate skipped the request — not a failure. Do not
                # increment attempts or raise the backoff; check again shortly.
                next_attempt = datetime.now() + timedelta(seconds=30)
                session.execute(
                    text(
                        f"UPDATE {TABLE} SET status = 'pending', last_error = :err,"
                        " next_attempt_at = :next, updated_at = :now WHERE track_id = :id"
                    ),
                    {
                        "id": track_id,
                        "err": "deferred: Navidrome import in progress",
                        "next": next_attempt,
                        "now": datetime.now(),
                    },
                )
                deferred += 1
            else:
                next_attempt = datetime.now() + _retry_delay(int(attempts or 0), error)
                session.execute(
                    text(
                        f"UPDATE {TABLE} SET status = 'retry', attempts = attempts + 1,"
                        " last_error = :err, next_attempt_at = :next,"
                        " updated_at = :now WHERE track_id = :id"
                    ),
                    {
                        "id": track_id, "err": str(error)[:500] or status,
                        "next": next_attempt, "now": datetime.now(),
                    },
                )
                retry += 1
        if stopped:
            # Stop hitting a busy/failing server for the rest of the due queue.
            # Leave untouched rows pending but not immediately due on the next
            # pass; a deferred (import-gate) stop uses the same short pause.
            if stop_error.startswith("deferred"):
                pause = timedelta(seconds=30)
            else:
                pause = _retry_delay(0, stop_error)
            session.execute(
                text(
                    f"UPDATE {TABLE} SET next_attempt_at = :next, updated_at = :now"
                    " WHERE status IN ('pending', 'retry')"
                    " AND (next_attempt_at IS NULL OR next_attempt_at <= :now)"
                ),
                {"next": datetime.now() + pause, "now": datetime.now()},
            )
        session.commit()
    return {
        "pushed": pushed,
        "retry": retry,
        "failed": failed,
        "deferred": deferred,
        "backlog": backlog_count(),
    }


def backlog_count() -> int:
    try:
        _ensure_table()
        with db_session() as session:
            return int(session.execute(
                text(
                    f"SELECT COUNT(*) FROM {TABLE}"
                    " WHERE status IN ('pending', 'retry')"
                )
            ).scalar() or 0)
    except Exception:
        return 0
