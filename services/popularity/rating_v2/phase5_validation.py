"""Phase 5 migration snapshot, dry-run export and validation reports.

This module MEASURES the built implementation. It does not tune any threshold.
"""

from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import bindparam, text

from db.engine import db_session
from services.popularity.rating_v2.engine import (
    RatingV2Result,
    album_key,
    five_star_slots,
    rate_library,
    single_exception_limit,
    upper_tier_max,
)
from services.popularity.rating_v2.service import load_rating_v2_rows

SNAPSHOT_RUNS = "rating_migration_runs"
SNAPSHOT_ROWS = "rating_migration_snapshots"

_PRESERVE_SOURCES = {
    "PRESERVED_NO_DATA": "PRESERVED_NO_DATA",
    "PRESERVED_LOW_COVERAGE": "PRESERVED_LOW_COVERAGE",
    "PRESERVED_COLLISION": "PRESERVED_COLLISION",
    "CANONICAL_INHERITED": "CANONICAL_INHERITED",
}
_USER_OVERRIDE_SOURCES = {
    "user_manual_override", "override_manual", "migration_preserve",
}


def _ensure_tables() -> None:
    with db_session() as session:
        session.execute(text(
            f"CREATE TABLE IF NOT EXISTS {SNAPSHOT_RUNS} ("
            " run_id TEXT PRIMARY KEY, scope TEXT, created_at TIMESTAMP,"
            " status TEXT, notes TEXT)"
        ))
        session.execute(text(
            f"CREATE TABLE IF NOT EXISTS {SNAPSHOT_ROWS} ("
            " id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, track_id TEXT NOT NULL,"
            " previous_stars INTEGER, previous_rating_source TEXT,"
            " previous_rating_engine_version INTEGER, previous_rating_updated_at TEXT,"
            " previous_rating_migration_id TEXT, previous_genres TEXT,"
            " previous_genre_source TEXT, previous_playlists_included_in TEXT,"
            " previous_file_tag_json TEXT, created_at TIMESTAMP,"
            " UNIQUE (run_id, track_id))"
        ))
        session.commit()


def _track_state(run_id: str, scope_clause: str = "") -> list[dict[str, Any]]:
    sql = (
        "SELECT id, stars, rating_source, rating_engine_version,"
        " rating_updated_at, rating_migration_id, genres, genre_source, file_path"
        f" FROM tracks {scope_clause} ORDER BY id"
    )
    with db_session() as session:
        rows = session.execute(text(sql)).fetchall() or []
    states = [dict(row._mapping) for row in rows]
    ids = [str(row["id"]) for row in states]
    playlist_map: dict[str, list[str]] = defaultdict(list)
    if ids:
        try:
            with db_session() as session:
                entries = session.execute(
                    text(
                        "SELECT pe.track_id, p.name FROM playlist_entries pe"
                        " JOIN playlists p ON p.playlist_id = pe.playlist_id"
                        " WHERE pe.track_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": ids},
                ).fetchall() or []
            for track_id, name in entries:
                playlist_map[str(track_id)].append(str(name))
        except Exception:
            playlist_map = {}
    for state in states:
        state["playlists"] = sorted(set(playlist_map.get(str(state["id"]), [])))
    return states


def create_snapshot(
    run_id: str | None = None,
    *,
    scope: dict[str, Any] | None = None,
    read_file_tags: bool = True,
) -> dict[str, Any]:
    """Capture rollback state BEFORE any migration write. Never overwrites a run."""
    _ensure_tables()
    run_id = run_id or f"phase5-{datetime.now().strftime('%Y%m%d%H%M%S')}"
    with db_session() as session:
        if session.execute(
            text(f"SELECT 1 FROM {SNAPSHOT_RUNS} WHERE run_id = :run"),
            {"run": run_id},
        ).fetchone():
            raise ValueError(f"migration run {run_id!r} already has a snapshot")
        clause, params = "", {}
        if scope and scope.get("artist"):
            clause, params["artist"] = "WHERE album_artist = :artist", scope["artist"]
        states = _track_state(run_id, clause)
        session.execute(
            text(
                f"INSERT INTO {SNAPSHOT_RUNS} (run_id, scope, created_at, status, notes)"
                " VALUES (:run, :scope, :now, 'captured', :notes)"
            ),
            {
                "run": run_id,
                "scope": json.dumps(scope or {}),
                "now": datetime.now(),
                "notes": f"{len(states)} tracks",
            },
        )
        payload = []
        for state in states:
            actual: dict[str, Any] = {}
            if read_file_tags and state.get("file_path"):
                try:
                    from services.metadata.album_tag_sync_service import (
                        _read_file_values,
                    )

                    actual = _read_file_values(str(state["file_path"]))
                except Exception:
                    actual = {}
            file_tag = {
                "file_path": state.get("file_path"),
                "db_stars": state.get("stars"),
                "db_genres": state.get("genres"),
                "file_rating": actual.get("rating"),
                "file_genres": actual.get("genres"),
                "rating_source": state.get("rating_source"),
            }
            payload.append({
                "run": run_id,
                "track": str(state["id"]),
                "stars": state.get("stars"),
                "source": state.get("rating_source"),
                "engine": state.get("rating_engine_version"),
                "updated": str(state.get("rating_updated_at") or ""),
                "migration": state.get("rating_migration_id"),
                "genres": str(state.get("genres") or ""),
                "genre_source": state.get("genre_source"),
                "playlists": json.dumps(state.get("playlists") or []),
                "file_tag": json.dumps(file_tag),
                "now": datetime.now(),
            })
        if payload:
            session.execute(
                text(
                    f"INSERT INTO {SNAPSHOT_ROWS} (run_id, track_id, previous_stars,"
                    " previous_rating_source, previous_rating_engine_version,"
                    " previous_rating_updated_at, previous_rating_migration_id,"
                    " previous_genres, previous_genre_source,"
                    " previous_playlists_included_in, previous_file_tag_json, created_at)"
                    " VALUES (:run, :track, :stars, :source, :engine, :updated,"
                    " :migration, :genres, :genre_source, :playlists, :file_tag, :now)"
                ),
                payload,
            )
        session.commit()
    return {"run_id": run_id, "tracks": len(states)}


def rollback(
    run_id: str,
    *,
    restore_files: bool = True,
    restore_navidrome: bool = True,
    rebuild_playlists: bool = True,
) -> dict[str, Any]:
    """Restore every cutover surface, not just the database.

    Order: DB first, then file rating/genre tags, Navidrome stars, generated
    playlists, and finally the reverse playlist index.
    """
    with db_session() as session:
        rows = session.execute(
            text(f"SELECT * FROM {SNAPSHOT_ROWS} WHERE run_id = :run"),
            {"run": run_id},
        ).fetchall() or []
        restored = 0
        file_ok = file_fail = nav_ok = nav_fail = 0
        playlist_names: set[str] = set()
        for row in rows:
            data = dict(row._mapping)
            session.execute(
                text(
                    "UPDATE tracks SET stars = :stars, rating_source = :source,"
                    " rating_engine_version = :engine, rating_updated_at = :updated,"
                    " rating_migration_id = :migration, genres = :genres,"
                    " genre_source = :genre_source, previous_stars = NULL"
                    " WHERE id = :id"
                ),
                {
                    "stars": data.get("previous_stars"),
                    "source": data.get("previous_rating_source"),
                    "engine": data.get("previous_rating_engine_version"),
                    "updated": data.get("previous_rating_updated_at") or None,
                    "migration": data.get("previous_rating_migration_id"),
                    "genres": data.get("previous_genres"),
                    "genre_source": data.get("previous_genre_source"),
                    "id": data.get("track_id"),
                },
            )
            restored += 1
            try:
                playlists = json.loads(
                    data.get("previous_playlists_included_in") or "[]"
                )
            except (TypeError, ValueError):
                playlists = []
            playlist_names.update(str(name) for name in playlists if str(name))
        session.commit()

    # File tags: rating and genre values returned to their captured DB state.
    if restore_files:
        for row in rows:
            data = dict(row._mapping)
            try:
                file_tag = json.loads(data.get("previous_file_tag_json") or "{}")
            except (TypeError, ValueError):
                file_tag = {}
            path = str(file_tag.get("file_path") or "")
            if not path:
                continue
            try:
                from services.metadata.tag_file_service import (
                    write_rating_to_file,
                    write_tags_to_file,
                )
                from services.metadata.file_write_policy import filter_library_file_tags

                ok = True
                if data.get("previous_stars") is not None:
                    ok = write_rating_to_file(path, int(data["previous_stars"])) and ok
                if data.get("previous_genres"):
                    _genre_tags = filter_library_file_tags(
                        {"genres": data["previous_genres"]}
                    )
                    if _genre_tags:
                        ok = write_tags_to_file(path, _genre_tags) and ok
                if ok:
                    file_ok += 1
                else:
                    file_fail += 1
            except Exception:
                file_fail += 1

    # Navidrome rating state follows the restored DB stars.
    if restore_navidrome:
        try:
            from services.navidrome.rating_sync_service import (
                sync_track_rating_to_navidrome,
            )

            for row in rows:
                data = dict(row._mapping)
                if data.get("previous_stars") is None:
                    continue
                try:
                    if sync_track_rating_to_navidrome(
                        str(data.get("track_id")), int(data["previous_stars"])
                    ):
                        nav_ok += 1
                    else:
                        nav_fail += 1
                except Exception:
                    nav_fail += 1
        except Exception:
            nav_fail = len(rows)

    # Generated playlists are rebuilt from the restored committed state, then
    # the reverse index is rebuilt from verified actual membership.
    playlists_ok = playlists_fail = 0
    index: dict[str, Any] = {}
    if rebuild_playlists and playlist_names:
        try:
            from services.popularity.stages.finalise_stage import (
                regenerate_managed_playlist,
                refresh_playlist_index,
            )

            for name in sorted(playlist_names):
                try:
                    result = regenerate_managed_playlist(name) or {}
                    if result.get("ok"):
                        playlists_ok += 1
                    else:
                        playlists_fail += 1
                except Exception:
                    playlists_fail += 1
            index = refresh_playlist_index() or {}
        except Exception:
            playlists_fail = len(playlist_names)

    with db_session() as session:
        session.execute(
            text(f"UPDATE {SNAPSHOT_RUNS} SET status = 'rolled_back' WHERE run_id = :run"),
            {"run": run_id},
        )
        session.commit()
    return {
        "restored": restored,
        "files_restored": file_ok,
        "files_failed": file_fail,
        "navidrome_restored": nav_ok,
        "navidrome_failed": nav_fail,
        "playlists_rebuilt": playlists_ok,
        "playlists_failed": playlists_fail,
        "playlists_included_in": index,
    }


def classify_provenance(source: Any, rating_mode: Any = None) -> str:
    value = str(source or "").strip()
    lower = value.casefold()
    if lower == "user":
        return "user"
    if value in _PRESERVE_SOURCES:
        return value
    if str(rating_mode or "").upper() == "CANONICAL_INHERITANCE":
        return "CANONICAL_INHERITED"
    if lower == "popularr_v2":
        return "POPULARR_V2"
    return "LEGACY_POPULARR_V1"


def migrate_provenance(run_id: str | None = None) -> dict[str, Any]:
    """Classify legacy provenance. Never creates USER_MANUAL_OVERRIDE."""
    with db_session() as session:
        rows = session.execute(text(
            "SELECT id, rating_source, rating_mode, rating_manual FROM tracks"
        )).fetchall() or []
        counts: Counter[str] = Counter()
        changes: list[tuple[str, str]] = []
        for row in rows:
            data = dict(row._mapping)
            new_source = classify_provenance(
                data.get("rating_source"), data.get("rating_mode")
            )
            counts[new_source] += 1
            if str(data.get("rating_source") or "") != new_source:
                changes.append((new_source, str(data["id"])))
        for source, track_id in changes:
            session.execute(
                text(
                    "UPDATE tracks SET rating_source = :source,"
                    " rating_migration_id = COALESCE(rating_migration_id, :run)"
                    " WHERE id = :id"
                ),
                {"source": source, "run": run_id or "phase5-provenance", "id": track_id},
            )
        session.commit()
    return {
        "counts": dict(counts),
        "changed": len(changes),
        "user_manual_override": counts.get("USER_MANUAL_OVERRIDE", 0),
    }


_CSV_FIELDS = [
    "track_id", "artist", "album_artist", "album", "title",
    "canonical_song_id", "recording_id", "version_class", "rating_mode",
    "current_stars", "current_rating_source", "current_genres",
    "v2_stars", "delta", "rating_confidence", "final_reason", "demotion_reason",
    "five_star_route", "catalogue_identity", "catalogue_size",
    "measured_catalogue_percentile", "shrunk_catalogue_percentile",
    "album_percentile", "album_coverage_ok", "album_tier", "adjusted_score",
    "single_class", "single_identity_confidence", "single_campaign_confidence",
    "single_timing_class", "single_evidence_sources", "single_release_date",
    "single_date_precision",
    "lb_listens", "lb_users", "lb_sample_confidence", "age_signal",
    "age_cohort_id", "age_cohort_version", "diagnostic_codes",
    "rating_input_hash", "automatic_apply_permitted", "preserve_or_review_reason",
    "first_v2_observation", "identity_correction", "single_class_upgrade",
    "collision_resolution", "lb_refresh_percentage",
    "canonical_match_status", "canonical_match_confidence", "fallback_reason",
    "cap_exception_consumed", "five_star_route_independent",
    "deep_cut_displacement",
]


def _apply_decision(result: RatingV2Result, delta: int) -> tuple[bool, str]:
    confidence = float(result.rating_confidence or 0.0)
    if delta == 0:
        return True, ""
    if abs(delta) >= 2 and confidence < 0.80:
        return False, "MATERIAL_DELTA_LOW_CONFIDENCE"
    if abs(delta) <= 1 and confidence < 0.60:
        return False, "LOW_CONFIDENCE"
    if result.preserved:
        return False, result.diagnostic or "PRESERVED"
    return True, ""


def export_dry_run(
    csv_path: str | Path,
    *,
    run_id: str | None = None,
    artist: str | None = None,
    album: str | None = None,
) -> dict[str, Any]:
    """Calculate the whole scope and write one CSV row per track. No writes."""
    rows = load_rating_v2_rows(artist=artist, album=album)
    results = rate_library(rows)
    path = Path(csv_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deltas: Counter[int] = Counter()
    material: list[dict[str, Any]] = []
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=_CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            track_id = str(row.get("id") or "")
            result = results.get(track_id)
            if result is None:
                continue
            current = int(row.get("stars") or 0)
            delta = int(result.stars) - current
            deltas[delta] += 1
            permitted, review = _apply_decision(result, delta)
            tokens = set(result.tokens or [])
            legacy_single = str(row.get("single_confidence") or "low").casefold()
            current_single = str(result.single_confidence_class or "").casefold()
            single_upgrade = bool(
                legacy_single not in {"high", "confirmed"}
                and current_single in {"high", "confirmed_album_cycle"}
            )
            old_canonical = str(row.get("canonical_song_id") or "")
            new_canonical = str(result.canonical_song_id or "")
            identity_correction = bool(
                old_canonical and new_canonical and old_canonical != new_canonical
            )
            route = str(result.five_star_route or "")
            five_independent = bool(
                route and route not in {
                    "BASE_5", "CATALOGUE_STANDOUT_ONLY", "MEDIUM_SINGLE",
                }
                and "CATALOGUE_STANDOUT_ONLY" not in tokens
            )
            compilation_fallback = "SINGLE_ARTIST_COMPILATION" in result.reason
            canonical_status = (
                "UNMATCHED_FALLBACK" if compilation_fallback
                and "CANONICAL" not in result.reason
                else "MATCHED_OR_NOT_APPLICABLE"
            )
            output = {
                "track_id": track_id,
                "artist": row.get("artist"),
                "album_artist": row.get("album_artist"),
                "album": row.get("album"),
                "title": row.get("title"),
                "canonical_song_id": result.canonical_song_id or row.get("canonical_song_id"),
                "recording_id": result.recording_id or row.get("recording_id"),
                "version_class": result.version_class or row.get("version_class"),
                "rating_mode": result.rating_mode,
                "current_stars": current,
                "current_rating_source": (
                    row.get("rating_source")
                    or ("POPULARR_V2" if int(row.get("rating_engine_version") or 0) == 2
                        else "LEGACY_POPULARR_V1")
                ),
                "current_genres": row.get("genres"),
                "v2_stars": result.stars,
                "delta": delta,
                "rating_confidence": result.rating_confidence,
                "final_reason": result.reason,
                "demotion_reason": result.demotion_reason,
                "five_star_route": result.five_star_route,
                "catalogue_identity": result.catalogue_identity,
                "catalogue_size": result.catalogue_size,
                "measured_catalogue_percentile": result.catalogue_percentile,
                "shrunk_catalogue_percentile": result.shrunk_catalogue_percentile,
                "album_percentile": result.album_percentile,
                "album_coverage_ok": result.coverage_ok,
                "album_tier": result.album_tier,
                "adjusted_score": result.adjusted_score,
                "single_class": result.single_confidence_class,
                "single_identity_confidence": result.single_identity_confidence,
                "single_campaign_confidence": result.single_campaign_confidence,
                "single_timing_class": result.single_timing_class,
                "single_evidence_sources": row.get("single_sources"),
                "single_release_date": result.single_release_date,
                "single_date_precision": result.single_date_precision,
                "lb_listens": row.get("listenbrainz_listens"),
                "lb_users": row.get("listenbrainz_users"),
                "lb_sample_confidence": result.lb_sample_confidence,
                "age_signal": result.age_adjusted_signal,
                "age_cohort_id": result.age_cohort_id,
                "age_cohort_version": result.age_cohort_version,
                "diagnostic_codes": "|".join(result.tokens),
                "rating_input_hash": result.rating_input_hash,
                "automatic_apply_permitted": "yes" if permitted else "no",
                "preserve_or_review_reason": review,
                "first_v2_observation": (
                    "yes" if int(row.get("rating_engine_version") or 0) != 2
                    or not row.get("rating_input_hash") else "no"
                ),
                "identity_correction": "yes" if identity_correction else "no",
                "single_class_upgrade": "yes" if single_upgrade else "no",
                "collision_resolution": (
                    "yes" if result.version_collision else "no"
                ),
                "lb_refresh_percentage": "",
                "canonical_match_status": canonical_status,
                "canonical_match_confidence": "",
                "fallback_reason": (
                    "|".join(result.tokens)
                    if compilation_fallback else ""
                ),
                "cap_exception_consumed": (
                    "yes" if result.single_exception else "no"
                ),
                "five_star_route_independent": (
                    "yes" if five_independent else "no"
                ),
                "deep_cut_displacement": (
                    "yes" if "DEEP_CUT_DISPLACEMENT" in tokens else "no"
                ),
            }
            writer.writerow(output)
            if abs(delta) >= 2:
                material.append(output)
    return {
        "run_id": run_id or "",
        "tracks": len(rows),
        "deltas": {str(k): v for k, v in sorted(deltas.items())},
        "material_deltas": material,
        "csv_path": str(path),
    }


def validate_generated_playlists() -> dict[str, Any]:
    """Committed-star invariants for Essential/Top Tracks membership."""
    with db_session() as session:
        rows = session.execute(text(
            "SELECT p.name, pe.track_id, COALESCE(t.stars, t.star_rating, 0) AS stars,"
            " t.canonical_song_id FROM playlist_entries pe"
            " JOIN playlists p ON p.playlist_id = pe.playlist_id"
            " LEFT JOIN tracks t ON t.id = pe.track_id"
            " WHERE p.name LIKE '%Essential Collection%'"
            " OR p.name LIKE '% - Top Tracks'"
        )).fetchall() or []
    below = []
    duplicate = defaultdict(list)
    for name, track_id, stars, canonical in rows:
        if int(stars or 0) < 4:
            below.append({"playlist": name, "track_id": track_id, "stars": stars})
        if canonical:
            duplicate[(str(name), str(canonical))].append(str(track_id))
    duplicates = [
        {"playlist": name, "canonical_song_id": canonical, "track_ids": ids}
        for (name, canonical), ids in duplicate.items() if len(ids) > 1
    ]
    return {
        "members_checked": len(rows),
        "below_4star": below,
        "duplicate_canonical": duplicates,
        "hard_violations": len(below) + len(duplicates),
    }


_MARKER_TOKENS = {
    "soundtrack", "comedy", "christmas", "holiday", "cover", "live",
    "acoustic", "remix", "instrumental",
}
_ALLOWED_MARKER_GENRES = {"comedy rock", "film score"}


def _genre_tokens(value: Any) -> set[str]:
    if isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        raw = str(value or "").strip()
        try:
            parsed = json.loads(raw)
            items = [str(item) for item in parsed] if isinstance(parsed, list) else [raw]
        except (TypeError, ValueError):
            items = [raw]
    tokens: set[str] = set()
    for item in items:
        for token in str(item).replace(";", ",").replace("|", ",").split(","):
            cleaned = token.strip().strip('[]"').casefold()
            if cleaned:
                tokens.add(cleaned)
    return tokens


def validate_playlist_invariants() -> dict[str, Any]:
    """SPEC Phase 4/4B hard invariants over generated playlist membership."""
    from services.playlists.playlist_integration import select_top_tracks
    from services.enrichment.genre_aggregation_service import (
        playlist_membership_genres,
        playlist_pool_genres,
    )
    from services.popularity.stages.finalise_stage import (
        _cap_artist_key,
        _essential_percentile,
        _essential_reach,
        _pool_genre_key,
        _row_artist_is_excluded,
        _track_is_playlist_eligible,
    )

    try:
        from helpers.config_helpers import (
            get_excluded_playlist_artists,
            get_playlists_config,
        )

        cfg = get_playlists_config() or {}
        excluded_artists = get_excluded_playlist_artists()
    except Exception:
        cfg = {}
        excluded_artists = set()
    cap = int(cfg.get("genre_playlists_max_per_artist") or 0)

    with db_session() as session:
        rows = session.execute(text(
            "SELECT p.name, pe.track_id, COALESCE(t.stars, t.star_rating, 0) AS stars,"
            " t.genres, t.artist, t.album_artist, t.title,"
            " COALESCE(t.is_live, 0) AS is_live,"
            " COALESCE(t.exclude_from_stats, FALSE) AS exclude_from_stats,"
            " t.final_score, t.lastfm_listeners, t.listenbrainz_listens,"
            " t.single_confidence, t.release_year, t.year, t.version_class,"
            " t.canonical_song_id"
            " FROM playlist_entries pe"
            " JOIN playlists p ON p.playlist_id = pe.playlist_id"
            " LEFT JOIN tracks t ON t.id = pe.track_id"
            " WHERE p.name LIKE '%Essential Collection%'"
            " OR p.name LIKE '% - Top Tracks'"
            " ORDER BY p.name, pe.position"
        )).fetchall() or []
        candidates = session.execute(text(
            "SELECT id, COALESCE(stars, star_rating, 0) AS stars, genres,"
            " artist, album_artist, title, COALESCE(is_live, 0) AS is_live,"
            " COALESCE(exclude_from_stats, FALSE) AS exclude_from_stats,"
            " final_score, lastfm_listeners, listenbrainz_listens,"
            " single_confidence, release_year, year, version_class,"
            " canonical_song_id"
            " FROM tracks WHERE COALESCE(stars, star_rating, 0) >= 4"
        )).fetchall() or []

    def _row_dict(record: Any) -> dict[str, Any]:
        values = {
            "id": str(record[0] or ""),
            "stars": int(record[1] or 0),
            "genres": record[2] or "",
            "artist": record[3] or "",
            "album_artist": record[4] or "",
            "title": record[5] or "",
            "is_live": bool(record[6]),
            "exclude_from_stats": bool(record[7]),
            "final_score": record[8],
            "lastfm_listeners": record[9],
            "listenbrainz_listens": record[10],
            "single_confidence": record[11] or "",
            "release_year": record[12],
            "year": record[13],
            "version_class": record[14] or "",
            "canonical_song_id": record[15] or "",
        }
        values["raw_final_score"] = values["final_score"]
        return values

    by_playlist: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        name, track_id = row[0], row[1]
        if track_id is None:
            by_playlist[str(name)].append({
                "id": "", "stars": int(row[2] or 0), "canonical_song_id": None,
                "genres": "", "artist": "", "album_artist": "",
            })
            continue
        values = _row_dict((track_id, *row[2:]))
        by_playlist[str(name)].append(values)
    candidate_rows = [_row_dict(record) for record in candidates]

    def _candidate_eligible(row: dict[str, Any]) -> bool:
        if excluded_artists and _row_artist_is_excluded(row, excluded_artists):
            return False
        try:
            return bool(_track_is_playlist_eligible(row))
        except Exception:
            return True

    def _credit_matches(value: Any, artist_scope: str) -> bool:
        raw = str(value or "").strip()
        if not raw:
            return False
        if raw.casefold() == artist_scope:
            return True
        try:
            from helpers.normalization_service import strip_guest_credit

            return strip_guest_credit(raw).strip().casefold() == artist_scope
        except Exception:
            return False

    below, duplicates, cap_violations, marker_leaks, lower_star = [], [], [], [], []
    for name, members in by_playlist.items():
        for member in members:
            if member["stars"] < 4:
                below.append({**member, "playlist": name})
        seen: dict[str, list[str]] = defaultdict(list)
        artist_counts: Counter[str] = Counter()
        for member in members:
            artist_counts[_cap_artist_key(member)] += 1
            if member["canonical_song_id"]:
                seen[str(member["canonical_song_id"])].append(member["id"])
            genre_tokens = _genre_tokens(member["genres"])
            is_decade = bool(re.match(r"^\d{4}s(?: -|$)", name))
            is_seasonal = "christmas" in name.casefold() or "holiday" in name.casefold()
            # Performance markers are extras on the FINAL genres value. They
            # are leakage only when they are the track's ONLY genre (no
            # musical pool genre remains), not when a Rock track also carries
            # "Cover"/"Live". Seasonal lists legitimately hold holiday-only
            # tracks, and Soundtrack/Comedy remain poolable genres.
            core_genres = playlist_pool_genres(member["genres"])
            leaked = set() if (is_decade or is_seasonal) else (
                (genre_tokens & _MARKER_TOKENS) - _ALLOWED_MARKER_GENRES
            )
            if leaked and not core_genres:
                marker_leaks.append({
                    "playlist": name, "track_id": member["id"],
                    "markers": sorted(leaked),
                })
        duplicates.extend(
            {"playlist": name, "canonical_song_id": canonical, "track_ids": ids}
            for canonical, ids in seen.items() if len(ids) > 1
        )
        if cap > 0 and name.endswith(" - Top Tracks"):
            cap_violations.extend(
                {"playlist": name, "artist": artist, "count": count, "cap": cap}
                for artist, count in artist_counts.items() if count > cap
            )
        # Higher-star-first: simulate the builder's relevant pool.
        member_ids = {member["id"] for member in members}
        if any(member["stars"] == 4 for member in members):
            is_top_tracks = name.endswith(" - Top Tracks")
            if is_top_tracks:
                scope_name = name[: -len(" - Top Tracks")]
                scope = scope_name.casefold()
                scope_key = _pool_genre_key(scope_name)
                scoped = []
                for candidate in candidate_rows:
                    if not _candidate_eligible(candidate):
                        continue
                    membership_keys = {
                        _pool_genre_key(g) for g in playlist_membership_genres(
                            candidate["genres"]
                        )
                    }
                    if scope_key and scope_key in membership_keys:
                        scoped.append(candidate)
                floor = _essential_percentile(
                    [_essential_reach(row) for row in scoped if _essential_reach(row) > 0],
                    0.50,
                )
                if floor is not None:
                    scoped = [
                        row for row in scoped
                        if _essential_reach(row) >= floor
                    ]
                pool = list(members) + [
                    candidate for candidate in scoped
                    if candidate["id"] not in member_ids
                ]
                selected = select_top_tracks(
                    pool,
                    max_tracks=len(members),
                    max_per_artist=cap or None,
                )
            else:
                artist_scope = name[: -len(" - Essential Collection")].strip().casefold()
                scoped = []
                for candidate in candidate_rows:
                    if not _candidate_eligible(candidate):
                        continue
                    if not (
                        _credit_matches(candidate["album_artist"], artist_scope)
                        or _credit_matches(candidate["artist"], artist_scope)
                    ):
                        continue
                    scoped.append(candidate)
                threshold = _essential_percentile(
                    [
                        _essential_reach(row) for row in scoped
                        if _credit_matches(
                            row.get("album_artist") or row.get("artist"),
                            artist_scope,
                        )
                    ],
                    0.80,
                )
                if threshold is not None:
                    scoped = [
                        row for row in scoped
                        if str(row.get("single_confidence") or "").strip().casefold()
                        in ("high", "user")
                        or (_essential_reach(row) or 0.0) >= threshold
                    ]
                pool = list(members) + [
                    candidate for candidate in scoped
                    if candidate["id"] not in member_ids
                ]
                # Essential Collections are one-artist best-ofs: no artist cap.
                selected = select_top_tracks(
                    pool,
                    max_tracks=len(members),
                    max_per_artist=None,
                )
            omitted_five = [
                row for row in selected["selected"]
                if row["stars"] == 5 and row["id"] not in member_ids
            ]
            if omitted_five:
                lower_star.append({
                    "playlist": name,
                    "selected_4star_ids": [
                        member["id"] for member in members if member["stars"] == 4
                    ],
                    "eligible_5star_ids": [row["id"] for row in omitted_five],
                })
    return {
        "below_4star": below,
        "duplicate_canonical": duplicates,
        "artist_cap_violations": cap_violations,
        "core_genre_marker_leakage": marker_leaks,
        "lower_star_selected_while_eligible_higher_star_available": lower_star,
        "hard_violations": (
            len(below) + len(duplicates) + len(cap_violations) + len(marker_leaks)
            + len(lower_star)
        ),
    }


def validate_genre_provenance() -> dict[str, Any]:
    with db_session() as session:
        rows = session.execute(text(
            "SELECT COALESCE(NULLIF(genre_source, ''), 'unknown') AS source,"
            " COALESCE(NULLIF(genre_pipeline_version, ''), 'unknown') AS version,"
            " COUNT(*) FROM tracks GROUP BY 1, 2 ORDER BY 1, 2"
        )).fetchall() or []
        over_three = session.execute(text(
            "SELECT COUNT(*) FROM tracks WHERE genres IS NOT NULL AND genres <> ''"
        )).scalar() or 0
        try:
            status_rows = session.execute(text(
                "SELECT COALESCE(NULLIF(genre_status, ''), 'MATCHES') AS status,"
                " COUNT(*) FROM tracks GROUP BY 1"
            )).fetchall() or []
        except Exception:
            status_rows = []
    by_source: dict[str, int] = defaultdict(int)
    by_version: dict[str, int] = defaultdict(int)
    by_unchanged: dict[str, int] = defaultdict(int)
    for status, count in status_rows:
        by_unchanged[str(status)] += int(count)
    for source, version, count in rows:
        by_source[str(source)] += int(count)
        by_version[str(version)] += int(count)
    return {
        "counts": dict(by_source),
        "by_source": dict(by_source),
        "by_pipeline_version": dict(by_version),
        "unchanged_reasons": {
            "MATCHES": by_unchanged.get("MATCHES", 0),
            "NO_ALLOWED_EVIDENCE": by_unchanged.get("NEEDS_EVIDENCE", 0),
            "USER_MANUAL": by_source.get("user_manual", 0),
        },
        "manual_user": by_source.get("user_manual", 0)
        or by_source.get("manual_user", 0),
        "original_file": by_source.get("original_file", 0),
        "popularr_generated": by_source.get("popularr_generated", 0),
        "legacy_unknown": by_source.get("unknown", 0),
        # Approximation: the report already carries computed core/marker split;
        # this count exists so an export can flag rows still holding blends.
        "rows_with_genres_present": int(over_three),
        "populated": sum(by_source.values()),
    }


def backfill_rating_provenance() -> dict[str, int]:
    """Write explicit provenance for blank rating_source rows.

    This is the real DB backfill; run it before applying ratings.
    """
    with db_session() as session:
        v2 = session.execute(text(
            "UPDATE tracks SET rating_source = 'POPULARR_V2'"
            " WHERE COALESCE(rating_source, '') = ''"
            " AND COALESCE(rating_engine_version, 0) = 2"
        )).rowcount or 0
        legacy = session.execute(text(
            "UPDATE tracks SET rating_source = 'LEGACY_POPULARR_V1'"
            " WHERE COALESCE(rating_source, '') = ''"
        )).rowcount or 0
        session.commit()
    return {"popularr_v2": int(v2), "legacy_popularr_v1": int(legacy)}


def reclassify_inferred_manual_genres(run_id: str | None = None) -> dict[str, Any]:
    """Treat user_manual with no recorded manual_genres as legacy/inferred."""
    with db_session() as session:
        rows = session.execute(text(
            "SELECT id, manual_genres FROM tracks"
            " WHERE LOWER(COALESCE(genre_source, '')) = 'user_manual'"
        )).fetchall() or []
        inferred = [
            str(r[0]) for r in rows
            if not str(r[1] or "").strip() or str(r[1] or "").strip() in {"[]", "null"}
        ]
        for track_id in inferred:
            session.execute(
                text(
                    "UPDATE tracks SET genre_source = 'original_file',"
                    " genre_pipeline_version = COALESCE(genre_pipeline_version,"
                    " 'legacy_pre_pipeline') WHERE id = :id"
                ),
                {"id": track_id},
            )
        session.commit()
    return {
        "manual_user_seen": len(rows),
        "inferred_reclassified": len(inferred),
        "run_id": run_id or "phase5-genre-provenance",
    }


def rating_distribution(
    rows: Iterable[dict[str, Any]],
    results: dict[str, RatingV2Result],
) -> dict[str, Any]:
    rows = list(rows)
    current = Counter(int(row.get("stars") or 0) for row in rows)
    calculated = Counter()
    preserved = Counter()
    modes = Counter()
    confidence = Counter()
    for row in rows:
        result = results.get(str(row.get("id") or ""))
        if not result:
            continue
        target = preserved if result.preserved else calculated
        target[result.stars] += 1
        modes[str(result.rating_mode or "UNKNOWN")] += 1
        value = float(result.rating_confidence or 0.0)
        band = "high" if value >= 0.80 else "medium" if value >= 0.60 else "low"
        confidence[band] += 1
    return {
        "library": {str(k): current[k] for k in range(6)},
        "calculated": {str(k): calculated[k] for k in range(6)},
        "preserved": {str(k): preserved[k] for k in range(6)},
        "rating_modes": dict(modes),
        "confidence_bands": dict(confidence),
    }


def validate_album_caps(
    rows: Iterable[dict[str, Any]],
    results: dict[str, RatingV2Result],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    groups: dict[tuple[str, str], list[tuple[dict[str, Any], RatingV2Result]]] = defaultdict(list)
    display: dict[tuple[str, str], tuple[str, str]] = {}
    for row in rows:
        result = results.get(str(row.get("id") or ""))
        if not result or not result.is_core_track:
            continue
        if str(result.rating_mode or "") != "ARTIST_ALBUM":
            continue
        group_key = album_key(row)
        artist = str(row.get("album_artist") or row.get("artist") or "")
        album = str(row.get("album") or "")
        display.setdefault(group_key, (artist, album))
        groups[group_key].append((row, result))
    violations: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    for group_key, items in groups.items():
        artist, album = display[group_key]
        core_count = len(items)
        mb_count = 0
        for row, _result in items:
            for field_name in (
                "mb_release_total_tracks",
                "musicbrainz_release_total_tracks",
                "release_total_tracks",
                "total_tracks",
                "tracktotal",
            ):
                raw_total = row.get(field_name)
                if raw_total is None:
                    continue
                match = re.search(r"\d+", str(raw_total))
                if match:
                    mb_count = max(mb_count, int(match.group(0)))
                    break
        cap_core_count = mb_count if mb_count > core_count else core_count
        five = sum(1 for _, result in items if result.stars == 5)
        four = sum(1 for _, result in items if result.stars == 4)
        four_plus = five + four
        tier = next(
            (str(item[1].album_tier) for item in items if item[1].album_tier),
            "NOT_APPLICABLE",
        ).strip().lower()
        normal_ceiling = five_star_slots(cap_core_count, tier, cfg)
        upper_ceiling = upper_tier_max(cap_core_count, cfg)
        exceptions = sum(
            1 for _, result in items
            if result.single_cap_exception and result.stars >= 4
        )
        allowed_upper = upper_ceiling + single_exception_limit(cap_core_count, cfg)
        canonicals = Counter(
            (
                str(row.get("recording_mbid") or "").strip()
                or result.recording_id
                or result.canonical_song_id
            )
            for row, result in items
            if (row.get("recording_mbid") or result.recording_id or result.canonical_song_id)
        )
        duplicates = {key: count for key, count in canonicals.items() if count > 1}
        non_core_versions = sum(
            1 for _, result in items
            if str(result.version_class or "STUDIO") != "STUDIO"
        )
        report = {
            "artist": artist, "album": album, "core_track_count": core_count,
            "cap_core_count": cap_core_count,
            "five_star_count": five, "four_star_count": four,
            "four_plus_count": four_plus, "normal_ceiling": normal_ceiling,
            "album_tier": tier, "upper_ceiling": upper_ceiling,
            "high_single_exception_allowance": single_exception_limit(cap_core_count, cfg),
            "exceptions_consumed": exceptions,
            "duplicate_canonical_songs": duplicates,
            "non_studio_core_count": non_core_versions,
        }
        reports.append(report)
        if five > normal_ceiling:
            violations.append({**report, "violation": "FIVE_ABOVE_CEILING"})
        if four_plus > allowed_upper:
            violations.append({**report, "violation": "FOUR_PLUS_ABOVE_CEILING"})
        if duplicates:
            violations.append({**report, "violation": "DUPLICATE_CANONICAL_CAP"})
        if non_core_versions:
            violations.append({**report, "violation": "NON_STUDIO_CORE"})
    return {
        "albums": len(reports),
        "reports": reports,
        "violations": violations,
        "hard_violations": len(violations),
    }


def validate_singles(
    rows: Iterable[dict[str, Any]],
    results: dict[str, RatingV2Result],
) -> dict[str, Any]:
    rows = {str(row.get("id") or ""): row for row in rows}
    violations = []
    for track_id, result in results.items():
        if result.stars == 5 and str(result.single_confidence_class or "") == "MEDIUM":
            row = rows.get(track_id, {})
            sources = str(row.get("single_sources") or "").strip()
            violations.append({
                "track_id": track_id,
                "artist": row.get("artist"),
                "title": row.get("title"),
                "independent_evidence": sources or None,
                "identity_confidence": result.single_identity_confidence,
                "campaign_confidence": result.single_campaign_confidence,
                "timing": result.single_timing_class,
                "violation": "MEDIUM_FIVE_WITHOUT_EVIDENCE" if not sources else None,
            })
    return {"rows": violations, "hard_violations": sum(1 for v in violations if v["violation"])}
