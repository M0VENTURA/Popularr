"""A completed save must retire the album page's "pending" badge.

``metadata_dirty_for_navidrome`` drives that badge. It was cleared only by a
full Navidrome import, so every saved album stayed "pending" indefinitely —
the reported "all the albums I'm updated are showing Pending, but not removing
the pending once the save has completed".
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(autouse=True)
def _empty_tracks(db_session):
    db_session.execute(text("DELETE FROM tracks"))
    db_session.commit()


def _seed(db_session, track_id: str, *, dirty: bool = True):
    db_session.execute(
        text("""
            INSERT INTO tracks (
                id, artist, album, album_artist, file_path,
                local_tags_written_at, metadata_dirty_for_navidrome
            ) VALUES (
                :id, 'Korn', 'Greatest Hits', 'Korn', :path,
                CURRENT_TIMESTAMP, :dirty
            )
            ON CONFLICT DO NOTHING
        """),
        {
            "id": track_id,
            "path": f"/music/Korn/Greatest Hits/{track_id}.mp3",
            "dirty": dirty,
        },
    )
    db_session.commit()


def _row(db_session, track_id: str) -> dict:
    row = db_session.execute(
        text(
            "SELECT metadata_dirty_for_navidrome, local_tags_written_at "
            "FROM tracks WHERE id = :id"
        ),
        {"id": track_id},
    ).fetchone()
    return {"dirty": bool(row[0]), "stamped": row[1] is not None}


def test_a_finished_save_clears_the_pending_flag(db_session):
    from services.scanning.reconciliation import confirm_local_writes

    _seed(db_session, "t1")

    assert confirm_local_writes(["t1"]) == 1
    db_session.expire_all()

    got = _row(db_session, "t1")
    assert got["dirty"] is False, "the badge would stay 'pending'"
    assert got["stamped"] is True, (
        "local_tags_written_at must survive: the import's freshness gate uses it"
    )


def test_the_disk_phase_clears_only_the_files_it_wrote():
    # The disk phase moved to services/albums/album_save_file_phase.py, and the
    # route's delegating ``_run_album_file_sync_phases`` seam was removed with
    # it, so the "pending" clear is read from the module that performs it.
    import services.albums.album_save_file_phase as file_phase

    source = inspect.getsource(file_phase.run_album_file_sync_phases)
    assert "confirm_local_writes" in source
    assert "written_track_ids" in source
    assert "if ok and job" in source, (
        "only the files whose write succeeded may leave the pending state"
    )
    assert "rescanned and file_failures == 0" not in source, (
        "one failed file or a deferred rescan must not leave every other row "
        "pending forever"
    )


def test_the_scan_also_retires_a_pending_row_it_verified():
    """A scan that read the file and matched (or filled) it is confirmation."""
    import services.metadata.album_tag_sync_service as sync

    source = inspect.getsource(sync)
    assert "confirm_local_writes" in source
    assert "_failed_ids" in source, (
        "a failed tag write must keep the pending flag — otherwise the badge "
        "disappears while the file still holds the old values"
    )


def test_the_import_still_rescans_after_a_recent_local_write():
    """Clearing the flag must not let a stale Navidrome index be imported."""
    from services.scanning.pipelines import navidrome_pipeline

    source = inspect.getsource(navidrome_pipeline.sync_remote_navidrome_before_import)
    assert "latest_local_tag_write_epoch" in source
    assert "local_write_unimported" in source, (
        "the dirty flag is no longer the only reason to scan; recent local "
        "writes must force the same freshness check"
    )


def test_an_abandoned_database_phase_still_queues_the_file_writes(monkeypatch):
    """A save that gives up waiting for the DB must still finish its disk half.

    The database phase marks every saved row ``metadata_dirty_for_navidrome``.
    When it exceeded its budget the coordinator returned BEFORE the disk phase,
    so ``confirm_local_writes`` never ran and the album page showed every track
    as "pending" forever (reported for a 99-track album). The disk half must run
    once the worker commits, which writes the tags AND clears the badge.
    """
    import asyncio
    import threading

    from services.albums import album_save_coordinator as co
    from services.albums.album_save_contract import AlbumSaveResult
    from services.albums.album_save_service import AlbumSaveContext
    import services.metadata.album_file_sync_service as afs

    enqueued: dict = {}

    def _fake_enqueue(*, artist, album, payload, reason="album save"):
        enqueued.update(artist=artist, album=album, payload=payload, reason=reason)
        return {"queued": True}

    monkeypatch.setattr(afs, "enqueue_album_file_sync", _fake_enqueue)
    # Collapse both budgets so the await times out immediately.
    monkeypatch.setattr(co, "DB_PHASE_MIN_SECONDS", 0.05)
    monkeypatch.setattr(co, "SAVE_TOTAL_BUDGET_SECONDS", 0.05)

    release = threading.Event()

    def _slow_db(_context, _hooks):
        release.wait(5.0)
        result = AlbumSaveResult()
        result.updated_count = 1
        result.file_jobs = [("t1", {"id": "t1"}, {"id": "t1"}, False)]
        return result

    context = AlbumSaveContext(
        artist_name="Various Artists",
        album_name="Triple J's Hottest 100 (1995)",
        tracks=[{"id": "t1"}],
    )
    coordinator = co.AlbumSaveCoordinator(
        co.AlbumSaveCoordinatorHooks(run_db_phase=_slow_db)
    )

    async def _run():
        outcome = await coordinator.save(context)
        assert outcome.db_abandoned is True
        release.set()  # let the worker "commit"
        for _ in range(100):
            await asyncio.sleep(0.02)
            if enqueued:
                break
        return outcome

    asyncio.run(_run())

    assert enqueued["artist"] == "Various Artists"
    assert enqueued["album"] == "Triple J's Hottest 100 (1995)"
    assert enqueued["payload"]["file_jobs"][0][0] == "t1"
    assert enqueued["payload"]["should_rescan"] is True
    assert enqueued["reason"] == "abandoned album save"


def test_the_abandoned_helper_is_wired_into_the_timeout_branch():
    """The timeout branch must await a SHIELDED task and register the callback.

    ``asyncio.wait_for(asyncio.to_thread(...))`` threw the worker's result away
    on timeout, so a fix that only changed the log could never queue the disk
    phase. This pins the shape that makes the result recoverable.
    """
    from services.albums import album_save_coordinator as co

    source = inspect.getsource(co.AlbumSaveCoordinator.save)
    assert "asyncio.shield(_db_task)" in source
    assert "add_done_callback(_finish_abandoned)" in source
    assert "_enqueue_file_sync_after_abandon(" in source

