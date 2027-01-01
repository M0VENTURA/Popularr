"""A page-load MusicBrainz lookup must not park the scan's queue rows.

REPORTED (musicbrainz log)::

    lookup waiting in queue id='3041d7c3…' endpoint='work/4d86ffeb…' priority=3
           elapsed_s=60.2 status='pending' running=False breaker_remaining_s=0.0
    lookup waiting in queue id='00fff57f…' endpoint='recording' priority=3
           elapsed_s=30.2 status='pending' running=False

The queue was IDLE (nothing running, breaker closed) yet priority-3 scan /
cover-detection rows were not claimed. ``process_next_request`` refuses to
claim any priority>1 row while ``foreground_scope_active()`` is true, and every
browser request that touches MusicBrainz publishes that lease. The album page
runs ``album_duration_checks`` (two MusicBrainz lookups) on EVERY page load, so
simply browsing albums paused the scan for as long as the pages kept loading.

``without_foreground_lease()`` keeps the lookups at WebUI turn priority but
does not publish the global lease.
"""

from __future__ import annotations

import pytest


class TestTheSuppressionScope:
    def test_it_is_off_by_default(self):
        from services.foreground_priority import foreground_lease_suppressed

        assert foreground_lease_suppressed() is False

    def test_it_is_on_inside_and_restored_after(self):
        from services.foreground_priority import (
            foreground_lease_suppressed,
            without_foreground_lease,
        )

        with without_foreground_lease():
            assert foreground_lease_suppressed() is True
        assert foreground_lease_suppressed() is False


class TestTheClientSkipsTheLeaseWhenSuppressed:
    def _spy_register(self, monkeypatch):
        from api_clients import musicbrainz_http as mbh

        registered: list[str] = []
        monkeypatch.setattr(
            mbh,
            "_register_foreground_scope",
            lambda token, **_kw: registered.append(token) or True,
        )
        return registered

    def test_publish_foreground_request_lease_is_skipped(self, monkeypatch):
        from api_clients import musicbrainz_http as mbh
        from services.foreground_priority import (
            begin_foreground_request_scope,
            end_foreground_request_scope,
            without_foreground_lease,
        )

        registered = self._spy_register(monkeypatch)
        token = begin_foreground_request_scope()
        try:
            with without_foreground_lease():
                mbh._publish_foreground_request_lease()
            assert registered == [], (
                "a suppressed page-load lookup must not publish the scan-pausing "
                "foreground lease"
            )

            # CONTROL: a normal browser lookup still publishes it.
            mbh._publish_foreground_request_lease()
            assert registered == [token]
        finally:
            end_foreground_request_scope(token)

    def test_priority_turn_does_not_register_the_lease_when_suppressed(self, monkeypatch):
        from api_clients import musicbrainz_http as mbh
        from services.foreground_priority import (
            begin_foreground_request_scope,
            end_foreground_request_scope,
            without_foreground_lease,
        )

        registered = self._spy_register(monkeypatch)
        monkeypatch.setattr(mbh, "_acquire_shared_turn", lambda _priority: None)
        monkeypatch.setattr(mbh, "_release_shared_turn", lambda _token: None)

        token = begin_foreground_request_scope()
        try:
            with without_foreground_lease():
                with mbh._priority_turn(foreground=True, priority=1):
                    pass
            assert registered == []

            with mbh._priority_turn(foreground=True, priority=1):
                pass
            assert registered == [token]
        finally:
            end_foreground_request_scope(token)


@pytest.mark.asyncio
class TestTheAlbumDurationCheckRouteIsSuppressed:
    async def test_the_route_runs_its_lookup_without_the_foreground_lease(
        self, client, monkeypatch
    ):
        from services import foreground_priority as fp
        from services.metadata import metadata_proposal_service as mps

        seen: dict[str, object] = {}

        def _fake(artist, album, release_mbid=""):
            seen["suppressed"] = fp.foreground_lease_suppressed()
            return {
                "success": True,
                "artist": artist,
                "album": album,
                "duration_checks": [],
                "counts": {"duration_mismatches": 0},
            }

        monkeypatch.setattr(mps, "album_duration_checks", _fake)

        resp = await client.get("/api/album/duration-checks?artist=Abba&album=ABBA%20Gold")
        assert resp.status_code == 200
        assert seen.get("suppressed") is True, (
            "the album page's duration check must not publish the foreground "
            "lease that pauses the scan's background MusicBrainz rows"
        )
