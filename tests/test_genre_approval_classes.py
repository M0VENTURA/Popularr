"""Approval classes for proposed genre changes."""

from __future__ import annotations

from services.enrichment.genre_approval import (
    AUTO_APPLY,
    AUTO_REJECT,
    HIGH_CONFIDENCE,
    REVIEW_REQUIRED,
    classify_genre_change,
)


def _cls(before, after):
    return classify_genre_change(before, after)["class"]


class TestAutoReject:
    def test_generic_alternative_is_never_applied(self):
        assert _cls("Rock", "Alternative") == AUTO_REJECT

    def test_a_mood_in_a_genre_slot_is_rejected(self):
        result = classify_genre_change("Rock", "Aggressive")
        assert result["class"] == AUTO_REJECT
        assert "mood_in_genre_slot" in result["reasons"]

    def test_a_stale_multi_value_blend_is_rejected(self):
        stale = ", ".join(
            ["Rock", "Pop", "Jazz", "Blues", "Soul", "Funk", "Country",
             "Folk", "Reggae", "Metal"]
        )
        assert _cls("Rock", stale) == AUTO_REJECT


class TestReviewRequired:
    def test_a_dominant_family_change_is_flagged(self):
        result = classify_genre_change("Rock", "Reggae")
        assert result["class"] == REVIEW_REQUIRED
        assert "dominant_family_change" in result["reasons"]

    def test_removing_every_core_genre_is_flagged(self):
        result = classify_genre_change("Rock, Pop", "")
        # An empty proposal is normally skipped by the caller, but the classifier
        # still names the shape.
        assert result["class"] == REVIEW_REQUIRED
        assert "removes_all_core_genres" in result["reasons"]

    def test_a_same_family_specific_genre_lost_to_its_ancestor_is_held(self):
        # Dry run: 1,573 child->parent demotions sat in auto_apply
        # (Indie Rock -> Alternative Rock, Pop Rock -> Rock, ...).
        result = classify_genre_change("Indie Rock", "Alternative Rock")
        assert result["class"] == REVIEW_REQUIRED
        assert "specificity_demotion" in result["reasons"]

    def test_dropping_a_specific_genre_for_a_broader_parent_is_held(self):
        result = classify_genre_change("Pop Rock", "Rock")
        assert result["class"] == REVIEW_REQUIRED
        assert "specificity_demotion" in result["reasons"]

    def test_specificity_one_or_root_demotions_are_not_flagged(self):
        # Heavy Metal (spec 1) -> Metal (spec 0) is a normal umbrella move.
        result = classify_genre_change("Heavy Metal", "Metal")
        assert result["class"] == AUTO_APPLY


class TestSafeChanges:
    def test_a_same_family_refinement_is_high_confidence(self):
        assert _cls("Rock", "Hard Rock, Indie Rock") == HIGH_CONFIDENCE

    def test_a_minimal_same_family_change_is_auto_applied(self):
        assert _cls("Rock", "Hard Rock") == AUTO_APPLY

    def test_markers_do_not_count_as_core(self):
        # Same core family; the added marker must not turn it into a rejection or
        # a review case.
        assert _cls("Rock", "Rock, Live") in (AUTO_APPLY, HIGH_CONFIDENCE)

    def test_seasonal_markers_do_not_count_as_core(self):
        """Holiday/Christmas are occasion markers, not a dominant family."""
        assert _cls("Holiday", "Rock") != REVIEW_REQUIRED
        assert _cls("Christmas", "Rock") != REVIEW_REQUIRED
