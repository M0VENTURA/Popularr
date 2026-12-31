"""Download filesystem scanning services."""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import structlog
from sqlalchemy import bindparam, text

from db.engine import db_session
from db.repositories.queue_admin import (
    find_existing_discovered_file,
    find_existing_discovered_file_values,
    insert_discovered_file,
)
from helpers.config_helpers import get_supported_audio_formats
from helpers.metadata_reader import read_mp3_metadata
from services.infrastructure.filesystem_service import (
    _original_archive_subfolder_name,
    resolve_downloads_dir,
    resolve_original_archive_dir,
)

logger = structlog.get_logger(__name__)

SUPPORTED_EXTENSIONS = get_supported_audio_formats()


@dataclass(slots=True)
class DiscoveredFile:
    filename: str
    full_path: str
    rel_path: str
    extension: str
    folder: str


def resolve_torrents_dir() -> str:
    root = os.environ.get("DOWNLOADS_DIR", "/downloads")
    torrents_dir = os.path.join(root, "torrents")
    return torrents_dir if os.path.isdir(torrents_dir) else resolve_downloads_dir()


def resolve_downloads_monitor_dir(_config: object | None = None) -> str:
    return resolve_downloads_dir()


_last_discovered_count: int | None = None


def discover_audio_files() -> list[DiscoveredFile]:
    """Filesystem-only scan for audio files across the configured downloads root."""
    downloads_dir = resolve_downloads_dir()
    if not os.path.isdir(downloads_dir):
        logger.warning("Downloads directory not found", downloads_dir=downloads_dir)
        return []

    archive_dir = resolve_original_archive_dir()
    _archive_name = _original_archive_subfolder_name()

    discovered: list[DiscoveredFile] = []
    for root, dirs, files in os.walk(downloads_dir):
        dirs[:] = [
            d for d in dirs
            if d != _archive_name
            and os.path.normpath(os.path.join(root, d)) != archive_dir
        ]
        for filename in sorted(files):
            _, ext = os.path.splitext(filename)
            ext = ext.lower()
            if ext in SUPPORTED_EXTENSIONS:
                full_path = os.path.join(root, filename)
                discovered.append(DiscoveredFile(
                    filename=filename,
                    full_path=full_path,
                    rel_path=os.path.relpath(full_path, downloads_dir),
                    extension=ext,
                    folder=root,
                ))

    global _last_discovered_count
    if _last_discovered_count != len(discovered):
        logger.info("Discovered audio files", count=len(discovered))
        _last_discovered_count = len(discovered)
    return discovered


def scan_downloads(_metadata_reader: Any = None) -> dict[str, object]:
    return {"success": True, "files": [file.full_path for file in discover_audio_files()]}


def get_scan_progress() -> dict[str, object]:
    return {"success": True, "progress": 0, "status": "idle"}


def verify_moved_files(_minutes_old: int = 30) -> dict[str, object]:
    return {"success": True, "verified": 0}


def check_completed_downloads() -> dict[str, object]:
    from services.downloads.download_completion_service import check_completed_downloads as _check
    return _check()


#: Discovered-file tag reads are slow on a network volume, and an unmatched file
#: is re-discovered on every pass. Cache the extracted metadata against
#: (path, mtime_ns, size): a file whose bytes and timestamp did not change gives
#: the same metadata without re-opening it with mutagen.
_DISCOVERED_META_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_DISCOVERED_META_CACHE_MAX = 4000
_DISCOVERED_META_LOCK = threading.Lock()


def clear_discovered_metadata_cache() -> None:
    """Drop the discovered-file metadata cache (tests / after a bulk move)."""
    with _DISCOVERED_META_LOCK:
        _DISCOVERED_META_CACHE.clear()


def _extract_discovered_metadata(file_path: str, filename: str) -> dict[str, str | None]:
    cache_key: tuple[str, int, int] | None = None
    try:
        stat = os.stat(file_path)
        cache_key = (file_path, stat.st_mtime_ns, stat.st_size)
    except OSError:
        cache_key = None
    if cache_key is not None:
        with _DISCOVERED_META_LOCK:
            cached = _DISCOVERED_META_CACHE.get(cache_key)
            if cached is not None:
                return dict(cached)
    meta: dict = {}
    try:
        meta = read_mp3_metadata(file_path) or {}
    except Exception:
        pass

    artist = str(meta.get("artist") or "").strip()
    album = str(meta.get("album") or "").strip()
    title = str(meta.get("title") or "").strip()
    year_raw = str(meta.get("year") or meta.get("date") or "").strip()
    track_raw = str(meta.get("track_number") or "").strip()

    stem = os.path.splitext(filename or os.path.basename(file_path or ""))[0]
    stem = re.sub(r"[\s_\-]?\d{10,}\s*$", "", stem).strip()
    folder = os.path.basename(os.path.dirname(file_path or "") or "")

    parts = [p.strip() for p in re.split(r"\s*[-–]\s*", stem) if p.strip()]
    if (not title or not artist) and parts:
        if not artist and len(parts) >= 2:
            artist = parts[0]
        if not album:
            if len(parts) >= 4:
                album = parts[1]
            elif len(parts) == 3 and re.match(r"^\d{1,3}$", parts[2]):
                album = parts[1]
        if not title:
            _rest = parts[1:] if len(parts) >= 2 else parts
            if _rest and re.match(r"^\d{1,3}$", _rest[0]):
                _rest = _rest[1:]
            title = " - ".join(_rest) if _rest else parts[-1]
            title = re.sub(r"\s*[-–]\s*\d{1,3}\s*$", "", title).strip()
        if not track_raw and parts and re.match(r"^\d{1,3}$", parts[0]):
            track_raw = parts[0]

    if not artist:
        folder_lower = folder.lower()
        if folder and folder_lower not in ("downloads", "music", "completed", "inbox"):
            artist = folder

    result = {
        "artist": artist or "Unidentified Artist",
        "album": album or "Unidentified Release",
        "title": title or stem or "Unidentified Track",
        "track_number": track_raw or None,
        "year": year_raw[:4] if year_raw else None,
    }
    if cache_key is not None:
        with _DISCOVERED_META_LOCK:
            _DISCOVERED_META_CACHE[cache_key] = dict(result)
            while len(_DISCOVERED_META_CACHE) > _DISCOVERED_META_CACHE_MAX:
                _DISCOVERED_META_CACHE.pop(next(iter(_DISCOVERED_META_CACHE)))
    return result


def _duplicate_cleanup_config(key: str, default: bool = True) -> bool:
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("features", {}).get("downloads_duplicate_cleanup") or {}
        return bool(cfg.get(key, default))
    except Exception:
        return default


def _quality_filter_config() -> dict[str, Any]:
    try:
        from helpers.config_helpers import get_config
        qf = (get_config() or {}).get("downloads", {}).get("quality_filter") or {}
    except Exception:
        qf = {}

    priorities = []
    for p in qf.get("priorities") or []:
        if isinstance(p, dict) and str(p.get("format") or "").strip():
            priorities.append(p)

    return {
        "enabled": bool(qf.get("enabled")),
        "reject_others": bool(qf.get("reject_others", True)),
        "bitrate_tolerance": int(qf.get("bitrate_tolerance") or 5),
        "priorities": priorities,
    }


def _quality_filter_signature(cfg: dict[str, Any]) -> str:
    """Stable identity of the active quality policy."""
    return repr((
        cfg.get("enabled"),
        cfg.get("reject_others"),
        cfg.get("bitrate_tolerance"),
        cfg.get("priorities"),
    ))


#: file path -> (mtime_ns, size, policy signature, ok, reason)
_QUALITY_FILTER_CACHE: dict[str, tuple[int, int, str, bool, str | None]] = {}
_QUALITY_FILTER_CACHE_MAX = 4000
#: (path, mtime_ns, size, policy signature) already logged as a rejection.
_QUALITY_FILTER_LOGGED: set[tuple] = set()


def _quality_filter_reject_key(file_path: str) -> tuple | None:
    """Cache key for the rejection LOG, so an unchanged file logs once.

    The same rejected ``SKZ2020/...m4a`` was re-logged on every discovery cycle
    because nothing remembered that this exact (file, size, mtime, policy) had
    already been evaluated.
    """
    cfg = _quality_filter_config()
    if not cfg["enabled"] or not cfg["priorities"]:
        return None
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    return (
        file_path,
        st.st_mtime_ns,
        st.st_size,
        _quality_filter_signature(cfg),
    )


def _matches_quality_filter(file_path: str) -> tuple[bool, str | None]:
    cfg = _quality_filter_config()
    if not cfg["enabled"] or not cfg["priorities"]:
        return True, None

    # Cached against (size, mtime, policy): a rejected file is NOT re-probed
    # every discovery cycle, and a changed file or changed settings re-evaluates.
    try:
        st = os.stat(file_path)
        cache_key = (st.st_mtime_ns, st.st_size, _quality_filter_signature(cfg))
    except OSError:
        cache_key = None
    if cache_key is not None:
        cached = _QUALITY_FILTER_CACHE.get(file_path)
        if cached is not None and cached[:3] == cache_key:
            return cached[3], cached[4]

    ext = os.path.splitext(file_path)[1].lower().lstrip(".")
    bitrate: int | None = None
    try:
        meta = read_mp3_metadata(file_path) or {}
        if meta.get("bitrate"):
            bitrate = int(round(float(meta["bitrate"]) / 1000))
    except Exception:
        bitrate = None

    tolerance = cfg["bitrate_tolerance"]
    ok = False
    reason: str | None = None
    for priority in cfg["priorities"]:
        if ext != str(priority.get("format") or "").lower():
            continue
        want = priority.get("bitrate_kbps")
        if want in (None, ""):
            ok, reason = True, None
            break
        try:
            want = int(want)
        except (TypeError, ValueError):
            ok, reason = True, None
            break
        if bitrate is None or abs(bitrate - want) <= tolerance:
            ok, reason = True, None
            break
    else:
        ok = False
        reason = f"{ext or 'unknown'} @ {bitrate or '?'}kbps doesn't match quality priorities"

    if cache_key is not None:
        _QUALITY_FILTER_CACHE[file_path] = (*cache_key, ok, reason)
        while len(_QUALITY_FILTER_CACHE) > _QUALITY_FILTER_CACHE_MAX:
            try:
                _QUALITY_FILTER_CACHE.pop(next(iter(_QUALITY_FILTER_CACHE)))
            except (StopIteration, KeyError):
                break
    return ok, reason


def _queue_has_active_match(meta: dict[str, Any]) -> bool:
    artist = str(meta.get("artist") or "").strip()
    title = str(meta.get("title") or "").strip()

    if not artist or not title or artist.lower().startswith("unidentified"):
        return False

    try:
        with db_session() as session:
            row = session.execute(
                text("""
                    SELECT id FROM download_queue
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND LOWER(title) = LOWER(:title)
                      AND status IN ('queued', 'searching', 'downloading')
                    LIMIT 1
                """),
                {"artist": artist, "title": title},
            ).fetchone()
            return row is not None
    except Exception:
        return False


def enqueue_discovered_files(
    files: list[DiscoveredFile],
    *,
    existing_values: set[str] | None = None,
) -> dict[str, int]:
    """Dedupe discovered files against the queue and insert the new ones."""
    queued = 0
    already_in_queue = 0
    quality_skipped = 0
    quality_filter = _quality_filter_config()

    for f in files:
        if existing_values is not None:
            existing = any(
                value in existing_values
                for value in (f.full_path, f.filename, f.rel_path)
                if value
            )
        else:
            existing = find_existing_discovered_file(
                file_path=f.full_path,
                filename=f.filename,
                rel_path=f.rel_path,
            )
        if existing:
            already_in_queue += 1
            continue

        matches_qf, qf_reason = _matches_quality_filter(f.full_path)
        if not matches_qf:
            if quality_filter["reject_others"]:
                quality_skipped += 1
                # Log an unchanged rejection ONCE, not on every scan.
                _reject_key = _quality_filter_reject_key(f.full_path)
                if _reject_key is None or _reject_key not in _QUALITY_FILTER_LOGGED:
                    logger.info("Skipped file due to quality filter", file_path=f.full_path, reason=qf_reason)
                    if _reject_key is not None:
                        _QUALITY_FILTER_LOGGED.add(_reject_key)
                        if len(_QUALITY_FILTER_LOGGED) > _QUALITY_FILTER_CACHE_MAX:
                            _QUALITY_FILTER_LOGGED.clear()
                continue
            logger.debug("Non-priority file kept", file_path=f.full_path, reason=qf_reason)

        meta = _extract_discovered_metadata(f.full_path, f.filename)
        if _queue_has_active_match(meta):
            already_in_queue += 1
            if _duplicate_cleanup_config("delete_duplicate_files", True):
                try:
                    from services.downloads.quality_dedup_service import prune_inferior_duplicate
                    prune_inferior_duplicate(meta, f.full_path)
                except Exception as _exc:
                    logger.debug("Duplicate prune skipped", error=str(_exc))
            continue

        # The three identity values the insert uses, computed ONCE so this
        # pre-check and the insert can never disagree about who the track is.
        artist = str(meta["artist"] or "Unidentified Artist")
        title = str(meta["title"] or f.filename)
        album = str(meta["album"] or "Unidentified Release")

        # The insert dedupes on (artist, title) and logs at INFO when it hits.
        # The two checks above look at the FILE, so a file whose TRACK is
        # already queued — under a path neither of them recognised — fell
        # through to the insert every single scan and re-logged
        # "Duplicate skipped: already in queue" for the same row, forever.
        # Ask the identical question first and count it instead.
        from db.repositories.queue import find_blocking_queue_item
        if find_blocking_queue_item(artist=artist, title=title, source="discovered"):
            already_in_queue += 1
            continue

        # ✅ FIX: import_group set to None so files don't all bundle together
        insert_discovered_file(
            artist=artist,
            title=title,
            album=album,
            album_artist=None,
            track_number=meta.get("track_number"),
            disc_number=None,
            year=meta.get("year"),
            duration=None,
            file_path=f.full_path,
            filename=f.filename,
            import_group=None,  
        )
        queued += 1

    return {"queued": queued, "already_in_queue": already_in_queue, "quality_skipped": quality_skipped}


def _count_library_file_paths(file_paths: list[str], *, chunk_size: int = 500) -> int:
    """Count how many discovered paths already exist in ``tracks`` (in bulk)."""
    if not file_paths:
        return 0
    found: set[str] = set()
    unique = sorted({str(p) for p in file_paths if p})
    try:
        with db_session() as session:
            for start in range(0, len(unique), max(1, chunk_size)):
                chunk = unique[start:start + max(1, chunk_size)]
                rows = session.execute(
                    text("SELECT file_path FROM tracks WHERE file_path IN :paths")
                    .bindparams(bindparam("paths", expanding=True)),
                    {"paths": chunk},
                ).fetchall() or []
                for row in rows:
                    mapping = getattr(row, "_mapping", None)
                    value = mapping.get("file_path") if mapping is not None else row[0]
                    if value is not None:
                        found.add(str(value))
    except Exception as exc:
        logger.debug("Library check failed", error=str(exc))
    return sum(1 for path in file_paths if path in found)


def discover_files() -> dict[str, Any]:
    files = discover_audio_files()
    file_paths = [f.full_path for f in files]
    total = len(file_paths)

    existing_values = None
    if files:
        existing_values = find_existing_discovered_file_values(
            [(f.full_path, f.filename, f.rel_path) for f in files]
        )
    enqueued = enqueue_discovered_files(files, existing_values=existing_values)
    queued = enqueued["queued"]
    already_in_queue = enqueued["already_in_queue"]
    quality_skipped = enqueued.get("quality_skipped", 0)

    if _duplicate_cleanup_config("prune_empty_folders", True):
        try:
            from services.infrastructure.fs_manager import FileSystemManager
            downloads_root = resolve_downloads_dir()
            music_root = os.environ.get("MUSIC_FOLDER", "/music")
            if downloads_root:
                FileSystemManager(downloads_root, music_root).cleanup_empty_dirs(Path(downloads_root))
        except Exception as _exc:
            logger.debug("Empty-folder prune skipped", error=str(_exc))

    already_in_library = _count_library_file_paths(file_paths)

    return {
        "success": True,
        "stats": {
            "scanned": total,
            "queued": queued,
            "already_in_queue": already_in_queue,
            "already_in_library": already_in_library,
            "quality_skipped": quality_skipped,
            "errors": [],
        },
        "files": file_paths,
    }
