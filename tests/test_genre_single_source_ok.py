"""``single_source_ok``: a narrow genre may survive the single-source gate when a
DIFFERENT source group corroborates its ANCESTRY.

WHY
---
Measured on report 26 (69,094 tracks), seven specificity-3 genres lost 71-100% of
their tracks to ``REASON_SINGLE_SOURCE``:

    Pagan Metal              0/74 kept      Progressive Death Metal   0/168
    Traditional Doom Metal   0/170          Epic Doom Metal           1/157
    Celtic Metal             1/93           Melodic Metalcore       147/695
    Viking Metal           748/1249

The evidence was real — it just came from MusicBrainz and ListenBrainz, which
share ONE source group, so a two-group gate cannot see two voices.

⭐ THE SAFEGUARD IS THE POINT. The exemption must not become "one lone tag is a
genre". It fires only when another source group independently supports the
genre's PARENT or ANCESTOR — MusicBrainz "Traditional Doom Metal" beside Discogs
"Doom Metal".

⚠️ TWO TRAPS THESE TESTS AVOID.
 1. ``select_album_or_track_genres`` has a LAST-RESORT RESCUE ("a gate that
    empties the set is worse than the bug it fixes") which keeps the most
    specific candidate whenever everything was dropped — so the end-to-end
    result resurrects the genre whether or not this exemption fires. These call
    the GATE itself, and one class exercises the whole pipeline to prove the
    exemption does not break it.
 2. ``BACKDROP`` PROVIDES A GENRE TWO GROUPS ALREADY AGREE ON, so ``kept`` is
    non-empty and the rescue stays out of the way. Written as a merge helper
    because a dict literal silently OVERWROTE it when a case also used Discogs.
"""

from __future__ import annotations

import dataclasses

import pytest

from services.enrichment import genre_selection as gs
from services.enrichment.genre_vocabulary import get_vocabulary

EXEMPT = [
    "pagan_metal",
    "progressive_death_metal",
    "traditional_doom_metal",
    "epic_doom_metal",
    "celtic_metal",
    "melodic_metalcore",
    "viking_metal",
    # ⭐ ADDED AFTER THE ALBUM-FIRST DRY RUN.
    #
    # Both are DIAGNOSES a provider can name directly, not umbrellas: a lone
    # "Kawaii Metal" / "Celtic" tag is the genre itself. The dry run showed both
    # dropped to a broader parent (Kawaii Metal -> Alternative Metal/Metalcore,
    # Celtic -> Folk) even though the specific value was the better answer.
    "kawaii_metal",
    "celtic",
    # ⭐ ADDED AFTER THE 2027-01-01 ALBUM-FIRST DRY RUN.
    #
    # industrial_metal / industrial_rock: the Industrial family flip. The
    # single-source gate dropped Industrial Metal (named by the metabrainz
    # group only) in favour of the broader Industrial (metabrainz + discogs),
    # and `industrial`'s family is electronic — Marilyn Manson ×3, Nine Inch
    # Nails, Deathstars, Stabbing Westward, Fear Factory all flipped family.
    # With the exemption the child survives on the parent's corroboration,
    # Industrial is dropped as declared-redundant, and the family stays metal.
    #
    # melodic_death_metal: retention fell 78.1% -> 70.4% (964 lost to
    # not-selected). technical_death_metal (61.2%) and melodic_hardcore (67.4%)
    # are the same single-group pattern in the retention table.
    "industrial_metal",
    "industrial_rock",
    "melodic_death_metal",
    "technical_death_metal",
    "melodic_hardcore",
]

#: Wikibase + AudioDB both say Alternative Rock, so the gate always keeps
#: something and its rescue never fires. Distinct groups from ``discogs``, which
#: the cases below use for the ancestry support.
BACKDROP = {"wikidata@album": ["Alternative Rock"], "audiodb@album": ["Alternative Rock"]}


@pytest.fixture(scope="module")
def vocab():
    return get_vocabulary()


def settings():
    return gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "source_weights": {**gs.DEFAULT_SOURCE_WEIGHTS, "lastfm": 0.0},
        }
    )


def evidence(*maps: dict) -> dict:
    """Merge source maps, CONCATENATING the genre list per source."""
    out: dict[str, list[str]] = {}
    for block in maps:
        for source, values in block.items():
            out.setdefault(source, []).extend(values)
    return out


def gated(source_map, *, use=None):
    """Genre ids the single-source gate KEEPS for this evidence."""
    use = use or get_vocabulary()
    candidates, _ = gs.collect_candidates(source_map, vocab=use, settings=settings())
    gs.score_candidates(candidates, settings=settings())
    kept = gs.require_source_corroboration(candidates, settings=settings(), vocab=use)
    return {c.genre_id for c in kept}


class TestTheVocabulary:
    def test_exactly_the_measured_genres_are_exempt(self, vocab):
        flagged = {gid for gid, e in vocab.genres.items() if e.single_source_ok}
        assert flagged == set(EXEMPT), (
            "the exemption is a measured list, not a category — a genre added "
            "here must have before/after numbers behind it"
        )

    def test_every_exempt_genre_is_a_specific_subgenre(self, vocab):
        """A broad (specificity 0) genre has no narrower parent to be
        corroborated through. ``celtic`` is specificity 2; the rest are 3."""
        for gid in EXEMPT:
            assert vocab.genres[gid].specificity >= 2, gid

    def test_the_flag_survives_loading(self, vocab):
        """The loader rebuilds entries; a field dropped there would be inert."""
        assert vocab.genres["viking_metal"].single_source_ok is True


class TestTheExemptionFires:
    def test_support_for_the_parent_from_another_group_is_enough(self):
        """Discogs says Doom Metal; MusicBrainz names the child."""
        assert "traditional_doom_metal" in gated(
            evidence(
                {"musicbrainz@track": ["Traditional Doom Metal"]},
                {"discogs@album": ["Doom Metal"]},
                BACKDROP,
            )
        )

    def test_support_for_a_grandparent_is_enough(self):
        assert "pagan_metal" in gated(
            evidence(
                {"musicbrainz@track": ["Pagan Metal"]},
                {"discogs@album": ["Folk Metal"]},
                BACKDROP,
            )
        )

    def test_support_for_the_hybrid_parent_is_enough(self):
        assert "progressive_death_metal" in gated(
            evidence(
                {"musicbrainz@track": ["Progressive Death Metal"]},
                {"wikidata@album": ["Progressive Metal"]},
                BACKDROP,
            )
        )

    def test_industrial_metal_survives_on_the_industrial_support(self):
        """The family flip: child (metabrainz only) beside parent (+discogs)."""
        assert "industrial_metal" in gated(
            evidence(
                {"musicbrainz@track": ["Industrial Metal"]},
                {"discogs@album": ["Industrial"]},
                BACKDROP,
            )
        )


class TestTheIndustrialFamilyFlipIsFixed:
    """Industrial Metal must win the metal/electronic family flip."""

    def test_industrial_metal_is_selected_instead_of_industrial(self):
        result = gs.select_album_or_track_genres(
            {
                "musicbrainz@track": ["Industrial Metal", "Industrial"],
                "listenbrainz@track": ["Industrial Metal", "Industrial"],
                "discogs@album": ["Industrial"],
            },
            vocab=get_vocabulary(),
            settings=settings(),
        )
        genres = [g.casefold() for g in result["genres"]]
        assert "industrial metal" in genres, result["genres"]
        assert "industrial" not in genres, result["genres"]


class TestTheSafeguard:
    def test_a_lone_tag_without_family_support_is_still_gated(self):
        """⭐ THE SAFEGUARD. Nothing here supports the genre's ancestry."""
        kept = gated(
            evidence({"musicbrainz@track": ["Traditional Doom Metal"]}, BACKDROP)
        )
        assert "traditional_doom_metal" not in kept

    def test_a_sibling_in_the_same_family_does_not_count(self):
        """⭐ 'Any metal tag' would be far too loose.

        Death Metal is in the same FAMILY as Traditional Doom Metal but is not an
        ancestor, so it says nothing about whether that genre is right.
        """
        assert "traditional_doom_metal" not in gated(
            evidence(
                {"musicbrainz@track": ["Traditional Doom Metal"]},
                {"discogs@album": ["Death Metal"]},
                BACKDROP,
            )
        )

    def test_support_must_come_from_A_DIFFERENT_source_group(self):
        """MusicBrainz and ListenBrainz are ONE group; they cannot corroborate."""
        assert "traditional_doom_metal" not in gated(
            evidence(
                {"musicbrainz@track": ["Traditional Doom Metal"]},
                {"musicbrainz@album": ["Doom Metal"], "listenbrainz@album": ["Doom Metal"]},
                BACKDROP,
            )
        )

    def test_artist_only_evidence_never_qualifies(self):
        """An artist tag describes the act, so it must not spread to every track."""
        assert "pagan_metal" not in gated(
            evidence(
                {"musicbrainz@artist": ["Pagan Metal"]},
                {"discogs@album": ["Folk Metal"]},
                BACKDROP,
            )
        )

    def test_a_non_exempt_genre_is_unaffected(self):
        """The change is a measured list, not a general loosening of the gate."""
        assert "gothic_doom_metal" not in gated(
            evidence(
                {"musicbrainz@track": ["Gothic Doom Metal"]},
                {"discogs@album": ["Doom Metal"]},
                BACKDROP,
            )
        )


class TestTheFlagIsTheCause:
    @pytest.mark.parametrize(
        "support, parent, genre",
        [
            ({"musicbrainz@track": ["Traditional Doom Metal"]}, {"discogs@album": ["Doom Metal"]}, "traditional_doom_metal"),
            ({"musicbrainz@track": ["Celtic Metal"]}, {"discogs@album": ["Folk Metal"]}, "celtic_metal"),
            ({"musicbrainz@track": ["Melodic Metalcore"]}, {"discogs@album": ["Metalcore"]}, "melodic_metalcore"),
            ({"musicbrainz@track": ["Viking Metal"]}, {"discogs@album": ["Folk Metal"]}, "viking_metal"),
        ],
    )
    def test_clearing_it_restores_the_old_behaviour(self, vocab, support, parent, genre):
        """Proves the measured gains come from this flag and nothing else."""
        cleared = dataclasses.replace(
            vocab,
            genres={
                gid: dataclasses.replace(e, single_source_ok=False)
                for gid, e in vocab.genres.items()
            },
        )
        source_map = evidence(support, parent, BACKDROP)
        assert genre not in gated(source_map, use=cleared), (
            "without the flag the gate must drop it, as it did before"
        )
        assert genre in gated(source_map), "with the flag it is kept"


class TestTheAddedGenres:
    """The two genres added after the album-first dry run."""

    def test_celtic_is_kept_when_the_folk_parent_is_corroborated(self):
        assert "celtic" in gated(
            evidence(
                {"musicbrainz@track": ["Celtic"]},
                {"discogs@album": ["Folk"]},
                BACKDROP,
            )
        )

    def test_celtic_alone_is_still_gated(self):
        assert "celtic" not in gated(
            evidence({"musicbrainz@track": ["Celtic"]}, BACKDROP)
        )

    def test_kawaii_metal_is_kept_when_the_metal_family_is_corroborated(self):
        assert "kawaii_metal" in gated(
            evidence(
                {"musicbrainz@track": ["Kawaii Metal"]},
                {"discogs@album": ["Metal"]},
                BACKDROP,
            )
        )

    def test_kawaii_metal_alone_is_still_gated(self):
        assert "kawaii_metal" not in gated(
            evidence({"musicbrainz@track": ["Kawaii Metal"]}, BACKDROP)
        )

    def test_celtic_metal_composes_from_a_rescued_celtic(self):
        result = gs.select_album_or_track_genres(
            evidence(
                {"musicbrainz@track": ["Folk Metal", "Celtic"]},
                {"discogs@album": ["Folk Metal", "Folk"]},
                BACKDROP,
            ),
            settings=settings(),
            vocab=get_vocabulary(),
        )
        assert "Celtic Metal" in result["genres"], result["genres"]


class TestTheWholePipelineStillWorks:
    def test_the_exemption_never_blanks_or_overfills_a_track(self):
        result = gs.select_album_or_track_genres(
            evidence(
                {"musicbrainz@track": ["Viking Metal"]},
                {"listenbrainz@track": ["Viking Metal"]},
                {"discogs@album": ["Folk Metal"]},
            ),
            settings=settings(),
            vocab=get_vocabulary(),
        )
        assert result["genres"], "the exemption must never blank a track"
        assert len(result["genres"]) <= 3

    def test_a_normal_album_is_unaffected(self):
        """A rock record with corroborated evidence keeps behaving as before."""
        result = gs.select_album_or_track_genres(
            evidence(
                {"musicbrainz@album": ["Alternative Rock", "Indie Rock"]},
                {"discogs@album": ["Indie Rock"]},
                {"wikidata@album": ["Alternative Rock"]},
            ),
            settings=settings(),
            vocab=get_vocabulary(),
        )
        assert "Indie Rock" in result["genres"]
