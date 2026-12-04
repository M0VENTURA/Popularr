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
    payload = {
        "evidence": {
            str(key): value for key, value in (source_map or {}).items()
        },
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
) -> dict[str, Any]:
    """Run the documented pipeline and return the result + diagnostics."""
    from services.enrichment.genre_selection import select_album_or_track_genres

    result = select_album_or_track_genres(
        dict(source_map or {}),
        settings=settings,
        vocab=vocab,
        album_title=album_title,
        track_title=track_title,
        release_types=release_types,
        existing_genres=existing_genres,
        max_genres=max_genres,
    )
    candidates = list(result.get("candidates") or [])
    removed = list(result.get("removed") or [])
    rejection_by_id = {
        str(entry.get("id") or ""): entry.get("reason")
        for entry in removed
        if isinstance(entry, dict)
    }
    selected_ids = {str(c.get("id")) for c in candidates if c.get("selected")}
    diagnostics = []
    for position, candidate in enumerate(
        sorted(
            candidates,
            key=lambda c: (
                0 if str(c.get("id")) in selected_ids else 1,
                deterministic_candidate_key(c),
            ),
        ),
        start=1,
    ):
        candidate_id = str(candidate.get("id") or "")
        diagnostics.append(
            {
                "candidate_genre_id": candidate_id,
                "candidate_family": candidate.get("family"),
                "candidate_specificity": candidate.get("specificity"),
                "provider_evidence": candidate.get("sources"),
                "source_groups": candidate.get("sources"),
                "candidate_total_score": candidate.get("score"),
                "selected_position": position if candidate_id in selected_ids else None,
                "rejection_reason": rejection_by_id.get(candidate_id),
            }
        )

    genres = list(result.get("genres") or [])
    markers = list(result.get("markers") or [])
    core = [genre for genre in genres if genre not in markers][:3]
    ambiguity = family_ambiguity(
        candidates,
        exact_recording=exact_recording,
    )
    input_hash = source_map_hash(source_map, config_fingerprint)
    return {
        **result,
        "genres": core + [m for m in markers if m not in core],
        "core_genres": core,
        "markers": markers,
        "pipeline_version": PIPELINE_VERSION,
        "stage_order": list(PIPELINE_STAGES),
        "candidate_diagnostics": diagnostics,
        "genre_input_hash": input_hash,
        "genre_diagnostic": ambiguity,
        "blocked": ambiguity == "GENRE_AMBIGUOUS",
    }
