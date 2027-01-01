"""End-of-album file-tag fill + correction recording (album metadata scan).

Runs once per album at the end of a metadata / full scan, AFTER the per-track
MusicBrainz metadata has been persisted to the ``tracks`` table.  For every
track of the album it:

  • Fills MISSING file tags from the freshly scanned DB values — title,
    artist, album, album_artist, year, track/disc number, ISRC,
    composer/writer. MusicBrainz IDs (recording / release / release-group /
    artist / release-track / work) are ALSO filled, but only when the album's
    local tracklist **perfectly matches** the MusicBrainz release.
  • OVERWRITES genre tags automatically with the freshly aggregated genre list.
  • Records a per-track correction (``metadata_conflicts``, provider
    ``"musicbrainz"``) whenever a file tag already holds a value that differs
    from what the scan resolved (excluding genres, which are auto-fixed).
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import bindparam

from db.engine import db_session
from services.enrichment.musicbrainz_service import get_shared_mb_client

logger = structlog.get_logger(__name__)


def _norm(s: Any) -> str:
    """Normalise for value comparison (case + punctuation insensitive)."""
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def _norm_desc(s: Any) -> str:
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def _num(value: Any, default: int) -> int:
    s = str(value or "").strip()
    if not s:
        return default
    try:
        return int(s.split("/")[0].strip())
    except (TypeError, ValueError):
        return default


#: Verified identifier tags. A title/genre differs when the user chose a
#: spelling; an identifier differs when the FILE is stale. Navidrome echoes the
#: file's tag back as the song's MBID, so a stale identifier can never be
#: confirmed by a rescan — the import preserves the DB correction and warns on
#: every pass ("local correction preserved … mbid"). Fill-if-missing therefore
#: cannot self-heal an identifier; a differing one is CORRECTED.
#: Album-level fields that must be byte-identical on every file of the album.
#: A disagreement here is what splits a VA release in Navidrome (albumartistid
#: + album + albumversion + releasedate fallback, or a stale release id).
_ALBUM_WIDE_FORCE_TAGS = frozenset({
    "album",
    "album_artist",
    "albumartistsort",
    "musicbrainz_albumid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumartistid",
    "year",
    "originalyear",
    "originaldate",
    "releasedate",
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
    "albumversion",
})

#: Album-level columns fanned out across every row before the file writes.
_ALBUM_CANONICAL_COLUMNS = (
    "album",
    "album_artist",
    "musicbrainz_albumid",
    "musicbrainz_album_mbid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumartistid",
    "year",
    "originalyear",
    "originaldate",
    "releasedate",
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
    "release_title",
)

_VA_ARTIST_NAMES = frozenset({"various artists", "variousartist", "va", "v/a"})
_VA_ARTIST_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"

_FILE_IDENTITY_TAGS = frozenset({
    "musicbrainz_trackid",
    "musicbrainz_albumid",
    "musicbrainz_releasegroupid",
    "musicbrainz_artistid",
    "musicbrainz_releasetrackid",
    "musicbrainz_workid",
})


# ---------------------------------------------------------------------------
# File-tag readers
# ---------------------------------------------------------------------------

def _read_file_values(file_path: str) -> dict[str, str]:
    """Read the current (non-empty) tag values from an MP3/FLAC file."""
    values: dict[str, str] = {}

    def _put(key: str, raw: Any) -> None:
        s = str(raw or "").strip()
        if s:
            values[key] = s

    try:
        suffix = Path(file_path).suffix.lower()
        if suffix == ".mp3":
            from mutagen.id3 import ID3 as _ID3

            tag_obj = _ID3(file_path)

            _FRAME_TEXT = {
                "title": "TIT2", "artist": "TPE1", "album": "TALB",
                "album_artist": "TPE2", "composer": "TCOM",
                "track_number": "TRCK", "disc_number": "TPOS",
                "year": "TDRC", "genres": "TCON", "isrc": "TSRC",
                "lyrics": "USLT",
            }
            for key, frame_id in _FRAME_TEXT.items():
                frames = tag_obj.getall(frame_id)
                for f in frames:
                    text = getattr(f, "text", None)
                    if text:
                        _put(key, ", ".join(str(t) for t in text))
                        break

            _TXXX_DESC = {
                "musicbrainz_trackid": "musicbrainztrackid",
                "musicbrainz_albumid": "musicbrainzalbumid",
                "musicbrainz_artistid": "musicbrainzartistid",
                "musicbrainz_albumartistid": "musicbrainzalbumartistid",
                "musicbrainz_releasegroupid": "musicbrainzreleasegroupid",
                "musicbrainz_releasetrackid": "musicbrainzreleasetrackid",
                "musicbrainz_workid": "musicbrainzworkid",
                # ⚠️ The people credits live in TXXX frames whose desc has no
                # separator, so the normaliser matches them. Without these the
                # synchronous pass could not SEE an existing lyricist/writer and
                # therefore re-proposed/re-wrote it on every scan.
                "lyricist": "lyricist",
                "writer": "writer",
                # The original-year pair. Without these the sync could not see
                # whether a file already carries them (fill-if-missing would
                # rewrite them every scan) nor compare them against DATE.
                "originalyear": "originalyear",
                "originaldate": "originaldate",
                "releasedate": "releasedate",
                "albumversion": "albumversion",
                "tracktotal": "tracktotal",
                "disctotal": "disctotal",
                "recordlabel": "recordlabel",
                "catalognumber": "catalognumber",
                "barcode": "barcode",
                "releasetype": "releasetype",
                "releasestatus": "releasestatus",
                "releasecountry": "releasecountry",
                "media": "media",
                "script": "script",
                "language": "language",
                "asin": "asin",
            }
            for key, desc_norm in _TXXX_DESC.items():
                for f in tag_obj.getall("TXXX"):
                    if _norm_desc(getattr(f, "desc", "")) == desc_norm:
                        text = getattr(f, "text", None)
                        if text:
                            _put(key, str(text[0]))
                        break

            # The album-artist SORT frame. Read so the sync can SEE a
            # contaminated value (track artist's sort beside a different album
            # artist) and schedule a correction even when nothing else differs.
            sort_frames = tag_obj.getall("TSO2")
            if sort_frames:
                for f in sort_frames:
                    text = getattr(f, "text", None)
                    if text:
                        _put("albumartistsort", str(text[0]))
                        break
            else:
                for f in tag_obj.getall("TXXX"):
                    if _norm_desc(getattr(f, "desc", "")) == "albumartistsort":
                        text = getattr(f, "text", None)
                        if text:
                            _put("albumartistsort", str(text[0]))
                        break
        elif suffix == ".flac":
            from mutagen.flac import FLAC as _FLAC

            audio = _FLAC(file_path)
            _VORBIS_KEY = {
                "title": "title", "artist": "artist", "album": "album",
                "album_artist": "albumartist", "composer": "composer",
                "albumartistsort": "albumartistsort",
                "track_number": "tracknumber", "disc_number": "discnumber",
                "year": "date", "genres": "genre", "isrc": "isrc",
                "lyrics": "lyrics",
                "musicbrainz_trackid": "musicbrainz_trackid",
                "musicbrainz_albumid": "musicbrainz_albumid",
                "musicbrainz_artistid": "musicbrainz_artistid",
                "musicbrainz_albumartistid": "musicbrainz_albumartistid",
                "musicbrainz_releasegroupid": "musicbrainzreleasegroupid",
                "musicbrainz_releasetrackid": "musicbrainz_releasetrackid",
                "musicbrainz_workid": "musicbrainz_workid",
                "lyricist": "lyricist",
                "writer": "writer",
                # Vorbis twins of the MP3 original-year pair above.
                "originalyear": "originalyear",
                "originaldate": "originaldate",            }
            for key, vkey in _VORBIS_KEY.items():
                vals = audio.get(vkey) or audio.get(vkey.upper()) or []
                joined = ", ".join(str(v).strip() for v in vals if str(v).strip())
                _put(key, joined)
    except Exception as exc:
        logger.debug("Could not read tags from file", file_path=file_path, error=str(exc))
    return values


# ---------------------------------------------------------------------------
# Genre Consolidation 
# ---------------------------------------------------------------------------

def _fetch_artist_genres(
    artist: str, *, session: Any | None = None
) -> dict[str, int]:
    scores: dict[str, int] = {}
    if not artist:
        return scores

    from contextlib import nullcontext

    from sqlalchemy import text

    try:
        from db.engine import db_session

        active_cm = nullcontext(session) if session is not None else db_session()
        # ONE session for both the artist_tags and artist_metadata lookups.
        with active_cm as active:
            try:
                rows = active.execute(
                    text("SELECT tag, weight FROM artist_tags WHERE LOWER(artist_name) = LOWER(:a) ORDER BY weight DESC LIMIT 15"),
                    {"a": artist}
                ).fetchall()
            except Exception:
                try:
                    rows = active.execute(
                        text("SELECT tag, weight FROM artist_tags WHERE LOWER(artist) = LOWER(:a) ORDER BY weight DESC LIMIT 15"),
                        {"a": artist}
                    ).fetchall()
                except Exception:
                    rows = []

            for row in rows:
                t = str(row[0]).strip().title()
                if t and t.lower() not in {"cover", "live"}:
                    weight_val = 1
                    try:
                        weight_val = int(row[1] or 1)
                    except Exception:
                        pass
                    scores[t] = scores.get(t, 0) + weight_val

            try:
                row = None
                try:
                    row = active.execute(
                        text("SELECT genres, lastfm_tags, musicbrainz_genres FROM artist_metadata WHERE LOWER(artist_name) = LOWER(:a) LIMIT 1"),
                        {"a": artist}
                    ).mappings().first()
                except Exception:
                    try:
                        row = active.execute(
                            text("SELECT genres, lastfm_tags, musicbrainz_genres FROM artist_metadata WHERE LOWER(artist) = LOWER(:a) LIMIT 1"),
                            {"a": artist}
                        ).mappings().first()
                    except Exception:
                        pass

                if row:
                    for k in ("genres", "musicbrainz_genres", "lastfm_tags"):
                        val = row.get(k)
                        if not val: continue
                        val_str = str(val).strip()
                        if val_str.startswith("["):
                            try:
                                parsed = json.loads(val_str)
                                for item in parsed:
                                    if isinstance(item, dict) and "name" in item:
                                        t = str(item["name"]).strip().title()
                                        if t and t.lower() not in {"cover", "live"}:
                                            scores[t] = scores.get(t, 0) + int(item.get("count", 1))
                            except Exception:
                                pass
                        else:
                            for p in re.split(r"[,;\\]+", val_str):
                                t = p.strip().title()
                                if t and t.lower() not in {"cover", "live"}:
                                    scores[t] = scores.get(t, 0) + 2
            except Exception as exc:
                logger.debug("Failed to fetch artist metadata tags", artist=artist, error=str(exc))
    except Exception as exc:
        logger.debug("Failed to fetch artist tags", artist=artist, error=str(exc))

    return scores


# ---------------------------------------------------------------------------
# DB → file-tag mapping
# ---------------------------------------------------------------------------

def _resolve_album_year(tracks: list[dict[str, Any]]) -> str:
    """The album's ORIGINAL year — the value most tracks agree on.

    Determines a single unified ORIGINAL year for the entire album group, from
    the ``year`` column (which the scan stores as the release GROUP's first
    release year). This is the year that belongs in ORIGINALYEAR/ORIGINALDATE,
    never in the file's DATE tag — see ``_resolve_album_edition_year``.
    """
    years = []
    for t in tracks:
        y = str(t.get("year") or "").strip()
        match = re.search(r"(19|20)\d{2}", y)
        if match:
            years.append(match.group(0))
            
    if not years:
        return ""
        
    counts = Counter(years)
    best_year = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
    return best_year


def _resolve_album_edition_year(tracks: list[dict[str, Any]]) -> str:
    """The album's EDITION (re-release/remaster) year, or "".

    Read from ``release_year`` — the year of the specific release held in the
    collection, which the scan resolves per album (see
    ``scan_stage_runner._resolve_album_authoritative_year``).

    This is the year the file's DATE/YEAR tag must carry: DATE describes the
    release the FILE is from, so a 2026 remaster of a 1995 album is dated 2026
    and carries 1995 as its original year. Writing the ORIGINAL year into DATE
    (what this service did) made every remaster claim to be the original
    release, which is the reported problem.

    Empty when no track knows an edition year — the caller then falls back to
    the original year so a file is never left without a DATE.
    """
    years = []
    for t in tracks:
        raw = str(t.get("release_year") or "").strip()
        match = re.search(r"(19|20)\d{2}", raw)
        if match:
            years.append(match.group(0))

    if not years:
        return ""

    counts = Counter(years)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _va_track_artist_id_contaminated(track: dict[str, Any]) -> bool:
    """True when a VA track's artist id is actually the album artist's id."""
    album_artist = str(track.get("album_artist") or "").strip().casefold()
    album_artist_id = str(track.get("musicbrainz_albumartistid") or "").strip()
    track_artist_id = str(track.get("musicbrainz_artistid") or "").strip()
    if not track_artist_id:
        return False
    is_va = album_artist in _VA_ARTIST_NAMES or album_artist_id == _VA_ARTIST_MBID
    if not is_va:
        return False
    return track_artist_id == _VA_ARTIST_MBID or (
        bool(album_artist_id) and track_artist_id.casefold() == album_artist_id.casefold()
    )


_ALBUM_DATE_RE = re.compile(r"(?:19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?")


def _album_date_value(value: Any) -> str:
    """One valid YYYY[-MM[-DD]] date from a possibly multi-valued tag."""
    text = str(value or "").strip()
    if not text:
        return ""
    match = _ALBUM_DATE_RE.search(text)
    return match.group(0) if match else ""


def _majority_album_date(tracks: list[dict[str, Any]], field: str) -> str:
    """Most common non-empty VALID date for an album-level field."""
    values = [_album_date_value(t.get(field)) for t in tracks]
    nonempty = [v for v in values if v]
    if not nonempty:
        return ""
    counts = Counter(nonempty)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _majority_album_value(tracks: list[dict[str, Any]], field: str) -> str:
    """Most common non-empty value of an album-level field."""
    values = [str(t.get(field) or "").strip() for t in tracks]
    nonempty = [v for v in values if v]
    if not nonempty:
        return ""
    counts = Counter(nonempty)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _album_disc_total(tracks: list[dict[str, Any]]) -> str:
    discs: set[str] = set()
    for t in tracks:
        raw = str(t.get("disc_number") or "").split("/")[0].strip()
        if raw and raw != "0":
            discs.add(raw)
    return str(max(1, len(discs)))


def _total_at_least(
    tracks: list[dict[str, Any]], field: str, structural: int
) -> str:
    """The album total: at least the structural count, never a stale smaller one.

    A CSV tracklist can legitimately set a total larger than the number of
    library rows (missing tracks are not rows yet), while old imports left a
    smaller total (20 on a 100-row compilation). Take the maximum of the
    structural count and every stored numeric total.
    """
    values = [str(t.get(field) or "").strip() for t in tracks]
    numeric = [int(v) for v in values if v.isdigit()]
    return str(max([max(1, int(structural)), *numeric]))


def _canonical_album_fields(
    tracks: list[dict[str, Any]],
    *,
    artist: str,
    album: str,
    album_year: str,
    edition_year: str,
    release_mbid: str,
    clear_identity: bool = False,
) -> dict[str, Any]:
    """Canonical album-level values to fan out to every row and file."""
    album_artist = _majority_album_value(tracks, "album_artist") or artist
    album_name = _majority_album_value(tracks, "album") or album
    group_id = _majority_album_value(tracks, "musicbrainz_releasegroupid")
    release_id = "" if clear_identity else str(release_mbid or "").strip()
    if clear_identity:
        group_id = ""
    if group_id and release_id and group_id.casefold() == release_id.casefold():
        # A release id stored as the release group is malformed; never fan it
        # out as the group.
        group_id = ""
    original_year = _album_date_value(_majority_album_value(tracks, "originalyear")) or album_year
    edition = (
        _album_date_value(edition_year)
        or _majority_album_date(tracks, "release_year")
        or album_year
    )
    original_date = _majority_album_date(tracks, "originaldate") or original_year
    releasedate = (
        _majority_album_date(tracks, "releasedate")
        or edition
        or original_year
    )
    return {
        "album": album_name,
        "album_artist": album_artist,
        "musicbrainz_albumid": release_id,
        "musicbrainz_album_mbid": release_id,
        "musicbrainz_releasegroupid": group_id,
        "musicbrainz_albumartistid": _majority_album_value(
            tracks, "musicbrainz_albumartistid"
        ),
        "year": album_year or original_year,
        "originalyear": original_year,
        "originaldate": original_date,
        "releasedate": releasedate,
        "release_year": edition,
        "tracktotal": _total_at_least(tracks, "tracktotal", len(tracks)),
        "disctotal": _total_at_least(
            tracks, "disctotal", int(_album_disc_total(tracks))
        ),
        "recordlabel": _majority_album_value(tracks, "recordlabel"),
        "catalognumber": _majority_album_value(tracks, "catalognumber"),
        "barcode": _majority_album_value(tracks, "barcode"),
        "releasetype": _majority_album_value(tracks, "releasetype"),
        "releasestatus": _majority_album_value(tracks, "releasestatus"),
        "releasecountry": _majority_album_value(tracks, "releasecountry"),
        "media": _majority_album_value(tracks, "media"),
        "script": _majority_album_value(tracks, "script"),
        "language": _majority_album_value(tracks, "language"),
        "asin": _majority_album_value(tracks, "asin"),
        "release_title": _majority_album_value(tracks, "release_title"),
    }


def _canonicalise_album_rows(
    tracks: list[dict[str, Any]],
    *,
    artist: str,
    album: str,
    canonical: dict[str, Any],
    session: Any | None = None,
) -> list[str]:
    """Write the canonical album fields to every DB row and in-memory track.

    Returns the fields that disagreed (and therefore forced every file to be
    rewritten, including tracks whose own metadata did not change).
    """
    changed: list[str] = []
    for field in _ALBUM_CANONICAL_COLUMNS:
        if field not in canonical:
            continue
        want = canonical.get(field)
        if any(
            _norm(str(t.get(field) or "")) != _norm(str(want or ""))
            for t in tracks
        ):
            changed.append(field)
    if changed:
        # The album-level correction invalidates the per-track tag-sync stamp:
        # every file must be re-read and re-written on the next pass.
        set_parts = ["file_tags_synced_at = NULL"]
        params: dict[str, Any] = {"artist": artist, "album": album}
        for index, field in enumerate(changed):
            key = f"v{index}"
            set_parts.append(f"{field} = :{key}")
            value = canonical.get(field)
            if field == "release_year":
                value = int(value) if str(value or "").strip().isdigit() else None
            params[key] = value
        try:
            from sqlalchemy import text

            from db.engine import db_session

            _update_sql = text(
                "UPDATE tracks SET "
                + ", ".join(set_parts)
                + " WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) "
                "= LOWER(:artist) AND LOWER(album) = LOWER(:album)"
            )
            if session is not None:
                session.execute(_update_sql, params)
            else:
                with db_session() as active:
                    active.execute(_update_sql, params)
                    active.commit()
        except Exception as exc:
            logger.warning(
                "Canonical album-field fan-out failed",
                artist=artist, album=album, error=str(exc),
            )
    for t in tracks:
        for field in changed:
            t[field] = canonical.get(field)
    return changed


def _db_tag_candidates(
    track: dict[str, Any],
    album_year: str = "",
    perfect: bool = False,
    include_lyrics: bool = False,
    artist_genres: dict[str, int] | None = None,
    edition_year: str = "",
) -> dict[str, str]:
    """Map a track's fresh DB values to file-tag keys (empty values omitted).

    ``album_year`` is the ORIGINAL year and ``edition_year`` this release's; see
    the two resolvers above for why the DATE tag takes the edition year.
    """
    out: dict[str, str] = {}

    def _put(key: str, value: Any) -> None:
        s = str(value or "").strip()
        if s and s.lower() not in ("[]", "null", "none", "unknown", "0"):
            out[key] = s

    _put("title", track.get("title"))
    _put("artist", track.get("artist"))
    _put("album", track.get("album"))
    album_artist = str(track.get("album_artist") or "").strip() or str(track.get("artist") or "").strip()
    _put("album_artist", album_artist)

    # Album-level release fields: every file of the album must agree on these
    # (Navidrome groups by them and a single disagreeing row splits the album).
    for _album_key in (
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
    ):
        _put(_album_key, track.get(_album_key))
    _put("albumversion", track.get("release_title"))

    # ---- years ---------------------------------------------------------- 
    # DATE/YEAR = the EDITION's year (falling back to the original when no
    # edition is known, so the tag is never left empty); the album's ORIGINAL
    # year goes to the ORIGINALYEAR/ORIGINALDATE pair, which is what Navidrome
    # and Picard read for "when was this song first released".
    _original_year = str(track.get("originalyear") or "").strip()
    _original_match = re.search(r"(19|20)\d{2}", _original_year or album_year or "")
    _original = _original_match.group(0) if _original_match else ""
    _edition_match = re.search(r"(19|20)\d{2}", edition_year or "")
    _edition = _edition_match.group(0) if _edition_match else ""

    _put("year", _edition or _original or album_year)
    _put("originalyear", _original or album_year)
    # A full original DATE is kept verbatim when valid; multi-valued debris such
    # as "0001 • 1999" is reduced to the real year so every file agrees.
    _put(
        "originaldate",
        _album_date_value(track.get("originaldate")) or _original or album_year,
    )
    # ⚠️ NAVIDROME'S FALLBACK ALBUM KEY USES ``releasedate``. One file carrying
    # 1999 while its siblings carry no release date splits the album even when
    # album artist/title match (and when there is no MusicBrainz release id).
    # Fill it consistently from the album-level edition year.
    _put(
        "releasedate",
        _album_date_value(track.get("releasedate"))
        or _album_date_value(edition_year)
        or _original
        or album_year,
    )

    _put("track_number", track.get("track_number"))
    _put("disc_number", track.get("disc_number"))
    _put("isrc", track.get("isrc"))

    # ── COMPOSER ──────────────────────────────────────────────────────────
    # NEVER copy the mixed ``writer`` store into COMPOSER. Since the import
    # keeps producers/engineers/mixers/performers in ``writer`` (there is no
    # dedicated column for them), that put "Terry Date", "Sam Hofstedt" and the
    # performing band itself into the composer tag — the reported bloat.
    # Prefer ``tracks.composer``; fall back to ``writer`` only when it is empty,
    # and always drop names credited to a non-composer role.
    try:
        from services.scanning.metadata_extractor import (
            credit_name_key,
            dedupe_credit_names,
            split_credit_names,
        )

        _composer_names = dedupe_credit_names(
            split_credit_names(track.get("composer") or "")
        )
        if not _composer_names:
            _writer_raw = track.get("writer")
            if _writer_raw:
                try:
                    _parsed_writer = (
                        json.loads(_writer_raw)
                        if isinstance(_writer_raw, str)
                        else _writer_raw
                    )
                except Exception:
                    _parsed_writer = _writer_raw
                if isinstance(_parsed_writer, list):
                    _composer_names = [
                        str(name).strip()
                        for name in _parsed_writer
                        if str(name or "").strip()
                    ]
                else:
                    _composer_names = split_credit_names(_parsed_writer)
                _composer_names = dedupe_credit_names(_composer_names)

        _excluded_names: set[str] = set()
        for _role in (
            "producer", "engineer", "mixer", "remixer", "performer",
            "conductor", "djmixer",
        ):
            for _name in split_credit_names(track.get(_role) or ""):
                _excluded_names.add(credit_name_key(_name))
        for _name in (
            split_credit_names(track.get("artist"))
            + split_credit_names(track.get("album_artist"))
        ):
            _excluded_names.add(credit_name_key(_name))

        _composer_names = [
            name for name in _composer_names
            if credit_name_key(name) not in _excluded_names
        ]
        if _composer_names:
            _put("composer", ", ".join(_composer_names))
    except Exception:
        pass

    # Output strictly relies on the active guardrail-cleared db value
    _put("genres", track.get("genres"))

    if include_lyrics:
        _put("lyrics", track.get("lyrics"))

    # Album-level MusicBrainz identity is written whether or not the local
    # tracklist is a "perfect" match: one album, one identity on every file.
    # The release-group id is never written into the release frame (malformed
    # "albumid = releasegroupid" input).
    _release_id = str(
        track.get("musicbrainz_albumid")
        or track.get("musicbrainz_album_mbid")
        or ""
    ).strip()
    _group_id = str(track.get("musicbrainz_releasegroupid") or "").strip()
    if _release_id and not (
        _group_id and _release_id.casefold() == _group_id.casefold()
    ):
        _put("musicbrainz_albumid", _release_id)
    if _group_id and not (
        _release_id and _release_id.casefold() == _group_id.casefold()
    ):
        _put("musicbrainz_releasegroupid", _group_id)
    _put("musicbrainz_albumartistid", track.get("musicbrainz_albumartistid"))

    if perfect:
        _put("musicbrainz_trackid", track.get("recording_mbid") or track.get("mbid"))
        if not _va_track_artist_id_contaminated(track):
            _put("musicbrainz_artistid", track.get("musicbrainz_artistid"))
        _put("musicbrainz_releasetrackid", track.get("musicbrainz_releasetrackid"))
        _put("musicbrainz_workid", track.get("musicbrainz_workid"))

    # ── PEOPLE CREDITS ────────────────────────────────────────────────────
    # COMPOSER is handled above (role-filtered). LYRICIST is its own column and
    # its own tag frame, and the review proposes it — but nothing wrote it to
    # the file, so a saved lyricist never reached disk.
    try:
        from services.scanning.metadata_extractor import (
            dedupe_credit_names as _dedupe_names,
            split_credit_names as _split_names,
        )

        _lyricists = _dedupe_names(_split_names(track.get("lyricist") or ""))
        if _lyricists:
            _put("lyricist", ", ".join(_lyricists))
    except Exception:
        pass

    return out


# ---------------------------------------------------------------------------
# MusicBrainz release match
# ---------------------------------------------------------------------------

def _dominant_album_id(tracks: list[dict[str, Any]] | None) -> str:
    """The ONE MusicBrainz release id an album's files should all carry.

    ⚠️ AN ALBUM ID IS AN ALBUM-LEVEL FACT. The file fill used to read
    ``track["musicbrainz_albumid"]`` per row, so one row still holding a
    DIFFERENT release id put that id back on its own file. Navidrome's default
    album PID prefers ``musicbrainz_albumid``, so the album the user had just
    merged split again — with the database correct the whole time. Reported as
    "something is still updating Navidrome files and splitting them after they
    are correctly merged".

    Measured on the reported pair (Korn / Untouchables), both files of the same
    album, sharing one release-group id:

        here-to-stay.mp3                 musicbrainz_albumid: 3c8d8b38-…
        here-to-stay-(t-rays-mix).mp3    musicbrainz_albumid: 2606ffe5-…

    Majority wins, because a merge leaves the corrected id on the rows the save
    wrote; an even split falls back to the first non-empty id in scan order,
    which is at least stable. A single-id album is unaffected.
    """
    counts: dict[str, int] = {}
    dirty_ids: list[str] = []
    for t in tracks or []:
        mid = str(
            t.get("musicbrainz_albumid") or t.get("musicbrainz_album_mbid") or ""
        ).strip()
        # ⚠️ A release-group id stored in the release frame is NOT a candidate.
        # It is the malformed "albumid = releasegroupid" shape reported on
        # Untouchables / Vitro. Counting it let the dominant-id fan-out write the
        # GROUP id back onto every file, undoing a correct merge.
        group = str(t.get("musicbrainz_releasegroupid") or "").strip()
        if mid and group and mid.casefold() == group.casefold():
            continue
        if mid:
            counts[mid] = counts.get(mid, 0) + 1
            # A locally-corrected row is the user's explicit identity. It must
            # outrank the majority, or the next scan reverts the correction
            # before the import has cleared the dirty flag.
            if t.get("metadata_dirty_for_navidrome"):
                dirty_ids.append(mid)
    if dirty_ids:
        dirty_counts: dict[str, int] = {}
        for mid in dirty_ids:
            dirty_counts[mid] = dirty_counts.get(mid, 0) + 1
        return max(dirty_counts.items(), key=lambda kv: kv[1])[0]
    if not counts:
        return ""
    if len(counts) == 1:
        return next(iter(counts))
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _resolve_mb_release(tracks: list[dict[str, Any]]) -> tuple[str, dict[tuple[int, int], dict[str, Any]], int]:
    release_mbid = _dominant_album_id(tracks)
    if not release_mbid:
        return "", {}, 0

    try:
        data = get_shared_mb_client().get_release(release_mbid, inc="recordings") or {}
    except Exception as exc:
        logger.debug("MB release fetch failed", release_mbid=release_mbid, error=str(exc))
        return release_mbid, {}, 0

    index: dict[tuple[int, int], dict[str, Any]] = {}
    count = 0
    for medium in data.get("media") or []:
        if not isinstance(medium, dict):
            continue
        try:
            disc = int(medium.get("position") or 1)
        except (TypeError, ValueError):
            disc = 1
        for trk in medium.get("tracks") or []:
            if not isinstance(trk, dict):
                continue
            count += 1
            try:
                pos = int(trk.get("position"))
            except (TypeError, ValueError):
                continue
            rec = trk.get("recording") or {}
            index[(disc, pos)] = {
                "recording_mbid": str(rec.get("id") or "").strip(),
                "title": str(trk.get("title") or "").strip(),
            }
    return release_mbid, index, count


def _is_perfect_match(tracks: list[dict[str, Any]], mb_index: dict[Any, Any], mb_count: int) -> bool:
    """Every position this album holds exists on the release, with nothing extra.

    ⚠️ THE COUNT COMPARISON IS OVER DISTINCT POSITIONS, NOT ROWS.

    A double download puts two ROWS on one album for the same ``(disc, track)``
    position. ``len(tracks) == mb_count`` then failed by exactly the number of
    duplicates, so a perfectly-matching album was never treated as perfect — and
    the MusicBrainz identity tags (recording / release / release-group ids) are
    only written when the tracklist matches perfectly. The album therefore kept
    missing IDs, which is one of the ways a duplicate made the album look wrong.

    Two genuinely different songs at different positions still count separately,
    and a stray EXTRA position still fails the check.
    """
    if not mb_index or mb_count <= 0 or not tracks:
        return False
    seen_positions: set[tuple[int, int]] = set()
    for t in tracks:
        disc = _num(t.get("disc_number"), 1)
        tn = _num(t.get("track_number"), 0)
        if tn <= 0 or (disc, tn) not in mb_index:
            return False
        seen_positions.add((disc, tn))
    return len(seen_positions) == mb_count


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------

def _correction_maps(
    file_values: dict[str, str], db_candidates: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    local: dict[str, str] = {}
    remote: dict[str, str] = {}
    for key, db_val in db_candidates.items():
        file_val = str(file_values.get(key) or "").strip()
        if not file_val:
            continue
        if _norm(file_val) == _norm(db_val):
            continue
        local[key] = file_val
        remote[key] = db_val
    return local, remote


def _record_corrections(
    track: dict[str, Any],
    file_values: dict[str, str],
    db_candidates: dict[str, str],
) -> int:
    local, remote = _correction_maps(file_values, db_candidates)
    if not remote:
        return 0
    try:
        from services.metadata.conflict_service import detect_and_record_conflicts
        result = detect_and_record_conflicts(
            track_id=str(track.get("id") or ""),
            provider="musicbrainz",
            local_data=local,
            remote_data=remote,
            artist_name=str(track.get("artist") or ""),
            album_name=str(track.get("album") or ""),
            track_title=str(track.get("title") or ""),
        )
        return int(result.get("conflicts_recorded") or 0)
    except Exception as exc:
        logger.debug("Correction record failed", track_id=track.get("id"), error=str(exc))
        return 0


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def is_various_artists_album(
    tracks: list[dict[str, Any]],
    artist: str,
    album: str,
) -> bool:
    """True when this album's tracks must keep their OWN genres.

    A various-artists compilation puts a DIFFERENT performer on each track, so
    it has no single album genre to distribute. The album-level genre sync below
    aggregates every track's genre sources into ONE list and writes that list to
    EVERY track, which on a compilation replaced each performer's own genre with
    a blend of the whole record (reported: every track on a VA album ended up
    carrying the same value).

    Deliberately asks for ``"va"`` and NOT for "any compilation". The classifier
    also reports ``"single_artist"`` for a greatest-hits or other one-artist
    compilation, and such an album legitimately has one artist's genre to share.
    This mirrors the distinction the popularity pipeline already draws between
    ``is_compilation`` and ``is_va_compilation``.

    Only the classifier's album-artist and distinct-track-artist rules can
    produce ``"va"``; its release-type rule runs LAST and can only return
    ``"single_artist"``, so no album-type field is passed in — a type tag
    cannot change this verdict, and reading one would be a dead branch.
    """
    try:
        from services.catalog.album_classification_service import (
            classify_compilation_category,
        )
    except Exception as exc:
        logger.debug("Compilation classifier unavailable", error=str(exc))
        return False

    rows = [t for t in tracks or [] if isinstance(t, dict)]
    album_artist = next(
        (str(t.get("album_artist") or "").strip() for t in rows if t.get("album_artist")),
        "",
    )
    try:
        category = classify_compilation_category(
            artist=artist,
            album=album,
            tracks=rows,
            album_artist=album_artist or artist,
        ) or ""
    except Exception as exc:
        logger.debug(
            "Compilation classification failed",
            artist=artist, album=album, error=str(exc),
        )
        return False
    return category == "va"


#: Genre tokens that describe ONE recording and must survive the album-wide
#: genre write. Mirrors ``genre_aggregation_service._TRACK_AFFILIATION_FILTER_TAGS``
#: (the set the ALBUM BLEND strips), read here so a track can be given back the
#: markers it earned.
_AFFILIATION_MARKERS: tuple[str, ...] = (
    "Cover", "Live", "Acoustic", "Unplugged", "Remix", "Remixed",
    "Instrumental", "Comedy", "Orchestral", "Symphonic", "Soundtrack",
    # Seasonal markers: preserved from a track's own sources only when the
    # album-level verdict says the release is seasonal (see
    # _track_affiliation_markers / _album_is_seasonal).
    "Holiday", "Christmas",
)

#: The per-track FLAGS that ARE an affiliation, and the marker each one means.
#: The flag is authoritative — the cover pass sets ``is_cover = 1`` and writes
#: "Cover" into ``musicbrainz_genres``, but NOT into the display ``genres``
#: column the album-wide write below replaces.
_AFFILIATION_FLAGS: tuple[tuple[str, str], ...] = (
    ("is_cover", "Cover"),
    ("is_live", "Live"),
    ("is_acoustic", "Acoustic"),
    ("is_remix", "Remix"),
)


def _album_is_seasonal(tracks: list[dict[str, Any]], album: str) -> bool:
    """Album-level holiday verdict from the same source columns the blend reads."""
    try:
        from services.enrichment.genre_aggregation_service import (
            album_is_holiday_album,
            is_holiday_family_token,
        )
    except Exception:
        return False
    track_count = len(tracks or [])
    holiday_tracks = 0
    for track in tracks or []:
        found = False
        for column in (
            "musicbrainz_genres", "discogs_genres", "listenbrainz_genres",
            "wikidata_genres", "audiodb_genres", "manual_genres",
        ):
            raw = track.get(column)
            if not raw:
                continue
            for token in _genre_tokens(raw):
                if is_holiday_family_token(token):
                    found = True
                    break
            if found:
                break
        if found:
            holiday_tracks += 1
    return bool(
        album_is_holiday_album(
            album=str(album or ""),
            holiday_track_count=holiday_tracks,
            track_count=track_count,
        )
    )


def _track_affiliation_markers(
    track: dict[str, Any], *, include_holiday: bool = False
) -> list[str]:
    """Authoritative per-track markers from flags/album match/scope only."""
    try:
        from services.enrichment.genre_finalise import derive_markers

        markers = list(derive_markers(track).get("markers") or [])
        if not include_holiday:
            markers = [
                m for m in markers
                if m.casefold() not in ("christmas", "holiday")
            ]
        return markers
    except Exception:
        return []


def _legacy_track_affiliation_markers(
    track: dict[str, Any], *, include_holiday: bool = False
) -> list[str]:
    """The per-TRACK markers this recording earned, from its own evidence.

    ⭐ REQUIRED because the album-wide genre write below replaces EVERY track's
    ``genres`` with the album blend — and the blend deliberately has the
    affiliation tags stripped (they are per-track facts, not album properties).
    So a track the cover pass had just marked "Cover" came out of the same scan
    with that marker gone: ``is_cover = 1`` survived but the genre did not, which
    is the reported "the Cover genre isn't being applied".

    Read from the track's own FLAGS first (authoritative — they are what the
    detection actually decided), then from its own genre sources, so a
    hand-tagged "Live" in ``lastfm_tags`` is honoured too.
    """
    try:
        from services.enrichment.genre_aggregation_service import (
            is_holiday_family_token,
        )
    except Exception:
        is_holiday_family_token = lambda _value: False  # noqa: E731

    markers: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        key = name.casefold()
        if key and key not in seen:
            seen.add(key)
            markers.append(name)

    for column, marker in _AFFILIATION_FLAGS:
        value = track.get(column)
        if value in (1, True, "1", "true", "True"):
            _add(marker)

    # The track's OWN source columns. ``navidrome_genres`` is deliberately NOT
    # read: it echoes the file tags this pipeline wrote, so re-reading it would
    # keep re-applying a marker no provider supplied. ``genres`` is kept for
    # hand-tagged markers (a user can set "Live" there); the marker list is
    # deduplicated against the flags above.
    for column in (
        "genres", "musicbrainz_genres", "manual_genres",
        "lastfm_tags", "lastfm_genres", "listenbrainz_genres", "discogs_genres",
        "spotify_genres", "essentia_genres", "audiodb_genres", "wikidata_genres",
    ):
        raw = track.get(column)
        if not raw:
            continue
        values: list[str] = raw if isinstance(raw, list) else []
        if not values:
            text_value = str(raw).strip()
            if text_value.startswith("["):
                try:
                    parsed = json.loads(text_value)
                    if isinstance(parsed, list):
                        values = [str(v) for v in parsed]
                except Exception:
                    values = []
            if not values:
                values = [g for g in re.split(r"[,;/\\|]+", text_value) if g]
        for value in values:
            name = str(value).strip()
            if (
                column == "genres"
                and name.casefold() == "remaster"
            ):
                # "Remaster" in the stored display list is previous OUTPUT (the
                # last album blend), not fresh evidence. Keep the marker only
                # when a provider source or the title/album context supplies it.
                continue
            if is_holiday_family_token(name):
                # Seasonal markers are album properties. Preserve them from a
                # track's own evidence only when the album itself is seasonal;
                # on an ordinary album a stale per-row "Holiday" must be healed.
                if include_holiday:
                    _add(name)
                continue
            if name and name.casefold() in {m.casefold() for m in _AFFILIATION_MARKERS}:
                _add(name)

    return markers


def _genre_tokens(value: Any) -> list[str]:
    """Split any stored genre form into display names, order preserved."""
    if not value:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text_value = str(value).strip()
    if not text_value or text_value.lower() in ("[]", "{}", "null", "none"):
        return []
    if text_value.startswith("["):
        try:
            parsed = json.loads(text_value)
            if isinstance(parsed, list):
                return [str(v).strip() for v in parsed if str(v).strip()]
        except Exception:
            pass
    return [g.strip() for g in re.split(r"[,;/\\|]+", text_value) if g.strip()]


def _merge_album_blend_with_affiliations(
    blend: str, markers: list[str]
) -> str:
    """The album blend plus the affiliation markers THIS track earned.

    Dedupes case-insensitively and appends, so the album's musical genres stay
    in the leading positions (the playlist builder reads only the first few).
    """
    merged = _genre_tokens(blend)
    seen = {g.casefold() for g in merged}
    for marker in markers or []:
        if marker.casefold() not in seen:
            seen.add(marker.casefold())
            merged.append(marker)
    return ", ".join(merged)


def _row_release_types_for_genres(track: dict[str, Any]) -> tuple[str, ...]:
    try:
        from services.enrichment.genre_scope import release_types as _split_types
    except Exception:
        return ()
    out: list[str] = []
    for key in (
        "musicbrainz_albumtype",
        "musicbrainz_secondary_type_raw",
        "releasetype",
        "detected_album_type",
        "album_type",
    ):
        raw = track.get(key)
        for part in _split_types(raw):
            if str(part).strip() and str(part).strip().casefold() not in {
                x.casefold() for x in out
            }:
                out.append(str(part).strip())
    return tuple(out)


def _finalise_track_genres(
    base: Any,
    track: dict[str, Any],
    album: str,
) -> dict[str, Any]:
    from services.enrichment.genre_finalise import finalise_genres, source_map_for_row

    return finalise_genres(
        _genre_tokens(base),
        row=track,
        album_context={"album": album},
        release_types=_row_release_types_for_genres(track),
        source_map=source_map_for_row(track),
        track_title=str(track.get("title") or ""),
    )


def compute_final_genre_details_for_album(
    artist: str,
    album: str,
    tracks: list[dict[str, Any]],
    *,
    allow_external_fallback: bool = True,
    artist_profile: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-track finalised genre payloads (core, markers, provenance, flags)."""
    from services.enrichment.genre_aggregation_service import (
        get_track_recommendations,
        various_artists_final_genres,
    )
    from services.enrichment.genre_finalise import render_genre_output

    out: dict[str, dict[str, Any]] = {}
    if is_various_artists_album(tracks, artist, album):
        per_track = various_artists_final_genres(
            tracks,
            album,
            allow_external_fallback=allow_external_fallback,
        )
        _seasonal = _album_is_seasonal(tracks, album)
        for track in tracks or []:
            track_id = str(track.get("id") or "")
            own = per_track.get(track_id) or []
            if not track_id or not own:
                continue
            if str(track.get("genre_source") or "").strip().casefold() == "user_manual":
                continue
            finalised = _finalise_track_genres(own, track, album)
            finalised["genres_string"] = render_genre_output(finalised.get("genres") or [])
            out[track_id] = finalised
        return out

    _album_release_types: tuple[str, ...] = ()
    for _track in tracks or []:
        _album_release_types = _row_release_types_for_genres(_track)
        if _album_release_types:
            break
    rec_data = get_track_recommendations(
        artist, album, rows=tracks, release_types=_album_release_types
    )
    blend = ", ".join(rec_data.get("genres") or []) if rec_data else ""
    own_by_id = _select_track_own_genres(tracks, artist_profile=artist_profile)
    for track in tracks or []:
        track_id = str(track.get("id") or "")
        if not track_id:
            continue
        if str(track.get("genre_source") or "").strip().casefold() == "user_manual":
            continue
        own = own_by_id.get(track_id) or []
        base = ", ".join(own) if own else blend
        if not base:
            continue
        finalised = _finalise_track_genres(base, track, album)
        finalised["genres_string"] = render_genre_output(finalised.get("genres") or [])
        out[track_id] = finalised
    return out


def compute_final_genres_for_album(
    artist: str,
    album: str,
    tracks: list[dict[str, Any]],
    *,
    allow_external_fallback: bool = True,
    artist_profile: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The EXACT ``genres`` value ``sync_album_file_tags`` would store."""
    details = compute_final_genre_details_for_album(
        artist,
        album,
        tracks,
        allow_external_fallback=allow_external_fallback,
        artist_profile=artist_profile,
    )
    return {
        track_id: detail["genres_string"]
        for track_id, detail in details.items()
        if detail.get("genres_string")
    }


def _select_track_own_genres(
    tracks: list[dict[str, Any]],
    *,
    artist_profile: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Each track's genres from ITS OWN provider columns, keyed by track id.

    ⭐⭐ WHY THIS EXISTS.

    Genres were assigned PER ALBUM: one blended list was written to every track
    of a release. So one odd tag on one track became the genre of the whole
    album, which is the reported "every track on an album gets that album's
    tags". The concrete cases:

        Green Day – Demolicious      Rock; Jazz; Trance   (bad MB release tags)
        Lacuna Coil – In a Reverie   Gothic Metal; Blues  (a bad MB tag)
        Evanescence – My Immortal    Nu Metal / Prog Metal — it is a piano ballad
        Linkin Park – One More Light Euro House

    This runs the SAME selector over only this track's own source columns, each
    labelled with its real entity level: MusicBrainz/ListenBrainz are track-level,
    Discogs is release-level (``@album``), AudioDB/Wikidata are artist-level
    (``@artist``). A track whose own evidence resolves keeps that answer; a
    track with nothing of its own returns no entry, and the caller falls back to
    the album blend.

    ⚠️ NO POOLED ALBUM VIEW HERE. Feeding the album blend back in would
    reproduce the bug this exists to fix: every track would resolve the same
    list and the distinction would be lost. ``@album`` here is only the entity
    level of the track's own release-scoped Discogs column, never pooled
    evidence from other tracks.

    ⚠️ A TRACK WITH NO SOURCE COLUMNS OF ITS OWN IS NOT A TRACK WITH NO GENRES.
    Returning ``{}`` for it (not ``[]``) is what lets the caller tell "resolved
    nothing" apart from "had nothing to resolve" — both fall back, but the log
    can say which.
    """
    from services.enrichment.genre_aggregation_service import _genre_track_limit
    from services.enrichment.genre_sources import with_manual
    from services.enrichment.genre_finalise import source_map_for_row

    _SOURCE_COLUMNS = with_manual()
    _ENTITY_BY_SOURCE = {
        "discogs": "album",
        "discogs_genre": "album",
        "discogs_style": "album",
        "audiodb": "artist",
        "wikidata": "artist",
        "essentia": "track",
    }

    out: dict[str, list[str]] = {}
    max_genres = _genre_track_limit()

    try:
        from services.enrichment.genre_selection import (
            _settings_from_config,
            select_album_or_track_genres,
        )
        from services.enrichment.genre_vocabulary import get_vocabulary
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Per-track genre selector unavailable", error=str(exc))
        return out

    # Build once per album, not once per track: constructing SelectionSettings
    # re-reads the config blocks and is the dominant per-track overhead on a
    # 70k-track resync.
    selector_settings = _settings_from_config(None)
    selector_vocab = get_vocabulary()

    for track in tracks or []:
        track_id = str(track.get("id") or "")
        if not track_id:
            continue

        source_map = source_map_for_row(track)
        if not source_map:
            continue

        try:
            from services.enrichment.genre_pipeline import run_genre_pipeline

            result = run_genre_pipeline(
                source_map,
                max_genres=max_genres,
                settings=selector_settings,
                vocab=selector_vocab,
                album_title=str(track.get("album") or ""),
                track_title=str(track.get("title") or ""),
                release_types=_row_release_types_for_genres(track),
                existing_genres=track.get("genres"),
                row=track,
                album_context={"album": str(track.get("album") or "")},
                artist_profile=artist_profile,
            )
        except Exception as exc:
            logger.warning(
                "Per-track genre selection failed",
                track_id=track_id, error=str(exc),
            )
            continue

        genres = [str(g) for g in (result.get("genres") or []) if str(g).strip()]
        if genres:
            out[track_id] = genres

    return out




#: Bump when the file-writer rules change in a way that existing files must be
#: re-read once. Stored per album in ``album_scan_state`` rather than clearing
#: ``file_tags_synced_at`` for every track in a startup migration (a mass
#: UPDATE over tracks rewrites the table and every index while the app boots).
_ALBUM_TAG_SYNC_REVISION = "album_tag_sync_v2"


def _album_scan_keys(artist: str, album: str) -> tuple[str, str]:
    return (
        str(artist or "").strip().casefold(),
        str(album or "").strip().casefold(),
    )


def _album_tag_revision_current(
    artist: str, album: str, *, session: Any | None = None
) -> bool:
    artist_key, album_key = _album_scan_keys(artist, album)
    if not artist_key or not album_key:
        return False
    try:
        from contextlib import nullcontext

        from sqlalchemy import text

        from db.engine import db_session

        active_cm = nullcontext(session) if session is not None else db_session()
        with active_cm as active:
            row = active.execute(
                text(
                    "SELECT 1 FROM album_scan_state "
                    "WHERE scan_type = :st AND artist_key = :ak "
                    "AND album_key = :bk LIMIT 1"
                ),
                {
                    "st": _ALBUM_TAG_SYNC_REVISION,
                    "ak": artist_key,
                    "bk": album_key,
                },
            ).fetchone()
            return bool(row)
    except Exception:
        return False


def _mark_album_tag_revision_current(
    artist: str, album: str, *, session: Any | None = None
) -> None:
    artist_key, album_key = _album_scan_keys(artist, album)
    if not artist_key or not album_key:
        return
    try:
        from contextlib import nullcontext

        from sqlalchemy import text

        from db.engine import db_session

        params = {
            "st": _ALBUM_TAG_SYNC_REVISION,
            "ak": artist_key,
            "bk": album_key,
            "artist": str(artist or "").strip(),
            "album": str(album or "").strip(),
        }
        active_cm = nullcontext(session) if session is not None else db_session()
        with active_cm as active:
            result = active.execute(
                text(
                    "UPDATE album_scan_state SET last_status = 'completed', "
                    "last_scanned_at = CURRENT_TIMESTAMP, "
                    "updated_at = CURRENT_TIMESTAMP "
                    "WHERE scan_type = :st AND artist_key = :ak "
                    "AND album_key = :bk"
                ),
                params,
            )
            if not getattr(result, "rowcount", 0):
                active.execute(
                    text(
                        "INSERT INTO album_scan_state "
                        "(scan_type, artist_key, album_key, artist, album, "
                        "last_status, last_scanned_at, updated_at) "
                        "VALUES (:st, :ak, :bk, :artist, :album, 'completed', "
                        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    params,
                )
            commit = getattr(active, "commit", None)
            if session is None and callable(commit):
                commit()
    except Exception as exc:
        logger.debug(
            "Album tag sync revision marker failed",
            artist=artist, album=album, error=str(exc),
        )


def sync_album_file_tags(
    artist: str,
    album: str,
    corrected_title_ids: set[str] | None = None,
    changed_track_ids: set[str] | None = None,
    previous_genres: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fill missing file tags + record corrections for one album's tracks.

    Network I/O (the MusicBrainz release lookup used for the perfect-match
    check) runs BEFORE the catalogue mutation lock is acquired; the locked
    implementation only does DB/file writes. A lock timeout fails fast instead
    of retrying inline.
    """
    from services.catalogue_mutation_lock import catalogue_mutation_lock

    release_prefetch: tuple[str, dict[tuple[int, int], dict[str, Any]], int] = ("", {}, 0)
    try:
        _pre_tracks = _load_fresh_tracks(artist, album)
        if _pre_tracks:
            release_prefetch = _resolve_mb_release(_pre_tracks)
    except Exception:
        release_prefetch = ("", {}, 0)

    with catalogue_mutation_lock("file_tag_write", timeout=90.0) as _acquired:
        if not _acquired:
            return {
                "artist": artist,
                "album": album,
                "skipped": "catalogue_lock_timeout",
                "files_updated": 0,
                "corrections_recorded": 0,
            }
        return _sync_album_file_tags_locked(
            artist,
            album,
            corrected_title_ids=corrected_title_ids,
            changed_track_ids=changed_track_ids,
            previous_genres=previous_genres,
            _prefetched_release=release_prefetch,
        )


def _sync_album_file_tags_locked(
    artist: str,
    album: str,
    corrected_title_ids: set[str] | None = None,
    changed_track_ids: set[str] | None = None,
    previous_genres: dict[str, Any] | None = None,
    _prefetched_release: tuple[str, dict[tuple[int, int], dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Locked body of :func:`sync_album_file_tags`.

    ``corrected_title_ids`` — the set of track ids whose ``title`` the scan
    JUST corrected (a MusicBrainz release-tracklist title promoted to the DB
    column). For exactly those tracks the TITLE tag is rewritten even when
    the file already holds a value; everything else stays strictly
    fill-if-missing, so a deliberately-chosen local title is never clobbered.

    ``changed_track_ids`` — the set of track ids the scan WROTE to this pass.
    When the running scan changed nothing for a track, that track's tag
    reconciliation was already proved clean on the pass that wrote it (or
    earlier), so re-reading its audio file with mutagen on every scan is pure
    waste — the reported ~90-120s per already-synced album was exactly this
    repeat. Tracks in the set (or never synced) are re-read and stamped
    ``file_tags_synced_at``; the rest are skipped.

    ⚠️ The skip is applied AFTER the album genre blend, not before it. The
    blend is written to EVERY track of the album in the database, so a track
    whose own metadata did not change can still have NEW genres — filtering
    first left those genres in the DB but never in the file (which is what
    Navidrome reads). A track therefore stays in the file pass when it is in
    ``changed_track_ids``, was never synced, OR its genres differ from what
    it held before this scan.

    ``previous_genres`` — ``{track_id: genres}`` as the track held them
    BEFORE this scan (the runner still has the load-time rows). This is the
    baseline for "did the genres change". Without it the baseline is the
    freshly loaded DB value, which the track stage has already overwritten
    with its own per-track list — so nearly every track would read as changed
    and the skip would save nothing.

    The album year and the MusicBrainz perfect-match check are also resolved
    over the WHOLE album before the skip: computed over a filtered subset,
    ``_is_perfect_match`` (which requires ``len(tracks) == mb_count``) always
    failed and the year majority vote ran on a partial album.
    """
    try:
        from services.enrichment.cover_retry_queue import has_pending_for_album

        if has_pending_for_album(artist, album):
            return {
                "artist": artist,
                "album": album,
                "skipped": "cover_retry_pending",
                "files_updated": 0,
                "corrections_recorded": 0,
            }
    except Exception:
        pass
    try:
        from helpers.config_helpers import get_tagging_config
        tagging = get_tagging_config()
        if not tagging.get("sync_album_tags_on_scan", True):
            return {"skipped": "feature_disabled", "files_updated": 0, "corrections_recorded": 0}
        include_lyrics = bool(tagging.get("embed_lyrics", False))
    except Exception:
        include_lyrics = False

    tracks = _load_fresh_tracks(artist, album)
    if not tracks:
        return {"skipped": "no_tracks", "files_updated": 0, "corrections_recorded": 0}

    # Genres each track held BEFORE this pass's album blend, keyed by id.
    # Used after the blend to tell which tracks' genres really changed.
    _genres_before: dict[str, str] = {}
    for _t in tracks:
        _tid = str(_t.get("id") or "")
        if not _tid:
            continue
        if previous_genres is not None and _tid in {str(k) for k in previous_genres}:
            _prev = {str(k): v for k, v in previous_genres.items()}.get(_tid)
        else:
            _prev = _t.get("genres")
        _genres_before[_tid] = ", ".join(_genre_tokens(_prev))

    # -------------------------------------------------------------------------
    # ACTIVE GENRE CLEANUP
    # Generate perfect genres from the strict guardrail output. Force update
    # the DB so that finalise_stage.py generates clean Navidrome playlists,
    # and bind them to the track instances so the physical files are overwritten.
    #
    # A VARIOUS-ARTISTS compilation is excluded: its tracks are different
    # performers, so there is no album genre to hand out, and distributing the
    # aggregated blend destroyed each track's own genre. The per-track genres
    # computed by the scan's track stage are left exactly as they are.
    # -------------------------------------------------------------------------
    try:
        from services.enrichment.genre_aggregation_service import (
            get_track_recommendations,
            sync_various_artists_track_genres,
        )
        from db.engine import db_session
        from sqlalchemy import text

        if is_various_artists_album(tracks, artist, album):
            # The ALBUM-level write stays skipped — it hands one blended list
            # to every performer — but nothing replaced it, so a VA track's
            # genres were frozen at whatever Navidrome imported. Each track now
            # gets ITS OWN aggregated genres, with Navidrome excluded.
            updated = sync_various_artists_track_genres(tracks, album=album)
            # The helper writes the DB; re-read so the rows here (and the
            # genre-change check below) carry what it actually stored.
            _va_ids = [str(t.get("id")) for t in tracks if t.get("id") is not None]
            if _va_ids:
                with db_session() as session:
                    _rows = session.execute(
                        text(
                            "SELECT CAST(id AS TEXT) AS id, genres FROM tracks "
                            "WHERE CAST(id AS TEXT) IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": _va_ids},
                    ).mappings().all()
                _fresh_genres = {str(r["id"]): r["genres"] for r in _rows}
                for t in tracks:
                    _tid = str(t.get("id") or "")
                    if _tid in _fresh_genres:
                        t["genres"] = _fresh_genres[_tid]
            logger.debug(
                "Per-track genre sync on a various-artists album",
                artist=artist, album=album, tracks=len(tracks), updated=updated,
            )
        else:
            rec_data = get_track_recommendations(artist, album)
            if rec_data and rec_data.get("genres"):
                clean_genres = ", ".join(rec_data["genres"])

                # ⭐⭐ A track keeps the affiliation markers IT earned.
                #
                # The blend above is ALBUM-scoped and deliberately has the
                # per-track affiliation tags stripped from it (Cover/Live/
                # Acoustic/… describe one recording's performance). Writing it
                # to every track therefore DELETED the marker the scan had just
                # applied — a cover track came out of the same scan with
                # ``is_cover = 1`` but no "Cover" genre, which is the reported
                # "the Cover genre isn't being applied".
                #
                # The per-value grouping below handles this without a special
                # case: a marked track's final string differs from an unmarked
                # one's, so it lands in its own UPDATE group.
                #
                # ⭐⭐ A TRACK WITH ITS OWN EVIDENCE KEEPS ITS OWN GENRES.
                #
                # The album blend is an ALBUM-SCOPED pool: every provider column
                # from every track of the release, tagged ``@album``. Writing it
                # to all tracks made one odd tag on one release the genre of the
                # whole album — the reported "genres are being assigned per
                # album, so every track on an album gets that album's tags", and
                # the reason Green Day's Demolicious came out "Rock; Jazz;
                # Trance" and Lacuna Coil's In a Reverie "Gothic Metal; Blues".
                #
                # So the blend is now a FALLBACK, not an overwrite: a track whose
                # OWN columns produce a selection keeps that, and only a track
                # that resolved nothing inherits the album's list. This is also
                # what fixes the per-song cases — Evanescence's "My Immortal"
                # (a piano ballad on a metal album) and Linkin Park's "One More
                # Light" — because those tracks now answer for themselves.
                _per_track_genres = _select_track_own_genres(tracks)
                _details: dict[str, dict[str, Any]] = {}

                def _detail_for(_track: dict[str, Any]) -> dict[str, Any] | None:
                    _tid = str(_track.get("id") or "")
                    if str(_track.get("genre_source") or "").strip().casefold() == "user_manual":
                        return None
                    if _tid in _details:
                        return _details[_tid]
                    _own = _per_track_genres.get(_tid) or []
                    _base = ", ".join(_own) if _own else clean_genres
                    if not _base:
                        return None
                    _detail = _finalise_track_genres(_base, _track, album)
                    _detail["genres_string"] = ", ".join(_detail.get("genres") or [])
                    _details[_tid] = _detail
                    return _detail

                def _final_genres_for(_track: dict[str, Any]) -> str:
                    _detail = _detail_for(_track)
                    return (_detail or {}).get("genres_string") or ""

                with db_session() as session:
                    from services.enrichment.genre_diagnostics import (
                        DIAGNOSTIC_SQL_SET,
                        diagnostic_params,
                    )

                    _params: list[dict[str, Any]] = []
                    for _t in tracks:
                        if _t.get("id") is None:
                            continue
                        _detail = _detail_for(_t)
                        if not _detail:
                            continue
                        _value = _detail.get("genres_string") or ""
                        _param = diagnostic_params(_t, _value)
                        _param["g"] = _value
                        _param["id"] = str(_t.get("id"))
                        _param["genre_source_groups"] = json.dumps(
                            _detail.get("genre_source_groups") or {},
                            ensure_ascii=False,
                        )
                        _param["version_class"] = (
                            (_detail.get("flag_updates") or {}).get("version_class")
                            or _t.get("version_class")
                        )
                        _param["is_cover"] = (
                            1
                            if str(_t.get("is_cover") or "").strip().casefold()
                            in ("1", "true", "yes")
                            or (_detail.get("flag_updates") or {}).get("is_cover")
                            else 0
                        )
                        _param["is_live"] = (
                            1
                            if str(_t.get("is_live") or "").strip().casefold()
                            in ("1", "true", "yes")
                            or (_detail.get("flag_updates") or {}).get("is_live")
                            else 0
                        )
                        _param["is_acoustic"] = (
                            1
                            if str(_t.get("is_acoustic") or "").strip().casefold()
                            in ("1", "true", "yes")
                            or (_detail.get("flag_updates") or {}).get("is_acoustic")
                            else 0
                        )
                        _params.append(_param)
                    if _params:
                        session.execute(
                            text(
                                "UPDATE tracks SET genres = :g, "
                                "genre_source = 'popularr_generated', "
                                "genre_source_groups = :genre_source_groups, "
                                "version_class = :version_class, "
                                "is_cover = :is_cover, is_live = :is_live, "
                                "is_acoustic = :is_acoustic, "
                                + DIAGNOSTIC_SQL_SET
                                + " WHERE CAST(id AS TEXT) = :id"
                            ),
                            _params,
                        )

                # Bind the STORED values onto the rows so the file pass writes
                # exactly what the database now holds.
                for t in tracks:
                    _detail = _detail_for(t)
                    if _detail:
                        t["genres"] = _detail.get("genres_string") or ""
                        for _flag, _value in (_detail.get("flag_updates") or {}).items():
                            t[_flag] = _value
                        t["genre_source"] = "popularr_generated"
                        t["genre_source_groups"] = _detail.get("genre_source_groups") or {}
    except Exception as exc:
        logger.warning(
            "Active genre database cleanup failed",
            error=str(exc),
            exc_info=True,
        )
    # -------------------------------------------------------------------------

    artist_genres = _fetch_artist_genres(artist)
    # ``year`` is the album's ORIGINAL year and ``release_year`` this EDITION's;
    # see the two resolvers for why the DATE tag takes the edition.
    album_year = _resolve_album_year(tracks)
    album_edition_year = _resolve_album_edition_year(tracks)
    
    if _prefetched_release is not None:
        release_mbid, mb_index, mb_count = _prefetched_release
    else:
        # Direct/internal call: never perform the network lookup while the
        # catalogue lock is held.
        release_mbid, mb_index, mb_count = ("", {}, 0)
    perfect = bool(release_mbid) and _is_perfect_match(tracks, mb_index, mb_count)

    # ── ONE canonical set of album-level values for the whole album ───────
    # Every file must agree on album/album_artist, release ids, release date,
    # tracktotal/disctotal, label/catalog/barcode/releasetype, etc. A single
    # disagreeing row (the old 20-track Hit Machine tags on a 100-track
    # compilation) is enough for Navidrome to split the release.
    _canonical_album = _canonical_album_fields(
        tracks,
        artist=artist,
        album=album,
        album_year=album_year,
        edition_year=album_edition_year,
        release_mbid=release_mbid,
    )
    with db_session() as _pre_session:
        _album_fields_changed = _canonicalise_album_rows(
            tracks,
            artist=artist,
            album=album,
            canonical=_canonical_album,
            session=_pre_session,
        )
        _force_all_files = bool(_album_fields_changed)
        if not _album_tag_revision_current(
            artist, album, session=_pre_session
        ):
            _force_all_files = True
        _pre_session.commit()

    # ⚠️ Stamp the ALBUM's id onto every row, not each row's own.
    #
    # ``_db_tag_candidates`` reads ``musicbrainz_albumid`` from the ROW, and that
    # field is in ``_FILE_IDENTITY_TAGS`` — written with force semantics. A row
    # still carrying a different release id therefore wrote it back to its own
    # file, and Navidrome (whose album PID prefers this tag) split the album the
    # user had just merged. One album, one release id.
    if release_mbid:
        _strays: list[str] = []
        _album_id_changed = False
        for _t in tracks:
            _row_id = str(
                _t.get("musicbrainz_albumid") or _t.get("musicbrainz_album_mbid") or ""
            ).strip()
            if _row_id != release_mbid:
                _album_id_changed = True
                # ⚠️ INCLUDE BLANK ROWS. Only collecting rows that already held
                # a different non-empty id left the blank rows unstamped in the
                # DATABASE (they were changed only in memory). The next scan
                # read them blank again and the one known release split from the
                # rest of the compilation.
                if _t.get("id") is not None:
                    _strays.append(str(_t.get("id")))
                _t["musicbrainz_albumid"] = release_mbid
                _t["musicbrainz_album_mbid"] = release_mbid

        # Converge the rows as well. Leaving the database disagreeing with the
        # files it just rewrote is how the next pass re-introduces the split.
        if _album_id_changed:
            try:
                with db_session() as session:
                    if _strays:
                        session.execute(
                            text(
                                "UPDATE tracks SET musicbrainz_albumid = :mid, "
                                "musicbrainz_album_mbid = :mid "
                                "WHERE CAST(id AS TEXT) IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"mid": release_mbid, "ids": sorted(_strays)},
                        )
                    # ⚠️ THE RELEASE ID IS ALBUM-WIDE, SO ITS CORRECTION MUST
                    # RE-SYNC EVERY FILE. Rows whose id was already correct kept
                    # their ``file_tags_synced_at`` stamp, so the per-file skip
                    # below left those files without the id (the reported "DB
                    # merged, Navidrome still split"). Clearing the stamp for the
                    # whole album forces one consistent write across all files.
                    session.execute(
                        text(
                            "UPDATE tracks SET file_tags_synced_at = NULL "
                            "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) "
                            "= LOWER(:artist) AND LOWER(album) = LOWER(:album)"
                        ),
                        {"artist": artist, "album": album},
                    )
                logger.info(
                    "Converged a stray album release id",
                    artist=artist, album=album,
                    album_mbid=release_mbid, rows=max(1, len(_strays)),
                )
            except Exception as exc:
                logger.debug(
                    "Stray album id convergence failed", error=str(exc),
                )

    # The scan reports corrected track ids under their DB ``id``; the freshly
    # loaded rows carry the same ids, but normalise anyway (ids are cast to
    # strings somewhere in the pipeline).
    _corrected_ids = {str(_i) for _i in (corrected_title_ids or set())}

    # ── Skip tracks with nothing new for their file ──────────────────────
    # Applied HERE — after the genre blend, the album year and the
    # perfect-match check have all seen the WHOLE album (see the docstring).
    # A track is kept when the scan wrote it, its title was corrected, it was
    # never synced, its genres differ from what it held before this pass, or a
    # local correction is still waiting for Navidrome to confirm it.
    _file_tracks = tracks
    _genre_changed = 0
    if changed_track_ids is not None:
        _changed = {str(i) for i in changed_track_ids} | _corrected_ids
        _file_tracks = []
        for t in tracks:
            _tid = str(t.get("id") or "")
            _now = ", ".join(_genre_tokens(t.get("genres")))
            _genres_moved = _norm(_now) != _norm(_genres_before.get(_tid, ""))
            if _genres_moved and _tid not in _changed:
                _genre_changed += 1
            if (
                _force_all_files
                or _tid in _changed
                or not t.get("file_tags_synced_at")
                or _genres_moved
                # A dirty row is an UNCONFIRMED correction. Re-reading its
                # file is what lets a stale identifier be corrected and its
                # Navidrome conflict finally clear — otherwise the row never
                # enters this pass again and the import warns on every scan.
                or bool(t.get("metadata_dirty_for_navidrome"))
            ):
                _file_tracks.append(t)
        if not _file_tracks:
            return {
                "artist": artist,
                "album": album,
                "skipped": "no_track_changes",
                "perfect_match": perfect,
                "files_updated": 0,
                "corrections_recorded": 0,
                "tracks": 0,
            }

    _context = {
        "album_year": album_year,
        "album_edition_year": album_edition_year,
        "perfect": perfect,
        "include_lyrics": include_lyrics,
        "corrected_title_ids": sorted(_corrected_ids),
    }

    # ⭐ THE FILE WRITES ARE THE SLOW HALF, SO THEY CAN RUN IN THE BACKGROUND.
    #
    # Reported: "When writing genres to files, this is taking a long time and also
    # stopping another scan from running at the same time." The DB half above has
    # already been committed (the playlists are built from the `genres` column),
    # so the remaining cost is purely the per-file read-modify-write. Queueing it
    # lets the scan continue to the next album instead of waiting on disk I/O.
    if _defer_file_writes():
        try:
            from services.metadata.tag_write_queue import enqueue_tag_tracks

            queued = enqueue_tag_tracks(
                artist=artist,
                album=album,
                tracks=_file_tracks,
                reason="scan",
                extra=_context,
            )
            # ⚠️ A REFUSAL IS NOT A SUCCESS. ``enqueue_tag_tracks`` answers
            # ``queued: False`` for an empty track list (nothing to do — fine)
            # but also when the queue declined the job. Reporting "deferred"
            # there would drop the album's tags silently, so anything other than
            # an accepted job falls through to the inline write below.
            if queued.get("queued"):
                return {
                    "artist": artist,
                    "album": album,
                    "perfect_match": perfect,
                    "deferred": True,
                    "files_updated": 0,
                    "corrections_recorded": 0,
                    "tracks": len(_file_tracks),
                    "genre_only_tracks": _genre_changed,
                    "queued": True,
                }
            logger.warning(
                "Background file tag queue declined the job — writing inline",
                artist=artist, album=album, tracks=len(_file_tracks),
            )
        except Exception as exc:  # pragma: no cover - defensive
            # Falling back to the inline write is always correct, just slower.
            logger.warning(
                "Could not queue background file tag writes — writing inline",
                artist=artist, album=album, error=str(exc),
            )

    files_updated, corrections_recorded, _skipped = _write_album_track_file_tags(
        artist=artist,
        album=album,
        file_tracks=_file_tracks,
        context=_context,
        artist_genres=artist_genres,
    )

    if files_updated or corrections_recorded:
        logger.info(
            "Album file tags synced",
            artist=artist, album=album, files_updated=files_updated, corrections_recorded=corrections_recorded, perfect_match=perfect, album_year=album_year,
        )
    return {
        "artist": artist,
        "album": album,
        "perfect_match": perfect,
        "files_updated": files_updated,
        "corrections_recorded": corrections_recorded,
        # Tracks whose FILE was examined this pass (after the skip).
        "tracks": len(_file_tracks),
        # Kept only because the album genre blend changed their genres.
        "genre_only_tracks": _genre_changed,
        **({"skipped": _skipped} if _skipped else {}),
    }


def _defer_file_writes() -> bool:
    """Should the file half of the tag sync be queued instead of run inline?

    ``tagging.defer_file_writes`` defaults ON: the scan's own progress does not
    depend on the tags being on disk (Navidrome re-reads them on its next
    rescan), and running them inline is what made a scan slow enough to block
    another scan from starting. ``tagging.write_tags_to_file`` remains the master
    switch — with it off there is nothing to defer either.
    """
    try:
        from helpers.config_helpers import get_tagging_config

        tagging = get_tagging_config()
        if not tagging.get("write_tags_to_file", True):
            return False
        return bool(tagging.get("defer_file_writes", True))
    except Exception:
        return True


def run_deferred_tag_write(payload: dict[str, Any]) -> dict[str, Any]:
    """Perform one queued album's file writes. Called from ``tag_write_queue``.

    The payload is plain data captured at the end of the album's scan pass, so
    nothing here needs the scan's session or its in-memory rows — the genre blend
    is already in the DB and each track row carries the value to write.

    ⚠️ THE RESCAN IS REQUESTED LAST, AND IT DRAINS THE FLAG THE WRITER SET.

    ``tag_file_service`` calls ``mark_rescan_required`` on every successful
    write, and the scan's boundary flushes that flag ONCE. When the writes are
    deferred, that boundary has already passed by the time this job runs — the
    files were not on disk yet — so the job has to drain it instead. Draining
    (rather than ``request_rescan``) means an album that wrote nothing asks for
    no scan, and the coalescer still collapses a burst of albums into at most
    one running + one pending scan.
    """
    artist = str(payload.get("artist") or "")
    album = str(payload.get("album") or "")
    tracks = [t for t in (payload.get("tracks") or []) if isinstance(t, dict)]
    if not tracks:
        return {"files_updated": 0, "corrections_recorded": 0, "tracks": 0}
    try:
        from services.enrichment.cover_retry_queue import has_pending_for_album

        if has_pending_for_album(artist, album):
            return {
                "files_updated": 0,
                "corrections_recorded": 0,
                "tracks": len(tracks),
                "skipped": "cover_retry_pending",
            }
    except Exception:
        pass

    context = {
        "album_year": str(payload.get("album_year") or ""),
        "album_edition_year": str(payload.get("album_edition_year") or ""),
        "perfect": bool(payload.get("perfect")),
        "include_lyrics": bool(payload.get("include_lyrics")),
        "corrected_title_ids": list(payload.get("corrected_title_ids") or []),
    }

    from services.catalogue_mutation_lock import catalogue_mutation_lock

    with catalogue_mutation_lock("file_tag_write", timeout=90.0) as _acquired:
        if not _acquired:
            logger.warning(
                "Background file tag write skipped — catalogue mutation lock unavailable",
                artist=artist, album=album,
            )
            return {
                "files_updated": 0,
                "corrections_recorded": 0,
                "tracks": len(tracks),
                "skipped": "catalogue_lock_timeout",
            }
        files_updated, corrections_recorded, skipped = _write_album_track_file_tags(
            artist=artist,
            album=album,
            file_tracks=tracks,
            context=context,
            artist_genres=None,
        )

    try:
        from services.scanning.navidrome_rescan_service import (
            flush_rescan_if_required,
        )

        if files_updated or corrections_recorded:
            flush_rescan_if_required("background file tag write")
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Background tag write: rescan request failed", error=str(exc))

    if files_updated or corrections_recorded:
        logger.info(
            "Album file tags synced (background)",
            artist=artist, album=album,
            files_updated=files_updated,
            corrections_recorded=corrections_recorded,
        )
    return {
        "files_updated": files_updated,
        "corrections_recorded": corrections_recorded,
        "tracks": len(tracks),
        **({"skipped": skipped} if skipped else {}),
    }


def _album_artist_sort_correction(
    db_candidates: dict[str, str], file_values: dict[str, str]
) -> str:
    """The album-artist sort to CORRECT, or ``""`` to leave the file alone.

    Extracted from the sync loop so the rule is testable on its own. The
    contamination test needs the album artist, the existing sort AND the track
    artist; any of them may be missing from the DB row, so the file's own tags
    are the fallback.
    """
    try:
        from services.metadata.sort_names import sort_name_for_album_artist

        return sort_name_for_album_artist(
            db_candidates.get("album_artist")
            or file_values.get("album_artist")
            or "",
            existing_sort=file_values.get("albumartistsort", ""),
            track_artist=db_candidates.get("artist")
            or file_values.get("artist")
            or "",
        )
    except Exception as exc:
        logger.debug("Album-artist sort check skipped", error=str(exc))
        return ""


def _write_album_track_file_tags(
    *,
    artist: str,
    album: str,
    file_tracks: list[dict[str, Any]],
    context: dict[str, Any],
    artist_genres: dict[str, int] | None,
) -> tuple[int, int, str]:
    """Read each track's file, build the payload, write it.

    Returns ``(files_updated, corrections_recorded, skipped_reason)``, where
    ``skipped_reason`` is ``""`` unless the whole pass could not run (the tag
    writer itself is unimportable). The reason is RETURNED rather than dropped so
    a caller can still say "N tracks were skipped because the writer is
    unavailable" instead of reporting a clean zero.

    Extracted from ``sync_album_file_tags`` so the SAME loop serves both the
    inline path and the background queue. Two copies of "what belongs in a file"
    is how the backgrounded writes would start disagreeing with the inline ones.
    """
    album_year = str(context.get("album_year") or "")
    album_edition_year = str(context.get("album_edition_year") or "")
    perfect = bool(context.get("perfect"))
    include_lyrics = bool(context.get("include_lyrics"))
    _corrected_ids = {str(i) for i in (context.get("corrected_title_ids") or [])}
    _date_needs_correction = bool(
        album_edition_year
        and album_year
        and _norm(album_edition_year) != _norm(album_year)
    )

    files_updated = 0
    corrections_recorded = 0
    _synced_ids: list[str] = []
    _confirm_ids: list[str] = []
    _failed_ids: set[str] = set()
    _written_paths: list[str] = []
    # Corrections are collected and written ONCE after the file loop, inside
    # the same session as the stamps/confirmation (was one DB session per track
    # under the catalogue mutation lock).
    _pending_corrections: list[
        tuple[dict[str, Any], dict[str, str], dict[str, str]]
    ] = []

    try:
        from services.metadata.tag_file_service import (
            resolve_music_file_path,
            write_tags_to_file,
        )
        from services.metadata.file_write_policy import (
            filter_library_file_tags,
            library_metadata_file_writes_enabled,
            library_tag_write_allowed,
        )
    except Exception as exc:
        logger.warning("Tag writer unavailable — file tag sync skipped", error=str(exc))
        return 0, 0, "writer_unavailable"

    if not library_metadata_file_writes_enabled():
        return 0, 0, "file_writes_disabled"

    for track in file_tracks:
        stored_path = str(track.get("file_path") or "").strip()
        if not stored_path:
            continue
        # ⚠️ RESOLVE FIRST, then test existence. The stored path may be
        # RELATIVE to the music root (``rename-file`` stores it that way);
        # ``os.path.exists`` on the raw value was False for every such track,
        # so they were silently skipped — never tagged, never stamped, and
        # re-visited (and re-skipped) on every scan.
        try:
            file_path = resolve_music_file_path(stored_path) or stored_path
        except Exception:
            file_path = stored_path
        if not file_path or not os.path.exists(file_path):
            continue
        _synced_ids.append(str(track.get("id") or ""))

        file_values = _read_file_values(file_path)
        db_candidates = _db_tag_candidates(
            track, album_year, perfect, include_lyrics, artist_genres,
            edition_year=album_edition_year,
        )

        # ⭐ A CONTAMINATED albumartistsort must be corrected even when every
        # other tag already matches — otherwise nothing here schedules a write,
        # and the wrong sort survives every save (reported: albumartist
        # "Various Artists" with albumartistsort "Franz Ferdinand").
        _derived_sort = _album_artist_sort_correction(db_candidates, file_values)
        if _derived_sort:
            db_candidates["albumartistsort"] = _derived_sort

        # A dirty row is a local correction the import has not been able to
        # confirm. Its recording identity is what Navidrome echoes as the
        # song's MBID, so it MUST reach the file even when the album is not a
        # perfect tracklist match — the perfect gate protects a MASS sync, not
        # a row the app already corrected. Without this, the conflict is
        # unresolvable: the import preserves the DB value, Navidrome keeps the
        # stale tag, and every scan warns again.
        if track.get("metadata_dirty_for_navidrome"):
            _rec_mbid = str(
                track.get("recording_mbid") or track.get("mbid") or ""
            ).strip()
            if _rec_mbid:
                db_candidates["musicbrainz_trackid"] = _rec_mbid

        # A track whose title the scan just corrected must have the TITLE tag
        # rewritten even if the file already holds a value (a deliberately
        # chosen local spelling is never clobbered — only the ids in this set
        # are touched, and they are exactly the ones the scan promoted).
        _title_was_corrected = str(track.get("id") or "") in _corrected_ids

        fill: dict[str, str] = {}
        for k, v in db_candidates.items():
            file_val = str(file_values.get(k) or "").strip()
            if k == "genres":
                # Always force overwrite genres if the tag has structurally changed
                if _norm(file_val) != _norm(v):
                    fill[k] = v
            elif k == "title" and _title_was_corrected:
                # The scan corrected this title; the file must follow.
                if _norm(file_val) != _norm(v):
                    fill[k] = v
            elif k == "albumartistsort":
                # Verified correction, never merely filled: a stale sort frame
                # is the reported contamination and fill-if-missing could never
                # replace it.
                if _norm(file_val) != _norm(v):
                    fill[k] = v
            elif k in _ALBUM_WIDE_FORCE_TAGS:
                # Album-level fields are authoritative for every file: a stale
                # tracktotal (20 vs 100), release date or label must be corrected,
                # not merely filled when missing.
                if _norm(file_val) != _norm(v):
                    fill[k] = v
            elif k in _FILE_IDENTITY_TAGS:
                # Verified IDs are corrected, never merely filled: a stale
                # tag is what keeps the Navidrome import warning forever.
                if _norm(file_val) != _norm(v):
                    fill[k] = v
            elif k == "year" and _date_needs_correction and _norm(file_val) == _norm(album_year):
                # The file's DATE holds the album's ORIGINAL year while the DB
                # knows a different EDITION year: that is the inverted pairing
                # the previous writer produced, not a user edit. Correct it —
                # fill-if-missing could never fix it, so a remaster would keep
                # claiming to BE the original release forever.
                fill[k] = v
            else:
                # Other metadata is strictly fill-if-missing
                if not file_val:
                    fill[k] = v

        # An album-level field that is empty in the DB must also be deleted from
        # the file, not left stale from an earlier import (label/barcode/old
        # release id/tracktotal mismatch).
        for _album_key in _ALBUM_WIDE_FORCE_TAGS:
            if _album_key not in db_candidates and str(
                file_values.get(_album_key) or ""
            ).strip():
                fill[_album_key] = ""
        # VA contamination: the album artist id must never be this track's
        # artist id frame. Write the track's own performer id when known, else
        # delete the stale VA frame.
        _album_artist_name = str(track.get("album_artist") or "").strip().casefold()
        _album_artist_id = str(
            track.get("musicbrainz_albumartistid") or ""
        ).strip()
        _is_va_album = (
            _album_artist_name in _VA_ARTIST_NAMES
            or _album_artist_id.casefold() == _VA_ARTIST_MBID.casefold()
        )
        if _is_va_album:
            _desired_artist_id = (
                ""
                if _va_track_artist_id_contaminated(track)
                else str(track.get("musicbrainz_artistid") or "").strip()
            )
            _current_file_artist_id = str(
                file_values.get("musicbrainz_artistid") or ""
            ).strip()
            _file_has_contamination = bool(
                _current_file_artist_id
                and (
                    _current_file_artist_id.casefold()
                    == _VA_ARTIST_MBID.casefold()
                    or (
                        _album_artist_id
                        and _current_file_artist_id.casefold()
                        == _album_artist_id.casefold()
                    )
                )
            )
            if _file_has_contamination or _current_file_artist_id != _desired_artist_id:
                fill["musicbrainz_artistid"] = _desired_artist_id

        # Fields the fill-if-missing policy intentionally withheld even though
        # the DB holds a non-empty local value that differs from the file. The
        # row is NOT reconciled until those differences are written or already
        # match; clearing its dirty flag would let the next stale import
        # overwrite the local correction.
        _file_tags = filter_library_file_tags(fill)
        # A field whose update_on_files switch is off is a DB-only field: it
        # must not keep the row unresolved or get stamped as written.
        _unresolved_fields = [
            _k for _k, _v in db_candidates.items()
            if str(_v or "").strip()
            and str(file_values.get(_k) or "").strip()
            and _norm(file_values.get(_k)) != _norm(_v)
            and _k not in fill
            and library_tag_write_allowed(_k)
        ]

        _track_id = str(track.get("id") or "")
        if _file_tags:
            try:
                # ``file_path`` is already resolved and known to exist. Batch
                # the local-write stamp below instead of doing one full-table
                # path-normalising UPDATE per file.
                try:
                    _written = write_tags_to_file(file_path, _file_tags, defer_stamp=True)
                except TypeError:
                    # Legacy/test doubles accept only (path, tags).
                    _written = write_tags_to_file(file_path, _file_tags)
                if _written:
                    files_updated += 1
                    _written_paths.append(file_path)
                # ⚠️ WARNING, not DEBUG: a tag fill that silently did nothing is
                # exactly the "I saved it and nothing changed" report, and DEBUG
                # is invisible in a normal log tail.
                else:
                    _failed_ids.add(_track_id)
                    logger.warning(
                        "Tag fill did not write the file",
                        track_id=track.get("id"), file_path=file_path,
                    )
            except Exception as exc:
                _failed_ids.add(_track_id)
                logger.warning(
                    "Tag fill failed", track_id=track.get("id"), error=str(exc),
                )

        if _track_id and _track_id not in _failed_ids and not _unresolved_fields:
            _confirm_ids.append(_track_id)

        # We auto-overwrite genres, so explicitly remove it before recording manual corrections
        if "genres" in fill:
            db_candidates.pop("genres", None)

        # Identifiers we just corrected in the FILE are no longer a conflict:
        # recording them would re-open the very discrepancy this pass healed.
        for _key in list(fill):
            if _key in _FILE_IDENTITY_TAGS:
                db_candidates.pop(_key, None)

        _local_c, _remote_c = _correction_maps(file_values, db_candidates)
        if _remote_c:
            _pending_corrections.append((track, _local_c, _remote_c))

    try:
        with db_session() as _post_session:
            if _written_paths:
                try:
                    from services.scanning.reconciliation import (
                        mark_local_tags_written_for_paths,
                    )

                    mark_local_tags_written_for_paths(
                        _written_paths, session=_post_session
                    )
                except Exception as exc:
                    logger.debug("Batched local tag stamp failed", error=str(exc))

            if _pending_corrections:
                try:
                    from services.metadata.conflict_service import (
                        detect_and_record_conflicts,
                    )

                    for _track, _local_c, _remote_c in _pending_corrections:
                        try:
                            _res = detect_and_record_conflicts(
                                track_id=str(_track.get("id") or ""),
                                provider="musicbrainz",
                                local_data=_local_c,
                                remote_data=_remote_c,
                                artist_name=str(_track.get("artist") or ""),
                                album_name=str(_track.get("album") or ""),
                                track_title=str(_track.get("title") or ""),
                                session=_post_session,
                            )
                            corrections_recorded += int(
                                (_res or {}).get("conflicts_recorded") or 0
                            )
                        except Exception as _exc:
                            logger.debug(
                                "Correction record failed",
                                track_id=_track.get("id"),
                                error=str(_exc),
                            )
                except Exception as exc:
                    logger.debug("Correction batch failed", error=str(exc))

            if _confirm_ids:
                try:
                    from services.scanning.reconciliation import (
                        confirm_local_writes,
                    )

                    confirm_local_writes(_confirm_ids, session=_post_session)
                except Exception as exc:
                    logger.debug("Tag-sync pending clear failed", error=str(exc))

            if _synced_ids and not _failed_ids:
                _mark_album_tag_revision_current(
                    artist, album, session=_post_session
                )

            _post_session.commit()
    except Exception as exc:
        logger.debug("Tag-sync post-write DB phase failed", error=str(exc))

    # ── Stamp the tracks this pass actually reconciled ───────────────────
    # The skip gate above reads ``file_tags_synced_at``: a track stamped here
    # was verified against the DB on THIS pass, so the NEXT scan (which re-runs
    # the skip gate) can drop the track without re-reading its audio file.
    # Only tracks whose FILE was read are stamped — a track whose file did not
    # exist is NOT marked synced, so it is still visited once the file appears.
    if _synced_ids:
        _stamp_tag_sync(artist, album, _synced_ids)

    return files_updated, corrections_recorded, ""


def _stamp_tag_sync(
    artist: str, album: str, track_ids: list[str], *, session: Any | None = None
) -> None:
    """Mark exactly ``track_ids`` as file-tag-reconciled as of now.

    Tracks whose files did not exist are deliberately EXCLUDED by the caller: a
    track with no file must not read as "already synced", or the missing file
    would never be filled when it appears. Failures are logged, never fatal: a
    missing stamp only costs a future re-read.

    ⚠️⚠️ ONE ROW PER STATEMENT, IN SORTED ID ORDER — AND A DEADLOCK RETRY.

    Reported (PostgreSQL)::

        ERROR: deadlock detected
        Process 4723 waits for ShareLock on transaction 6711514; blocked by 4699.
        Process 4699 waits for ShareLock on transaction 6711551; blocked by 4723.
        CONTEXT: while updating tuple (3810,7) in relation "tracks"
        UPDATE tracks SET file_tags_synced_at = CURRENT_TIMESTAMP
        WHERE CAST(id AS TEXT) IN (11 ids)

    The background tag write stamped the album's rows with one multi-row
    UPDATE while another writer touched the same rows — a multi-row UPDATE
    takes its row locks in scan order, so two writers interleave and Postgres
    kills one session. Sorted single-row statements give every writer the same
    lock order (the fix already used by ``mark_local_tags_written_for_track_ids``),
    and a deadlock that still happens is retried rather than logged as failed.
    """
    from sqlalchemy import text as _text

    ids = sorted({str(i).strip() for i in track_ids if str(i or "").strip()})
    if not ids:
        return
    _sql = _text(
        "UPDATE tracks SET file_tags_synced_at = CURRENT_TIMESTAMP "
        "WHERE CAST(id AS TEXT) = :track_id"
    )

    def _stamp_on(active: Any) -> None:
        for track_id in ids:
            active.execute(_sql, {"track_id": track_id})

    try:
        if session is not None:
            _stamp_on(session)
            return
        from db.engine import db_session as _db_session, run_with_deadlock_retry

        def _run() -> None:
            with _db_session() as active:
                _stamp_on(active)

        run_with_deadlock_retry(_run)
    except Exception as exc:
        # WARNING: a stamp that never lands makes every scan re-read every
        # file of the album — the exact cost the skip exists to remove.
        logger.warning("File-tag sync stamp failed", album=album, error=str(exc))


def _load_fresh_tracks(artist: str, album: str) -> list[dict[str, Any]]:
    from helpers.normalization_service import album_artist_key_variants

    # The scan relocates a featured credit from a track's TITLE onto its ARTIST
    # field, and the album key used everywhere is
    # COALESCE(NULLIF(album_artist, ''), artist) — so one album can be keyed
    # under both "X" and "X feat. Y" during a single scan. Matching every
    # spelling is what stops this lookup from silently returning nothing for
    # exactly the albums the relocation touched.
    raw_keys = album_artist_key_variants(artist)
    if not raw_keys:
        return []
    placeholders = ", ".join(f":k{i}" for i in range(len(raw_keys)))
    params: dict[str, Any] = {f"k{i}": key.lower() for i, key in enumerate(raw_keys)}
    params["album"] = album
    try:
        from sqlalchemy import text as _text
        from db.engine import db_session as _db_session
        with _db_session() as session:
            rows = session.execute(
                _text(f"""
                    SELECT * FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) IN ({placeholders})
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                    ORDER BY COALESCE(disc_number, '1'), COALESCE(track_number, '999')
                """),
                params,
            ).mappings().all() or []
        return [dict(r) for r in rows]
    except Exception as exc:
        logger.debug("Track load failed", artist=artist, album=album, error=str(exc))
        return []
