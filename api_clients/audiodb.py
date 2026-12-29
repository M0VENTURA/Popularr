"""TheAudioDB API client.
Provides access to artist/album metadata, artwork, and genres.
"""

from __future__ import annotations

import logging
from typing import Any

from api_clients import session
from helpers.config_helpers import get_audiodb_config
from helpers.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

#: AudioDB responses are static artist/album metadata. Cache at the request
#: layer so search + fanart/biography/genres calls share one HTTP lookup;
#: misses are short-lived so a newly-added artist is picked up quickly.
_AUDIODB_RESPONSE_CACHE = TTLCache(
    max_entries=2048,
    ttl_seconds=6 * 60 * 60,
    negative_ttl_seconds=5 * 60,
)

DEFAULT_API_KEY = ""

_PLACEHOLDER_API_KEYS = frozenset({
    "", "123", "2", "your_audiodb_api_key", "your_api_key",
    "<your_api_key>", "placeholder",
})


def _valid_api_key(api_key: Any) -> bool:
    return str(api_key or "").strip().casefold() not in _PLACEHOLDER_API_KEYS


def _resolve_config(
    api_key: str | None,
    enabled: bool | None,
) -> tuple[str, bool]:
    cfg = get_audiodb_config()
    cfg_key = str(cfg.get("api_key") or "").strip()
    cfg_enabled = bool(cfg.get("enabled", False))
    if api_key is None:
        api_key = cfg_key
        if not cfg_enabled:
            effective_enabled = False
        elif enabled is None:
            effective_enabled = True
        else:
            effective_enabled = bool(enabled)
    else:
        effective_enabled = cfg_enabled if enabled is None else bool(enabled)
    return str(api_key or "").strip(), effective_enabled and _valid_api_key(api_key)


class AudioDbClient:
    """TheAudioDB wrapper for artist/album artwork, biography and genres."""

    def __init__(
        self,
        api_key: str | None = None,
        http_session=None,
        enabled: bool | None = None,
    ):
        api_key, enabled = _resolve_config(api_key, enabled)
        self.api_key = api_key
        self.session = http_session or session
        self.enabled = enabled
        self.base_url = "https://www.theaudiodb.com/api/v1/json"

    def _get(self, endpoint: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        """GET an AudioDB endpoint and return a JSON dict (cached with TTL)."""
        if not self.enabled or not _valid_api_key(self.api_key):
            return {}
        cache_key = (
            str(self.api_key),
            str(endpoint),
            tuple(sorted((str(k), str(v)) for k, v in (params or {}).items())),
        )
        cached = _AUDIODB_RESPONSE_CACHE.get(cache_key)
        if cached is not None:
            return cached
        url = f"{self.base_url}/{self.api_key}/{endpoint}"
        response = self.session.get(url, params=params, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        result = payload if isinstance(payload, dict) else {}
        _AUDIODB_RESPONSE_CACHE.set(
            cache_key, result, negative=not result
        )
        return result

    def search_artist(self, artist_name: str, timeout: float = 10.0) -> dict[str, Any] | None:
        """Return first TheAudioDB artist match."""
        if not artist_name:
            return None
        try:
            data = self._get("search.php", {"s": artist_name}, timeout=timeout)
            artists = data.get("artists")
            if isinstance(artists, list) and artists:
                return artists[0] if isinstance(artists[0], dict) else None
        except Exception as exc:
            logger.debug("AudioDB artist search failed for %s: %s", artist_name, exc)
        return None

    def search_album(self, artist_name: str, album_name: str, timeout: float = 10.0) -> dict[str, Any] | None:
        """Return first TheAudioDB album match."""
        if not artist_name or not album_name:
            return None
        try:
            data = self._get("searchalbum.php", {"s": artist_name, "a": album_name}, timeout=timeout)
            albums = data.get("album")
            if isinstance(albums, list) and albums:
                return albums[0] if isinstance(albums[0], dict) else None
        except Exception as exc:
            logger.debug("AudioDB album search failed for %s - %s: %s", artist_name, album_name, exc)
        return None

    def get_artist_fanart(self, artist_name: str, timeout: float = 10.0) -> str | None:
        """Return best available artist image URL."""
        artist = self.search_artist(artist_name, timeout=timeout)
        if not artist:
            return None
        return (
            artist.get("strArtistFanart")
            or artist.get("strArtistBanner")
            or artist.get("strArtistLogo")
            or artist.get("strArtistThumb")
            or None
        )

    def get_artist_biography(self, artist_name: str, timeout: float = 10.0) -> str | None:
        """Return English artist biography where available."""
        artist = self.search_artist(artist_name, timeout=timeout)
        if not artist:
            return None
        return artist.get("strBiographyEN") or artist.get("strBiography") or None

    def get_album_artwork(self, artist_name: str, album_name: str, timeout: float = 10.0) -> str | None:
        """Return album artwork URL where available."""
        album = self.search_album(artist_name, album_name, timeout=timeout)
        if not album:
            return None
        return album.get("strAlbumThumb") or album.get("strAlbumCDart") or None

    def get_artist_genres(self, artist_name: str, timeout: float = 10.0) -> list[str]:
        """Return primary artist genre and style as a list for compatibility."""
        artist = self.search_artist(artist_name, timeout=timeout)
        if not artist:
            return []

        genres = []

        # Grab the broad genre (e.g., "Metal")
        primary_genre = artist.get("strGenre")
        if primary_genre and primary_genre.strip():
            genres.append(primary_genre.strip())

        # Grab the granular style (e.g., "Metalcore")
        style = artist.get("strStyle")
        if style and style.strip():
            genres.append(style.strip())

        return list(dict.fromkeys(genres))  # Deduplicate just in case


_audiodb_client: AudioDbClient | None = None


def _get_audiodb_client(
    api_key: str | None = None,
    enabled: bool | None = None,
) -> AudioDbClient:
    """Return process-local default AudioDB client for compatibility wrappers."""
    global _audiodb_client
    api_key, enabled = _resolve_config(api_key, enabled)
    if (
        _audiodb_client is None
        or _audiodb_client.api_key != api_key
        or _audiodb_client.enabled != enabled
    ):
        _audiodb_client = AudioDbClient(api_key=api_key, enabled=enabled)
    return _audiodb_client


def get_artist_fanart(
    artist_name: str,
    api_key: str | None = None,
    enabled: bool | None = None,
) -> str | None:
    return _get_audiodb_client(api_key, enabled).get_artist_fanart(artist_name)


def get_artist_biography(
    artist_name: str,
    api_key: str | None = None,
    enabled: bool | None = None,
) -> str | None:
    return _get_audiodb_client(api_key, enabled).get_artist_biography(artist_name)


def get_album_artwork(
    artist_name: str,
    album_name: str,
    api_key: str | None = None,
    enabled: bool | None = None,
) -> str | None:
    return _get_audiodb_client(api_key, enabled).get_album_artwork(artist_name, album_name)


def get_audiodb_genres(
    artist: str,
    api_key: str | None = None,
    enabled: bool | None = None,
) -> list[str]:
    return _get_audiodb_client(api_key, enabled).get_artist_genres(artist)
