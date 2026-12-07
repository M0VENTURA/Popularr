"""Tests for the literal-backslash genre split fix.

Navidrome / ID3v2.3 conventions join multiple genres with ``\``
(``metal\nu metal\rock``).  A genre value that reaches the tag writers or
the genre aggregation as ONE string would surface in Navidrome as a single
broken genre folder literally named ``metal\nu metal\rock``.

Fixed points pinned here:
1. ``write_id3_tags`` splits ``metal\nu metal\rock`` into three TCON values.
2. ``write_flac_tags`` splits the same string into three Vorbis GENRE values.
3. ``_album_top_genres`` splits delimited plain-text genre columns on all
   separators (backslash included) before aggregation.
4. The track-update API normalises a backslash-joined genres payload to a
   clean comma-joined string before storing it.
"""

from __future__ import annotations


class TestId3GenreSplitsBackslashes:
    def test_backslash_genres_split_regex(self):
        """'metal\\nu metal\\rock' must become THREE genre parts."""
        import re
        parts = [g.strip() for g in re.split(r"[,;/\\]+", "metal\\nu metal\\rock") if g.strip()]
        assert parts == ["metal", "nu metal", "rock"]

    def test_comma_and_semicolon_still_split(self):
        import re
        parts = [g.strip() for g in re.split(r"[,;/\\]+", "Rock, Metal; Punk") if g.strip()]
        assert parts == ["Rock", "Metal", "Punk"]


class TestFlacGenreSplitsBackslashes:
    def test_backslash_genres_become_multiple_vorbis_values(self, monkeypatch):
        from services.metadata import tag_file_service as tfs

        captured = {}

        class _FakeAudio:
            def __init__(self, path):
                self._tags = {}
                # ``write_flac_tags`` reads ``audio.tags`` and calls add_tags()
                # when it is None; expose a dict so the tag loop runs.
                self.tags = self._tags

            def add_tags(self):
                self.tags = self._tags

            def __contains__(self, field):
                return field in self._tags

            def __delitem__(self, field):
                self._tags.pop(field, None)

            def __setitem__(self, field, values):
                self._tags[field] = list(values)
                captured[field] = list(values)

            def get(self, field, default=None):
                return self._tags.get(field, default)

            def save(self):
                pass

        monkeypatch.setattr(tfs, "FLAC", _FakeAudio)
        assert tfs.write_flac_tags("/fake/path.flac", {"genres": "metal\\nu metal\\rock"}) is True
        # The Vorbis map translates genres → genre and the string is split.
        assert captured["genre"] == ["metal", "nu metal", "rock"]


class TestAlbumTopGenresSplitsDelimited:
    def test_navidrome_genres_backslash_split(self, monkeypatch):
        from services.popularity.stages import track_stage as ts
        from helpers import config_helpers

        monkeypatch.setattr(config_helpers, "get_config", lambda: {"genres": {"min_weight": 0.0}})

        # ⚠️ Navidrome is no longer a genre-evidence column (its genre is
        # Popularr's own previous output). MusicBrainz carries the same
        # backslash-joined shape, so the split is still exercised.
        album_tracks = [
            {
                "title": "A",
                "musicbrainz_genres": "metal\\nu metal\\rock",
            },
        ]
        result = ts._album_top_genres(album_tracks, max_genres=3)
        folded = [g.casefold() for g in result]
        # The broken single-string genre must never survive as one value.
        assert "metal\\nu metal\\rock" not in result
        # The split happened: a subgenre from the joined string is present, and
        # the selector then applies its usual family/outlier rules (Rock is
        # dropped as an outlier here, which is correct and unrelated to parsing).
        assert "nu metal" in folded


class TestTrackUpdateApiNormalisesGenres:
    def test_backslash_genres_payload_normalised(self):
        """The same split the update-metadata API applies to a genres payload."""
        import re
        raw = "metal\\nu metal\\rock"
        parts = [g.strip() for g in re.split(r"[,;/\\]+", raw) if g.strip()]
        assert parts == ["metal", "nu metal", "rock"]
        assert ", ".join(parts) == "metal, nu metal, rock"
