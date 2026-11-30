"""A scan must not stall for ever on a blocked write or a blocked query.

⭐⭐ THE REPORT.

A metadata scan from the dashboard sat on album 7 of 5417 for **3h22m** and never
advanced. The log shows the shape exactly:

    17:32:53  [COVER_DETECT] Checking 10 track(s) for 'Abney Park - Dark Christmas'
    17:41:21  [COVER_DETECT] step 6/6 (work fallback) done — 6/10 settled
    17:41:21  [COVER_DETECT] writing tags for 6 cover(s)…
    <3h 05m with nothing but "Still checking 7/5417 albums">
    20:46:13  [COVER_DETECT] clearing 4 unconfirmed cover verdict(s)…
    <then the same heartbeat until the log ends>

    802 heartbeats on the same album. No error, no traceback — because a blocked
    statement or a blocked lock is NOT an error. It is a wait that never ends.

Six files cannot take three hours. Two unbounded waits made it possible:

  1. ``tag_file_service`` held a per-file ``threading.Lock`` with an unbounded
     ``with lock:``, around ordinary blocking I/O (``shutil.copy2``, the mutagen
     rewrite, ``filecmp``, ``os.replace``) on what is a network music volume. A
     copy that blocks on a stalled SMB/NFS mount holds the lock for ever, and
     every other writer of that file queues behind it with no limit.

  2. ``db/engine`` bounded only the TCP handshake (``connect_timeout``). A
     ``UPDATE`` that hits a row another transaction still holds waits
     indefinitely. The cover batch writer opens ONE transaction and runs a
     SELECT + several UPDATEs per track, so it holds row locks far longer than
     any single statement needs.

Neither is fixed by the heartbeat: it only LOGS, deliberately, because deciding
work is "stalled" from outside is what the docstring warns against. The fix is
that the operation can no longer wait for ever in the first place.
"""

from __future__ import annotations

import threading
import time

import pytest

from services.metadata import tag_file_service as tfs


class TestTheFileLockIsBounded:
    @pytest.fixture(autouse=True)
    def _fast_timeout(self, monkeypatch):
        """Keep the suite quick; the production value is 120s."""
        monkeypatch.setattr(tfs, "_WRITE_LOCK_TIMEOUT_SECONDS", 0.25)

    def test_a_stuck_writer_does_not_wedge_the_caller(self) -> None:
        """⭐ THE DEFECT: an unbounded acquire waited for ever."""
        path = "C:/fake/stuck-writer.flac"
        holder = tfs._path_lock(path)
        holder.acquire()
        try:
            started = time.monotonic()
            with tfs._write_lock(path) as acquired:
                elapsed = time.monotonic() - started
            assert acquired is False, "the acquire must report failure, not hang"
            assert elapsed < 5.0, f"waited {elapsed:.1f}s — it must be bounded"
        finally:
            holder.release()

    def test_a_free_lock_is_acquired_normally(self) -> None:
        """CONTROL: the normal path is unchanged."""
        path = "C:/fake/free.flac"
        with tfs._write_lock(path) as acquired:
            assert acquired is True

    def test_the_lock_is_released_after_a_successful_write(self) -> None:
        """CONTROL: a bounded acquire must still release, or the next waits."""
        path = "C:/fake/released.flac"
        with tfs._write_lock(path) as first:
            assert first is True
        with tfs._write_lock(path) as second:
            assert second is True, "the lock was not released"

    def test_the_same_file_maps_to_the_same_lock(self) -> None:
        """CONTROL — the reason a lock exists at all: two writers serialise."""
        assert tfs._path_lock("C:/fake/x.flac") is tfs._path_lock("C:/fake/x.flac")

    def test_different_files_get_different_locks(self) -> None:
        """CONTROL — parallel writes to different files must stay parallel."""
        assert tfs._path_lock("C:/fake/a.flac") is not tfs._path_lock("C:/fake/b.flac")


class TestATimedOutWriteIsSkipped:
    def test_write_tags_returns_false_rather_than_forcing(self, monkeypatch) -> None:
        """⭐ SKIPPING IS THE SAFE ANSWER, not proceeding anyway.

        Two writers copying the original means the second swap silently discards
        the first one's change — the exact corruption the lock prevents. The DB
        row is already written by the caller and the next scan re-derives the
        tag, so a skipped tag write costs one pass and nothing else.
        """
        monkeypatch.setattr(tfs, "_WRITE_LOCK_TIMEOUT_SECONDS", 0.1)

        # A real, supported file path so the format/db gates are not what stops us.
        path = "C:/fake/skip.flac"
        holder = tfs._path_lock(path)
        holder.acquire()
        try:
            result = tfs._write_tags_to_file_impl(
                path, {"title": "x"}, force=True
            )
        finally:
            holder.release()

        assert result is False

    def test_the_skipped_write_never_touches_the_file(self, monkeypatch, tmp_path) -> None:
        """The file must be left exactly as it was."""
        monkeypatch.setattr(tfs, "_WRITE_LOCK_TIMEOUT_SECONDS", 0.1)

        audio = tmp_path / "song.flac"
        audio.write_bytes(b"original bytes")
        holder = tfs._path_lock(str(audio))
        holder.acquire()
        try:
            tfs._write_tags_to_file_impl(str(audio), {"title": "new"}, force=True)
        finally:
            holder.release()

        assert audio.read_bytes() == b"original bytes", (
            "a skipped write must not modify the file"
        )


class TestTheDatabaseWaitsAreBounded:
    """``connect_timeout`` alone bounds only the TCP handshake."""

    @pytest.fixture(scope="class")
    def pg_args(self) -> dict:
        from db.engine import _build_connect_args

        return _build_connect_args("postgresql://user:pw@host/db")

    def test_a_blocked_lock_has_a_timeout(self, pg_args: dict) -> None:
        """⭐ lock_timeout turns a forever-wait into an error the retry can see."""
        options = pg_args.get("options", "")
        assert "lock_timeout=" in options, (
            "without this, an UPDATE on a row another transaction holds waits "
            "for as long as that transaction lives — the reported 3h stall"
        )

    def test_a_slow_statement_has_a_backstop(self, pg_args: dict) -> None:
        options = pg_args.get("options", "")
        assert "statement_timeout=" in options

    def test_the_lock_timeout_is_long_enough_for_real_work(self, pg_args: dict) -> None:
        """⚠️ TOO SHORT IS WORSE THAN NONE: it would fail healthy scans."""
        import re

        match = re.search(r"lock_timeout=(\d+)", pg_args.get("options", ""))
        assert match, "lock_timeout must be present"
        milliseconds = int(match.group(1))
        assert 5_000 <= milliseconds <= 60_000, (
            "a few seconds is enough to clear a stuck row lock; a minute is the "
            "most a healthy scan should ever need to wait"
        )

    def test_the_statement_timeout_is_generous(self, pg_args: dict) -> None:
        import re

        match = re.search(r"statement_timeout=(\d+)", pg_args.get("options", ""))
        assert match
        milliseconds = int(match.group(1))
        assert milliseconds >= 60_000, (
            "the slowest legitimate statement here is sub-second, so a minute+ "
            "cannot cut healthy work short"
        )

    def test_the_handshake_timeout_is_kept(self, pg_args: dict) -> None:
        """CONTROL — the existing fix must survive."""
        assert pg_args.get("connect_timeout") == 10

    def test_sqlite_is_untouched(self) -> None:
        """⚠️ SQLITE REJECTS the ``options`` kwarg — the test suite would break."""
        from db.engine import _build_connect_args

        assert _build_connect_args("sqlite:///:memory:") == {}
        assert _build_connect_args("sqlite:///./local.db") == {}


class TestTheCoverWriterHoldsItsTransactionBriefly:
    """Why the batch writer is the one that gets caught."""

    def test_the_batch_has_a_bounded_retry_count(self) -> None:
        """An unbounded retry loop would spin for ever after a timeout."""
        import inspect

        from db.repositories import cover_detection_repository as repo

        source = inspect.getsource(repo.apply_cover_metadata_batch)
        assert "max_retries: int = 5" in source
        assert "range(max_retries)" in source

    def test_the_retry_backoff_is_capped(self) -> None:
        """Every wait inside the retry must be bounded, or the cap means nothing."""
        import inspect

        from db.repositories import cover_detection_repository as repo

        source = inspect.getsource(repo.apply_cover_metadata_batch)
        assert "min(delay * (2 ** attempt), 2.0)" in source, (
            "the exponential backoff must be clamped, or a late attempt sleeps "
            "for hours"
        )
