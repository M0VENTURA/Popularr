"""One read model for an album page's background findings.

The album page currently asks separately for missing tracks and duplicate
badges, then decorates the same table from two responses. Keeping the two
findings in one service gives the page a single contract to migrate onto and
keeps the definitions (release scope, ignored rows, duplicate identity) in the
same place.
"""

from __future__ import annotations

from typing import Any


def build_album_summary(
    artist: str,
    album: str,
    release_mbid: str = "",
) -> dict[str, Any]:
    """Return the album's missing and duplicate findings together.

    Read-only. ``release_mbid`` is optional: when supplied, duplicate version
    recommendations can use that release's own track lengths; without it they
    fall back to the missing-track snapshot / majority rules.
    """
    from services.metadata.album_missing_service import (
        find_duplicate_tracks,
        get_missing_tracks_from_db,
    )

    missing = get_missing_tracks_from_db(artist, album) or {}
    duplicates = find_duplicate_tracks(artist, album, release_mbid) or {}

    # File-path and release-group health use the same rows the album page
    # renders, so the combined read model can eventually replace the separate
    # server-side warnings too.
    health: dict[str, Any] = {
        "path_mismatch_count": 0,
        "path_reference": "",
        "path_folder_count": 0,
        "release_group_count": 0,
    }
    try:
        from db.engine import db_session
        from services.metadata.album_path_repair_service import (
            classify_album_path_mismatches,
        )
        from sqlalchemy import text

        with db_session() as session:
            rows = [
                dict(r._mapping)
                for r in session.execute(
                    text(
                        "SELECT id, title, album, album_artist, artist, file_path, "
                        "musicbrainz_releasegroupid FROM tracks "
                        "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                        "  AND LOWER(COALESCE(album, '')) = LOWER(:album)"
                    ),
                    {"artist": artist, "album": album},
                ).fetchall() or []
            ]
        path = classify_album_path_mismatches(rows, album)
        groups = {
            str(row.get("musicbrainz_releasegroupid") or "").strip().casefold()
            for row in rows
            if str(row.get("musicbrainz_releasegroupid") or "").strip()
        }
        health.update({
            "path_mismatch_count": int(path.get("mismatch_count") or 0),
            "path_reference": str(path.get("reference") or ""),
            "path_folder_count": int(path.get("folder_count") or 0),
            "release_group_count": len(groups),
        })
    except Exception:
        pass

    return {
        "success": True,
        "artist": artist,
        "album": album,
        "missing": missing,
        "duplicates": duplicates,
        "missing_count": int(missing.get("missing_count") or 0),
        "duplicate_count": int(duplicates.get("duplicate_group_count") or 0),
        "health": health,
    }
