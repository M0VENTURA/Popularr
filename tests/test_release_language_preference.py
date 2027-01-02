"""English releases are preferred when versions tie.

MusicBrainz release groups often hold the same tracklist in several languages
(an English pressing, a Japanese edition, a translated edition). Tracklist
match, disc count and date still decide first; language only breaks a tie.
"""
from __future__ import annotations

from services.enrichment import musicbrainz_service as mbs


def _release(rid: str, *, language: str = "", date: str = "2001-01-01",
             status: str = "Official", track_count: int = 10,
             disc_count: int = 1, title: str = "Album") -> dict:
    return {
        "id": rid,
        "title": title,
        "date": date,
        "status": status,
        "disambiguation": "",
        "language": language,
        "track_count": track_count,
        "disc_count": disc_count,
        "formats": ["CD"],
        "cover_art_url": "",
    }


class TestLanguagePreferenceRanking:
    def test_english_before_unknown_before_other(self) -> None:
        assert mbs._language_preference({"language": "eng"}) == 0
        assert mbs._language_preference({"language": "en"}) == 0
        assert mbs._language_preference({"language": ""}) == 1
        assert mbs._language_preference({"language": "jpn"}) == 2

    def test_text_representation_language_is_read(self) -> None:
        assert (
            mbs._language_preference(
                {"text-representation": {"language": "eng"}}
            )
            == 0
        )


class TestSelectPrimaryReleasePrefersEnglish:
    def test_english_wins_a_same_date_disc_tie(self) -> None:
        releases = [
            _release("jp", language="jpn"),
            _release("en", language="eng"),
        ]
        picked = mbs._select_primary_release(releases, "Album")
        assert picked["id"] == "en"

    def test_english_does_not_outrank_a_disc_preference(self) -> None:
        releases = [
            _release("en-2cd", language="eng", disc_count=2),
            _release("jp-1cd", language="jpn", disc_count=1),
        ]
        picked = mbs._select_primary_release(releases, "Album")
        assert picked["id"] == "jp-1cd"


class TestBestReleaseScorePrefersEnglish:
    def test_english_wins_on_an_equal_tracklist(self, monkeypatch) -> None:
        monkeypatch.setattr(
            mbs,
            "_browse_group_releases",
            lambda rgid, section: [
                _release("jp", language="jpn"),
                _release("en", language="eng"),
            ],
        )
        monkeypatch.setattr(mbs, "_get_local_track_count", lambda artist, album: 10)
        monkeypatch.setattr(mbs, "_best_release_cache_get", lambda key: None)
        monkeypatch.setattr(mbs, "_best_release_cache_set", lambda key, value: None)

        result = mbs.get_musicbrainz_best_release("Artist", "Album", "rg-1")
        assert result["success"] is True
        assert result["best_release"]["id"] == "en"
