"""Service-level tests for the album save's DATABASE phase.

``services/albums/album_save_service.py`` is the phase that used to be the
nested ``_album_db_phase`` closure inside ``routes/ui_routes.album_detail``. The
point of the move is that it now takes DATA (:class:`AlbumSaveContext`) and
returns DATA (:class:`AlbumSaveResult`) — so it can be exercised without a
request, a form or an app context.

These tests pin the contract the route depends on:

* the payload each field lands in (and the presence-vs-truthiness gates);
* the counters, including "a REFUSED write is a failure, never a no-op";
* the file jobs handed back for the route's disk phase;
* that a broken collaborator (album-wide fan-out, genre push) cannot fail the
  save or lose the counters.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from services.albums import album_save_service as svc
from services.albums.album_save_contract import AlbumSaveInput, AlbumSaveResult
from services.albums.album_save_service import (
    AlbumSaveContext,
    AlbumSaveHooks,
    AlbumSaveService,
    album_type_is_live_state,
    run_album_db_phase,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _track(track_id: str = "t1", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": track_id,
        "title": "Song",
        "artist": "Madball",
        "album": "Album",
        "album_artist": "Madball",
        "track_number": "1",
        "disc_number": "1",
        "file_path": f"/music/Madball/Album/{track_id}.flac",
    }
    row.update(over)
    return row


class _Writers:
    """Captures what the phase asked to be written, and how."""

    def __init__(self, accept: bool = True) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.calls = 0
        self.accept = accept

    def __call__(self, payloads: list[dict[str, Any]]) -> bool:
        self.calls += 1
        self.payloads.extend(dict(p) for p in payloads)
        return self.accept


@pytest.fixture
def writers() -> _Writers:
    return _Writers()


@pytest.fixture
def no_side_effects(monkeypatch):
    """Neutralise the collaborators that would touch the real database."""
    calls: dict[str, Any] = {"genres": [], "files": [], "wide": []}

    def _genre_batch(ids, genres_str):
        calls["genres"].append((list(ids), genres_str))
        return len(ids), 0

    def _apply_genres(artist, album, genres_list):
        calls["files"].append((artist, album, list(genres_list)))
        return {"updated": 1, "failed": 0}

    def _apply_wide(**kwargs):
        calls["wide"].append(kwargs)
        return {"rows_updated": 0, "files_updated": 0}

    monkeypatch.setattr(svc, "apply_album_track_genres_batch", _genre_batch)
    monkeypatch.setattr(svc, "persist_album_track_payloads", _persist_passthrough)
    monkeypatch.setattr(
        "services.metadata.album_service.apply_genres_to_album", _apply_genres
    )
    monkeypatch.setattr(
        "services.metadata.album_service.apply_album_wide_ids", _apply_wide
    )
    return calls


def _persist_passthrough(payloads, *, write_bulk=None):
    """Stand-in for ``persist_album_track_payloads`` used by the hook tests.

    It keeps the real counting contract (all-or-nothing at the batch level) but
    reaches the supplied writer, which is the seam these tests assert on.
    """
    from services.metadata.album_save_service import persist_album_track_payloads

    return persist_album_track_payloads(payloads, write_bulk=write_bulk)


def _context(tracks=None, parsed=None, **over: Any) -> AlbumSaveContext:
    base: dict[str, Any] = {
        "tracks": list(tracks if tracks is not None else [_track()]),
        "parsed": parsed or AlbumSaveInput(),
        "artist_name": "Madball",
        "album_name": "Album",
    }
    base.update(over)
    return AlbumSaveContext(**base)


def _apply(context: AlbumSaveContext, writers: _Writers, **hooks: Any) -> AlbumSaveResult:
    hooks.setdefault("upsert_tracks_bulk", writers)
    return run_album_db_phase(context, AlbumSaveHooks(**hooks))


# ---------------------------------------------------------------------------
# The contract types
# ---------------------------------------------------------------------------

class TestTheSingleDiscClear:
    def test_it_skips_a_row_that_is_already_clear(self, writers, no_side_effects):
        context = _context([_track(disc_number=None)], strip_disc_numbers=True)
        result = _apply(context, writers)

        assert result.updated_count == 0, (
            "an already-empty disc number must not make a no-op save count "
            "as an update or request a rescan"
        )
        assert all("disc_number" not in p for p in writers.payloads)

    def test_it_still_clears_a_real_disc_number(self, writers, no_side_effects):
        context = _context([_track(disc_number="1")], strip_disc_numbers=True)
        result = _apply(context, writers)

        assert result.updated_count == 1
        assert writers.payloads[0]["disc_number"] is None


class TestTheResultContract:
    def test_a_result_starts_empty(self):
        result = AlbumSaveResult()
        assert result.updated_count == 0
        assert result.db_failures == 0
        assert result.reverted_live_count == 0
        assert result.genre_write_failures == 0
        assert result.genre_only_writes == 0
        assert result.genre_tracks_kept == 0
        assert result.file_jobs == []

    def test_file_jobs_are_not_shared_between_results(self):
        first, second = AlbumSaveResult(), AlbumSaveResult()
        first.file_jobs.append(("t1", {}, {}, False))
        assert second.file_jobs == [], "the default is a shared mutable list"

    def test_an_empty_context_writes_nothing(self, writers):
        result = AlbumSaveService().apply(AlbumSaveContext())

        assert result.updated_count == 0
        assert result.db_failures == 0
        assert result.file_jobs == []
        assert writers.calls == 0, "no rows means no transaction"

    def test_the_convenience_entry_point_matches_the_service(self, writers):
        """``run_album_db_phase`` is the route's entry point — same behaviour."""
        context = _context(new_title="Renamed")
        through_service = AlbumSaveService(
            AlbumSaveHooks(upsert_tracks_bulk=writers)
        ).apply(context)
        through_function = run_album_db_phase(
            context, AlbumSaveHooks(upsert_tracks_bulk=writers)
        )
        assert through_service.updated_count == through_function.updated_count


# ---------------------------------------------------------------------------
# The payload
# ---------------------------------------------------------------------------

class TestThePayload:
    def test_a_changed_title_and_artist_are_written(self, writers):
        result = _apply(_context(new_title="Renamed", new_artist="New Artist"), writers)

        assert result.updated_count == 1
        payload = writers.payloads[0]
        assert payload["album"] == "Renamed"
        assert payload["album_artist"] == "New Artist"
        assert "artist" not in payload, (
            "the Album Artist box is album-level; it must not overwrite the "
            "track artist (a featured performer stays on the track)"
        )

    def test_changing_the_album_artist_keeps_a_different_track_artist(self, writers):
        tracks = [_track(artist="Guests", album_artist="Old Band")]
        _apply(
            _context(tracks=tracks, new_artist="New Band"),
            writers,
        )

        payload = writers.payloads[0]
        assert payload["album_artist"] == "New Band"
        assert "artist" not in payload

    def test_an_unchanged_value_is_not_written(self, writers):
        """A payload that only carries ``id`` costs a row write for nothing."""
        _apply(_context(new_title="Album", new_artist="Madball"), writers)

        assert writers.payloads == []

    def test_the_release_name_is_PRESENCE_gated(self, writers):
        """The reported "deleting the release name puts the same one back".

        An EMPTY box the form carried is a CLEAR; a field the form never carried
        must leave the column alone. Truthiness cannot tell them apart.
        """
        _apply(_context(release_title="", form_fields=frozenset({"album_release_title"})), writers)
        assert writers.payloads[0]["release_title"] == ""

        writers.payloads.clear()
        _apply(_context(release_title="", new_title="Renamed"), writers)
        assert writers.payloads, "the title change alone should still be written"
        assert "release_title" not in writers.payloads[0]

    def test_an_emptied_edition_year_clears_the_column(self, writers):
        _apply(_context(release_year="", form_fields=frozenset({"release_year"})), writers)
        assert writers.payloads[0]["release_year"] == ""

    def test_the_original_year_wins_the_year_column(self, writers):
        """``year`` is the ORIGINAL year; the edition year is ``release_year``."""
        _apply(_context(original_year="1980", release_year="2004"), writers)

        payload = writers.payloads[0]
        assert payload["year"] == "1980"
        assert payload["release_year"] == 2004

    def test_cleared_identifiers_are_written_as_null(self, writers):
        _apply(
            _context(
                album_mbid_field="album_mbid",
                album_rg_field="album_release_group_mbid",
                artist_mbid_present=True,
                discogs_present=True,
            ),
            writers,
        )

        payload = writers.payloads[0]
        assert payload["musicbrainz_album_mbid"] is None
        assert payload["musicbrainz_albumid"] is None
        assert payload["musicbrainz_releasegroupid"] is None
        assert payload["musicbrainz_albumartistid"] is None
        assert payload["discogs_album_id"] is None

    def test_an_omitted_identifier_field_is_left_alone(self, writers):
        _apply(_context(new_title="Renamed"), writers)

        payload = writers.payloads[0]
        assert "musicbrainz_album_mbid" not in payload
        assert "musicbrainz_releasegroupid" not in payload
        assert "musicbrainz_artistid" not in payload

    def test_a_staged_value_wins_over_the_album_default(self, writers):
        _apply(
            _context(
                new_title="Album",
                staged_writable=frozenset({"title"}),
                staged_updates={"t1": {"title": "Reviewed"}},
            ),
            writers,
        )

        assert writers.payloads[0]["title"] == "Reviewed"

    def test_a_non_whitelisted_staged_field_is_ignored(self, writers):
        _apply(
            _context(
                staged_writable=frozenset({"title"}),
                staged_updates={"t1": {"title": "Reviewed", "file_path": "/x"}},
            ),
            writers,
        )

        payload = writers.payloads[0]
        assert payload["title"] == "Reviewed"
        assert "file_path" not in payload

    def test_a_single_disc_release_strips_the_disc_number(self, writers):
        _apply(_context(strip_disc_numbers=True), writers)

        assert writers.payloads[0]["disc_number"] is None

    def test_a_multi_disc_release_defaults_a_blank_disc_to_one(self, writers):
        _apply(
            _context(multi_disc=True, tracks=[_track(disc_number="")]),
            writers,
        )

        assert writers.payloads[0]["disc_number"] == "1"

    def test_an_emptied_release_field_is_cleared(self, writers):
        """Every ``album_<field>`` box is presence-gated the same way."""
        _apply(
            _context(
                release_values={"barcode": ""},
                form_fields=frozenset({"album_barcode"}),
            ),
            writers,
        )

        assert writers.payloads[0]["barcode"] == ""


# ---------------------------------------------------------------------------
# Counters and failures
# ---------------------------------------------------------------------------

class TestCountersAndFailures:
    def test_a_refused_write_is_a_FAILURE_not_a_no_op(self):
        """⚠️ The misreport this counter exists for.

        The write was silently swallowed, ``updated_count`` stayed 0 and the
        page then said "No changes were made." — telling the user their edit was
        a no-op when the database had rejected it.
        """
        refusing = _Writers(accept=False)

        result = _apply(_context(new_title="Renamed"), refusing)

        assert result.updated_count == 0
        assert result.db_failures == 1

    def test_a_failure_counter_reaches_the_result(self, monkeypatch, writers):
        def _boom(payloads):
            raise ValueError("invalid input syntax for type json")

        monkeypatch.setattr(svc, "persist_album_track_payloads", _persist_passthrough)

        result = _apply(_context(new_title="Renamed"), _Writers(accept=True), upsert_tracks_bulk=_boom)

        assert result.db_failures == 1

    def test_a_bare_track_receives_the_album_genre_fill(self, writers, no_side_effects):
        result = _apply(
            _context(
                tracks=[_track("bare")],
                genres_str="Rock, Pop",
                genres_list=["Rock", "Pop"],
            ),
            writers,
        )

        assert result.genre_only_writes == 1
        assert result.genre_write_failures == 0
        assert result.genre_tracks_kept == 0
        assert no_side_effects["genres"] == [(["bare"], "Rock, Pop")]

    def test_a_track_with_its_own_genres_keeps_them(self, writers, no_side_effects):
        result = _apply(
            _context(
                tracks=[_track("own", genres="Metalcore")],
                genres_str="Rock",
                genres_list=["Rock"],
            ),
            writers,
        )

        assert result.genre_tracks_kept == 1
        assert result.genre_only_writes == 0
        assert no_side_effects["genres"] == []

    def test_the_final_genres_are_pushed_to_the_files(self, writers, no_side_effects):
        _apply(
            _context(
                tracks=[_track("bare")],
                new_title="Renamed",
                genres_str="Rock, Pop",
                genres_list=["Rock", "Pop"],
            ),
            writers,
        )

        assert no_side_effects["files"] == [("Madball", "Renamed", ["Rock", "Pop"])]

    def test_a_failed_genre_push_does_not_fail_the_save(
        self, monkeypatch, writers
    ):
        monkeypatch.setattr(svc, "apply_album_track_genres_batch", lambda i, g: (1, 0))
        monkeypatch.setattr(svc, "persist_album_track_payloads", _persist_passthrough)

        def _boom(*_a, **_k):
            raise RuntimeError("disk gone")

        monkeypatch.setattr("services.metadata.album_service.apply_genres_to_album", _boom)

        result = _apply(
            _context(tracks=[_track("bare")], genres_str="Rock", genres_list=["Rock"]),
            writers,
        )

        assert result.genre_only_writes == 1, "the database half must stay counted"


# ---------------------------------------------------------------------------
# File jobs
# ---------------------------------------------------------------------------

class TestFileJobs:
    def test_every_row_becomes_one_job(self, writers):
        tracks = [_track("t1"), _track("t2", title="Other", track_number="2")]

        result = _apply(_context(tracks=tracks, new_title="Renamed"), writers)

        assert [job[0] for job in result.file_jobs] == ["t1", "t2"]
        track_id, track, payload, strip = result.file_jobs[0]
        assert track["id"] == track_id
        assert payload["album"] == "Renamed"
        assert strip is False

    def test_the_single_disc_decision_travels_with_the_job(self, writers):
        """The file writer pushes ``disc_number=""`` off this flag."""
        result = _apply(_context(strip_disc_numbers=True), writers)

        assert result.file_jobs[0][3] is True

    def test_a_row_without_an_id_is_skipped(self, writers):
        result = _apply(_context(tracks=[{"title": "no id"}]), writers)

        assert result.file_jobs == []
        assert writers.calls == 0


# ---------------------------------------------------------------------------
# Live-state revert
# ---------------------------------------------------------------------------

class TestTheLiveStateRevert:
    """A revert is only meaningful when the album was RECLASSIFIED."""

    @staticmethod
    def _run(album_type: str, stored_type: str, *, carries: bool = True) -> tuple[int, list]:
        calls: list[str] = []
        result = _apply(
            _context(
                tracks=[_track(musicbrainz_albumtype=stored_type)],
                album_type=album_type,
                parsed=AlbumSaveInput(album_type=album_type),
            ),
            _Writers(),
            track_carries_live_state=lambda _t: carries,
            revert_track_live_state=lambda track_id: (calls.append(track_id), True)[1],
        )
        return result.reverted_live_count, calls

    def test_a_live_album_saved_as_a_studio_album_is_reverted(self):
        count, calls = self._run(album_type="album", stored_type="album+live")

        assert count == 1
        assert calls == ["t1"]

    def test_an_ordinary_save_never_strips_the_marker(self):
        count, calls = self._run(album_type="album", stored_type="album")

        assert count == 0
        assert calls == []

    def test_a_still_live_album_is_not_reverted(self):
        count, calls = self._run(album_type="album+live", stored_type="album+live")

        assert count == 0
        assert calls == []

    def test_the_cheap_guard_can_still_refuse(self):
        count, calls = self._run(
            album_type="album", stored_type="album+live", carries=False
        )

        assert count == 0
        assert calls == []


class TestTheLiveStatePredicate:
    @pytest.mark.parametrize(
        "value",
        ["album+live", "(live)", "Live", "album+acoustic", "(Unplugged)"],
    )
    def test_live_state_types_are_recognised(self, value):
        assert album_type_is_live_state(value) is True

    @pytest.mark.parametrize(
        "value", ["album", "ep", "album+remix", "Delivery", "Alive", "", None]
    )
    def test_ordinary_types_are_not(self, value):
        assert album_type_is_live_state(value) is False

    def test_the_route_keeps_no_second_matcher(self):
        """ONE implementation: the DATABASE phase calls this predicate.

        ``ui_routes._album_type_is_live_state`` was a one-line delegate with no
        caller left once the phase moved; it is gone, and a re-grown copy would
        be a second definition that can drift (the word-boundary fix lived in
        the very matcher it delegated to).
        """
        from services.albums import album_save_service as service_module

        assert "album_type_is_live_state(" in inspect.getsource(service_module)

        import routes.ui_routes as ui_routes

        assert not hasattr(ui_routes, "_album_type_is_live_state"), (
            "the route grew a live-state matcher again — the save's predicate "
            "belongs to the database phase, which is its only caller"
        )


# ---------------------------------------------------------------------------
# The album-wide identity fan-out
# ---------------------------------------------------------------------------

class TestTheAlbumWideFanOut:
    @staticmethod
    def _context_for_fan_out() -> AlbumSaveContext:
        return _context(
            album_mbid_field="album_mbid",
            album_rg_field="album_release_group_mbid",
            album_mbid="release-1",
            album_rg_mbid="group-1",
        )

    def test_it_runs_when_an_identifier_box_was_posted(self, writers, monkeypatch):
        calls = []
        monkeypatch.setattr(svc, "persist_album_track_payloads", _persist_passthrough)
        monkeypatch.setattr(
            "services.metadata.album_service.apply_album_wide_ids",
            lambda **kw: (calls.append(kw), {"rows_updated": 4, "files_updated": 2})[1],
        )

        result = _apply(self._context_for_fan_out(), writers)

        assert calls and calls[0]["album_mbid"] == "release-1"
        assert result.updated_count == 4, (
            "rows corrected outside this page's scope must be counted, or the "
            "save reports a partial edit"
        )

    def test_it_is_skipped_when_no_identifier_box_was_posted(
        self, writers, monkeypatch
    ):
        calls = []
        monkeypatch.setattr(
            "services.metadata.album_service.apply_album_wide_ids",
            lambda **kw: (calls.append(kw), {"rows_updated": 0})[1],
        )

        _apply(_context(new_title="Renamed"), writers)

        assert calls == []

    def test_its_failure_cannot_fail_the_save(self, writers, monkeypatch):
        monkeypatch.setattr(svc, "persist_album_track_payloads", _persist_passthrough)

        def _boom(**kw):
            raise RuntimeError("nope")

        monkeypatch.setattr("services.metadata.album_service.apply_album_wide_ids", _boom)

        result = _apply(self._context_for_fan_out(), writers)

        assert result.updated_count == 1, "the page's own rows are already saved"

    def test_an_explicit_release_id_clear_does_not_unify_it_back(
        self, writers, monkeypatch
    ):
        unify_calls = []
        monkeypatch.setattr(svc, "persist_album_track_payloads", _persist_passthrough)
        monkeypatch.setattr(
            "services.metadata.album_service.apply_album_wide_ids",
            lambda **kw: {"rows_updated": 1, "files_updated": 0},
        )
        monkeypatch.setattr(
            "services.metadata.album_lookup_skip_service.album_lookup_skip",
            lambda artist, album: False,
        )
        monkeypatch.setattr(
            "services.metadata.album_release_unify_service.unify_album_release_identity",
            lambda *a, **k: unify_calls.append(k) or {},
        )

        ctx = _context(
            album_mbid_field="album_mbid",
            album_rg_field="album_release_group_mbid",
            album_mbid="",
            album_rg_mbid="group-1",
        )
        _apply(ctx, writers)

        assert unify_calls == []
