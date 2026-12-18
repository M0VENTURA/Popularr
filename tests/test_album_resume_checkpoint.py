"""Album-level resume for an interrupted artist scan.

When an artist scan stops after completing some albums, the checkpoint records
the last FULLY scanned album for that artist; resuming the artist skips its
albums up to and including that one instead of redoing the whole artist.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text


@pytest.fixture(autouse=True)
def _scan_states_table():
    from db.engine import get_engine

    with get_engine().connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS scan_states (
                scan_type VARCHAR PRIMARY KEY,
                is_running BOOLEAN DEFAULT FALSE,
                status VARCHAR DEFAULT 'idle',
                stop_requested BOOLEAN DEFAULT FALSE,
                current_artist VARCHAR,
                last_scanned_artist VARCHAR,
                extra_data TEXT DEFAULT '{}',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))
        conn.execute(text("DELETE FROM scan_states"))
        conn.commit()
    yield


def _albums():
    return [
        {"artist": "Alpha", "album": "One"},
        {"artist": "Alpha", "album": "Two"},
        {"artist": "Alpha", "album": "Three"},
        {"artist": "Beta", "album": "One"},
    ]


class TestAlbumResumeHelpers:
    def test_skips_the_resumed_artist_up_to_and_including_the_saved_album(self):
        from services.popularity.scan_stage_runner import _apply_album_resume_point

        result = _apply_album_resume_point(_albums(), "Alpha", "Two")

        assert [r["album"] for r in result] == ["Three", "One"]
        assert result[-1]["artist"] == "Beta"

    def test_an_unknown_album_starts_the_artist_from_the_top(self):
        from services.popularity.scan_stage_runner import _apply_album_resume_point

        assert _apply_album_resume_point(_albums(), "Alpha", "Gone") == _albums()

    def test_artist_matching_is_case_and_punctuation_tolerant(self):
        from services.popularity.scan_stage_runner import _apply_album_resume_point

        albums = [{"artist": "D'Artagnan", "album": "A"}, {"artist": "D'Artagnan", "album": "B"}]

        result = _apply_album_resume_point(albums, "dArtagnan", "A")

        assert [r["album"] for r in result] == ["B"]

    def test_the_checkpoint_path_prefers_the_stop_file_then_progress_file(self):
        from services.popularity.scan_stage_runner import _album_checkpoint_path

        assert _album_checkpoint_path({"stop_progress_file": "full_scan"}) == "full_scan"
        assert _album_checkpoint_path({"progress_file": "popularity_scan"}) == "popularity_scan"
        assert _album_checkpoint_path({}) is None


class TestAlbumCheckpointStorage:
    def test_save_get_and_keep_artist(self):
        from services.scanning.scan_state import (
            clear_album_scan_checkpoint,
            get_album_scan_checkpoint,
            save_album_scan_checkpoint,
            save_artist_scan_checkpoint,
        )

        save_artist_scan_checkpoint("Alpha", "full_scan")
        save_album_scan_checkpoint("Alpha", "Two", "full_scan")

        assert get_album_scan_checkpoint("full_scan") == {
            "artist": "Alpha",
            "album": "Two",
        }

        # Re-entering the same artist keeps the point.
        clear_album_scan_checkpoint("full_scan", keep_artist="Alpha")
        assert get_album_scan_checkpoint("full_scan")["album"] == "Two"

        # A different artist rolling in clears the previous artist's point.
        clear_album_scan_checkpoint("full_scan", keep_artist="Beta")
        assert get_album_scan_checkpoint("full_scan") == {}

    def test_progress_writes_do_not_wipe_the_album_point(self):
        from services.scanning.scan_state import (
            get_album_scan_checkpoint,
            save_album_scan_checkpoint,
            write_progress_with_current_artist,
        )

        save_album_scan_checkpoint("Alpha", "Two", "full_scan")
        write_progress_with_current_artist(
            "full_scan", "full_scan", True,
            current_artist="Alpha",
            extra={"status": "running", "current_item": "Alpha - Three"},
        )

        assert get_album_scan_checkpoint("full_scan") == {
            "artist": "Alpha",
            "album": "Two",
        }

    def test_clearing_the_artist_checkpoint_clears_the_album_point(self):
        from services.scanning.scan_state import (
            clear_scan_checkpoint,
            get_album_scan_checkpoint,
            save_album_scan_checkpoint,
            save_artist_scan_checkpoint,
        )

        save_artist_scan_checkpoint("Alpha", "full_scan")
        save_album_scan_checkpoint("Alpha", "Two", "full_scan")

        clear_scan_checkpoint("full_scan")

        assert get_album_scan_checkpoint("full_scan") == {}


class TestAlbumResumeTarget:
    def test_it_matches_the_resumed_artist_from_the_checkpoint(self, monkeypatch):
        from services.popularity import scan_stage_runner as runner

        monkeypatch.setattr(
            runner, "get_album_scan_checkpoint",
            lambda path=None: {"artist": "Alpha", "album": "Two"},
        )

        assert runner._album_resume_target({"resume_from": "alpha"}, "full_scan") == (
            "Alpha", "Two",
        )
        assert runner._album_resume_target({"artist_filter": "Alpha"}, "popularity_scan") == (
            "Alpha", "Two",
        )

    def test_a_different_artist_or_fresh_scan_does_not_use_the_point(self, monkeypatch):
        from services.popularity import scan_stage_runner as runner

        monkeypatch.setattr(
            runner, "get_album_scan_checkpoint",
            lambda path=None: {"artist": "Alpha", "album": "Two"},
        )

        assert runner._album_resume_target({"artist_filter": "Beta"}, "popularity_scan") == ("", "")
        assert runner._album_resume_target({}, "popularity_scan") == ("", "")
        assert runner._album_resume_target({"resume_from": "Alpha"}, None) == ("", "")
