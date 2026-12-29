"""Album display titles and subtitle scopes.

Self-titled releases (the many Weezer albums, "Greatest Hits" editions, …) all
share one MusicBrainz release-group TITLE. What tells them apart is the
release-group DISAMBIGUATION ("Blue Album", "Green Album") or, for older rows,
Navidrome's album ``version`` (which maps Picard's
``musicbrainz_albumcomment``). That text must not be glued into ``tracks.album``
— it is a display subtitle and part of the album's browsing scope.
"""

from __future__ import annotations

from typing import Any

#: Prefix marking an album-page scope segment that selects by subtitle
#: (release-group disambiguation / albumversion) instead of an MBID or year.
_SUBTITLE_SCOPE_PREFIX = "~"


def normalize_album_subtitle(value: Any) -> str:
    return str(value or "").strip()


def album_subtitle_for_row(row: Any, album_name: str = "") -> str:
    """The best distinguishing subtitle carried by a track/album row.

    Preference: the confirmed MusicBrainz release-group disambiguation, then
    the edition version Navidrome handed us, then the specific release title.
    Blank values and a subtitle identical to the album title are ignored.
    """
    base = str(album_name or "").strip()
    if not base and hasattr(row, "get"):
        base = str(
            row.get("album") or row.get("title") or row.get("album_name") or ""
        ).strip()
    base_key = base.casefold()
    if not hasattr(row, "get"):
        return ""
    for key in (
        "release_group_disambiguation",
        "albumversion",
        "release_title",
    ):
        subtitle = normalize_album_subtitle(row.get(key))
        if subtitle and subtitle.casefold() != base_key:
            return subtitle
    return ""


def album_display_title(album_name: Any, *subtitles: Any) -> str:
    """Return the album title with its distinguishing subtitle appended."""
    base = str(album_name or "").strip()
    if not base:
        return ""
    base_key = base.casefold()
    for raw in subtitles:
        subtitle = normalize_album_subtitle(raw)
        if not subtitle or subtitle.casefold() == base_key:
            continue
        if f"({subtitle.casefold()})" in base_key:
            return base
        return f"{base} ({subtitle})"
    return base


def subtitle_scope(subtitle: Any) -> str:
    """URL scope segment selecting one subtitle when no MBID exists."""
    value = normalize_album_subtitle(subtitle)
    if not value:
        return ""
    return f"{_SUBTITLE_SCOPE_PREFIX}{value}"


def subtitle_from_scope(scope: Any) -> str:
    """Inverse of :func:`subtitle_scope`; empty when *scope* is not one."""
    value = str(scope or "").strip()
    if not value.startswith(_SUBTITLE_SCOPE_PREFIX):
        return ""
    return value[len(_SUBTITLE_SCOPE_PREFIX):].strip()


def scope_matches_subtitle(scope_subtitle: str, *candidates: Any) -> bool:
    target = normalize_album_subtitle(scope_subtitle).casefold()
    if not target:
        return False
    return any(
        normalize_album_subtitle(candidate).casefold() == target
        for candidate in candidates
        if normalize_album_subtitle(candidate)
    )
