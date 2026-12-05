"""Catalogue mutation lock: re-entrant in one thread, serial across threads."""

from __future__ import annotations

import threading

from services.catalogue_mutation_lock import catalogue_mutation_lock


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
