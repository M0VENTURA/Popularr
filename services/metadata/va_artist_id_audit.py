"""Audit (and optionally repair) Various Artists track artist MBIDs.

On a Various Artists compilation, ``musicbrainz_artistid`` belongs to the TRACK
artist (Bloodhound Gang, Rage Against the Machine, …). Older imports stamped the
VA album-artist id (89ad4ac3-…) onto every track instead, so the song linked to
"Various Artists" instead of its performer.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import bindparam, text

from db.engine import db_session

VA_ARTIST_NAMES = frozenset({"various artists", "variousartist", "va", "v/a"})
VA_ARTIST_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _is_va(album_artist: str, album_artist_id: str) -> bool:
    return (
        album_artist.strip().casefold() in VA_ARTIST_NAMES
        or album_artist_id.strip().casefold() == VA_ARTIST_MBID.casefold()
    )


def _filename_map(rows: list[dict[str, Any]]) -> dict[str, str]:
    """The best performer MBID per track-artist name from non-VA rows."""
    votes: dict[str, Counter] = {}
    for row in rows:
        artist = _clean(row.get("artist")).casefold()
        album_artist = _clean(row.get("album_artist"))
        artist_id = _clean(row.get("musicbrainz_artistid"))
        album_artist_id = _clean(row.get("musicbrainz_albumartistid"))
        if not artist or not artist_id:
            continue
        if _is_va(album_artist, album_artist_id):
            continue
        if artist_id.casefold() == VA_ARTIST_MBID.casefold():
            continue
        if album_artist_id and artist_id.casefold() == album_artist_id.casefold():
            # A studio album where artist == album artist is still a valid id.
            pass
        votes.setdefault(artist, Counter())[artist_id] += 1
    return {
        artist: counter.most_common(1)[0][0]
        for artist, counter in votes.items()
    }


def audit_va_track_artist_ids(*, apply: bool = False) -> dict[str, Any]:
    """Audit all VA tracks; with ``apply=True`` repair contaminated rows/files."""
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT CAST(id AS TEXT) AS id, title, artist, album, "
                    "album_artist, musicbrainz_albumartistid, musicbrainz_artistid, "
                    "file_path FROM tracks"
                )
            ).mappings().all()
    except Exception as exc:
        return {"success": False, "error": str(exc)}

    rows = [dict(r) for r in rows]
    known = _filename_map(rows)
    findings: list[dict[str, Any]] = []
    counts = {"va_tracks": 0, "contaminated": 0, "missing": 0, "mismatch": 0, "ok": 0}

    for row in rows:
        album_artist = _clean(row.get("album_artist"))
        album_artist_id = _clean(row.get("musicbrainz_albumartistid"))
        if not _is_va(album_artist, album_artist_id):
            continue
        counts["va_tracks"] += 1
        artist = _clean(row.get("artist"))
        current = _clean(row.get("musicbrainz_artistid"))
        expected = known.get(artist.casefold(), "")
        if not current:
            counts["missing"] += 1
            status = "missing"
        elif current.casefold() == VA_ARTIST_MBID.casefold() or (
            album_artist_id
            and current.casefold() == album_artist_id.casefold()
        ):
            counts["contaminated"] += 1
            status = "contaminated"
        elif expected and current.casefold() != expected.casefold():
            counts["mismatch"] += 1
            status = "mismatch"
        else:
            counts["ok"] += 1
            status = "ok"
        if status != "ok":
            findings.append({
                "track_id": row.get("id"),
                "title": row.get("title"),
                "artist": artist,
                "album": row.get("album"),
                "status": status,
                "current_artist_mbid": current,
                "expected_artist_mbid": expected,
                "file_path": row.get("file_path"),
            })

    applied = 0
    if apply and findings:
        from services.metadata.tag_file_service import (
            resolve_music_file_path,
            update_file_tags,
        )
        from services.metadata.file_write_policy import filter_library_file_tags

        _file_tags = filter_library_file_tags({"musicbrainz_artistid": ""})

        for item in findings:
            track_id = str(item.get("track_id") or "")
            if not track_id:
                continue
            expected = str(item.get("expected_artist_mbid") or "")
            try:
                with db_session() as session:
                    session.execute(
                        text(
                            "UPDATE tracks SET musicbrainz_artistid = :mid "
                            "WHERE CAST(id AS TEXT) = :id"
                        ),
                        {"mid": expected or None, "id": track_id},
                    )
                    session.commit()
                applied += 1
            except Exception:
                continue
            path = resolve_music_file_path(
                str(item.get("file_path") or "") or None
            )
            if path and _file_tags:
                try:
                    update_file_tags(
                        path,
                        filter_library_file_tags(
                            {"musicbrainz_artistid": expected}
                        ),
                        force=True,
                    )
                except Exception:
                    pass

    return {
        "success": True,
        "applied": applied if apply else 0,
        "counts": counts,
        "findings": findings,
        "va_mbid": VA_ARTIST_MBID,
    }
