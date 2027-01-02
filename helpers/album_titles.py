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


def _subtitle_within_base(subtitle: str, base: str) -> str:
    """The edition marker of a subtitle that repeats the album title.

    "One Day Remains (Deluxe Edition)" beside the album "One Day Remains" names
    the EDITION — "Deluxe Edition" — not a second title. Used so a subtitle is
    never nested into itself ("One Day Remains (One Day Remains (Deluxe Edition))").
    """
    text = subtitle.strip()
    base_text = base.strip()
    if not text or not base_text:
        return text
    if text.casefold().startswith(base_text.casefold()):
        rest = text[len(base_text):].strip()
        if rest.startswith("(") and rest.endswith(")") and rest[1:-1].strip():
            return rest[1:-1].strip()
    return text


#: A MusicBrainz disambiguation longer than this (or with this many words) is a
#: sentence-like description ("1997 US debut album compiling Backstreet Boys
#: (1996) and Backstreet's Back (1997)"), not an album subtitle ("Blue Album").
_SUBTITLE_MAX_CHARS = 40
_SUBTITLE_MAX_WORDS = 5


def _is_sentence_like_subtitle(text: str) -> bool:
    """True for a disambiguation that describes the release, not a short tag."""
    value = str(text or "").strip()
    if not value:
        return True
    if len(value) > _SUBTITLE_MAX_CHARS:
        return True
    if len(value.split()) > _SUBTITLE_MAX_WORDS:
        return True
    return False


def album_display_title(
    album_name: Any,
    *subtitles: Any,
    artist: Any = "",
    ambiguous: bool | None = None,
) -> str:
    """Return the album title, with a distinguishing subtitle for SELF-TITLED albums.

    ⚠️⚠️ A SUBTITLE IS FOR A SELF-TITLED RELEASE ONLY.

    Reported: Alter Bridge — "One Day Remains" rendered as
    "One Day Remains (One Day Remains (Deluxe Edition))". The specific release
    title was passed as a subtitle and appended to an album that already named
    itself. The edition name is a tagline under the title, not part of it; only
    a self-titled album (album title == artist, e.g. Weezer's "Blue Album")
    needs the subtitle to tell its releases apart.

    ``ambiguous=False`` — the caller knows the artist has only ONE release with
    this title — returns the bare title: a subtitle only disambiguates when
    there is something to disambiguate (Backstreet Boys' single "Backstreet
    Boys" album must not render as "Backstreet Boys (1997 US debut album
    compiling …)"). ``None`` keeps the historical behaviour.

    Sentence-like disambiguations are never used as subtitles (see
    ``_is_sentence_like_subtitle``), even when the title is ambiguous.

    ``artist`` is optional: callers that do not pass it keep the historical
    behaviour (append the first usable subtitle).

    A subtitle that repeats the album name ("One Day Remains (Deluxe Edition)")
    is reduced to its inner edition marker, so it can never nest.
    """
    base = str(album_name or "").strip()
    if not base:
        return ""
    base_key = base.casefold()
    artist_key = str(artist or "").strip().casefold()
    if artist_key and artist_key != base_key:
        return base
    if ambiguous is False:
        return base
    for raw in subtitles:
        subtitle = normalize_album_subtitle(raw)
        if not subtitle or subtitle.casefold() == base_key:
            continue
        inner = _subtitle_within_base(subtitle, base)
        if not inner or inner.casefold() == base_key:
            continue
        if _is_sentence_like_subtitle(inner):
            continue
        if f"({inner.casefold()})" in base_key:
            return base
        return f"{base} ({inner})"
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
