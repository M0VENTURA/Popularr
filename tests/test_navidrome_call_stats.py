"""Navidrome call instrumentation (item 6): the stats must be SURFACED.

The per-endpoint collector existed but ``format_api_call_stats`` had no callers,
so the data was gathered and never shown. A process-wide registry now mirrors
every client's accumulation, and the scan logs one summary at the end.
"""

from __future__ import annotations

import pytest

from api_clients import navidrome as nav


@pytest.fixture
def client():
    nav.reset_global_api_call_stats()
    yield nav.NavidromeClient(
        base_url="http://navidrome.invalid",
        username="u",
        password="p",
        use_token_auth=False,
    )
    nav.reset_global_api_call_stats()


class TestGlobalStats:
    def test_calls_accumulate_across_clients(self, client):
        client._record_api_call("GET", "getAlbum", 1.5, True)
        client._record_api_call("POST", "setRating", 0.2, False)

        stats = nav.get_global_api_call_stats()
        assert stats["GET getAlbum"]["calls"] == 1
        assert stats["GET getAlbum"]["ok"] == 1
        assert stats["POST setRating"]["failed"] == 1

    def test_the_summary_names_the_busiest_endpoint(self, client):
        client._record_api_call("GET", "getAlbum", 3.0, True)
        client._record_api_call("GET", "getAlbum", 1.0, True)
        client._record_api_call("POST", "setRating", 0.1, True)

        summary = nav.format_global_api_call_stats()
        assert "GET getAlbum 2x" in summary
        assert summary.startswith("3 call(s)")
        # The busiest endpoint is listed first.
        assert summary.index("getAlbum") < summary.index("setRating")

    def test_the_instance_and_global_summaries_agree(self, client):
        client._record_api_call("GET", "getAlbum", 1.0, True)
        assert client.format_api_call_stats() == nav.format_global_api_call_stats()

    def test_reset_clears_the_registry(self, client):
        client._record_api_call("GET", "getAlbum", 1.0, True)
        nav.reset_global_api_call_stats()
        assert nav.get_global_api_call_stats() == {}
        assert nav.format_global_api_call_stats() == ""

    def test_max_and_average_are_reported(self, client):
        client._record_api_call("GET", "getAlbum", 2.0, True)
        client._record_api_call("GET", "getAlbum", 4.0, True)
        row = nav.get_global_api_call_stats()["GET getAlbum"]
        assert row["max_s"] == 4.0
        summary = nav.format_global_api_call_stats()
        assert "avg 3.000s" in summary and "max 4.0s" in summary
