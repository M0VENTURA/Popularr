"""Audit albums whose tracks disagree on album-level tags.

Navidrome groups a release by its album-level tags (release id, or the
albumartistid + album + albumversion + releasedate fallback). One row with a
different total, label, release date or artist id is enough to split the
album, so this audit lists every album where those values are not identical.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import text

from db.engine import db_session

#: Album-level columns compared across the tracks of one album.
AUDIT_FIELDS: tuple[str, ...] = (
    "album",
    "album_artist",
    "musicbrainz_albumid",
    "musicbrainz_album_mbid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumartistid",
    "releasedate",
    "originaldate",
    "originalyear",
    "year",
    "release_year",
    "tracktotal",
    "disctotal",
    "recordlabel",
    "catalognumber",
    "barcode",
    "releasetype",
    "releasestatus",
    "releasecountry",
    "media",
    "script",
    "language",
    "asin",
)

_KEY_COLUMNS = ("artist", "album_artist", "album")
_SELECT_COLUMNS = ("id", "disc_number", *_KEY_COLUMNS, *AUDIT_FIELDS)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _album_key(album_artist: str, artist: str, album: str) -> tuple[str, str]:
    return (
        (album_artist or artist or "").strip().casefold(),
        (album or "").strip().casefold(),
    )


def audit_album_tag_consistency(
    *,
    artist: str | None = None,
    album: str | None = None,
) -> dict[str, Any]:
    """Return albums whose track rows disagree on any album-level field.

    Also checks the expected ``tracktotal`` (row count) and ``disctotal``
    (distinct discs) against what the rows carry.
    """
    columns = ", ".join(_SELECT_COLUMNS)
    where: list[str] = []
    params: dict[str, Any] = {}
    if artist:
        where.append(
            "LOWER(TRIM(COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)))) "
            "= LOWER(:artist)"
        )
        params["artist"] = artist.strip()
    if album:
        where.append("LOWER(TRIM(album)) = LOWER(:album)")
        params["album"] = album.strip()
    sql = f"SELECT {columns} FROM tracks"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album"

    try:
        with db_session() as session:
            rows = session.execute(text(sql), params).mappings().all()
    except Exception as exc:
        return {"albums": [], "count": 0, "error": str(exc)}

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        artist_name = _clean(row.get("album_artist")) or _clean(row.get("artist"))
        album_name = _clean(row.get("album"))
        if not album_name:
            continue
        grouped.setdefault(_album_key(artist_name, _clean(row.get("artist")), album_name), []).append(
            dict(row)
        )

    findings: list[dict[str, Any]] = []
    for rows_in_album in grouped.values():
        if len(rows_in_album) < 2:
            continue
        label_artist = _clean(rows_in_album[0].get("album_artist")) or _clean(
            rows_in_album[0].get("artist")
        )
        label_album = _clean(rows_in_album[0].get("album"))
        fields_out: dict[str, Any] = {}
        for field in AUDIT_FIELDS:
            counts = Counter(_clean(r.get(field)) for r in rows_in_album)
            if len(counts) > 1:
                fields_out[field] = {
                    "values": dict(counts.most_common()),
                    "distinct": len(counts),
                }
        # Expected totals: the album's row count and distinct disc count.
        expected_total = str(len(rows_in_album))
        disc_values = {
            _clean(r.get("disc_number")).split("/")[0].strip()
            for r in rows_in_album
            if _clean(r.get("disc_number"))
        }
        disc_values.discard("")
        expected_disc_total = str(max(1, len(disc_values)))
        for field, expected in (
            ("tracktotal", expected_total),
            ("disctotal", expected_disc_total),
        ):
            values = {_clean(r.get(field)) for r in rows_in_album}
            # A CSV tracklist may legitimately set a total larger than the
            # library row count (missing tracks are not rows yet). Only flag a
            # consistent total when it is SMALLER than the structural minimum;
            # disagreements are already captured above.
            if len(values) == 1:
                only = next(iter(values))
                if only.isdigit() and int(only) >= int(expected):
                    continue
            entry = fields_out.setdefault(
                field,
                {
                    "values": dict(Counter(_clean(r.get(field)) for r in rows_in_album).most_common()),
                    "distinct": len(values),
                },
            )
            entry["expected"] = expected
        if fields_out:
            findings.append({
                "artist": label_artist,
                "album": label_album,
                "tracks": len(rows_in_album),
                "fields": fields_out,
            })

    findings.sort(key=lambda item: (item["artist"].casefold(), item["album"].casefold()))
    return {
        "albums": findings,
        "count": len(findings),
        "tracks_scanned": len(rows),
    }
