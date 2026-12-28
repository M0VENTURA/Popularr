"""Catalogue mutation lock: re-entrant in one thread, serial across threads."""

from __future__ import annotations

import json
import os
import threading
import time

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


def test_full_navidrome_import_is_not_held_under_the_catalogue_lock():
    """The import must lock its short writes, not the whole multi-hour run."""
    from services.scanning.pipelines.navidrome_pipeline import (
        run_navidrome_import_scan,
    )

    assert not hasattr(
        run_navidrome_import_scan, "__wrapped__"
    ), "run_navidrome_import_scan must not be wrapped by @locked"


def test_import_write_guard_takes_and_releases_the_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    import services.catalogue_mutation_lock as lock
    from services.scanning.navidrome_import import _import_write_guard

    with _import_write_guard("write") as acquired:
        assert acquired is True
        assert lock.process_holds_catalogue_lock("navidrome_import")
    assert lock.process_holds_catalogue_lock("navidrome_import") is False


def test_import_write_guard_reports_a_busy_lock(monkeypatch):
    from contextlib import contextmanager
    from services.scanning import navidrome_import as ni

    @contextmanager
    def _busy(reason, **kwargs):
        yield False

    monkeypatch.setattr(ni, "catalogue_mutation_lock", _busy)
    with ni._import_write_guard("write") as acquired:
        assert acquired is False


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


def _wait_for_waiter_count(lock, count: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(lock._read_intents()) >= count:
            return
        time.sleep(0.01)


def test_waiter_registers_intent_without_blocking_on_process_lock(
    tmp_path, monkeypatch
):
    import services.catalogue_mutation_lock as lock

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
    holding = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with lock.catalogue_mutation_lock("playlist_publish", timeout=2.0):
            holding.set()
            release.wait(5.0)

    def waiter() -> None:
        with lock.catalogue_mutation_lock("navidrome_import", timeout=2.0):
            pass

    holder_thread = threading.Thread(target=holder)
    waiter_thread = threading.Thread(target=waiter)
    try:
        holder_thread.start()
        assert holding.wait(2.0)
        waiter_thread.start()
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline and not lock._read_intents():
            time.sleep(0.01)
        assert lock._read_intents(), (
            "a waiter must publish its queue intent before blocking on the "
            "in-process lock, or later arrivals can barge past it"
        )
    finally:
        release.set()
        holder_thread.join(5.0)
        waiter_thread.join(5.0)


def test_import_reacquiring_cannot_starve_a_waiting_playlist_publish(
    tmp_path, monkeypatch
):
    import services.catalogue_mutation_lock as lock

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))

    order: list[str] = []
    holding = threading.Event()
    release = threading.Event()
    stop = threading.Event()

    def importer() -> None:
        first = True
        while not stop.is_set():
            with lock.catalogue_mutation_lock(
                "navidrome_import", timeout=2.0
            ) as acquired:
                if not acquired:
                    continue
                if first:
                    first = False
                    order.append("import")
                    holding.set()
                    release.wait(5.0)
                else:
                    order.append("import_reacquire")
                    time.sleep(0.01)

    def publisher() -> None:
        with lock.catalogue_mutation_lock(
            "playlist_publish", timeout=5.0
        ) as acquired:
            order.append("publish" if acquired else "publish_timeout")

    import_thread = threading.Thread(target=importer)
    publisher_thread = threading.Thread(target=publisher)
    try:
        import_thread.start()
        assert holding.wait(2.0), "importer did not acquire the lock"
        publisher_thread.start()
        _wait_for_waiter_count(lock, 1)
        assert lock._read_intents(), "publisher never registered a waiter intent"
        release.set()
        publisher_thread.join(5.0)
    finally:
        release.set()
        stop.set()
        import_thread.join(5.0)
        publisher_thread.join(5.0)

    assert "publish" in order, order
    publish_index = order.index("publish")
    assert "import_reacquire" not in order[:publish_index], (
        f"the import barged ahead of the waiting playlist publish: {order}"
    )


def test_equal_priority_waiters_are_served_in_arrival_order(tmp_path, monkeypatch):
    import services.catalogue_mutation_lock as lock

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))

    order: list[str] = []
    holding = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with lock.catalogue_mutation_lock("playlist_publish", timeout=2.0):
            order.append("holder")
            holding.set()
            release.wait(5.0)

    def waiter(label: str) -> None:
        with lock.catalogue_mutation_lock(label, timeout=5.0) as acquired:
            order.append(label if acquired else f"{label}_timeout")

    holder_thread = threading.Thread(target=holder)
    first_thread = threading.Thread(target=waiter, args=("file_tag_write",))
    second_thread = threading.Thread(target=waiter, args=("rating_v2_apply",))
    try:
        holder_thread.start()
        assert holding.wait(2.0)
        first_thread.start()
        _wait_for_waiter_count(lock, 1)
        second_thread.start()
        _wait_for_waiter_count(lock, 2)
        release.set()
        first_thread.join(5.0)
        second_thread.join(5.0)
    finally:
        release.set()
        holder_thread.join(5.0)
        first_thread.join(5.0)
        second_thread.join(5.0)

    assert order[:3] == ["holder", "file_tag_write", "rating_v2_apply"], order


def test_stale_waiter_intent_is_pruned(tmp_path, monkeypatch):
    import services.catalogue_mutation_lock as lock

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))

    directory = lock._intents_dir()
    os.makedirs(directory, exist_ok=True)
    stale_path = os.path.join(directory, "stale.json")
    with open(stale_path, "w", encoding="utf-8") as handle:
        json.dump(
            {"token": "dead", "priority": 100, "requested_at": time.time_ns()},
            handle,
        )
    old = time.time() - 60.0
    os.utime(stale_path, (old, old))

    assert lock._read_intents() == []
    assert not os.path.exists(stale_path), "an abandoned waiter intent was not removed"


def test_waiting_intent_is_removed_after_timeout(tmp_path, monkeypatch):
    import services.catalogue_mutation_lock as lock

    monkeypatch.setenv("SCAN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lock, "_lock_path", lambda: str(tmp_path / "catalogue.lock"))
    monkeypatch.setattr(lock, "_try_exclusive_file_lock", lambda _handle: False)

    with lock.catalogue_mutation_lock("playlist_publish", timeout=0.05) as acquired:
        assert acquired is False

    assert lock._read_intents() == [], "a failed waiter left its intent behind"
