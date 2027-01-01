"""The "only artists missing ListenBrainz data" scan option.

A track's ``listenbrainz_last_updated`` is stamped whenever ListenBrainz was
consulted and answered (including a genuine zero), so NULL means "never asked".
The option scopes the scan to the artists that still have such tracks — for the
Full Scan it iterates just those artists; for Popularity it passes them as the
scan's artist scope — and never falls back to scanning the whole library.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


# ---------------------------------------------------------------------------
# Repository query
# ---------------------------------------------------------------------------

@pytest.fixture()
def lib_db(tmp_path, monkeypatch):
    """Seed ``tracks`` and point ``db.repositories.library.db_session`` at it."""
    import db.repositories.library as library_mod
    from db.models import Track

    url = f"sqlite:///{tmp_path / 'lb.db'}"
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


def _track(conn, tid, artist, updated, *, listens=None):
    conn.execute(
        text(
            "INSERT INTO tracks (id, artist, album_artist, album, title, "
            "listenbrainz_last_updated, listenbrainz_listens) "
            "VALUES (:id, :a, :a, 'Album', 'T', :u, :l)"
        ),
        {"id": tid, "a": artist, "u": updated, "l": listens},
    )


class TestArtistsMissingListenBrainz:
    def test_returns_only_the_artists_with_unasked_tracks(self, lib_db):
        from db.repositories.library import get_artists_missing_listenbrainz

        with lib_db.begin() as conn:
            _track(conn, "t1", "Alpha", None)
            _track(conn, "t2", "Beta", "2026-12-01 00:00:00")
            _track(conn, "t3", "Gamma", None)
            _track(conn, "t4", "Gamma", "2026-12-01 00:00:00")

        assert get_artists_missing_listenbrainz() == ["Alpha", "Gamma"]

    def test_an_artist_asked_and_answered_zero_is_not_queued(self, lib_db):
        from db.repositories.library import get_artists_missing_listenbrainz

        with lib_db.begin() as conn:
            _track(conn, "t1", "Zeroed", "2026-12-01 00:00:00")

        assert get_artists_missing_listenbrainz() == []

    def test_a_track_with_listens_but_no_stamp_is_not_missing(self, lib_db):
        """⭐ Reported: artists whose tracks already have ListenBrainz counts
        were queued by the "missing ListenBrainz data only" scan.

        A count copied by the ISRC popularity sync (or a row from before the
        stamp existed) has listens with a NULL stamp — and such a track is
        frozen, so the ListenBrainz block never runs to write the stamp. It is
        not missing data.
        """
        from db.repositories.library import get_artists_missing_listenbrainz

        with lib_db.begin() as conn:
            _track(conn, "t1", "HasData", None, listens=4321)
            _track(conn, "t2", "Mixed", None, listens=100)
            _track(conn, "t3", "Mixed", None, listens=0)
            _track(conn, "t4", "TrulyMissing", None, listens=None)

        assert get_artists_missing_listenbrainz() == ["Mixed", "TrulyMissing"]


# ---------------------------------------------------------------------------
# run_popularity_mode: the flag scopes the right pipeline
# ---------------------------------------------------------------------------

def _patch_mode_env(monkeypatch, missing_artists):
    import services.scanning.pipelines.popularity_pipeline as pp
    import db.repositories.library as library_mod

    monkeypatch.setattr(
        library_mod,
        "get_artists_missing_listenbrainz",
        lambda: list(missing_artists),
    )
    monkeypatch.setattr(pp, "get_scan_progress_path", lambda _t: "progress.json")
    monkeypatch.setattr(pp, "write_progress_with_current_artist", lambda *a, **k: None)
    monkeypatch.setattr(pp, "is_stop_requested", lambda _p: False)
    monkeypatch.setattr(pp, "record_scan", lambda *a, **k: None)
    monkeypatch.setattr(pp, "log_unified", lambda *a, **k: None)
    return pp


class TestPopularityModeScopesTheArtists:
    def test_popularity_mode_passes_the_missing_artists_as_scope(self, monkeypatch):
        pp = _patch_mode_env(monkeypatch, ["Alpha", "Gamma"])
        seen: dict = {}

        def _fake_scan(**kwargs):
            seen.update(kwargs)
            return True

        monkeypatch.setattr(pp, "run_popularity_scan", _fake_scan)

        pp.run_popularity_mode(mode="popularity", missing_lb_only=True)

        assert seen.get("artists") == ["Alpha", "Gamma"]
        assert seen.get("popularity_only") is True

    def test_without_the_flag_no_artist_scope_is_sent(self, monkeypatch):
        pp = _patch_mode_env(monkeypatch, ["Alpha"])
        seen: dict = {}

        def _fake_scan(**kwargs):
            seen.update(kwargs)
            return True

        monkeypatch.setattr(pp, "run_popularity_scan", _fake_scan)

        pp.run_popularity_mode(mode="popularity")

        assert "artists" not in seen

    def test_full_scan_passes_the_missing_artists_to_the_artist_loop(
        self, monkeypatch
    ):
        pp = _patch_mode_env(monkeypatch, ["Alpha", "Gamma"])
        seen: dict = {}

        def _fake_full(**kwargs):
            seen.update(kwargs)

        monkeypatch.setattr(pp, "_run_full_scan_as_artist_pipeline", _fake_full)

        pp.run_popularity_mode(mode="all", missing_lb_only=True)

        assert seen.get("artists") == ["Alpha", "Gamma"]


class TestFullScanIteratesOnlyTheGivenArtists:
    def test_an_explicit_artist_list_replaces_get_all_artists(self, monkeypatch):
        import services.scanning.pipelines.popularity_pipeline as pp
        import services.scanning.pipeline as pipeline_mod

        calls: list = []

        def _fake_run(artist, force=False, progress_callback=None, **kwargs):
            calls.append(artist)

        monkeypatch.setattr(
            pp,
            "get_all_artists",
            lambda: (_ for _ in ()).throw(
                AssertionError("get_all_artists must not be called with a scope")
            ),
        )
        monkeypatch.setattr(pipeline_mod, "run_artist_scan_pipeline", _fake_run)
        monkeypatch.setattr(pp, "run_artist_scan_pipeline", _fake_run)
        monkeypatch.setattr(pp, "get_scan_progress_path", lambda _t: "progress.json")
        monkeypatch.setattr(pp, "write_progress_with_current_artist", lambda *a, **k: None)
        monkeypatch.setattr(pp, "is_stop_requested", lambda _p: False)
        monkeypatch.setattr(pp, "record_scan", lambda *a, **k: None)
        monkeypatch.setattr(pp, "log_unified", lambda *a, **k: None)

        pp._run_full_scan_as_artist_pipeline(artists=["Alpha"])

        assert calls == ["Alpha"]


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_the_api_route_reads_and_forwards_the_flag():
    routes_dir = Path(__file__).resolve().parent.parent / "routes"
    api_src = (routes_dir / "scan_routes" / "api.py").read_text(encoding="utf-8")
    schema_src = (routes_dir / "schemas.py").read_text(encoding="utf-8")

    assert 'raw.get("missing_lb_only"' in api_src
    assert "missing_lb_only=missing_lb_only" in api_src
    assert "missing_lb_only: bool" in schema_src


def test_scan_sheet_exposes_the_missing_lb_option_and_sends_it():
    template = (
        Path(__file__).resolve().parent.parent
        / "test_site" / "templates" / "components" / "_scan_modal.html"
    ).read_text(encoding="utf-8")
    script = (
        Path(__file__).resolve().parent.parent
        / "test_site" / "static" / "js" / "ui" / "scan-modal.js"
    ).read_text(encoding="utf-8")

    assert 'id="scanMissingLbOnly"' in template
    assert "Only artists missing ListenBrainz data" in template
    assert "scanMissingLbOnly" in script
    assert "missing_lb_only" in script
