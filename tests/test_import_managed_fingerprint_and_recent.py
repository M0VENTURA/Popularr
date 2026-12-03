"""Import must not treat Popularr's own writes as external album change.

Reported symptom: an album (e.g. *The Sound of the Life of the Mind*) kept
reappearing as "newly added" and being re-imported with
``fingerprint_equal=False dirty=False`` despite identical Navidrome song IDs.

Two causes are pinned here:

1. The freshness fingerprint included ``navidrome_genres`` — a column Popularr
   WRITES back to the files. Navidrome then reports those genres, so the import
   saw its own write as an external change. Managed fields must never drive the
   skip decision; only genuine source-field changes may.
2. The dashboard "Recently Added" feed was ordered by ``MAX(updated_at)``, which
   every re-import bumps. It must use ``navidrome_added_at`` (the album's own
   Navidrome ``created`` timestamp).
"""

from __future__ import annotations

from services.scanning import reconciliation as rec


def _nav(**overrides):
    track = {
        "id": "id-1",
        "path": "/music/Artist/Album/01 - Song.flac",
        "title": "Song",
        "artist": "Artist",
        "albumArtist": "Artist",
        "year": "2013",
        "trackNumber": 1,
        "discNumber": 1,
        "duration": 245.0,
        "musicBrainzId": "rec-1",
        "genre": "Rock",
    }
    track.update(overrides)
    return track


def _db(**overrides):
    row = {
        "id": "id-1",
        "file_path": "/music/Artist/Album/01 - Song.flac",
        "title": "Song",
        "artist": "Artist",
        "album_artist": "Artist",
        "album": "Album",
        "year": "1987",
        "release_year": "2013",
        "track_number": "1",
        "disc_number": "1",
        "duration": 245.0,
        "recording_mbid": "rec-1",
        "navidrome_genres": '["rock"]',
    }
    row.update(overrides)
    return row


def _fp_nav(tracks, album="Album"):
    return rec.navidrome_album_fingerprint(tracks, album_name=album, album_artist="Artist")


def _fp_db(rows):
    return rec.db_album_fingerprint(rows)


class TestManagedGenreDoesNotForceReimport:
    def test_a_genre_only_change_keeps_the_fingerprint_equal(self):
        """THE REPORTED LOOP: Popularr's own genre write must not re-import."""
        assert _fp_nav([_nav(genre="Pop")]) == _fp_db([_db(navidrome_genres='["pop"]')])

    def test_a_source_title_change_still_differs(self):
        """CONTROL: a real metadata edit must still trigger a re-import."""
        assert _fp_nav([_nav(title="Song (Live)")]) != _fp_db([_db()])


class TestFingerprintDiffSeparatesOwnership:
    def test_genre_difference_is_reported_as_managed_only(self):
        diff = rec.album_fingerprint_diff(
            [_nav(genre="Rock")],
            [_db(navidrome_genres='["pop"]')],
            album_name="Album",
            album_artist="Artist",
        )
        assert diff["managed"] == ["navidrome_genres"]
        assert diff["source"] == []

    def test_title_difference_is_reported_as_source(self):
        diff = rec.album_fingerprint_diff(
            [_nav(title="Other")],
            [_db()],
            album_name="Album",
            album_artist="Artist",
        )
        assert "title" in diff["source"]
        assert diff["managed"] == []


class TestRecentlyAddedUsesStableTimestamp:
    def test_query_keys_off_navidrome_added_at_not_updated_at(self, monkeypatch):
        """The feed must not resurface an album just because a row was rewritten.

        The existing SQL uses Postgres-only ``SUBSTRING(... FROM ...)``, so this
        asserts the statement text instead of executing it (the SQLite harness
        cannot run that expression); the timestamp contract is what is under test.
        """
        import routes.ui_routes as ui

        captured: dict[str, object] = {}

        class _Result:
            def fetchall(self):
                return []

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, statement, params):
                captured["sql"] = str(statement)
                captured["params"] = params
                return _Result()

        monkeypatch.setattr(ui, "db_session", lambda: _Session())
        ui._fetch_recent_albums(days=14, limit=12)

        sql = " ".join(str(captured["sql"]).split())
        assert "MAX(COALESCE(navidrome_added_at, updated_at)) AS added_at" in sql
        assert "WHERE COALESCE(navidrome_added_at, updated_at) >= :cutoff" in sql
        # The cutoff must never be a bare ``updated_at`` comparison again.
        assert "WHERE updated_at >= :cutoff" not in sql

