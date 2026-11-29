"""A stale import row must not block every future import.

⭐⭐ THE DEFECT.

``run_navidrome_import_scan`` refuses to start when ``is_import_running_uncached()``
is true. That reads the SAME ``scan_states`` row the import writes. When a server
restart killed an import mid-flight the row kept ``is_running=True``;
``reset_stale_scan_states`` clears that at startup, but when it did not run (a
worker that booted before the row was written, a crash during shutdown) the flag
survived — and then the import's own guard refused every new import, forever:

    "the navidrome import halted during a server restart, but it still thinks
     it's going to and won't allow a second one to start"

The guard asks "is a DIFFERENT import running?", which a bare flag cannot answer
across processes. ``clear_stale_import_state`` verifies the CLAIM: the import
refreshes ``updated_at`` as it walks artists (``write_progress_with_current_artist``
is called per artist inside ``_process_one``), so a row that has not been touched
for 15 minutes has no live writer.
"""

from __future__ import annotations

import datetime as dt

import pytest

from services.navidrome import import_gate as gate


def _utc(*args) -> dt.datetime:
    return dt.datetime(*args, tzinfo=dt.timezone.utc)


class _Row:
    def __init__(self, *, is_running=True, updated_at=None):
        self.scan_type = "navidrome_scan"
        self.is_running = is_running
        self.status = "running" if is_running else "idle"
        self.stop_requested = False
        self.updated_at = updated_at


class _Session:
    def __init__(self, row):
        self.row = row
        self.committed = False

    def query(self, *_a, **_k):
        return self

    def filter_by(self, **_k):
        return self

    def first(self):
        return self.row

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def install(monkeypatch):
    """Patch the DB session so ``clear_stale_import_state`` sees our row."""
    state = {"row": None, "session": None}

    def _make(row):
        state["row"] = row
        session = _Session(row)
        state["session"] = session
        import db.engine as engine

        monkeypatch.setattr(engine, "db_session", lambda *a, **k: session)
        gate.reset_cache()
        return session

    yield _make
    monkeypatch.undo()
    gate.reset_cache()


class TestAStaleRowIsCleared:
    def test_a_long_untouched_running_row_is_cleared(self, install) -> None:
        row = _Row(updated_at=_utc(2026, 1, 1, 0, 0))
        session = install(row)

        # "Now" is far past the row.
        cleared = gate.clear_stale_import_state(
            now=_utc(2026, 1, 1, 2, 0).timestamp()
        )

        assert cleared is True
        assert row.is_running is False, (
            "a stale is_running row wedges the import's own guard forever"
        )
        assert row.status == "interrupted"
        assert row.stop_requested is False
        assert session.committed is True

    def test_clearing_a_stale_row_lets_the_next_import_start(self, install) -> None:
        """THE REPORTED SYMPTOM: no second import could start."""
        row = _Row(updated_at=_utc(2026, 1, 1, 0, 0))
        install(row)
        assert gate.is_import_running_uncached() is True

        gate.clear_stale_import_state(now=_utc(2026, 1, 1, 2, 0).timestamp())

        assert gate.is_import_running_uncached() is False

    def test_a_fresh_row_is_left_alone(self, install) -> None:
        """CONTROL: a LIVE import must keep its claim, or two would run at once."""
        row = _Row(updated_at=_utc(2026, 1, 1, 0, 0))
        install(row)

        # One minute later — well inside the window.
        cleared = gate.clear_stale_import_state(
            now=_utc(2026, 1, 1, 0, 1).timestamp()
        )

        assert cleared is False
        assert row.is_running is True, (
            "clearing a live import's row would allow a second import alongside it"
        )

    def test_a_row_with_no_timestamp_is_treated_as_stale(self, install) -> None:
        """A running row that was never stamped cannot be shown to be alive."""
        row = _Row(updated_at=None)
        install(row)
        assert gate.clear_stale_import_state(now=_utc(2026, 1, 1).timestamp()) is True
        assert row.is_running is False

    def test_a_not_running_row_is_untouched(self, install) -> None:
        """CONTROL: nothing to clear, nothing to report."""
        row = _Row(is_running=False, updated_at=_utc(2026, 1, 1, 0, 0))
        session = install(row)
        assert gate.clear_stale_import_state(now=_utc(2026, 1, 2).timestamp()) is False
        assert session.committed is False

    def test_a_missing_row_is_not_an_error(self, install) -> None:
        install(None)
        assert gate.clear_stale_import_state(now=_utc(2026, 1, 1).timestamp()) is False

    def test_it_never_raises_when_the_db_is_unavailable(self, monkeypatch) -> None:
        """CONTROL: it runs on the import's start path and must not stop it."""
        import db.engine as engine

        def _boom(*_a, **_k):
            raise RuntimeError("db down")

        monkeypatch.setattr(engine, "db_session", _boom)
        assert gate.clear_stale_import_state() is False


class TestTheThreshold:
    def test_the_window_is_minutes_not_seconds(self) -> None:
        """A long album import may legitimately pause between writes."""
        assert gate._STALE_AFTER_SECONDS >= 300, (
            "too short a window would clear a LIVE import mid-album and let a "
            "second one start"
        )

    def test_the_window_is_bounded(self) -> None:
        """...but a dead import must not block for hours either."""
        assert gate._STALE_AFTER_SECONDS <= 3600

    def test_a_naive_timestamp_is_treated_as_utc(self, install) -> None:
        """The column is tz-aware, but SQLite can hand back a naive value."""
        row = _Row(updated_at=dt.datetime(2026, 1, 1, 0, 0))
        install(row)
        assert gate.clear_stale_import_state(
            now=_utc(2026, 1, 1, 2, 0).timestamp()
        ) is True


class TestTheImportGuardVerifiesBeforeRefusing:
    def test_the_pipeline_clears_stale_state_before_checking(self) -> None:
        """The guard must not trust the flag it is about to write itself."""
        import inspect

        from services.scanning.pipelines import navidrome_pipeline

        source = inspect.getsource(navidrome_pipeline.run_navidrome_import_scan)
        assert "clear_stale_import_state" in source, (
            "without this the import refuses to start because of its OWN stale row"
        )
        # Order matters: clear, THEN ask.
        assert source.index("clear_stale_import_state") < source.index(
            "is_import_running_uncached()"
        )

    def test_the_import_writes_a_progress_row_per_artist(self) -> None:
        """WHY the 15-minute window is safe: a live import refreshes it."""
        import inspect

        from services.scanning.pipelines import navidrome_pipeline

        source = inspect.getsource(navidrome_pipeline.run_navidrome_import_scan)
        body = source[source.index("def _process_one"):]
        assert "write_progress_with_current_artist" in body, (
            "a per-artist heartbeat is what lets a stale row be told apart from "
            "a live one"
        )
