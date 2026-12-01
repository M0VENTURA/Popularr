"""Route-level smoke tests for the album save's redirect/flash orchestration.

WHAT THIS COVERS
----------------
Everything the save *does* now lives in the three services (contract → database
phase → file phase, driven by the coordinator), and each of those has its own
suite. What the ROUTE still owns is request-scoped: the flashes, the redirect
target, and the branch that must not claim a completed save when the database
half was abandoned.

So these drive the real ``album_detail`` POST through the Quart test client —
no browser — and assert only what the user sees:

* a normal save redirects to ``#tab-details`` on the album's address and says
  how many tracks were updated;
* a save that changes NOTHING (a single-disc album posted back unchanged) says
  "No changes were made." rather than inventing work;
* a save whose disk phase is handed to the background service (or abandoned at
  its inline budget) says the tagging continues and does NOT claim the files
  were written by this request.

The DATABASE/disk work itself is stubbed through the same seams the phase tests
use: ``upsert_tracks_bulk`` for the write, and the file phase's own runner for
the disk half. Nothing here needs a network, a real file or a browser.
"""

from __future__ import annotations

import threading
import time

import pytest

ALBUM_URL = "/album/Madball/Not%20Your%20Kingdom"
ARTIST = "Madball"
ALBUM = "Not Your Kingdom"


# ---------------------------------------------------------------------------
# The album page's rows, as the route loads them (SELECT * — every column)
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeRow:
    def __init__(self, mapping):
        self._mapping = dict(mapping)


class _Track(dict):
    @property
    def _mapping(self):
        return dict(self)


class _FakeSession:
    """Serves the route's track read; every other statement is a no-op."""

    def __init__(self, tracks):
        self._tracks = tracks

    def execute(self, statement, params=None, *a, **k):
        if "FROM tracks" in str(statement):
            return _FakeResult([_FakeRow(t) for t in self._tracks])
        return _FakeResult([])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _route_track(track_id: str, **over):
    row = _Track({
        "id": track_id,
        "title": track_id,
        "artist": ARTIST,
        "album": ALBUM,
        "album_artist": ARTIST,
        "track_number": "1",
        # No disc number: a single-disc album with nothing to strip, so an
        # unchanged POST really is a no-op (the "no changes" case below).
        "disc_number": None,
        "file_path": f"/music/{track_id}.flac",
        "year": "2024",
    })
    row.update(over)
    return row


@pytest.fixture
def album_env(monkeypatch, db_session):
    """A two-track album page wired to fakes, plus a record of what was written.

    Only the route's collaborators are replaced: the form parsing, the
    coordinator, both phases and the flashes all run for real.
    """
    import routes.ui_routes as ui

    tracks = [_route_track("smoke-1"), _route_track("smoke-2")]
    written: list[dict] = []

    monkeypatch.setattr("helpers.app_hooks.needs_setup", lambda: False)
    monkeypatch.setattr(ui, "db_session", lambda *a, **kw: _FakeSession(tracks))
    monkeypatch.setattr(ui, "get_config", lambda: {})
    monkeypatch.setattr(
        ui, "upsert_tracks_bulk",
        lambda payloads: (written.extend(payloads) or (len(payloads), 0)),
    )
    monkeypatch.setattr(ui, "resolve_music_file_path", lambda p: None)
    monkeypatch.setattr(ui, "update_file_tags", lambda path, tags, force=False: True)
    monkeypatch.setattr(ui, "track_carries_live_state", lambda t: False)
    monkeypatch.setattr(ui, "revert_track_live_state", lambda t: False)
    monkeypatch.setattr(ui, "get_album_tag_inconsistencies", lambda *a, **k: [])
    monkeypatch.setattr(ui, "get_recent_album_scans", lambda *a, **k: [])
    # The disk phase never touches a file or the network in these tests: its
    # runner is the phase's own seam, resolved at call time.
    monkeypatch.setattr(
        "services.albums.album_save_file_phase._write_album_track_files_bounded",
        lambda jobs, **kw: [(True, f"/music/{job[0]}.flac") for job in jobs],
    )
    return written


async def _post(client, **fields):
    form = {"album_title": ALBUM, "album_artist": ARTIST}
    form.update(fields)
    response = await client.post(ALBUM_URL, form=form)
    return response, await _flashes(client)


async def _flashes(client) -> list[tuple[str, str]]:
    """Read (and clear) the flashed messages the save left in the session."""
    async with client.session_transaction() as sess:
        return list(sess.pop("_flashes", []) or [])


def _redirect_target(response) -> str:
    assert response.status_code == 302, response.status_code
    return response.headers["Location"]


# ---------------------------------------------------------------------------
# 1. The happy path
# ---------------------------------------------------------------------------


class TestANormalSave:
    async def test_it_redirects_to_the_edit_tab_and_says_what_it_saved(
        self, client, album_env,
    ):
        response, flashes = await _post(client, album_title="Renamed")

        target = _redirect_target(response)
        assert target.endswith("#tab-details"), (
            "the save must come back to the EDIT ALBUM tab it was submitted "
            f"from, not the tracklist: {target}"
        )
        assert "Madball/Renamed" in target, (
            f"the redirect must follow the renamed album: {target}"
        )
        messages = [text for _category, text in flashes]
        assert messages and messages[0] == (
            "Album metadata saved — 2 track(s) updated."
        ), messages
        assert album_env, "the database half was never called"
        assert all(p.get("album") == "Renamed" for p in album_env), album_env

    async def test_a_no_op_single_disc_save_says_so(self, client, album_env):
        """Posting the page back unchanged must not invent work.

        The album is single-disc with NO disc numbers, so the album-wide disc
        clear has nothing to clear and the payloads come back empty — the one
        case that legitimately reports "No changes were made.".
        """
        response, flashes = await _post(client, album_title=ALBUM)

        _redirect_target(response)
        messages = [text for _category, text in flashes]
        assert "No changes were made." in messages, messages
        assert not album_env, (
            "a save with nothing to write must not reach the bulk writer"
        )

    async def test_a_blank_album_title_is_not_a_rename(self, client, album_env):
        """CONTROL for the case above: an empty title means "leave it alone"."""
        response, _flashes_seen = await _post(client, album_title="")

        target = _redirect_target(response)
        assert "Madball/Not%20Your%20Kingdom" in target or (
            "Madball/Not Your Kingdom" in target
        ), target


# ---------------------------------------------------------------------------
# 2. The deferred disk phase
# ---------------------------------------------------------------------------


class TestTheDiskPhaseCanBeDeferred:
    async def test_a_backgrounded_save_says_the_tagging_continues(
        self, client, album_env, monkeypatch,
    ):
        """Past the configured track count the disk phase is queued, and the
        response must SAY so — otherwise the user cannot tell whether the file
        tags were written."""
        import services.albums.album_save_file_phase as file_phase

        queued: list[dict] = []
        monkeypatch.setattr(
            "helpers.config_helpers.get_config",
            lambda: {"album_save": {"background": {
                "enabled": True, "track_threshold": 1,
            }}},
        )
        monkeypatch.setattr(
            "services.metadata.album_file_sync_service.enqueue_album_file_sync",
            lambda **kwargs: queued.append(kwargs),
        )

        response, flashes = await _post(client, album_title="Renamed")

        _redirect_target(response)
        messages = [text for _category, text in flashes]
        assert any(
            "in the background" in text and "does not need to stay open" in text
            for text in messages
        ), messages
        assert queued, "the disk phase was never handed to the background service"
        # The runner the background thread gets must still carry this save's
        # hooks (see ``_runner_carrying``): a bare runner would fall back to the
        # phase's default tag-writer primitives.
        runner = queued[0]["payload"]["runner"]
        assert getattr(runner, "func", runner) is file_phase.run_album_file_sync_phases

    async def test_an_abandoned_disk_phase_is_reported_as_unfinished(
        self, client, album_env, monkeypatch,
    ):
        """⚠️ An abandoned inline phase is NOT a completed save.

        The budget expires, the response stops waiting — and the flash must say
        the tagging continues rather than claim the files were written. The
        worker thread still finishes (asserted, because that is the contract).
        """
        import services.albums.album_save_file_phase as file_phase

        wrote = threading.Event()
        seen: list[str] = []

        def _slow_writes(jobs, **_kwargs):
            # Slower than the budget below, so the AWAIT expires while this
            # keeps running on its own thread — which is the real contract.
            time.sleep(0.3)
            seen.extend(f"/music/{job[0]}.flac" for job in jobs)
            wrote.set()
            return [(True, f"/music/{job[0]}.flac") for job in jobs]

        monkeypatch.setattr(
            file_phase, "_write_album_track_files_bounded", _slow_writes,
        )
        # A tiny budget makes the wait expire deterministically; the thread it
        # abandoned keeps writing.
        monkeypatch.setattr(file_phase, "inline_disk_budget", lambda *_a, **_kw: 0.05)

        response, flashes = await _post(client, album_title="Renamed")

        _redirect_target(response)
        messages = [text for _category, text in flashes]
        assert any(
            "in the background" in text and "does not need to stay open" in text
            for text in messages
        ), messages
        assert not any(
            "embedded into track files" in text for text in messages
        ), "the abandoned disk phase must not claim it embedded anything"
        assert wrote.wait(5), (
            "the abandoned worker thread must still finish writing the files"
        )
        assert seen == ["/music/smoke-1.flac", "/music/smoke-2.flac"], seen


# ---------------------------------------------------------------------------
# 3. The stashed review is cleared
# ---------------------------------------------------------------------------


class TestTheStashedReviewIsDiscarded:
    async def test_a_saved_review_clears_the_recommendations(
        self, client, album_env, monkeypatch,
    ):
        """A submitted review applied the stash; offering it again is stale."""
        import services.metadata.pending_update_service as pending

        discarded: list[tuple] = []
        monkeypatch.setattr(
            pending, "discard_album_recommendations",
            lambda artist, album: discarded.append((artist, album)),
        )

        response, flashes = await _post(
            client, album_title=ALBUM, pending_recommendations="1",
        )

        _redirect_target(response)
        assert discarded == [(ARTIST, ALBUM)], (
            "the stashed Lookup-MBID review was not cleared after a save that "
            "applied it — the page would keep offering the same values"
        )
        assert "No changes were made." in [text for _c, text in flashes]
