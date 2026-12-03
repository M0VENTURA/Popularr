"""Navidrome track metadata extraction.

Extracts and normalises metadata from raw Navidrome/OpenSubsonic track
payloads. Intentionally separate from API, DB, and import concerns.

Key Functions:
    - extract_track_metadata(): Normalise a Navidrome track dict into
      structured metadata ready for DB persistence.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

import structlog

logger = structlog.get_logger(__name__)

WRITER_ROLES = {
    "composer",
    "lyricist",
    "writer",
    "author",
    "textwriter",
    "lyricswriter",
    "lyrics_writer",
    # OpenSubsonic contributor roles whose NAMES are worth collecting into the
    # writer credits. mixer/producer/conductor/… have no tracks column of
    # their own — the `writer` JSONB is the credits store — so without these
    # roles the raw tags the user sees in Navidrome (mixer: Lou Giordano,
    # producer: Chad Istvan) were dropped entirely.
    "mixer",
    "producer",
    "conductor",
    "engineer",
    "djmixer",
    "remixer",
    "performer",
}


def _safe_int(value: Any) -> int | None:
    """Return value as int, or None if it cannot be converted."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_isrc(value: Any) -> str:
    """Normalize a raw ISRC / tag-list value to a bare 12-char code."""
    try:
        from helpers.normalization_service import normalize_isrc
        return normalize_isrc(value)
    except Exception:
        return str(value or "").strip()


def _safe_float(value: Any) -> float | None:
    """Return value as float, or None if it cannot be converted."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_people(value: Any) -> list[str]:
    """Normalise a person/credit field into a list of display names.

    ⚠️ THIS IS THE ENTRY POINT THAT BROKE THE WRITER ROUND TRIP.

    A tag holding a JSON array is a LIST of names, not one string with
    separators. Splitting it on commas cut through the JSON syntax and produced
    malformed names like ``["A"`` / ``"B"]``, which were stored, written back to
    the file, and re-split one level deeper on the next import. ``json.loads``
    also cannot read a PYTHON list repr (``['A', 'B']``) — the form a past
    ``str(list)`` write left on disk — so that repr was split into ``"['A'"`` /
    ``"'B']"`` and the debris snowballed (reported: a ``writer`` column that had
    grown dozens of escaped copies of itself).

    Now: parse JSON **or** a Python repr, flatten nested lists, and DROP any
    fragment that is serialisation debris (``_is_credit_debris_name``). A genuine
    name — including ``AC/DC``, ``Petters & Peters`` and ``[traditional]`` — is
    left intact; only fragments with unbalanced brackets/quotes are removed.
    """

    def _clean(item: Any) -> list[str]:
        if isinstance(item, dict):
            item = item.get("name", "")
        if isinstance(item, (list, tuple, set)):
            out: list[str] = []
            for sub in item:
                out.extend(_clean(sub))
            return out
        candidate = re.sub(r"\s+", " ", str(item or "").strip())
        if candidate and not _is_credit_debris_name(candidate):
            return [candidate]
        return []

    if not value:
        return []

    if isinstance(value, (list, tuple, set)):
        names: list[str] = []
        for item in value:
            names.extend(_clean(item))
        return names

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        if raw.startswith("[") or raw.startswith("{"):
            parsed: Any = None
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                # A Python list repr is not valid JSON; literal_eval is the only
                # parser that reads it. Parsing here is what breaks the cycle.
                try:
                    import ast as _ast

                    parsed = _ast.literal_eval(raw)
                except Exception:
                    parsed = None
            if isinstance(parsed, dict):
                parsed = list(parsed.values())
            if isinstance(parsed, (list, tuple)):
                names = []
                for item in parsed:
                    names.extend(_clean(item))
                return names
        # A legacy plain string. Split ONLY on the separators a file tag uses;
        # ``/`` and ``&`` are legal inside names and must not split them.
        normalised = raw.replace("\\", ",").replace(";", ",")
        parts = normalised.split(",") if "," in normalised else [raw]
        out: list[str] = []
        for part in parts:
            out.extend(_clean(part))
        return out

    return []


#: Navidrome/OpenSubsonic joins multiple credits with " • "; files use
#: comma/semicolon. ONE splitter keeps every people field comparable.
_CREDIT_SPLIT_RE = re.compile(
    r"\s*(?:•|·|;|\||,|/|\s&\s|\band\b)\s*", re.IGNORECASE,
)


def split_credit_names(value: Any) -> list[str]:
    """Split a composer/writer credit string (or list) into individual names.

    ⚠️ A PYTHON LIST REPR IS PARSED FIRST, NOT SPLIT. A past ``str(list)`` write
    left ``"['Dion Rambo', 'Jacques Richmond']"`` on disk. ``_CREDIT_SPLIT_RE``
    splits on commas but not on ``'``/``[``/``]``, so the repr used to become the
    debris ``["['Dion Rambo'"`` and ``"'Jacques Richmond']"`` — which was then
    written back to the file and re-split on the next import, nesting one level
    deeper every scan. Parsing it is what breaks the cycle at the entry point.
    (``json.loads`` cannot read a repr; ``literal_eval`` is the only parser that
    can, so both are tried.)
    """
    if isinstance(value, (list, tuple, set)):
        raw = [
            str(item.get("name", "")) if isinstance(item, dict) else str(item)
            for item in value
        ]
        value = ", ".join(raw)
    if value is None:
        return []
    text = str(value).strip()
    if text[:1] in ("[", "{"):
        parsed: Any = None
        try:
            parsed = json.loads(text)
        except Exception:
            try:
                import ast as _ast

                parsed = _ast.literal_eval(text)
            except Exception:
                parsed = None
        if isinstance(parsed, dict):
            parsed = list(parsed.values())
        if isinstance(parsed, (list, tuple)):
            out: list[str] = []
            for item in parsed:
                if isinstance(item, dict):
                    item = item.get("name", "")
                if isinstance(item, (list, tuple)):
                    # A nested list (the doubled-repr case) flattens one level,
                    # dropping any quoted repr fragments inside it.
                    for sub in _normalize_people(list(item)):
                        if not _is_credit_debris_name(sub):
                            out.append(sub)
                    continue
                name = re.sub(r"\s+", " ", str(item).strip())
                if name and not _is_credit_debris_name(name):
                    out.append(name)
            if out:
                return out

    # ⚠️ A MIXED VALUE: a human string, then an embedded repr — after a bullet
    # ("A, B • ['A', 'B']") or, as reported, after a comma
    # ("Katherine K. Davis, Henry Onorati, ['Katherine K. Davis', ...]").
    # The leading half is clean names; the trailing repr is the SAME names
    # serialised, often itself escaped/nested beyond parsing. The prefix is the
    # authoritative human credit, so take it and DROP the debris tail. Without
    # this, the tail was split on its commas into names like ``"['Katherine
    # Davis'"``, joined back into the composer field, written to the file, and
    # re-split one level deeper on the next import.
    _repr_marker = re.search(r"\[\s*\\?['\"]", text)
    if _repr_marker and _repr_marker.start() > 0:
        _prefix = text[:_repr_marker.start()].rstrip(" \t,;|•")
        if _prefix:
            _prefix_names = split_credit_names(_prefix)
            if _prefix_names:
                return _prefix_names

    # The value STARTS with a list repr that could not be parsed as a whole
    # (a truncated/nested copy). Salvage the first complete list literal.
    if _repr_marker and _repr_marker.start() == 0:
        _first_list = re.match(r"^\s*(\[[^\[\]]*\]|\{[^{}]*\})", text)
        if _first_list:
            _first_names = split_credit_names(_first_list.group(1))
            if _first_names:
                return _first_names

    if "•" in text:
        out: list[str] = []
        seen: set[str] = set()
        for half in text.split("•"):
            for name in split_credit_names(half):
                key = re.sub(r"\s+", " ", name).strip().casefold()
                if key and key not in seen:
                    seen.add(key)
                    out.append(name)
        if out:
            return out
    return [
        re.sub(r"\s+", " ", part).strip()
        for part in _CREDIT_SPLIT_RE.split(text)
        if str(part or "").strip()
        and not _is_credit_debris_name(str(part))
    ]


def _is_credit_debris_name(name: str) -> bool:
    """True for a fragment of a serialised list, not a person's name.

    A parsed list can itself contain quoted fragments of another repr
    (``"['Bon Scott'"`` / ``"'Angus Young'"``). Those are dropped; a real
    bracketed credit like ``[traditional]`` still passes.
    """
    value = str(name or "").strip()
    if not value:
        return True
    if "\\'" in value or '\\"' in value:
        return True
    # A dangling quote on EITHER edge is a split fragment ("'Johnson",
    # "'Hasek", "\"Vodinh"). A genuine name has balanced quotes (``Tyler
    # "T-Bone" Spencer``) or none, so its edge is not a quote.
    if value[0] in "'\"" or value[-1] in "'\"":
        return True
    if "[" in value or "]" in value:
        bracketed = (
            value.startswith("[") and value.endswith("]")
            and value.count("[") == 1 and value.count("]") == 1
            and "'" not in value and '"' not in value
        )
        if not bracketed:
            return True
    return False


def credit_name_key(name: Any) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().casefold()


def dedupe_credit_names(names: list[str]) -> list[str]:
    """Drop repeated names while keeping first-seen order/spelling."""
    seen: set[str] = set()
    out: list[str] = []
    for name in names or []:
        key = credit_name_key(name)
        if key and key not in seen:
            seen.add(key)
            out.append(name)
    return out


def _composer_credit(track: dict[str, Any], get_tag_value: Callable[..., Any]) -> str:
    """The COMPOSER credit, deduplicated and free of non-composer roles.

    ⭐ ``displayComposer`` is a full credit roll: Navidrome appends producers,
    engineers, mixers and the performing band to it, joined with ``" • "``.
    Storing that in ``tracks.composer`` (and then writing it to the TCOM/
    COMPOSER tag) is the reported "Terry Date, Sam Hofstedt … Deftones" bloat.
    An explicit composer tag is trusted as-is; the display fallback has the
    other credited roles removed.
    """
    explicit = get_tag_value("composer", "composers")
    source = explicit or _contributor_names(track, "composer")
    names = dedupe_credit_names(split_credit_names(source))

    if not names:
        display = get_tag_value("displayComposer")
        names = dedupe_credit_names(split_credit_names(display))
        if names:
            exclude: set[str] = set()
            for role in (
                "producer", "engineer", "mixer", "remixer", "performer",
                "conductor", "djmixer",
            ):
                for name in split_credit_names(
                    get_tag_value(role) or _contributor_names(track, role)
                ):
                    exclude.add(credit_name_key(name))
            for name in split_credit_names(track.get("artist")):
                exclude.add(credit_name_key(name))
            for name in split_credit_names(track.get("albumArtist")):
                exclude.add(credit_name_key(name))
            names = [n for n in names if credit_name_key(n) not in exclude]

    return ", ".join(names)


def _extract_genres(track: dict[str, Any]) -> tuple[str, str]:
    """Return Navidrome genre string and primary genre."""
    genres: list[str] = []

    if isinstance(track.get("genres"), list):
        for entry in track.get("genres") or []:
            if isinstance(entry, dict):
                name = str(entry.get("name", "")).strip()
            else:
                name = str(entry).strip()
            if name:
                genres.append(name)
    elif track.get("genre"):
        raw = str(track.get("genre") or "")
        raw = raw.replace("•", "\\").replace(";", "\\").replace(",", "\\")
        genres = [part.strip() for part in raw.split("\\") if part.strip()]

    return "\\".join(genres), genres[0] if genres else ""


def _people_array_to_string(track: dict[str, Any], field_name: str, get_tag_value: Callable[..., Any]) -> str:
    """Convert OpenSubsonic people arrays into backslash-separated strings."""
    raw = track.get(field_name)
    if isinstance(raw, list):
        names = []
        for item in raw:
            if isinstance(item, dict):
                candidate = str(item.get("name", "")).strip()
            else:
                candidate = str(item).strip()
            if candidate:
                names.append(candidate)
        return "\\".join(names)
    return str(get_tag_value(field_name) or "")


def _extract_writers(track: dict[str, Any], get_song: Callable[[str], dict[str, Any]] | None = None) -> list[str]:
    """Extract writer/composer/lyricist names from direct fields, tags and contributors."""
    writers: list[str] = []

    def add(value: Any) -> None:
        for name in _normalize_people(value):
            if name and name not in writers:
                writers.append(name)

    for field in (
        "writer", "writers", "lyricist", "lyricists", "author", "authors", "composer", "composers"
    ):
        add(track.get(field))

    tags = track.get("tags") if isinstance(track.get("tags"), dict) else {}
    if isinstance(tags, dict):
        for field in (
            "lyricist", "writer", "textwriter", "lyricswriter", "lyrics_writer",
            "musicbrainz_lyricist", "tmcl:lyricist",
        ):
            add(tags.get(field))

    contributors = track.get("contributors")
    if isinstance(contributors, list):
        for contributor in contributors:
            if not isinstance(contributor, dict):
                continue
            role = str(contributor.get("role", "")).lower().strip()
            if role not in WRITER_ROLES:
                continue
            add(contributor.get("name"))
            artist_info = contributor.get("artist")
            if isinstance(artist_info, dict):
                add(artist_info.get("name"))
            elif artist_info:
                add(artist_info)

    if not writers and get_song and track.get("id"):
        try:
            extended = get_song(str(track.get("id"))) or {}
            if extended and extended is not track:
                writers.extend(_extract_writers(extended, get_song=None))
        except Exception as exc:
            logger.debug("getSong fallback failed", track_id=track.get("id"), error=str(exc))

    return writers


def _contributor_names(track: dict[str, Any], role: str) -> str:
    """Join contributor names for ONE role from OpenSubsonic ``contributors``.

    Navidrome exposes per-role credits (mixer, producer, composer, …) only in
    ``[{role, subRole, artist: {id, name}}]`` — the raw file tags the user
    sees (``mixer: Lou Giordano``) have no top-level key in the response.
    """
    entries = track.get("contributors")
    if not isinstance(entries, list):
        return ""
    names: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("role") or "").strip().lower() != role:
            continue
        artist = entry.get("artist")
        name = str(artist.get("name") or "") if isinstance(artist, dict) else str(artist or "")
        name = name or str(entry.get("name") or "")
        name = name.strip()
        if name and name not in names:
            names.append(name)
    return "; ".join(names)


def extract_track_metadata(
    track: dict[str, Any],
    *,
    get_song: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract DB-ready metadata from a raw Navidrome track dictionary."""
    raw_track = track.get("trackNumber") if "trackNumber" in track else track.get("track")
    raw_disc = track.get("discNumber") if "discNumber" in track else track.get("disc")
    tags = track.get("tags") if isinstance(track.get("tags"), dict) else {}

    def get_tag_value(*keys: str) -> Any:
        for key in keys:
            value = track.get(key)
            if value not in (None, ""):
                return value
            if isinstance(tags, dict):
                value = tags.get(key)
                if value not in (None, ""):
                    return value
        return ""

    navidrome_genres, navidrome_genre = _extract_genres(track)
    # OpenSubsonic sends ``moods`` as an ARRAY; the raw file tag reads
    # "Heavy; Energetic; Melodic" — join with "; " to mirror it.
    _moods = track.get("moods")
    if isinstance(_moods, list):
        mood_value = "; ".join(str(m).strip() for m in _moods if str(m or "").strip())
    else:
        mood_value = str(track.get("mood") or "").strip()
    writers = _extract_writers(track, get_song=get_song)
    writer_json = json.dumps(writers) if writers else json.dumps([])
    album_mbid = get_tag_value("musicbrainz_albumid", "musicbrainz_album_mbid", "musicbrainz_releaseid", "release_mbid") or ""
    # ⭐ Navidrome (OpenSubsonic) sends the RECORDING MBID as
    # ``musicBrainzId`` — verified in Navidrome's own source
    # (``server/subsonic/helpers.go::osChildFromMediaFile``:
    # ``child.MusicBrainzId = mf.MbzRecordingID``). The old system read it
    # (``t.get("musicBrainzId", "") or t.get("mbid", "") — Navidrome uses
    # musicBrainzId field``); the new-system port lost that line, so the
    # import NEVER pulled a recording MBID from Navidrome and the empty
    # payload then wiped whatever the scan/download had stored.
    # ⚠️ ``musicbrainz_trackid`` IS DELIBERATELY ABSENT FROM THIS LIST.
    #
    # Reported: a track showed ``recording_mbid`` equal to the RELEASE TRACK id
    # and ``musicbrainz_trackid`` equal to a different value, so the three
    # identity columns disagreed permanently.
    #
    # Navidrome's wire field ``musicBrainzId`` IS the recording id (cited above),
    # but the FILE TAG named ``musicbrainz_trackid`` is the RELEASE-TRACK id
    # under the Picard/MusicBrainz convention (see ``tag_names.py``:
    # ``musicbrainz_recordingid: [..., musicbrainz_trackid]`` vs
    # ``musicbrainz_trackid: [..., musicbrainz_releasetrackid]``). Accepting it
    # as a recording-id alias stored a release-track id in ``recording_mbid``,
    # ``mbid`` AND ``musicbrainz_trackid`` — three columns, one wrong entity.
    # The release-track id is read into its own field below.
    recording_mbid = str(
        get_tag_value(
            "musicBrainzId",
            "musicbrainzId",
            "musicbrainz_recordingid",
            "musicbrainz_recording_id",
            "recording_mbid",
            "mbid",
        )
        or ""
    ).strip()

    return {
        "duration": track.get("duration"),
        "track_number": _safe_int(raw_track),
        "disc_number": _safe_int(raw_disc),
        "year": track.get("year"),
        "artist": track.get("artist", ""),
        "album_artist": track.get("albumArtist", ""),
        "bitrate": track.get("bitRate"),
        "sample_rate": track.get("samplingRate"),
        "navidrome_genres": navidrome_genres,
        "navidrome_genre": navidrome_genre,
        "mood": mood_value,
        "writer": writer_json,
        "stars": int(track.get("userRating", 0) or 0),
        "file_path": track.get("path", ""),
        "mbid": recording_mbid,
        "musicbrainz_albumid": album_mbid,
        "musicbrainz_album_mbid": album_mbid,
        "musicbrainz_trackid": recording_mbid,
        "musicbrainz_releasegroupid": get_tag_value("musicbrainz_releasegroupid", "musicbrainz_releasegroup_id", "release_group_mbid") or "",
        # ⚠️ NOT ``musicbrainz_trackid`` FIRST. That tag holds the RECORDING id,
        # and reading it here meant a file without a real release-track frame
        # claimed its recording id as one — the mirrored "two ids" rows in the
        # audit, and every scan then "corrected" the value to a different entity.
        "musicbrainz_releasetrackid": get_tag_value("musicbrainz_releasetrackid", "musicbrainz_release_track_id", "release_track_mbid") or "",
        "musicbrainz_albumstatus": get_tag_value("releasestatus", "musicbrainz_albumstatus", "musicbrainz_release_status", "release_status") or "",
        "musicbrainz_albumtype": get_tag_value("releasetype", "musicbrainz_albumtype", "musicbrainz_release_type", "release_type") or "",
        "musicbrainz_releasecountry": get_tag_value("releasecountry", "musicbrainz_releasecountry", "musicbrainz_albumcountry", "release_country") or "",
        "musicbrainz_artistid": get_tag_value("musicbrainz_artistid", "musicbrainz_artist_id") or "",
        "musicbrainz_artist_id": get_tag_value("musicbrainz_artist_id", "musicbrainz_artistid") or "",
        "musicbrainz_albumartistid": get_tag_value("musicbrainz_albumartistid", "musicbrainz_albumartist_id") or "",
        "musicbrainz_workid": get_tag_value("musicbrainz_workid", "musicbrainz_work_id") or "",
        # ── MusicBrainz enrichment read back from file tags ───────────────
        # The download-completion import writes these to the file tags
        # (``IS COVER`` / ``ORIGINAL COVER ARTIST`` / ``MUSICBRAINZ GENRES``
        # TXXX/Vorbis frames); a later Navidrome import must read them back
        # into the tracks table so the enrichment is not lost.
        "is_cover": get_tag_value("is_cover", "IS_COVER") or "",
        "original_cover_artist": get_tag_value("original_cover_artist", "ORIGINAL_COVER_ARTIST") or "",
        "musicbrainz_genres": get_tag_value("musicbrainz_genres", "MUSICBRAINZ_GENRES", "MUSICBRAINZ GENRES") or "",
        "releasetype": get_tag_value("releasetype", "release_type", "albumtype") or "",
        "releasestatus": get_tag_value("releasestatus", "release_status", "musicbrainz_albumstatus") or "",
        "releasecountry": get_tag_value("releasecountry", "release_country", "musicbrainz_releasecountry") or "",
        "media": get_tag_value("media", "mediatype", "discmedia") or "",
        "label": get_tag_value("label", "publisher", "organization") or "",
        "recordlabel": get_tag_value("recordlabel", "record_label", "label") or "",
        "tracktotal": get_tag_value("tracktotal", "totaltracks", "tracktotals", "trackcount") or None,
        "disctotal": get_tag_value("disctotal", "totaldiscs", "disccount", "discs") or None,
        "compilation": get_tag_value("compilation", "itunescompilation", "tcmp", "part_of_a_compilation") or "",
        "grouping": get_tag_value("grouping", "contentgroup", "tit1") or "",
        "albumversion": get_tag_value("albumversion", "version") or "",
        "discsubtitle": get_tag_value("discsubtitle", "setsubtitle", "disc_subtitle") or "",
        "script": get_tag_value("script") or "",
        "replaygain_track_gain": get_tag_value("replaygain_track_gain") or "",
        "replaygain_track_peak": get_tag_value("replaygain_track_peak") or "",
        "replaygain_album_gain": get_tag_value("replaygain_album_gain") or "",
        "replaygain_album_peak": get_tag_value("replaygain_album_peak") or "",
        "r128_track_gain": get_tag_value("r128_track_gain") or "",
        "r128_album_gain": get_tag_value("r128_album_gain") or "",
        "releasedate": get_tag_value("releasedate", "originalreleasedate", "release_date") or "",
        "originalyear": get_tag_value("originalyear", "original_year", "originalreleaseyear", "origyear") or None,
        "originaldate": get_tag_value("originaldate", "original_date", "originalreleasedate") or None,
        "copyright": get_tag_value("copyright") or "",
        "barcode": get_tag_value("barcode", "ean", "upc") or "",
        "catalognumber": get_tag_value("catalognumber", "catalog", "catalognum", "catalog_number") or "",
        "asin": get_tag_value("asin") or "",
        "subtitle": get_tag_value("subtitle") or "",
        "lyrics": get_tag_value("lyrics", "unsyncedlyrics") or "",
        "language": get_tag_value("language", "lang") or "",
        "work": get_tag_value("work", "contentgroup") or "",
        "movement": get_tag_value("movement", "movementnumber", "mvin") or "",
        "movementname": get_tag_value("movementname", "mvnm") or "",
        "movementtotal": get_tag_value("movementtotal", "mvcn") or "",
        "key": get_tag_value("key", "initialkey") or "",
        "explicitstatus": get_tag_value("explicitstatus", "explicitStatus", "explicit", "itunesadvisory") or "",
        "composer": _composer_credit(track, get_tag_value),
        "lyricist": get_tag_value("lyricist", "lyricists", "textwriter") or "",
        "conductor": get_tag_value("conductor") or "",
        "remixer": get_tag_value("remixer", "mixartist", "tpe4") or "",
        "producer": get_tag_value("producer") or "",
        "arranger": get_tag_value("arranger") or "",
        "mixer": get_tag_value("mixer") or "",
        "engineer": get_tag_value("engineer") or "",
        "director": get_tag_value("director") or "",
        "djmixer": get_tag_value("djmixer", "dj_mixer") or "",
        "performer": get_tag_value("performer") or "",
        "titlesort": get_tag_value("titlesort", "tsot") or "",
        "albumsort": get_tag_value("albumsort", "tsoa") or "",
        "artistsort": get_tag_value("artistsort", "tsop") or "",
        "albumartistsort": get_tag_value("albumartistsort", "tsopalbumartist", "albumartist_sort") or "",
        "albumartistssort": get_tag_value("albumartistssort") or "",
        "artistssort": get_tag_value("artistssort") or "",
        "composersort": get_tag_value("composersort") or "",
        "lyricistsort": get_tag_value("lyricistsort") or "",
        "artists": _people_array_to_string(track, "artists", get_tag_value),
        "albumartists": _people_array_to_string(track, "albumArtists", get_tag_value),
        "encodedby": get_tag_value("encodedby", "encoded_by") or "",
        "encodersettings": get_tag_value("encodersettings", "encoder", "encodingsettings") or "",
        "website": get_tag_value("website", "url", "weblink") or "",
        "license": get_tag_value("license") or "",
        "isrc": _normalize_isrc(get_tag_value("isrc", "musicbrainz_isrc") or ""),
        "bpm": _safe_int(get_tag_value("bpm", "tempo")),
        "danceability": _safe_float(get_tag_value("danceability")),
        "comment": get_tag_value("comment", "comments", "description") or "",
        "navidrome_added_at": track.get("created"),
    }


def _format_item_date(value: Any) -> str:
    """Render an OpenSubsonic ItemDate ``{year, month, day}`` as YYYY[-MM[-DD]]."""
    if not isinstance(value, dict):
        return ""
    year = str(value.get("year") or "").strip()
    if not year:
        return ""
    month = str(value.get("month") or "").strip()
    day = str(value.get("day") or "").strip()
    if month:
        return f"{year}-{month.zfill(2)}-{day.zfill(2)}" if day else f"{year}-{month.zfill(2)}"
    return year


def extract_album_metadata(album: dict[str, Any]) -> dict[str, Any]:
    """Album-level tags Navidrome exposes on AlbumID3 — songs never carry them.

    The raw tags the album page shows (record labels, release type, original
    dates) live on the ALBUM object's OpenSubsonic extension
    (``recordLabels``/``releaseTypes``/``originalReleaseDate``), so a
    song-only extraction can never collect them. Returned as tracks-table
    column names, ready for ``build_track_payload(album_tags=...)``.
    """
    if not isinstance(album, dict):
        return {}
    out: dict[str, Any] = {}

    # recordLabels: [{name: "Bridge Nine Records"}] → recordlabel + label
    # (the file's own ``label``/``recordlabel`` tags collapse into this one
    # API list; both columns mirror it, matching the extractor's fallback).
    labels: list[str] = []
    raw_labels = album.get("recordLabels")
    if isinstance(raw_labels, list):
        for entry in raw_labels:
            name = str((entry or {}).get("name") if isinstance(entry, dict) else entry or "").strip()
            if name and name not in labels:
                labels.append(name)
    if labels:
        # Only `recordlabel` is a tracks column — there is no `label` column
        # anywhere (registry, ORM or migration 001), so a `label` key here
        # would be filtered out of every payload.
        out["recordlabel"] = "; ".join(labels)

    # releaseTypes: ["album", "live"] → Popularr's composite "album+live".
    raw_types = album.get("releaseTypes")
    if isinstance(raw_types, list):
        types = [str(t).strip().lower() for t in raw_types if str(t or "").strip()]
        if types:
            out["releasetype"] = "+".join(types)

    # originalReleaseDate {year, month, day} → originalyear + originaldate.
    original = album.get("originalReleaseDate")
    if isinstance(original, dict) and original.get("year"):
        out["originalyear"] = str(original.get("year")).strip()
        out["originaldate"] = _format_item_date(original)

    # AlbumID3.version (e.g. "Deluxe Edition") → albumversion.  The song
    # child never carries it, so without this the column could only ever be
    # preserved, never refreshed from Navidrome.
    version = str(album.get("version") or "").strip()
    if version:
        out["albumversion"] = version

    return out

