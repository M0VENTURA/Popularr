"""Sort-name derivation for artist credit tags.

WHY THIS EXISTS
---------------
``albumartistsort`` / ``artistsort`` are file tags that tell a player how to
alphabetise a credit. They were NEVER derived by this app — every occurrence in
the codebase either READ them from an existing file or forwarded a value
supplied by whatever wrote the tags first.

Reported: a Various Artists compilation imported from the download queue showed

    albumartist:      Various Artists
    albumartistsort:  Franz Ferdinand     ← the TRACK artist's sort name

The tagger that produced the source file had written the per-track artist's
sort name into ``albumartistsort``, and nothing here ever corrected it. The
album page then offered to "resave" the album, and the resave kept the wrong
value because ``build_tag_updates`` only forwards what the payload contains.

WHAT A SORT NAME IS
-------------------
The alphabetisation key for an artist: ``The Beatles`` → ``Beatles, The``,
``"Weird Al" Yankovic`` → ``Yankovic, "Weird Al"``. This module implements only
the mechanical part (strip a leading article, move it to the end). It does NOT
try to do MusicBrainz's job for genuinely unusual credits: when MusicBrainz
supplies a sort name that value is authoritative and is left alone.

⚠️ Deliberately conservative. A name this cannot confidently reorder is
returned unchanged, because a wrong sort name is worse than none — it would
silently re-file the artist in every player.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

__all__ = [
    "derive_sort_name",
    "sort_name_for_album_artist",
    "read_existing_albumartistsort",
    "read_existing_sort_and_artist",
    "read_existing_tags_for_sort",
]

#: Leading articles that sort AFTER the rest of the name, with the separator a
#: player expects. Only these four are handled — MusicBrainz's own "ignore
#: words" list for English also includes a few others, but reordering a name a
#: user did not expect is worse than leaving it alphabetical.
_LEADING_ARTICLES: tuple[str, ...] = ("The", "A", "An")

_ARTICLE_RE = re.compile(
    r"^(?P<article>" + "|".join(_LEADING_ARTICLES) + r")\s+(?P<rest>.+)$",
    re.IGNORECASE,
)


def derive_sort_name(name: str) -> str:
    """The alphabetisation form of a single artist credit.

    ``The Beatles`` → ``Beatles, The``; ``A Perfect Circle`` →
    ``Perfect Circle, A``. Everything else is returned unchanged:

    * a name with no leading article (``Franz Ferdinand``)
    * an article that IS the whole name (``The The`` → ``The, The`` is applied;
      a bare ``The`` is left alone)
    * a name that already looks like a sort name (contains ", ")

    Returns ``""`` for an empty input, so a caller can treat "no name" and "no
    sort name" the same way.
    """
    text = str(name or "").strip()
    if not text:
        return ""
    # Already in "Lastname, Firstname" form — do not double-transform.
    if ", " in text:
        return text

    match = _ARTICLE_RE.match(text)
    if not match:
        return text

    rest = str(match.group("rest") or "").strip()
    if not rest:
        return text
    article = str(match.group("article") or "").strip()

    # Preserve the article's original capitalisation ("The" vs "the"), since a
    # player shows the sort name verbatim.
    return f"{rest}, {article}"


def sort_name_for_album_artist(
    album_artist: str,
    *,
    existing_sort: str = "",
    track_artist: str = "",
) -> str:
    """The album-artist sort name to WRITE, or ``""`` to leave it alone.

    Returns a value only when the stored/derived one is missing or provably
    WRONG, so an ordinary scan does not churn a file that is already correct:

    * no ``album_artist`` → ``""`` (nothing to sort by)
    * no existing sort → the derived one
    * an existing sort that matches the derived one (case-insensitively) → ``""``
    * an existing sort equal to the TRACK artist's name or sort — the reported
      contamination — → the derived one
    * anything else → ``""`` (a hand-curated or MusicBrainz-supplied sort name
      is respected)

    ``track_artist`` is what makes the reported case detectable: on a
    compilation the wrong value was the track artist's own name, which no
    generic "is this plausible" test would flag.
    """
    album_artist = str(album_artist or "").strip()
    if not album_artist:
        return ""
    derived = derive_sort_name(album_artist)
    if not derived:
        return ""

    existing = str(existing_sort or "").strip()
    if not existing:
        return derived
    if existing.casefold() == derived.casefold():
        return ""

    requested_track_artist = str(track_artist or "").strip()
    if requested_track_artist:
        contaminated = {
            requested_track_artist.casefold(),
            derive_sort_name(requested_track_artist).casefold(),
        }
        # The album artist and the track artist genuinely differ (otherwise the
        # "contamination" is just the correct value), and the stored sort names
        # the track artist.
        if (
            requested_track_artist.casefold() != album_artist.casefold()
            and existing.casefold() in contaminated
        ):
            return derived

    return ""


def read_existing_tags_for_sort(file_path: str) -> tuple[str, str, str]:
    """``(albumartistsort, artist, albumartist)`` on disk, in ONE open.

    ⚠️ WHY THE ALBUM ARTIST IS READ FROM THE FILE. The writer often receives
    only the fields a save is *changing*; ``albumartist`` is frequently absent
    because it already matches. The derivation then had no album artist to
    sort, so a wrong ``albumartistsort`` survived every save. Reading it here
    lets the writer correct the sort from the file's own (correct) album
    artist. A payload value, when present, still wins.

    Reads the file's own tags, so it works for every format the tag writer
    supports. Best-effort: an unreadable file returns ``("", "", "")``.
    """
    if not file_path:
        return "", "", ""
    suffix = Path(file_path).suffix.lower()
    try:
        if suffix == ".mp3":
            from mutagen.id3 import ID3

            tags: Any = ID3(file_path)
            sort_frames = tags.getall("TSO2") or tags.getall("TXXX:albumartistsort")
            artist_frames = tags.getall("TPE1")
            album_artist_frames = (
                tags.getall("TPE2") or tags.getall("TXXX:ALBUMARTIST")
            )
            return (
                _first_text(sort_frames),
                _first_text(artist_frames),
                _first_text(album_artist_frames),
            )
        if suffix == ".flac":
            from mutagen.flac import FLAC

            audio = FLAC(file_path)
            sort = audio.get("albumartistsort") or audio.get("ALBUMARTISTSORT")
            artist = audio.get("artist") or audio.get("ARTIST")
            album_artist = audio.get("albumartist") or audio.get("ALBUMARTIST")
            return (
                str(sort[0]).strip() if sort else "",
                str(artist[0]).strip() if artist else "",
                str(album_artist[0]).strip() if album_artist else "",
            )
        if suffix in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4

            audio = MP4(file_path)
            tags = audio.tags or {}
            sort = tags.get("soaa")
            artist = tags.get("\u00a9ART")
            album_artist = tags.get("aART")
            return (
                str(sort[0]).strip() if sort else "",
                str(artist[0]).strip() if artist else "",
                str(album_artist[0]).strip() if album_artist else "",
            )
        if suffix in (".ogg", ".opus"):
            try:
                from mutagen.oggvorbis import OggVorbis

                audio: Any = OggVorbis(file_path)
            except Exception:
                from mutagen.oggopus import OggOpus

                audio = OggOpus(file_path)
            sort = audio.get("albumartistsort") or audio.get("ALBUMARTISTSORT")
            artist = audio.get("artist") or audio.get("ARTIST")
            album_artist = audio.get("albumartist") or audio.get("ALBUMARTIST")
            return (
                str(sort[0]).strip() if sort else "",
                str(artist[0]).strip() if artist else "",
                str(album_artist[0]).strip() if album_artist else "",
            )
    except Exception:
        return "", "", ""
    return "", "", ""


def read_existing_sort_and_artist(file_path: str) -> tuple[str, str]:
    """``(albumartistsort, artist)`` currently on disk, in ONE open.

    Thin wrapper over :func:`read_existing_tags_for_sort`, kept because the
    contamination test only needs these two values.
    """
    sort, artist, _album_artist = read_existing_tags_for_sort(file_path)
    return sort, artist


def _first_text(frames: Any) -> str:
    for frame in frames or []:
        values = getattr(frame, "text", None)
        if isinstance(values, str):
            return values.strip()
        if values:
            value = str(values[0]).strip()
            if value:
                return value
    return ""


def read_existing_albumartistsort(file_path: str) -> str:
    """The ``albumartistsort`` currently on disk, or ``""``.

    Kept here rather than in the tag writer so the WRITE path stays a single
    funnel: the derivation only needs the current value, never the whole tag
    set. Best-effort — an unreadable file reads as "no sort name", which lets
    the derivation supply one.
    """
    if not file_path:
        return ""
    suffix = Path(file_path).suffix.lower()
    try:
        if suffix == ".mp3":
            from mutagen.id3 import ID3

            tags: Any = ID3(file_path)
            frames = tags.getall("TSO2") or tags.getall("TXXX:albumartistsort")
            for frame in frames:
                text = getattr(frame, "text", None)
                if isinstance(text, str):
                    return text.strip()
                if text:
                    value = str(text[0]).strip()
                    if value:
                        return value
            return ""
        if suffix == ".flac":
            from mutagen.flac import FLAC

            audio = FLAC(file_path)
            values = audio.get("albumartistsort") or audio.get("ALBUMARTISTSORT")
            return str(values[0]).strip() if values else ""
        if suffix in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4

            audio = MP4(file_path)
            values = (audio.tags or {}).get("soaa")
            return str(values[0]).strip() if values else ""
        if suffix in (".ogg", ".opus"):
            try:
                from mutagen.oggvorbis import OggVorbis

                audio: Any = OggVorbis(file_path)
            except Exception:
                from mutagen.oggopus import OggOpus

                audio = OggOpus(file_path)
            values = audio.get("albumartistsort") or audio.get("ALBUMARTISTSORT")
            return str(values[0]).strip() if values else ""
    except Exception:
        return ""
    return ""
