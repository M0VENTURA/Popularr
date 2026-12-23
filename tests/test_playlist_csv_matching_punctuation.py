"""Playlist CSV matches must survive punctuation in artist names.

Reported from the Playlist Downloads import: the Gothic Intimate Metal playlist
reported these as missing even though the collection held them:

* Mono Inc. — In My Heart (unplugged live)
* Caligula’s Horse — Firelight
* Caligula’s Horse — Autumn

``normalize_artist`` removes the trailing period from ``Mono Inc.`` and turns
the curly apostrophe in ``Caligula’s Horse`` into a space, but the SQL artist
predicate compared that normalized value against the raw stored credit.  The
normalized fallback below must find both the plain and parenthetical versions.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session
from db.repositories.tracks import find_library_track


@pytest.fixture(autouse=True)
def _wipe_tracks():
    def _wipe() -> None:
        with db_session() as session:
            session.execute(text("DELETE FROM tracks"))

    _wipe()
    yield
    _wipe()


def _seed(
    track_id: str,
    *,
    title: str,
    artist: str,
    album: str,
) -> None:
    with db_session() as session:
        session.execute(
            text(
                "INSERT INTO tracks (id, title, artist, album, album_artist, file_path) "
                "VALUES (:id, :title, :artist, :album, :album_artist, :file_path)"
            ),
            {
                "id": track_id,
                "title": title,
                "artist": artist,
                "album": album,
                "album_artist": artist,
                "file_path": f"/music/{artist}/{album}/{track_id}.flac",
            },
        )
        session.commit()


def test_trailing_period_artist_and_parenthetical_title_match():
    _seed(
        "t1",
        title="In My Heart",
        artist="Mono Inc.",
        album="Temple of the Torn",
    )
    _seed(
        "t2",
        title="In My Heart (unplugged live)",
        artist="Mono Inc.",
        album="Temple of the Torn",
    )

    found = find_library_track(
        artist="Mono Inc.",
        title="In My Heart (unplugged live)",
        album=None,
        strict_album=False,
    )

    assert found is not None
    assert found["id"] == "t2"


def test_curly_apostrophe_artist_matches_plain_titles():
    _seed(
        "t3",
        title="Firelight",
        artist="Caligula’s Horse",
        album="Bloom",
    )
    _seed(
        "t4",
        title="Autumn",
        artist="Caligula’s Horse",
        album="Rise Radiant",
    )

    firelight = find_library_track(
        artist="Caligula’s Horse",
        title="Firelight",
        album=None,
        strict_album=False,
    )
    autumn = find_library_track(
        artist="Caligula’s Horse",
        title="Autumn",
        album=None,
        strict_album=False,
    )

    assert firelight is not None and firelight["id"] == "t3"
    assert autumn is not None and autumn["id"] == "t4"
