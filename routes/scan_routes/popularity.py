"""Popularity, metadata and singles scan routes."""

from __future__ import annotations

import logging
from typing import Any

from quart import flash, jsonify, redirect, request, url_for
from sqlalchemy import text

import services.scanning.runtime_state as runtime_state
from db.engine import db_session
from helpers.artist_sort import artist_sort_letter_sql, artist_sort_sql, artist_starts_with_letter_sql
from routes.scan_routes import scans_bp
from routes.scan_routes._common import form_bool, is_process_alive, run_async
from services.popularity.pipeline import run_popularity_from_artist, run_popularity_scan
from services.scanning.scan_state import (
    progress_path,
    write_progress_file,
    write_progress_with_current_artist,
)

logger = logging.getLogger(__name__)


def _resolve_letter_artists(letter: str) -> list[str]:
    """Every local library artist filed under *letter*, in filing order.

    ⭐ WHY THE WHOLE LIST, NOT JUST THE FIRST. The letter button used to resolve
    the FIRST artist and hand it to ``run_popularity_from_artist``, whose resume
    semantics run from that artist to the **end of the library**. Pressing "Scan
    Group" on A therefore scanned A→Z, not A. The resolved list is passed to the
    scan as its explicit artist scope, so the scan covers exactly this letter.

    The letter is matched against the artist's CORE name, and the ordering is
    the same filing order the /artists list uses. That matters: the list files
    ``The Offspring`` under **O**, so pressing O here must find it and pressing T
    must not. Matching ``UPPER(artist) LIKE 'O%'`` — the obvious spelling —
    would do exactly the opposite and make the letter tiles disagree with the
    sections they sit above.
    """
    letter_upper = letter.upper()
    artist_expr = "COALESCE(NULLIF(album_artist, ''), artist)"
    letter_expr = artist_sort_letter_sql(artist_expr)
    # The outer query only exposes the inner SELECT's alias, so this MUST order
    # by `t.artist_name` — referencing album_artist/artist out here would name
    # columns that do not exist in the outer scope.
    order_expr = artist_sort_sql("t.artist_name")

    with db_session() as session:
        if letter_upper == "#":
            result = session.execute(
                text(f"""
                    SELECT artist_name FROM (
                        SELECT DISTINCT {artist_expr} AS artist_name
                        FROM tracks
                        WHERE {artist_expr} IS NOT NULL
                          AND {artist_expr} <> ''
                          AND {letter_expr} NOT BETWEEN 'A' AND 'Z'
                    ) t
                    ORDER BY {order_expr}
                """)
            )
        else:
            result = session.execute(
                text(f"""
                    SELECT artist_name FROM (
                        SELECT DISTINCT {artist_expr} AS artist_name
                        FROM tracks
                        WHERE {artist_expr} IS NOT NULL
                          AND {artist_expr} <> ''
                          AND {artist_starts_with_letter_sql(artist_expr)}
                    ) t
                    ORDER BY {order_expr}
                """),
                {"prefix": f"{letter_upper}%"},
            )

        return [str(row[0]) for row in result.fetchall() or [] if row[0]]


@scans_bp.route("/scan/popularity", methods=["POST"])
async def scan_popularity_route():
    """Run popularity, metadata, or singles scan modes."""
    mode = request.args.get("mode", "all")

    force_rescan = mode in {
        "force",
        "resume_force",
        "metadata_force",
        "genres_force",
        "singles_resume_force",
        "singles_detection_force",
    }

    if mode in {"metadata", "metadata_force"}:
        scan_mode = "metadata"
        progress_file = progress_path("metadata_lookup_scan_progress.json")
    elif mode in {"genres", "genres_force"}:
        scan_mode = "genres"
        progress_file = progress_path("genre_scan_progress.json")
    elif mode in {"singles", "singles_resume", "singles_resume_force"}:
        scan_mode = "singles"
        progress_file = progress_path("singles_scan_progress.json")
    elif mode in {"singles_detection", "singles_detection_force"}:
        scan_mode = "singles_detection"
        progress_file = progress_path("singles_scan_progress.json")
    elif mode in {"popularity", "missing"}:
        # True popularity-only scan (score + rate on popularity alone).
        scan_mode = "popularity"
        progress_file = progress_path("popularity_scan_progress.json")
    else:
        scan_mode = "all"
        progress_file = progress_path("popularity_scan_progress.json")

    scan_kwargs: dict[str, Any] = {
        "force": force_rescan,
        "progress_file": progress_file,
    }
    if scan_mode == "metadata":
        scan_kwargs["metadata_only"] = True
    elif scan_mode == "genres":
        scan_kwargs["genres_only"] = True
        scan_kwargs["metadata_only"] = True
    elif scan_mode == "singles":
        scan_kwargs["singles_only"] = True
    elif scan_mode == "singles_detection":
        scan_kwargs["singles_with_missing_popularity"] = True
    elif scan_mode == "popularity":
        scan_kwargs["popularity_only"] = True

    # Shared guard acquires the cross-process lock BEFORE the runner writes its
    # progress row; a rejected start no longer leaves an orphaned running row.
    from routes.scan_routes._common import guard_and_launch_popularity_scan

    started = guard_and_launch_popularity_scan(
        run_popularity_scan,
        **scan_kwargs,
        scan_type=scan_mode,
    )
    if not started:
        return jsonify({
            "scan_running": True,
            "message": "A popularity scan is already running.",
        }), 409

    await flash("✅ Popularity-related scan started", "success")
    return redirect(url_for("ui.dashboard"))


@scans_bp.route("/scan/singles", methods=["POST"])
async def scan_singles():
    """Run single detection only."""
    progress_file = progress_path("singles_scan_progress.json")
    from routes.scan_routes._common import guard_and_launch_popularity_scan

    started = guard_and_launch_popularity_scan(
        run_popularity_scan,
        singles_only=True,
        progress_file=progress_file,
        scan_type="singles",
    )
    if not started:
        await flash("A popularity scan is already running", "warning")
        return redirect(url_for("ui.dashboard"))

    await flash("✅ Singles detection scan started", "success")
    return redirect(url_for("ui.dashboard"))


@scans_bp.route("/api/scan/from-artist", methods=["POST"])
async def api_scan_from_artist():
    """API endpoint to start a popularity scan from a specific artist or letter.

    Expected JSON payload:
        {
            "artist": "Artist Name",
            "letter": "A",
            "scan_mode": "changes" | "forced"
        }

    If ``letter`` is supplied, the route resolves the first matching artist from
    the local library and starts from that artist.
    """
    try:
        data = (await request.get_json()) or {}

        artist = str(data.get("artist", "") or "").strip()
        letter = str(data.get("letter", "") or "").strip()
        scan_mode = str(data.get("scan_mode", "changes") or "changes").strip().lower()
        letter_artists: list[str] = []

        if letter:
            try:
                # The letter's FULL artist list is the scan scope. Resolving
                # only the first artist used to turn "Scan Group A" into a
                # resume-from-A scan that ran all the way to Z.
                letter_artists = _resolve_letter_artists(letter)
                if not letter_artists:
                    raise ValueError(f"No artists found in library starting with '{letter}'")
                artist = letter_artists[0]
                logger.info(
                    "Letter '%s' scan resolved to %d artist(s), starting with '%s'",
                    letter,
                    len(letter_artists),
                    artist,
                )
            except Exception as exc:
                logger.error("Error resolving library artist for letter '%s': %s", letter, exc, exc_info=True)
                return jsonify({"success": False, "error": f"Failed to resolve artist from library: {exc}"}), 500

        if not artist:
            return jsonify({"success": False, "error": "Artist name or letter is required"}), 400

        force_rescan = scan_mode == "forced"
        progress_file = progress_path("popularity_scan_progress.json")
        mode_desc = "Full (Forced)" if force_rescan else "Changes Only"
        message_suffix = f" from library letter '{letter}'" if letter else ""

        with runtime_state.scan_lock:
            if is_process_alive(runtime_state.scan_process_popularity):
                return jsonify({"success": False, "error": "Popularity scan is already running"}), 400

            # Cross-process guard — a scan active in another worker (invisible
            # to the per-process runtime registry) shows as running in the
            # shared DB scan state.  Without it a letter/full scan can overlap
            # a scan started elsewhere and the shared progress row flips to
            # complete as soon as either finishes, hiding the still-running one.
            from services.scanning.pipelines.popularity_pipeline import is_popularity_scan_active

            if is_popularity_scan_active():
                return jsonify({"success": False, "error": "Popularity scan is already running"}), 400

            from services.scanning.scan_session_service import (
                bind_scan_session,
                claim_scan_session,
                release_scan_session,
            )

            session = claim_scan_session("popularity_scan")
            if session is None:
                return jsonify({"success": False, "error": "Popularity scan is already running"}), 400
            session_id = session.session_id

            with bind_scan_session(session_id):
                write_progress_with_current_artist(
                    progress_file,
                    "popularity_scan",
                    True,
                    current_artist=artist,
                    extra={
                        "status": "starting",
                        "resume_from": artist,
                        "current_artist": artist,
                        "processed_artists": 0,
                        "total_artists": len(letter_artists),
                        "percent_complete": 0,
                    },
                )

            logger.info(
                "Starting popularity scan from artist '%s' (%s)%s",
                artist,
                mode_desc,
                message_suffix,
            )

            def _worker():
                outcome = "completed"
                with bind_scan_session(session_id):
                    try:
                        run_popularity_from_artist(
                            artist=artist,
                            # None for a plain "from artist" scan (resume semantics: run to
                            # the end of the library). A letter scan passes the exact list.
                            artists=letter_artists or None,
                            force_rescan=force_rescan,
                            progress_file=progress_file,
                            caller_scan_type="popularity",
                        )
                    except Exception:
                        outcome = "failed"
                        raise
                    finally:
                        runtime_state.scan_process_popularity = None
                        release_scan_session(session_id, status=outcome)

            try:
                thread = run_async(_worker, daemon=False)
            except Exception:
                release_scan_session(session_id, status="failed")
                raise

            runtime_state.scan_process_popularity = {"thread": thread, "type": "popularity"}

        return jsonify(
            {
                "success": True,
                "message": (
                    f"Popularity scan started for {len(letter_artists)} artist(s) "
                    f"under '{letter}'"
                    if letter
                    else f"Popularity scan started from artist: {artist}"
                ),
                "artist": artist,
                "artist_count": len(letter_artists) or None,
                "mode": mode_desc,
            }
        )

    except Exception as exc:
        logger.error("Error starting scan from artist: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500
