"""Three Discogs mapping fixes: Hardcore context, Pop Metal, "Folk, World, & Country".

Reported from the collection review:

1. Bare "Hardcore" became the METAL genre ``hardcore`` whenever no single source
   list carried a punk word next to it — Discogs "Rock; Hardcore" beside
   MusicBrainz "Hardcore Punk" stayed metallic (Comeback Kid, Afi, Toxpack).
2. "Pop Metal" (a MusicBrainz genre) resolved to Glam Metal via an alias —
   Battle Beast, Papa Roach, Poppy, Bring Me the Horizon all got it.
3. Discogs' "Folk, World, & Country" was split on its comma by the storage
   helper, leaving a "& Country" fragment in unmapped values.
"""

from __future__ import annotations

from db.repositories.popularity_repository import parse_genre_value
from services.enrichment import genre_selection as gs
from services.enrichment.genre_vocabulary import get_vocabulary

SETTINGS = gs.SelectionSettings(
    source_weights=gs.DEFAULT_SOURCE_WEIGHTS,
    entity_weights=gs.DEFAULT_ENTITY_WEIGHTS,
    keep_together=gs.DEFAULT_KEEP_TOGETHER,
    conditional_keep=gs.DEFAULT_CONDITIONAL_KEEP,
    mutually_exclusive=gs.DEFAULT_MUTUALLY_EXCLUSIVE,
)


def select(source_map: dict) -> list[str]:
    return gs.select_album_or_track_genres(
        dict(source_map), settings=SETTINGS, vocab=get_vocabulary()
    )["genres"]


class TestHardcoreContextIsCrossSource:
    def test_discogs_hardcore_beside_musicbrainz_hardcore_punk_is_punk(self) -> None:
        result = select({
            "discogs@album": ["Rock", "Hardcore"],
            "musicbrainz@track": ["Hardcore Punk", "Rock"],
        })
        assert "Hardcore Punk" in result, result
        assert "Hardcore" not in result, result

    def test_discogs_hardcore_beside_listenbrainz_punk_is_punk(self) -> None:
        result = select({
            "discogs@album": ["Rock", "Hardcore"],
            "listenbrainz@track": ["Punk"],
        })
        assert "Hardcore Punk" in result, result
        assert "Hardcore" not in result, result

    def test_a_metal_tag_anywhere_keeps_the_metallic_reading(self) -> None:
        """Hatebreed shape: Metalcore + Discogs Hardcore stays metallic."""
        result = select({
            "musicbrainz@track": ["Metalcore", "Heavy Metal"],
            "listenbrainz@track": ["Metalcore", "Heavy Metal"],
            "discogs_style@album": [
                {"name": "Metalcore", "genres": ["Rock"]},
                {"name": "Hardcore", "genres": ["Rock"]},
            ],
            "discogs_genre@album": ["Rock"],
        })
        assert "Metalcore" in result, result
        assert "Hardcore Punk" not in result, result

    def test_a_list_naming_both_forms_is_distinguishing_them(self) -> None:
        result = select({
            "musicbrainz@album": ["hardcore", "hardcore punk"],
            "listenbrainz@track": ["hardcore"],
        })
        assert "Hardcore" in result, result
        assert "Hardcore Punk" in result, result


class TestPopMetalIsNotGlamMetal:
    def test_pop_metal_is_not_a_genre_alias(self) -> None:
        vocab = get_vocabulary()
        classification = vocab.classify("Pop Metal")
        assert classification.canonical != "glam_metal"

    def test_glam_metal_keeps_its_real_aliases(self) -> None:
        assert get_vocabulary().classify("Hair Metal").canonical == "glam_metal"

    def test_papa_roach_shape_does_not_get_glam_metal(self) -> None:
        result = select({
            "musicbrainz@track": [
                "Alternative Metal", "Alternative Rock", "Hard Rock", "Heavy Metal",
                "Nu Metal", "Pop Metal", "Rock",
            ],
            "listenbrainz@track": ["Hard Rock", "Alternative Metal"],
            "discogs@album": ["Rock"],
        })
        assert "Glam Metal" not in result, result


class TestFolkWorldCountryStaysWhole:
    def test_the_compound_name_is_not_split(self) -> None:
        assert parse_genre_value("Folk, World, & Country") == ["Folk, World, & Country"]

    def test_it_survives_inside_a_list(self) -> None:
        assert parse_genre_value(["Rock", "Folk, World, & Country"]) == [
            "Rock", "Folk, World, & Country",
        ]
        assert parse_genre_value('["Folk, World, & Country", "Rock"]') == [
            "Folk, World, & Country", "Rock",
        ]

    def test_ordinary_comma_lists_still_split(self) -> None:
        assert parse_genre_value("Rock, Pop") == ["Rock", "Pop"]
        assert parse_genre_value("Hardcore, Punk") == ["Hardcore", "Punk"]
