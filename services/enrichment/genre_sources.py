"""The ONLY provider sources allowed to contribute genre evidence.

Genre evidence must come from Discogs, MusicBrainz and ListenBrainz, plus
Wikidata and AudioDB when they have been fetched — nothing else. Two exclusions
matter especially:

* **Navidrome** is not a source. ``navidrome_genres`` is the genres of the files
  on disk, and this pipeline WRITES those files; treating it as evidence makes
  the resolver feed on its own output (the stale-blend feedback loop).
* **``genres``** (the current Final Genres) is output, never input — same reason.

Last.fm / Spotify / Essentia are dropped for the same policy reason: they are
not part of the intended consensus.

``manual`` (a genuine user tag) is kept separate: it is not a provider, and the
resolver treats it as an override rather than a vote.
"""

from __future__ import annotations

#: (source key, stored column) pairs permitted as genre evidence.
GENRE_EVIDENCE_SOURCES: tuple[tuple[str, str], ...] = (
    ("musicbrainz", "musicbrainz_genres"),
    ("discogs", "discogs_genres"),
    ("discogs_style", "discogs_styles"),
    ("listenbrainz", "listenbrainz_genres"),
    ("wikidata", "wikidata_genres"),
    ("audiodb", "audiodb_genres"),
    ("essentia", "essentia_genres"),
)

#: Just the stored column names.
GENRE_EVIDENCE_COLUMNS: tuple[str, ...] = tuple(
    column for _, column in GENRE_EVIDENCE_SOURCES
)

#: Just the source keys.
GENRE_EVIDENCE_KEYS: frozenset[str] = frozenset(
    source for source, _ in GENRE_EVIDENCE_SOURCES
)

#: A user-authored tag is an override, never a provider vote.
MANUAL_SOURCE: tuple[str, str] = ("manual", "manual_genres")


def with_manual(
    sources: tuple[tuple[str, str], ...] = GENRE_EVIDENCE_SOURCES,
) -> tuple[tuple[str, str], ...]:
    """The evidence sources plus the manual override (order preserved)."""
    return tuple(sources) + (MANUAL_SOURCE,)
