"""Regression tests for import re-add churn, flags and album ownership."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session
from services.scanning import navidrome_import as ni
from services.scanning.payload_builder import build_track_payload


@pytest.fixture(autouse=True)
def _isolated_tracks():
    def _wipe() -> None:
        with db_session() as session:
            session.execute(text("DELETE FROM tracks"))

    _wipe()
    yield
    _wipe()


class _FakeImportClient:
    def __init__(self, albums, album_tracks, album_artists=None):
        self.albums = albums
        self.album_tracks = album_tracks
        self.album_artists = album_artists or {}

    def fetch_artist_albums(self, artist_id):
        return self.albums

    def fetch_album_tracks(self, album_id):
        return {
            "tracks": self.album_tracks.get(album_id, []),
            "artist": self.album_artists.get(album_id, ""),
            "artistId": "",
            "name": "",
            "id": album_id,
        }

    def get_song(self, song_id):
        return {}


def _album(album_id, name, artist, song_count=1):
    return {
        "id": album_id,
        "name": name,
        "artist": artist,
        "songCount": song_count,
    }


def _track(
    track_id,
    title,
    artist,
    *,
    album_artist=None,
    path=None,
    created=None,
):
    track = {
        "id": track_id,
        "title": title,
        "artist": artist,
        "albumArtist": album_artist or artist,
        "path": path or f"/music/{artist}/{title}.mp3",
        "duration": 200,
        "trackNumber": "1",
        "discNumber": "1",
        "year": "2020",
        "genre": "Rock",
    }
    if created is not None:
        track["created"] = created
    return track


def _seed(rows):
    with db_session() as session:
        for row in rows:
            columns = ", ".join(row)
            params = ", ".join(f":{key}" for key in row)
            session.execute(
                text(f"INSERT INTO tracks ({columns}) VALUES ({params})"),
                row,
            )
        session.commit()


def _all_ids():
    with db_session() as session:
        rows = session.execute(text("SELECT id FROM tracks")).fetchall()
    return {str(row[0]) for row in rows}


class TestOwnershipScopedPruning:
    def test_full_artist_scan_keeps_compilation_and_collab_contributions(self):
        _seed([
            {"id": "own-1", "artist": "Stand Atlantic", "album": "Own Album",
             "album_artist": "Stand Atlantic", "title": "Own Song",
             "file_path": "/music/Stand Atlantic/Own Album/01.mp3"},
            {"id": "guest-1", "artist": "Stand Atlantic", "album": "MTV Alternative Nation",
             "album_artist": "Various Artists", "title": "Guest Song",
             "file_path": "/music/Various Artists/MTV Alternative Nation/01.mp3"},
            {"id": "collab-1", "artist": "Stand Atlantic feat. Alex Lahey",
             "album": "Skinny Dipping", "album_artist": "Stand Atlantic feat. Alex Lahey",
             "title": "Skinny Dipping", "file_path": "/music/collab/01.mp3"},
            {"id": "stale-1", "artist": "Stand Atlantic", "album": "Old Own Album",
             "album_artist": "Stand Atlantic", "title": "Stale Song",
             "file_path": "/music/Stand Atlantic/Old Own Album/01.mp3"},
        ])
        client = _FakeImportClient(
            albums=[_album("al-own", "Own Album", "Stand Atlantic")],
            album_tracks={
                "al-own": [
                    _track("own-1", "Own Song", "Stand Atlantic",
                           path="/music/Stand Atlantic/Own Album/01.mp3"),
                ],
            },
        )

        ni.scan_artist_to_db(
            "Stand Atlantic", "ar-1", diff_mode=False, client=client,
        )

        assert _all_ids() == {"own-1", "guest-1", "collab-1"}, (
            "guest/compilation and collaboration rows must not be pruned; "
            "only the genuinely stale OWNED row is removed"
        )

    def test_single_member_does_not_prune_a_joined_credit_album(self):
        _seed([
            {"id": "metal-1", "artist": "BABYMETAL", "album": "METAL FORTH",
             "album_artist": "BABYMETAL", "title": "RATATATA",
             "file_path": "/music/BABYMETAL/METAL FORTH/01.mp3"},
            {"id": "rat-1", "artist": "BABYMETAL & Electric Callboy",
             "album": "RATATATA", "album_artist": "BABYMETAL & Electric Callboy",
             "title": "RATATATA", "file_path": "/music/RATATATA/01.mp3"},
        ])
        client = _FakeImportClient(
            albums=[_album("al-metal", "METAL FORTH", "BABYMETAL")],
            album_tracks={
                "al-metal": [
                    _track("metal-1", "RATATATA", "BABYMETAL",
                           path="/music/BABYMETAL/METAL FORTH/01.mp3"),
                ],
            },
        )

        ni.scan_artist_to_db(
            "BABYMETAL", "ar-bm", diff_mode=False, client=client,
        )

        assert "rat-1" in _all_ids(), (
            "RATATATA is owned by the joined credit, not by the BABYMETAL view"
        )


class TestCollaborationIdentityAcrossSeparators:
    def test_joined_credit_matches_the_slash_spelled_view(self):
        assert ni._credit_contains_name(
            "BABYMETAL & Electric Callboy", "BABYMETAL/Electric Callboy"
        )
        assert ni._credit_same_identity(
            "BABYMETAL & Electric Callboy", "BABYMETAL/Electric Callboy"
        )
        assert not ni._credit_same_identity(
            "BABYMETAL & Electric Callboy", "BABYMETAL"
        )

    def test_collab_prefetch_finds_and_owns_the_joined_credit_row(self):
        _seed([
            {"id": "rat-1", "artist": "BABYMETAL & Electric Callboy",
             "album": "RATATATA", "album_artist": "BABYMETAL & Electric Callboy",
             "title": "RATATATA", "file_path": "/music/RATATATA/01.mp3"},
        ])
        state = ni.prefetch_artist_state(
            canonical_artist_name="BABYMETAL/Electric Callboy"
        )
        assert "rat-1" in state["existing_track_ids"]
        assert "rat-1" in state["existing_owned_track_ids"]

    def test_collab_artist_diff_does_not_report_the_album_removed(self):
        _seed([
            {"id": "rat-1", "artist": "BABYMETAL & Electric Callboy",
             "album": "RATATATA", "album_artist": "BABYMETAL & Electric Callboy",
             "title": "RATATATA", "file_path": "/music/RATATATA/01.mp3"},
        ])
        skip, changed, removed = ni.compute_artist_album_diff(
            "BABYMETAL/Electric Callboy",
            [_album("al-rat", "RATATATA", "BABYMETAL/Electric Callboy")],
        )
        assert skip is True
        assert changed == set()
        assert removed == set()


class TestAlbumLookupSkipSurvivesReimport:
    def test_flag_is_carried_onto_a_newly_inserted_row(self):
        _seed([
            {"id": "old-comp-1", "artist": "Grinspoon",
             "album": "MTV Alternative Nation", "album_artist": "Various Artists",
             "title": "Repeat", "file_path": "/music/Various Artists/MTV/01.mp3",
             "album_lookup_skip": "1"},
        ])
        client = _FakeImportClient(
            albums=[_album("al-mtv", "MTV Alternative Nation", "Various Artists")],
            album_tracks={
                "al-mtv": [
                    _track("new-comp-1", "Repeat", "Grinspoon",
                           path="/music/Various Artists/MTV/02.mp3"),
                ],
            },
        )

        ni.scan_artist_to_db(
            "Various Artists", "ar-va", diff_mode=False, client=client,
        )

        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT album_lookup_skip FROM tracks "
                    "WHERE id = 'new-comp-1'"
                )
            ).fetchone()
        assert row is not None
        assert str(row[0] or "").strip() == "1", (
            "a re-added row must keep the album's Do not search setting"
        )


class TestNavidromeAddedAtPersistence:
    def test_payload_carries_the_normalised_created_timestamp(self):
        payload = build_track_payload(
            track=_track(
                "x-1", "Song", "Artist",
                created="2024-05-01T12:34:56.789123456Z",
            ),
            album_name="Album",
            album_artist_value="Artist",
            canonical_artist_name="Artist",
            album_track_count=1,
        )
        assert payload.get("navidrome_added_at") == "2024-05-01 12:34:56"

    def test_missing_created_is_omitted_so_a_stored_value_is_preserved(self):
        payload = build_track_payload(
            track=_track("x-2", "Song", "Artist"),
            album_name="Album",
            album_artist_value="Artist",
            canonical_artist_name="Artist",
            album_track_count=1,
        )
        assert "navidrome_added_at" not in payload

    def test_import_stores_navidrome_added_at(self):
        client = _FakeImportClient(
            albums=[_album("al-new", "New Album", "New Artist")],
            album_tracks={
                "al-new": [
                    _track(
                        "added-1", "New Song", "New Artist",
                        created="2024-05-01T12:34:56.789123456Z",
                    ),
                ],
            },
        )
        ni.scan_artist_to_db(
            "New Artist", "ar-new", diff_mode=False, client=client,
        )
        with db_session() as session:
            row = session.execute(
                text("SELECT navidrome_added_at FROM tracks WHERE id = 'added-1'")
            ).fetchone()
        assert row is not None
        assert str(row[0] or "").startswith("2024-05-01 12:34:56")


class TestWrongAlbumReplacementGuard:
    def test_file_tags_keep_the_rows_own_album_when_the_queue_album_differs(
        self, monkeypatch,
    ):
        from services.downloads import download_completion_service as dcs
        import services.enrichment.musicbrainz_service as mbs

        captured_tags: dict = {}
        captured_payloads: list[dict] = []

        monkeypatch.setattr(
            dcs, "_resolve_track_id_for_import",
            lambda **kw: ("t-row", "Hottest 100 (1997)"),
        )
        monkeypatch.setattr(
            dcs, "_album_level_mb_fields", lambda release: {}, raising=False,
        )
        monkeypatch.setattr(dcs, "_fetch_import_art", lambda item: None)
        monkeypatch.setattr(
            mbs, "fetch_musicbrainz_release_metadata",
            lambda *a, **k: None, raising=False,
        )

        def _write_tags(path, meta):
            captured_tags.update(dict(meta))
            return True

        monkeypatch.setattr(
            "services.metadata.tag_file_service.update_file_metadata", _write_tags,
        )

        class _Repo:
            @staticmethod
            def insert_or_update_track(track_id, payload, *a, **k):
                captured_payloads.append(dict(payload))

        monkeypatch.setattr(
            "db.repositories.tracks.insert_or_update_track",
            _Repo.insert_or_update_track,
        )

        item = {
            "id": 7,
            "artist": "Grinspoon",
            "album_artist": "Various Artists",
            "album": "MTV Alternative Nation",
            "title": "Repeat",
            "recording_mbid": "rec-1",
            "release_mbid": "mtv-release",
            "musicbrainz_releasegroupid": "mtv-group",
            "isrc": "AU0000000001",
            "musicbrainz_artistid": "artist-1",
            "metadata": '{"release_title": "MTV Alternative Nation"}',
        }
        dcs._apply_stored_metadata(
            item, "/music/Various Artists/Hottest 100/63.mp3",
        )

        for column in ("album", "album_artist", "release_mbid",
                       "musicbrainz_releasegroupid", "year"):
            assert column not in captured_tags, (
                f"{column} belongs to the MTV queue row and must not be written "
                "onto the Hottest 100 file"
            )
        assert captured_tags.get("title") == "Repeat"
        assert captured_tags.get("recording_mbid") == "rec-1"
        payload = captured_payloads[-1]
        assert "musicbrainz_album_mbid" not in payload
        assert "release_title" not in payload
