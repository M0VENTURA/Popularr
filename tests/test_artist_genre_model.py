"""Artist-level genre identity: album-weighted, diverse, era-aware."""

from __future__ import annotations

from services.enrichment import artist_genre_model as model
from services.enrichment.genre_vocabulary import get_vocabulary


def _g(gid, *, coverage=1.0, sources=("metabrainz", "discogs")):
    return {"id": gid, "coverage": coverage, "sources": set(sources)}


def _album(name, kind, year, genres):
    return {"album": name, "kind": kind, "year": year, "genres": genres}


def _ids(result):
    return [g["id"] for g in result["genres"]]


class TestAlbumWeighting:
    def test_compilations_carry_no_identity_weight(self):
        albums = [
            _album(f"S{i}", "studio", 2000 + i, [_g("progressive_death_metal")])
            for i in range(3)
        ]
        albums.append(_album("Greatest Hits", "va_compilation", 2010, [_g("pop_rock")]))
        albums.append(_album("The Best Of", "artist_compilation", 2011, [_g("pop_rock")]))
        result = model.select_artist_genres(albums, vocab=get_vocabulary())
        assert "pop_rock" not in _ids(result)

    def test_album_kind_weights(self):
        assert model._album_weight("studio") > model._album_weight("ep")
        assert model._album_weight("ep") > model._album_weight("single")
        assert model._album_weight("single") > model._album_weight("live")
        assert model._album_weight("va_compilation") == 0.0
        assert model._album_weight("artist_compilation") == 0.0

    def test_a_long_album_does_not_outweigh_several_short_ones(self):
        """The album is the unit, not the track count."""
        albums = [
            _album("A", "studio", 2001, [_g("progressive_death_metal", coverage=1.0)]),
            _album("B", "studio", 2002, [_g("progressive_death_metal", coverage=1.0)]),
            # A 25-track album is still ONE album.
            _album("C", "studio", 2003, [_g("progressive_death_metal", coverage=1.0)]),
            _album("Big", "studio", 2004, [_g("pop_rock", coverage=0.2)]),
        ]
        result = model.select_artist_genres(albums, vocab=get_vocabulary())
        assert "progressive_death_metal" in _ids(result)


class TestSelection:
    def test_ancestors_of_a_selected_genre_are_dropped(self):
        albums = [
            _album("A", "studio", 2001, [_g("progressive_death_metal"), _g("metal")]),
            _album("B", "studio", 2002, [_g("progressive_death_metal"), _g("metal")]),
        ]
        result = model.select_artist_genres(albums, vocab=get_vocabulary())
        ids = _ids(result)
        assert "progressive_death_metal" in ids
        assert "metal" not in ids, f"the ancestor must not fill a slot: {ids}"

    def test_slots_stop_early_when_nothing_else_is_supported(self):
        albums = [
            _album("A", "studio", 2001, [_g("progressive_death_metal")]),
            _album("B", "studio", 2002, [_g("progressive_death_metal")]),
        ]
        result = model.select_artist_genres(albums, vocab=get_vocabulary())
        assert _ids(result) == ["progressive_death_metal"]

    def test_at_most_three_genres(self):
        albums = [
            _album("A", "studio", 2001, [
                _g("progressive_death_metal"), _g("death_metal"),
            ]),
            _album("B", "studio", 2002, [_g("thrash_metal"), _g("progressive_rock")]),
        ]
        result = model.select_artist_genres(albums, vocab=get_vocabulary())
        assert len(result["genres"]) <= 3

    def test_empty_input_is_empty(self):
        assert model.select_artist_genres([], vocab=get_vocabulary())["genres"] == []


class TestEraSafeguard:
    def test_a_sustained_short_period_survives_a_larger_catalogue(self):
        early = [
            _album(f"Early {i}", "studio", 1995 + i,
                   [_g("progressive_death_metal")])
            for i in range(14)
        ]
        late = [
            _album("Late 1", "studio", 2014,
                   [_g("progressive_rock", coverage=0.5, sources=("metabrainz",))]),
            _album("Late 2", "studio", 2016,
                   [_g("progressive_rock", coverage=0.5, sources=("metabrainz",))]),
        ]
        result = model.select_artist_genres(early + late, vocab=get_vocabulary())
        assert "progressive_rock" in _ids(result), (
            "a sustained stylistic era must not vanish because another period has "
            "more albums"
        )
        assert result["eras"] >= 2

    def test_eras_require_a_sustained_run(self):
        albums = [
            _album("A", "studio", 2001, [_g("progressive_death_metal")]),
            _album("B", "studio", 2002, [_g("progressive_death_metal")]),
            # A single album in another family is not an era.
            _album("C", "studio", 2003, [_g("progressive_rock")]),
        ]
        eras = model.detect_eras(albums, vocab=get_vocabulary())
        assert len(eras) == 1
        assert [a["album"] for a in eras[0]] == ["A", "B"]
