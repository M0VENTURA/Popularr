"""EP markers belong in the release type, not in the album name.

Reported: albums named like ``Fallen Archangel (EP)`` kept the marker in the
header and were not classified as an EP; MusicBrainz lookup also searched the
raw marker text.
"""

from __future__ import annotations

import pytest

from helpers.normalization_service import (
    strip_album_edition_marker,
    strip_ep_marker,
    strip_search_keywords,
)
from services.metadata import recheck_service


class TestStripEpMarker:
    @pytest.mark.parametrize(
        "raw",
        [
            "Fallen Archangel (EP)",
            "Fallen Archangel [EP]",
            "Fallen Archangel - EP",
            "Fallen Archangel – EP",
            "Fallen Archangel — EP",
            "Fallen Archangel: EP",
            "Fallen Archangel EP",
            "Fallen Archangel E.P.",
            "Fallen Archangel (Extended Play)",
        ],
    )
    def test_marker_is_removed(self, raw: str) -> None:
        assert strip_ep_marker(raw) == "Fallen Archangel"

    def test_idempotent_and_preserves_non_markers(self) -> None:
        assert strip_ep_marker("Fallen Archangel (EP)") == "Fallen Archangel"
        assert strip_ep_marker("Fallen Archangel") == "Fallen Archangel"
        assert strip_ep_marker("Deep") == "Deep"
        assert strip_ep_marker("The EP") == "The"
        assert strip_ep_marker("EP") == "EP"
        assert strip_ep_marker("") == ""

    def test_edition_and_search_strippers_remove_it(self) -> None:
        assert strip_album_edition_marker("Fallen Archangel (EP)") == "Fallen Archangel"
        assert strip_album_edition_marker("Fallen Archangel - EP") == "Fallen Archangel"
        assert strip_album_edition_marker("Fallen Archangel [EP] (2024)") == (
            "Fallen Archangel (2024)"
        )
        assert strip_search_keywords("Fallen Archangel (EP)") == "Fallen Archangel"
        assert strip_search_keywords("Fallen Archangel - EP") == "Fallen Archangel"


class TestAlbumNameCleanup:
    @pytest.mark.parametrize("source", ["dedupe", "album", "release_group"])
    def test_ep_text_is_removed_from_the_header_name(self, source: str, monkeypatch) -> None:
        from services.metadata import album_name_update_service as svc

        if source == "release_group":
            monkeypatch.setattr(svc, "_release_title_for_album", lambda *a, **k: None)
        new_name, reason = svc.resolve_album_name(
            artist="Ever After",
            album="Fallen Archangel (EP)",
            config={"album_name_source": source, "album_name_update_target": "db"},
        )

        assert new_name == "Fallen Archangel"
        assert reason


class TestEpClassification:
    @pytest.mark.parametrize(
        "album",
        [
            "Fallen Archangel (EP)",
            "Fallen Archangel [EP]",
            "Fallen Archangel - EP",
            "Fallen Archangel EP",
        ],
    )
    def test_title_marker_classifies_as_ep_even_over_stored_album(self, album: str) -> None:
        from services.popularity.stages import album_stage

        assert album_stage._title_detected_album_type("Ever After", album, "Ever After") == "ep"
        assert album_stage._detect_album_type("Ever After", album, "Ever After", None) == "ep"
        assert album_stage._detect_album_type("Ever After", album, "Ever After", "album") == "ep"
        assert album_stage._detect_album_type("Ever After", album, "Ever After", "single") == "ep"

    def test_plain_title_stays_album(self) -> None:
        from services.popularity.stages import album_stage

        assert album_stage._detect_album_type(
            "Ever After", "Fallen Archangel", "Ever After", "album"
        ) == "album"

    def test_explicit_ep_marker_is_not_downgraded_by_plain_mb_album(self, monkeypatch) -> None:
        from services.metadata import album_lookup_skip_service
        from services.popularity.stages import album_stage

        monkeypatch.setattr(
            album_stage,
            "_lookup_musicbrainz_album_type",
            lambda *a, **k: ("album", "rg-1"),
        )
        monkeypatch.setattr(album_lookup_skip_service, "album_lookup_skip", lambda *a, **k: False)

        detected, _mb, rg, _raw = album_stage._resolve_album_type(
            "Ever After",
            "Fallen Archangel (EP)",
            "Ever After",
            "album",
            [{"id": "t1", "title": "Song"}],
        )

        assert detected == "ep"
        assert rg == "rg-1"


class TestEpTypePersistence:
    def test_marker_upgrades_stored_plain_album_to_ep(self, monkeypatch) -> None:
        from services.popularity.stages import album_stage

        class _Result:
            rowcount = 1

            def first(self):
                return None

        calls: list = []

        class _Session:
            def __init__(self, calls):
                self.calls = calls

            def execute(self, statement, params=None):
                self.calls.append((str(statement), dict(params or {})))
                return _Result()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(album_stage, "db_session", lambda *a, **k: _Session(calls))
        tracks = [{
            "id": "t1",
            "title": "Song",
            "musicbrainz_albumtype": "album",
            "spotify_album_type": "album",
            "releasetype": "album",
        }]

        album_stage._persist_album_type_to_tracks(
            "Ever After",
            "Fallen Archangel (EP)",
            tracks,
            "ep",
            None,
            replace_ep_marker=True,
        )

        updates = [
            (sql, params) for sql, params in calls
            if "UPDATE tracks" in sql and "musicbrainz_albumtype" in sql
        ]
        assert updates, "the stale album type was not upgraded to EP"
        assert updates[0][1]["replace_ep_marker"] is True
        assert tracks[0]["musicbrainz_albumtype"] == "ep"
        assert tracks[0]["spotify_album_type"] == "ep"
        assert tracks[0]["releasetype"] == "ep"

    def test_album_type_proposal_updates_all_three_columns(self) -> None:
        updates = recheck_service._album_level_updates({
            "album_changes": [
                {"field": "album_type", "proposed": "ep"},
            ]
        })

        assert updates["releasetype"] == "ep"
        assert updates["musicbrainz_albumtype"] == "ep"
        assert updates["spotify_album_type"] == "ep"
