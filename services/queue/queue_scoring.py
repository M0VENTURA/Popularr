"""Queue scoring module.

Core Soulseek candidate scoring algorithms for matching queue items
against search results from the Soulseek network.

Key Functions:
    - _score_soulseek_candidate(): Compute a match score (0.0-1.0) between
      a queue item and a potential Soulseek search result.
    - _tokenize_meaningful(): Tokenize text for scoring, removing
      stopwords and short tokens.

Architecture:
    Uses ``helpers.normalization_service`` for all text normalization.
    No duplicated logic. Pure scoring functions with no side effects.
"""

from __future__ import annotations

import os
import logging
import re

from helpers.normalization_service import (
    normalize_string,
    normalize_artist,
    normalize_album,
    normalize_core_title,
    normalize_core_filename,
    edition_annotations_compatible,
    queue_duration_seconds,
)

from services.queue.queue_matching_config import TRACK_NUMBER_PREFIX_RE, SOULSEEK_UID_SUFFIX_RE

logger = logging.getLogger(__name__)


# =============================================================================
# ✅ TOKENIZATION
# =============================================================================

def _tokenize_meaningful(value: str):
    """
    Tokenizer used for scoring.

    Removes:
    - punctuation (via normalize_string)
    - short tokens
    - common stopwords
    """
    stop_words = {"the", "and", "of", "a", "an", "to", "in", "on", "for", "with"}

    normalized = normalize_string(value)

    def _is_cjk(token: str) -> bool:
        # Hangul syllables (AC00–D7AF), Hangul Jamo (1100–11FF), CJK
        # ideographs (4E00–9FFF, 3400–4DBF), Hiragana/Katakana (3040–30FF),
        # CJK punctuation block (3000–303F).
        return any(
            (0xAC00 <= ord(ch) <= 0xD7AF)
            or (0x1100 <= ord(ch) <= 0x11FF)
            or (0x3130 <= ord(ch) <= 0x318F)
            or (0x4E00 <= ord(ch) <= 0x9FFF)
            or (0x3400 <= ord(ch) <= 0x4DBF)
            or (0x3040 <= ord(ch) <= 0x30FF)
            for ch in token
        )

    return [
        t for t in normalized.split()
        if (len(t) >= 3 or _is_cjk(t)) and t not in stop_words
    ]


# =============================================================================
# ✅ NORMALIZATION PHASE
# =============================================================================

def _artist_norms(value: str) -> list[str]:
    raw = str(value or "").strip()
    if not raw:
        return []
    try:
        from services.metadata.artist_alias_service import get_artist_match_names

        names = get_artist_match_names(
            raw,
            include_musicbrainz=True,
            allow_network=True,
            require_known_mbid=True,
        )
    except Exception:
        names = [raw]
    out: list[str] = []
    for name in names or [raw]:
        normalized = normalize_artist(name)
        if normalized and normalized not in out:
            out.append(normalized)
    return out


def _normalize_inputs(filename: str, queue_item: dict):
    """
    Normalize all reusable inputs ONCE.
    """
    norm_filename = filename.replace("\\", "/")
    basename = os.path.basename(norm_filename)

    return {
        "norm_filename": norm_filename,
        "filename_norm": normalize_string(norm_filename),
        "basename": basename,
        "basename_norm": normalize_string(basename),
        "artist_norm": normalize_artist(queue_item.get("artist")),
        "album_artist_norm": normalize_artist(queue_item.get("album_artist")),
        "artist_norms": _artist_norms(queue_item.get("artist")),
        "album_artist_norms": _artist_norms(queue_item.get("album_artist")),
        "title_norm": normalize_string(queue_item.get("title")),
        "album_norm": normalize_album(queue_item.get("album")),
    }


# =============================================================================
# ✅ MAIN SCORER
# =============================================================================

def _score_soulseek_candidate(filename, queue_item, candidate_duration=None):

    norm = _normalize_inputs(filename, queue_item)

    # An edition-annotated track ("Valhalla (Epic Edition)") must never score
    # against the plain "Valhalla" queue item — normalize_core_title strips
    # brackets, so without this gate the wrong variant would be downloaded.
    # Strip the extension so the trailing "(Epic Edition)" annotation is still
    # extractable from the candidate path.
    queue_title = queue_item.get("title") or ""
    if queue_title and not edition_annotations_compatible(
        queue_title, os.path.splitext(filename)[0]
    ):
        return 0.0

    basename = norm["basename"]
    basename_norm = norm["basename_norm"]
    filename_norm = norm["filename_norm"]

    artist_norm = norm["artist_norm"]
    album_artist_norm = norm["album_artist_norm"]
    artist_norms = norm.get("artist_norms") or ([artist_norm] if artist_norm else [])
    album_artist_norms = norm.get("album_artist_norms") or (
        [album_artist_norm] if album_artist_norm else []
    )
    title_norm = norm["title_norm"]
    album_norm = norm["album_norm"]

    if not artist_norms or not title_norm:
        return 0.0

    # ------------------------------------------------------------------
    # Core normalization (strict comparison strings)
    # ------------------------------------------------------------------

    raw_basename = _strip_prefix_and_uid(basename)

    core_basename_norm = normalize_core_filename(raw_basename)
    core_title_norm = normalize_core_title(queue_item.get("title"))

    _contraction_re = re.compile(r"\b([a-z]+)\s+(s|t|m|re|ve|ll|d)\b")

    def _collapsed(value: str) -> str:
        return _contraction_re.sub(r"\1\2", value or "")

    title_tokens = set(_tokenize_meaningful(_collapsed(core_title_norm)))
    basename_tokens = set(_tokenize_meaningful(_collapsed(core_basename_norm)))

    if not title_tokens:
        return 0.0

    # ⚠️ ALL MEANINGFUL TITLE WORDS MUST BE PRESENT. Half-overlap accepted
    # "Manntra - 04 - Dance" for "Dance Macabre" (1 of 2 words matched).
    if not title_tokens.issubset(basename_tokens):
        return 0.0
    token_ratio = 1.0

    # ------------------------------------------------------------------
    # Similarity scoring
    # ------------------------------------------------------------------

    artist_match = any(
        name in basename_norm
        for name in [*artist_norms, *album_artist_norms]
        if name
    )

    title_norm_col = _collapsed(title_norm)
    basename_norm_col = _collapsed(basename_norm)
    title_match = bool(
        title_norm_col
        and f" {title_norm_col} " in f" {basename_norm_col} "
    )

    artist_sim = 1.0 if artist_match else 0.0
    title_sim = 1.0 if title_match else token_ratio

    score = (artist_sim * 0.45) + (title_sim * 0.55)

    # ------------------------------------------------------------------
    # Boosts
    # ------------------------------------------------------------------

    if artist_match and title_match:
        score += 0.15

    if album_norm and album_norm in filename_norm:
        score += 0.25

    # ------------------------------------------------------------------
    # Orphan-token penalty
    # ------------------------------------------------------------------

    explained = (
        set(_tokenize_meaningful(artist_norm))
        | {tok for name in artist_norms for tok in _tokenize_meaningful(name)}
        | set(_tokenize_meaningful(core_title_norm))
        | set(_tokenize_meaningful(album_norm or ""))
    )

    full_tokens = set(_tokenize_meaningful(basename_norm))

    orphan_tokens = [t for t in full_tokens if t not in explained]

    if len(orphan_tokens) >= 2:
        score -= 0.3

    # ------------------------------------------------------------------
    # Duration scoring (legacy parity: graduated boosts/penalties).
    # ------------------------------------------------------------------
    expected_duration = queue_duration_seconds(queue_item.get("duration"))
    candidate_duration = queue_duration_seconds(candidate_duration)
    
    if expected_duration and candidate_duration:
        duration_diff = abs(expected_duration - candidate_duration)
        if duration_diff <= 2:
            score += 0.22
        elif duration_diff <= 5:
            score += 0.12
        elif duration_diff <= 10:
            score -= 0.05
        elif duration_diff <= 30:
            score -= 0.15
        else:
            score -= 0.25
    elif expected_duration and not candidate_duration:
        # Missing/zero candidate length → moderate negative penalty so a
        # same-named different-length track is not accepted without evidence.
        score -= 0.15

    # ------------------------------------------------------------------
    # Final clamp
    # ------------------------------------------------------------------

    score = max(0.0, min(1.0, score))

    logger.debug(
        "Queue scorer: '%s' → %.2f",
        os.path.basename(filename),
        score,
    )

    return score


# =============================================================================
# ✅ FILESYSTEM HELPERS (NOT normalization_service)
# =============================================================================

def _strip_prefix_and_uid(basename: str):
    return SOULSEEK_UID_SUFFIX_RE.sub(
        "", TRACK_NUMBER_PREFIX_RE.sub("", basename)
    )
