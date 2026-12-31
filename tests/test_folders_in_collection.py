"""Folders already in the collection: badge + safe auto-delete.

Reported: "I also have all of these files in the matched & unmatched. Many of
them are tracks that already exist in the collection. Are these ever rechecked
against the queue items or items already existing to be deleted? So they dont
stay in the folder"

``status === 'matched'`` only consulted queue-import bookkeeping
(``download_queue.matched_file_path``), ``folder_matches`` and tracked
releases — never the ``tracks`` table. A re-download of an owned album was
listed forever.

The new verdict requires EVERY audio file to map to a library track, by exact
path OR by the same (artist, album) + normalised title. Only then does the
cleanup delete the folder.
"""

from __future__ import annotations

import os
import tempfile

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def library_env(monkeypatch):
    """Fresh SQLite DB with a ``tracks`` table, wired into the service."""
    tmp = tempfile.mkdtemp()
    engine = create_engine(f"sqlite:///{os.path.join(tmp, 'library.db')}")
    sess_factory = sessionmaker(bind=engine, expire_on_commit=False)

    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                artist TEXT,
                album_artist TEXT,
                album TEXT,
                title TEXT,
                file_path TEXT
            )
        """))

    class _Session:
        def __init__(self, session):
            self._session = session

        def execute(self, *args, **kwargs):
            return self._session.execute(*args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, *exc):
            if exc_type is not None:
                self._session.rollback()
            self._session.commit()
            return False

    session = sess_factory()
    monkeypatch.setattr(
        "services.downloads.download_folder_service.db_session",
        lambda *a, **kw: _Session(session),
    )
    return engine


def _insert_track(engine, track_id, artist, album, title, file_path,
                  album_artist=None):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tracks (id, artist, album_artist, album, title, file_path) "
                "VALUES (:id, :artist, :album_artist, :album, :title, :file_path)"
            ),
            {
                "id": track_id,
                "artist": artist,
                "album_artist": album_artist,
                "album": album,
                "title": title,
                "file_path": file_path,
            },
        )


def test_library_index_is_cached_until_invalidated(library_env):
    from services.downloads import download_folder_service as svc

    _insert_track(library_env, "t1", "Artist", "Album", "Song One", "/music/a.flac")
    first = svc._library_index()
    assert os.path.normpath("/music/a.flac") in first["paths"]

    _insert_track(library_env, "t2", "Artist", "Album", "Song Two", "/music/b.flac")
    cached = svc._library_index()
    assert os.path.normpath("/music/b.flac") not in cached["paths"], (
        "the second call within the TTL must reuse the cached index"
    )

    svc.invalidate_library_index()
    fresh = svc._library_index()
    assert os.path.normpath("/music/b.flac") in fresh["paths"]


def test_library_index_collects_paths_and_album_titles(library_env):
    from services.downloads import download_folder_service as svc

    _insert_track(library_env, "t1", "Artist", "Album", "Song One", "/music/a.flac")
    _insert_track(library_env, "t2", "Artist", "Album", "Song Two", "/music/b.flac")
    # The album artist wins over a per-track credit.
    _insert_track(
        library_env, "t3", "Track Credit", "Album", "Song Three", "/music/c.flac",
        album_artist="Album Artist",
    )

    index = svc._library_index()

    assert os.path.normpath("/music/a.flac") in index["paths"]
    assert "song one" in index["album_titles"][("artist", "album")]
    assert "song two" in index["album_titles"][("artist", "album")]
    assert "song three" in index["album_titles"][("album artist", "album")]


def test_exact_path_is_enough(library_env):
    from services.downloads import download_folder_service as svc

    folder = os.path.join(tempfile.mkdtemp(), "folder")
    first = os.path.join(folder, "01 - Song One.flac")
    second = os.path.join(folder, "02 - Song Two.flac")
    _insert_track(library_env, "t1", "Artist", "Album", "Song One", first)
    _insert_track(library_env, "t2", "Artist", "Album", "Song Two", second)

    audio = [
        {"name": "01 - Song One.flac", "is_audio": True},
        {"name": "02 - Song Two.flac", "is_audio": True},
    ]
    in_library, count = svc._folder_is_in_library(folder, "folder", audio, svc._library_index())

    assert in_library is True
    assert count == 2
    assert all(f["in_library"] for f in audio)


def test_album_and_normalised_title_is_enough_even_at_another_path(library_env):
    from services.downloads import download_folder_service as svc

    _insert_track(library_env, "t1", "Artist", "Album", "Song One", "/music/old/a.flac")
    _insert_track(library_env, "t2", "Artist", "Album", "Song Two", "/music/old/b.flac")

    folder = os.path.join(tempfile.mkdtemp(), "folder")
    audio = [
        {"name": "01 - One.flac", "title": "Song One", "artist": "Artist",
         "album": "Album", "is_audio": True},
        {"name": "02 - Two.flac", "title": "Song Two", "artist": "Artist",
         "album": "Album", "is_audio": True},
    ]
    in_library, count = svc._folder_is_in_library(
        folder, "Artist - Album", audio, svc._library_index()
    )

    assert in_library is True
    assert count == 2


def test_a_different_track_keeps_the_folder(library_env):
    from services.downloads import download_folder_service as svc

    _insert_track(library_env, "t1", "Artist", "Album", "Song One", "/music/a.flac")
    _insert_track(library_env, "t2", "Artist", "Album", "Song Two", "/music/b.flac")

    folder = os.path.join(tempfile.mkdtemp(), "folder")
    audio = [
        {"name": "01.flac", "title": "Song One", "artist": "Artist",
         "album": "Album", "is_audio": True},
        {"name": "02.flac", "title": "Song Three", "artist": "Artist",
         "album": "Album", "is_audio": True},
    ]
    in_library, count = svc._folder_is_in_library(
        folder, "Artist - Album", audio, svc._library_index()
    )

    assert in_library is False
    assert count == 1


def test_auto_delete_removes_only_the_fully_owned_folder(tmp_path, monkeypatch):
    from services.downloads import download_folder_service as svc

    downloads = tmp_path / "downloads"
    owned = downloads / "Owned"
    other = downloads / "Other"
    owned.mkdir(parents=True)
    other.mkdir(parents=True)
    (owned / "01 - Song One.flac").write_bytes(b"x")
    (owned / "02 - Song Two.flac").write_bytes(b"x")
    (owned / "cover.jpg").write_bytes(b"x")
    (other / "01 - Something Else.flac").write_bytes(b"x")
    (other / "02 - Song Two.flac").write_bytes(b"x")

    library = {
        "paths": set(),
        "album_titles": {("artist", "album"): {"song one", "song two"}},
    }

    monkeypatch.setattr(svc, "resolve_downloads_dir", lambda: str(downloads))
    monkeypatch.setattr(
        svc, "resolve_original_archive_dir", lambda: str(tmp_path / "archive")
    )
    monkeypatch.setattr(svc, "_tracked_monitoring_folders", lambda: set())
    monkeypatch.setattr(svc, "_imported_source_paths", lambda: set())
    monkeypatch.setattr(svc, "_library_index", lambda: library)
    monkeypatch.setattr(
        svc,
        "_iter_matched_folder_candidates",
        lambda *a, **k: [(str(owned), "Owned"), (str(other), "Other")],
    )

    def metadata(folder, name):
        title = "Song One" if "Song One" in name else (
            "Song Two" if "Song Two" in name else "Something Else"
        )
        return {"artist": "Artist", "album": "Album", "title": title}

    monkeypatch.setattr(svc, "_cached_audio_metadata", metadata)

    deleted = svc.auto_delete_imported_folders()

    assert deleted == 1
    assert not owned.exists(), "a fully-owned folder must be freed"
    assert other.exists(), "a folder with an unowned track must be kept"
