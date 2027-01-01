"""Album-related API routes.

Handles:
- Album track lists and artwork.
- Album-level genre and MBID assignment.
- Favourite toggling.
- File renaming for organised albums.
"""

from __future__ import annotations

import asyncio
import io
from urllib.parse import unquote
from typing import Any

from quart import Blueprint, Response, jsonify, request, send_file
from sqlalchemy import text
import structlog

from db.engine import db_session

from services.metadata.album_service import (
    rename_album_files_service,
    is_album_favourite,
    set_album_favourite,
    get_local_album_art,
    get_album_tracklist_from_db,
    get_album_queue_status_db,
    apply_genres_to_album,
    apply_mbid_to_album,
    apply_discogs_id_to_album,
    ignore_missing_track,
    match_album_tracklist,
    get_majority_artist,
    add_album_to_missing_releases,
    get_track_recommendations,
)

from services.enrichment.album_art_service import (
    search_album_art_external,
    set_album_art_from_url,
    set_album_art_from_upload,
    get_album_art_placeholder_svg,
)

from services.enrichment.musicbrainz_service import (
    lookup_musicbrainz_album,
    get_release_group_releases,
    compare_musicbrainz_release,
    get_musicbrainz_best_release,
)

from services.enrichment.discogs_service import lookup_discogs_album
from services.downloads.download_matching_service import get_musicbrainz_release_tracks
from services.popularity.popularity_report_service import (
    build_popularity_report,
    ensure_playlist_index,
    popularity_report_filename,
)

logger = structlog.get_logger(__name__)
album_bp = Blueprint('album_routes', __name__, url_prefix='/api/album')

#: Hard deadline for the album-page MusicBrainz calls (search, compare,
#: release-group browse, proposal). Kept BELOW the browser's fetch timeout so
#: the page receives a JSON explanation instead of a bare client timeout, while
#: still allowing a page search to wait behind one in-flight background request.
_MB_LOOKUP_DEADLINE_SECONDS = 120.0


def _pop_status(result: Any, default: int = 200) -> tuple[dict[str, Any], int]:
    """Normalize service result to (dict, status). Handles both tuple and dict returns."""
    if isinstance(result, tuple):
        return result
    status = result.pop("status", default)
    return result, status


def _musicbrainz_available() -> bool:
    """Page MusicBrainz work is never refused because the breaker is open.

    The breaker is now a delay in the shared priority scheduler rather than a
    failure: a WebUI request waits for the current background request, pauses
    lower-priority work, and probes MusicBrainz (a success closes the breaker).
    """
    return True


def _musicbrainz_unavailable(**extra: Any) -> tuple[Any, int]:
    payload: dict[str, Any] = {
        "success": False,
        "error": "MusicBrainz is temporarily unavailable (overloaded). "
                 "Please try again in a minute.",
    }
    payload.update(extra)
    return jsonify(payload), 503


def _musicbrainz_timeout(**extra: Any) -> tuple[Any, int]:
    payload: dict[str, Any] = {
        "success": False,
        "error": "MusicBrainz took too long to respond. Please try again shortly.",
    }
    payload.update(extra)
    return jsonify(payload), 504


@album_bp.route("/<path:artist>/<path:album>/rename-files", methods=["POST"])
async def api_album_rename_files(artist: str, album: str) -> Any:
    """Rename files in an album based on current metadata.

    Optional JSON body ``{"track_ids": [...]}`` limits the rename to the
    tracks SELECTED on the album page (bulk "Rename Selected"). Without a
    body every track in the album is renamed — the Actions ▸ Rename Files
    behaviour.  FLAC→MP3 conversion follows ``downloads.conversion``
    inside the service.
    """
    artist, album = unquote(artist), unquote(album)
    # Quart's get_json is a COROUTINE — a sync handler gets a coroutine object
    # and `in payload` raises TypeError, so this handler must be async.
    payload = (await request.get_json(silent=True)) or {}
    if "track_ids" in payload:
        track_ids = payload.get("track_ids")
        if not isinstance(track_ids, list) or not track_ids:
            return jsonify({"success": False, "error": "track_ids must be a non-empty list"}), 400
    else:
        track_ids = None
    result = rename_album_files_service(artist, album, track_ids=track_ids)
    return jsonify(result), 200


@album_bp.route("/metadata", methods=["GET"])
async def api_album_metadata() -> Any:
    """Current album-level metadata, for the artist page's Edit Release modal.

    ⚠️ WHY THIS EXISTS. The artist page's Edit Release modal rendered Title /
    Year / MBID as EMPTY boxes (it only ever filled them from ``data-*``
    attributes on the release row, and the MBID box was never read on save at
    all). Filling them from the row's own attributes would have shown wrong
    values for the other fields, and hard-coding a second field list here would
    drift from the album page's.

    So the values come from the album's own tracks, using the SAME field names
    the album page's form posts and the SAME precedence rules
    (``_first_value`` over the candidate column names). A field added to the
    album page is then returned by this endpoint automatically — which is what
    lets the modal grow to match without a second source of truth.
    """
    artist = unquote(request.args.get("artist") or "").strip()
    album = unquote(request.args.get("album") or "").strip()
    if not artist or not album:
        return jsonify({"success": False, "error": "artist and album required"}), 400

    # ⭐⭐ OPTIONAL RELEASE-GROUP SCOPE, and the reason it exists.
    #
    # The artist page renders ONE CARD PER RELEASE GROUP when a single name
    # covers several releases (routes/ui_routes.py::artist_detail). Without a
    # scope this endpoint returned values aggregated across ALL of them, so
    # every card's Edit form was prefilled with the PRIMARY release's metadata
    # — and, because the modal then posts to an equally unscoped URL, saving
    # card #2 wrote card #1's values. Reported as "releases shown multiple
    # times, but selecting edit or opening the album only shows one item with
    # all the releases inside it".
    release_group = unquote(request.args.get("release_group") or "").strip()

    # (payload key) -> (candidate track columns, in priority order).
    # Mirrors routes/ui_routes.py::album_detail's ``album_data`` construction.
    fields: dict[str, tuple[str, ...]] = {
        "album_title": ("album",),
        "album_artist": ("album_artist", "artist"),
        "album_release_title": ("release_title",),
        "album_originalyear": ("originalyear", "year", "album_year"),
        "release_year": ("release_year",),
        "album_type": ("musicbrainz_albumtype", "spotify_album_type", "album_type"),
        "track_artist": (),
        "album_mbid": ("musicbrainz_album_mbid", "musicbrainz_releaseid", "musicbrainz_albumid"),
        "album_release_group_mbid": ("musicbrainz_releasegroupid", "musicbrainz_release_group_id"),
        "artist_mbid": ("musicbrainz_artistid", "artist_mbid"),
        "album_discogs_id": ("discogs_album_id", "discogs_release_id"),
        "album_recordlabel": ("recordlabel",),
        "album_catalognumber": ("catalognumber", "catalog_number", "catalog"),
        "album_barcode": ("barcode",),
        "album_asin": ("asin",),
        "album_releasedate": ("releasedate", "release_date", "date"),
        "album_media": ("media",),
        "album_releasetype": ("releasetype",),
        "album_releasestatus": ("releasestatus",),
        "album_releasecountry": ("releasecountry",),
        "album_copyright": ("copyright",),
        "album_language": ("language",),
        "album_explicitstatus": ("explicitstatus",),
        "album_originaldate": ("originaldate",),
        "album_tracktotal": ("tracktotal",),
        "album_disctotal": ("disctotal",),
        "album_discsubtitle": ("discsubtitle",),
        "album_albumversion": ("albumversion",),
        "album_script": ("script",),
    }

    try:
        from sqlalchemy import text
        from db.engine import db_session

        with db_session() as session:
            rows = session.execute(
                text("""
                    SELECT *
                    FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND LOWER(COALESCE(album, '')) = LOWER(:album)
                """),
                {"artist": artist, "album": album},
            ).fetchall()
    except Exception as exc:
        logger.warning("Album metadata lookup failed", artist=artist, album=album, error=str(exc))
        return jsonify({"success": False, "error": "Could not read album metadata"}), 200

    if not rows:
        return jsonify({"success": False, "error": "Album not found"}), 404

    tracks = [dict(getattr(row, "_mapping", row)) for row in rows]

    # Apply the scope in PYTHON rather than in the SQL: the query has already
    # run, and falling back to the unscoped set when nothing matches keeps the
    # modal usable for a release whose rows carry no group at all. Returning
    # empty would look like a broken album, and the caller has already seeded
    # the form from the row it was opened from.
    if release_group:
        _scoped = [
            t for t in tracks
            if str(t.get("musicbrainz_releasegroupid") or "").strip().lower()
            == release_group.lower()
        ]
        if _scoped:
            tracks = _scoped

    def _first(candidates: tuple[str, ...]) -> str:
        """First non-empty value across the tracks, honouring column priority.

        Priority is OUTER (column) then INNER (track): column ``b`` on track 2
        beats column ``a`` on track 1, so a value present only on a later track
        still wins over an earlier empty one.
        """
        for column in candidates:
            for track in tracks:
                value = track.get(column)
                if value is not None and str(value).strip():
                    return str(value).strip()
        return ""

    values = {key: _first(cols) for key, cols in fields.items() if cols}
    # ``track_artist`` is deliberately absent from the response: it is a
    # per-track field, not album-level, so prefilling it would let one save
    # overwrite every track's artist with the majority value.
    values.setdefault("album_genres", "")

    return jsonify({"success": True, "metadata": values, "track_count": len(tracks)})


@album_bp.route("/favourite", methods=["GET", "POST", "DELETE"])
async def api_album_favourite() -> Any:
    """Check, add, or remove an album from favourites."""
    if request.method in ["GET", "DELETE"]:
        artist = request.args.get("artist", "").strip()
        album = request.args.get("album", "").strip()
    else:
        data = (await request.get_json(silent=True)) or {}
        artist = data.get("artist", "").strip()
        album = data.get("album", "").strip()

    if not artist or not album:
        return jsonify({"error": "Artist and album required"}), 400

    if request.method == "GET":
        is_fav = is_album_favourite(artist, album)
        return jsonify({"is_favourite": is_fav})
        
    if request.method == "POST":
        success = set_album_favourite(artist, album, True)
        if success:
            return jsonify({"success": True, "is_favourite": True})
        return jsonify({"error": "DB Error"}), 500
        
    if request.method == "DELETE":
        success = set_album_favourite(artist, album, False)
        if success:
            return jsonify({"success": True, "is_favourite": False})
        return jsonify({"error": "DB Error"}), 500

    return jsonify({"error": "Method not allowed"}), 405


@album_bp.route("/art-placeholder", methods=["GET"])
def api_album_art_placeholder() -> Any:
    """Return a placeholder SVG for missing album art."""
    return get_album_art_placeholder_svg(size=300)


@album_bp.route("/<path:artist>/<path:album>/art")
async def api_album_art(artist: str, album: str) -> Any:
    """Get album art."""
    try:
        artist, album = unquote(artist), unquote(album)
        img_data, mime_type = get_local_album_art(artist, album)
        if img_data:
            return await send_file(io.BytesIO(img_data), mimetype=mime_type)
    except Exception as exc:
        logger.debug("Album art fetch failed", artist=artist, album=album, error=str(exc))
    return get_album_art_placeholder_svg(size=300)


@album_bp.route("/tracklist")
def api_album_tracklist() -> Any:
    """Get tracklist for an album."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    
    if not artist or not album:
        return jsonify({"error": "Artist and album parameters required"}), 400
        
    local_tracks = get_album_tracklist_from_db(artist, album)
    if local_tracks:
        return jsonify({
            "success": True,
            "artist": artist,
            "album": album,
            "tracklist": local_tracks,
            "source": "database"
        })
        
    return jsonify({"error": "Tracks not found"}), 404


@album_bp.route("/tracklist/match", methods=["GET"])
def api_album_tracklist_match() -> Any:
    """Check which tracks from an album already exist in the library."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    
    if not artist or not album:
        return jsonify({"error": "Artist and album parameters required"}), 400
        
    result, status_code = _pop_status(match_album_tracklist(artist, album))
    return jsonify(result), status_code


@album_bp.route("/queue-status", methods=["GET"])
def api_album_queue_status() -> Any:
    """Return the current download-queue status for every queued track in an album."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    
    if not artist or not album:
        return jsonify({"error": "artist and album are required"}), 400

    result = get_album_queue_status_db(artist, album)
    return jsonify({"success": True, "tracks": result})


@album_bp.route("/apply-genres", methods=["POST"])
async def api_album_apply_genres() -> Any:
    """Apply selected genres to all audio files in an album."""
    data = (await request.get_json(silent=True)) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    genres = data.get("genres", [])
    
    if not artist or not album or not genres:
        return jsonify({"error": "Missing required fields"}), 400
        
    result = await asyncio.to_thread(apply_genres_to_album, artist, album, genres)
    status = 200 if result.get("success") else 500
    return jsonify(result), status


@album_bp.route("/apply-mbid", methods=["POST"])
async def api_album_apply_mbid() -> Any:
    """Apply MusicBrainz ID and cover art to all tracks in an album."""
    data = (await request.get_json(silent=True)) or {}
    artist = data.get("artist", "")
    album = data.get("album", "")
    mbid = str(data.get("mbid", "") or "").strip()
    rg_mbid = str(data.get("release_group_mbid", "") or "").strip()
    cover_url = data.get("cover_art_url", "")
    # ⚠️ A manual, explicit override of the FOLDER-BOUNDARY heuristic.
    #
    # Reported: "Merge track into release doesn't work if they are in different
    # folders. As this is a manual option, it should override that." The guard
    # infers "two albums sharing a name" from the paths, which is a guess — and a
    # downloaded track in its own folder trips it for a legitimate single album.
    # Only an explicit request sets this; the default stays strict.
    allow_cross_folder = bool(data.get("allow_cross_folder"))

    if not artist or not album:
        return jsonify({"error": "Missing artist or album"}), 400

    result, status = _pop_status(
        await asyncio.to_thread(
            apply_mbid_to_album,
            artist, album, mbid, rg_mbid, cover_url,
            allow_cross_folder=allow_cross_folder,
        ),
        200,
    )
    if status == 200 and result.get("success"):
        from helpers.logging_config import log_unified
        log_unified(f"[ALBUM] Applied MusicBrainz ID to '{artist} - {album}' ({mbid or rg_mbid or 'n/a'})")
    return jsonify(result), status


@album_bp.route("/apply-discogs-id", methods=["POST"])
async def api_album_apply_discogs_id() -> Any:
    """Apply Discogs ID to all tracks in an album."""
    data = (await request.get_json(silent=True)) or {}
    artist = data.get("artist", "")
    album = data.get("album", "")
    discogs_id = data.get("discogs_id", "")
    is_single = data.get("is_single", False)
    
    if not artist or not album or not discogs_id:
        return jsonify({"error": "Missing required fields"}), 400
        
    result, status = _pop_status(
        await asyncio.to_thread(
            apply_discogs_id_to_album, artist, album, discogs_id, is_single
        )
    )
    if status == 200 and result.get("success"):
        from helpers.logging_config import log_unified
        log_unified(f"[ALBUM] Applied Discogs ID to '{artist} - {album}' ({discogs_id})")
    return jsonify(result), status


@album_bp.route("/ignore-missing-track", methods=["POST"])
async def api_album_ignore_missing_track() -> Any:
    """Mark a persisted missing track as ignored."""
    data = (await request.get_json(force=True, silent=True)) or {}
    missing_id = data.get("id")
    artist = (data.get("artist") or "").strip()
    album = (data.get("album") or "").strip()
    title = (data.get("title") or "").strip()
    disc = int(data.get("disc_number") or 1)

    if not missing_id and not (artist and album and title):
        return jsonify({"error": "Provide id or (artist, album, title)"}), 400

    success = ignore_missing_track(missing_id, artist, album, title, disc)
    if success:
        return jsonify({"success": True})
    return jsonify({"error": "Database error"}), 500


@album_bp.route("/search-art", methods=["GET"])
def api_album_search_art() -> Any:
    """Search for album art on external sources."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    # "all" is the default: one search shows every provider's candidates.
    source = request.args.get("source", "all").strip() or "all"
    
    if not artist or not album:
        return jsonify({"error": "Artist and album name required"}), 400
        
    from services.foreground_priority import foreground_mode

    # Album-art search is a WebUI action: it must claim priority 1 even when
    # the sync view executes off the event loop.
    with foreground_mode(True):
        result, status_code = search_album_art_external(artist, album, source)
    return jsonify(result), status_code


@album_bp.route("/set-art", methods=["POST"])
async def api_album_set_art() -> Any:
    """Set custom album art from a URL."""
    data = (await request.get_json(silent=True)) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    image_url = data.get("image_url", "").strip()

    if not artist or not album or not image_url:
        return jsonify({"error": "Artist, album name, and image URL required"}), 400

    result, status_code = _pop_status(set_album_art_from_url(artist, album, image_url))
    return jsonify(result), status_code


@album_bp.route("/upload-art", methods=["POST"])
async def api_album_upload_art() -> Any:
    """Set custom album art from an uploaded file."""
    try:
        form = await request.form
        # Quart's ``request.files`` is an ASYNC attribute like ``request.form``
        # — accessing it without ``await`` returns the coroutine itself, so
        # ``.get("image")`` raises "'coroutine' object has no attribute 'get'"
        # and every upload fails with "Upload failed: …". The playlists import
        # route (``await request.files``) is the pattern.
        files = await request.files
        artist = form.get("artist", "").strip()
        album = form.get("album", "").strip()
        image_file = files.get("image")

        if not artist or not album:
            return jsonify({"error": "Artist and album name required"}), 400
        if not image_file or not image_file.filename:
            return jsonify({"error": "No image file provided"}), 400

        mime_type = image_file.mimetype or "image/jpeg"
        if not mime_type.startswith("image/"):
            return jsonify({"error": "Uploaded file must be an image"}), 400

        image_data = image_file.read()
        if not image_data:
            return jsonify({"error": "Uploaded image is empty"}), 400

        result, status_code = _pop_status(set_album_art_from_upload(artist, album, image_data, mime_type))
        return jsonify(result), status_code
    except Exception as exc:
        # Quart's generic "An internal server error occurred" hid the real
        # cause (multipart parse / FileStorage access).  Surface it so the
        # upload failure is diagnosable.
        logger.error("Album art upload failed", artist=artist, album=album, error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": f"Upload failed: {exc}"}), 500


@album_bp.route("/submit-musicbrainz", methods=["POST"])
async def api_album_submit_musicbrainz() -> Any:
    """Generate a MusicBrainz submission URL for an album."""
    data = (await request.get_json(silent=True)) or {}
    artist = str(data.get("artist", "")).strip()
    album = str(data.get("album", "")).strip()
    if not artist or not album:
        return jsonify({"error": "artist and album required"}), 400
    submit_url = (
        f"https://musicbrainz.org/login?redirect=/release/create?"
        f"artist-credit.names.0.artist.name={__import__('urllib.parse').quote(artist)}"
        f"&name={__import__('urllib.parse').quote(album)}"
    )
    return jsonify({"success": True, "url": submit_url, "artist": artist, "album": album})


@album_bp.route("/<path:artist>/<path:album>/track-recommendations", methods=["GET"])
def api_album_track_recommendations(artist: str, album: str) -> Any:
    """Get genre recommendations for all tracks in an album."""
    artist, album = unquote(artist), unquote(album)
    result, status_code = _pop_status(get_track_recommendations(artist, album))
    return jsonify(result), status_code


@album_bp.route("/metadata-recommendations", methods=["GET"])
def api_album_metadata_recommendations() -> Any:
    """Recommendations stashed by a scan when metadata updating is off.

    The scan does not apply MusicBrainz metadata in "recommend only" mode; it
    stores what it would have changed on the album's track rows. This reads
    them back so the album page can offer save/discard.
    """
    artist = (request.args.get("artist") or "").strip()
    album = (request.args.get("album") or "").strip()
    if not artist or not album:
        return jsonify({"success": False,
                        "error": "artist and album are required",
                        "album_changes": [], "track_changes": [],
                        "counts": {"album_changes": 0, "tracks_changed": 0,
                                   "track_changes": 0},
                        "has_any": False}), 400

    from services.metadata.pending_update_service import fetch_album_recommendations

    try:
        result = fetch_album_recommendations(artist, album)
    except Exception as exc:
        logger.error("Failed to read pending recommendations",
                     artist=artist, album=album, error=str(exc))
        return jsonify({"success": False, "error": str(exc),
                        "album_changes": [], "track_changes": [], "has_any": False}), 500
    return jsonify(result), 200


@album_bp.route("/metadata-recommendations/discard", methods=["POST"])
async def api_album_discard_recommendations() -> Any:
    """Discard every stashed recommendation for an album."""
    data = (await request.get_json(force=True, silent=True)) or {}
    artist = (data.get("artist") or "").strip()
    album = (data.get("album") or "").strip()
    if not artist or not album:
        return jsonify({"success": False, "error": "artist and album are required"}), 400

    from services.metadata.pending_update_service import discard_album_recommendations

    try:
        result = discard_album_recommendations(artist, album)
    except Exception as exc:
        logger.error("Failed to discard recommendations",
                     artist=artist, album=album, error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify(result), 200


@album_bp.route("/duration-checks", methods=["GET"])
def api_album_duration_checks() -> Any:
    """Length mismatches for an album — reported on every page load.

    Deliberately NOT part of the stash that Save Metadata and "Discard all"
    clear: a file's duration cannot be written, so saving metadata never fixes
    a length mismatch and the notice must not vanish with the proposal
    (reported: *"it shows until the metadata is saved — I want it to stay until
    the issue is resolved"*).

    A sync handler on purpose — Quart runs it in the executor, so the
    MusicBrainz comparison (rate-limited to 1 req/s) never blocks the event
    loop of the page that asked for it.
    """
    artist = (request.args.get("artist") or "").strip()
    album = (request.args.get("album") or "").strip()
    release_mbid = (request.args.get("release_mbid") or "").strip()
    if not artist or not album:
        return jsonify({"success": False,
                        "error": "artist and album are required",
                        "duration_checks": [],
                        "counts": {"duration_mismatches": 0}}), 400

    from services.foreground_priority import without_foreground_lease
    from services.metadata.metadata_proposal_service import album_duration_checks

    try:
        # ⭐ THIS RUNS ON EVERY ALBUM PAGE LOAD, SO IT MUST NOT PAUSE THE SCAN.
        # Its MusicBrainz lookups keep their WebUI turn priority, but they do
        # not publish the global foreground lease: that lease makes the request
        # queue refuse to claim any background row, so simply browsing albums
        # parked the scan / cover detection for as long as the pages loaded.
        with without_foreground_lease():
            result = album_duration_checks(artist, album, release_mbid)
    except Exception as exc:
        logger.error("Album duration check failed",
                     artist=artist, album=album, error=str(exc))
        return jsonify({"success": False, "error": str(exc),
                        "duration_checks": [],
                        "counts": {"duration_mismatches": 0}}), 500
    return jsonify(result), 200


def _lookup_musicbrainz_album_payload(
    artist: str, album: str, existing_mbid: str
) -> tuple[dict[str, Any], int]:
    """Blocking MusicBrainz album search + release-group resolution.

    Kept OUT of the async handler so it can run in a worker thread with a
    deadline: a slow/503 provider used to block the event loop for the whole
    request. The search falls back between several queries, so it can otherwise
    take well past the browser's 30s fetch timeout.
    """
    result, status_code = _pop_status(
        lookup_musicbrainz_album(artist, album, existing_mbid)
    )

    # ⭐ RESOLVE EACH RELEASE-GROUP TO A CONCRETE RELEASE.
    #
    # ``lookup_musicbrainz_album`` searches release GROUPS — that is the right
    # unit to match an album NAME against, but the "Apply MBID" action writes
    # the id it is given into ``musicbrainz_album_mbid`` and the
    # ``musicbrainz_albumid`` FILE TAG, which must be a RELEASE id.
    #
    # Without this the Corrections page offered group ids and applying one
    # reproduced the split the page exists to repair (a group id is not a
    # release, so Navidrome files those tracks under a release that does not
    # exist). Resolving here means the caller always gets something it may
    # safely write, and ``release_mbid`` is offered alongside for callers that
    # want the distinction explicitly.
    if isinstance(result, dict) and result.get("results"):
        try:
            from services.enrichment.musicbrainz_service import resolve_release_id

            for entry in result["results"]:
                group_id = str(entry.get("mbid") or "").strip()
                if not group_id or entry.get("mbid_type") != "release-group":
                    continue
                resolved = str(resolve_release_id(group_id) or "").strip()
                # ``resolve_release_id`` returns its input when it cannot find a
                # concrete release, so a differing value is the only proof.
                if resolved and resolved != group_id:
                    entry["release_group_mbid"] = group_id
                    entry["mbid"] = resolved
                    entry["mbid_type"] = "release"
        except Exception as exc:
            # Never fatal: the caller still gets the group list, and the page
            # shows the ids it can. A resolution outage must not 500 the search.
            logger.warning(
                "MusicBrainz lookup: could not resolve release groups",
                artist=artist, album=album, error=str(exc),
            )

    return result, status_code


@album_bp.route("/musicbrainz", methods=["POST", "GET"])
async def api_album_musicbrainz_lookup() -> Any:
    """Lookup album on MusicBrainz.

    ⚠️ GET IS ACCEPTED, AND NOT AS A COURTESY.

    The Corrections page's "Find MBID" button called this endpoint with
    ``api.getJson('/api/album/musicbrainz?artist=…&album=…')`` while the route
    was POST-only and read a JSON body. The request never reached this handler:
    Quart answered ``405 Method Not Allowed`` with its own HTML error page, and
    the page reported

        "Server-side search failed: Server returned HTML instead of JSON
         (HTTP 405). This usually means an auth/session redirect…"

    which reads like an authentication problem and is not one. Query-string
    parameters are accepted so the GET form works as well as the POST one;
    the body is still preferred because that is what the album page sends.
    """
    data = (await request.get_json(force=True, silent=True)) or {}
    album = (data.get("album") or request.args.get("album") or "").strip()
    artist = (data.get("artist") or request.args.get("artist") or "").strip()
    existing_mbid = (
        data.get("existing_mbid") or request.args.get("existing_mbid") or ""
    ).strip()

    if not album or not artist:
        return jsonify({"error": "Missing album or artist"}), 400

    if not _musicbrainz_available():
        return _musicbrainz_unavailable()

    try:
        result, status_code = await asyncio.wait_for(
            asyncio.to_thread(
                _lookup_musicbrainz_album_payload,
                artist, album, existing_mbid,
            ),
            timeout=_MB_LOOKUP_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "MusicBrainz album lookup timed out",
            artist=artist, album=album,
            timeout_s=_MB_LOOKUP_DEADLINE_SECONDS,
        )
        return _musicbrainz_timeout()

    return jsonify(result), status_code


@album_bp.route("/<path:artist>/<path:album>/freshness", methods=["GET"])
async def api_album_freshness(artist: str, album: str) -> Any:
    """Compare the album's database timestamps with its files' newest mtime.

    Backs the scan sheet's "Skip if files unchanged" control: the page shows
    both times before a remote scan and can skip when nothing changed.
    """
    artist, album = unquote(artist), unquote(album)
    from services.metadata.album_freshness_service import album_freshness

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(album_freshness, artist, album),
            timeout=_MB_LOOKUP_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        return jsonify({"success": False, "error": "Timed out comparing files"}), 504
    return jsonify({"success": True, **result})


@album_bp.route("/musicbrainz/release-group/releases", methods=["POST"])
async def api_release_group_releases() -> Any:
    """Fetch all specific releases in a MusicBrainz release group."""
    data = (await request.get_json(force=True, silent=True)) or {}
    rg_mbid = (data.get("release_group_mbid") or "").strip()
    if not rg_mbid:
        return jsonify({"error": "release_group_mbid is required"}), 400
        
    if not _musicbrainz_available():
        return _musicbrainz_unavailable()

    try:
        result, status_code = await asyncio.wait_for(
            asyncio.to_thread(
                lambda: _pop_status(
                    get_release_group_releases(
                        rg_mbid, include_track_counts=True
                    )
                )
            ),
            timeout=_MB_LOOKUP_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "MusicBrainz release-group browse timed out",
            release_group_mbid=rg_mbid,
            timeout_s=_MB_LOOKUP_DEADLINE_SECONDS,
        )
        return _musicbrainz_timeout()

    return jsonify(result), status_code


@album_bp.route("/musicbrainz/compare", methods=["POST"])
async def api_album_musicbrainz_compare() -> Any:
    """Compare MusicBrainz release tracks with library tracks."""
    data = (await request.get_json(force=True, silent=True)) or {}
    rg_mbid = (data.get("release_group_mbid") or "").strip()
    artist = (data.get("artist") or "").strip()
    album = (data.get("album") or "").strip()

    if not rg_mbid or not artist or not album:
        return jsonify({"error": "release_group_mbid, artist, and album are required"}), 400
        
    if not _musicbrainz_available():
        return _musicbrainz_unavailable()

    try:
        result, status_code = await asyncio.wait_for(
            asyncio.to_thread(
                lambda: _pop_status(
                    compare_musicbrainz_release(artist, album, rg_mbid)
                )
            ),
            timeout=_MB_LOOKUP_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "MusicBrainz release comparison timed out",
            artist=artist, album=album, release_group_mbid=rg_mbid,
            timeout_s=_MB_LOOKUP_DEADLINE_SECONDS,
        )
        return _musicbrainz_timeout()

    return jsonify(result), status_code


@album_bp.route("/musicbrainz/propose", methods=["POST"])
async def api_album_musicbrainz_propose() -> Any:
    """Preview the metadata a MusicBrainz import WOULD write.

    Backs the album page's "Lookup MBID" review: after a release is chosen the
    page asks what a full metadata import would change, fills the Edit Album
    form with the proposed values and paints an orange bar under each changed
    field.  **Nothing is written here** — the form is only persisted when the
    user presses Save Metadata.

    ⭐ THE PROPOSAL IS STASHED SO IT SURVIVES A RELOAD. The page renders it from
    browser state, so without this a refresh lost the whole review — there was
    nothing for the already-existing "pending recommendations" loader to find,
    because only a SCAN (in "recommend only" mode) ever stashed anything.
    "Nothing is written" still holds for the TRACK data: this stores only the
    proposal envelope, which the user saves or discards.

    Body: {"artist", "album", "release_mbid"} — ``release_mbid`` may be a
    concrete release id or a release-group id.
    """
    data = (await request.get_json(force=True, silent=True)) or {}
    artist = (data.get("artist") or "").strip()
    album = (data.get("album") or "").strip()
    release_mbid = (data.get("release_mbid") or "").strip()
    # ⚠️ THE PAGE'S RELEASE GROUP SCOPES THE LOCAL READ. A split album (two
    # groups under one artist+album) must not take its "current" values from
    # the half the page is not showing.
    release_group_mbid = (
        data.get("release_group_mbid") or ""
    ).strip()

    if not artist or not album or not release_mbid:
        return jsonify({
            "success": False,
            "error": "artist, album and release_mbid are required",
            "album_changes": [],
            "track_changes": [],
        }), 400

    from services.metadata.metadata_proposal_service import propose_album_metadata

    # ⭐ FAIL FAST WHEN MUSICBRAINZ IS ALREADY DOWN.
    #
    # The page's browser aborts the fetch after 30s. Starting a proposal while
    # the circuit breaker is open only turns a clear provider outage into a
    # generic "Request timed out after 30s" with no server-side explanation.
    if not _musicbrainz_available():
        return _musicbrainz_unavailable(album_changes=[], track_changes=[])

    # ⭐ OFF THE EVENT LOOP, WITH A DEADLINE.
    #
    # The proposal makes several globally rate-limited MusicBrainz calls. Run
    # inline, a slow or 503-ing provider froze this hypercorn worker for the
    # whole request — every other request in the worker stalled, and the page
    # saw a bare "Request timed out after 30s" because the CLIENT gave up first.
    # The deadline sits BELOW that 30s so the page gets an actionable message.
    # The worker thread may finish later; that is harmless and keeps the release
    # cache warm.
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(
                propose_album_metadata,
                artist, album, release_mbid,
                release_group_mbid=release_group_mbid,
            ),
            timeout=_MB_LOOKUP_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Album metadata proposal timed out",
            artist=artist, album=album, release_mbid=release_mbid,
            timeout_s=_MB_LOOKUP_DEADLINE_SECONDS,
        )
        return _musicbrainz_timeout(album_changes=[], track_changes=[])
    except Exception as exc:
        logger.error(
            "Album metadata proposal failed",
            artist=artist, album=album, release_mbid=release_mbid, error=str(exc),
        )
        return jsonify({"success": False, "error": str(exc),
                        "album_changes": [], "track_changes": []}), 500

    # ⭐ Persist so the review survives a reload until saved or discarded.
    # A failure is REPORTED, never swallowed: the user would otherwise approve
    # a diff that silently vanishes on the next page view.
    if result.get("success"):
        try:
            from services.metadata.pending_update_service import (
                stash_album_recommendations,
            )
            await asyncio.to_thread(
                stash_album_recommendations, artist, album, result
            )
        except Exception as exc:
            logger.warning(
                "Could not stash album metadata proposal",
                artist=artist, album=album, error=str(exc),
            )
            result["stash_warning"] = (
                "This review could not be saved to the database, so it will not "
                "survive a page reload."
            )

    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@album_bp.route("/discogs", methods=["POST"])
async def api_album_discogs_lookup() -> Any:
    """Lookup album on Discogs."""
    data = (await request.get_json(force=True, silent=True)) or {}
    album = data.get("album", "")
    artist = data.get("artist", "")
    
    if not album or not artist:
        return jsonify({"error": "Missing album or artist"}), 400
        
    result, status_code = _pop_status(lookup_discogs_album(artist, album))
    return jsonify(result), status_code


@album_bp.route("/majority-artist", methods=["POST"])
async def api_album_majority_artist() -> Any:
    """Get the most common artist from all tracks in an album."""
    data = (await request.get_json(silent=True)) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    
    if not artist or not album:
        return jsonify({"error": "Missing required fields"}), 400
        
    result, status_code = _pop_status(get_majority_artist(artist, album))
    return jsonify(result), status_code


@album_bp.route("/add-to-missing-releases", methods=["POST"])
async def api_album_add_to_missing_releases() -> Any:
    """Add an album to the missing releases tracking list."""
    data = (await request.get_json(silent=True)) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    year = data.get("year", "").strip()
    
    if not artist or not album:
        return jsonify({"error": "Artist and album are required"}), 400
        
    result, status_code = _pop_status(add_album_to_missing_releases(artist, album, year))
    return jsonify(result), status_code


@album_bp.route("/musicbrainz/best-release", methods=["POST"])
async def api_album_musicbrainz_best_release() -> Any:
    """Find the best matching release inside a release group for a local album."""
    data = (await request.get_json(force=True, silent=True)) or {}
    rg_mbid = (data.get("release_group_mbid") or "").strip()
    artist = (data.get("artist") or "").strip()
    album = (data.get("album") or "").strip()

    if not rg_mbid:
        return jsonify({"success": False, "error": "release_group_mbid is required"}), 400
        
    result, status_code = _pop_status(get_musicbrainz_best_release(artist, album, rg_mbid))
    return jsonify(result), status_code


@album_bp.route("/musicbrainz/release/tracks", methods=["POST"])
async def api_album_musicbrainz_release_tracks() -> Any:
    """Fetch the track list for a specific MusicBrainz release."""
    data = (await request.get_json(force=True, silent=True)) or {}
    release_mbid = (data.get("release_mbid") or "").strip()
    
    if not release_mbid:
        return jsonify({"success": False, "error": "release_mbid is required"}), 400
        
    tracks = get_musicbrainz_release_tracks(release_mbid)
    if isinstance(tracks, tuple):
        tracks, status_code = tracks
    else:
        status_code = 200
    if not isinstance(tracks, dict):
        return jsonify({
            "success": True,
            "release_mbid": release_mbid,
            "tracks": tracks or [],
        }), status_code
    return jsonify(tracks), status_code


@album_bp.route("/library-tracks", methods=["GET"])
def api_album_library_tracks() -> Any:
    """Get all library tracks for a specific artist/album."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album required"}), 400
    try:
        from services.metadata.album_missing_service import get_library_tracks
        tracks = get_library_tracks(artist, album)
        return jsonify({"tracks": tracks})
    except Exception as exc:
        logger.error("Failed to get library tracks", error=str(exc))
        return jsonify({"error": str(exc)}), 500


@album_bp.route("/repair-from-paths", methods=["POST"])
async def api_album_repair_from_paths() -> Any:
    """Re-derive an album's tags from the FOLDERS its files sit in.

    Body (all optional)::

        {"dry_run": true}          # DEFAULT — report only
        {"dry_run": false}         # write the rows
        {"write_file_tags": false} # DEFAULT — DB only

    Backs the album page's "Repair from paths" action. A merge used to rewrite
    the ALBUM TAG of every file of every source album without checking where the
    file lived, so a foreign rip kept its path while its tag claimed the other
    album — and the tag that identified its true album was overwritten, leaving
    the PATH as the only surviving evidence.

    ``dry_run`` defaulting to true is deliberate: reading an album out of a folder
    name is a heuristic, and the caller is shown the proposed changes first. The
    file tags are NOT rewritten by default either — the DB is what the album page
    and the playlist builders read, and a tag write is the irreversible half.
    """
    from services.metadata.album_path_repair_service import (
        repair_album_from_paths,
    )

    data = (await request.get_json(silent=True)) or {}
    artist = str(data.get("artist") or "").strip()
    album = str(data.get("album") or "").strip()
    if not artist or not album:
        return jsonify({"success": False, "error": "artist and album required"}), 400

    def _as_bool(value: Any, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().casefold() not in ("", "0", "false", "no", "off")
        return bool(value)

    try:
        result = await asyncio.to_thread(
            repair_album_from_paths,
            artist,
            album,
            dry_run=_as_bool(data.get("dry_run"), default=True),
            write_file_tags=_as_bool(data.get("write_file_tags"), default=False),
        )
    except Exception as exc:
        logger.error(
            "Album repair from paths failed", artist=artist, album=album, error=str(exc)
        )
        return jsonify({"success": False, "error": str(exc)}), 500

    return jsonify(result)


@album_bp.route("/missing-tracks", methods=["GET"])
def api_album_missing_tracks() -> Any:
    """The album's missing tracks — read from the database only by default.

    The MusicBrainz release fetch and the missing-set computation are done by
    the SCAN (``scan_stage_runner`` refreshes ``missing_album_tracks`` per
    album). This endpoint used to recompute on every request, and the artist
    page requests it ONCE PER OWNED ALBUM on load, so opening an artist page
    fired that many MusicBrainz calls — which queued behind the shared 1 req/s
    throttle whenever a scan was running and froze the worker.

    ``refresh=1`` recomputes on demand — the album page's Lookup MBID calls
    this with the release it just resolved (``release_mbid=<id>``), so the
    missing list is measured against THAT release (the same computation the
    popularity scan runs), then rendered into the tracklist. Page loads keep
    the DB-only path.
    """
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album required"}), 400
    refresh = request.args.get("refresh", "").strip().lower() in ("1", "true", "yes", "on")
    release_mbid = request.args.get("release_mbid", "").strip()
    try:
        if refresh:
            from services.metadata.album_missing_service import get_missing_tracks
            result = get_missing_tracks(artist, album, release_mbid=release_mbid or None)
            # ONE line that names the gate. "10 and 11 are absent" is
            # answerable from this — in_library / queued / rejected — instead
            # of by guessing which of the four filters swallowed them.
            logger.info(
                "[ALBUM] missing-tracks refresh",
                artist=artist,
                album=album,
                mb_total=result.get("mb_total"),
                library_count=result.get("library_count"),
                missing_count=result.get("missing_count"),
                excluded=result.get("excluded"),
            )
        else:
            from services.metadata.album_missing_service import get_missing_tracks_from_db
            result = get_missing_tracks_from_db(artist, album)
        return jsonify(result)
    except Exception as exc:
        logger.error("Failed to get missing tracks", error=str(exc))
        return jsonify({"error": str(exc)}), 500


@album_bp.route("/tracklist-csv", methods=["POST"])
async def api_album_tracklist_csv() -> Any:
    """Use an uploaded CSV tracklist as this album's missing-track source.

    For a custom album that is not on MusicBrainz/Discogs: parses a liberal
    CSV tracklist (header or positional: ``title``, ``number,title``,
    ``disc,number,title``), computes which tracks the library is missing,
    persists them to ``missing_album_tracks`` (the same table the MB release
    comparison writes, so the existing missing list + Download Missing Tracks
    flow just works) and marks the album ``album_lookup_skip`` so the scan
    stops searching MusicBrainz/Discogs for it.
    """
    body = await request.get_json() or {}
    artist = str(body.get("artist") or "").strip()
    album = str(body.get("album") or "").strip()
    csv_text = str(body.get("csv") or "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album are required"}), 400
    if not csv_text:
        return jsonify({"error": "csv is empty"}), 400
    try:
        from services.metadata.album_missing_service import import_csv_tracklist

        # ⚠️ OFF THE EVENT LOOP. The import issues several DB statements (a
        # flag write on ``tracks``, the library read, the queue scan, the
        # persist), and while a scan is running any of them can WAIT for a
        # pooled connection (``db_pool_timeout`` is 30s) or for a row lock on
        # the album's tracks. Run inline, that wait froze every other request
        # in this process — the page saw a bare "Request timed out after 30s"
        # with no server-side error, because the client gave up first.
        # ``to_thread`` matches the hub/lookup endpoints below and lets the
        # import finish even if the browser stops waiting.
        result = await asyncio.to_thread(import_csv_tracklist, artist, album, csv_text)
        return jsonify(result)
    except Exception as exc:
        logger.error("CSV tracklist import failed", artist=artist, album=album, error=str(exc))
        return jsonify({"error": str(exc)}), 500


@album_bp.route("/csv/apply", methods=["POST"])
async def api_album_csv_apply() -> Any:
    """Apply reviewed CSV title/artist corrections to this album's tracks."""
    body = await request.get_json(silent=True) or {}
    artist = str(body.get("artist") or "").strip()
    album = str(body.get("album") or "").strip()
    corrections = body.get("corrections")
    if not isinstance(corrections, list) or not corrections:
        return jsonify({"success": False, "error": "corrections are required"}), 400
    try:
        from services.metadata.album_missing_service import (
            apply_csv_track_corrections,
        )

        result = await asyncio.to_thread(
            apply_csv_track_corrections,
            artist,
            album,
            corrections,
            sync_to_file=bool(body.get("sync_to_file", True)),
        )
        status = 200 if result.get("success") else 400
        return jsonify(result), status
    except Exception as exc:
        logger.error("Applying CSV track corrections failed", artist=artist, album=album, error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500


@album_bp.route("/lookup-skip", methods=["POST"])
async def api_album_lookup_skip() -> Any:
    """Save ONLY the "Do not search album release" (custom album) flag.

    The flag used to be a checkbox on the big Edit Album Metadata form, so
    toggling ONE setting cost the whole save — the album → tracks DB fan-out
    plus a concurrent write of every file tag — which timed out on large
    albums for a value that is a single album-wide UPDATE. The page now posts
    here from the block's own Save button.
    """
    body = await request.get_json() or {}
    artist = str(body.get("artist") or "").strip()
    album = str(body.get("album") or "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album are required"}), 400
    try:
        from services.metadata.album_lookup_skip_service import set_album_lookup_skip

        skip = bool(body.get("skip"))
        set_album_lookup_skip(artist, album, skip)
        return jsonify({"success": True, "skip": skip})
    except Exception as exc:
        logger.error("Album lookup-skip save failed", artist=artist, album=album, error=str(exc))
        return jsonify({"error": str(exc)}), 500


@album_bp.route("/cover-detection", methods=["POST"])
async def api_run_album_cover_detection() -> Any:
    """Run the deep cover-song detector across this album's tracks.

    Started in the background: the pass makes several MusicBrainz round trips
    per track and can take minutes on a large album, so the request must not
    wait for it. The detector persists every verdict itself.
    """
    body = await request.get_json(force=True, silent=True) or {}
    artist = str(body.get("artist") or "").strip()
    album = str(body.get("album") or "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album are required"}), 400

    from services.enrichment.cover_detection_service import start_cover_detection

    result = start_cover_detection("album", artist=artist, album=album, force=True)
    if not result.get("started"):
        return jsonify({"error": result.get("error") or "Could not start cover detection"}), 409
    return jsonify({
        "success": True,
        "message": f"Cover detection started for '{album}'",
    })


@album_bp.route("/duplicate-tracks", methods=["GET"])
def api_album_duplicate_tracks() -> Any:
    """Tracks on this album that were downloaded more than once.

    Same duplicate definition as the artist-corrections page (identical
    title/artist/position in the album, version-variant file names excluded),
    scoped to ONE album so the album page can flag its own tracklist rows.
    """
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    release_mbid = request.args.get("release_mbid", "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album required"}), 400
    try:
        from services.metadata.album_missing_service import find_duplicate_tracks
        return jsonify(find_duplicate_tracks(artist, album, release_mbid))
    except Exception as exc:
        logger.error("Failed to find duplicate tracks", error=str(exc))
        return jsonify({"error": str(exc)}), 500


@album_bp.route("/summary", methods=["GET"])
def api_album_summary() -> Any:
    """One read for the album page's missing and duplicate findings."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    release_mbid = request.args.get("release_mbid", "").strip()
    if not artist or not album:
        return jsonify({"success": False, "error": "artist and album required"}), 400
    try:
        from services.metadata.album_summary_service import build_album_summary

        return jsonify(build_album_summary(artist, album, release_mbid))
    except Exception as exc:
        logger.error(
            "Album summary failed", artist=artist, album=album, error=str(exc)
        )
        return jsonify({"success": False, "error": str(exc)}), 500


@album_bp.route("/title-mismatches", methods=["GET"])
def api_album_title_mismatches() -> Any:
    """Compare library track titles against the full MusicBrainz release tracklist."""
    artist = request.args.get("artist", "").strip()
    album = request.args.get("album", "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album required"}), 400
    try:
        from services.metadata.album_missing_service import get_title_mismatches
        result = get_title_mismatches(artist, album)
        return jsonify(result)
    except Exception as exc:
        logger.error("Failed to get title mismatches", error=str(exc))
        return jsonify({"error": str(exc)}), 500


@album_bp.route("/bulk-tag", methods=["POST"])
async def api_album_bulk_tag() -> Any:
    """Add genre tags to multiple selected tracks."""
    payload = (await request.get_json(silent=True)) or {}
    from services.metadata.album_service import bulk_tag_tracks
    result, code = bulk_tag_tracks(payload)
    if code == 200 and result.get("success"):
        from helpers.logging_config import log_unified
        log_unified(f"[ALBUM] Bulk-tagged {result.get('updated_count') or 0} track(s) ({payload.get('artist') or '?'} - {payload.get('album') or '?'})")
    return jsonify(result), code


@album_bp.route("/bulk-delete", methods=["POST"])
async def api_album_bulk_delete() -> Any:
    """Delete multiple tracks from the DB."""
    payload = (await request.get_json(silent=True)) or {}
    from services.metadata.album_service import bulk_delete_tracks
    result, code = bulk_delete_tracks(payload)
    return jsonify(result), code


@album_bp.route("/merge-releases", methods=["POST"])
async def api_album_merge_releases() -> Any:
    """Make ONE release win for every track and file in the album folder.

    Reported: *"When two releases aren't aligned with the same MBID, it shows as
    a warning on the album page that one or two other releases are different, but
    when I go to one of the other releases and look up mbid, it says it matches,
    but doesn't offer the corrections. Can we have a button to select merge
    releases that will merge all other releases in to the release on the page
    that's being used?"*

    Two cases, and they need DIFFERENT machinery:

    * **Same release group** — ``unify_album_release_identity`` is the
      purpose-built repair. It fans the release id plus every release-level
      field (barcode, catalogue number, country, media, totals, dates) across
      all rows AND all files, and stamps the correction so a Navidrome import
      cannot revert it.

    * **Different release groups** — the unifier REFUSES by design
      (``skipped: multiple_groups``), because two groups normally mean two
      genuinely different albums. Here the user has explicitly said they are one
      album, so ``apply_album_wide_ids`` is used instead: it scopes to BOTH
      groups, so the target id reaches the rows the unifier would have left
      alone. A follow-up unify then carries the release-level fields.

    Both write the FILES as well as the DB — that is what stops Navidrome
    re-splitting the album on its next scan.
    """
    payload = (await request.get_json(silent=True)) or {}
    artist = str(payload.get("artist") or "").strip()
    album = str(payload.get("album") or "").strip()
    release_mbid = str(payload.get("release_mbid") or "").strip()
    release_group_mbid = str(payload.get("release_group_mbid") or "").strip()

    if not artist or not album:
        return jsonify({"success": False, "error": "artist and album are required"}), 400
    if not release_mbid:
        return jsonify(
            {
                "success": False,
                "error": (
                    "This page has no release id, so there is nothing to merge "
                    "toward. Pick a release for the album first."
                ),
            }
        ), 400

    from services.metadata.album_release_unify_service import (
        unify_album_release_identity,
    )

    result: dict[str, Any] = dict(
        unify_album_release_identity(
            artist,
            album,
            release_group_mbid=release_group_mbid or None,
            preferred_release_mbid=release_mbid,
        )
    )
    skipped = str(result.get("skipped") or "")

    if skipped == "multiple_groups":
        # The folder really holds rows from two release groups. The user has
        # asked for them to become one release, so fan the target across the
        # whole album first, then let the unifier apply the release-level
        # fields now that every row names one group.
        #
        # ⚠️ ``update_album_ids`` UNFILTERED, not ``apply_album_wide_ids``:
        # the latter scopes to a single ``previous_release_group_mbid``, so it
        # cannot cover a folder with three families. Here the intent is
        # explicitly "one album", and ``update_album_ids`` already refuses a
        # release-group id as the target (409), so the route stays safe.
        from services.metadata.album_service import update_album_ids

        try:
            with db_session() as session:
                other_groups = [
                    str(row[0]).strip()
                    for row in session.execute(
                        text(
                            "SELECT DISTINCT musicbrainz_releasegroupid FROM tracks "
                            "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                            "  AND LOWER(COALESCE(album, '')) = LOWER(:album) "
                            "  AND COALESCE(musicbrainz_releasegroupid, '') <> '' "
                            "  AND LOWER(musicbrainz_releasegroupid) <> LOWER(:rg)"
                        ),
                        {"artist": artist, "album": album, "rg": release_group_mbid},
                    ).fetchall()
                    if row[0]
                ]
        except Exception as exc:
            logger.warning("Could not read the album's release groups", error=str(exc))
            other_groups = []

        fan_payload: dict[str, Any] = {
            "artist": artist,
            "album": album,
            "musicbrainz_release_id": release_mbid,
        }
        if release_group_mbid:
            fan_payload["musicbrainz_release_group_id"] = release_group_mbid
        fan, fan_code = update_album_ids(fan_payload)
        if fan_code != 200 or not fan.get("success"):
            return jsonify(
                {
                    "success": False,
                    "error": str(fan.get("error") or "Could not merge the releases."),
                }
            ), fan_code if fan_code in (400, 409) else 400

        result = {
            "success": True,
            "rows_updated": fan.get("rows_updated", 0),
            "files_updated": fan.get("files_updated", 0),
            "release_id": release_mbid,
            "merged_groups": [release_group_mbid, *other_groups],
        }
        # Now that every row names the same group, the unifier can carry the
        # barcode / catalogue number / country / totals onto all of them.
        retry = unify_album_release_identity(
            artist,
            album,
            release_group_mbid=release_group_mbid or None,
            preferred_release_mbid=release_mbid,
        )
        if not str(retry.get("skipped") or ""):
            result["rows_updated"] = retry.get("rows_updated", result["rows_updated"])
            result["files_updated"] = retry.get("files_updated", result["files_updated"])
        else:
            result["fields_skipped"] = retry.get("skipped")

    if skipped and skipped not in ("", "multiple_groups"):
        # already_consistent is a success (nothing to do); the rest are not.
        if skipped == "already_consistent":
            return jsonify(
                {
                    "success": True,
                    "rows_updated": 0,
                    "files_updated": 0,
                    "release_id": release_mbid,
                    "message": "Every track already uses this release.",
                }
            ), 200
        return jsonify(
            {
                "success": False,
                "error": _MERGE_SKIP_MESSAGES.get(skipped, f"Could not merge: {skipped}"),
                "skipped": skipped,
                "release_id": result.get("release_id") or "",
            }
        ), 400

    try:
        from helpers.logging_config import log_unified

        log_unified(
            f"[ALBUM] Merged every track into release {release_mbid} "
            f"({artist} - {album}): {result.get('rows_updated', 0)} row(s), "
            f"{result.get('files_updated', 0)} file(s)"
        )
    except Exception:
        pass

    result["success"] = True
    return jsonify(result), 200


#: Plain-English reasons ``unify_album_release_identity`` can decline.
_MERGE_SKIP_MESSAGES: dict[str, str] = {
    "missing_album": "That artist and album could not be found.",
    "too_few_tracks": "There is only one track — nothing to merge.",
    "no_group": "No track carries a release-group id, so the merge cannot be scoped.",
    "no_canonical": "MusicBrainz could not resolve a release for this album.",
    "db_failed": "The database update failed.",
}


@album_bp.route("/update-ids", methods=["POST"])
async def api_album_update_ids() -> Any:
    """Update MusicBrainz/Discogs release IDs for an album's tracks."""
    payload = (await request.get_json(silent=True)) or {}
    from services.metadata.album_service import update_album_ids
    result, code = update_album_ids(payload)
    if code == 200 and result.get("success"):
        from helpers.logging_config import log_unified
        log_unified(f"[ALBUM] Updated album IDs ({payload.get('artist') or '?'} - {payload.get('album') or '?'})")
    return jsonify(result), code


@album_bp.route("/popularity-report")
async def api_album_popularity_report() -> Any:
    """Download one album's tracks as CSV, ordered most popular first.

    The album-scoped twin of ``artist_routes.api_artist_popularity_report``:
    same columns, same ordering rule, same BOM — one file per album instead of
    one per artist, so a single release can be inspected (or diffed against a
    re-scan) without filtering the artist's whole catalogue in a spreadsheet.

    Scoped by artist AND album, because album titles are NOT unique —
    "Greatest Hits" exists a thousand times over, so an album-only filter would
    merge every artist's hits album into one report.
    """
    artist = str(request.args.get("artist") or "").strip()
    album = str(request.args.get("album") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400
    if not album:
        return jsonify({"error": "album is required"}), 400

    # Reads every track on the album, so it runs OFF the event loop — the
    # async ratchet exempts a handler only when it offloads.
    #
    # Same index refresh as the artist and collection exports: the
    # ``playlists_included_in`` column is otherwise blank until a full scan ends.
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
            album=album,
            review=_review,
            only_review_low_confidence=_only_review,
        )
    except Exception as exc:
        logger.error(
            "Album popularity report failed",
            artist=artist, album=album, error=str(exc),
        )
        return jsonify({"error": str(exc)}), 500

    filename = popularity_report_filename(artist=artist, album=album)
    return Response(
        # ``\ufeff`` (UTF-8 BOM): titles carry accents, and without it Excel
        # reads the file as the local codepage and mangles them.
        "\ufeff" + report,
        mimetype="text/csv",
        # The name is already stripped of quotes and separators by
        # ``popularity_report_filename`` — a raw album title would break the
        # header (and any header-injection attempt with it).
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
