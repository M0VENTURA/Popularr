"""Navidrome user-activity endpoints: now playing, play queue, bookmarks.

These wrap Subsonic endpoints the app previously did not call. They are exposed
as JSON so the UI can build a "continue listening" panel without another
Navidrome client implementation.
"""

from __future__ import annotations

from typing import Any

import structlog
from quart import jsonify, request

from routes.navidrome import get_navidrome_client, navidrome_bp

logger = structlog.get_logger(__name__)


def _not_configured() -> Any:
    return jsonify({"success": False, "error": "Navidrome not configured"})


@navidrome_bp.route("/api/navidrome/music-folders", methods=["GET"])
def api_music_folders() -> Any:
    """Libraries visible to the active account, for the library selector."""
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    try:
        folders = client.get_music_folders()
    except Exception as exc:
        logger.error("Navidrome music folders failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({
        "success": True,
        "folders": folders,
        "selected": client.music_folder_id,
    })


@navidrome_bp.route("/api/navidrome/now-playing", methods=["GET"])
def api_now_playing() -> Any:
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    try:
        entries = client.get_now_playing()
    except Exception as exc:
        logger.error("Navidrome now-playing failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": True, "entries": entries})


@navidrome_bp.route("/api/navidrome/play-queue", methods=["GET"])
def api_get_play_queue() -> Any:
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    try:
        queue = client.get_play_queue()
    except Exception as exc:
        logger.error("Navidrome play-queue read failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": True, "queue": queue})


@navidrome_bp.route("/api/navidrome/play-queue", methods=["POST"])
async def api_save_play_queue() -> Any:
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    body = await request.get_json(silent=True) or {}
    ids = body.get("ids") or body.get("song_ids") or []
    if not isinstance(ids, list):
        return jsonify({"success": False, "error": "ids must be a list"}), 400
    current = str(body.get("current") or "") or None
    position = body.get("position")
    try:
        ok = client.save_play_queue(
            [str(value) for value in ids],
            current=current,
            position_ms=int(position) if position is not None else None,
        )
    except Exception as exc:
        logger.error("Navidrome play-queue save failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": bool(ok)})


@navidrome_bp.route("/api/navidrome/bookmarks", methods=["GET"])
def api_bookmarks() -> Any:
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    try:
        bookmarks = client.get_bookmarks()
    except Exception as exc:
        logger.error("Navidrome bookmarks read failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": True, "bookmarks": bookmarks})


@navidrome_bp.route("/api/navidrome/bookmarks", methods=["POST"])
async def api_create_bookmark() -> Any:
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    body = await request.get_json(silent=True) or {}
    song_id = str(body.get("id") or "").strip()
    position = body.get("position")
    if not song_id or position is None:
        return jsonify({"success": False, "error": "id and position are required"}), 400
    try:
        ok = client.create_bookmark(
            song_id, int(position), str(body.get("comment") or "")
        )
    except Exception as exc:
        logger.error("Navidrome bookmark create failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": bool(ok)})


@navidrome_bp.route("/api/navidrome/bookmarks/<song_id>", methods=["DELETE"])
def api_delete_bookmark(song_id: str) -> Any:
    client = get_navidrome_client()
    if not client:
        return _not_configured()
    try:
        ok = client.delete_bookmark(song_id)
    except Exception as exc:
        logger.error("Navidrome bookmark delete failed", error=str(exc))
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": bool(ok)})
