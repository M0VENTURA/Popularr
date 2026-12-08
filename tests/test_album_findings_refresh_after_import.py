"""A download import must refresh the album's LOCAL findings.

Reported: after a track imported, the album page still could not show which
duplicate was the correct copy — the verdict only appeared on the next page load
that re-scored the album. The missing-track list was also still listing the track
that had just been imported.

``album_findings_refresh_service`` re-derives both, debounced per album so a
multi-track import runs it once.

⚠️ It is deliberately NOT ``run_album_pipeline``: that starts with a NAVI DROME
import, and Navidrome only learns about a new file when it re-scans — so an
immediately-triggered pipeline usually matches nothing and silently does
nothing, at the cost of a full popularity pass per album.
"""

from __future__ import annotations

import inspect
import threading

import pytest

from services.metadata import album_findings_refresh_service as svc


@pytest.fixture(autouse=True)
def _clean_state():
    svc.cancel_pending_refreshes()
    with svc._state_lock:
        svc._last_run.clear()
    yield
    svc.cancel_pending_refreshes()


class _Timer:
    """Records timers instead of starting threads."""

    created: list["_Timer"] = []

    def __init__(self, interval, function, args=()):
        self.interval = interval
        self.function = function
        self.args = args
        self.cancelled = False
        self.daemon = False
        _Timer.created.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


@pytest.fixture()
def timers(monkeypatch):
    _Timer.created = []
    monkeypatch.setattr(svc.threading, "Timer", _Timer)
    return _Timer


class TestDebouncing:
    def test_one_refresh_per_album_no_matter_how_many_tracks(self, timers):
        for _ in range(20):
            svc.schedule_album_findings_refresh("Slipknot", "All Hope Is Gone")

        live = [t for t in timers.created if not t.cancelled]
        assert len(live) == 1, (
            "a 20-track import must not re-score the album 20 times"
        )
        # The surviving timer is the LAST one scheduled.
        assert live[0] is timers.created[-1]

    def test_each_album_gets_its_own_timer(self, timers):
        svc.schedule_album_findings_refresh("A", "One")
        svc.schedule_album_findings_refresh("B", "Two")

        live = [t for t in timers.created if not t.cancelled]
        assert len(live) == 2

    def test_the_debounce_interval_is_positive(self, timers):
        svc.schedule_album_findings_refresh("A", "One")
        assert timers.created[0].interval > 0
        assert timers.created[0].daemon is True, (
            "a pending refresh must not keep the process alive"
        )

    def test_a_missing_album_or_artist_is_not_scheduled(self, timers):
        assert svc.schedule_album_findings_refresh("", "Album") is False
        assert svc.schedule_album_findings_refresh("Artist", "") is False
        assert timers.created == []

    def test_cancelling_clears_everything(self, timers):
        svc.schedule_album_findings_refresh("A", "One")
        svc.cancel_pending_refreshes()
        assert all(t.cancelled for t in timers.created)


class TestTheRefreshWork:
    def test_it_recomputes_duplicates_and_the_missing_list(self, monkeypatch):
        calls: dict[str, tuple] = {}

        monkeypatch.setattr(
            "services.metadata.album_missing_service.find_duplicate_tracks",
            lambda artist, album: calls.__setitem__("dupes", (artist, album))
            or {"duplicates": [{"title": "X"}, {"title": "Y"}]},
        )
        monkeypatch.setattr(
            "services.metadata.album_missing_service.get_missing_tracks_from_db",
            lambda artist, album: calls.__setitem__("missing", (artist, album))
            or {"missing": [{"title": "Still Gone"}]},
        )

        stats = svc.refresh_album_findings("Slipknot", "All Hope Is Gone")

        assert calls["dupes"] == ("Slipknot", "All Hope Is Gone")
        assert calls["missing"] == ("Slipknot", "All Hope Is Gone")
        assert stats["duplicates"] == 2
        assert stats["missing_remaining"] == 1

    def test_a_failing_duplicate_read_does_not_stop_the_missing_heal(
        self, monkeypatch
    ):
        def _boom(*a, **k):
            raise RuntimeError("db hiccup")

        monkeypatch.setattr(
            "services.metadata.album_missing_service.find_duplicate_tracks", _boom
        )
        ran = {"missing": False}
        monkeypatch.setattr(
            "services.metadata.album_missing_service.get_missing_tracks_from_db",
            lambda *a, **k: ran.__setitem__("missing", True) or {"missing": []},
        )

        stats = svc.refresh_album_findings("A", "B")
        assert ran["missing"] is True, "the two reads must be independent"
        assert stats["duplicates"] == 0

    def test_it_never_raises(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("everything is broken")

        monkeypatch.setattr(
            "services.metadata.album_missing_service.find_duplicate_tracks", _boom
        )
        monkeypatch.setattr(
            "services.metadata.album_missing_service.get_missing_tracks_from_db",
            _boom,
        )
        # Must not propagate: it runs on a timer thread off an import.
        svc.refresh_album_findings("A", "B")

    def test_blank_album_is_a_noop(self):
        stats = svc.refresh_album_findings("", "")
        assert stats == {"duplicates": 0, "missing_healed": None}


class TestItIsWiredIntoTheImport:
    def test_the_import_schedules_a_refresh(self):
        from services.downloads import download_completion_service as dcs

        body = inspect.getsource(dcs._move_and_import)
        assert "schedule_album_findings_refresh" in body, (
            "without this a newly imported copy has no verdict until a page "
            "re-scores the album"
        )

    def test_it_does_NOT_run_the_full_album_pipeline(self):
        """The pipeline starts with a Navidrome import — wrong for this."""
        from services.downloads import download_completion_service as dcs

        body = inspect.getsource(dcs._move_and_import)
        # Strip comments before checking, so an explanatory mention of the
        # pipeline is not mistaken for a call to it.
        code = "\n".join(
            line for line in body.splitlines() if not line.lstrip().startswith("#")
        )
        assert "run_album_pipeline(" not in code, (
            "the album pipeline would run before Navidrome re-scanned the file "
            "and match nothing"
        )
