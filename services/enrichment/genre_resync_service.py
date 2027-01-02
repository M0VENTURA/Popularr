"""Re-evaluate ``tracks.genres`` from the genre evidence already in the DB.

The popularity/enrichment scan writes a track's final genres once. When the
selection engine, the vocabulary or a source column changes, the stored values
do not update until the album is scanned again — and a scan re-queries the
providers. Every input the selector needs is already in the ``tracks`` table, so
this recomputes the final genres without any provider calls.

It is the genre twin of ``services.popularity.star_resync_service``:
``dry_run=True`` reports what would change and writes nothing.
"""

from __future__ import annotations

import re
import json
import time
from collections import Counter
from typing import Any, Callable

import structlog
from sqlalchemy import text

from db.engine import db_session
from services.enrichment.genre_aggregation_service import (
    _same_genre_value,
    aggregate_genres,
)

from services.enrichment.genre_sources import with_manual
from services.enrichment.genre_approval import (
    AUTO_APPLY,
    AUTO_REJECT,
    REVIEW_REQUIRED,
    classify_genre_change,
)

logger = structlog.get_logger(__name__)

#: Source -> stored column. ONLY the three allowed providers feed evidence;
#: ``manual`` is the user override. Navidrome/genres/lastfm/spotify/essentia/
#: audiodb/wikidata are deliberately absent (see genre_sources).
SOURCE_COLUMNS: tuple[tuple[str, str], ...] = with_manual()

_SELECT_COLUMNS = (
    "id", "title", "album", "artist", "album_artist", "genres", "genre_source",
    "genre_source_groups", "file_path", "version_class",
    # ⭐ A genre's ``scope.confirm_release_types`` is judged against the
    # release-group type, so the resync has to carry it or every confirmed genre
    # (Soundtrack, Film Score, Video Game Music) would be rejected on a re-run
    # even for a real soundtrack.
    "musicbrainz_albumtype",
    # ⭐ The per-track affiliation flags. The scan's final value appends the
    # markers THIS track earned (Cover/Live/Acoustic/Remix); without the flags
    # the resync could not reproduce that value and would "change" every marked
    # track back.
    "is_cover", "is_live", "is_acoustic", "is_remix", "album_context_live",
    "is_compilation", "canonical_song_id", "recording_mbid",
    *(column for _source, column in SOURCE_COLUMNS),
)


def _row_release_types(row: Any) -> tuple[str, ...]:
    """The release-group types for one stored row."""
    from services.enrichment.genre_scope import release_types

    values: list[str] = []
    for key in (
        "musicbrainz_albumtype",
        "musicbrainz_secondary_type_raw",
        "releasetype",
        "detected_album_type",
        "album_type",
    ):
        raw = row.get(key) if hasattr(row, "get") else None
        values.extend(release_types(raw))
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = str(value).casefold()
        if key not in seen:
            seen.add(key)
            out.append(str(value))
    return tuple(out)


def _has_value(value: Any) -> bool:
    """True when a stored genre column carries at least one usable value."""
    if value is None:
        return False
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return str(value).strip() not in ("", "[]", "{}", "null", "None")


def _source_map(row: Any) -> dict[str, Any]:
    """The selector's entity-labelled evidence map for one stored row."""
    entity_by_source = {
        "discogs": "album",
        "discogs_genre": "album",
        "discogs_style": "album",
        "audiodb": "artist",
        "wikidata": "artist",
        "essentia": "track",
    }
    source_alias = {"discogs": "discogs_genre"}
    out: dict[str, Any] = {}
    for source, column in SOURCE_COLUMNS:
        value = row.get(column)
        if _has_value(value):
            source = source_alias.get(source, source)
            entity = entity_by_source.get(source, "track")
            out[f"{source}@{entity}"] = value
    return out


def _track_limit() -> int:
    try:
        from helpers.config_helpers import get_genre_track_limit

        return max(1, int(get_genre_track_limit()))
    except Exception:
        return 3


def _load_rows(artist: str | None, album: str | None) -> list[dict[str, Any]]:
    where = ["COALESCE(album, '') <> ''"]
    params: dict[str, Any] = {}
    if artist:
        where.append("LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)")
        params["artist"] = artist
    if album:
        where.append("LOWER(album) = LOWER(:album)")
        params["album"] = album

    sql = (
        "SELECT " + ", ".join(_SELECT_COLUMNS) + " FROM tracks "
        "WHERE " + " AND ".join(where) + " "
        "ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album, disc_number, track_number"
    )
    with db_session() as session:
        rows = session.execute(text(sql), params).fetchall() or []

    out: list[dict[str, Any]] = []
    for row in rows:
        mapping = getattr(row, "_mapping", None)
        out.append(dict(mapping) if mapping is not None else dict(row))
    return out


#: Rows per transaction for the genre column write. Large enough that 70k rows
#: are a handful of statements, small enough that any one statement (and the
#: lock it holds) is bounded, and that progress is published during the save.
_PERSIST_CHUNK = 1000


def _db_is_recovering() -> bool:
    """True while the engine's crash-recovery breaker is open."""
    try:
        from db.engine import is_db_outage_active

        return bool(is_db_outage_active())
    except Exception:
        return False


def _wait_for_db_recovery(timeout_seconds: float = 120.0) -> bool:
    """Block until PostgreSQL is accepting work again (no connection attempt)."""
    try:
        from db.engine import wait_for_db_available

        return bool(wait_for_db_available(timeout_seconds=timeout_seconds))
    except Exception:
        return False


def normalize_genre_value(
    value: Any, max_core: int = 3, max_markers: int | None = None
) -> str:
    """Canonicalise a stored genre value: aliases, max *max_core*, markers kept.

    This is the same canonicalisation the no-evidence resync branch uses. It is
    exported so a repair pass can clamp legacy rows without re-running provider
    selection (the stored order is already the previous ranking).
    """
    from services.enrichment.genre_aggregation_service import (
        clean_conflicting_genres,
        is_junk_genre,
        is_track_affiliation_tag,
        normalize_genre,
        strip_track_affiliation_tags,
    )

    from services.enrichment.genre_normalization import (
        canonicalize_genre,
        is_noise_genre,
        is_non_genre_value,
        split_genre_values,
    )

    limit = max(1, int(max_core or 3))
    # Split with the shared guard so slash-joined provider values
    # ("Alternative Rock/Pop Rock/Disco") become separate genres before
    # canonicalisation, while real slash genres (e.g. "death/doom") stay whole.
    raw_parts = [part.strip() for part in split_genre_values(value) if part.strip()]
    parts: list[str] = []
    markers: list[str] = []
    seen_keys: set[str] = set()
    for part in raw_parts:
        if is_noise_genre(part):
            continue
        canonical = canonicalize_genre(part) or part
        key = canonical.casefold()
        if key in seen_keys:
            continue
        if is_track_affiliation_tag(canonical):
            seen_keys.add(key)
            markers.append(canonical)
            continue
        if is_junk_genre(canonical) or is_non_genre_value(canonical):
            continue
        seen_keys.add(key)
        parts.append(canonical)
    if max_markers is not None:
        markers = markers[: max(0, int(max_markers))]
    core = [
        part for part in strip_track_affiliation_tags(parts)
        if not is_non_genre_value(part) and not is_junk_genre(part)
    ]
    core = [normalize_genre(part) for part in core if normalize_genre(part)]
    core = [part for part in core if part and not is_noise_genre(part)]
    core = clean_conflicting_genres(core)[:limit]
    return "; ".join(core + markers)


def _canonical_cleanup_genres(value: Any) -> str:
    """Canonicalise a legacy value: aliases, max 3 core, markers capped."""
    try:
        from services.enrichment.genre_aggregation_service import (
            _marker_append_limit,
        )

        marker_limit = _marker_append_limit()
    except Exception:
        marker_limit = 2
    return normalize_genre_value(value, 3, marker_limit)


def _no_evidence_cleanup(row: Any, existing_value: str) -> tuple[str, dict]:
    """Canonicalise a no-evidence row and compute its provenance groups."""
    try:
        from services.enrichment.genre_finalise import finalise_genres

        _final = finalise_genres(
            existing_value,
            row=row,
            album_context={"album": row.get("album") or ""},
            release_types=_row_release_types(row),
            source_map={},
            track_title=str(row.get("title") or ""),
        )
        cleaned = ", ".join(_final.get("genres") or [])
        return cleaned, _final.get("genre_source_groups") or {}
    except Exception:
        return _canonical_cleanup_genres(existing_value), {}


def _needs_source_stamp(row: Any) -> bool:
    value = str(row.get("genre_source") or "").strip().casefold()
    return value not in ("popularr_generated", "user_manual")


def _persist_needs_evidence(ids: list[str]) -> None:
    if not ids:
        return
    try:
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE tracks SET genre_status = 'NEEDS_EVIDENCE'"
                    " WHERE CAST(id AS TEXT) = :id"
                ),
                [{"id": track_id} for track_id in ids],
            )
            session.commit()
    except Exception as exc:
        logger.debug("Genre NEEDS_EVIDENCE stamp failed", error=str(exc))


def _persist(
    changes: list[tuple],
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    if not changes:
        return
    stmt = text(
        "UPDATE tracks SET "
        "genres_backup = COALESCE(genres_backup, genres), "
        "genres = :genres, "
        "genre_source = 'popularr_generated', "
        "genre_source_groups = :genre_source_groups, "
        "is_cover = COALESCE(:is_cover, is_cover), "
        "is_live = COALESCE(:is_live, is_live), "
        "is_acoustic = COALESCE(:is_acoustic, is_acoustic), "
        "version_class = COALESCE(:version_class, version_class), "
        "genre_pipeline_version = '3' "
        "WHERE CAST(id AS TEXT) = :id"
    )
    batch = []
    for item in changes:
        flags: dict[str, Any] = {}
        if len(item) >= 4:
            track_id, after, groups, flags = item[0], item[1], item[2], item[3] or {}
        elif len(item) == 3:
            track_id, after, groups = item[0], item[1], item[2]
        else:
            track_id, after = item[0], item[1]
            groups = {}
        if not isinstance(groups, str):
            groups = json.dumps(groups or {}, ensure_ascii=False)
        batch.append(
            {
                "genres": after,
                "genre_source_groups": groups,
                "id": track_id,
                "is_cover": 1 if flags.get("is_cover") else None,
                "is_live": 1 if flags.get("is_live") else None,
                "is_acoustic": 1 if flags.get("is_acoustic") else None,
                "version_class": flags.get("version_class"),
            }
        )
    total = len(batch)

    # Announce the save BEFORE the first (possibly blocking) statement, so the
    # UI can say what it is waiting on instead of showing the last walk frame.
    if on_progress is not None:
        try:
            on_progress(0, total)
        except Exception as exc:
            logger.debug("Genre resync persist progress failed", error=str(exc))

    def _commit(session: Any) -> None:
        commit = getattr(session, "commit", None)
        if callable(commit):
            commit()

    def _report(done: int) -> None:
        if on_progress is not None:
            try:
                on_progress(done, total)
            except Exception as exc:
                logger.debug("Genre resync persist progress failed", error=str(exc))

    cursor = 0
    while cursor < total:
        try:
            # One session/connection for this whole segment; a commit per chunk
            # preserves the retry granularity without opening a pooled session
            # per chunk while the mutation lock is held.
            with db_session() as session:
                while cursor < total:
                    chunk = batch[cursor:cursor + _PERSIST_CHUNK]
                    session.execute(stmt, chunk)
                    _commit(session)
                    cursor += len(chunk)
                    _report(cursor)
        except Exception as exc:
            # Riding through a PostgreSQL crash/restart: the breaker knows how
            # to wait for recovery, so wait and retry the failed chunk on a new
            # session instead of grinding through the rest of the chunks.
            retried = False
            if _db_is_recovering():
                for attempt in range(2):
                    logger.warning(
                        "Database restarting during genre save — waiting",
                        attempt=attempt + 1,
                        error=str(exc)[:200],
                    )
                    if _wait_for_db_recovery(120.0):
                        retried = True
                        break
                if not retried:
                    # Still recovering after the wait: abort rather than firing
                    # thousands of per-row attempts at a database that is down.
                    raise RuntimeError(
                        "the database is restarting — retry the resync when it is back"
                    ) from exc
                continue

            logger.debug(
                "Genre resync batch update failed, falling back to per-row",
                error=str(exc),
            )
            fallback_chunk = batch[cursor:cursor + _PERSIST_CHUNK]
            for param in fallback_chunk:
                for attempt in range(3):
                    try:
                        with db_session() as row_session:
                            row_session.execute(stmt, [param])
                            _commit(row_session)
                        break
                    except Exception as row_exc:
                        if attempt < 2 and _db_is_recovering() and _wait_for_db_recovery(120.0):
                            continue
                        logger.warning(
                            "Genre resync row update failed",
                            track_id=param["id"],
                            error=str(row_exc),
                        )
                        break
            cursor += len(fallback_chunk)
            _report(cursor)


def _persist_genre_diagnostics(rows: list[dict[str, Any]]) -> None:
    """Persist the genre pipeline envelope (SPEC §37.2 / §38)."""
    if not rows:
        return
    stmt = text(
        "UPDATE tracks SET genre_input_hash = :hash, "
        "genre_diagnostics = :diag, genre_pipeline_version = '3' "
        "WHERE CAST(id AS TEXT) = :id"
    )
    for start in range(0, len(rows), _PERSIST_CHUNK):
        chunk = rows[start:start + _PERSIST_CHUNK]
        try:
            with db_session() as session:
                session.execute(stmt, chunk)
        except Exception as exc:
            logger.debug("Genre diagnostics persist failed", error=str(exc))


def _explain(
    source_map: dict[str, Any], max_genres: int, proposed: list[str]
) -> list[dict[str, Any]]:
    """The removal records behind the ALREADY-COMPUTED *proposed* result.

    The selector is run once per track by ``aggregate_genres``. Re-running it
    here purely to read ``removed`` would double the work AND risk the
    explanation disagreeing with the reported list if the vocabulary changed
    between the two calls — so this returns nothing rather than guessing when
    the engine cannot supply reasons. The authoritative records are produced by
    the engine itself; this is a best-effort convenience for the preview.
    """
    try:
        from services.enrichment.genre_selection import (
            select_album_or_track_genres,
        )

        if not _selection_engine_v2_enabled():
            return []
        result = select_album_or_track_genres(source_map, max_genres=max_genres)
        # Guard against a vocabulary edit landing between the two calls: only
        # report reasons when the re-run agrees on the ANSWER.
        if list(result.get("genres") or []) != list(proposed or []):
            return []
        return list(result.get("removed") or [])
    except Exception as exc:
        logger.debug("Genre removal explanation unavailable", error=str(exc))
        return []


def _selection_engine_v2_enabled() -> bool:
    try:
        from services.enrichment.genre_aggregation_service import (
            _selection_engine_v2_enabled as _enabled,
        )

        return bool(_enabled())
    except Exception:
        return False


def _resync_tag_options() -> tuple[bool, bool]:
    """``(write_file_tags, sync_navidrome)`` for the genre re-evaluation.

    ⭐⭐ THE DATABASE IS NOT WHY THE REPORTED BUG EXISTED.

    > "Final Genres show this, but they haven't been pushed to the tracks in
    > Navidrome — Post-Hardcore, Alternative Metal, Heavy Metal"

    ``tracks.genres`` was correct and the episode was real: this job only ever
    wrote the COLUMN. Nothing touched the audio files, so the ``TCON``/genre
    frame kept whatever the last scan wrote, and Navidrome — which reads the
    FILES — kept showing the old genres forever. The Config page promised
    "recomputes each track's final genres"; to the user that means what
    Navidrome displays.

    Default ON, matching the Star Rating Resync card: a re-evaluation the user
    has to re-run through a full scan to see any effect is a half-done job. Both
    can be switched off for a database-only pass.
    """
    try:
        from helpers.config_helpers import get_config

        cfg = get_config() or {}
        block = ((cfg.get("genres") or {}).get("resync") or {})
    except Exception:
        block = {}

    def _flag(key: str) -> bool:
        value = block.get(key, True)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    return _flag("write_file_tags"), _flag("sync_navidrome")


def run_during_scans_enabled() -> bool:
    """Whether the genre resync may run while a scan is active.

    Config: ``genres.resync.run_during_scans`` (default **true**).

    The playlist sync must still happen while scans run. The resync therefore
    runs by default, but while a scan is active it suppresses only its OWN
    Navidrome rescan request: the running scan/import is already going to
    request one, and a second is what produced the scan storm. Set this false
    to defer the whole resync instead.
    """
    try:
        from helpers.config_helpers import get_config

        block = ((get_config() or {}).get("genres") or {}).get("resync") or {}
    except Exception:
        return True
    value = block.get("run_during_scans", True)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def scan_deferral_result() -> dict[str, Any] | None:
    """A deferred result when a scan is active and the setting forbids overlap.

    Returns ``None`` when the pass may run. The caller returns this dict
    unchanged so the UI can say *why* nothing happened instead of reporting a
    successful no-op.
    """
    if run_during_scans_enabled():
        return None
    try:
        from services.scanning.scan_activity import active_scan_types

        active = active_scan_types()
    except Exception:
        active = set()
    if not active:
        return None
    return {
        "ok": True,
        "skipped": "scan_running",
        "deferred": True,
        "active_scans": sorted(active),
        "message": (
            "A scan is running; the genre/playlist resync was deferred. "
            "Set genres.resync.run_during_scans=true to allow overlap."
        ),
    }


def _hold_review_required() -> bool:
    """Whether ``review_required`` changes are held instead of applied.

    Held by default: the preview states "review_required must be held", and
    applying thousands of dominant-family rewrites automatically contradicts
    the approval classification. Set ``genres.resync.hold_review_required:
    false`` to apply them.
    """
    try:
        from helpers.config_helpers import get_config

        block = ((get_config() or {}).get("genres") or {}).get("resync") or {}
    except Exception:
        return True
    value = block.get("hold_review_required", True)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _push_to_files(
    changed_rows: list[dict[str, Any]],
    *,
    write_file_tags: bool,
    sync_navidrome: bool,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Write the new genres onto the audio files, then nudge Navidrome.

    Returns ``{"files_written", "files_failed", "navidrome"}`` so the caller can
    report what actually reached the library rather than only what the DB says.

    ``on_progress`` is called with ``(files_done, files_total)`` for the FIRST
    file, every 100 files after that, and at least every 2 seconds. This loop is
    the slow half of an apply — one read-modify-write per changed track — so it
    is the half that most needs a moving progress bar.
    """
    out: dict[str, Any] = {
        "files_written": 0, "files_failed": 0, "paths_stamped": 0, "navidrome": None,
    }

    if write_file_tags and changed_rows:
        written_paths: list[str] = []
        try:
            from services.metadata.tag_file_service import (
                _resolve_music_file_path,
                update_file_tags,
            )
            from services.metadata.file_write_policy import filter_library_file_tags
        except Exception as exc:
            logger.warning("Genre resync: tag writer unavailable", error=str(exc))
        else:
            total = len(changed_rows)
            last_report = 0.0
            for index, row in enumerate(changed_rows, start=1):
                # ⚠️ REPORT THE FIRST FILE TOO. Waiting for file 100 left the
                # bar on the previous phase for however long 100 read-modify-
                # writes take (minutes on a slow/network mount), which read as
                # "stuck". After that, a time budget keeps it moving even when
                # the per-file cost is high.
                now = time.monotonic()
                if on_progress is not None and (
                    index == 1 or index % 100 == 0 or now - last_report >= 2.0
                ):
                    last_report = now
                    try:
                        on_progress(index, total)
                    except Exception as exc:
                        logger.debug(
                            "Genre resync write progress callback failed",
                            error=str(exc),
                        )
                track_id = str(row.get("track_id") or "")
                if not track_id:
                    continue
                try:
                    # The path was selected with the row, so the common case no
                    # longer costs one DB query PER TRACK. Only a row built by a
                    # caller that omitted it falls back to a lookup.
                    path = str(row.get("file_path") or "").strip() or _resolve_track_file_path(track_id)
                    if not path:
                        out["files_failed"] += 1
                        continue
                    _genre_tags = filter_library_file_tags(
                        {"genres": row.get("after") or ""}
                    )
                    if not _genre_tags:
                        continue
                    resolved = _resolve_music_file_path(path) or path
                    # ⚠️ ``defer_stamp``: the local-authority mark is written ONCE
                    # for the whole batch below. Per file it was an UPDATE whose
                    # predicate wraps the indexed column in LOWER(REPLACE(...)),
                    # so it could not use the path index and scanned the entire
                    # ``tracks`` table on every single file.
                    if update_file_tags(
                        resolved, _genre_tags, defer_stamp=True
                    ):
                        out["files_written"] += 1
                        written_paths.append(resolved)
                    else:
                        out["files_failed"] += 1
                except Exception as exc:
                    out["files_failed"] += 1
                    logger.debug(
                        "Genre resync: tag write failed",
                        track_id=track_id, error=str(exc),
                    )

            # One stamp for every file this pass actually wrote.
            if written_paths:
                try:
                    from services.scanning.reconciliation import (
                        mark_local_tags_written_for_paths,
                    )

                    out["paths_stamped"] = mark_local_tags_written_for_paths(
                        written_paths
                    )
                except Exception as exc:
                    logger.debug(
                        "Genre resync: batched tag stamp failed", error=str(exc)
                    )

    if sync_navidrome:
        # A rescan is what makes Navidrome re-read the files it now holds. It is
        # fire-and-forget by design (the rescan is coalesced and must not block
        # this job), so the result is "requested", not "complete".
        try:
            from services.scanning.navidrome_rescan_service import request_rescan

            out["navidrome"] = bool(request_rescan())
        except Exception as exc:
            logger.debug("Genre resync: Navidrome rescan request failed", error=str(exc))

    return out


def _resolve_track_file_path(track_id: str) -> str | None:
    try:
        with db_session() as session:
            row = session.execute(
                text("SELECT file_path FROM tracks WHERE CAST(id AS TEXT) = :id"),
                {"id": track_id},
            ).fetchone()
    except Exception as exc:
        logger.debug("Genre resync: file path lookup failed", track_id=track_id, error=str(exc))
        return None
    value = row[0] if row else None
    return str(value).strip() if value and str(value).strip() else None


def resync_genres(
    *,
    artist: str | None = None,
    album: str | None = None,
    limit_tracks: int | None = None,
    dry_run: bool = False,
    write_file_tags: bool | None = None,
    sync_navidrome: bool | None = None,
    purge_unsupported: bool = False,
    on_progress: Callable[[int, int, int], None] | None = None,
    audit_sink: list | None = None,
) -> dict[str, Any]:
    """Recompute final genres for stored tracks from their stored evidence.

    Args:
        artist: Restrict to one album artist (``album_artist`` when present).
        album: Restrict to one album title (combine with ``artist``).
        limit_tracks: Cap the number of tracks examined (smoke tests).
        dry_run: Compute and report only; write nothing at all.
        write_file_tags: Override the configured file-tag behaviour. Without
            this the column changed but Navidrome kept showing the old genres,
            because Navidrome reads the FILES.
        sync_navidrome: Override the configured rescan request.
        on_progress: Called with ``(done, total, files_written, stage)`` as the
            work advances; ``stage`` is ``aggregate`` (the walk), ``persist``
            (the genre-column save) or ``files`` (tag writes). The full-library
            pass is the longest step of a genre apply — aggregation over ~70k
            tracks, then a tag write per changed file — and without this the
            apply's progress bar sat still for the entire job.

    Returns:
        ``{"ok", "dry_run", "tracks", "with_evidence", "changed",
        "skipped_no_evidence", "changed_tracks", "files_written",
        "files_failed", "navidrome", "seconds"}``.
    """
    started = time.monotonic()
    max_genres = _track_limit()

    deferred = scan_deferral_result()
    if deferred is not None:
        return {
            **deferred,
            "dry_run": dry_run,
            "tracks": 0,
            "with_evidence": 0,
            "changed": 0,
            "changed_tracks": [],
            "skipped_no_evidence": 0,
            "files_written": 0,
            "files_failed": 0,
            "navidrome": None,
            "seconds": round(time.monotonic() - started, 2),
        }

    # ⭐⭐ READINESS CHECK BEFORE A LONG JOB.
    #
    # Reported: the preview ran while PostgreSQL entered recovery, so it read a
    # half-available database and its results (playlist index, unresolved 997 →
    # 12) were unusable. A long pass must not START against a recovering server;
    # it waits briefly, and refuses with a clear message rather than producing a
    # result that has to be thrown away.
    if _db_is_recovering() and not _wait_for_db_recovery(60.0):
        return {
            "ok": False,
            "dry_run": dry_run,
            "error": (
                "the database is restarting — wait for it to finish and retry"
            ),
            "tracks": 0,
            "changed": 0,
            "with_evidence": 0,
            "changed_tracks": [],
            "aborted": True,
        }

    _cfg_tags, _cfg_navidrome = _resync_tag_options()
    if write_file_tags is None:
        write_file_tags = _cfg_tags
    if sync_navidrome is None:
        sync_navidrome = _cfg_navidrome
    if dry_run:
        # A preview must not touch a single file, whatever the config says.
        write_file_tags = False
        sync_navidrome = False

    rows = _load_rows(artist, album)
    if limit_tracks:
        rows = rows[: int(limit_tracks)]
    hold_review_required = _hold_review_required()

    changes: list[tuple[str, str]] = []
    changed_rows: list[dict[str, Any]] = []
    diag_rows: list[dict[str, Any]] = []
    needs_evidence: list[str] = []
    with_evidence = 0

    # ⭐ WHY A ROW WAS LEFT ALONE — counted, not guessed.
    #
    # Reported: "explain why the resync preview leaves 51k rows without
    # genre_source: are they excluded, skipped as MATCHES, or not reached?"
    # The summary only exposed ``tracks`` and ``skipped_no_evidence``, so the
    # difference between "no provider evidence" and "recomputed and identical"
    # was invisible — and those two mean very different things:
    #
    #   * ``no_evidence``    — no provider column has a value. ``genre_source``
    #                          is deliberately NOT stamped (a row with no
    #                          evidence is not "Popularr generated" output), so
    #                          these are the rows that keep a NULL source.
    #   * ``user_manual``    — a real user edit; never touched.
    #   * ``excluded_no_album`` — dropped by ``_load_rows``' album filter, so
    #                          the pass never even reached them.
    #   * ``proposed_empty`` — evidence existed but the selector produced no
    #                          final genre.
    #   * ``unchanged``      — recomputed and byte-identical to the stored
    #                          value. THIS is the only "skipped as a match", and
    #                          it is the safe, expected majority on a re-run.
    #   * ``applied`` / ``held`` — would change; applied or held for review.
    unchanged_reasons: Counter[str] = Counter()
    _rows_without_album = 0
    if not artist and not album:
        # ``_load_rows`` filters ``COALESCE(album, '') <> ''``. Count what that
        # excluded, so "not reached" is a REPORTED number rather than a silent
        # subtraction. Only meaningful for a whole-library pass.
        try:
            with db_session() as session:
                _rows_without_album = int(
                    session.execute(
                        text(
                            "SELECT COUNT(*) FROM tracks "
                            "WHERE COALESCE(album, '') = ''"
                        )
                    ).scalar()
                    or 0
                )
        except Exception as exc:
            logger.debug("Rows-without-album count failed", error=str(exc))
            _rows_without_album = 0
        unchanged_reasons["excluded_no_album"] += _rows_without_album

    total_rows = len(rows)

    def _report(done: int, files_written: int = 0, stage: str = "aggregate") -> None:
        """Publish progress. Never fatal — a callback must not abort the job.

        ``stage`` names WHICH half of the phase the counter belongs to
        (``aggregate`` / ``persist`` / ``files``). Without it the caller cannot
        tell "the walk finished" from "the file writes have not started", which
        is exactly what left the bar reading "67000/67039" while the job was
        saving rows and rewriting tags.
        """
        if on_progress is None:
            return
        try:
            on_progress(done, total_rows, files_written, stage)
        except Exception as exc:
            logger.debug("Genre resync progress callback failed", error=str(exc))

    # ⭐⭐ THE SCAN'S OWN FINAL-VALUE AUTHORITY, NOT A SECOND RECOMPUTATION.
    #
    # The stored ``genres`` is NOT "aggregate this track's sources": a track
    # with its own evidence keeps that selection, a track without one inherits
    # the ALBUM BLEND, and every track appends the affiliation markers it
    # earned. Recomputing per track here produced a different answer for most
    # rows, so a "re-evaluation" rewrote nearly every file even where nothing
    # had changed. Group by album and ask the exact function the scan's album
    # tag sync uses.
    from services.metadata.album_tag_sync_service import (
        compute_final_genres_for_album,
    )

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        group_artist = str(row.get("album_artist") or row.get("artist") or "").strip()
        group_album = str(row.get("album") or "").strip()
        if group_artist and group_album:
            groups.setdefault((group_artist, group_album), []).append(row)

    _report(0)

    from services.enrichment.genre_finalise import (
        build_studio_source_index,
        canonical_studio_source_map,
        compute_artist_genre_profile,
        is_compilation_or_playlist_album,
    )

    # ⭐ CROSS-ALBUM LOOKUPS MUST BE INDEXED, NOT SCANNED PER TRACK/ARTIST.
    #
    # Both of the loops below used to be O(tracks × artists / compilation
    # tracks): the artist profiles re-scanned ``rows`` for each artist, and
    # ``canonical_studio_source_map(row, rows=rows)`` scanned the whole library
    # for every compilation track — measured at 20k rows: 1.4 s PER CALL, i.e.
    # hours on a 70k library with a few thousand compilation tracks.
    _rows_by_artist_key: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        _artist_key = str(
            row.get("album_artist") or row.get("artist") or ""
        ).strip().casefold()
        if _artist_key:
            _rows_by_artist_key.setdefault(_artist_key, []).append(row)
    _profiles_by_artist: dict[str, dict[str, Any]] = {}
    for (_ga, _galb), _grows in groups.items():
        _key = _ga.strip().casefold()
        if _key in _profiles_by_artist:
            continue
        _profiles_by_artist[_key] = compute_artist_genre_profile(
            _rows_by_artist_key.get(_key, [])
        )
    _studio_index = build_studio_source_index(rows)

    index = 0
    for (group_artist, group_album), group_rows in groups.items():
        _profile = _profiles_by_artist.get(group_artist.strip().casefold())
        final_by_id = compute_final_genres_for_album(
            group_artist,
            group_album,
            group_rows,
            allow_external_fallback=False,
            artist_profile=_profile,
        )
        for row in group_rows:
            index += 1
            # Report every 500 tracks: one frame per track would be 70k writes
            # to the progress file for no visible benefit.
            if index % 500 == 0:
                _report(index)
            track_id = str(row.get("id") or "").strip()
            if not track_id:
                continue
            # ⭐ A GENUINE USER EDIT IS NEVER OVERWRITTEN. ``genre_source`` is the
            # only way to tell a real user choice from Popularr-generated output.
            if str(row.get("genre_source") or "").strip().casefold() == "user_manual":
                unchanged_reasons["user_manual"] += 1
                continue
            source_map = _source_map(row)
            if not source_map:
                # No provider evidence. Never keep a >3-core legacy blend just
                # because there is no replacement: canonicalise what is there,
                # mark it NEEDS_EVIDENCE, and re-evaluate when evidence arrives.
                # ⚠️ ``genre_source`` is NOT stamped here — a row with no
                # evidence was not "generated" by this pipeline, and marking it
                # so would make a never-processed row indistinguishable from a
                # deliberate output. These rows are exactly the NULL-source
                # population the report asks about.
                unchanged_reasons["no_evidence"] += 1
                existing_value = str(row.get("genres") or "").strip()
                if purge_unsupported and existing_value:
                    # Explicit purge request: a row with no provider evidence
                    # has no supported genre answer, so clear it and let it be
                    # re-evaluated when evidence arrives.
                    changes.append((track_id, "", {}))
                    changed_rows.append({
                        "track_id": track_id,
                        "title": str(row.get("title") or ""),
                        "artist": str(row.get("artist") or ""),
                        "album": str(row.get("album") or ""),
                        "file_path": str(row.get("file_path") or ""),
                        "before": existing_value,
                        "after": "",
                        "removed": ["NO_ALLOWED_EVIDENCE"],
                    })
                    needs_evidence.append(track_id)
                    continue
                if existing_value:
                    cleaned, cleaned_groups = _no_evidence_cleanup(row, existing_value)
                    if not cleaned:
                        changes.append((track_id, "", {}))
                        changed_rows.append({
                            "track_id": track_id,
                            "title": str(row.get("title") or ""),
                            "artist": str(row.get("artist") or ""),
                            "album": str(row.get("album") or ""),
                            "file_path": str(row.get("file_path") or ""),
                            "before": existing_value,
                            "after": "",
                            "removed": ["NO_ALLOWED_EVIDENCE"],
                        })
                        needs_evidence.append(track_id)
                        continue
                    if (
                        not _same_genre_value(existing_value, cleaned)
                        or _needs_source_stamp(row)
                    ):
                        changes.append((track_id, cleaned, cleaned_groups))
                        changed_rows.append({
                            "track_id": track_id,
                            "title": str(row.get("title") or ""),
                            "artist": str(row.get("artist") or ""),
                            "album": str(row.get("album") or ""),
                            "file_path": str(row.get("file_path") or ""),
                            "before": existing_value,
                            "after": cleaned,
                            "removed": ["NO_ALLOWED_EVIDENCE"],
                        })
                needs_evidence.append(track_id)
                continue
            with_evidence += 1

            # ⭐⭐⭐ EVIDENCE AUDIT ROW (dry run only).
            #
            # Reported: "confirm whether the stored evidence contains the
            # subgenre the CSV provider columns show, or whether it was cut by
            # the old by='order' clamp before storage." That question can only be
            # answered from what the pipeline ACTUALLY reads, so the preview
            # exports it: the exact source map, the classified candidates with
            # their scores, and the rejection reasons.
            if dry_run and audit_sink is not None:
                try:
                    audit_sink.append(_pipeline_audit_row(row, source_map, max_genres))
                except Exception as exc:
                    logger.debug("Genre audit row failed", error=str(exc))

            proposed_str = final_by_id.get(track_id) or ""
            if not proposed_str:
                unchanged_reasons["proposed_empty"] += 1
                continue
            try:
                from services.enrichment.genre_finalise import (
                    finalise_genres,
                    render_genre_output,
                )
                from services.enrichment.genre_pipeline import run_genre_pipeline

                _source_for_final = dict(source_map)
                _is_comp = is_compilation_or_playlist_album(
                    row, release_types=_row_release_types(row)
                )
                if _is_comp:
                    from services.enrichment.genre_finalise import _as_list as _gf_list

                    _canon = canonical_studio_source_map(
                        row, row_index=_studio_index, allow_db=False
                    )
                    for _ck, _cv in _canon.items():
                        if _ck in _source_for_final:
                            _source_for_final[_ck] = _gf_list(
                                _source_for_final[_ck]
                            ) + list(_cv)
                        else:
                            _source_for_final[_ck] = list(_cv)
                if _is_comp and _canon:
                    _canon_result = run_genre_pipeline(
                        _source_for_final,
                        max_genres=max_genres,
                        album_title=str(row.get("album") or ""),
                        track_title=str(row.get("title") or ""),
                        release_types=_row_release_types(row),
                        existing_genres=row.get("genres"),
                        row=row,
                        album_context={"album": row.get("album") or ""},
                        artist_profile=_profile,
                    )
                    _canon_selected = list(_canon_result.get("genres") or [])
                    if _canon_selected:
                        proposed_str = ", ".join(_canon_selected)
                _finalised = finalise_genres(
                    proposed_str,
                    row=row,
                    album_context={"album": row.get("album") or ""},
                    release_types=_row_release_types(row),
                    source_map=_source_for_final,
                    track_title=str(row.get("title") or ""),
                )
                proposed_str = render_genre_output(_finalised.get("genres") or [])
                proposed_groups = _finalised.get("genre_source_groups") or {}
                proposed_flags = _finalised.get("flag_updates") or {}
            except Exception:
                proposed_groups = {}
                proposed_flags = {}
            existing = row.get("genres")
            if _same_genre_value(existing, proposed_str):
                unchanged_reasons["unchanged"] += 1
                continue

            # ⭐ APPROVAL CLASS. A generic-Alternative/mood/stale-blend proposal
            # is never applied; a family change or wholesale rewrite is flagged
            # for review. Everything still carries its class in the report.
            #
            # ⭐ THE FAMILY-TRANSITION SAFEGUARD gets its evidence here: the
            # independent source groups that DIRECTLY name a genre of the new
            # family, and whether the new genres are the track's own or the
            # album-core fallback (``final_by_id`` is album-derived when the
            # track's own evidence is empty).
            try:
                from services.enrichment.genre_approval import family_corroboration

                _change_evidence = {
                    "after_groups": family_corroboration(proposed_str, source_map),
                    "album_inherited": not bool(source_map),
                }
            except Exception:
                _change_evidence = None
            approval = classify_genre_change(
                existing, proposed_str, evidence=_change_evidence
            )
            _apply = approval["class"] != AUTO_REJECT and not (
                hold_review_required and approval["class"] == REVIEW_REQUIRED
            )
            # SPEC §32: a first-scan near-tied family is ambiguous. Do not make
            # an irreversible automatic write; hold it for review.
            if _apply:
                try:
                    from services.enrichment.genre_pipeline import run_genre_pipeline

                    _ambiguity = run_genre_pipeline(
                        source_map,
                        max_genres=max_genres,
                        existing_genres=existing,
                        exact_recording=bool(
                            str(row.get("recording_mbid") or "").strip()
                        ),
                    )
                    if _ambiguity.get("blocked"):
                        _apply = False
                        approval = {
                            "class": REVIEW_REQUIRED,
                            "reasons": list(approval.get("reasons") or [])
                            + ["GENRE_AMBIGUOUS"],
                        }
                except Exception as _amb_exc:
                    logger.debug(
                        "Genre ambiguity check failed", error=str(_amb_exc)
                    )
            changed_rows.append(
                {
                    "track_id": track_id,
                    "title": str(row.get("title") or ""),
                    "artist": str(row.get("artist") or ""),
                    "album": str(row.get("album") or ""),
                    # Carried so the file-write phase does not need a DB lookup
                    # per changed track (tens of thousands of round trips on a
                    # full library, on the slowest phase of the job).
                    "file_path": str(row.get("file_path") or ""),
                    "before": str(existing or ""),
                    "after": proposed_str,
                    "approval": approval["class"],
                    "approval_reasons": approval["reasons"],
                    "applied": _apply,
                    # WHY each candidate lost its slot — the preview's
                    # explanation. ⚠️ ONLY THE PREVIEW READS THIS. Computing it
                    # re-runs the whole selector per changed track; doing that on
                    # an APPLY doubled the aggregation cost for data nothing
                    # consumed.
                    "removed": (
                        _explain(
                            source_map,
                            max_genres,
                            [g.strip() for g in proposed_str.split(",") if g.strip()],
                        )
                        if dry_run else []
                    ),
                }
            )
            if _apply:
                changes.append((track_id, proposed_str, proposed_groups, proposed_flags))
                unchanged_reasons["applied"] += 1
            else:
                unchanged_reasons["held_for_review"] += 1
            try:
                from services.popularity.rating_v2.identity import genre_input_hash

                _tokens = [g.strip() for g in proposed_str.split(",") if g.strip()]
                diag_rows.append(
                    {
                        "id": track_id,
                        "hash": genre_input_hash(
                            row, engine_version=3, config_fingerprint=""
                        ),
                        "diag": json.dumps(
                            {
                                "pipeline_version": "3",
                                "final_core_genres": _tokens[:3],
                                "final_markers": _tokens[3:],
                            },
                            sort_keys=True,
                        ),
                    }
                )
            except Exception as exc:
                logger.debug("Genre diagnostic build failed", error=str(exc))

    # The walk is DONE. Publish it explicitly: the every-500 cadence can end on
    # e.g. 67000/67039, and without this frame the last visible state stays
    # there while the save and the file writes run.
    _report(total_rows)

    pushed: dict[str, Any] = {
        "files_written": 0, "files_failed": 0, "navidrome": None,
    }
    _navidrome_sync_suppressed = False
    if not dry_run:
        # Chunked, and every chunk publishes progress: a single 70k-row UPDATE
        # (and the lock it holds) was the other long, silent stretch.
        _persist(
            changes,
            on_progress=(
                lambda done, total: _report(done, stage="persist")
            ) if on_progress else None,
        )
        _persist_genre_diagnostics(diag_rows)
        _persist_needs_evidence(needs_evidence)
        # ⭐ THE COLUMN ALONE IS NOT THE JOB. Navidrome reads the FILES, so a
        # pass that only updated the database left the library showing the old
        # genres forever ("Final Genres show this, but they haven't been pushed
        # to the tracks in Navidrome").
        # Name the file-write phase before its first read-modify-write, for the
        # same reason: file #1 can take a while on a network mount.
        applied_rows = [r for r in changed_rows if r.get("applied", True)]
        files_total = len(applied_rows)

        def _report_files(done: int, total: int) -> None:
            if on_progress is None:
                return
            try:
                on_progress(done, total, done, "files")
            except Exception as exc:
                logger.debug("Genre resync file progress callback failed", error=str(exc))

        if on_progress is not None and write_file_tags:
            _report_files(0, files_total)
        _navidrome_sync_suppressed = False
        if sync_navidrome and not dry_run:
            try:
                from services.scanning.scan_activity import scan_is_running

                if scan_is_running():
                    # The running scan/import is already the rescan authority;
                    # asking for a second one is what overloaded Navidrome.
                    sync_navidrome = False
                    _navidrome_sync_suppressed = True
                    logger.info(
                        "Genre resync: Navidrome rescan request suppressed — "
                        "a scan is already running"
                    )
            except Exception:
                pass
        pushed = _push_to_files(
            applied_rows,
            write_file_tags=bool(write_file_tags),
            sync_navidrome=bool(sync_navidrome),
            on_progress=(
                lambda done, total: _report_files(done, total)
            ) if on_progress else None,
        )

    elapsed = round(time.monotonic() - started, 2)
    logger.info(
        "Genre resync finished",
        tracks=len(rows), with_evidence=with_evidence,
        changed=len(changes), dry_run=dry_run,
        unchanged_reasons=dict(sorted(unchanged_reasons.items())),
        files_written=pushed.get("files_written"),
        files_failed=pushed.get("files_failed"),
        navidrome=pushed.get("navidrome"),
        seconds=elapsed,
    )
    return {
        "ok": True,
        "dry_run": dry_run,
        "tracks": len(rows),
        "with_evidence": with_evidence,
        # ⚠️ ``changed`` IS THE AUTO-APPLIED COUNT, NOT "WOULD CHANGE".
        #
        # Reported: the preview header said "3 of 68,625 changed" while the table
        # footer said "Showing first 100 of 172". Both were right about different
        # questions — 172 tracks WOULD change, 3 were auto-applied and the rest
        # were held for review — but the header used the wrong one, so the two
        # numbers looked like a bug. ``would_change`` is now explicit and the UI
        # reads it for the headline.
        "changed": len(changes),
        "would_change": len(changed_rows),
        "held_back": len(changed_rows) - len(changes),
        "approval_counts": dict(
            Counter(str(r.get("approval") or AUTO_APPLY) for r in changed_rows)
        ),
        "skipped_no_evidence": len(rows) - with_evidence,
        # ⭐ WHY each row was left alone, counted. The report needs the split
        # between "no provider evidence" (→ NULL genre_source, by design) and
        # "recomputed and identical" (a genuine match), plus anything the pass
        # never reached. Keys are stable so the UI/report can rely on them.
        "unchanged_reasons": dict(sorted(unchanged_reasons.items())),
        "changed_tracks": changed_rows,
        # What actually reached the library, not just the database.
        "files_written": int(pushed.get("files_written") or 0),
        "files_failed": int(pushed.get("files_failed") or 0),
        "navidrome_rescan": pushed.get("navidrome"),
        "navidrome_scan_suppressed": _navidrome_sync_suppressed,
        "seconds": elapsed,
    }


def _pipeline_audit_row(
    row: dict[str, Any],
    source_map: dict[str, Any],
    max_genres: int,
) -> dict[str, Any]:
    """What the pipeline read for one track, and what it did with it.

    Answers the audit question directly: is a subgenre absent because the
    PROVIDER never stored it, or because aggregation dropped it? Only a dry run
    builds these — it runs the same selector the resync uses, so the candidates
    and rejection reasons are the real ones.
    """
    from services.enrichment.genre_pipeline import run_genre_pipeline

    result = run_genre_pipeline(
        source_map,
        album_title=str(row.get("album") or ""),
        track_title=str(row.get("title") or ""),
        existing_genres=row.get("genres"),
        max_genres=max_genres,
    )
    candidates = []
    for entry in result.get("candidates") or []:
        candidates.append({
            "genre_id": entry.get("candidate_genre_id") or entry.get("id"),
            "display": entry.get("display") or entry.get("genre_display"),
            "score": entry.get("score"),
            "selected": bool(
                entry.get("selected")
                or (
                    entry.get("candidate_genre_id")
                    and entry.get("candidate_genre_id") in set(result.get("genres") or [])
                )
            ),
            "specificity": entry.get("candidate_specificity") or entry.get("specificity"),
            "sources": sorted(entry.get("sources") or []),
            "entities": sorted(entry.get("entities") or []),
            "rejection_reason": entry.get("rejection_reason"),
        })
    return {
        "track_id": str(row.get("id") or ""),
        "artist": row.get("artist"),
        "album": row.get("album"),
        "title": row.get("title"),
        "stored_genres": str(row.get("genres") or ""),
        "stored_genre_source": row.get("genre_source"),
        "stored_genre_pipeline_version": row.get("genre_pipeline_version"),
        # The evidence the pipeline ACTUALLY reads (provider columns, not the
        # stored final value).
        "evidence": {key: value for key, value in (source_map or {}).items()},
        "provider_columns_present": sorted(
            key for key, value in (source_map or {}).items() if value
        ),
        "candidates": candidates,
        "selected": list(result.get("genres") or []),
        "markers": list(result.get("markers") or []),
        "removed": list(result.get("removed") or []),
        "pipeline_version": result.get("pipeline_version"),
        "input_hash": result.get("input_hash"),
    }


def preview_genres(
    *,
    artist: str | None = None,
    album: str | None = None,
    limit_tracks: int | None = None,
    with_evidence_audit: bool = False,
) -> dict[str, Any]:
    """Convenience wrapper: a dry run that writes nothing.

    ``with_evidence_audit`` additionally returns ``evidence_audit``: one row per
    track carrying the provider evidence the pipeline READ, every classified
    candidate with its score, and why each was rejected.
    """
    audit: list | None = [] if with_evidence_audit else None
    result = resync_genres(
        artist=artist,
        album=album,
        limit_tracks=limit_tracks,
        dry_run=True,
        audit_sink=audit,
    )
    if with_evidence_audit:
        result["evidence_audit"] = audit or []
    return result
