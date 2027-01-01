"""A failed MusicBrainz lookup is not "0 release versions".

Reported: the album page's "Choose from release group" often showed 0 results.
``MusicBrainzHttpClient.get()`` returns ``{}`` both for "answered with nothing"
and for a failure (503 / breaker drop / timeout / queue failure), so the picker
rendered "Found 0 release versions" during a MusicBrainz outage — and spent a
second rate-limited lookup trying to resolve the id to its group.

The route now reads the lookup outcome: a failure shows an "unavailable" notice
instead, and only an ANSWERED empty browse falls through to the release→group
resolution.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_JS = REPO_ROOT / "test_site" / "static" / "js" / "main.js"

RG_ID = "11111111-1111-4111-8111-111111111111"
RELEASE_ID = "22222222-2222-4222-8222-222222222222"


def _outcome(outcome: str, status: int | None = None) -> None:
    from api_clients import musicbrainz_http as mbh

    mbh._LAST_LOOKUP_OUTCOME.set(
        {"outcome": outcome, "status_code": status, "error": None}
    )


def _release(rid: str, title: str, tracks: int) -> dict:
    return {
        "id": rid,
        "title": title,
        "status": "Official",
        "disambiguation": "",
        "country": "NZ",
        "date": "2004-08-10",
        "media": [{"format": "CD", "track-count": tracks}],
    }


class _FailingClient:
    """Every lookup fails the way a 503 does: ``{}`` plus a failure outcome."""

    def __init__(self) -> None:
        self.browse_calls: list[str] = []
        self.release_calls: list[str] = []

    def browse_releases_for_group(self, rg_id, inc="media", limit=100):
        self.browse_calls.append(rg_id)
        _outcome("http_5xx", 503)
        return []

    def get_release(self, rid, inc=None):
        self.release_calls.append(rid)
        _outcome("http_5xx", 503)
        return {}


class _ReleaseIdClient:
    """The id passed is a concrete RELEASE: empty browse, then resolve its group."""

    def __init__(self) -> None:
        self.browse_calls: list[str] = []

    def browse_releases_for_group(self, rg_id, inc="media", limit=100):
        self.browse_calls.append(rg_id)
        if rg_id == RG_ID:
            _outcome("ok", 200)
            return [_release(RELEASE_ID, "One Day Remains (Deluxe Edition)", 17)]
        _outcome("not_found", 404)
        return []

    def get_release(self, rid, inc=None):
        _outcome("ok", 200)
        return {"id": rid, "release-group": {"id": RG_ID}}


@pytest.fixture
def failing_client(monkeypatch):
    from routes import musicbrainz_routes as mbr

    fake = _FailingClient()
    monkeypatch.setattr(mbr, "_mb_client", fake)
    return fake


@pytest.fixture
def release_id_client(monkeypatch):
    from routes import musicbrainz_routes as mbr

    fake = _ReleaseIdClient()
    monkeypatch.setattr(mbr, "_mb_client", fake)
    return fake


@pytest.mark.asyncio
class TestAProviderFailureIsNotZeroResults:
    async def test_the_flyout_says_unavailable_instead_of_zero(self, client, failing_client):
        resp = await client.get(
            f"/api/musicbrainz/release-picker?mode=select&rg_id={RG_ID}"
            "&artist=Alter+Bridge&album=One+Day+Remains"
        )
        assert resp.status_code == 200
        html = await resp.get_data(as_text=True)

        assert "temporarily unavailable" in html
        assert "Found <strong>0</strong>" not in html, (
            "a MusicBrainz outage rendered as '0 release versions'"
        )

    async def test_no_group_resolution_lookup_is_spent_after_a_failed_browse(
        self, client, failing_client
    ):
        await client.get(f"/api/musicbrainz/release-picker?mode=select&rg_id={RG_ID}")
        assert failing_client.release_calls == [], (
            "the release→group fallback must not run for a provider failure"
        )

    async def test_the_json_probe_reports_the_error(self, client, failing_client):
        resp = await client.get(
            f"/api/musicbrainz/release-picker?format=json&rg_id={RG_ID}"
        )
        assert resp.status_code == 200
        body = await resp.get_json()
        assert body["count"] == 0
        assert "unavailable" in (body.get("error") or "").lower()


class TestAnAnsweredEmptyBrowseStillResolvesTheRelease:
    async def test_a_release_id_resolves_through_its_release_group(
        self, client, release_id_client
    ):
        resp = await client.get(
            f"/api/musicbrainz/release-picker?mode=select&rg_id={RELEASE_ID}"
            "&artist=Alter+Bridge&album=One+Day+Remains"
        )
        assert resp.status_code == 200
        html = await resp.get_data(as_text=True)

        assert "One Day Remains (Deluxe Edition)" in html
        assert "Use this release" in html
        assert release_id_client.browse_calls == [RELEASE_ID, RG_ID]


@pytest.mark.asyncio
class TestTheUnavailableNoticeIsARetryContract:
    """The picker keeps checking until MusicBrainz answers.

    Reported: "Choose from release group" showed the unavailable notice as a
    dead end — the user had to close and re-open the slide-over until
    MusicBrainz came back. The notice now carries ``data-mb-retry`` plus the
    interval the slide-over re-checks on, and the slide-over renders a
    "still trying" state until the release list loads.
    """

    async def test_the_notice_tells_the_client_to_retry(self, client, failing_client):
        resp = await client.get(
            f"/api/musicbrainz/release-picker?mode=select&rg_id={RG_ID}"
        )
        html = await resp.get_data(as_text=True)
        assert "data-mb-retry='1'" in html
        assert "data-retry-after='" in html

    async def test_the_interval_defaults_to_a_few_seconds_without_a_breaker(
        self, client, failing_client, monkeypatch
    ):
        from api_clients import musicbrainz_http as mbh

        monkeypatch.setattr(mbh, "circuit_remaining_seconds", lambda: 0.0)
        resp = await client.get(f"/api/musicbrainz/release-picker?rg_id={RG_ID}")
        html = await resp.get_data(as_text=True)
        assert "data-retry-after='4'" in html

    async def test_the_interval_waits_for_the_breaker_deadline(
        self, client, failing_client, monkeypatch
    ):
        from api_clients import musicbrainz_http as mbh

        monkeypatch.setattr(mbh, "circuit_remaining_seconds", lambda: 37.0)
        resp = await client.get(f"/api/musicbrainz/release-picker?rg_id={RG_ID}")
        html = await resp.get_data(as_text=True)
        assert "data-retry-after='38'" in html, (
            "retrying inside an open breaker window would just probe the "
            "overloaded provider again"
        )

    async def test_the_json_probe_reports_the_retry_interval(self, client, failing_client):
        resp = await client.get(
            f"/api/musicbrainz/release-picker?format=json&rg_id={RG_ID}"
        )
        body = await resp.get_json()
        assert isinstance(body.get("retry_after"), int)
        assert body["retry_after"] >= 1


class TestTheSlideOverKeepsCheckingUntilTheListLoads:
    def test_the_slide_over_reads_the_retry_notice(self):
        js = MAIN_JS.read_text(encoding="utf-8")
        assert "data-mb-retry" in js
        assert "slideOverRetryDelay(html)" in js, (
            "openSlideOver must inspect the response for the retry notice"
        )

    def test_it_renders_a_still_trying_state_with_a_manual_retry(self):
        js = MAIN_JS.read_text(encoding="utf-8")
        assert "showSlideOverRetrying(contentEl" in js
        assert "js-mb-retry-now" in js
        assert "Still trying" in js

    def test_it_reschedules_until_the_list_loads_and_stops_when_closed(self):
        js = MAIN_JS.read_text(encoding="utf-8")
        assert "slideOverRetryTimer = setTimeout(" in js
        assert "classList.contains('show')" in js, (
            "a closed slide-over must stop re-checking"
        )
        assert "clearTimeout(slideOverRetryTimer)" in js
