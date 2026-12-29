"""
Artist, album and track rescan routes.

Routes should remain thin:
- parse request data
- dispatch to pipelines
- flash + redirect
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import unquote

from quart import flash, redirect, request, url_for

logger = logging.getLogger(__name__)

from routes.scan_routes import scans_bp
from routes.scan_routes._common import (
    form_bool,
    guard_and_launch_popularity_scan,
    redirect_for_album,
    redirect_for_artist,
    run_async,
)

from services.scanning.pipelines.album_pipeline import run_album_pipeline
from services.scanning.pipelines.artist_pipeline import run_artist_pipeline
from services.scanning.pipelines.navidrome_targeted_pipeline import (
    run_navidrome_album_pipeline,
    run_navidrome_artist_pipeline,
)
from services.scanning.pipelines.popularity_pipeline import (
    run_popularity_album_scan,
    run_popularity_artist_scan,
    run_popularity_track_scan,
)

from helpers.logging_config import log_unified


def _stage_options_from_form(form) -> dict[str, bool]:
    """Read the advanced full-scan stage checkboxes.

    A ticked box carries a positive ``force_*`` flag; ``stage_selection`` says
    the per-stage intent was sent, so an absent flag means "fill missing data
    only" rather than falling back to forcing every stage.
    """
    return {
        "stage_selection": bool(form.get("stage_selection")),
        "force_popularity_scoring": bool(form.get("force_popularity")),
        "force_singles_detection": bool(form.get("force_singles")),
        "force_cover_detection": bool(form.get("force_covers")),
        "force_genre_detection": bool(form.get("force_genres")),
        "force_essentia": bool(form.get("force_essentia")),
        "skip_popularity_scoring": bool(form.get("skip_popularity")),
        "skip_singles_detection": bool(form.get("skip_singles")),
        "skip_cover_detection": bool(form.get("skip_covers")),
        "skip_genre_detection": bool(form.get("skip_genres")),
        "skip_essentia": bool(form.get("skip_essentia")),
    }


def _launch_guarded(runner, *args, scan_type: str = "full_scan") -> bool:
    """Start a non-popularity scan under its DB-backed scan session."""
    from services.scanning.scan_session_service import (
        bind_scan_session,
        claim_scan_session,
        release_scan_session,
    )

    session = claim_scan_session(scan_type)
    if session is None:
        return False
    session_id = session.session_id

    def _worker() -> None:
        outcome = "completed"
        with bind_scan_session(session_id):
            try:
                runner(*args)
            except Exception:
                outcome = "failed"
                raise
            finally:
                release_scan_session(session_id, status=outcome)

    try:
        run_async(_worker)
    except Exception:
        release_scan_session(session_id, status="failed")
        raise
    return True


def _launch_navidrome_guarded(runner, *args) -> bool:
    """Start a targeted Navidrome import under the Navidrome-family lock.

    A Navidrome album/artist import is independent of a popularity/metadata
    scan, so it uses a named lock rather than the global scan-start lock.
    Duplicate NAVIDROME imports are still prevented across workers, and the
    check + registration happen atomically under ``scan_lock`` (no TOCTOU
    between ``is_runtime_running`` and setting the runtime entry).
    """
    import threading as _threading

    from services.scanning.runtime_state import (
        clear_runtime,
        is_runtime_running,
        scan_lock,
        set_runtime,
    )
    from services.scanning.scan_session_service import (
        bind_scan_session,
        claim_scan_session,
        release_scan_session,
    )

    with scan_lock:
        if is_runtime_running("navidrome"):
            return False
        session = claim_scan_session("navidrome_scan")
        if session is None:
            return False
        session_id = session.session_id

        set_runtime(
            "navidrome",
            {"thread": _threading.current_thread(), "type": "navidrome-targeted"},
        )

        def _worker() -> None:
            outcome = "completed"
            set_runtime(
                "navidrome",
                {"thread": _threading.current_thread(), "type": "navidrome-targeted"},
            )
            with bind_scan_session(session_id):
                try:
                    runner(*args)
                except Exception:
                    outcome = "failed"
                    raise
                finally:
                    clear_runtime("navidrome")
                    release_scan_session(session_id, status=outcome)

        try:
            thread = run_async(_worker)
        except Exception:
            clear_runtime("navidrome")
            release_scan_session(session_id, status="failed")
            raise
        if thread is not None:
            set_runtime(
                "navidrome",
                {"thread": thread, "type": "navidrome-targeted"},
            )
    return True


@scans_bp.route("/scan/artist-custom", methods=["POST"])
async def scan_artist_custom():
    """Run a specific scan type for an artist."""
    form = await request.form
    scan_type = form.get("scan_type", "full")
    artist = (form.get("artist") or "").strip()
    force = form_bool(form.get("force"))

    if not artist:
        await flash("Error: No artist name provided", "danger")
        return redirect(url_for("ui.dashboard"))

    mode_label = "Forced" if force else "Changes Only"

    if scan_type == "full":
        # Same guard as the album "full" branch: the artist pipeline runs
        # popularity scoring, so it must never overlap another scan.
        started = guard_and_launch_popularity_scan(
            run_artist_pipeline,
            artist,
            force=force,
            scan_type="full",
            **_stage_options_from_form(form),
        )
        if not started:
            await flash("A popularity scan is already running — skipped duplicate trigger", "warning")
            return redirect_for_artist(artist)

    elif scan_type == "navidrome":
        if not _launch_navidrome_guarded(run_navidrome_artist_pipeline, artist, force):
            await flash("A scan is already running — skipped duplicate trigger", "warning")
            return redirect_for_artist(artist)

    elif scan_type in {"popularity", "metadata", "singles", "finalise", "genres"}:
        started = guard_and_launch_popularity_scan(
            run_popularity_artist_scan,
            artist,
            force=force,
            scan_type=scan_type,
        )
        if not started:
            await flash("A popularity scan is already running — skipped duplicate trigger", "warning")
            return redirect_for_artist(artist)

    elif scan_type == "essentia":
        return redirect(url_for("scans.scan_essentia_mood"), code=307)

    else:
        await flash(f"Unknown scan type: {scan_type}", "danger")
        return redirect_for_artist(artist)

    await flash(
        f"{scan_type.title()} scan started for artist: {artist} ({mode_label})",
        "success",
    )
    return redirect_for_artist(artist)


@scans_bp.route("/scan/album-custom", methods=["POST"])
async def scan_album_custom():
    """Run a specific scan type for an album."""
    form = await request.form
    scan_type = form.get("scan_type", "full")
    artist = (form.get("artist") or "").strip()
    album = (form.get("album") or "").strip()
    force = form_bool(form.get("force"))
    # Opt-in: compare the album's database stamps with its files' mtimes and
    # skip a rescan when nothing on disk changed since the last update.
    skip_if_unchanged = form_bool(form.get("skip_if_unchanged"))

    if not artist or not album:
        await flash("Error: Artist and album name are required", "danger")
        return redirect(url_for("ui.dashboard"))

    if skip_if_unchanged:
        try:
            from services.metadata.album_freshness_service import album_freshness

            freshness = await asyncio.to_thread(album_freshness, artist, album)
        except Exception as exc:
            logger.debug("Album freshness check failed", exc_info=exc)
            freshness = {}
        if freshness.get("files_checked") and not freshness.get("files_changed"):
            await flash(
                "Skipped: the album's files have not changed since the last "
                "database update "
                f"(newest file {freshness.get('newest_file_mtime') or 'unknown'}).",
                "info",
            )
            return redirect_for_album(artist, album)

    mode_label = "Forced" if force else "Changes Only"

    if scan_type == "full":
        # ⚠️ The album "full" scan RUNS the popularity pipeline (Step 2/3 of
        # ``run_album_pipeline``), so it must pass through the SAME guard as
        # every other popularity trigger (dashboard API, scheduler, targeted
        # artist/album routes). It used to call ``run_async`` with NO guard:
        # a second trigger — a double click, or the album page during a
        # library scan — overlapped the first. Both marked the SAME shared
        # ``popularity_scan`` progress row running, the runner's skip-guards
        # saw the other generation's rows as fresh and self-froze them, and
        # the album burned 2× the wall-clock against the shared 1 req/s
        # MusicBrainz budget → "1 album(s) exceeded their per-album time
        # budget" for an album that had barely started.
        started = guard_and_launch_popularity_scan(
            run_album_pipeline,
            artist,
            album,
            force=force,
            scan_type="full",
            **_stage_options_from_form(form),
        )
        if not started:
            await flash("A popularity scan is already running — skipped duplicate trigger", "warning")
            return redirect_for_album(artist, album)

    elif scan_type == "navidrome":
        if not _launch_navidrome_guarded(run_navidrome_album_pipeline, artist, album, force):
            await flash("A scan is already running — skipped duplicate trigger", "warning")
            return redirect_for_album(artist, album)

    elif scan_type in {"popularity", "metadata", "singles", "finalise", "genres"}:
        started = guard_and_launch_popularity_scan(
            run_popularity_album_scan,
            artist,
            album,
            force=force,
            scan_type=scan_type,
        )
        if not started:
            await flash("A popularity scan is already running — skipped duplicate trigger", "warning")
            return redirect_for_album(artist, album)

    elif scan_type == "essentia":
        return redirect(url_for("scans.scan_essentia_mood"), code=307)

    else:
        await flash(f"Unknown scan type: {scan_type}", "danger")
        return redirect_for_album(artist, album)

    await flash(
        f"{scan_type.title()} scan started for album '{album}' by {artist} ({mode_label})",
        "success",
    )
    return redirect_for_album(artist, album)


@scans_bp.route(
    "/track/<path:artist>/<path:album>/<path:track_id>/rescan",
    methods=["POST"],
)
async def scan_track_rescan(artist, album, track_id):
    """Scan exactly ONE track, using the album's stored rows as context.

    ⭐ WHY THIS IS NOT THE ALBUM PIPELINE. The route used to run the whole
    artist pipeline; even an album-scoped version still re-processes every
    track on the album. This runs the normal track stage for the requested
    track only, while every sibling contributes its STORED score/stars to the
    album and artist distributions — so the rating matches what a full album
    scan would compute, without paying for the album-wide metadata, cover,
    missing-track and rename passes.
    """
    artist = unquote(artist)
    album = unquote(album)
    track_id = unquote(track_id)

    started = guard_and_launch_popularity_scan(
        run_popularity_track_scan,
        artist,
        album,
        track_id,
        force=True,
        # A full pass (no stage flag) so the target gets metadata, popularity,
        # singles, its file tags and its rating. The album-wide extras are
        # skipped by the runner's track-scoped gates.
        scan_type="full",
    )
    if not started:
        await flash(
            "A popularity scan is already running — skipped duplicate trigger",
            "warning",
        )
        return redirect(url_for("ui.track_detail", track_id=track_id))

    await flash(f"Rescan started for '{artist} - {album}'", "info")
    return redirect(url_for("ui.track_detail", track_id=track_id))
