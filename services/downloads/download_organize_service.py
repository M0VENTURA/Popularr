"""Download organisation service (high-level).

Orchestrates the complete file organisation flow:
- Sanitises filenames for filesystem safety.
- Resolves target paths from configurable naming format.
- Delegates file moves to ``download_organize_helpers``.

Path format is configurable via ``naming_format`` in ``config.yaml``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

import structlog

from helpers.config_helpers import get_config
from services.downloads.download_organize_helpers import (
    _build_target_path,
    move_track_to_library,
)
from services.infrastructure.base import get_infra

logger = structlog.get_logger(__name__)


def build_target_path(metadata: dict[str, Any], ext: str, music_root: Path) -> Path:
    """Generates the target path from the one shared naming format.

    Delegating to ``_build_target_path`` keeps queue imports, album renames
    and this "Move to Music" action on the same layout — the old duplicate
    implementation had its own format and no disc awareness, so multi-disc
    tracks all came out as 01, 02, …
    """
    return Path(
        _build_target_path(
            str(music_root),
            metadata.get("album_artist"),
            metadata.get("year"),
            metadata.get("album"),
            metadata.get("artist"),
            metadata.get("title"),
            metadata.get("track_number"),
            f"track{ext}",
            disc_number=metadata.get("disc_number"),
            multi_disc=metadata.get("multi_disc"),
        )
    )


def organize_track(track_metadata: dict[str, Any] | int, payload: dict[str, Any] | None = None) -> Dict[str, Any]:
    """The orchestrator for moving a track into the library."""
    queue_item = None
    if isinstance(track_metadata, int):
        from db.repositories.queue import get_queue_item

        queue_item = get_queue_item(track_metadata)
        if not queue_item:
            return {"success": False, "error": "Queue item not found"}

        payload = dict(payload or {})
        track_metadata = {
            "file_path": payload.get("file_path") or queue_item.get("file_path"),
            "artist": payload.get("artist") or queue_item.get("artist"),
            "title": payload.get("title") or queue_item.get("title"),
            "track_number": payload.get("track_number") or queue_item.get("track_number"),
            "disc_number": payload.get("disc_number") or queue_item.get("disc_number"),
            "multi_disc": payload.get("multi_disc"),
            "album_artist": payload.get("album_artist") or queue_item.get("album_artist"),
            "album": payload.get("album") or queue_item.get("album"),
            "year": payload.get("year") or queue_item.get("year"),
        }

    if not track_metadata.get("file_path"):
        return {"success": False, "error": "Missing file_path"}

    src = Path(track_metadata["file_path"])
    cfg = get_config()
    
    # --- STRICT BOUNDARY GUARD ---
    downloads_folder = Path(cfg.get("downloads", {}).get("folder", "/downloads")).resolve()
    src_resolved = src.resolve()
    
    try:
        is_in_downloads = src_resolved.is_relative_to(downloads_folder)
    except AttributeError:
        # Fallback for Python < 3.9
        is_in_downloads = str(src_resolved).startswith(str(downloads_folder))
        
    if not is_in_downloads:
        logger.warning(
            "Rejected auto-import: file is not in the configured downloads folder", 
            src=str(src), 
            downloads_folder=str(downloads_folder)
        )
        return {"success": False, "error": f"File originates outside the downloads folder ({downloads_folder})"}

    infra = get_infra()
    music_root_resolved = infra.fs.music_root.resolve()
    
    try:
        is_in_library = src_resolved.is_relative_to(music_root_resolved)
    except AttributeError:
        is_in_library = str(src_resolved).startswith(str(music_root_resolved))
        
    if is_in_library:
        logger.warning("Rejected auto-import: file is already inside the music library", src=str(src))
        return {"success": False, "error": "File is already inside the music library"}
    # -----------------------------

    if queue_item:
        # Best-effort, but failures must be VISIBLE: a skipped/failed write
        # means the library file keeps the downloaded file's own tags.
        try:
            if not _apply_stored_metadata(queue_item, track_metadata["file_path"]):
                logger.warning(
                    "File tags not written before move — library keeps downloaded tags",
                    queue_id=queue_item.get("id"),
                    path=track_metadata["file_path"],
                )
            # The shared writer resolves the album's existing release id and
            # folder year onto the queue item. Use the canonical year for the
            # destination too, or the file lands in a second folder.
            track_metadata["year"] = (
                queue_item.get("year") or track_metadata.get("year")
            )
        except Exception as _tag_exc:
            logger.warning(
                "Stored metadata not applied before move",
                queue_id=queue_item.get("id"),
                error=str(_tag_exc),
            )

    if not queue_item:
        # No queue row (a direct "Move to Music" request). Still adopt the
        # existing album's folder year so the destination matches the album.
        try:
            from services.downloads.download_completion_service import (
                _resolve_album_level_metadata,
            )

            probe = {
                "artist": track_metadata.get("artist"),
                "album_artist": track_metadata.get("album_artist"),
                "album": track_metadata.get("album"),
                "year": track_metadata.get("year"),
            }
            _resolve_album_level_metadata(probe)
            track_metadata["year"] = probe.get("year") or track_metadata.get("year")
        except Exception as _identity_exc:
            logger.debug(
                "Organize: album identity resolution failed",
                album=track_metadata.get("album"), error=str(_identity_exc),
            )

    target = build_target_path(
        track_metadata,
        src.suffix.lower(),
        infra.fs.music_root,
    )

    move_result = infra.fs.move_to_library(
        source_path=str(src),
        target=target,
        year=track_metadata.get("year"),
    )
    # Same DB write as the automatic completion path: persist the queue row's
    # release-level metadata (Release Name, Release Year, album MBIDs) onto the
    # landed library row, creating it when the library import has not run yet.
    if move_result.get("success") and queue_item and queue_item.get("id") is not None:
        try:
            from services.downloads.download_completion_service import (
                persist_import_metadata,
            )

            persist_import_metadata(
                queue_item.get("id"),
                str(move_result.get("target_path") or target),
            )
        except Exception as _persist_exc:
            logger.debug(
                "Organize: import metadata persist failed",
                queue_id=queue_item.get("id"), error=str(_persist_exc),
            )
    return move_result


def _apply_stored_metadata(queue_item: dict[str, Any], file_path: str) -> bool:
    """Best-effort write of the queue item's stored metadata to a file.

    Resolves the album's existing release id/year FIRST, so a manually
    organized missing track does not keep a second release id (or none) and
    split the album in Navidrome. Local implementation (rather than delegating)
    so a tag-writer exception still reaches ``organize_track``'s failure log.
    """
    if not queue_item or not file_path:
        return False

    try:
        from services.downloads.download_completion_service import (
            _resolve_album_level_metadata,
        )

        _resolve_album_level_metadata(queue_item)
    except Exception as exc:
        logger.debug(
            "Organize: album identity resolution failed",
            album=queue_item.get("album"), error=str(exc),
        )

    meta: dict[str, Any] = {
        "title": queue_item.get("title"),
        "artist": queue_item.get("artist"),
        "album": queue_item.get("album"),
        "album_artist": queue_item.get("album_artist") or queue_item.get("artist"),
        "year": queue_item.get("year"),
        "track_number": queue_item.get("track_number"),
        "disc_number": queue_item.get("disc_number"),
    }
    meta = {k: v for k, v in meta.items() if v not in (None, "")}
    if queue_item.get("recording_mbid"):
        meta["recording_mbid"] = queue_item["recording_mbid"]
    if queue_item.get("release_mbid") or queue_item.get("release_id"):
        meta["release_mbid"] = queue_item.get("release_mbid") or queue_item.get("release_id")
    if queue_item.get("musicbrainz_releasegroupid"):
        meta["musicbrainz_releasegroupid"] = queue_item["musicbrainz_releasegroupid"]
    if not meta:
        return False

    from services.metadata.tag_file_service import update_file_metadata
    return bool(update_file_metadata(file_path, meta))


def rename_and_move_file(file_path: str, metadata: dict[str, Any]) -> Dict[str, Any]:
    """Compatibility wrapper used by the download processing pipeline."""
    src = Path(file_path)
    cfg = get_config()
    
    # --- STRICT BOUNDARY GUARD ---
    downloads_folder = Path(cfg.get("downloads", {}).get("folder", "/downloads")).resolve()
    src_resolved = src.resolve()
    
    try:
        is_in_downloads = src_resolved.is_relative_to(downloads_folder)
    except AttributeError:
        is_in_downloads = str(src_resolved).startswith(str(downloads_folder))
        
    if not is_in_downloads:
        logger.warning("Rejected move: file is not in the configured downloads folder", file_path=file_path)
        return {"success": False, "error": "File originates outside the downloads folder"}
    # -----------------------------

    track = {
        "file_path": file_path,
        "artist": metadata.get("artist"),
        "title": metadata.get("title"),
        "track_number": metadata.get("track_number"),
    }
    release_metadata = {
        "album_artist": metadata.get("album_artist"),
        "album": metadata.get("album"),
        "year": metadata.get("year"),
    }
    return move_track_to_library(track, release_metadata, os.environ.get("MUSIC_ROOT", "/music"))


def organize_folder(folder_path: str, payload: dict[str, Any] | None = None) -> Dict[str, Any]:
    return {"success": True, "folder_path": folder_path, "processed": 0, "results": []}


def organize_single_file(file_path: str, payload: dict[str, Any] | None = None) -> Dict[str, Any]:
    return organize_track({"file_path": file_path, **(payload or {})})


def merge_folders(payload: dict[str, Any] | None = None) -> Dict[str, Any]:
    return {"success": True, "merged": 0, "payload": payload or {}}
