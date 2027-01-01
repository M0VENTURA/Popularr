"""The load-time scan plan: pick the albums before loading every track.

``get_scan_track_plan`` reads only the fields the due-check needs (a slim
projection of the 223-column ``tracks`` row); ``_album_needs_full_load`` decides
whether an album is worth the full ``SELECT *`` at all; and the second pass
(``get_scan_tracks(track_ids=...)``) loads only the kept albums.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def lib_db(tmp_path, monkeypatch):
    import db.repositories.library as library_mod
    from db.models import Track

    url = f"sqlite:///{tmp_path / 'plan.db'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Track.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def _session():
        session = factory()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    monkeypatch.setattr(library_mod, "db_session", _session)
    try:
        yield engine
    finally:
        engine.dispose()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fresh_track(track_id: str, **overrides):
    track = {
        "id": track_id,
        "artist": "Artist",
        "album_artist": "Artist",
        "album": "Album",
        "title": f"Track {track_id}",
        "year": "2020",
        "genres": "Rock",
        "final_score": 0.5,
        "stars": 4,
        "musicbrainz_albumtype": "album",
        "recording_mbid": "mbid-" + track_id,
        "listenbrainz_listens": 100,
        "listenbrainz_last_updated": _now(),
        "lastfm_listeners": 200,
        "lastfm_last_updated": _now(),
        "single_detection_last_updated": _now(),
    }
    track.update(overrides)
    return track


class TestTheRepositoryQueries:
    def test_the_plan_query_is_a_slim_projection(self, lib_db):
        from db.repositories.library import SCAN_PLAN_COLUMNS, get_scan_track_plan

        with lib_db.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "final_score) VALUES ('t1', 'A', 'A', 'One', 'T', 0.5)"
                )
            )

        rows = get_scan_track_plan()

        assert [r["id"] for r in rows] == ["t1"]
        assert set(rows[0]) == set(SCAN_PLAN_COLUMNS)
        assert "duration" not in rows[0], "a non-plan column must not be loaded"

    def test_the_second_pass_loads_only_the_given_ids(self, lib_db):
        from db.repositories.library import get_scan_tracks

        with lib_db.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title) "
                    "VALUES ('t1', 'A', 'A', 'One', 'T'), ('t2', 'A', 'A', 'One', 'U')"
                )
            )

        rows = get_scan_tracks(track_ids=["t1"])

        assert [r["id"] for r in rows] == ["t1"]
        assert "duration" in rows[0]

    def test_the_plan_query_honours_the_artist_scope(self, lib_db):
        from db.repositories.library import get_scan_track_plan

        with lib_db.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title) "
                    "VALUES ('t1', 'A', 'A', 'One', 'T'), ('t2', 'B', 'B', 'Two', 'U')"
                )
            )

        assert [r["id"] for r in get_scan_track_plan(artists=["A"])] == ["t1"]
        assert get_scan_track_plan(artists=[]) == []


class TestWhichAlbumsAreWorthTheFullLoad:
    def _patch_window(self, monkeypatch, scanned: bool):
        import services.scanning.scan_history_service as shs

        monkeypatch.setattr(shs, "was_album_scanned", lambda *a, **k: scanned)

    def test_an_album_with_a_due_track_is_kept(self, monkeypatch):
        from services.popularity.stages.load_stage import _album_needs_full_load

        self._patch_window(monkeypatch, True)
        tracks = [_fresh_track("a"), _fresh_track("b", final_score=None)]

        assert _album_needs_full_load(tracks, options={"popularity_only": True}) is True

    def test_a_fresh_album_inside_its_window_is_dropped(self, monkeypatch):
        from services.popularity.stages.load_stage import _album_needs_full_load

        self._patch_window(monkeypatch, True)
        assert (
            _album_needs_full_load(
                [_fresh_track("a"), _fresh_track("b")],
                options={"popularity_only": True},
            )
            is False
        )

    def test_an_album_outside_its_window_is_kept(self, monkeypatch):
        from services.popularity.stages.load_stage import _album_needs_full_load

        self._patch_window(monkeypatch, False)
        assert (
            _album_needs_full_load(
                [_fresh_track("a"), _fresh_track("b")],
                options={"popularity_only": True},
            )
            is True
        )

    def test_a_scored_but_unrated_album_is_kept(self, monkeypatch):
        from services.popularity.stages.load_stage import _album_needs_full_load

        self._patch_window(monkeypatch, True)
        tracks = [_fresh_track("a", stars=0), _fresh_track("b", stars=0)]

        assert _album_needs_full_load(tracks, options={"popularity_only": True}) is True
