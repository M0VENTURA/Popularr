"""The album save's per-track writes are three explicit phases.

Step 1 of splitting the save into separately-confirmed phases (so a modal can
report progress per phase and retry only the one that failed). The extraction
is deliberately **behaviour-preserving**: the route's loop still calls the
three writes in the same order, for the same tracks, with the same counters.

## The invariant that must survive any split

``routes/ui_routes.py`` (the loop):

    # album-level values first …
    for field, value in release_values.items():
        if value: payload[field] = value
    # … then the user's per-track review on top
    _staged_for_track = _staged_updates.get(str(track_id))

A per-track value the user reviewed and kept must WIN over the album-wide
default. Nothing pinned that ordering before this change — a refactor could
reverse it and every existing suite would stay green — so it is asserted here
by position.

## Why genres stay one phase

The genre write touches **both** stores (the JSONB columns and the file's
genre tag) and both live inside one block. Splitting them across a DB pass and
a file pass would silently drop the file half — the kind of defect that only
shows up as "my genre edit didn't stick to the files".
"""

from __future__ import annotations

from pathlib import Path

import pytest

import routes.ui_routes as ui
import services.albums.album_save_file_phase as file_phase
from services.albums import album_save_coordinator as coordinator
from services.metadata import album_save_service as album_primitives

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_SOURCE = (REPO_ROOT / "routes" / "ui_routes.py").read_text(encoding="utf-8")
#: The save handler only — the module has a second writer of ``payload`` and
#: helpers whose names repeat these patterns, so whole-file searches lied.
ROUTE_SOURCE = UI_SOURCE[UI_SOURCE.index("async def album_detail("):]
#: The save's DATABASE phase moved to this service (``AlbumSaveService.apply``).
#: The per-track payload build, the staged review and the genre fill live there
#: now; the handler keeps the form, the budgets and the file phase.
SERVICE_SOURCE = (
    REPO_ROOT / "services" / "albums" / "album_save_service.py"
).read_text(encoding="utf-8")
#: The save's FILE / COVER / DISK phase moved out of the handler too: the tag
#: writes, the bounded pool, the cover embed and the rescan live here now.
FILE_PHASE_SOURCE = (
    REPO_ROOT / "services" / "albums" / "album_save_file_phase.py"
).read_text(encoding="utf-8")
#: And the ORCHESTRATION that drives the three phases (backfill → database →
#: file, both deadlines and the phase log) lives in this service. The handler
#: now only resolves the context, flashes and redirects.
COORDINATOR_SOURCE = (
    REPO_ROOT / "services" / "albums" / "album_save_coordinator.py"
).read_text(encoding="utf-8")


# ===========================================================================
# 1. Structure — the ordering that a split must not break
# ===========================================================================
def _all_library_file_writes(monkeypatch):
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


@pytest.fixture(autouse=True)
def _library_file_writes_enabled(monkeypatch):
    _all_library_file_writes(monkeypatch)


class TestThePhasesRunInAnOrderThatPreservesTheReview:
    def test_album_wide_values_are_written_before_the_staged_review(self):
        """Pin the field that ACTUALLY collides — ``writer``.

        ``writer`` is in ``_STAGED_WRITABLE`` and is set album-wide by
        ``payload["writer"] = track_composer``; if the review ran first, saving
        a composer would overwrite the writer the user just kept. (The
        ``release_values`` loop sits after the review, but it writes a
        disjoint set — the release/extended fields — so it is not the
        invariant.)
        """
        # The per-track payload build moved to
        # ``services/albums/album_save_service.py``; the ordering it must keep is
        # inside that one pass, so the markers are read there.
        album_first = SERVICE_SOURCE.index('payload["writer"] = context.track_composer')
        staged_next = SERVICE_SOURCE.index("_staged_for_track = context.staged_updates.get(")

        assert album_first < staged_next, (
            "the staged per-track review must be applied AFTER the album-wide "
            "values it can override — otherwise an album-level value would "
            "overwrite a value the user explicitly kept during the review"
        )

    def test_the_three_phases_are_called_in_one_pass(self):
        # Genres and persist moved into the save's DATABASE phase
        # (``services/albums/album_save_service.py``); the file phase is the
        # service call the route makes after it.
        genres = SERVICE_SOURCE.index("apply_album_track_genres_batch(")
        # The persist phase writes the WHOLE album in ONE transaction, so it is
        # invoked ONCE after the loop rather than once per track. The DB write
        # must still land before the file phase — that is what this pins.
        persist = SERVICE_SOURCE.index("persist_album_track_payloads(")
        # The FILE phase is ONE phase after the DB phase (Cloudflare 524 — N
        # sequential disk passes outlived the origin timeout), and a LARGE album
        # can also be handed to the background service from inside it. What must
        # not change is the ORDER of the phases relative to the database.
        db_phase = COORDINATOR_SOURCE.index("asyncio.to_thread(hooks.run_db_phase")
        file_phase = COORDINATOR_SOURCE.index("await hooks.run_file_phase(")

        assert genres < persist, (
            "the loop's write order changed (genres → persist)"
        )
        assert db_phase < file_phase, (
            "the file phase must still run AFTER the database phase"
        )

    def test_the_file_phase_still_writes_through_the_phase_helper(self):
        """Concurrency must not invent a second writer.

        The bounded pool runs the SAME phase the loop used to call, off the
        event loop in worker threads — if it ever opened the file itself, the
        tag-write policy gates (``write_tags_to_file``, ``ratings_only``,
        ``fill_missing_only``) would be bypassed for album saves.

        This is now load-bearing for TWO paths: the inline save and the
        background service both reach the files through
        ``_run_album_file_sync_phases`` → ``_write_album_track_files_bounded``.
        The pool and the writer both live in the FILE phase service now, so the
        structural check reads it there.
        """
        # Compared whitespace-insensitively: the call wraps across lines, and a
        # reformat must not turn a passing check into a false failure.
        flat = " ".join(FILE_PHASE_SOURCE.split())
        assert "write_one = writer or _write_album_track_file_tags" in flat, (
            "the bounded file phase does not go through "
            "_write_album_track_file_tags — the album save would write tags "
            "outside the tagging policy"
        )
        assert "ThreadPoolExecutor(max_workers=_FILE_WRITE_CONCURRENCY)" in flat, (
            "the file writes are not bounded — one album could put every track "
            "on the disk (or the network mount) at once"
        )
        # …and the route no longer re-wraps the phase. A test that wants to
        # intercept a write retargets to the service ("writer or
        # _write_album_track_file_tags" above, resolved at call time).
        route_flat = " ".join(UI_SOURCE.split())
        for wrapper in (
            "def _write_album_track_file_tags",
            "def _write_album_track_files_bounded",
            "def _run_album_file_sync_phases",
        ):
            assert wrapper not in route_flat, (
                f"the route re-grew a {wrapper!r} seam — the phase has TWO "
                "entry points again, and a patch on one would miss the other"
            )

    def test_the_route_does_no_writing_inline(self):
        """The writes must live in the phases, not be duplicated in the route."""
        route = ROUTE_SOURCE

        assert "insert_or_update_track(track_id, payload)" not in route, (
            "the DB write is inline in the route again — the phase is bypassed"
        )
        assert "upsert_tracks_bulk(" not in route, (
            "the bulk DB write leaked back into the route — it belongs in "
            "_persist_album_track_payloads so the whole album shares one "
            "transaction"
        )
        assert "build_tag_updates(payload)" not in route, (
            "the file-tag write is inline in the route again"
        )
        assert "update_track_genres(" not in route, (
            "the genre write is inline in the route again"
        )


# ===========================================================================
# 2. Phase behaviour
# ===========================================================================
class TestPersistPhase:
    """``persist_album_track_payloads`` — the service the route hands its writer.

    The service is patched directly now: the route no longer keeps a
    ``_persist_album_track_payloads`` wrapper, it passes its ``upsert_tracks_bulk``
    to the service as ``write_bulk`` (which is what these tests exercise).
    """

    def test_empty_batch_is_a_no_op(self):
        assert album_primitives.persist_album_track_payloads([]) == (0, 0)

    def test_success_reports_every_row(self):
        payloads = [{"id": "t1", "title": "x"}, {"id": "t2", "title": "y"}]
        assert album_primitives.persist_album_track_payloads(
            payloads, write_bulk=lambda p: True,
        ) == (2, 0)

    def test_one_transaction_for_the_whole_album(self):
        """The batch goes through ONE ``upsert_tracks_bulk`` call.

        The old per-track helper opened a session + commit for every row —
        the wall clock behind the reported slow save. The phase must hand the
        whole list to the bulk writer, not loop over it.
        """
        seen: list[list[dict]] = []

        def _record(payloads):
            seen.append(list(payloads))
            return True

        payloads = [{"id": "t1"}, {"id": "t2"}, {"id": "t3"}]
        album_primitives.persist_album_track_payloads(payloads, write_bulk=_record)
        assert len(seen) == 1, "the album must be written in ONE bulk call"
        assert seen[0] == payloads

    def test_a_rejected_row_is_reported_not_swallowed(self):
        def _boom(_payloads):
            raise ValueError("invalid input syntax for type json")

        updated, failed = album_primitives.persist_album_track_payloads(
            [{"id": "t1"}], write_bulk=_boom,
        )

        assert (updated, failed) == (0, 1), (
            "a refused write is counted as db_failures, never reported as a "
            "successful no-op save"
        )

    def test_a_partial_batch_is_reported_as_a_failure(self):
        # ``upsert_tracks_bulk`` returns False when ANY row failed (each bad
        # row is logged with its track_id by the repository). The batch is
        # then reported as failed rather than "no changes were made".
        assert album_primitives.persist_album_track_payloads(
            [{"id": "t1"}, {"id": "t2"}], write_bulk=lambda payloads: False,
        ) == (0, 2)


class TestGenresPhase:
    """The album genre fill — through the BATCH service the save really calls.

    ⚠️ MIGRATED with the implementation. ``routes.ui_routes._apply_album_track_genres``
    (one track, one session, one commit) is gone: the save fills every bare
    track in ONE UPDATE, through
    ``services.metadata.album_save_service.apply_album_track_genres_batch``. The
    musical-genre / affiliation coverage moved with it (see
    ``tests/test_only_musical_genres_propagate.py`` and
    ``tests/test_album_cover_genre_does_not_leak.py``), so nothing is lost here —
    these are the counters, the failure accounting and the "database only" rule.
    """

    def test_rows_and_failures_are_reported_separately(self, monkeypatch):
        session = _genre_session(monkeypatch, rowcount=3)

        rows, failed = album_primitives.apply_album_track_genres_batch(
            ["t1"], "Rock, Punk",
        )

        assert (rows, failed) == (3, 0)
        assert len(session.calls) == 1, "the fill must be ONE statement"
        assert album_primitives.apply_album_track_genres_batch(["t1"], "  ") == (0, 0), (
            "no genres → nothing to write"
        )

    def test_a_rejected_write_is_counted(self, monkeypatch):
        _genre_session(monkeypatch, error=True)

        rows, failed = album_primitives.apply_album_track_genres_batch(["t1"], "Rock")

        assert (rows, failed) == (0, 1), (
            "a JSONB rejection must be counted, or a genres-only save looks "
            "like a successful no-op"
        )

    def test_the_save_does_not_touch_the_file(self, monkeypatch):
        """File genres belong to the POPULARITY SCAN, not to this pass.

        ``sync_album_file_tags`` owns DB → file. When the save wrote them too
        there were two writers for one tag, and the edit only survived an
        import because the file happened to be updated alongside it.
        """
        import services.metadata.tag_file_service as tfs

        def _fail(*_args, **_kwargs):
            raise AssertionError("the album save must not write genre tags")

        monkeypatch.setattr(tfs, "update_file_tags", _fail)
        _genre_session(monkeypatch, rowcount=1)

        rows, failed = album_primitives.apply_album_track_genres_batch(
            ["t1"], "Rock; Punk",
        )

        assert (rows, failed) == (1, 0), (
            "the database write must still happen even though the file is off-limits"
        )

    def test_the_file_helpers_are_not_even_reached(self, monkeypatch):
        """No path resolution either — this phase is database-only end to end."""
        import services.metadata.tag_file_service as tfs

        def _fail(*_args, **_kwargs):
            raise AssertionError(
                "the album save must not resolve a file path for genres"
            )

        monkeypatch.setattr(tfs, "resolve_music_file_path", _fail)
        session = _genre_session(monkeypatch, rowcount=1)

        assert album_primitives.apply_album_track_genres_batch(["t1"], "Rock") == (1, 0)
        # …and the statement it DID run is a DB-only UPDATE of ``genres``:
        # ``manual_genres`` is a per-track SOURCE and must never be stamped.
        sql, _params = session.calls[0]
        assert sql.startswith("UPDATE tracks SET genres"), sql
        assert "manual_genres" not in sql


class TestFileTagPhase:
    """Drive ``services.albums.album_save_file_phase.write_album_track_file_tags``.

    The route's same-named wrapper is gone, so the primitives the phase needs
    (``resolve_music_file_path`` / ``build_tag_updates`` / ``update_file_tags``)
    are handed over as an explicit :class:`AlbumFilePhaseHooks` — exactly what
    the route does in production.
    """

    @staticmethod
    def _hooks(*, path="/music/a.mp3", build=None, write=None):
        return file_phase.AlbumFilePhaseHooks(
            resolve_music_file_path=lambda _p: path,
            build_tag_updates=build or (lambda payload: {"title": "y"}),
            update_file_tags=write or (lambda _path, _tags, force=False: True),
        )

    def test_no_file_path_is_reported_as_not_written(self):
        ok, path = file_phase.write_album_track_file_tags(
            "t1", {"file_path": "x"}, {"title": "y"},
            strip_disc_numbers=False,
            hooks=self._hooks(path=""),
        )

        assert (ok, path) == (False, "")
        assert ok is False, "the caller counts this as file_sync_failures"

    def test_the_cover_genre_convention_survives_the_extraction(self):
        seen: list[dict] = []
        hooks = self._hooks(
            write=lambda _path, tags, force=False: seen.append(dict(tags)) or True,
        )

        file_phase.write_album_track_file_tags(
            "t1", {"file_path": "x"}, {"title": "y", "is_cover": True},
            strip_disc_numbers=False,
            hooks=hooks,
        )

        assert seen and seen[0].get("genre") == "Cover"

    def test_the_disc_clear_is_album_wide_not_per_track(self):
        """One album-wide decision decides the frame; the writer honours it.

        ⚠️ RE-BASELINED to the current contract. The writer used to take a second
        ``disc_staged`` flag so a per-track review could keep its disc number.
        That flag is gone: the DATABASE phase decides ``strip_disc_numbers`` for
        the WHOLE album and applies it AFTER the staged review
        (``AlbumSaveService.apply`` — a one-disc release has no disc 2, so a
        "staged correction" there is exactly the bogus value the user asked to
        remove). The job it queues carries that one flag, so the writer must
        clear on ``True`` and leave the frame alone on ``False``.
        """
        seen: list[dict] = []
        hooks = self._hooks(
            write=lambda _path, tags, force=False: seen.append(dict(tags)) or True,
        )

        file_phase.write_album_track_file_tags(
            "t1", {"file_path": "x"}, {"title": "y"},
            strip_disc_numbers=True,
            hooks=hooks,
        )
        file_phase.write_album_track_file_tags(
            "t1", {"file_path": "x"}, {"title": "y"},
            strip_disc_numbers=False,
            hooks=hooks,
        )

        assert seen[0].get("disc_number") == "", (
            "a single-disc save must clear the frame"
        )
        assert "disc_number" not in seen[1], (
            "a multi-disc save must keep each track's disc number"
        )

        # The flag the job carries is the album-wide one, decided AFTER the
        # staged review — that ordering is what makes the clear authoritative.
        staged_at = SERVICE_SOURCE.index(
            "_staged_for_track = context.staged_updates.get("
        )
        clear_at = SERVICE_SOURCE.index('payload["disc_number"] = None', staged_at)
        job_at = SERVICE_SOURCE.index(
            "(track_id, track, payload, context.strip_disc_numbers)"
        )
        assert staged_at < clear_at < job_at, (
            "the album-wide disc clear must run after the staged review and "
            "before the file job is queued"
        )


class TestGenresSurviveANavidromeImport:
    """The other half of "database-only": the database has to keep the value.

    The album save writes ``genres``/``manual_genres`` and no longer touches
    the file, so Navidrome's view of that tag is now *stale* by construction.
    The sync's ``UPDATE … SET genres=EXCLUDED.genres`` would then write the old
    file value straight back — the reported "my edit reverts a few hours
    later". These columns join the protected set so the write is skipped on a
    ``_navidrome_sync`` upsert.
    """

    def test_both_columns_are_protected(self):
        from db.repositories.popularity_repository import _POPULARITY_PROTECTED_COLUMNS

        for col in ("genres", "manual_genres"):
            assert col in _POPULARITY_PROTECTED_COLUMNS, (
                f"{col} must be protected from _navidrome_sync overwrites — "
                "the album save writes it to the database only, so a sync "
                "would revert it to whatever the file still holds"
            )

    def test_a_sync_does_not_write_them(self, monkeypatch):
        import db.repositories.popularity_repository as repo

        seen: dict[str, str] = {}

        class _FakeResult:
            def fetchall(self):
                return []

        class _FakeSession:
            def execute(self, statement, params=None):
                seen["sql"] = str(statement)
                seen["params"] = str(params)
                return _FakeResult()

        monkeypatch.setattr(
            repo, "get_tracks_table_columns",
            lambda session=None: {"id", "title", "genres", "manual_genres"},
        )
        monkeypatch.setattr(
            repo, "get_tracks_table_column_types",
            lambda session=None: {"id": "text", "title": "text",
                                  "genres": "text", "manual_genres": "jsonb"},
        )

        repo._execute_save(_FakeSession(), {
            "_navidrome_sync": True,
            "id": "t1",
            "title": "Song",
            "genres": "Rock",
            "manual_genres": '["Rock"]',
        })

        sql = seen["sql"]
        assert "genres=EXCLUDED.genres" not in sql, (
            f"a Navidrome sync would overwrite the album save's genres: {sql}"
        )
        assert "manual_genres=EXCLUDED.manual_genres" not in sql

    def test_a_real_save_still_writes_them(self, monkeypatch):
        """CONTROL — protection must apply to syncs, not to every writer."""
        import db.repositories.popularity_repository as repo

        seen: dict[str, str] = {}

        class _FakeResult:
            def fetchall(self):
                return []

        class _FakeSession:
            def execute(self, statement, params=None):
                seen["sql"] = str(statement)
                return _FakeResult()

        monkeypatch.setattr(
            repo, "get_tracks_table_columns",
            lambda session=None: {"id", "title", "genres"},
        )
        monkeypatch.setattr(
            repo, "get_tracks_table_column_types",
            lambda session=None: {"id": "text", "title": "text", "genres": "text"},
        )

        repo._execute_save(_FakeSession(), {"id": "t1", "title": "Song", "genres": "Rock"})

        assert "genres=EXCLUDED.genres" in seen["sql"], (
            "an ordinary save must still write genres"
        )


class _GenreResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _GenreSession:
    """Records the statements the batch genre fill runs."""

    def __init__(self, *, rowcount: int, error: bool) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._rowcount = rowcount
        self._error = error

    def execute(self, statement, params=None):
        self.calls.append((str(statement), dict(params or {})))
        if self._error:
            raise ValueError("invalid input syntax for type json")
        return _GenreResult(self._rowcount)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _genre_session(
    monkeypatch: pytest.MonkeyPatch, *,
    rowcount: int = 1, error: bool = False,
) -> _GenreSession:
    """Point the batch fill's session factory at a recording fake.

    ``apply_album_track_genres_batch`` imports ``db_session`` from
    ``db.engine`` at call time (so the album save's write never rides on the
    route's read-only test session), which is why the patch goes there.
    """
    import db.engine as engine

    session = _GenreSession(rowcount=rowcount, error=error)
    monkeypatch.setattr(engine, "db_session", lambda *a, **kw: session)
    return session


# ===========================================================================
# 4. The save must answer inside Cloudflare's origin timeout (error 524)
# ===========================================================================
class TestTheSaveCannotOutliveTheOriginTimeout:
    """A save is a request, and requests have a deadline.

    Reported: *"I keep getting a cloudflare timeout error when saving"* —
    error **524**, which Cloudflare raises when the origin has not answered
    within 100s. Two things in this handler could get there on their own:

    * the MusicBrainz backfill, whose shared throttle SLEEPS for a slot in a
      1 req/s budget a running scan is spending (30-40s calls in production);
    * the per-track file writes — one reads the file twice to honour
      ``preserve_file_timestamps`` and then rewrites it (~370ms for an 8MB MP3
      on a local disk), done once per track IN SEQUENCE inside the loop.
    """

    def test_the_backfill_deadline_sits_inside_the_origin_timeout(self):
        assert coordinator.MB_BACKFILL_DEADLINE_SECONDS < 100, (
            "the enrichment deadline must leave room for the rest of the save "
            "inside Cloudflare's 100s — a deadline that reaches the limit "
            "just moves the 524 somewhere else"
        )

    def test_the_fetch_is_wrapped_and_still_off_the_event_loop(self):
        window = COORDINATOR_SOURCE[COORDINATOR_SOURCE.index("_prev_mbids = {"):][:900]

        assert "context.album_mbid != _prev_mbid" in window, (
            "the release-change gate was lost — every save would pay for two "
            "MusicBrainz calls again"
        )
        assert "asyncio.to_thread" in window, (
            "the fetch must not run on the event loop"
        )
        assert "asyncio.wait_for" in window and (
            "timeout=MB_BACKFILL_DEADLINE_SECONDS" in window
        ), (
            "the backfill is unbounded again: off the event loop is not the "
            "same as off the critical path, and a saturated throttle would "
            "still hold the response until Cloudflare gave up"
        )

    def test_a_timeout_saves_with_the_form_values_rather_than_failing(self):
        """The save must SURVIVE the deadline — not 500.

        The enrichment is additive (artist MBID, type, status, country, year
        and the per-recording map); everything the user actually edited is
        already in the form. Dropping it is a degraded save, raising is a
        lost one.
        """
        flat = " ".join(COORDINATOR_SOURCE.split())
        assert "except (asyncio.TimeoutError, TimeoutError)" in flat
        assert "_back = {}" in flat, (
            "a timed-out backfill must fall back to empty enrichment, or the "
            "field merges below would raise on a missing key"
        )

    def test_the_route_collects_file_jobs_instead_of_writing_inline(self):
        """Phase 3 is queued in the loop and run once, after it."""
        # The queueing moved into the save's database phase; the DISK phase is
        # the file phase service's, reached through the coordinator. What matters
        # is that the jobs are collected (not written) and that the database
        # phase still runs before the file phase.
        assert "_file_jobs.append(" in SERVICE_SOURCE, (
            "the file writes must be QUEUED, not performed inside the DB loop"
        )
        db_phase_at = COORDINATOR_SOURCE.index(
            "asyncio.to_thread(hooks.run_db_phase"
        )
        run_at = COORDINATOR_SOURCE.index("await hooks.run_file_phase(")

        assert db_phase_at < run_at, (
            "the file phase must stay AFTER the database writes and be "
            "started once for the album, not once per track"
        )

    def test_the_save_logs_where_it_spent_its_time(self):
        """Without numbers, the next timeout report is a guess.

        Every slow phase here has produced one at some point (event-loop MB
        calls, then the wall clock behind the 524), so the save reports its
        own phases.
        """
        flat = " ".join(COORDINATOR_SOURCE.split())
        assert '"Album save phases"' in flat
        for field in (
            "mb_backfill_ms=", "write_loop_ms=", "file_tags_ms=", "total_ms=",
        ):
            assert field in flat, f"the phase log is missing {field}"


class TestTheFilePhaseRunsConcurrentlyButBounded:
    """Concurrency is the fix — but only if it is real AND capped."""

    @staticmethod
    def _jobs(count: int):
        # ``AlbumSaveResult.file_jobs`` / ``AlbumFilePhaseContext.file_jobs``:
        # ``(track_id, track_row, payload, strip_disc_numbers)``. The 5-tuple
        # form carried a per-track ``disc_staged`` flag that the DATABASE phase
        # retired — the disc decision is album-wide now.
        return [(f"t{i}", {"id": f"t{i}"}, {"id": f"t{i}"}, False)
                for i in range(count)]

    def test_writes_overlap_and_stay_within_the_cap(self, monkeypatch):
        import threading
        import time as _time

        lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        def _slow(track_id, track, payload, *, strip_disc_numbers):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            _time.sleep(0.2)
            with lock:
                state["active"] -= 1
            return (True, f"/music/{track_id}.mp3")

        # The per-file writer is the SERVICE's now (the route no longer wraps
        # it), and the pool resolves it at call time.
        monkeypatch.setattr(file_phase, "_write_album_track_file_tags", _slow)

        started = _time.monotonic()
        results = file_phase.write_album_track_files_bounded(self._jobs(8))
        elapsed = _time.monotonic() - started

        assert state["peak"] >= 2, (
            "the file writes are sequential again — that is exactly the wall "
            "clock the 524 was caused by"
        )
        assert state["peak"] <= file_phase.FILE_WRITE_CONCURRENCY, (
            "the pool is not bounding the writes: one album could put every "
            "track on the disk (or the network mount) at once"
        )
        # Sequential would be 8 × 0.2s = 1.6s; four at a time is ~0.4s.
        assert elapsed < 1.0, (
            f"8 writes took {elapsed:.2f}s — the phase is not overlapping"
        )
        assert len(results) == 8

    def test_results_stay_in_job_order(self, monkeypatch):
        """The caller attributes a failure to ITS file by position."""
        def _echo(track_id, track, payload, *, strip_disc_numbers):
            return (True, f"/music/{track_id}.mp3")

        monkeypatch.setattr(file_phase, "_write_album_track_file_tags", _echo)

        results = file_phase.write_album_track_files_bounded(self._jobs(5))

        assert [path for _ok, path in results] == [
            f"/music/t{i}.mp3" for i in range(5)
        ]

    def test_one_crashing_track_does_not_lose_the_rest(self, monkeypatch):
        """A single bad file must not cost the album its other tags."""
        def _sometimes(track_id, track, payload, *, strip_disc_numbers):
            if track_id == "t2":
                raise RuntimeError("disk went away")
            return (True, f"/music/{track_id}.mp3")

        monkeypatch.setattr(file_phase, "_write_album_track_file_tags", _sometimes)

        results = file_phase.write_album_track_files_bounded(self._jobs(4))

        assert results[2] == (False, ""), (
            "the crashing track must report a failure the counter can see"
        )
        assert all(ok for ok, _ in results[:2] + results[3:]), (
            "the other tracks must still be written"
        )

    def test_an_empty_album_writes_nothing(self):
        assert file_phase.write_album_track_files_bounded([]) == []
