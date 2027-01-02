"""RULE 2 — album-level metal/rock arbitration needs a TRACK majority.

WHY
---
``apply_metal_over_rock_policy`` decides a per-track question on one track's
evidence. When the same decision is applied to an ALBUM (one resolved set for
every track), a single strong tag on one track can swing the whole record: the
reported Bad Religion / Misfits ``punk -> metal`` misfires are the visible end of
that. The album-level call therefore passes ``album_family_majority`` — the share
of the album's TRACKS whose own evidence favours each family — and a family may
only strip its rival when a MAJORITY favours it.

⚠️ OPT-IN. Every existing caller passes nothing, so today's behaviour is
unchanged. That is pinned below as the control.
"""

from __future__ import annotations

import pytest

from services.enrichment import genre_selection as gs

#: Metal wins the evidence share. Each family has TWO source groups, or the
#: single-source gate removes the rock side before arbitration can run.
METAL_WINS = {
    "musicbrainz@track": ["thrash metal", "hard rock"],
    "listenbrainz@track": ["thrash metal"],
    "discogs@track": ["Thrash Metal", "Hard Rock"],
}

#: Rock wins the share, with the metal side still corroborated by two groups.
ROCK_WINS = {
    "musicbrainz@track": ["hard rock", "classic rock", "heavy metal"],
    "listenbrainz@track": ["hard rock", "classic rock"],
    "discogs@track": ["Hard Rock", "Heavy Metal"],
}


#: The family-outlier filter runs BEFORE the collection policy and would remove
#: the weaker side before the gate could be tested, so it is disabled here. The
#: gate is the only thing under test.
TEST_SETTINGS = gs.SelectionSettings(
    **{**gs.SelectionSettings().__dict__, "family_consensus_min_share": 0.0}
)


def select(source_map, majority=None):
    return gs.select_album_or_track_genres(
        source_map, settings=TEST_SETTINGS, album_family_majority=majority
    )["genres"]


def folded(genres):
    return [g.casefold() for g in genres]


class TestWithoutTheGateBehaviourIsUnchanged:
    """The control: no ``album_family_majority`` means the per-track rule."""

    def test_metal_strips_rock_when_metal_wins_the_evidence(self):
        result = folded(select(METAL_WINS))
        assert "thrash metal" in result
        assert "hard rock" not in result, (
            "without the gate, metal must still replace rock: " + str(result)
        )

    def test_passing_none_is_the_same_as_omitting(self):
        assert select(METAL_WINS, None) == select(METAL_WINS)


class TestTheAlbumMajorityGate:
    def test_a_metal_album_majority_allows_metal_to_strip_rock(self):
        result = folded(select(METAL_WINS, {"metal": 0.8, "rock": 0.2}))
        assert "hard rock" not in result, result
        assert "thrash metal" in result

    def test_a_metal_minority_keeps_rock(self):
        """THE RULE: one strong tag must not swing an album the tracks don't back."""
        result = folded(select(METAL_WINS, {"metal": 0.2, "rock": 0.8}))
        assert "hard rock" in result, (
            "the album's tracks did not majority-favour metal, so rock must "
            "survive: " + str(result)
        )

    def test_exactly_half_is_not_a_majority(self):
        result = folded(select(METAL_WINS, {"metal": 0.5, "rock": 0.5}))
        assert "hard rock" in result, result

    def test_a_missing_family_counts_as_no_majority(self):
        result = folded(select(METAL_WINS, {"rock": 0.9}))
        assert "hard rock" in result, result

    def test_the_rock_side_is_gated_symmetrically(self):
        """Rock may only strip metal when the album's tracks favour rock."""
        allowed = folded(select(ROCK_WINS, {"rock": 0.8, "metal": 0.2}))
        assert "heavy metal" not in allowed, allowed

        declined = folded(select(ROCK_WINS, {"rock": 0.2, "metal": 0.8}))
        assert "heavy metal" in declined, (
            "the album's tracks favoured metal, so rock must not delete it: "
            + str(declined)
        )

    def test_a_malformed_share_declines_safely(self):
        """A bad value must not crash, and must not be read as a majority."""
        result = folded(select(METAL_WINS, {"metal": "nonsense"}))
        assert "hard rock" in result, result


class TestTheGeneralSafeguard:
    """The gate is not metal/rock-only — no minority family may dominate.

    The confirmed Bad Religion / Misfits case is a PUNK album pushed to a metal
    reading by one provider's "Hardcore" (Discogs style on a Rock release, which
    canonicalises to the METAL genre ``hardcore``). Punk is neither side of the
    metal/rock arbitration, so the metal/rock gate could never have caught it.
    """

    PUNK_ALBUM = {
        "musicbrainz@track": ["punk", "punk rock", "hardcore punk", "heavy metal",
                              "thrash metal"],
        "discogs@track": ["Punk", "Hardcore Punk", "Heavy Metal"],
        "listenbrainz@track": ["punk", "hardcore punk", "heavy metal"],
    }

    @staticmethod
    def _family_counts(genres):
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
        counts: dict[str, int] = {}
        for display in genres:
            entry = vocab.genres.get(vocab.classify(display).canonical or "")
            if entry is None:
                continue
            family = entry.family_of(vocab.genres) or entry.family or ""
            counts[family] = counts.get(family, 0) + 1
        return counts

    def test_one_tracks_metal_evidence_does_not_make_a_punk_album_metal(self):
        result = select(self.PUNK_ALBUM, {"punk": 0.9, "metal": 0.1})
        counts = self._family_counts(result)
        assert counts.get("punk", 0) > counts.get("metal", 0), (
            "a punk-majority album was left dominated by metal: "
            f"{result} / {counts}"
        )

    def test_the_mirror_case_is_symmetric(self):
        result = select(self.PUNK_ALBUM, {"metal": 0.9, "punk": 0.1})
        counts = self._family_counts(result)
        assert counts.get("metal", 0) > counts.get("punk", 0), (result, counts)

    def test_no_majority_family_leaves_the_selection_alone(self):
        assert select(self.PUNK_ALBUM, {"punk": 0.4, "metal": 0.1}) == \
            select(self.PUNK_ALBUM)

    def test_no_map_leaves_the_selection_alone(self):
        assert select(self.PUNK_ALBUM, None) == select(self.PUNK_ALBUM)

    #: The dry run's real provider weights (``TEST_SETTINGS`` deliberately
    #: leaves ``source_weights`` empty, which is not a realistic album export).
    REAL_WEIGHTS = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "source_weights": dict(gs.DEFAULT_SOURCE_WEIGHTS),
        }
    )

    def test_a_single_providers_multi_family_list_is_not_stripped(self):
        """Paul Kelly — *Rivers and Rain* / *Drinking*: a mix of blues and rock.

        The only evidence is one Discogs release list naming Rock, Blues, Folk
        and World together. "Rock" leads only on tag-position decay, and the
        co-equal single-source siblings must not be stripped to leave a bare
        root.
        """
        result = gs.select_album_or_track_genres(
            {"discogs@album": ["Rock", "Blues", "Folk", "World"]},
            settings=self.REAL_WEIGHTS,
            album_family_majority={"rock": 1.0},
        )["genres"]
        folded = [g.casefold() for g in result]
        assert "rock" in folded, result
        assert "blues" in folded, result

    def test_a_cross_family_hybrid_does_not_shield_the_minority_family(self):
        """Bloodhound Gang — *Use Your Fingers* (not Metal).

        Hip-Hop + Funk Metal compose ``Rap Metal``, but no provider NAMED the
        hybrid: its inherited sources are not independent corroboration, so on
        a rock-majority album the synthesised metal must lose to the album's
        own family.
        """
        bloodhound = {
            "musicbrainz@track": [
                "Alternative Rock", "Alternative Hip-Hop", "Rock", "Funk Metal",
                "Heavy Metal", "Hip-Hop",
            ],
            "listenbrainz@track": [
                "Alternative Rock", "Rock", "Funk Metal", "Heavy Metal", "Hip-Hop",
            ],
            "discogs@album": ["Hip-Hop", "Rock", "Alternative Rock", "Funk Metal"],
        }
        result = gs.select_album_or_track_genres(
            bloodhound,
            settings=self.REAL_WEIGHTS,
            album_family_majority={"rock": 1.0},
        )["genres"]
        folded = [g.casefold() for g in result]
        assert "rap metal" not in folded, result
        assert "funk metal" not in folded, result
        assert "alternative rock" in folded, result

    """The documented entry point must not silently drop the parameter."""

    def test_run_genre_pipeline_passes_it_through(self):
        from services.enrichment.genre_pipeline import run_genre_pipeline

        result = run_genre_pipeline(
            METAL_WINS,
            settings=TEST_SETTINGS,
            album_family_majority={"metal": 0.2, "rock": 0.8},
        )
        assert "Hard Rock" in result["genres"], result["genres"]
