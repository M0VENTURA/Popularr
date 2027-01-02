"""Artist-level genre identity: up to three representative genres.

⭐ REVIEW RECOMMENDATION (V2 genre audit):

    "An artist's three representative genres should not simply be the three
    most frequently assigned track genres."

Counting tracks lets a 25-track album outweigh a 10-track album 2.5× and lets a
compilation of the same recordings distort the identity. This model aggregates
from ALBUMS instead, weighted by kind:

=================  =====
Album kind         Weight
=================  =====
studio             1.0
EP                 0.5
single             0.2
live               0.15
artist compilation 0.0
VA compilation     0.0
=================  =====

(compilations still carry recording-level evidence for the track resolver; they
are simply not independent proof of the artist's identity)

``artist_score = 0.45·AlbumPrevalence + 0.30·AlbumEvidenceStrength
                 + 0.15·CatalogueCoverage + 0.10·Specificity``

Selection is DIVERSITY-AWARE: pick the strongest genre, drop its redundant
ancestors, repeat — and stop early rather than filling all three slots.

An ERA safeguard keeps a sustained stylistic period (a contiguous run of studio
albums with a different dominant family) from disappearing because another
period has more albums.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

#: Album-kind evidence weights (see module docstring).
ALBUM_KIND_WEIGHTS: dict[str, float] = {
    "studio": 1.0,
    "ep": 0.5,
    "single": 0.2,
    "live": 0.15,
    "artist_compilation": 0.0,
    "compilation": 0.0,
    "va_compilation": 0.0,
    "covers": 0.0,
}

#: Score weights from the review (initial tuning values, not calibrated).
W_PREVALENCE = 0.45
W_STRENGTH = 0.30
W_COVERAGE = 0.15
W_SPECIFICITY = 0.10

DEFAULT_MIN_SCORE = 0.40
DEFAULT_MIN_PREVALENCE = 0.15
#: A sustained stylistic period: at least this many consecutive studio albums.
MIN_ERA_ALBUMS = 2
#: A distinctive, directly evidenced subgenre may qualify without the prevalence
#: floor (e.g. a short but defining period — one album's worth).
DISTINCTIVE_SPECIFICITY = 2
DISTINCTIVE_STRENGTH = 0.75


def _album_weight(kind: Any) -> float:
    return float(ALBUM_KIND_WEIGHTS.get(str(kind or "studio").strip().lower(), 0.0))


def _family_of(vocab: Any, genre_id: str) -> str:
    if vocab is None:
        return ""
    try:
        entry = vocab.genres.get(genre_id)
        if entry is None:
            return ""
        return str(entry.family_of(vocab.genres) or entry.family or "")
    except Exception:
        return ""


def _specificity_of(vocab: Any, genre_id: str) -> int:
    if vocab is None:
        return 0
    try:
        entry = vocab.genres.get(genre_id)
        return int(getattr(entry, "specificity", 0) or 0) if entry is not None else 0
    except Exception:
        return 0


def _ancestors_of(vocab: Any, genre_id: str) -> set[str]:
    if vocab is None:
        return set()
    try:
        entry = vocab.genres.get(genre_id)
        return set(entry.ancestors(vocab.genres)) if entry is not None else set()
    except Exception:
        return set()


def _album_genres(album: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in album.get("genres") or []:
        if isinstance(item, str):
            out.append({"id": item, "coverage": 1.0, "sources": set()})
        elif isinstance(item, dict) and item.get("id"):
            out.append(item)
    return out


def _genre_evidence(item: dict[str, Any]) -> tuple[float, float]:
    """``(coverage, corroboration)`` for one album's genre entry, both 0..1."""
    try:
        coverage = max(0.0, min(1.0, float(item.get("coverage", 1.0) or 0.0)))
    except (TypeError, ValueError):
        coverage = 0.0
    sources = item.get("sources") or ()
    try:
        n_sources = len(set(sources))
    except TypeError:
        n_sources = 0
    corroboration = min(1.0, n_sources / 2.0)
    return coverage, corroboration


def score_genres(
    albums: list[dict[str, Any]],
    *,
    vocab: Any,
) -> dict[str, dict[str, Any]]:
    """Score every candidate genre across *albums* (weighted by kind)."""
    eligible = [a for a in (albums or []) if _album_weight(a.get("kind")) > 0]
    total_weight = sum(_album_weight(a.get("kind")) for a in eligible)
    if total_weight <= 0:
        return {}

    weighted_presence: dict[str, float] = defaultdict(float)
    weighted_strength: dict[str, float] = defaultdict(float)
    album_counts: dict[str, int] = defaultdict(int)

    for album in eligible:
        w = _album_weight(album.get("kind"))
        seen: set[str] = set()
        for item in _album_genres(album):
            gid = str(item.get("id") or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            coverage, corroboration = _genre_evidence(item)
            weighted_presence[gid] += w
            weighted_strength[gid] += w * (0.5 * coverage + 0.5 * corroboration)
            album_counts[gid] += 1

    if not weighted_presence:
        return {}

    max_albums = max(album_counts.values()) or 1
    out: dict[str, dict[str, Any]] = {}
    for gid, presence_w in weighted_presence.items():
        prevalence = presence_w / total_weight
        strength = (weighted_strength[gid] / presence_w) if presence_w else 0.0
        coverage = album_counts[gid] / float(max_albums)
        spec = _specificity_of(vocab, gid)
        specificity = min(1.0, spec / 3.0) if spec > 0 else 0.0
        score = (
            W_PREVALENCE * prevalence
            + W_STRENGTH * strength
            + W_COVERAGE * coverage
            + W_SPECIFICITY * specificity
        )
        out[gid] = {
            "id": gid,
            "score": round(score, 4),
            "prevalence": round(prevalence, 4),
            "strength": round(strength, 4),
            "coverage": round(coverage, 4),
            "specificity": spec,
            "albums": album_counts[gid],
        }
    return out


def detect_eras(
    albums: list[dict[str, Any]], *, vocab: Any
) -> list[list[dict[str, Any]]]:
    """Sustained stylistic periods: contiguous studio-album runs by dominant family.

    Studio albums are ordered chronologically (unknown years last). A new era
    starts when the dominant family changes and the new family holds for at
    least ``MIN_ERA_ALBUMS`` consecutive albums. Returns a list of album lists
    (only eras with >= MIN_ERA_ALBUMS albums are useful to the caller).
    """
    studio = [a for a in (albums or []) if _album_weight(a.get("kind")) > 0]
    if len(studio) < MIN_ERA_ALBUMS:
        return []
    studio = sorted(
        studio,
        key=lambda a: (
            int(a.get("year") or 0) <= 0,
            int(a.get("year") or 0) or 9999,
            str(a.get("album") or "").casefold(),
        ),
    )

    def _dominant_family(album: dict[str, Any]) -> str:
        weights: dict[str, float] = defaultdict(float)
        for item in _album_genres(album):
            fam = _family_of(vocab, str(item.get("id") or ""))
            if fam:
                weights[fam] += float(item.get("coverage", 1.0) or 1.0)
        if not weights:
            return ""
        return max(weights.items(), key=lambda kv: (kv[1], kv[0]))[0]

    families = [_dominant_family(a) for a in studio]
    eras: list[list[dict[str, Any]]] = []
    start = 0
    for i in range(1, len(studio) + 1):
        if i == len(studio) or (families[i] and families[start] and families[i] != families[start]):
            run = studio[start:i]
            if len(run) >= MIN_ERA_ALBUMS:
                eras.append(run)
            start = i
    return eras


def select_artist_genres(
    albums: list[dict[str, Any]],
    *,
    vocab: Any,
    top_n: int = 3,
    min_score: float = DEFAULT_MIN_SCORE,
    min_prevalence: float = DEFAULT_MIN_PREVALENCE,
) -> dict[str, Any]:
    """Up to ``top_n`` representative genres for an artist, plus its eras.

    Returns ``{"genres": [{"id", "score", "prevalence", ..., "era"}], "eras": n}``.
    """
    scores = score_genres(albums, vocab=vocab)
    if not scores:
        return {"genres": [], "eras": 0}

    eras = detect_eras(albums, vocab=vocab)
    era_boost: dict[str, float] = {}
    for era in eras:
        era_scores = score_genres(era, vocab=vocab)
        best = sorted(era_scores.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        for gid, metrics in best[:1]:
            # An era's strongest genre is a representative of that period even
            # when a bigger period dominates the catalogue-wide prevalence.
            if metrics["score"] > era_boost.get(gid, 0.0):
                era_boost[gid] = metrics["score"]

    def _qualifies(m: dict[str, Any]) -> bool:
        if m["score"] < min_score:
            return False
        if m["prevalence"] >= min_prevalence:
            return True
        # Directly evidenced, distinctive subgenre = short but defining period.
        return (
            int(m["specificity"]) >= DISTINCTIVE_SPECIFICITY
            and float(m["strength"]) >= DISTINCTIVE_STRENGTH
        )

    candidates = []
    for gid, m in scores.items():
        row = dict(m)
        row["era"] = gid in era_boost
        row["rank_score"] = max(m["score"], era_boost.get(gid, 0.0))
        candidates.append(row)
    candidates.sort(key=lambda r: (-r["rank_score"], r["id"]))

    selected: list[dict[str, Any]] = []
    dropped_ancestors: set[str] = set()
    for row in candidates:
        if len(selected) >= max(1, int(top_n or 3)):
            break
        gid = row["id"]
        if gid in dropped_ancestors:
            continue
        qualifies = _qualifies(row) or row["era"]
        if not qualifies:
            continue
        selected.append(row)
        dropped_ancestors |= _ancestors_of(vocab, gid)

    return {"genres": selected, "eras": len(eras)}
