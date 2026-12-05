"""Stale-track reconciliation queue.

Removals that cannot be proven safe become tracked rows instead of recurring
forever: REVIEW_REQUIRED, MERGED or ARCHIVED.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Iterable

from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)
TABLE = "stale_track_reconciliation"


def ensure_table() -> None:
    with db_session() as session:
        session.execute(text(
            f"CREATE TABLE IF NOT EXISTS {TABLE} ("
            " track_id TEXT PRIMARY KEY, artist TEXT, album TEXT,"
            " replacement_track_id TEXT, state TEXT NOT NULL,"
            " reason TEXT, first_seen TIMESTAMP, last_seen TIMESTAMP,"
            " grace_until TIMESTAMP)"
        ))
        session.commit()


def enqueue(
    track_ids: Iterable[str],
    *,
    artist: str,
    album: str,
    reason: str,
    state: str = "REVIEW_REQUIRED",
    replacement_track_id: str | None = None,
) -> int:
    ids = [str(t) for t in track_ids or [] if str(t or "").strip()]
    if not ids:
        return 0
    ensure_table()
    now = datetime.now()
    with db_session() as session:
        session.execute(
            text(
                f"INSERT INTO {TABLE} (track_id, artist, album,"
                " replacement_track_id, state, reason, first_seen, last_seen)"
                " VALUES (:id, :artist, :album, :replacement, :state, :reason,"
                " :now, :now)"
                " ON CONFLICT (track_id) DO UPDATE SET"
                " last_seen = :now, state = EXCLUDED.state,"
                " reason = EXCLUDED.reason,"
                " replacement_track_id = COALESCE("
                "   EXCLUDED.replacement_track_id,"
                "   stale_track_reconciliation.replacement_track_id)"
            ),
            [{
                "id": track_id, "artist": artist, "album": album,
                "replacement": replacement_track_id, "state": state,
                "reason": reason, "now": now,
            } for track_id in ids],
        )
        session.commit()
    return len(ids)
