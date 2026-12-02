"""Cross-process write lock shared by rating writers.

V2 apply, ISRC popularity sync and the V1 star resync all update the same
``tracks`` rows. They used to run independently, so a long V2 UPDATE could
collide with an ISRC sync and either wait out a lock timeout or lose the whole
transaction.

The lock is a PostgreSQL advisory lock held for the writer's transaction/session.
On SQLite (tests) or any engine without advisory locks the context yields True
so non-PostgreSQL paths keep working.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import text

from db.engine import db_session

_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('popularr_rating_writer'))"
_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('popularr_rating_writer'))"


@contextmanager
def rating_write_lock() -> Iterator[bool]:
    """Yield True when this caller owns the rating write lock."""
    entered = False
    try:
        with db_session() as session:
            try:
                acquired = bool(session.execute(text(_LOCK_SQL)).scalar())
            except Exception:
                # SQLite, or a connection that cannot use advisory locks.
                entered = True
                yield True
                return
            if not acquired:
                entered = True
                yield False
                return
            entered = True
            try:
                yield True
            finally:
                try:
                    session.execute(text(_UNLOCK_SQL))
                    session.commit()
                except Exception:
                    pass
    except Exception:
        if entered:
            raise
        # A failure to open the lock session must not brick a write path that
        # previously worked without the lock.
        yield True
