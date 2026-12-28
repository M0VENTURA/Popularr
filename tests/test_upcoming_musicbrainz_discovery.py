"""Tests for MusicBrainz upcoming-releases GLOBAL discovery.

Verifies the fetcher can surface releases from artists NOT in the local
catalogue (the "find new MusicBrainz releases" behaviour), while still
flagging ``artist_in_collection`` correctly and persisting them into
``upcoming_releases``.
"""

from __future__ import annotations

import os
import tempfile

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from conftest import register_sqlite_regexp_replace


def test_year_precision_is_preserved_for_future_release_groups():
    """A year-only MB date must stay "2026", not become 2026-01-01."""
    from services.upcoming_releases.musicbrainz_fetcher_service import (
        _prepare_release_for_persistence,
    )

    values = _prepare_release_for_persistence(
        "Artist",
        {
            "title": "Album",
            "first_release_date": "2026",
            "primary_type": "album",
        },
        artist_in_collection=False,
    )

    assert values is not None
    assert values["release_date"] == "2026"
    assert values["release_year"] == 2026


@pytest.fixture()
def mb_fetcher_env(monkeypatch):
    """Fresh SQLite DB with upcoming_releases + tracks tables."""
    tmp = tempfile.mkdtemp()
    engine = create_engine(f"sqlite:///{os.path.join(tmp, 'test.db')}")
    register_sqlite_regexp_replace(engine)
    sess_factory = sessionmaker(bind=engine, expire_on_commit=False)

    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE upcoming_releases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist_name TEXT NOT NULL,
                album_name TEXT NOT NULL,
                release_date TEXT,
                release_year INTEGER,
                source TEXT,
                primary_type TEXT,
                artist_in_collection INTEGER DEFAULT 0,
                release_group_mbid TEXT,
                mbid_match_status TEXT,
                mbid_source TEXT,
                mbid_confidence TEXT,
                mbid_match_score REAL,
                mbid_manual_override INTEGER DEFAULT 0,
                mbid_last_checked_at TEXT,
                status TEXT,
                last_seen_at TEXT,
                updated_at TEXT,
                -- The genre labels migration 039 adds. The discovery upsert
                -- writes them, so a fixture without them fails with
                -- "table upcoming_releases has no column named …".
                musicbrainz_genres JSON,
                main_genres JSON,
                UNIQUE (artist_name, album_name, primary_type)
            )
        """))
        conn.execute(text("""
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                artist TEXT,
                album_artist TEXT,
                album TEXT
            )
        """))
        # One catalogue artist present in the library.
        conn.execute(text(
            "INSERT INTO tracks (id, artist, album_artist, album) "
            "VALUES ('t1', 'Catalogue Artist', 'Catalogue Artist', 'Existing Album')"
        ))

    class _Session:
        def __init__(self, session):
            self._session = session

        def execute(self, *args, **kwargs):
            return self._session.execute(*args, **kwargs)

        def commit(self):
            self._session.commit()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, *exc):
            if exc_type is None:
                self._session.commit()
            self._session.close()
            return False

    session = sess_factory()
    monkeypatch.setattr(
        "services.upcoming_releases.musicbrainz_fetcher_service.db_session",
        lambda *a, **kw: _Session(session),
    )
    return engine


def test_release_group_artist_extracts_credit():
    from services.upcoming_releases.musicbrainz_fetcher_service import _release_group_artist

    rg = {"artist-credit": [{"name": "Spice Girls", "joinphrase": ""}]}
    assert _release_group_artist(rg) == "Spice Girls"

    rg2 = {
        "artist-credit": [
            {"name": "Artist A", "joinphrase": " & "},
            {"name": "Artist B", "joinphrase": ""},
        ]
    }
    assert _release_group_artist(rg2) == "Artist A & Artist B"


def test_global_persist_marks_non_collection_artist(mb_fetcher_env):
    """A release from an artist NOT in the library is persisted with
    artist_in_collection=False."""
    from services.upcoming_releases.musicbrainz_fetcher_service import _persist_global_releases

    releases = [
        {
            "id": "rg-new-1",
            "title": "Brand New Album",
            "first_release_date": "2026-10-01",
            "primary_type": "album",
            "artist": "Brand New Artist",
        },
        {
            "id": "rg-cat-1",
            "title": "New Album From Collection Artist",
            "first_release_date": "2026-11-01",
            "primary_type": "album",
            "artist": "Catalogue Artist",
        },
    ]
    inserted, updated = _persist_global_releases(releases)
    assert inserted == 2
    assert updated == 0

    with mb_fetcher_env.begin() as conn:
        rows = conn.execute(text("SELECT artist_name, album_name, artist_in_collection FROM upcoming_releases")).fetchall()
        by_album = {r[1]: r for r in rows}
        assert by_album["Brand New Album"][0] == "Brand New Artist"
        assert by_album["Brand New Album"][2] == 0  # not in collection
        assert by_album["New Album From Collection Artist"][2] == 1  # in collection


class _RecordingMBClient:
    def __init__(self, results=None):
        self.queries = []
        self.results = results or []

    def search_release_groups(self, query, limit=25):
        self.queries.append(query)
        return self.results


def test_global_discovery_uses_date_buckets_and_skips_singles_by_default():
    from datetime import date

    from services.upcoming_releases.musicbrainz_fetcher_service import (
        _fetch_global_upcoming_release_groups,
    )

    client = _RecordingMBClient()
    _fetch_global_upcoming_release_groups(
        client,
        limit=30,
        minimum_date=date(2026, 12, 1),
        maximum_date=date(2027, 2, 15),
        include_singles=False,
    )

    assert len(client.queries) > 2, "the window must be split into date buckets"
    assert all("primarytype:single" not in q for q in client.queries)
    assert any("primarytype:album" in q for q in client.queries)
    assert any("primarytype:ep" in q for q in client.queries)
    assert all("firstreleasedate:[" in q for q in client.queries)


def test_global_discovery_queries_singles_when_enabled():
    from datetime import date

    from services.upcoming_releases.musicbrainz_fetcher_service import (
        _fetch_global_upcoming_release_groups,
    )

    client = _RecordingMBClient()
    _fetch_global_upcoming_release_groups(
        client,
        limit=30,
        minimum_date=date(2026, 12, 1),
        maximum_date=date(2027, 2, 15),
        include_singles=True,
    )

    assert any("primarytype:single" in q for q in client.queries)


def test_collection_discovery_hides_singles_when_disabled():
    from datetime import date

    from services.upcoming_releases.musicbrainz_fetcher_service import (
        _fetch_artist_release_groups,
    )

    client = _RecordingMBClient()
    _fetch_artist_release_groups(
        client,
        "Artist",
        50,
        date(2026, 12, 1),
        date(2027, 2, 15),
        include_singles=False,
    )
    assert len(client.queries) == 1
    assert "primarytype:album" in client.queries[0]
    assert "primarytype:ep" in client.queries[0]
    assert "primarytype:single" not in client.queries[0]

    client2 = _RecordingMBClient()
    _fetch_artist_release_groups(
        client2,
        "Artist",
        50,
        date(2026, 12, 1),
        date(2027, 2, 15),
        include_singles=True,
    )
    assert "primarytype:single" in client2.queries[0]


def test_config_toggle_default_excludes_singles(monkeypatch):
    from services.upcoming_releases import musicbrainz_fetcher_service as mf

    monkeypatch.setattr(mf, "_feature_bool", lambda key, default: default)
    assert mf._include_singles() is False


def test_global_persist_upserts_duplicate(mb_fetcher_env):
    """The same artist/album persists once (upsert), not duplicated."""
    from services.upcoming_releases.musicbrainz_fetcher_service import _persist_global_releases

    releases = [
        {
            "id": "rg-x",
            "title": "Same Album",
            "first_release_date": "2026-10-01",
            "primary_type": "album",
            "artist": "Some Artist",
        },
        {
            "id": "rg-y",
            "title": "same album",  # case-insensitive dedupe
            "first_release_date": "2026-10-15",
            "primary_type": "album",
            "artist": "some artist",
        },
    ]
    inserted, updated = _persist_global_releases(releases)
    assert inserted + updated == 2

    with mb_fetcher_env.begin() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM upcoming_releases")).scalar()
        assert count == 1
