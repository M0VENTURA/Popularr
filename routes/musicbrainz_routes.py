"""MusicBrainz tag import/search/download routes."""

from __future__ import annotations

import asyncio
import re
import threading
from typing import Any

from quart import Blueprint, jsonify, request
from sqlalchemy import bindparam, text

from api_clients.musicbrainz_http import (
    MUSICBRAINZ_UUID_RE,
    MusicBrainzHttpClient,
    circuit_drop_count,
    escape_lucene_special_chars,
)
from db.engine import async_db_session, db_session
from helpers.config_helpers import get_config
from helpers.normalization_service import (
    album_name_key,
    normalize_artist,
    normalize_title_for_compare,
)
from services.downloads.download_pipeline_service import start_release_download
from services.downloads.download_processing_service import queue_add
import structlog

logger = structlog.get_logger(__name__)

mb_bp = Blueprint("musicbrainz", __name__, url_prefix="/api/musicbrainz")

_mb_client: MusicBrainzHttpClient | None = None
_client_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Release-result relevance
#
# The modal LISTS near-misses rather than rejecting them, so relevance is a
# GRADED score and not the strict boolean of
# ``normalization_service.album_names_match`` (which exists to decide whether a
# library album IS the requested one, where "matching a different album is worse
# than matching none").  Here the job is to ORDER candidates, so a near-miss
# must still be returned — just below the real answer.
# ---------------------------------------------------------------------------

#: Tier values, ordered so a better match always outranks a worse one:
#: exact > marker-insensitive > containment > fuzzy.
_RELEASE_TITLE_EXACT = 1.0
_RELEASE_TITLE_MARKER_EQUAL = 0.9
_RELEASE_TITLE_CONTAINS = 0.85
#: Ceiling for the fuzzy tier, kept strictly below CONTAINS so a containment
#: match can never be beaten by a high fuzzy ratio.
_RELEASE_TITLE_FUZZY_MAX = 0.8

#: Minimum relevance for the artist-only fallback to keep a candidate.  The
#: fallback deliberately filters, because that query returns the artist's whole
#: catalogue.
_ARTIST_FALLBACK_MIN_RELEVANCE = 0.45


def _is_word_aligned_containment(a: str, b: str) -> bool:
    """True when the shorter key appears in the longer as WHOLE WORDS.

    A raw ``in`` test is far too generous for titles: it made the single
    character "r" a "containment match" for "reviver", i.e. as relevant as
    "Reviver (Remixes)".  Padding with spaces requires the match to start and
    end on a word boundary, so "reviver" contains-is-in "reviver remixes" and
    "17" is in "17 greatest hits", while "r" is not in "reviver".
    """
    if not a or not b or a == b:
        return False
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return f" {short} " in f" {long} "


def release_title_relevance(album: str, title: str) -> float:
    """How well a candidate release title matches the album the user typed.

    Returns 0.0-1.0, higher is better:

    * ``1.0`` — the normalized album keys agree (``album_name_key`` folds case,
      whitespace and separator runs, and drops a trailing edition marker, so
      "Reviver" and "Reviver (Deluxe)" agree).
    * ``0.9`` — only the version-marker-insensitive keys agree
      (``normalize_title_for_compare``), i.e. the same name once "Live",
      "(Acoustic)", a cover annotation etc. is ignored.  "Reviver Live" lands
      here while plain "Reviver" stays at 1.0, so the plain release wins.
    * ``0.85`` — the shorter key appears in the longer as whole words.
    * otherwise a ``difflib`` ratio, scaled BELOW 0.85 so it can never outrank a
      containment match.

    Extracted as a helper on purpose: it is the single definition of "closest
    match" shared by the ranking and by the artist-only fallback's filter, so
    the two cannot disagree about what relevance means.
    """
    want_key = album_name_key(album)
    have_key = album_name_key(title)
    if not want_key or not have_key:
        return 0.0
    if want_key == have_key:
        return _RELEASE_TITLE_EXACT

    want_cmp = normalize_title_for_compare(album)
    have_cmp = normalize_title_for_compare(title)
    if not want_cmp or not have_cmp:
        return 0.0
    if want_cmp == have_cmp:
        return _RELEASE_TITLE_MARKER_EQUAL
    if _is_word_aligned_containment(want_cmp, have_cmp):
        return _RELEASE_TITLE_CONTAINS

    import difflib as _difflib

    ratio = _difflib.SequenceMatcher(None, want_cmp, have_cmp).ratio()
    return min(_RELEASE_TITLE_FUZZY_MAX, ratio * 0.75)


def _release_mb_score(release: dict[str, Any]) -> float:
    """MusicBrainz's own relevance score, or 0.0 when absent.

    Only the query endpoint returns one; locally cached rows and browsed
    results have none, so this must tolerate a missing/non-numeric value.
    """
    raw = release.get("score")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def release_result_sort_key(
    release: dict[str, Any],
    *,
    album: str,
    year: str,
) -> tuple[float, float, int, str]:
    """Ranking key for a search result. Higher sorts first.

    The album the user typed is the primary term — that is what makes "the
    closest match" land at the top.  MusicBrainz's own score then separates
    candidates of equal title relevance, a matching year breaks the next tie,
    and the newest release is the final tiebreak (the previous, and only,
    ordering rule).
    """
    date = str(release.get("first_release_date") or "")
    return (
        release_title_relevance(album, str(release.get("title") or "")),
        _release_mb_score(release),
        1 if year and date.startswith(year) else 0,
        date,
    )


def _quote_ident(identifier: str, bind: Any) -> str:
    """Safely quote a database identifier for a dynamic SQL clause."""
    try:
        dialect = getattr(bind, "dialect", None)
        return dialect.identifier_preparer.quote(str(identifier))
    except Exception:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(identifier)):
            return f'"{identifier}"'
        raise ValueError(f"Invalid identifier: {identifier!r}")


def _get_mb_client() -> MusicBrainzHttpClient:
    """Return the process-wide shared MusicBrainzHttpClient singleton."""
    global _mb_client
    if _mb_client is None:
        with _client_lock:
            if _mb_client is None:
                _mb_client = MusicBrainzHttpClient(enabled=True)
    return _mb_client


def _normalize_download_method(
    requested_method: str,
    *,
    default_method: str = "slskd",
    context: str = "download request",
) -> tuple[str | None, str | None]:
    """Resolve the effective download transport based on enabled integrations."""
    method = str(requested_method or default_method).strip().lower()
    if method == "soulseek":
        method = "slskd"

    if method != "slskd":
        return None, "Invalid method. Use 'slskd'"

    cfg = get_config() or {}
    slskd_enabled = bool((cfg.get("slskd") or {}).get("enabled", False))
    if not slskd_enabled:
        return None, "Soulseek (slskd) is not enabled"

    return method, None


def _frontend_status(db_status: Any) -> str:
    """Map musicbrainz_releases.status to frontend status vocabulary."""
    s = str(db_status or "").strip().lower()
    mapping = {
        "active": "queued",
        "finalizing": "downloading",
        "finalized": "completed",
        "completed": "completed",
        "cancelled": "cancelled",
        "removed": "cancelled",
        "error": "failed",
        "failed": "failed",
    }
    return mapping.get(s, s or "queued")


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/tags/track
# ---------------------------------------------------------------------------

@mb_bp.route("/tags/track", methods=["GET"])
def api_musicbrainz_tags_track() -> Any:
    """Get MusicBrainz tags for a single track."""
    artist = request.args.get("artist", "").strip()
    title = request.args.get("title", "").strip()
    if not artist or not title:
        return jsonify({"error": "artist and title required"}), 400
    try:
        client = _get_mb_client()
        recordings = client.search_recordings(
            f'artist:"{artist}" AND recording:"{title}"',
            limit=5,
        )
        return jsonify({"success": True, "recordings": recordings})
    except Exception as exc:
        logger.error("Failed to fetch track tags", error=str(exc))
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/tags/album
# ---------------------------------------------------------------------------

@mb_bp.route("/tags/album", methods=["GET"])
def api_musicbrainz_tags_album() -> Any:
    """Get MusicBrainz tags for all tracks in an album."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    if not (artist and album):
        return jsonify({"error": "artist and album required"}), 400
    try:
        with db_session() as session:
            result = session.execute(
                text("SELECT id, artist, title FROM tracks WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist AND album = :album"),
                {"artist": artist, "album": album},
            )
            rows = result.fetchall()
        return jsonify({"success": True, "tracks": [dict(r._mapping) for r in rows]})
    except Exception as exc:
        logger.error("Failed to fetch album tags", artist=artist, album=album, error=str(exc))
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/import/track
# ---------------------------------------------------------------------------

@mb_bp.route("/import/track", methods=["POST"])
def api_musicbrainz_import_track() -> Any:
    return jsonify({"success": True, "message": "Track import queued"}), 200


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/import/album
# ---------------------------------------------------------------------------

@mb_bp.route("/import/album", methods=["POST"])
def api_musicbrainz_import_album() -> Any:
    return jsonify({"success": True, "message": "Album import queued"}), 200


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/import/artist
# ---------------------------------------------------------------------------

@mb_bp.route("/import/artist", methods=["POST"])
def api_musicbrainz_import_artist() -> Any:
    return jsonify({"success": True, "message": "Artist import queued"}), 200


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/tag/update
# ---------------------------------------------------------------------------

@mb_bp.route("/tag/update", methods=["POST"])
async def api_musicbrainz_tag_update() -> Any:
    """Update a MusicBrainz tag in the database."""
    data = (await request.get_json()) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    title = data.get("title", "").strip()
    field_name = data.get("field", "").strip()
    field_value = data.get("value", "").strip()
    if not (artist and album and title and field_name):
        return jsonify({"error": "Missing required fields"}), 400
    try:
        _extra_parts: list[str] = []
        _params: dict[str, Any] = {
            "value": field_value, "artist": artist, "album": album, "title": title
        }
        if field_name == "genres":
            try:
                import json as _json
                from services.enrichment.genre_finalise import finalise_genres

                _final = finalise_genres(field_value, manual=True)
                _params["value"] = ", ".join(_final.get("genres") or [])
                _extra_parts = [
                    "genre_source = 'user_manual'",
                    "genre_source_groups = :genre_source_groups",
                ]
                _params["genre_source_groups"] = _json.dumps(
                    _final.get("genre_source_groups") or {}, ensure_ascii=False
                )
            except Exception:
                pass
        async with async_db_session() as session:
            _set_sql = (
                f"{_quote_ident(field_name, session.get_bind())} = :value"
                + (", " + ", ".join(_extra_parts) if _extra_parts else "")
            )
            result = await session.execute(
                text(
                    f"UPDATE tracks SET {_set_sql} WHERE "
                    "COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                    "AND album = :album AND title = :title"
                ),
                _params,
            )
        return jsonify({"success": True, "updated": result.rowcount})
    except Exception as exc:
        logger.error("Tag update failed", field=field_name, error=str(exc))
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/tag/write-to-mp3
# ---------------------------------------------------------------------------

@mb_bp.route("/tag/write-to-mp3", methods=["POST"])
def api_musicbrainz_tag_write_mp3() -> Any:
    return jsonify({"success": True, "message": "Tag write not yet implemented"}), 200


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/tags/batch-update
# ---------------------------------------------------------------------------

@mb_bp.route("/tags/batch-update", methods=["POST"])
async def api_musicbrainz_batch_update() -> Any:
    """Update multiple MusicBrainz tags at once."""
    data = (await request.get_json()) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    title = data.get("title", "").strip()
    tags = data.get("tags", {})
    if not (artist and album and title and tags):
        return jsonify({"error": "Missing required fields"}), 400
    try:
        tags = dict(tags)
        if "genres" in tags:
            try:
                import json as _json
                from services.enrichment.genre_finalise import finalise_genres

                _final = finalise_genres(tags["genres"], manual=True)
                tags["genres"] = ", ".join(_final.get("genres") or [])
                tags["genre_source"] = "user_manual"
                tags["genre_source_groups"] = _json.dumps(
                    _final.get("genre_source_groups") or {}, ensure_ascii=False
                )
            except Exception:
                pass
        async with async_db_session() as session:
            set_parts: list[str] = []
            params: dict[str, Any] = {"artist": artist, "album": album, "title": title}
            for _i, (_k, _v) in enumerate(tags.items()):
                bind = f"v{_i}"
                set_parts.append(f"{_quote_ident(str(_k), session.get_bind())} = :{bind}")
                params[bind] = _v
            result = await session.execute(
                text(f"UPDATE tracks SET {', '.join(set_parts)} WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist AND album = :album AND title = :title"),
                params,
            )
        return jsonify({"success": True, "updated": result.rowcount})
    except Exception as exc:
        logger.error("Batch update failed", error=str(exc))
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# SEARCH & DEDUPE HELPERS
# ---------------------------------------------------------------------------

def _normalise_search_key(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "", (value or "").lower())


def _dedupe_owned_releases(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip MusicBrainz release-groups the user already owns."""
    try:
        from sqlalchemy import text as _lib_text
        from db.engine import db_session as _lib_db_session

        mb_rows = [r for r in releases if r.get("source") == "musicbrainz"]
        if not mb_rows:
            return releases

        owned_rgids: set[str] = set()
        owned_pairs: dict[tuple[str, str], bool] = {}
        candidates = [
            (
                _normalise_search_key(r.get("artist")),
                _normalise_search_key(r.get("title")),
                str(r.get("id") or "").strip(),
            )
            for r in mb_rows
        ]
        with _lib_db_session() as session:
            rgids = [c[2] for c in candidates if c[2]]
            if rgids:
                ph = ", ".join(f":r{i}" for i in range(len(rgids)))
                rows = session.execute(
                    _lib_text(
                        "SELECT DISTINCT TRIM(musicbrainz_releasegroupid) FROM tracks "
                        f"WHERE musicbrainz_releasegroupid IN ({ph})"
                    ),
                    {f"r{i}": rid for i, rid in enumerate(rgids)},
                ).fetchall()
                owned_rgids = {str(r[0]) for r in rows if r[0]}
            pairs = [(c[0], c[1]) for c in candidates if c[0] and c[1]]
            if pairs:
                conds = " OR ".join(
                    f"(LOWER(REGEXP_REPLACE(COALESCE(NULLIF(album_artist, ''), artist), "
                    f"'[^a-zA-Z0-9]', '', 'g')) = :a{i} "
                    f"AND LOWER(REGEXP_REPLACE(album, '[^a-zA-Z0-9]', '', 'g')) = :b{i})"
                    for i in range(len(pairs))
                )
                pair_params: dict[str, str] = {}
                for i, (a, b) in enumerate(pairs):
                    pair_params[f"a{i}"] = a
                    pair_params[f"b{i}"] = b
                rows = session.execute(
                    _lib_text(
                        "SELECT "
                        "LOWER(REGEXP_REPLACE(COALESCE(NULLIF(album_artist, ''), artist), "
                        "'[^a-zA-Z0-9]', '', 'g')) AS a, "
                        "LOWER(REGEXP_REPLACE(album, '[^a-zA-Z0-9]', '', 'g')) AS b, "
                        "MAX(CASE WHEN COALESCE(TRIM(musicbrainz_releasegroupid), '') <> '' "
                        "THEN 1 ELSE 0 END) AS has_rgid "
                        f"FROM tracks WHERE {conds} GROUP BY a, b"
                    ),
                    pair_params,
                ).fetchall()
                owned_pairs = {
                    (str(r[0]), str(r[1])): bool(r[2])
                    for r in rows
                }

        def _is_compilation(r: dict[str, Any]) -> bool:
            """True for a compilation release/group (primary or secondary type)."""
            primary = str(
                r.get("primary_type") or r.get("primary-type") or ""
            ).strip().lower()
            if primary == "compilation":
                return True
            secondary = r.get("secondary_types") or r.get("secondary-types") or ()
            if isinstance(secondary, str):
                secondary = [s.strip() for s in secondary.split(",")]
            return any(
                str(s).strip().lower() == "compilation" for s in (secondary or ())
            )

        def _is_owned(r: dict[str, Any]) -> bool:
            rgid = str(r.get("id") or "").strip()
            pair = (
                _normalise_search_key(r.get("artist")),
                _normalise_search_key(r.get("title")),
            )
            # ⭐ A SAME-TITLED COMPILATION IS A DIFFERENT RELEASE. A self-titled
            # album ("Backstreet Boys") and a same-titled compilation
            # ("Backstreet Boys (1997 US debut album compiling …)") share the
            # artist+title pair — the self-titled guard must not hide the
            # compilation just because the studio album is owned. Only an exact
            # release-group id match still counts for compilations.
            if _is_compilation(r):
                return bool(rgid) and rgid in owned_rgids
            if rgid:
                if rgid in owned_rgids:
                    return True
                # A title-only match may only stand in when the library holds
                # that album without a release-group id. Owning one self-titled
                # album (with an MBID) must not hide the other same-title ones.
                return pair in owned_pairs and not owned_pairs[pair]
            return pair in owned_pairs

        return [r for r in releases if r.get("source") != "musicbrainz" or not _is_owned(r)]
    except Exception as exc:
        logger.debug("Library dedupe failed", error=str(exc))
        return releases


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/search
# ---------------------------------------------------------------------------

@mb_bp.route("/search", methods=["POST"])
async def api_musicbrainz_search() -> Any:
    """Search MusicBrainz for releases + local cached missing releases."""
    payload = (await request.get_json(silent=True)) or {}
    if not isinstance(payload, dict):
        payload = {}
    return await asyncio.to_thread(_musicbrainz_search_worker, payload)


def _musicbrainz_search_worker(payload: dict[str, Any]) -> Any:
    artist = str(payload.get("artist", "")).strip()
    album = str(payload.get("album", "")).strip()
    track = str(payload.get("track", "")).strip()
    year = str(payload.get("year", "")).strip()
    year_to = str(payload.get("year_to", "")).strip()
    genre = str(payload.get("genre", "")).strip()
    query = str(payload.get("query", "")).strip()
    artist_mbid = str(payload.get("artist_mbid") or "").strip()
    artist_name = str(payload.get("artist_name") or "").strip()
    if artist_mbid and not MUSICBRAINZ_UUID_RE.match(artist_mbid):
        artist_mbid = ""
    try:
        _requested_limit = int(payload.get("limit") or 0)
    except (TypeError, ValueError):
        _requested_limit = 0
    _search_limit = max(5, min(50, _requested_limit or (50 if bool(payload.get("artist_only", False)) else 20)))
    try:
        from helpers.normalization_service import strip_ep_marker

        if album:
            album = strip_ep_marker(album) or album
        if query and not album:
            query = strip_ep_marker(query) or query
    except Exception:
        pass
    artist_only = bool(payload.get("artist_only", False))
    release_type = str(payload.get("type") or payload.get("release_type") or "").strip().lower()
    include_owned = bool(payload.get("include_owned", False))
    # Concrete-release enrichment (browse each group's releases — N extra
    # throttled MB API calls) is EXPENSIVE.  The universal search fires on
    # every keystroke and only needs the group rows; the album-page lookup
    # and folder-match flows need the concrete list for the release picker.
    # Default to OFF for free-text / discovery searches; the targeted flows
    # opt in explicitly.
    with_releases = bool(payload.get("with_releases", False))
    # Attach each concrete release's full tracklist (one extra throttled MB
    # release call per release) so the modal can render per-release track
    # tables — the album-page lookup and universal search request it.
    with_tracklists = bool(payload.get("with_tracklists", False))

    # MusicBrainz requests now delay inside the priority scheduler when the
    # breaker is open instead of being skipped or dropped. Keeping cached
    # results only happens if the provider actually fails during this search.
    _degraded_reason = ""

    def _esc(value: str) -> str:
        return escape_lucene_special_chars(
            str(value or "").replace('"', "")
        )

    def _type_query_term(rt: str) -> str | None:
        if not rt or rt in ("", "all"):
            return None
        primary_types = {"album": "album", "single": "single", "ep": "ep",
                         "broadcast": "broadcast", "other": "other"}
        if rt in primary_types:
            return f"primarytype:{primary_types[rt]}"
        secondary_types = {"compilation": "compilation", "soundtrack": "soundtrack",
                           "live": "live", "remix": "remix", "dj-mix": "dj-mix",
                           "mixtape": "mixtape", "interview": "interview",
                           "demo": "demo", "audiobook": "audiobook", "spokenword": "spokenword"}
        if rt in secondary_types:
            return f"secondarytype:{secondary_types[rt]}"
        return None

    def _normalise_category(primary_type: str) -> str:
        pt = (primary_type or "").lower()
        if pt == "ep":
            return "EP"
        if pt == "single":
            return "Single"
        if pt == "album":
            return "Album"
        return primary_type or "Other"

    def _date_range_term(start_year: str, end_year: str) -> str | None:
        """Build a Lucene ``date:[... TO ...]`` term from optional year bounds.

        MusicBrainz stores first-release dates as ``YYYY-MM-DD``; a bare
        ``date:2024`` match is unreliable, so a single year becomes a
        full-year range and two years a span.  Only used when a year bound
        is present.
        """
        sy = (start_year or "").strip()
        ey = (end_year or "").strip()
        if not sy and not ey:
            return None
        if not ey:
            ey = sy
        if not sy:
            sy = ey
        try:
            y1 = int(sy)
            y2 = int(ey)
        except (TypeError, ValueError):
            return None
        y1, y2 = min(y1, y2), max(y1, y2)
        return f"date:[{y1:04d}-01-01 TO {y2:04d}-12-31]"

    def _genre_term(genre_value: str) -> str | None:
        """Build a Lucene ``tag:`` term for a genre filter.

        MusicBrainz indexes genres as tags; the tag facet is the standard
        way to filter release-groups/releases by genre.  Multi-word genres
        are quoted so "hip hop" matches the tag exactly.
        """
        g = (genre_value or "").strip().lower()
        if not g:
            return None
        return f'tag:"{_esc(g)}"'

    def _category_from_types(primary_type: str, secondary_types: Any) -> str:
        pt = _normalise_category(primary_type)
        secondary = secondary_types or []
        if isinstance(secondary, str):
            secondary = [secondary]
        sec = [str(s).strip().lower() for s in secondary if str(s).strip()]

        for label, keys in (
            ("Live", ("live",)),
            ("Remix", ("remix",)),
            ("Compilation", ("compilation",)),
            ("Soundtrack", ("soundtrack",)),
            ("DJ-mix", ("dj-mix", "djmix")),
            ("Mixtape", ("mixtape",)),
            ("Interview", ("interview",)),
            ("Spokenword", ("spokenword", "spoken word")),
            ("Demo", ("demo",)),
            ("Audiobook", ("audiobook",)),
        ):
            if any(k in sec for k in keys):
                return label

        return pt

    def _enrich_release_group(rg: dict[str, Any], source: str) -> dict[str, Any]:
        rgid = str(rg.get("id") or "")
        primary_type = rg.get("primary-type") or rg.get("type") or "Other"
        secondary_types = rg.get("secondary-types") or rg.get("secondary_type") or []
        artist_credit = rg.get("artist-credit") or []
        
        artist_name = ""
        if artist_credit and isinstance(artist_credit, list):
            first = artist_credit[0]
            if isinstance(first, dict):
                artist_name = str(
                    first.get("name") or (first.get("artist", {}) or {}).get("name", "") or ""
                )
            elif isinstance(first, str):
                artist_name = first

        raw_date = rg.get("first-release-date")
        first_release_date = str(raw_date) if raw_date else ""
        cover_art_url = f"https://coverartarchive.org/release-group/{rgid}/front-250" if rgid else ""

        return {
            "id": rgid,
            "title": rg.get("title", ""),
            "disambiguation": str(rg.get("disambiguation") or "").strip(),
            "primary_type": primary_type,
            "secondary_types": [str(s) for s in (secondary_types or [])],
            "category": _category_from_types(str(primary_type), secondary_types),
            "first_release_date": first_release_date,
            "artist": artist_name,
            "artist-credit": artist_credit,
            "cover_art_url": cover_art_url,
            "source": source,
            # MusicBrainz's own relevance score. Kept so the ranking can use it
            # to separate candidates whose titles are equally relevant, instead
            # of discarding the API's ordering entirely.
            "score": _release_mb_score(rg),
        }

    def _attach_concrete_releases(rg: dict[str, Any]) -> dict[str, Any]:
        rgid = str(rg.get("id") or "")
        if not rgid:
            return rg
        try:
            raw_releases = client.browse_releases_for_group(
                rgid, inc="media+labels", limit=50,
            )
            releases: list[dict[str, Any]] = []
            seen: set[str] = set()
            for r in raw_releases or []:
                rid = str(r.get("id") or "")
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                media = r.get("media") or []
                total_tracks = sum(int(m.get("track-count", 0) or 0) for m in media)
                formats = sorted({
                    str(m.get("format") or "").strip()
                    for m in media if m.get("format")
                })
                releases.append({
                    "id": rid,
                    "title": r.get("title", "") or rg.get("title", ""),
                    "date": r.get("date", ""),
                    "country": r.get("country", ""),
                    "status": r.get("status", ""),
                    "disambiguation": r.get("disambiguation", ""),
                    "track_count": total_tracks,
                    "disc_count": len(media),
                    "formats": [f for f in formats if f],
                    "cover_art_url": f"https://coverartarchive.org/release/{rid}/front-250",
                })
            releases.sort(key=lambda x: (x.get("date") == "", x.get("date") or ""))
            if releases:
                rg = dict(rg)
                rg["releases"] = releases
        except Exception as exc:
            logger.debug("Concrete-release enrich skipped", release_group_id=rgid, error=str(exc))
        return rg

    def _cached_tracklist(release_id: str) -> list[dict[str, Any]]:
        """A release's already-cached tracklist, never a network fetch.

        The search must answer promptly even when a release fetch is slow or
        the provider is down; a missing tracklist is loaded on demand by the
        modal (``POST /api/album/musicbrainz/release/tracks``) when the user
        expands a release or queues it.
        """
        try:
            from db.repositories import release_payload_cache

            payload = release_payload_cache.get_cached_release_payload(
                release_id, max_age_seconds=None
            )
        except Exception:
            return []
        if not isinstance(payload, dict):
            return []
        tracks = payload.get("tracks")
        return list(tracks) if isinstance(tracks, list) else []

    def _attach_tracklists(rg: dict[str, Any]) -> dict[str, Any]:
        """Attach CACHED tracklists and mark the rest pending for lazy loading.

        This used to call ``get_musicbrainz_release_tracks`` (a full release
        fetch, timeout 30s + retry) for every concrete release before the
        search response was sent — one slow release fetch held the whole
        search and the modal never received its results. The tracklists are
        now fetched on demand per opened release; ``tracks_pending`` tells the
        client which ones still need that call.
        """
        releases = rg.get("releases") or []
        if not releases:
            return rg
        for rel in releases:
            rid = str(rel.get("id") or "")
            if not rid:
                continue
            tracks = _cached_tracklist(rid)
            rel["tracks"] = tracks
            rel["tracks_pending"] = not bool(tracks)
            if tracks and not rel.get("track_count"):
                rel["track_count"] = len(tracks)
        return rg

    def _enrich_release_group_with_releases(rg: dict[str, Any], source: str) -> dict[str, Any]:
        # Opt-in: the universal search skips the expensive per-group browse;
        # the album lookup / folder-match flows request it for the picker.
        if not with_releases:
            return _enrich_release_group(rg, source)
        enriched = _attach_concrete_releases(_enrich_release_group(rg, source))
        if with_tracklists:
            enriched = _attach_tracklists(enriched)
        return enriched

    try:
        client = _get_mb_client()
        releases: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        # Snapshot the breaker's drop counter so a request dropped MID-search is
        # reported as an outage, not as a smaller result set.
        _drops_before = circuit_drop_count()
        _provider_answered = False
        _provider_failed = False

        def _provider_outage() -> bool:
            # Only skip extra fallbacks when the breaker is actually open. A
            # single transient 503 before the breaker trips can still be
            # followed by a healthy fallback query.
            try:
                return not bool(client.is_available())
            except Exception:
                return False

        if artist_mbid:
            _seen_artist_groups: set[str] = set()
            _offset = 0
            _pages = 0
            _total_groups = 1
            while _pages < 5 and _offset < min(max(_total_groups, 1), 500):
                _raw_groups = client.get("release-group/", params={
                    "artist": artist_mbid,
                    "fmt": "json",
                    "inc": "artist-credits",
                    "limit": 100,
                    "offset": _offset,
                })
                if isinstance(_raw_groups, dict) and "release-groups" in _raw_groups:
                    _provider_answered = True
                else:
                    _provider_failed = True
                    break
                _page_groups = _raw_groups.get("release-groups") or []
                _total_groups = int(_raw_groups.get("release-group-count") or len(_page_groups))
                if not _page_groups:
                    break
                for _rg in _page_groups:
                    if not isinstance(_rg, dict):
                        continue
                    _rgid = str(_rg.get("id") or "").strip()
                    if not _rgid or _rgid in _seen_artist_groups:
                        continue
                    _seen_artist_groups.add(_rgid)
                    releases.append(_enrich_release_group_with_releases(_rg, "musicbrainz"))
                _offset += len(_page_groups)
                _pages += 1
                if len(_page_groups) < 100:
                    break

            _rec_offset = 0
            _rec_pages = 0
            _rec_total = 1
            while (
                not _provider_outage()
                and _rec_pages < 5
                and _rec_offset < min(max(_rec_total, 1), 500)
            ):
                _raw_recordings = client.get("recording/", params={
                    "query": f"arid:{artist_mbid}",
                    "fmt": "json",
                    "inc": "releases+release-groups",
                    "limit": 100,
                    "offset": _rec_offset,
                })
                if not (isinstance(_raw_recordings, dict) and "recordings" in _raw_recordings):
                    _provider_failed = True
                    break
                _provider_answered = True
                _page_recordings = _raw_recordings.get("recordings") or []
                _rec_total = int(
                    _raw_recordings.get("recording-count") or len(_page_recordings)
                )
                if not _page_recordings:
                    break
                for _rec in _page_recordings:
                    if not isinstance(_rec, dict):
                        continue
                    for _rel in _rec.get("releases") or []:
                        if not isinstance(_rel, dict):
                            continue
                        _rg = _rel.get("release-group") or {}
                        if not isinstance(_rg, dict):
                            continue
                        _rgid = str(_rg.get("id") or "").strip()
                        if not _rgid or _rgid in _seen_artist_groups:
                            continue
                        _seen_artist_groups.add(_rgid)
                        _rg = dict(_rg)
                        if not _rg.get("title"):
                            _rg["title"] = _rel.get("title") or _rec.get("title") or ""
                        if not _rg.get("first-release-date"):
                            _rg["first-release-date"] = _rel.get("date") or ""
                        if not _rg.get("artist-credit"):
                            _rg["artist-credit"] = _rel.get("artist-credit") or []
                        _enriched = _enrich_release_group_with_releases(_rg, "musicbrainz")
                        _enriched["featured"] = True
                        _enriched["featured_recording"] = str(_rec.get("title") or "")
                        releases.append(_enriched)
                _rec_offset += len(_page_recordings)
                _rec_pages += 1
                if len(_page_recordings) < 100:
                    break

            if release_type and release_type not in ("", "all"):
                releases = [
                    r for r in releases
                    if str(r.get("category") or r.get("primary_type") or "").lower() == release_type
                ]
            _popularity_by_group: dict[str, dict[str, Any]] = {}
            _release_group_ids = list(dict.fromkeys(
                str(r.get("id") or "") for r in releases if str(r.get("id") or "").strip()
            ))
            if _release_group_ids:
                try:
                    from services.enrichment.listenbrainz_service import (
                        get_shared_lb_client,
                    )

                    _lb_client = get_shared_lb_client()
                    for _start in range(0, len(_release_group_ids), 100):
                        _chunk = _release_group_ids[_start:_start + 100]
                        try:
                            _batch = _lb_client.get_release_group_popularity_batch(_chunk) or {}
                            if isinstance(_batch, dict):
                                _popularity_by_group.update(_batch)
                        except Exception as _lb_exc:
                            logger.debug(
                                "ListenBrainz release-group popularity batch failed",
                                error=str(_lb_exc),
                            )
                except Exception as _lb_exc:
                    logger.debug(
                        "ListenBrainz client unavailable for search ranking",
                        error=str(_lb_exc),
                    )
            _lb_ranked = False
            for _release in releases:
                _rid = str(_release.get("id") or "").strip()
                _pop = _popularity_by_group.get(_rid) or {}
                _listens = int(_pop.get("total_listen_count") or 0)
                _listeners = int(_pop.get("total_user_count") or 0)
                if _listens or _listeners:
                    _release["listen_count"] = _listens
                    _release["listener_count"] = _listeners
                    _lb_ranked = True
            if _lb_ranked:
                releases.sort(
                    key=lambda r: (
                        int(r.get("listen_count") or 0),
                        int(r.get("listener_count") or 0),
                        str(r.get("first_release_date") or ""),
                        str(r.get("title") or ""),
                    ),
                    reverse=True,
                )
            else:
                releases.sort(
                    key=lambda r: (
                        str(r.get("first_release_date") or ""),
                        str(r.get("title") or ""),
                    ),
                    reverse=True,
                )
            _client_available = True
            try:
                _client_available = bool(client.is_available())
            except Exception:
                _client_available = True
            if not _degraded_reason and not _provider_answered and (
                circuit_drop_count() > _drops_before or not _client_available
            ):
                _degraded_reason = (
                    "Search is slowed because MusicBrainz is temporarily "
                    "unavailable (circuit breaker open). Showing cached results "
                    "only; the list may be incomplete."
                )
            if not _degraded_reason and _provider_failed:
                _degraded_reason = (
                    "Some MusicBrainz lookups failed or timed out; showing "
                    "available and cached results. The list may be incomplete."
                )
            _response: dict[str, Any] = {
                "success": True,
                "releases": releases,
                "artists": [],
                "artist": {"id": artist_mbid, "name": artist_name},
                "popularity_source": "listenbrainz" if _lb_ranked else "recent",
            }
            if _degraded_reason:
                _response["degraded"] = True
                _response["warning"] = _degraded_reason
                try:
                    from api_clients.musicbrainz_http import circuit_remaining_seconds

                    _remaining = float(circuit_remaining_seconds() or 0.0)
                except Exception:
                    _remaining = 0.0
                _response["retry_after_seconds"] = (
                    max(5, min(60, int(_remaining) + 1)) if _remaining > 0 else 60
                )
            return jsonify(_response)

        try:
            with db_session() as session:
                if artist_only:
                    result = session.execute(
                        text("""
                            SELECT artist, release_id, title, disambiguation, primary_type, first_release_date, cover_art_url, category
                            FROM missing_releases
                            WHERE LOWER(artist) = LOWER(:q)
                            ORDER BY first_release_date DESC
                            LIMIT 100
                        """),
                        {"q": artist or query},
                    )
                    local_rows = result.fetchall() or []
                elif artist or album:
                    # The local missing-releases cache must not answer an
                    # artist+album search with an unrelated title that merely
                    # contains one of the query words ("Various Artists" matched
                    # "Duets With Various Artists" for a Punk Goes Pop search).
                    if artist:
                        result = session.execute(
                            text("""
                                SELECT artist, release_id, title, disambiguation, primary_type, first_release_date, cover_art_url, category
                                FROM missing_releases
                                WHERE LOWER(artist) = LOWER(:artist)
                                ORDER BY first_release_date DESC
                                LIMIT 500
                            """),
                            {"artist": artist},
                        )
                    else:
                        result = session.execute(
                            text("""
                                SELECT artist, release_id, title, disambiguation, primary_type, first_release_date, cover_art_url, category
                                FROM missing_releases
                                ORDER BY artist, first_release_date DESC
                                LIMIT 2000
                            """)
                        )
                    local_rows = [
                        row for row in (result.fetchall() or [])
                        if not album
                        or release_title_relevance(
                            album, str(row._mapping["title"] or "")
                        ) >= _ARTIST_FALLBACK_MIN_RELEVANCE
                    ]
                else:
                    term = f"%{(track or query)}%"
                    result = session.execute(
                        text("""
                            SELECT artist, release_id, title, disambiguation, primary_type, first_release_date, cover_art_url, category
                            FROM missing_releases
                            WHERE artist ILIKE :term OR title ILIKE :term
                            ORDER BY artist, first_release_date DESC
                            LIMIT 50
                        """),
                        {"term": term},
                    )
                    local_rows = result.fetchall() or []
                for row in local_rows:
                    _m = row._mapping
                    artist_name = str(_m["artist"] or "")
                    release_id = str(_m["release_id"] or "")
                    result_id = f"{artist_name}_{release_id}"
                    if result_id in seen_ids:
                        continue
                    seen_ids.add(result_id)
                    pt = str(_m["primary_type"] or "")
                    row_cat = str(_m["category"] or "")
                    if release_type and release_type not in ("", "all"):
                        local_cat = (row_cat or _category_from_types(pt or "Other", [])).lower()
                        if local_cat != release_type:
                            continue
                    releases.append({
                        "id": release_id,
                        "title": str(_m["title"] or ""),
                        "disambiguation": str(_m["disambiguation"] or ""),
                        "primary_type": pt or row_cat,
                        "secondary_types": [],
                        "category": row_cat or _normalise_category(pt or "Other"),
                        "first_release_date": str(_m["first_release_date"] or ""),
                        "artist": artist_name,
                        "artist-credit": [{"name": artist_name}],
                        "cover_art_url": str(_m["cover_art_url"] or ""),
                        "source": "local",
                    })
        except Exception as exc:
            logger.debug("Local missing-releases merge failed", error=str(exc))

        # An exact owned-album search should still return the album identity
        # when MusicBrainz is unavailable: the tracks table already records the
        # release-group (or release) id for albums in the library.
        if (
            not releases
            and not _provider_answered
            and not artist_only
            and artist
            and album
            and not track
        ):
            try:
                with db_session() as session:
                    _local_album_rows = session.execute(
                        text("""
                            SELECT album,
                                   COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) AS artist_name,
                                   COALESCE(NULLIF(TRIM(musicbrainz_releasegroupid), ''),
                                            NULLIF(TRIM(musicbrainz_albumid), '')) AS mb_id,
                                   MAX(COALESCE(NULLIF(TRIM(release_group_disambiguation), ''),
                                                NULLIF(TRIM(albumversion), ''), '')) AS disambiguation,
                                   MAX(year) AS year
                            FROM tracks
                            WHERE LOWER(album) = LOWER(:album)
                              AND LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                              AND (
                                  COALESCE(NULLIF(TRIM(musicbrainz_releasegroupid), ''), '') <> ''
                                  OR COALESCE(NULLIF(TRIM(musicbrainz_albumid), ''), '') <> ''
                              )
                            GROUP BY album, artist_name, mb_id
                            LIMIT 25
                        """),
                        {"artist": artist, "album": album},
                    ).mappings().all()
                for _m in _local_album_rows or []:
                    mb_id = str(_m.get("mb_id") or "").strip()
                    artist_name = str(_m.get("artist_name") or artist).strip()
                    if not mb_id:
                        continue
                    result_id = f"{artist_name}_{mb_id}"
                    if result_id in seen_ids:
                        continue
                    seen_ids.add(result_id)
                    releases.append({
                        "id": mb_id,
                        "title": str(_m.get("album") or album),
                        "disambiguation": str(_m.get("disambiguation") or "").strip(),
                        "primary_type": "Album",
                        "secondary_types": [],
                        "category": "Album",
                        "first_release_date": str(_m.get("year") or ""),
                        "artist": artist_name,
                        "artist-credit": [{"name": artist_name}],
                        "cover_art_url": "",
                        "source": "local",
                    })
            except Exception as exc:
                logger.debug("Local library album fallback failed", error=str(exc))

        if _degraded_reason:
            # Keep the local/cached results; the MusicBrainz queries would only
            # be dropped while the breaker is open.
            pass
        elif track:
            track_parts = [f'recording:"{_esc(track)}"']
            if artist:
                track_parts.append(f'artist:"{_esc(artist)}"')
            _date_term = _date_range_term(year, year_to)
            if _date_term:
                track_parts.append(_date_term)
            _genre = _genre_term(genre)
            if _genre:
                track_parts.append(_genre)
            type_term = _type_query_term(release_type)
            if type_term:
                track_parts.append(type_term)
            track_query = " AND ".join(track_parts)

            raw = client.get("release/", params={
                "query": track_query,
                "limit": 50,
            })
            if isinstance(raw, dict) and "releases" in raw:
                _provider_answered = True
            else:
                _provider_failed = True
            raw_releases = raw.get("releases", []) if isinstance(raw.get("releases"), list) else []

            seen: set[str] = set()
            for rel in raw_releases:
                rg = rel.get("release-group") or {}
                rgid = rg.get("id")
                if not rgid or rgid in seen:
                    continue
                seen.add(rgid)
                if album:
                    rg_title = str(rg.get("title") or "").lower()
                    album_l = album.lower()
                    if album_l not in rg_title and rg_title not in album_l:
                        continue
                artist_name = str(
                    (rg.get("artist-credit") or [{}])[0].get("name", "")
                    if (rg.get("artist-credit") or [{}])[0] else ""
                )
                result_id = f"{artist_name}_{rgid}"
                if result_id in seen_ids:
                    continue
                seen_ids.add(result_id)
                releases.append(_enrich_release_group_with_releases(rg, "musicbrainz"))
                if len(releases) >= 40:
                    break
        else:
            parts: list[str] = []
            if artist:
                parts.append(f'artist:"{_esc(artist)}"')
            if album:
                parts.append(f'releasegroup:"{_esc(album)}"')
            _date_term = _date_range_term(year, year_to)
            if _date_term:
                parts.append(_date_term)
            _genre = _genre_term(genre)
            if _genre:
                parts.append(_genre)
            type_term = _type_query_term(release_type)
            if type_term:
                parts.append(type_term)

            if not parts:
                if not query:
                    return jsonify({"error": "query required"}), 400
                parts.append(
                    f'artist:"{_esc(query)}"'
                    if artist_only
                    else escape_lucene_special_chars(query)
                )

            mb_query = " AND ".join(parts)
            if not mb_query.strip():
                return jsonify({"error": "query required"}), 400

            raw = client.get("release-group/", params={
                "query": mb_query,
                "fmt": "json",
                "limit": _search_limit,
            })
            if isinstance(raw, dict) and "release-groups" in raw:
                _provider_answered = True
            else:
                _provider_failed = True
            raw_groups = raw.get("release-groups", []) if isinstance(raw.get("release-groups"), list) else []

            # ⚠️ FALL BACKS ONLY WHEN THE PROVIDER ACTUALLY ANSWERED.
            #
            # ``_provider_outage()`` only looks at the circuit breaker, which
            # needs several consecutive failures to open — so during a 503
            # burst a single UI search fired the primary query AND both
            # alternates back-to-back (each a throttled, slow call), which is
            # what made the release search sit on "responding slowly" and time
            # out. A FAILED request is not "no results": there is nothing to
            # retry with a different query.
            if (
                not raw_groups
                and album
                and not artist_only
                and not _provider_failed
                and not _provider_outage()
            ):
                try:
                    from helpers.normalization_service import normalize_title_for_lucene_query
                    _rg_terms = normalize_title_for_lucene_query(album)
                    if _rg_terms:
                        _rg_fallback = client.get("release-group/", params={
                            "query": f'artist:"{_esc(artist)}" AND releasegroup:{_rg_terms}',
                            "fmt": "json",
                            "limit": _search_limit,
                        })
                        if isinstance(_rg_fallback, dict) and "release-groups" in _rg_fallback:
                            _provider_answered = True
                        else:
                            _provider_failed = True
                        raw_groups = (
                            _rg_fallback.get("release-groups", [])
                            if isinstance(_rg_fallback.get("release-groups"), list)
                            else []
                        )
                except Exception as exc:
                    _provider_failed = True
                    logger.debug("Unquoted releasegroup fallback failed", error=str(exc))

            if (
                not raw_groups
                and artist
                and not artist_only
                and not _provider_failed
                and not _provider_outage()
            ):
                # The strict ``artist:"X" AND releasegroup:"Y"`` query can
                # return 0 when the local album title has edition markers /
                # spelling drift.  Fall back to an ARTIST-scoped search but
                # then filter CLIENT-SIDE by fuzzy album-title similarity so
                # the album relevance is preserved (previously this dropped to
                # artist-only and returned ALL the artist's releases — the
                # reported "only the artist field seems to be used" bug).
                try:
                    artist_only_query = f'artist:"{_esc(artist)}"'
                    raw_fallback = client.get("release-group/", params={
                        "query": artist_only_query,
                        "fmt": "json",
                        "limit": _search_limit,
                    })
                    if isinstance(raw_fallback, dict) and "release-groups" in raw_fallback:
                        _provider_answered = True
                    else:
                        _provider_failed = True
                    raw_groups = (
                        raw_fallback.get("release-groups", [])
                        if isinstance(raw_fallback.get("release-groups"), list)
                        else []
                    )
                    if raw_groups and album:
                        # Reuse the SAME relevance definition the final ranking
                        # uses.  This block previously had its own inline
                        # ``_rg_similarity`` AND sorted by it, only for the
                        # unconditional re-sort to discard that order.
                        raw_groups = [
                            rg for rg in raw_groups
                            if release_title_relevance(
                                album, str(rg.get("title") or "")
                            ) >= _ARTIST_FALLBACK_MIN_RELEVANCE
                        ]
                except Exception as exc:
                    _provider_failed = True
                    logger.debug("Artist-only fallback failed", error=str(exc))

            for rg in raw_groups:
                rgid = str(rg.get("id") or "")
                if not rgid:
                    continue
                artist_name = str(
                    (rg.get("artist-credit") or [{}])[0].get("name", "")
                    if (rg.get("artist-credit") or [{}])[0] else ""
                )
                result_id = f"{artist_name}_{rgid}"
                if result_id in seen_ids:
                    continue
                seen_ids.add(result_id)
                releases.append(_enrich_release_group_with_releases(rg, "musicbrainz"))

        _artists: list[dict[str, Any]] = []
        _artist_term = ""
        if query and not artist and not album and not track:
            _artist_term = query
        elif artist and not album and not track:
            _artist_term = artist
        if _artist_term and not _provider_failed and not _provider_outage():
            _search_artists = getattr(client, "search_artists", None)
            if callable(_search_artists):
                try:
                    _raw_artists = _search_artists(
                        escape_lucene_special_chars(_artist_term),
                        limit=8,
                    )
                except Exception as exc:
                    _provider_failed = True
                    logger.debug("MusicBrainz artist suggestion search failed", error=str(exc))
                    _raw_artists = []
                if not isinstance(_raw_artists, list):
                    _provider_failed = True
                    _raw_artists = []
                _term_key = normalize_artist(_artist_term)
                for _raw_artist in _raw_artists:
                    if not isinstance(_raw_artist, dict):
                        continue
                    _name = str(_raw_artist.get("name") or "").strip()
                    if not _name:
                        continue
                    _aliases = [
                        str(_alias.get("name") or "")
                        for _alias in (_raw_artist.get("aliases") or [])
                        if isinstance(_alias, dict) and _alias.get("name")
                    ]
                    _name_keys = {
                        normalize_artist(_name),
                        normalize_artist(str(_raw_artist.get("sort-name") or "")),
                    }
                    _name_keys.update(normalize_artist(_alias) for _alias in _aliases)
                    _exact = bool(_term_key and _term_key in _name_keys)
                    _area = _raw_artist.get("area")
                    _artists.append({
                        "id": str(_raw_artist.get("id") or ""),
                        "name": _name,
                        "sort_name": str(_raw_artist.get("sort-name") or ""),
                        "disambiguation": str(_raw_artist.get("disambiguation") or ""),
                        "type": str(_raw_artist.get("type") or ""),
                        "country": str(_raw_artist.get("country") or ""),
                        "area": (
                            str(_area.get("name") or "")
                            if isinstance(_area, dict)
                            else ""
                        ),
                        "score": float(_raw_artist.get("score") or 0) / 100.0,
                        "exact": _exact,
                        "match": "exact" if _exact else "similar",
                        "source": "musicbrainz",
                    })
                _artists.sort(
                    key=lambda a: (
                        1 if a.get("exact") else 0,
                        float(a.get("score") or 0.0),
                        str(a.get("name") or "").lower(),
                    ),
                    reverse=True,
                )
                _exact_artist_keys = {
                    normalize_artist(a["name"]) for a in _artists if a.get("exact")
                }
                if _exact_artist_keys and not album and not track:
                    releases = [
                        r for r in releases
                        if normalize_artist(str(r.get("artist") or ""))
                        in _exact_artist_keys
                    ]

        if release_type and release_type not in ("", "all"):
            releases = [
                r for r in releases
                if str(r.get("category") or r.get("primary_type") or "").lower() == release_type
            ]

        if not include_owned and not album and not track:
            releases = _dedupe_owned_releases(releases)

        if artist_only:
            # Browsing one artist has no title to match, so "newest first" stays
            # the order — deliberately unchanged by the relevance ranking below.
            releases.sort(key=lambda x: str(x.get("first_release_date") or ""), reverse=True)
        else:
            # ⚠️ This used to sort on ``(artist name, release date)`` — a key
            # with NO album title in it and no MusicBrainz score either, so a
            # NEWER near-miss outranked the release the user typed (and the
            # artist-only fallback's similarity order was thrown away).
            releases.sort(
                key=lambda x: release_result_sort_key(x, album=album, year=year),
                reverse=True,
            )

        try:
            _ids = [str(r.get("id") or "") for r in releases if r.get("id")]
            _counts: dict[str, int] = {}
            if _ids:
                with db_session() as session:
                    for row in session.execute(
                        text(
                            "SELECT release_id, total_tracks FROM musicbrainz_releases "
                            "WHERE release_id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": tuple(_ids)},
                    ).fetchall():
                        if row[1]:
                            _counts[str(row[0])] = int(row[1])
            for r in releases:
                r["track_count"] = _counts.get(str(r.get("id") or ""))
        except Exception:
            pass

        _client_available = True
        try:
            _client_available = bool(client.is_available())
        except Exception:
            # A test double / older client without the breaker probe: treat it
            # as available and rely on the drop counter.
            _client_available = True
        if not _degraded_reason and not _provider_answered and (
            circuit_drop_count() > _drops_before or not _client_available
        ):
            # A request was dropped by the breaker during this search, so the
            # list is incomplete. Returning it without a flag would be
            # indistinguishable from a genuine small result set and would change
            # on the next refresh; keep what we have, but say it is degraded.
            _degraded_reason = (
                "Search is slowed because MusicBrainz is temporarily "
                "unavailable (circuit breaker open). Showing cached results "
                "only; the list may be incomplete."
            )
        if not _degraded_reason and _provider_failed:
            # A queue timeout / transport failure returns ``{}`` without opening
            # the breaker or bumping its drop counter. Treat that as a partial
            # answer too instead of presenting an empty list as a genuine miss.
            _degraded_reason = (
                "Some MusicBrainz lookups failed or timed out; showing "
                "available and cached results. The list may be incomplete."
            )

        response: dict[str, Any] = {
            "success": True,
            "releases": releases,
            "artists": _artists,
        }
        if _degraded_reason:
            response["degraded"] = True
            response["warning"] = _degraded_reason
            # Poll at the provider's actual cooldown when it is known; the
            # modal caps the wait at 60s.
            try:
                from api_clients.musicbrainz_http import circuit_remaining_seconds

                _remaining = float(circuit_remaining_seconds() or 0.0)
            except Exception:
                _remaining = 0.0
            response["retry_after_seconds"] = (
                max(5, min(60, int(_remaining) + 1)) if _remaining > 0 else 60
            )
        return jsonify(response)
    except Exception as exc:
        logger.error("MusicBrainz search failed", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/search/releases
# ---------------------------------------------------------------------------

@mb_bp.route("/search/releases", methods=["GET"])
def api_musicbrainz_search_releases() -> Any:
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album required"}), 400
    try:
        from helpers.normalization_service import strip_ep_marker

        album = strip_ep_marker(album) or album
        client = _get_mb_client()
        releases = client.search_releases(
            f'artist:"{artist}" AND release:"{album}"',
            limit=10,
        )
        return jsonify({"success": True, "releases": releases})
    except Exception as exc:
        logger.error("Search releases failed", error=str(exc))
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/search-releases
# ---------------------------------------------------------------------------

@mb_bp.route("/search-releases", methods=["GET"])
def api_musicbrainz_search_releases_modal() -> Any:
    """Search MusicBrainz release-groups for the search modal."""
    query = request.args.get("q", "").strip()
    release_type = request.args.get("type", "").strip().lower()
    limit = min(int(request.args.get("limit", 25)), 50)

    if not query:
        return jsonify({"releases": []})

    try:
        from helpers.normalization_service import strip_ep_marker

        query = strip_ep_marker(query) or query
        client = _get_mb_client()
        mb_query_parts = [f'releasegroup:"{query.replace(chr(34), "")}"']
        if release_type and release_type not in ("", "all"):
            mb_query_parts.append(f'primarytype:{release_type}')
        mb_query = " AND ".join(mb_query_parts)

        payload = client.get("release-group/", params={
            "query": mb_query,
            "fmt": "json",
            "limit": limit,
            "inc": "genres+releases",
        })
        groups = payload.get("release-groups", []) if isinstance(payload.get("release-groups"), list) else []

        releases = []
        for rg in groups:
            artist_credit = rg.get("artist-credit", [])
            artist_name = ""
            if artist_credit and isinstance(artist_credit, list):
                parts = []
                for ac in artist_credit:
                    if isinstance(ac, dict):
                        name = ac.get("name", "") or (ac.get("artist", {}) or {}).get("name", "")
                        join_phrase = ac.get("joinphrase", "")
                        if name:
                            parts.append(name)
                        if join_phrase:
                            parts.append(join_phrase)
                    elif isinstance(ac, str):
                        parts.append(ac)
                artist_name = "".join(parts)

            rg_mbid = rg.get("id", "") or ""
            raw_date = rg.get("first-release-date")
            first_release_date = str(raw_date) if raw_date else ""
            cover_art_url = f"https://coverartarchive.org/release-group/{rg_mbid}/front-250" if rg_mbid else ""

            release = {
                "id": rg_mbid,
                "title": rg.get("title", ""),
                "disambiguation": str(rg.get("disambiguation") or "").strip(),
                "primary_type": rg.get("primary-type", rg.get("type", "Other")),
                "first_release_date": first_release_date,
                "artist": artist_name,
                "artist-credit": artist_credit,
                "cover_art_url": cover_art_url,
                "genres": [g.get("name", "") for g in (rg.get("genres", []) or []) if isinstance(g, dict)],
                "tags": [t.get("name", "") for t in (rg.get("tags", []) or []) if isinstance(t, dict)],
                "releases": [],
            }

            contained = rg.get("releases", [])
            if isinstance(contained, list):
                for rel in contained:
                    if isinstance(rel, dict):
                        release["releases"].append({
                            "id": rel.get("id", ""),
                            "title": rel.get("title", rg.get("title", "")),
                            "date": rel.get("date", ""),
                            "release_date": rel.get("date", ""),
                            "country": rel.get("country", ""),
                            "label": "",
                            "format": "",
                        })

            releases.append(release)

        return jsonify({"releases": releases})
    except Exception as exc:
        logger.error("Modal search-releases failed", error=str(exc), exc_info=True)
        return jsonify({"releases": [], "error": str(exc)})


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/release-picker
# ---------------------------------------------------------------------------

#: Lookup outcomes that mean the request FAILED rather than "answered with
#: nothing". ``client.get()`` returns ``{}`` for both, so the picker has to read
#: the outcome to tell "this group has no releases" from "MusicBrainz did not
#: answer" (the reported "it shows 0 results" while MusicBrainz is 503ing).
_PICKER_FAILURE_OUTCOMES: frozenset[str] = frozenset({
    "http_5xx", "http_429", "transport_error", "queue_timeout",
    "dropped_breaker", "queue_deferred_breaker", "dropped_recent_failure",
    "error", "http_error", "disabled", "empty",
})

#: Default pause before the picker re-checks MusicBrainz when no breaker
#: deadline is published (a single transient failure).
_PICKER_DEFAULT_RETRY_SECONDS = 4


def _picker_retry_after_seconds() -> int:
    """How long the picker should wait before asking MusicBrainz again.

    The picker keeps itself open and re-checks until the provider answers, so
    the endpoint tells it WHEN: an open circuit breaker already knows its
    deadline, so waiting just past it avoids hammering an overloaded provider
    while still picking the list up as soon as it recovers. With no open
    breaker the failure was a transient drop — a few seconds is enough.
    """
    try:
        from api_clients.musicbrainz_http import circuit_remaining_seconds

        remaining = float(circuit_remaining_seconds() or 0.0)
    except Exception:
        remaining = 0.0
    if remaining <= 0.0:
        return _PICKER_DEFAULT_RETRY_SECONDS
    return int(min(max(remaining + 1.0, 4.0), 300.0))


def _picker_total_tracks(release: dict[str, Any]) -> int:
    return sum(int((m.get("track-count") or 0)) for m in (release.get("media") or []))


def _picker_formats(release: dict[str, Any]) -> str:
    formats = [
        str(m.get("format") or "").strip()
        for m in (release.get("media") or [])
        if str(m.get("format") or "").strip()
    ]
    return ", ".join(dict.fromkeys(formats)) or "Digital/CD"


def _picker_format_preference(release: dict[str, Any]) -> int:
    """Tie-break identical tracklists: Digital Media > CD > Vinyl > other."""
    formats = " ".join(
        str(m.get("format") or "").casefold()
        for m in (release.get("media") or [])
    )
    if any(token in formats for token in ("digital media", "digital", "download", "streaming", "file")):
        return 3
    if "cd" in formats:
        return 2
    if "vinyl" in formats or " lp" in f" {formats}" or '12"' in formats:
        return 1
    return 0


def _picker_group_editions(processed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse releases that differ only by PRESSING into one choice.

    The flyout exists to pick *content*, so two rows reading "12 tracks · UK ·
    2004" and "12 tracks · US · 2005" are the same download and the choice
    between them is noise — the reported "it pops up and asks for the specific
    release" when every candidate is identical in the only dimension that
    matters here.

    The representative kept for a group is its FIRST member, which the caller
    has already sorted Official-first-then-by-track-count, so the surviving row
    is the best of the group rather than an arbitrary one. ``edition_count`` is
    carried so the renderer can say how many were folded in.

    A release whose track count is **unknown** (0 / missing ``media``) is never
    merged: two releases we cannot count are not known to be the same, and
    folding them would hide a real choice behind a false equivalence.
    """
    grouped: list[dict[str, Any]] = []
    by_count: dict[int, dict[str, Any]] = {}

    for release in processed:
        count = int(release.get("track_count") or 0)
        if count <= 0:
            row = dict(release)
            row["edition_count"] = 1
            grouped.append(row)
            continue

        existing = by_count.get(count)
        if existing is None:
            row = dict(release)
            row["edition_count"] = 1
            by_count[count] = row
            grouped.append(row)
        else:
            existing["edition_count"] += 1

    return grouped


def _picker_tracklist_html(client: MusicBrainzHttpClient, release_id: str) -> str:
    import html as _html
    try:
        release = client.get_release(release_id, inc="media+recordings")
    except Exception as exc:
        logger.error("Tracklist fetch failed in release picker", release_id=release_id, error=str(exc))
        return "<div class='text-danger small'>Failed to load tracklist.</div>"
    if not release:
        return "<div class='text-muted small'>No tracklist available.</div>"

    rows = []
    for medium in release.get("media") or []:
        medium_format = str(medium.get("format") or "").strip()
        for track in medium.get("tracks") or []:
            number = str(track.get("number") or "").strip()
            title = str(track.get("title") or "?")
            prefix = f"<small class='text-muted'>{_html.escape(number)}.</small> " if number else ""
            rows.append(
                f"<div class='d-flex justify-content-between py-1 border-bottom border-secondary-subtle'>"
                f"<span class='small'>{prefix}{_html.escape(title)}</span>"
                f"<span class='small text-muted flex-shrink-0'>{_html.escape(medium_format)}</span>"
                f"</div>"
            )
    if not rows:
        return "<div class='text-muted small'>No tracklist available.</div>"
    return "".join(rows)


@mb_bp.route("/release-picker", methods=["GET"])
async def api_musicbrainz_release_picker() -> Any:
    """Slide-over release picker for a MusicBrainz release group."""
    from quart import render_template_string as _render

    client = _get_mb_client()
    release_id = (request.args.get("release_id") or "").strip()
    if release_id:
        return _picker_tracklist_html(client, release_id)

    rg_id = (request.args.get("rg_id") or "").strip()
    artist = (request.args.get("artist") or "").strip()
    album = (request.args.get("album") or "").strip()
    # Two callers share this slideover and want DIFFERENT actions off the same
    # list: the queue flow browses an edition to DOWNLOAD, and the album page's
    # Identifiers & Linking block browses an edition to LINK to.
    #
    # ⚠️ BOTH need a button, and the queue one was missing. The comment here used
    # to claim "the queue path auto-selects (one release, or every edition
    # sharing a track count) and is driven by the caller" — which was never true
    # for the general case. The JSON probe only auto-queues a group with exactly
    # ONE release, so any group with genuinely different editions opened this
    # flyout with the text "Select the exact version you want to queue:" and
    # NOTHING to click but Preview Tracks. That is the reported "it comes up with
    # an option to select a version, but the version can't be selected".
    #
    # ``mode=queue`` renders a button that queues THAT release; ``mode=select``
    # keeps the album page's link button (its handler lives on that page, so the
    # two actions must stay distinguishable).
    mode = (request.args.get("mode") or "").strip().lower()
    select_mode = mode == "select"
    queue_mode = mode == "queue"
    if not rg_id:
        return "<div class='alert alert-danger m-3'>Missing Release Group ID</div>", 400

    def _picker_lookup_failed() -> bool:
        try:
            from api_clients.musicbrainz_http import last_lookup_outcome

            return (
                str((last_lookup_outcome() or {}).get("outcome") or "")
                in _PICKER_FAILURE_OUTCOMES
            )
        except Exception:
            return False

    def _reset_picker_outcome() -> None:
        try:
            from api_clients.musicbrainz_http import clear_last_lookup_outcome

            clear_last_lookup_outcome()
        except Exception:
            pass

    _picker_failed = False
    try:
        _reset_picker_outcome()
        releases = client.browse_releases_for_group(rg_id, inc="media", limit=100)
        if not releases:
            # ⚠️ A FAILED BROWSE IS NOT "THIS GROUP HAS NO RELEASES".
            #
            # ``client.get()`` answers ``{}`` for a 503 / breaker drop / timeout
            # exactly as it does for an empty answer, so the fallback below ran
            # for an outage too: it spent a second rate-limited lookup resolving
            # the id, got nothing, and the page rendered "Found 0 release
            # versions" — the reported "it often shows 0 results". Read the
            # lookup outcome before deciding, and only treat an ANSWERED empty
            # browse as "the id may be a concrete release, resolve its group".
            _picker_failed = _picker_lookup_failed()
            if not _picker_failed:
                _reset_picker_outcome()
                release = client.get_release(rg_id, inc="release-groups")
                group_id = ((release or {}).get("release-group") or {}).get("id")
                if group_id:
                    _reset_picker_outcome()
                    releases = client.browse_releases_for_group(group_id, inc="media", limit=100)
                _picker_failed = not releases and _picker_lookup_failed()
    except Exception as exc:
        logger.error("Release picker browse failed", release_group_id=rg_id, error=str(exc))
        return "<div class='alert alert-danger m-3'>Failed to fetch releases from MusicBrainz.</div>", 500

    if _picker_failed and not releases:
        _retry_after = _picker_retry_after_seconds()
        if request.args.get("format", "").strip().lower() == "json":
            return jsonify({
                "releases": [],
                "count": 0,
                "error": "MusicBrainz is temporarily unavailable — try again shortly.",
                "retry_after": _retry_after,
            })
        # ⚠️ THE NOTICE IS A RETRY CONTRACT, NOT A DEAD END.
        #
        # The slide-over keeps itself open and re-checks on ``data-retry-after``
        # (main.js: ``releasePickerRetryDelay`` / ``showSlideOverRetrying``), so
        # a temporary MusicBrainz outage holds the picker in a "still trying"
        # state until the provider answers instead of making the user close and
        # re-open it. The attributes are what the client reads.
        #
        # Static notice: no template placeholders, so no render step is needed
        # (and the picker's own `_render` call stays the single one in this
        # function for the template tests that locate it by its call site).
        return (
            "<div class='alert alert-warning m-3 js-mb-retry' "
            "data-mb-retry='1' data-retry-after='"
            f"{_retry_after}'"
            ">"
            "<i class='bi bi-cloud-slash me-1'></i> "
            "MusicBrainz is temporarily unavailable — the release list could not "
            "be loaded. Try again in a moment."
            "</div>"
        )

    processed = []
    for rel in releases:
        processed.append({
            "id": rel.get("id"),
            "title": rel.get("title") or album,
            "status": rel.get("status") or "Official",
            "disambiguation": rel.get("disambiguation") or "",
            "country": rel.get("country") or "Global",
            "date": rel.get("date") or "Unknown Date",
            "track_count": _picker_total_tracks(rel),
            "format": _picker_formats(rel),
            "format_preference": _picker_format_preference(rel),
            "artist": artist,
        })

    processed.sort(
        key=lambda r: (
            str(r["status"]).lower() != "official",
            -r["track_count"],
            -r["format_preference"],
            str(r["date"]),
        )
    )

    if request.args.get("format", "").strip().lower() == "json":
        return jsonify({
            "releases": processed,
            "count": len(processed),
        })

    return await _render(
        """
        <div class="p-3">
          <p class="extra-small text-muted mb-3">
            Found <strong>{{ releases|length }}</strong> release version{{ 's' if releases|length != 1 else '' }}
            under <em>{{ album }}</em>.
            {% if select_mode %}
              Select the version this album should be linked to:
            {% else %}
              Select the exact version you want to queue:
            {% endif %}
          </p>

          <div class="d-flex flex-column gap-2">
            {% for rel in releases %}
              <div class="card border-secondary p-3 shadow-sm">
                <div class="d-flex align-items-start justify-content-between gap-2">
                  <div class="overflow-hidden">
                    <div class="fw-bold text-light extra-small text-truncate">
                      {{ rel.title }}
                      {% if rel.disambiguation %}
                        <span class="text-info fw-normal">({{ rel.disambiguation }})</span>
                      {% endif %}
                    </div>
                    <div class="text-muted extra-small mt-1 d-flex align-items-center gap-1 flex-wrap">
                      <span class="badge bg-secondary extra-small">{{ rel.status }}</span>
                      <span>{{ rel.format }}</span> &bull; <span>{{ rel.country }}</span> &bull; <span>{{ rel.date }}</span>
                    </div>
                  </div>
                  <span class="badge bg-success-subtle text-success border border-success-subtle extra-small flex-shrink-0">
                    <i class="bi bi-music-note-beamed me-1"></i>{{ rel.track_count }} tracks
                  </span>
                </div>

                <div class="d-flex align-items-center justify-content-between mt-3 pt-2 border-top border-secondary">
                  <button type="button" class="btn btn-sm btn-outline-info" onclick="toggleReleaseTracklistPreview('{{ rel.id }}')">
                    <i class="bi bi-list-ul"></i> Preview Tracks
                  </button>
                  {% if select_mode %}
                  <button type="button" class="btn btn-sm btn-success ms-auto js-pick-release"
                          data-release-id="{{ rel.id }}" data-release-title="{{ rel.title }}">
                    <i class="bi bi-check2-circle"></i> Use this release
                  </button>
                  {% elif queue_mode %}
                  {# Server-rendered, so it cannot be bound at load time — main.js
                     delegates from the document, the same way album_detail.js
                     handles .js-pick-release. The artist rides along because the
                     queue POST needs it and the slide-over has no other source. #}
                  <button type="button" class="btn btn-sm btn-success ms-auto js-queue-release"
                          data-release-id="{{ rel.id }}"
                          data-release-title="{{ rel.title }}"
                          data-release-artist="{{ artist }}">
                    <i class="bi bi-download"></i> Queue this version
                  </button>
                  {% endif %}
                      {% if rel.edition_count > 1 %}
                      <span class="badge bg-secondary extra-small flex-shrink-0 me-auto ms-2" title="Editions with this same track count were folded into one choice">
                        <i class="bi bi-collection"></i> {{ rel.edition_count }} editions
                      </span>
                      {% endif %}
                </div>

                <div id="preview-rel-{{ rel.id }}" class="mt-2 d-none extra-small text-muted border-top border-secondary pt-2"></div>
              </div>
            {% endfor %}
          </div>
        </div>
        """,
        releases=_picker_group_editions(processed),
        album=album,
        artist=artist,
        select_mode=select_mode,
        queue_mode=queue_mode,
    )


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/releases/active
# ---------------------------------------------------------------------------

@mb_bp.route("/releases/active", methods=["GET"])
def api_get_active_releases() -> Any:
    try:
        with db_session() as session:
            result = session.execute(text("SELECT * FROM musicbrainz_releases WHERE status != 'finalized' ORDER BY created_at DESC LIMIT 50"))
            rows = result.fetchall()
        return jsonify({"success": True, "releases": [dict(r._mapping) for r in rows]})
    except Exception as exc:
        logger.error("Failed to get active releases", error=str(exc))
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/download
# ---------------------------------------------------------------------------

@mb_bp.route("/download", methods=["POST"])
async def api_musicbrainz_download() -> Any:
    """Initiate a managed download from a MusicBrainz release."""
    data = (await request.get_json(silent=True)) or {}
    release_id = str(data.get("release_id") or "").strip()
    release_title = str(data.get("release_title") or "").strip()
    artist = str(data.get("artist") or "").strip()
    method = str(data.get("method") or "").strip().lower()
    persistent_search = bool(data.get("persistent_search", False))
    session_id = data.get("session_id")
    queue_items_only = bool(data.get("queue_items_only", False))

    if not all([release_id, release_title, artist]):
        return jsonify({"error": "Missing required parameters"}), 400

    try:
        method, method_error = _normalize_download_method(
            method,
            default_method="slskd",
            context=f"MusicBrainz release {release_id}",
        )
        if method_error:
            return jsonify({"error": method_error}), 400

        result = start_release_download(
            release_id,
            release_title,
            artist,
            method=method,
            create_folder_group=not queue_items_only,
        )

        if not result.get("success"):
            logger.warning(
                "start_release_download failed — falling back to simple queue add",
                release_id=release_id, error=result.get("error"),
            )

            # The managed path failed, but the RELEASE is still known.  Queue its
            # tracks individually when the tracklist can be fetched, so each row
            # carries its OWN artist instead of stamping the release artist onto
            # every track — on a Various-Artists compilation the single-row
            # fallback labelled every download "Various Artists".
            _fallback_ids: list[int] = []
            _fallback_reason: str | None = None
            _mb_tracks: list[Any] = []
            try:
                from services.enrichment.musicbrainz_service import (
                    fetch_musicbrainz_release_metadata,
                )
                from services.queue.queue_processing_service import (
                    add_release_tracks_to_queue_detailed,
                )
                from services.downloads.download_completion_service import (
                    _album_level_mb_fields,
                )

                _mb_release = fetch_musicbrainz_release_metadata(release_id)
                _mb_tracks = (_mb_release or {}).get("tracks") or []
                if _mb_tracks:
                    _fallback = add_release_tracks_to_queue_detailed(
                        release_id,
                        _mb_tracks,
                        artist,
                        release_title,
                        album_artist=artist,
                        queue_source="soulseek",
                        year=(_mb_release or {}).get("release_year"),
                        album_metadata=_album_level_mb_fields(_mb_release or {}),
                    )
                    _fallback_ids = list(_fallback.get("queue_ids") or [])
                    _fallback_reason = _fallback.get("reason")
            except Exception as _fallback_exc:
                logger.warning(
                    "Per-track fallback queue failed — using single-row fallback",
                    release_id=release_id,
                    error=str(_fallback_exc),
                )

            if not _fallback_ids:
                # No tracklist available (offline, or every track already owned):
                # keep the previous single-row behaviour so the download can
                # still be attempted.
                add_result = queue_add({
                    "artist": artist,
                    "title": release_title,
                    "album": release_title,
                    "source": "soulseek",
                })
                if not add_result.get("success"):
                    return jsonify({"error": add_result.get("error") or result.get("error", "Download failed")}), 500

                queue_id = (add_result.get("item") or {}).get("id")
                return jsonify({
                    "success": True,
                    "tracking_id": queue_id,
                    "message": f"Download queued for {release_title} (Fallback search)",
                    "persistent_search": persistent_search,
                    "session_id": session_id,
                }), 201

            return jsonify({
                "success": True,
                "tracking_id": _fallback_ids[0],
                "queue_ids": _fallback_ids,
                "queued": True,
                "queued_tracks": len(_fallback_ids),
                "total_tracks": len(_mb_tracks),
                "reason": _fallback_reason,
                "message": (
                    f"Download queued for {release_title} "
                    f"({len(_fallback_ids)} track(s), fallback search)"
                ),
                "persistent_search": persistent_search,
                "session_id": session_id,
            }), 201

        tracking_id = result.get("mb_release_db_id")
        queued_tracks = int(result.get("queue_items_created") or 0)

        if not tracking_id and result.get("queue_ids"):
            tracking_id = result.get("queue_ids")[0]

        # Nothing queued is NOT success. Previously this reported success:True
        # and "(0 tracks)", so the UI showed a green "Queued" toast for a
        # release the user already owned or had already queued.
        #
        # Deliberately HTTP 200, not 4xx: ``api.postJson`` in the rebuilt UI
        # throws on any non-2xx status, which would collapse the specific
        # reason ("already in your library" vs "already queued") into one
        # generic "HTTP 400" error. A 200 with queued:false lets the caller
        # show the right message.
        if not queued_tracks:
            reason = result.get("queue_reason") or "nothing_queued"
            message = result.get("queue_message") or f"Nothing to queue for {release_title}."
            logger.warning(
                "Download request queued no tracks",
                release_id=release_id,
                reason=reason,
                skipped=result.get("queue_skipped"),
            )
            return jsonify({
                "success": False,
                "queued": False,
                "tracking_id": None,
                "reason": reason,
                "message": message,
                "error": message,
                "total_tracks": int(result.get("total_tracks") or 0),
                "queued_tracks": 0,
                "skipped": result.get("queue_skipped") or {},
                "persistent_search": persistent_search,
                "session_id": session_id,
            }), 200

        try:
            from services.queue.queue_signal import signal_new_item
            signal_new_item()
        except Exception:
            pass

        return jsonify({
            "success": True,
            "queued": True,
            "tracking_id": tracking_id,
            "message": f"Download queued for {release_title} ({queued_tracks} tracks)",
            "total_tracks": queued_tracks,
            "queued_tracks": queued_tracks,
            "persistent_search": persistent_search,
            "session_id": session_id,
        }), 201

    except Exception as exc:
        logger.error("Download endpoint error", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# LINKING HELPERS & ROUTE
# ---------------------------------------------------------------------------

def _normalise_track_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", (str(value or "").lower()))


#: Form-field id -> the ``tracks`` COLUMN it is stored in.
#:
#: "Lookup MBID for selected" reuses the album-level proposal engine, which
#: speaks in FORM FIELD ids (``album_recordlabel``). Writing those as SQL column
#: names would fail, so the translation lives here rather than being duplicated
#: at the call site. Only the fields a release actually owns are listed; the
#: identity ids are written explicitly and deliberately omitted from this map.
_MB_ALBUM_FIELD_COLUMNS: dict[str, str] = {
    "album_title": "album",
    "album_artist": "album_artist",
    "album_release_title": "release_title",
    "album_originalyear": "originalyear",
    "release_year": "release_year",
    "album_type": "releasetype",
    "album_recordlabel": "recordlabel",
    "album_catalognumber": "catalognumber",
    "album_barcode": "barcode",
    "album_releasedate": "releasedate",
    "album_media": "media",
    "album_disctotal": "disctotal",
    "album_tracktotal": "tracktotal",
    "album_releasecountry": "releasecountry",
    "album_releasestatus": "releasestatus",
    "album_originaldate": "originaldate",
    "album_script": "script",
    "album_asin": "asin",
    "album_language": "language",
    "album_discsubtitle": "discsubtitle",
    "album_genres": "genres",
    # ⚠️ ``artist_mbid`` IS DELIBERATELY ABSENT. It maps to
    # ``musicbrainz_albumartistid``, which is an IDENTITY column: a metadata read
    # must never re-point a row's album-artist id. The caller writes the ids it
    # was asked to apply, explicitly, and nothing else touches them.
}


def _mb_album_column_map() -> dict[str, str]:
    """Form field id -> ``tracks`` column, for the album-level apply."""
    return dict(_MB_ALBUM_FIELD_COLUMNS)


def _match_release_tracklist(
    local_tracks: list[dict[str, Any]],
    mb_tracks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pair local rows with a MusicBrainz release's tracks.

    Position first — ``(disc, track)``, with disc 1 as the fallback for a row
    that carries no disc — then the normalised title. The matched entry carries
    the MusicBrainz track's own metadata as well as its recording id, because a
    caller applying a release to a SELECTION needs to write the title/number
    the release gives, not just the MBID.
    """
    by_position: dict[tuple[int, int], dict[str, Any]] = {}
    by_title: dict[str, list[dict[str, Any]]] = {}
    for track in mb_tracks:
        if not (track.get("recording_mbid") or "").strip():
            continue
        position = track.get("position")
        if isinstance(position, int) and position > 0:
            try:
                disc = int(track.get("disc") or 1)
            except (TypeError, ValueError):
                disc = 1
            by_position.setdefault((disc, position), track)
        title_key = _normalise_track_key(track.get("title"))
        if title_key:
            by_title.setdefault(title_key, []).append(track)

    matched: list[dict[str, Any]] = []
    for track in local_tracks:
        target = None
        try:
            position = int(track.get("track_number"))
        except (TypeError, ValueError):
            position = None
        try:
            disc = int(track.get("disc_number") or 1)
        except (TypeError, ValueError):
            disc = 1
        if position is not None and position > 0:
            if disc != 1:
                target = by_position.get((disc, position))
            else:
                target = by_position.get((1, position))
        if not target:
            title_key = _normalise_track_key(track.get("title"))
            candidates = by_title.get(title_key) or []
            if candidates:
                target = candidates[0]
        if not target or not (target.get("recording_mbid") or "").strip():
            continue
        matched.append({
            "track_id": track.get("id"),
            "title": track.get("title"),
            "recording_mbid": target["recording_mbid"],
            # The release's own values, for callers applying metadata.
            "mb_title": str(target.get("title") or "").strip(),
            "mb_track_number": (
                str(target.get("number") or "").strip()
                or str(target.get("position") or "")
            ),
            "mb_disc": target.get("disc"),
        })
    return matched


@mb_bp.route("/link-album-mbids", methods=["POST"])
async def api_link_album_mbids() -> Any:
    """Link local tracks to a MusicBrainz release.

    Two callers, one implementation:

    * the album-wide "Auto-Link MBIDs" button (no ``track_ids``) resolves the
      UNLINKED rows against the release and writes only the recording id;
    * "Lookup MBID for Selected" (``track_ids`` + ``apply_metadata``) re-binds
      ONLY the selected rows to the chosen release AND writes the release's
      per-track metadata (title, track/disc number, recording/release ids) for
      those rows. This is the reported "it attaches the MBID but does not
      update the metadata for the tracks".
    """
    data = (await request.get_json(silent=True)) or {}
    artist = str(data.get("artist") or "").strip()
    album = str(data.get("album") or "").strip()
    release_id = str(data.get("release_id") or "").strip()
    release_group_id = str(
        data.get("release_group_mbid") or data.get("release_group_id") or ""
    ).strip()
    track_ids = [
        str(t).strip() for t in (data.get("track_ids") or []) if str(t).strip()
    ]
    apply_metadata = bool(data.get("apply_metadata"))

    if not artist or not album:
        return jsonify({"success": False, "error": "artist and album are required"}), 400
    if apply_metadata and not track_ids:
        # A metadata overwrite is only ever safe scoped to an explicit
        # selection; without ids it would rewrite the whole album's titles and
        # numbers from one member's lookup.
        return jsonify({
            "success": False,
            "error": "track_ids is required when apply_metadata is set",
        }), 400

    mb_tracks: list[dict[str, Any]] = []
    release_title = album
    media: list[Any] = []
    release_detail: dict[str, Any] = {}
    if release_id and re.fullmatch(MUSICBRAINZ_UUID_RE, release_id):
        try:
            release = _get_mb_client().get_release(release_id, inc="recordings", timeout=15)
        except Exception as exc:
            logger.warning("Could not fetch release for MBID linking", release_id=release_id, error=str(exc))
            release = {}
        release_detail = release or {}
        release_title = str(release.get("title") or album)
        media = list(release.get("media") or [])
        for medium in media:
            disc = medium.get("position") or 1
            for track in medium.get("tracks") or []:
                recording = track.get("recording") or {}
                mb_tracks.append({
                    "position": track.get("position"),
                    "number": track.get("number"),
                    "disc": disc,
                    "title": str(track.get("title") or "").strip(),
                    "length": track.get("length"),
                    "recording_mbid": str(recording.get("id") or "").strip(),
                })
    multi_disc = len(media) > 1

    try:
        with db_session() as session:
            rows = session.execute(
                text("""
                    SELECT id, title, track_number, disc_number,
                           musicbrainz_trackid, recording_mbid
                    FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                    ORDER BY COALESCE(disc_number, '1'), track_number
                """),
                {"artist": artist, "album": album},
            ).fetchall()
            local_tracks = [dict(r._mapping) for r in rows]
    except Exception as exc:
        logger.error("Failed to load local tracks for linking", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500

    selected = set(track_ids)
    candidates = [
        t for t in local_tracks
        if not selected or str(t.get("id")) in selected
    ]
    if not apply_metadata:
        candidates = [
            t for t in candidates
            if not (t.get("musicbrainz_trackid") or t.get("recording_mbid"))
        ]

    if not candidates:
        return jsonify({
            "success": True,
            "linked": 0,
            "matched": [],
            "metadata_applied": apply_metadata,
            "message": (
                "No selected tracks to update."
                if track_ids and apply_metadata
                else "All tracks already have Recording IDs."
            ),
        })

    if not mb_tracks:
        return jsonify({
            "success": False,
            "error": "No MusicBrainz release tracklist available — select a release first.",
        })

    matched: list[dict[str, Any]] = []
    linked = 0
    # ⭐⭐ THE SELECTION GETS THE RELEASE'S ALBUM-LEVEL FIELDS TOO.
    #
    # This used to write the recording id, title, track/disc number and the
    # three MBIDs — and nothing else. "Lookup MBID for selected" therefore bound
    # the rows to a release while leaving year, release type, label, catalogue
    # number, barcode and genres as they were, so the page still looked wrong
    # after a successful match. The user's report: "while this selects the
    # release and assigns the MBID, it should also add all metadata from that
    # release to the tracks that are selected".
    #
    # The album-level values come from the SAME proposal engine the album page
    # uses (``propose_album_metadata``), so a selection and a full-album apply
    # can never disagree about what a release's metadata is.
    _album_level_updates: dict[str, Any] = {}
    if apply_metadata:
        try:
            from services.metadata.metadata_proposal_service import (
                album_level_values_from_release,
            )

            _values = album_level_values_from_release(
                artist, album, release_id or release_group_id,
                release_group_mbid=release_group_id,
            )
            _columns = _mb_album_column_map()
            for form_field, value in (_values or {}).items():
                column = _columns.get(str(form_field))
                if not column:
                    continue
                # ⚠️ NEVER write the identity ids here. They are set explicitly
                # above from the ids the caller chose; letting a metadata read
                # overwrite them would silently re-point the selection.
                if column in {
                    "musicbrainz_albumid", "musicbrainz_album_mbid",
                    "musicbrainz_releasegroupid", "musicbrainz_albumartistid",
                }:
                    continue
                # An empty value means "MusicBrainz says nothing", which must not
                # blank a field the user already has.
                if value is None or str(value).strip() == "":
                    continue
                _album_level_updates[column] = value
        except Exception as exc:
            logger.debug(
                "Selected-track album-level metadata unavailable",
                artist=artist, album=album, error=str(exc),
            )

    try:
        with db_session() as session:
            for track in _match_release_tracklist(candidates, mb_tracks):
                assigns = [
                    "musicbrainz_trackid = :mbid",
                    "recording_mbid = :mbid",
                ]
                params: dict[str, Any] = {
                    "mbid": track["recording_mbid"],
                    "id": track["track_id"],
                }
                if apply_metadata:
                    # ⭐ The release's own metadata, for the SELECTED rows only.
                    # Without this the lookup bound the row to a release while
                    # leaving its old title/number — the reported "it attaches
                    # the MBID but does not update the metadata".
                    if track.get("mb_title"):
                        assigns.append("title = :title")
                        params["title"] = track["mb_title"]
                    if track.get("mb_track_number"):
                        assigns.append("track_number = :track_number")
                        params["track_number"] = track["mb_track_number"]
                    # A single-disc release must not gain a bogus disc "1"
                    # (the reported disc-1 split); only a genuine multi-disc
                    # release writes the medium position.
                    if multi_disc and track.get("mb_disc") is not None:
                        assigns.append("disc_number = :disc_number")
                        params["disc_number"] = str(track["mb_disc"])
                    if release_id:
                        # BOTH spellings, like the album-wide fan-out: the page
                        # reads ``_mbid`` and album_identity reads ``albumid``.
                        assigns.append("musicbrainz_album_mbid = :release_id")
                        assigns.append("musicbrainz_albumid = :release_id")
                        params["release_id"] = release_id
                    if release_group_id:
                        assigns.append("musicbrainz_releasegroupid = :release_group_id")
                        params["release_group_id"] = release_group_id
                    # Album-level fields, scoped to the same selection.
                    for column, value in _album_level_updates.items():
                        key = f"al_{column}"
                        assigns.append(f"{column} = :{key}")
                        params[key] = value
                session.execute(
                    text(
                        f"UPDATE tracks SET {', '.join(assigns)} WHERE id = :id"
                    ),
                    params,
                )
                matched.append(track)
                linked += 1
    except Exception as exc:
        logger.error("Failed to link MBIDs", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500

    if apply_metadata and matched:
        ids = [str(m.get("track_id") or "") for m in matched if m.get("track_id")]
        try:
            from services.scanning.reconciliation import (
                mark_local_tags_written_for_track_ids,
            )

            mark_local_tags_written_for_track_ids(ids)
        except Exception as exc:
            logger.debug("Selection metadata authority stamp failed", error=str(exc))
        try:
            # ONE file pass for the batch, sharing the bulk-edit writer, so the
            # audio tags (and therefore Navidrome) follow the rows.
            from routes.track_routes import _start_bulk_file_sync

            _start_bulk_file_sync(ids)
        except Exception as exc:
            logger.warning("Selected-track file sync failed", error=str(exc))

    message = (
        f"Matched {linked} of {len(candidates)} selected track(s) to “{release_title}”."
        if apply_metadata
        else f"Linked {linked} of {len(candidates)} tracks on “{release_title}”."
    )
    return jsonify({
        "success": True,
        "linked": linked,
        "matched": matched,
        "release_title": release_title,
        "metadata_applied": apply_metadata,
        "message": message,
    })


# ---------------------------------------------------------------------------
# GET /api/musicbrainz/downloads
# ---------------------------------------------------------------------------

@mb_bp.route("/downloads", methods=["GET"])
def api_musicbrainz_downloads() -> Any:
    """List MusicBrainz release downloads with progress."""
    try:
        with db_session() as session:
            result = session.execute(text("""
                SELECT id, release_id, release_title, artist, method, status,
                       created_at, updated_at
                FROM musicbrainz_releases
                WHERE status != 'removed'
                ORDER BY created_at DESC
                LIMIT 100
            """))
            rows = result.fetchall()

            downloads = []
            for row in rows:
                release_db_id = row[0]
                release_id = row[1]

                counts = session.execute(text("""
                    SELECT COUNT(*) AS total,
                           SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                           SUM(CASE WHEN status IN ('downloading', 'in_progress') THEN 1 ELSE 0 END) AS downloading,
                           SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
                    FROM download_queue
                    WHERE release_id = :rid
                """), {"rid": release_id}).fetchone()

                total_tracks = int(counts[0] or 0)
                completed_tracks = int(counts[1] or 0)
                downloading_tracks = int(counts[2] or 0)
                failed_tracks = int(counts[3] or 0)

                downloads.append({
                    "id": release_db_id,
                    "release_id": release_id,
                    "release_title": row[2],
                    "artist": row[3],
                    "method": row[4],
                    "status": _frontend_status(row[5]),
                    "created_at": row[6].isoformat() if row[6] else None,
                    "updated_at": row[7].isoformat() if row[7] else None,
                    "total_tracks": total_tracks,
                    "completed_tracks": completed_tracks,
                    "downloading_tracks": downloading_tracks,
                    "failed_tracks": failed_tracks,
                })

        return jsonify({"downloads": downloads})
    except Exception as exc:
        logger.error("Failed to list downloads", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# POST /api/musicbrainz/download/<id>/retry
# ---------------------------------------------------------------------------

@mb_bp.route("/download/<int:download_id>/retry", methods=["POST"])
def api_musicbrainz_retry(download_id: int) -> Any:
    """Retry a failed MusicBrainz release download."""
    try:
        with db_session() as session:
            result = session.execute(text("""
                SELECT release_id FROM musicbrainz_releases WHERE id = :id
            """), {"id": download_id})
            row = result.fetchone()
            if not row:
                return jsonify({"error": "Download not found"}), 404

            release_id = row[0]

            session.execute(text("""
                UPDATE musicbrainz_releases
                SET status = 'active', updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
            """), {"id": download_id})

            session.execute(text("""
                UPDATE download_queue
                SET status = 'queued', failure_reason = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE release_id = :rid AND status IN ('failed', 'error', 'unmatched')
            """), {"rid": release_id})

        try:
            from services.queue.queue_signal import signal_new_item
            signal_new_item()
        except Exception:
            pass

        return jsonify({"success": True, "message": "Download retry initiated"})
    except Exception as exc:
        logger.error("Failed to retry download", download_id=download_id, error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# DELETE /api/musicbrainz/download/<id>
# ---------------------------------------------------------------------------

@mb_bp.route("/download/<int:download_id>", methods=["DELETE"])
def api_musicbrainz_remove(download_id: int) -> Any:
    """Remove a MusicBrainz release download from tracking."""
    try:
        with db_session() as session:
            session.execute(text("""
                UPDATE musicbrainz_releases
                SET status = 'removed', updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
            """), {"id": download_id})

        return jsonify({"success": True})
    except Exception as exc:
        logger.error("Failed to remove download", download_id=download_id, error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# GET  /api/musicbrainz/cache/stats
# POST /api/musicbrainz/cache/clear
# ---------------------------------------------------------------------------

@mb_bp.route("/cache/stats", methods=["GET"])
def api_musicbrainz_cache_stats() -> Any:
    """Shared MusicBrainz cache size, lookup accounting and breaker state."""
    try:
        from api_clients import musicbrainz_cache_store as cache_store
        from api_clients.musicbrainz_http import (
            circuit_drop_count,
            circuit_remaining_seconds,
            lookup_stats_snapshot,
        )

        return jsonify({
            "success": True,
            "cache": cache_store.stats(),
            "lookups": lookup_stats_snapshot(reset=False),
            "breaker": {
                "remaining_seconds": round(
                    float(circuit_remaining_seconds() or 0.0), 1
                ),
                "drops": int(circuit_drop_count() or 0),
            },
        })
    except Exception as exc:
        logger.error("Failed to read MusicBrainz cache stats", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500


@mb_bp.route("/cache/clear", methods=["POST"])
def api_musicbrainz_cache_clear() -> Any:
    """Drop the shared MusicBrainz lookup cache.

    ``musicbrainz_cache_store.clear_all()`` removes the shared rows, so every
    process stops seeing them. Process-local LRUs in OTHER processes are not
    reachable from here and age out on their own (entries expire / are evicted);
    this process's LRUs are cleared immediately too.
    """
    try:
        from api_clients import musicbrainz_cache_store as cache_store
        from api_clients.musicbrainz_http import MusicBrainzHttpClient

        removed = cache_store.clear_all()
        try:
            MusicBrainzHttpClient(enabled=True).clear_caches()
        except Exception:
            pass
        return jsonify({"success": True, "removed": int(removed)})
    except Exception as exc:
        logger.error("Failed to clear MusicBrainz cache", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
