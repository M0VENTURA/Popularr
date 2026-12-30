"""Build DB-ready track payloads from Navidrome track data.

Constructs database-ready payload dicts from raw Navidrome track data
and extracted metadata. Supports both legacy and new call patterns.

Key Functions:
    - build_track_payload(): Build a complete DB insert payload from
      Navidrome track data and extracted metadata fields.

Call Patterns:
    Legacy: build_track_payload(track=..., extracted=..., writer_json=...)
    New:    build_track_payload(track=..., get_song=client.get_song)

In the new path, metadata extraction is delegated to
``services.scanning.metadata_extractor`` instead of ``api_clients.navidrome``.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone as _timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import structlog

from helpers.musicbrainz_helpers import normalize_single_mbid
from helpers.normalization_service import clean_artist_name_for_storage
from services.scanning.metadata_extractor import extract_track_metadata

logger = structlog.get_logger(__name__)

LOCAL_TZ = os.environ.get("TIMEZONE") or os.environ.get("TZ") or "UTC"
JSON_EMPTY_LIST = json.dumps([])

#: MusicBrainz's "Various Artists" artist id. A compilation's TRACK artist id
#: must never be this — that is the album artist's identity.
VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
_VARIOUS_ARTIST_NAMES = frozenset({"various artists", "variousartist", "va"})

NAVIDROME_SCORE_DEFAULTS: dict[str, Any] = {
    "score": 0.0,
    "spotify_score": 0,
    "lastfm_score": 0,
    "listenbrainz_score": 0,
    "age_score": 0,
    "spotify_genres": JSON_EMPTY_LIST,
    "lastfm_tags": JSON_EMPTY_LIST,
    "listenbrainz_genres": JSON_EMPTY_LIST,
    "discogs_genres": JSON_EMPTY_LIST,
    "audiodb_genres": JSON_EMPTY_LIST,
    "musicbrainz_genres": JSON_EMPTY_LIST,
    "essentia_genres": JSON_EMPTY_LIST,
    "manual_genres": JSON_EMPTY_LIST,
    "spotify_album": "",
    "spotify_artist": "",
    "spotify_popularity": 0,
    "spotify_album_art_url": "",
    "lastfm_track_playcount": 0,
    "spotify_total_tracks": 0,
    "spotify_id": None,
    "is_spotify_single": 0,
    "is_single": False,
    "single_confidence": "low",
    "single_sources": JSON_EMPTY_LIST,
    "suggested_mbid": "",
    "suggested_mbid_confidence": 0.0,
}

# String fields (Not JSONB)
EXTRACTED_STRING_FIELDS = (
    "mbid", "musicbrainz_albumid", "musicbrainz_trackid", "musicbrainz_releasegroupid",
    "musicbrainz_releasetrackid", "musicbrainz_albumstatus", "musicbrainz_albumtype",
    "musicbrainz_releasecountry", "musicbrainz_albumartistid", "musicbrainz_workid",
    "releasetype", "releasestatus", "releasecountry", "media", "label", "recordlabel",
    "tracktotal", "disctotal", "compilation", "grouping", "albumversion", "discsubtitle",
    "script", "replaygain_track_gain", "replaygain_track_peak", "replaygain_album_gain",
    "replaygain_album_peak", "r128_track_gain", "r128_album_gain", "releasedate",
    "originalyear", "originaldate", "copyright", "barcode", "catalognumber", "asin",
    "subtitle", "lyrics", "language", "work", "movement", "movementname", "movementtotal",
    "key", "explicitstatus", "composer", "lyricist", "conductor", "remixer", "producer",
    "arranger", "mixer", "engineer", "director", "djmixer", "performer", "titlesort",
    "albumsort", "artistsort", "albumartistsort", "albumartistssort", "artistssort",
    "composersort", "lyricistsort", "artists", "albumartists", "encodedby", "encodersettings",
    "website", "license", "isrc", "comment",
    "is_cover", "original_cover_artist",
    "mood",
)

# Fields that MUST be valid JSON lists/arrays for Postgres JSONB columns
EXTRACTED_JSONB_FIELDS = (
    "musicbrainz_genres",
    "discogs_genres",
    "lastfm_tags",
    "spotify_genres",
    "listenbrainz_genres",
    "essentia_genres",
    "manual_genres",
    "navidrome_genres",
)

#: MBID identity columns. An EMPTY value for these must be OMITTED from the
#: payload: the upsert writes ``col=EXCLUDED.col`` for every payload key, so
#: a "" would WIPE the stored MBID whenever Navidrome does not echo one back
#: (it only sends ``musicBrainzId``, and only when the file carries the tag).
#: Omitted ⇒ the existing value survives — the semantics the old system
#: achieved with ``COALESCE(EXCLUDED.…, tracks.…)``.
MBID_IDENTITY_FIELDS = frozenset({
    "mbid", "musicbrainz_trackid", "musicbrainz_albumid",
    "musicbrainz_album_mbid", "musicbrainz_releasegroupid",
    "musicbrainz_releasetrackid", "musicbrainz_artistid",
    "musicbrainz_albumartistid", "musicbrainz_workid",
})

#: Everything else an empty value must NOT overwrite: raw tags the user can
#: SEE in Navidrome but its Subsonic response never carries (catalognumber,
#: media, script, releasecountry, releasestatus — only OpenSubsonic's field
#: set is on the wire), plus album-page/download enrichment of the same class
#: (record label, dates, mood, credits, cover attribution). An import that
#: cannot re-read them must keep the stored value instead of blanking it.
#:
#: ⚠️ The wire set is the Subsonic ``Child`` + ``AlbumID3`` structs as
#: Navidrome actually serialises them (``server/subsonic/responses/``).  A
#: field absent there is UNREACHABLE no matter what the file tag holds —
#: Navidrome reads the tag but does not echo it.  ``barcode``/``tracktotal``/
#: ``disctotal``/``asin`` were missing from this set, so every re-import
#: BLANKED them (verified with a DB round-trip: stored ``8809928957340`` /
#: ``17`` / ``2`` all became ``''``), silently undoing the album-page and
#: download-import enrichment.
#: ⚠️ Only real COLUMNs belong here — non-columns are filtered out anyway.
PRESERVE_WHEN_EMPTY_FIELDS = MBID_IDENTITY_FIELDS | {
    # Only real COLUMNs belong here (others are filtered out anyway):
    "catalognumber", "media", "script", "releasecountry", "releasestatus",
    "recordlabel", "releasedate", "originalyear", "originaldate",
    "mood",  # written by the Essentia mood scan
    "composer", "lyricist",  # credits: refilled when the API sends them
    "is_cover", "original_cover_artist",
    # Present in the file but NOT in Child/AlbumID3 — Navidrome keeps them
    # internally (``model.MediaFile.Tags``) without exposing them, so an
    # import can never re-read them and must not blank them:
    "barcode", "asin", "tracktotal", "disctotal", "copyright", "language",
    "discsubtitle", "albumversion", "musicbrainz_albumstatus", "work",
}

EXTRACTED_DIRECT_FIELDS = (
    "bpm", "danceability", "stars", "duration", "track_number", "disc_number", "year",
    "bitrate", "sample_rate",
)


def now_local_iso() -> str:
    """Return an ISO timestamp in the configured local timezone."""
    try:
        return datetime.now(ZoneInfo(LOCAL_TZ)).isoformat()
    except Exception:
        return datetime.now().isoformat()


def _navidrome_added_at_value(value: Any) -> str | None:
    """Normalise Navidrome's ``created`` into a TIMESTAMP-friendly value.

    The value is stored so the "Recently Added" feeds key off when Navidrome
    actually added the file, not ``updated_at`` (which a re-import moves).
    Accepts RFC3339 strings (with or without ``Z``), datetimes, and epoch
    numbers; anything unparseable is omitted so an existing stored value is
    never blanked.
    """
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            # Navidrome serialises Go's RFC3339Nano (up to 9 fractional
            # digits); Python's datetime parses at most microseconds.
            iso_text = re.sub(
                r"(\.\d{6})\d+", r"\1", raw.replace("Z", "+00:00")
            )
            parsed = datetime.fromisoformat(iso_text)
        except (TypeError, ValueError):
            try:
                parsed = datetime.fromtimestamp(float(raw), tz=_timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(_timezone.utc).replace(tzinfo=None)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _ensure_json_string(value: Any) -> str:
    """Safely convert any input into a valid JSON string array for Postgres JSONB."""
    if not value:
        return "[]"
    if isinstance(value, (list, tuple)):
        # Strip out None and ensure flat strings
        clean_list = [str(v).strip() for v in value if v]
        return json.dumps(clean_list, ensure_ascii=False)
    if isinstance(value, dict):
        clean_list = [str(v).strip() for v in value.values() if v]
        return json.dumps(clean_list, ensure_ascii=False)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() in ("[]", "{}", "null", "none"):
            return "[]"
        if stripped.startswith("[") or stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                # If it successfully parsed into a list, dump it securely
                if isinstance(parsed, list):
                    return json.dumps([str(v).strip() for v in parsed if v], ensure_ascii=False)
                elif isinstance(parsed, dict):
                    return json.dumps([str(v).strip() for v in parsed.values() if v], ensure_ascii=False)
            except ValueError:
                pass
        
        # It's a raw string (e.g. "Rock\Pop" or "Metal, Hardcore")
        parts = [p.strip() for p in re.split(r"[,;/\\]+", stripped) if p.strip()]
        return json.dumps(parts, ensure_ascii=False)
    return "[]"


def _ensure_csv_string(value: Any) -> str:
    """Safely convert any input into a CSV text string (for legacy TEXT columns)."""
    if not value:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if v)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return ", ".join(str(v).strip() for v in parsed if v)
            except ValueError:
                pass
        # Just normalize delimiters into standard comma separation
        parts = [p.strip() for p in re.split(r"[,;/\\]+", stripped) if p.strip()]
        return ", ".join(parts)
    return str(value)


def build_track_payload(
    *,
    track: dict[str, Any],
    album_name: str,
    album_artist_value: str,
    canonical_artist_name: str,
    extracted: dict[str, Any] | None = None,
    album_context: dict[str, Any] | None = None,
    writer_json: str | None = None,
    get_song: Callable[[str], dict[str, Any]] | None = None,
    is_new_track: bool = True,
    album_mbid: str | None = None,
    album_tags: dict[str, Any] | None = None,
    album_track_count: int | None = None,
    album_multi_disc: bool | None = None,
) -> dict[str, Any]:
    """Return a DB-ready payload for a Navidrome track.

    Args:
        track: Raw Navidrome track object.
        album_name: Album name from current album context.
        album_artist_value: Resolved album artist value.
        canonical_artist_name: Clean fallback artist name.
        extracted: Optional already-extracted metadata. Existing callers can
            keep passing this.
        album_context: Optional live/unplugged context flags.
        writer_json: Optional writer JSON override. Existing callers can keep
            passing this.
        get_song: Optional getSong callback for extractor fallback.
        is_new_track: When True (default), applies NAVIDROME_SCORE_DEFAULTS
            to populate fresh scoring columns. When False, skips the defaults
            so that existing popularity scores, star ratings, and single
            detection results are preserved during an incremental metadata sync.
        album_mbid: Release MBID from the album object Navidrome returned
            (`musicBrainzId`). Songs do not carry it, so without this every
            payload's album MBID was empty.
        album_tags: Album-level raw tags from ``extract_album_metadata``
            (record labels, release type, original dates) — AlbumID3 carries
            them, songs never do.
        album_track_count: How many tracks Navidrome returned for this album.
            Used ONLY to derive a provisional ``releasetype`` when neither the
            file nor AlbumID3 carried one.
        album_multi_disc: Whether THIS album is a multi-disc release, judged by
            the caller from the album's own track list. ``None`` means "not
            known", and falls back to the ``disctotal`` tag.
    """
    album_context = album_context or {}
    extracted = extracted or extract_track_metadata(track, get_song=get_song)
    writer_json = writer_json if writer_json is not None else extracted.get("writer", "[]") or "[]"

    track_artist = (
        clean_artist_name_for_storage(track.get("artist", "") or canonical_artist_name)
        or canonical_artist_name
    )

    payload: dict[str, Any] = {
        "_navidrome_sync": True,
        "id": track.get("id"),
        "title": track.get("title", ""),
        "album": album_name,
        "artist": track_artist,
        "album_artist": album_artist_value,
        "last_scanned": now_local_iso(),
        # File-tag genres are not provider evidence and never final output;
        # keep the Navidrome echo separately and let the canonical pipeline
        # resolve ``genres`` from approved provider columns.
        "navidrome_genre": extracted.get("navidrome_genre", "") or "",
        "file_path": extracted.get("file_path", "") or "",
        "spotify_release_date": extracted.get("year", "") or "",
        # musicbrainz_album_mbid / musicbrainz_artistid are added AFTER the
        # field loops below, so empty values can be omitted instead of
        # wiping the stored MBID (see MBID_IDENTITY_FIELDS).
        "writer": _ensure_json_string(writer_json),
        "album_context_live": 1 if album_context.get("is_live") else 0,
        "album_context_unplugged": 1 if album_context.get("is_unplugged") else 0,
    }

    # ── Ingestion Overwrite Trap fix ──────────────────────────────────────
    # Only apply scoring defaults for brand-new tracks that have no prior
    # popularity data.  For existing tracks, the popularity pipeline owns
    # these columns — a Navidrome metadata sync must never clobber them.
    if is_new_track:
        payload.update(NAVIDROME_SCORE_DEFAULTS)

    # Attach JSONB mapped fields securely
    for field in EXTRACTED_JSONB_FIELDS:
        payload[field] = _ensure_json_string(extracted.get(field))

    # Attach String mapped fields securely
    for field in EXTRACTED_STRING_FIELDS:
        value = extracted.get(field, "") or ""
        if not value and field in PRESERVE_WHEN_EMPTY_FIELDS:
            continue  # omitted ⇒ the upsert leaves the stored MBID alone
        payload[field] = value

    for field in EXTRACTED_DIRECT_FIELDS:
        payload[field] = extracted.get(field)

    _navidrome_added_at = _navidrome_added_at_value(
        extracted.get("navidrome_added_at")
    )
    if _navidrome_added_at:
        payload["navidrome_added_at"] = _navidrome_added_at

    # ⚠️ A RATING THAT MERELY EXISTS IS NOT PROVENANCE. Navidrome's
    # ``userRating`` here is the value read from the file/its DB, not proof a
    # human chose it. Do NOT mark it ``rating_manual`` — only an explicit edit in
    # this app does that. A legacy rating must remain eligible for V2 migration.

    # ── Single-disc releases have no meaningful disc position ───────────
    # Storing "1" makes Navidrome split/mislabel the album, and it made the
    # scan's "offer whatever I could not apply" pass stash a Disc # change for
    # EVERY track on EVERY single-disc album — the whole library showed
    # "needs review". Clear it here, at import time, instead of offering it.
    #
    # The rule itself lives in ``services.metadata.disc_number`` so the album
    # fingerprint compares the two sides the same way this writes them; three
    # inline copies of "what counts as a disc" is how the album cache stopped
    # ever skipping.
    from services.metadata.disc_number import disc_total_int, stored_disc_number

    _disc_total = disc_total_int(
        (extracted.get("disctotal") if extracted else None)
        or (album_tags or {}).get("disctotal")
        or (album_tags or {}).get("disc_count")
    )
    if _disc_total == 1:
        payload["disc_number"] = None
    elif album_multi_disc is not None:
        # ⭐⭐ THE ALBUM'S OWN TRACK LIST OUTRANKS THE MISSING TAG.
        #
        # The `_disc_total == 1` check above only fires when a tag SAYS this is
        # a one-disc release. A Soulseek rip of a single-disc album normally
        # carries `discnumber=1` and NO `disctotal` at all, so the total came
        # back 0, the branch never ran, and the album imported with a disc
        # number of 1 on a one-disc release — the reported "albums with single
        # disk releases are importing from soulseek with a disk number of one
        # rather than clearing it".
        #
        # `album_multi_disc` is derived by the caller from every track's
        # `discNumber` on THIS album, so it answers the question directly: a
        # release with any disc 2+ is genuinely multi-disc, everything else
        # treats disc 1 as the meaningless default position. One shared rule
        # (see `services.metadata.disc_number`) decides the stored value.
        payload["disc_number"] = (
            stored_disc_number(
                extracted.get("disc_number"),
                disc_total=_disc_total,
                multi_disc=album_multi_disc,
            )
            or None
        )

    # ── MusicBrainz identity ───────────────────────────────────────────
    # Recording MBID → the canonical `recording_mbid` column every consumer
    # queries (queue dedupe, download-import track resolution, popularity).
    # Written only when Navidrome actually provides one; never with "".
    _recording_mbid = str(
        extracted.get("musicbrainz_trackid") or extracted.get("mbid") or ""
    ).strip()
    if _recording_mbid:
        payload["recording_mbid"] = _recording_mbid

    # Album release MBID → prefer the file's own tag, else the album object
    # Navidrome returned (`musicBrainzId` on AlbumID3 = mf.MbzAlbumID).
    # ⚠️ A per-track release id is an explicit local correction (the user chose
    # that edition), so it must not be silently replaced by the album object's
    # id. Mixed ids WITHIN one album are reconciled at the album level by the
    # save's album-wide fan-out, not here — one track cannot see its siblings.
    _album_mbid = str(
        extracted.get("musicbrainz_albumid") or album_mbid or ""
    ).strip()
    if _album_mbid:
        payload["musicbrainz_album_mbid"] = _album_mbid
        payload["musicbrainz_albumid"] = _album_mbid

    # Artist MBIDs keep their validated form when present; omitted when not,
    # so a Navidrome response that does not carry them cannot wipe stored
    # values the scan resolved earlier.
    _artist_mbid = normalize_single_mbid(extracted.get("musicbrainz_artistid", "") or "")
    if _artist_mbid:
        payload["musicbrainz_artistid"] = _artist_mbid
    _artist_mbid_alt = normalize_single_mbid(
        extracted.get("musicbrainz_artist_id", "")
        or extracted.get("musicbrainz_artistid", "")
        or ""
    )
    if _artist_mbid_alt:
        payload["musicbrainz_artist_id"] = _artist_mbid_alt

    # ── MusicBrainz ID integrity ─────────────────────────────────────────
    # ⚠️ A RELEASE AND ITS RELEASE GROUP ARE DIFFERENT ENTITIES. A malformed
    # file can carry the same UUID in MUSICBRAINZ_ALBUMID and
    # MUSICBRAINZ_RELEASEGROUPID (reported on a Various Artists track). Keeping
    # it makes every consumer treat the release as its own group, and the
    # album page then saves the invalid identity straight back.
    _rg_mbid = normalize_single_mbid(
        str(payload.get("musicbrainz_releasegroupid") or "")
    )
    if _rg_mbid and _album_mbid and _rg_mbid.casefold() == _album_mbid.casefold():
        payload["musicbrainz_releasegroupid"] = None

    # ⚠️ THE TRACK ARTIST ID IS NOT THE ALBUM ARTIST ID. On a compilation
    # Navidrome/older tagging wrote the Various Artists id into every row's
    # MUSICBRAINZ_ARTISTID, so the song links to the album artist instead of
    # the performer (reported: Vitro tagged with the Various Artists MBID).
    _album_artist_mbid = normalize_single_mbid(
        str(extracted.get("musicbrainz_albumartistid") or "")
    )
    _album_artist_key = str(album_artist_value or "").strip().casefold()
    _track_artist_key = str(track_artist or "").strip().casefold()
    _album_is_va = (
        _album_artist_key in _VARIOUS_ARTIST_NAMES
        or _album_artist_mbid == VARIOUS_ARTISTS_MBID
    )
    if (
        _album_is_va
        and _track_artist_key not in _VARIOUS_ARTIST_NAMES
        and _artist_mbid
        and (
            _artist_mbid == VARIOUS_ARTISTS_MBID
            or _artist_mbid == _album_artist_mbid
        )
    ):
        payload["musicbrainz_artistid"] = None
        payload["musicbrainz_artist_id"] = None

    # ── Album-object tags ────────────────────────────────────────────────
    # recordLabels / releaseTypes / original dates live on AlbumID3, never
    # on the song child. Fill only where the payload is still empty so a
    # song-level value (the file's own tag) always wins.
    for _col, _val in (album_tags or {}).items():
        if _val in (None, ""):
            continue
        if not str(payload.get(_col) or "").strip():
            payload[_col] = _val

    # ── The TWO year columns ─────────────────────────────────────────────
    # ⭐ ``Child.year`` is the file's DATE tag — the EDITION's year. On the
    # tracks table ``year`` is the release GROUP's first year and
    # ``release_year`` is this edition; the album page labels them "Original
    # Year" / "Release Year".
    #
    # Writing the edition into ``year`` did two things:
    #   * a reissue's ORIGINAL year was replaced by the edition year, and
    #   * an album whose Original Year and Release Year legitimately differ
    #     (reported: Original 1987, Release 2013) produced a PERMANENT
    #     local-authority conflict on ``year`` — Navidrome always reports the
    #     edition — so the album re-imported and reverted on every Navidrome
    #     import.
    # Map each column to what it means: ORIGINALYEAR (the file tag / AlbumID3
    # original date) → ``year``; DATE/Child.year → ``release_year``. With no
    # original year the edition is the only year known, so ``year`` keeps it
    # (the previous behaviour).
    _edition_year = extracted.get("year")
    if isinstance(_edition_year, str):
        # Child.year is normally a bare year; a full date must still land in
        # the INTEGER column as its year, not be dropped by the type coercion.
        _year_match = re.search(r"(\d{4})", _edition_year)
        if _year_match:
            _edition_year = _year_match.group(1)
    _original_year = (
        extracted.get("originalyear")
        or payload.get("originalyear")
        or ""
    )
    if _edition_year not in (None, ""):
        payload["release_year"] = _edition_year
    if _original_year not in (None, ""):
        payload["year"] = _original_year

    # ── Provisional album type ───────────────────────────────────────────
    # A Navidrome import assigns NO album type of its own: the type every UI
    # reads (``musicbrainz_albumtype``) is written by the album stage of the
    # metadata/popularity scan, and the ``releasetype`` tag only exists when
    # the file or AlbumID3 carried one. Until that scan runs, the album page
    # and the artist page's sections show nothing at all — reported as
    # "Navidrome imports also aren't assigning an album type".
    #
    # The guess goes into ``releasetype`` DELIBERATELY, never into
    # ``musicbrainz_albumtype``: the latter is what the scan resolves and what
    # ``_rich_stored_album_type`` treats as authoritative, so a guess written
    # there could outrank MusicBrainz for ever. ``releasetype`` is the tag
    # value, the read sites fall back to it, and the scan keeps owning the
    # confirmed column. Fill-if-empty on the UPDATE side means an existing row
    # gains it once but never loses a real value.
    if not str(payload.get("releasetype") or "").strip():
        try:
            from services.catalog.album_classification_service import (
                guess_album_type_from_track_count,
            )

            _guessed = guess_album_type_from_track_count(album_track_count)
        except Exception as exc:  # never fail an import over a guess
            logger.debug("Album type guess skipped", error=str(exc))
            _guessed = ""
        if _guessed:
            payload["releasetype"] = _guessed

    return payload
