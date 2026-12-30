"""Guards that stop a genre rebuild from making an unsupported family change.

Changing a track's DOMINANT family (Rock → Reggae, Metal → Electronic, …) is a
strong claim. It must not happen on thin evidence — e.g. a VA compilation album
blend, or the track artist's genres rather than the recording's. This gate
requires exact recording identity (recording MBID or ISRC) AND at least two
independent source groups before a family change is allowed; otherwise the
current genres are kept and the reason is reported.

Policy (``genres.selection.dominant_family_change`` in config.yaml)::

    enabled: true
    minimum_track_source_groups: 2
    minimum_score_margin: 0.25
    require_exact_recording_match: true

Source groups: MusicBrainz and ListenBrainz are the SAME group (MetaBrainz), so
they cannot corroborate each other; Discogs / Wikidata / AudioDB each count
once.
"""

from __future__ import annotations

from typing import Any, Iterable

REJECTED_FAMILY_CHANGE = "REJECTED_FAMILY_CHANGE_INSUFFICIENT_EVIDENCE"

#: Sources that share one independent vote.
_SOURCE_GROUPS: dict[str, str] = {
    "musicbrainz": "metabrainz",
    "listenbrainz": "metabrainz",
    "discogs_genre": "discogs",
    "discogs_style": "discogs",
}


def _base_source(key: Any) -> str:
    return str(key or "").split("@", 1)[0].strip().casefold()


def independent_source_groups(source_keys: Iterable[Any]) -> set[str]:
    groups: set[str] = set()
    for key in source_keys or []:
        base = _base_source(key)
        if base:
            groups.add(_SOURCE_GROUPS.get(base, base))
    return groups


def _coerce_flag(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().casefold() in ("1", "true", "yes", "on")


def _policy() -> dict[str, Any]:
    """The configured gate policy, with safe defaults."""
    defaults = {
        "enabled": True,
        "minimum_track_source_groups": 2,
        "minimum_score_margin": 0.25,
        "require_exact_recording_match": True,
    }
    try:
        from helpers.config_helpers import get_genre_selection_config

        raw = get_genre_selection_config() or {}
    except Exception:
        return defaults
    block = raw.get("dominant_family_change")
    if not isinstance(block, dict):
        block = {}
    out = dict(defaults)
    if "enabled" in block:
        out["enabled"] = _coerce_flag(block.get("enabled"), True)
    if "require_exact_recording_match" in block:
        out["require_exact_recording_match"] = _coerce_flag(
            block.get("require_exact_recording_match"), True
        )
    for key in ("minimum_track_source_groups", "minimum_score_margin"):
        if key in block:
            try:
                out[key] = type(defaults[key])(block[key])
            except (TypeError, ValueError):
                pass
    return out


def _tokens(genres: Any) -> list[str]:
    if isinstance(genres, str):
        return [
            part.strip()
            for part in genres.replace(";", ",").split(",")
            if part.strip()
        ]
    return [str(t).strip() for t in (genres or []) if str(t or "").strip()]


def _family(genres: Any) -> str:
    tokens = _tokens(genres)
    if not tokens:
        return ""
    try:
        from services.playlists.main_genres import classify_main_genre

        main = classify_main_genre(tokens)
        return str((main or {}).get("id") or "").strip()
    except Exception:
        return ""


def _family_score(genres: Any, family: str, scores: dict[str, Any] | None) -> float:
    """The total evidence score for ``family`` across ``genres``."""
    if not scores or not family:
        return 0.0
    total = 0.0
    for token in _tokens(genres):
        if _family([token]) != family:
            continue
        try:
            total += float(scores.get(token) or scores.get(token.casefold()) or 0.0)
        except (TypeError, ValueError):
            continue
    return total


def family_change_rejection(
    *,
    current_genres: Any,
    proposed_genres: Any,
    source_keys: Iterable[Any],
    recording_mbid: Any = "",
    isrc: Any = "",
    scores: dict[str, Any] | None = None,
    min_source_groups: int | None = None,
    require_exact_recording: bool | None = None,
    minimum_score_margin: float | None = None,
) -> str | None:
    """Return a rejection reason when a family change is unsupported, else None."""
    policy = _policy()
    if not policy.get("enabled", True):
        return None

    current_family = _family(current_genres)
    proposed_family = _family(proposed_genres)
    if not current_family or not proposed_family or current_family == proposed_family:
        # Not a family change (or nothing to compare): no gate.
        return None

    _require_exact = (
        policy["require_exact_recording_match"]
        if require_exact_recording is None
        else require_exact_recording
    )
    if _require_exact and not (
        str(recording_mbid or "").strip() or str(isrc or "").strip()
    ):
        return REJECTED_FAMILY_CHANGE

    _min_groups = (
        policy["minimum_track_source_groups"]
        if min_source_groups is None
        else min_source_groups
    )
    if len(independent_source_groups(source_keys)) < max(1, int(_min_groups)):
        return REJECTED_FAMILY_CHANGE

    # ⭐ THE NEW FAMILY MUST ACTUALLY OUTWEIGH THE OLD ONE. Without a score map
    # this cannot be judged, so it is skipped rather than guessed.
    _margin = (
        policy["minimum_score_margin"]
        if minimum_score_margin is None
        else minimum_score_margin
    )
    if scores:
        current_score = _family_score(current_genres, current_family, scores)
        proposed_score = _family_score(proposed_genres, proposed_family, scores)
        if current_score > 0 and proposed_score < current_score * (1 + float(_margin)):
            return REJECTED_FAMILY_CHANGE

    return None
