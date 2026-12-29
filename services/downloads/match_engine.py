"""Download Match Engine

This module provides sophisticated matching algorithms for comparing downloaded
file folders against known music releases from sources like MusicBrainz.

Key Responsibilities:
    - Token-based text normalization and comparison
    - Multi-factor scoring (track count, title similarity, order consistency)
    - Folder-to-release match quality assessment
    
Scoring Algorithm:
    The engine uses a weighted combination of three factors:
    
    1. Track Count Match (30% weight)
       - Exact count = 1.0
       - Close count (≥80% ratio) = 0.5
       - Otherwise = 0.0
    
    2. Title Similarity (50% weight)
       - Uses SequenceMatcher for fuzzy string comparison
       - Averages similarity across all track pairs
    
    3. Track Order Consistency (20% weight)
       - Rewards matches that preserve original track ordering
       - Penalizes shuffled or reordered tracks
    
Architecture:
    This module is purely algorithmic - no database access or API calls.
    It receives normalized track data and returns match scores.
    
    Called by: services/downloads/download_matching_service.py
    Calls: helpers.normalization_service (for text normalization)
           services.queue.queue_scoring (for unified tokenization)
"""

from __future__ import annotations

import os
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

import structlog

from helpers.normalization_service import (
    edition_annotations_compatible, 
    normalize_match_text,
    normalize_core_filename,
    normalize_string,
    split_artist_credit,
    strip_brackets,
    title_matching_variants,
)
from services.downloads.download_matching_service import get_release_tracks
from services.queue.queue_scoring import _tokenize_meaningful

logger = structlog.get_logger(__name__)


def _seq_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _token_overlap_score(a: str, b: str) -> float:
    """Return token overlap score using the unified CJK-aware tokenizer."""
    a_tokens = set(_tokenize_meaningful(a))
    b_tokens = set(_tokenize_meaningful(b))

    if not a_tokens or not b_tokens:
        return 0.0

    return len(a_tokens & b_tokens) / len(a_tokens | b_tokens)


def score_folder_match(
    folder_tracks: List[Dict[str, Any]],
    release_tracks: List[Dict[str, Any]],
) -> Tuple[float, Dict[str, Any]]:
    """Score how well a folder's tracks match a release."""
    if not release_tracks:
        return 0.0, {}

    folder_tracks = folder_tracks or []

    scores: List[Tuple[str, float, float]] = []
    details: Dict[str, Any] = {}

    # -------------------------------------------------------------------------
    # Score 1: Track count match
    # -------------------------------------------------------------------------

    folder_count = len(folder_tracks)
    release_count = len(release_tracks)

    if folder_count == release_count:
        count_score = 1.0
    elif folder_count > 0 and release_count > 0:
        ratio = min(folder_count, release_count) / max(folder_count, release_count)
        count_score = 0.5 if ratio >= 0.8 else 0.0
    else:
        count_score = 0.0

    scores.append(("count_match", count_score, 0.3))

    details["track_count_match"] = {
        "folder": folder_count,
        "release": release_count,
        "score": count_score,
    }

    # -------------------------------------------------------------------------
    # Score 2: Title similarity
    # -------------------------------------------------------------------------

    title_matches: List[Dict[str, Any]] = []

    if folder_tracks and release_tracks:
        for i, folder_track in enumerate(folder_tracks):
            folder_title = folder_track.get("title") or folder_track.get("file") or ""

            best_sim = 0.0
            best_match_idx = -1

            for j, release_track in enumerate(release_tracks):
                release_title = release_track.get("title") or ""
                sim = _best_title_similarity(folder_title, release_title)

                if sim > best_sim:
                    best_sim = sim
                    best_match_idx = j

            title_matches.append(
                {
                    "folder_idx": i,
                    "folder_title": folder_title or "Unknown",
                    "best_match_idx": best_match_idx,
                    "release_title": (
                        release_tracks[best_match_idx].get("title", "")
                        if best_match_idx >= 0
                        else ""
                    ),
                    "similarity": best_sim,
                }
            )

        avg_title_score = (
            sum(match["similarity"] for match in title_matches) / len(title_matches)
            if title_matches
            else 0.0
        )

        title_score = avg_title_score if avg_title_score >= 0.6 else 0.0
    else:
        title_score = 0.0

    scores.append(("title_similarity", title_score, 0.5))
    details["title_matches"] = title_matches

    # -------------------------------------------------------------------------
    # Score 3: Track order consistency
    # -------------------------------------------------------------------------

    order_score = 1.0
    mismatches = 0

    has_track_numbers = any(
        track.get("track_number") or track.get("track") or track.get("number")
        for track in folder_tracks
    )

    if has_track_numbers and release_tracks:
        for folder_track in folder_tracks:
            track_num = (
                folder_track.get("track_number")
                or folder_track.get("track")
                or folder_track.get("number")
            )

            if not track_num:
                continue

            try:
                expected_idx = int(str(track_num).split("/")[0]) - 1

                if expected_idx < 0 or expected_idx >= len(release_tracks):
                    continue

                expected_title = release_tracks[expected_idx].get("title", "")
                actual_title = folder_track.get("title") or folder_track.get("file") or ""

                if expected_title and actual_title:
                    sim = _best_title_similarity(actual_title, expected_title)
                    if sim < 0.6:
                        mismatches += 1

            except (ValueError, TypeError, IndexError):
                continue

        if mismatches > 0 and folder_tracks:
            order_score = max(0.3, 1.0 - (mismatches / len(folder_tracks)))

    scores.append(("track_order", order_score, 0.2))

    details["track_order"] = {
        "mismatches": mismatches,
        "score": order_score,
    }

    total_score = sum(score * weight for _, score, weight in scores)

    details["weighted_scores"] = {
        name: {
            "score": score,
            "weight": weight,
        }
        for name, score, weight in scores
    }

    return total_score, details


def _filename_title_norms(title: str) -> list[str]:
    """Normalized filename-comparable forms of a queue title.

    Includes medley sides (``A / B``), bracketed aliases (``멋 (The Real)`` ->
    ``The Real``), and treats dots as word separators so ``F.O.A.D.`` matches
    the filename token sequence ``f o a d``. Also keeps the full normalized
    title and the ``normalize_core_filename`` form so ``&`` vs ``and`` and
    parenthetical subtitles compare consistently with filename paths.
    """
    out: list[str] = []

    def _add_parts(value: str) -> None:
        normalized = re.sub(r"\.", " ", value)
        normalized = " ".join(normalized.split())
        if normalized and normalized not in out:
            out.append(normalized)
        folded = _fold_homoglyphs(normalized)
        if folded and folded not in out:
            out.append(folded)

    direct_norm = normalize_match_text(strip_brackets(title))
    _add_parts(direct_norm)
    _add_parts(normalize_core_filename(title))
    _add_parts(normalize_string(title))
    for raw in title_matching_variants(title):
        _add_parts(normalize_match_text(strip_brackets(raw)))
        _add_parts(normalize_core_filename(raw))
        _add_parts(normalize_string(raw))
    return out


def _fold_homoglyphs(value: str) -> str:
    return str(value or "").translate(str.maketrans({"0": "o"}))


def _filename_path_norms(file_path: str) -> list[str]:
    """Normalized forms of the candidate basename for filename matching.

    ``normalize_core_filename`` strips bracketed text, which is right for
    edition annotations but wrong when the brackets are part of the song title
    (``Watercolor Eyes (From ...)``). Keep all three views so a bracketed
    subtitle and ``&``/``and`` differences can both match.
    """
    base = os.path.basename(str(file_path or ""))
    stem = os.path.splitext(base)[0]
    out: list[str] = []
    for value in (
        normalize_core_filename(base),
        normalize_string(stem),
        normalize_match_text(stem),
    ):
        normalized = " ".join(str(value or "").split())
        if normalized and normalized not in out:
            out.append(normalized)
        folded = _fold_homoglyphs(normalized)
        if folded and folded not in out:
            out.append(folded)
    return out


def _filename_artist_candidates(artist: str, album_artist: str) -> list[str]:
    """Whole credit, each credited participant, and known artist aliases."""
    out: list[str] = []
    for value in (artist, album_artist):
        raw = str(value or "").strip()
        if not raw:
            continue
        try:
            from services.metadata.artist_alias_service import get_artist_match_names

            expanded = get_artist_match_names(
                raw,
                include_musicbrainz=True,
                allow_network=True,
                require_known_mbid=True,
            )
        except Exception:
            expanded = [raw]
        for name in expanded or [raw]:
            for candidate in [name, *split_artist_credit(name)]:
                normalized = normalize_match_text(candidate)
                if normalized and normalized not in out:
                    out.append(normalized)
    return out


def filename_evidence(
    file_path: str,
    queue_item: Dict[str, Any],
    ) -> tuple[bool, bool]:
    """``(filename_matches, title_confirmed_by_filename)`` for a queue item.

    ⚠️ WHY THIS EXISTS AS A SECOND RETURN VALUE. ``filename_matches_queue_item``
    answers a yes/no, which is what the acceptance path wants. But the METADATA
    matcher needs to know something finer: when a file's TITLE TAG is wrong, does
    the FILENAME independently confirm the right song?

    Reported: Adele — "Someone Like You (ESQUIRE vs. OFFbeat remix)" was
    discarded with *"Different song — the file is titled 'Greatest Hits 2012'"*.
    The file's title tag was literally the ALBUM name (a mis-tagged rip), while
    the filename read ``34.Someone Like You [ESQUIRE vs. OFFBeat Remix].mp3`` —
    an exact match for the queue item. The tag was wrong, the download was right.

    ``title_confirmed_by_filename`` is deliberately STRICTER than an overall
    filename match: it requires the queue TITLE to be present in the filename
    (or to score ≥0.85 similarity against it). A folder name matching the album,
    or a loose artist coincidence, is not evidence about the song.
    """
    if not file_path or not queue_item:
        return False, False

    matches = filename_matches_queue_item(file_path, queue_item)
    if not matches:
        return False, False

    title = str(queue_item.get("title") or "").strip()
    if not title:
        return True, False

    title_norms = _filename_title_norms(title)
    path_norms = _filename_path_norms(file_path)
    if not title_norms or not path_norms:
        return True, False

    _contraction_re = re.compile(r"\b([a-z]+)\s+(s|t|m|re|ve|ll|d)\b")
    for path_norm in path_norms:
        path_norm_col = _contraction_re.sub(r"\1\2", path_norm)
        for title_norm in title_norms:
            if _title_token_confirmed(title_norm, path_norm):
                return True, True
            title_norm_col = _contraction_re.sub(r"\1\2", title_norm)
            if title_norm_col != title_norm and _title_token_confirmed(
                title_norm_col, path_norm_col
            ):
                return True, True
            score = max(
                _seq_ratio(title_norm, path_norm),
                _token_overlap_score(title_norm, path_norm),
                _seq_ratio(title_norm_col, path_norm_col),
                _token_overlap_score(title_norm_col, path_norm_col),
            )
            if score >= 0.85:
                return True, True
    return True, False


def _title_token_confirmed(title_norm: str, path_norm: str) -> bool:
    """True when the filename names this title as one COMPLETE word sequence.

    ⚠️ WORD-BOUNDED, NOT A BARE SUBSTRING. A plain ``title in path`` is unsafe for
    short titles: "One" is a substring of "Someone" and of "One of These Nights".
    Requiring the match to sit on token boundaries is both safer AND more
    permissive than a length floor:

    * ``"mama"`` survives — it appears as the whole last token of
      ``spice girls greatest hits 04 mama`` — which a 5-character minimum
      wrongly rejected (the reported Spice Girls case);
    * ``"one"`` does NOT match ``someone like you``, because it is not bounded by
      separators there.
    """
    if not title_norm or not path_norm:
        return False
    # Both sides went through normalize_match_text, which turns punctuation into
    # spaces, so a whitespace-padded comparison is a token-boundary comparison.
    return f" {title_norm} " in f" {path_norm} "


#: A title shorter than this is only accepted on a whole-token match (see
#: ``_title_token_confirmed``) or a high similarity score — never on a bare
#: substring. Kept for callers that still want the raw length signal.
_MIN_FILENAME_TITLE_CHARS = 5


def filename_matches_queue_item(
    file_path: str,
    queue_item: Dict[str, Any],
    threshold: float = 0.65,
) -> bool:
    """Determine whether a downloaded filename/path appears to match a queue item."""
    if not file_path or not queue_item:
        return False

    artist = queue_item.get("artist") or ""
    album_artist = queue_item.get("album_artist") or ""
    title = queue_item.get("title") or ""

    if not edition_annotations_compatible(title, os.path.splitext(file_path)[0]):
        return False

    artist_norm = normalize_match_text(artist)
    album_artist_norm = normalize_match_text(album_artist)
    # The gate above already proved both sides carry the SAME edition
    # annotation (or neither), so it carries no discriminating information
    # here. It MUST be dropped from this side too: ``normalize_core_filename``
    # strips brackets from the FILENAME, while ``normalize_match_text`` only
    # turns them into spaces and keeps the words. Without this the score
    # compared "valhalla epic edition" against "feuerschwanz valhalla" and an
    # edition download could never match its OWN queue item.
    title_norms = _filename_title_norms(title)
    path_norms = _filename_path_norms(file_path)

    if not title_norms or not path_norms:
        return False

    _contraction_re = re.compile(r"\b([a-z]+)\s+(s|t|m|re|ve|ll|d)\b")

    artist_candidates = _filename_artist_candidates(artist, album_artist)

    title_in_path = False
    title_score = 0.0
    for title_norm in title_norms:
        title_norm_col = _contraction_re.sub(r"\1\2", title_norm)
        for path_norm in path_norms:
            path_norm_col = _contraction_re.sub(r"\1\2", path_norm)
            confirmed = (
                _title_token_confirmed(title_norm, path_norm)
                or _title_token_confirmed(title_norm_col, path_norm_col)
            )
            if confirmed:
                title_in_path = True
            title_score = max(
                title_score,
                _seq_ratio(title_norm, path_norm),
                _seq_ratio(title_norm_col, path_norm_col),
                _token_overlap_score(title_norm, path_norm),
                _token_overlap_score(title_norm_col, path_norm_col),
                1.0 if confirmed else 0.0,
            )

    artist_score = 0.0
    for candidate in artist_candidates:
        for path_norm in path_norms:
            candidate_score = max(
                _seq_ratio(candidate, path_norm),
                _token_overlap_score(candidate, path_norm),
                1.0 if candidate in path_norm else 0.0,
            )
            artist_score = max(artist_score, candidate_score)

    if title_in_path and any(
        candidate in path_norm
        for candidate in artist_candidates
        for path_norm in path_norms
    ):
        return True

    if title_score >= 0.80 and artist_score >= 0.35:
        return True

    # LENIENCY: If title matches exceptionally well, accept it even if artist is missing
    # from the filename (e.g. "01 - Breathe.mp3" in an album folder)
    if title_in_path or title_score >= 0.85:
        return True

    combined = (title_score * 0.70) + (artist_score * 0.30)
    return combined >= threshold


def _best_title_similarity(folder_title: str, release_title: str) -> float:
    folder_norm = normalize_match_text(folder_title or "")
    release_norm = normalize_match_text(release_title or "")

    if not folder_norm or not release_norm:
        return 0.0

    if folder_norm == release_norm:
        return 1.0

    if (
        f" {folder_norm} " in f" {release_norm} "
        or f" {release_norm} " in f" {folder_norm} "
    ):
        return 0.9

    return max(
        _seq_ratio(folder_norm, release_norm),
        _token_overlap_score(folder_norm, release_norm),
    )


def suggest_auto_match(
    folder_artist: str,
    folder_album: str,
    candidates: List[Dict[str, Any]],
    folder_tracks: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Automatically suggest the best release candidate if confidence is high enough."""
    if not candidates or not folder_tracks:
        return None

    best_candidate = None
    best_score = 0.0
    best_details: Dict[str, Any] = {}

    folder_artist_norm = normalize_match_text(folder_artist or "")
    folder_album_norm = normalize_match_text(folder_album or "")

    for candidate in candidates:
        release_id = candidate.get("id") or candidate.get("release_id")

        if not release_id:
            continue

        release_tracks = get_release_tracks(
            release_id,
            candidate.get("source", "musicbrainz"),
        )

        if not release_tracks:
            continue

        score, details = score_folder_match(folder_tracks, release_tracks)

        candidate_artist_norm = normalize_match_text(
            candidate.get("artist")
            or candidate.get("artist_name")
            or ""
        )

        candidate_album_norm = normalize_match_text(
            candidate.get("title")
            or candidate.get("album")
            or ""
        )

        if folder_artist_norm and candidate_artist_norm:
            artist_score = max(
                _seq_ratio(folder_artist_norm, candidate_artist_norm),
                _token_overlap_score(folder_artist_norm, candidate_artist_norm),
                1.0 if folder_artist_norm == candidate_artist_norm else 0.0,
            )

            if artist_score >= 0.8:
                score += 0.05

        if folder_album_norm and candidate_album_norm:
            album_score = max(
                _seq_ratio(folder_album_norm, candidate_album_norm),
                _token_overlap_score(folder_album_norm, candidate_album_norm),
                1.0 if folder_album_norm == candidate_album_norm else 0.0,
            )

            if album_score >= 0.8:
                score += 0.05

        score = min(score, 1.0)

        if score > best_score:
            best_score = score
            best_candidate = dict(candidate)
            best_details = details

    if best_score >= 0.75 and best_candidate:
        best_candidate["auto_match_confidence"] = best_score
        best_candidate["match_details"] = best_details

        logger.info(
            "Auto-match suggested",
            title=best_candidate.get("title") or best_candidate.get("album") or "Unknown",
            confidence=best_score,
        )

        return best_candidate

    logger.info("No high-confidence auto-match found", best_score=best_score)
    return None
