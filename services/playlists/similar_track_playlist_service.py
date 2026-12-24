"""Build a playlist of library tracks similar to up to five seed songs."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sqlalchemy import bindparam, text

from db.engine import db_session
from helpers.normalization_service import (
    normalize_artist,
    normalize_core_title,
    split_artist_credit,
)
from services.enrichment.genre_aggregation_service import playlist_pool_genres

_FIELDS = (
    "id",
    "title",
    "artist",
    "album",
    "album_artist",
    "genres",
    "mood",
    "mood_confidence",
    "bpm",
    "danceability",
    "year",
    "release_year",
    "stars",
    "final_score",
    "duration",
    "file_path",
)
_SELECT = ", ".join(_FIELDS)
_GENRE_CACHE: dict[str, set[str]] = {}


def _safe_float(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _year_of(value: Any) -> int | None:
    raw = str(value or "").strip()
    if len(raw) >= 4 and raw[:4].isdigit():
        return int(raw[:4])
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return None
    return parsed if 1900 <= parsed <= 2200 else None


def _track_year(row: dict[str, Any]) -> int | None:
    return _year_of(row.get("year")) or _year_of(row.get("release_year"))


def _genres_of(value: Any) -> set[str]:
    raw = str(value or "").strip()
    cached = _GENRE_CACHE.get(raw)
    if cached is not None:
        return cached
    parsed = {
        str(genre).strip().casefold()
        for genre in playlist_pool_genres(raw)
        if str(genre).strip()
    }
    if len(_GENRE_CACHE) > 5000:
        _GENRE_CACHE.clear()
    _GENRE_CACHE[raw] = parsed
    return parsed


def _artist_keys(value: Any) -> set[str]:
    raw = str(value or "").strip()
    if not raw:
        return set()
    keys = {normalize_artist(raw)}
    for part in split_artist_credit(raw):
        key = normalize_artist(part)
        if key:
            keys.add(key)
    keys.discard("")
    return keys


def _mood_of(row: dict[str, Any]) -> tuple[str, float]:
    mood = str(row.get("mood") or "").strip().casefold()
    confidence = _safe_float(row.get("mood_confidence"))
    if confidence is None:
        confidence = 1.0
    return mood, max(0.0, min(1.0, confidence))


def _pair_score(seed: dict[str, Any], candidate: dict[str, Any]) -> float:
    earned = 0.0
    available = 0.0

    seed_genres = seed["_genres"]
    if seed_genres:
        available += 0.55
        cand_genres = candidate["_genres"]
        if cand_genres:
            overlap = len(seed_genres & cand_genres)
            if overlap:
                earned += 0.55 * (overlap / len(seed_genres))

    available += 0.20
    if seed["_artists"] & candidate["_artists"]:
        earned += 0.20

    seed_mood, seed_confidence = seed["_mood"]
    if seed_mood:
        available += 0.15
        cand_mood, cand_confidence = candidate["_mood"]
        if cand_mood:
            if seed_mood == cand_mood:
                earned += 0.15 * min(seed_confidence, cand_confidence)
            elif any(
                token in cand_mood for token in seed_mood.split()
            ):
                earned += 0.06 * min(seed_confidence, cand_confidence)

    seed_bpm = seed["_bpm"]
    cand_bpm = candidate["_bpm"]
    if seed_bpm and cand_bpm:
        available += 0.15
        earned += 0.15 * max(0.0, 1.0 - abs(seed_bpm - cand_bpm) / 60.0)

    seed_dance = seed["_dance"]
    cand_dance = candidate["_dance"]
    if seed_dance is not None and cand_dance is not None:
        available += 0.12
        earned += 0.12 * max(0.0, 1.0 - abs(seed_dance - cand_dance))

    seed_year = seed["_year"]
    cand_year = candidate["_year"]
    if seed_year and cand_year:
        available += 0.08
        earned += 0.08 * max(0.0, 1.0 - abs(seed_year - cand_year) / 20.0)

    available += 0.05
    stars = _safe_float(candidate.get("stars")) or 0.0
    earned += 0.05 * max(0.0, min(1.0, stars / 5.0))

    return earned / available if available else 0.0


def _decorate(row: dict[str, Any]) -> dict[str, Any]:
    decorated = dict(row)
    decorated["_genres"] = _genres_of(row.get("genres"))
    decorated["_artists"] = _artist_keys(row.get("artist") or row.get("album_artist"))
    decorated["_mood"] = _mood_of(row)
    decorated["_bpm"] = _safe_float(row.get("bpm"))
    decorated["_dance"] = _safe_float(row.get("danceability"))
    decorated["_year"] = _track_year(row)
    return decorated


def _public_track(row: dict[str, Any], score: float, seed: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or ""),
        "title": str(row.get("title") or ""),
        "artist": str(row.get("artist") or ""),
        "album": str(row.get("album") or ""),
        "album_artist": str(row.get("album_artist") or ""),
        "duration": row.get("duration"),
        "year": row.get("year") or row.get("release_year"),
        "genres": str(row.get("genres") or ""),
        "file_path": str(row.get("file_path") or ""),
        "score": round(float(score), 3),
        "matched_seed_id": str(seed.get("id") or ""),
        "matched_seed_title": str(seed.get("title") or ""),
        "matched_seed_artist": str(seed.get("artist") or ""),
    }


def find_similar_tracks(
    seed_track_ids: list[str],
    *,
    limit: int = 30,
    min_score: float = 0.22,
) -> dict[str, Any]:
    seed_ids: list[str] = []
    for raw in seed_track_ids or []:
        value = str(raw or "").strip()
        if value and value not in seed_ids:
            seed_ids.append(value)
    if not seed_ids:
        raise ValueError("Select at least one song from your library")
    if len(seed_ids) > 5:
        raise ValueError("Select at most five songs")
    limit = max(1, min(int(limit or 30), 100))

    with db_session() as session:
        seed_rows = session.execute(
            text(
                f"SELECT {_SELECT} FROM tracks "
                "WHERE CAST(id AS TEXT) IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": seed_ids},
        ).fetchall() or []
        if not seed_rows:
            raise ValueError("None of the selected songs were found in the library")
        seed_map = {
            str((row._mapping if hasattr(row, "_mapping") else row).get("id") or ""): dict(
                row._mapping if hasattr(row, "_mapping") else row
            )
            for row in seed_rows
        }
        found_seed_ids = [sid for sid in seed_ids if sid in seed_map]
        candidate_rows = session.execute(
            text(
                f"SELECT {_SELECT} FROM tracks "
                "WHERE COALESCE(file_path, '') <> '' "
                "AND CAST(id AS TEXT) NOT IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": found_seed_ids},
        ).fetchall() or []

    seeds = [_decorate(seed_map[sid]) for sid in found_seed_ids]
    seeds_by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for seed in seeds:
        seeds_by_title[seed["title"].strip()].append(seed)

    best_by_identity: dict[str, tuple[float, dict[str, Any], dict[str, Any]]] = {}
    for raw in candidate_rows:
        row = dict(raw._mapping if hasattr(raw, "_mapping") else raw)
        cand = _decorate(row)
        best_score = 0.0
        best_seed = seeds[0]
        for seed in seeds:
            pair = _pair_score(seed, cand)
            if pair > best_score:
                best_score = pair
                best_seed = seed
        if best_score < min_score:
            continue
        identity = (
            normalize_core_title(cand.get("title") or "")
            + "|"
            + normalize_artist(cand.get("artist") or "")
        )
        prior = best_by_identity.get(identity)
        score_key = (best_score, _safe_float(cand.get("stars")) or 0.0, _safe_float(cand.get("final_score")) or 0.0)
        prior_key = (
            (prior[0], _safe_float(prior[1].get("stars")) or 0.0, _safe_float(prior[1].get("final_score")) or 0.0)
            if prior else (-1.0, -1.0, -1.0)
        )
        if score_key > prior_key:
            best_by_identity[identity] = (best_score, cand, best_seed)

    ranked = sorted(
        best_by_identity.values(),
        key=lambda item: (
            item[0],
            _safe_float(item[1].get("stars")) or 0.0,
            _safe_float(item[1].get("final_score")) or 0.0,
            str(item[1].get("title") or "").casefold(),
        ),
        reverse=True,
    )[:limit]

    return {
        "success": True,
        "seeds": [_public_track(seed, 1.0, seed) for seed in seeds],
        "tracks": [_public_track(cand, score, seed) for score, cand, seed in ranked],
        "count": len(ranked),
    }
