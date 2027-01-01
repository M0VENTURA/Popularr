"""Download folder monitoring service.

Tracks physical download folders on disk and their metadata:
- Resolves folders to album/artist information.
- Checks folder groupings for MusicBrainz matches.
- Provides download folder contents for queue status display.

Uses ``services.infrastructure.filesystem_service`` for all disk I/O.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import structlog
from sqlalchemy import text

from db.engine import db_session
from helpers.config_helpers import get_supported_audio_formats
from services.infrastructure.filesystem_service import (
    _get_files_in_folder,
    get_folder_group_details,
    resolve_downloads_dir,
    resolve_original_archive_dir,
)
from services.metadata.release_service import get_active_releases_with_progress

logger = structlog.get_logger(__name__)

_MB_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_MUSIC_ROOT = os.environ.get("MUSIC_ROOT", "/music")

# ⚠️ NOT A LOCAL LIST. This used to be its own hardcoded set
# ``{.mp3, .flac, .m4a, .ogg, .wav, .aac, .wma}`` which drifted from the
# canonical ``config_helpers.get_supported_audio_formats()`` — and because this
# is what decides whether a downloads folder CONTAINS AUDIO at all, a folder
# holding only Opus or APE files was reported as an empty folder, or omitted
# entirely. One source of truth, imported.
SUPPORTED_AUDIO_FORMATS = get_supported_audio_formats()


# =============================================================================
# Security & Validation
# =============================================================================

def _get_safe_roots() -> tuple[set[str], set[str]]:
    """Return (allowed_roots, forbidden_roots) as absolute real paths."""
    allowed = set()
    forbidden = set()
    
    try:
        if _MUSIC_ROOT and os.path.isdir(_MUSIC_ROOT):
            forbidden.add(os.path.realpath(_MUSIC_ROOT))
            
        d_dir = resolve_downloads_dir()
        if d_dir and os.path.isdir(d_dir):
            allowed.add(os.path.realpath(d_dir))
            parent = os.path.dirname(os.path.realpath(d_dir))
            for cand in ("torrents", "Torrents", "TORRENTS"):
                sib = os.path.join(parent, cand)
                if os.path.isdir(sib):
                    allowed.add(os.path.realpath(sib))
    except Exception as exc:
        logger.debug("Failed to resolve safe roots", error=str(exc))
        
    return allowed, forbidden


def _is_safe_to_operate(path: str) -> bool:
    """Strictly verify a path is inside allowed directories and OUTSIDE forbidden ones."""
    if not path:
        return False
    try:
        real_target = os.path.realpath(path)
        allowed, forbidden = _get_safe_roots()
        
        # 1. Must never be inside forbidden roots
        for forb in forbidden:
            try:
                if os.path.commonpath([real_target, forb]) == forb:
                    return False
            except ValueError:
                pass
                
        # 2. Must be strictly inside an allowed root (and not the root itself)
        for allw in allowed:
            try:
                if os.path.commonpath([real_target, allw]) == allw and real_target != allw:
                    return True
            except ValueError:
                continue
                
        return False
    except Exception:
        return False


def _resolve_folder_abs(folder_path: str) -> tuple[str | None, str | None]:
    """Safely resolve folder path, returning (folder_abs, downloads_abs)."""
    try:
        folder_abs = os.path.realpath(folder_path or "")
        if not _is_safe_to_operate(folder_abs):
            return None, None
            
        downloads_dir = resolve_downloads_dir()
        downloads_abs = os.path.realpath(downloads_dir or "") if downloads_dir else None
        return folder_abs, downloads_abs
    except Exception:
        return None, None


# =============================================================================
# Core folder lookups
# =============================================================================

def get_folder_groups_with_musicbrainz() -> dict[str, Any]:
    """Combined folder groups including MusicBrainz releases."""
    try:
        releases = get_active_releases_with_progress()
        folder_groups = []

        for release in releases:
            folder = release.get("monitoring_folder_path") or release.get("monitoring_folder")
            if not folder:
                continue

            folder_groups.append({
                "type": "musicbrainz",
                "name": folder,
                "display_name": (
                    f"{release.get('release_title') or release.get('title') or 'Unknown'} "
                    f"({release.get('artist') or 'Unknown'} - {release.get('release_year') or 'Unknown'})"
                ),
                "release_id": release.get("release_id"),
                "total_tracks": release.get("total_tracks", 0),
                "discovered_count": release.get("discovered_count", 0),
                "organized_count": release.get("organized_count", 0),
                "finalized_count": release.get("finalized_count", 0),
                "progress_percent": release.get("progress_percent", 0),
                "status": release.get("status", "active"),
                "files": _get_files_in_folder(folder),
                "metadata": {
                    "artist": release.get("artist"),
                    "album": release.get("release_title") or release.get("title"),
                    "year": release.get("release_year"),
                    "source": "musicbrainz",
                },
            })

        return {
            "success": True,
            "count": len(folder_groups),
            "folder_groups": folder_groups,
        }

    except Exception as e:
        logger.error("Error getting folder groups", error=str(e), exc_info=True)
        return {"success": False, "error": str(e), "folder_groups": []}


def get_folder_groups() -> dict[str, Any]:
    return get_folder_groups_with_musicbrainz()


def get_folder_details(folder_path: str) -> dict[str, Any]:
    return get_folder_group_details(folder_path)


def cancel_folder(folder_path: str) -> dict[str, Any]:
    return cancel_folder_downloads(folder_path)


def _tracked_monitoring_folders() -> set[str]:
    tracked: set[str] = set()
    try:
        for release in get_active_releases_with_progress():
            folder = release.get("monitoring_folder_path") or release.get("monitoring_folder")
            if folder:
                tracked.add(os.path.normpath(str(folder)))
    except Exception as exc:
        logger.debug("Tracked-folder lookup failed", error=str(exc))
    return tracked


#: ``download_queue`` imported paths, cached with the same TTL as the library
#: index: auto-delete and the folders panel both read it on every pass/poll.
_imported_paths_lock = threading.Lock()
_imported_paths_cache: dict[str, Any] = {"at": 0.0, "value": None}


def _imported_source_paths() -> set[str]:
    ttl = _LIBRARY_INDEX_TTL_SECONDS
    if ttl > 0:
        with _imported_paths_lock:
            cached = _imported_paths_cache.get("value")
            cached_at = float(_imported_paths_cache.get("at") or 0.0)
            if cached is not None and (time.monotonic() - cached_at) < ttl:
                return cached
    imported: set[str] = set()
    try:
        with db_session() as session:
            result = session.execute(text(
                "SELECT matched_file_path FROM download_queue "
                "WHERE status = 'imported' AND matched_file_path IS NOT NULL "
                "AND TRIM(matched_file_path) != ''"
            ))
            for row in result.fetchall() or []:
                path = row[0]
                if path:
                    imported.add(os.path.normpath(str(path)))
    except Exception as exc:
        logger.debug("Imported-path lookup failed", error=str(exc))
    if ttl > 0:
        with _imported_paths_lock:
            _imported_paths_cache["at"] = time.monotonic()
            _imported_paths_cache["value"] = imported
    return imported


def _library_text(value: Any) -> str:
    """Normalise a name/title for collection comparison (case/punctuation-insensitive)."""
    try:
        from helpers.normalization_service import normalize_string

        return normalize_string(str(value or ""))
    except Exception:
        return str(value or "").strip().casefold()


#: How long a built library index is reused. The index is a full read of the
#: tracks table (70k+ rows, materialised into sets) and is consulted on every
#: auto-delete pass and every folders-panel poll. Both callers tolerate a short
#: stale window — auto-delete is already a periodic pass and a missed folder is
#: simply deleted on the next one.
_LIBRARY_INDEX_TTL_SECONDS = float(
    os.environ.get("LIBRARY_INDEX_TTL_SECONDS", "60")
)
_library_index_lock = threading.Lock()
_library_index_cache: dict[str, Any] = {"at": 0.0, "value": None}


def invalidate_library_index() -> None:
    """Drop the cached library index + imported paths (tests / after a bulk import)."""
    with _library_index_lock:
        _library_index_cache["at"] = 0.0
        _library_index_cache["value"] = None
    with _imported_paths_lock:
        _imported_paths_cache["at"] = 0.0
        _imported_paths_cache["value"] = None


def _library_index() -> dict[str, Any]:
    """One read of the collection: file paths + per-album title sets.

    ⚠️ ONE QUERY, NOT ONE PER FILE. The downloads-folder endpoint is the slowest
    on the page (20s walk + 6s tag budget); a per-file ``SELECT`` would blow it
    up exactly as the old ``already_in_library`` loop did. The result is
    materialised into sets and reused for every folder — and for a short TTL
    across calls (auto-delete + panel poll), via ``_LIBRARY_INDEX_TTL_SECONDS``.

    Returns ``{"paths": set[str], "album_titles": {(artist_key, album_key): {title_key}}}``.
    """
    ttl = _LIBRARY_INDEX_TTL_SECONDS
    if ttl > 0:
        with _library_index_lock:
            cached = _library_index_cache.get("value")
            cached_at = float(_library_index_cache.get("at") or 0.0)
            if cached is not None and (time.monotonic() - cached_at) < ttl:
                return cached
    paths: set[str] = set()
    album_titles: dict[tuple[str, str], set[str]] = {}
    try:
        with db_session() as session:
            rows = session.execute(text(
                "SELECT file_path, COALESCE(NULLIF(album_artist, ''), artist) AS artist, "
                "album, title FROM tracks"
            )).fetchall() or []
        for row in rows:
            file_path, artist, album, title = row[0], row[1], row[2], row[3]
            if file_path:
                paths.add(os.path.normpath(str(file_path)))
            artist_key = _library_text(artist)
            album_key = _library_text(album)
            if artist_key and album_key:
                album_titles.setdefault((artist_key, album_key), set()).add(
                    _library_text(title)
                )
    except Exception as exc:
        logger.debug("Library index lookup failed", error=str(exc))
    result = {"paths": paths, "album_titles": album_titles}
    if ttl > 0:
        with _library_index_lock:
            _library_index_cache["at"] = time.monotonic()
            _library_index_cache["value"] = result
    return result


def _folder_is_in_library(
    full: str,
    entry: str,
    audio: list[dict[str, Any]],
    library: dict[str, Any],
) -> tuple[bool, int]:
    """Is EVERY audio file already in the collection? Marks each file ``in_library``.

    A file counts as present when either
      * its normalised path is a ``tracks.file_path`` (an exact re-download), or
      * its normalised TITLE is one of the library titles for the folder's
        derived (artist, album) — a re-download to a different path.

    Requires ALL audio files to match, so a folder with different tracks (a
    deluxe edition, a different pressing) is never treated as redundant.
    """
    count = 0
    library_paths: set[str] = library.get("paths") or set()
    album_titles: dict[tuple[str, str], set[str]] = library.get("album_titles") or {}

    group = _derive_folder_group(entry, audio)
    artist_key = _library_text(group.get("artist"))
    album_key = _library_text(group.get("album"))
    titles = album_titles.get((artist_key, album_key), set()) if artist_key and album_key else set()

    for f in audio:
        path_hit = os.path.normpath(
            os.path.join(full, f.get("name") or "")
        ) in library_paths
        title_hit = bool(titles) and _library_text(f.get("title") or "") in titles
        f["in_library"] = bool(path_hit or title_hit)
        if f["in_library"]:
            count += 1

    return (bool(audio) and count == len(audio)), count


def _read_audio_metadata(folder_path: str, file_name: str) -> dict[str, str]:
    try:
        from helpers.metadata_reader import read_mp3_metadata
        full = os.path.join(folder_path, file_name)
        meta = read_mp3_metadata(full) or {}
        return {
            "artist": str(meta.get("artist") or "").strip(),
            "album": str(meta.get("album") or "").strip(),
            "title": str(meta.get("title") or "").strip(),
        }
    except Exception as exc:
        logger.debug("Metadata read failed", folder=folder_path, file=file_name, error=str(exc))
        return {"artist": "", "album": "", "title": ""}


#: ⚠️ A TAG READ IS THE EXPENSIVE PART OF THE FOLDERS ENDPOINT.
#:
#: Reported: "Matched & Unmatched folders is showing Could not load folders:
#: Request timed out after 30s". ``get_unmatched_folders`` opened EVERY audio
#: file in EVERY folder with mutagen to derive the artist/album group — on a
#: downloads root with several hundred files that is hundreds of full tag reads
#: per poll, and the monitor re-polls.
#:
#: Two bounds, both invisible to callers:
#:   * a per-call DEADLINE — once it passes, remaining files are grouped from
#:     the folder/file NAME instead of their tags, so the endpoint always
#:     answers inside the client's timeout;
#:   * a small (path, mtime, size) CACHE, because a completed download's tags do
#:     not change while the user is looking at the list.
_METADATA_READ_BUDGET_SECONDS = 6.0
_METADATA_CACHE_MAX = 4000

#: ⚠️ TOTAL WALL-TIME BUDGET FOR THE FOLDERS SCAN.
#:
#: The tag budget above bounds only mutagen. The DIRECTORY WALK — recursing
#: three levels with an ``isfile()`` per entry, then a full ``os.walk`` and a
#: ``stat()`` per file for every candidate folder — was unbounded, and on a
#: network-mounted ``/downloads`` that alone is 20-60 s. With the client giving
#: up at 30 s the endpoint simply could not answer.
#:
#: 20 s leaves room for the marshalling and the tag pass inside a 30 s client
#: timeout, and a partial list plus ``truncated: true`` is far more useful than
#: an error message.
_FOLDERS_SCAN_BUDGET_SECONDS = 20.0

#: Hard ceiling on candidate folders, so even a fast local disk cannot make one
#: request walk a tree of thousands of folders.
_MAX_FOLDER_CANDIDATES = 400
_metadata_cache: dict[tuple[str, float, int], dict[str, str]] = {}
_metadata_cache_lock = threading.Lock()


def _cached_audio_metadata(folder_path: str, file_name: str) -> dict[str, str]:
    """Tag metadata for one file, cached by (path, mtime, size)."""
    full = os.path.join(folder_path, file_name)
    try:
        stat = os.stat(full)
        key = (full, float(stat.st_mtime), int(stat.st_size))
    except Exception:
        return _read_audio_metadata(folder_path, file_name)

    with _metadata_cache_lock:
        cached = _metadata_cache.get(key)
    if cached is not None:
        return cached

    value = _read_audio_metadata(folder_path, file_name)
    with _metadata_cache_lock:
        if len(_metadata_cache) >= _METADATA_CACHE_MAX:
            # Cheap eviction: drop an arbitrary tenth rather than track LRU
            # order. The cache is a speed-up, not a source of truth.
            for stale in list(_metadata_cache)[: _METADATA_CACHE_MAX // 10]:
                _metadata_cache.pop(stale, None)
        _metadata_cache[key] = value
    return value


def _metadata_from_name(file_name: str) -> dict[str, str]:
    """Best-effort artist/title from a filename, used when the budget is spent.

    Deliberately leaves ``album`` empty: a filename does not carry it, and
    guessing one would feed a WRONG album into folder matching.
    """
    stem = os.path.splitext(str(file_name or ""))[0]
    stem = re.sub(r"^\s*\d{1,3}\s*[-._)\]]\s*", "", stem)
    for sep in (" - ", " – ", " — "):
        if sep in stem:
            artist, title = stem.split(sep, 1)
            return {"artist": artist.strip(), "album": "", "title": title.strip()}
    return {"artist": "", "album": "", "title": stem.strip()}


def _derive_folder_group(folder_name: str, files: list[dict[str, Any]]) -> dict[str, str]:
    artists: set[str] = set()
    albums: set[str] = set()
    for f in files:
        if not f.get("is_audio"):
            continue
        if f.get("artist"):
            artists.add(str(f["artist"]))
        if f.get("album"):
            albums.add(str(f["album"]))

    if len(artists) == 1 and len(albums) == 1:
        artist = next(iter(artists))
        album = next(iter(albums))
        if artist and album:
            return {
                "artist": artist,
                "album": album,
                "group_key": f"{artist} :: {album}",
            }

    return {
        "artist": "",
        "album": "",
        "group_key": folder_name,
    }


def _is_torrents_root(name: str) -> bool:
    return str(name or "").strip().lower() == "torrents"


def _is_disc_subfolder(name: str) -> bool:
    lowered = str(name or "").strip().lower()
    return bool(re.match(r"^(cd|disc|disk)\s*\d+$", lowered))


def _folder_has_album_subfolders(folder_abs: str, archive_dir: str) -> bool:
    try:
        archive_norm = os.path.normpath(archive_dir) if archive_dir else ""
        for sub in os.listdir(folder_abs):
            if sub.startswith(".") or sub.startswith("__"):
                continue
            if _is_disc_subfolder(sub):
                continue
            sub_full = os.path.join(folder_abs, sub)
            if not os.path.isdir(sub_full):
                continue
            if archive_norm and os.path.normpath(sub_full) == archive_norm:
                continue
            for f in _get_files_in_folder(sub_full):
                if f.get("is_audio"):
                    return True
    except Exception:
        pass
    return False


def _assert_single_album_folder(folder_abs: str, downloads_dir: str, archive_dir: str) -> str | None:
    if _is_torrents_root(os.path.basename(folder_abs or "")):
        return "Refusing to operate on the torrents root itself — it contains multiple albums"
    if _folder_has_album_subfolders(folder_abs, archive_dir):
        return "This folder contains multiple album subfolders — match each album separately"
    return None


def _collect_album_folders(
    folder_abs: str,
    max_depth: int = 3,
    deadline: float | None = None,
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    try:
        archive_norm = os.path.normpath(resolve_original_archive_dir())
    except Exception:
        archive_norm = ""

    def _recurse(folder: str, depth: int) -> None:
        if depth > max_depth:
            return
        # ⚠️ Honour the caller's walk deadline at every level, not just the top
        # one — a deep tree of small folders is exactly the shape that made the
        # folders endpoint exceed the client timeout.
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            sub_entries = sorted(os.listdir(folder))
        except Exception as exc:
            logger.debug("album-folder listdir failed", path=folder, error=str(exc))
            return

        def _has_direct_audio(names: list[str]) -> bool:
            # ⚠️ EXTENSION FIRST, THEN stat(). This built the path and called
            # os.path.isfile() for EVERY entry — covers, .nfo, .sfv, subtitles —
            # before looking at the extension. On a network-mounted /downloads
            # each isfile() is a round trip, so a folder's artwork cost as many
            # syscalls as its music. The extension test is a string comparison
            # and rejects the non-audio majority for free.
            for name in names:
                if os.path.splitext(name)[1].lower() not in SUPPORTED_AUDIO_FORMATS:
                    continue
                try:
                    if os.path.isfile(os.path.join(folder, name)):
                        return True
                except Exception:
                    pass
            return False

        def _has_disc_audio(disc_names: list[str]) -> bool:
            for name in disc_names:
                disc = os.path.join(folder, name)
                try:
                    if not os.path.isdir(disc):
                        continue
                    for fname in os.listdir(disc):
                        if os.path.splitext(fname)[1].lower() not in SUPPORTED_AUDIO_FORMATS:
                            continue
                        if os.path.isfile(os.path.join(disc, fname)):
                            return True
                except Exception:
                    pass
            return False

        disc_names = [s for s in sub_entries if _is_disc_subfolder(s)]
        has_direct_audio = _has_direct_audio(sub_entries)
        disc_has_audio = bool(disc_names) and _has_disc_audio(disc_names)

        if has_direct_audio or (disc_has_audio and not has_direct_audio):
            found.append((folder, os.path.basename(folder)))

        for sub in sub_entries:
            if sub.startswith(".") or sub.startswith("__"):
                continue
            if _is_disc_subfolder(sub):
                continue
            sub_full = os.path.join(folder, sub)
            if not os.path.isdir(sub_full):
                continue
            if archive_norm and os.path.normpath(sub_full) == archive_norm:
                continue
            _recurse(sub_full, depth + 1)

    _recurse(folder_abs, 0)

    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for folder, name in found:
        key = os.path.normpath(folder)
        if key in seen:
            continue
        seen.add(key)
        unique.append((folder, name))
    return unique


def _iter_matched_folder_candidates(
    downloads_dir: str,
    archive_dir: str,
    max_depth: int = 3,
    deadline: float | None = None,
    max_candidates: int = _MAX_FOLDER_CANDIDATES,
) -> list[tuple[str, str]]:
    """Candidate album folders under the downloads root.

    ⚠️⚠️ BOUNDED — and that is the whole point.

    Reported: "Matched & Unmatched Folders: Could not load folders: Request
    timed out after 30s." The tag read was already capped, but THE WALK WAS NOT:
    every top-level entry was recursed three levels deep with an ``isfile()``
    probe per directory entry, and then ``_get_files_in_folder`` ran a full
    ``os.walk`` with one ``stat()`` per file for EVERY candidate. On a
    network-mounted ``/downloads`` a few thousand of those is 20-60 s on its
    own, so the endpoint could never answer inside the client's 30 s window no
    matter how cheap the tags were.

    Two bounds now apply to the walk itself:
      * ``deadline`` (monotonic) — once passed, the walk stops adding
        candidates. A partial list is far better than a timeout, and the
        caller reports that it was truncated;
      * ``max_candidates`` — a hard ceiling so a pathological tree cannot
        produce thousands of per-folder file listings.
    """
    candidates: list[tuple[str, str]] = []
    archive_norm = os.path.normpath(archive_dir)
    root_norm = os.path.normpath(downloads_dir)

    def _expired() -> bool:
        if deadline is None:
            return False
        return time.monotonic() >= deadline

    def _is_skipped(full: str, name: str) -> bool:
        if name.startswith(".") or name.startswith("__"):
            return True
        if os.path.normpath(full) == archive_norm:
            return True
        return False

    try:
        entries = sorted(os.listdir(downloads_dir))
    except Exception as exc:
        logger.debug("listdir failed", downloads_dir=downloads_dir, error=str(exc))
        return candidates

    for entry in entries:
        if _expired() or len(candidates) >= max_candidates:
            break
        full = os.path.join(downloads_dir, entry)
        if not os.path.isdir(full):
            continue
        if _is_skipped(full, entry):
            continue
        candidates.extend(
            _collect_album_folders(full, max_depth=max_depth, deadline=deadline)
        )

    # ⭐ THE DOWNLOADS ROOT IS ITSELF A CANDIDATE.
    #
    # ``_collect_album_folders`` is only called on the SUBDIRECTORIES, so audio
    # sitting directly in the downloads root matched nothing: an album dropped
    # as loose files, or a completed single-folder download extracted flat, was
    # invisible while the same files one directory deeper showed up. Checked
    # LAST so nested albums keep their natural order, and it only contributes
    # when the root itself holds audio.
    if len(candidates) < max_candidates and _folder_holds_audio(downloads_dir):
        root_key = os.path.normpath(downloads_dir)
        if all(os.path.normpath(c[0]) != root_key for c in candidates):
            candidates.append((downloads_dir, os.path.basename(root_norm)))

    return candidates


def _folder_holds_audio(folder_abs: str) -> bool:
    """True when *folder_abs* directly contains a supported audio file.

    Deliberately SHALLOW: a category folder holding only album subfolders is
    not an album, and ``_collect_album_folders`` already handles those.
    """
    try:
        for name in os.listdir(folder_abs):
            if name.startswith(".") or name.startswith("__"):
                continue
            # ⚠️ EXTENSION FIRST — see the note in _collect_album_folders. Every
            # non-audio entry was costing a stat()/isfile() on a possibly
            # network-mounted path.
            if os.path.splitext(name)[1].lower() not in SUPPORTED_AUDIO_FORMATS:
                continue
            path = os.path.join(folder_abs, name)
            try:
                if os.path.isfile(path):
                    return True
            except Exception:
                continue
    except Exception as exc:
        logger.debug("root audio probe failed", path=folder_abs, error=str(exc))
    return False


def _iter_torrent_album_candidates(downloads_dir: str, archive_dir: str, max_depth: int = 3) -> list[tuple[str, str]]:
    try:
        entries = sorted(os.listdir(downloads_dir))
    except Exception as exc:
        logger.debug("torrent-root listdir failed", downloads_dir=downloads_dir, error=str(exc))
        return []

    for entry in entries:
        if not _is_torrents_root(entry):
            continue
        root = os.path.join(downloads_dir, entry)
        try:
            return _collect_album_folders(root, max_depth=max_depth)
        except Exception as exc:
            logger.debug("torrents album collection failed", path=root, error=str(exc))
            return []
    return []


def _resolve_folder_match(
    folder_abs: str,
    *,
    match_rows: dict[str, dict] | None = None,
) -> dict | None:
    if match_rows is None:
        try:
            from db.repositories.folder_match_repository import get_all_folder_matches
            match_rows = {
                os.path.normpath(m.get("folder_path") or ""): m
                for m in get_all_folder_matches()
            }
        except Exception as exc:
            logger.debug("match lookup failed", error=str(exc))
            return None

    norm = os.path.normpath(folder_abs)
    stored = match_rows.get(norm)
    if stored:
        return stored

    def _is_under_torrents_root(path: str) -> bool:
        parent = os.path.dirname(path)
        while parent and parent != os.path.dirname(parent):
            if _is_torrents_root(os.path.basename(parent)):
                return True
            parent = os.path.dirname(parent)
        return False

    if not _is_under_torrents_root(norm):
        return None

    parent = os.path.dirname(norm)
    while parent and parent != os.path.dirname(parent):
        stored = match_rows.get(parent)
        if stored:
            return stored
        if _is_torrents_root(os.path.basename(parent)):
            break
        parent = os.path.dirname(parent)
    return None


def get_unmatched_folders() -> dict[str, Any]:
    try:
        downloads_dir = resolve_downloads_dir()
        if not os.path.isdir(downloads_dir):
            return {"success": True, "count": 0, "folders": []}

        archive_dir = resolve_original_archive_dir()
        imported = _imported_source_paths()
        library = _library_index()

        # ⚠️ ONE QUERY, NOT TWO. ``_tracked_monitoring_folders()`` and the
        # tracked_releases loop below both called
        # ``get_active_releases_with_progress()`` — the same aggregate, twice,
        # per request, on an endpoint that is already the slowest one on the
        # page. Fetch once and derive both shapes.
        tracked_releases: dict[str, dict[str, Any]] = {}
        tracked: set[str] = set()
        try:
            for release in get_active_releases_with_progress():
                folder = release.get("monitoring_folder_path") or release.get("monitoring_folder")
                if not folder:
                    continue
                key = os.path.normpath(str(folder))
                tracked.add(key)
                tracked_releases[key] = release
        except Exception as exc:
            logger.debug("Tracked-release load failed", error=str(exc))

        try:
            from db.repositories.folder_match_repository import get_all_folder_matches
            match_rows = {
                os.path.normpath(m.get("folder_path") or ""): m
                for m in get_all_folder_matches()
            }
        except Exception as exc:
            logger.debug("folder-match load skipped", error=str(exc))
            match_rows = {}

        folders = []
        # ⚠️ ONE DEADLINE FOR THE WHOLE SCAN. The tag budget below used to be the
        # only bound, and it covered only mutagen — the directory walk that
        # dominates on a network mount ran unbounded. Both now share this clock,
        # so the request always answers inside the client's timeout.
        _scan_deadline = time.monotonic() + _FOLDERS_SCAN_BUDGET_SECONDS
        _metadata_deadline = time.monotonic() + _METADATA_READ_BUDGET_SECONDS
        _tags_truncated = False
        _scan_truncated = False
        for full, entry in _iter_matched_folder_candidates(
            downloads_dir, archive_dir, deadline=_scan_deadline
        ):
            # Past the scan budget: stop starting new folders rather than
            # returning nothing. The list below is complete for what was walked.
            if time.monotonic() >= _scan_deadline:
                _scan_truncated = True
                break
            _norm_full = os.path.normpath(full)
            _tracked_release = tracked_releases.get(_norm_full)
            _is_tracked = _norm_full in tracked

            files = _get_files_in_folder(full)
            for f in files:
                if f.get("is_audio"):
                    if time.monotonic() < _metadata_deadline:
                        f.update(_cached_audio_metadata(full, f.get("name") or ""))
                    else:
                        _tags_truncated = True
                        f.update(_metadata_from_name(f.get("name") or ""))
                    f["imported"] = bool(
                        os.path.normpath(os.path.join(full, f.get("name") or "")) in imported
                    )
            audio = [f for f in files if f.get("is_audio")]
            matched = all(
                os.path.normpath(os.path.join(full, f["name"])) in imported
                for f in audio
            ) if audio else False

            group = _derive_folder_group(entry, files)
            stored = _resolve_folder_match(full, match_rows=match_rows)

            if _tracked_release and not (group.get("artist") and group.get("album")):
                group = {
                    "artist": str(_tracked_release.get("artist") or ""),
                    "album": str(
                        _tracked_release.get("release_title")
                        or _tracked_release.get("title")
                        or ""
                    ),
                    "group_key": group.get("group_key") or entry,
                }

            # ⭐ IS THIS ALREADY IN THE COLLECTION? The old ``status`` only looked
            # at queue-import bookkeeping, folder_matches and tracked releases —
            # never ``tracks`` — so a re-download of an owned album stayed in the
            # list forever. Flag it (and the UI badges it); cleanup also uses the
            # same verdict to free the folder (see auto_delete_imported_folders).
            _in_library, _in_library_count = _folder_is_in_library(
                full, entry, audio, library
            )

            folders.append({
                "type": "unmatched",
                "name": full,
                "display_name": entry,
                "files": files,
                "audio_count": len(audio),
                "file_count": len(files),
                "total_size": sum(f.get("size", 0) for f in files),
                "status": "matched" if (_is_tracked or matched or stored) else "unmatched",
                "tracked": _is_tracked,
                "match": stored,
                "release_mbid": (
                    (stored or {}).get("release_mbid")
                    or (_tracked_release or {}).get("release_id")
                ),
                "release_id": (
                    (_tracked_release or {}).get("release_id")
                    or (stored or {}).get("release_id")
                ),
                "artist": group["artist"],
                "album": group["album"],
                "group_key": group["group_key"],
                "in_library": bool(_in_library),
                "in_library_count": int(_in_library_count),
            })

        folders.sort(
            key=lambda x: (
                not bool(x.get("artist") and x.get("album")),
                str(x.get("artist") or "").lower(),
                str(x.get("album") or "").lower(),
                str(x.get("display_name") or "").lower(),
            )
        )

        if _scan_truncated:
            logger.info(
                "Folders scan hit its wall-time budget — returning a partial list",
                budget_seconds=_FOLDERS_SCAN_BUDGET_SECONDS,
                folders=len(folders),
            )

        return {
            "success": True,
            "count": len(folders),
            "folders": folders,
            # True when the tag-reading budget ran out: the folders are still
            # correct, but any group derived from a NAME rather than tags may be
            # approximate. The UI says so instead of presenting a guess as fact.
            "tags_truncated": _tags_truncated,
            # ⚠️ True when the WALK ran out of time. Distinct from
            # ``tags_truncated``: this one means folders are missing from the
            # list entirely, not merely named from their filenames. Reporting it
            # stops a partial list from reading as "these are all your folders".
            "truncated": _scan_truncated,
        }
    except Exception as exc:
        logger.error("Error getting unmatched folders", error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc), "folders": []}


def _path_is_ancestor(ancestor: str, descendant: str) -> bool:
    try:
        anc = os.path.normpath(ancestor)
        desc = os.path.normpath(descendant)
        if anc == desc:
            return False
        return os.path.commonpath([anc, desc]) == anc
    except Exception:
        return False


def refresh_folder_matches() -> dict[str, Any]:
    try:
        from db.repositories.folder_match_repository import (
            delete_folder_match,
            get_all_folder_matches,
            upsert_folder_match,
        )
        downloads_dir = resolve_downloads_dir()
        archive_dir = resolve_original_archive_dir()

        matches = get_all_folder_matches()
        details: list[dict[str, Any]] = []
        updated = 0

        albums = _iter_torrent_album_candidates(downloads_dir, archive_dir)
        album_by_norm = {os.path.normpath(a): a for a, _name in albums}

        for m in matches:
            folder_path = os.path.normpath(str(m.get("folder_path") or ""))
            if not os.path.isdir(folder_path):
                continue
            if not albums:
                continue
            
            if folder_path in album_by_norm:
                continue
                
            migratable = any(_path_is_ancestor(folder_path, norm) for norm in album_by_norm)
            if not migratable:
                continue

            release_mbid = m.get("release_mbid") or ""
            for album_abs, _album_name in albums:
                upsert_folder_match(
                    folder_path=album_abs,
                    release_mbid=release_mbid,
                    release_title=m.get("release_title"),
                    artist=m.get("artist"),
                    release_year=m.get("release_year"),
                    status="matched",
                )
                updated += 1
                details.append({
                    "from": folder_path,
                    "to": album_abs,
                    "release_mbid": release_mbid,
                })
            delete_folder_match(folder_path)

        logger.info("Refreshed folder matches", updated_count=updated)
        return {"success": True, "updated": updated, "details": details}
    except Exception as exc:
        logger.error("Folder match refresh error", error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc), "updated": 0, "details": []}


# =============================================================================
# Folder Operations (Delete, Move, Apply Match)
# =============================================================================

def delete_download_folder(folder_path: str) -> dict[str, Any]:
    """Delete a folder strictly under allowed downloads directories."""
    try:
        folder_abs, downloads_abs = _resolve_folder_abs(folder_path)
        if not folder_abs:
            return {"success": False, "error": f"Unsafe folder path for deletion: {folder_path}"}
            
        if not os.path.isdir(folder_abs):
            return {"success": False, "error": f"Folder not found: {folder_path}"}

        guard = _assert_single_album_folder(folder_abs, downloads_abs or "", resolve_original_archive_dir())
        if guard:
            return {"success": False, "error": guard}

        shutil.rmtree(folder_abs)
        logger.info("Deleted download folder", folder=folder_abs)
        return {"success": True, "deleted": folder_abs}
    except Exception as exc:
        logger.error("Error deleting folder", error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc)}


def get_folder_tracks(folder_path: str) -> dict[str, Any]:
    """Return the audio tracks of a Matched-Folders folder."""
    folder_abs, _ = _resolve_folder_abs(folder_path)
    if not folder_abs or not os.path.isdir(folder_abs):
        return {"success": False, "error": f"Folder not found: {folder_path}"}

    imported = _imported_source_paths()
    tracks = []
    
    files = _get_files_in_folder(folder_abs)
    for f in files:
        if not f.get("is_audio"):
            continue
            
        f.update(_read_audio_metadata(folder_abs, f.get("name") or ""))
        full_path = os.path.join(folder_abs, f.get("name") or "")
        
        try:
            size = os.path.getsize(full_path)
        except Exception:
            size = 0

        tracks.append({
            "name": f.get("name") or "",
            "full_path": full_path,
            "artist": f.get("artist") or "",
            "album": f.get("album") or "",
            "title": f.get("title") or "",
            "size": int(size),
            "imported": bool(full_path and os.path.normpath(full_path) in imported),
        })

    return {"success": True, "folder_path": folder_path, "tracks": tracks}


def delete_folder_track(folder_path: str, file_name: str) -> dict[str, Any]:
    """Delete ONE audio file securely from a Matched-Folders folder."""
    folder_abs, downloads_abs = _resolve_folder_abs(folder_path)
    if not folder_abs or not os.path.isdir(folder_abs):
        return {"success": False, "error": f"Folder not found: {folder_path}"}

    guard = _assert_single_album_folder(folder_abs, downloads_abs or "", resolve_original_archive_dir())
    if guard:
        return {"success": False, "error": guard}

    base = os.path.basename(file_name or "")
    if not base:
        return {"success": False, "error": "No file name provided"}
        
    full = os.path.realpath(os.path.join(folder_abs, base))
    if not _is_safe_to_operate(full):
        return {"success": False, "error": f"Unsafe file path for deletion: {base}"}
        
    if not os.path.isfile(full):
        return {"success": False, "error": f"File not found: {base}"}

    imported = _imported_source_paths()
    if os.path.normpath(full) in imported:
        return {"success": False, "error": f"'{base}' was already imported to the library — refusing to delete"}

    try:
        os.remove(full)
        logger.info("Deleted folder track", path=full)
        return {"success": True, "deleted": full}
    except Exception as exc:
        logger.error("Error deleting folder track", path=full, error=str(exc))
        return {"success": False, "error": str(exc)}


def move_folder_track_to_library(folder_path: str, file_name: str) -> dict[str, Any]:
    """Move ONE track securely out of a Matched-Folders folder into the library."""
    folder_abs, downloads_abs = _resolve_folder_abs(folder_path)
    if not folder_abs or not os.path.isdir(folder_abs):
        return {"success": False, "error": f"Folder not found: {folder_path}"}

    guard = _assert_single_album_folder(folder_abs, downloads_abs or "", resolve_original_archive_dir())
    if guard:
        return {"success": False, "error": guard}

    base = os.path.basename(file_name or "")
    if not base:
        return {"success": False, "error": "No file name provided"}
        
    full = os.path.realpath(os.path.join(folder_abs, base))
    if not _is_safe_to_operate(full):
        return {"success": False, "error": f"Unsafe file path: {base}"}
        
    if not os.path.isfile(full):
        return {"success": False, "error": f"File not found: {base}"}

    try:
        meta = _read_audio_metadata(folder_abs, base)
    except Exception:
        meta = {}

    artist = (meta.get("artist") or "").strip() or os.path.basename(os.path.dirname(folder_abs)) or "Unknown Artist"
    album = (meta.get("album") or "").strip() or os.path.basename(folder_abs) or "Unknown Album"
    title = (meta.get("title") or "").strip() or os.path.splitext(base)[0]

    try:
        from services.downloads.download_organize_helpers import move_track_to_library
        track = {"file_path": full, "artist": artist, "title": title}
        release_metadata = {"album_artist": artist, "album": album}
        
        move_result = move_track_to_library(track, release_metadata, _MUSIC_ROOT)
        if not move_result.get("success"):
            return {"success": False, "error": move_result.get("error") or "move failed"}
            
        target_path = move_result.get("target_path") or ""

        try:
            from db.repositories.queue import insert_queue_item
            insert_queue_item(
                artist=artist,
                title=title,
                album=album,
                source="folder_track",
                status="imported",
                file_path=target_path,
                found_filename=base,
                import_group="manual",
            )
        except Exception as _qexc:
            logger.error("Queue record failed during isolated track move", error=str(_qexc))
            return {
                "success": True,
                "target_path": target_path,
                "moved": 1,
                "warning": f"Moved successfully, but queue record failed: {str(_qexc)}",
                "artist": artist,
                "album": album,
                "title": title,
            }

        return {
            "success": True,
            "target_path": target_path,
            "moved": 1,
            "artist": artist,
            "album": album,
            "title": title,
        }
    except Exception as exc:
        logger.error("Error moving folder track", path=full, error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc)}


#: Wall-clock ceiling for the maintenance auto-delete pass.
#:
#: ``_iter_matched_folder_candidates`` was given a deadline by the folders
#: ENDPOINT but not by this maintenance caller, and the loop below does a full
#: walk + per-file stat (``_get_files_in_folder``) for every candidate folder.
#: On a network mount that made the pass 14-40 s with 0 deletions. A partial
#: pass is fine here: the next cycle continues, and deleting a folder is
#: idempotent. Override with ``AUTO_DELETE_BUDGET_SECONDS`` (0 disables).
_AUTO_DELETE_BUDGET_SECONDS = float(
    os.environ.get("AUTO_DELETE_BUDGET_SECONDS", "30")
)


def auto_delete_imported_folders(*, budget_seconds: float | None = None) -> int:
    deleted = 0
    try:
        downloads_dir = resolve_downloads_dir()
        if not os.path.isdir(downloads_dir):
            return 0

        archive_dir = resolve_original_archive_dir()
        tracked = _tracked_monitoring_folders()
        imported = _imported_source_paths()
        library = _library_index()

        _budget = (
            _AUTO_DELETE_BUDGET_SECONDS if budget_seconds is None else float(budget_seconds)
        )
        _deadline = (time.monotonic() + _budget) if _budget > 0 else None
        for full, _entry in _iter_matched_folder_candidates(
            downloads_dir, archive_dir, deadline=_deadline
        ):
            if _deadline is not None and time.monotonic() >= _deadline:
                break
            if os.path.normpath(full) in tracked:
                continue
            files = _get_files_in_folder(full)
            audio = [f for f in files if f.get("is_audio")]
            if not audio:
                continue

            # ⭐ ALSO FREE A FOLDER WHOSE TRACKS ARE ALREADY IN THE COLLECTION.
            #
            # Queue bookkeeping only records files THIS app moved. A re-download
            # of an owned album (a different folder/path) never appears there, so
            # it sat in the list forever. The library check uses the same verdict
            # as the panel: exact path, or same album + normalised title for
            # EVERY audio file. Tags are needed for the title half, and the
            # shared (path, mtime, size) cache makes repeat passes cheap.
            for f in audio:
                f.update(_cached_audio_metadata(full, f.get("name") or ""))
            in_library, _count = _folder_is_in_library(
                full, _entry, audio, library
            )

            if in_library or all(
                os.path.normpath(os.path.join(full, f["name"])) in imported
                for f in audio
            ):
                shutil.rmtree(full)
                deleted += 1
                logger.info(
                    "Auto-deleted fully-imported/in-collection folder",
                    path=full,
                    in_library=bool(in_library),
                )
    except Exception as exc:
        logger.error("Error auto-deleting imported folders", error=str(exc), exc_info=True)
    return deleted


def _extract_mb_id(value: str) -> str:
    match = _MB_ID_RE.search(value or "")
    return match.group(0) if match else ""


def _resolve_release(client: Any, mb_id: str) -> tuple[dict | None, str]:
    try:
        # The release may already be saved in the durable release cache (the
        # scan / album page / a previous download looked it up). Reuse it
        # instead of asking MusicBrainz again.
        from db.repositories import release_payload_cache

        cached = release_payload_cache.get_cached_release_raw(mb_id)
        if cached and cached.get("id"):
            return cached, str(cached["id"])
    except Exception:
        pass
    try:
        data = client.get_release(mb_id, inc="artist-credits+recordings+media", timeout=15.0)
        if data and data.get("id"):
            return data, str(data["id"])
    except Exception:
        pass

    try:
        rg = client.get_release_group(mb_id, timeout=15.0)
        if not rg:
            return None, ""
            
        release_search = client.get(
            "release",
            params={"release-group": mb_id, "limit": 1, "fmt": "json"},
            timeout=15.0,
        )
        releases = (release_search or {}).get("releases") or []
        if not releases:
            return None, ""
            
        release_mbid = str(releases[0].get("id") or "")
        if not release_mbid:
            return None, ""
            
        data = client.get_release(release_mbid, inc="artist-credits+recordings+media", timeout=15.0)
        return data, release_mbid
    except Exception as exc:
        logger.debug("release-group resolution failed", mb_id=mb_id, error=str(exc))
        return None, ""


def associate_folder_to_release(folder_path: str, mb_id: str) -> dict[str, Any]:
    try:
        mb_id = _extract_mb_id(mb_id)
        if not mb_id:
            return {"success": False, "error": "A MusicBrainz release/release-group URL or ID is required"}

        folder_abs, downloads_abs = _resolve_folder_abs(folder_path)
        if not folder_abs:
            return {"success": False, "error": f"Unsafe folder path: {folder_path}"}
            
        if not os.path.isdir(folder_abs):
            return {"success": False, "error": f"Folder not found: {folder_path}"}

        guard = _assert_single_album_folder(folder_abs, downloads_abs or "", resolve_original_archive_dir())
        if guard:
            return {"success": False, "error": guard}

        from api_clients.musicbrainz_http import MusicBrainzHttpClient
        from db.repositories.folder_match_repository import upsert_folder_match
        from services.enrichment.musicbrainz_service import primary_album_artist

        client = MusicBrainzHttpClient()
        release_data, release_mbid = _resolve_release(client, mb_id)
        
        if release_data is None or not release_mbid:
            return {"success": False, "error": "MusicBrainz could not resolve that release/release-group"}

        artist_credit = release_data.get("artist-credit") or []
        album_artist = primary_album_artist(artist_credit) or "Unknown Artist"
        album = (release_data.get("title") or "").strip() or "Unknown Album"
        year_raw = (release_data.get("date") or "")[:4]
        
        try:
            year = int(year_raw) if year_raw.isdigit() else None
        except Exception:
            year = None

        stored = upsert_folder_match(
            folder_path=folder_abs,
            release_mbid=release_mbid,
            release_title=album,
            artist=album_artist,
            release_year=year,
            status="matched",
        )
        if stored is None:
            return {"success": False, "error": "Could not store folder match"}

        logger.info("Associated folder to release", folder=folder_abs, artist=album_artist, album=album)
        return {
            "success": True,
            "match": stored,
            "release_mbid": release_mbid,
            "album_artist": album_artist,
            "album": album,
            "year": year,
        }
    except Exception as exc:
        logger.error("Associate folder error", error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc)}


def _release_cover_art(
    release_mbid: str,
    release_group_mbid: str = "",
) -> tuple[bytes | None, str]:
    for mbid in (release_mbid, release_group_mbid):
        if not str(mbid or "").strip():
            continue
        try:
            from api_clients.coverartarchive import get_release_front_image_bytes

            data = get_release_front_image_bytes(mbid)
        except Exception as exc:
            logger.debug("Cover Art Archive lookup failed", mbid=mbid, error=str(exc))
            continue
        if data:
            return data, "image/jpeg"
    return None, ""


def _apply_release_metadata_to_files(
    *,
    files: list[dict[str, Any]],
    album_artist: str,
    album: str,
    year: str,
    release_mbid: str,
) -> dict[str, dict[str, Any]]:
    if not release_mbid or not files:
        return {}

    try:
        from services.enrichment.musicbrainz_service import (
            fetch_musicbrainz_release_metadata,
            match_mb_tracks_to_files,
        )

        release_metadata = fetch_musicbrainz_release_metadata(release_mbid)
    except Exception as exc:
        logger.debug("Release metadata fetch failed during folder match", error=str(exc))
        return {}

    if not release_metadata:
        logger.debug("No MusicBrainz metadata for release", release_mbid=release_mbid)
        return {}

    entries = match_mb_tracks_to_files(release_metadata, files)
    matched = [entry for entry in entries if entry.get("matched") and entry.get("file_path")]
    if not matched:
        logger.info(
            "Folder match: no track could be matched to the release tracklist",
            release_mbid=release_mbid, file_count=len(files),
        )
        return {}

    from services.metadata.tag_file_service import update_file_metadata

    album_fields: dict[str, Any] = {}
    try:
        from services.downloads.download_completion_service import (
            _album_level_mb_fields,
        )

        album_fields = _album_level_mb_fields(release_metadata)
    except Exception as exc:
        logger.debug("Album-level release fields unavailable", error=str(exc))

    cover_bytes, cover_mime = _release_cover_art(
        release_mbid,
        str(album_fields.get("musicbrainz_releasegroupid") or ""),
    )
    if cover_bytes:
        try:
            from services.enrichment.album_art_service import save_album_art_to_db

            save_album_art_to_db(
                album_artist,
                album,
                cover_bytes,
                source="musicbrainz",
                mime_type=cover_mime,
            )
        except Exception as exc:
            logger.debug("Album art not cached for folder match", error=str(exc))

    applied: dict[str, dict[str, Any]] = {}
    for entry in matched:
        path = str(entry.get("file_path") or "")
        payload = {k: v for k, v in entry.items() if k not in {"file_path", "matched"}}
        for _col, _val in album_fields.items():
            if str(payload.get(_col) or "").strip():
                continue
            payload[_col] = _val
        if cover_bytes and not payload.get("cover_art_data"):
            payload["cover_art_data"] = cover_bytes
            if cover_mime:
                payload["cover_art_mime"] = cover_mime
                
        if not payload.get("album"):
            payload["album"] = album
        if not payload.get("album_artist"):
            payload["album_artist"] = album_artist
        if not payload.get("release_year"):
            payload["release_year"] = year
        if not payload.get("recording_mbid"):
            payload.pop("recording_mbid", None)
            
        try:
            if update_file_metadata(path, payload):
                applied[path] = payload
            else:
                logger.debug("Tag write skipped for folder-match file", path=path)
        except Exception as exc:
            logger.warning("Could not write release metadata to file", path=path, error=str(exc))

    logger.info(
        "Applied MusicBrainz release metadata to matched files",
        release_mbid=release_mbid,
        matched_files=len(applied),
        release_tracks=len(entries),
    )
    return applied


def _folder_import_lock_key(folder_path: str) -> str:
    """Stable, filesystem-safe lock key for one folder import.

    The key is used in a lock-file name, so it must not contain path
    separators. A SHA-1 of the normalized absolute path is both stable across
    threads/processes and safe to use as a filename.
    """
    try:
        normalized = os.path.normcase(os.path.abspath(str(folder_path or "")))
    except Exception:
        normalized = str(folder_path or "")
    digest = hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()
    return f"popularr_folder_import_{digest}"


#: Per-folder in-process locks. ``threading.Lock`` is non-reentrant, so a
#: second thread (the reported race) gets ``False`` immediately instead of
#: queueing up to repeat the same import.
_FOLDER_IMPORT_LOCKS: dict[str, threading.Lock] = {}
_FOLDER_IMPORT_LOCKS_GUARD = threading.Lock()


def _try_cross_process_lock(key: str) -> Any:
    """Best-effort ``flock`` handle for a folder import.

    Returns the open handle on success, ``False`` when another PROCESS holds
    it, and ``None`` when locking is unavailable (Windows / no state dir) so
    the caller fails OPEN rather than refusing every import. The kernel
    releases the lock if the holder crashes.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows dev/tests
        return None
    try:
        from helpers.config_helpers import get_state_directory

        directory = os.path.join(get_state_directory(), "folder_import_locks")
        os.makedirs(directory, exist_ok=True)
        handle = open(os.path.join(directory, f"{key}.lock"), "a+b")
    except Exception:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            handle.close()
        except Exception:
            pass
        return False
    return handle


@contextmanager
def _folder_import_lock(folder_path: str) -> Iterator[bool]:
    """Serialize one folder import across threads AND processes."""
    key = _folder_import_lock_key(folder_path)
    with _FOLDER_IMPORT_LOCKS_GUARD:
        lock = _FOLDER_IMPORT_LOCKS.setdefault(key, threading.Lock())

    acquired = lock.acquire(blocking=False)
    handle: Any = None
    if acquired:
        handle = _try_cross_process_lock(key)
        if handle is False:
            lock.release()
            acquired = False
            handle = None
    try:
        yield acquired
    finally:
        if acquired:
            if handle is not None:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    handle.close()
                except Exception:
                    pass
            lock.release()


def match_folder_to_release(folder_path: str, mb_id: str) -> dict[str, Any]:
    """Import one folder into the library — exactly once at a time.

    ⚠️ THE DOUBLE-IMPORT RACE. Two threads (a manual action and an automatic
    pass, or two duplicated schedulers) processed the same folder at the same
    millisecond: both converted the FLAC, the first moved/deleted it, and the
    second logged ``[Errno 2] No such file or directory``. The same folder even
    reported ``moved=12`` in one pass and ``moved=8`` in the other.

    The import is now serialised per folder: a non-blocking ``threading.Lock``
    covers the two-thread race, and a best-effort ``flock`` (fail-open when
    unavailable) covers a second process. A second caller does NOT wait — it
    returns immediately as ``skipped``, because the first pass is already
    doing the work and the folder will be gone/marked when it finishes.
    """
    try:
        folder_abs, _downloads_abs = _resolve_folder_abs(folder_path)
    except Exception:
        folder_abs = None
    lock_target = folder_abs or folder_path

    with _folder_import_lock(lock_target) as acquired:
        if not acquired:
            logger.info(
                "Folder import already in progress — skipping duplicate pass",
                folder=lock_target,
            )
            return {
                "success": True,
                "skipped": True,
                "moved": 0,
                "reason": "folder import already in progress",
            }
        return _match_folder_to_release_locked(folder_path, mb_id)


def _match_folder_to_release_locked(folder_path: str, mb_id: str) -> dict[str, Any]:
    try:
        mb_id = _extract_mb_id(mb_id)
        if not mb_id:
            return {"success": False, "error": "A MusicBrainz release/release-group URL or ID is required"}

        folder_abs, downloads_abs = _resolve_folder_abs(folder_path)
        if not folder_abs:
            return {"success": False, "error": f"Unsafe folder path: {folder_path}"}
            
        if not os.path.isdir(folder_abs):
            return {"success": False, "error": f"Folder not found: {folder_path}"}

        guard = _assert_single_album_folder(folder_abs, downloads_abs or "", resolve_original_archive_dir())
        if guard:
            return {"success": False, "error": guard}

        from api_clients.musicbrainz_http import MusicBrainzHttpClient
        from helpers.metadata_reader import read_mp3_metadata
        from services.downloads.download_organize_helpers import move_track_to_library
        from services.enrichment.musicbrainz_service import build_artist_credit_string, primary_album_artist

        client = MusicBrainzHttpClient()
        release_data, release_mbid = _resolve_release(client, mb_id)
        
        if release_data is None or not release_mbid:
            return {"success": False, "error": "MusicBrainz could not resolve that release/release-group"}

        artist_credit = release_data.get("artist-credit") or []
        album_artist = primary_album_artist(artist_credit) or "Unknown Artist"
        release_credit = build_artist_credit_string(artist_credit) if artist_credit else album_artist
        album = (release_data.get("title") or "").strip() or "Unknown Album"
        year = (release_data.get("date") or "")[:4]

        moved = 0
        errors: list[str] = []
        music_root_path = Path(_MUSIC_ROOT)

        audio_files: list[dict[str, Any]] = []
        for audio in _get_files_in_folder(folder_abs):
            if not audio.get("is_audio"):
                continue
            src = os.path.join(folder_abs, audio["name"])
            try:
                track_meta = read_mp3_metadata(src) or {}
            except Exception:
                track_meta = {}
            audio_files.append(
                {
                    "file_path": src,
                    "title": str(track_meta.get("title") or "").strip(),
                    "artist": str(track_meta.get("artist") or "").strip(),
                    "track_number": track_meta.get("track_number"),
                    "disc_number": track_meta.get("disc_number"),
                }
            )

        applied_metadata = _apply_release_metadata_to_files(
            files=audio_files,
            album_artist=album_artist,
            album=album,
            year=year,
            release_mbid=release_mbid,
        )

        from services.downloads.download_organize_helpers import _any_multi_disc

        folder_multi_disc = _any_multi_disc(
            [
                (applied_metadata.get(a["file_path"]) or {}).get("disc_number")
                or a.get("disc_number")
                for a in audio_files
            ]
        )

        for audio in audio_files:
            src = audio["file_path"]
            track_meta = {
                "title": audio.get("title"),
                "artist": audio.get("artist"),
                "track_number": audio.get("track_number"),
            }
            resolved = applied_metadata.get(src) or {}

            if resolved:
                title = str(resolved.get("title") or "").strip()
                track_artist = str(resolved.get("artist") or "").strip() or release_credit
                number = resolved.get("track_number")
                disc_number = resolved.get("disc_number")
            else:
                title = str(track_meta.get("title") or "").strip()
                track_artist = str(track_meta.get("artist") or "").strip() or release_credit
                number = track_meta.get("track_number")
                disc_number = None

            result = move_track_to_library(
                {
                    "file_path": src,
                    "artist": track_artist,
                    "title": title or Path(src).stem,
                    "track_number": number,
                    "disc_number": disc_number,
                    "multi_disc": folder_multi_disc,
                },
                {
                    "album_artist": album_artist,
                    "year": year,
                    "album": album,
                },
                music_root_path,
            )
            
            if result.get("success"):
                moved += 1
                target_path = result.get("target_path")
                if target_path:
                    linked, link_err = _link_moved_file_to_queue_item(
                        queue_artist=album_artist,
                        queue_album=album,
                        file_title=title or Path(src).stem,
                        file_artist=track_artist,
                        track_number=number,
                        target_path=target_path,
                        release_mbid=release_mbid,
                    )
                    if not linked and link_err:
                        errors.append(f"{Path(src).name}: Moved successfully, but queue link failed: {link_err}")
            else:
                errors.append(f"{Path(src).name}: {result.get('error')}")

        try:
            shutil.rmtree(folder_abs)
        except Exception as exc:
            errors.append(f"folder cleanup: {exc}")

        try:
            from db.repositories.folder_match_repository import delete_folder_match
            delete_folder_match(folder_abs)
        except Exception as exc:
            logger.debug("association cleanup skipped", error=str(exc))

        logger.info("Confirmed folder match and organized tracks", folder=folder_abs, moved=moved)
        return {
            "success": True,
            "moved": moved,
            "errors": errors,
            "album_artist": album_artist,
            "album": album,
            "year": year,
            "metadata_updated": len(applied_metadata),
        }
    except Exception as exc:
        logger.error("Match folder error", error=str(exc), exc_info=True)
        return {"success": False, "error": str(exc)}


def _link_moved_file_to_queue_item(
    *,
    queue_artist: str,
    queue_album: str,
    file_title: str,
    track_number: Any,
    target_path: str,
    release_mbid: str,
    file_artist: str = "",
) -> tuple[bool, str]:
    """Associate a library-moved file with its download_queue item.

    Identity is the TRACK ARTIST + TITLE; the album is context, not identity.
    A queue row created from another release (or a Various Artists compilation
    whose ``album_artist`` is the performer) must still be linked, otherwise the
    moved file leaves the queue row orphaned in 'downloading'.

    Returns (success, error_message) so failures can be surfaced to the caller.
    """
    try:
        from db.repositories.queue import get_album_queue_tracks, update_queue_item
        from helpers.normalization_service import (
            edition_annotations_compatible,
            extract_track_disc,
            normalize_artist,
            normalize_match_text,
        )

        file_title = str(file_title or "")
        file_title_norm = normalize_match_text(file_title)
        file_artist_norm = normalize_artist(file_artist)
        album_norm = normalize_match_text(queue_album)
        file_num, _ = extract_track_disc(str(track_number or ""))

        def _credit_norms(value: str) -> set[str]:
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
            return {normalize_artist(name) for name in names if normalize_artist(name)}

        file_credit_norms = _credit_norms(file_artist)

        def _credit_matches(q: dict[str, Any]) -> bool:
            if not file_artist_norm:
                return False
            queue_norms = _credit_norms(str(q.get("artist") or "")) | _credit_norms(
                str(q.get("album_artist") or "")
            )
            return bool(file_credit_norms & queue_norms)

        def _same_album(q: dict[str, Any]) -> bool:
            return bool(album_norm) and (
                normalize_match_text(str(q.get("album") or "")) == album_norm
            )

        queue_items = get_album_queue_tracks(queue_artist, queue_album)
        if not queue_items or (
            file_artist_norm and not any(_credit_matches(q) for q in queue_items)
        ):
            try:
                from db.repositories.queue import get_active_queue
                _all = get_active_queue(limit=500) or []
                _a_norm = normalize_match_text(queue_artist)
                queue_items = [
                    q for q in _all
                    if _credit_matches(q)
                    or _same_album(q)
                    or (
                        _a_norm and (
                            _a_norm.startswith(normalize_match_text(str(q.get("artist") or ""))[:12])
                            or normalize_match_text(str(q.get("artist") or "")).startswith(_a_norm[:12])
                        )
                    )
                ]
            except Exception:
                queue_items = []

        if not queue_items:
            return False, "No matching queue items found"

        used: set[int] = set()
        target = None

        # 1. Same album + same position. A position only identifies a track
        #    inside the album it belongs to.
        if file_num is not None:
            for q in queue_items:
                if q.get("id") in used or str(q.get("status") or "").lower() in ("imported", "completed"):
                    continue
                if not _same_album(q):
                    continue
                q_num, _ = extract_track_disc(str(q.get("track_number") or ""))
                if q_num == file_num and edition_annotations_compatible(
                    file_title, str(q.get("title") or "")
                ):
                    target = q
                    used.add(int(q["id"]))
                    break

        # 2. Track artist + title, across albums. Prefer a candidate whose
        #    credit names the file's performer.
        if target is None:
            title_matches: list[dict[str, Any]] = []
            for q in queue_items:
                if q.get("id") in used or str(q.get("status") or "").lower() in ("imported", "completed"):
                    continue
                q_title_norm = normalize_match_text(str(q.get("title") or ""))
                if q_title_norm and q_title_norm == file_title_norm:
                    title_matches.append(q)
            for q in title_matches:
                if _credit_matches(q) or _same_album(q) or not file_artist_norm:
                    target = q
                    used.add(int(q["id"]))
                    break
            if target is None and title_matches:
                target = title_matches[0]
                used.add(int(target["id"]))

        if target is None:
            logger.debug(
                "No queue item matched for moved file",
                artist=queue_artist, album=queue_album, title=file_title,
            )
            return False, "No active queue item matches this track"

        queue_id = int(target["id"])
        
        try:
            update_queue_item(
                queue_id,
                status="imported",
                file_path=target_path,
                matched_file_path=target_path,
                music_file_path=target_path,
                found_filename=os.path.basename(target_path),
                release_mbid=release_mbid,
                release_id=release_mbid,
                release_source="musicbrainz",
                copied_individually=1,
            )
            logger.info(
                "Linked moved file to queue item",
                queue_id=queue_id, target=target_path, release_mbid=release_mbid,
            )
            return True, ""
        except Exception as up_exc:
            logger.error("Database update failed for queue item", queue_id=queue_id, error=str(up_exc))
            return False, f"Database update failed: {str(up_exc)}"
            
    except Exception as exc:
        logger.warning("Could not link moved file to queue item", error=str(exc))
        return False, str(exc)


def retry_matching_for_release(release_id: str) -> dict[str, Any]:
    try:
        with db_session() as session:
            result = session.execute(text("""
                SELECT id, monitoring_folder_path, total_tracks, discovered_count
                FROM musicbrainz_releases
                WHERE release_id = :release_id
            """), {"release_id": release_id})

            row = result.fetchone()
            if not row:
                return {"success": False, "error": "Release not found"}

            folder = row[1]
            total_tracks = row[2]
            discovered = row[3]

            result = session.execute(text("""
                SELECT track_number, track_title, track_artist
                FROM musicbrainz_release_tracks
                WHERE release_id = :release_id
                  AND status NOT IN ('discovered', 'finalized')
            """), {"release_id": release_id})

            unmatched = result.fetchall()

        return {
            "success": True,
            "release_id": release_id,
            "folder": folder,
            "total_tracks": total_tracks,
            "discovered_count": discovered,
            "unmatched_tracks": [
                {
                    "track_number": r[0],
                    "title": r[1],
                    "artist": r[2],
                }
                for r in unmatched
            ],
        }
    except Exception as e:
        logger.error("Retry match error", error=str(e), exc_info=True)
        return {"success": False, "error": str(e)}


def cancel_folder_downloads(folder_path: str) -> dict[str, Any]:
    try:
        with db_session() as session:
            result = session.execute(text("""
                SELECT id, release_id
                FROM musicbrainz_releases
                WHERE monitoring_folder_path = :folder
            """), {"folder": folder_path})

            row = result.fetchone()
            if not row:
                return {"success": False, "error": "Folder not recognized"}

            release_db_id = row[0]
            release_id = row[1]

            session.execute(text("""
                DELETE FROM download_queue
                WHERE mb_release_download_id = :id
            """), {"id": release_db_id})

            session.execute(text("""
                UPDATE musicbrainz_releases
                SET status = 'cancelled',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
            """), {"id": release_db_id})

        return {
            "success": True,
            "release_id": release_id,
            "folder": folder_path,
            "message": "Cancelled release downloads",
        }
    except Exception as e:
        logger.error("Cancel folder downloads error", error=str(e), exc_info=True)
        return {"success": False, "error": str(e)}


def check_folder_duplicates(folder_path: str, data: dict[str, Any]) -> dict[str, Any]:
    try:
        from db.repositories.queue import get_queue_items_by_folder
        items = get_queue_items_by_folder(folder_path)
        return {"success": True, "duplicates": items or [], "count": len(items or [])}
    except Exception as e:
        logger.error("Check folder duplicates error", error=str(e), exc_info=True)
        return {"success": False, "error": str(e)}


def process_album_existing(data: dict[str, Any]) -> dict[str, Any]:
    try:
        queue_id = (data or {}).get("queue_id")
        if not queue_id:
            return {"success": False, "error": "queue_id required"}
        from services.downloads.match_orchestrator import apply_mbid_match_batch
        return apply_mbid_match_batch(queue_ids=[int(queue_id)], new_mbid="", expand_tracks=False)
    except Exception as e:
        logger.error("Process album existing error", error=str(e), exc_info=True)
        return {"success": False, "error": str(e)}
