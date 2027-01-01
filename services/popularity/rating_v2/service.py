"""Database orchestration for Rating Engine V2.

The pure rules live in :mod:`engine`. This module owns loading, diagnostic
persistence, and the apply path (stars/files/Navidrome).
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import time as _time
from typing import Any, Callable, Iterable

import structlog
from sqlalchemy import bindparam, func, text, update

from db.engine import db_session
from db.models import Track
from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import (
    RatingV2Result,
    finalize_rating_result,
    rate_library,
    track_id,
)

logger = structlog.get_logger(__name__)

_TRACK_COLUMNS = (
    "id",
    "title",
    "artist",
    "album",
    "album_artist",
    "year",
    "release_year",
    "releasedate",
    "originaldate",
    "listenbrainz_listens",
    "listenbrainz_users",
    "stars",
    "star_rating",
    "stars_reconciled",
    "rating_manual",
    "rating_source",
    "rating_engine_version",
    "rating_input_hash",
    "rating_origin",
    "lb_signal_source",
    "lb_identity_suspect",
    "lb_identity_reason",
    "album_class",
    "v2_route_stars",
    "v2_final_stars",
    "stored_score_inputs",
    "musicbrainz_workid",
    "musicbrainz_artistid",
    "tracktotal",
    "v2_stars",
    "single_release_date",
    "single_date_precision",
    "version_class",
    "canonical_song_id",
    "genres",
    "genre_source",
    "rating_updated_at",
    "rating_migration_id",
    "is_core_track",
    "recording_id",
    "single_confidence_class",
    "version_collision",
    "v2_catalogue_identity",
    "v2_lb_signal",
    "is_single",
    "single_confidence",
    "single_confidence_score",
    "single_sources",
    "single_status",
    "is_live",
    "is_acoustic",
    "is_remix",
    "alternate_take",
    "album_context_live",
    "is_compilation",
    "popularity_frozen",
    "recording_mbid",
    "musicbrainz_albumid",
    "musicbrainz_album_mbid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumtype",
    "spotify_album_type",
    "releasetype",
    "duration",
    "file_path",
    "track_number",
    "disc_number",
    "lastfm_listeners",
    "lastfm_playcount",
    "lastfm_playcount_available",
    "lastfm_score",
    "age_score",
    "popularity",
    "final_score",
    "raw_score",
)

_DIAGNOSTIC_KEYS = (
    "v2_stars",
    "v2_base_stars",
    "v2_demotion_reason",
    "v2_catalogue_identity",
    "v2_catalogue_size",
    "v2_single_override",
    "v2_reason",
    "v2_catalogue_percentile",
    "v2_album_percentile",
    "v2_adjusted_score",
    "v2_album_strength",
    "v2_album_tier",
    "v2_lb_signal",
    "v2_age_adjusted_signal",
    "v2_age_cohort_median",
    "v2_age_cohort_label",
    "v2_single_confidence",
    "v2_five_star_route",
    "v2_five_star_slot_rank",
    "v2_upper_tier_count",
    "v2_upper_tier_max",
    "v2_coverage_ok",
    "v2_diagnostic",
    "rating_origin",
    "lb_signal_source",
    "lb_identity_suspect",
    "lb_identity_reason",
    "album_class",
    "v2_route_stars",
    "v2_final_stars",
    "stored_score_inputs",
    "rating_mode",
    "lb_sample_confidence",
    "shrunk_catalogue_percentile",
    "album_percentile_status",
    "five_star_candidate",
    "upper_tier_rank",
    "single_cap_exception",
    "version_collision",
    "rating_confidence",
    "rating_input_hash",
    "rating_config_version",
    "age_cohort_id",
    "age_cohort_version",
    "single_identity_confidence",
    "single_campaign_confidence",
    "single_confidence_class",
    "single_timing_class",
    "single_match_type",
    "single_release_date",
    "canonical_song_id",
    "recording_id",
    "version_class",
    "core_album_id",
    "is_core_track",
    "v2_computed_at",
)


def _json_sources(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _row_to_track(row: Any) -> dict[str, Any]:
    mapping = row._mapping if hasattr(row, "_mapping") else row

    def get(name: str, default: Any = None) -> Any:
        try:
            value = mapping.get(name, default)
        except Exception:
            return default
        return default if value is None else value

    rid = str(get("id") or "").strip()
    return {
        "track_id": rid,
        "id": rid,
        "title": str(get("title") or ""),
        "artist": str(get("artist") or ""),
        "album_artist": str(get("album_artist") or ""),
        "album": str(get("album") or ""),
        "year": get("year"),
        "release_year": get("release_year"),
        "releasedate": str(get("releasedate") or ""),
        "originaldate": str(get("originaldate") or ""),
        "genres": get("genres") or "",
        "genre_source": get("genre_source") or "",
        "listenbrainz_listens": int(get("listenbrainz_listens", 0) or 0),
        "listenbrainz_users": int(get("listenbrainz_users", 0) or 0),
        "stars": int(get("stars", 0) or get("star_rating", 0) or 0),
        "stars_reconciled": bool(get("stars_reconciled", False)),
        "rating_manual": bool(get("rating_manual", False)),
        "rating_source": str(get("rating_source") or "").strip().casefold(),
        "rating_engine_version": get("rating_engine_version"),
        "rating_input_hash": str(get("rating_input_hash") or ""),
        "rating_origin": str(get("rating_origin") or "").strip().casefold(),
        "lb_signal_source": str(get("lb_signal_source") or "").strip().casefold(),
        "lb_identity_suspect": bool(get("lb_identity_suspect", False)),
        "lb_identity_reason": str(get("lb_identity_reason") or ""),
        "album_class": str(get("album_class") or ""),
        "v2_route_stars": get("v2_route_stars"),
        "v2_final_stars": get("v2_final_stars"),
        "stored_score_inputs": get("stored_score_inputs"),
        "musicbrainz_workid": str(get("musicbrainz_workid") or ""),
        "musicbrainz_artistid": str(get("musicbrainz_artistid") or ""),
        "tracktotal": str(get("tracktotal") or ""),
        "v2_stars": get("v2_stars"),
        "single_release_date": str(get("single_release_date") or ""),
        "single_date_precision": str(get("single_date_precision") or ""),
        "version_class": str(get("version_class") or ""),
        "is_core_track": bool(get("is_core_track", False)),
        "recording_id": str(get("recording_id") or ""),
        "single_confidence_class": str(get("single_confidence_class") or ""),
        "version_collision": bool(get("version_collision", False)),
        "v2_catalogue_identity": str(get("v2_catalogue_identity") or ""),
        "v2_lb_signal": get("v2_lb_signal"),
        "is_single": bool(get("is_single", False)),
        "single_confidence": str(get("single_confidence") or "low").strip().casefold(),
        "single_confidence_score": get("single_confidence_score"),
        "single_sources": _json_sources(get("single_sources")),
        "single_status": str(get("single_status") or ""),
        "is_live": int(get("is_live", 0) or 0),
        "is_acoustic": int(get("is_acoustic", 0) or 0),
        "is_remix": int(get("is_remix", 0) or 0),
        "alternate_take": int(get("alternate_take", 0) or 0),
        "album_context_live": int(get("album_context_live", 0) or 0),
        "is_compilation": int(get("is_compilation", 0) or 0),
        "popularity_frozen": bool(get("popularity_frozen", False)),
        "recording_mbid": str(get("recording_mbid") or ""),
        "musicbrainz_albumid": str(get("musicbrainz_albumid") or ""),
        "musicbrainz_album_mbid": str(get("musicbrainz_album_mbid") or ""),
        "musicbrainz_releasegroupid": str(get("musicbrainz_releasegroupid") or ""),
        "musicbrainz_albumtype": str(get("musicbrainz_albumtype") or ""),
        "spotify_album_type": str(get("spotify_album_type") or ""),
        "releasetype": str(get("releasetype") or ""),
        "duration": get("duration"),
        "file_path": str(get("file_path") or ""),
        "track_number": get("track_number"),
        "disc_number": get("disc_number"),
        "lastfm_listeners": int(get("lastfm_listeners", 0) or 0),
        "lastfm_playcount": int(get("lastfm_playcount", 0) or 0),
        "lastfm_playcount_available": bool(
            get("lastfm_playcount_available", True)
        ),
        "lastfm_score": get("lastfm_score"),
        "age_score": get("age_score"),
        "popularity": get("popularity"),
        "final_score": get("final_score"),
        "raw_score": get("raw_score"),
        "_resync": True,
    }


def _single_date_from_sources(row: dict[str, Any]) -> tuple[str, str]:
    """Matched single source date plus DAY/MONTH/YEAR precision."""
    stored = str(row.get("single_release_date") or "").strip()
    if stored:
        precision = str(row.get("single_date_precision") or "").strip().upper()
        if not precision:
            precision = "DAY" if len(stored) >= 10 else "MONTH" if len(stored) >= 7 else "YEAR"
        return stored, precision
    sources = row.get("single_sources") or []
    if isinstance(sources, list):
        for source in sources:
            if not isinstance(source, dict):
                continue
            metadata = source.get("metadata") or {}
            date = str(metadata.get("release_date") or "").strip()
            if date:
                precision = "DAY" if len(date) >= 10 else "MONTH" if len(date) >= 7 else "YEAR"
                return date, precision
            year = metadata.get("release_year")
            try:
                if year:
                    return f"{int(year):04d}", "YEAR"
            except (TypeError, ValueError):
                continue
    return "", ""


def _enrich_single_dates(rows: list[dict[str, Any]]) -> None:
    """Populate the matched single release date without using the album date."""
    cache: dict[str, tuple[str, str]] = {}
    for row in rows:
        legacy = str(row.get("single_confidence") or "").strip().casefold()
        if legacy not in {"high", "medium", "confirmed", "user"}:
            continue
        key = str(row.get("canonical_song_id") or row.get("id") or "")
        if key and key in cache:
            date, precision = cache[key]
        else:
            date, precision = _single_date_from_sources(row)
            if key:
                cache[key] = (date, precision)
        if date:
            row["single_release_date"] = date
            row["single_date_precision"] = precision


def load_rating_v2_rows(
    *,
    artist: str | None = None,
    album: str | None = None,
) -> list[dict[str, Any]]:
    where = ["COALESCE(title, '') <> ''"]
    params: dict[str, Any] = {}
    if artist:
        where.append("COALESCE(NULLIF(album_artist, ''), artist) = :artist")
        params["artist"] = artist
    if album:
        where.append("album = :album")
        params["album"] = album
    sql = (
        "SELECT " + ", ".join(_TRACK_COLUMNS) + " FROM tracks WHERE "
        + " AND ".join(where)
        + " ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album, disc_number, track_number"
    )
    with db_session() as session:
        rows = session.execute(text(sql), params).fetchall() or []
    tracks = [_row_to_track(row) for row in rows]
    # MusicBrainz's own release track count is the authoritative cap size for
    # a partial local album. It is optional: a test/partial DB without the
    # cache table simply falls back to local core count.
    try:
        from sqlalchemy import inspect as _sa_inspect
        from db.engine import get_engine

        _table_names = set(_sa_inspect(get_engine()).get_table_names())
        _release_ids = sorted({
            str(track.get("musicbrainz_albumid") or "").strip()
            for track in tracks
            if str(track.get("musicbrainz_albumid") or "").strip()
        })
        _has_release_columns = False
        if "musicbrainz_releases" in _table_names:
            _release_columns = {
                col["name"]
                for col in _sa_inspect(get_engine()).get_columns(
                    "musicbrainz_releases"
                )
            }
            _has_release_columns = {
                "release_id", "total_tracks"
            } <= _release_columns
        if _release_ids and _has_release_columns:
            with db_session() as session:
                release_rows = session.execute(
                    text(
                        "SELECT release_id, total_tracks FROM musicbrainz_releases "
                        "WHERE release_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": _release_ids},
                ).fetchall() or []
            totals = {
                str(row[0] or "").strip().casefold(): int(row[1] or 0)
                for row in release_rows
                if int(row[1] or 0) > 0
            }
            for track in tracks:
                release_id = str(track.get("musicbrainz_albumid") or "").strip().casefold()
                if release_id and totals.get(release_id):
                    track["mb_release_total_tracks"] = totals[release_id]
    except Exception as exc:
        logger.debug("MusicBrainz release track-count lookup unavailable", error=str(exc))
    _enrich_single_dates(tracks)
    return tracks


#: Bounded write batches. A whole-catalogue UPDATE held one transaction (and
#: the row locks for every touched track) until the very end; a lock wait or a
#: database restart then discarded all of it. 500 rows keeps each transaction
#: short enough to commit between other writers.
_V2_WRITE_BATCH = 500


def _apply_settings() -> dict[str, Any]:
    """The normalised ``rating_v2.apply`` block (never raises)."""
    try:
        from services.popularity.rating_v2.config import get_rating_v2_config

        block = get_rating_v2_config().get("apply")
        return block if isinstance(block, dict) else {}
    except Exception:
        return {}


def _write_batch_size() -> int:
    """Rows per write statement. Larger = fewer round trips, more lock time."""
    try:
        value = int(_apply_settings().get("write_batch_size") or _V2_WRITE_BATCH)
    except (TypeError, ValueError):
        value = _V2_WRITE_BATCH
    return max(100, min(value, 5000))


def _apply_workers() -> int:
    try:
        value = int(_apply_settings().get("workers") or 4)
    except (TypeError, ValueError):
        value = 4
    return max(1, min(value, 32))


def _navidrome_push_workers() -> int:
    """Navidrome parallelism: default 1 (polite single writer for SQLite)."""
    try:
        value = int(_apply_settings().get("navidrome_workers") or 1)
    except (TypeError, ValueError):
        value = 1
    return max(1, min(value, 8))


def _navidrome_push_limit() -> int:
    try:
        return max(1, int(_apply_settings().get("navidrome_push_limit") or 200))
    except (TypeError, ValueError):
        return 200


def _is_retryable_write_error(exc: BaseException) -> bool:
    # The process-wide outage breaker raises its own exception type; match it
    # explicitly so a DB restart is retried even if the wording changes.
    if type(exc).__name__ == "DatabaseUnavailable":
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "lock timeout",
            "locknotavailable",
            "deadlock detected",
            "canceling statement",
            "connection",
            "server closed the connection",
            "in recovery mode",
            "recovery",
            "recovering",
            "database unavailable",
            "not yet accepting",
            "could not translate host name",
            "could not connect",
            "could not serialize",
        )
    )


#: How long ONE batch may keep retrying while the database restarts. A Postgres
#: crash recovery can take minutes; the old 4 attempts (~15s) gave up and killed
#: the whole job, discarding the in-memory plan but NOT the batches already
#: committed. Each committed batch is idempotent, so waiting is always safe.
_V2_WRITE_RETRY_BUDGET_SECONDS = 900.0
_V2_WRITE_BACKOFF_CAP_SECONDS = 30.0
#: How long a half-written diagnostics run stays resumable. A new full run is
#: cheap enough that an older checkpoint should not silently suppress a rewrite.
_V2_PROGRESS_TTL_SECONDS = 6 * 3600.0


def _execute_batched_update(
    stmt: Any,
    params: list[dict[str, Any]],
    *,
    label: str,
    on_batch: Callable[[int, str], None] | None = None,
    lock_reason: str | None = None,
    lock_operation: str = "",
) -> int:
    """Commit ``stmt`` in bounded batches, riding through DB restarts.

    ⚠️ A batch that has COMMITTED stays committed; only the in-flight batch is
    retried. If the whole process dies, the job restarts from the beginning
    (idempotent UPDATEs), not from the last batch — but no committed work is
    lost.

    When ``lock_reason`` is supplied, the catalogue mutation lock is taken only
    around the actual batch write.  It used to wrap the whole multi-batch loop,
    so a DB restart retry waiting up to 15 minutes kept the global catalogue
    lock held for the entire outage (reported: ``rating_v2_apply`` stars lock
    held 1930s, blocking playlist publishes and imports).
    """
    total = 0
    batch_size = _write_batch_size()
    cursor = 0
    while cursor < len(params):
        chunk = params[cursor:cursor + batch_size]
        deadline = _time.monotonic() + _V2_WRITE_RETRY_BUDGET_SECONDS
        attempt = 0
        while True:
            try:
                def _commit(_chunk: list[dict[str, Any]]) -> None:
                    with db_session() as session:
                        session.execute(stmt, _chunk)
                        session.commit()

                if lock_reason is not None:
                    with catalogue_mutation_lock(
                        lock_reason, timeout=60.0, operation=lock_operation
                    ) as acquired:
                        if not acquired:
                            raise RuntimeError(
                                f"catalogue mutation lock timeout while writing {label}"
                            )
                        _commit(chunk)
                else:
                    _commit(chunk)
                break
            except Exception as exc:
                if (
                    not _is_retryable_write_error(exc)
                    or _time.monotonic() >= deadline
                ):
                    raise
                attempt += 1
                # Honour the breaker's own advertised pause when it has one, so
                # we do not hammer a database that is still recovering.
                try:
                    from db.engine import db_outage_retry_after

                    retry_after = float(db_outage_retry_after() or 0.0)
                except Exception:
                    retry_after = 0.0
                delay = min(
                    _V2_WRITE_BACKOFF_CAP_SECONDS,
                    max(retry_after, 2 ** min(attempt, 5)),
                )
                remaining = max(0.0, deadline - _time.monotonic())
                logger.warning(
                    "Rating V2 write batch waiting for the database",
                    label=label,
                    batch_start=cursor,
                    batch_size=len(chunk),
                    attempt=attempt,
                    retry_in_s=round(delay, 1),
                    remaining_s=round(remaining, 0),
                    error=str(exc).splitlines()[0],
                )
                _time.sleep(min(delay, remaining) if remaining else delay)
        total += len(chunk)
        if on_batch is not None:
            try:
                on_batch(total, str(chunk[-1].get("b_id") or ""))
            except Exception as exc:
                logger.debug(
                    "Rating V2 batch progress callback failed",
                    label=label, error=str(exc),
                )
        cursor += len(chunk)
    return total


def _progress_ts_key(value: Any) -> str:
    """Normalise a DB timestamp (datetime or string) to one comparable key."""
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(
                value.replace("Z", "").replace(" ", "T")
            )
        except Exception:
            return value[:19].replace("T", " ")
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.replace(tzinfo=None)
        return value.replace(microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    return str(value)[:19]


def _progress_is_fresh(updated_at: Any) -> bool:
    try:
        if isinstance(updated_at, str):
            updated_at = datetime.fromisoformat(updated_at.replace("Z", ""))
        if isinstance(updated_at, datetime):
            if updated_at.tzinfo is not None:
                updated_at = updated_at.replace(tzinfo=None)
            return (
                datetime.now() - updated_at
            ).total_seconds() <= _V2_PROGRESS_TTL_SECONDS
    except Exception:
        return False
    return False


def _load_progress(state_key: str) -> dict[str, Any] | None:
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT computed_at, cursor_id, total, status, updated_at "
                    "FROM rating_v2_progress WHERE state_key = :k"
                ),
                {"k": state_key},
            ).fetchone()
    except Exception as exc:
        logger.debug("Rating V2 progress read failed", error=str(exc))
        return None
    if row is None:
        return None
    mapping = getattr(row, "_mapping", None) or row
    try:
        return dict(mapping)
    except Exception:
        return {
            "computed_at": row[0], "cursor_id": row[1], "total": row[2],
            "status": row[3], "updated_at": row[4],
        }


def _save_progress(
    state_key: str,
    *,
    computed_at: datetime,
    cursor_id: str | None,
    total: int,
    status: str,
) -> None:
    params = {
        "k": state_key, "c": computed_at, "cur": cursor_id,
        "t": total, "st": status, "u": datetime.now(),
    }
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "UPDATE rating_v2_progress SET computed_at = :c, "
                    "cursor_id = :cur, total = :t, status = :st, "
                    "updated_at = :u WHERE state_key = :k"
                ),
                params,
            )
            if not getattr(result, "rowcount", 0):
                session.execute(
                    text(
                        "INSERT INTO rating_v2_progress "
                        "(state_key, computed_at, cursor_id, total, status, updated_at) "
                        "VALUES (:k, :c, :cur, :t, :st, :u)"
                    ),
                    params,
                )
            session.commit()
    except Exception as exc:
        logger.debug("Rating V2 progress write failed", error=str(exc))


def _clear_progress(state_key: str) -> None:
    try:
        with db_session() as session:
            session.execute(
                text("DELETE FROM rating_v2_progress WHERE state_key = :k"),
                {"k": state_key},
            )
            session.commit()
    except Exception as exc:
        logger.debug("Rating V2 progress clear failed", error=str(exc))


def _resume_computed_at(state_key: str) -> datetime | None:
    progress = _load_progress(state_key)
    if not progress or progress.get("status") != "running":
        return None
    if not _progress_is_fresh(progress.get("updated_at")):
        return None
    value = progress.get("computed_at")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(
                value.replace("Z", "").replace(" ", "T")
            )
        except Exception:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.replace(tzinfo=None)
        return value.replace(microsecond=0)
    return None


def _row_is_manual_user_rating(row: dict[str, Any]) -> bool:
    if bool(row.get("rating_manual")):
        return True
    source = str(row.get("rating_source") or "").strip().casefold()
    if source == "user":
        return True
    return str(row.get("single_confidence") or "").strip().casefold() == "user"


def _row_previous_rating_origin(row: dict[str, Any]) -> str:
    if _row_is_manual_user_rating(row):
        return "user"
    explicit = str(row.get("rating_origin") or "").strip().casefold()
    if explicit in {"v2", "legacy", "fallback", "inherit"}:
        return explicit
    source = str(row.get("rating_source") or "").strip().casefold()
    if source in {"popularr_v2", "popularr_v2_engine", "v2"}:
        return "v2"
    try:
        if int(row.get("rating_engine_version") or 0) == 2:
            return "v2"
    except (TypeError, ValueError):
        pass
    return "legacy"


def _confidence_gate_override_requested(
    cfg: dict[str, Any], migration_override: bool | None
) -> bool:
    if migration_override is not None:
        return bool(migration_override)
    if bool(cfg.get("migration_override")) or bool(
        cfg.get("rating_migration_override")
    ):
        return True
    if bool((cfg.get("confidence_gate") or {}).get("override")):
        return True
    if bool((cfg.get("apply") or {}).get("bypass_confidence_gate")):
        return True
    return bool(cfg.get("bypass_confidence_gate"))


def _c9_gate_applies(row: dict[str, Any], result: RatingV2Result) -> bool:
    """C9 low-confidence migration gate.

    Legacy → V2 and V2 → V2 changes of |Δ| ≥ 2 are gated when the single is
    low-confidence and coverage is below 85%.
    """
    previous = int(row.get("stars") or 0)
    proposed = int(result.stars or 0)
    if previous <= 0 or abs(proposed - previous) < 2:
        return False
    previous_origin = _row_previous_rating_origin(row)
    if previous_origin not in {"legacy", "v2", "fallback", "inherit"}:
        return False
    new_origin = str(result.rating_origin or "v2").strip().casefold()
    if new_origin not in {"v2", "fallback", "inherit"}:
        return False
    cls = str(
        result.single_confidence_class
        or row.get("single_confidence_class")
        or ""
    ).strip().upper()
    if cls:
        single_low = cls in {"LOW", "NONE", "UNVERIFIED"}
    else:
        single_low = (
            str(row.get("single_confidence") or "low").strip().casefold()
            == "low"
        )
    if not single_low:
        return False
    coverage = result.coverage_fraction
    if coverage is None:
        coverage = 1.0 if result.coverage_ok else 0.0
    return float(coverage) < 0.85


def _diagnostic_values(result: RatingV2Result, computed_at: datetime) -> dict[str, Any]:
    values = result.as_dict()
    values["v2_computed_at"] = computed_at
    return values


def persist_v2_diagnostics(
    results: dict[str, RatingV2Result],
    *,
    computed_at: datetime | None = None,
    state_key: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> int:
    """Write only the V2 diagnostic columns. Never touches ``stars``.

    ``state_key`` opts into crash resume: the run's ``computed_at`` and the last
    committed track id are persisted, so a restarted job skips the batches it
    already wrote with the SAME computed_at instead of rewriting the catalogue.

    ``on_progress`` receives ``(written, total)`` after every committed batch.
    This is the longest silent phase of a full-library run — 68k rows is ~137
    batches — and without it the job sat at one "Writing V2 diagnostics…" line
    until it finished.
    """
    if not results:
        return 0
    computed_at = (computed_at or datetime.now()).replace(microsecond=0)
    params = []
    for rid, result in results.items():
        values = _diagnostic_values(result, computed_at)
        params.append({"b_id": rid, **values})

    skipped = 0
    resume_now = False
    if state_key:
        progress = _load_progress(state_key)
        if progress and progress.get("status") == "running":
            same_run = _progress_ts_key(progress.get("computed_at")) == _progress_ts_key(
                computed_at
            )
            if same_run and _progress_is_fresh(progress.get("updated_at")):
                resume_now = True
                cursor = str(progress.get("cursor_id") or "")
                if cursor:
                    ids = [str(p["b_id"]) for p in params]
                    try:
                        skipped = ids.index(cursor) + 1
                    except ValueError:
                        skipped = 0
        if not resume_now:
            _save_progress(
                state_key,
                computed_at=computed_at,
                cursor_id=None,
                total=len(params),
                status="running",
            )
    if skipped:
        if skipped >= len(params):
            logger.info(
                "Rating V2 diagnostics already up to date — skipped rewrite",
                skipped=skipped, total=len(params),
            )
        else:
            logger.info(
                "Rating V2 diagnostics resuming after a crash",
                skipped=skipped, total=len(params),
            )
        params = params[skipped:]
    if not params:
        return 0

    # The reports count must describe the WHOLE write, not the resumed tail, so
    # a resumed run still climbs to 100% rather than starting at the crash point.
    grand_total = len(results)
    already_done = skipped

    def _on_batch(_written: int, last_id: str) -> None:
        if state_key:
            _save_progress(
                state_key,
                computed_at=computed_at,
                cursor_id=last_id,
                total=len(results),
                status="running",
            )
        if on_progress is not None:
            try:
                on_progress(already_done + _written, grand_total)
            except Exception as exc:
                logger.debug("Rating V2 diagnostics progress failed", error=str(exc))

    # Core UPDATE, not ORM bulk update: the latter treats ``b_id`` as a mapped
    # primary key and rejects the statement before SQL reaches the database.
    stmt = (
        update(Track.__table__)
        .where(Track.__table__.c.id == bindparam("b_id"))
        .values({key: bindparam(key) for key in _DIAGNOSTIC_KEYS})
    )
    return _execute_batched_update(
        stmt, params, label="diagnostics", on_batch=_on_batch
    )


def _changed_rows(
    rows: list[dict[str, Any]],
    results: dict[str, RatingV2Result],
) -> list[dict[str, Any]]:
    changed: list[dict[str, Any]] = []
    for row in rows:
        rid = track_id(row)
        result = results.get(rid)
        if result is None:
            continue
        before = int(row.get("stars") or 0)
        if before == result.stars:
            continue
        changed.append({
            "track_id": rid,
            "artist": str(row.get("album_artist") or row.get("artist") or ""),
            "album": str(row.get("album") or ""),
            "title": str(row.get("title") or ""),
            "before": before,
            "after": result.stars,
            "reason": result.reason,
            "catalogue_percentile": result.catalogue_percentile,
            "album_percentile": result.album_percentile,
            "album_tier": result.album_tier,
            "adjusted_score": result.adjusted_score,
            "single_confidence": result.single_confidence,
            "diagnostic": result.diagnostic,
        })
    return changed


def _histogram(rows: Iterable[dict[str, Any]], results: dict[str, RatingV2Result], field: str) -> dict[int, int]:
    counts = {n: 0 for n in range(1, 6)}
    for row in rows:
        if field == "before":
            stars = int(row.get("stars") or 0)
        else:
            result = results.get(track_id(row))
            stars = int(result.stars) if result else 0
        if 1 <= stars <= 5:
            counts[stars] += 1
    return counts


from services.catalogue_mutation_lock import catalogue_mutation_lock


def apply_v2_stars(
    rows: list[dict[str, Any]],
    results: dict[str, RatingV2Result],
    *,
    write_file_tags: bool = False,
    sync_navidrome: bool = False,
    migration_id: str | None = None,
    on_stars_progress: Callable[[int, int], None] | None = None,
    reconciled: bool = True,
    force_existing: bool = False,
) -> dict[str, Any]:
    """Write V2 stars, then optionally file tags and Navidrome ratings."""
    def _reconciled_false(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return value.strip().lower() in {"false", "0", "f", "no"}
        return not bool(value)

    def _needs_reconcile(row: dict[str, Any], result: RatingV2Result) -> bool:
        rid = track_id(row)
        if rid not in results:
            return False
        if force_existing or int(row.get("stars") or 0) != result.stars:
            return True
        # An UNRATED row whose stored stars is NULL (never rated) and whose V2
        # result is 0★ compares EQUAL as a number but not as a value: the
        # column stayed NULL while v2_final_stars recorded 0, so the report
        # showed "0★" next to a blank rating. Write the 0 once.
        if row.get("stars") is None and int(result.stars or 0) == 0:
            return True
        # A provisional row whose stars happen to be unchanged still needs
        # stars_reconciled flipped to TRUE; otherwise the skip gate forces it
        # through every later scan forever.
        if bool(reconciled) and _reconciled_false(row.get("stars_reconciled")):
            return True
        # Legacy provenance must be rewritten after the C4 migration even
        # when the computed stars happen to match the old value.
        if (
            str(row.get("rating_origin") or "").strip().casefold() == "legacy"
            and str(result.rating_origin or "").strip().casefold() != "legacy"
        ):
            return True
        return False

    changed_ids = [
        track_id(row)
        for row in rows
        if track_id(row) in results
        and _needs_reconcile(row, results[track_id(row)])
        and not _row_is_manual_user_rating(row)
        and results[track_id(row)].rating_origin != "user"
    ]
    if not changed_ids:
        return {"stars": 0, "files": 0, "file_failures": 0, "navidrome": 0,
                "migration_id": migration_id or ""}

    _now = datetime.now()
    _migration_id = migration_id or f"v2-{_now.strftime('%Y%m%d%H%M%S')}"
    _rows_by_id = {track_id(row): row for row in rows}
    _before_by_id = {
        track_id(row): int(row.get("stars") or 0) for row in rows
    }
    params = [
        {
            "b_id": rid,
            "stars": int(results[rid].stars),
            "final": int(
                results[rid].final_stars
                if results[rid].final_stars is not None
                else results[rid].stars
            ),
            "origin": (
                results[rid].rating_origin
                or _row_previous_rating_origin(_rows_by_id.get(rid, {}))
            ),
            "prev": _before_by_id.get(rid, 0),
            "now": _now,
            "mid": _migration_id,
            "reconciled": bool(reconciled),
        }
        for rid in changed_ids
    ]
    stmt = (
        update(Track.__table__)
        .where(Track.__table__.c.id == bindparam("b_id"))
        .values(
            stars=bindparam("stars"),
            v2_stars=bindparam("stars"),
            v2_final_stars=bindparam("final"),
            rating_origin=bindparam("origin"),
            stars_reconciled=bindparam("reconciled"),
            # Explicit provenance: an engine rating is never a user override.
            rating_source="popularr_v2",
            rating_engine_version=2,
            rating_updated_at=bindparam("now"),
            rating_migration_id=bindparam("mid"),
            # Keep the ORIGINAL pre-V2 value for rollback (written once).
            previous_stars=func.coalesce(
                Track.__table__.c.previous_stars, bindparam("prev")
            ),
        )
    )
    _execute_batched_update(
        stmt,
        params,
        label="stars",
        lock_reason="rating_v2_apply",
        lock_operation="stars",
        on_batch=(
            (lambda written, _last: on_stars_progress(written, len(params)))
            if on_stars_progress is not None
            else None
        ),
    )

    file_ok: list[str] = []
    file_failures = 0
    if write_file_tags:
        from services.metadata.tag_file_service import (
            _resolve_music_file_path,
            write_rating_to_file,
        )

        by_id = {track_id(row): row for row in rows}
        to_write = [(rid, by_id.get(rid, {})) for rid in changed_ids]

        def _write(item: tuple[str, dict[str, Any]]) -> tuple[str, bool]:
            rid, row = item
            path = _resolve_music_file_path(str(row.get("file_path") or ""))
            if not path:
                return rid, False
            try:
                return rid, bool(write_rating_to_file(path, results[rid].stars))
            except Exception as exc:
                logger.debug("V2 rating file write failed", track_id=rid, error=str(exc))
                return rid, False

        # File writes can take minutes for a large library. Take the catalogue
        # lock per small batch instead of for the whole run so the Navidrome
        # import and other mutations can interleave between batches. Kept small
        # because a slow disk batch used to hold the global lock for 30-77s.
        file_batch_size = max(1, _apply_workers() * 2)
        with ThreadPoolExecutor(
            max_workers=_apply_workers(), thread_name_prefix="rating-v2-tags"
        ) as pool:
            for start in range(0, len(to_write), file_batch_size):
                batch = to_write[start:start + file_batch_size]
                with catalogue_mutation_lock(
                    "rating_v2_apply", timeout=60.0, operation="file_tags"
                ) as batch_acquired:
                    if not batch_acquired:
                        logger.warning(
                            "V2 rating file tag batch skipped — catalogue mutation lock unavailable",
                            count=len(batch),
                        )
                        file_failures += len(batch)
                        continue
                    for rid, ok in pool.map(_write, batch):
                        if ok:
                            file_ok.append(rid)
                        else:
                            file_failures += 1
        if file_ok:
            try:
                from services.scanning.reconciliation import confirm_local_writes

                with catalogue_mutation_lock(
                    "rating_v2_apply", timeout=60.0, operation="confirm_local_writes"
                ) as confirm_acquired:
                    if confirm_acquired:
                        confirm_local_writes(file_ok, bulk=True)
                    else:
                        logger.warning(
                            "V2 local-write confirmation skipped — catalogue mutation lock unavailable",
                            count=len(file_ok),
                        )
            except Exception as exc:
                logger.debug("V2 pending-clear failed", error=str(exc))

    nav_synced = 0
    nav_queued = 0
    nav_backlog = 0
    if sync_navidrome:
        # DB stars are already committed above. Navidrome is a separate,
        # resumable side effect: enqueue every change, then drain a bounded
        # slice. A timeout leaves a tracked backlog, never a failed rating apply.
        try:
            from services.navidrome.rating_push_queue import (
                backlog_count,
                drain,
                enqueue_many,
            )

            nav_queued = enqueue_many(
                (rid, int(results[rid].stars)) for rid in changed_ids
            )
            drained = drain(
                limit=_navidrome_push_limit(),
                workers=_navidrome_push_workers(),
            )
            nav_synced = int(drained.get("pushed") or 0)
            nav_backlog = int(drained.get("backlog") or backlog_count())
        except Exception as exc:
            logger.warning("V2 Navidrome push queue unavailable", error=str(exc))

    return {
        "stars": len(changed_ids),
        "files": len(file_ok),
        "file_failures": file_failures,
        "navidrome": nav_synced,
        "navidrome_queued": nav_queued,
        "navidrome_backlog": nav_backlog,
        "migration_id": _migration_id,
    }


def sync_v2_stars_to_files_and_navidrome(
    *,
    artist: str | None = None,
    album: str | None = None,
    write_file_tags: bool = False,
    sync_navidrome: bool = False,
) -> dict[str, Any]:
    """Push already-committed V2 stars to files and Navidrome without re-rating."""
    rows = load_rating_v2_rows(artist=artist, album=album)
    rated = [row for row in rows if int(row.get("stars") or 0) > 0]
    results = {
        track_id(row): RatingV2Result(
            track_id=track_id(row), stars=int(row.get("stars") or 0)
        )
        for row in rated
    }
    result = apply_v2_stars(
        rows,
        results,
        write_file_tags=write_file_tags,
        sync_navidrome=sync_navidrome,
        reconciled=True,
        force_existing=True,
    )
    if not isinstance(result, dict):
        return {
            "ok": False,
            "stars": 0,
            "files": 0,
            "file_failures": 0,
            "navidrome": 0,
            "navidrome_queued": 0,
            "navidrome_backlog": 0,
            "migration_id": "",
            "error": "Another catalogue mutation is active; V2 sync was skipped.",
        }
    return result


def _run_rating_v2_impl(
    *,
    artist: str | None = None,
    album: str | None = None,
    albums: Iterable[str] | None = None,
    apply: bool = False,
    write_file_tags: bool = False,
    sync_navidrome: bool = False,
    config: dict[str, Any] | None = None,
    progress: Callable[[float, str], None] | None = None,
    persist_diagnostics: bool | None = None,
    quiet: bool = False,
    reconciled: bool = True,
    migration_override: bool | None = None,
) -> dict[str, Any]:
    """Load, rate, write the preview snapshot or apply ratings.

    ``apply=False`` is the safe preview: results go to the preview snapshot
    file, and stars / diagnostics / audio files / Navidrome are untouched
    unless a caller explicitly opts into ``persist_diagnostics=True``.

    ``progress`` receives ``(percent, detail)`` at each stage. Both the preview
    and apply run long enough that a silent background job looks hung.
    """
    cfg = config or get_rating_v2_config()
    if persist_diagnostics is None:
        # A preview must not rewrite the production diagnostic columns: those
        # describe the last APPLIED V2 rating. Preview output goes to a
        # run snapshot file instead. Callers can still opt into the old
        # behaviour explicitly with persist_diagnostics=True.
        persist_diagnostics = (
            bool((cfg.get("apply") or {}).get("persist_diagnostics", True))
            if apply
            else False
        )
    target_albums = {str(a).strip() for a in (albums or ()) if str(a).strip()}
    if album:
        target_albums = {str(album).strip()}
    scope = "library"
    if artist and len(target_albums) == 1:
        scope = f"{artist} — {next(iter(target_albums))}"
    elif artist and target_albums:
        scope = f"{artist} — {len(target_albums)} album(s)"
    elif artist:
        scope = artist
    mode = "apply" if apply else "preview"
    # One checkpoint per write scope. A restarted job reuses the same
    # ``computed_at`` and skips diagnostics already committed in this run.
    state_scope = (
        album
        or ("batch:" + "|".join(sorted(target_albums)) if target_albums else "")
        or "*"
    )
    diagnostics_state_key = f"v2:diagnostics:{artist or '*'}:{state_scope}"

    def _stage(percent: float, detail: str) -> None:
        if not quiet:
            try:
                from helpers.logging_config import log_unified

                log_unified(f"[RATING_V2] {detail}")
            except Exception:
                logger.info("Rating V2 progress", detail=detail)
        if progress is not None:
            try:
                progress(percent, detail)
            except Exception:
                logger.debug("Rating V2 progress callback failed", detail=detail)

    # ⭐ ITEM COUNTS FOR THE DASHBOARD.
    #
    # The progress record carried only a percentage and a sentence, so the
    # dashboard rendered "0/?" for the whole job (its list header reads
    # ``processed_items``/``total_items``). Every scan type that reports a count
    # also reports those two fields; V2 now does the same.
    _item_total = [0]

    def _stage_items(percent: float, detail: str, done: int) -> None:
        if progress is None:
            return
        try:
            progress(
                percent,
                detail,
                {"processed_items": int(done), "total_items": int(_item_total[0])},
            )
        except TypeError:
            # A caller with the two-argument signature (older tests/aliases).
            try:
                progress(percent, detail)
            except Exception:
                logger.debug("Rating V2 progress callback failed", detail=detail)
        except Exception:
            logger.debug("Rating V2 progress callback failed", detail=detail)

    # ⭐ THROTTLE THE PER-BATCH UPDATES. 68k tracks is ~137 batches; one progress
    # write per batch is 137 tiny DB transactions competing with the writes that
    # matter. Report at most every ~1.5s, and ALWAYS the final batch so the bar
    # cannot stall short of its end.
    _last_report = [0.0]
    _last_logged = [0]

    def _write_progress_cb(written: int, total_items: int) -> None:
        pct = 60.0 + (20.0 * (written / total_items)) if total_items else 60.0
        _final = bool(total_items) and written >= total_items
        # The first batch must always land, so the bar leaves 60% immediately.
        _at_least_once = written <= _write_batch_size()
        if (
            not _final
            and not _at_least_once
            and (_time.monotonic() - _last_report[0]) < 1.5
        ):
            return
        _last_report[0] = _time.monotonic()
        _stage_items(
            min(80.0, pct),
            f"Wrote V2 diagnostics for {written:,} / {total_items:,} track(s)…",
            written,
        )
        # One log line per 5,000 rows (plus the final one) — enough to see the
        # job moving in the log without 137 entries per run.
        if not quiet and (_final or written == 0 or written // 5000 != _last_logged[0]):
            _last_logged[0] = written // 5000
            try:
                from helpers.logging_config import log_unified

                log_unified(
                    f"[RATING_V2] Diagnostics written {written:,}/{total_items:,}"
                    + (f" ({100 * written / total_items:.0f}%)" if total_items else "")
                )
            except Exception:
                pass

    def _stars_progress_cb(written: int, total_changed: int) -> None:
        """Report the star UPDATE (80→95%) — the other silent batch loop."""
        _final = bool(total_changed) and written >= total_changed
        if (
            not _final
            and written > _write_batch_size()
            and (_time.monotonic() - _last_report[0]) < 1.5
        ):
            return
        _last_report[0] = _time.monotonic()
        pct = 80.0 + (15.0 * (written / total_changed)) if total_changed else 80.0
        _stage_items(
            min(95.0, pct),
            f"Writing {written:,} / {total_changed:,} star change(s)…",
            written,
        )
        if not quiet and (_final or written // 5000 != _last_logged[0]):
            _last_logged[0] = written // 5000
            try:
                from helpers.logging_config import log_unified

                log_unified(f"[RATING_V2] Stars written {written:,}/{total_changed:,}")
            except Exception:
                pass

    _stage(2.0, f"Rating V2 {mode} starting — scope={scope}")
    # ⭐ The whole library is loaded even for an artist/album-scoped resync.
    # Age-cohort medians and artist percentiles are meaningless inside a subset;
    # only the WRITE scope is narrowed below.
    _stage(5.0, "Loading scored tracks from the library…")
    all_rows = load_rating_v2_rows()
    _item_total[0] = len(all_rows)
    _stage_items(
        15.0,
        f"Loaded {len(all_rows):,} track(s); rating catalogue…",
        0,
    )
    results = rate_library(all_rows, cfg)
    _stage(
        55.0,
        f"Rated {len(results):,} track(s); narrowing to {scope}…",
    )
    rows = [
        row
        for row in all_rows
        if (not artist or str(row.get("album_artist") or row.get("artist") or "") == artist)
        and (not target_albums or str(row.get("album") or "") in target_albums)
    ]
    target_ids = {track_id(row) for row in rows}
    computed_at = (
        _resume_computed_at(diagnostics_state_key)
        or datetime.now().replace(microsecond=0)
    )
    # The whole library is computed for cohort/catalogue context, but only the
    # requested scope is written. A single-album scan must not rewrite 66k
    # diagnostic rows or apply 66k file/Navidrome changes.
    scoped_results = {
        rid: result
        for rid, result in results.items()
        if not target_ids or rid in target_ids
    }
    # ── Rating-confidence apply gate (SPEC §22) ─────────────────────────
    # Preview must predict Apply: run the same confidence/hysteresis gate and
    # persist the gated diagnostics, otherwise the preview's "changed" count
    # and comparison CSV show raw proposals that Apply will immediately hold
    # (the previous run showed 882 deltas while 857 were REVIEW_LOW_CONFIDENCE).
    confidence_held = 0
    _gate_override = _confidence_gate_override_requested(cfg, migration_override)
    if scoped_results and not _gate_override:
        try:
            from services.popularity.rating_v2.evidence import (
                confidence_gate,
                material_evidence_change,
            )

            _rows_by_id = {track_id(row): row for row in rows}
            for _rid, _result in scoped_results.items():
                _row = _rows_by_id.get(_rid)
                if (
                    _row is None
                    or _result.preserved
                    or _result.rating_origin == "user"
                    or _row_is_manual_user_rating(_row)
                ):
                    continue
                _previous = int(_row.get("stars") or 0)
                if _previous <= 0:
                    continue
                _result.pre_gate_stars = int(_result.stars)
                _material = material_evidence_change(_row, _result)
                if _c9_gate_applies(_row, _result):
                    _new, _reason = _previous, "REVIEW_LOW_CONFIDENCE"
                else:
                    _new, _reason = confidence_gate(
                        _previous,
                        int(_result.stars),
                        _result.rating_confidence,
                        _material,
                        cfg,
                    )
                if _reason:
                    _result.stars = _new
                    _result.demotion_reason = _reason
                    _result.tokens = [
                        token for token in _result.tokens if token != _reason
                    ]
                    _result.tokens.append(_reason)
                    if _new < 5:
                        _result.five_star_route = None
                        _result.five_star_slot_rank = None
                        _result.five_star_candidate = False
                    elif not _result.five_star_route:
                        _result.five_star_route = f"PRESERVED_{_reason}"
                    finalize_rating_result(_result)
                    confidence_held += 1
        except Exception as _gate_exc:  # pragma: no cover - defensive
            logger.warning("Rating confidence gate failed", error=str(_gate_exc))

    # The counts describe the WRITE scope, not the whole library: a single-album
    # resync writes a few rows even though it rated 68k for cohort context, and
    # a bar reading "3/68,625" would never reach its end.
    _item_total[0] = len(scoped_results)
    preview_snapshot_rows = 0
    persisted = 0
    if apply:
        _stage(
            60.0,
            (
                f"Writing V2 diagnostics for {len(scoped_results):,} track(s)…"
                if persist_diagnostics
                else f"Skipping the {len(scoped_results):,}-row diagnostics rewrite "
                     "(fast apply)"
            ),
        )
        if persist_diagnostics:
            persisted = persist_v2_diagnostics(
                scoped_results,
                computed_at=computed_at,
                state_key=diagnostics_state_key,
                on_progress=_write_progress_cb,
            )
    else:
        _stage(
            60.0,
            f"Writing V2 preview snapshot for {len(scoped_results):,} track(s)…",
        )
        from services.popularity.rating_v2.report_service import (
            PREVIEW_SNAPSHOT_KEYS,
            write_preview_snapshot,
        )

        _rows_by_id = {track_id(row): row for row in rows}
        snapshot_rows: list[dict[str, Any]] = []
        for rid, result in scoped_results.items():
            row = _rows_by_id.get(rid)
            if row is None:
                continue
            values = _diagnostic_values(result, computed_at)
            snapshot_row: dict[str, Any] = {}
            for key in PREVIEW_SNAPSHOT_KEYS:
                if key == "artist":
                    snapshot_row[key] = str(
                        row.get("album_artist") or row.get("artist") or ""
                    )
                elif key in values:
                    snapshot_row[key] = values[key]
                else:
                    snapshot_row[key] = row.get(key)
            snapshot_rows.append(snapshot_row)
        preview_snapshot_rows = write_preview_snapshot(snapshot_rows)
        if persist_diagnostics:
            persisted = persist_v2_diagnostics(
                scoped_results,
                computed_at=computed_at,
                state_key=diagnostics_state_key,
                on_progress=_write_progress_cb,
            )
    changed = _changed_rows(rows, results)
    _stage_items(
        80.0,
        f"{len(changed):,} rating(s) would change; "
        + (f"{confidence_held:,} proposed change(s) held by confidence gate; " if confidence_held else "")
        + ("applying stars/files/Navidrome…" if apply else "preview snapshot complete"),
        len(scoped_results),
    )
    _migration_id = f"v2-{datetime.now().strftime('%Y%m%d%H%M%S')}"
    stats = {"stars": 0, "files": 0, "file_failures": 0, "navidrome": 0,
             "migration_id": ""}
    if apply:
        from services.popularity.rating_write_lock import rating_write_lock

        with rating_write_lock() as _write_lock:
            if not _write_lock:
                _clear_progress(diagnostics_state_key)
                return {
                    "ok": False,
                    "engine": "v2",
                    "apply": True,
                    "error": "Another rating writer is active; V2 apply was skipped.",
                }
            stats = apply_v2_stars(
                rows,
                results,
                write_file_tags=write_file_tags,
                sync_navidrome=sync_navidrome,
                migration_id=_migration_id,
                on_stars_progress=_stars_progress_cb,
                reconciled=bool(reconciled),
            )
        if not isinstance(stats, dict):
            logger.warning(
                "Rating V2 apply skipped — catalogue mutation lock unavailable",
                artist=artist,
                album=album,
            )
            _clear_progress(diagnostics_state_key)
            return {
                "ok": False,
                "engine": "v2",
                "apply": True,
                "error": "Another catalogue mutation is active; V2 apply was skipped.",
            }
        _stage(
            95.0,
            f"Applied {stats.get('stars', 0):,} star change(s), "
            f"{stats.get('files', 0):,} file(s), "
            f"{stats.get('navidrome', 0):,} Navidrome rating(s)…",
        )
        # The applied state is now in `tracks`; the old preview snapshot would
        # otherwise make the comparison report read stale "Current Stars".
        from services.popularity.rating_v2.report_service import (
            clear_preview_snapshot,
        )

        clear_preview_snapshot()

    diagnostics = Counter(
        str(result.diagnostic or "OK") for result in scoped_results.values()
    )
    # Diagnostics and (when applying) stars are complete — retire the checkpoint
    # so the NEXT run starts a fresh one instead of resuming this answer.
    _clear_progress(diagnostics_state_key)
    albums = len({
        (str(row.get("album_artist") or row.get("artist") or ""), str(row.get("album") or ""))
        for row in rows
    })
    return {
        "ok": True,
        "engine": "v2",
        "apply": bool(apply),
        "albums": albums,
        "tracks": len(rows),
        "diagnostics_persisted": persisted,
        "preview_snapshot_rows": preview_snapshot_rows,
        "changed": len(changed),
        "confidence_held": confidence_held,
        "changed_tracks": changed[:500],
        "star_histogram": {
            "before": _histogram(rows, results, "before"),
            "after": _histogram(rows, results, "after"),
            "total": sum(_histogram(rows, results, "after").values()),
        },
        "diagnostic_counts": dict(diagnostics),
        "file_tags": stats,
        "rating_migration_id": (
            stats.get("migration_id") if apply else f"{_migration_id} (preview)"
        ),
    }


def run_rating_v2(
    *,
    artist: str | None = None,
    album: str | None = None,
    albums: Iterable[str] | None = None,
    apply: bool = False,
    write_file_tags: bool = False,
    sync_navidrome: bool = False,
    config: dict[str, Any] | None = None,
    progress: Callable[[float, str], None] | None = None,
    persist_diagnostics: bool | None = None,
    quiet: bool = False,
    reconciled: bool = True,
    migration_override: bool | None = None,
    _engine_lock_held: bool = False,
) -> dict[str, Any]:
    """Cross-process single-flight wrapper around the V2 rating pass.

    ``jobs.start_rating_v2`` acquires the engine lock before spawning the
    background worker and passes ``_engine_lock_held=True``. Scan-boundary
    callers (finalise, end-of-scan, star resync) take the lock here so they
    cannot run a second 70k-track pass while a preview/apply job is active in
    another worker.
    """
    kwargs = dict(
        artist=artist,
        album=album,
        albums=albums,
        apply=apply,
        write_file_tags=write_file_tags,
        sync_navidrome=sync_navidrome,
        config=config,
        progress=progress,
        persist_diagnostics=persist_diagnostics,
        quiet=quiet,
        reconciled=reconciled,
        migration_override=migration_override,
    )
    if _engine_lock_held:
        return _run_rating_v2_impl(**kwargs)

    from services.popularity.rating_v2.engine_lock import rating_v2_engine_lock

    with rating_v2_engine_lock() as acquired:
        if not acquired:
            return {
                "ok": False,
                "engine": "v2",
                "apply": bool(apply),
                "error": (
                    "Another Rating V2 job is running (engine lock busy); "
                    "this pass was skipped."
                ),
            }
        return _run_rating_v2_impl(**kwargs)
