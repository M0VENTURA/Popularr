"""
General scan start/stop/status routes.
"""

from __future__ import annotations

from typing import Any

import structlog
from quart import flash, jsonify, redirect, request, url_for

from routes.scan_routes import scans_bp
from routes.scan_routes._common import form_bool, run_async, stop_response

from services.scanning.runtime_state import (
    scan_lock,
    is_runtime_running,
    clear_runtime,
    set_runtime,
)
from services.scanning.scan_state import (
    get_library_progress_path,
    get_scan_progress_path,
    read_progress_file,
    request_scan_stop,
)
from services.scanning.pipeline import start_library_scan
from services.scanning.pipelines.artist_pipeline import run_artist_pipeline
from services.scanning.pipelines.popularity_pipeline import run_popularity_mode
from services.scanning.pipelines.navidrome_pipeline import run_navidrome_import_scan

logger = structlog.get_logger(__name__)


# -------------------------------------------------------------------------
# Start scan
# -------------------------------------------------------------------------

@scans_bp.route("/scan/start", methods=["POST"])
async def scan_start() -> Any:
    form = await request.form
    scan_type = form.get("scan_type", "full")
    artist = (form.get("artist") or "").strip()
    force = form_bool(form.get("force"))
    restart = form_bool(form.get("restart"))

    logger.info("Scan start requested", scan_type=scan_type, artist=artist, force=force, restart=restart)

    from services.scanning.scan_session_service import (
        bind_scan_session,
        claim_scan_session,
        release_scan_session,
    )

    # -------------------------------------------------
    # Artist-only scan
    # -------------------------------------------------
    if scan_type == "artist":
        if not artist:
            await flash("Error: No artist name provided", "danger")
            return redirect(url_for("ui.dashboard"))

        with scan_lock:
            if is_runtime_running("artist"):
                await flash("A scan is already running", "warning")
                return redirect(url_for("ui.dashboard"))
            session = claim_scan_session("artist")
            if session is None:
                await flash("A scan is already running", "warning")
                return redirect(url_for("ui.dashboard"))
            session_id = session.session_id

            try:
                from services.scanning.scan_state import clear_stop_request
                from services.scanning.scan_types import POPULARITY_FAMILY

                for _family_type in POPULARITY_FAMILY:
                    clear_stop_request(get_scan_progress_path(_family_type))
            except Exception:
                pass

            def _artist_worker() -> None:
                outcome = "completed"
                with bind_scan_session(session_id):
                    try:
                        run_artist_pipeline(artist, force)
                    except Exception:
                        outcome = "failed"
                        raise
                    finally:
                        clear_runtime("artist")
                        release_scan_session(session_id, status=outcome)

            try:
                thread = run_async(_artist_worker)
            except Exception:
                clear_runtime("artist")
                release_scan_session(session_id, status="failed")
                raise
            set_runtime("artist", {"thread": thread, "type": "artist"})

        await flash(f"Scan started for artist: {artist}", "success")
        return redirect(url_for("ui.artist_detail", name=artist))

    # -------------------------------------------------
    # Prevent duplicate scans
    # -------------------------------------------------
    with scan_lock:
        if is_runtime_running("library"):
            logger.warning("Scan rejected: library scan already running")
            await flash("A scan is already running", "warning")
            return redirect(url_for("ui.dashboard"))

    # -------------------------------------------------
    # Full/library scan
    #
    # Resume semantics (default): continue from the last checkpoint, skipping
    # artists already scanned and recently-scanned items.
    #   restart (no force): start from the BEGINNING, still skipping
    #       recently-scanned items (change detection / skip windows apply).
    #   force (no restart): RESUME from the last checkpoint in FORCED mode
    #       (re-scan everything from the resume point, ignoring skip windows).
    #   force + restart: start from the beginning in FORCED mode.
    # -------------------------------------------------
    if scan_type in {"full", "force"}:
        with scan_lock:
            if is_runtime_running("library"):
                await flash("A scan is already running", "warning")
                return redirect(url_for("ui.dashboard"))

            # The ``force`` checkbox (or the legacy ``force`` scan type) is a
            # FORCED RESUME by default — the ``restart`` checkbox is what
            # restarts from the top.  ``scan_type == "force"`` alone is thus a
            # forced resume, matching the requested semantics.
            _force = force or scan_type == "force"
            _restart = restart

            def _full_scan_worker() -> None:
                outcome = "completed"
                with bind_scan_session(session_id):
                    try:
                        start_library_scan(
                            artist_filter=None,
                            resume=True,
                            force=_force,
                            restart=_restart,
                        )
                    except Exception:
                        outcome = "failed"
                        raise
                    finally:
                        clear_runtime("library")
                        release_scan_session(session_id, status=outcome)

            session = claim_scan_session("library")
            if session is None:
                await flash("A scan is already running", "warning")
                return redirect(url_for("ui.dashboard"))
            session_id = session.session_id

            try:
                thread = run_async(_full_scan_worker)
            except Exception:
                release_scan_session(session_id, status="failed")
                raise
            set_runtime("library", {"thread": thread, "type": "library"})

        mode_desc = "forced restart" if _restart and _force else (
            "restart" if _restart else ("forced resume" if _force else "resume")
        )
        await flash(f"Scan started: {scan_type} ({mode_desc})", "success")
        return redirect(url_for("ui.dashboard"))

    # -------------------------------------------------
    # Navidrome scan
    # -------------------------------------------------
    if scan_type == "navidrome":
        with scan_lock:
            if is_runtime_running("navidrome"):
                await flash("A Navidrome import scan is already running", "warning")
                return redirect(url_for("ui.dashboard"))
            session = claim_scan_session("navidrome_scan")
            if session is None:
                await flash("A Navidrome import scan is already running", "warning")
                return redirect(url_for("ui.dashboard"))
            session_id = session.session_id

            def _navidrome_worker() -> None:
                outcome = "completed"
                with bind_scan_session(session_id):
                    try:
                        run_navidrome_import_scan(mode="all")
                    except Exception:
                        outcome = "failed"
                        raise
                    finally:
                        clear_runtime("navidrome")
                        release_scan_session(session_id, status=outcome)

            try:
                thread = run_async(_navidrome_worker)
            except Exception:
                clear_runtime("navidrome")
                release_scan_session(session_id, status="failed")
                raise
            set_runtime("navidrome", {"thread": thread, "type": "navidrome"})

        await flash("Navidrome import scan started", "success")
        return redirect(url_for("ui.dashboard"))

    # -------------------------------------------------
    # Popularity scans
    # -------------------------------------------------
    if scan_type in {"popularity", "metadata", "singles", "singles_detection"}:
        from routes.scan_routes._common import guard_and_launch_popularity_scan

        started = guard_and_launch_popularity_scan(
            run_popularity_mode,
            mode=scan_type,
            scan_type=scan_type,
        )
        if not started:
            await flash("A popularity scan is already running", "warning")
            return redirect(url_for("ui.dashboard"))

        await flash(f"{scan_type} scan started", "success")
        return redirect(url_for("ui.dashboard"))

    logger.error("Unknown scan type requested", scan_type=scan_type)
    await flash(f"Unknown scan type: {scan_type}", "danger")
    return redirect(url_for("ui.dashboard"))


# -------------------------------------------------------------------------
# Stop scan (generic)
# -------------------------------------------------------------------------

@scans_bp.route("/scan/stop", methods=["POST"])
async def scan_stop() -> Any:
    # ⚠️ The LIBRARY scan writes and reads the scan_type ``"library"``
    # (``get_library_progress_path()`` — see ``run_full_library_scan``), NOT
    # ``"library_scan"``. Flagging the ``_scan`` spelling set
    # ``stop_requested`` on a row nothing ever reads, so the library scan ran
    # to completion no matter how many times Stop was pressed. Reported
    # alongside the "scan stopped" button appearing to work while a 5,363-album
    # library scan kept going.
    path = get_library_progress_path()
    request_scan_stop(path)

    logger.info("Stop requested for library scan", scan_type=path)
    return await stop_response("Stop requested for library scan")


# -------------------------------------------------------------------------
# Stop specific scans
# -------------------------------------------------------------------------

@scans_bp.route("/scan/stop-popularity", methods=["POST"])
async def scan_stop_popularity() -> Any:
    request_scan_stop(get_scan_progress_path("popularity_scan"))
    request_scan_stop(get_scan_progress_path("singles_scan"))

    logger.info("Stop requested for popularity/singles scans")
    return await stop_response("Popularity scan stop requested")


@scans_bp.route("/scan/stop-singles", methods=["POST"])
async def scan_stop_singles() -> Any:
    request_scan_stop(get_scan_progress_path("singles_scan"))

    logger.info("Stop requested for singles detection scan")
    return await stop_response("Single detection scan stop requested")


# -------------------------------------------------------------------------
# Stop all scans
# -------------------------------------------------------------------------

@scans_bp.route("/scan/stop-one", methods=["POST"])
async def scan_stop_one() -> Any:
    """Stop ONE named scan, leaving the others running.

    ⭐ WHY THIS EXISTS. ``/scan/stop-all`` was the only stop control, so with two
    scans running the user had to kill both to stop one — and the dashboard
    could not offer anything finer because no per-scan endpoint existed.

    ``scan_type`` is the SAME identifier the running scan reads (``navidrome_scan``,
    ``popularity_scan``, …), not a display name: a prettier spelling would set a
    flag nobody reads. ``/scan/stop-all`` carries the full list; this validates
    against it so a typo cannot silently do nothing.
    """
    payload = (await request.get_json(silent=True)) or {}
    scan_type = str(
        payload.get("scan_type") or request.form.get("scan_type") or ""
    ).strip()

    known = _stoppable_scan_types()
    if not scan_type:
        return jsonify({
            "success": False,
            "error": "scan_type is required",
            "known_scan_types": sorted(known),
        }), 400
    if scan_type not in known:
        # ⚠️ A REFUSED stop must say so. Reporting success for a name nothing
        # reads is how a user concludes the button is broken.
        return jsonify({
            "success": False,
            "error": f"{scan_type!r} is not a running scan we can stop",
            "known_scan_types": sorted(known),
        }), 404

    with scan_lock:
        request_scan_stop(get_scan_progress_path(scan_type))
        # Runtime ownership is cleared by the worker's own ``finally`` once it
        # actually exits. Clearing it here made a stopping scan look idle while
        # it was still writing to the DB.

    logger.info("Stop requested for one scan", scan_type=scan_type)
    return jsonify({"success": True, "scan_type": scan_type})


def _stoppable_scan_types() -> set[str]:
    """Every scan type a stop request can address, from the canonical registry."""
    from services.scanning.scan_types import stoppable_scan_types

    return stoppable_scan_types()


@scans_bp.route("/scan/stop-all", methods=["POST"])
async def scan_stop_all() -> Any:
    # ⚠️ Each entry must be the scan_type the RUNNING scan actually reads —
    # not a prettier spelling of it. ``"library_scan"`` used to sit in this
    # list while the library scan reads ``"library"``, so Stop All cleared
    # nine scans and silently missed the tenth; the library scan then kept
    # running alongside whatever the user started next, and the two scans
    # deadlocked on ``tracks``. ``get_library_progress_path()`` is the
    # canonical accessor for that name, so the reader and this writer cannot
    # drift apart again.
    #
    # ⭐ ONE LIST, TWO ROUTES. ``_stoppable_scan_types()`` is shared with
    # ``/scan/stop-one`` so a scan cannot be stoppable in bulk but unreachable
    # individually (or vice versa) — the two lists drifting apart is precisely
    # the bug the note above describes.
    scan_types = sorted(_stoppable_scan_types())
    
    for scan_type in scan_types:
        request_scan_stop(get_scan_progress_path(scan_type))
        # Workers retain runtime ownership until they exit; the shared state
        # row already shows ``stopping`` while they wind down.

    logger.info("Stop requested for all scans", scan_types_affected=len(scan_types))
    return await stop_response("Stop requested for all scans", "success")


# -------------------------------------------------------------------------
# Status
# -------------------------------------------------------------------------

@scans_bp.route("/scan/status")
def scan_status() -> Any:
    running = is_runtime_running("library")
    return jsonify({"running": running})


# -------------------------------------------------------------------------
# Clear stuck scans
# -------------------------------------------------------------------------

@scans_bp.route("/scan/clear-stuck", methods=["POST"])
async def scan_clear_stuck() -> Any:
    cleared = 0

    from services.scanning.scan_state import clear_running_claim, scan_state_is_live
    from services.scanning.scan_types import STOPPABLE_SCAN_TYPES

    scan_types = sorted(STOPPABLE_SCAN_TYPES)

    for scan_type in scan_types:
        path = get_scan_progress_path(scan_type)
        state = read_progress_file(path)

        if state.get("is_running"):
            if scan_state_is_live(state):
                request_scan_stop(path)
            else:
                # A phantom row from a dead worker: release the claim without
                # deleting the resume checkpoint.
                clear_running_claim(path)
            cleared += 1

    if cleared:
        logger.info("Cleared stuck scans", cleared_count=cleared)
        await flash(f"✅ Cleared {cleared} stuck scan(s)", "success")
    else:
        await flash("No stuck scans found", "info")

    return redirect(url_for("ui.dashboard"))
