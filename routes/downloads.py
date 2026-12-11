"""Download management routes.

Handles:
- Download folder display and matching.
- Queue item management (add, cancel, retry).
- MusicBrainz matching workflows.
- Download orchestration triggers.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from quart import Blueprint, jsonify, request
from sqlalchemy import text

from api_clients.slskd_http import SlskdHttpClient
from db.engine import db_session
from db.repositories.queue import (
    get_queue_display_items,
    get_queue_status_counts,
    insert_queue_item,
    update_queue_item,
)
from db.repositories.queue_admin import clear_queue as _clear_queue
from helpers.config_helpers import get_config
from helpers.metadata_reader import read_mp3_metadata

# Exported from services.downloads.__init__.py
from services.downloads import (
    apply_musicbrainz_match,
    auto_match_folder,
    auto_recommend_folder_match,
    check_folder_duplicates,
    discover_files,
    get_release_status,
    get_release_tracks,
    get_scan_progress,
    match_folder,
    process_album_existing,
    scan_downloads,
    scheduler_status,
    start_scheduler,
    stop_scheduler,
    verify_moved_files,
)
from services.downloads.download_folder_service import (
    associate_folder_to_release,
    cancel_folder_downloads,
    delete_download_folder,
    delete_folder_track,
    get_folder_details,
    get_folder_groups_with_musicbrainz,
    get_folder_tracks,
    get_unmatched_folders,
    match_folder_to_release,
    move_folder_track_to_library,
    refresh_folder_matches,
)
from services.downloads.download_organize_service import (
    merge_folders,
    organize_folder,
    organize_track,
)
from services.downloads.download_pipeline_service import (
    run_pipeline,
    start_release_download,
    sync_transfers,
)
from services.downloads.download_processing_service import (
    process_albums as _process_albums_impl,
    process_single_file as _process_single_file_impl,
)
from services.downloads.match_orchestrator import apply_mbid_match_batch
from services.downloads.slskd_service import SlskdService
from services.metadata.artist_scan_service import fetch_missing_release_tracklist
from services.queue.queue_constraints import (
    ACTIVE_SECTION,
    FAILED_SECTION,
    QUEUE_DISPLAY_STATUSES,
    READY_SECTION,
)
from services.queue.queue_orchestrator import process_next_batch
from services.queue.queue_signal import signal_new_item

#: Retained for compatibility and as the single source of truth for "which
#: statuses the queue page shows". Kept as an alias of the shared constant so
#: there is exactly ONE definition of that set.
#:
#: ⚠️ This used to be ACTIVE|FAILED|PENDING_RETRY, which excluded
#: ``unmatched``/``matched``/``pending_match``/``discovered`` — the statuses the
#: CLIENT's "Queued" pill counted. That is why the page showed "74 queued" above
#: a list of 18 and no amount of paging reconciled them.
QUEUE_LISTED_STATUSES: frozenset[str] = QUEUE_DISPLAY_STATUSES

logger = structlog.get_logger(__name__)
downloads_bp = Blueprint("downloads", __name__)


# =============================================================================
# ✅ FOLDER APIs
# =============================================================================

@downloads_bp.route("/api/downloads/folder-groups")
def api_get_folder_groups() -> Any:
    return jsonify(get_folder_groups_with_musicbrainz())


@downloads_bp.route("/api/downloads/grouped-folders")
def api_get_grouped_folders() -> Any:
    """Alias used by monitor JS — returns same data as folder-groups."""
    return jsonify(get_folder_groups_with_musicbrainz())


@downloads_bp.route("/api/downloads/unmatched-folders")
async def api_get_unmatched_folders() -> Any:
    """Folders under the downloads dir not tracked as MusicBrainz releases.

    ⚠️ OFFLOADED. This walks the whole downloads tree and stats every file in
    every candidate folder — seconds on a local disk, tens of seconds on a
    network mount. As a plain ``def`` it held a threadpool slot for its full
    duration; running it inline on the event loop would freeze the worker. Every
    other heavy route in this file already uses ``to_thread``.

    The service now bounds itself (see ``_FOLDERS_SCAN_BUDGET_SECONDS``), so this
    always answers inside the client's timeout and reports ``truncated`` when it
    stopped early.
    """
    import asyncio

    return jsonify(await asyncio.to_thread(get_unmatched_folders))


@downloads_bp.route("/api/downloads/queue/albums")
def api_queue_albums() -> Any:
    """Distinct albums currently in the download queue, for folder matching.

    Matching a folder to a release used to start from a blank MusicBrainz
    search, so an album that was already queued (and therefore already has a
    release id) had to be found again by hand. The monitor shows these first,
    with the search underneath for anything else.
    """
    # ⚠️ EXCLUDE ALREADY-IMPORTED ROWS. A picker offering to match a folder to an
    # album that is already in the library is noise at best and misleading at
    # worst. See ``QUEUE_ALBUM_PICKER_STATUSES`` for why ``completed`` stays in.
    from services.queue.queue_constraints import QUEUE_ALBUM_PICKER_STATUSES

    statuses = sorted(QUEUE_ALBUM_PICKER_STATUSES)
    try:
        from sqlalchemy import bindparam

        with db_session() as session:
            rows = session.execute(
                text("""
                    SELECT album, album_artist, artist, release_mbid,
                           release_id, release_source,
                           musicbrainz_releasegroupid, cover_art_url
                    FROM download_queue
                    WHERE COALESCE(TRIM(album), '') <> ''
                      AND status IN :statuses
                """).bindparams(bindparam("statuses", expanding=True)),
                {"statuses": statuses},
            ).mappings().all() or []
    except Exception as exc:
        logger.error("Failed to list queue albums", error=str(exc))
        return jsonify({"success": False, "albums": [], "error": str(exc)}), 500

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in rows:
        row = dict(raw)
        album = str(row.get("album") or "").strip()
        if not album:
            continue
        artist = str(row.get("album_artist") or row.get("artist") or "").strip()
        key = (artist.casefold(), album.casefold())
        entry = groups.setdefault(key, {
            "artist": artist,
            "album": album,
            "release_mbid": "",
            "release_group_mbid": "",
            "release_id": "",
            "mb_id": "",
            "cover_art_url": "",
            "track_count": 0,
        })
        entry["track_count"] += 1
        if not entry["release_mbid"] and str(row.get("release_mbid") or "").strip():
            entry["release_mbid"] = str(row["release_mbid"]).strip()
        if (
            not entry["release_group_mbid"]
            and str(row.get("musicbrainz_releasegroupid") or "").strip()
        ):
            entry["release_group_mbid"] = str(row["musicbrainz_releasegroupid"]).strip()
        # Older / other queueing paths store the release id in ``release_id``
        # and do not fill ``release_mbid``. Only a MUSICBRAINZ id is usable for
        # association (a Discogs id would be resolved as a MusicBrainz id).
        _source = str(row.get("release_source") or "").strip().lower()
        _release_id = str(row.get("release_id") or "").strip()
        if _release_id and _source in ("", "musicbrainz") and not entry["release_id"]:
            entry["release_id"] = _release_id
        if not entry["cover_art_url"] and str(row.get("cover_art_url") or "").strip():
            entry["cover_art_url"] = str(row["cover_art_url"]).strip()

    albums: list[dict[str, Any]] = []
    for entry in groups.values():
        entry["mb_id"] = (
            entry["release_mbid"] or entry["release_group_mbid"] or entry["release_id"]
        )
        # No MusicBrainz id means the folder cannot be associated with it; it
        # would only be an unselectable row.
        if not entry["mb_id"]:
            continue
        albums.append(entry)
    albums.sort(key=lambda item: (
        item["artist"].casefold(), item["album"].casefold(),
    ))
    return jsonify({"success": True, "albums": albums, "count": len(albums)})


@downloads_bp.route("/api/downloads/folder/match", methods=["POST"])
async def api_match_folder_to_release() -> Any:
    """Copy an unmatched folder into the library as a MusicBrainz release."""
    payload = (await request.get_json(silent=True)) or {}
    folder_path = (payload.get("folder_path") or "").strip()
    mb_id = (payload.get("mb_id") or payload.get("mbid") or "").strip()
    if not folder_path or not mb_id:
        return jsonify({"success": False, "error": "folder_path and mb_id (release/release-group URL or ID) are required"}), 400
        
    # Filesystem + DB work — offload so the event loop stays responsive.
    return jsonify(await asyncio.to_thread(match_folder_to_release, folder_path, mb_id))


@downloads_bp.route("/api/downloads/folder/associate", methods=["POST"])
async def api_associate_folder_to_release() -> Any:
    """Phase 1 of the two-phase folder-match flow: record the folder → release
    association WITHOUT moving any files. The folder stays passive on disk."""
    payload = (await request.get_json(silent=True)) or {}
    folder_path = (payload.get("folder_path") or "").strip()
    mb_id = (payload.get("mb_id") or payload.get("mbid") or "").strip()
    if not folder_path or not mb_id:
        return jsonify({"success": False, "error": "folder_path and mb_id (release/release-group URL or ID) are required"}), 400
        
    return jsonify(await asyncio.to_thread(associate_folder_to_release, folder_path, mb_id))


@downloads_bp.route("/api/downloads/folder/match-tracklist")
async def api_folder_match_tracklist() -> Any:
    """Track titles for the release a download folder is matched to.

    A matched folder's row shows WHICH release it was associated with, but a
    match is only verifiable if you can see what is inside it: the row's own
    artist/album line comes from the files' tags, which is exactly what a
    wrong match leaves looking plausible. This backs the row's expander.

    Cache-first via ``missing_releases.tracklist`` (one indexed SELECT for a
    release that has been looked at before); only an uncached release reaches
    MusicBrainz, so opening rows does not monopolise the shared 1 req/s
    throttle.
    """
    release_mbid = request.args.get("release_mbid", "").strip()
    if not release_mbid:
        return jsonify({"success": False, "error": "release_mbid is required"}), 400

    try:
        titles = await asyncio.to_thread(fetch_missing_release_tracklist, release_mbid, "")
    except Exception as exc:
        logger.warning(
            "Folder match tracklist lookup failed",
            release_mbid=release_mbid,
            error=str(exc),
        )
        titles = []

    return jsonify({
        "success": True,
        "release_mbid": release_mbid,
        "tracklist": titles,
    })


@downloads_bp.route("/api/downloads/confirm-match", methods=["POST"])
async def api_confirm_folder_match() -> Any:
    """Phase 2 of the two-phase folder-match flow: confirm an associated
    folder — write tags, format the path, move the files to /music and
    remove the folder from the Matched Folders list."""
    payload = (await request.get_json(silent=True)) or {}
    folder_path = (payload.get("folder_path") or "").strip()
    release_mbid = (
        payload.get("release_mbid")
        or payload.get("mb_id")
        or payload.get("mbid")
        or ""
    ).strip()
    
    if not folder_path or not release_mbid:
        return jsonify({"success": False, "error": "folder_path and release_mbid are required"}), 400
        
    return jsonify(await asyncio.to_thread(match_folder_to_release, folder_path, release_mbid))


@downloads_bp.route("/api/downloads/folder/delete", methods=["POST"])
async def api_delete_download_folder() -> Any:
    """Delete a folder under the downloads directory (safety-railed)."""
    payload = (await request.get_json(silent=True)) or {}
    folder_path = (payload.get("folder_path") or "").strip()
    if not folder_path:
        return jsonify({"success": False, "error": "folder_path required"}), 400
        
    return jsonify(await asyncio.to_thread(delete_download_folder, folder_path))


# =============================================================================
# ✅ PER-TRACK ACTIONS (Matched Folders)
# =============================================================================

@downloads_bp.route("/api/downloads/folder/<path:folder_path>/tracks")
def api_folder_tracks(folder_path: str) -> Any:
    """List the audio tracks (files) inside a Matched-Folders folder."""
    return jsonify(get_folder_tracks(folder_path))


@downloads_bp.route("/api/downloads/folder/<path:folder_path>/track/delete", methods=["POST"])
async def api_delete_folder_track(folder_path: str) -> Any:
    """Delete ONE audio file from a Matched-Folders folder."""
    payload = (await request.get_json(silent=True)) or {}
    file_name = (payload.get("file_name") or "").strip()
    if not file_name:
        return jsonify({"success": False, "error": "file_name required"}), 400
        
    return jsonify(await asyncio.to_thread(delete_folder_track, folder_path, file_name))


@downloads_bp.route("/api/downloads/folder/<path:folder_path>/track/move", methods=["POST"])
async def api_move_folder_track(folder_path: str) -> Any:
    """Move ONE audio file from a Matched-Folders folder into the library."""
    payload = (await request.get_json(silent=True)) or {}
    file_name = (payload.get("file_name") or "").strip()
    if not file_name:
        return jsonify({"success": False, "error": "file_name required"}), 400
        
    return jsonify(await asyncio.to_thread(move_folder_track_to_library, folder_path, file_name))


@downloads_bp.route("/api/downloads/folder-matches/refresh", methods=["POST"])
async def api_refresh_folder_matches() -> Any:
    """Re-sync stored folder → release associations with the current torrent flattening."""
    return jsonify(await asyncio.to_thread(refresh_folder_matches))


@downloads_bp.route("/api/downloads/folder-status")
def api_get_folder_status() -> Any:
    """Return folder status summary (stub for now)."""
    return jsonify({"success": True, "scanning": False, "folders": [], "total": 0})


@downloads_bp.route("/api/downloads/folder-duplicates")
def api_get_folder_duplicates() -> Any:
    """Return folder duplicate info (stub for now)."""
    return jsonify({"success": True, "duplicates": [], "total": 0})


@downloads_bp.route("/api/downloads/folder/<path:folder_path>")
def api_get_folder_details(folder_path: str) -> Any:
    return jsonify(get_folder_details(folder_path))


@downloads_bp.route("/api/downloads/folder/<path:folder_path>/cancel", methods=["POST"])
def api_cancel_folder_downloads_route(folder_path: str) -> Any:
    return jsonify(cancel_folder_downloads(folder_path))


# =============================================================================
# ✅ SCAN / DISCOVERY
# =============================================================================

@downloads_bp.route("/api/downloads/scan")
def api_downloads_scan() -> Any:
    return jsonify(scan_downloads(read_mp3_metadata))


@downloads_bp.route("/api/downloads/discover", methods=["POST"])
def api_downloads_discover() -> Any:
    return jsonify(discover_files())


@downloads_bp.route("/api/downloads/scan-progress")
def api_downloads_scan_progress() -> Any:
    return jsonify(get_scan_progress())


@downloads_bp.route("/api/downloads/verify-moved-files")
def api_downloads_verify_moved() -> Any:
    minutes = int(request.args.get("minutes_old", 30))
    return jsonify(verify_moved_files(minutes))


# =============================================================================
# ✅ GROUPING / MATCHING
# =============================================================================

@downloads_bp.route("/api/downloads/folder/<path:folder_path>/match-musicbrainz", methods=["POST"])
async def api_match_folder_musicbrainz(folder_path: str) -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(match_folder, folder_path, payload))


@downloads_bp.route("/api/downloads/folder/<path:folder_path>/auto-match", methods=["POST"])
async def api_auto_match_folder_route(folder_path: str) -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(auto_match_folder, folder_path, payload))


@downloads_bp.route("/api/downloads/folder/<path:folder_path>/auto-recommend", methods=["POST"])
async def api_auto_recommend_folder_route(folder_path: str) -> Any:
    """Recommend a MusicBrainz match for an album-sized folder (> 6 audio files).

    Read-only: it searches, resolves each candidate to a concrete release,
    scores the folder's tracks against the tracklist and returns the best
    candidate above the confidence threshold. Nothing is associated until the
    user applies the suggestion.
    """
    payload = (await request.get_json(silent=True)) or {}
    folder_tracks = payload.get("folder_tracks")
    if not isinstance(folder_tracks, list):
        folder_tracks = [
            {"title": str(title)}
            for title in (payload.get("track_titles") or [])
            if str(title or "").strip()
        ]
    return jsonify(
        await asyncio.to_thread(
            auto_recommend_folder_match,
            folder_path,
            artist=str(payload.get("artist") or ""),
            album=str(payload.get("album") or ""),
            album_artist=str(payload.get("album_artist") or ""),
            audio_count=payload.get("audio_count") or 0,
            folder_tracks=folder_tracks,
        )
    )


@downloads_bp.route("/api/downloads/release/<source>/<release_id>/tracks")
def api_release_tracks_route(source: str, release_id: str) -> Any:
    return jsonify(get_release_tracks(release_id=release_id, source=source))


@downloads_bp.route("/api/downloads/folder/<path:folder_path>/duplicates", methods=["POST"])
async def api_check_duplicates_route(folder_path: str) -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(check_folder_duplicates, folder_path, payload))


@downloads_bp.route("/api/queue/apply-mbid-match-batch", methods=["POST"])
async def api_queue_apply_mbid_match_batch() -> Any:
    try:
        data = (await request.get_json(force=True, silent=True)) or {}

        queue_ids = [
            int(x)
            for x in (data.get("queue_ids") or [])
            if str(x).isdigit()
        ]

        new_mbid = (data.get("new_mbid") or "").strip()
        new_artist = (data.get("new_artist") or "").strip()
        new_album = (data.get("new_album") or "").strip()

        result = await asyncio.to_thread(
            apply_mbid_match_batch,
            queue_ids=queue_ids,
            new_mbid=new_mbid,
            new_artist=new_artist,
            new_album=new_album,
        )

        if not result.get("success"):
            return jsonify(result), 400

        return jsonify(result)

    except Exception as exc:
        logger.error("Apply MBID batch failed", error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


# =============================================================================
# ✅ ORGANIZE / MOVE / MERGE
# =============================================================================

@downloads_bp.route("/api/downloads/folder/<path:folder_path>/organize", methods=["POST"])
async def api_organize_folder_route(folder_path: str) -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(organize_folder, folder_path, payload))


@downloads_bp.route("/api/downloads/track/<int:track_index>/move", methods=["POST"])
async def api_move_track(track_index: int) -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(organize_track, track_index, payload))


@downloads_bp.route("/api/downloads/merge-folders", methods=["POST"])
async def api_merge_folders() -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(merge_folders, payload))


# =============================================================================
# ✅ PROCESSING
# =============================================================================

@downloads_bp.route("/api/downloads/process", methods=["POST"])
def api_process() -> Any:
    return jsonify(process_next_batch())


@downloads_bp.route("/api/downloads/process-one", methods=["POST"])
async def api_process_one() -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(process_single_file, payload))


@downloads_bp.route("/api/downloads/process-retry", methods=["POST"])
def api_process_retry() -> Any:
    return jsonify(process_retry_queue())


@downloads_bp.route("/api/downloads/process-albums", methods=["POST"])
def api_process_albums() -> Any:
    return jsonify(process_albums())


@downloads_bp.route("/api/downloads/albums/use-existing", methods=["POST"])
async def api_use_existing() -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(process_album_existing, payload))


@downloads_bp.route("/api/downloads/albums/apply-match", methods=["POST"])
async def api_apply_match() -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(apply_musicbrainz_match, payload))


@downloads_bp.route("/api/downloads/release-tracks", methods=["POST"])
async def api_release_status_route() -> Any:
    payload = await request.get_json()
    return jsonify(await asyncio.to_thread(get_release_status, payload))


# =============================================================================
# ✅ QUEUE
# =============================================================================

@downloads_bp.route("/api/downloads/queue")
def api_queue() -> Any:
    limit = request.args.get("limit", 100, type=int)
    offset = request.args.get("offset", 0, type=int)
    try:
        status_counts = get_queue_status_counts()

        # ⚠️ DISPLAY query, NOT ``get_active_queue``. That one is the WORK query
        # (the slskd reaper cancels stalled transfers from it and the folder
        # matcher resolves tracks from it) and deliberately excludes
        # local/discovered sources, because a disk folder is not an active
        # transfer. Act-on-it and show-it are different questions.
        #
        # ⚠️ The three sections PARTITION every displayable status, so a row
        # lands in exactly one list. ``get_active_queue`` was used for the
        # active list, which is why an ``unmatched`` local folder was counted by
        # the pills but rendered by nothing.
        active_items = get_queue_display_items(
            ACTIVE_SECTION, limit=max(1, min(limit + offset, 500)), offset=offset,
        )
        if not offset:
            active_items = active_items[:limit]

        # ``Ready`` and ``Failed`` each come from their own section query rather
        # than being sliced out of the paged active list, so their badges show
        # that section's count and every row of it is renderable.
        ready_items = get_queue_display_items(READY_SECTION, limit=min(limit, 50))
        failed_items = get_queue_display_items(FAILED_SECTION, limit=min(limit, 100))

        # ``total`` is the pager's denominator, and the pager pages the ACTIVE
        # list, so it must describe the ACTIVE section and nothing else.
        # ⚠️ NOT the sum of every displayable status: that includes the Ready
        # card's rows, which are a different list — counting them here is what
        # produced a "showing 1-18 of 74" that could never be satisfied.
        queue_total = sum(
            int(count)
            for status, count in (status_counts or {}).items()
            if str(status) in ACTIVE_SECTION
        )

        # Per-section counts, derived from the SAME sets as the three queries —
        # so a pill reading "N" always has exactly N rows under it.
        def _section_total(section: frozenset[str]) -> int:
            return sum(
                int(count)
                for status, count in (status_counts or {}).items()
                if str(status) in section
            )

        # ⚠️ ``downloading_total`` is served so the client can present the two
        # sub-pills of the Active card (Queued = waiting, Active = downloading)
        # WITHOUT re-deriving either from a hand-written status list. Their sum
        # is exactly ``section_counts.active``, i.e. the number of rows in the
        # Active Queue list — which is what makes the pills reconcile with the
        # list instead of contradicting it.
        section_counts = {
            "active": _section_total(ACTIVE_SECTION),
            "ready": _section_total(READY_SECTION),
            "failed": _section_total(FAILED_SECTION),
            "downloading": _section_total(frozenset({"downloading"})),
        }

        return jsonify({
            "success": True,
            # ``queue`` keeps its name/meaning for existing callers: the active
            # section. ``completed``/``failed`` likewise.
            "queue": active_items,
            "completed": ready_items,
            "failed": failed_items,
            "section_counts": section_counts,
            "sections": {
                "active": sorted(ACTIVE_SECTION),
                "ready": sorted(READY_SECTION),
                "failed": sorted(FAILED_SECTION),
            },
            "status_counts": status_counts or {},
            "total": queue_total,
            "limit": limit,
            "offset": offset,
        })
    except Exception as exc:
        logger.error("Failed to fetch queue status", error=str(exc))
        return jsonify({
            "success": False,
            "error": str(exc),
            "queue": [],
            "status_counts": {},
            "total": 0,
        })


@downloads_bp.route("/api/downloads/queue-upcoming", methods=["POST"])
async def api_queue_upcoming() -> Any:
    """Queue an upcoming release (by ``upcoming_release_id``) for download."""
    payload = await request.get_json(silent=True) or {}
    release_id = payload.get("upcoming_release_id") or payload.get("id")
    try:
        release_id = int(release_id)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "upcoming_release_id is required"}), 400

    try:
        with db_session() as session:
            row = session.execute(
                text("SELECT * FROM upcoming_releases WHERE id = :id"),
                {"id": release_id},
            ).fetchone()
            
        if row is None:
            return jsonify({"success": False, "error": "release not found"}), 404

        release = dict(row._mapping)
        artist = (release.get("artist_name") or "").strip()
        album = (release.get("album_name") or "").strip()
        rel_date = (release.get("release_date") or "").strip()
        
        if not artist or not album:
            return jsonify({"success": False, "error": "release has no artist/album"}), 400

        year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        release_mbid = (release.get("release_group_mbid") or "").strip() or None

        # ⭐ NO MATCHED RELEASE YET → TRY TO MATCH IT NOW, BEFORE QUEUEING.
        #
        # Reported: *"I added Tyr by pressing the queue button, but it just added
        # the album name, not each track. When I used the search, I was able to
        # find it with the same release date in MusicBrainz."*
        #
        # Only a MATCHED release had a release-group id, so an unmatched/candidate
        # row skipped the per-track path entirely and fell through to a single
        # album-typed row — which the queue then parks forever as
        # ``pending_release`` because it has no tracklist to expand.
        #
        # Running the same matcher the "match" endpoint uses closes that gap. Only
        # a HIGH-confidence match is used automatically; a mere candidate is left
        # for the user to confirm, and "no match" opens the manual search.
        match_attempted = False
        if not release_mbid:
            match_attempted = True
            try:
                from services.upcoming_releases.matching_service import (
                    match_to_musicbrainz,
                )

                _match = match_to_musicbrainz(artist, album, rel_date or None)
                _match_status = str((_match or {}).get("status") or "")
                _match_mbid = str((_match or {}).get("mbid") or "").strip()
                if _match_status == "matched" and _match_mbid:
                    release_mbid = _match_mbid
                    try:
                        from routes.upcoming_releases_routes import (
                            _persist_match_result,
                        )

                        _persist_match_result(release_id, _match)
                    except Exception as _persist_exc:
                        logger.debug(
                            "Could not persist the on-demand upcoming match",
                            release_id=release_id, error=str(_persist_exc),
                        )
                    logger.info(
                        "Upcoming release matched to MusicBrainz on demand; "
                        "queueing per track",
                        release_id=release_id, album=album, release_group_mbid=_match_mbid,
                    )
                else:
                    logger.info(
                        "Upcoming release did not match MusicBrainz on demand "
                        "— manual search required",
                        release_id=release_id, album=album,
                        match_status=_match_status,
                    )
            except Exception as exc:
                logger.warning(
                    "On-demand MusicBrainz match failed — manual search required",
                    release_id=release_id, album=album, error=str(exc),
                )

        if not release_mbid:
            # ⚠️ DO NOT insert a dead album row. It has no tracklist, so the
            # queue parks it as ``pending_release`` forever and the user sees an
            # "album" that never downloads. Hand the caller a manual-search signal
            # instead, with the artist/album pre-filled.
            return jsonify({
                "success": False,
                "needs_manual_search": True,
                "match_attempted": match_attempted,
                "artist": artist,
                "album": album,
                "error": (
                    f"No MusicBrainz release could be matched for "
                    f"'{artist} — {album}'. Choose the release manually."
                ),
            })

        # ⚠️ THE STORED ID IS A RELEASE-GROUP ID, NOT A RELEASE ID.
        #
        # ``upcoming_releases.release_group_mbid`` is filled from the MusicBrainz
        # release-GROUP search, which is what discovery returns. But
        # ``start_release_download`` fetches a concrete RELEASE
        # (``get_release``), so a group id only works once something has resolved
        # it to a release. For a MATCHED upcoming album that resolution is worth
        # attempting here, because the group usually has at least one concrete
        # release (often with a partial or full tracklist) even before the public
        # date.
        #
        # Without this, an unreleased album fell straight through to the
        # single-item fallback below — reported as "it doesn't queue each of the
        # songs into the download queue under the album, it adds the album as a
        # single item".
        concrete_release_id = None
        if release_mbid:
            try:
                from services.enrichment.musicbrainz_service import (
                    resolve_release_id as _resolve_release_id,
                )

                _resolved = str(_resolve_release_id(release_mbid) or "").strip()
                if _resolved and _resolved != release_mbid:
                    concrete_release_id = _resolved
                    logger.debug(
                        "Upcoming release group resolved to a concrete release",
                        release_id=release_id,
                        release_group_mbid=release_mbid,
                        concrete_release_id=concrete_release_id,
                    )
            except Exception as exc:
                logger.debug(
                    "Could not resolve the release group to a concrete release",
                    release_id=release_id, release_group_mbid=release_mbid,
                    error=str(exc),
                )

        if release_mbid:
            try:
                result = start_release_download(
                    # Prefer the concrete release when one was resolved: the
                    # group id alone yields no tracklist, which is what made a
                    # per-track queue impossible for an upcoming album.
                    concrete_release_id or release_mbid,
                    album,
                    artist,
                    method="slskd",
                    create_folder_group=False,
                )
                if result.get("success"):
                    queued_tracks = int(result.get("queue_items_created") or 0)
                    # ``start_release_download`` reports success: True even when
                    # MusicBrainz returned a release whose every track was
                    # already in the library / queue, which yielded ZERO new
                    # queue rows.  Marking the release "queued" on that basis
                    # showed a finished-looking release that had nothing
                    # downloading behind it.
                    if queued_tracks <= 0:
                        _reason = result.get("queue_reason") or "nothing_queued"
                        _message = (
                            result.get("queue_message")
                            or "No tracks could be queued for this release."
                        )
                        logger.warning(
                            "Upcoming release queued no tracks — not marking as queued",
                            release_id=release_id,
                            album=album,
                            reason=_reason,
                            message=_message,
                        )
                        # ``error`` is what the UI toasts, so it carries the
                        # human sentence; the machine code travels separately.
                        return jsonify({
                            "success": False,
                            "error": _message,
                            "reason": _reason,
                            "total_tracks": int(result.get("total_tracks") or 0),
                            "queued_tracks": 0,
                            "artist": artist,
                            "album": album,
                            "release_group_mbid": release_mbid,
                        }), 409

                    with db_session() as session:
                        session.execute(
                            text("UPDATE upcoming_releases SET status = 'queued' WHERE id = :id"),
                            {"id": release_id},
                        )
                    try:
                        signal_new_item()
                    except Exception:
                        pass
                        
                    return jsonify({
                        "success": True,
                        "queue_shape": "tracks",
                        "total_tracks": queued_tracks,
                        "queued_tracks": queued_tracks,
                        "artist": artist,
                        "album": album,
                        "release_group_mbid": release_mbid,
                    })
                    
                logger.warning(
                    "MB pipeline failed, falling back to single item",
                    release_id=release_id, album=album, error=result.get("error"),
                )
            except Exception as exc:
                logger.warning(
                    "MB pipeline error, falling back to single item",
                    release_id=release_id, album=album, error=str(exc),
                )

        # ── LAST RESORT: one album-typed row ───────────────────────────────
        # Reached only when the release could not be resolved to a concrete
        # tracklist. A single album row is still useful as a fallback, but it is
        # NOT a per-track queue, so the response says which shape was used and
        # why — otherwise the two outcomes are indistinguishable to the caller.
        queued = insert_queue_item(
            artist=artist,
            title=album,
            album=album,
            source="soulseek",
            priority=5,
            year=year,
            release_mbid=release_mbid,
            import_type="album",
        )
        logger.info(
            "Upcoming release queued as a SINGLE album item — no tracklist was "
            "resolvable",
            release_id=release_id,
            album=album,
            release_group_mbid=release_mbid,
            concrete_release_id=concrete_release_id,
        )

        with db_session() as session:
            session.execute(
                text("UPDATE upcoming_releases SET status = 'queued' WHERE id = :id"),
                {"id": release_id},
            )

        try:
            signal_new_item()
        except Exception:
            pass

        return jsonify({
            "success": True,
            "already_queued": bool(queued.get("already_queued")),
            "queue_id": queued.get("id"),
            "artist": artist,
            "album": album,
            # ``album`` = ONE row covering the whole release (no tracklist was
            # available). ``tracks`` = one row per track. A caller can tell them
            # apart and say so, instead of implying a per-track queue.
            "queue_shape": "album",
            "message": (
                "Queued as a single album item — MusicBrainz had no resolvable "
                "tracklist for this release yet."
            ),
        })
    except Exception as exc:
        logger.error("Failed to queue upcoming release", release_id=release_id, error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@downloads_bp.route("/api/downloads/clear-queue", methods=["POST"])
def api_clear_queue() -> Any:
    return jsonify(_clear_queue())


@downloads_bp.route("/api/downloads/retry-queue")
def api_retry_queue() -> Any:
    return jsonify(get_queue_status_counts())


@downloads_bp.route("/api/downloads/queue/grouped")
def api_grouped_queue() -> Any:
    return jsonify(get_queue_status_counts())


@downloads_bp.route("/api/downloads/queue/batch-group", methods=["POST"])
async def api_batch_group() -> Any:
    """Group selected queue items into a named album group."""
    data = (await request.get_json(silent=True)) or {}
    item_ids = data.get("item_ids") or []
    group_name = str(data.get("group_name") or "").strip()
    group_artist = str(data.get("group_artist") or "").strip()
    force_artist_override = bool(data.get("force_artist_override", False))

    if not isinstance(item_ids, list) or not item_ids or not group_name:
        return jsonify({"success": False, "error": "item_ids and group_name are required"}), 400

    empty_artists = {"", "unknown", "various", "various artists"}

    updated = artist_updated = artist_skipped = 0
    conflicts = []
    
    try:
        with db_session() as session:
            for item_id in item_ids:
                row = session.execute(
                    text("SELECT id, artist, title FROM download_queue WHERE id = :id"),
                    {"id": item_id},
                ).fetchone()
                
                if row is None:
                    continue

                mapping = row._mapping
                item_artist = str(mapping.get("artist") or "")
                item_title = str(mapping.get("title") or "")

                if group_artist:
                    current_norm = item_artist.strip().lower()
                    new_norm = group_artist.strip().lower()
                    should_update = (
                        force_artist_override
                        or current_norm in empty_artists
                        or current_norm == new_norm
                    )
                    
                    if should_update:
                        session.execute(
                            text("""
                                UPDATE download_queue
                                SET album = :album, artist = :artist,
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE id = :id
                            """),
                            {"album": group_name, "artist": group_artist, "id": item_id},
                        )
                        artist_updated += 1
                    else:
                        session.execute(
                            text("""
                                UPDATE download_queue
                                SET album = :album, updated_at = CURRENT_TIMESTAMP
                                WHERE id = :id
                            """),
                            {"album": group_name, "id": item_id},
                        )
                        artist_skipped += 1
                        conflicts.append({
                            "id": item_id,
                            "title": item_title,
                            "artist": item_artist,
                        })
                else:
                    session.execute(
                        text("""
                            UPDATE download_queue
                            SET album = :album, updated_at = CURRENT_TIMESTAMP
                            WHERE id = :id
                        """),
                        {"album": group_name, "id": item_id},
                    )
                updated += 1
    except Exception as exc:
        logger.error("Batch group failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500

    return jsonify({
        "success": True,
        "updated": updated,
        "total": len(item_ids),
        "artist_updated": artist_updated,
        "artist_skipped": artist_skipped,
        "artist_conflicts": conflicts[:10],
        "message": f"Grouped {updated} items into '{group_name}'",
    })


@downloads_bp.route("/api/downloads/queue/<int:queue_id>", methods=["POST"])
async def api_manage_queue(queue_id: int) -> Any:
    _data = (await request.get_json()) or {}
    return jsonify(update_queue_item(queue_id, **_data) or {"success": False})


# =============================================================================
# ✅ SCHEDULER
# =============================================================================

@downloads_bp.route("/api/downloads/scheduler/start", methods=["POST"])
def api_scheduler_start_route() -> Any:
    return jsonify(start_scheduler())


@downloads_bp.route("/api/downloads/scheduler/stop", methods=["POST"])
def api_scheduler_stop_route() -> Any:
    return jsonify(stop_scheduler())


@downloads_bp.route("/api/downloads/scheduler/status")
def api_scheduler_status_route() -> Any:
    return jsonify(scheduler_status())


@downloads_bp.route("/api/downloads/pipeline/run", methods=["POST"])
def api_run_pipeline() -> Any:
    cfg = get_config()
    slskd_cfg = cfg.get("slskd", {})
    web_url = slskd_cfg.get("web_url", "http://localhost:5030")
    api_key = slskd_cfg.get("api_key", "")
    
    client = SlskdHttpClient(web_url=web_url, api_key=api_key)
    slskd = SlskdService(client)

    result = run_pipeline(slskd)
    return jsonify(result)


@downloads_bp.route("/api/downloads/pipeline/sync", methods=["POST"])
def api_pipeline_sync() -> Any:
    cfg = get_config()
    slskd_cfg = cfg.get("slskd", {})
    web_url = slskd_cfg.get("web_url", "http://localhost:5030")
    api_key = slskd_cfg.get("api_key", "")
    
    client = SlskdHttpClient(web_url=web_url, api_key=api_key)
    slskd = SlskdService(client)

    return jsonify(sync_transfers(slskd))


def process_single_file(data: dict[str, Any] | None = None) -> Any:
    return _process_single_file_impl(data or {})


def process_retry_queue() -> Any:
    return process_next_batch()


def process_albums() -> Any:
    return _process_albums_impl()


# =============================================================================
# ✅ QUEUE METADATA HEAL
# =============================================================================

@downloads_bp.route("/api/downloads/metadata-heal", methods=["POST"])
async def api_metadata_heal() -> Any:
    """Re-align imported downloads with the release their queue entry names.

    Body (all optional)::

        {"dry_run": true, "limit": 200, "queue_ids": [12, 13]}

    ``dry_run`` DEFAULTS TO TRUE so a stray call cannot rewrite files or rows:
    the destructive form has to be asked for explicitly. Reports the albums and
    fields that differ, plus what was written when it was not a dry run.

    Only entries that name a release are considered, and only the tracks those
    entries produced are corrected — a same-named album from a different
    release in the library is left alone.
    """
    payload = (await request.get_json(silent=True)) or {}

    dry_run = payload.get("dry_run", True)
    # A JSON ``false`` must mean apply, so normalise rather than truth-test the
    # raw value — ``"false"`` from a form post would otherwise read as True.
    if isinstance(dry_run, str):
        dry_run = dry_run.strip().lower() not in ("false", "0", "no", "")

    raw_limit = payload.get("limit")
    limit: int | None = None
    if raw_limit not in (None, ""):
        try:
            _parsed = int(raw_limit)
            # 0 means "no cap" (the Config page's documented contract).
            limit = _parsed if _parsed > 0 else None
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be an integer"}), 400

    queue_ids: list[int] | None = None
    raw_ids = payload.get("queue_ids")
    if raw_ids:
        if not isinstance(raw_ids, list):
            return jsonify({"error": "queue_ids must be a list"}), 400
        try:
            queue_ids = [int(i) for i in raw_ids]
        except (TypeError, ValueError):
            return jsonify({"error": "queue_ids must be integers"}), 400

    from services.downloads.download_metadata_heal_service import (
        heal_queue_metadata,
    )

    try:
        result = heal_queue_metadata(
            dry_run=bool(dry_run), limit=limit, queue_ids=queue_ids
        )
    except Exception as exc:
        logger.error("Metadata heal failed", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500

    return jsonify(result)
