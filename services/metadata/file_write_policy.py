"""Policy gate for writing metadata back into existing library audio files.

Files imported from downloads are tagged by the import pipeline itself and do
not use this module: they write by default (still subject to the global
``tagging.write_tags_to_file`` read-only toggle in ``tag_file_service``).

Library applies — manual album/track edits, MBID/genre lookups, cover verdicts,
scans and tag syncs — must only write the fields the user enabled under
``metadata_update.update_on_files`` (all default ``False``).
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

#: The six user-facing per-field file-write switches.
UPDATE_ON_FILES_FIELDS: tuple[str, ...] = (
    "album_name",
    "year",
    "album_artist",
    "genres",
    "cover_art",
    "lyrics",
)

#: Tag-writer field name -> config switch.
_TAG_FIELD: dict[str, str] = {
    # year/date family
    "year": "year",
    "date": "year",
    "originalyear": "year",
    "originaldate": "year",
    "releasedate": "year",
    "release_date": "year",
    "release_year": "year",
    # album_artist family
    "album_artist": "album_artist",
    "albumartist": "album_artist",
    "albumartistsort": "album_artist",
    "albumartistssort": "album_artist",
    "albumartists": "album_artist",
    # genres
    "genre": "genres",
    "genres": "genres",
    "musicbrainz_genres": "genres",
    # cover art
    "cover_art_data": "cover_art",
    "cover_art_mime": "cover_art",
    "cover_art": "cover_art",
    # lyrics
    "lyrics": "lyrics",
    "uslt": "lyrics",
}

#: Everything else that the album/track metadata writers understand belongs to
#: the album metadata switch.  Keeping the allow-list explicit means a new
#: untagged field cannot silently bypass the config.
_ALBUM_METADATA_TAGS: frozenset[str] = frozenset({
    "album",
    "albumversion",
    "release_title",
    "title",
    "artist",
    "composer",
    "writer",
    "arranger",
    "mixer",
    "producer",
    "work",
    "lyricist",
    "conductor",
    "performer",
    "director",
    "djmixer",
    "engineer",
    "remixer",
    "track_number",
    "tracknumber",
    "disc_number",
    "discnumber",
    "tracktotal",
    "disctotal",
    "comment",
    "mbid",
    "recording_mbid",
    "musicbrainz_trackid",
    "musicbrainz_releasetrackid",
    "musicbrainz_workid",
    "musicbrainz_artistid",
    "musicbrainz_albumid",
    "musicbrainz_album_mbid",
    "musicbrainz_albumartistid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumtype",
    "musicbrainz_albumstatus",
    "releasetype",
    "releasestatus",
    "releasecountry",
    "recordlabel",
    "label",
    "compilation",
    "mood",
    "replaygain_track_gain",
    "replaygain_track_peak",
    "replaygain_album_gain",
    "replaygain_album_peak",
    "r128_track_gain",
    "r128_album_gain",
    "catalognumber",
    "barcode",
    "media",
    "asin",
    "script",
    "language",
    "discsubtitle",
    "subtitle",
    "grouping",
    "movement",
    "movementname",
    "movementtotal",
    "key",
    "license",
    "website",
    "copyright",
    "encodedby",
    "encodersettings",
    "explicitstatus",
    "bpm",
    "isrc",
    "iswc",
    "original_title",
    "is_cover",
    "original_cover_artist",
    "is_compilation",
    "is_live",
    "is_acoustic",
    "is_remix",
    "titlesort",
    "albumsort",
    "artistsort",
    "artists",
    "composersort",
    "lyricistsort",
    "artistsort",
    "albumartistssort",
})


def update_on_files_flags() -> dict[str, bool]:
    """Return the six effective per-field library file-write switches."""
    try:
        from helpers.config_helpers import get_metadata_update_config

        cfg = get_metadata_update_config() or {}
    except Exception:
        cfg = {}
    raw = cfg.get("update_on_files") or {}
    if not isinstance(raw, dict):
        raw = {}
    return {field: bool(raw.get(field, False)) for field in UPDATE_ON_FILES_FIELDS}


def library_field_write_enabled(field: str) -> bool:
    """True when *field* is allowed to be written to an existing library file."""
    return bool(update_on_files_flags().get(str(field), False))


def library_tag_write_allowed(tag_name: str) -> bool:
    """True when this tag-writer field is enabled for library file writes."""
    field = tag_config_field(tag_name)
    return bool(field and update_on_files_flags().get(field, False))


def library_metadata_file_writes_enabled() -> bool:
    """True when at least one library metadata field may be written to files."""
    return any(update_on_files_flags().values())


def tag_config_field(tag_name: str) -> str | None:
    """The ``update_on_files`` switch governing a tag-writer field."""
    key = str(tag_name or "").strip().lower()
    if key in _TAG_FIELD:
        return _TAG_FIELD[key]
    if key in _ALBUM_METADATA_TAGS:
        return "album_name"
    return None


def filter_library_file_tags(
    tags: Mapping[str, Any] | None,
    *,
    fields: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Return only the tags permitted by the library file-write config.

    ``fields`` optionally pre-selects which config switches apply, for paths
    that are gated as a whole before building a tag dict.  Unknown tag names
    are dropped on purpose: a new metadata field must opt into a switch rather
    than silently writing to a library file.
    """
    if not tags:
        return {}
    flags = update_on_files_flags()
    selected = set(fields) if fields is not None else None
    allowed: dict[str, Any] = {}
    for key, value in tags.items():
        field = tag_config_field(str(key))
        if not field or field not in flags:
            continue
        if selected is not None and field not in selected:
            continue
        if not flags.get(field):
            continue
        allowed[key] = value
    return allowed


def allow_download_import_tags(tags: Mapping[str, Any] | None) -> dict[str, Any]:
    """Download-import tags are written by default.

    This helper exists as the explicit counterpart to
    :func:`filter_library_file_tags`: download import/persist paths call it so
    the intent is visible at the call site (the global read-only toggle still
    applies inside ``write_tags_to_file``).
    """
    return dict(tags or {})


__all__ = [
    "UPDATE_ON_FILES_FIELDS",
    "allow_download_import_tags",
    "filter_library_file_tags",
    "library_field_write_enabled",
    "library_metadata_file_writes_enabled",
    "library_tag_write_allowed",
    "tag_config_field",
    "update_on_files_flags",
]
