"""Rating V2 reports per-batch progress for its two longest write loops.

Reported from a real 68,625-track preview: the job logged one
"Writing V2 diagnostics for 68,625 track(s)…" line and then nothing for minutes,
while the dashboard header sat at "0/7" (``0/?`` without a total). The write
phase is ~137 batches and the star phase another chunk, and neither reported a
count or a percentage.
"""

from __future__ import annotations

from services.popularity.rating_v2 import service as svc


class _Session:
    def execute(self, *a, **k):
        return None

    def commit(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _results(n: int):
    return {
        str(i): svc.RatingV2Result(track_id=str(i), stars=0) for i in range(n)
    }


def test_diagnostics_write_reports_every_batch_and_ends_at_the_total(monkeypatch):
    monkeypatch.setattr(svc, "db_session", lambda: _Session())
    monkeypatch.setattr(svc, "_write_batch_size", lambda: 100)
    monkeypatch.setattr(svc, "_DIAGNOSTIC_KEYS", ())

    seen: list[tuple[int, int]] = []
    written = svc.persist_v2_diagnostics(
        _results(1050),
        state_key=None,
        on_progress=lambda done, total: seen.append((done, total)),
    )

    assert written == 1050
    assert [d for d, _t in seen] == [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1050]
    assert seen[-1] == (1050, 1050), "the bar must be able to reach its end"
    assert all(t == 1050 for _d, t in seen)


def test_a_partial_final_batch_still_reports_the_true_total(monkeypatch):
    monkeypatch.setattr(svc, "db_session", lambda: _Session())
    monkeypatch.setattr(svc, "_write_batch_size", lambda: 100)
    monkeypatch.setattr(svc, "_DIAGNOSTIC_KEYS", ())

    seen: list[tuple[int, int]] = []
    svc.persist_v2_diagnostics(
        _results(137),
        state_key=None,
        on_progress=lambda done, total: seen.append((done, total)),
    )
    assert seen[-1] == (137, 137)


def test_no_progress_callback_is_still_safe(monkeypatch):
    """Older callers pass no callback; the write must not require one."""
    monkeypatch.setattr(svc, "db_session", lambda: _Session())
    monkeypatch.setattr(svc, "_write_batch_size", lambda: 100)
    monkeypatch.setattr(svc, "_DIAGNOSTIC_KEYS", ())

    assert svc.persist_v2_diagnostics(_results(150), state_key=None) == 150
