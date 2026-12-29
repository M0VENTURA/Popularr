"""
DOWNLOAD MATCHING SERVICE

Handles:
- Folder matching wrappers for queue/release matching
- MusicBrainz release match batch application
- MusicBrainz metadata prefetch after match assignment
- Optional release track expansion into queue rows
- Filename-to-queue-item matching for cleanup logic
- Folder/release scoring
- Auto-match suggestion logic

Architecture rules:
✅ Routes call this service
✅ This service may orchestrate DB updates and enrichment lookups
✅ MusicBrainz lookup stays in services.enrichment.musicbrainz_service
✅ Queue item creation is delegated to download_processing_service.add_to_queue
✅ Cleanup matching can call filename_matches_queue_item()
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

import structlog
from sqlalchemy import text

from api_clients.musicbrainz_http import MUSICBRAINZ_UUID_RE
from db.engine import db_session
from db.repositories.queue import (
    get_album_queue_tracks,
    get_queue_match_targets,
    get_queue_tracks_for_artists,
)
from db.repositories.tracks import find_library_track
from helpers.normalization_service import (
    edition_annotations_compatible,
    extract_track_disc,
    normalize_match_text,
)
from services.enrichment.musicbrainz_service import (
    MusicBrainzService,
    fetch_musicbrainz_release_metadata,
    fetch_release_metadata,
)

logger = structlog.get_logger(__name__)


def _is_valid_mbid(value: str | None) -> bool:
    if not value:
        return False
    return bool(MUSICBRAINZ_UUID_RE.match(str(value).strip()))


def select_best_musicbrainz_candidate(candidates: list[dict[str, Any]] | None) -> tuple[dict[str, Any] | None, str | None]:
    """Return the first valid MusicBrainz candidate from a candidate list."""
    if not candidates:
        return None, None

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        source = (candidate.get("source") or "").strip().lower()
        candidate_id = candidate.get("id")
        if source == "musicbrainz" and _is_valid_mbid(candidate_id):
            return candidate, str(candidate_id).strip()

    return None, None


_GENERIC_RELEASE_ARTISTS = frozenset({
    "various", "various artists", "va", "v/a", "unknown",
    "unidentified", "unidentified artist", "-", "compilation",
})


def resolve_release_artist(
    track_artist: str,
    album_artist: str = "",
    *,
    album: str = "",
) -> tuple[str, bool]:
    """The artist a release SEARCH must use, plus whether it is a compilation.

    On a Various Artists compilation the queue row's ``artist`` is the
    performer, so searching it never finds an album filed under "Various
    Artists". The album artist is the release scope and must win whenever it
    names a compilation (or the track credit is generic).
    """
    track = str(track_artist or "").strip()
    album_credit = str(album_artist or "").strip()
    track_is_generic = track.casefold() in _GENERIC_RELEASE_ARTISTS
    album_is_generic = album_credit.casefold() in _GENERIC_RELEASE_ARTISTS
    if album_credit and (album_is_generic or track_is_generic):
        return album_credit, True
    if album_is_generic and not album_credit:
        return album_credit, True
    return track or album_credit, album_is_generic


def match_folder_group_with_musicbrainz(
    folder_path: str,
    artist: str,
    album: str,
    allow_discogs_fallback: bool = False,
    *,
    album_artist: str = "",
) -> dict[str, Any]:
    """Resolve MusicBrainz release candidates for a folder/artist/album match."""
    if not album:
        return {"success": True, "candidates": []}

    try:
        service = MusicBrainzService(enabled=True)
        search_artist, is_compilation = resolve_release_artist(
            artist, album_artist, album=album
        )
        if not search_artist:
            return {"success": True, "candidates": []}
        # ⚠️ ``force_refresh=True``: this is an INTERACTIVE lookup.
        #
        # The scan remembers a confirmed "MusicBrainz has no release group for
        # this album" to stop re-spending two requests on it every pass. That is
        # the right trade for a scheduled scan, but wrong here — a user watching
        # a spinner may be retrying precisely because the album was recently
        # added to MusicBrainz, and serving them a cached "no" would look like a
        # broken button.
        groups = service.search_releasegroup_matches(
            search_artist, album, limit=5, force_refresh=True
        )
        candidates = []
        for group in groups:
            candidates.append(
                {
                    "id": group.get("id"),
                    "source": "musicbrainz",
                    "title": group.get("title"),
                    "artist": search_artist,
                    "compilation": is_compilation,
                    "date": (
                        group.get("first-release-date")
                        or group.get("first_release_date")
                        or group.get("date")
                    ),
                    "match_score": group.get("match_score"),
                }
            )
        return {"success": True, "candidates": candidates}
    except Exception as exc:
        logger.debug("MusicBrainz release-group lookup failed", error=str(exc))
        return {"success": False, "error": str(exc), "candidates": []}


def match_folder(folder_path: str, data: Dict[str, Any]) -> Any:
    return match_folder_group_with_musicbrainz(
        folder_path,
        data.get("artist", "") or "",
        data.get("album", "") or "",
        allow_discogs_fallback=False,
        album_artist=data.get("album_artist", "") or "",
    )


def auto_match_folder(folder_path: str, data: Dict[str, Any]) -> Any:
    return match_folder(folder_path, data)


#: A folder is treated as an ALBUM (worth an automatic recommendation) only when
#: it holds more than this many audio files — mirrors
#: ``musicbrainz_service._ALBUM_SIZED_TRACK_COUNT``. A single or EP is not worth
#: guessing at.
_AUTO_RECOMMEND_MIN_TRACKS = 6


def auto_recommend_folder_match(
    folder_path: str,
    *,
    artist: str = "",
    album: str = "",
    album_artist: str = "",
    audio_count: int = 0,
    folder_tracks: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """Recommend a release match for a folder with more than six audio files.

    READ-ONLY: it searches MusicBrainz, resolves each release-GROUP candidate to
    a concrete release (the tracklist endpoint and ``score_folder_match`` both
    need a release id, not a group id), scores the folder against each, and
    returns the best candidate that clears the shared 0.75 confidence bar.

    Nothing is associated or moved here — the caller stages the association and
    the user confirms the import.
    """
    try:
        count = int(audio_count or 0)
    except (TypeError, ValueError):
        count = 0
    tracks = [t for t in (folder_tracks or []) if isinstance(t, dict)]

    if count <= _AUTO_RECOMMEND_MIN_TRACKS:
        return {"success": True, "recommendation": None, "reason": "too_few_tracks"}
    if not str(album or "").strip():
        return {"success": True, "recommendation": None, "reason": "no_album"}

    result = match_folder_group_with_musicbrainz(
        folder_path, artist, album, album_artist=album_artist
    )
    candidates = [
        c for c in (result.get("candidates") or []) if isinstance(c, dict) and c.get("id")
    ]
    if not candidates:
        return {"success": True, "recommendation": None, "reason": "no_candidates"}

    try:
        from services.downloads.match_engine import suggest_auto_match
        from services.enrichment.musicbrainz_service import resolve_release_id
    except Exception as exc:
        return {"success": False, "error": str(exc), "recommendation": None}

    # Resolve GROUP -> concrete RELEASE. Keep the group id for the association
    # response, and point ``id`` at the concrete release so ``suggest_auto_match``
    # fetches the right tracklist.
    resolved: List[Dict[str, Any]] = []
    for candidate in candidates:
        group_id = str(candidate.get("id") or "").strip()
        item = dict(candidate)
        item["release_group_mbid"] = group_id
        concrete_id = ""
        try:
            concrete_id = str(
                resolve_release_id(group_id, expected_track_count=count) or ""
            ).strip()
        except Exception as exc:
            logger.debug("Release-group resolve failed", group_id=group_id, error=str(exc))
        if concrete_id:
            item["id"] = concrete_id
            item["release_id"] = concrete_id
        resolved.append(item)

    best = suggest_auto_match(artist, album, resolved, tracks)
    if not best:
        return {"success": True, "recommendation": None, "reason": "below_threshold"}

    release_id = str(best.get("release_id") or best.get("id") or "").strip()
    return {
        "success": True,
        "recommendation": {
            "release_mbid": release_id,
            "release_group_mbid": str(best.get("release_group_mbid") or "").strip(),
            "title": best.get("title") or best.get("album") or album,
            "artist": best.get("artist") or best.get("artist_name") or artist,
            "date": best.get("date") or "",
            "score": round(float(best.get("auto_match_confidence") or 0.0), 4),
            "match_details": best.get("match_details") or {},
            "audio_count": count,
        },
    }


def search_and_update_musicbrainz(
    queue_id: int, artist: str, title: str, album: str,
    album_artist: str = "",
) -> dict[str, Any]:
    """Search MusicBrainz for a release match and update the queue item metadata."""
    if not album:
        return {"success": False, "error": "No album provided"}

    # ⭐ THE SCAN WINS THE SHARED MUSICBRAINZ BUDGET. This is an AUTOMATIC match
    # for a queue row; the row can wait. Starting a release-group search while
    # a scan is running makes the scan's own calls queue behind it and is how
    # background work contributed to the 503s / circuit-breaker opens.
    try:
        from services.scanning.scan_activity import scan_is_running

        if scan_is_running():
            logger.info(
                "MusicBrainz queue match deferred while a scan is running",
                queue_id=queue_id,
            )
            return {
                "success": False,
                "deferred": True,
                "error": "A scan is running; MusicBrainz match deferred",
            }
    except Exception:
        pass

    try:
        match_result = match_folder_group_with_musicbrainz(
            "", artist, album, allow_discogs_fallback=False,
            album_artist=album_artist,
        )
        releases = match_result.get("candidates", []) if isinstance(match_result, dict) else []
        candidate, release_mbid = select_best_musicbrainz_candidate(releases)

        if not candidate or not release_mbid:
            return {"success": False, "error": "No MusicBrainz match found"}

        release_year = None
        if candidate.get("date"):
            release_year = str(candidate.get("date"))[:4]

        release_artist = candidate.get("artist") or artist
        cover_art_url = candidate.get("cover_art_url") or candidate.get("cover_art") or ""

        if not cover_art_url:
            try:
                from api_clients.coverartarchive import get_release_image_from_caa
                cover_art_url = get_release_image_from_caa(release_mbid) or ""
            except Exception as exc:
                logger.debug("Cover Art Archive lookup failed", queue_id=queue_id, error=str(exc))

        from db.repositories.queue import update_queue_item

        update_queue_item(
            queue_id,
            release_mbid=release_mbid,
            release_id=release_mbid,
            release_source="musicbrainz",
            release_year=release_year,
            album_artist=release_artist,
            cover_art_url=cover_art_url or None,
            status="matched",
        )

        return {
            "success": True,
            "queue_id": queue_id,
            "release_mbid": release_mbid,
            "release_year": release_year,
            "cover_art_url": cover_art_url or None,
        }
    except Exception as exc:
        logger.error("MusicBrainz auto-search failed", queue_id=queue_id, error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc)}


# =============================================================================
# Optional MusicBrainz cache compatibility
# =============================================================================
#
# The old cache imports were removed with the lossy cache path: release
# metadata is now cached losslessly inside ``fetch_musicbrainz_release_metadata``
# (``db/repositories/release_payload_cache.py``), which every caller already
# uses, so this module no longer needs a cache of its own.


# =============================================================================
# Optional Discogs track fetcher
# =============================================================================

try:
    from services.queue.queue_matching_service import (
        _fetch_discogs_tracks as fetch_discogs_tracks,
    )
except ImportError:
    fetch_discogs_tracks = None


# =============================================================================
# Small DB/helper utilities
# =============================================================================

def _row_get(row: Any, key: str, index: int, default: Any = None) -> Any:
    """Safely read either dict-like DB rows or tuple/list rows."""
    if row is None:
        return default
    if hasattr(row, "_mapping"):
        return row._mapping.get(key, default)
    if hasattr(row, "get"):
        return row.get(key, default)
    try:
        return row[index]
    except Exception:
        return default


def _extract_release_year(raw_year: Any) -> int | None:
    """Extract a 4-digit release year from MusicBrainz metadata."""
    if raw_year in (None, ""):
        return None
    match = re.search(r"(19|20)\d{2}", str(raw_year))
    if not match:
        return None
    try:
        return int(match.group(0))
    except Exception:
        return None


# =============================================================================
# MBID batch match application
# =============================================================================

_ALLOWED_RELEASE_UPDATES = {"album_artist", "album", "release_year"}
_ALLOWED_TRACK_UPDATES = {"artist", "title"}


def _prefetch_mbid_metadata_batch(
    mbid: str,
    queue_ids: List[int],
) -> None:
    """Fetch MusicBrainz release metadata and enrich already matched queue rows."""
    if not mbid or not queue_ids:
        return

    try:
        release_meta = fetch_release_metadata(mbid) or {}

        if not release_meta:
            logger.debug("No release metadata found for MBID", mbid=mbid)
            return

        release_artist = (release_meta.get("artist") or "").strip() or None
        release_title = (release_meta.get("release_title") or "").strip() or None
        release_year = _extract_release_year(release_meta.get("release_year"))

        tracks = release_meta.get("tracks") or []
        tracks_by_rec_mbid = {
            (track.get("recording_mbid") or track.get("id")): track
            for track in tracks
            if (track.get("recording_mbid") or track.get("id"))
        }

        release_updates: Dict[str, Any] = {}
        if release_artist:
            release_updates["album_artist"] = release_artist
        if release_title:
            release_updates["album"] = release_title
        if release_year is not None:
            release_updates["release_year"] = release_year

        # Filter strictly to prevent SQL injection via dynamic column mapping
        safe_release_updates = {k: v for k, v in release_updates.items() if k in _ALLOWED_RELEASE_UPDATES}

        try:
            with db_session() as session:
                if safe_release_updates:
                    ids_placeholders = ", ".join(f":qid{i}" for i in range(len(queue_ids)))
                    set_clause = ", ".join(f"{column} = :{column}" for column in safe_release_updates.keys())

                    session.execute(
                        text(f"""
                            UPDATE download_queue
                            SET {set_clause},
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id IN ({ids_placeholders})
                        """),
                        {
                            **{col: safe_release_updates[col] for col in safe_release_updates},
                            **{f"qid{i}": qid for i, qid in enumerate(queue_ids)},
                        },
                    )

                if tracks_by_rec_mbid:
                    ids_placeholders = ", ".join(f":qid{i}" for i in range(len(queue_ids)))
                    rows = session.execute(
                        text(f"""
                            SELECT id, recording_mbid
                            FROM download_queue
                            WHERE id IN ({ids_placeholders})
                        """),
                        {f"qid{i}": qid for i, qid in enumerate(queue_ids)},
                    ).fetchall()

                    for row in rows:
                        item_id = _row_get(row, "id", 0)
                        recording_mbid = (_row_get(row, "recording_mbid", 1, "") or "").strip()

                        if not item_id or not recording_mbid:
                            continue

                        track = tracks_by_rec_mbid.get(recording_mbid)
                        if not track:
                            continue

                        track_updates: Dict[str, Any] = {}
                        track_artist = (track.get("artist") or "").strip()
                        track_title = (track.get("title") or track.get("recording_title") or "").strip()

                        if track_artist:
                            track_updates["artist"] = track_artist
                        if track_title:
                            track_updates["title"] = track_title

                        safe_track_updates = {k: v for k, v in track_updates.items() if k in _ALLOWED_TRACK_UPDATES}
                        if not safe_track_updates:
                            continue

                        set_clause = ", ".join(f"{column} = :{column}" for column in safe_track_updates.keys())

                        session.execute(
                            text(f"""
                                UPDATE download_queue
                                SET {set_clause},
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE id = :item_id
                            """),
                            {
                                **{col: safe_track_updates[col] for col in safe_track_updates},
                                "item_id": item_id,
                            },
                        )

            logger.info("Prefetched MB metadata for MBID", mbid=mbid, count=len(queue_ids), fields=sorted(safe_release_updates.keys()))

        except Exception:
            raise

    except Exception as exc:
        logger.warning("Metadata prefetch failed for MBID", mbid=mbid, error=str(exc))


def _expand_release_tracks(
    mbid: str,
    artist_name: str,
    album_name: str,
) -> None:
    """Expand a MusicBrainz release into queue rows."""
    if not mbid:
        return

    try:
        from services.downloads.download_processing_service import add_to_queue

        release_data = fetch_release_metadata(mbid) or {}
        release_tracks = release_data.get("tracks") or []

        inferred_year_raw = release_data.get("release_year")
        inferred_year = (
            str(inferred_year_raw).strip()
            if inferred_year_raw not in (None, "")
            else None
        )

        added_tracks = 0

        for track in release_tracks:
            track_title = (track.get("title") or "").strip()
            if not track_title:
                continue

            track_artist = (track.get("artist") or artist_name or "").strip() or artist_name
            track_duration = track.get("duration")
            if track_duration:
                try:
                    track_duration = int(track_duration) // 1000
                except (TypeError, ValueError):
                    track_duration = None

            _track_metadata: dict[str, Any] = {}
            for _key in (
                "writer",
                "composer",
                "lyricist",
                "work_mbid",
                "work_title",
                "work_artist",
                "is_cover",
                "original_cover_artist",
                "isrc",
                "tracktotal",
                "release_track_mbid",
                "musicbrainz_genres",
                "artist_mbid",
            ):
                _val = track.get(_key)
                if _val not in (None, "", [], {}):
                    _track_metadata[_key] = _val
            if not _track_metadata.get("musicbrainz_genres") and track.get("mb_genres"):
                _genres = ", ".join(
                    str(g) for g in track["mb_genres"] if str(g).strip()
                )
                if _genres:
                    _track_metadata["musicbrainz_genres"] = _genres
            if _track_metadata.get("artist_mbid"):
                _track_metadata["musicbrainz_artistid"] = _track_metadata["artist_mbid"]

            result = add_to_queue(
                artist=track_artist,
                title=track_title,
                album=album_name,
                source="soulseek",
                album_artist=artist_name,
                release_mbid=mbid,
                release_id=mbid,
                release_source="musicbrainz",
                track_number=track.get("track_number"),
                disc_number=track.get("disc_number"),
                recording_mbid=track.get("recording_mbid") or track.get("id"),
                year=inferred_year,
                duration=track_duration,
                metadata=_track_metadata or None,
            )

            if result.get("success"):
                added_tracks += 1

        logger.info("Expanded MBID release tracks", mbid=mbid, added_tracks=added_tracks)

    except Exception as exc:
        logger.warning("Release expansion failed for MBID", mbid=mbid, error=str(exc))


# =============================================================================
# Release metadata / track lookups
# =============================================================================

def get_musicbrainz_release_metadata(
    release_id: str,
) -> Optional[Dict[str, Any]]:
    """Release metadata — now a thin pass-through to the ONE cached reference.

    ⚠️ THIS USED TO BE A SEPARATE CACHE PATH, AND IT WAS LOSSY.

    It read ``musicbrainz_release_tracks`` (8 content columns) and returned a
    hit EARLY, so a cached release permanently dropped ``artist_mbid``,
    ``release_track_mbid``, ``work_mbid``, ``writer``/``composer``/``lyricist``
    and the totals — the exact fields a download import reported as empty. It
    also wrote that table with ``DELETE ... WHERE release_id``, which wiped the
    download QUEUE's per-track rows for the same release.

    Caching now lives in ``fetch_musicbrainz_release_metadata`` (the function
    every caller already uses), on a lossless payload table separate from the
    queue's. This wrapper is kept only so existing callers and tests keep
    working; it performs no caching of its own.
    """
    if not release_id:
        return None
    return fetch_musicbrainz_release_metadata(release_id)


def get_release_tracks(
    release_id: str,
    source: str = "musicbrainz",
) -> List[Dict[str, Any]]:
    """Fetch full track listing for a MusicBrainz or Discogs release."""
    if not release_id:
        return []

    try:
        if source == "musicbrainz":
            metadata = get_musicbrainz_release_metadata(release_id)
            return metadata.get("tracks", []) if metadata else []

        if source == "discogs":
            if not fetch_discogs_tracks:
                logger.warning("Discogs track fetcher is not available")
                return []
            return fetch_discogs_tracks(release_id)

        logger.error("Unknown release source", source=source)
        return []

    except Exception as exc:
        logger.error("Error fetching release tracks", source=source, release_id=release_id, error=str(exc))
        return []


def get_musicbrainz_release_tracks(
    release_id: str,
    source: str = "musicbrainz",
) -> List[Dict[str, Any]]:
    """Backwards-compatible wrapper for legacy callers."""
    if not release_id:
        return []
    return get_release_tracks(release_id=release_id, source=source)


def _find_matching_queue_item(
    track: dict[str, Any],
    queue_items: list[dict[str, Any]],
    used_queue_ids: set[int],
    *,
    album: str = "",
) -> dict[str, Any] | None:
    """Match a release track against queue items.

    Identity is the TRACK TITLE (plus the release track's performer when the
    queue row stores one). The album is context, not identity: a row queued
    from another release must still satisfy this album's track, and on a
    Various Artists compilation the queue row's ``album_artist`` is often the
    performer rather than "Various Artists".

    A track NUMBER is only evidence inside the SAME album; across albums the
    same number is a different song, so cross-album candidates must match on
    the title.
    """
    track_title = track.get("title") or ""
    track_num, _ = extract_track_disc(str(track.get("track_number") or ""))
    title_norm = normalize_match_text(track_title)
    album_norm = normalize_match_text(album)
    track_artist_norm = normalize_match_text(track.get("artist") or "")

    def _artist_keys(value: str) -> set[str]:
        raw = str(value or "").strip()
        if not raw:
            return set()
        names = [raw]
        try:
            from services.metadata.artist_alias_service import get_artist_match_names

            names = get_artist_match_names(
                raw,
                include_musicbrainz=True,
                allow_network=True,
                require_known_mbid=True,
            ) or [raw]
        except Exception:
            names = [raw]
        return {normalize_match_text(name) for name in names if normalize_match_text(name)}

    track_artist_keys = _artist_keys(track.get("artist") or "")

    def _same_album(candidate: dict[str, Any]) -> bool:
        return bool(album_norm) and (
            normalize_match_text(candidate.get("album") or "") == album_norm
        )

    def _artist_matches(candidate: dict[str, Any]) -> bool:
        if not track_artist_norm:
            return True
        candidate_keys = _artist_keys(candidate.get("artist") or "") | _artist_keys(
            candidate.get("album_artist") or ""
        )
        return track_artist_norm in candidate_keys or bool(
            track_artist_keys & candidate_keys
        )

    # 1. Same album + same position (the strongest same-album evidence).
    if track_num is not None:
        for candidate in queue_items:
            if candidate.get("id") in used_queue_ids:
                continue
            if not _same_album(candidate):
                continue
            if not edition_annotations_compatible(
                track_title, candidate.get("title") or ""
            ):
                continue
            candidate_num, _ = extract_track_disc(str(candidate.get("track_number") or ""))
            if candidate_num == track_num:
                return candidate

    # 2. Exact title, preferring a candidate whose credit names the release's
    #    performer. This is the cross-album path (and the VA path).
    title_matches: list[dict[str, Any]] = []
    for candidate in queue_items:
        if candidate.get("id") in used_queue_ids:
            continue
        if not edition_annotations_compatible(
            track_title, candidate.get("title") or ""
        ):
            continue
        candidate_title_norm = normalize_match_text(candidate.get("title") or "")
        if candidate_title_norm and candidate_title_norm == title_norm:
            title_matches.append(candidate)

    if title_matches:
        for candidate in title_matches:
            if _artist_matches(candidate) or _same_album(candidate):
                return candidate
        # A generic compilation row ("Various Artists") still identifies the
        # track by title alone.
        return title_matches[0]

    return None


def _get_library_tracks_for_album(artist: str, album: str) -> dict[str, dict[str, Any]]:
    """Bulk fetch library tracks for an album to prevent N+1 queries."""
    tracks_by_norm_title = {}
    try:
        with db_session() as session:
            rows = session.execute(
                text("""
                    SELECT id, title, file_path, album 
                    FROM tracks 
                    WHERE (
                        LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                        OR LOWER(COALESCE(artist, '')) = LOWER(:artist)
                    )
                      AND LOWER(album) = LOWER(:album)
                """),
                {"artist": artist, "album": album}
            ).fetchall()
            for row in rows:
                title = row._mapping.get("title") or ""
                title_norm = normalize_match_text(title)
                if title_norm:
                    tracks_by_norm_title[title_norm] = dict(row._mapping)
    except Exception as exc:
        logger.debug("Failed to bulk fetch library tracks", error=str(exc))
    return tracks_by_norm_title


def get_release_tracks_with_status(
    artist: str,
    album: str,
    release_id: str,
    current_folder_files: list[str] | None = None,
) -> dict[str, Any]:
    """Return release tracks with queue/library status."""
    release_tracks = get_release_tracks(
        release_id=release_id,
        source="musicbrainz",
    )

    if not release_tracks:
        return {
            "success": False,
            "tracks": [],
            "summary": {},
        }

    queue_items = get_album_queue_tracks(
        artist=artist,
        album=album,
    )

    # A track queued from ANOTHER release (same performer + title, different
    # album) is still this album's track. The queue's own album/album-artist
    # fields are precisely what differ on a Various Artists compilation, so the
    # extra rows are merged here and matched by title/artist below.
    _release_artists = sorted({
        str(release_track.get("artist") or "").strip()
        for release_track in release_tracks
        if str(release_track.get("artist") or "").strip()
        and str(release_track.get("artist") or "").strip().casefold()
        != str(artist or "").strip().casefold()
    })
    if _release_artists:
        _seen_queue_ids = {str(item.get("id")) for item in queue_items}
        for extra_item in get_queue_tracks_for_artists(_release_artists):
            if str(extra_item.get("id")) in _seen_queue_ids:
                continue
            _seen_queue_ids.add(str(extra_item.get("id")))
            queue_items.append(extra_item)

    library_tracks_by_title = _get_library_tracks_for_album(artist, album)

    current_folder_files = [
        f.lower()
        for f in (current_folder_files or [])
    ]

    used_queue_ids: set[int] = set()
    tracks_with_status: list[dict[str, Any]] = []

    for track in release_tracks:
        status = "missing"
        status_details: dict[str, Any] = {}

        queue_item = _find_matching_queue_item(
            track,
            queue_items,
            used_queue_ids,
            album=album,
        )

        if queue_item:
            used_queue_ids.add(int(queue_item["id"]))
            status = "downloading"
            status_details = {
                "queue_id": queue_item.get("id"),
                "queue_status": queue_item.get("status"),
                "queue_title": queue_item.get("title"),
                "queue_track_number": queue_item.get("track_number"),
            }
        elif current_folder_files:
            track_title_norm = normalize_match_text(track.get("title") or "")
            for filename in current_folder_files:
                filename_norm = normalize_match_text(os.path.splitext(filename)[0])
                if track_title_norm and (
                    track_title_norm in filename_norm
                    or (len(filename_norm) >= 6 and filename_norm in track_title_norm)
                ):
                    status = "in_folder"
                    status_details = {"filename": filename}
                    break

        if status == "missing":
            track_title_norm = normalize_match_text(track.get("title") or "")
            library_track = library_tracks_by_title.get(track_title_norm)
            if not library_track:
                # Cross-album / VA fallback: the same performer + title may
                # already be owned on another release. ``find_library_track``
                # matches EITHER credit column and treats the album as a
                # preference, not identity.
                library_track = find_library_track(
                    artist=str(track.get("artist") or artist),
                    title=str(track.get("title") or ""),
                    album=None,
                    strict_album=False,
                )
            if library_track:
                status = "other_folder"
                status_details = {
                    "track_id": library_track.get("id"),
                    "file_path": library_track.get("file_path"),
                    "album": library_track.get("album"),
                }

        tracks_with_status.append(
            {
                **track,
                "status": status,
                "status_details": status_details,
            }
        )

    statuses = [track["status"] for track in tracks_with_status]

    return {
        "success": True,
        "summary": {
            "total": len(tracks_with_status),
            "downloading": statuses.count("downloading"),
            "in_folder": statuses.count("in_folder"),
            "other_folder": statuses.count("other_folder"),
            "missing": statuses.count("missing"),
        },
        "tracks": tracks_with_status,
    }


def apply_musicbrainz_match(data: dict[str, Any]) -> dict[str, Any]:
    """Apply a MusicBrainz release group match to all queue items for an artist/album."""
    artist = (data or {}).get("artist", "").strip()
    album = (data or {}).get("album", "").strip()
    release_group_id = (data or {}).get("release_group_id", "").strip()

    if not artist or not album or not release_group_id:
        return {"success": False, "error": "artist, album, and release_group_id are required"}

    try:
        from services.downloads.match_orchestrator import apply_mbid_match_batch

        queue_items = get_album_queue_tracks(artist, album)
        if not queue_items:
            return {"success": False, "error": "No queue items found for this artist/album"}

        queue_ids = [int(item["id"]) for item in queue_items if item.get("id")]

        result = apply_mbid_match_batch(
            queue_ids=queue_ids,
            new_mbid=release_group_id,
            new_artist=artist,
            new_album=album,
            expand_tracks=False,
        )

        return {
            "success": result.get("success", False),
            "processed": len(queue_ids),
            "total": len(queue_ids),
            "error": result.get("error"),
        }
    except Exception as exc:
        logger.error("apply_musicbrainz_match failed", error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc)}


def _is_safe_read_folder(folder_path: str) -> bool:
    """Validate a folder path strictly belongs to an allowed external download/torrent root."""
    if not folder_path:
        return False
    try:
        real_target = os.path.realpath(folder_path)
        if not os.path.isdir(real_target):
            return False

        allowed_roots = set()
        try:
            from services.downloads.download_scan_service import resolve_downloads_dir, resolve_torrents_dir
            d_dir = resolve_downloads_dir()
            if d_dir and os.path.isdir(d_dir):
                allowed_roots.add(os.path.realpath(d_dir))
                _parent = os.path.dirname(os.path.realpath(d_dir))
                for _cand in ("torrents", "Torrents", "TORRENTS"):
                    _sib = os.path.join(_parent, _cand)
                    if os.path.isdir(_sib):
                        allowed_roots.add(os.path.realpath(_sib))
            t_dir = resolve_torrents_dir()
            if t_dir and os.path.isdir(t_dir):
                allowed_roots.add(os.path.realpath(t_dir))
        except Exception:
            pass

        for allowed in allowed_roots:
            if os.path.commonpath([real_target, allowed]) == allowed:
                return True
    except Exception:
        return False
    return False


def get_release_status(data: dict[str, Any]) -> dict[str, Any]:
    """Get release tracks with queue/library status for a given artist/album/release."""
    artist = (data or {}).get("artist", "").strip()
    album = (data or {}).get("album", "").strip()
    release_id = (data or {}).get("release_group_id", "").strip()
    folder_path = (data or {}).get("folder_path", "").strip()

    if not artist or not album or not release_id:
        return {"success": False, "tracks": [], "summary": {}, "error": "artist, album, and release_group_id are required"}

    try:
        current_folder_files: list[str] = []
        if folder_path and _is_safe_read_folder(folder_path):
            current_folder_files = [
                f for f in os.listdir(folder_path)
                if os.path.isfile(os.path.join(folder_path, f))
            ]

        return get_release_tracks_with_status(
            artist=artist,
            album=album,
            release_id=release_id,
            current_folder_files=current_folder_files,
        )
    except Exception as exc:
        logger.error("get_release_status failed", error=str(exc), exc_info=True)
        return {"success": False, "tracks": [], "summary": {}, "error": str(exc)}
