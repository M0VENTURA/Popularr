"""Phase 4: playlist membership from committed state, canonical dedupe, stars."""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import text

from services.popularity.stages import finalise_stage as fs


@contextmanager
def _fake_session(session):
    yield session


class TestCommittedStarEligibility:
    def _seed(self, session, track_id: str, stars: int):
        session.execute(
            text(
                "INSERT INTO tracks (id, title, album, artist, album_artist, "
                "stars, star_rating, popularity, final_score, is_live, "
                "is_compilation, exclude_from_stats, lastfm_listeners, "
                "listenbrainz_listens, release_year, year, genres, "
                "canonical_song_id, version_class, file_path, duration, "
                "single_confidence) VALUES (:id, :title, 'Album', 'Artist', "
                "'Artist', :stars, :stars, 50, 50, 0, 0, FALSE, 1000, 100, "
                "2020, '2020', 'Rock', :canonical, 'STUDIO', '/m/a.flac', 200, 'low')"
            ),
            {
                "id": track_id, "title": f"Song {track_id}", "stars": stars,
                "canonical": f"canon-{track_id}",
            },
        )

    def test_a_demoted_track_is_no_longer_eligible(self, db_session, monkeypatch):
        db_session.execute(text("DELETE FROM tracks"))
        self._seed(db_session, "keep", 4)
        self._seed(db_session, "demote", 4)
        db_session.commit()
        monkeypatch.setattr(fs, "db_session", lambda: _fake_session(db_session))
        fs.invalidate_genre_playlist_rows()

        rows = fs._fetch_genre_playlist_rows(4)
        assert {str(r["id"]) for r in rows} == {"keep", "demote"}

        db_session.execute(
            text("UPDATE tracks SET stars = 3, star_rating = 3 WHERE id = 'demote'")
        )
        db_session.commit()
        fs.invalidate_genre_playlist_rows()
        rows = fs._fetch_genre_playlist_rows(4)
        assert {str(r["id"]) for r in rows} == {"keep"}, (
            "a committed 3★ track must not remain playlist-eligible"
        )

    def test_a_promoted_track_becomes_eligible(self, db_session, monkeypatch):
        db_session.execute(text("DELETE FROM tracks"))
        self._seed(db_session, "promote", 3)
        db_session.commit()
        monkeypatch.setattr(fs, "db_session", lambda: _fake_session(db_session))
        fs.invalidate_genre_playlist_rows()
        assert fs._fetch_genre_playlist_rows(4) == []

        db_session.execute(
            text("UPDATE tracks SET stars = 4, star_rating = 4 WHERE id = 'promote'")
        )
        db_session.commit()
        fs.invalidate_genre_playlist_rows()
        assert {str(r["id"]) for r in fs._fetch_genre_playlist_rows(4)} == {"promote"}


class TestSelectionAndHash:
    def _row(self, rid, stars, artist="A", reach=100.0, canonical=None):
        return {
            "id": rid, "artist": artist, "album_artist": artist,
            "stars": stars, "lastfm_listeners": reach,
            "canonical_song_id": canonical or rid, "final_score": reach,
            "genres": '["Rock"]', "version_class": "STUDIO",
        }

    def test_five_star_is_never_displaced_by_a_four(self):
        from services.playlists.playlist_integration import select_top_tracks

        result = select_top_tracks(
            [self._row("five", 5, reach=10), self._row("four", 4, reach=1000)],
            max_tracks=1,
        )
        assert [r["id"] for r in result["selected"]] == ["five"]
        assert result["diagnostics"][
            "lower_star_selected_while_eligible_higher_star_available"
        ] == 0

    def test_artist_cap_does_not_block_another_artist(self):
        from services.playlists.playlist_integration import select_top_tracks

        rows = [self._row(f"a{i}", 5, artist="A") for i in range(6)]
        rows.append(self._row("b1", 5, artist="B"))
        result = select_top_tracks(rows, max_per_artist=5)
        ids = {r["id"] for r in result["selected"]}
        assert "b1" in ids and "a5" not in ids

    def test_playlist_hash_is_order_independent(self):
        from services.playlists.playlist_integration import playlist_input_hash

        rows = [self._row("a", 5), self._row("b", 4)]
        assert playlist_input_hash("P", rows) == playlist_input_hash(
            "P", list(reversed(rows))
        )

    def test_membership_status_distinguishes_partial_and_failed(self):
        from services.playlists.playlist_integration import membership_status

        assert membership_status(["a", "b"], ["a", "b"])["status"] == "SUCCESS"
        partial = membership_status(["a", "b"], ["a"])
        assert partial["status"] == "PARTIAL"
        assert partial["unresolved_ids"] == ["b"]
        assert membership_status(["a"], [])["status"] == "FAILED"


class TestCanonicalDedupe:
    def _row(self, rid, canonical, version, stars=5, compilation=0):
        return {
            "id": rid, "title": "Song", "artist": "Artist",
            "album_artist": "Artist", "album": "Album",
            "canonical_song_id": canonical, "version_class": version,
            "stars": stars, "is_live": 1 if version == "LIVE" else 0,
            "is_compilation": compilation, "final_score": 50,
        }

    def test_versions_of_one_canonical_song_group_together(self):
        rows = [
            self._row("studio", "canon-1", "STUDIO"),
            self._row("live", "canon-1", "LIVE"),
            self._row("gh", "canon-1", "STUDIO", compilation=1),
        ]
        groups = fs._group_duplicate_tracks(rows)
        assert len(groups) == 1
        chosen = min(groups[0], key=fs._version_class_rank)
        assert chosen["id"] == "studio", (
            "the canonical studio copy must be the preferred playlist version"
        )

    def test_unrelated_songs_are_not_merged(self):
        rows = [
            {**self._row("a", "canon-a", "STUDIO"), "title": "First", "artist": "A"},
            {**self._row("b", "canon-b", "STUDIO"), "title": "Second", "artist": "B"},
        ]
        assert len(fs._group_duplicate_tracks(rows)) == 2

    def test_version_preference_order(self):
        assert fs._version_class_rank({"version_class": "STUDIO"}) == 0
        assert fs._version_class_rank({"version_class": "RADIO_EDIT"}) == 1
        assert fs._version_class_rank({"version_class": "ACOUSTIC"}) == 2
        assert fs._version_class_rank({"version_class": "LIVE"}) == 3
        assert fs._version_class_rank({"version_class": "REMIX"}) == 4
        assert fs._version_class_rank({"version_class": "DEMO"}) == 5
