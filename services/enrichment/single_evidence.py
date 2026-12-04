"""Single identity evidence scoring (SPEC §12.2).

Identity confidence is the weighted sum of independent single evidence. Discogs
video can only corroborate: it can never establish single status on its own,
which the LOW identity floor enforces.
"""

from __future__ import annotations

from typing import Any, Mapping

DEFAULTS = {
    "musicbrainz_exact_single_rg": 0.50,
    "same_recording_mbid": 0.15,
    "same_canonical_song": 0.08,
    "discogs_exact_single": 0.20,
    "discogs_video_exact_title": 0.08,
    "discogs_video_official": 0.12,
    "discogs_video_fuzzy": 0.04,
    "discogs_video_fuzzy_min_similarity": 0.92,
}


def _weights(cfg: Mapping[str, Any] | None) -> dict[str, float]:
    block = (cfg or {}).get("single_evidence") or {}
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        try:
            out[key] = float(block.get(key, default))
        except (TypeError, ValueError):
            out[key] = default
    return out


def score_single_evidence(
    *,
    musicbrainz_exact_single_rg: bool = False,
    same_recording_mbid: bool = False,
    same_canonical_song: bool = False,
    discogs_exact_single: bool = False,
    discogs_video: Mapping[str, Any] | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return identity confidence, match type and per-evidence contributions.

    ``discogs_video`` may carry ``exact_title``, ``official`` and ``similarity``.
    """
    w = _weights(cfg)
    contributions: dict[str, float] = {}

    if musicbrainz_exact_single_rg:
        contributions["musicbrainz_exact_single_rg"] = w["musicbrainz_exact_single_rg"]
    if same_recording_mbid:
        contributions["same_recording_mbid"] = w["same_recording_mbid"]
    if same_canonical_song:
        contributions["same_canonical_song"] = w["same_canonical_song"]
    if discogs_exact_single:
        contributions["discogs_exact_single"] = w["discogs_exact_single"]

    video = discogs_video if isinstance(discogs_video, Mapping) else {}
    if video.get("exact_title"):
        contributions["discogs_video_exact_title"] = w["discogs_video_exact_title"]
    if video.get("official"):
        contributions["discogs_video_official"] = w["discogs_video_official"]
    try:
        similarity = float(video.get("similarity") or 0.0)
    except (TypeError, ValueError):
        similarity = 0.0
    if similarity >= float(w["discogs_video_fuzzy_min_similarity"]) and not video.get("exact_title"):
        contributions["discogs_video_fuzzy"] = w["discogs_video_fuzzy"]

    identity = max(0.0, min(1.0, sum(contributions.values())))

    match_type = ""
    for name in (
        "musicbrainz_exact_single_rg",
        "same_recording_mbid",
        "discogs_exact_single",
        "discogs_video_official",
        "discogs_video_exact_title",
        "discogs_video_fuzzy",
        "same_canonical_song",
    ):
        if name in contributions:
            match_type = name
            break

    return {
        "identity_confidence": identity,
        "match_type": match_type,
        "contributions": contributions,
    }
