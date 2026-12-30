"""Genre evidence comes only from the allowed providers.

Collection decision: Discogs, MusicBrainz, ListenBrainz, plus Wikidata/AudioDB
when fetched. Navidrome (our own file-tag output) and the current Final Genres
must never be evidence — that is the self-reinforcing feedback loop.
"""

from __future__ import annotations

from services.enrichment.genre_sources import (
    GENRE_EVIDENCE_COLUMNS,
    GENRE_EVIDENCE_KEYS,
    GENRE_EVIDENCE_SOURCES,
    with_manual,
)


class TestTheAllowlist:
    def test_the_allowed_provider_set(self):
        assert GENRE_EVIDENCE_KEYS == {
            "musicbrainz", "discogs", "discogs_style", "listenbrainz",
            "wikidata", "audiodb", "essentia",
        }

    def test_output_columns_are_never_sources(self):
        for banned in ("navidrome_genres", "genres", "lastfm_tags",
                       "spotify_genres"):
            assert banned not in GENRE_EVIDENCE_COLUMNS

    def test_manual_is_an_override_not_a_provider(self):
        assert "manual" not in GENRE_EVIDENCE_KEYS
        assert ("manual", "manual_genres") in with_manual()


class TestTheBuildersUseIt:
    def test_va_source_map_excludes_navidrome_and_lastfm(self):
        from services.enrichment.genre_aggregation_service import va_track_source_map

        source_map = va_track_source_map({
            "navidrome_genres": "Rock",
            "lastfm_tags": "Rock",
            "musicbrainz_genres": '["Rock"]',
        })
        assert set(source_map) == {"musicbrainz"}

    def test_resync_source_columns_are_allowlisted(self):
        from services.enrichment.genre_resync_service import SOURCE_COLUMNS

        sources = {source for source, _column in SOURCE_COLUMNS}
        assert "navidrome" not in sources
        assert "lastfm" not in sources
        assert sources - {"manual"} == set(GENRE_EVIDENCE_KEYS)

    def test_track_genre_aggregator_excludes_output_columns(self):
        from services.enrichment.genre_tag_aggregator import get_track_genre_sources

        sources = get_track_genre_sources({
            "navidrome_genres": "Rock",
            "genres": "Rock",
            "lastfm_tags": "Rock",
            "musicbrainz_genres": '["Rock"]',
        })
        assert "navidrome_genres" not in sources
        assert "genres" not in sources
        assert "lastfm_tags" not in sources
        assert "musicbrainz_genres" in sources

    def test_track_stage_builds_from_the_allowlist(self):
        import inspect

        from services.popularity.stages import track_stage

        source = inspect.getsource(track_stage._album_top_genres)
        assert "GENRE_EVIDENCE_SOURCES" in source
        assert "navidrome_genres" not in source
        assert "lastfm_tags" not in source
