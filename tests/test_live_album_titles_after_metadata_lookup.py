"""Live-album track titles must keep the "(Live)" suffix after metadata lookup.

Reported: a live album typed "Album (Live)" had plain MusicBrainz release titles
after a metadata lookup, because the album stage applied the suffix BEFORE the
per-track lookup overwrote titles (and the tagging helper skipped tracks whose
``is_live`` flag was already set).
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from helpers.normalization_service import (
    ensure_live_annotation_at_end,
    live_title_label_for_album_type,
)
from services.albums import album_save_service as svc
from services.albums.album_save_service import (
    AlbumSaveContext,
    AlbumSaveService,
)
from services.popularity.stages import album_stage


class TestLiveTitleNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Inauguration of the Mechanical Christ",
             "Inauguration of the Mechanical Christ (Live)"),
            ("Song (Live)", "Song (Live)"),
            ("Song (live)", "Song (Live)"),
            ("Song (Live) (Eurythmics Cover)",
             "Song (Eurythmics Cover) (Live)"),
            ("Song - Live", "Song (Live)"),
            ("Song (live, 1999-01-31: Somewhere)", "Song (live, 1999-01-31: Somewhere) (Live)"),
        ],
    )
    def test_titles_end_with_the_album_label(self, raw, expected):
        assert ensure_live_annotation_at_end(raw, "Live") == expected

    def test_label_follows_album_type(self):
        assert live_title_label_for_album_type("album+live") == "Live"
        assert live_title_label_for_album_type("Album (Live)") == "Live"
        assert live_title_label_for_album_type("album+acoustic") == "Acoustic"
        assert live_title_label_for_album_type("album") == ""


class TestLiveTaggingRepairsAlreadyFlaggedTitles:
    def test_already_live_tracks_still_get_the_suffix(self, db_session):
        for tid, title in (
            ("livefix-1", "Inauguration of the Mechanical Christ"),
            ("livefix-2", "Song (Live) (Dr. Hook Cover)"),
        ):
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, is_live, album_context_live, musicbrainz_albumtype) "
                    "VALUES (:id, 'Marilyn Manson', 'Marilyn Manson', "
                    "'The Last Tour On Earth', :title, :path, 1, 1, 'album+live')"
                ),
                {
                    "id": tid,
                    "title": title,
                    "path": f"/music/{tid}.flac",
                },
            )
        db_session.commit()

        tracks = [
            {
                "id": "livefix-1",
                "title": "Inauguration of the Mechanical Christ",
                "is_live": 1,
                "album_context_live": 1,
                "genres": "",
                "musicbrainz_genres": "",
            },
            {
                "id": "livefix-2",
                "title": "Song (Live) (Dr. Hook Cover)",
                "is_live": 1,
                "album_context_live": 1,
                "genres": "",
                "musicbrainz_genres": "",
            },
        ]

        updated = album_stage._apply_live_remix_album_tagging(
            "Marilyn Manson", "The Last Tour On Earth", "album+live", tracks
        )

        assert updated["livefix-1"].endswith("(Live)")
        assert updated["livefix-2"] == "Song (Dr. Hook Cover) (Live)"
        got = {
            row[0]: row[1]
            for row in db_session.execute(
                text("SELECT id, title FROM tracks WHERE id IN ('livefix-1', 'livefix-2')")
            ).fetchall()
        }
        assert got["livefix-1"].endswith("(Live)")
        assert got["livefix-2"].endswith("(Live)")


class TestPostLookupRepair:
    def test_reads_final_db_type_and_repairs_every_title(self, db_session):
        for tid, title in (
            ("livepost-1", "The Reflecting God"),
            ("livepost-2", "Great Big White World (live, 1999-01-31: Big Day Out)"),
        ):
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, is_live, musicbrainz_albumtype, genres, "
                    "musicbrainz_genres) VALUES "
                    "(:id, 'Marilyn Manson', 'Marilyn Manson', "
                    "'The Last Tour On Earth', :title, :path, 1, 'album+live', "
                    "'Rock', '[\"Rock\"]')"
                ),
                {"id": tid, "title": title, "path": f"/music/{tid}.flac"},
            )
        db_session.commit()

        updated = album_stage.repair_live_album_track_titles(
            "Marilyn Manson", "The Last Tour On Earth"
        )

        assert set(updated) == {"livepost-1", "livepost-2"}
        assert all(title.endswith("(Live)") for title in updated.values())
        rows = db_session.execute(
            text(
                "SELECT id, title, genres FROM tracks "
                "WHERE id IN ('livepost-1', 'livepost-2')"
            )
        ).fetchall()
        assert all(str(row[1]).endswith("(Live)") for row in rows)
        assert all("Rock" in str(row[2] or "") for row in rows), (
            "the live repair must keep the track's existing genres"
        )

    def test_studio_album_is_left_alone(self, db_session):
        db_session.execute(
            text(
                "INSERT INTO tracks (id, artist, album_artist, album, title, "
                "file_path, musicbrainz_albumtype) VALUES "
                "('livepost-studio', 'Artist', 'Artist', 'Studio Album', "
                "'Song', '/music/studio.flac', 'album')"
            )
        )
        db_session.commit()

        assert album_stage.repair_live_album_track_titles(
            "Artist", "Studio Album"
        ) == {}
        title = db_session.execute(
            text("SELECT title FROM tracks WHERE id = 'livepost-studio'")
        ).scalar()
        assert title == "Song"


class TestAlbumSaveRepairsLiveTitles:
    @pytest.fixture()
    def captured(self, monkeypatch):
        payloads: list[dict] = []

        def fake_persist(batch, *, write_bulk=None):
            payloads.extend(dict(p) for p in batch)
            return len(batch), 0

        monkeypatch.setattr(svc, "persist_album_track_payloads", fake_persist)
        return payloads

    def _track(self, track_id: str, title: str) -> dict:
        return {
            "id": track_id,
            "title": title,
            "artist": "Marilyn Manson",
            "album_artist": "Marilyn Manson",
            "album": "The Last Tour On Earth",
            "track_number": "1",
            "disc_number": "1",
            "file_path": f"/music/{track_id}.flac",
        }

    def test_lookup_mbid_save_with_live_type_suffixes_titles(self, captured):
        context = AlbumSaveContext(
            tracks=[self._track("s1", "Inauguration of the Mechanical Christ")],
            artist_name="Marilyn Manson",
            album_name="The Last Tour On Earth",
            album_type="album+live",
        )

        result = AlbumSaveService().apply(context)

        payload = captured[0]
        assert payload["title"] == (
            "Inauguration of the Mechanical Christ (Live)"
        )
        assert result.updated_count == 1
        assert result.file_jobs[0][2]["title"].endswith("(Live)")

    def test_staged_lookup_title_is_normalized_to_live_at_end(self, captured):
        context = AlbumSaveContext(
            tracks=[self._track("s2", "Sweet Dreams / Hell Outro")],
            artist_name="Marilyn Manson",
            album_name="The Last Tour On Earth",
            album_type="album+live",
            staged_writable=frozenset({"title"}),
            staged_updates={
                "s2": {
                    "title": "Sweet Dreams / Hell Outro (Live) (Eurythmics Cover)"
                }
            },
        )

        AlbumSaveService().apply(context)

        assert captured[0]["title"] == (
            "Sweet Dreams / Hell Outro (Eurythmics Cover) (Live)"
        )

    def test_studio_save_does_not_append_live(self, captured):
        context = AlbumSaveContext(
            tracks=[self._track("s3", "Song")],
            artist_name="Marilyn Manson",
            album_name="Studio Album",
            album_type="album",
        )

        result = AlbumSaveService().apply(context)

        assert all("title" not in p for p in captured)
        assert result.file_jobs == [] or all(
            "title" not in job[2] for job in result.file_jobs
        )
