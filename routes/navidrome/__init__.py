"""Navidrome route package.

A single blueprint is shared by playlist, scan and ratings route modules.
"""

from __future__ import annotations

from quart import Blueprint, session

from api_clients.navidrome import NavidromeClient
from helpers.config_helpers import get_config

navidrome_bp = Blueprint("navidrome_api", __name__)


def get_navidrome_client() -> NavidromeClient | None:
    """Return a configured Navidrome client for the active user.

    Resolution order:
    1. Multi-user config (``navidrome_users``) + active session username.
    2. Multi-user config — first user (when no session is active).
    3. Legacy single-user ``navidrome`` config key.
    """
    cfg = get_config() or {}
    nav_users = cfg.get("navidrome_users", []) or []
    current_user = session.get("username")

    # 1. Multi-user with session match
    if nav_users and current_user:
        match = next((item for item in nav_users if item.get("user") == current_user), None)
        if match:
            return NavidromeClient(
                base_url=match.get("base_url", ""),
                username=match.get("user", match.get("username", "")),
                password=match.get("pass", match.get("password", "")),
                music_folder_id=match.get("music_folder_id", ""),
            )

    # 2. Multi-user — first user as fallback (no session)
    if nav_users:
        first = nav_users[0]
        base_url = first.get("base_url", "") or first.get("url", "")
        if base_url:
            return NavidromeClient(
                base_url=base_url,
                username=first.get("user", first.get("username", "")),
                password=first.get("pass", first.get("password", "")),
                music_folder_id=first.get("music_folder_id", ""),
            )

    # 3. Legacy single-user config
    nav_cfg = cfg.get("navidrome", {}) if isinstance(cfg.get("navidrome"), dict) else {}
    if nav_cfg.get("base_url") or nav_cfg.get("url"):
        return NavidromeClient(
            base_url=nav_cfg.get("base_url", nav_cfg.get("url", "")),
            username=nav_cfg.get("user", nav_cfg.get("username", "")),
            password=nav_cfg.get("pass", nav_cfg.get("password", "")),
        )

    return None


from routes.navidrome import activity  # noqa: E402,F401
from routes.navidrome import playlists  # noqa: E402,F401
from routes.navidrome import ratings  # noqa: E402,F401
from routes.navidrome import scan  # noqa: E402,F401

__all__ = ["navidrome_bp", "get_navidrome_client"]
