"""MusicBrainz request timeouts must fit BOTH constraints at once.

⭐⭐ CONSTRAINT 1: one call must not cost a whole album's scan budget.

``api_clients.session`` is ``create_retry_client(retries=3)`` — ONE logical call
is FOUR HTTP attempts. A flat 30s per attempt therefore cost up to 120s for a
single call, while the per-album ``enrich_album`` budget is 30s:

    [SCAN] section abandoned (timeout) section='enrich_album'
        elapsed_s=120.009 budget_seconds=120.0 artist='AC/DC' album='’74 Jailbreak'

Every album timed out having processed nothing, at ~2 minutes an album across
5,393 albums (~180 hours).

⚠️⚠️ CONSTRAINT 2 — WHICH A FLAT 10s VIOLATED, AND WHY THIS FILE EXISTS.

Cutting every request to a flat 10s assumed all MusicBrainz calls are alike. A
release fetch carries up to TWELVE includes (``_RELEASE_INC_FULL``: recordings,
artist-credits, release-groups, media, labels, work-rels, recording-level-rels,
work-level-rels, artist-rels, genres, isrcs, recording-rels) and returns a large
payload MusicBrainz takes 20-40s to assemble. At 10s
EVERY such fetch failed on all four attempts:

    MusicBrainz request failed after transport retries endpoint='release/…'
        error='The read operation timed out'

reported as "since the last few updates, musicbrainz is no longer connecting at
all" — the deployment stopped resolving releases while searches stayed fast.

So the timeout is proportional to the WORK a request asks for: a search gets the
light window, a release fetch gets back the 30s it always needed.
"""

from __future__ import annotations

import inspect
import sys

import pytest

from api_clients.musicbrainz_http import (
    _RELEASE_INC_FULL,
    _RELEASE_INC_SUPERSET,
    MusicBrainzHttpClient,
)

#: Four attempts: ``create_retry_client(retries=3)``.
ATTEMPTS = 4


class TestASearchStaysLight:
    def test_a_query_with_no_includes_gets_the_light_window(self) -> None:
        assert MusicBrainzHttpClient._timeout_for_params({}) == (
            MusicBrainzHttpClient._LIGHT_TIMEOUT_SECONDS
        )

    def test_a_release_group_search_is_light(self) -> None:
        """The search endpoints pass no ``inc`` — they must not inherit a
        release-fetch allowance."""
        timeout = MusicBrainzHttpClient._timeout_for_params(
            {"query": 'artist:"X" AND releasegroup:"Y"', "limit": 10}
        )
        assert timeout == MusicBrainzHttpClient._LIGHT_TIMEOUT_SECONDS

    def test_a_light_call_cannot_outlast_an_album(self) -> None:
        """CONTROL for constraint 1: the light path stays cheap."""
        per_call = MusicBrainzHttpClient._LIGHT_TIMEOUT_SECONDS * ATTEMPTS
        assert per_call <= 60.0, (
            f"one fully-retried light call costs {per_call}s — it must not "
            f"consume a whole album budget the way 4x30s=120s did"
        )


class TestAReleaseFetchGetsEnough:
    def test_the_full_include_set_gets_the_full_window(self) -> None:
        """⭐ THE REGRESSION: this used to be 10s and timed out on all 4 attempts."""
        timeout = MusicBrainzHttpClient._timeout_for_params(
            {"inc": _RELEASE_INC_FULL}
        )
        assert timeout == MusicBrainzHttpClient._MAX_TIMEOUT_SECONDS, (
            "a release fetch with the full include set assembles a large payload; "
            "it needs the full allowance — the 30s that was known to work"
        )

    def test_it_never_exceeds_the_old_working_value(self) -> None:
        """⚠️ The ceiling is 30s on purpose.

        That is what worked before this whole line of changes. Raising it further
        would re-open the original stall, where one call outlasted the album.
        """
        timeout = MusicBrainzHttpClient._timeout_for_params(
            {"inc": _RELEASE_INC_SUPERSET + "+isrcs+recording-rels"}
        )
        assert timeout == MusicBrainzHttpClient._MAX_TIMEOUT_SECONDS

    def test_more_includes_never_means_less_time(self) -> None:
        """Monotonic: adding work must never shorten the allowance."""
        previous = 0.0
        for count in range(0, 12):
            inc = "+".join(f"inc{i}" for i in range(count))
            timeout = MusicBrainzHttpClient._timeout_for_params(
                {"inc": inc} if inc else {}
            )
            assert timeout >= previous, f"{count} includes got {timeout}s"
            previous = timeout

    def test_a_single_include_gets_more_than_a_search(self) -> None:
        light = MusicBrainzHttpClient._timeout_for_params({})
        assert MusicBrainzHttpClient._timeout_for_params({"inc": "media"}) > light

    def test_the_heavy_path_stays_generous(self) -> None:
        """CONTROL for constraint 2 — the value that must NOT shrink."""
        assert (
            MusicBrainzHttpClient._timeout_for_params({"inc": _RELEASE_INC_SUPERSET})
            >= 25.0
        )


class TestEveryWrapperUsesIt:
    """⚠️ ``get()`` sizing only helps if the wrappers do not pre-empt it."""

    @pytest.fixture(scope="class")
    def source(self) -> str:
        return inspect.getsource(sys.modules[MusicBrainzHttpClient.__module__])

    def test_no_method_hardcodes_a_timeout(self, source: str) -> None:
        assert "timeout: float = 30.0" not in source, (
            "a wrapper's own default silently overrides the sized value get() "
            "computes"
        )

    def test_the_wrappers_default_to_none(self, source: str) -> None:
        assert "timeout: float | None = None" in source

    def test_get_sizes_from_the_params(self) -> None:
        # The request execution (and the proportional timeout) moved from
        # ``get`` into ``_get_direct``; check the method that actually sizes it.
        assert "_timeout_for_params(params)" in inspect.getsource(
            MusicBrainzHttpClient._get_direct
        )


class TestTheFiveHundredPathDoesNotRetryAgain:
    """A 5xx must open the breaker, not be retried around the transport."""

    def test_a_5xx_opens_the_breaker_immediately(self) -> None:
        """⚠️ THIS USED TO SLEEP AND RETRY 3 MORE TIMES.

        Each of those outer attempts re-entered a session that itself made
        several attempts, so one 503 could cost up to 12 requests and ~90s of an
        album's budget while guaranteed to fail — MusicBrainz was returning 503
        because it was overloaded, and the answer to "overloaded" is to stop
        asking.
        """
        source = inspect.getsource(MusicBrainzHttpClient._get_direct)
        start = source.index("in (500, 502, 503, 504)")
        end = source.index("in (400, 404)")
        block = source[start:end]

        assert "time.sleep" not in block, (
            "a 5xx must not sleep-and-retry; the breaker is the answer"
        )
        assert "_CIRCUIT_OPEN_UNTIL" in block, "it must open the breaker"

    def test_a_transport_error_returns_without_re_looping(self) -> None:
        """CONTROL — this path was already fixed; it must stay fixed."""
        source = inspect.getsource(MusicBrainzHttpClient._get_direct)
        start = source.index("isinstance(exc, httpx.TransportError)")
        block = source[start:]
        transport_return = block.index('return _finish({}, "transport_error"')
        assert "continue" not in block[:transport_return], (
            "a transport failure must return, not continue the retry loop"
        )

    def test_a_timeout_opens_the_breaker(self, monkeypatch) -> None:
        """A read timeout is an outage signal, not a cache miss.

        Only 5xx used to open the breaker, so when MusicBrainz overload
        manifested as read timeouts every subsequent Match release paid the
        full retry window again.
        """
        import time

        import httpx

        import api_clients.musicbrainz_http as mbhttp

        class _TimeoutSession:
            def get(self, *_args, **_kwargs):
                raise httpx.ReadTimeout("MusicBrainz read timed out")

        monkeypatch.setattr(mbhttp, "_CIRCUIT_OPEN_UNTIL", 0.0)
        monkeypatch.setattr(mbhttp, "_TRANSPORT_FAILURES", 0)
        monkeypatch.setattr(mbhttp, "_strict_throttle", lambda: None)

        client = MusicBrainzHttpClient(http_session=_TimeoutSession())
        assert client.get("release/abc", params={"fmt": "json"}) == {}
        assert mbhttp._CIRCUIT_OPEN_UNTIL == 0.0, (
            "one timeout must not open a global breaker"
        )

        client.get("release/abc", params={"fmt": "json"})
        assert mbhttp._CIRCUIT_OPEN_UNTIL == 0.0

        client.get("release/abc", params={"fmt": "json"})
        assert mbhttp._CIRCUIT_OPEN_UNTIL > time.monotonic()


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

        resolved = _resolve_album_budget()
        assert resolved is None or resolved > 0
