"""Propose MusicBrainz metadata for an album — WITHOUT writing anything.

One engine, two callers:

*   the album page's **Lookup MBID** flow, which fills the Edit Album form and
    paints an orange "recommended" bar under every field it would change, then
    waits for the user to press *Save Metadata*;
*   the **popularity scan**, which — when metadata updating is switched OFF in
    ``config.yaml`` — stashes the same proposals on the track rows
    (``tracks.pending_mb_updates``) so an album/artist page can offer them
    later as "save or discard".

Both need the same answer to one question: *given this release, what would a
metadata import write?*  That answer must be produced without side effects —
the caller decides whether to persist it.

Design notes
------------
*   Nothing here writes to the database, to a file, or through a repository.
    The single read is the local tracklist used to compute "current" values.
*   Matching reuses :func:`services.enrichment.musicbrainz_service.compare_musicbrainz_release`,
    so a proposal is built from exactly the same track matching (disc+track
    first, fuzzy title fallback) the Compare button already uses.  A second,
    independent matcher would let the preview and the diff disagree.
*   Per-track *enrichment* (writer, cover verdict, genres) comes from
    ``fetch_musicbrainz_release_metadata``, which is the shape authority for a
    release payload — the same function the album save fans out with.
*   Fields the user has already permanently ignored (``tracks.mb_ignored_fields``)
    are never proposed again, mirroring ``_match_mb_tracks_to_library``.
"""

from __future__ import annotations

import ast
import re
from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session
from helpers.normalization_service import (
    has_cover_marker,
    normalize_unicode_punctuation,
    preserve_title_performance_markers,
    titles_match_for_review,
)
from services.enrichment.genre_aggregation_service import strip_track_affiliation_tags
from helpers.album_titles import album_display_title

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Field specifications
# ---------------------------------------------------------------------------
# (form field id, human label, MusicBrainz metadata key)
# The form id is what the album page's ``setFieldValue`` writes to and what the
# orange bar is anchored under, so it must match the template's input ids.
_ALBUM_FIELD_SPECS: tuple[tuple[str, str, str], ...] = (
    ("album_title", "Album Title", "release_group_title"),
    ("album_artist", "Album Artist", "artist"),
    ("album_release_title", "Release Name", "specific_release_title"),
    (
        "album_release_group_disambiguation",
        "Album Subtitle",
        "release_group_disambiguation",
    ),
    ("album_originalyear", "Original Year", "original_year"),
    ("release_year", "Release Year", "version_release_year"),
    ("album_type", "Album Type", "album_type"),
    ("album_mbid", "MusicBrainz Release ID", "release_mbid"),
    ("album_release_group_mbid", "MusicBrainz Release Group ID", "release_group_mbid"),
    ("artist_mbid", "MusicBrainz Album Artist ID", "album_artist_mbid"),
    ("album_recordlabel", "Record Label", "recordlabel"),
    ("album_catalognumber", "Catalog Number", "catalognumber"),
    ("album_barcode", "Barcode", "barcode"),
    ("album_releasedate", "Release Date", "releasedate"),
    ("album_media", "Media Format", "media"),
    ("album_disctotal", "Disc Total", "disctotal"),
    ("album_tracktotal", "Track Total", "tracktotal"),
    ("album_releasecountry", "Release Country", "releasecountry"),
    ("album_releasestatus", "Release Status", "status"),
    ("album_originaldate", "Original Date", "original_date"),
    ("album_script", "Script", "script"),
    ("album_asin", "ASIN", "asin"),
    ("album_language", "Language", "language"),
    ("album_discsubtitle", "Disc Subtitle", "discsubtitle"),
)

#: Per-track proposals: (DB column / field name, human label, MB track key).
#: ``field`` is the column name so the staged payload can be applied verbatim.
_TRACK_FIELD_SPECS: tuple[tuple[str, str, str], ...] = (
    ("title", "Title", "mb_title"),
    ("track_number", "Track #", "mb_track_number"),
    ("disc_number", "Disc #", "mb_disc_number"),
    ("mbid", "MusicBrainz Recording ID", "mb_recording_mbid"),
    # The three per-track entity ids below follow the CHOSEN release. A lookup
    # that corrected only the recording id left the artist/track/work ids from
    # the previous release in place (the reported mixed-identity rows).
    ("musicbrainz_releasetrackid", "MusicBrainz Release Track ID", "release_track_mbid"),
    ("musicbrainz_artistid", "MusicBrainz Artist ID", "artist_mbid"),
    ("musicbrainz_workid", "MusicBrainz Work ID", "work_mbid"),
    ("isrc", "ISRC", "isrc"),
    ("writer", "Writer", "writer"),
    # ⭐ COMPOSER / LYRICIST were already stored, scanned and written to the
    # files (``payload_builder`` carries both, ``metadata_extractor`` fills
    # them, ``tag_file_service`` writes TCOM/Lyricist) — but the review never
    # proposed them, so a wrong credit could not be corrected from the album
    # page at all. MusicBrainz publishes both per recording from the work's
    # composer/lyricist relations (``musicbrainz_service`` sets
    # ``entry["composer"]`` / ``entry["lyricist"]``).
    #
    # ``_PEOPLE_FIELDS`` in ``reconciliation`` already compares these as SETS of
    # names, so "A, B" and "B, A" is not a change, and a correction written
    # here survives the next Navidrome import instead of being reverted.
    ("composer", "Composer", "composer"),
    ("lyricist", "Lyricist", "lyricist"),
    ("musicbrainz_genres", "Genres", "musicbrainz_genres"),
    # The TRACK artist — the album's own artist is proposed at album level
    # (``_ALBUM_FIELD_SPECS``), so a lookup must be able to show BOTH: the
    # performer on this recording and the credit across the release.
    #
    # Sourced from the enrichment entry (the recording's credit, falling back
    # to the release's joined credit — see ``_flatten_release``), NOT from the
    # album, so a compilation proposes each performer's own name.
    ("artist", "Track Artist", "artist"),
)

#: Track-level enrichment keys reported separately because they are not a
#: simple "current -> proposed" string swap.
_COVER_KEYS = ("is_cover", "original_cover_artist")

#: Local columns the proposal engine reads to compute "current" values.
_LOCAL_TRACKS_SQL = """
    SELECT *
    FROM tracks
    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
      AND LOWER(COALESCE(album, '')) = LOWER(:album)
    ORDER BY COALESCE(disc_number, '1'), COALESCE(track_number, '999')
"""

#: The same read, restricted to ONE release group.
#:
#: ⭐⭐ A SPLIT ALBUM IS TWO RELEASES HOUSED UNDER ONE NAME.
#:
#: When a folder holds two editions of the same title (two release groups), the
#: album page renders ONE of them and warns that others exist. Every metadata
#: operation — lookup, compare, recommend — must then read only the rows the
#: page is showing. The unscoped query above reads BOTH halves, which is why
#: "current" values were taken from whichever half happened to sort first:
#:
#:   * the album-level panel showed the OTHER release's year/label/type, so a
#:     correct page looked wrong;
#:   * applying an update could write fields derived from the sibling release;
#:   * and the page's own "matches" verdict compared against the wrong half.
#:
#: The two halves are only meant to merge when the user presses "Merge … into
#: this release", which is a separate, explicit action
#: (``album_release_unify_service``). Until then the groups stay independent.
#:
#: ⚠️ Rows with a NULL/empty group are INCLUDED when scoping to a group: a
#: never-linked track still belongs to the folder being edited, and excluding it
#: would make it invisible to every repair.
_LOCAL_TRACKS_SCOPED_SQL = """
    SELECT *
    FROM tracks
    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
      AND LOWER(COALESCE(album, '')) = LOWER(:album)
      AND (
        LOWER(COALESCE(musicbrainz_releasegroupid, '')) = LOWER(:release_group)
        OR COALESCE(musicbrainz_releasegroupid, '') = ''
      )
    ORDER BY COALESCE(disc_number, '1'), COALESCE(track_number, '999')
"""


def _as_text(value: Any) -> str:
    """Normalise any scalar to a trimmed string (``None`` -> ``""``)."""
    if value is None:
        return ""
    return str(value).strip()


def _disc_count(metadata: dict[str, Any]) -> int:
    """Number of media in the release, or 0 when MusicBrainz did not say."""
    raw = metadata.get("disc_count")
    if raw in (None, "", 0):
        raw = metadata.get("disctotal")
    if raw in (None, ""):
        return 0
    try:
        return int(str(raw).split("/")[0].strip())
    except (TypeError, ValueError):
        return 0


def _norm(value: Any) -> str:
    """Comparison key — case-, whitespace- AND typography-insensitive.

    ⚠️ THE TYPOGRAPHY FOLD IS LOAD-BEARING. Without it a straight apostrophe and
    a curly one are different keys, so MusicBrainz offering

        Baby, It's Cold Outside      (library, U+0027)
        Baby, It’s Cold Outside      (MusicBrainz, U+2019)

    reads as a title the user must approve. The reported symptom was exactly
    that: singles such as Catatonia's "Baby, It's Cold Outside" and
    "You've Got a Lot to Answer For", Carpathian's "End of the 1980's" and
    "Drop It Like It's Hot" were all deferred for manual approval purely because
    of the quote character.

    These are {"not a change"} — the same string in two typographic styles.
    Deferring them buries the real proposals in noise and teaches the operator to
    approve without reading.

    ``normalize_unicode_punctuation`` is deliberately CONSERVATIVE: it maps
    smart quotes, primes, typographic dashes and NBSP onto their ASCII
    equivalents. It deletes nothing, so a genuine difference is unaffected —
    ``"AC/DC"`` and ``"ACDC"`` still differ, as do two different titles.

    ⚠️ Track titles ALSO go through ``titles_match_for_review`` (which removes
    performance markers). This key does not, and must not: it is used for
    non-title fields too (album artist, release names, genre names), where
    stripping brackets or punctuation would hide real differences.
    """
    return " ".join(normalize_unicode_punctuation(_as_text(value)).casefold().split())


def _genre_value(value: Any) -> Any:
    """Give the shared parser something it can read, for ANY genre encoding.

    ``musicbrainz_genres`` is JSONB, so the driver hands back a Python
    ``list`` — and stringifying a list is a REPR (``['Rock', 'Metal']``),
    which is NOT JSON. The tolerant parser then rejects it, falls back to
    comma-splitting, and yields the names ``['Rock'`` and ``'Metal']``: the
    same genres spelled differently, so the review proposed changing a value
    into itself — the reported *"it's matching with the same information"*.

    A list is already the structure the parser wants (names, or tags as
    dicts), so it is passed straight through; a string that looks like a
    list is read as the list it is.
    """
    if isinstance(value, (list, tuple, set)):
        return list(value)
    text = _as_text(value)
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            parsed = None
        if isinstance(parsed, (list, tuple)):
            return list(parsed)
    return text


def _genre_list(value: Any) -> list[str]:
    """Genre names from any encoding, in source order, without decoration."""
    from services.enrichment.genre_tag_aggregator import parse_json_tags

    names: list[str] = []
    seen: set[str] = set()
    for tag in parse_json_tags(_genre_value(value)) or []:
        name = _as_text(tag.get("name"))
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    return names


def _genres_text(value: Any) -> str:
    """The same names as one comma-joined string — what the review DISPLAYS.

    Both sides of the comparison go through this, so the bar shows two
    spellings a human can line up instead of a Python repr on one side.
    """
    return ", ".join(_genre_list(value))


def _genre_names(value: Any) -> set[str]:
    """Parse a genre value into a case/whitespace-insensitive name set.

    ``tracks.genres`` is TEXT (comma-joined) while ``musicbrainz_genres`` is
    JSONB, so both are run through the shared tolerant parser instead of being
    compared as raw strings — otherwise the same genres in different encodings
    would read as a change.
    """
    return {_norm(name) for name in _genre_list(value)}


#: Fields holding a multi-name CREDIT. Compared as sets, because the same people
#: in a different order — or joined with a different delimiter — is not a change.
#: This mirrors ``services.scanning.reconciliation._PEOPLE_FIELDS``, which is how
#: the Navidrome import judges the same columns: without it the review would
#: propose a reordered credit forever while the import considered it equal.
_CREDIT_FIELDS: frozenset[str] = frozenset({"writer", "composer", "lyricist"})


def _credit_sets_equal(current: Any, proposed: Any) -> bool:
    """True when two credit strings name the SAME people, in any order/form."""
    def names(value: Any) -> set[str]:
        text = _as_text(value)
        return {
            part.strip().casefold()
            for part in re.split(r"[,;/&]|\s+feat\.?\s+|\s+ft\.?\s+", text)
            if part.strip()
        }

    left, right = names(current), names(proposed)
    if not left and not right:
        return True
    return left == right


def _album_genre_sets_equal(current: Any, proposed: Any) -> bool:
    """True when the STORED album genres are all still offered by MusicBrainz.

    ⭐ A SUBSET TEST, NOT SET EQUALITY — this is what stops "Genres" being
    proposed after every save.

    Reported: *"Whenever looking up an album on the album page, genres is always
    picked up as new. … If the top 3 are only saved, then it doesn't need to
    compare all genres, only the ones that are used."*

    ``current`` for this field is ``tracks.genres``: the FINAL genres the scanner
    chose, capped at ``get_genre_track_limit()``. The proposed side is the raw
    union of every release-group, release and recording tag — measured on
    Untouchables, 3 stored against 14 offered. Under set equality those can
    never agree, so the bar appeared on every lookup and NO save could clear it:
    the spare 11 were never going to be written.

    Trimming the proposed side to N is NOT the fix either — the union is
    ordered group-first, so "first 3" picks ``Alternative Rock`` over the
    ``Industrial Metal`` the scan actually kept. The question that has an answer
    is whether the album still supports what is STORED: if every stored genre is
    still offered, nothing the save can write has changed.

    A genre that has genuinely left the release still reports, because it is no
    longer in the proposed set. Extra offered genres are not a change — they are
    the ones the scan deliberately did not take.
    """
    stored = _genre_names(current)
    offered = _genre_names(proposed)
    if not stored:
        return not offered
    return stored <= offered


def _genre_sets_equal(current: Any, proposed: Any) -> bool:
    """True when both sides list the SAME genres, regardless of order.

    Order is not meaningful for genres, so "Rock, Metal" and "Metal, Rock" must
    not raise a bar. A genuine difference (an extra or missing genre) still
    differs.
    """
    left = _genre_names(current)
    right = _genre_names(proposed)
    if not left and not right:
        return True
    return left == right


def _cover_verdict(mb_track: dict[str, Any], current: str, proposed: str) -> str:
    """Cover verdict for a title change, from the WORK RELATIONSHIP.

    ⚠️ ``mb_track["is_cover"]`` now comes ONLY from MusicBrainz's ``cover``
    attribute on the recording's performance relation (see
    ``musicbrainz_service._flatten_release``). It used to be derived by
    comparing the performing artist with the WORK's artist-credit — but a
    work's credit names the COMPOSER, not the original performer, so a band
    performing a song it did not write read as a cover of its songwriter (every
    track of Flaw's own "Vol IV" became "(Janet Gardner Cover)"). That
    comparison now only produces ``work_artist`` / ``work_artist_is_performer``
    for the explanation below.

    Returned on the title change because that is the bar a cover claim shows up
    on: a local "(Cover Version)" against MusicBrainz's bare title is exactly
    the difference a user has to adjudicate, and the work relationship is what
    says whether the claim is real.
    """
    if mb_track.get("is_cover"):
        original = _as_text(mb_track.get("original_cover_artist"))
        return f"cover of {original} (work relationship)" if original else "cover (work relationship)"
    if not _as_text(mb_track.get("work_mbid")):
        # No work relationship → nothing to base a verdict on.
        return ""
    if not _as_text(mb_track.get("work_artist")):
        # A work with NO artist-credit means the comparison never ran.
        return ""
    if mb_track.get("work_artist_is_performer"):
        # The work is credited to the performer themselves: positive evidence
        # that they wrote it, so a local "(Cover Version)" marker is unsupported.
        if has_cover_marker(current) or has_cover_marker(proposed):
            return "not a cover (work relationship)"
        return ""
    # The work is credited to someone ELSE — that is the song's WRITER, which
    # says nothing either way about whether this performance is a cover. The
    # old code returned "not a cover" here only because a differing credit used
    # to set ``is_cover``; now it must stay silent rather than infer.
    return ""


def _load_local_tracks(
    artist: str,
    album: str,
    release_group_mbid: str = "",
) -> list[dict[str, Any]]:
    """Read the album's local tracks (the only DB access in this module).

    ⚠️ ``release_group_mbid`` SCOPES THE READ TO THE PAGE'S RELEASE.

    Without it a split album (two release groups under one artist+album) hands
    the proposal engine BOTH halves, so every "current" value — and therefore
    every proposed change — can be derived from the sibling release the page is
    not showing. See ``_LOCAL_TRACKS_SCOPED_SQL``.

    An empty ``release_group_mbid`` keeps the old unscoped behaviour, which is
    correct for a normal album and for callers that have no page context.
    """
    group = str(release_group_mbid or "").strip()
    try:
        with db_session() as session:
            if group:
                rows = session.execute(
                    text(_LOCAL_TRACKS_SCOPED_SQL),
                    {"artist": artist, "album": album, "release_group": group},
                ).fetchall()
            else:
                rows = session.execute(
                    text(_LOCAL_TRACKS_SQL), {"artist": artist, "album": album}
                ).fetchall()
    except Exception as exc:
        logger.warning(
            "Metadata proposal: local track read failed",
            artist=artist, album=album,
            release_group_mbid=group, error=str(exc),
        )
        return []
    return [dict(row._mapping) for row in rows or []]


def _ignored_fields(row: dict[str, Any]) -> set[str]:
    """Fields permanently ignored for this track (``mb_ignored_fields``)."""
    import json

    raw = row.get("mb_ignored_fields")
    if not raw:
        return set()
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {str(item) for item in parsed}


def _album_genres(metadata: dict[str, Any]) -> str:
    """Album genres: release-GROUP genres, then the RELEASE's own genres,
    then the union of the release's recording genres (fallback).

    Reported: "the album genres should be pulled from the release group and
    the specific release" — only the recordings were unioned before, so an
    album whose recordings carry no genres proposed nothing even when the
    release group is fully tagged (metal, symphonic metal …). Deduplicates
    case-insensitively, keeping first-seen order.

    ⚠️ The recording union is PER-TRACK evidence, so it is filtered through
    ``strip_track_affiliation_tags``: MusicBrainz tags a cover recording with
    the "cover" genre, and that is a fact about THAT recording. Carried into
    the album-level list it becomes an album genre, and the album save then
    writes it to every track — the reported "albums are still assigning the
    cover genre to non cover tracks".

    ⚠️ The values are parsed as LISTS, not split on commas. ``musicbrainz_genres``
    arrives as ``["Rock", "Pop"]``; ``str(raw).split(",")`` turned that into the
    literal text ``"['Rock', 'Pop']"``, which was then offered as a genre name.
    """
    seen: list[str] = []
    seen_keys: set[str] = set()

    def _add(raw: Any, *, strip_affiliations: bool = False) -> None:
        names = _genre_list(raw)
        if strip_affiliations:
            names = strip_track_affiliation_tags(names)
        for genre in names:
            key = genre.casefold()
            if genre and key not in seen_keys:
                seen_keys.add(key)
                seen.append(genre)

    _add(metadata.get("release_group_genres"))
    _add(metadata.get("release_genres"))
    for track in metadata.get("tracks") or []:
        _add(track.get("musicbrainz_genres"), strip_affiliations=True)
    return ", ".join(seen)


def _first_present(rows: list[dict[str, Any]], keys: Any) -> str:
    """First non-empty value for ``keys`` across ``rows``.

    Row-major, then the field's own key order — the algorithm the album page's
    ``first_value`` uses, so the review and the form cannot disagree about what
    the album currently holds.

    ⚠️ It used to read ``rows[0]`` ONLY. Album-level values are *meant* to be
    duplicated onto every track row, but they routinely are not — a row
    imported later, a partial re-tag, a field the scan filled on some rows and
    not others — so Lookup MBID reported "(empty)" for a field the album page
    was visibly showing, and then proposed a value the album already had.
    Reported as *"some seem to be seen as empty even when there is information
    in them"*.
    """
    for row in rows:
        for key in keys:
            value = _as_text(row.get(key))
            if value:
                return value
    return ""


def _proposed_album_title(metadata: dict[str, Any]) -> str:
    """The release-group identity title, including its MB disambiguation.

    Self-titled releases share a release-group TITLE ("Weezer") and are only
    distinguished by their MusicBrainz release-group disambiguation ("Gold
    Album", "Blue Album"). Storing the bare title puts every one of them in
    the same artist+album bucket, so a lookup must propose the combined
    identity ("Weezer (Gold Album)") — which is also what the artist/release
    listings display.
    """
    group_title = _as_text(metadata.get("release_group_title"))
    if group_title:
        return album_display_title(
            group_title,
            metadata.get("release_group_disambiguation"),
            artist=metadata.get("artist") or metadata.get("album_artist") or "",
        )
    return _as_text(metadata.get("release_title"))


def _album_level_proposals(
    local_tracks: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build the album-level "current -> proposed" list.

    "Current" is read with :func:`_first_present` — the first non-empty value
    across the album's rows, not just the first row.
    """
    if not local_tracks:
        return []

    def _current(*keys: str) -> str:
        return _first_present(local_tracks, keys)

    # ``album_title`` is the release-GROUP name (the album's main identity) and
    # the release-group key is authoritative; fall back to the release title
    # only when MusicBrainz exposes no group name.
    resolved: dict[str, str] = {}
    for form_field, _label, mb_key in _ALBUM_FIELD_SPECS:
        resolved[form_field] = _as_text(metadata.get(mb_key))
    resolved["album_title"] = _proposed_album_title(metadata)

    resolved["album_genres"] = _album_genres(metadata)

    # "Current" values, read across EVERY row.  A couple of the form fields do
    # not map 1:1 onto a column name, so each keeps its own key order.
    current: dict[str, str] = {
        "album_title": _current("album"),
        "album_artist": _current("album_artist", "artist"),
        "album_release_title": _current("release_title", "albumversion"),
        "album_release_group_disambiguation": _current(
            "release_group_disambiguation"
        ),
        "album_originalyear": _current("year", "originalyear"),
        "release_year": _current("release_year"),
        "album_type": _current(
            "spotify_album_type", "musicbrainz_albumtype", "releasetype"
        ),
        "album_mbid": _current("musicbrainz_album_mbid", "musicbrainz_albumid"),
        "album_release_group_mbid": _current("musicbrainz_releasegroupid"),
        "artist_mbid": _current("musicbrainz_artistid"),
        "album_recordlabel": _current("recordlabel"),
        "album_catalognumber": _current("catalognumber"),
        "album_barcode": _current("barcode"),
        "album_releasedate": _current("releasedate"),
        "album_media": _current("media"),
        "album_disctotal": _current("disctotal"),
        "album_tracktotal": _current("tracktotal"),
        "album_releasecountry": _current("releasecountry"),
        "album_releasestatus": _current("releasestatus", "musicbrainz_albumstatus"),
        "album_originaldate": _current("originaldate"),
        "album_script": _current("script"),
        "album_asin": _current("asin"),
        "album_language": _current("language"),
        "album_discsubtitle": _current("discsubtitle"),
        # ⚠️ The album page's "Artist ID" box is the RELEASE's album artist.
        # Reading ``musicbrainz_artistid`` proposed the value from a random
        # track row, which is how an album save fanned the album-artist id onto
        # every track (the Vitro/Various Artists corruption).
        "artist_mbid": _current(
            "musicbrainz_albumartistid", "musicbrainz_artistid"
        ),
        "album_genres": _current("genres"),
    }

    proposals: list[dict[str, Any]] = []
    # ⭐ The field list must be DE-DUPLICATED.
    #
    # ``album_genres`` has no entry in ``_ALBUM_FIELD_SPECS`` — its value is
    # built by ``_album_genres`` and assigned into ``resolved`` above — so
    # ``list(resolved)`` ALREADY contains it. The old
    # ``list(resolved) + (["album_genres"] if "album_genres" in resolved else [])``
    # appended it a SECOND time, so the loop ran the album-genres branch
    # twice and produced TWO identical "Genres" proposals.
    #
    # The review banner then rendered the same "Genres -> ..." row twice: the
    # reported "it lists the Genres twice" after choosing a new release group
    # or using Lookup MBID — both of which regenerate the proposal. (It only
    # showed when a proposal was actually generated, i.e. when the MusicBrainz
    # genres differed from the stored ones, which is exactly what those two
    # actions cause.)
    _field_order: list[str] = list(resolved)
    if "album_genres" not in _field_order:
        _field_order.append("album_genres")
    for form_field in _field_order:
        proposed = _as_text(resolved.get(form_field))
        current_value = current.get(form_field, "")
        if not proposed:
            if (
                form_field == "album_release_group_disambiguation"
                and "release_group_disambiguation" in metadata
                and _as_text(current_value)
            ):
                proposals.append({
                    "field": form_field,
                    "label": "Album Subtitle",
                    "current": current_value,
                    "proposed": "",
                    "clear": True,
                })
            continue
        if _norm(proposed) == _norm(current_value):
            continue
        # Album genres are the same unordered set question as track genres —
        # "Rock, Metal" vs "Metal, Rock" is not a change (see
        # ``_genre_sets_equal``). The track-level spec covers this via the
        # generic loop; album genres bypass that loop, so it is applied here too.
        #
        # ⭐ ALBUM genres use the SUBSET rule, not set equality: the proposed
        # side is an untrimmed union of every provider list while the stored side
        # is the scanner's capped choice, so equality would re-propose on every
        # lookup and no save could ever clear it. See
        # ``_album_genre_sets_equal``.
        if form_field == "album_genres" and _album_genre_sets_equal(
            current.get(form_field), proposed
        ):
            continue
        label = next(
            (lbl for fid, lbl, _key in _ALBUM_FIELD_SPECS if fid == form_field),
            "Genres" if form_field == "album_genres" else form_field,
        )
        proposals.append({
            "field": form_field,
            "label": label,
            "current": current.get(form_field, ""),
            "proposed": proposed,
        })

    return proposals


def _duration_checks(comparison: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report tracks whose LENGTH does not match MusicBrainz.

    INFORMATIONAL ONLY — deliberately not routed through ``_TRACK_FIELD_SPECS``
    or ``changes``. A file's duration is intrinsic to the audio, so an import
    cannot "write" it; putting it in ``changes`` would render an "Included"
    toggle that silently discards the value on save, because ``duration`` is not
    in ``routes/ui_routes.py``'s ``_STAGED_WRITABLE`` whitelist.

    It still belongs in the review: a length mismatch is the clearest evidence
    the file is a DIFFERENT VERSION of the recording (a radio edit, a live take,
    an extended mix) rather than a tagging problem. Silence here would let a
    wrong file be "corrected" into a confident-looking wrong album.

    Reads the server-normalised fields rather than recomputing, so the review
    and the Compare button can never disagree about whether a track differs.
    """
    checks: list[dict[str, Any]] = []
    for entry in comparison:
        if not entry.get("matched") or not entry.get("library_track_id"):
            continue
        diff = entry.get("diff_fields") or []
        if "duration" not in diff:
            continue
        checks.append({
            "track_id": _as_text(entry.get("library_track_id")),
            "title": _as_text(entry.get("library_title")),
            "track_number": _as_text(entry.get("library_track_number")),
            "library_duration": _as_text(entry.get("library_duration_display")),
            "mb_duration": _as_text(entry.get("mb_duration_display")),
            # Everything a queue row needs to ask Soulseek for the CORRECT
            # version: the recording's MBID (identity), the disc, and the raw
            # duration in milliseconds — "3:53" is a display string the queue
            # cannot store.
            "disc_number": _as_text(entry.get("mb_disc_number")),
            "recording_mbid": _as_text(entry.get("mb_recording_mbid")),
            "duration": _as_text(entry.get("mb_duration") or entry.get("duration")),
            # WHO to search for.  The row is a matched library track, so its
            # own credit is the performer; the MusicBrainz recording credit is
            # the fallback for a row whose artist was never stored.  The album
            # artist is NEVER used: on a compilation it is "Various Artists",
            # which matches nothing — and a title-only query binds a
            # wrong-artist hit (the lesson recorded in
            # tests/test_compilation_track_artist.py).
            "artist": _as_text(
                entry.get("library_artist") or entry.get("mb_artist")
            ),
        })
    return checks


def _track_proposals(
    local_tracks: list[dict[str, Any]],
    comparison: list[dict[str, Any]],
    metadata: dict[str, Any],
    *,
    include_disc_clear: bool = True,
) -> list[dict[str, Any]]:
    """Build per-track "current -> proposed" lists.

    Track matching comes from ``compare_musicbrainz_release`` (so the preview
    and the Compare button can never disagree); per-track enrichment comes from
    the release metadata, joined on the recording MBID.
    """
    by_id = {_as_text(row.get("id")): row for row in local_tracks}
    # A one-disc release carries no meaningful disc position: every track is
    # disc 1, and storing/displaying "1" makes Navidrome split or mislabel the
    # album. The manual review proposes the CLEAR and the save path enforces it.
    #
    # ⚠️ The SCAN's "offer whatever I could not apply" pass disables this
    # (``include_disc_clear=False``): otherwise every single-disc album gains a
    # "Disc #: 1 → empty" pending recommendation on every scan, and the whole
    # library shows "needs review". The scan applies the clear through the
    # import payload instead (see payload_builder).
    # ⚠️ THE `include_disc_clear` FLAG MUST NOT FLIP THE PROPOSAL.
    #
    # ``single_disc`` used to be ``include_disc_clear AND _disc_count == 1``, so
    # turning the flag OFF (what the scan does) did not merely suppress the
    # clear — it fell through to the raw MusicBrainz value. On a one-disc
    # release that value is 1, so the SCAN path proposed
    #
    #     Disc #: empty -> 1        (reported, on every track of the album)
    #
    # while the IMPORT path (payload_builder) CLEARS disc_number when
    # disctotal == 1. Save wrote 1, the import cleared it, and the next scan
    # proposed it again — an endless "still needs saving" loop.
    #
    # The two questions are separate:
    #   * is this a one-disc release?  -> decided by MusicBrainz alone.
    #   * may we OFFER the "clear" edit? -> the caller's choice.
    # A one-disc release never has a meaningful disc position either way, so the
    # proposed value is "" in both cases; only whether it is OFFERED differs.
    is_single_disc_release = _disc_count(metadata) == 1
    single_disc = include_disc_clear and is_single_disc_release

    enrichment: dict[str, dict[str, Any]] = {}
    for mb_track in metadata.get("tracks") or []:
        rec = _as_text(mb_track.get("mb_recording_mbid") or mb_track.get("recording_mbid"))
        if rec:
            enrichment[rec] = mb_track

    # ⭐ WHICH MusicBrainz genre source the SCAN would write. ``track_stage``
    # uses the release GROUP on a single-artist release and the RECORDING on a
    # VA compilation. The review must compare against the same source, or a
    # completed scan is immediately re-proposed: the local column holds the
    # group list and the review offered the recording's single genre — the
    # reported spurious "Genres" edits after matching another release.
    from services.catalog.album_classification_service import (
        classify_compilation_category,
        joined_album_type_from_rows,
    )

    _album_artist = next(
        (
            str(row.get("album_artist") or "").strip()
            for row in local_tracks
            if str(row.get("album_artist") or "").strip()
        ),
        "",
    )
    _base_artist = _album_artist or next(
        (
            str(row.get("artist") or "").strip()
            for row in local_tracks
            if str(row.get("artist") or "").strip()
        ),
        "",
    )
    _album_name = next(
        (
            str(row.get("album") or "").strip()
            for row in local_tracks
            if str(row.get("album") or "").strip()
        ),
        "",
    )
    try:
        _is_va_album = (
            classify_compilation_category(
                artist=_base_artist,
                album=_album_name,
                tracks=local_tracks,
                album_artist=_album_artist or _base_artist,
                type_text=joined_album_type_from_rows(local_tracks),
            )
            == "va"
        )
    except Exception:
        _is_va_album = False
    _album_mb_genres = _as_text(
        metadata.get("release_group_genres")
        or metadata.get("release_genres")
        or ""
    )
    # Same release GROUP means the album-level genres cannot have changed. Keep
    # the source mirroring below as the primary rule, but this guard does not
    # depend on the release lookup having populated the embedded group's genres.
    _stored_group_mbid = next(
        (
            str(row.get("musicbrainz_releasegroupid") or "").strip()
            for row in local_tracks
            if str(row.get("musicbrainz_releasegroupid") or "").strip()
        ),
        "",
    )
    _new_group_mbid = _as_text(metadata.get("release_group_mbid"))
    _same_release_group = bool(
        _stored_group_mbid
        and _new_group_mbid
        and _stored_group_mbid.casefold() == _new_group_mbid.casefold()
    )

    proposals: list[dict[str, Any]] = []
    for entry in comparison:
        track_id = _as_text(entry.get("library_track_id"))
        if not track_id or not entry.get("matched"):
            continue
        local = by_id.get(track_id)
        if local is None:
            continue

        ignored = _ignored_fields(local)
        rec_mbid = _as_text(entry.get("mb_recording_mbid"))
        mb_track = enrichment.get(rec_mbid, {})

        changes: list[dict[str, Any]] = []
        # A confirmed cover's trailing "(X Cover)" is OUR annotation; the MB
        # title is the same song without it. Compare accordingly so the review
        # does not propose stripping it (a later cover scan owns that verdict).
        local_is_cover = bool(int(local.get("is_cover") or 0))

        # ``current`` for the MB-derived keys is the matched library value from
        # the comparison; the enrichment keys read the local row directly.
        #
        # ⚠️ GENRES COMPARE THE ``musicbrainz_genres`` COLUMN — NEVER ``genres``.
        #
        # Reported: *"The changes show Genres, but the Genres should only be
        # comparing and adjusting the MusicBrainz genres field, not the main
        # genres field."* The bar showed the track's own genres ("… heavy metal,
        # In Love, Other, rock opera") as the current side against
        # MusicBrainz's — a comparison the review cannot act on, because the
        # save path writes ``musicbrainz_genres`` only (``_STAGED_WRITABLE`` in
        # routes/ui_routes.py) and the track's own genres are an aggregate of
        # several sources, not something MusicBrainz is authoritative about.
        #
        # This is a deliberate REVERSAL of an earlier fix that switched the
        # current side to ``local["genres"]`` because a track whose own genres
        # differed from the release's was never reported. Both readings were
        # asked for at different times; the contract now is that the bar means
        # "your STORED MusicBrainz genres are stale", and the main genres are
        # neither shown nor involved.
        #
        # ``musicbrainz_genres`` is JSONB while the freshly fetched value is a
        # plain string, so both sides go through the shared tolerant parser
        # rather than being compared as raw strings.
        current_map: dict[str, str] = {
            "title": _as_text(local.get("title")),
            "track_number": _as_text(local.get("track_number")),
            # NOT ``or "1"``: a missing disc number is already correct on a
            # single-disc album; masking it as "1" hid the clear.
            "disc_number": _as_text(local.get("disc_number")),
            "mbid": _as_text(local.get("mbid")),
            # A name LIST, exactly like genres: the column is TEXT but holds a
            # JSON array (``["A", "B"]``) while MusicBrainz hands back a comma
            # string. Rendered rather than stringified so the review puts the
            # same spelling on both sides — the reported writer bar showed a
            # raw JSON array opposite a comma string.
            "writer": _genres_text(local.get("writer")),
            # The same treatment as ``writer``: the column is TEXT but a
            # multi-name credit, so it is rendered through the tolerant parser
            # rather than stringified — a raw Python repr on one side and a
            # comma string on the other is what made ``writer`` re-propose.
            "composer": _genres_text(local.get("composer")),
            "lyricist": _genres_text(local.get("lyricist")),
            # Rendered, not merely stringified: a JSONB list rendered with
            # ``str()`` is a Python repr, which is what the review was showing
            # (and mis-comparing) for every genre row.
            "musicbrainz_genres": _genres_text(local.get("musicbrainz_genres")),
            "artist": _as_text(local.get("artist")),
            "musicbrainz_releasetrackid": _as_text(
                local.get("musicbrainz_releasetrackid")
            ),
            "musicbrainz_artistid": _as_text(local.get("musicbrainz_artistid")),
            "musicbrainz_workid": _as_text(
                local.get("musicbrainz_workid") or local.get("work_mbid")
            ),
            "isrc": _as_text(local.get("isrc")),
        }
        proposed_map: dict[str, str] = {
            "title": _as_text(entry.get("mb_title")),
            "track_number": _as_text(entry.get("mb_track_number")),
            # A one-disc release has no meaningful position REGARDLESS of the
            # flag: proposing "1" here is what made the scan re-offer
            # "Disc #: empty -> 1" forever, and the import path clears it.
            "disc_number": (
                "" if is_single_disc_release else _as_text(entry.get("mb_disc_number"))
            ),
            "mbid": rec_mbid,
            "writer": _genres_text(mb_track.get("writer")),
            # Both come off the SAME enrichment entry as ``writer`` (the
            # recording's work relations), and both are multi-name credits, so
            # they are rendered the same way.
            "composer": _genres_text(mb_track.get("composer")),
            "lyricist": _genres_text(mb_track.get("lyricist")),
            # Mirror the SCAN's source: release-GROUP genres for a single-artist
            # release, the RECORDING's genres for a VA compilation. Comparing
            # the group list the scan stored against the recording's single
            # genre proposed the same edit after every completed scan.
            "musicbrainz_genres": _genres_text(
                (mb_track.get("musicbrainz_genres") or "")
                if _is_va_album
                else (_album_mb_genres or mb_track.get("musicbrainz_genres") or "")
            ),
            "artist": _as_text(mb_track.get("artist")),
            "musicbrainz_releasetrackid": _as_text(
                entry.get("release_track_mbid")
                or mb_track.get("release_track_mbid")
            ),
            "musicbrainz_artistid": _as_text(mb_track.get("artist_mbid")),
            "musicbrainz_workid": _as_text(mb_track.get("work_mbid")),
            "isrc": _as_text(mb_track.get("isrc")),
        }

        for field, label, _key in _TRACK_FIELD_SPECS:
            if field in ignored:
                continue
            # Single-disc release: an EXISTING disc number is a leftover, not a
            # position. Propose the clear even though the proposal is empty —
            # the generic ``if not proposed`` guard below would otherwise hide
            # exactly the edit the user asked for.
            if field == "disc_number" and single_disc:
                current_disc = current_map.get("disc_number", "")
                if current_disc and current_disc != "0":
                    changes.append({
                        "field": "disc_number",
                        "label": label,
                        "current": current_disc,
                        "proposed": "",
                        "clear": True,
                    })
                continue
            proposed = proposed_map.get(field, "")
            if not proposed:
                continue
            # Matching another RELEASE in the same GROUP cannot change a
            # single-artist album's genres. On a VA compilation the field is the
            # recording's own genre, so the guard does not apply there.
            if (
                field == "musicbrainz_genres"
                and not _is_va_album
                and _same_release_group
            ):
                continue
            # A track artist equal to the RELEASE's album credit is either the
            # flatten's fallback (a recording had no credit of its own, so it
            # fell back to the release credit) or nothing to change. Proposing
            # that is how "Various Artists" got stamped onto every track of a
            # compilation — see tests/test_va_track_artist_preserved.py.
            #
            # Compare against the RELEASE metadata, not the stored album_artist:
            # when the stored album artist itself is wrong (e.g. it still carries
            # a featured credit), comparing against it hid the genuine track
            # artist and only offered it after the album artist was saved.
            if field == "artist":
                _release_credit_name = _norm(_as_text(metadata.get("artist")))
                if not _release_credit_name:
                    _release_credit_name = _norm(_as_text(local.get("album_artist")))
                if _release_credit_name and _norm(proposed) == _release_credit_name:
                    continue
            current = current_map.get(field, "")
            # A CREDIT is a set of people, not a string: "Korn, Brian Welch" and
            # "Brian Welch, Korn" are the same credit, and Navidrome joins them
            # with "; " where the file tag uses ", ". Comparing raw text
            # proposed a reorder forever — and the IMPORT already judges these
            # fields as sets (``reconciliation._PEOPLE_FIELDS``), so the review
            # disagreed with the code that consumes it.
            if field in _CREDIT_FIELDS:
                if _credit_sets_equal(current, proposed):
                    continue
                changes.append({
                    "field": field,
                    "label": next(
                        (lbl for fid, lbl, _k in _TRACK_FIELD_SPECS if fid == field),
                        field,
                    ),
                    "current": current,
                    "proposed": proposed,
                })
                continue
            if _norm(proposed) == _norm(current):
                continue
            # Track/disc numbers are compared numerically-ish: "01" and "1"
            # are the same position and must not raise a bar.
            if field in {"track_number", "disc_number"}:
                try:
                    if int(float(current or 0)) == int(float(proposed)):
                        continue
                except (TypeError, ValueError):
                    pass
            # ⚠️ A track NUMBER is only evidence about the SAME track, so the
            # name must confirm it here too.  This builder deliberately does
            # NOT read ``diff_fields`` (it joins ``local`` against the
            # comparison entry directly), so gating the matcher alone would
            # leave the scan-time review proposing a renumber the Compare
            # button no longer shows — the two surfaces disagreeing is exactly
            # what the docstring above promises cannot happen.
            #
            # Reported: "Sometimes it's falsely changing track numbers when
            # the track name is different."
            #
            # ⚠️ ``current``/``proposed`` here are THIS FIELD's values ("3"
            # and "7"), so the confirmation must read the title keys — passing
            # them compares two track numbers and suppresses every renumber,
            # confirmed ones included.
            if field == "track_number" and not titles_match_for_review(
                current_map.get("title"),
                proposed_map.get("title"),
                local_is_cover=local_is_cover,
            ):
                continue
            # A title differing ONLY by a PERFORMANCE marker is not a change:
            # "(Live)" / "(Acoustic)" / "(Remix)" describe a variant the model
            # already stores in dedicated columns, so the only outcome of
            # reporting one would be overwriting the marker.
            #
            # A COVER marker is deliberately NOT suppressed: "(Cover Version)"
            # claims who performed the recording, and only the work
            # relationship fetched with this lookup can confirm it — so the
            # difference surfaces (with that verdict attached) and can be
            # skipped when the claim is false.  Shared with the Compare button
            # through ``titles_match_for_review`` so the two can never disagree.
            if field == "title":
                if titles_match_for_review(
                    current, proposed, local_is_cover=local_is_cover
                ):
                    continue
                # MusicBrainz live recordings often omit "(Live)" from their
                # title. Never let a metadata lookup erase a local performance
                # marker — keep it on the proposed title that gets written.
                proposed = preserve_title_performance_markers(
                    current, proposed, preserve_cover=local_is_cover
                )
                if not proposed or _norm(proposed) == _norm(current):
                    continue
            # Genres are an unordered SET: "Rock, Metal" and "Metal, Rock" are
            # the same genres and must not raise a bar. Subset differences still
            # differ, and the two columns use different encodings (TEXT vs
            # JSONB), so both sides go through the shared tolerant parser.
            if field == "musicbrainz_genres" and _genre_sets_equal(current, proposed):
                continue
            # ``writer`` has the same SHAPE — several names in one value, order
            # not meaningful — and the same encoding split (a JSON array in the
            # column, a comma string from MusicBrainz), so it shares the rule
            # rather than growing a second parser. Without it a plain string
            # compare reported a change for the identical writer list spelled
            # two ways: the reported *writer* bar. A name that genuinely
            # appears or disappears still differs — that is the bar doing its
            # job.
            if field == "writer" and _genre_sets_equal(current, proposed):
                continue
            change = {
                "field": field,
                "label": label,
                "current": current,
                "proposed": proposed,
            }
            if field == "title":
                # The work-relationship verdict rides on the bar so the user
                # can tell a genuine cover from a stray "(Cover Version)"
                # marker before deciding to apply or Ignore it.
                note = _cover_verdict(mb_track, current, proposed)
                if note:
                    change["note"] = note
            changes.append(change)

        # ── Cover verdict (a structured change, not a string swap) ──────────
        if "is_cover" not in ignored and mb_track.get("is_cover"):
            original_artist = _as_text(mb_track.get("original_cover_artist"))
            if not int(local.get("is_cover") or 0):
                changes.append({
                    "field": "is_cover",
                    "label": "Cover",
                    "current": "not a cover",
                    "proposed": (
                        f"cover of {original_artist}" if original_artist else "cover"
                    ),
                    "value": 1,
                    "original_cover_artist": original_artist,
                })

        if changes:
            proposals.append({
                "track_id": track_id,
                "title": _as_text(local.get("title")),
                "track_number": _as_text(local.get("track_number")),
                # A pairing whose local title does not confirm the release
                # track (matched by position/fuzzy only) rides along flagged
                # so the review can mark it instead of presenting it as a
                # confirmed release update.
                "mismatch": bool(entry.get("mismatch")),
                "match_method": _as_text(entry.get("match_method")),
                "changes": changes,
            })

    return proposals


def album_level_values_from_release(
    artist: str,
    album: str,
    release_mbid: str,
    *,
    release_group_mbid: str = "",
) -> dict[str, str]:
    """Every album-level value a release HAS, whether or not it differs.

    ⚠️ ``propose_album_metadata`` answers a different question: it returns only
    the fields whose proposed value DIFFERS from what is stored, because it backs
    a review screen where unchanged rows are noise. A caller APPLYING a release
    to a selection needs the release's values themselves — a field that already
    matches still has to be written to rows that were on a different release.

    Keys are the same form-field ids as ``_ALBUM_FIELD_SPECS`` plus
    ``album_genres``, so both paths speak one vocabulary. Empty values are
    omitted: a release that says nothing about the label must not blank it.
    """
    from services.enrichment.musicbrainz_service import (
        fetch_musicbrainz_release_metadata,
    )

    try:
        metadata = fetch_musicbrainz_release_metadata(release_mbid) or {}
    except Exception as exc:
        logger.debug(
            "Album-level release metadata unavailable",
            release_mbid=release_mbid, error=str(exc),
        )
        return {}
    if not metadata:
        return {}

    out: dict[str, str] = {}
    for form_field, _label, mb_key in _ALBUM_FIELD_SPECS:
        value = _as_text(metadata.get(mb_key))
        if value:
            out[form_field] = value
    album_title = _proposed_album_title(metadata)
    if album_title:
        out["album_title"] = album_title
    genres = _album_genres(metadata)
    if genres:
        out["album_genres"] = genres
    return out


def propose_album_level_only(
    artist: str,
    album: str,
    release_mbid: str,
    *,
    release_group_mbid: str = "",
) -> list[dict[str, Any]]:
    """The album-level changes a release would make — WITHOUT a track comparison.

    ⭐⭐ WHY THIS EXISTS SEPARATELY FROM ``propose_album_metadata``.

    The scan's apply path used to reach the album-level write only when it had
    found a TRACK TITLE gap, because that was the only thing it checked. So an
    album whose titles already matched never wrote its Release Country, Album
    Type, label, catalog number, barcode or media — those sat blank until the
    user ran "Lookup MBID" and clicked Keep by hand:

        "The changing of this field is not being updated automatically during a
         scan and leaving it for manual intervention."

    Applying them needs only the release's own metadata plus the album's stored
    values, both of which are cheap. ``propose_album_metadata`` additionally runs
    ``compare_musicbrainz_release`` over every track pair, which is the expensive
    part and answers a question this caller is not asking. Calling it just to
    read ``album_changes`` would spend a full comparison per album per scan for
    nothing.

    Returns the same ``[{field, label, current, proposed}, ...]`` shape as
    ``propose_album_metadata()["album_changes"]``, built by the SAME
    ``_album_level_proposals`` — so the two can never disagree about what a
    difference is.

    ⚠️ IDENTITY COLUMNS ARE STILL EXCLUDED by the writer
    (``recheck_service.apply_clean_proposal``), not here: this reports what
    differs, and the caller's policy decides what may be written.
    """
    artist = _as_text(artist)
    album = _as_text(album)
    release_mbid = _as_text(release_mbid)
    if not artist or not album or not release_mbid:
        return []

    local_tracks = _load_local_tracks(artist, album, release_group_mbid)
    if not local_tracks:
        return []

    from services.enrichment.musicbrainz_service import (
        fetch_musicbrainz_release_metadata,
    )

    try:
        metadata = fetch_musicbrainz_release_metadata(release_mbid) or {}
    except Exception as exc:
        logger.debug(
            "Album-level proposal: release metadata unavailable",
            release_mbid=release_mbid, error=str(exc),
        )
        return []
    if not metadata:
        return []

    return _album_level_proposals(local_tracks, metadata)


def propose_album_metadata(
    artist: str,
    album: str,
    release_mbid: str,
    comparison_result: dict[str, Any] | None = None,
    *,
    include_disc_clear: bool = True,
    release_group_mbid: str = "",
) -> dict[str, Any]:
    """Return the metadata a MusicBrainz import WOULD write for this album.

    Writes nothing.  ``release_mbid`` may be a concrete release id or a
    release-group id — ``compare_musicbrainz_release`` resolves the concrete
    release inside the group.

    ``comparison_result`` lets a caller that has ALREADY run the comparison
    (the album page's Compare button) reuse it.  Without it every proposal costs
    a second ``compare_musicbrainz_release`` call for the same album — the
    release fetch is cached, but the comparison itself is not, and this module
    exists in part because MusicBrainz calls are rate-limited to 1 req/s.

    Returns::

        {
          "success": True,
          "release_mbid": "...", "release_group_mbid": "...", "release_title": "...",
          "album":     [{"field", "label", "current", "proposed"}, ...],
          "tracks":    [{"track_id", "title", "track_number",
                         "changes": [{"field", "label", "current", "proposed"}, ...]},
                        ...],
          "duration_checks": [{"track_id", "title", "track_number",
                              "library_duration", "mb_duration",
                              "disc_number", "recording_mbid", "duration"}, ...],
          "counts":    {"album_changes": n, "tracks_changed": m, "track_changes": k,
                        "duration_mismatches": d, "mismatched": v, "extra": e},
          "missing":   [{"mb_track_number", "mb_title", ...}, ...],
          "extra":     [{"library_track_id", "library_title", ...}, ...],
        }

    ``duration_checks`` is INFORMATIONAL: a length difference means the file is
    probably a different version of the recording, but a file's duration cannot
    be written by a metadata import, so those entries are reported rather than
    staged. See :func:`_duration_checks`.
    """
    artist = _as_text(artist)
    album = _as_text(album)
    release_mbid = _as_text(release_mbid)

    if not release_mbid:
        return {
            "success": False,
            "error": "release_mbid is required",
            "album_changes": [], "track_changes": [], "missing": [], "extra": [],
            "counts": {"album_changes": 0, "tracks_changed": 0, "track_changes": 0},
        }

    local_tracks = _load_local_tracks(artist, album, release_group_mbid)
    if not local_tracks:
        return {
            "success": False,
            "error": "No library tracks found for this album",
            "album_changes": [], "track_changes": [], "missing": [], "extra": [],
            "counts": {"album_changes": 0, "tracks_changed": 0, "track_changes": 0},
        }

    # Imported lazily: musicbrainz_service imports helpers that would create a
    # cycle if this module were imported from its top level.
    from services.enrichment.musicbrainz_service import (
        compare_musicbrainz_release,
        fetch_musicbrainz_release_metadata,
    )

    comparison_result = comparison_result or {}
    if not comparison_result:
        comparison_result = compare_musicbrainz_release(artist, album, release_mbid) or {}
    if not comparison_result.get("success"):
        return {
            "success": False,
            "error": _as_text(comparison_result.get("error")) or "MusicBrainz comparison failed",
            "album_changes": [], "track_changes": [], "missing": [], "extra": [],
            "counts": {"album_changes": 0, "tracks_changed": 0, "track_changes": 0},
        }

    comparison = comparison_result.get("comparison") or []
    resolved_release_id = _as_text(
        comparison_result.get("mb_release_mbid") or comparison_result.get("release_mbid")
    )

    metadata = fetch_musicbrainz_release_metadata(resolved_release_id) or {}

    album_changes = _album_level_proposals(local_tracks, metadata)
    track_changes = _track_proposals(
        local_tracks,
        comparison,
        metadata,
        include_disc_clear=include_disc_clear,
    )
    # Duration is reported SEPARATELY and never staged: a file's length is
    # intrinsic to the audio, so there is nothing a metadata import could write
    # for it. It is surfaced because a mismatch is the clearest sign the file is
    # a different version of the recording (a radio edit, a live take), which is
    # exactly what a metadata review should draw attention to.
    duration_checks = _duration_checks(comparison)

    # Does a save actually have something to write? Duration checks are
    # INFORMATIONAL (a length cannot be written), so they never count here. A
    # lookup on an album that already matches MusicBrainz must return "no
    # updates to apply" rather than an empty review the page still offers to
    # save.
    has_updates = bool(album_changes) or any(
        (entry.get("changes") or []) for entry in track_changes
    )

    return {
        "success": True,
        "artist": artist,
        "album": album,
        "release_mbid": resolved_release_id or release_mbid,
        "has_updates": has_updates,
        "release_group_mbid": _as_text(
            comparison_result.get("mb_release_group_mbid")
            or comparison_result.get("release_group_mbid")
        ),
        "release_title": _as_text(metadata.get("release_title")),
        "album_changes": album_changes,
        "track_changes": track_changes,
        "duration_checks": duration_checks,
        "missing": [
            {
                "mb_track_number": entry.get("mb_track_number"),
                "mb_disc_number": entry.get("mb_disc_number"),
                "mb_title": entry.get("mb_title"),
                "mb_recording_mbid": entry.get("mb_recording_mbid"),
                # ⚠️ The missing row's TRACK ARTIST. Without it the album page
                # fell back to the album artist (or blank) and queued the track
                # without its performer. The comparison already carries the
                # recording credit; the proposal used to drop it.
                "mb_artist": entry.get("mb_artist"),
                "track_artist": entry.get("mb_artist"),
                "mb_duration": entry.get("mb_duration"),
                "duration": entry.get("mb_duration"),
            }
            for entry in comparison
            if not entry.get("matched")
        ],
        # Library rows paired with a release track by position/fuzzy only —
        # their own name does not confirm the release title. Flagged for review.
        "mismatched": [
            {
                "library_track_id": _as_text(entry.get("library_track_id")),
                "library_title": _as_text(entry.get("library_title")),
                "library_track_number": entry.get("library_track_number"),
                "mb_title": _as_text(entry.get("mb_title")),
                "mb_track_number": entry.get("mb_track_number"),
                "mb_disc_number": entry.get("mb_disc_number"),
                "match_method": _as_text(entry.get("match_method")),
            }
            for entry in comparison
            if entry.get("mismatch")
        ],
        "extra": comparison_result.get("extra_tracks") or [],
        "counts": {
            "album_changes": len(album_changes),
            "tracks_changed": len(track_changes),
            "track_changes": sum(len(t["changes"]) for t in track_changes),
            "total_tracks": len(comparison),
            "duration_mismatches": len(duration_checks),
            "mismatched": sum(1 for entry in comparison if entry.get("mismatch")),
            # Library rows the comparison could not pair with any release
            # track (a bonus cut, a duplicate copy, a file from the wrong
            # folder). The review renders them as "Extra" — the count rides on
            # ``counts`` so the lookup banner can announce them.
            "extra": len(comparison_result.get("extra_tracks") or []),
        },
    }


def limit_proposal_to_fields(
    proposal: dict[str, Any], fields: set[str] | frozenset[str]
) -> dict[str, Any]:
    """A copy of *proposal* containing only track changes in *fields*.

    Used in APPLY mode: after the scan writes everything it can, only the
    fields that genuinely need review (an unconfident title rename) are stashed.
    Album-level changes and tracks left with no changes are dropped, and the
    counts/``has_updates`` are recomputed so a page cannot offer an empty
    review.
    """
    wanted = {str(field) for field in (fields or ())}
    track_changes: list[dict[str, Any]] = []
    for entry in proposal.get("track_changes") or []:
        changes = [
            change
            for change in (entry.get("changes") or [])
            if str(change.get("field") or "") in wanted
        ]
        if changes:
            kept = dict(entry)
            kept["changes"] = changes
            track_changes.append(kept)

    counts = dict(proposal.get("counts") or {})
    counts["tracks_changed"] = len(track_changes)
    counts["track_changes"] = sum(len(entry["changes"]) for entry in track_changes)

    result = dict(proposal)
    result["album_changes"] = []
    result["track_changes"] = track_changes
    result["counts"] = counts
    result["has_updates"] = bool(track_changes)
    return result


def album_duration_checks(
    artist: str,
    album: str,
    release_mbid: str = "",
) -> dict[str, Any]:
    """Length mismatches for an album — a FINDING, read fresh every time.

    WHY THIS IS NOT PART OF ``propose_album_metadata``'s LIFECYCLE
    -------------------------------------------------------------
    The album page used to render "Length differs" only from a proposal: the
    "Lookup MBID" preview, or the recommendations a scan stashed. Both are
    consumed by Save Metadata, so saving erased the notice while the length
    itself was untouched — a metadata save cannot change a file's duration.
    Reported as *"it shows until the metadata is saved … I want it to stay
    until the issue is resolved"*.

    A length mismatch describes the AUDIO, not a staged edit, so it gets its
    own read path with no stash behind it: computed on every album page load,
    and it changes only when a fresh comparison says the lengths agree. There
    is deliberately no dismiss action — the mismatch is either there or not.

    ``release_mbid`` may be a concrete release id or a release-group id; when
    the caller passes nothing the album's own stored binding is used (release
    first, then release group). An album with no MusicBrainz binding has
    nothing to compare against and answers with an empty list.

    A FAILED comparison reports ``success: False`` rather than an empty list:
    MusicBrainz being unreachable is not evidence that the lengths now agree,
    and a caller must not clear notices it could not verify.
    """
    artist = _as_text(artist)
    album = _as_text(album)
    supplied = _as_text(release_mbid)

    def _empty(error: str = "", *, ok: bool = True) -> dict[str, Any]:
        return {
            "success": ok,
            "artist": artist,
            "album": album,
            "error": error,
            "duration_checks": [],
            "counts": {"duration_mismatches": 0},
        }

    if not artist or not album:
        return _empty("artist and album are required", ok=False)

    local_tracks = _load_local_tracks(artist, album)
    if not local_tracks:
        return _empty("No library tracks found for this album")

    if not supplied:
        for row in local_tracks:
            supplied = (
                _as_text(row.get("musicbrainz_album_mbid"))
                or _as_text(row.get("musicbrainz_albumid"))
                or _as_text(row.get("musicbrainz_releasegroupid"))
            )
            if supplied:
                break
    if not supplied:
        # Nothing bound to MusicBrainz: there is no reference length for the
        # file to disagree with, so there is nothing to report.
        return _empty()

    from services.enrichment.musicbrainz_service import compare_musicbrainz_release

    try:
        comparison_result = compare_musicbrainz_release(artist, album, supplied) or {}
    except Exception as exc:
        logger.warning(
            "Album duration check failed",
            artist=artist, album=album, error=str(exc),
        )
        return _empty(str(exc), ok=False)

    if not comparison_result.get("success"):
        return _empty(
            _as_text(comparison_result.get("error"))
            or "MusicBrainz comparison failed",
            ok=False,
        )

    checks = _duration_checks(comparison_result.get("comparison") or [])
    return {
        "success": True,
        "artist": artist,
        "album": album,
        "release_mbid": _as_text(
            comparison_result.get("mb_release_mbid")
            or comparison_result.get("release_mbid")
        ) or supplied,
        "error": "",
        "duration_checks": checks,
        "counts": {"duration_mismatches": len(checks)},
    }
