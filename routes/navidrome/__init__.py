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
    2. Multi-user config — first usable user (when no session matches).
    3. Env/config fallback via ``get_navidrome_first_user``.

    Uses the shared normalized config so stub rows (empty base_url) and
    username/password aliases cannot make this resolver return ``None`` while
    the rest of the app can still reach Navidrome.
    """
    from helpers.config_helpers import get_navidrome_first_user, get_navidrome_users_normalized

    cfg = get_config() or {}
    current_user = session.get("username")

    def _client_from(user: dict) -> NavidromeClient:
        return NavidromeClient(
            base_url=str(user.get("base_url") or user.get("url") or ""),
            username=str(user.get("user") or user.get("username") or ""),
            password=str(user.get("pass") or user.get("password") or ""),
            music_folder_id=str(user.get("music_folder_id") or ""),
        )

    users = get_navidrome_users_normalized()
    # 1. Multi-user with session match (case-insensitive account names).
    if users and current_user:
        wanted = str(current_user).strip().casefold()
        match = next(
            (
                item for item in users
                if str(item.get("user") or "").strip().casefold() == wanted
            ),
            None,
        )
        if match:
            return _client_from(match)

    # 2. Multi-user — first usable user.
    if users:
        return _client_from(users[0])

    # 3. Legacy/env fallback (also reads legacy ``navidrome`` config).
    first = get_navidrome_first_user()
    if first and (first.get("base_url") or first.get("url")):
        return _client_from(first)

    nav_cfg = cfg.get("navidrome", {}) if isinstance(cfg.get("navidrome"), dict) else {}
    if nav_cfg.get("base_url") or nav_cfg.get("url"):
        return _client_from(nav_cfg)

    return None


from routes.navidrome import activity  # noqa: E402,F401
from routes.navidrome import playlists  # noqa: E402,F401
from routes.navidrome import ratings  # noqa: E402,F401
from routes.navidrome import scan  # noqa: E402,F401

__all__ = ["navidrome_bp", "get_navidrome_client"]
