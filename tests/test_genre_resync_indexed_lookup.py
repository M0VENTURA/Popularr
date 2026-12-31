"""The genre resync must look up cross-album rows by INDEX, not by scanning.

Reported: the Genre → Playlist Resync Preview took hours. Two quadratic loops:
``canonical_studio_source_map(row, rows=rows)`` scanned the whole library for
every compilation track (1.4 s per call at 20k rows), and the artist-profile
loop re-scanned ``rows`` per unique artist.
"""

from __future__ import annotations

import inspect
import time
import types


def _row(row_id, **overrides):
    base = {
        "id": row_id,
        "title": "Song",
        "artist": "Artist",
        "album_artist": "Artist",
        "album": "Album",
        "genres": "Rock",
        "is_compilation": False,
        "musicbrainz_genres": "rock; alternative rock",
        "canonical_song_id": "cs-1",
        "recording_mbid": "rec-1",
    }
    base.update(overrides)
    return base


class TestStudioSourceIndex:
    def test_indexed_lookup_matches_the_linear_scan(self):
        from services.enrichment.genre_finalise import (
            build_studio_source_index,
            canonical_studio_source_map,
        )

        compilation = _row(
            "comp", artist="Various Artists", album="Comp",
            is_compilation=True, musicbrainz_genres="pop",
        )
        studio = _row("studio", musicbrainz_genres="rock; alternative rock")
        rows = [compilation, studio]

        indexed = canonical_studio_source_map(
            compilation, row_index=build_studio_source_index(rows)
        )
        scanned = canonical_studio_source_map(compilation, rows=rows)

        assert indexed == scanned
        assert indexed, "the studio row's evidence must be found"
        assert "musicbrainz@track" in indexed

    def test_the_index_skips_compilation_rows_as_canonical_evidence(self):
        from services.enrichment.genre_finalise import (
            build_studio_source_index,
            canonical_studio_source_map,
        )

        # Only compilation rows share the identity → no canonical evidence.
        rows = [
            _row("comp", artist="Various Artists", album="Comp", is_compilation=True),
            _row(
                "comp-2", artist="Various Artists", album="Comp 2",
                is_compilation=True, musicbrainz_genres="pop",
            ),
        ]
        result = canonical_studio_source_map(
            rows[0], row_index=build_studio_source_index(rows)
        )
        assert result == {}

    def test_index_builds_in_one_pass(self):
        from services.enrichment.genre_finalise import build_studio_source_index

        rows = [_row(f"t{i}", canonical_song_id=f"cs-{i}", recording_mbid=f"mb-{i}") for i in range(50)]
        index = build_studio_source_index(rows)
        assert len(index["canonical_song_id:cs-0"]) == 1
        assert len(index["recording_mbid:mb-49"]) == 1
        assert index["canonical_song_id:cs-0"][0]["id"] == "t0"


class TestResyncUsesTheIndex:
    def test_resync_builds_the_studio_index_once_and_passes_it(self):
        from services.enrichment import genre_resync_service as svc

        src = inspect.getsource(svc.resync_genres)
        assert "build_studio_source_index(rows)" in src
        assert "row, row_index=_studio_index, allow_db=False" in src
        assert "row, rows=rows, allow_db=False" not in src, (
            "the full-library scan per compilation track must not come back"
        )

    def test_artist_profiles_are_grouped_in_one_pass(self):
        from services.enrichment import genre_resync_service as svc

        src = inspect.getsource(svc.resync_genres)
        assert "_rows_by_artist_key" in src
        assert "_artist_rows = [\n            r\n            for r in rows" not in src, (
            "the per-artist full scan must not come back"
        )


class TestVocabularyVersionCache:
    def test_the_version_is_not_reparsed_on_every_call(self, tmp_path, monkeypatch):
        from services.enrichment import genre_selection as gs

        vocab_file = tmp_path / "vocab.json"
        vocab_file.write_text('{"version": 7}', encoding="utf-8")
        vocab = types.SimpleNamespace(source_path=str(vocab_file))
        gs._VOCAB_VERSION_CACHE.clear()
        try:
            assert gs._vocabulary_version(vocab) == 7

            def _boom(_handle):
                raise AssertionError("cached version must not re-read the file")

            monkeypatch.setattr(gs.json, "load", _boom)
            assert gs._vocabulary_version(vocab) == 7
        finally:
            gs._VOCAB_VERSION_CACHE.clear()

    def test_a_vocabulary_edit_is_still_picked_up(self, tmp_path):
        from services.enrichment import genre_selection as gs

        vocab_file = tmp_path / "vocab.json"
        vocab_file.write_text('{"version": 7}', encoding="utf-8")
        vocab = types.SimpleNamespace(source_path=str(vocab_file))
        gs._VOCAB_VERSION_CACHE.clear()
        try:
            assert gs._vocabulary_version(vocab) == 7
            time.sleep(0.02)
            vocab_file.write_text('{"version": 100}', encoding="utf-8")
            assert gs._vocabulary_version(vocab) == 100
        finally:
            gs._VOCAB_VERSION_CACHE.clear()
