"""The family-transition safeguard: a cross-family change needs two voices.

REVIEW RECOMMENDATION (V2 genre audit):

* same-family refinement — normal approval;
* cross-family change with direct, independent evidence from two providers —
  eligible to be automatic;
* cross-family change with one provider — review;
* cross-family change supported mainly by album inheritance — review.

"Independent" means what the selector already enforces: MusicBrainz and
ListenBrainz are ONE voice (``metabrainz``), Discogs is the second.
"""

from __future__ import annotations

from services.enrichment.genre_approval import (
    HIGH_CONFIDENCE,
    REVIEW_REQUIRED,
    classify_genre_change,
    family_corroboration,
)


class TestFamilyChangeClassification:
    def test_without_evidence_a_cross_family_change_stays_review(self):
        """Backwards compatible: no evidence -> the old unconditional hold."""
        result = classify_genre_change("Gothic Metal", "Pop Rock")
        assert result["class"] == REVIEW_REQUIRED
        assert "dominant_family_change" in result["reasons"]

    def test_one_provider_is_uncorroborated_and_held(self):
        result = classify_genre_change(
            "Gothic Metal", "Pop Rock",
            evidence={"after_groups": {"metabrainz"}},
        )
        assert result["class"] == REVIEW_REQUIRED
        assert "family_change_uncorroborated" in result["reasons"]

    def test_album_inheritance_is_held_even_with_two_groups(self):
        result = classify_genre_change(
            "Gothic Metal", "Pop Rock",
            evidence={
                "after_groups": {"metabrainz", "discogs"},
                "album_inherited": True,
            },
        )
        assert result["class"] == REVIEW_REQUIRED
        assert "family_change_album_inherited" in result["reasons"]

    def test_two_independent_groups_make_a_cross_family_change_automatic(self):
        result = classify_genre_change(
            "Gothic Metal", "Pop Rock",
            evidence={"after_groups": {"metabrainz", "discogs"}},
        )
        assert result["class"] == HIGH_CONFIDENCE
        assert "family_change_corroborated" in result["reasons"]

    def test_corroborated_family_change_is_still_held_when_a_specific_is_demoted(self):
        result = classify_genre_change(
            "Alternative Metal", "Alternative Rock",
            evidence={"after_groups": {"metabrainz", "discogs"}},
        )
        assert result["class"] == REVIEW_REQUIRED
        assert "specificity_demotion" in result["reasons"]

    def test_same_family_changes_ignore_the_evidence(self):
        result = classify_genre_change(
            "Rock", "Hard Rock",
            evidence={"after_groups": set(), "album_inherited": True},
        )
        assert result["class"] != REVIEW_REQUIRED


class TestFamilyCorroboration:
    def test_metabrainz_is_one_voice(self):
        provenance = {
            "musicbrainz@track": ["Pop Rock"],
            "listenbrainz@track": ["Pop Rock"],
        }
        assert family_corroboration("Pop Rock", provenance) == {"metabrainz"}

    def test_two_providers_are_two_voices(self):
        provenance = {
            "musicbrainz@track": ["Pop Rock"],
            "listenbrainz@track": ["Pop Rock"],
            "discogs_genre@album": ["Pop Rock"],
        }
        assert family_corroboration("Pop Rock", provenance) == {
            "metabrainz", "discogs",
        }

    def test_a_value_from_another_family_does_not_corroborate(self):
        provenance = {"discogs_genre@album": ["Heavy Metal"]}
        assert family_corroboration("Pop Rock", provenance) == set()

    def test_empty_provenance_is_empty(self):
        assert family_corroboration("Pop Rock", {}) == set()
        assert family_corroboration("Pop Rock", None) == set()
