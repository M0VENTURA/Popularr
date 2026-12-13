"""Album freshness: database stamps vs the physical files' mtimes.

The comparison backs the album page's Force dialog and the scan's skip gate:
a file edited outside Popularr is newer than every DB stamp, so the album must
not be skipped just because its rows look complete.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from db.engine import db_session
from services.metadata.album_freshness_service import (
    album_files_changed_since_scan,
    album_freshness,
)

DB_TIME = datetime(2026, 1, 1, 12, 0, 0)


@pytest.fixture(autouse=True)
def _ensure_schema(db_session):
    """Create the tracks table (the fixture is the house setup seam)."""
    return db_session


@pytest.fixture(autouse=True)
def _no_scan_state(monkeypatch):
    """Keep this module from touching the global album_scan_state cache.

    The per-track ``file_tags_synced_at`` stamp is the reference these tests
    exercise; loading the projection table here would also flip the
    module-level "table missing" flag for later suites on the SQLite engine.
    """
    monkeypatch.setattr(
        "services.metadata.album_freshness_service._album_scan_reference",
        lambda artist, album: None,
    )


def _seed(tmp_path, *, offset_seconds: int, artist: str, album: str) -> str:
    path = tmp_path / "01 Song.flac"
    path.write_bytes(b"not really audio")
    mtime = (
        DB_TIME + timedelta(seconds=offset_seconds)
    ).replace(tzinfo=timezone.utc).timestamp()
    os.utime(path, (mtime, mtime))

    with db_session() as session:
        session.execute(
            text(
                "DELETE FROM tracks WHERE LOWER(COALESCE(album, '')) = LOWER(:album)"
            ),
            {"album": album},
        )
        session.execute(
            text(
                "INSERT INTO tracks "
                "(id, title, artist, album_artist, album, file_path, "
                " file_tags_synced_at) "
                "VALUES (:id, 'Song', :artist, :artist, :album, :path, :stamp)"
            ),
            {
                "id": f"t-{artist}-{album}",
                "artist": artist,
                "album": album,
                "path": str(path),
                "stamp": DB_TIME,
            },
        )
        session.commit()
    return str(path)


def test_a_newer_file_is_detected_as_changed(tmp_path):
    _seed(tmp_path, offset_seconds=60, artist="Fresh Artist", album="Fresh Album")

    result = album_freshness("Fresh Artist", "Fresh Album")

    assert result["files_checked"] == 1
    assert result["files_changed"] is True
    assert result["newest_file_mtime"]


def test_an_older_file_is_not_changed(tmp_path):
    _seed(tmp_path, offset_seconds=-60, artist="Old Artist", album="Old Album")

    result = album_freshness("Old Artist", "Old Album")

    assert result["files_checked"] == 1
    assert result["files_changed"] is False


def test_a_file_inside_the_tolerance_is_not_changed(tmp_path):
    _seed(tmp_path, offset_seconds=1, artist="Tolerance Artist", album="Tolerance Album")

    assert album_freshness("Tolerance Artist", "Tolerance Album")["files_changed"] is False


def test_no_readable_files_is_not_changed():
    result = album_freshness("Missing Artist", "Missing Album")
    assert result["files_checked"] == 0
    assert result["files_changed"] is False


# ---------------------------------------------------------------------------
# The scan-gate helper works from the loaded track rows (no DB read needed).
# ---------------------------------------------------------------------------


def test_the_scan_gate_sees_a_newer_file(tmp_path):
    path = _seed(
        tmp_path, offset_seconds=60, artist="Gate Artist", album="Gate Album"
    )

    changed, detail = album_files_changed_since_scan(
        [{"file_path": path, "file_tags_synced_at": DB_TIME}],
        artist="Gate Artist",
        album="Gate Album",
    )

    assert changed is True
    assert "newer" in detail["reason"]


def test_the_scan_gate_ignores_an_older_file(tmp_path):
    path = _seed(
        tmp_path, offset_seconds=-60, artist="Calm Artist", album="Calm Album"
    )

    changed, _detail = album_files_changed_since_scan(
        [{"file_path": path, "file_tags_synced_at": DB_TIME}],
        artist="Calm Artist",
        album="Calm Album",
    )

    assert changed is False


def test_the_scan_gate_fails_open_without_readable_files():
    changed, detail = album_files_changed_since_scan(
        [{"file_path": "/does/not/exist.flac", "file_tags_synced_at": DB_TIME}],
    )
    assert changed is False
    assert "no readable files" in detail["reason"]
