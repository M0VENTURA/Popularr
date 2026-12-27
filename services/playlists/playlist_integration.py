"""Playlist integration primitives (SPEC Phase 4).

Pure selection/hash/verification helpers used by the playlist builders and
regression tests. Selection consumes COMMITTED rows only (stars/genres passed in
from the database), never provisional in-memory values.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

MIN_STARS = 4


def _get(row: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
    try:
        return row.get(key, default)
    except AttributeError:
        return getattr(row, key, default)


def _artist_key(row: Mapping[str, Any] | Any) -> str:
    return str(
        _get(row, "album_artist") or _get(row, "artist") or ""
    ).strip().casefold()


def _reach(row: Mapping[str, Any] | Any) -> float:
    try:
        return float(_get(row, "lastfm_listeners") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def select_top_tracks(
    rows: list[Mapping[str, Any]],
    *,
    max_tracks: int | None = None,
    max_per_artist: int | None = None,
    min_stars: int = MIN_STARS,
) -> dict[str, Any]:
    """5★ first, then 4★; artist caps; deterministic tie-breaks."""
    eligible = [
        row for row in rows
        if int(_get(row, "stars") or 0) >= int(min_stars)
        and not bool(_get(row, "exclude_from_stats"))
    ]
    eligible.sort(
        key=lambda row: (
            -int(_get(row, "stars") or 0),
            -_reach(row),
            -float(_get(row, "v2_adjusted_score") or _get(row, "final_score") or 0.0),
            str(_get(row, "canonical_song_id") or ""),
            str(_get(row, "id") or ""),
        )
    )
    counts: dict[str, int] = {}
    seen_canonical: set[str] = set()
    selected: list[Mapping[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for row in eligible:
        canonical = str(_get(row, "canonical_song_id") or "").strip().casefold()
        if canonical and canonical in seen_canonical:
            excluded.append({
                "id": str(_get(row, "id") or ""),
                "reason": "CANONICAL_DUPLICATE",
                "canonical_song_id": canonical,
                "stars": int(_get(row, "stars") or 0),
            })
            continue
        artist = _artist_key(row)
        cap = int(max_per_artist or 0)
        if cap > 0 and counts.get(artist, 0) >= cap:
            excluded.append({
                "id": str(_get(row, "id") or ""),
                "reason": "ARTIST_CAP",
                "artist": artist,
                "stars": int(_get(row, "stars") or 0),
            })
            continue
        selected.append(row)
        counts[artist] = counts.get(artist, 0) + 1
        if canonical:
            seen_canonical.add(canonical)
    if max_tracks:
        for row in selected[int(max_tracks):]:
            excluded.append({
                "id": str(_get(row, "id") or ""),
                "reason": "PLAYLIST_CAPACITY",
                "stars": int(_get(row, "stars") or 0),
            })
        selected = selected[: int(max_tracks)]

    selected_ids = {str(_get(row, "id") or "") for row in selected}
    eligible_5 = sum(
        1 for row in eligible if int(_get(row, "stars") or 0) == 5
    )
    diagnostics = {
        "candidate_count": len(rows),
        "eligible_5star_count": eligible_5,
        "eligible_4star_count": len(eligible) - eligible_5,
        "selected_5star_count": sum(
            1 for row in selected if int(_get(row, "stars") or 0) == 5
        ),
        "selected_4star_count": sum(
            1 for row in selected if int(_get(row, "stars") or 0) == 4
        ),
        "excluded_below_rating_count": sum(
            1 for row in rows
            if int(_get(row, "stars") or 0) < int(min_stars)
        ),
        "excluded_artist_cap_count": sum(
            1 for entry in excluded if entry["reason"] == "ARTIST_CAP"
        ),
        "excluded_canonical_duplicate_count": sum(
            1 for entry in excluded if entry["reason"] == "CANONICAL_DUPLICATE"
        ),
        "selected_ids": sorted(selected_ids),
        "exclusions": excluded,
    }
    # SPEC §4: no selected 4★ while an eligible 5★ was excluded for ranking.
    lower_with_higher = [
        entry for entry in excluded
        if entry["reason"] == "PLAYLIST_CAPACITY" and entry["stars"] == 5
        and any(
            int(_get(row, "stars") or 0) == 4 for row in selected
        )
    ]
    diagnostics["lower_star_selected_while_eligible_higher_star_available"] = len(
        lower_with_higher
    )
    return {"selected": selected, "diagnostics": diagnostics}


def playlist_input_hash(
    playlist_name: str,
    rows: list[Mapping[str, Any]],
    *,
    config_version: str = "",
    max_tracks: int | None = None,
    max_per_artist: int | None = None,
) -> str:
    """Deterministic fingerprint of the membership inputs (SPEC §15)."""
    payload = []
    for row in sorted(
        rows, key=lambda r: str(_get(r, "canonical_song_id") or _get(r, "id") or "")
    ):
        payload.append({
            "id": str(_get(row, "id") or ""),
            "canonical": str(_get(row, "canonical_song_id") or ""),
            "stars": int(_get(row, "stars") or 0),
            "genres": sorted(
                str(g).strip()
                for g in (
                    _get(row, "final_core_genres")
                    or _get(row, "genres") or []
                )
                if str(g).strip()
            ) if isinstance(
                _get(row, "final_core_genres") or _get(row, "genres"), (list, tuple)
            ) else str(_get(row, "final_core_genres") or _get(row, "genres") or ""),
            "version_class": str(_get(row, "version_class") or ""),
            "artist": _artist_key(row),
            "catalogue_percentile": _get(row, "v2_catalogue_percentile"),
            "album_percentile": _get(row, "v2_album_percentile"),
            "adjusted_score": _get(row, "v2_adjusted_score"),
            "lb_users": int(_get(row, "listenbrainz_users") or 0),
        })
    blob = json.dumps(
        {
            "playlist": playlist_name,
            "config_version": config_version,
            "max_tracks": max_tracks,
            "max_per_artist": max_per_artist,
            "tracks": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def membership_status(
    requested_ids: list[str], stored_ids: list[str]
) -> dict[str, Any]:
    """SPEC §12: compare requested and stored membership."""
    requested = [str(v) for v in requested_ids or []]
    stored = [str(v) for v in stored_ids or []]
    missing = [track_id for track_id in requested if track_id not in set(stored)]
    extra = [track_id for track_id in stored if track_id not in set(requested)]
    if requested == stored:
        status = "SUCCESS"
    elif not stored:
        status = "FAILED"
    else:
        status = "PARTIAL"
    return {
        "status": status,
        "requested_count": len(requested),
        "stored_count": len(stored),
        "unresolved_ids": missing,
        "extra_ids": extra,
    }
