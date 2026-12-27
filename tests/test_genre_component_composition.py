"""A declared hybrid must be derived from its components when no source names it.

The dry run exposed the gap: Gojira/Opeth composed to ``death_metal +
progressive_metal`` and Cruachan to ``folk_metal + celtic`` because
``progressive_death_metal`` / ``celtic_metal`` are never named by a provider,
and the specific-evidence rescue only works on a genre that already HAS direct
evidence. The vocabulary declares the parents, so the engine now synthesizes
the child from them.
"""

from __future__ import annotations

from services.enrichment.genre_selection import (
    Candidate,
    compose_component_genres,
    select_album_or_track_genres,
)
from services.enrichment.genre_vocabulary import get_vocabulary


def _vocab():
    return get_vocabulary()


def _candidate(vocab, genre_id: str, *, score: float = 1.0,
               sources=("musicbrainz",), entities=("track",)) -> Candidate:
    entry = vocab.genres[genre_id]
    return Candidate(
        genre_id=genre_id,
        display=entry.display,
        family=entry.family or entry.family_of(vocab.genres),
        specificity=entry.specificity,
        score=score,
        confidence=min(1.0, score),
        sources=set(sources),
        entities=set(entities),
    )


def test_a_multi_parent_hybrid_is_composed_from_both_components():
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "death_metal", score=1.4, sources=("musicbrainz",)),
        _candidate(vocab, "progressive_metal", score=1.1, sources=("discogs",)),
    ]

    compose_component_genres(candidates, vocab=vocab)

    composed = {c.genre_id: c for c in candidates}.get("progressive_death_metal")
    assert composed is not None
    assert composed.score == 1.1, "a composition is only as strong as its weakest part"
    assert composed.sources == {"musicbrainz", "discogs"}
    assert composed.entities == {"track"}


def test_a_missing_component_does_not_compose():
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "death_metal", score=1.4),
        _candidate(vocab, "progressive_metal", score=1.1),
    ]
    candidates = [c for c in candidates if c.genre_id != "progressive_metal"]

    compose_component_genres(candidates, vocab=vocab)

    assert "progressive_death_metal" not in {c.genre_id for c in candidates}


def test_spec_two_umbrellas_are_not_invented_by_default():
    """Rock + Pop must NOT become Pop Rock on its own — the dry run's spec-2
    umbrellas are noisy, so only specificity >= 3 composes by default."""
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "rock", score=2.0),
        _candidate(vocab, "pop", score=1.5),
    ]

    compose_component_genres(candidates, vocab=vocab)

    assert "pop_rock" not in {c.genre_id for c in candidates}


def test_a_composed_genre_is_not_a_component_recipe_for_its_children():
    """Punk + Folk composes Folk Punk, but must NOT then invent Gypsy Punk.

    ``gypsy_punk`` lists ``punk`` and ``folk_punk`` as ancestry, not as
    components. Chaining the composer turned every Folk Punk track (Against Me!,
    etc.) into Gypsy Punk.
    """
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "punk", score=1.2),
        _candidate(vocab, "folk", score=1.2),
    ]

    compose_component_genres(candidates, vocab=vocab)

    ids = {c.genre_id for c in candidates}
    assert "folk_punk" in ids
    assert "gypsy_punk" not in ids


def test_hierarchy_parents_do_not_compose_phonk():
    """Hip-Hop + Electronic are ancestry for Phonk, not its components."""
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "hip_hop", score=1.2),
        _candidate(vocab, "electronic", score=1.2),
    ]

    compose_component_genres(candidates, vocab=vocab)

    assert "phonk" not in {c.genre_id for c in candidates}


def test_hierarchy_parents_do_not_compose_post_grunge():
    """Grunge + Alternative Rock must not manufacture Post-Grunge."""
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "grunge", score=1.2),
        _candidate(vocab, "alternative_rock", score=1.2),
    ]

    compose_component_genres(candidates, vocab=vocab)

    assert "post_grunge" not in {c.genre_id for c in candidates}


def test_selection_returns_progressive_death_metal_instead_of_the_components():
    vocab = _vocab()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": ["Death Metal", "Progressive Metal"],
            "discogs@album": ["Death Metal", "Progressive Metal"],
        },
        vocab=vocab,
    )

    genres = result["genres"]
    assert "Progressive Death Metal" in genres
    assert "Death Metal" not in genres
    assert "Progressive Metal" not in genres


def test_selection_leaves_a_single_component_alone():
    vocab = _vocab()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": ["Death Metal"],
            "discogs@album": ["Death Metal"],
        },
        vocab=vocab,
    )

    genres = result["genres"]
    assert "Death Metal" in genres
    assert "Progressive Death Metal" not in genres


def test_a_weak_component_still_composes_into_the_hybrid():
    """The composed score is the WEAKEST parent's, so it used to lose the
    relative floor to its own strong parent and fall back to the components.

    Here Death Metal is corroborated at track/album level (strong) while
    Progressive Metal comes only from artist-level tags (weak but corroborated
    by two groups). Both survive the gates, so the hybrid must too — it is a
    refinement of evidence the selection already accepted.
    """
    vocab = _vocab()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": ["Death Metal"],
            "discogs@album": ["Death Metal"],
            # Two truly independent groups (MusicBrainz + ListenBrainz are one
            # MetaBrainz group and cannot corroborate each other).
            "musicbrainz@artist": ["Progressive Metal"],
            "discogs@artist": ["Progressive Metal"],
        },
        vocab=vocab,
    )

    assert "Progressive Death Metal" in result["genres"], result["genres"]


def test_a_composed_component_is_not_reported_as_a_loss():
    """CONTROL for the audit: progressive_metal -> progressive_death_metal is a
    refinement, not a specific genre outvoted by a broader parent."""
    from services.enrichment.genre_audit import specific_loss_rows

    vocab = _vocab()
    rows = specific_loss_rows(
        {"musicbrainz": ["Progressive Metal"]},
        {"progressive_death_metal"},
        vocab,
    )

    assert rows == []


def test_a_parent_with_no_source_is_marked_not_named():
    """The report must not say a synthesized parent 'outvoted' the child."""
    from services.enrichment.genre_audit import specific_loss_rows

    vocab = _vocab()
    rows = specific_loss_rows(
        {"musicbrainz": ["Pop Rock"]},
        {"rock"},
        vocab,
    )

    assert len(rows) == 1
    assert rows[0]["parent"] == "rock"
    assert rows[0]["parent_named"] is False


def test_dry_run_uses_real_entity_levels_for_evidence():
    from tools import album_first_dry_run as dry

    own = dry.selector_map({
        "musicbrainz": ["Rock"],
        "listenbrainz": ["Rock"],
        "discogs": ["Rock"],
        "audiodb": ["Rock"],
        "wikidata": ["Rock"],
    })
    assert set(own) == {
        "musicbrainz@track", "listenbrainz@track",
        "discogs@album", "audiodb@artist", "wikidata@artist",
    }
    pooled = dry.selector_map(
        {"musicbrainz": ["Rock"], "discogs": ["Rock"], "audiodb": ["Rock"]},
        pooled=True,
    )
    assert set(pooled) == {"musicbrainz@album", "discogs@album", "audiodb@artist"}


def test_dry_run_reports_per_track_and_album_bound_consistency(tmp_path, capsys):
    import csv

    from tools import album_first_dry_run as dry

    path = tmp_path / "probe.csv"
    header = [
        "id", "artist", "album_artist", "album", "title", "is_live",
        "genres", "musicbrainz_genres", "listenbrainz_genres", "lastfm_tags",
        "discogs_genres", "wikidata_genres", "audiodb_genres", "manual_genres",
    ]
    rows = [
        ["t1", "Probe", "Probe", "Album One", "Song A", "0",
         "Rock", '["Rock"]', '["Rock"]', "", '["Rock"]', "", "", ""],
        ["t2", "Probe", "Probe", "Album One", "Song B", "0",
         "Pop", '["Pop"]', "", "", '["Pop"]', "", "", ""],
        ["t3", "Probe", "Probe", "Album One", "Song C", "0",
         "", "", "", "", "", "", "", ""],
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)

    dry.main(["--csv", str(path)])
    out = capsys.readouterr().out
    assert "per-track" in out
    assert "album-core structural bound" in out
    assert "current 50.0%" in out


def test_dry_run_parses_stored_comma_and_json_genres():
    from tools import album_first_dry_run as dry

    assert dry.split_cell("Hip-Hop, Alternative Rock, Big Beat") == [
        "Hip-Hop",
        "Alternative Rock",
        "Big Beat",
    ]
    assert dry.split_cell('["Rock", "Pop"]') == ["Rock", "Pop"]
    assert dry.split_cell(["Rock", "Pop"]) == ["Rock", "Pop"]


def test_a_named_parent_is_marked_named():
    """CONTROL: when the parent WAS named, its votes are a real comparison."""
    from services.enrichment.genre_audit import specific_loss_rows

    vocab = _vocab()
    rows = specific_loss_rows(
        {"musicbrainz": ["Pop Rock", "Rock"], "discogs": ["Rock"]},
        {"rock"},
        vocab,
    )

    assert len(rows) == 1
    assert rows[0]["parent_named"] is True
    assert rows[0]["parent_source_count"] == 2
