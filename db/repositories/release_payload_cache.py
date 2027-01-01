"""A durable, LOSSLESS cache of MusicBrainz release payloads.

WHY THIS EXISTS — and why it is a NEW table
-------------------------------------------
A previous cache lived on ``musicbrainz_releases`` / ``musicbrainz_release_tracks``
(``db/repositories/musicbrainz_cache.py``, since removed). It could not be
repaired in place, for two reasons found by tracing it:

1. **It is LOSSY.** The track table has 8 content columns, while
   ``_flatten_release`` returns ~25 fields per track. Reading a release back
   from it silently drops ``artist_mbid``, ``release_track_mbid``,
   ``work_mbid``, ``tracktotal``, ``writer``, ``composer``, ``lyricist`` and
   ``musicbrainz_genres`` — which are exactly the fields a download import
   reported as empty. And ``get_musicbrainz_release_metadata`` returns a cache
   hit EARLY, so a cached release permanently starves every later caller of
   them.

2. **It is also the download QUEUE's tracking table.** The same rows carry
   ``queue_id``, ``status`` ('queued'/'completed'/'cached'), ``file_path``,
   ``found_filename``, and are FK'd to ``download_queue``;
   ``release_finalizer_service`` reads them to move files and
   ``db_cleanup_service`` ages them out. So it mixes two lifecycles: the queue
   side is PRUNED by retention policy, and the cache side must not be.

⚠️ WORSE: the two writers disagreed about the shape of the same release.
The removed ``musicbrainz_cache.cache_release_metadata`` did
``DELETE ... WHERE release_id`` then re-inserted with ``queue_id`` NULL, which
deleted the per-track queue rows for that release. And the two wrote DIFFERENT
track lists — ``_flatten_release`` returns ``medium.get("track-count")`` as
``tracktotal`` (a per-MEDIUM count, so 3 on disc 1 of a 3-disc set) while
``tracktotal`` on the release is ``len(tracks)``; the frozen ``_flatten_release``
output is the authority, so anything reconstructing it from flattened columns
can disagree.

So this module owns a SEPARATE table that stores the flattened payload as JSONB,
verbatim. Two consequences:

* it cannot drift from ``_flatten_release`` — there are no columns to map;
* a cache hit is byte-identical to a live fetch, so "download tracks and live
  tracks use the same reference point" is true by construction.

FRESHNESS
---------
A release is cached with the time it was fetched and served while younger than
``_TTL_SECONDS``. Past that it is still returned when MusicBrainz cannot be
reached (stale-but-better-than-nothing), and refreshed when it can. That is what
makes "only updated when the release changes" safe: a corrected MusicBrainz
release is picked up within a TTL rather than being frozen forever.
"""

from __future__ import annotations

import json
import time
from typing import Any

import structlog
from sqlalchemy import text

logger = structlog.get_logger(__name__)

__all__ = [
    "get_cached_release_payload",
    "get_cached_release_payload_by_group",
    "store_release_payload",
    "invalidate_release_payload",
    "get_cached_release_raw",
    "get_cached_release_raw_by_group",
    "store_release_raw",
    "invalidate_release_raw",
    "TTL_SECONDS",
]

#: The RAW MusicBrainz release document (the ``media[].tracks[].recording``
#: JSON the scan's ``AlbumReleaseSnapshot`` parses). Stored beside the flattened
#: payload so a release looked up ONCE (scan, album page, download, missing
#: tracks) never has to be fetched from MusicBrainz again for a later scan or
#: import — see ``musicbrainz_service.fetch_release_raw_payload``.
_RAW_TABLE = "musicbrainz_release_raw_payloads"

#: How long a cached release is served without re-asking MusicBrainz.
#: 30 days: long enough that repeat imports cost nothing, short enough that a
#: corrected release or added ISRC is picked up within a month.
TTL_SECONDS = 30 * 24 * 60 * 60

#: Marks a cache read that found nothing, so "no row" is distinguishable from
#: "a row that is not fresh".
_MISS = object()


def _decode(payload: Any) -> dict[str, Any] | None:
    if payload is None:
        return None
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except Exception:
            return None
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _age_seconds(fetched_at: Any) -> float | None:
    """Seconds since ``fetched_at``, or None when it cannot be read.

    ⚠️ COMPUTED IN PYTHON, NOT SQL. ``EXTRACT(EPOCH FROM ...)`` is
    PostgreSQL-only, and a syntax error here is not harmless: the test engine
    disposes the SHARED in-memory database on any ``OperationalError``, which
    wiped ``tracks`` and broke unrelated suites. Subtracting here is portable.
    """
    if fetched_at is None:
        return None
    try:
        from datetime import datetime, timezone

        if isinstance(fetched_at, str):
            fetched_at = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
        if not isinstance(fetched_at, datetime):
            return None
        if fetched_at.tzinfo is None:
            return (datetime.now() - fetched_at).total_seconds()
        return (datetime.now(timezone.utc) - fetched_at).total_seconds()
    except Exception:
        return None


def _table_exists(session: Any, table_name: str) -> bool:
    try:
        from sqlalchemy import inspect

        return bool(inspect(session.get_bind()).has_table(table_name))
    except Exception:
        return False


def _cache_table_exists(session: Any) -> bool:
    """True when the cache table is present.

    ⚠️ REQUIRED, NOT DEFENSIVE. ``db.engine.db_session`` DISPOSES the shared
    engine on any ``OperationalError`` — including "no such table" — which for
    the in-memory test database erases EVERY table and fails unrelated suites
    five queries later. Checking first means a database without this migration
    reads as "no cache" instead of detonating the connection pool.
    """
    return _table_exists(session, "musicbrainz_release_payloads")


def get_cached_release_payload(
    release_id: str,
    *,
    max_age_seconds: float = TTL_SECONDS,
) -> dict[str, Any] | None:
    """The cached flattened release payload, or None.

    ``max_age_seconds`` is the freshness window. ``None`` for the argument
    means "any age" — used as the last-resort fallback when MusicBrainz is
    unreachable.
    """
    release_id = str(release_id or "").strip()
    if not release_id:
        return None
    try:
        from db.engine import db_session
    except Exception:
        return None

    try:
        with db_session() as session:
            if not _cache_table_exists(session):
                return None
            row = session.execute(
                text(
                    "SELECT payload, fetched_at "
                    "FROM musicbrainz_release_payloads "
                    "WHERE release_id = :release_id"
                ),
                {"release_id": release_id},
            ).mappings().first()
    except Exception as exc:
        # A missing table (un-migrated DB) must read as "no cache", never an
        # error: the caller simply fetches live.
        logger.debug("Release payload cache read failed", release_id=release_id, error=str(exc))
        return None

    if row is None:
        return None

    if max_age_seconds is not None:
        age = _age_seconds(row.get("fetched_at"))
        if age is not None and age > float(max_age_seconds):
            logger.debug(
                "Release payload cache is stale",
                release_id=release_id,
                age_days=round(age / 86400, 1),
                ttl_days=round(float(max_age_seconds) / 86400, 1),
            )
            return None

    payload = _decode(row.get("payload"))
    if not payload:
        return None
    # A payload without tracks is useless to every caller (they all reconstruct
    # the tracklist); treat it as a miss so it is refreshed.
    if not payload.get("tracks"):
        return None
    return payload


def get_cached_release_payload_by_group(
    release_group_id: str,
    *,
    max_age_seconds: float = TTL_SECONDS,
) -> dict[str, Any] | None:
    """Find a cached release payload belonging to *release_group_id*.

    The search modal and album lookup often hold a RELEASE-GROUP id while the
    lossless payload cache is keyed by concrete RELEASE id. During a provider
    outage that group id must still resolve to metadata already cached for any
    of its releases, so a cached search result stays usable.
    """
    group_id = str(release_group_id or "").strip()
    if not group_id:
        return None
    try:
        from db.engine import db_session
    except Exception:
        return None
    try:
        with db_session() as session:
            if not _cache_table_exists(session):
                return None
            rows = session.execute(
                text(
                    "SELECT release_id, payload, fetched_at "
                    "FROM musicbrainz_release_payloads "
                    "WHERE CAST(payload AS TEXT) LIKE :needle"
                ),
                {"needle": f"%{group_id}%"},
            ).mappings().all()
    except Exception as exc:
        logger.debug(
            "Release group payload cache read failed",
            release_group_id=group_id,
            error=str(exc),
        )
        return None

    best: tuple[float, dict[str, Any]] | None = None
    for row in rows or []:
        payload = _decode(row.get("payload"))
        if not payload or not payload.get("tracks"):
            continue
        if str(payload.get("release_group_mbid") or "").strip() != group_id:
            continue
        age = _age_seconds(row.get("fetched_at"))
        if (
            max_age_seconds is not None
            and age is not None
            and age > float(max_age_seconds)
        ):
            continue
        rank = age if age is not None else float("inf")
        if best is None or rank < best[0]:
            best = (rank, payload)
    return best[1] if best else None


def store_release_payload(release_id: str, payload: dict[str, Any]) -> bool:
    """Persist a flattened release payload verbatim. Returns True on success.

    Never raises: a cache write failing must not fail the fetch that produced
    the payload.
    """
    release_id = str(release_id or "").strip()
    if not release_id or not isinstance(payload, dict) or not payload.get("tracks"):
        return False
    try:
        from db.engine import db_session
    except Exception:
        return False

    try:
        serialised = json.dumps(payload, default=str)
    except (TypeError, ValueError) as exc:
        logger.debug("Release payload is not serialisable", release_id=release_id, error=str(exc))
        return False

    try:
        with db_session() as session:
            if not _cache_table_exists(session):
                return False
            # JSONB requires an explicit JSONB cast on PostgreSQL; TEXT on
            # SQLite. CAST(... AS TEXT) was rejected by PostgreSQL with
            # "column payload is of type jsonb but expression is of type text",
            # so every cache write failed.
            try:
                _dialect = str(session.get_bind().dialect.name or "").lower()
            except Exception:
                _dialect = ""
            _cast = "JSONB" if _dialect == "postgresql" else "TEXT"
            session.execute(
                text(
                    "INSERT INTO musicbrainz_release_payloads "
                    "  (release_id, payload, fetched_at) "
                    f"VALUES (:release_id, CAST(:payload AS {_cast}), CURRENT_TIMESTAMP) "
                    "ON CONFLICT (release_id) DO UPDATE SET "
                    f"  payload = CAST(:payload AS {_cast}), "
                    "  fetched_at = CURRENT_TIMESTAMP"
                ),
                {"release_id": release_id, "payload": serialised},
            )
        return True
    except Exception as exc:
        logger.debug("Release payload cache write failed", release_id=release_id, error=str(exc))
        return False


def invalidate_release_payload(release_id: str) -> bool:
    """Drop one release's cached payload (a forced refresh).

    ⚠️ Guarded like the read/write paths: an un-migrated database must read as
    "nothing to drop". A bare ``DELETE`` against a missing table raises
    ``OperationalError``, which disposes the shared engine and wipes every table
    in the in-memory test database.
    """
    release_id = str(release_id or "").strip()
    if not release_id:
        return False
    try:
        from db.engine import db_session

        with db_session() as session:
            if not _cache_table_exists(session):
                return False
            session.execute(
                text("DELETE FROM musicbrainz_release_payloads WHERE release_id = :release_id"),
                {"release_id": release_id},
            )
        return True
    except Exception as exc:
        logger.debug("Release payload cache delete failed", release_id=release_id, error=str(exc))
        return False


# ---------------------------------------------------------------------------
# RAW release payloads (the MusicBrainz release document itself)
# ---------------------------------------------------------------------------


def _raw_table_exists(session: Any) -> bool:
    return _table_exists(session, _RAW_TABLE)


def _raw_is_usable(payload: Any) -> bool:
    return bool(
        isinstance(payload, dict)
        and payload.get("id")
        and payload.get("media")
    )


def get_cached_release_raw(
    release_id: str,
    *,
    max_age_seconds: float = TTL_SECONDS,
) -> dict[str, Any] | None:
    """The cached RAW MusicBrainz release document, or None."""
    release_id = str(release_id or "").strip()
    if not release_id:
        return None
    try:
        from db.engine import db_session
    except Exception:
        return None
    try:
        with db_session() as session:
            if not _raw_table_exists(session):
                return None
            row = session.execute(
                text(
                    "SELECT payload, fetched_at "
                    f"FROM {_RAW_TABLE} WHERE release_id = :release_id"
                ),
                {"release_id": release_id},
            ).mappings().first()
    except Exception as exc:
        logger.debug(
            "Raw release payload cache read failed",
            release_id=release_id,
            error=str(exc),
        )
        return None
    if row is None:
        return None
    if max_age_seconds is not None:
        age = _age_seconds(row.get("fetched_at"))
        if age is not None and age > float(max_age_seconds):
            return None
    payload = _decode(row.get("payload"))
    return payload if _raw_is_usable(payload) else None


def get_cached_release_raw_by_group(
    release_group_id: str,
    *,
    max_age_seconds: float = TTL_SECONDS,
) -> dict[str, Any] | None:
    """Find a cached RAW release document belonging to *release_group_id*."""
    group_id = str(release_group_id or "").strip()
    if not group_id:
        return None
    try:
        from db.engine import db_session
    except Exception:
        return None
    try:
        with db_session() as session:
            if not _raw_table_exists(session):
                return None
            rows = session.execute(
                text(
                    "SELECT release_id, payload, fetched_at "
                    f"FROM {_RAW_TABLE} WHERE CAST(payload AS TEXT) LIKE :needle"
                ),
                {"needle": f"%{group_id}%"},
            ).mappings().all()
    except Exception as exc:
        logger.debug(
            "Raw release group payload cache read failed",
            release_group_id=group_id,
            error=str(exc),
        )
        return None
    best: tuple[float, dict[str, Any]] | None = None
    for row in rows or []:
        payload = _decode(row.get("payload"))
        if not _raw_is_usable(payload):
            continue
        group = payload.get("release-group")
        if not isinstance(group, dict) or str(group.get("id") or "").strip() != group_id:
            continue
        age = _age_seconds(row.get("fetched_at"))
        if (
            max_age_seconds is not None
            and age is not None
            and age > float(max_age_seconds)
        ):
            continue
        rank = age if age is not None else float("inf")
        if best is None or rank < best[0]:
            best = (rank, payload)
    return best[1] if best else None


def store_release_raw(release_id: str, payload: dict[str, Any]) -> bool:
    """Persist a RAW MusicBrainz release document verbatim. Best-effort."""
    release_id = str(release_id or "").strip()
    if not release_id or not _raw_is_usable(payload):
        return False
    try:
        from db.engine import db_session
    except Exception:
        return False
    try:
        serialised = json.dumps(payload, default=str)
    except (TypeError, ValueError) as exc:
        logger.debug("Raw release payload is not serialisable", release_id=release_id, error=str(exc))
        return False
    try:
        with db_session() as session:
            if not _raw_table_exists(session):
                return False
            try:
                _dialect = str(session.get_bind().dialect.name or "").lower()
            except Exception:
                _dialect = ""
            _cast = "JSONB" if _dialect == "postgresql" else "TEXT"
            session.execute(
                text(
                    f"INSERT INTO {_RAW_TABLE} "
                    "  (release_id, payload, fetched_at) "
                    f"VALUES (:release_id, CAST(:payload AS {_cast}), CURRENT_TIMESTAMP) "
                    "ON CONFLICT (release_id) DO UPDATE SET "
                    f"  payload = CAST(:payload AS {_cast}), "
                    "  fetched_at = CURRENT_TIMESTAMP"
                ),
                {"release_id": release_id, "payload": serialised},
            )
        return True
    except Exception as exc:
        logger.debug("Raw release payload cache write failed", release_id=release_id, error=str(exc))
        return False


def invalidate_release_raw(release_id: str) -> bool:
    """Drop one release's cached RAW document."""
    release_id = str(release_id or "").strip()
    if not release_id:
        return False
    try:
        from db.engine import db_session

        with db_session() as session:
            if not _raw_table_exists(session):
                return False
            session.execute(
                text(f"DELETE FROM {_RAW_TABLE} WHERE release_id = :release_id"),
                {"release_id": release_id},
            )
        return True
    except Exception as exc:
        logger.debug("Raw release payload cache delete failed", release_id=release_id, error=str(exc))
        return False
