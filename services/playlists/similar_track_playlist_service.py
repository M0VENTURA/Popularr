"""Build a playlist of library tracks similar to up to five seed songs."""

from __future__ import annotations

import math
import re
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
from services.enrichment.genre_vocabulary import KIND_GENRE, get_vocabulary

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
_GENRE_CACHE: dict[str, dict[str, float]] = {}

#: Mix-mode defaults. Discovery is the default: seed artists are excluded and
#: each other artist is capped so one prolific act cannot fill the playlist.
_MIX_MODES: dict[str, dict[str, Any]] = {
    "discovery": {
        "exclude_seed_artists": True,
        "max_per_artist": 2,
        "max_per_album": 1,
        "max_per_seed_artist": 0,
        "artist_weight": 0.10,
    },
    "deep_cut": {
        "exclude_seed_artists": False,
        "max_per_artist": 3,
        "max_per_album": 2,
        "max_per_seed_artist": 2,
        "artist_weight": 0.10,
    },
    "pure_audio": {
        "exclude_seed_artists": False,
        "max_per_artist": 3,
        "max_per_album": 1,
        "max_per_seed_artist": 3,
        "artist_weight": 0.0,
    },
}

_MOOD_TOKEN_RE = re.compile(r"[a-z0-9]+")
_VARIANT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*[^\)\]]*\b(?:remix|rmx|live|instrumental|acoustic|demo|edit|version|mix|bootleg)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_VARIANT_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*.*\b(?:remix|rmx|live|instrumental|acoustic|demo|edit|version|mix|bootleg)\b.*$",
    re.IGNORECASE,
)


def _safe_float(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _star_tier(candidate: dict[str, Any]) -> int:
    """1 for 4–5★ tracks (preferred), 0 for everything else."""
    return 1 if (_safe_float(candidate.get("stars")) or 0.0) >= 4.0 else 0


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


def _genre_profile(value: Any) -> dict[str, float]:
    """Canonical genre id -> specificity weight (0.25 root .. 1.0 specific)."""
    raw = str(value or "").strip()
    cached = _GENRE_CACHE.get(raw)
    if cached is not None:
        return cached
    profile: dict[str, float] = {}
    try:
        vocab = get_vocabulary()
    except Exception:
        vocab = None
    for genre in playlist_pool_genres(raw):
        text_value = str(genre or "").strip()
        if not text_value:
            continue
        key = text_value.casefold()
        weight = 0.25
        if vocab is not None:
            try:
                classification = vocab.classify(text_value)
                if classification.kind == KIND_GENRE and classification.canonical:
                    key = classification.canonical
                    specificity = max(0, min(3, int(classification.specificity or 0)))
                    weight = 0.25 + 0.25 * specificity
            except Exception:
                pass
        profile[key] = max(profile.get(key, 0.0), weight)
    if len(_GENRE_CACHE) > 5000:
        _GENRE_CACHE.clear()
    _GENRE_CACHE[raw] = profile
    return profile


def _genres_of(value: Any) -> dict[str, float]:
    return _genre_profile(value)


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


def _mood_of(row: dict[str, Any]) -> tuple[frozenset[str], float]:
    mood = str(row.get("mood") or "").strip().casefold()
    tokens = frozenset(_MOOD_TOKEN_RE.findall(mood))
    confidence = _safe_float(row.get("mood_confidence"))
    if confidence is None:
        confidence = 1.0
    return tokens, max(0.0, min(1.0, confidence))


def _genre_overlap(seed: dict[str, Any], candidate: dict[str, Any]) -> float:
    seed_profile = seed["_genres"]
    cand_profile = candidate["_genres"]
    if not seed_profile or not cand_profile:
        return 0.0
    total = sum(seed_profile.values())
    if total <= 0:
        return 0.0
    shared = sum(
        min(weight, cand_profile.get(genre_id, 0.0))
        for genre_id, weight in seed_profile.items()
        if genre_id in cand_profile
    )
    return shared / total


def _mood_similarity(seed: dict[str, Any], candidate: dict[str, Any]) -> float:
    seed_tokens, seed_conf = seed["_mood"]
    cand_tokens, cand_conf = candidate["_mood"]
    if not seed_tokens or not cand_tokens:
        return 0.0
    overlap = len(seed_tokens & cand_tokens)
    if not overlap:
        return 0.0
    cosine = overlap / math.sqrt(len(seed_tokens) * len(cand_tokens))
    return cosine * min(seed_conf, cand_conf)


def _bpm_similarity(seed_bpm: float | None, cand_bpm: float | None) -> float:
    if not seed_bpm or not cand_bpm:
        return 0.0
    # Half/double-time tolerance: 90 BPM pairs with 180 BPM (and 45 BPM).
    distance = min(
        abs(seed_bpm - cand_bpm),
        abs(seed_bpm - cand_bpm * 2.0),
        abs(seed_bpm - cand_bpm / 2.0),
    )
    if distance <= 10.0:
        return 1.0
    return max(0.0, 1.0 - (distance - 10.0) / 60.0)


def _dance_similarity(seed_dance: float | None, cand_dance: float | None) -> float:
    if seed_dance is None or cand_dance is None:
        return 0.0
    return max(0.0, 1.0 - abs(seed_dance - cand_dance))


def _audio_similarity(seed: dict[str, Any], candidate: dict[str, Any]) -> float:
    bpm = _bpm_similarity(seed["_bpm"], candidate["_bpm"])
    dance = _dance_similarity(seed["_dance"], candidate["_dance"])
    has_bpm = bool(seed["_bpm"] and candidate["_bpm"])
    has_dance = seed["_dance"] is not None and candidate["_dance"] is not None
    if has_bpm and has_dance:
        return 0.65 * bpm + 0.35 * dance
    if has_bpm:
        return bpm
    if has_dance:
        return dance
    return 0.0


def _year_similarity(seed: dict[str, Any], candidate: dict[str, Any]) -> float:
    seed_year = seed["_year"]
    cand_year = candidate["_year"]
    if not seed_year or not cand_year:
        return 0.0
    return math.exp(-abs(seed_year - cand_year) / 12.0)


def _artist_affinity(seed: dict[str, Any], candidate: dict[str, Any]) -> float:
    # A same-artist match is a mild tie-breaker, not a dominant signal. The
    # builder has no shared-label/collab graph, so only a shared credit counts.
    if seed["_artists"] & candidate["_artists"]:
        return 0.35
    return 0.0


def _pair_score(
    seed: dict[str, Any],
    candidate: dict[str, Any],
    *,
    artist_weight: float = 0.10,
) -> float:
    return (
        0.40 * _genre_overlap(seed, candidate)
        + 0.25 * _mood_similarity(seed, candidate)
        + 0.15 * _audio_similarity(seed, candidate)
        + 0.10 * _year_similarity(seed, candidate)
        + max(0.0, float(artist_weight)) * _artist_affinity(seed, candidate)
    )


def _variant_key(title: Any, artist: Any) -> str:
    """Identity key that collapses live/remix/instrumental variants."""
    text_value = str(title or "")
    stripped = _VARIANT_BRACKET_RE.sub("", text_value)
    stripped = _VARIANT_SUFFIX_RE.sub("", stripped)
    core = normalize_core_title(stripped) or normalize_core_title(text_value)
    return core + "|" + normalize_artist(artist or "")


def _decorate(row: dict[str, Any]) -> dict[str, Any]:
    decorated = dict(row)
    decorated["_genres"] = _genres_of(row.get("genres"))
    decorated["_artists"] = _artist_keys(row.get("artist") or row.get("album_artist"))
    decorated["_artist_key"] = normalize_artist(
        row.get("artist") or row.get("album_artist") or ""
    )
    decorated["_album_key"] = (
        normalize_artist(row.get("album_artist") or row.get("artist") or "")
        + "|"
        + normalize_core_title(row.get("album") or "")
    )
    decorated["_mood"] = _mood_of(row)
    decorated["_bpm"] = _safe_float(row.get("bpm"))
    decorated["_dance"] = _safe_float(row.get("danceability"))
    decorated["_year"] = _track_year(row)
    return decorated


def _public_track(
    row: dict[str, Any],
    score: float,
    seed: dict[str, Any],
    *,
    matched_seed_count: int = 1,
) -> dict[str, Any]:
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
        "matched_seed_count": int(matched_seed_count or 1),
    }


def _resolve_mode(
    mix_mode: str,
    *,
    exclude_seed_artists: bool | None,
    max_per_artist: int | None,
    max_per_album: int | None,
    max_per_seed_artist: int | None,
) -> tuple[str, dict[str, Any]]:
    mode = str(mix_mode or "discovery").strip().lower()
    if mode not in _MIX_MODES:
        mode = "discovery"
    config = dict(_MIX_MODES[mode])
    if exclude_seed_artists is not None:
        config["exclude_seed_artists"] = bool(exclude_seed_artists)
    if max_per_artist is not None:
        config["max_per_artist"] = max(1, int(max_per_artist))
    if max_per_album is not None:
        config["max_per_album"] = max(1, int(max_per_album))
    if max_per_seed_artist is not None:
        config["max_per_seed_artist"] = max(0, int(max_per_seed_artist))
    return mode, config


def find_similar_tracks(
    seed_track_ids: list[str],
    *,
    limit: int = 30,
    min_score: float = 0.22,
    mix_mode: str = "discovery",
    exclude_seed_artists: bool | None = None,
    max_per_artist: int | None = None,
    max_per_album: int | None = None,
    max_per_seed_artist: int | None = None,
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
    mode, mode_config = _resolve_mode(
        mix_mode,
        exclude_seed_artists=exclude_seed_artists,
        max_per_artist=max_per_artist,
        max_per_album=max_per_album,
        max_per_seed_artist=max_per_seed_artist,
    )
    artist_weight = float(mode_config.get("artist_weight", 0.10))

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
    seed_artist_keys: set[str] = set()
    for seed in seeds:
        seed_artist_keys.update(seed["_artists"])

    # One entry per variant identity, keeping the strongest match.
    best_by_identity: dict[str, dict[str, Any]] = {}
    for raw in candidate_rows:
        row = dict(raw._mapping if hasattr(raw, "_mapping") else raw)
        cand = _decorate(row)
        pair_scores = [
            (seed, _pair_score(seed, cand, artist_weight=artist_weight))
            for seed in seeds
        ]
        best_seed, best_score = max(pair_scores, key=lambda item: item[1])
        if best_score < min_score:
            continue
        matched = [
            (seed, score) for seed, score in pair_scores if score >= min_score
        ]
        consensus_count = len(matched)
        final_score = min(1.0, best_score + 0.05 * max(0, consensus_count - 1))
        identity = _variant_key(cand.get("title"), cand.get("artist"))
        entry = {
            "score": final_score,
            "cand": cand,
            "best_seed": best_seed,
            "matched": matched,
            "matched_seed_count": consensus_count,
        }
        prior = best_by_identity.get(identity)
        score_key = (
            _star_tier(cand),
            final_score,
            _safe_float(cand.get("stars")) or 0.0,
            _safe_float(cand.get("final_score")) or 0.0,
        )
        prior_key = (
            (
                _star_tier(prior["cand"]),
                prior["score"],
                _safe_float(prior["cand"].get("stars")) or 0.0,
                _safe_float(prior["cand"].get("final_score")) or 0.0,
            )
            if prior
            else (-1, -1.0, -1.0, -1.0)
        )
        if score_key > prior_key:
            best_by_identity[identity] = entry

    entries = list(best_by_identity.values())
    by_seed: dict[str, list[tuple[float, dict[str, Any]]]] = {
        str(seed.get("id") or ""): [] for seed in seeds
    }
    for entry in entries:
        for seed, pair_score in entry["matched"]:
            by_seed.setdefault(str(seed.get("id") or ""), []).append(
                (pair_score, entry)
            )
    for seed_id, items in by_seed.items():
        items.sort(
            key=lambda item: (
                _star_tier(item[1]["cand"]),
                item[0],
                item[1]["score"],
                _safe_float(item[1]["cand"].get("stars")) or 0.0,
                _safe_float(item[1]["cand"].get("final_score")) or 0.0,
                str(item[1]["cand"].get("title") or "").casefold(),
            ),
            reverse=True,
        )

    exclude_seed_artists = bool(mode_config.get("exclude_seed_artists", True))
    max_per_artist = max(1, int(mode_config.get("max_per_artist", 2)))
    max_per_album = max(1, int(mode_config.get("max_per_album", 1)))
    max_per_seed_artist = max(0, int(mode_config.get("max_per_seed_artist", 0)))

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    artist_counts: dict[str, int] = defaultdict(int)
    album_counts: dict[str, int] = defaultdict(int)

    def _can_pick(entry: dict[str, Any]) -> bool:
        cand = entry["cand"]
        cand_id = str(cand.get("id") or "")
        if not cand_id or cand_id in used_ids:
            return False
        is_seed_artist = bool(cand["_artists"] & seed_artist_keys)
        if exclude_seed_artists and is_seed_artist:
            return False
        artist_cap = max_per_seed_artist if is_seed_artist else max_per_artist
        if artist_cap <= 0:
            return False
        artist_key = cand["_artist_key"]
        if artist_counts[artist_key] >= artist_cap:
            return False
        album_key = cand["_album_key"]
        if album_counts[album_key] >= max_per_album:
            return False
        return True

    def _pick(entry: dict[str, Any]) -> None:
        cand = entry["cand"]
        cand_id = str(cand.get("id") or "")
        used_ids.add(cand_id)
        artist_counts[cand["_artist_key"]] += 1
        album_counts[cand["_album_key"]] += 1
        selected.append(entry)

    # Round-robin across seeds so one prolific seed cannot consume the list.
    # Prefer 4–5★ tracks first; lower-star matches are used only to fill
    # whatever slots remain after the preferred tier is exhausted.
    for wanted_tier in (1, 0):
        active = True
        while len(selected) < limit and active:
            active = False
            for seed in seeds:
                if len(selected) >= limit:
                    break
                seed_id = str(seed.get("id") or "")
                items = by_seed.get(seed_id) or []
                while items:
                    _pair_score_value, entry = items[0]
                    tier = _star_tier(entry["cand"])
                    if tier > wanted_tier:
                        # Already attempted and rejected by a cap in the
                        # preferred pass; caps only tighten, so discard.
                        items.pop(0)
                        continue
                    if tier < wanted_tier:
                        break
                    items.pop(0)
                    if not _can_pick(entry):
                        continue
                    _pick(entry)
                    active = True
                    break

    # Fill any remaining slots from the global ranking (e.g. a seed with no
    # candidates or a cap that only became available after another pick).
    if len(selected) < limit:
        remaining = sorted(
            entries,
            key=lambda entry: (
                _star_tier(entry["cand"]),
                entry["score"],
                _safe_float(entry["cand"].get("stars")) or 0.0,
                _safe_float(entry["cand"].get("final_score")) or 0.0,
                str(entry["cand"].get("title") or "").casefold(),
            ),
            reverse=True,
        )
        for entry in remaining:
            if len(selected) >= limit:
                break
            if _can_pick(entry):
                _pick(entry)

    return {
        "success": True,
        "mode": mode,
        "filters": {
            "exclude_seed_artists": exclude_seed_artists,
            "max_per_artist": max_per_artist,
            "max_per_album": max_per_album,
            "max_per_seed_artist": max_per_seed_artist,
        },
        "seeds": [_public_track(seed, 1.0, seed) for seed in seeds],
        "tracks": [
            _public_track(
                entry["cand"],
                entry["score"],
                entry["best_seed"],
                matched_seed_count=entry["matched_seed_count"],
            )
            for entry in selected
        ],
        "count": len(selected),
    }
