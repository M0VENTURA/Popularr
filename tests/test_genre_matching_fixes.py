"""Regression tests for genre-matching defects found in the album-first dry run.

Reported shapes:
* Discogs' ambiguous "Hardcore" style (filed under Rock) pushed punk albums into
  the METAL family and dropped Hardcore Punk.
* The album-family majority counted raw provider tokens equally, so a long
  "rock"-heavy tag list made a Heavy Metal album read as a ROCK album and the
  majority guard deleted Heavy Metal / Southern Metal (and Folk Punk on a Folk
  Punk album).
* The majority guard ran before the late redundant-ancestor cleanup, leaving a
  punk-majority album tied 1-1 with a metal genre.
"""

from __future__ import annotations

from services.enrichment.genre_selection import (
    collect_candidates,
    dominant_evidence_family,
    select_album_or_track_genres,
)
from services.enrichment.genre_vocabulary import get_vocabulary


def _ids(source_map):
    vocab = get_vocabulary()
    candidates, _moved = collect_candidates(source_map, vocab=vocab)
    return {candidate.genre_id for candidate in candidates}


def test_discogs_hardcore_on_a_rock_release_is_hardcore_punk():
    ids = _ids({"discogs": ["Rock", "Punk", "Hardcore"]})

    assert "hardcore_punk" in ids
    assert "hardcore" not in ids


def test_discogs_hardcore_with_a_metal_release_value_stays_metal():
    ids = _ids({"discogs": ["Rock", "Heavy Metal", "Hardcore"]})

    assert "hardcore" in ids
    assert "hardcore_punk" not in ids


def test_discogs_hardcore_without_rock_or_punk_context_stays_hardcore():
    ids = _ids({"discogs": ["Electronic", "Hardcore"]})

    assert "hardcore" in ids
    assert "hardcore_punk" not in ids


def test_discogs_hardcore_with_only_rock_context_stays_hardcore():
    """Discogs files metallic Hardcore under Rock too; Rock alone is not punk."""
    ids = _ids({"discogs": ["Rock", "Hardcore"]})

    assert "hardcore" in ids
    assert "hardcore_punk" not in ids


def test_listenbrainz_hardcore_in_punk_context_is_hardcore_punk():
    ids = _ids({"listenbrainz@track": ["punk", "rock", "hardcore"]})

    assert "hardcore_punk" in ids
    assert "hardcore" not in ids


def test_listenbrainz_hardcore_beside_a_metal_genre_stays_hardcore():
    ids = _ids({"listenbrainz@track": ["metalcore", "hardcore"]})

    assert "hardcore" in ids
    assert "hardcore_punk" not in ids


def test_musicbrainz_hardcore_in_punk_context_is_hardcore_punk():
    ids = _ids({"musicbrainz@track": ["punk", "hardcore"]})

    assert "hardcore_punk" in ids
    assert "hardcore" not in ids


def test_punk_album_with_discogs_hardcore_selects_hardcore_punk_not_hardcore():
    vocab = get_vocabulary()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": [
                "hardcore punk", "punk", "punk rock", "rock", "indie rock",
            ],
            "listenbrainz@track": ["punk", "hardcore punk", "indie rock", "rock"],
            "discogs@album": ["Rock", "Punk", "Hardcore"],
        },
        vocab=vocab,
    )

    genres = result["genres"]
    assert "Hardcore Punk" in genres, genres
    assert "Hardcore" not in genres, genres


def test_dominant_evidence_family_prefers_the_specific_metal_genre():
    """Black Label Society — Order of the Black: the raw tag list says 'rock'
    more often, but the weighted specific candidate is Heavy Metal."""
    family = dominant_evidence_family(
        {
            "musicbrainz@track": ["heavy metal", "hard rock"],
            "listenbrainz@track": [
                "heavy metal", "metal", "rock", "metalcore", "southern rock",
            ],
            "discogs@album": ["Rock", "Southern Rock", "Heavy Metal"],
        },
        vocab=get_vocabulary(),
    )

    assert family == "metal"


def test_album_majority_family_keeps_heavy_metal_on_a_metal_album():
    vocab = get_vocabulary()

    result = select_album_or_track_genres(
        {
            "musicbrainz": ["heavy metal", "hard rock"],
            "listenbrainz": [
                "heavy metal", "metal", "rock", "metalcore", "southern rock",
            ],
            "discogs": ["Rock", "Southern Rock", "Heavy Metal"],
        },
        vocab=vocab,
        album_family_majority={"metal": 1.0},
    )

    genres = result["genres"]
    assert "Heavy Metal" in genres, genres
    assert "Hard Rock" not in genres, genres


def test_album_majority_guard_survives_redundant_ancestor_removal():
    """After the redundant Punk root is dropped, the guard must not leave a
    punk-majority album tied with Heavy Metal."""
    vocab = get_vocabulary()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": [
                "punk", "punk rock", "hardcore punk", "heavy metal", "thrash metal",
            ],
            "discogs@track": ["Punk", "Hardcore Punk", "Heavy Metal"],
            "listenbrainz@track": ["punk", "hardcore punk", "heavy metal"],
        },
        vocab=vocab,
        album_family_majority={"punk": 0.9, "metal": 0.1},
    )

    entries = {
        (vocab.classify(display).canonical or ""): display
        for display in result["genres"]
    }
    families = {
        (vocab.genres[gid].family_of(vocab.genres) or vocab.genres[gid].family or "")
        for gid in entries
        if gid in vocab.genres
    }
    punk_count = sum(
        1 for gid in entries
        if gid in vocab.genres
        and (vocab.genres[gid].family_of(vocab.genres) or vocab.genres[gid].family)
        == "punk"
    )
    metal_count = sum(
        1 for gid in entries
        if gid in vocab.genres
        and (vocab.genres[gid].family_of(vocab.genres) or vocab.genres[gid].family)
        == "metal"
    )
    assert punk_count > metal_count, (result["genres"], families)
