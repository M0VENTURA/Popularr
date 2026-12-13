"""A dropped MusicBrainz request must not be recorded as a real answer.

Reported as "INCOMPLETE - N MusicBrainz request(s) dropped during a provider
outage; re-run when it recovers", followed by albums that either keep forcing a
re-run or never retry the tracks whose lookups were dropped.

Why the two are the same bug
----------------------------
``MusicBrainzHttpClient.get`` returns ``{}`` for a request the circuit breaker
dropped. Callers cannot tell that apart from "the provider answered with
nothing", so they persist the empty result:

* ``get_suggested_mbid`` records a negative cache entry and fires ``on_miss``,
  which makes ``track_stage`` stamp a durable ``recording_mbid_checked_at`` —
  the album is now "complete" for a recording that was never searched, and the
  miss survives for the negative-cache TTL.
* the cover pass stamps ``cover_last_checked`` for every assessed track, so the
  next scan SKIPS exactly the tracks whose lookups were dropped.

Both are tested here. A genuine empty answer (breaker closed → no drops) must
keep the old behaviour, so each outage case is paired with a control.
"""

from __future__ import annotations


# ---------------------------------------------------------------------------
# get_suggested_mbid: an outage is not a miss
# ---------------------------------------------------------------------------


class _EmptyHttp:
    """A search that always answers with nothing (or simulates a drop)."""

    def __init__(self, on_search=None) -> None:
        self.search_calls = 0
        self._on_search = on_search

    def search_recordings(self, query, limit=10, inc=""):
        self.search_calls += 1
        if self._on_search:
            self._on_search()
        return []


def _service(http):
    from services.enrichment.musicbrainz_service import MusicBrainzService

    svc = MusicBrainzService(http_client=http, enabled=True)
    svc._mbid_cache.clear()
    return svc


def test_a_dropped_search_is_not_cached_as_a_miss(monkeypatch) -> None:
    import services.enrichment.musicbrainz_service as mbs

    drops = {"n": 0}
    monkeypatch.setattr(mbs, "circuit_drop_count", lambda: drops["n"])
    http = _EmptyHttp(on_search=lambda: drops.__setitem__("n", drops["n"] + 1))
    svc = _service(http)
    misses: list[int] = []

    result = svc.get_suggested_mbid(
        "Outage Song", "Outage Artist", on_miss=lambda: misses.append(1)
    )
    assert result == ("", 0.0)
    assert misses == [], (
        "a dropped request fired on_miss — track_stage would stamp a durable "
        "'searched, found nothing' miss for a recording never searched"
    )

    # No negative cache entry: a later attempt searches again instead of
    # short-circuiting on the poisoned miss.
    svc.get_suggested_mbid(
        "Outage Song", "Outage Artist", on_miss=lambda: misses.append(1)
    )
    assert http.search_calls == 2
    assert misses == []


def test_a_genuine_empty_search_is_still_a_confirmed_miss(monkeypatch) -> None:
    """CONTROL: with the breaker closed, an empty answer remains a miss."""
    import services.enrichment.musicbrainz_service as mbs

    monkeypatch.setattr(mbs, "circuit_drop_count", lambda: 0)
    http = _EmptyHttp()
    svc = _service(http)
    misses: list[int] = []

    result = svc.get_suggested_mbid(
        "Real Miss", "Real Artist", on_miss=lambda: misses.append(1)
    )
    assert result == ("", 0.0)
    assert misses == [1]

    # The genuine miss IS cached: the second call does not search again.
    svc.get_suggested_mbid(
        "Real Miss", "Real Artist", on_miss=lambda: misses.append(1)
    )
    assert http.search_calls == 1
    assert misses == [1, 1]


# ---------------------------------------------------------------------------
# Cover pass: an outage must not stamp cover_last_checked
# ---------------------------------------------------------------------------


class _EmptyMB:
    """Minimal MusicBrainz stub: every technique returns nothing."""

    def browse_work_recordings(self, *a, **k):
        return []

    def lookup_by_isrc(self, *a, **k):
        return []

    def lookup_recording_metadata(self, *a, **k):
        return {}

    def get_recording_relations(self, *a, **k):
        return []

    def search_recordings(self, *a, **k):
        return []


def _run_cover_pass(monkeypatch, drops_after: int) -> list[bool]:
    """Drive the real detector and report whether cover_last_checked was stamped."""
    import api_clients.musicbrainz_http as mbhttp
    import services.enrichment.cover_detector_impl as impl

    calls = {"n": 0}

    def _drop_count() -> int:
        # First call is the pass's opening snapshot; every later call is the
        # delta read at the end.
        n = calls["n"]
        calls["n"] += 1
        return 0 if n == 0 else drops_after

    monkeypatch.setattr(mbhttp, "circuit_drop_count", _drop_count)

    det = impl.CoverDetector(db_connection=None)
    det.mb = _EmptyMB()

    stamped: list[bool] = []
    det._persist_checked = lambda *a, **k: stamped.append(True)
    det._clear_unconfirmed_verdicts = lambda *a, **k: None
    monkeypatch.setattr(
        impl,
        "apply_cover_metadata_batch",
        lambda conn, updates: [u["track_id"] for u in updates],
    )

    tracks = [
        {"id": f"t{i}", "title": f"Song {i}", "artist": "Alestorm"}
        for i in range(1, 4)
    ]
    det.detect_covers_for_album("No Grave but the Sea", "Alestorm", tracks)
    return stamped


def test_a_partial_cover_pass_does_not_stamp_checked_timestamps(monkeypatch) -> None:
    stamped = _run_cover_pass(monkeypatch, drops_after=5)
    assert stamped == [], (
        "cover_last_checked was stamped for a pass that dropped MusicBrainz "
        "requests — the next scan would skip the unchecked tracks"
    )


def test_a_complete_cover_pass_still_stamps_checked_timestamps(monkeypatch) -> None:
    """CONTROL: a pass with no drops keeps the stamp (and the skip)."""
    stamped = _run_cover_pass(monkeypatch, drops_after=0)
    assert stamped == [True]
