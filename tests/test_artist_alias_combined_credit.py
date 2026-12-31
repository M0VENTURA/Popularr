"""Combined artist credits must not cost MusicBrainz artist searches.

Reported
--------
The MusicBrainz log was dominated by ``artist_alias_service._lookup_mb_alias_group``
queries for feat credits ("Halocene feat. Lauren Babic", "Jared Dines feat. ...")
and peer-combined credits ("Halocene & Gabe Kubanda"): two rate-limited searches
each (``artist:`` + ``alias:``) for a joined string that never resolves as an
artist name, with ~half of them answering 503 and filling the single MB queue.

Fix
---
``get_artist_match_names`` remaps the names it asks MusicBrainz about:
a guest credit asks about its PRIMARY artist; a peer-combined credit is skipped
(its raw name still matches — only the pointless search is dropped).
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clear_mb_cache():
    from services.metadata import artist_alias_service as svc

    svc.clear_musicbrainz_alias_cache()
    yield
    svc.clear_musicbrainz_alias_cache()


class TestTheLookupName:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("The Specials feat. Rico", "The Specials"),
            ("Jared Dines feat. Cole Rolland & Lee McKinney", "Jared Dines"),
            ("Our Last Night feat. Halocene", "Our Last Night"),
            ("Amorphis", "Amorphis"),
            ("Sinch", "Sinch"),
        ],
    )
    def test_guest_credits_resolve_their_primary(self, raw, expected):
        from services.metadata.artist_alias_service import _musicbrainz_lookup_name

        assert _musicbrainz_lookup_name(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "Halocene & Gabe Kubanda",
            "Simon & Garfunkel",
            "Hall & Oates",
            "Earth, Wind & Fire",
            "Electric Callboy, Sasha",
        ],
    )
    def test_peer_combined_credits_are_skipped(self, raw):
        from services.metadata.artist_alias_service import _musicbrainz_lookup_name

        assert _musicbrainz_lookup_name(raw) == ""

    def test_an_empty_name_is_skipped(self):
        from services.metadata.artist_alias_service import _musicbrainz_lookup_name

        assert _musicbrainz_lookup_name("") == ""


class TestGetArtistMatchNamesDoesNotSearchCombinedCredits:
    def test_it_does_not_query_musicbrainz_for_a_combined_credit(self, monkeypatch):
        from services.metadata import artist_alias_service as svc

        calls: list[list[str]] = []

        def _fake_lookup(names, **_kwargs):
            calls.append(list(names))
            return [], False

        monkeypatch.setattr(svc, "_lookup_mb_alias_group", _fake_lookup)

        names = svc.get_artist_match_names(
            "Halocene & Gabe Kubanda",
            include_musicbrainz=True,
            allow_network=True,
            search_musicbrainz=True,
        )

        assert "Halocene & Gabe Kubanda" in names
        assert calls == [], "a peer-combined credit must not hit MusicBrainz"

    def test_a_guest_credit_searches_its_primary_artist(self, monkeypatch):
        from services.metadata import artist_alias_service as svc

        calls: list[list[str]] = []

        def _fake_lookup(names, **_kwargs):
            calls.append(list(names))
            return ["The Specials", "The Specials (UK)"], True

        monkeypatch.setattr(svc, "_lookup_mb_alias_group", _fake_lookup)

        names = svc.get_artist_match_names(
            "The Specials feat. Rico",
            include_musicbrainz=True,
            allow_network=True,
            search_musicbrainz=True,
        )

        assert calls == [["The Specials"]]
        assert "The Specials" in names
        assert "The Specials feat. Rico" in names
