"""Phase 5 migration snapshot, dry-run export and validation reports.

This module MEASURES the built implementation. It does not tune any threshold.
"""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import bindparam, text

from db.engine import db_session
from services.popularity.rating_v2.engine import (
    RatingV2Result,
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
            file_tag = {
                "file_path": state.get("file_path"),
                "stars": state.get("stars"),
                "genres": state.get("genres"),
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


def rollback(run_id: str) -> dict[str, int]:
    """Restore captured track/genre state. Executable and idempotent."""
    with db_session() as session:
        rows = session.execute(
            text(f"SELECT * FROM {SNAPSHOT_ROWS} WHERE run_id = :run"),
            {"run": run_id},
        ).fetchall() or []
        restored = 0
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
        session.execute(
            text(f"UPDATE {SNAPSHOT_RUNS} SET status = 'rolled_back' WHERE run_id = :run"),
            {"run": run_id},
        )
        session.commit()
    return {"restored": restored}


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
    "lb_listens", "lb_users", "lb_sample_confidence", "age_signal",
    "age_cohort_id", "age_cohort_version", "diagnostic_codes",
    "rating_input_hash", "automatic_apply_permitted", "preserve_or_review_reason",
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
                "current_rating_source": row.get("rating_source"),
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


def validate_genre_provenance() -> dict[str, Any]:
    with db_session() as session:
        rows = session.execute(text(
            "SELECT COALESCE(NULLIF(genre_source, ''), 'unknown') AS source,"
            " COUNT(*) FROM tracks GROUP BY 1 ORDER BY 1"
        )).fetchall() or []
    counts = {str(source): int(count) for source, count in rows}
    return {
        "counts": counts,
        "manual_user": counts.get("manual_user", 0),
        "populated": sum(counts.values()),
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
    for row in rows:
        result = results.get(str(row.get("id") or ""))
        if not result or not result.is_core_track:
            continue
        if str(result.rating_mode or "") != "ARTIST_ALBUM":
            continue
        artist = str(row.get("album_artist") or row.get("artist") or "")
        groups[(artist, str(row.get("album") or ""))].append((row, result))
    violations: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    for (artist, album), items in groups.items():
        core_count = len(items)
        five = sum(1 for _, result in items if result.stars == 5)
        four = sum(1 for _, result in items if result.stars == 4)
        four_plus = five + four
        tier = items[0][1].album_tier or "NOT_APPLICABLE"
        normal_ceiling = five_star_slots(core_count, tier, cfg)
        upper_ceiling = upper_tier_max(core_count, cfg)
        exceptions = sum(1 for _, result in items if result.single_exception)
        allowed_upper = upper_ceiling + single_exception_limit(core_count, cfg)
        canonicals = Counter(
            result.canonical_song_id for _, result in items
            if result.canonical_song_id
        )
        duplicates = {key: count for key, count in canonicals.items() if count > 1}
        non_core_versions = sum(
            1 for _, result in items
            if str(result.version_class or "STUDIO") != "STUDIO"
        )
        report = {
            "artist": artist, "album": album, "core_track_count": core_count,
            "five_star_count": five, "four_star_count": four,
            "four_plus_count": four_plus, "normal_ceiling": normal_ceiling,
            "album_tier": tier, "upper_ceiling": upper_ceiling,
            "high_single_exception_allowance": single_exception_limit(core_count, cfg),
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
