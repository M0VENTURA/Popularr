"""A confirmed "MusicBrainz has no release group" must stop being re-asked.

⭐⭐ THE COST.

``search_releasegroup_matches`` is the most expensive MusicBrainz call the scan
makes: a Lucene release-group query, and when the exact form returns nothing it
pays for a SECOND, looser query too — so a miss costs TWO requests from the
shared 1-req/s budget that four workers and the queue worker divide between them.

For a custom album (a bootleg, a local tape rip, a self-made compilation) neither
query will ever match, so every scan re-spent both requests to re-learn the same
fact.

⚠️⚠️ ONLY A *CONFIRMED* MISS MAY BE CACHED — NEVER A FAILURE.

This is the whole correctness of the change, and it is why the cache is not
populated inside ``search_releasegroup_matches``' own error handling. Both
outcomes produce ``[]``:

    "MusicBrainz answered, and has no release group for this"
        -> a fact that stays true; cache it.

    "the request timed out / the breaker was open / we got a 503"
        -> a TRANSIENT condition; caching it would blind the scan to an album
           MusicBrainz knows perfectly well, for the whole TTL, over one bad
           minute.

So the call site tracks whether a query actually ANSWERED, and only a search
that did may write to the cache.
"""

from __future__ import annotations

import pytest

from services.enrichment import musicbrainz_service as mbs

ARTIST = "Bootleg Band"
ALBUM = "Custom Album"


def _install(svc, fn):
    """Swap the HTTP layer for one whose search_release_groups is *fn*."""
    svc.http = type("H", (), {"search_release_groups": staticmethod(fn)})()


@pytest.fixture()
def svc():
    mbs.clear_release_caches()
    service = mbs.get_shared_mb_service()
    original = service.http
    yield service
    service.http = original
    mbs.clear_release_caches()


@pytest.fixture()
def counts():
    return {"queries": 0}


@pytest.fixture(autouse=True)
def _clean():
    mbs.clear_release_caches()
    yield
    mbs.clear_release_caches()


class TestAConfirmedMissIsRemembered:
    def test_the_second_search_makes_no_request(self, svc, counts) -> None:
        """⭐ THE FIX: the second pass costs nothing."""
        def empty(_q, limit=10, **_k):
            counts["queries"] += 1
            return []

        _install(svc, empty)

        svc.search_releasegroup_matches(ARTIST, ALBUM)
        first = counts["queries"]
        svc.search_releasegroup_matches(ARTIST, ALBUM)

        assert first == 2, "a miss costs the exact query AND the fallback"
        assert counts["queries"] == first, (
            "the second search must not touch the network at all"
        )

    def test_it_still_returns_an_empty_list(self, svc) -> None:
        """CONTROL — the caller's contract does not change."""
        _install(svc, lambda _q, limit=10, **_k: [])
        assert svc.search_releasegroup_matches(ARTIST, ALBUM) == []
        assert svc.search_releasegroup_matches(ARTIST, ALBUM) == []

    def test_a_different_album_is_still_searched(self, svc, counts) -> None:
        """CONTROL — the key includes the album."""
        def empty(_q, limit=10, **_k):
            counts["queries"] += 1
            return []

        _install(svc, empty)
        svc.search_releasegroup_matches(ARTIST, ALBUM)
        counts["queries"] = 0
        svc.search_releasegroup_matches(ARTIST, "A Different Album")

        assert counts["queries"] > 0

    def test_the_key_is_case_insensitive(self, svc, counts) -> None:
        """A re-tagged album must not defeat the cache over capitalisation."""
        def empty(_q, limit=10, **_k):
            counts["queries"] += 1
            return []

        _install(svc, empty)
        svc.search_releasegroup_matches(ARTIST, ALBUM)
        counts["queries"] = 0
        svc.search_releasegroup_matches(ARTIST.upper(), ALBUM.upper())

        assert counts["queries"] == 0


class TestAFailureIsNeverRemembered:
    def test_a_raising_search_is_not_cached(self, svc) -> None:
        """⭐⭐ THE MOST IMPORTANT TEST IN THIS FILE.

        A timeout, an open circuit breaker or a 503 all surface as an exception
        and then ``[]``. Caching that would blind the scan for the whole TTL.
        """
        def boom(_q, limit=10, **_k):
            raise RuntimeError("ReadTimeout")

        _install(svc, boom)
        result = svc.search_releasegroup_matches(ARTIST, ALBUM)

        assert result == []
        assert not mbs._release_group_miss_is_cached(ARTIST, ALBUM), (
            "a transport failure must never be remembered as 'no such album'"
        )

    def test_a_failure_does_not_suppress_the_next_attempt(self, svc, counts) -> None:
        """CONTROL: after a failure, the next call must still try."""
        def boom(_q, limit=10, **_k):
            counts["queries"] += 1
            raise RuntimeError("ReadTimeout")

        _install(svc, boom)
        svc.search_releasegroup_matches(ARTIST, ALBUM)
        counts["queries"] = 0
        svc.search_releasegroup_matches(ARTIST, ALBUM)

        assert counts["queries"] > 0, "a failed search must be retried next time"

    def test_a_dropped_503_is_not_cached(self, svc, monkeypatch) -> None:
        """A 5xx is swallowed to ``[]`` by the HTTP client — not a confirmed miss."""
        drops = {"n": 0}

        def dropped(_q, limit=10, **_k):
            drops["n"] += 1
            return []

        monkeypatch.setattr(mbs, "circuit_drop_count", lambda: drops["n"])
        _install(svc, dropped)
        result = svc.search_releasegroup_matches(ARTIST, ALBUM)

        assert result == []
        assert not mbs._release_group_miss_is_cached(ARTIST, ALBUM), (
            "a request dropped by the circuit breaker must never be remembered "
            "as 'no such album'"
        )


class TestInteractiveCallersBypassIt:
    """⚠️ A user watching a spinner must not get a six-hour-old "no"."""

    def test_force_refresh_ignores_a_remembered_miss(self, svc, counts) -> None:
        def empty(_q, limit=10, **_k):
            counts["queries"] += 1
            return []

        _install(svc, empty)
        svc.search_releasegroup_matches(ARTIST, ALBUM)   # remembers the miss

        counts["queries"] = 0
        svc.search_releasegroup_matches(ARTIST, ALBUM, force_refresh=True)

        assert counts["queries"] > 0, (
            "an interactive lookup must actually search — the user may be "
            "retrying because the album was just added to MusicBrainz"
        )

    def test_the_download_matcher_asks_for_a_refresh(self) -> None:
        import inspect

        from services.downloads import download_matching_service as dms

        source = inspect.getsource(dms)
        assert "force_refresh=True" in source

    def test_the_album_page_guard_asks_for_a_refresh(self) -> None:
        import inspect

        from services.metadata import album_mbid_guard as guard

        source = inspect.getsource(guard.text_search_candidates)
        assert "force_refresh=True" in source

    def test_the_rename_service_asks_for_a_refresh(self) -> None:
        import inspect

        from services.metadata import album_name_update_service as anus

        source = inspect.getsource(anus)
        assert "force_refresh=True" in source


class TestAHitClearsAMiss:
    def test_a_later_match_forgets_the_negative(self, svc) -> None:
        """A stale negative must never shadow a real answer."""
        _install(svc, lambda _q, limit=10, **_k: [])
        svc.search_releasegroup_matches(ARTIST, ALBUM)
        assert mbs._release_group_miss_is_cached(ARTIST, ALBUM)

        mbs._release_group_miss_forget(ARTIST, ALBUM)
        _install(svc, lambda _q, limit=10, **_k: [
            {
                "id": "rg-1", "title": ALBUM, "primary-type": "Album",
                "artist-credit": [{"name": ARTIST}], "secondary-types": [],
            }
        ])
        matches = svc.search_releasegroup_matches(ARTIST, ALBUM)

        assert matches, "the album is genuinely on MusicBrainz"
        assert not mbs._release_group_miss_is_cached(ARTIST, ALBUM)


class TestTheCacheIsBounded:
    def test_it_has_a_ttl(self) -> None:
        """A custom album later added to MusicBrainz is picked up eventually."""
        assert 0 < mbs._RELEASE_GROUP_MISS_TTL_SECONDS <= 7 * 24 * 3600

    def test_it_has_a_size_cap(self) -> None:
        """⚠️ A big library has many unmatched albums; this must not grow."""
        assert 0 < mbs._RELEASE_GROUP_MISS_CACHE_MAX <= 100_000

    def test_an_expired_entry_is_re_searched(self, svc, counts, monkeypatch) -> None:
        """CONTROL: the TTL must actually expire."""
        monkeypatch.setattr(mbs, "_RELEASE_GROUP_MISS_TTL_SECONDS", 0.0)

        def empty(_q, limit=10, **_k):
            counts["queries"] += 1
            return []

        _install(svc, empty)
        svc.search_releasegroup_matches(ARTIST, ALBUM)
        counts["queries"] = 0
        svc.search_releasegroup_matches(ARTIST, ALBUM)

        assert counts["queries"] > 0, "an expired miss must be searched again"

    def test_clear_release_caches_drops_the_misses(self, svc) -> None:
        """CONTROL — the public escape hatch must clear both caches."""
        _install(svc, lambda _q, limit=10, **_k: [])
        svc.search_releasegroup_matches(ARTIST, ALBUM)
        mbs.clear_release_caches()

        assert not mbs._release_group_miss_is_cached(ARTIST, ALBUM)

    def test_the_cap_evicts_the_oldest(self, svc, monkeypatch) -> None:
        monkeypatch.setattr(mbs, "_RELEASE_GROUP_MISS_CACHE_MAX", 3)
        _install(svc, lambda _q, limit=10, **_k: [])

        for index in range(5):
            svc.search_releasegroup_matches(ARTIST, f"Album {index}")

        # Only the most recent three survive.
        assert mbs._release_group_miss_is_cached(ARTIST, "Album 4")
        assert not mbs._release_group_miss_is_cached(ARTIST, "Album 0")
