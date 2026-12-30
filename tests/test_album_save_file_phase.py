"""The album save's FILE / COVER / DISK phase, as a service.

``routes/ui_routes.album_detail`` used to own this phase inline. It now hands a
:class:`services.albums.album_save_file_phase.AlbumFilePhaseContext` over and
gets an :class:`AlbumFilePhaseResult` back, which is what makes the phase
testable without a request, an app context or a real disk.

What is pinned here:

* the RESULT boundary — ``file_failures`` / ``tags_written`` / ``file_synced`` /
  ``backgrounded`` / ``abandoned`` / the cover outcomes are what the route's
  flashes read, so they must mean exactly one thing each;
* the SELECTION of the inline path vs the background service (the threshold,
  and the fail-safe direction when the queue refuses the job);
* the DISK BUDGET arithmetic (what is LEFT of the save's total, floored and
  capped);
* that the writer seams the route owns (and its tests patch) are the ones
  actually called.
"""

from __future__ import annotations

import asyncio
import pytest

from services.albums import album_save_file_phase as phase
from services.albums.album_save_file_phase import (
    AlbumFilePhaseContext,
    AlbumFilePhaseHooks,
    AlbumFilePhaseResult,
    inline_disk_budget,
    run_album_file_phase,
    run_album_file_sync_phases,
    write_album_track_file_tags,
    write_album_track_files_bounded,
)


def _jobs(count: int):
    return [(f"t{i}", {"id": f"t{i}"}, {"id": f"t{i}"}, False) for i in range(count)]


@pytest.fixture(autouse=True)
def _library_file_writes_enabled(monkeypatch):
    import helpers.config_helpers as ch

    monkeypatch.setattr(
        ch,
        "get_metadata_update_config",
        lambda: {
            "update_on_files": {
                "album_name": True,
                "year": True,
                "album_artist": True,
                "genres": True,
                "cover_art": True,
                "lyrics": True,
            }
        },
    )


def _payload(*, tracks: int = 2, cover: bool = False, rescan: bool = True):
    return {
        "file_jobs": _jobs(tracks),
        "album_artist": "Portishead",
        "album": "Dummy",
        "cover_bytes": b"cover" if cover else None,
        "cover_mime": "image/png",
        "should_rescan": rescan,
    }


class _Recorder:
    """Hooks that record what the phase asked them to do."""

    def __init__(self, *, ok: bool = True, writer_error: Exception | None = None):
        self.tags: list[tuple[str, dict]] = []
        self.cover_calls: list[tuple[str, str, str]] = []
        self.writes: list[tuple] = []
        self.ok = ok
        self.writer_error = writer_error
        self.background_config = {"enabled": False, "track_threshold": 0}

    # ── the tag writer's primitives ──────────────────────────────────────
    def resolve(self, path):  # noqa: ANN001
        return f"/music/{path}" if path else None

    def build(self, payload):  # noqa: ANN001
        return {"title": "y"}

    def write(self, path, tags, **_kwargs):  # noqa: ANN001
        self.tags.append((str(path), dict(tags)))
        if self.writer_error:
            raise self.writer_error
        return self.ok

    # ── the cover primitives ─────────────────────────────────────────────
    def cover(self, url, album_mbid, album_rg_mbid):  # noqa: ANN001
        self.cover_calls.append((url, album_mbid, album_rg_mbid))
        return b"image", "image/png"

    # ── the runner the phase should reach ───────────────────────────────
    def hooks(self, **overrides) -> AlbumFilePhaseHooks:
        values = dict(
            resolve_music_file_path=self.resolve,
            build_tag_updates=self.build,
            update_file_tags=self.write,
            resolve_cover_bytes=self.cover,
            album_save_background_config=lambda: self.background_config,
        )
        values.update(overrides)
        return AlbumFilePhaseHooks(**values)


# ---------------------------------------------------------------------------
# 1. The budget arithmetic
# ---------------------------------------------------------------------------

class TestInlineDiskBudget:
    def test_a_fresh_save_gets_the_cap(self):
        assert inline_disk_budget(now=100.0, save_started=100.0) == (
            phase.INLINE_DISK_BUDGET_SECONDS
        )

    def test_it_is_what_is_LEFT_of_the_total(self):
        spent = 60.0
        assert inline_disk_budget(now=60.0, save_started=0.0) == (
            phase.SAVE_TOTAL_BUDGET_SECONDS - spent
        )

    def test_a_slow_earlier_phase_still_leaves_the_floor(self):
        """A save must never abandon tagging instantly."""
        assert inline_disk_budget(now=1000.0, save_started=0.0) == (
            phase.INLINE_DISK_MIN_SECONDS
        )

    def test_it_never_exceeds_the_cap(self):
        assert inline_disk_budget(now=0.0, save_started=0.0) == (
            phase.INLINE_DISK_BUDGET_SECONDS
        )

    def test_the_three_phases_ahead_of_it_still_fit_the_origin_timeout(self):
        """Backfill (15s) + cover (12s) + disk (45s) must stay under 100s."""
        before_it = 15.0 + phase.COVER_FETCH_DEADLINE_SECONDS
        assert phase.INLINE_DISK_BUDGET_SECONDS < 100.0 - before_it

    def test_no_start_time_means_the_whole_budget(self):
        assert inline_disk_budget(None) == phase.INLINE_DISK_BUDGET_SECONDS


# ---------------------------------------------------------------------------
# 2. The per-file writer (behaviour, through the injected primitives)
# ---------------------------------------------------------------------------

class TestAlbumFieldsReachEveryFile:
    def test_a_blank_album_id_clears_the_stale_file_frame(self):
        """The DB row is blank, but the file still had Hit Machine's id."""
        from services.albums.album_save_file_phase import (
            AlbumFilePhaseHooks,
            write_album_track_file_tags,
        )

        written: list[dict] = []
        hooks = AlbumFilePhaseHooks(
            resolve_music_file_path=lambda p: "/music/x.mp3",
            build_tag_updates=lambda payload: {
                k: v for k, v in payload.items() if k != "id"
            },
            update_file_tags=lambda path, tags, **kw: (
                written.append(dict(tags)) or True
            ),
        )

        ok, _ = write_album_track_file_tags(
            "t1",
            {
                "id": "t1",
                "file_path": "x.mp3",
                "album": "Hottest 100 (1999)",
                "album_artist": "Various Artists",
                "year": "1999",
                "musicbrainz_albumid": "",
                "musicbrainz_releasegroupid": "",
            },
            {"id": "t1"},
            strip_disc_numbers=True,
            hooks=hooks,
        )

        assert ok is True
        assert written[0]["musicbrainz_albumid"] == ""
        assert written[0]["album"] == "Hottest 100 (1999)"
        assert written[0]["album_artist"] == "Various Artists"
        assert written[0]["releasedate"] == "1999"

    def test_va_album_artist_id_is_never_written_as_the_track_artist_id(self):
        from services.albums.album_save_file_phase import (
            AlbumFilePhaseHooks,
            write_album_track_file_tags,
        )

        written: list[dict] = []
        hooks = AlbumFilePhaseHooks(
            resolve_music_file_path=lambda p: "/music/x.mp3",
            build_tag_updates=lambda payload: {
                k: v for k, v in payload.items() if k != "id"
            },
            update_file_tags=lambda path, tags, **kw: (
                written.append(dict(tags)) or True
            ),
        )
        va_id = "89ad4ac3-39f7-470e-963a-56509c546377"

        write_album_track_file_tags(
            "t1",
            {
                "id": "t1",
                "file_path": "x.mp3",
                "album_artist": "Various Artists",
                "musicbrainz_albumartistid": va_id,
                "musicbrainz_artistid": va_id,
            },
            {"id": "t1"},
            strip_disc_numbers=True,
            hooks=hooks,
        )

        assert written[0]["musicbrainz_artistid"] == ""
        assert written[0]["musicbrainz_albumartistid"] == va_id

    def test_a_performer_artist_id_is_kept(self):
        from services.albums.album_save_file_phase import (
            AlbumFilePhaseHooks,
            write_album_track_file_tags,
        )

        written: list[dict] = []
        hooks = AlbumFilePhaseHooks(
            resolve_music_file_path=lambda p: "/music/x.mp3",
            build_tag_updates=lambda payload: {
                k: v for k, v in payload.items() if k != "id"
            },
            update_file_tags=lambda path, tags, **kw: (
                written.append(dict(tags)) or True
            ),
        )

        write_album_track_file_tags(
            "t1",
            {
                "id": "t1",
                "file_path": "x.mp3",
                "album_artist": "Various Artists",
                "musicbrainz_albumartistid": "89ad4ac3-39f7-470e-963a-56509c546377",
                "musicbrainz_artistid": "e30e8520-72a0-4a60-bee3-515b2a0cfa30",
            },
            {"id": "t1"},
            strip_disc_numbers=True,
            hooks=hooks,
        )

        assert (
            written[0]["musicbrainz_artistid"]
            == "e30e8520-72a0-4a60-bee3-515b2a0cfa30"
        )

    def test_an_unchanged_album_id_still_reaches_the_file(self):
        from services.albums.album_save_file_phase import (
            AlbumFilePhaseHooks,
            write_album_track_file_tags,
        )

        written: list[dict] = []
        hooks = AlbumFilePhaseHooks(
            resolve_music_file_path=lambda p: "/music/x.mp3",
            build_tag_updates=lambda payload: {
                k: v for k, v in payload.items() if k != "id"
            },
            update_file_tags=lambda path, tags, **kw: (
                written.append(dict(tags)) or True
            ),
        )

        write_album_track_file_tags(
            "t1",
            {
                "id": "t1",
                "file_path": "x.mp3",
                "album": "Album",
                "album_artist": "Artist",
                "musicbrainz_albumid": "release-1",
            },
            {"id": "t1"},
            strip_disc_numbers=True,
            hooks=hooks,
        )

        assert written[0]["musicbrainz_albumid"] == "release-1"


class TestTheWriterStaysOnTheTaggingPolicy:
    def test_a_missing_file_path_is_not_written(self):
        recorder = _Recorder()
        hooks = recorder.hooks(resolve_music_file_path=lambda _p: "")
        ok, path = write_album_track_file_tags(
            "t1", {"file_path": "gone"}, {"title": "y"},
            strip_disc_numbers=False, hooks=hooks,
        )
        assert (ok, path) == (False, "")
        assert recorder.tags == []

    def test_the_cover_verdict_sets_the_marker(self):
        recorder = _Recorder()
        write_album_track_file_tags(
            "t1", {"file_path": "a.mp3"}, {"title": "y", "is_cover": True},
            strip_disc_numbers=False, hooks=recorder.hooks(),
        )
        assert recorder.tags[0][1]["genre"] == "Cover"

    def test_genre_fields_never_reach_the_file(self):
        recorder = _Recorder()

        def _build(payload):  # noqa: ANN001
            return {"title": "y", "genres": "Rock", "musicbrainz_genres": "Punk"}

        write_album_track_file_tags(
            "t1", {"file_path": "a.mp3"}, {"title": "y"},
            strip_disc_numbers=False,
            hooks=recorder.hooks(build_tag_updates=_build),
        )
        written = recorder.tags[0][1]
        assert "genres" not in written and "musicbrainz_genres" not in written

    def test_the_single_disc_clear_is_pushed(self):
        recorder = _Recorder()
        write_album_track_file_tags(
            "t1", {"file_path": "a.mp3"}, {"title": "y"},
            strip_disc_numbers=True, hooks=recorder.hooks(),
        )
        assert recorder.tags[0][1]["disc_number"] == ""

    def test_a_cleared_release_name_clears_the_frame(self):
        recorder = _Recorder()
        write_album_track_file_tags(
            "t1", {"file_path": "a.mp3"}, {"release_title": ""},
            strip_disc_numbers=False, hooks=recorder.hooks(),
        )
        assert recorder.tags[0][1]["albumversion"] == ""


# ---------------------------------------------------------------------------
# 3. The bounded pool
# ---------------------------------------------------------------------------

class TestTheBoundedPool:
    def test_results_stay_in_job_order(self):
        def _echo(track_id, _track, _payload, *, strip_disc_numbers):
            return (True, f"/music/{track_id}.mp3")

        results = write_album_track_files_bounded(_jobs(5), writer=_echo)
        assert [path for _ok, path in results] == [
            f"/music/t{i}.mp3" for i in range(5)
        ]

    def test_writes_overlap_and_stay_within_the_cap(self):
        import threading
        import time as _time

        lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        def _slow(track_id, _track, _payload, *, strip_disc_numbers):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            _time.sleep(0.15)
            with lock:
                state["active"] -= 1
            return (True, f"/music/{track_id}.mp3")

        started = _time.monotonic()
        results = write_album_track_files_bounded(_jobs(8), writer=_slow)
        elapsed = _time.monotonic() - started

        assert state["peak"] >= 2, "the writes are sequential again"
        assert state["peak"] <= phase.FILE_WRITE_CONCURRENCY, (
            "the pool is not bounding the writes"
        )
        assert elapsed < 8 * 0.15 * 0.7, f"8 writes took {elapsed:.2f}s"
        assert len(results) == 8

    def test_one_crashing_track_does_not_lose_the_rest(self):
        def _sometimes(track_id, _track, _payload, *, strip_disc_numbers):
            if track_id == "t2":
                raise RuntimeError("disk went away")
            return (True, f"/music/{track_id}.mp3")

        results = write_album_track_files_bounded(_jobs(4), writer=_sometimes)
        assert results[2] == (False, "")
        assert all(ok for ok, _ in results[:2] + results[3:])

    def test_an_empty_album_writes_nothing(self):
        assert write_album_track_files_bounded([]) == []


# ---------------------------------------------------------------------------
# 4. The sync disk phase (what the background service calls)
# ---------------------------------------------------------------------------

class TestTheSyncDiskPhase:
    def test_it_reports_failures_and_per_step_timings(self):
        result = run_album_file_sync_phases(
            _payload(tracks=3, rescan=False),
            write_files=lambda jobs: [(False, "") for _ in jobs],
        )
        assert result["file_failures"] == 3
        assert result["tracks"] == 3
        assert result["tags_ms"] >= 0 and result["cover_ms"] >= 0
        assert result["rescanned"] is False

    def test_a_cover_embed_failure_keeps_the_tag_writes(self, monkeypatch):
        def _boom(*_a, **_k):
            raise RuntimeError("image host exploded")

        monkeypatch.setattr(
            "services.enrichment.album_art_service.apply_album_art_to_tracks", _boom
        )
        result = run_album_file_sync_phases(
            _payload(tracks=2, cover=True),
            write_files=lambda jobs: [(True, "/music/x.mp3") for _ in jobs],
        )
        assert result["file_failures"] == 0
        assert result["cover_embedded"] == 0


# ---------------------------------------------------------------------------
# 5. The async phase: result boundary and path selection
# ---------------------------------------------------------------------------

class TestTheInlinePathReportsWhatItConfirmed:
    async def test_a_small_album_is_written_in_the_request(self):
        recorder = _Recorder()
        seen: list[dict] = []

        def _run(payload):
            seen.append(payload)
            return {
                "file_failures": 0,
                "cover_embedded": 0,
                "rescanned": True,
                "tracks": len(payload["file_jobs"]),
                "tags_ms": 1.0,
                "cover_ms": 0.0,
            }

        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(3), updated_count=3),
            hooks=recorder.hooks(run_sync_phases=_run),
        )

        assert isinstance(result, AlbumFilePhaseResult)
        assert result.file_synced is True
        assert result.backgrounded is False and result.abandoned is False
        assert result.tracks == 3
        assert result.tags_written == 3
        assert result.file_failures == 0
        assert result.rescanned is True
        assert result.file_write_ms >= 0
        assert seen and seen[0]["should_rescan"] is True

    async def test_a_refused_write_is_counted_and_subtracted(self):
        recorder = _Recorder()

        def _run(payload):
            return {
                "file_failures": 1,
                "cover_embedded": 0,
                "rescanned": False,
                "tracks": len(payload["file_jobs"]),
                "tags_ms": 0.0,
                "cover_ms": 0.0,
            }

        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(3), updated_count=1),
            hooks=recorder.hooks(run_sync_phases=_run),
        )

        assert result.file_failures == 1
        assert result.tags_written == 2, (
            "only the files that actually landed may be reported as written"
        )

    async def test_the_run_still_happens_with_no_file_jobs(self):
        recorder = _Recorder()
        seen: list[dict] = []

        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=[]),
            hooks=recorder.hooks(run_sync_phases=lambda p: seen.append(p) or {}),
        )

        assert seen, "the phase must still run (it owns the rescan decision)"
        assert result.tracks == 0
        assert result.tags_written == 0
        assert result.should_rescan is False

    async def test_should_rescan_comes_from_the_database_half(self):
        recorder = _Recorder()
        seen: list[dict] = []

        await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(1), reverted_live_count=2),
            hooks=recorder.hooks(run_sync_phases=lambda p: seen.append(p) or {}),
        )

        assert seen[0]["should_rescan"] is True, (
            "a live-state revert changed files, so Navidrome must re-read them"
        )

    async def test_the_embed_uses_the_TARGET_names(self):
        """The album may be being renamed, and the embed looks rows up by name."""
        recorder = _Recorder()
        seen: list[dict] = []

        result = await run_album_file_phase(
            AlbumFilePhaseContext(
                file_jobs=_jobs(1),
                artist_name="Portishead",
                album_name="Dummy",
                target_artist="Portishead",
                target_album="Dummy (Remastered)",
                cover_url="https://example.test/front.jpg",
                updated_count=1,
            ),
            hooks=recorder.hooks(
                run_sync_phases=lambda p: seen.append(p) or {
                    "file_failures": 0,
                    "cover_embedded": int(bool(p["cover_bytes"])),
                    "tags_ms": 0.0,
                    "cover_ms": 0.0,
                },
            ),
        )

        assert seen[0]["album_artist"] == "Portishead"
        assert seen[0]["album"] == "Dummy (Remastered)", (
            "the cover embed would look up the OLD album name"
        )
        assert result.cover_embedded == 1


class TestTheAbandonedPathIsReportedHonestly:
    async def test_a_budget_expiry_does_not_claim_the_files(self, monkeypatch):
        monkeypatch.setattr(phase, "_INLINE_DISK_MIN_SECONDS", 0.01)
        monkeypatch.setattr(phase, "_INLINE_DISK_BUDGET_SECONDS", 0.01)

        def _slow(_payload):
            import time as _time

            _time.sleep(0.2)
            return {"file_failures": 7, "tags_ms": 1.0, "cover_ms": 0.0}

        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(4), updated_count=1),
            hooks=_Recorder().hooks(run_sync_phases=_slow),
        )

        assert result.abandoned is True
        assert result.file_synced is False
        assert result.tags_written == 0, (
            "an abandoned phase has NOT confirmed any write"
        )
        assert result.file_failures == 0, (
            "the half-result's counters must not be read as though it had finished"
        )


class TestTheBackgroundPathIsASelection:
    async def test_a_large_album_is_queued_and_not_written(self, monkeypatch):
        enqueued: list[dict] = []
        written: list[dict] = []

        import services.metadata.album_file_sync_service as afs

        monkeypatch.setattr(
            afs,
            "enqueue_album_file_sync",
            lambda **kwargs: enqueued.append(kwargs) or {"coalesced": False},
        )
        recorder = _Recorder()
        recorder.background_config = {"enabled": True, "track_threshold": 2}

        result = await run_album_file_phase(
            AlbumFilePhaseContext(
                file_jobs=_jobs(3),
                target_artist="Portishead",
                target_album="Dummy",
                updated_count=3,
            ),
            hooks=recorder.hooks(run_sync_phases=lambda p: written.append(p) or {}),
        )

        assert result.backgrounded is True
        assert result.file_synced is False
        assert result.tags_written == 0
        assert written == [], "a backgrounded save must not also write inline"
        assert len(enqueued) == 1
        assert enqueued[0]["payload"]["runner"] is not None
        assert len(enqueued[0]["payload"]["file_jobs"]) == 3
        assert "3 tracks" in enqueued[0]["reason"]

    async def test_a_queue_failure_falls_back_to_INLINE(self, monkeypatch):
        import services.metadata.album_file_sync_service as afs

        def _boom(**_kwargs):
            raise RuntimeError("scheduler is down")

        monkeypatch.setattr(afs, "enqueue_album_file_sync", _boom)
        recorder = _Recorder()
        recorder.background_config = {"enabled": True, "track_threshold": 1}
        written: list[dict] = []

        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(2), updated_count=2),
            hooks=recorder.hooks(run_sync_phases=lambda p: written.append(p) or {}),
        )

        assert result.backgrounded is False
        assert result.file_synced is True, (
            "a refused queue must not lose the disk work — it runs inline"
        )
        assert written, "the inline path did not run after the queue failed"

    async def test_a_broken_config_read_keeps_small_albums_inline(self):
        def _boom():
            raise RuntimeError("config unreadable")

        recorder = _Recorder()
        written: list[dict] = []

        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(1)),
            hooks=recorder.hooks(
                album_save_background_config=_boom,
                run_sync_phases=lambda p: written.append(p) or {},
            ),
        )

        assert result.backgrounded is False
        assert written, "an unreadable config must not skip the inline phase"


class TestTheCoverPhase:
    async def test_a_cover_url_is_fetched_and_stored(self, monkeypatch):
        stored: list[tuple] = []

        import services.enrichment.album_art_service as art

        monkeypatch.setattr(
            art, "save_album_art_to_db",
            lambda *args, **kwargs: stored.append((args, kwargs)),
        )
        recorder = _Recorder()

        result = await run_album_file_phase(
            AlbumFilePhaseContext(
                file_jobs=_jobs(1),
                artist_name="Portishead",
                album_name="Dummy",
                cover_url="https://example.test/front.jpg",
                album_mbid="release-1",
                album_rg_mbid="group-1",
            ),
            hooks=recorder.hooks(run_sync_phases=lambda p: {}),
        )

        assert recorder.cover_calls == [
            ("https://example.test/front.jpg", "release-1", "group-1")
        ]
        assert result.cover_resolved is True
        assert result.cover_stored is True
        assert stored, "the album_art row must be written in the request"
        # The art row is keyed by the names AS SAVED, not the targets.
        assert stored[0][0][:2] == ("Portishead", "Dummy")

    async def test_no_cover_url_means_no_fetch(self):
        recorder = _Recorder()
        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(1)),
            hooks=recorder.hooks(run_sync_phases=lambda p: {}),
        )
        assert recorder.cover_calls == []
        assert result.cover_resolved is False
        assert result.cover_stored is False
        assert result.should_rescan is False

    async def test_a_failed_fetch_costs_only_the_picture(self):
        def _fail(*_a, **_k):
            raise RuntimeError("image host down")

        recorder = _Recorder()
        seen: list[dict] = []

        result = await run_album_file_phase(
            AlbumFilePhaseContext(
                file_jobs=_jobs(2), cover_url="https://example.test/x.jpg"
            ),
            hooks=recorder.hooks(
                resolve_cover_bytes=_fail,
                run_sync_phases=lambda p: seen.append(p) or {"file_failures": 0},
            ),
        )

        assert result.cover_resolved is False
        assert result.file_failures == 0
        assert seen and seen[0]["cover_bytes"] is None
        assert result.should_rescan is False, (
            "nothing changed on disk, so there is nothing to rescan"
        )


class TestTheRouteSeamsStayReachable:
    async def test_the_hooks_defaults_are_the_production_writers(self):
        hooks = AlbumFilePhaseHooks()
        assert hooks.update_file_tags is phase.update_file_tags
        assert hooks.run_sync_phases is phase.run_album_file_sync_phases
        assert hooks.resolve_cover_bytes is phase.resolve_album_cover_bytes
        assert hooks.album_save_background_config is (
            phase.get_album_save_background_config
        )

    async def test_the_phase_awaits_the_runner_off_the_event_loop(self):
        """The disk work is sync, so it must be handed to a thread."""
        recorder = _Recorder()
        import threading

        seen: list[int] = []

        def _run(_payload):
            seen.append(threading.current_thread().name)
            return {}

        await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=_jobs(1)),
            hooks=recorder.hooks(run_sync_phases=_run),
        )

        assert seen and seen[0] != threading.main_thread().name, (
            "the disk phase ran on the event loop's thread"
        )

    async def test_an_empty_album_stays_cheap(self):
        started = asyncio.get_event_loop().time()
        result = await run_album_file_phase(
            AlbumFilePhaseContext(file_jobs=[]),
            hooks=_Recorder().hooks(
                run_sync_phases=lambda p: {
                    "file_failures": 0, "cover_embedded": 0, "tracks": 0,
                    "tags_ms": 0.0, "cover_ms": 0.0,
                }
            ),
        )
        assert asyncio.get_event_loop().time() - started < 1.0
        assert result.tracks == 0
        assert result.file_failures == 0
