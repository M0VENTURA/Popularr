"""Clean album-level genres already stored on Various Artists tracks.

The scan's VA genre path used to fall back to the compilation's release-group
genres (and to the album-level Discogs release), so a VA track with no genres of
its own could inherit the whole album's genres. The scan no longer writes them;
this service repairs the rows already written.

Rules (matching the scan fix):
  * MusicBrainz: use the RECORDING's own genres. If the recording has genres,
    store those; if it has none (or the track has no recording MBID), clear the
    column rather than falling back to the release group.
  * Discogs: the app only ever had the COMPILATION's release genres, so clear
    the column. A genre resync/tag sync can later rebuild the final ``genres``
    from each track's own sources.

The service is dry-run by default at the tool level. A MusicBrainz lookup that
was dropped by the open circuit breaker is reported as unknown and leaves the
row untouched — an outage must never look like "this recording has no genres".
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session
from services.enrichment.genre_aggregation_service import is_track_affiliation_tag

logger = structlog.get_logger(__name__)

#: Album artists that mean "this is a Various Artists compilation".
VA_ALBUM_ARTISTS = (
    "various artists",
    "various",
    "va",
    "v/a",
    "compilation",
    "soundtrack",
    "soundtracks",
)


def _parse_genres(raw: Any) -> list[str]:
    """The stored genre value as a list of names (JSON list/dict/CSV/None)."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        entries = list(raw)
    elif isinstance(raw, dict):
        entries = [raw]
    else:
        value = str(raw).strip()
        if not value or value.lower() in ("null", "none", "[]", "{}"):
            return []
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return [part.strip() for part in value.split(",") if part.strip()]
        return _parse_genres(parsed)

    names: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("tag") or "").strip()
        else:
            name = str(entry or "").strip()
        if name and name.casefold() not in {n.casefold() for n in names}:
            names.append(name)
    return names


def _genre_names(entries: list[Any]) -> list[str]:
    """Genre/tag entries ordered by vote count, minus affiliation markers."""
    from services.popularity.stages.track_stage import _genre_entries_by_vote

    return [
        name
        for name in _genre_entries_by_vote(entries)
        if name and not is_track_affiliation_tag(name)
    ]


def plan_va_track_cleanup(
    *,
    musicbrainz_genres: Any,
    discogs_genres: Any,
    recording_genres: list[str],
    recording_lookup_ok: bool,
) -> dict[str, str | None] | None:
    """Decide the VA track's new source values, or None when nothing changes.

    ``recording_lookup_ok`` is False when MusicBrainz could not answer (the
    circuit breaker dropped the request); the row is then left alone.
    """
    if not recording_lookup_ok:
        return None

    exact = [str(name).strip() for name in (recording_genres or []) if str(name).strip()]
    exact = [name for name in exact if not is_track_affiliation_tag(name)]
    current_mb = _parse_genres(musicbrainz_genres)
    has_discogs = bool(_parse_genres(discogs_genres))

    same_mb = [name.casefold() for name in current_mb] == [
        name.casefold() for name in exact
    ]
    if same_mb and not has_discogs:
        return None

    return {
        "musicbrainz_genres": json.dumps(exact, ensure_ascii=False) if exact else None,
        "discogs_genres": None,
    }


def recording_genres_for(recording_mbid: str) -> tuple[bool, list[str]]:
    """``(lookup_ok, names)`` for one recording's own MusicBrainz genres.

    ``lookup_ok`` is False when the request was dropped by the circuit breaker
    or raised; that is not evidence the recording has no genres.
    """
    if not recording_mbid:
        return True, []

    from api_clients.musicbrainz_http import (
        circuit_drop_count,
        circuit_remaining_seconds,
    )
    from services.enrichment.musicbrainz_service import get_shared_mb_client

    client = get_shared_mb_client()
    drops_before = circuit_drop_count()
    try:
        recording = client.get_recording(str(recording_mbid), inc="genres+tags") or {}
    except Exception as exc:
        logger.debug(
            "Recording genre lookup failed", recording_mbid=recording_mbid, error=str(exc)
        )
        return False, []

    if circuit_drop_count() != drops_before or circuit_remaining_seconds() > 0:
        return False, []

    entries = recording.get("genres") or recording.get("tags") or []
    return True, _genre_names(entries)


def iter_va_tracks(
    *,
    limit: int | None = None,
    artist: str | None = None,
    album: str | None = None,
) -> list[dict[str, Any]]:
    """VA compilation tracks that still carry a source genre value."""
    placeholders = ", ".join(f":va{i}" for i in range(len(VA_ALBUM_ARTISTS)))
    params: dict[str, Any] = {
        f"va{i}": value for i, value in enumerate(VA_ALBUM_ARTISTS)
    }
    where = [
        f"LOWER(TRIM(COALESCE(album_artist, ''))) IN ({placeholders})",
        "(COALESCE(CAST(musicbrainz_genres AS TEXT), '') <> '' "
        "OR COALESCE(CAST(discogs_genres AS TEXT), '') <> '')",
    ]
    if artist:
        where.append("LOWER(COALESCE(artist, '')) = LOWER(:artist)")
        params["artist"] = artist
    if album:
        where.append("LOWER(COALESCE(album, '')) = LOWER(:album)")
        params["album"] = album
    if limit and int(limit) > 0:
        params["limit"] = int(limit)

    sql = (
        "SELECT id, title, artist, album, album_artist, recording_mbid, "
        "musicbrainz_genres, discogs_genres FROM tracks "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY album, disc_number, track_number"
    )
    if "limit" in params:
        sql += " LIMIT :limit"

    with db_session() as session:
        rows = session.execute(text(sql), params).mappings().all()
    return [dict(row) for row in rows]


def cleanup_va_album_genres(
    *,
    apply: bool = False,
    limit: int | None = None,
    artist: str | None = None,
    album: str | None = None,
) -> dict[str, Any]:
    """Plan (and optionally apply) the VA genre cleanup.

    Run a genre resync/tag sync afterwards to rebuild the final ``genres`` and
    write the file tags.
    """
    rows = iter_va_tracks(limit=limit, artist=artist, album=album)
    summary: dict[str, Any] = {
        "apply": bool(apply),
        "examined": len(rows),
        "changed": 0,
        "mb_cleared": 0,
        "mb_reset_to_recording": 0,
        "discogs_cleared": 0,
        "unchanged": 0,
        "skipped_lookup_failed": 0,
    }

    for index, row in enumerate(rows, start=1):
        lookup_ok, exact = recording_genres_for(
            str(row.get("recording_mbid") or "").strip()
        )
        if not lookup_ok:
            summary["skipped_lookup_failed"] += 1
            continue

        change = plan_va_track_cleanup(
            musicbrainz_genres=row.get("musicbrainz_genres"),
            discogs_genres=row.get("discogs_genres"),
            recording_genres=exact,
            recording_lookup_ok=True,
        )
        if change is None:
            summary["unchanged"] += 1
            continue

        summary["changed"] += 1
        if change["musicbrainz_genres"] is None:
            summary["mb_cleared"] += 1
        else:
            summary["mb_reset_to_recording"] += 1
        if _parse_genres(row.get("discogs_genres")):
            summary["discogs_cleared"] += 1

        if apply:
            with db_session() as session:
                session.execute(
                    text(
                        "UPDATE tracks SET "
                        "musicbrainz_genres = CAST(:mb AS JSONB), "
                        "discogs_genres = CAST(:discogs AS JSONB) "
                        "WHERE id = :track_id"
                    ),
                    {
                        "mb": change["musicbrainz_genres"],
                        "discogs": change["discogs_genres"],
                        "track_id": row.get("id"),
                    },
                )
                session.commit()

        if index % 25 == 0:
            logger.info(
                "VA genre cleanup progress",
                examined=index,
                changed=summary["changed"],
                total=len(rows),
            )

    return summary
