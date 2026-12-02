"""V1 vs V2 comparison report for Star Rating Engine V2."""

from __future__ import annotations

import csv
import io
from typing import Any

from sqlalchemy import text

from db.engine import db_session

_COLUMNS = (
    "artist",
    "album",
    "title",
    "stars",
    "v2_stars",
    "v2_base_stars",
    "v2_demotion_reason",
    "v2_catalogue_identity",
    "v2_catalogue_size",
    "v2_single_override",
    "v2_catalogue_percentile",
    "v2_album_percentile",
    "v2_album_tier",
    "v2_album_strength",
    "v2_adjusted_score",
    "v2_single_confidence",
    "v2_five_star_route",
    "v2_reason",
    "v2_diagnostic",
    "listenbrainz_listens",
    "listenbrainz_users",
)


def build_rating_v2_comparison_csv(
    *,
    artist: str | None = None,
    album: str | None = None,
) -> str:
    where = ["v2_computed_at IS NOT NULL"]
    params: dict[str, Any] = {}
    if artist:
        where.append("COALESCE(NULLIF(album_artist, ''), artist) = :artist")
        params["artist"] = artist
    if album:
        where.append("album = :album")
        params["album"] = album
    sql = (
        "SELECT " + ", ".join(_COLUMNS) + " FROM tracks WHERE "
        + " AND ".join(where)
        + " ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album, disc_number, track_number"
    )
    with db_session() as session:
        rows = session.execute(text(sql), params).fetchall() or []

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Artist",
        "Album",
        "Track",
        "Current Stars",
        "V2 Stars",
        "V2 Base Stars",
        "V2 Demotion",
        "Catalogue Identity",
        "Catalogue Size",
        "Single Override",
        "Delta",
        "Catalogue Percentile",
        "Album Percentile",
        "Album Tier",
        "Album Strength",
        "Adjusted Score",
        "Single Confidence",
        "5★ Route",
        "Reason",
        "Diagnostic",
        "LB Listens",
        "LB Users",
    ])
    for row in rows:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        current = int(mapping.get("stars") or 0)
        v2 = int(mapping.get("v2_stars") or 0)
        writer.writerow([
            mapping.get("artist") or "",
            mapping.get("album") or "",
            mapping.get("title") or "",
            current,
            v2,
            mapping.get("v2_base_stars") or "",
            mapping.get("v2_demotion_reason") or "",
            mapping.get("v2_catalogue_identity") or "",
            mapping.get("v2_catalogue_size") or "",
            mapping.get("v2_single_override") or "",
            v2 - current if current or v2 else 0,
            _pct(mapping.get("v2_catalogue_percentile")),
            _pct(mapping.get("v2_album_percentile")),
            mapping.get("v2_album_tier") or "",
            _num(mapping.get("v2_album_strength")),
            _pct(mapping.get("v2_adjusted_score")),
            mapping.get("v2_single_confidence") or "",
            mapping.get("v2_five_star_route") or "",
            mapping.get("v2_reason") or "",
            mapping.get("v2_diagnostic") or "",
            mapping.get("listenbrainz_listens") or 0,
            mapping.get("listenbrainz_users") or 0,
        ])
    return buffer.getvalue()


def _pct(value: Any) -> str:
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return ""


def _num(value: Any) -> str:
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return ""
