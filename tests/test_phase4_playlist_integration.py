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

    def test_duplicate_canonical_song_is_selected_once(self):
        from services.playlists.playlist_integration import select_top_tracks

        rows = [
            self._row("first", 5, artist="A", canonical="song-1"),
            self._row("duplicate", 5, artist="B", canonical="song-1"),
            self._row("other", 4, artist="C", canonical="song-2"),
        ]
        result = select_top_tracks(rows, max_tracks=2)
        ids = [r["id"] for r in result["selected"]]
        assert len(ids) == 2
        assert sum(1 for i in ("first", "duplicate") if i in ids) == 1
        assert result["diagnostics"]["excluded_canonical_duplicate_count"] == 1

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


class TestPublishVerifyPhase4B:
    def _row(self, rid, stars=5, title=None, artist="Artist", path=None):
        return {
            "id": rid, "title": title or f"Song {rid}", "artist": artist,
            "album_artist": artist, "stars": stars, "final_score": 50,
            "lastfm_listeners": 10, "canonical_song_id": rid,
            "version_class": "STUDIO", "file_path": path or f"/m/{rid}.flac",
        }

    def test_exact_membership_is_success(self):
        from services.playlists.playlist_publish_service import verify_membership

        result = verify_membership(["a", "b"], ["a", "b"])
        assert result["status"] == "SUCCESS"
        assert result["missing_ids"] == []

    def test_dropped_id_is_partial_and_stored_ids_are_actual(self):
        from services.playlists.playlist_publish_service import verify_membership

        result = verify_membership(["a", "b"], ["a"])
        assert result["status"] == "PARTIAL"
        assert result["missing_ids"] == ["b"]
        assert result["stored_ids"] == ["a"]

    def test_read_failure_is_unverified_not_failed(self):
        """⚠️ "COULD NOT READ BACK" IS NOT "STORED NOTHING".

        A Navidrome ``getPlaylist`` read timeout returns ``None`` from
        ``read_stored_membership``. Collapsing that into FAILED reported every
        playlist in a run as ``requested=300 stored=0 missing=300`` — for writes
        that had almost certainly succeeded — and the unified log shows exactly
        that wall of false failures after a rescan.

        A WRITE failure (``publish_failed``) is still FAILED: there the ids
        genuinely did not reach storage.
        """
        from services.playlists.playlist_publish_service import (
            STATUS_UNVERIFIED,
            verify_membership,
        )

        unread = verify_membership(["a"], None)
        assert unread["status"] == STATUS_UNVERIFIED
        assert unread["missing_ids"] == [], (
            "we do not know what is missing, so we must not claim everything is"
        )
        assert unread["requested_count"] == 1
        assert unread["readback"] is False

        write_failed = verify_membership(["a"], [], publish_failed=True)
        assert write_failed["status"] == "FAILED"
        assert write_failed["missing_ids"] == ["a"], (
            "a write that failed genuinely stored nothing"
        )

    def test_missing_or_unindexed_is_not_in_stored_membership(self):
        from services.playlists.playlist_publish_service import (
            record_verified_membership,
            verify_membership,
        )

        verification = verify_membership(["a", "missing"], ["a"])
        assert verification["status"] == "PARTIAL"
        assert verification["stored_ids"] == ["a"]
        # ⚠️ UNVERIFIED may NOT record reverse membership either — the real
        # contents are unknown, so writing the requested ids would corrupt
        # ``playlists_included_in``. Only a POSITIVE result may record.
        unread = verify_membership(["a"], None)
        assert record_verified_membership("P", "pl-1", unread) is False

    def test_hash_unchanged_does_not_hide_server_drift(self):
        from services.playlists.playlist_publish_service import (
            build_input_hash,
            read_stored_membership,
            verify_membership,
        )

        class Client:
            def __init__(self, ids):
                self.ids = ids

            def get_playlist_song_ids(self, playlist_id):
                return list(self.ids)

        rows = [self._row("a")]
        assert build_input_hash("P", ["a"], rows) == build_input_hash("P", ["a"], rows)
        stored = read_stored_membership([Client([])], "P", playlist_id="pl-1")
        assert verify_membership(["a"], stored)["status"] == "PARTIAL"

    def test_reencoded_id_resolves_once_by_path(self):
        from services.playlists.playlist_publish_service import (
            resolve_replacement_ids,
            verify_membership,
        )

        class Client:
            def search(self, query, song_count=20):
                return {"songs": [
                    {"id": "new-id", "title": "Song old", "artist": "Artist",
                     "path": "/m/old.flac"}
                ]}

        rows = [self._row("old", title="Song old", path="/m/old.flac")]
        replacements = resolve_replacement_ids([Client()], rows, ["old"])
        assert replacements == {"old": "new-id"}
        new_ids = [replacements.get(i, i) for i in ["old"]]
        assert verify_membership(new_ids, ["new-id"])["status"] == "SUCCESS"

    def test_reverse_membership_uses_verified_stored_order(self, db_session):
        from sqlalchemy import text
        from db.repositories.playlists import record_verified_playlist

        db_session.execute(
            text("DELETE FROM playlist_entries WHERE playlist_id = 'pl-v'")
        )
        db_session.execute(
            text("DELETE FROM playlists WHERE playlist_id = 'pl-v'")
        )
        db_session.commit()
        record_verified_playlist(
            playlist_id="pl-v", name="Verified", track_ids=["b", "a"],
        )
        rows = db_session.execute(
            text(
                "SELECT track_id FROM playlist_entries WHERE playlist_id = 'pl-v' "
                "ORDER BY position"
            )
        ).fetchall()
        assert [str(r[0]) for r in rows] == ["b", "a"]

    def test_complete_diagnostics_payload(self):
        from services.playlists.playlist_publish_service import (
            build_diagnostics,
            build_input_hash,
            verify_membership,
        )

        rows = [self._row("a", 5), self._row("b", 4), self._row("c", 3)]
        selected = rows[:1]
        verification = verify_membership(["a"], ["a"])
        result = build_diagnostics(
            "P", playlist_type="essential", input_hash=build_input_hash("P", ["a"], rows),
            rows=rows, selected=selected,
            excluded=[{"id": "c", "reason": "GENRE_MISMATCH", "stars": 3}],
            verification=verification,
        )
        required = {
            "playlist_name", "playlist_type", "definition_version",
            "playlist_input_hash", "total_candidate_count", "eligible_5star_count",
            "eligible_4star_count", "selected_5star_count", "selected_4star_count",
            "excluded_below_rating_count", "excluded_genre_count",
            "excluded_artist_cap_count", "excluded_canonical_duplicate_count",
            "excluded_version_count", "excluded_explicit_rule_count",
            "requested_track_count", "stored_track_count", "unresolved_count",
            "missing_count", "unexpected_count", "publish_status",
            "published_at", "verified_at",
        }
        assert required <= set(result)
        assert result["eligible_5star_count"] == 1
        assert result["excluded_below_rating_count"] == 1
        assert result["publish_status"] == "SUCCESS"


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
