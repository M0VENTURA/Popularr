"""Metadata authority, import fingerprints and Navidrome ID reconciliation.

This module is the single place that answers three related questions:

1. **Is a local correction newer than Navidrome's indexed view?**
   ``local_tags_written_at`` + ``metadata_dirty_for_navidrome`` +
   ``navidrome_imported_at`` are stamped when Popularr writes file tags and
   only cleared after a VERIFIED import observed the expected values.

2. **Is this album unchanged?**
   A metadata fingerprint over the fields the Navidrome import owns. Equal
   song IDs alone are not proof: titles, artists, album, year, positions,
   paths, duration, recording MBID and genres can all change while the IDs
   stay identical.

3. **Did a Navidrome song ID change for the same logical track?**
   Adoption is conservative and identity-first: exact normalised file path,
   then exact recording MBID plus compatible title/artist. Title alone and
   fuzzy matches are never used.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Iterable

import structlog

from db.engine import db_session
from helpers.normalization_service import clean_artist_name_for_storage, strip_diacritics

logger = structlog.get_logger(__name__)

#: Fields the Navidrome import owns and that may need local authority.
#: Popularity/scoring columns are handled separately and always protected.
LOCAL_AUTHORITY_FIELDS: frozenset[str] = frozenset({
    "title", "artist", "album", "album_artist", "year", "release_year",
    "track_number", "disc_number", "isrc",
    "mbid", "recording_mbid", "musicbrainz_trackid",
    "musicbrainz_albumid", "musicbrainz_album_mbid",
    "musicbrainz_artistid", "musicbrainz_albumartistid",
    "musicbrainz_releasegroupid", "musicbrainz_releasetrackid",
    "musicbrainz_workid",
    "releasestatus", "releasecountry", "recordlabel", "media",
    "catalognumber", "barcode", "asin", "copyright", "language",
    "originalyear", "originaldate", "releasedate", "tracktotal",
    "disctotal", "discsubtitle", "albumversion", "script", "work",
    "composer", "lyricist",
})

#: Stable fields used for the album freshness fingerprint.
#:
#: ⚠️ ``release_year`` IS HERE BECAUSE THE IMPORT SPLITS THE TWO YEARS.
#: ``Child.year`` from Navidrome is the file's DATE tag — the EDITION year — and
#: ``payload_builder`` deliberately stores it in ``release_year``, putting the
#: ORIGINAL year in ``year``. Comparing only ``year`` therefore compared the
#: incoming EDITION year against the stored ORIGINAL year: permanently unequal
#: for every remaster/reissue, so nothing ever skipped.
#:
#: ⚠️⚠️ ONLY SOURCE-OWNED FIELDS BELONG HERE. ``navidrome_genres`` used to be a
#: fingerprint field, but Popularr WRITES genre tags back to the files and
#: Navidrome then reports them — so the import detected its own write as an
#: external change and re-imported the album. "Managed" columns are reconciled
#: separately (``MANAGED_FINGERPRINT_FIELDS``); a difference there is
#: self-generated and must never force a re-import on its own.
FINGERPRINT_FIELDS: tuple[str, ...] = (
    "id", "file_path", "title", "artist", "album_artist", "album",
    "year", "release_year", "track_number", "disc_number", "duration",
    "musicbrainz_trackid",
)

#: Fields Popularr itself writes. They may legitimately differ between the
#: stored row and the incoming Navidrome view WITHOUT meaning the album changed,
#: so they are compared only for diagnostics, never for the skip decision.
MANAGED_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "navidrome_genres",
)


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _number_text(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    try:
        number = float(text)
    except (TypeError, ValueError):
        return text
    if number.is_integer():
        return str(int(number))
    return format(number, ".3f").rstrip("0").rstrip(".")


def _duration_text(value: Any) -> str:
    try:
        return format(round(float(value or 0), 3), ".3f").rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return _text(value)


def _year_text(value: Any) -> str:
    text = _text(value)
    if len(text) >= 4 and text[:4].isdigit():
        return text[:4]
    return text


def _genre_values(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [
            str(item.get("name", "")) if isinstance(item, dict) else str(item)
            for item in value
        ]
    else:
        text = str(value).strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                raw = [str(v) for v in parsed]
            elif isinstance(parsed, dict):
                raw = [str(v) for v in parsed.values()]
            else:
                raw = text.replace("\\", ",").split(",")
        except (TypeError, ValueError):
            raw = text.replace("\\", ",").split(",")
    values = {
        strip_diacritics(str(item).strip()).casefold()
        for item in raw
        if str(item or "").strip()
    }
    return sorted(values)


def _music_roots() -> list[str]:
    roots: list[str] = []
    try:
        from services.infrastructure.filesystem_service import resolve_music_dir

        configured = resolve_music_dir()
        if configured:
            roots.append(str(configured))
    except Exception:
        pass
    for key in ("MUSIC_FOLDER", "MUSIC_ROOT", "MUSIC_DIR"):
        value = os.environ.get(key)
        if value:
            roots.append(str(value))
    roots.append("/music")
    return roots


def path_keys(value: Any) -> set[str]:
    """Normalised path spellings used for exact identity comparison."""
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return set()
    raw = os.path.normpath(raw).replace("\\", "/")
    keys = {os.path.normcase(raw)}
    for root in _music_roots():
        root_norm = os.path.normpath(str(root or "")).replace("\\", "/").rstrip("/")
        if not root_norm:
            continue
        if raw == root_norm:
            continue
        if raw.startswith(root_norm + "/"):
            keys.add(os.path.normcase(raw[len(root_norm) + 1:]))
        elif not os.path.isabs(raw):
            keys.add(os.path.normcase(os.path.join(root_norm, raw).replace("\\", "/")))
    # ⚠️ CASEFOLD, NOT JUST normcase. ``os.path.normcase`` is a no-op on Linux,
    # so a Navidrome path spelled with different capitalisation (a Windows-style
    # import, a renamed root) failed the exact path comparison and the row was
    # imported twice instead of adopting its existing id. Case-insensitive
    # matching is used only for ID adoption, never for overwriting data, and an
    # ambiguity is refused by ``find_adoptable_track_id``.
    # Forward slashes in the RESULT: ``os.path.normpath`` re-introduces "\\" on
    # Windows, while Navidrome always sends "/". Without this the same file has
    # two spellings on the same machine and never matches.
    result = {key.replace("\\", "/") for key in keys if key}
    # Keep the ORIGINAL spelling too: normcase lower-cases on Windows, and an
    # exact-case Navidrome path must still hit its own key.
    result.add(raw.replace("\\", "/"))
    result |= {key.casefold() for key in result}
    return result


def _navidrome_track_genres(track: dict[str, Any]) -> Any:
    for key in ("genres", "genre", "navidrome_genres", "navidrome_genre"):
        value = track.get(key)
        if value not in (None, ""):
            return value
    tags = track.get("tags")
    if isinstance(tags, dict):
        for key in ("genres", "genre", "GENRE"):
            value = tags.get(key)
            if value not in (None, ""):
                return value
    return ""


def _record(
    *,
    track_id: Any,
    file_path: Any,
    title: Any,
    artist: Any,
    album_artist: Any,
    album: Any,
    year: Any,
    track_number: Any,
    disc_number: Any,
    duration: Any,
    recording_mbid: Any,
    genres: Any,
    release_year: Any = None,
) -> dict[str, str]:
    return {
        "id": _text(track_id),
        "file_path": next(iter(sorted(path_keys(file_path))), ""),
        "title": _text(title),
        "artist": _text(artist),
        "album_artist": _text(album_artist),
        "album": _text(album),
        "year": _year_text(year),
        "release_year": _year_text(release_year),
        "track_number": _number_text(track_number),
        "disc_number": _number_text(disc_number),
        "duration": _duration_text(duration),
        "musicbrainz_trackid": _text(recording_mbid).casefold(),
        "navidrome_genres": "|".join(_genre_values(genres)),
    }


def navidrome_row_record(
    track: dict[str, Any], *, album_name: str, album_artist: str = "",
) -> dict[str, str]:
    return _record(
        track_id=track.get("id"),
        file_path=track.get("path") or track.get("file_path"),
        title=track.get("title"),
        artist=clean_artist_name_for_storage(track.get("artist") or ""),
        album_artist=clean_artist_name_for_storage(
            track.get("albumArtist") or album_artist or ""
        ),
        album=album_name,
        # Child.year IS the edition year — the same meaning ``release_year``
        # carries on the stored row (see FINGERPRINT_FIELDS).
        year=track.get("year"),
        release_year=track.get("year"),
        track_number=track.get("trackNumber") if "trackNumber" in track else track.get("track"),
        disc_number=track.get("discNumber") if "discNumber" in track else track.get("disc"),
        duration=track.get("duration"),
        recording_mbid=(
            track.get("musicBrainzId")
            or track.get("musicbrainz_trackid")
            or track.get("recording_mbid")
            or track.get("mbid")
        ),
        genres=_navidrome_track_genres(track),
    )


def db_row_record(row: dict[str, Any]) -> dict[str, str]:
    return _record(
        track_id=row.get("id"),
        file_path=row.get("file_path"),
        # ⚠️ THE SAME NAME CLEANING THE INCOMING SIDE APPLIES. The stored value
        # is whatever the last payload wrote, and the payload runs it through
        # ``clean_artist_name_for_storage``; reading the column raw made a
        # case-only divergence ("SOiL" vs "Soil") a permanent mismatch.
        title=row.get("title"),
        artist=clean_artist_name_for_storage(row.get("artist") or ""),
        album_artist=clean_artist_name_for_storage(row.get("album_artist") or ""),
        album=row.get("album"),
        # ``release_year`` is the EDITION year (what Navidrome reports); ``year``
        # is the ORIGINAL year. Compare the edition side, matching the incoming
        # record. Fall back to ``year`` when no edition year was stored.
        year=row.get("release_year") or row.get("year"),
        release_year=row.get("release_year") or row.get("year"),
        track_number=row.get("track_number"),
        disc_number=row.get("disc_number"),
        duration=row.get("duration"),
        recording_mbid=(
            row.get("recording_mbid")
            or row.get("musicbrainz_trackid")
            or row.get("mbid")
        ),
        genres=row.get("navidrome_genres") or row.get("navidrome_genre"),
    )


def album_fingerprint(records: Iterable[dict[str, str]]) -> str:
    """Content hash proving an album's rows are unchanged since the last import.

    ⚠️ DISC 1 IS COMPARED AS "NO DISC", and that is what makes the cache work.

    ``disc_number`` is a fingerprint field, but a one-disc release has no
    meaningful position: the import CLEARS it (``payload_builder`` — storing "1"
    made Navidrome mislabel the album), while Navidrome keeps reporting
    ``discNumber: 1`` for those very songs. Comparing the raw values therefore
    made the two sides permanently unequal, and ``should_skip_cached_album``
    never skipped: every album re-imported on every scan.

        Re-importing album — song IDs match but metadata changed or cannot be
        proven unchanged album='…' fingerprint_equal=False dirty=False

    ``dirty=False`` on every line was the tell — nothing had been edited; the
    comparison itself could not succeed.

    Canonicalised here rather than in one side's builder so BOTH sides go
    through it, and a genuine move (disc 1 -> disc 2) still differs. See
    ``services.metadata.disc_number``.
    """
    from services.metadata.disc_number import canonical_disc_number

    normalised = [
        {
            **{field: record.get(field, "") for field in FINGERPRINT_FIELDS},
            "disc_number": canonical_disc_number(record.get("disc_number", "")),
        }
        for record in records
    ]
    ordered = sorted(
        normalised,
        key=lambda item: (item.get("id", ""), item.get("file_path", "")),
    )
    payload = json.dumps(ordered, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def navidrome_album_fingerprint(
    tracks: list[dict[str, Any]], *, album_name: str, album_artist: str = "",
) -> str:
    return album_fingerprint(
        navidrome_row_record(t, album_name=album_name, album_artist=album_artist)
        for t in tracks
    )


def db_album_fingerprint(rows: list[dict[str, Any]]) -> str:
    return album_fingerprint(db_row_record(row) for row in rows)


def album_fingerprint_diff(
    tracks: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    album_name: str,
    album_artist: str = "",
) -> dict[str, list[str]]:
    """Name the fields that make two album views differ, split by ownership.

    A bare ``fingerprint_equal=False`` told the operator nothing about WHY the
    album was re-imported. This splits the difference into:

    * ``source``  — fields the fingerprint uses; a difference here is a genuine
      change that justifies the re-import.
    * ``managed`` — fields Popularr itself writes; a difference here is
      self-generated and must be reconciled, never treated as an external edit.
    * ``track_ids`` — the song-id sets themselves differ (added/removed tracks).
    """
    from services.metadata.disc_number import canonical_disc_number

    def _index(records: Iterable[dict[str, str]]) -> dict[str, dict[str, str]]:
        return {rec.get("id", ""): rec for rec in records if rec.get("id")}

    nav = _index(
        navidrome_row_record(t, album_name=album_name, album_artist=album_artist)
        for t in tracks
    )
    db = _index(db_row_record(row) for row in rows)

    source: set[str] = set()
    managed: set[str] = set()
    for rid in nav.keys() & db.keys():
        for field in FINGERPRINT_FIELDS:
            nav_value = nav[rid].get(field, "")
            db_value = db[rid].get(field, "")
            if field == "disc_number":
                nav_value = canonical_disc_number(nav_value)
                db_value = canonical_disc_number(db_value)
            if nav_value != db_value:
                source.add(field)
        for field in MANAGED_FINGERPRINT_FIELDS:
            if nav[rid].get(field, "") != db[rid].get(field, ""):
                managed.add(field)

    result = {"source": sorted(source), "managed": sorted(managed)}
    if set(nav) != set(db):
        result.setdefault("track_ids", [])
        result["track_ids"] = sorted(set(nav) ^ set(db))
    return result


def album_metadata_dirty(rows: list[dict[str, Any]]) -> bool:
    return any(bool(row.get("metadata_dirty_for_navidrome")) for row in rows)


# ---------------------------------------------------------------------------
# Local-write marking / import clearing
# ---------------------------------------------------------------------------

def mark_local_tags_written_for_track_ids(track_ids: Iterable[Any]) -> int:
    """Stamp the "local correction" flags on a set of tracks.

    ⚠️⚠️ THE IDS ARE SORTED, AND THAT IS A DEADLOCK FIX, NOT COSMETICS.

    Reported (PostgreSQL)::

        ERROR: deadlock detected
        Process 26841: UPDATE tracks SET local_tags_written_at = CURRENT_TIMESTAMP ...
                       WHERE id IN ('6orySG…','4hGnBg……','0Tr3u5…', …)
        Process 26869: UPDATE tracks SET pending_mb_updates = '{…}'
                       WHERE id = '0Tr3u5UxQoYaWtmuNBqeXm'

    Two writers touched overlapping ``tracks`` rows in DIFFERENT orders: this
    bulk stamp took its ids in whatever order the caller produced, while the
    pending-recommendation writer took them one at a time. Postgres resolves
    that by killing one session.

    A multi-row UPDATE acquires its row locks in the order the rows are
    scanned, so a DETERMINISTIC id order makes two overlapping bulk updates
    serialise instead of interleaving. Sorting here (plus the ORDER BY in the
    pending writer) removes the cycle for the pair actually observed.
    """
    ids = sorted({
        str(value).strip() for value in track_ids or [] if str(value or "").strip()
    })
    if not ids:
        return 0

    def _stamp() -> int:
        from sqlalchemy import text

        stamped = 0
        with db_session() as session:
            # ⚠️ ONE ROW PER STATEMENT, IN ID ORDER — not one ``IN (...)`` list.
            # A single multi-row UPDATE takes its row locks in scan order, and
            # the album-wide writers (pending_mb_updates, the MBID fan-out)
            # update the same rows by predicate in a different order; that
            # interleaving is what Postgres killed. Sorted, single-row
            # statements make every writer acquire in the same order (and avoid
            # the Postgres-only ``ORDER BY`` that SQLite rejects).
            for track_id in ids:
                result = session.execute(
                    text(
                        "UPDATE tracks SET "
                        "local_tags_written_at = CURRENT_TIMESTAMP, "
                        "metadata_dirty_for_navidrome = TRUE, "
                        "metadata_source = 'popularr' "
                        "WHERE CAST(id AS TEXT) = :track_id"
                    ),
                    {"track_id": track_id},
                )
                stamped += max(int(result.rowcount or 0), 0)
            session.commit()
        return stamped

    try:
        from db.engine import run_with_deadlock_retry

        # A deadlock is expected under concurrency; the loser just redoes the
        # stamp. ``ids`` is fixed, so the retry is identical work.
        return run_with_deadlock_retry(_stamp)
    except Exception as exc:
        logger.debug("Local tag write stamp failed", count=len(ids), error=str(exc))
        return 0


def _run_ordered_track_updates(
    track_ids: Iterable[Any],
    sql: str,
    *,
    extra_params: dict[str, Any] | None = None,
    chunk_size: int = 500,
    session: Any | None = None,
) -> int:
    """Run a single-row UPDATE per id in deterministic id order.

    Bulk ``WHERE id IN (...)`` updates lock rows in scan order, which can
    interleave with album-wide writers and deadlock PostgreSQL. Sorting ids and
    issuing one statement per row gives every writer the same lock order.

    When ``session`` is supplied the caller owns the transaction (used inside
    ``catalogue_mutation_lock`` so one session is reused per album/job instead
    of opening a fresh connection per call).
    """
    ids = sorted({
        str(value).strip() for value in track_ids or [] if str(value or "").strip()
    })
    if not ids:
        return 0

    def _apply_on(active_session: Any) -> int:
        from sqlalchemy import text

        total = 0
        for start in range(0, len(ids), max(1, chunk_size)):
            for track_id in ids[start:start + chunk_size]:
                params: dict[str, Any] = {"track_id": track_id}
                if extra_params:
                    params.update(extra_params)
                result = active_session.execute(text(sql), params)
                total += max(int(result.rowcount or 0), 0)
        return total

    try:
        if session is not None:
            return _apply_on(session)

        def _apply() -> int:
            with db_session() as active_session:
                total = _apply_on(active_session)
                active_session.commit()
            return total

        from db.engine import run_with_deadlock_retry

        return run_with_deadlock_retry(_apply)
    except Exception as exc:
        logger.debug("Ordered track update failed", count=len(ids), error=str(exc))
        return 0


def confirm_local_writes(
    track_ids: Iterable[Any], *, session: Any | None = None, bulk: bool = False
) -> int:
    """Retire the dirty flag once the local files hold the stored values.

    The dirty flag exists to stop a stale Navidrome import overwriting a newer
    local correction. Once the album save's disk phase has written those values
    into the audio files AND requested a rescan, the correction is no longer
    "pending" — the next import verifies the scan first (see
    ``_latest_local_write_epoch`` in the Navidrome pipeline), so the protection
    has done its job and the album page must stop showing the pending badge.

    ``local_tags_written_at`` is deliberately KEPT: it is what the import's
    freshness check compares against the last successful scan.

    ``bulk=True`` issues chunked set-based updates instead of one UPDATE per id.
    Callers MUST hold ``catalogue_mutation_lock`` so no other writer can take
    track row locks in a conflicting order (used by the Rating V2 bulk apply,
    where per-row updates for 13k tracks held the lock for ~11 minutes).
    """
    if bulk:
        ids = sorted({
            str(value).strip() for value in track_ids or [] if str(value or "").strip()
        })
        if not ids:
            return 0

        from sqlalchemy import text

        def _apply_bulk(active_session: Any) -> int:
            total = 0
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ", ".join(f":id{i}" for i in range(len(chunk)))
                params = {f"id{i}": tid for i, tid in enumerate(chunk)}
                result = active_session.execute(
                    text(
                        "UPDATE tracks SET metadata_dirty_for_navidrome = FALSE "
                        f"WHERE CAST(id AS TEXT) IN ({placeholders})"
                    ),
                    params,
                )
                total += max(int(result.rowcount or 0), 0)
            return total

        try:
            if session is not None:
                return _apply_bulk(session)

            def _run_bulk() -> int:
                with db_session() as active_session:
                    total = _apply_bulk(active_session)
                    active_session.commit()
                return total

            from db.engine import run_with_deadlock_retry

            return run_with_deadlock_retry(_run_bulk)
        except Exception as exc:
            logger.debug(
                "Bulk local-write confirmation failed", count=len(ids), error=str(exc)
            )
            return 0
    return _run_ordered_track_updates(
        track_ids,
        "UPDATE tracks SET metadata_dirty_for_navidrome = FALSE "
        "WHERE CAST(id AS TEXT) = :track_id",
        session=session,
    )


def latest_local_tag_write_epoch() -> float | None:
    """Newest local tag write across ALL rows (dirty or not)."""
    try:
        from sqlalchemy import text

        with db_session() as session:
            value = session.execute(
                text("SELECT MAX(local_tags_written_at) FROM tracks")
            ).scalar()
    except Exception:
        return None
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def latest_local_tag_write_epoch_for_album(album_name: str) -> float | None:
    """Newest local tag write for ONE album (targeted album imports).

    A single-album scan must not force a full Navidrome rescan because a
    different album was saved. The global timestamp is still used when no
    album scope is supplied.
    """
    album_key = str(album_name or "").strip()
    if not album_key:
        return latest_local_tag_write_epoch()
    try:
        from sqlalchemy import text

        with db_session() as session:
            value = session.execute(
                text(
                    "SELECT MAX(local_tags_written_at) FROM tracks "
                    "WHERE LOWER(TRIM(COALESCE(album, ''))) = LOWER(:album)"
                ),
                {"album": album_key},
            ).scalar()
    except Exception:
        return None
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def mark_local_tags_written_for_path(file_path: str) -> int:
    keys = sorted(path_keys(file_path))
    if not keys:
        return 0
    placeholders = ", ".join(f":p{i}" for i in range(len(keys)))
    params = {
        f"p{i}": key.replace("\\", "/").casefold()
        for i, key in enumerate(keys)
    }
    try:
        from sqlalchemy import text

        with db_session() as session:
            result = session.execute(
                text(
                    "UPDATE tracks SET "
                    "local_tags_written_at = CURRENT_TIMESTAMP, "
                    "metadata_dirty_for_navidrome = TRUE, "
                    "metadata_source = 'popularr' "
                    "WHERE LOWER(REPLACE(COALESCE(file_path, ''), '\\', '/')) "
                    f"IN ({placeholders})"
                ),
                params,
            )
            return int(result.rowcount or 0)
    except Exception as exc:
        logger.debug("Local tag path stamp failed", path=file_path, error=str(exc))
        return 0


def mark_local_tags_written_for_paths(
    file_paths: list[str], *, session: Any | None = None
) -> int:
    """``mark_local_tags_written_for_path`` for MANY files in ONE statement.

    ⚠️ THIS IS A PERFORMANCE FUNCTION, not a convenience wrapper.

    The per-file predicate is
    ``LOWER(REPLACE(COALESCE(file_path, ''), '\\', '/')) IN (...)``. A function on
    the indexed column makes it non-sargable, so PostgreSQL cannot use
    ``idx_tracks_file_path`` and every call is a sequential scan of the whole
    ``tracks`` table. A batch writer (the genre resync fans out over every changed
    track) called it once per file, so an album's worth of writes cost dozens of
    full-table scans for no additional protection.

    Returns the number of rows stamped.
    """
    keys: set[str] = set()
    for file_path in file_paths or []:
        try:
            keys.update(path_keys(file_path))
        except Exception:
            continue
    if not keys:
        return 0

    from sqlalchemy import text

    ordered = sorted(keys)
    total = 0

    # Chunked so the placeholder list stays well under any driver's limit.
    for start in range(0, len(ordered), 500):
        chunk = ordered[start: start + 500]
        placeholders = ", ".join(f":p{i}" for i in range(len(chunk)))
        params = {
            f"p{i}": key.replace("\\", "/").casefold()
            for i, key in enumerate(chunk)
        }
        statement = text(
            "UPDATE tracks SET "
            "local_tags_written_at = CURRENT_TIMESTAMP, "
            "metadata_dirty_for_navidrome = TRUE, "
            "metadata_source = 'popularr' "
            "WHERE LOWER(REPLACE(COALESCE(file_path, ''), '\\', '/')) "
            f"IN ({placeholders})"
        )
        try:
            if session is not None:
                result = session.execute(statement, params)
                total += int(result.rowcount or 0)
                continue
            with db_session() as active_session:
                result = active_session.execute(statement, params)
                total += int(result.rowcount or 0)
        except Exception as exc:
            logger.debug("Batched local tag stamp failed", error=str(exc))
    return total


def has_dirty_navidrome_metadata() -> bool:
    try:
        from sqlalchemy import text

        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT 1 FROM tracks "
                    "WHERE COALESCE(metadata_dirty_for_navidrome, FALSE) = TRUE "
                    "LIMIT 1"
                )
            ).fetchone()
        return bool(row)
    except Exception as exc:
        logger.debug("Dirty Navidrome metadata check failed", error=str(exc))
        # Unknown is not "clean": force the safe path (scan/full reconcile).
        return True


def has_dirty_navidrome_metadata_for_album(album_name: str) -> bool:
    """Whether ONE album has local corrections pending in Navidrome."""
    album_key = str(album_name or "").strip()
    if not album_key:
        return has_dirty_navidrome_metadata()
    try:
        from sqlalchemy import text

        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT 1 FROM tracks "
                    "WHERE COALESCE(metadata_dirty_for_navidrome, FALSE) = TRUE "
                    "AND LOWER(TRIM(COALESCE(album, ''))) = LOWER(:album) "
                    "LIMIT 1"
                ),
                {"album": album_key},
            ).fetchone()
        return bool(row)
    except Exception as exc:
        logger.debug(
            "Album-scoped dirty Navidrome metadata check failed",
            album=album_key,
            error=str(exc),
        )
        return True


def mark_navidrome_import_confirmed(
    track_ids: Iterable[Any], *, session: Any | None = None
) -> int:
    return _run_ordered_track_updates(
        track_ids,
        "UPDATE tracks SET "
        "metadata_dirty_for_navidrome = FALSE, "
        "navidrome_imported_at = CURRENT_TIMESTAMP, "
        "metadata_source = 'navidrome_confirmed' "
        "WHERE CAST(id AS TEXT) = :track_id",
        session=session,
    )


def mark_navidrome_import_seen(
    track_ids: Iterable[Any], *, session: Any | None = None
) -> int:
    return _run_ordered_track_updates(
        track_ids,
        "UPDATE tracks SET "
        "navidrome_imported_at = CURRENT_TIMESTAMP "
        "WHERE CAST(id AS TEXT) = :track_id "
        "AND COALESCE(metadata_dirty_for_navidrome, FALSE) = FALSE",
        session=session,
    )


_NON_COMPOSER_ROLES: tuple[str, ...] = (
    "producer", "engineer", "mixer", "remixer", "performer",
    "conductor", "djmixer", "artist", "album_artist",
)


def _composer_tokens(
    source: dict[str, Any],
    *,
    counterpart: dict[str, Any] | None = None,
) -> list[str]:
    """Composer names with non-composer credits removed.

    ``displayComposer`` is a full credit roll, so the SAME composer list can
    arrive with producers/engineers/the band appended ("Terry Date", "Sam
    Hofstedt", "Deftones"). ``tracks`` has no producer/engineer columns, so the
    STORED row cannot supply those names — the provider payload can. Removing
    the union of both sides' non-composer credits makes a bloated stored value
    compare equal to the cleaned provider value, so the next import HEALS the
    column instead of protecting it as a local correction forever.
    """
    names = _delimited_tokens(source.get("composer"))
    if not names:
        return []
    excluded: set[str] = set()
    for role in _NON_COMPOSER_ROLES:
        excluded.update(_delimited_tokens(source.get(role)))
        if counterpart:
            excluded.update(_delimited_tokens(counterpart.get(role)))
    return [name for name in names if name not in excluded]


def _authority_value(
    field: str,
    source: dict[str, Any],
    *,
    counterpart: dict[str, Any] | None = None,
) -> str:
    if field in ("recording_mbid", "musicbrainz_trackid", "mbid"):
        return _text(
            source.get("recording_mbid")
            or source.get("musicbrainz_trackid")
            or source.get("mbid")
        ).casefold()
    if field == "file_path":
        return next(iter(sorted(path_keys(source.get("file_path")))), "")
    if field == "duration":
        return _duration_text(source.get("duration"))
    if field in {"year", "release_year"}:
        return _year_text(source.get(field))
    if field in {"track_number", "disc_number"}:
        return _number_text(source.get(field))
    if field in {"navidrome_genres", "navidrome_genre"}:
        return "|".join(
            _genre_values(source.get(field) or source.get("genres") or source.get("genre"))
        )
    if field == "composer":
        return "|".join(_composer_tokens(source, counterpart=counterpart))
    if field in _PEOPLE_FIELDS or field in _LIST_FIELDS:
        return "|".join(_delimited_tokens(source.get(field)))
    if field in _CASEFOLD_FIELDS:
        return _text(source.get(field)).casefold()
    if field == "album_artist":
        # "Various Artists • HIM" and "Various Artists" are the same album
        # artist identity; a multi-artist view string must not keep a dirty row
        # from being confirmed after the importer normalises it to VA.
        raw = source.get(field)
        if _is_various_artist_value(raw):
            return "various artists"
        return _text(raw).casefold()
    return _text(source.get(field))


#: Multi-value credits: file tags join with ", " while Navidrome joins with
#: "; ". Compare as a set of names, not as a raw delimiter-formatted string.
_PEOPLE_FIELDS: frozenset[str] = frozenset({"composer", "lyricist"})
_LIST_FIELDS: frozenset[str] = frozenset({"recordlabel"})
#: Fields whose only meaningful difference is letter case.
_CASEFOLD_FIELDS: frozenset[str] = frozenset({
    "releasestatus", "releasecountry", "media", "script", "language", "copyright",
})
_DATE_FIELDS: frozenset[str] = frozenset({"originaldate", "releasedate"})
_VARIOUS_ARTIST_VALUES: frozenset[str] = frozenset({
    "various artists", "various", "v/a", "va", "compilation",
    "original soundtrack",
})


def _is_various_artist_value(value: Any) -> bool:
    parts = re.split(
        r"\s*[•·]+\s*|\s+[/|;]+\s+", _text(value)
    )
    return any(
        part.strip().casefold() in _VARIOUS_ARTIST_VALUES
        for part in parts
        if part.strip()
    )


def _delimited_tokens(value: Any) -> list[str]:
    """Order-insensitive tokens from a comma/semicolon/slash/bullet credit.

    ⭐ NAVIDROME JOINS CREDITS WITH ``" • "``. Without it here, the SAME
    composer list grouped as ``"A, B • A • B"`` compared unequal to
    ``"A, B"`` (and to itself in another grouping), so a provider-owned credit
    was reported as a local conflict forever.
    """
    text = _text(value)
    if not text:
        return []
    parts = re.split(
        r"\s*(?:;|,|/|\||•|·|\s&\s|\band\b)\s*", text, flags=re.IGNORECASE,
    )
    return sorted({
        strip_diacritics(part).casefold().strip()
        for part in parts
        if str(part or "").strip()
    })


def _date_parts(value: Any) -> tuple[int | None, int | None, int | None] | None:
    """Year/month/day from a date-looking value; None when not a date."""
    text = _text(value)
    if not text:
        return (None, None, None)
    match = re.search(
        r"(\d{4})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2}))?)?", text
    )
    if not match:
        return None
    year = int(match.group(1))
    month = int(match.group(2)) if match.group(2) else None
    day = int(match.group(3)) if match.group(3) else None
    # ID3/Vorbis writers often use 0000/00 placeholders for unknown parts.
    if year == 0:
        year = None
    if month == 0:
        month = None
    if day == 0:
        day = None
    return (year, month, day)


def _dates_compatible(left: Any, right: Any) -> bool:
    """Compare dates at the precision both sides actually carry.

    A file tag may hold ``2000`` while Navidrome's album object holds
    ``2000-05-23``; that is not a conflict. A different month or day at the
    same precision is.
    """
    a = _date_parts(left)
    b = _date_parts(right)
    if a is None or b is None:
        return _text(left).casefold() == _text(right).casefold()
    for a_part, b_part in zip(a, b):
        if a_part is not None and b_part is not None and a_part != b_part:
            return False
    return True


def _typography_equal(left: Any, right: Any) -> bool:
    """True when two text values differ only in Unicode punctuation/case.

    MusicBrainz writes U+2010/U+2011/U+2013 where a file carries an ASCII
    hyphen, and smart quotes where a tag has straight ones. Treating those as a
    conflict kept a corrected row "dirty" forever and re-reported the same
    correction. Folding those characters does not hide a genuine wording change.
    """
    try:
        from helpers.normalization_service import normalize_unicode_punctuation

        a = " ".join(normalize_unicode_punctuation(str(left or "")).casefold().split())
        b = " ".join(normalize_unicode_punctuation(str(right or "")).casefold().split())
        return bool(a) and a == b
    except Exception:
        return False


def local_authority_conflicts(
    existing: dict[str, Any], payload: dict[str, Any],
) -> list[str]:
    conflicts: list[str] = []
    for field in LOCAL_AUTHORITY_FIELDS:
        if field not in payload:
            continue
        # A provider that echoes an EMPTY field is not asserting a value. This
        # is what made ``releasestatus``/``composer`` conflict forever when
        # Navidrome did not expose the tag on that object.
        if _text(payload.get(field)) == "":
            continue
        # ⭐ AN EMPTY LOCAL VALUE IS NOT A CORRECTION. The row-level dirty flag
        # covers every authority field, so a single title edit also froze an
        # empty ``disc_number`` / ``albumversion`` against Navidrome's real
        # value ("local='' remote=1" in the report). Nothing was locally set
        # there to protect.
        existing_value = _authority_value(field, existing, counterpart=payload)
        payload_value = _authority_value(field, payload, counterpart=existing)
        if not existing_value and payload_value:
            continue
        if field in _DATE_FIELDS:
            if not _dates_compatible(existing.get(field), payload.get(field)):
                conflicts.append(field)
            continue
        # ⭐ A MALFORMED LOCAL VALUE IS NOT A CORRECTION.
        #
        # Reported: a track's composer had become "Dion Rambo, Jacques Richmond,
        # D Rambo, J Richmond • ['Dion Rambo', 'Jacques Richmond'], ..." — a
        # human string, then a Python list repr, then an escaped copy — and the
        # guard below protected that garbage from Navidrome's clean value on
        # every import ("winner='existing'").
        #
        # The local value is only worth protecting while it is a plausible
        # value. If it carries list-repr debris (``['``, ``"]``, ``\\'``) or a
        # bullet-joined duplicate of itself, it is corruption, not a user edit:
        # skip the protection so the provider's value can repair the row.
        if _looks_like_serialised_debris(existing.get(field)):
            # ⚠️ LOG ONCE PER VALUE, NOT ONCE PER ROW PER SCAN.
            #
            # This is called for every authority field of every imported track.
            # A library whose composer credits were polluted by an old writer
            # produced the SAME line hundreds of times per scan — the reported
            # log wall of "Ignoring a malformed local value …" with the identical
            # value repeated — which buries everything else and makes a real new
            # problem impossible to spot. The corruption is still repaired
            # exactly as before; only the repetition is gone.
            _note_debris_logged(field, existing.get(field))
            continue
        if existing_value == payload_value:
            continue
        # Unicode hyphen/quote variants are the same value, not a conflict.
        # (Reported: a local "So Long, Good-Bye" was perpetually in conflict
        # with Navidrome's U+2010 spelling, keeping the row dirty forever.)
        if _typography_equal(existing_value, payload_value):
            continue
        conflicts.append(field)
    return conflicts


#: Debris values already reported, so a scan logs each ONCE.
#:
#: Bounded: a library polluted across many distinct values must not grow this
#: without limit. Past the cap the set is simply not consulted for new values —
#: logging resumes rather than silently stopping, which is the safer failure.
_DEBRIS_LOGGED_MAX = 500
_debris_logged: set[tuple[str, str]] = set()
_debris_logged_lock = threading.Lock()


def _note_debris_logged(field: str, value: Any) -> None:
    """Log a malformed local value once per (field, value) pair.

    See the caller: the repair itself is unchanged, and only the repeated log
    lines are suppressed.
    """
    key = (str(field or ""), str(value or ""))
    try:
        with _debris_logged_lock:
            if len(_debris_logged) >= _DEBRIS_LOGGED_MAX:
                _debris_logged.clear()
            if key in _debris_logged:
                return
            _debris_logged.add(key)
    except Exception:
        pass
    # DEBUG, not INFO: this is the guard doing its job on legacy corruption.
    # The row is repaired from the provider's clean value in the same import,
    # so surfacing it at INFO made a normal repair look like a scan error on
    # every affected track. The value is still available when debugging.
    logger.debug(
        "Ignoring a malformed local value instead of protecting it",
        field=field,
        local=str(value)[:120],
    )


def _looks_like_serialised_debris(value: Any) -> bool:
    """True when a credit value is list-repr garbage, not a real value.

    The signature of the corruption reported for composer: a Python list repr
    (``['A', 'B']``) embedded in, and often appended after a bullet to, a
    human-readable string. Plain names are never affected — ``AC/DC``,
    ``Tyler "T-Bone" Spencer`` and ``[Unknown]`` all pass, because the test
    looks for the SYNTAX of a serialised list, not for a quote or a bracket.
    """
    text = _text(value)
    if not text:
        return False
    # An embedded list literal: "['A'" / "']" / "\'A\'" (an escaped repr).
    if re.search(r"[\[{]\s*['\"]", text) or re.search(r"['\"]\s*[\]}]", text):
        return True
    if "\\'" in text or '\\"' in text:
        return True
    # A bullet-joined tail that contains list syntax ("A, B • ['A', 'B']").
    # ⚠️ A plain bullet-joined credit ("A • B") is NORMAL here — Navidrome
    # joins names that way — so only the presence of list brackets/quotes in
    # the tail signals corruption.
    if "•" in text:
        tail = "".join(text.split("•")[1:])
        if any(ch in tail for ch in "[]'\""):
            return True
    return False


def malformed_local_authority_fields(
    existing: dict[str, Any], payload: dict[str, Any],
) -> list[str]:
    """Authority fields whose LOCAL value is serialised debris, not an edit.

    The import's SQL upsert protects authority fields whenever the row is dirty,
    independently of this check — so a corrupted composer in the database would
    otherwise be protected from the provider's clean value forever. The caller
    passes these fields in the payload's ``_force_authority_fields`` marker so
    the upsert may repair exactly those fields while still protecting genuine
    edits on the same row.
    """
    out: list[str] = []
    for field in LOCAL_AUTHORITY_FIELDS:
        if field not in payload:
            continue
        if _text(payload.get(field)) == "":
            continue
        if not _text(existing.get(field)):
            continue
        if _looks_like_serialised_debris(existing.get(field)):
            out.append(field)
    return out


def local_authority_values_match(
    existing: dict[str, Any], payload: dict[str, Any],
) -> bool:
    """True when an import payload agrees with the stored local values.

    Only fields PRESENT in the payload are compared. A field Navidrome never
    echoes (some MBIDs) must not keep a row dirty forever; a differing value
    on a field it DID send keeps the local correction protected.
    """
    return not local_authority_conflicts(existing, payload)


# ---------------------------------------------------------------------------
# Existing-row indexes / ID adoption
# ---------------------------------------------------------------------------

def build_existing_indexes(rows: list[dict[str, Any]]) -> tuple[dict[str, list[str]], dict[str, list[dict[str, Any]]]]:
    by_path: dict[str, list[str]] = {}
    by_mbid: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        track_id = _text(row.get("id"))
        if not track_id:
            continue
        for key in path_keys(row.get("file_path")):
            by_path.setdefault(key, []).append(track_id)
        mbid = _text(
            row.get("recording_mbid")
            or row.get("musicbrainz_trackid")
            or row.get("mbid")
        ).casefold()
        if mbid:
            by_mbid.setdefault(mbid, []).append(row)
    return by_path, by_mbid


def find_adoptable_track_id(
    track: dict[str, Any],
    *,
    album_name: str,
    album_artist: str = "",
    by_path: dict[str, list[str]],
    by_mbid: dict[str, list[dict[str, Any]]],
    live_ids: set[str] | None = None,
) -> tuple[str, str] | None:
    """Return ``(old_id, match_reason)`` for the same logical track, or None.

    Path is the strongest evidence. MBID is accepted only when the title and
    artist corroborate — a Work/recording ID alone must not merge a live,
    cover, remix, acoustic or re-recorded version.

    ⭐ ``live_ids`` — THE IDS NAVI DROME STILL SERVES FOR THIS ALBUM.

    Reported: *"the imports don't seem to be happening if a track with the same
    artist, album and track name exists, even though the filename is different."*

    Adoption exists for a file that MOVED or was RENAMED: Navidrome hands it a
    new song id, and renaming the existing row preserves every Popularr-owned
    column (stars, genres, manual edits) instead of orphaning them. But it must
    never fire when the OLD file is STILL PRESENT — that is a second, genuinely
    distinct file on disk, and adopting collapses the two into one row (the
    duplicate is "not imported", and the original's row is repointed at it).

    The old id being in ``live_ids`` is exactly that evidence: the song it names
    is still in Navidrome, so the new file is a DUPLICATE, not a successor.
    ``None`` keeps the old behaviour for callers that have no live set.
    """
    new_id = _text(track.get("id"))
    if not new_id:
        return None

    live = live_ids or set()

    def _is_live(old_id: str) -> bool:
        return bool(old_id) and old_id in live

    path_matches: set[str] = set()
    for key in path_keys(track.get("path") or track.get("file_path")):
        for old_id in by_path.get(key, []):
            if old_id and old_id != new_id and not _is_live(old_id):
                path_matches.add(old_id)
    if len(path_matches) == 1:
        return next(iter(path_matches)), "file_path"
    if len(path_matches) > 1:
        logger.warning(
            "Ambiguous Navidrome ID adoption — several rows share the file path",
            new_id=new_id, candidates=sorted(path_matches),
        )
        return None

    mbid = _text(
        track.get("musicBrainzId")
        or track.get("musicbrainz_trackid")
        or track.get("recording_mbid")
        or track.get("mbid")
    ).casefold()
    if not mbid:
        return None
    candidates = [
        row for row in by_mbid.get(mbid, [])
        if _text(row.get("id"))
        and _text(row.get("id")) != new_id
        and not _is_live(_text(row.get("id")))
    ]
    if not candidates:
        return None

    incoming_title = strip_diacritics(_text(track.get("title"))).casefold()
    incoming_artist = strip_diacritics(_text(track.get("artist"))).casefold()
    incoming_album = strip_diacritics(_text(album_name)).casefold()
    incoming_duration = _duration_text(track.get("duration"))

    def _corroborates(row: dict[str, Any]) -> bool:
        if strip_diacritics(_text(row.get("title"))).casefold() != incoming_title:
            return False
        if strip_diacritics(_text(row.get("artist"))).casefold() != incoming_artist:
            return False
        row_album = strip_diacritics(_text(row.get("album"))).casefold()
        if row_album and incoming_album and row_album != incoming_album:
            return False
        row_duration = _duration_text(row.get("duration"))
        if row_duration and incoming_duration:
            try:
                if abs(float(row_duration) - float(incoming_duration)) > 2.0:
                    return False
            except (TypeError, ValueError):
                pass
        return True

    compatible = [row for row in candidates if _corroborates(row)]
    if len(compatible) == 1:
        return _text(compatible[0].get("id")), "recording_mbid"
    if compatible:
        logger.warning(
            "Ambiguous Navidrome ID adoption — several rows share the recording MBID",
            new_id=new_id, mbid=mbid, candidates=len(compatible),
        )
    else:
        # One candidate that fails corroboration is a REJECTION, not an
        # ambiguity: calling it "ambiguous" sent readers looking for a second
        # row that was never there.
        logger.info(
            "Rejected Navidrome ID adoption — recording MBID did not corroborate",
            new_id=new_id, mbid=mbid, candidates=len(candidates),
        )
    return None


def adopt_navidrome_track_id(
    old_id: str, new_id: str, *, session: Any | None = None
) -> bool:
    """Move an existing logical row to the new Navidrome song ID.

    Preserves every Popularr-owned column because only the primary key is
    changed. ID-bearing references are migrated in the same transaction.
    When ``session`` is supplied the caller owns the transaction.
    """
    old_id = _text(old_id)
    new_id = _text(new_id)
    if not old_id or not new_id or old_id == new_id:
        return False

    def _migrate(active: Any) -> bool:
        from sqlalchemy import text

        existing_new = active.execute(
            text("SELECT 1 FROM tracks WHERE CAST(id AS TEXT) = :id"),
            {"id": new_id},
        ).fetchone()
        if existing_new:
            logger.warning(
                "Refusing Navidrome ID adoption — new ID already has a row",
                old_id=old_id, new_id=new_id,
            )
            return False

        # ``metadata_conflicts.track_id`` has a foreign key to tracks(id)
        # WITHOUT ON UPDATE CASCADE. Retire the old conflict rows BEFORE
        # moving the primary key, or PostgreSQL rejects the parent update.
        try:
            with active.begin_nested():
                _removed_conflicts = active.execute(
                    text("DELETE FROM metadata_conflicts WHERE track_id = :old"),
                    {"old": old_id},
                ).rowcount or 0
        except Exception:
            _removed_conflicts = 0
        if _removed_conflicts:
            logger.info(
                "Retired metadata conflicts for adopted Navidrome ID",
                old_id=old_id, new_id=new_id, count=_removed_conflicts,
            )

        active.execute(
            text("UPDATE tracks SET id = :new WHERE CAST(id AS TEXT) = :old"),
            {"new": new_id, "old": old_id},
        )
        active.execute(
            text("UPDATE playlist_entries SET track_id = :new WHERE track_id = :old"),
            {"new": new_id, "old": old_id},
        )
        active.execute(
            text("UPDATE genre_updates SET track_id = :new WHERE track_id = :old"),
            {"new": new_id, "old": old_id},
        )
        try:
            with active.begin_nested():
                active.execute(
                    text(
                        "UPDATE user_favourites SET entity_id = :new "
                        "WHERE entity_type = 'track' AND entity_id = :old"
                    ),
                    {"new": new_id, "old": old_id},
                )
                active.execute(
                    text("UPDATE user_favourites SET navidrome_id = :new WHERE navidrome_id = :old"),
                    {"new": new_id, "old": old_id},
                )
        except Exception:
            # A unique favourite for the NEW id already exists; retire the
            # old pointer instead of aborting the ID migration.
            try:
                with active.begin_nested():
                    active.execute(
                        text(
                            "DELETE FROM user_favourites "
                            "WHERE entity_type = 'track' AND entity_id = :old"
                        ),
                        {"old": old_id},
                    )
            except Exception:
                logger.debug(
                    "Could not retire old user_favourites pointer",
                    old_id=old_id,
                )
        return True

    try:
        if session is not None:
            if not _migrate(session):
                return False
        else:
            with db_session() as active_session:
                if not _migrate(active_session):
                    return False
                active_session.commit()
        logger.info(
            "[NAVIDROME_IMPORT] track ID adopted",
            old_id=old_id, new_id=new_id,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Navidrome track ID adoption failed",
            old_id=old_id, new_id=new_id, error=str(exc),
        )
        return False


def invalidate_track_id_caches() -> None:
    """Invalidate caches that contain Navidrome song IDs, after commit."""
    try:
        from services.popularity.stages.finalise_stage import (
            invalidate_genre_playlist_rows,
        )

        invalidate_genre_playlist_rows()
    except Exception as exc:
        logger.debug("Genre playlist row cache invalidation skipped", error=str(exc))
