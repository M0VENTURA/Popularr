"""The album save's ORCHESTRATION, as a service.

``routes/ui_routes.album_detail`` used to own the order the save runs in: the
MusicBrainz backfill, the database phase's deadline, the file phase call and the
phase-timing log. That is not routing, so it moved to
``services/albums/album_save_coordinator.py`` and the handler is left with
parse → context → ``save()`` → flashes/redirect.

What is pinned here:

* the ORDER (backfill → database → file) and that each phase gets the values the
  previous one produced;
* that the MusicBrainz values ride into the database phase on a COPY, so the
  caller's context still says what the request parsed;
* that a deadline expiry is REPORTED (``db_abandoned``) and does not run the
  file phase — the response must never claim writes it did not confirm;
* that the route-owned seams (``AlbumSaveCoordinatorHooks``) are the callables
  actually used.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from services.albums import album_save_coordinator as coordinator
from services.albums.album_save_contract import AlbumSaveResult
from services.albums.album_save_coordinator import (
    AlbumSaveCoordinator,
    AlbumSaveCoordinatorHooks,
    AlbumSaveOutcome,
    run_album_save,
)
from services.albums.album_save_file_phase import AlbumFilePhaseResult
from services.albums.album_save_service import AlbumSaveContext


def _track(track_id: str = "t1", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": track_id,
        "title": "Song",
        "artist": "Madball",
        "album": "Album",
        "album_artist": "Madball",
        "file_path": f"/music/Madball/Album/{track_id}.flac",
        "musicbrainz_album_mbid": "old-release",
    }
    row.update(over)
    return row


def _context(**over: Any) -> AlbumSaveContext:
    base: dict[str, Any] = {
        "tracks": [_track()],
        "artist_name": "Madball",
        "album_name": "Album",
        "album_mbid": "new-release",
        "album_type": "album",
        "release_values": {"releasestatus": "Official", "releasecountry": "US"},
    }
    base.update(over)
    return AlbumSaveContext(**base)


class _Phases:
    """The three collaborators, recording what they were handed."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.backfill_result: dict[str, Any] = {
            "albumartist_mbid": "artist-mbid",
            "albumtype": "album+live",
            "albumstatus": "Official",
            "releasecountry": "US",
            "originalyear": "1980",
            "track_map": {"rec-1": {"writer": "Someone"}},
        }
        self.db_result = AlbumSaveResult(updated_count=2)
        self.file_result = AlbumFilePhaseResult(tracks=2, file_synced=True)

    def backfill(self, album_mbid, album_type, release_values):  # noqa: ANN001
        self.calls.append(("backfill", (album_mbid, album_type, release_values)))
        return self.backfill_result

    def db_phase(self, context, hooks):  # noqa: ANN001
        self.calls.append(("db", context))
        self.db_hooks_seen = hooks
        return self.db_result

    async def file_phase(self, context, *, hooks=None):  # noqa: ANN001
        self.calls.append(("file", context))
        self.file_hooks_seen = hooks
        return self.file_result

    def hooks(self, **overrides) -> AlbumSaveCoordinatorHooks:
        values = dict(
            fetch_mb_backfill=self.backfill,
            run_db_phase=self.db_phase,
            run_file_phase=self.file_phase,
        )
        values.update(overrides)
        return AlbumSaveCoordinatorHooks(**values)


class TestTheOrder:
    async def test_backfill_then_database_then_files(self):
        phases = _Phases()
        outcome = await run_album_save(_context(), phases.hooks())

        assert [name for name, _ in phases.calls] == ["backfill", "db", "file"]
        assert isinstance(outcome, AlbumSaveOutcome)
        assert outcome.db is phases.db_result
        assert outcome.file is phases.file_result
        assert outcome.db_abandoned is False

    async def test_the_backfill_runs_only_when_the_release_changed(self):
        phases = _Phases()
        await run_album_save(
            _context(album_mbid="old-release"),
            phases.hooks(),
        )

        assert [name for name, _ in phases.calls] == ["db", "file"], (
            "re-fetching the SAME release costs two throttled MB calls per edit"
        )

    async def test_the_backfill_query_is_the_one_the_request_parsed(self):
        phases = _Phases()
        await run_album_save(_context(), phases.hooks())

        album_mbid, album_type, release_values = phases.calls[0][1]
        assert (album_mbid, album_type) == ("new-release", "album")
        assert release_values["releasestatus"] == "Official"


class TestTheMusicBrainzValuesReachTheDatabasePhase:
    async def test_merged_values_are_handed_over(self):
        phases = _Phases()

        class _Capture(_Phases):
            def db_phase(self, context, hooks):  # noqa: ANN001
                self.calls.append(("db", context))
                return self.db_result

        phases = _Capture()
        await run_album_save(_context(), phases.hooks())

        db_context = phases.calls[1][1]
        assert db_context.mb_albumartist_mbid == "artist-mbid"
        assert db_context.mb_albumtype == "album+live"
        assert db_context.mb_albumstatus == "Official"
        assert db_context.mb_releasecountry == "US"
        assert db_context.mb_originalyear == "1980"
        assert db_context.mb_track_map == {"rec-1": {"writer": "Someone"}}

    async def test_the_callers_context_is_not_mutated(self):
        """The record says what the REQUEST parsed; the phase gets a copy."""
        context = _context()
        await run_album_save(context, _Phases().hooks())

        assert context.mb_albumartist_mbid == ""
        assert context.mb_track_map == {}

    async def test_a_timed_out_backfill_still_saves_the_form_values(self, monkeypatch):
        monkeypatch.setattr(coordinator, "MB_BACKFILL_DEADLINE_SECONDS", 0.01)
        phases = _Phases()

        def _slow(*_a):
            import time as _time

            _time.sleep(0.2)
            return phases.backfill_result

        outcome = await run_album_save(
            _context(), phases.hooks(fetch_mb_backfill=_slow)
        )

        assert outcome.db is phases.db_result, "a lost enrichment must not lose the save"
        assert outcome.mb_albumartist_mbid == "", (
            "a timed-out backfill must fall back to the form's values"
        )


class TestTheFilePhaseInputs:
    async def test_it_receives_the_database_counters(self):
        phases = _Phases()
        await run_album_save(_context(), phases.hooks())

        file_context = phases.calls[2][1]
        assert file_context.updated_count == 2
        assert file_context.file_jobs == phases.db_result.file_jobs
        assert file_context.cover_url == ""
        assert file_context.save_started is not None, (
            "the disk budget is measured from the save's start"
        )

    async def test_it_uses_the_target_names_for_a_rename(self):
        phases = _Phases()
        await run_album_save(
            _context(new_artist="New Artist", new_title="New Album"), phases.hooks()
        )

        file_context = phases.calls[2][1]
        assert (file_context.artist_name, file_context.album_name) == (
            "Madball", "Album",
        ), "the album_art row is keyed by the names AS SAVED"
        assert (file_context.target_artist, file_context.target_album) == (
            "New Artist", "New Album",
        )


class TestTheAbandonedDatabasePhase:
    async def test_it_is_reported_and_the_file_phase_does_not_run(self, monkeypatch):
        monkeypatch.setattr(coordinator, "DB_PHASE_MIN_SECONDS", 0.01)
        monkeypatch.setattr(coordinator, "SAVE_TOTAL_BUDGET_SECONDS", 0.01)
        phases = _Phases()

        def _slow(_context, _hooks):
            import time as _time

            _time.sleep(0.2)
            return AlbumSaveResult(updated_count=99)

        outcome = await run_album_save(
            _context(), phases.hooks(run_db_phase=_slow)
        )

        assert outcome.db_abandoned is True
        assert outcome.db.updated_count == 0, (
            "the half-result must not be read as a completed save"
        )
        assert "file" not in [name for name, _ in phases.calls], (
            "the file phase must not run after the database half was abandoned"
        )


class TestTheHooksStayTheCallablesUsed:
    async def test_the_route_supplied_hooks_are_reached(self):
        """A patch on ``routes.ui_routes`` must still intercept every phase."""
        phases = _Phases()
        db_hooks = object()
        file_hooks = object()

        await run_album_save(
            _context(),
            phases.hooks(db_hooks=db_hooks, file_hooks=file_hooks),
        )

        assert phases.db_hooks_seen is db_hooks, (
            "the database phase got the coordinator's defaults, not the route's "
            "writers — a monkeypatched upsert_tracks_bulk would be bypassed"
        )
        assert phases.file_hooks_seen is file_hooks, (
            "the file phase got the coordinator's defaults, not the route's "
            "tag-writer primitives"
        )

    async def test_the_convenience_entry_point_matches_the_class(self):
        phases = _Phases()
        through_class = await AlbumSaveCoordinator(phases.hooks()).save(_context())
        phases_again = _Phases()
        through_function = await run_album_save(_context(), phases_again.hooks())

        assert through_class.db.updated_count == through_function.db.updated_count
