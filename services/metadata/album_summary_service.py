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

    return {
        "success": True,
        "artist": artist,
        "album": album,
        "missing": missing,
        "duplicates": duplicates,
        "missing_count": int(missing.get("missing_count") or 0),
        "duplicate_count": int(duplicates.get("duplicate_group_count") or 0),
    }
