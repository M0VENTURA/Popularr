"""Navidrome playlist routes."""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from quart import jsonify, request

from routes.navidrome import get_navidrome_client, navidrome_bp

logger = structlog.get_logger(__name__)


@navidrome_bp.route("/api/navidrome/playlists", methods=["GET"])
def api_navidrome_playlists() -> Any:
    """Return Navidrome playlists grouped by smart/regular type."""
    client = get_navidrome_client()
    if not client:
        return jsonify({"error": "Navidrome not configured"}), 400

    try:
        playlists = client.fetch_all_playlists()
        return jsonify({
            "smart": [
                {"id": item.get("id"), "name": item.get("name")} 
                for item in playlists if item.get("type") == "smart"
            ],
            "regular": [
                {"id": item.get("id"), "name": item.get("name")} 
                for item in playlists if item.get("type") != "smart"
            ],
        })
    except Exception as exc:
        logger.error("Failed to fetch Navidrome playlists", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@navidrome_bp.route("/api/navidrome/playlist/<playlist_id>", methods=["GET"])
def api_navidrome_playlist_detail(playlist_id: str) -> Any:
    """Return one Navidrome playlist with track details."""
    client = get_navidrome_client()
    if not client:
        return jsonify({"error": "Navidrome not configured"}), 400

    try:
        playlist = client.fetch_playlist(playlist_id)
        if not playlist:
            return jsonify({"error": f"Playlist {playlist_id} not found"}), 404
            
        playlist["navidromeUrl"] = client.base_url
        return jsonify(playlist)
    except Exception as exc:
        logger.error("Failed to fetch Navidrome playlist detail", playlist_id=playlist_id, error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@navidrome_bp.route("/api/navidrome/playlists/bulk-delete", methods=["POST"])
async def api_navidrome_playlists_bulk_delete() -> Any:
    """Delete selected Navidrome playlists, returning per-id results."""
    data = (await request.get_json(silent=True)) or {}
    raw_ids = data.get("playlist_ids") or data.get("ids") or []
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    playlist_ids = [str(value or "").strip() for value in raw_ids if str(value or "").strip()]
    if not playlist_ids:
        return jsonify({"success": False, "error": "No playlist IDs supplied"}), 400

    client = get_navidrome_client()
    if not client:
        return jsonify({"success": False, "error": "Navidrome not configured"}), 400

    def _run() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for playlist_id in playlist_ids:
            try:
                ok = bool(client.delete_playlist(playlist_id))
            except Exception as exc:
                logger.error(
                    "Bulk playlist delete failed",
                    playlist_id=playlist_id,
                    error=str(exc),
                )
                ok = False
            out.append({"id": playlist_id, "deleted": ok})
        return out

    results = await asyncio.to_thread(_run)
    return jsonify({
        "success": all(item["deleted"] for item in results),
        "deleted": sum(1 for item in results if item["deleted"]),
        "failed": sum(1 for item in results if not item["deleted"]),
        "results": results,
    })
