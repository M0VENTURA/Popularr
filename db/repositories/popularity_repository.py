"""Popularity persistence repository."""

from __future__ import annotations
import json
import logging
import re
import time
from typing import Dict

from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)

_TRACKS_COLUMN_CACHE: set[str] | None = None
_TRACKS_COLUMN_TYPES_CACHE: Dict[str, str] | None = None

PG_INT_TYPES = {"smallint", "integer", "bigint"}
PG_FLOAT_TYPES = {"real", "double precision", "numeric", "decimal"}
PG_BOOL_TYPES = {"boolean"}
PG_JSON_TYPES = {"json", "jsonb"}

DB_LOCK_MAX_RETRIES = 5
DB_LOCK_BASE_DELAY_SECONDS = 0.25


def invalidate_tracks_column_cache() -> None:
    """Drop the cached tracks columns/types.

    The caches are module-level singletons populated on first write.  If the
    first write happened while ``tracks`` was still bare (id only) — e.g. a
    scan racing the bootstrap's ``ADD COLUMN IF NOT EXISTS`` pass — the cache
    would permanently omit artist/title/album/album_artist and every later
    upsert would silently drop those columns, leaving search empty while the
    artists page (which reads rows directly) still shows data.  Call this
    whenever the schema is known to have changed (bootstrap, migrations,
    self-heal) so the next write re-reads the real columns.
    """
    global _TRACKS_COLUMN_CACHE, _TRACKS_COLUMN_TYPES_CACHE
    _TRACKS_COLUMN_CACHE = None
    _TRACKS_COLUMN_TYPES_CACHE = None


def get_tracks_table_columns(session=None) -> set[str]:
    global _TRACKS_COLUMN_CACHE
    if _TRACKS_COLUMN_CACHE:
        return _TRACKS_COLUMN_CACHE

    own_session = session is None
    if own_session:
        from db.engine import db_session as _db_session
        with _db_session() as s:
            return _do_get_tracks_table_columns(s)
    return _do_get_tracks_table_columns(session)


def _do_get_tracks_table_columns(session) -> set[str]:
    global _TRACKS_COLUMN_CACHE
    import sqlalchemy as _sa
    inspector = _sa.inspect(session.get_bind())
    _TRACKS_COLUMN_CACHE = {
        str(col["name"])
        for col in inspector.get_columns("tracks") or []
    }
    return _TRACKS_COLUMN_CACHE


def get_tracks_table_column_types(session=None) -> Dict[str, str]:
    global _TRACKS_COLUMN_TYPES_CACHE
    if _TRACKS_COLUMN_TYPES_CACHE:
        return _TRACKS_COLUMN_TYPES_CACHE

    own_session = session is None
    if own_session:
        from db.engine import db_session as _db_session
        with _db_session() as s:
            return _do_get_tracks_table_column_types(s)
    return _do_get_tracks_table_column_types(session)


def _do_get_tracks_table_column_types(session) -> Dict[str, str]:
    global _TRACKS_COLUMN_TYPES_CACHE
    import sqlalchemy as _sa
    inspector = _sa.inspect(session.get_bind())
    _TRACKS_COLUMN_TYPES_CACHE = {
        str(col["name"]): str(col["type"])
        for col in inspector.get_columns("tracks") or []
    }
    return _TRACKS_COLUMN_TYPES_CACHE


#: Real genre names that contain a comma and must NOT be split by the CSV path
#: below. Mirrors ``tokenizer.protected_values`` in the genre vocabulary (kept
#: local so this warehouse helper stays free of the enrichment package).
#: Discogs files "Folk, World, & Country" as ONE genre; splitting it produced
#: the ``& Country`` fragment that leaked into unmapped values.
_PROTECTED_GENRE_NAMES = frozenset({
    "folk, world, & country",
    "stage & screen",
    "brass & military",
    "children's",
})


def parse_genre_value(value):
    """Parse ANY genre value into a list of clean strings.

    JSONB columns come back from psycopg as a Python **list**, not a string, so
    read-side helpers written as ``raw.replace("\\\\", ",").split(",")`` raise
    ``AttributeError`` on them — and ``str(value)`` "works" but yields the Python
    repr ``"['a', 'b']"`` (braces and quotes included), which then round-trips
    back into the column as a single junk genre.

    Accepts a list/tuple, a JSON array literal, a CSV string, and the legacy
    backslash-separated form. Always returns ``list[str]`` with no empties.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(parse_genre_value(item))
        return out
    if isinstance(value, dict):
        return [str(v).strip() for v in value.values() if str(v).strip()]

    raw = str(value).strip()
    if not raw:
        return []

    if raw.casefold() in _PROTECTED_GENRE_NAMES:
        return [raw]

    if raw[0] in "[{":
        try:
            return parse_genre_value(json.loads(raw))
        except (TypeError, ValueError):
            # A leading bracket that is not valid JSON (e.g. a title beginning
            # with "[") — keep split as free text below.
            pass

    sep = "\\" if "\\" in raw else ","
    if sep == "\\":
        parts = raw.split("\\")
    else:
        parts = re.split(r"[,;/]+", raw)
    return [p.strip() for p in parts if p.strip()]


def coerce_json_value(value):
    """Serialise ANY value to JSON TEXT for a JSON/JSONB column.

    THE ONE PLACE a value becomes JSON text. Public because the raw-SQL writers
    (``db/repositories/metadata.update_track_genres``, ``routes/misc_routes.py``,
    ``services/metadata/album_service.py``) do their own ``UPDATE`` and never go
    through :func:`save_to_db` — so they must call this themselves. Leaving them
    out is exactly how the album-genres box kept failing after the column path
    was fixed.

    ⚠️ ALWAYS returns ``str`` (JSON text) or ``None`` — never a Python list.
    ``services/scanning/payload_builder.py`` already writes these columns as
    ``json.dumps([...])`` strings and that path works; a Python list is adapted
    by the driver to a Postgres ARRAY literal, which a ``jsonb`` column rejects
    (``column is of type jsonb but expression is of type text[]``).

    ``None`` -> ``None``; ``''``/blank -> ``'[]'`` (an empty list, never NULL,
    matching ``db/schema.py``'s ``'' -> '[]'::jsonb`` rule); a list/dict -> JSON;
    a JSON literal -> re-serialised (normalised); any other string -> split into
    genre parts and serialised.
    """
    if value is None:
        return None
    if isinstance(value, tuple):
        value = list(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return json.dumps(value)

    raw = str(value).strip()
    if not raw:
        return "[]"

    if raw[0] in "[{":
        try:
            return json.dumps(json.loads(raw), ensure_ascii=False)
        except (TypeError, ValueError):
            pass

    return json.dumps(parse_genre_value(raw), ensure_ascii=False)


#: Back-compat alias — the JSON branch of the column coercer predates the
#: standalone helper and is referenced by that name in tests/notes.
_coerce_json_value = coerce_json_value


def coerce_track_value_for_pg_type(column: str, value, pg_type: str):
    if value is None:
        return None

    pg_type = (pg_type or "").lower()

    if pg_type in PG_BOOL_TYPES:
        return bool(value)
    if pg_type in PG_INT_TYPES:
        try:
            return int(value) if value != "" else None
        except (TypeError, ValueError):
            return None
    if pg_type in PG_FLOAT_TYPES:
        try:
            return float(value) if value != "" else None
        except (TypeError, ValueError):
            return None
    if pg_type in PG_JSON_TYPES:
        return coerce_json_value(value)

    return value


def _is_transient_db_error(exc: Exception) -> bool:
    """Return True for connection-level DB errors worth retrying.

    PostgreSQL can drop pooled connections (restart, idle timeout, network
    blip).  ``pool_pre_ping`` only helps on fresh checkouts; a session already
    holding a stale connection fails at commit with ``OperationalError``.
    """
    try:
        from sqlalchemy.exc import OperationalError as SAOperationalError
        from sqlalchemy.exc import InterfaceError as SAInterfaceError
        if isinstance(exc, (SAOperationalError, SAInterfaceError)):
            return True
    except Exception:
        pass
    orig = getattr(exc, "orig", None)
    if orig is not None:
        cls_name = type(orig).__name__.lower()
        if any(k in cls_name for k in ("operationalerror", "interfaceerror", "connectionerror")):
            return True
    return False


def run_with_db_lock_retry(operation):
    """Run ``operation`` with retries for lock contention AND transient DB errors."""
    from db.engine import _is_deadlock_error

    for attempt in range(DB_LOCK_MAX_RETRIES):
        try:
            return operation()
        except Exception as exc:
            transient = _is_transient_db_error(exc) or "lock" in str(exc).lower()
            if not transient or attempt >= DB_LOCK_MAX_RETRIES - 1:
                raise
            # ⚠️ Do NOT dispose the pool for a DEADLOCK. It is transaction-scoped
            # — the connection is fine after the rollback — and disposing makes
            # every worker reconnect at once. Only genuine connection errors
            # warrant fresh connections.
            if not _is_deadlock_error(exc):
                try:
                    from db.engine import get_engine
                    get_engine().dispose()
                except Exception:
                    pass
            time.sleep(DB_LOCK_BASE_DELAY_SECONDS * (attempt + 1))
            continue
    raise RuntimeError("retry loop exhausted")


def save_to_db(track_data: dict) -> bool:
    """Save or update a track in the database.

    Uses db_session for safe connection handling.

    When the payload carries ``_navidrome_sync=True``, popularity/scoring
    columns are excluded from the UPDATE clause so that an incremental
    metadata sync never overwrites scores computed by the popularity pipeline.

    Args:
        track_data: Dictionary of track data to save
        conn: Optional existing connection (deprecated, kept for compatibility)

    Returns:
        True if successfully saved, False otherwise
    """
    if not track_data:
        return False

    def operation():
        with db_session() as session:
            return _execute_save(session, track_data)

    return run_with_db_lock_retry(operation)


def upsert_tracks_bulk(track_payloads: list[dict]) -> bool:
    """Persist many track payloads in ONE session + commit.

    The per-track scan workers open a fresh ``db_session`` (one transaction,
    one commit) per track — tens of thousands of transactions for a full
    library scan.  A bulk upsert runs the whole batch (typically one album)
    through one session so the writes commit once per album instead of once
    per row.  Rows that fail validation are logged and skipped so a single
    malformed payload never aborts the album's remaining writes.

    Args:
        track_payloads: List of track payload dicts (each must include ``id``).

    Returns:
        True when every row saved, False if any row failed.
    """
    if not track_payloads:
        return False

    def operation():
        with db_session() as session:
            ok = True
            for payload in track_payloads:
                try:
                    # ⚠️ A SAVEPOINT PER ROW — this is the reported "one bad
                    # track skips every other song on that album".
                    #
                    # Every row shares this transaction, and in PostgreSQL a
                    # FAILED statement puts the whole transaction into an
                    # aborted state: the catch below would log "row skipped"
                    # for the offending row and then every remaining row would
                    # fail with InFailedSqlTransaction ("commands ignored
                    # until end of transaction block"), so the album's other
                    # writes were silently discarded.  ROLLBACK TO SAVEPOINT
                    # undoes only the bad row and leaves the transaction usable.
                    #
                    # SQLite tolerates a failed statement, which is precisely
                    # why the test suite never reproduced this.
                    with session.begin_nested():
                        _execute_save(session, payload)
                except Exception as exc:
                    if _is_transient_db_error(exc):
                        # ⚠️ A CONNECTION failure is not "this row was refused".
                        # Swallowing it here marked the whole album as refused
                        # (the reported "some rows were refused by the database"
                        # during a Postgres restart) and hid the outage from
                        # ``run_with_db_lock_retry``. Re-raise so the batch is
                        # retried with a fresh connection — or surfaces as a DB
                        # outage the scan can defer on.
                        raise
                    # ⚠️ WARNING, not DEBUG, and it names the track + the DB's
                    # own reason. This was ``logger.debug``, so a rejected
                    # statement ("invalid input syntax for type json" against a
                    # JSONB genre column) vanished from a normal log tail — the
                    # scan reported success while every row of the affected
                    # album was discarded, and the only trace was an ERROR line
                    # in the POSTGRES log.
                    #
                    # ⚠️ This module uses the STDLIB logger, not structlog, so
                    # keyword arguments raise "Logger._log() got an unexpected
                    # keyword argument". Use %-style formatting here.
                    ok = False
                    logger.warning(
                        "Bulk track upsert FAILED — row skipped (track_id=%s): %s",
                        payload.get("id"), exc,
                    )
            return ok

    return run_with_db_lock_retry(operation)


# ── Columns whose values are owned by the popularity pipeline and must
#    NEVER be overwritten by a Navidrome metadata sync.  The UPSERT UPDATE
#    clause skips these columns when ``_navidrome_sync`` is set.
_POPULARITY_PROTECTED_COLUMNS: frozenset[str] = frozenset({
    # Scoring
    "popularity_score", "score", "final_score",
    "spotify_score", "lastfm_score", "listenbrainz_score", "age_score",
    "combined_score",
    # The pre-remap blend: only the scoring pipeline may write it, and a
    # Navidrome sync must never overwrite it with a tag-derived value.
    "raw_score",
    # Ratings
    "stars", "star_rating",
    # Single detection
    "is_single", "single_confidence", "single_sources",
    "single_detection_last_updated", "single_manual_override",
    # Cover detection / manual cover decisions (Popularr-owned; Navidrome has
    # no authoritative view of these).
    "is_cover", "is_cover_reason", "original_cover_artist",
    "cover_manual_override", "cover_last_checked",
    # Genres / tags (owned by the popularity pipeline's enrichment pass, and
    # by the album page's genre box — see _apply_album_track_genres)
    #
    # ⚠️ ``genres`` / ``manual_genres`` are here because the album save writes
    # them to the DATABASE ONLY: the file's genre tag is written by the
    # popularity scan (sync_album_file_tags, DB → file). Without this the
    # upsert wrote ``genres=EXCLUDED.genres`` from Navidrome's view of the
    # file — which lags the edit — and silently reverted it on the next import.
    "genres", "manual_genres",
    "spotify_genres", "lastfm_tags", "listenbrainz_genres",
    "discogs_genres", "musicbrainz_genres", "audiodb_genres", "essentia_genres",
    # Album type (owned by the album stage's enrichment pass — a Navidrome
    # sync reads albumtype/releasetype from file tags, which are usually
    # empty, and would otherwise wipe the type the scan just detected)
    "musicbrainz_albumtype", "spotify_album_type", "releasetype",
    # Popularity meta
    "spotify_popularity", "lastfm_ratio", "lastfm_track_playcount",
    "popularity_frozen",
})

#: A SECOND, softer grade of protection: a Navidrome sync may POPULATE these
#: but may never overwrite them. ``_POPULARITY_PROTECTED_COLUMNS`` above was
#: too blunt for the album type — "never touch" meant an EXISTING row could
#: never gain one, because the INSERT half of the upsert only runs the first
#: time a row is created. The import can now derive a provisional
#: ``releasetype`` (the file's own tag, AlbumID3's ``releaseTypes``, or a
#: track-count guess) into a row whose type is still blank, while a value the
#: scan already resolved is left exactly as it is.
_FILL_IF_EMPTY_PROTECTED_COLUMNS: frozenset[str] = frozenset({
    "releasetype", "musicbrainz_albumtype",
})


def _execute_save(session, track_data: dict) -> bool:
    """Execute the actual save operation with schema validation.

    When ``_navidrome_sync`` is True in the payload, popularity/scoring
    columns are excluded from the UPDATE clause of the upsert so that
    Navidrome metadata syncs never clobber the math engine's results.
    """
    columns = get_tracks_table_columns(session)
    types = get_tracks_table_column_types(session)

    # Self-heal a stale column cache: if the payload carries a metadata
    # column the cache doesn't know about, the cache was populated before
    # the schema finished bootstrapping (ADD COLUMN pass) — re-read the real
    # columns so metadata (artist/title/album/album_artist) is never silently
    # dropped from writes.  Without this, a scan racing the bootstrap
    # permanently wrote id-only rows and search stayed empty forever.
    if columns and track_data:
        missing_meta = [
            k for k in ("artist", "title", "album", "album_artist")
            if k in track_data and k not in columns
        ]
        if missing_meta:
            invalidate_tracks_column_cache()
            columns = get_tracks_table_columns(session)
            types = get_tracks_table_column_types(session)

    is_navidrome_sync = bool(track_data.get("_navidrome_sync"))
    #: Fields the import identified as CORRUPTION (serialised-list debris),
    #: not a local correction. They bypass the dirty-row protection below so
    #: the provider's clean value can repair them.
    force_authority_fields = {
        str(field)
        for field in (track_data.get("_force_authority_fields") or [])
    }

    data = {
        k: coerce_track_value_for_pg_type(k, v, types.get(k, ""))
        for k, v in track_data.items()
        if k in columns and k != "_navidrome_sync"
        and k != "_force_authority_fields"
    }

    if "id" not in data:
        raise ValueError("track must include id")

    keys = list(data.keys())

    named_placeholders = ", ".join([f":{k}" for k in keys])

    try:
        from services.scanning.reconciliation import LOCAL_AUTHORITY_FIELDS

        _local_authority_fields = LOCAL_AUTHORITY_FIELDS
    except Exception:
        _local_authority_fields = frozenset()
    _has_authority_state = all(
        column in columns
        for column in (
            "local_tags_written_at",
            "metadata_dirty_for_navidrome",
            "navidrome_imported_at",
        )
    )

    # Build the UPDATE SET clause, skipping popularity-protected columns
    # when this is a Navidrome metadata sync.
    update_parts = []
    for k in keys:
        if k == "id":
            continue
        if is_navidrome_sync and k in _FILL_IF_EMPTY_PROTECTED_COLUMNS:
            # ``tracks.k`` (not a bare ``k``): inside DO UPDATE the bare name
            # would read the EXCLUDED side — spell the existing row out so the
            # CASE looks at what is STORED.
            update_parts.append(
                f"{k}=CASE WHEN tracks.{k} IS NULL OR tracks.{k} = '' "
                f"THEN EXCLUDED.{k} ELSE tracks.{k} END"
            )
            continue
        if is_navidrome_sync and k in _POPULARITY_PROTECTED_COLUMNS:
            continue
        if (
            is_navidrome_sync
            and _has_authority_state
            and k in _local_authority_fields
            and k not in force_authority_fields
        ):
            # A local correction written by Popularr AFTER the last verified
            # Navidrome import owns the field until a verified import observes
            # the corrected value. This is deliberately narrow and timestamped:
            # an ordinary Navidrome-owned row still updates normally.
            update_parts.append(
                # An EMPTY local value was never a correction: let the provider
                # fill it even on a dirty row. Otherwise one title edit froze an
                # empty disc_number/albumversion against Navidrome's value.
                f"{k}=CASE WHEN tracks.{k} IS NULL "
                f"OR TRIM(CAST(tracks.{k} AS TEXT)) = '' "
                f"THEN EXCLUDED.{k} "
                f"WHEN COALESCE(tracks.metadata_dirty_for_navidrome, FALSE) "
                f"AND tracks.local_tags_written_at IS NOT NULL "
                f"AND (tracks.navidrome_imported_at IS NULL "
                f"OR tracks.local_tags_written_at >= tracks.navidrome_imported_at) "
                f"THEN tracks.{k} ELSE EXCLUDED.{k} END"
            )
            continue
        update_parts.append(f"{k}=EXCLUDED.{k}")

    update_set = ", ".join(update_parts)

    query = text(f"""
        INSERT INTO tracks ({', '.join(keys)})
        VALUES ({named_placeholders})
        ON CONFLICT (id)
        DO UPDATE SET {update_set}
    """)

    params = {k: data[k] for k in keys}
    session.execute(query, params)

    return True