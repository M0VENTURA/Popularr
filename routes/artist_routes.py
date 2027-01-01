"""Artist-related API routes.

Handles:
- Artist corrections (merge, rename).
- Missing release detection and import.
- Artist metadata display.
"""

from __future__ import annotations

import asyncio
from typing import Any

from quart import Blueprint, request, jsonify, Response
import structlog
from sqlalchemy import text

from routes.utils import json_response as _json_response
from services.metadata import artist_service as corrections
from services.metadata.artist_service import DISC_NUMBER_INCONSISTENT_SQL
from services.metadata.release_service import get_cached_missing_releases
from services.metadata.artist_scan_service import (
    get_missing_releases as scan_get_missing_releases,
    import_release as scan_import_release,
    scan_all_missing_releases as scan_all_missing,
    add_artist as scan_add_artist,
    fetch_missing_release_tracklist,
)
from services.metadata import artist_metadata_service as metadata
from services.metadata import artist_alias_service as alias_service
from services.popularity.popularity_report_service import (
    build_popularity_report,
    ensure_playlist_index,
    popularity_report_filename,
)
from services.enrichment.musicbrainz_service import get_shared_mb_client
from db.engine import db_session
from helpers.artist_sort import artist_sort_sql

logger = structlog.get_logger(__name__)
artist_bp = Blueprint("artist", __name__)


# =============================
# PLAYLIST EXCLUSION
# =============================
#
# "Exclude this artist from Playlists" (artist page → ⋮) and the matching
# manager in Config → Playlists are two views of ONE list,
# ``playlists.excluded_artists`` in config.yaml. Both go through these
# endpoints so they cannot disagree about the stored shape.
#
# ⚠️ THE WRITE IS A READ-MODIFY-WRITE OF THE WHOLE CONFIG FILE. That is what
# ``save_partial_config`` does (deep-merge into the on-disk config), and it is
# why the toggle is a single small request rather than a full config POST from
# the artist page — the artist page has no business submitting the entire
# settings document, and doing so would clobber any concurrent Config edit.
# ``save_partial_config`` re-reads from DISK on every call, so the two pages
# cannot lose each other's changes to a stale cache.


@artist_bp.route("/api/artist/playlist-exclusion", methods=["GET"])
async def api_get_playlist_exclusions() -> Any:
    """Every artist excluded from generated playlists."""
    from helpers.config_helpers import (
        get_excluded_playlist_artists,
        is_artist_excluded_from_playlists,
    )

    artist = (request.args.get("artist") or "").strip()
    try:
        return jsonify(
            {
                "success": True,
                "artists": sorted(get_excluded_playlist_artists()),
                "excluded": (
                    is_artist_excluded_from_playlists(artist) if artist else None
                ),
            }
        )
    except Exception as exc:
        logger.error("Failed to read playlist exclusions", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500


@artist_bp.route("/api/artist/playlist-exclusion", methods=["POST"])
async def api_set_playlist_exclusions() -> Any:
    """Replace the excluded-artist list, or toggle ONE artist.

    Body:
        ``{"artists": ["A", "B"]}`` — replace the whole list (Config manager).
        ``{"artist": "A", "excluded": true}`` — toggle one (artist page).

    Replacing is the Config page's contract: its manager renders every entry
    and a removal has to be able to remove the LAST one, which an
    add-only/remove-only endpoint cannot express.
    """
    from helpers.config_helpers import (
        get_excluded_playlist_artists,
        set_excluded_playlist_artists,
    )

    payload = (await request.get_json(silent=True)) or {}

    try:
        if "artists" in payload:
            raw = payload.get("artists")
            if not isinstance(raw, list):
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": "`artists` must be a list of artist names",
                        }
                    ),
                    400,
                )
            # Preserve the DISPLAY form the user actually typed, but the set
            # operation must be casefold-insensitive so "Candlemass" and
            # "candlemass" cannot both be stored.
            seen: dict[str, str] = {}
            for value in raw:
                display = str(value or "").strip()
                key = display.casefold()
                if key and key not in seen:
                    seen[key] = display
            ok = set_excluded_playlist_artists(list(seen.values()))
        elif "artist" in payload:
            artist = str(payload.get("artist") or "").strip()
            if not artist:
                return (
                    jsonify({"success": False, "error": "`artist` is required"}),
                    400,
                )
            key = artist.casefold()
            # Read the DISPLAY forms back so a toggle does not rewrite every
            # other entry into the normalised (casefolded) form.
            current = [a for a in get_excluded_playlist_artists() if a != key]
            if bool(payload.get("excluded", True)):
                current.append(artist)
            ok = set_excluded_playlist_artists(current)
        else:
            return (
                jsonify(
                    {
                        "success": False,
                        "error": "send either `artists` (replace) or `artist`+`excluded` (toggle)",
                    }
                ),
                400,
            )

        if not ok:
            return (
                jsonify(
                    {
                        "success": False,
                        "error": "Could not write playlist exclusions to config.yaml",
                    }
                ),
                500,
            )

        artists = sorted(get_excluded_playlist_artists())
        logger.info("Playlist exclusions updated", count=len(artists))
        return jsonify({"success": True, "artists": artists})
    except Exception as exc:
        logger.error("Failed to set playlist exclusions", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500


# =============================
# CORRECTIONS
# =============================
#
# ⚠️ EVERY HANDLER BELOW OFFLOADS TO A THREAD. The ``corrections.*`` service
# functions are SYNCHRONOUS and expensive: they resolve MusicBrainz ids, rewrite
# audio-file tags for every track of an album, and delete files. Running them on
# the event loop stalled the whole hypercorn worker for the duration, so every
# OTHER request in that worker timed out — the reported "timeouts whenever I
# perform the corrections".

@artist_bp.route("/api/artist/corrections/delete-track", methods=["POST"])
async def api_artist_corrections_delete_track() -> Any:
    import asyncio

    payload = (await request.get_json(silent=True)) or {}

    return _json_response(
        await asyncio.to_thread(
            corrections.delete_track,
            track_id=payload.get("track_id", ""),
            delete_file=payload.get("delete_file", True),
        )
    )


@artist_bp.route("/api/artist/corrections/clear-disc-number", methods=["POST"])
async def api_artist_corrections_clear_disc_number() -> Any:
    import asyncio

    payload = (await request.get_json(silent=True)) or {}
    data, code = await asyncio.to_thread(
        corrections.clear_disc_number,
        artist=payload.get("artist", ""),
        album=payload.get("album", ""),
        force=payload.get("force_clear", False),
    )
    return jsonify(data), code


@artist_bp.route("/api/artist/corrections/apply-album-mbid", methods=["POST"])
async def api_artist_corrections_apply_album_mbid() -> Any:
    import asyncio

    payload = (await request.get_json(silent=True)) or {}
    data, code = await asyncio.to_thread(corrections.apply_album_mbid, payload)
    return jsonify(data), code


@artist_bp.route("/api/artist/corrections/merge-albums", methods=["POST"])
async def api_artist_corrections_merge_albums() -> Any:
    import asyncio

    payload = (await request.get_json(silent=True)) or {}
    data, code = await asyncio.to_thread(
        corrections.merge_albums,
        artist=payload.get("artist", ""),
        source_albums=payload.get("source_albums", []),
        canonical_name=payload.get("canonical_name", ""),
    )
    return jsonify(data), code


@artist_bp.route("/api/artist/corrections-albums")
def api_artist_corrections_albums() -> Any:
    artist = request.args.get("artist")
    data, code = corrections.get_correction_albums(artist or "")
    return jsonify(data), code


# The artist-list badge query, at module level so it can be executed verbatim in
# tests. It is GRAIN-SENSITIVE: the disc predicate is defined per ALBUM, but this
# endpoint reports per ARTIST, so that rule runs in an inner per-album group and is
# rolled up with SUM(). Applying it to the artist-level group directly would
# compare "has any track with a disc value" against "has any track without"
# across the artist's whole catalogue — true for anyone owning both a multi-disc
# and a single-disc release — and would report THOSE artists as broken.
#
# ⚠️ GRAIN MIXING IS DELIBERATE, and pinned by a test: ``disc_inconsistent_count``
# counts ALBUMS (a per-track disc number is meaningless — see the note on the
# shared predicate), while ``mbid_inconsistent_count`` and ``missing_tracks_count``
# keep counting TRACKS exactly as they always did. Those two were NOT part of the
# reported defect, so their numbers must not change.
ARTIST_CORRECTIONS_SQL = f"""
    SELECT
        artist_key,
        artist_name,
        SUM(album_disc_inconsistent) AS disc_inconsistent_count,
        SUM(album_mbid_missing) AS mbid_inconsistent_count,
        SUM(album_missing_tracks) AS missing_tracks_count
    FROM (
        SELECT
            LOWER(REGEXP_REPLACE(
                COALESCE(NULLIF(album_artist, ''), artist),
                '(\\s+[\\[\\(]?\\s*(feat\\.?|ft\\.?|featuring)\\s+.*?[\\]\\)]?$)',
                '',
                'i'
            )) AS artist_key,
            COALESCE(NULLIF(album_artist, ''), artist) AS artist_name,
            0 AS duplicate_track_count,
            CASE WHEN {DISC_NUMBER_INCONSISTENT_SQL}
                 THEN 1 ELSE 0 END AS album_disc_inconsistent,
            COUNT(*) FILTER (WHERE mbid IS NULL OR mbid = '') AS album_mbid_missing,
            COUNT(*) FILTER (WHERE file_path IS NULL OR file_path = '') AS album_missing_tracks
        FROM tracks
        GROUP BY artist_key, artist_name, album
    ) per_album
    GROUP BY artist_key, artist_name
    HAVING
        SUM(album_disc_inconsistent) > 0
        OR SUM(album_mbid_missing) > 0
        OR SUM(album_missing_tracks) > 0
"""


#: MusicBrainz missing tracks are a different question from a missing FILE.
#: ``missing_tracks_count`` above is "track rows with no file_path"; this query
#: counts the persisted MB gaps, split into bonus/extra cuts and genuine
#: in-album gaps. Bonus-only artists get a green label and are NOT "needs
#: fixing"; a real gap still flags them.
ARTIST_MISSING_MB_SQL = """
    SELECT
        LOWER(artist_name) AS artist_key,
        MIN(artist_name) AS artist_name,
        SUM(CASE WHEN COALESCE(is_bonus, FALSE) THEN 1 ELSE 0 END)
            AS bonus_tracks_count,
        SUM(CASE WHEN COALESCE(is_bonus, FALSE) THEN 0 ELSE 1 END)
            AS missing_mb_tracks_count
    FROM missing_album_tracks
    WHERE COALESCE(ignored, FALSE) = FALSE
    GROUP BY LOWER(artist_name)
"""


def _merge_artist_missing_mb_counts(
    corrections_out: dict[str, dict[str, Any]],
    mb_rows: list[Any],
) -> None:
    """Merge the persisted MB-gap counts into the per-artist entries.

    Bonus/extra cuts are stored so the page can show a GREEN label, but they
    do NOT set ``needs_correction``; a genuine in-album gap
    (``missing_mb_tracks_count``) still does.
    """
    for row in mb_rows:
        row_dict = dict(row._mapping)
        key = str(row_dict.get("artist_key") or "").strip().lower()
        if not key:
            continue
        entry = corrections_out.setdefault(
            key,
            {
                "needs_correction": False,
                "duplicate_track_count": 0,
                "disc_inconsistent_count": 0,
                "mbid_inconsistent_count": 0,
                "missing_tracks_count": 0,
                "missing_mb_tracks_count": 0,
                "bonus_tracks_count": 0,
                "_display_name": row_dict.get("artist_name") or "",
            },
        )
        entry["missing_mb_tracks_count"] = int(
            row_dict.get("missing_mb_tracks_count") or 0
        )
        entry["bonus_tracks_count"] = int(
            row_dict.get("bonus_tracks_count") or 0
        )
        entry["needs_correction"] = bool(
            entry.get("needs_correction")
            or entry["missing_mb_tracks_count"] > 0
        )


@artist_bp.route("/api/artists/corrections")
def api_artists_corrections() -> Any:
    """Return per-artist correction indicators for the artist list page.

    ``disc_inconsistent_count`` counts ALBUMS whose disc numbers are genuinely
    inconsistent (some tracks carry one, some do not) — NOT tracks that lack a
    disc number. A single-disc album has none by design (``routes/ui_routes.py``
    clears the field for single-disc releases), so the old per-track rule
    reported every clean single-disc album as "missing disc number".

    See ``ARTIST_CORRECTIONS_SQL`` for why the rule is rolled up from an inner
    per-album group rather than applied at artist level.

    ``missing_mb_tracks_count`` / ``bonus_tracks_count`` come from the
    persisted MB missing-track rows. Bonus-only artists are returned so the
    page can show a GREEN "Bonus Tracks to Download" label, but
    ``needs_correction`` stays false for them.
    """
    try:
        with db_session() as session:
            result = session.execute(text(ARTIST_CORRECTIONS_SQL))
        rows = result.fetchall()
        corrections_out = {}
        for row in rows:
            row_dict = dict(row._mapping)
            artist_name = row_dict.get("artist_name") or ""
            dup_count = int(row_dict.get("duplicate_track_count") or 0)
            disc_ic = int(row_dict.get("disc_inconsistent_count") or 0)
            mbid_ic = int(row_dict.get("mbid_inconsistent_count") or 0)
            missing_ic = int(row_dict.get("missing_tracks_count") or 0)
            corrections_out[artist_name.lower()] = {
                "needs_correction": any([dup_count, disc_ic, mbid_ic, missing_ic]),
                "duplicate_track_count": dup_count,
                "disc_inconsistent_count": disc_ic,
                "mbid_inconsistent_count": mbid_ic,
                "missing_tracks_count": missing_ic,
                "missing_mb_tracks_count": 0,
                "bonus_tracks_count": 0,
                "_display_name": artist_name,
            }

        # MusicBrainz gaps are persisted per album; merge them in, including
        # artists whose ONLY gap is a bonus track (they are absent from the
        # main HAVING-filtered rows).
        try:
            with db_session() as session:
                mb_rows = session.execute(text(ARTIST_MISSING_MB_SQL)).fetchall()
        except Exception as exc:
            logger.debug(
                "Artist missing-MB aggregate failed", error=str(exc)
            )
            mb_rows = []
        _merge_artist_missing_mb_counts(corrections_out, mb_rows)

        return jsonify({"success": True, "corrections": corrections_out})
    except Exception as exc:
        logger.error("Failed to fetch artist corrections list", error=str(exc))
        return jsonify({"error": str(exc)}), 500


# =============================
# METADATA
# =============================

@artist_bp.route("/api/artist/exists")
def api_artist_exists() -> Any:
    artist = request.args.get("artist")

    if not artist:
        return jsonify({
            "success": False,
            "error": "artist required"
        }), 400

    data, code = corrections.artist_exists(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/cached-missing-releases")
def api_cached_missing_releases() -> Any:
    artist = request.args.get("artist", "").strip()
    data, code = get_cached_missing_releases(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/release/tracklist")
def api_missing_release_tracklist() -> Any:
    """Tracklist for one MISSING release, for the artist page's expander.

    ── WHY THIS ENDPOINT EXISTS ────────────────────────────────────────────
    The artist page's tracklist expander called

        GET /api/musicbrainz/release/tracks?mbid=…&release_id=…

    which does not exist. The only route on that path is
    ``POST /api/album/musicbrainz/release/tracks`` — a different blueprint,
    a different HTTP method, and its argument arrives as ``release_mbid`` in a
    JSON body. So every missing release on every artist page failed with a 404
    and rendered "Error loading tracks."

    Serving it here rather than from the MusicBrainz blueprint is deliberate:
    the tracklist is CACHED in ``missing_releases.tracklist`` (filled by the
    background backfill, for free), so the common case costs one indexed SELECT
    and no MusicBrainz request at all. Only an unfilled row reaches the API.
    """
    artist = request.args.get("artist", "").strip()
    release_id = (
        request.args.get("release_id", "").strip()
        or request.args.get("mbid", "").strip()
    )

    if not release_id:
        return jsonify({"success": False, "error": "release_id is required"}), 400

    try:
        titles = fetch_missing_release_tracklist(release_id, artist)
    except Exception as exc:
        logger.warning(
            "Missing-release tracklist lookup failed",
            artist=artist,
            release_id=release_id,
            error=str(exc),
        )
        titles = []

    if not titles:
        # A distinct 200-with-empty-list rather than a 404: the release may
        # simply have no cached list yet and MusicBrainz may have no reachable
        # release for a synthetic id. The page renders "No tracks found.",
        # which is truer than an error the user can do nothing about.
        return jsonify({
            "success": True,
            "release_id": release_id,
            "tracklist": [],
        })

    return jsonify({
        "success": True,
        "release_id": release_id,
        "tracklist": titles,
    })


@artist_bp.route("/api/artist/cleanup-false-positive-missing", methods=["POST"])
async def api_cleanup_false_positive_missing() -> Any:
    payload = (await request.get_json()) or {}
    data, code = metadata.cleanup_false_positive_missing(payload.get("artist", ""))
    return jsonify(data), code


@artist_bp.route("/api/artist/bio")
def api_artist_bio() -> Any:
    artist = request.args.get("name", "")
    data, code = metadata.get_artist_bio(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/singles-count")
def api_artist_singles_count() -> Any:
    artist = request.args.get("name", "")
    data, code = metadata.get_singles_count(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/covered-by")
def api_artist_covered_by() -> Any:
    artist = request.args.get("artist", "")
    data, code = metadata.get_covered_by(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/favourite", methods=["GET", "POST", "DELETE"])
def api_artist_favourite() -> Any:
    data, code = metadata.artist_favourite(request)
    return jsonify(data), code


@artist_bp.route("/api/artist/image")
def api_artist_image() -> Any:
    from quart import redirect as quart_redirect
    artist = request.args.get("name", "")
    data, code = metadata.get_artist_image(artist)
    if data.get("success") and data.get("image_url"):
        return quart_redirect(data["image_url"])
    from quart import Response
    # An artist whose image has not been resolved by a scan yet shows an EMPTY
    # spot (a transparent 200), not a dark grey square that reads as "image
    # failed" and not a 404 that renders as a broken-image icon. The scan fills
    # ``artists.image_url`` for the artist, falling back to the artist's album
    # art; until then there is simply nothing to show.
    return Response(
        '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200"></svg>',
        mimetype="image/svg+xml",
        status=200,
    )


@artist_bp.route("/api/artist/search-images")
def api_artist_search_images() -> Any:
    artist = request.args.get("name", "")
    source = request.args.get("source", "")
    data, code = metadata.search_images(artist, source)
    return jsonify(data), code


@artist_bp.route("/api/artist/set-image", methods=["POST"])
async def api_artist_set_image() -> Any:
    payload = (await request.get_json()) or {}
    data, code = metadata.set_image(payload)
    return jsonify(data), code


@artist_bp.route("/api/artist/update-ids", methods=["POST"])
async def api_artist_update_ids() -> Any:
    payload = (await request.get_json(silent=True)) or {}
    data, code = metadata.update_ids(payload)
    if code == 200 and data.get("success"):
        from helpers.logging_config import log_unified
        log_unified(f"[ARTIST] Updated external IDs for '{payload.get('name') or '?'}'")
    return jsonify(data), code


@artist_bp.route("/api/artist/lookup-ids", methods=["POST"])
async def api_artist_lookup_ids() -> Any:
    payload = (await request.get_json(silent=True)) or {}
    data, code = metadata.lookup_ids(payload)
    if code == 200 and data.get("success"):
        from helpers.logging_config import log_unified
        log_unified(f"[ARTIST] Looked up + saved external IDs for '{payload.get('name') or '?'}'")
    return jsonify(data), code


@artist_bp.route("/api/artist/discogs-search")
async def api_artist_discogs_search() -> Any:
    """Discogs artists sharing this name, best album match first.

    Backs the Edit-External-IDs modal's "Search Discogs" button: the automatic
    lookup can only guess between same-named artists, so the user picks the
    right one from the candidates (each scored by how many of the artist's
    library albums its Discogs release list contains).

    The search + per-candidate release fetches are rate-limited network work
    (Discogs allows 1 req/sec), so they run OFF the event loop.
    """
    artist = str(request.args.get("artist") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400

    try:
        data, code = await asyncio.to_thread(metadata.search_discogs_artists, artist)
    except Exception as exc:
        logger.error("Discogs artist search failed", artist=artist, error=str(exc))
        return jsonify({"error": str(exc)}), 500
    return jsonify(data), code

# ----------------------------
# ALTERNATE NAMES (aliases)
# ----------------------------
# "One artist under many names" for renamed/rebranded bands (Electric
# Callboy was Eskimo Callboy). The mapping is what keeps the cover detector
# from flagging a band's own recording under its other name as a cover — see
# ``services.metadata.artist_alias_service``.


@artist_bp.route("/api/artist/aliases", methods=["GET"])
async def api_artist_aliases() -> Any:
    """Every name in this artist's group (both pages of a pair show the same)."""
    artist = str(request.args.get("artist") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400
    data, code = alias_service.get_alias_group(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/aliases", methods=["POST"])
async def api_artist_aliases_add() -> Any:
    """Register ``alias`` as another name for ``artist``'s group."""
    payload = (await request.get_json(silent=True)) or {}
    data, code = alias_service.add_alias(payload.get("artist"), payload.get("alias"))
    if code == 200 and data.get("success"):
        from helpers.logging_config import log_unified
        log_unified(
            f"[ARTIST] Added alternate name '{payload.get('alias') or '?'}' "
            f"-> '{data.get('canonical') or payload.get('artist') or '?'}'"
        )
    return jsonify(data), code


@artist_bp.route("/api/artist/aliases/remove", methods=["POST"])
async def api_artist_aliases_remove() -> Any:
    """Unlink a name from the group (idempotent: already-gone still succeeds)."""
    payload = (await request.get_json(silent=True)) or {}
    data, code = alias_service.remove_alias(payload.get("artist"), payload.get("alias"))
    if code == 200 and data.get("success"):
        from helpers.logging_config import log_unified
        log_unified(
            f"[ARTIST] Removed alternate name '{payload.get('alias') or '?'}' "
            f"from '{payload.get('artist') or '?'}'"
        )
    return jsonify(data), code


# ----------------------------
# RATING V2 CONFIDENCE HOLDS
# ----------------------------
# The Rating V2 card in Config reports a library-wide "N proposed changes held
# by the confidence gate" count. The corrections page shows the per-artist
# detail: the tracks whose star change was proposed but held at the previous
# rating because confidence was too low (REVIEW_LOW_CONFIDENCE /
# REVIEW_NO_MATERIAL_EVIDENCE).


@artist_bp.route("/api/artist/rating-confidence", methods=["GET"])
async def api_artist_rating_confidence() -> Any:
    """Rating V2 confidence-gate holds for one artist (corrections page)."""
    artist = str(request.args.get("artist") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400
    from services.popularity.rating_v2.report_service import artist_confidence_review

    data = await asyncio.to_thread(artist_confidence_review, artist)
    return jsonify(data), (200 if data.get("success") else 500)


@artist_bp.route("/api/artist/<path:artist>/similar")
def api_get_similar_artists(artist: str) -> Any:
    data, code = metadata.get_similar_artists(artist, request.args)
    return jsonify(data), code


@artist_bp.route("/api/library/artists/similar")
def api_library_similar_artists() -> Any:
    """Artists your collection recommends that you do not own yet.

    ⚠️ This route lived only in the retired ``old_system/app.py`` and was never
    ported, so the Downloads ▸ Similar Artists page called a URL that matched
    nothing and could never render its grid. Restored here so the page has a
    backend again.
    """
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    data, code = metadata.get_library_similar_artists(limit=limit)
    return jsonify(data), code


@artist_bp.route("/api/artist/compilations")
def api_artist_compilations() -> Any:
    artist = request.args.get("name", "")
    data, code = metadata.get_compilations(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/main-tracks")
def api_artist_main_tracks() -> Any:
    artist = request.args.get("name", "")
    data, code = metadata.get_main_tracks(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/stats")
def api_artist_stats() -> Any:
    artist = request.args.get("name", "")
    data, code = metadata.get_stats(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/apply-genres", methods=["POST"])
async def api_artist_apply_genres() -> Any:
    payload = await request.get_json()
    data, code = metadata.apply_genres(payload)
    return jsonify(data), code


@artist_bp.route("/api/artist/genre-recommendations")
def api_artist_genre_recommendations() -> Any:
    artist = request.args.get("artist", "")
    data, code = metadata.genre_recommendations(artist)
    return jsonify(data), code


@artist_bp.route("/api/artist/genre-management/save", methods=["POST"])
async def api_artist_genre_management_save() -> Any:
    payload = (await request.get_json(silent=True)) or {}
    data, code = metadata.genre_management(payload)
    return jsonify(data), code


# =============================
# SCAN / HEAVY LOGIC
# =============================

@artist_bp.route("/api/artist/missing-releases")
def api_artist_missing_releases() -> Any:
    artist = request.args.get("artist", "").strip()
    background = str(request.args.get("background", "0")).strip().lower() in ("1", "true", "yes", "on")
    data, code = scan_get_missing_releases(artist or "", background=background)
    return jsonify(data), code


@artist_bp.route("/api/artist/cover-detection", methods=["POST"])
async def api_run_artist_cover_detection() -> Any:
    """Run the deep cover-song detector across every track of an artist.

    Started in the background: the pass makes several MusicBrainz round trips
    per track, so the request only reports that it started. The detector
    persists every verdict itself.
    """
    body = await request.get_json(force=True, silent=True) or {}
    artist = str(body.get("artist") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400

    from services.enrichment.cover_detection_service import start_cover_detection

    result = start_cover_detection("artist", artist=artist, force=True)
    if not result.get("started"):
        return jsonify({"error": result.get("error") or "Could not start cover detection"}), 409
    return jsonify({
        "success": True,
        "message": f"Cover detection started for '{artist}'",
    })


@artist_bp.route("/api/artist/missing-release-tracks")
def api_artist_missing_release_tracks() -> Any:
    """Fetch the MusicBrainz tracklist for a missing release."""
    release_id = str(request.args.get("release_id", "") or "").strip()
    if not release_id:
        return jsonify({"error": "release_id required"}), 400
    try:
        # ✅ Use shared MusicBrainz client singleton
        client = get_shared_mb_client()
        releases = client.browse_releases_for_group(release_id, inc="media") or []
        if not releases:
            return jsonify({"error": "No release found for this release group"}), 404
        release = releases[0]
        release_mbid = str(release.get("id") or "")
        if not release_mbid:
            return jsonify({"error": "Release has no MusicBrainz ID"}), 404
        detail = client.get_release(
            release_mbid, inc="recordings+artist-credits+media", timeout=15.0,
        )
        media = detail.get("media") or []
        tracks: list[dict[str, Any]] = []
        disc_number = 1
        for medium in media:
            if medium.get("disc") is not None:
                disc_number = int(medium.get("disc") or 1)
            for track in medium.get("tracks") or []:
                recording = track.get("recording") or {}
                tracks.append({
                    "position": track.get("number") or track.get("position") or "",
                    "title": track.get("title") or recording.get("title") or "",
                    "length": track.get("length") or recording.get("length") or 0,
                    "disc_number": disc_number,
                })
        if not tracks:
            for rec in detail.get("recordings") or []:
                tracks.append({
                    "position": "",
                    "title": rec.get("title") or "",
                    "length": rec.get("length") or 0,
                    "disc_number": 1,
                })
        return jsonify({
            "release_id": release_id,
            "release_mbid": release_mbid,
            "title": detail.get("title") or release.get("title") or "",
            "date": detail.get("date") or release.get("date") or "",
            "tracks": tracks,
        })
    except Exception as exc:
        logger.debug("Tracklist fetch failed for missing release", release_id=release_id, error=str(exc))
        return jsonify({"error": str(exc)}), 500


@artist_bp.route("/api/artist/import-release", methods=["POST"])
async def api_import_release() -> Any:
    payload = (await request.get_json()) or {}
    artist = str(payload.get("artist") or "").strip()
    release_id = str(payload.get("release_id") or "").strip()
    title = str(payload.get("title") or "").strip()
    data, code = scan_import_release(artist, release_id, title)
    return jsonify(data), code


@artist_bp.route("/api/artist/scan-all-missing-releases", methods=["POST"])
def api_scan_all_missing_releases() -> Any:
    data, code = scan_all_missing()
    return jsonify(data), code


@artist_bp.route("/api/artist/metadata-recommendations", methods=["GET"])
def api_artist_metadata_recommendations() -> Any:
    """Per-album count of recommendations stashed by a scan.

    Backs the artist page's "N pending updates" summary when metadata updating
    is set to "Recommend only" — the scan stores its proposals on the album's
    track rows (``tracks.pending_mb_updates``) instead of applying them.
    """
    artist = (request.args.get("artist") or "").strip()
    if not artist:
        return jsonify({"success": False,
                        "error": "artist is required",
                        "albums": [], "album_count": 0, "total": 0}), 400

    from services.metadata.pending_update_service import fetch_artist_recommendations

    try:
        result = fetch_artist_recommendations(artist)
    except Exception as exc:
        logger.error("Failed to read artist recommendations", artist=artist, error=str(exc))
        return jsonify({"success": False, "error": str(exc),
                        "albums": [], "album_count": 0, "total": 0}), 500
    return jsonify(result), 200


@artist_bp.route("/api/artist/add", methods=["POST"])
async def api_add_artist() -> Any:
    payload = (await request.get_json()) or {}
    artist = (payload.get("artist") or "").strip()
    data, code = scan_add_artist(artist)
    return _json_response(data)


@artist_bp.route("/api/missing/overview")
def api_missing_overview() -> Any:
    """Return dashboard overview of gap-detected missing tracks and cached missing releases."""
    from sqlalchemy import text as sa_text
    from db.engine import db_session

    gap_albums = []
    missing_artists = []

    try:
        with db_session() as session:
            result = session.execute(sa_text("""
                SELECT COALESCE(NULLIF(album_artist, ''), artist) as artist, album,
                       COUNT(*) as track_count
                FROM tracks
                WHERE musicbrainz_album_mbid IS NOT NULL
                  AND (pending_mb_updates IS NOT NULL AND pending_mb_updates != '')
                GROUP BY COALESCE(NULLIF(album_artist, ''), artist), album
                ORDER BY artist, album
            """))
            for row in result.fetchall() or []:
                gap_albums.append(dict(row._mapping))
    except Exception as exc:
        logger.error("Failed to fetch gap albums", error=str(exc))

    try:
        with db_session() as session:
            # COUNT(*) restores the per-artist total the client renders
            # ("N missing"); this query previously selected the name alone, so
            # the badge read "undefined missing" for every row.
            #
            # Ordered by the FILED name, so "The Offspring" sits among the O's
            # exactly as it does on /artists.
            result = session.execute(sa_text(f"""
                SELECT artist, COUNT(*) AS missing_count
                FROM missing_releases
                GROUP BY artist
                ORDER BY {artist_sort_sql('artist')}
            """))
            missing_artists = [dict(r._mapping) for r in result.fetchall() or []]
    except Exception as exc:
        logger.error("Failed to fetch missing releases", error=str(exc))

    return jsonify({
        "gap_albums": gap_albums,
        "artists_with_missing_releases": missing_artists,
    })


# =============================
# POPULARITY REPORT (CSV download)
# =============================

# The report itself lives in ``services.popularity.popularity_report_service``:
# the album page downloads the SAME file scoped to one album, and a second copy
# of the SQL would eventually disagree about a column or a sort key — the
# report is only useful if it agrees with itself.


@artist_bp.route("/api/artist/popularity-report")
async def api_artist_popularity_report() -> Any:
    """Download every track for one artist as CSV, ordered most popular first.

    Ordering uses the PRE-REMAP ``raw_score`` when present, not the
    album-relative ``final_score``: the remap rescales EVERY album onto the
    same band, so a live album's best cut can read 97 while the artist's
    biggest hit reads 88 — and ranking those across albums calls the 4,700-
    listener track "more popular", which is not what the report promises.
    Rows written before migration 016 (no ``raw_score``) fall back to the
    page's usual chain.

    Backs the test-site artist page's "Download Popularity Report" action: the
    full popularity row set — Last.fm listeners/playcount, ListenBrainz
    listens/users, both source scores, the combined score, the star rating and
    the single-detection verdict — so the numbers can be sorted and filtered in
    a spreadsheet instead of read off a screen.
    """
    artist = str(request.args.get("artist") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400

    # The query reads every track the artist owns, so it runs OFF the event
    # loop — the async ratchet exempts a handler only when it offloads.
    #
    # ``ensure_playlist_index`` is the same call the collection export makes: the
    # ``playlists_included_in`` column reads the playlist index, which otherwise
    # only syncs at the end of a FULL scan — so an in-progress library exported a
    # column of blanks. Incremental, and failure is non-fatal.
    try:
        await asyncio.to_thread(ensure_playlist_index)
    except Exception as exc:
        logger.debug("Playlist index refresh failed before the report", error=str(exc))

    try:
        _review = request.args.get("review")
        _only_review = str(
            request.args.get("only_review_low_confidence") or ""
        ).strip().casefold() in {"1", "true", "yes", "on"}
        report = await asyncio.to_thread(
            build_popularity_report,
            artist=artist,
            review=_review,
            only_review_low_confidence=_only_review,
        )
    except Exception as exc:
        logger.error("Popularity report failed", artist=artist, error=str(exc))
        return jsonify({"error": str(exc)}), 500

    return Response(
        # ``\ufeff`` (UTF-8 BOM): titles carry accents, and without it Excel
        # reads the file as the local codepage and mangles them.
        "\ufeff" + report,
        mimetype="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{popularity_report_filename(artist=artist)}"'
            )
        },
    )
