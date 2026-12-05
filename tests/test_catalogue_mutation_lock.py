"""Catalogue mutation lock: re-entrant in one thread, serial across threads."""

from __future__ import annotations

import threading

from services.catalogue_mutation_lock import catalogue_mutation_lock


def test_stopped_import_metadata_is_treated_as_stale(tmp_path, monkeypatch):
    import json
    import services.catalogue_mutation_lock as lock
    import services.navidrome.import_gate as gate

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
    monkeypatch.setattr(lock, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(gate, "clear_stale_import_state", lambda: False)
    monkeypatch.setattr(gate, "is_import_running_uncached", lambda: False)
    with open(lock._meta_path(), "w", encoding="utf-8") as handle:
        json.dump({"pid": 62, "job": "navidrome_import",
                   "held_since": "2026-12-05T17:53:02"}, handle)
    status = lock.catalogue_lock_status()
    assert status["held"] is False
    assert status.get("stale_job") == "navidrome_import"


def test_lock_is_reentrant_in_one_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    with catalogue_mutation_lock("outer") as outer:
        with catalogue_mutation_lock("inner") as inner:
            assert outer is True and inner is True


def test_two_threads_do_not_enter_together(tmp_path, monkeypatch):
    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    entered: list[str] = []
    release = threading.Event()

    def first():
        with catalogue_mutation_lock("first"):
            entered.append("first")
            release.wait(2.0)

    def second():
        with catalogue_mutation_lock("second"):
            entered.append("second")

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    import time

    time.sleep(0.1)
    assert entered == ["first"]
    release.set()
    t1.join(2.0)
    t2.join(2.0)
    assert entered == ["first", "second"]
