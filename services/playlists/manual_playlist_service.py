"""User-authored playlist rules and track matching.

Rules are stored in ``playlist_rules`` as JSON so the filter vocabulary can grow
without a migration for every new option. The generator evaluates rules against
the local ``tracks`` table, then syncs the resulting track IDs into Navidrome by
playlist name through ``sync_playlist_by_name``.
"""

from __future__ import annotations

import json
import random
import re
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import bindparam, text

from db.engine import db_session

logger = structlog.get_logger(__name__)

_RULES_DDL = """
CREATE TABLE IF NOT EXISTS playlist_rules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    rules TEXT NOT NULL DEFAULT '{}',
    enabled BOOLEAN DEFAULT TRUE,
    last_generated_at TIMESTAMP,
    last_track_count INTEGER,
    last_error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

_GENRE_MARKERS = frozenset({
    "cover", "live", "acoustic", "unplugged", "remix", "remixed",
    "remaster", "remastered", "instrumental",
})
_COVER_MODES = {"any", "only", "exclude"}
_LIVE_MODES = {"any", "studio", "live"}
_ACOUSTIC_MODES = {"any", "only", "exclude"}
_REMIX_MODES = {"any", "only", "exclude"}
_SORT_MODES = {"popularity", "title", "artist", "year", "stars", "random"}
_PRIORITY_VALUES = {"must", "high", "normal", "low", "off"}
_PRIORITY_WEIGHTS = {
    "must": 0.0,
    "high": 5.0,
    "normal": 3.0,
    "low": 1.0,
    "off": 0.0,
}
_PRIORITY_CRITERIA = (
    "genres",
    "min_stars",
    "countries",
    "cover_mode",
    "live_mode",
    "year",
    "mood",
    "bpm",
    "danceability",
    "acoustic_mode",
    "remix_mode",
)
_FEATURED_SPLIT_RE = re.compile(
    r"\s*(?:feat\.?|ft\.?|;)\s*", re.IGNORECASE
)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "none")
    return bool(value)


def _year_value(raw: Any) -> int | None:
    if raw is None:
        return None
    text_value = str(raw).strip()
    match = re.search(r"\b(19|20)\d{2}\b", text_value)
    if not match:
        return None
    try:
        value = int(match.group(0))
    except ValueError:
        return None
    return value if 1900 <= value <= 2100 else None


def _canonical_genre(raw: Any) -> str:
    text_value = str(raw or "").strip()
    if not text_value:
        return ""
    try:
        from services.enrichment.genre_normalization import canonicalize_genre

        cleaned = canonicalize_genre(text_value)
        if cleaned:
            return str(cleaned).strip()
    except Exception:
        pass
    return text_value


def _track_genres(raw: Any, *, include_ancestors: bool = False) -> set[str]:
    try:
        from db.repositories.popularity_repository import parse_genre_value

        tokens = parse_genre_value(raw) or []
    except Exception:
        tokens = re.split(r"[;,|\\]", str(raw or ""))
    out: set[str] = set()
    for token in tokens:
        name = _canonical_genre(token)
        key = name.casefold()
        if key and key not in _GENRE_MARKERS:
            out.add(key)
    if include_ancestors:
        try:
            from services.enrichment.genre_aggregation_service import (
                playlist_membership_genres,
            )

            for value in playlist_membership_genres(
                raw, include_ancestors=True, include_roots=True
            ):
                name = _canonical_genre(value)
                key = name.casefold()
                if key and key not in _GENRE_MARKERS:
                    out.add(key)
        except Exception:
            pass
    return out


def _mood_tokens(raw: Any) -> list[str]:
    try:
        from services.enrichment.genre_tag_aggregator import parse_mood_values

        values = parse_mood_values(raw) or []
    except Exception:
        values = [part.strip() for part in re.split(r"[;,|\\]", str(raw or ""))]
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text_value = str(value or "").strip()
        key = text_value.casefold()
        if text_value and key not in seen:
            seen.add(key)
            out.append(text_value)
    return out


def _track_moods(raw: Any) -> set[str]:
    return {value.casefold() for value in _mood_tokens(raw)}


def _optional_float(
    raw: Any,
    *,
    low: float | None = None,
    high: float | None = None,
) -> float | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if low is not None and value < low:
        return None
    if high is not None and value > high:
        return None
    return value


def _range_satisfaction(
    value: float | None,
    low: float | None,
    high: float | None,
    tolerance: float,
) -> float:
    if value is None:
        return 0.0
    if low is not None and high is not None and low > high:
        low, high = high, low
    if low is not None and value < low:
        return max(0.0, 1.0 - (low - value) / max(0.0001, tolerance))
    if high is not None and value > high:
        return max(0.0, 1.0 - (value - high) / max(0.0001, tolerance))
    return 1.0


def _ranged_ok(
    value: float | None,
    low: float | None,
    high: float | None,
) -> bool:
    if value is None:
        return False
    if low is not None and high is not None and low > high:
        low, high = high, low
    if low is not None and value < low:
        return False
    if high is not None and value > high:
        return False
    return True


def _norm_country(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def _primary_artist(value: Any) -> str:
    return _FEATURED_SPLIT_RE.split(str(value or "").strip(), maxsplit=1)[0].strip()


def _iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def ensure_playlist_rules_table() -> None:
    try:
        with db_session() as session:
            session.execute(text(_RULES_DDL))
            session.commit()
    except Exception as exc:
        logger.debug("playlist_rules ensure skipped", error=str(exc))


def normalize_rule_input(data: dict[str, Any] | None) -> dict[str, Any]:
    data = data if isinstance(data, dict) else {}
    rules = data.get("rules") if isinstance(data.get("rules"), dict) else data
    name = str(data.get("name") or rules.get("name") or "").strip()
    if not name:
        raise ValueError("Playlist name is required")

    def _string_list(value: Any) -> list[str]:
        if isinstance(value, str):
            value = [v.strip() for v in re.split(r"[;,]", value)]
        if not isinstance(value, (list, tuple, set)):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            text_value = str(item or "").strip()
            key = text_value.casefold()
            if not text_value or key in seen:
                continue
            seen.add(key)
            out.append(text_value)
        return out

    min_stars_raw = rules.get("min_stars", data.get("min_stars", 0))
    try:
        min_stars = max(0, min(5, int(float(min_stars_raw or 0))))
    except (TypeError, ValueError):
        min_stars = 0

    def _year(raw: Any) -> int | None:
        try:
            if raw is None or str(raw).strip() == "":
                return None
            year = int(str(raw).strip()[:4])
            return year if 1900 <= year <= 2100 else None
        except (TypeError, ValueError):
            return None

    def _limit(raw: Any) -> int:
        try:
            value = int(float(raw if raw is not None else 100))
        except (TypeError, ValueError):
            value = 100
        return max(0, min(value, 10000))

    cover_mode = str(rules.get("cover_mode") or "any").strip().lower()
    if cover_mode not in _COVER_MODES:
        cover_mode = "any"
    live_mode = str(rules.get("live_mode") or "any").strip().lower()
    if live_mode not in _LIVE_MODES:
        live_mode = "any"
    acoustic_mode = str(rules.get("acoustic_mode") or "any").strip().lower()
    if acoustic_mode not in _ACOUSTIC_MODES:
        acoustic_mode = "any"
    remix_mode = str(rules.get("remix_mode") or "any").strip().lower()
    if remix_mode not in _REMIX_MODES:
        remix_mode = "any"
    sort_mode = str(rules.get("sort") or "popularity").strip().lower()
    if sort_mode not in _SORT_MODES:
        sort_mode = "popularity"
    genre_match = str(rules.get("genre_match") or "any").strip().lower()
    if genre_match not in ("any", "all"):
        genre_match = "any"

    raw_priorities = rules.get("priorities") or data.get("priorities") or {}
    if not isinstance(raw_priorities, dict):
        raw_priorities = {}
    priorities: dict[str, str] = {}
    for criterion in _PRIORITY_CRITERIA:
        value = str(raw_priorities.get(criterion) or "must").strip().lower()
        if value not in _PRIORITY_VALUES:
            value = "must"
        priorities[criterion] = value

    normalized_rules = {
        "genres": _string_list(rules.get("genres") or data.get("genres")),
        "genre_match": genre_match,
        "min_stars": min_stars,
        "countries": _string_list(rules.get("countries") or data.get("countries")),
        "cover_mode": cover_mode,
        "live_mode": live_mode,
        "moods": _string_list(rules.get("moods") or data.get("moods")),
        "mood_min_confidence": _optional_float(
            rules.get("mood_min_confidence", data.get("mood_min_confidence")),
            low=0.0,
            high=1.0,
        ) or 0.0,
        "bpm_min": _optional_float(
            rules.get("bpm_min", data.get("bpm_min")),
            low=20.0,
            high=400.0,
        ),
        "bpm_max": _optional_float(
            rules.get("bpm_max", data.get("bpm_max")),
            low=20.0,
            high=400.0,
        ),
        "danceability_min": _optional_float(
            rules.get("danceability_min", data.get("danceability_min")),
            low=0.0,
            high=1.0,
        ),
        "danceability_max": _optional_float(
            rules.get("danceability_max", data.get("danceability_max")),
            low=0.0,
            high=1.0,
        ),
        "acoustic_mode": acoustic_mode,
        "remix_mode": remix_mode,
        "year_from": _year(rules.get("year_from", data.get("year_from"))),
        "year_to": _year(rules.get("year_to", data.get("year_to"))),
        "limit": _limit(rules.get("limit", data.get("limit", 100))),
        "sort": sort_mode,
        "include_excluded": _truthy(
            rules.get("include_excluded", data.get("include_excluded", False))
        ),
        "priorities": priorities,
    }
    if normalized_rules["year_from"] and normalized_rules["year_to"]:
        if normalized_rules["year_from"] > normalized_rules["year_to"]:
            normalized_rules["year_from"], normalized_rules["year_to"] = (
                normalized_rules["year_to"],
                normalized_rules["year_from"],
            )
    if (
        normalized_rules["bpm_min"] is not None
        and normalized_rules["bpm_max"] is not None
        and normalized_rules["bpm_min"] > normalized_rules["bpm_max"]
    ):
        normalized_rules["bpm_min"], normalized_rules["bpm_max"] = (
            normalized_rules["bpm_max"],
            normalized_rules["bpm_min"],
        )
    if (
        normalized_rules["danceability_min"] is not None
        and normalized_rules["danceability_max"] is not None
        and normalized_rules["danceability_min"] > normalized_rules["danceability_max"]
    ):
        normalized_rules["danceability_min"], normalized_rules["danceability_max"] = (
            normalized_rules["danceability_max"],
            normalized_rules["danceability_min"],
        )

    return {
        "id": str(data.get("id") or "").strip(),
        "name": name,
        "enabled": _truthy(data.get("enabled", True)),
        "rules": normalized_rules,
    }


def _row_to_rule(row: Any) -> dict[str, Any]:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    try:
        raw_rules = json.loads(str(mapping.get("rules") or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        raw_rules = {}
    return {
        "id": str(mapping.get("id") or ""),
        "name": str(mapping.get("name") or ""),
        "enabled": _truthy(mapping.get("enabled", True)),
        "rules": raw_rules if isinstance(raw_rules, dict) else {},
        "last_generated_at": _iso(mapping.get("last_generated_at")),
        "last_track_count": int(mapping.get("last_track_count") or 0),
        "last_error": str(mapping.get("last_error") or ""),
        "created_at": _iso(mapping.get("created_at")),
        "updated_at": _iso(mapping.get("updated_at")),
    }


def list_rules() -> list[dict[str, Any]]:
    ensure_playlist_rules_table()
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT id, name, rules, enabled, last_generated_at, "
                    "last_track_count, last_error, created_at, updated_at "
                    "FROM playlist_rules ORDER BY LOWER(name)"
                )
            ).fetchall()
        return [_row_to_rule(row) for row in rows or []]
    except Exception as exc:
        logger.debug("playlist_rules list failed", error=str(exc))
        return []


def get_rule(rule_id: str) -> dict[str, Any] | None:
    ensure_playlist_rules_table()
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT id, name, rules, enabled, last_generated_at, "
                    "last_track_count, last_error, created_at, updated_at "
                    "FROM playlist_rules WHERE id = :id"
                ),
                {"id": str(rule_id or "")},
            ).fetchone()
        return _row_to_rule(row) if row else None
    except Exception as exc:
        logger.debug("playlist_rules get failed", id=rule_id, error=str(exc))
        return None


def save_rule(data: dict[str, Any]) -> dict[str, Any]:
    ensure_playlist_rules_table()
    normalized = normalize_rule_input(data)
    rule_id = normalized["id"] or str(uuid.uuid4())
    rules_json = json.dumps(normalized["rules"], ensure_ascii=False)
    with db_session() as session:
        existing = session.execute(
            text("SELECT id FROM playlist_rules WHERE id = :id"),
            {"id": rule_id},
        ).fetchone()
        if existing:
            session.execute(
                text(
                    "UPDATE playlist_rules SET name = :name, rules = :rules, "
                    "enabled = :enabled, updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = :id"
                ),
                {
                    "id": rule_id,
                    "name": normalized["name"],
                    "rules": rules_json,
                    "enabled": normalized["enabled"],
                },
            )
        else:
            session.execute(
                text(
                    "INSERT INTO playlist_rules (id, name, rules, enabled) "
                    "VALUES (:id, :name, :rules, :enabled)"
                ),
                {
                    "id": rule_id,
                    "name": normalized["name"],
                    "rules": rules_json,
                    "enabled": normalized["enabled"],
                },
            )
        session.commit()
    return get_rule(rule_id) or {
        "id": rule_id,
        "name": normalized["name"],
        "enabled": normalized["enabled"],
        "rules": normalized["rules"],
    }


def delete_rule(rule_id: str) -> bool:
    ensure_playlist_rules_table()
    with db_session() as session:
        result = session.execute(
            text("DELETE FROM playlist_rules WHERE id = :id"),
            {"id": str(rule_id or "")},
        )
        session.commit()
        return bool(result.rowcount)


def _mark_rule_generated(
    rule_id: str,
    *,
    track_count: int,
    error: str = "",
) -> None:
    try:
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE playlist_rules SET last_generated_at = :ts, "
                    "last_track_count = :count, last_error = :error "
                    "WHERE id = :id"
                ),
                {
                    "id": str(rule_id or ""),
                    "ts": datetime.now(timezone.utc),
                    "count": int(track_count or 0),
                    "error": error or None,
                },
            )
            session.commit()
    except Exception as exc:
        logger.debug("playlist_rules mark generated failed", error=str(exc))


def _track_matches_genres(track_genres: set[str], wanted: set[str], match_all: bool) -> bool:
    if not wanted:
        return True
    if match_all:
        return wanted <= track_genres
    return bool(wanted & track_genres)


def _priority_of(normalized: dict[str, Any], criterion: str) -> str:
    priorities = normalized.get("priorities") or {}
    value = str(priorities.get(criterion) or "must").strip().lower()
    return value if value in _PRIORITY_VALUES else "must"


def generate_rule_tracks(rule: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return matching library tracks for a saved or ad-hoc rule.

    Criteria marked ``must`` filter the candidate pool. Criteria marked
    ``high``/``normal``/``low`` are weighted into a priority score instead, so
    they rank tracks without excluding a track that scores well on the other
    important settings.
    """
    data = rule if isinstance(rule, dict) else {}
    rules = data.get("rules") if isinstance(data.get("rules"), dict) else data
    normalized = normalize_rule_input({
        "name": data.get("name") or "preview",
        "rules": rules,
    })["rules"]

    clauses: list[str] = []
    params: dict[str, Any] = {}
    min_stars = int(normalized.get("min_stars") or 0)
    if min_stars > 0 and _priority_of(normalized, "min_stars") == "must":
        clauses.append("COALESCE(stars, 0) >= :min_stars")
        params["min_stars"] = min_stars

    countries = [c for c in normalized.get("countries") or [] if _norm_country(c)]
    if countries and _priority_of(normalized, "countries") == "must":
        placeholders = ", ".join(f":country{i}" for i in range(len(countries)))
        clauses.append(
            f"LOWER(TRIM(COALESCE(artist_country, ''))) IN ({placeholders})"
        )
        for i, country in enumerate(countries):
            params[f"country{i}"] = _norm_country(country).casefold()

    cover_mode = normalized.get("cover_mode") or "any"
    if _priority_of(normalized, "cover_mode") == "must":
        if cover_mode == "only":
            clauses.append("COALESCE(is_cover, 0) <> 0")
        elif cover_mode == "exclude":
            clauses.append("COALESCE(is_cover, 0) = 0")

    live_mode = normalized.get("live_mode") or "any"
    if _priority_of(normalized, "live_mode") == "must":
        if live_mode == "studio":
            clauses.append("COALESCE(is_live, 0) = 0")
        elif live_mode == "live":
            clauses.append("COALESCE(is_live, 0) <> 0")

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT id, title, artist, album, artist_country, genres, year, "
        "COALESCE(stars, 0) AS stars, COALESCE(is_cover, 0) AS is_cover, "
        "COALESCE(is_live, 0) AS is_live, "
        "COALESCE(is_acoustic, 0) AS is_acoustic, "
        "COALESCE(is_remix, 0) AS is_remix, "
        "COALESCE(exclude_from_stats, FALSE) AS exclude_from_stats, "
        "COALESCE(final_score, popularity, raw_score, 0) AS final_score, "
        "mood, mood_confidence, bpm, danceability, duration "
        f"FROM tracks{where}"
    )

    with db_session() as session:
        rows = session.execute(text(sql), params).fetchall() or []

    wanted_genres = {
        _canonical_genre(g).casefold()
        for g in (normalized.get("genres") or [])
        if str(g or "").strip()
    }
    wanted_genres.discard("")
    wanted_countries = {
        _norm_country(c).casefold()
        for c in (normalized.get("countries") or [])
        if _norm_country(c)
    }
    wanted_moods = {
        str(m).strip().casefold()
        for m in (normalized.get("moods") or [])
        if str(m or "").strip()
    }
    match_all = normalized.get("genre_match") == "all"
    year_from = normalized.get("year_from")
    year_to = normalized.get("year_to")
    bpm_min = normalized.get("bpm_min")
    bpm_max = normalized.get("bpm_max")
    dance_min = normalized.get("danceability_min")
    dance_max = normalized.get("danceability_max")
    mood_min_confidence = float(normalized.get("mood_min_confidence") or 0)
    acoustic_mode = normalized.get("acoustic_mode") or "any"
    remix_mode = normalized.get("remix_mode") or "any"
    include_excluded = bool(normalized.get("include_excluded"))

    has_weighted = any(
        _priority_of(normalized, key) in ("high", "normal", "low")
        for key in _PRIORITY_CRITERIA
    )

    matched: list[dict[str, Any]] = []
    for row in rows:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        if not include_excluded and _truthy(mapping.get("exclude_from_stats")):
            continue

        year = _year_value(mapping.get("year"))
        track_genres = _track_genres(mapping.get("genres"), include_ancestors=True)
        track_moods = _track_moods(mapping.get("mood"))
        try:
            mood_confidence = float(mapping.get("mood_confidence") or 0)
        except (TypeError, ValueError):
            mood_confidence = 0.0
        bpm = _optional_float(mapping.get("bpm"), low=0.0, high=500.0)
        danceability = _optional_float(
            mapping.get("danceability"), low=0.0, high=1.0
        )
        try:
            stars = int(float(mapping.get("stars") or 0))
        except (TypeError, ValueError):
            stars = 0
        try:
            final_score = float(mapping.get("final_score") or 0)
        except (TypeError, ValueError):
            final_score = 0.0
        try:
            duration = float(mapping.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        country = _norm_country(mapping.get("artist_country"))
        is_cover = _truthy(mapping.get("is_cover"))
        is_live = _truthy(mapping.get("is_live"))
        is_acoustic = _truthy(mapping.get("is_acoustic"))
        is_remix = _truthy(mapping.get("is_remix"))

        evaluations: dict[str, tuple[bool, bool, float]] = {}
        if wanted_genres:
            if match_all:
                hits = len(track_genres & wanted_genres)
                passed = hits == len(wanted_genres)
                score = hits / len(wanted_genres)
            else:
                passed = bool(track_genres & wanted_genres)
                score = 1.0 if passed else 0.0
            evaluations["genres"] = (True, passed, score)
        if min_stars > 0:
            evaluations["min_stars"] = (
                True,
                stars >= min_stars,
                max(0.0, min(1.0, stars / 5.0)),
            )
        if wanted_countries:
            passed = bool(country) and country.casefold() in wanted_countries
            evaluations["countries"] = (True, passed, 1.0 if passed else 0.0)
        if cover_mode in ("only", "exclude"):
            passed = is_cover if cover_mode == "only" else not is_cover
            evaluations["cover_mode"] = (True, passed, 1.0 if passed else 0.0)
        if live_mode in ("studio", "live"):
            passed = (not is_live) if live_mode == "studio" else is_live
            evaluations["live_mode"] = (True, passed, 1.0 if passed else 0.0)
        if year_from is not None or year_to is not None:
            passed = year is not None and _ranged_ok(year, year_from, year_to)
            evaluations["year"] = (
                True,
                passed,
                _range_satisfaction(year, year_from, year_to, 10.0),
            )
        if wanted_moods or mood_min_confidence > 0:
            mood_hit = bool(wanted_moods & track_moods) if wanted_moods else True
            confidence_ok = (
                mood_confidence >= mood_min_confidence
                if mood_min_confidence > 0
                else True
            )
            passed = bool(track_moods) and mood_hit and confidence_ok
            evaluations["mood"] = (True, passed, 1.0 if passed else 0.0)
        if bpm_min is not None or bpm_max is not None:
            passed = _ranged_ok(bpm, bpm_min, bpm_max)
            evaluations["bpm"] = (
                True,
                passed,
                _range_satisfaction(bpm, bpm_min, bpm_max, 30.0),
            )
        if dance_min is not None or dance_max is not None:
            passed = _ranged_ok(danceability, dance_min, dance_max)
            evaluations["danceability"] = (
                True,
                passed,
                _range_satisfaction(danceability, dance_min, dance_max, 0.25),
            )
        if acoustic_mode in ("only", "exclude"):
            passed = is_acoustic if acoustic_mode == "only" else not is_acoustic
            evaluations["acoustic_mode"] = (True, passed, 1.0 if passed else 0.0)
        if remix_mode in ("only", "exclude"):
            passed = is_remix if remix_mode == "only" else not is_remix
            evaluations["remix_mode"] = (True, passed, 1.0 if passed else 0.0)

        weighted_sum = 0.0
        total_weight = 0.0
        reject = False
        for criterion, (configured, passed, score) in evaluations.items():
            if not configured:
                continue
            priority = _priority_of(normalized, criterion)
            if priority == "off":
                continue
            if priority == "must":
                if not passed:
                    reject = True
                    break
                continue
            weight = _PRIORITY_WEIGHTS.get(priority, 0.0)
            if weight > 0:
                total_weight += weight
                weighted_sum += weight * max(0.0, min(1.0, score))
        if reject:
            continue
        priority_score = (weighted_sum / total_weight) if total_weight > 0 else 1.0

        matched.append({
            "id": str(mapping.get("id") or ""),
            "title": str(mapping.get("title") or ""),
            "artist": str(mapping.get("artist") or ""),
            "album": str(mapping.get("album") or ""),
            "artist_country": country,
            "genres": str(mapping.get("genres") or ""),
            "moods": sorted(track_moods),
            "mood_confidence": mood_confidence,
            "bpm": bpm,
            "danceability": danceability,
            "year": year,
            "stars": stars,
            "duration": duration,
            "final_score": final_score,
            "is_cover": is_cover,
            "is_live": is_live,
            "is_acoustic": is_acoustic,
            "is_remix": is_remix,
            "priority_score": round(priority_score, 6),
        })

    sort_mode = normalized.get("sort") or "popularity"
    if sort_mode == "random" and not has_weighted:
        random.shuffle(matched)
    else:
        def _secondary_key(track: dict[str, Any]) -> tuple:
            title_key = (track["title"] or "").casefold()
            artist_key = (track["artist"] or "").casefold()
            if sort_mode == "title":
                return (title_key, artist_key)
            if sort_mode == "artist":
                return (artist_key, title_key)
            if sort_mode == "year":
                return (-(track["year"] or 0), title_key)
            if sort_mode == "stars":
                return (-track["stars"], -track["final_score"], title_key)
            if sort_mode == "random":
                return (title_key, artist_key)
            return (-track["final_score"], -track["stars"], title_key)

        matched.sort(
            key=lambda track: (-track["priority_score"], *_secondary_key(track))
        )

    limit = int(normalized.get("limit") or 0)
    if limit > 0:
        matched = matched[:limit]
    return [track for track in matched if track.get("id")]


def sync_rule_playlist(rule: dict[str, Any], client: Any) -> dict[str, Any]:
    """Generate one rule and sync its playlist in Navidrome."""
    from services.playlists.playlist_navidrome_service import sync_playlist_by_name

    rule_id = str(rule.get("id") or "")
    name = str(rule.get("name") or "").strip()
    tracks = generate_rule_tracks(rule)
    song_ids = [track["id"] for track in tracks]
    result = {
        "id": rule_id,
        "name": name,
        "track_count": len(song_ids),
        "tracks": tracks,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "success": False,
        "error": "",
    }
    if not name:
        result["error"] = "Playlist name is required"
        return result
    if client is None:
        # Still useful for a preview/rule dry-run; no Navidrome write happens.
        result["success"] = True
        result["preview_only"] = True
        _mark_rule_generated(rule_id, track_count=len(song_ids))
        return result

    try:
        sync_result = sync_playlist_by_name(
            client,
            name,
            song_ids,
            force=False,
            create_if_missing=bool(song_ids),
        )
        result["sync"] = sync_result
        result["created"] = int(bool(sync_result.get("created")))
        result["updated"] = int(bool(sync_result.get("updated")))
        result["unchanged"] = int(bool(sync_result.get("unchanged")))
        result["success"] = bool(sync_result.get("success")) or bool(
            sync_result.get("unchanged")
        )
        if not result["success"]:
            result["error"] = str(
                sync_result.get("error") or "Navidrome playlist sync did not complete"
            )
    except Exception as exc:
        result["error"] = str(exc)
        logger.warning("Manual rule playlist sync failed", rule=name, error=str(exc))

    _mark_rule_generated(
        rule_id,
        track_count=len(song_ids),
        error=result["error"],
    )
    return result


def resync_all_rules(client: Any) -> dict[str, Any]:
    rules = list_rules()
    results: list[dict[str, Any]] = []
    for rule in rules:
        if not rule.get("enabled", True):
            results.append({
                "id": rule.get("id"),
                "name": rule.get("name"),
                "success": True,
                "skipped": True,
                "track_count": 0,
            })
            continue
        results.append(sync_rule_playlist(rule, client))
    return {
        "success": all(bool(item.get("success")) for item in results),
        "total": len(results),
        "synced": sum(1 for item in results if not item.get("skipped") and item.get("success")),
        "skipped": sum(1 for item in results if item.get("skipped")),
        "failed": sum(1 for item in results if not item.get("success")),
        "results": [
            {
                key: value
                for key, value in item.items()
                if key != "tracks"
            }
            for item in results
        ],
    }


def get_rule_options() -> dict[str, Any]:
    """Distinct genres, countries, moods and audio ranges for rule building."""
    ensure_playlist_rules_table()
    genre_counts: Counter[str] = Counter()
    genre_display: dict[str, str] = {}
    mood_counts: Counter[str] = Counter()
    mood_display: dict[str, str] = {}
    country_set: set[str] = set()
    years: list[int] = []
    bpms: list[float] = []
    dances: list[float] = []
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT genres, artist_country, year, mood, bpm, danceability "
                    "FROM tracks"
                )
            ).fetchall() or []
        for row in rows:
            mapping = row._mapping if hasattr(row, "_mapping") else row
            for part in _track_genres(mapping.get("genres"), include_ancestors=True):
                name = _canonical_genre(part)
                key = name.casefold()
                if not name or key in _GENRE_MARKERS:
                    continue
                genre_counts[key] += 1
                genre_display.setdefault(key, name)
            for mood in _mood_tokens(mapping.get("mood")):
                key = mood.casefold()
                mood_counts[key] += 1
                mood_display.setdefault(key, mood)
            country = _norm_country(mapping.get("artist_country"))
            if country:
                country_set.add(country)
            year = _year_value(mapping.get("year"))
            if year:
                years.append(year)
            bpm = _optional_float(mapping.get("bpm"), low=20.0, high=400.0)
            if bpm is not None:
                bpms.append(bpm)
            dance = _optional_float(
                mapping.get("danceability"), low=0.0, high=1.0
            )
            if dance is not None:
                dances.append(dance)
    except Exception as exc:
        logger.debug("playlist rule options query failed", error=str(exc))
        return {
            "genres": [],
            "countries": [],
            "moods": [],
            "year_min": None,
            "year_max": None,
            "bpm_min": None,
            "bpm_max": None,
            "danceability_min": None,
            "danceability_max": None,
            "cover_modes": sorted(_COVER_MODES),
            "live_modes": sorted(_LIVE_MODES),
            "sort_modes": sorted(_SORT_MODES),
        }
    return {
        "genres": [
            genre_display[key]
            for key, _count in sorted(
                genre_counts.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "countries": sorted(country_set, key=str.casefold),
        "moods": [
            mood_display[key]
            for key, _count in sorted(
                mood_counts.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "year_min": min(years) if years else None,
        "year_max": max(years) if years else None,
        "bpm_min": min(bpms) if bpms else None,
        "bpm_max": max(bpms) if bpms else None,
        "danceability_min": min(dances) if dances else None,
        "danceability_max": max(dances) if dances else None,
        "cover_modes": sorted(_COVER_MODES),
        "live_modes": sorted(_LIVE_MODES),
        "sort_modes": sorted(_SORT_MODES),
    }


def _is_lock_timeout(exc: BaseException) -> bool:
    message = str(exc or "").casefold()
    return any(
        marker in message
        for marker in (
            "lock timeout",
            "locknotavailable",
            "canceling statement due to lock",
        )
    )


def _apply_country_chunk(country: str, chunk: list[str]) -> int:
    attempts = 4
    base_delay = 0.5
    for attempt in range(attempts):
        try:
            with db_session() as session:
                is_postgres = session.get_bind().dialect.name == "postgresql"
                if is_postgres:
                    statement = text(
                        "WITH locked AS ("
                        "  SELECT id FROM tracks "
                        "  WHERE id IN :ids "
                        "    AND (artist_country IS NULL OR TRIM(artist_country) = '') "
                        "  FOR UPDATE SKIP LOCKED"
                        ") "
                        "UPDATE tracks SET artist_country = :country "
                        "WHERE id IN (SELECT id FROM locked)"
                    ).bindparams(bindparam("ids", expanding=True))
                else:
                    statement = text(
                        "UPDATE tracks SET artist_country = :country "
                        "WHERE id IN :ids "
                        "AND (artist_country IS NULL OR TRIM(artist_country) = '')"
                    ).bindparams(bindparam("ids", expanding=True))
                result = session.execute(
                    statement,
                    {"country": country, "ids": chunk},
                )
                session.commit()
                return int(result.rowcount or 0)
        except Exception as exc:
            if not _is_lock_timeout(exc):
                raise
            if attempt + 1 >= attempts:
                logger.warning(
                    "Track artist-country update still locked; leaving rows for the next pass",
                    country=country,
                    rows=len(chunk),
                    attempts=attempts,
                )
                return 0
            delay = base_delay * (2 ** attempt)
            logger.debug(
                "Track artist-country update waiting for row lock",
                country=country,
                rows=len(chunk),
                attempt=attempt + 1,
                retry_in_s=delay,
            )
            time.sleep(delay)
    return 0


def _apply_track_country_updates(by_country: dict[str, list[str]]) -> int:
    """Update tracks by primary key in small committed batches.

    The old query ran one large ``UPDATE ... WHERE LOWER(TRIM(artist)) IN
    (500 names)`` per country, repeatedly scanning the tracks table and holding
    locks long enough to hit PostgreSQL's 120s statement timeout. Updating by
    track id keeps each statement index-backed and releases locks between
    batches.
    """
    updated = 0
    if not by_country:
        return 0
    for country, track_ids in by_country.items():
        for start in range(0, len(track_ids), 500):
            chunk = track_ids[start:start + 500]
            if not chunk:
                continue
            updated += _apply_country_chunk(country, chunk)
    return updated


def backfill_track_artist_countries(
    *,
    fetch_missing: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """Fill tracks.artist_country from artists.country, optionally MB lookups."""
    updated = 0
    artists_resolved = 0
    try:
        with db_session() as session:
            artist_rows = session.execute(
                text(
                    "SELECT name, country FROM artists "
                    "WHERE country IS NOT NULL AND TRIM(country) <> ''"
                )
            ).fetchall() or []
            known: dict[str, str] = {}
            for row in artist_rows:
                mapping = row._mapping if hasattr(row, "_mapping") else row
                name = _primary_artist(mapping.get("name"))
                country = _norm_country(mapping.get("country"))
                if name and country:
                    known[name.casefold()] = country

            track_rows = session.execute(
                text(
                    "SELECT id, artist FROM tracks "
                    "WHERE (artist_country IS NULL OR TRIM(artist_country) = '') "
                    "AND artist IS NOT NULL AND TRIM(artist) <> ''"
                )
            ).fetchall() or []

        by_country: dict[str, list[str]] = defaultdict(list)
        unresolved: dict[str, str] = {}
        pending_unresolved: list[tuple[str, str]] = []
        for row in track_rows:
            mapping = row._mapping if hasattr(row, "_mapping") else row
            track_id = str(mapping.get("id") or "").strip()
            artist = str(mapping.get("artist") or "").strip()
            if not track_id or not artist:
                continue
            primary = _primary_artist(artist)
            if not primary:
                continue
            key = primary.casefold()
            country = known.get(key)
            if country:
                by_country[country].append(track_id)
            else:
                pending_unresolved.append((track_id, key))
                unresolved.setdefault(key, primary)

        artists_checked = len(unresolved)
        if fetch_missing and unresolved:
            try:
                from services.enrichment.musicbrainz_service import (
                    get_shared_mb_client,
                )

                mb_client = get_shared_mb_client()
            except Exception:
                mb_client = None
            if mb_client is not None:
                resolved: dict[str, str] = {}
                for key, artist in list(unresolved.items())[: max(0, int(limit or 0))]:
                    try:
                        country = _norm_country(mb_client.get_artist_country(artist))
                    except Exception:
                        country = ""
                    if not country:
                        continue
                    resolved[key] = country
                    artists_resolved += 1
                if resolved:
                    try:
                        with db_session() as session:
                            for key, country in resolved.items():
                                artist_name = unresolved[key]
                                session.execute(
                                    text(
                                        "INSERT INTO artists (id, name, country) "
                                        "VALUES (:artist, :artist, :country) "
                                        "ON CONFLICT (name) DO UPDATE SET "
                                        "country = COALESCE(excluded.country, artists.country)"
                                    ),
                                    {"artist": artist_name, "country": country},
                                )
                            session.commit()
                    except Exception as exc:
                        logger.debug(
                            "playlist country backfill artist upsert failed",
                            error=str(exc),
                        )
                    for track_id, key in pending_unresolved:
                        country = resolved.get(key)
                        if country:
                            by_country[country].append(track_id)

        updated = _apply_track_country_updates(by_country)
    except Exception as exc:
        logger.warning("Track artist-country backfill failed", error=str(exc))
        return {"success": False, "updated": updated, "error": str(exc)}
    return {
        "success": True,
        "updated": updated,
        "missing_artists": max(0, artists_checked - artists_resolved),
        "resolved_artists": artists_resolved,
    }
