"""Local, persistent cache for playlist cover art.

Generated AI covers and attached artist covers used to exist only inside
Navidrome: rendering the Playlists page re-fetched every cover over the network,
which is slow and breaks when Navidrome is scanning or briefly unavailable.
Manual uploads have no Navidrome-only equivalent for file-backed playlists.
This module stores the image bytes on the shared state volume so the Playlists
page can serve them locally.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

_SUPPORTED_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_MAX_COVER_BYTES = 8 * 1024 * 1024


def _cover_dir() -> str:
    try:
        from helpers.config_helpers import get_state_directory

        base = get_state_directory()
    except Exception:
        base = os.environ.get("SCAN_STATE_DIR", "/state")
    return os.path.join(base, "playlist_covers")


def cover_key(name: str, playlist_id: str = "") -> str:
    identity = str(name or "").strip().casefold()
    if not identity:
        identity = f"id:{str(playlist_id or '').strip()}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def detect_image_mime(data: bytes) -> str:
    raw = bytes(data or b"")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _cover_path(name: str, playlist_id: str = "") -> str:
    return os.path.join(_cover_dir(), f"{cover_key(name, playlist_id)}.img")


def save_playlist_cover(
    name: str,
    data: bytes,
    mime: str = "",
    *,
    playlist_id: str = "",
) -> dict[str, Any]:
    raw = bytes(data or b"")
    if not raw:
        return {"ok": False, "error": "Uploaded image is empty"}
    if len(raw) > _MAX_COVER_BYTES:
        return {"ok": False, "error": "Image is too large (maximum 8 MB)"}
    detected = detect_image_mime(raw)
    supplied = str(mime or "").strip().lower()
    if not detected:
        return {
            "ok": False,
            "error": "Unsupported image format — use PNG, JPEG, GIF or WebP",
        }
    if supplied.startswith("image/") and supplied not in _SUPPORTED_MIMES:
        return {
            "ok": False,
            "error": "Unsupported image format — use PNG, JPEG, GIF or WebP",
        }
    try:
        path = _cover_path(name, playlist_id)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as handle:
            handle.write(raw)
        os.replace(tmp, path)
    except Exception as exc:
        return {"ok": False, "error": f"Could not cache cover art: {exc}"}
    return {
        "ok": True,
        "path": path,
        "mime": detected,
        "bytes": len(raw),
        "key": cover_key(name, playlist_id),
    }


def load_playlist_cover(
    name: str, playlist_id: str = ""
) -> dict[str, Any] | None:
    path = _cover_path(name, playlist_id)
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return None
    except Exception:
        return None
    if not data:
        return None
    mime = detect_image_mime(data)
    if not mime:
        return None
    return {"bytes": data, "mime": mime, "path": path, "key": cover_key(name, playlist_id)}


def has_playlist_cover(name: str, playlist_id: str = "") -> bool:
    return load_playlist_cover(name, playlist_id) is not None


def delete_playlist_cover(name: str, playlist_id: str = "") -> bool:
    try:
        os.remove(_cover_path(name, playlist_id))
        return True
    except FileNotFoundError:
        return False
    except Exception:
        return False
