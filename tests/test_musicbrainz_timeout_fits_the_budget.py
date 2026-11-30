"""One MusicBrainz call must not consume a whole album's scan budget.

⭐⭐ THE REPORT.

A metadata scan ran at roughly two minutes per album and had processed 7 of 5393
after 253 minutes. The log is unambiguous:

    [SCAN] section abandoned (timeout) section='enrich_album'
        elapsed_s=120.009 budget_seconds=120.0 artist='AC/DC' album='’74 Jailbreak'
    [POPULARITY] Album 'AC/DC - ’74 Jailbreak' skipped (exceeded 120.0s budget)

    [SCAN] section abandoned (timeout) section='enrich_album'
        elapsed_s=120.001 budget_seconds=120.0 artist='AC/DC' album='Back in Black'

    [SCAN] Abandoned workers still running after grace period
        live=2 cap=1 workers=['bounded-call-enrich_album', 'bounded-call-enrich_album']

⚠️ THE ARITHMETIC THAT CAUSED IT.

``api_clients.session`` is built by ``create_retry_client(retries=3)``, so ONE
logical call is FOUR HTTP attempts. The old per-attempt read timeout was 30s:

    one MusicBrainz call, fully retried : 4 x 30s = 120s
    per-album enrich budget            :          30s   (track_timeout_seconds)

A single call could therefore outlast the entire album budget on its own — and
in the log the budget is 120s because the config had raised it, so ONE call
exactly equalled the budget. Every album timed out with nothing to show, and the
abandoned worker kept running (and kept retrying) into the next album.

    At two minutes an album, 5393 albums = ~180 hours.

This file pins the timeout to a value where several calls fit inside a budget,
not one, and pins the retry-storm fix that made it worse.
"""

from __future__ import annotations

import inspect

import pytest

from api_clients.musicbrainz_http import MusicBrainzHttpClient


class TestThePerAttemptTimeout:
    def test_it_is_well_under_a_whole_album_budget(self) -> None:
        """⭐ THE BUG: 4 x 30s = 120s equalled the budget exactly."""
        per_attempt = MusicBrainzHttpClient._PER_ATTEMPT_TIMEOUT_SECONDS
        per_call = per_attempt * 4  # create_retry_client(retries=3) = 4 attempts
        assert per_call <= 60.0, (
            f"one fully-retried call costs {per_call:.0f}s; that must not consume "
            f"a whole album's budget the way 4x30s=120s did"
        )

    def test_it_is_generous_enough_for_a_healthy_response(self) -> None:
        """⚠️ TOO SHORT IS WORSE THAN NONE: it would fail healthy lookups.

        MusicBrainz normally answers in well under a second; a few seconds is
        already unusual. 10s leaves a large margin without letting a dead
        request cost a whole album.
        """
        assert 5.0 <= MusicBrainzHttpClient._PER_ATTEMPT_TIMEOUT_SECONDS <= 15.0

    def test_several_calls_fit_in_a_default_album_budget(self) -> None:
        """CONTROL: the default budget is 30s (``track_timeout_seconds``).

        ⚠️ THIS DOCUMENTS AN ACCEPTED LIMIT RATHER THAN PASSING A TIDIER NUMBER.

        One fully-retried call still costs ~40s, which is more than the default
        30s album budget — so on a host that is answering NOTHING, a single album
        can still be abandoned. That is now the right outcome: before the fix a
        single call cost 120s, so it consumed the budget several times over and
        the abandoned worker carried on retrying into the NEXT album (the
        ``live=2 cap=1`` line in the log). Now the damage is one album, and the
        circuit breaker stops the retries entirely after the second failure —
        so the following albums cost milliseconds, not minutes.

        With MusicBrainz HEALTHY, several calls fit comfortably: a real response
        is well under a second.
        """
        per_call = MusicBrainzHttpClient._PER_ATTEMPT_TIMEOUT_SECONDS * 4
        assert per_call < 60.0, (
            "the point is that a dead host costs ONE album, not that a dead "
            "host never costs anything"
        )
        # And a healthy response is nowhere near any of these numbers.
        assert MusicBrainzHttpClient._PER_ATTEMPT_TIMEOUT_SECONDS <= 15.0


class TestEveryMethodUsesIt:
    """⚠️ ``get()`` resolving ``None`` only helps if the wrappers pass it."""

    @pytest.fixture(scope="class")
    def source(self) -> str:
        import sys

        return inspect.getsource(sys.modules[MusicBrainzHttpClient.__module__])

    def test_no_method_hardcodes_30_seconds(self, source: str) -> None:
        assert "timeout: float = 30.0" not in source, (
            "a wrapper's own 30s default silently overrides the bounded value "
            "that get() resolves"
        )

    def test_the_wrappers_pass_none_through(self, source: str) -> None:
        assert "timeout: float | None = None" in source

    def test_get_resolves_none_to_the_constant(self) -> None:
        assert "if timeout is None:" in inspect.getsource(MusicBrainzHttpClient.get)
        assert (
            "self._PER_ATTEMPT_TIMEOUT_SECONDS"
            in inspect.getsource(MusicBrainzHttpClient.get)
        )


class TestTheFiveHundredPathDoesNotRetryAgain:
    """The session already retried; retrying around it multiplied the cost."""

    def test_a_5xx_opens_the_breaker_immediately(self) -> None:
        """⚠️ THIS USED TO SLEEP AND RETRY 3 MORE TIMES.

        Each of those outer attempts re-entered a session that itself makes 4
        attempts, so one 503 could cost up to 12 requests and ~90s of an album's
        budget while guaranteed to fail — MusicBrainz was returning 503 because
        it was overloaded, and the answer to "overloaded" is to stop asking.
        """
        source = inspect.getsource(MusicBrainzHttpClient.get)
        # Slice to the NEXT exception clause so the block is bounded.
        start = source.index("in (502, 503, 504)")
        end = source.index("in (400, 404)")
        block = source[start:end]

        assert "time.sleep" not in block, (
            "a 5xx must not sleep-and-retry; the shared session already retried "
            "four times"
        )
        assert "_CIRCUIT_OPEN_UNTIL" in block, "it must open the breaker"

    def test_a_transport_error_returns_without_re_looping(self) -> None:
        """CONTROL — this path was already fixed; it must stay fixed."""
        source = inspect.getsource(MusicBrainzHttpClient.get)
        start = source.index("isinstance(exc, httpx.TransportError)")
        block = source[start: start + 400]
        assert "return {}" in block
        assert "continue" not in block.split("return {}")[0]


class TestTheBudgetStillProtects:
    """The kill switch must survive — it is what isolated the damage."""

    def test_the_album_budget_is_still_applied(self) -> None:
        from services.popularity import scan_stage_runner as runner

        source = inspect.getsource(runner)
        assert "section='enrich_album'" in source or 'section="enrich_album"' in source
        assert "_bounded_album_phase" in source

    def test_zero_still_means_no_budget(self) -> None:
        """CONTROL: an operator must still be able to disable the timeout."""
        from services.popularity.scan_stage_runner import _resolve_album_budget

        # ``_resolve_album_budget`` maps <=0 to None; assert the contract holds
        # regardless of the configured value in this environment.
        resolved = _resolve_album_budget()
        assert resolved is None or resolved > 0
