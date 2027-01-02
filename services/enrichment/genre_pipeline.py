"""The ONE documented genre pipeline (SPEC §27/§33/§37/§38).

The heavy lifting lives in ``genre_selection`` (classification, scoring,
hierarchy, caps) and ``genre_aggregation_service`` (provider rules, markers).
This module fixes the stage order, adds the family-ambiguity check, the
deterministic candidate key, the input hash and the diagnostic envelope, so
callers use one entry point instead of assembling the stages themselves.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

import structlog

logger = structlog.get_logger(__name__)

PIPELINE_VERSION = "3"

PIPELINE_STAGES: tuple[str, ...] = (
    "identity_validation",
    "provider_collection",
    "noise_type_classification",
    "canonicalisation",
    "canonical_dedupe",
    "evidence_aggregation",
    "parent_to_child_support",
    "hybrid_rescue",
    "specific_child_protection",
    "family_change_guard",
    "stability_tie_break",
    "canonical_candidate_clamp_12",
    "scored_selection_pool_6",
    "select_max_3_core",
    "append_attributes_markers",
    "persist_diagnostics_and_hash",
)


def source_map_hash(source_map: Mapping[str, Any], config_fingerprint: str = "") -> str:
    evidence: dict[str, Any] = {}
    for key, value in (source_map or {}).items():
        base = str(key).split("@", 1)[0].strip().casefold()
        if base in {"spotify", "navidrome", "genres", "lastfm", "essentia"}:
            continue
        # Input ORDER must not affect the hash or the result.
        evidence[str(key)] = (
            sorted(value, key=lambda item: json.dumps(item, sort_keys=True, default=str))
            if isinstance(value, list) else value
        )
    payload = {
        "evidence": evidence,
        "engine_version": 3,
        "config_version": str(config_fingerprint),
    }
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def family_scores(
    candidates: list[Mapping[str, Any]],
) -> dict[str, float]:
    """Normalised family support from the ranked candidate list."""
    totals: dict[str, float] = {}
    for candidate in candidates or []:
        family = str(candidate.get("family") or candidate.get("id") or "")
        if not family:
            continue
        try:
            totals[family] = totals.get(family, 0.0) + float(
                candidate.get("score") or 0.0
            )
        except (TypeError, ValueError):
            continue
    total = sum(totals.values())
    if total <= 0:
        return {}
    return {family: score / total for family, score in totals.items()}


def family_ambiguity(
    candidates: list[Mapping[str, Any]],
    *,
    existing_family: str = "",
    exact_recording: bool = False,
    ambiguity_delta: float = 0.05,
) -> str | None:
    """SPEC §32: GENRE_AMBIGUOUS on a first scan with a near-tied family."""
    if existing_family:
        # A trustworthy established family is handled by the change guard.
        return None
    scores = sorted(family_scores(candidates).items(), key=lambda kv: kv[1], reverse=True)
    if len(scores) < 2:
        return None
    if abs(scores[0][1] - scores[1][1]) <= float(ambiguity_delta) and not exact_recording:
        return "GENRE_AMBIGUOUS"
    return None


def deterministic_candidate_key(
    candidate: Mapping[str, Any], *, existing_genre_ids: set[str] | None = None
) -> tuple:
    """SPEC §33 tie-break order (best first; used with ``sorted()``).

    track evidence -> source-group count -> album evidence -> specificity ->
    stable existing genre within epsilon -> vocabulary priority -> id.
    """
    existing_genre_ids = existing_genre_ids or set()
    sources = candidate.get("sources") or []
    entities = candidate.get("entities") or []
    try:
        groups = len(set(sources))
    except TypeError:
        groups = 0
    priority = int(candidate.get("priority") or 0)
    return (
        0 if "track" in entities else 1,
        -groups,
        0 if "album" in entities else 1,
        -int(candidate.get("specificity") or 0),
        0 if str(candidate.get("id")) in existing_genre_ids else 1,
        -priority,
        str(candidate.get("id") or ""),
    )


def run_genre_pipeline(
    source_map: Mapping[str, Any],
    *,
    settings: Any = None,
    vocab: Any = None,
    existing_genres: Any = None,
    album_title: str = "",
    track_title: str = "",
    release_types: tuple[str, ...] = (),
    exact_recording: bool = False,
    config_fingerprint: str = "",
    max_genres: int | None = None,
    album_family_majority: Mapping[str, float] | None = None,
    row: Any = None,
    album_context: Mapping[str, Any] | None = None,
    artist_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the documented pipeline and return the result + diagnostics."""
    from services.enrichment.genre_finalise import finalise_genres
    from services.enrichment.genre_selection import select_album_or_track_genres

    # ⭐ ORDER-INDEPENDENT EVIDENCE. Provider key order and value order must not
    # change the candidates, scores or hash (SPEC §33/§38).
    stable_map: dict[str, Any] = {}
    for key, value in sorted((source_map or {}).items(), key=lambda kv: str(kv[0])):
        stable_map[str(key)] = (
            sorted(value, key=lambda item: str(item).casefold())
            if isinstance(value, list) else value
        )

    if artist_profile:
        try:
            from services.enrichment.genre_finalise import (
                is_compilation_or_playlist_album,
            )

            if (
                (album_context or {}).get("is_va_compilation")
                or is_compilation_or_playlist_album(
                    row, album_context, release_types
                )
            ):
                artist_profile = None
        except Exception:
            pass
    result = select_album_or_track_genres(
        stable_map,
        settings=settings,
        vocab=vocab,
        album_title=album_title,
        track_title=track_title,
        release_types=release_types,
        existing_genres=existing_genres,
        max_genres=max_genres,
        album_family_majority=album_family_majority,
        artist_profile=artist_profile,
    )
    candidates = list(result.get("candidates") or [])
    removed = list(result.get("removed") or [])

    # Canonical finalisation: invariants, core/marker separation and provenance.
    candidate_sources = {
        str(c.get("id") or c.get("genre") or ""): list(c.get("sources") or [])
        for c in candidates
        if isinstance(c, dict) and c.get("selected")
    }
    try:
        finalised = finalise_genres(
            result.get("genres") or [],
            row=row,
            album_context=album_context,
            release_types=release_types,
            vocab=vocab,
            source_map=stable_map,
            candidate_sources=candidate_sources,
            track_title=track_title,
            album_family_majority=album_family_majority,
        )
    except Exception as exc:
        logger.debug("Genre finalisation failed", error=str(exc))
        finalised = None
    if finalised is not None:
        result = {
            **result,
            "pre_finalise_genres": list(result.get("genres") or []),
            "genres": finalised["genres"],
            "core_genres": finalised["core_genres"],
            "markers": finalised["markers"],
            "genre_source": finalised["genre_source"],
            "genre_source_groups": finalised["genre_source_groups"],
            "flag_updates": finalised["flag_updates"],
            "unknown_values": finalised["unknown_values"],
            "invariant_violations": finalised["violations"],
        }
    rejection_by_id = {
        str(entry.get("id") or ""): entry.get("reason")
        for entry in removed
        if isinstance(entry, dict)
    }
    selected_ids = {str(c.get("id")) for c in candidates if c.get("selected")}
    _selected_order = {
        str(c.get("id")): i
        for i, c in enumerate(
            [c for c in candidates if c.get("selected")], start=1
        )
    }
    _pre_sorted = sorted(
        candidates, key=lambda c: deterministic_candidate_key(c)
    )
    _pre_rank = {str(c.get("id")): i for i, c in enumerate(_pre_sorted, start=1)}
    _post_sorted = sorted(
        candidates, key=lambda c: float(c.get("score") or 0.0), reverse=True
    )
    _post_rank = {str(c.get("id")): i for i, c in enumerate(_post_sorted, start=1)}
    _pool_rank = {
        str(c.get("id")): i for i, c in enumerate(_post_sorted[:6], start=1)
    }
    diagnostics = []
    for position, candidate in enumerate(_pre_sorted, start=1):
        candidate_id = str(candidate.get("id") or "")
        diagnostics.append(
            {
                "candidate_genre_id": candidate_id,
                "candidate_family": candidate.get("family"),
                "candidate_specificity": candidate.get("specificity"),
                "provider_evidence": candidate.get("sources"),
                "source_groups": candidate.get("sources"),
                "candidate_total_score": candidate.get("score"),
                "pre_clamp_rank": _pre_rank.get(candidate_id, position),
                "post_clamp_rank": _post_rank.get(candidate_id),
                "scored_pool_rank": _pool_rank.get(candidate_id),
                "selected_position": _selected_order.get(candidate_id),
                "parent_support_score": candidate.get("parent_support_score"),
                "hybrid_rescue_route": candidate.get("rescue_route"),
                "family_guard_outcome": None,
                "rejection_reason": rejection_by_id.get(candidate_id),
            }
        )

    genres = list(result.get("genres") or [])
    markers = list(result.get("markers") or [])
    core = list(result.get("core_genres") or [genre for genre in genres if genre not in markers][:3])
    if finalised is not None:
        genres = list(finalised["genres"])
        core = list(finalised["core_genres"])
        markers = list(finalised["markers"])
    ambiguity = family_ambiguity(
        candidates,
        exact_recording=exact_recording,
    )
    for _diag in diagnostics:
        _diag["family_guard_outcome"] = ambiguity or "OK"
    input_hash = source_map_hash(stable_map, config_fingerprint)
    return {
        **result,
        "genres": genres,
        "core_genres": core,
        "markers": markers,
        "pipeline_version": PIPELINE_VERSION,
        "stage_order": list(PIPELINE_STAGES),
        "candidate_diagnostics": diagnostics,
        "genre_input_hash": input_hash,
        "genre_diagnostic": ambiguity,
        "blocked": ambiguity == "GENRE_AMBIGUOUS",
    }
