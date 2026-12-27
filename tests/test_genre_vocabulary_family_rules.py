"""Vocabulary and family-rule invariants found during the genre-matching audit.

Covers:
* ``horror punk`` was aliased to the ROCK-family ``horror_rock`` with no Horror
  Punk genre at all.
* ``latin_pop`` declared ``family: "latin"`` although singles/salsa/reggaeton and
  the root list resolve Latin to the ``world`` family ("latin" is not a root).
* ``coldwave`` and ``post_punk_revival`` are ancestry/scene relationships, not
  hybrid recipes and must not be auto-composed like ``phonk``/``gypsy_punk``.
"""

from __future__ import annotations

import pytest

from services.enrichment.genre_selection import (
    Candidate,
    compose_component_genres,
    select_album_or_track_genres,
)
from services.enrichment.genre_vocabulary import (
    clear_vocabulary_cache,
    get_vocabulary,
)


@pytest.fixture()
def vocab():
    clear_vocabulary_cache()
    return get_vocabulary()


def _candidate(vocab, genre_id: str, score: float = 1.2) -> Candidate:
    entry = vocab.genres[genre_id]
    return Candidate(
        genre_id=genre_id,
        display=entry.display,
        family=entry.family or entry.family_of(vocab.genres),
        specificity=entry.specificity,
        score=score,
        confidence=min(1.0, score),
        sources={"musicbrainz"},
        entities={"track"},
    )


def test_every_non_marker_genre_family_resolves_to_a_root(vocab):
    roots = {
        gid for gid, entry in vocab.genres.items() if entry.specificity == 0
    }
    bad = {
        gid: entry.family
        for gid, entry in vocab.genres.items()
        if entry.family
        and gid not in roots
        and not entry.scope.is_marker
        and entry.family not in roots
    }
    assert bad == {}, (
        "these genres declare a family that is not a main-genre root: "
        f"{bad}"
    )


def test_horror_punk_is_a_punk_family_genre(vocab):
    punk = vocab.classify("horror punk")
    assert punk.canonical == "horror_punk"
    assert punk.family == "punk"

    rock = vocab.classify("horror rock")
    assert rock.canonical == "horror_rock"
    assert rock.family == "rock"


def test_punk_album_with_horror_punk_selects_horror_punk_not_horror_rock(vocab):
    result = select_album_or_track_genres(
        {
            "musicbrainz@track": ["punk", "hardcore punk", "horror punk"],
            "listenbrainz@track": ["punk", "hardcore punk", "horror punk"],
            # Independent group corroboration for Horror Punk; MusicBrainz +
            # ListenBrainz alone are one MetaBrainz group.
            "wikidata@album": ["Horror Punk"],
            "discogs@album": ["Rock", "Punk", "Hardcore"],
        },
        vocab=vocab,
    )

    genres = result["genres"]
    assert "Horror Punk" in genres, genres
    assert "Horror Rock" not in genres, genres


def test_latin_pop_resolves_to_a_main_genre_root(vocab):
    from services.playlists.main_genres import classify_main_genre

    classification = vocab.classify("Latin Pop")
    assert classification.canonical == "latin_pop"
    assert classification.family == "world"

    main = classify_main_genre(["Latin Pop"])
    assert main is not None
    assert main["id"] == "world"


def test_coldwave_is_not_composed_from_ancestry_parents(vocab):
    candidates = [
        _candidate(vocab, "post_punk"),
        _candidate(vocab, "darkwave"),
    ]

    compose_component_genres(candidates, vocab=vocab)

    assert "coldwave" not in {c.genre_id for c in candidates}


def test_post_punk_revival_is_not_composed_from_ancestry_parents(vocab):
    candidates = [
        _candidate(vocab, "post_punk"),
        _candidate(vocab, "indie_rock"),
    ]

    compose_component_genres(candidates, vocab=vocab)

    assert "post_punk_revival" not in {c.genre_id for c in candidates}
