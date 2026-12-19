"""Metadata lookup and conflict resolution routes.

Provides API endpoints for:
- Querying MusicBrainz release metadata by MBID.
- Viewing and resolving metadata conflicts (shadow table).
"""

from __future__ import annotations

from typing import Any

from quart import Blueprint, jsonify, request
import structlog

from services.metadata.release_service import get_release_details
from services.metadata.conflict_service import (
    fetch_pending_conflicts,
    count_pending_conflicts,
    get_conflict_stats,
    resolve_conflict,
    resolve_conflicts_batch,
    ignore_conflict,
)
from services.metadata.pending_update_service import fetch_albums_pending_review

logger = structlog.get_logger(__name__)
metadata_bp = Blueprint("metadata", __name__)


# ---------------------------------------------------------------------------
# Pending recommendations (the dashboard's "needs approval" panel)
# ---------------------------------------------------------------------------

@metadata_bp.route("/api/metadata/recheck-pending", methods=["POST"])
async def api_recheck_pending() -> Any:
    """Re-compare every album in "Needs Review" and save the ones that now pass.

    ⭐ WHY THIS EXISTS. Albums stashed BEFORE the auto-save rules existed have
    been sitting in the queue ever since, waiting for a decision the app can now
    make by itself. This re-runs the comparison and saves the clean ones.

    ⚠️ IT IS NOT "ACCEPT EVERYTHING". An album whose track count cannot match the
    release, or that is missing a lot of non-bonus tracks, stays in the queue and
    comes back in ``reasons`` with the reason why. See
    ``services.metadata.recheck_service`` for the thresholds.

    ⚠️ OFFLOADED AND LONG. One MusicBrainz comparison and one save per album;
    on the event loop with a full queue this would stall the worker for minutes.
    """
    import asyncio

    try:
        limit = min(max(request.args.get("limit", 200, type=int), 1), 500)
    except (TypeError, ValueError):
        limit = 200

    try:
        from services.metadata.recheck_service import recheck_pending_albums

        result = await asyncio.to_thread(recheck_pending_albums, limit=limit)
    except Exception as exc:
        logger.error("Recheck of pending albums failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500

    return jsonify(result)


def _cover_retry_summary(limit: int = 50) -> dict[str, Any]:
    try:
        from services.enrichment import cover_retry_queue as crq
    except Exception:
        return {
            "retry_backlog": 0,
            "cover_incomplete": False,
            "rescan_held": False,
            "items": [],
        }
    try:
        backlog = int(crq.backlog_count() or 0)
    except Exception:
        backlog = 0
    try:
        held = bool(crq.is_rescan_held())
    except Exception:
        held = False
    try:
        items = crq.list_pending_retries(limit=limit)
    except Exception:
        items = []
    return {
        "retry_backlog": backlog,
        "cover_incomplete": bool(held or backlog > 0),
        "rescan_held": held,
        "items": items,
    }


@metadata_bp.route("/api/cover-retry-queue", methods=["GET"])
async def api_cover_retry_queue() -> Any:
    """Triage view of cover lookups waiting on MusicBrainz retries."""
    import asyncio

    try:
        limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    except (TypeError, ValueError):
        limit = 50
    summary = await asyncio.to_thread(_cover_retry_summary, limit)
    return jsonify({
        "success": True,
        "backlog": summary["retry_backlog"],
        "incomplete": summary["cover_incomplete"],
        "rescan_held": summary["rescan_held"],
        "items": summary["items"],
    })


@metadata_bp.route("/api/metadata/pending-recommendations", methods=["GET"])
async def api_pending_recommendations() -> Any:
    """Albums whose stashed MusicBrainz recommendations await a decision.

    ⭐ WHY THIS IS A READ OF EXISTING STATE. The scan already stashes what a
    metadata import WOULD write onto ``tracks.pending_mb_updates``, with a
    ``stashed_at`` timestamp, whenever the Config page's metadata updating is
    set to recommend-only. Nothing new is stored here — this endpoint only
    surfaces that state so the dashboard can show it without visiting each
    album.

    An album leaves the list by itself once its review is saved or discarded,
    because both paths clear the stash (``routes/ui_routes.py`` calls
    ``discard_album_recommendations`` on a successful save).

    ``limit`` caps the number of ALBUMS returned, newest-first; the recency
    ordering itself lives in the service (the timestamp is inside the JSON
    envelope, not a column).
    ⚠️ OFFLOADED. ``fetch_albums_pending_review`` reads EVERY row with a
    non-null ``pending_mb_updates`` and only then applies ``limit`` (the sort key
    is inside the JSON envelope, so it cannot be a SQL ORDER BY). On the event
    loop that is a full scan of the stashed rows per dashboard load.
    """
    import asyncio

    try:
        limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    except (TypeError, ValueError):
        limit = 50

    try:
        albums = await asyncio.to_thread(fetch_albums_pending_review, limit=limit)
    except Exception as exc:
        logger.error("Failed to read pending recommendations", error=str(exc))
        return jsonify({"success": False, "error": str(exc), "albums": []}), 500

    retry_summary = await asyncio.to_thread(_cover_retry_summary, 25)
    return jsonify({
        "success": True,
        "albums": albums,
        "count": len(albums),
        "retry_backlog": retry_summary["retry_backlog"],
        "cover_incomplete": retry_summary["cover_incomplete"],
        "rescan_held": retry_summary["rescan_held"],
        "cover_retry_items": retry_summary["items"],
    })


# ---------------------------------------------------------------------------
# MusicBrainz release lookup
# ---------------------------------------------------------------------------

@metadata_bp.route("/api/musicbrainz/release/<release_id>")
def api_get_release_details(release_id: str) -> Any:
    result = get_release_details(release_id)
    if not result:
        return jsonify({"error": "Release not found"}), 404
    return jsonify({"success": True, **result})


# ---------------------------------------------------------------------------
# Conflict API
# ---------------------------------------------------------------------------

@metadata_bp.route("/api/conflicts/pending", methods=["GET"])
async def api_get_pending_conflicts() -> Any:
    """Return unresolved metadata conflicts, paginated.

    ⚠️ DB work is offloaded to a thread. These are synchronous SQLAlchemy calls;
    on the event loop they stall the whole hypercorn worker (the corrections
    page's "timeouts").
    """
    import asyncio

    try:
        limit = min(request.args.get("limit", 100, type=int), 500)
        offset = max(request.args.get("offset", 0, type=int), 0)
        provider = request.args.get("provider") or None
        artist = request.args.get("artist") or None

        conflicts = await asyncio.to_thread(
            fetch_pending_conflicts,
            limit=limit, offset=offset, provider=provider, artist=artist,
        )
        total = await asyncio.to_thread(
            count_pending_conflicts, provider=provider, artist=artist
        )

        return jsonify({
            "success": True,
            "conflicts": conflicts,
            "total": total,
            "limit": limit,
            "offset": offset,
        })
    except Exception as exc:
        logger.error("Failed to fetch conflicts", error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@metadata_bp.route("/api/conflicts/stats", methods=["GET"])
async def api_get_conflict_stats() -> Any:
    """Return aggregate conflict statistics for the corrections page."""
    import asyncio

    try:
        stats = await asyncio.to_thread(get_conflict_stats)
        return jsonify({"success": True, **stats})
    except Exception as exc:
        logger.error("Failed to fetch conflict stats", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500


@metadata_bp.route("/api/conflicts/resolve", methods=["POST"])
async def api_resolve_conflict() -> Any:
    """Resolve a single conflict, optionally applying a chosen value."""
    import asyncio

    try:
        data = await request.get_json() or {}
        conflict_id = data.get("conflict_id")
        if not conflict_id:
            return jsonify({"success": False, "error": "conflict_id is required"}), 400

        accepted_value = data.get("accepted_value")
        resolved_by = data.get("resolved_by", "webui")

        result = await asyncio.to_thread(
            resolve_conflict,
            conflict_id=int(conflict_id),
            accepted_value=accepted_value,
            resolved_by=resolved_by,
        )
        status = 200 if result.get("success") else 400
        return jsonify(result), status
    except Exception as exc:
        logger.error("Failed to resolve conflict", error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@metadata_bp.route("/api/conflicts/resolve-batch", methods=["POST"])
async def api_resolve_conflicts_batch() -> Any:
    """Resolve all pending conflicts for a track atomically."""
    import asyncio

    try:
        data = await request.get_json() or {}
        track_id = data.get("track_id")
        resolutions = data.get("resolutions", {})

        if not track_id or not resolutions:
            return jsonify({
                "success": False,
                "error": "track_id and resolutions are required",
            }), 400

        resolved_by = data.get("resolved_by", "webui")
        result = await asyncio.to_thread(
            resolve_conflicts_batch,
            track_id=track_id,
            resolutions=resolutions,
            resolved_by=resolved_by,
        )
        return jsonify(result)
    except Exception as exc:
        logger.error("Failed to batch-resolve conflicts", error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500


@metadata_bp.route("/api/conflicts/ignore", methods=["POST"])
async def api_ignore_conflict() -> Any:
    """Mark a conflict as ignored (keep local value)."""
    import asyncio

    try:
        data = await request.get_json() or {}
        conflict_id = data.get("conflict_id")
        if not conflict_id:
            return jsonify({"success": False, "error": "conflict_id is required"}), 400

        resolved_by = data.get("resolved_by", "webui")
        result = await asyncio.to_thread(
            ignore_conflict,
            conflict_id=int(conflict_id),
            resolved_by=resolved_by,
        )
        return jsonify(result)
    except Exception as exc:
        logger.error("Failed to ignore conflict", error=str(exc), exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500
