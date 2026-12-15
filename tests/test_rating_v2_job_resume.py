from __future__ import annotations

import threading

from services.popularity.rating_v2 import jobs


def test_a_config_v2_job_resumes_after_a_database_outage(monkeypatch):
    calls = {"n": 0}
    done = threading.Event()
    writes: list[dict] = []

    def _run_rating_v2(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError(
                "database unavailable (recovering from a restart); retry in 10s"
            )
        done.set()
        return {"tracks": 1, "changed": 1}

    monkeypatch.setattr(
        "helpers.config_helpers.get_rating_v2_config",
        lambda config=None: {"enabled": True},
    )
    monkeypatch.setattr(jobs, "run_rating_v2", _run_rating_v2)
    monkeypatch.setattr(jobs, "_claim", lambda _scan_type: True)
    monkeypatch.setattr(jobs, "_release", lambda _scan_type: None)
    monkeypatch.setattr(
        jobs,
        "_write_progress",
        lambda *a, **k: writes.append(dict(k)),
    )
    monkeypatch.setattr(jobs, "_wait_for_db_recovery", lambda *a, **k: True)

    started = jobs.start_rating_v2(preview=True)
    assert started["started"] is True
    assert done.wait(3.0), "the V2 job did not resume after the outage"
    # Let the worker write its final progress frame after setting the event.
    for _ in range(100):
        if any(w.get("status") == "complete" for w in writes):
            break
        done.wait(0.01)

    assert calls["n"] == 2
    assert any("waiting to resume" in str(w.get("detail") or "") for w in writes)
    assert any(w.get("status") == "complete" for w in writes)
    assert not any(w.get("status") == "failed" for w in writes)
