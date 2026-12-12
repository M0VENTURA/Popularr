"""The specific-vs-parent audit behind the album-first dry run.

The dry run can say "Traditional Doom Metal was composed away", but not why.
These helpers answer the two operational questions:

  * was the specific named by FEWER sources than the parent that won?
  * which source supplied each side (Discogs' broad roots, typically)?
"""

from __future__ import annotations

from services.enrichment import genre_audit
from services.enrichment.genre_vocabulary import get_vocabulary


def _vocab():
    return get_vocabulary()


def test_a_lower_voted_specific_lost_to_a_corroborated_parent():
    vocab = _vocab()

    rows = genre_audit.specific_loss_rows(
        {
            "musicbrainz": ["Doom Metal"],
            "lastfm": ["Doom Metal"],
            "discogs": ["Traditional Doom Metal"],
        },
        {"doom_metal"},
        vocab,
    )

    assert len(rows) == 1
    row = rows[0]
    assert row["child"] == "traditional_doom_metal"
    assert row["parent"] == "doom_metal"
    assert row["child_sources"] == ["discogs"]
    assert row["parent_sources"] == ["lastfm", "musicbrainz"]
    assert row["child_source_count"] == 1
    assert row["parent_source_count"] == 2
    assert row["lower_voted"] is True
    assert row["equal_voted"] is False


def test_equal_votes_are_reported_as_equal_not_lower():
    vocab = _vocab()

    rows = genre_audit.specific_loss_rows(
        {"musicbrainz": ["Doom Metal"], "discogs": ["Traditional Doom Metal"]},
        {"doom_metal"},
        vocab,
    )

    assert rows[0]["lower_voted"] is False
    assert rows[0]["equal_voted"] is True


def test_a_selected_specific_is_not_a_loss():
    vocab = _vocab()

    rows = genre_audit.specific_loss_rows(
        {
            "musicbrainz": ["Doom Metal"],
            "discogs": ["Traditional Doom Metal"],
        },
        {"traditional_doom_metal"},
        vocab,
    )

    assert rows == []


def test_a_child_with_no_selected_ancestor_is_not_a_loss():
    vocab = _vocab()

    rows = genre_audit.specific_loss_rows(
        {"discogs": ["Traditional Doom Metal"]},
        {"black_metal"},
        vocab,
    )

    assert rows == []


def test_specificity_one_genres_are_not_audited():
    """Heavy Metal beside Thrash Metal is an umbrella decision, not a lost
    specific — the audit only reports ``specificity >= 2``."""
    vocab = _vocab()

    rows = genre_audit.specific_loss_rows(
        {"discogs": ["Heavy Metal"], "musicbrainz": ["Metal"]},
        {"metal"},
        vocab,
    )

    assert rows == []


def test_root_pressure_distinguishes_redundant_from_sole_representative():
    vocab = _vocab()

    redundant = genre_audit.root_pressure_rows(
        {"discogs": ["Rock"]}, {"hard_rock"}, vocab
    )
    assert len(redundant) == 1
    assert redundant[0]["source"] == "discogs"
    assert redundant[0]["root"] == "rock"
    assert redundant[0]["same_family_specific_selected"] is True

    absent = genre_audit.root_pressure_rows(
        {"discogs": ["Rock"]}, {"death_metal"}, vocab
    )
    assert absent[0]["same_family_specific_selected"] is False
    assert absent[0]["family_selected"] is False
