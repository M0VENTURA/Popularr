"""Download queue artist matching honors Alternate Names and MB aliases."""

from __future__ import annotations

import pytest
from sqlalchemy import text


@pytest.fixture(autouse=True)
def _clean_alias_state():
    from db.engine import db_session, get_engine
    from db.schema import TABLES_TO_ENSURE
    from services.metadata.artist_alias_service import (
        clear_musicbrainz_alias_cache,
        invalidate_alias_cache,
    )

    with get_engine().begin() as conn:
        conn.execute(text(TABLES_TO_ENSURE["artist_aliases"]))
    with db_session() as session:
        session.execute(text("DELETE FROM artist_aliases"))
    invalidate_alias_cache()
    clear_musicbrainz_alias_cache()
    yield
    invalidate_alias_cache()
    clear_musicbrainz_alias_cache()
    with db_session() as session:
        session.execute(text("DELETE FROM artist_aliases"))


def _add_white_room_alias() -> None:
    from services.metadata.artist_alias_service import add_alias

    add_alias("The White Room", "Plunja")


class TestLocalAlternateNames:
    def test_alias_group_includes_both_directions(self):
        from services.metadata.artist_alias_service import get_artist_match_names

        _add_white_room_alias()
        canonical = get_artist_match_names("The White Room")
        alias = get_artist_match_names("Plunja")
        assert "Plunja" in canonical
        assert "The White Room" in alias

    def test_fallback_search_queries_use_the_alias(self):
        from services.downloads.download_pipeline_service import (
            _build_fallback_search_queries,
            build_search_query,
        )

        _add_white_room_alias()
        item = {"artist": "The White Room", "title": "Vicious Girl"}
        primary = build_search_query(item)
        fallbacks = _build_fallback_search_queries(item, primary)
        assert "Plunja - Vicious Girl" in fallbacks

    def test_candidate_under_alias_scores_as_artist_match(self):
        from services.downloads.download_pipeline_service import _score_result

        _add_white_room_alias()
        good = _score_result(
            {"filename": "Plunja - Vicious Girl.flac"},
            "The White Room",
            "Vicious Girl",
            expected_album="White Room Music",
        )
        bad = _score_result(
            {"filename": "Someone Else - Vicious Girl.flac"},
            "The White Room",
            "Vicious Girl",
            expected_album="White Room Music",
        )
        assert good >= 45.0
        assert bad == 0.0

    def test_queue_scoring_accepts_alias_artist(self):
        from services.queue.queue_scoring import _score_soulseek_candidate

        _add_white_room_alias()
        item = {"artist": "The White Room", "title": "Vicious Girl"}
        alias_score = _score_soulseek_candidate("Plunja - Vicious Girl.mp3", item)
        other_score = _score_soulseek_candidate("Someone Else - Vicious Girl.mp3", item)
        assert alias_score >= 0.8
        assert alias_score > other_score

    def test_metadata_matcher_accepts_alias_file_artist(self, monkeypatch):
        from services.queue import queue_metadata_matcher as qmm

        _add_white_room_alias()
        metadata = {
            "title": "Vicious Girl",
            "artist": "Plunja",
            "album": "White Room Music",
            "duration_ms": 240000,
        }
        monkeypatch.setattr(qmm, "read_mp3_metadata", lambda *a, **k: dict(metadata))
        queue_item = {
            "artist": "The White Room",
            "album_artist": "The White Room",
            "title": "Vicious Girl",
            "album": "White Room Music",
            "duration": 240,
        }
        assert qmm._metadata_matches_queue_item("/downloads/x.flac", queue_item) is True

        monkeypatch.setattr(
            qmm,
            "read_mp3_metadata",
            lambda *a, **k: {**metadata, "artist": "Someone Else"},
        )
        assert qmm._metadata_matches_queue_item("/downloads/x.flac", queue_item) is False

    def test_completion_artist_gate_accepts_alias(self, monkeypatch):
        from services.downloads import download_completion_service as dcs

        _add_white_room_alias()
        from helpers import metadata_reader

        monkeypatch.setattr(
            metadata_reader,
            "read_mp3_metadata",
            lambda *a, **k: {"title": "Vicious Girl", "artist": "Plunja"},
        )
        queue_item = {
            "artist": "The White Room",
            "album_artist": "The White Room",
            "title": "Vicious Girl",
        }
        assert dcs._file_artist_matches_queue_item("/downloads/x.flac", queue_item) is True

        monkeypatch.setattr(
            metadata_reader,
            "read_mp3_metadata",
            lambda *a, **k: {"title": "Vicious Girl", "artist": "Someone Else"},
        )
        assert dcs._file_artist_matches_queue_item("/downloads/x.flac", queue_item) is False

    def test_filename_matcher_accepts_alias_path(self):
        from services.downloads.match_engine import filename_matches_queue_item

        _add_white_room_alias()
        item = {
            "artist": "The White Room",
            "album_artist": "The White Room",
            "title": "Vicious Girl",
            "album": "White Room Music",
        }
        assert filename_matches_queue_item(
            "/downloads/Plunja - Vicious Girl.mp3", item
        ) is True

    def test_artist_similarity_and_queue_scoring_accept_alias(self):
        from services.queue.queue_processing_service import (
            calculate_artist_similarity_score,
        )

        _add_white_room_alias()
        assert calculate_artist_similarity_score("The White Room", "Plunja") == 1.0


class TestMusicBrainzAliases:
    def test_musicbrainz_alias_is_fetched_cached_and_used_by_queue(self, monkeypatch):
        from services.enrichment import musicbrainz_service as mb_service
        from services.metadata.artist_alias_service import get_artist_match_names
        from services.downloads.download_pipeline_service import _score_result

        calls = {"search": 0, "detail": 0}

        class FakeClient:
            enabled = True

            def is_available(self):
                return True

            def search_artists(self, query, limit=5):
                calls["search"] += 1
                return [
                    {
                        "id": "the-white-room-mbid",
                        "name": "The White Room",
                        "sort-name": "White Room, The",
                        "score": 100,
                    }
                ]

            def get_artist(self, mbid, inc="", timeout=None):
                calls["detail"] += 1
                return {
                    "id": mbid,
                    "name": "The White Room",
                    "aliases": [{"name": "Plunja"}],
                }

        monkeypatch.setattr(
            "db.repositories.metadata.fetch_artist_mbid", lambda *a, **k: ""
        )
        monkeypatch.setattr(mb_service, "get_shared_mb_client", lambda: FakeClient())

        names = get_artist_match_names(
            "The White Room",
            allow_network=True,
            search_musicbrainz=True,
        )
        assert "The White Room" in names
        assert "Plunja" in names

        # Second lookup uses the memory cache: no extra MB requests.
        second = get_artist_match_names(
            "The White Room",
            allow_network=True,
            search_musicbrainz=True,
        )
        assert "Plunja" in second
        assert calls == {"search": 1, "detail": 1}

        # The queue scorer accepts a file named under the MB alias.
        score = _score_result(
            {"filename": "Plunja - Vicious Girl.flac"},
            "The White Room",
            "Vicious Girl",
        )
        assert score >= 45.0

    def test_search_by_alias_resolves_canonical_artist_via_mb(self, monkeypatch):
        from services.enrichment import musicbrainz_service as mb_service
        from services.metadata.artist_alias_service import get_artist_match_names

        class FakeClient:
            enabled = True

            def is_available(self):
                return True

            def search_artists(self, query, limit=5):
                if 'artist:"Plunja"' in query:
                    return [
                        {
                            "id": "the-white-room-mbid",
                            "name": "The White Room",
                            "sort-name": "White Room, The",
                            "score": 95,
                        }
                    ]
                return []

            def get_artist(self, mbid, inc="", timeout=None):
                return {
                    "id": mbid,
                    "name": "The White Room",
                    "aliases": [{"name": "Plunja"}],
                }

        monkeypatch.setattr(
            "db.repositories.metadata.fetch_artist_mbid", lambda *a, **k: ""
        )
        monkeypatch.setattr(mb_service, "get_shared_mb_client", lambda: FakeClient())

        names = get_artist_match_names(
            "Plunja",
            allow_network=True,
            search_musicbrainz=True,
        )
        assert "The White Room" in names
        assert "Plunja" in names
