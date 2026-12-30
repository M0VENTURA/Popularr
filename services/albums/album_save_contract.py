"""Stable input/result contract for the album-save migration.

This is the first slice of moving the album POST handler behind a service.
It deliberately contains no database or filesystem work: the route still owns
behaviour until each phase is migrated and tested.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

#: Columns a staged MusicBrainz review may write. Never derived from request
#: input, so a crafted payload cannot reach an arbitrary column.
STAGED_WRITABLE: frozenset[str] = frozenset({
    "title", "track_number", "disc_number", "mbid",
    "writer", "musicbrainz_genres", "is_cover", "original_cover_artist",
    "artist", "composer", "lyricist",
    "musicbrainz_releasetrackid", "musicbrainz_artistid",
    "musicbrainz_workid", "isrc", "recording_mbid",
})

FORM_IDENTIFIER_FIELDS: dict[str, tuple[str, ...]] = {
    "album_mbid": ("album_mbid", "musicbrainz_release_id", "mbid"),
    "album_rg_mbid": (
        "album_release_group_mbid",
        "musicbrainz_release_group_id",
        "release_group_mbid",
    ),
}


@dataclass
class AlbumSaveInput:
    new_title: str = ""
    new_artist: str = ""
    release_year: str = ""
    original_year: str = ""
    release_title: str = ""
    release_group_disambiguation: str = ""
    album_type: str = ""
    track_artist: str = ""
    track_composer: str = ""
    track_comment: str = ""
    album_mbid: str = ""
    album_rg_mbid: str = ""
    discogs_id: str = ""
    artist_mbid: str = ""
    genres_str: str = ""
    cover_url: str = ""
    album_mbid_field: str | None = None
    album_rg_field: str | None = None
    artist_mbid_present: bool = False
    discogs_present: bool = False
    staged_updates: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def album_mbid_is_group(self) -> bool:
        """True when the release box holds the release-group UUID."""
        return bool(
            self.album_mbid
            and self.album_rg_mbid
            and self.album_mbid.casefold() == self.album_rg_mbid.casefold()
        )

    @property
    def genres_list(self) -> list[str]:
        """Split the album genre box into canonical chips."""
        import re

        return [
            part.strip()
            for part in re.split(r"[,;/\\]+", self.genres_str or "")
            if part.strip()
        ]

    @staticmethod
    def displayed_artist_mbid(tracks: list[dict[str, Any]]) -> str:
        """The artist id the page's single Artist ID box renders.

        The album-artist column wins over a track-artist id; otherwise a
        compilation would show (and later fan out) the first track's artist.
        """
        for track in tracks:
            for column in ("musicbrainz_albumartistid", "musicbrainz_artistid"):
                value = str(track.get(column) or "").strip()
                if value:
                    return value
        return ""

    @classmethod
    def from_form(cls, form: Any) -> "AlbumSaveInput":
        def value(*names: str) -> str:
            for name in names:
                if name in form:
                    return str(form.get(name) or "").strip()
            return ""

        album_field = next(
            (name for name in FORM_IDENTIFIER_FIELDS["album_mbid"] if name in form),
            None,
        )
        rg_field = next(
            (name for name in FORM_IDENTIFIER_FIELDS["album_rg_mbid"] if name in form),
            None,
        )
        return cls(
            new_title=value("album_title"),
            new_artist=value("album_artist"),
            release_year=value("release_year"),
            original_year=value("album_originalyear"),
            release_title=value("album_release_title"),
            release_group_disambiguation=value(
                "album_release_group_disambiguation"
            ),
            album_type=value("album_type"),
            track_artist=value("track_artist"),
            track_composer=value("track_composer"),
            track_comment=value("track_comment"),
            album_mbid=value(album_field) if album_field else "",
            album_rg_mbid=value(rg_field) if rg_field else "",
            discogs_id=value("album_discogs_id"),
            artist_mbid=value("artist_mbid"),
            genres_str=value("album_genres"),
            cover_url=value("cover_art_url"),
            album_mbid_field=album_field,
            album_rg_field=rg_field,
            artist_mbid_present="artist_mbid" in form,
            discogs_present="album_discogs_id" in form,
            staged_updates=_parse_staged(form),
        )


def _parse_staged(form: Any) -> dict[str, dict[str, Any]]:
    raw = str(form.get("staged_track_updates") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for track_id, entry in parsed.items():
        if not isinstance(entry, dict):
            continue
        changes: dict[str, Any] = {}
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            name = str(change.get("field") or "").strip()
            if not name:
                continue
            changes[name] = (
                change["value"] if "value" in change else change.get("proposed")
            )
            if change.get("original_cover_artist"):
                changes["original_cover_artist"] = change["original_cover_artist"]
        if changes:
            out[str(track_id)] = changes
    return out


@dataclass
class AlbumSaveResult:
    """What the DATABASE phase reports back to the route.

    The file/cover/disk half of the save reports separately —
    :class:`services.albums.album_save_file_phase.AlbumFilePhaseResult` — because
    it runs AFTER this one and its counters mean different things (a backgrounded
    or abandoned disk phase has NOT confirmed any write). The file fields kept
    here are the historical placeholders from the first slice; the route reads
    the file phase's result instead.

    ⚠️ ``db_failures`` is not cosmetic. A refused write must never fall through
    to the "No changes were made." flash — that told the user their edit was a
    no-op when the database had actually rejected it.
    """

    #: Rows written (``updated_count`` in the handler). Album-wide identity
    #: fan-out can RAISE this beyond the number of rows on the page.
    updated_count: int = 0
    #: Writes the database REFUSED.
    db_failures: int = 0
    #: Live/acoustic title markers reverted for a reclassified album.
    reverted_live_count: int = 0
    #: Genre writes that matched no rows (see ``update_track_genres``).
    genre_write_failures: int = 0
    #: Tracks this save actually wrote album genres to. Genres bypass the track
    #: payload, so a genres-only save would otherwise report no changes.
    genre_only_writes: int = 0
    #: Tracks that KEPT their own track-level genres (they outrank the album's).
    genre_tracks_kept: int = 0
    #: ``(track_id, track_row, payload, strip_disc_numbers)`` — collected by the
    #: DB phase, written by the route's file phase.
    file_jobs: list[tuple[Any, dict[str, Any], dict[str, Any], bool]] = field(
        default_factory=list
    )

    file_failures: int = 0
    file_synced: bool = False
    backgrounded: bool = False
    abandoned: bool = False
    flashes: list[tuple[str, str]] = field(default_factory=list)
