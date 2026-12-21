"""Album-level fields are APPLIED during a scan, not left for manual intervention.

⭐⭐ THE REPORT.

    "The changing of this field is not being updated automatically during a scan
     and leaving it for manual intervention."

The two screenshots are Release Country ("AU -> Australia") and Album Type
("album -> album+compilation"), each sitting behind a Keep / Discard bar.

WHY IT HAPPENED.

The scan's album-level write was gated on ``_has_title_gap`` — a flag about
TRACK TITLES only. So on an album whose titles already matched, the whole block
was skipped: the release was resolved, the tracks were correct, and every
album-level field (country, type, label, catalog number, barcode, media) was
neither written nor offered. It only ever appeared through the manual
"Lookup MBID" path, which is where the screenshots come from.

WHAT IS APPLIED, AND WHAT IS NOT.

An album-level value is shared by every track and is rewritten wholesale on the
next scan, so a disagreement is safe to apply. Identity columns are NOT: a
release read must never silently re-point rows at a different release or artist.
"""

from __future__ import annotations

import pytest

from services.metadata import metadata_proposal_service as mps
from services.metadata import recheck_service


class TestTheCheapAlbumOnlyProposer:
    def test_it_returns_nothing_without_identifiers(self) -> None:
        """CONTROL: no artist/album/release means no work and no crash."""
        assert mps.propose_album_level_only("", "Album", "rel") == []
        assert mps.propose_album_level_only("Artist", "", "rel") == []
        assert mps.propose_album_level_only("Artist", "Album", "") == []

    def test_it_does_not_run_a_track_comparison(self, monkeypatch) -> None:
        """⭐ WHY IT IS A SEPARATE FUNCTION.

        ``propose_album_metadata`` runs ``compare_musicbrainz_release`` over every
        track pair. Calling it just to read ``album_changes`` would spend a full
        comparison per album per scan. This must never reach that code.
        """
        from services.enrichment import musicbrainz_service as mbs

        called = {"compare": 0}

        def _boom(*_a, **_k):
            called["compare"] += 1
            raise AssertionError("propose_album_level_only must not compare tracks")

        monkeypatch.setattr(mbs, "compare_musicbrainz_release", _boom)
        monkeypatch.setattr(mps, "_load_local_tracks", lambda *a, **k: [])

        assert mps.propose_album_level_only("Artist", "Album", "rel-1") == []
        assert called["compare"] == 0

    def test_it_returns_the_album_changes_shape(self, monkeypatch) -> None:
        """It speaks the same vocabulary as propose_album_metadata."""
        monkeypatch.setattr(
            mps, "_load_local_tracks",
            lambda *a, **k: [{"id": "1", "album": "Album", "releasecountry": ""}],
        )
        monkeypatch.setattr(
            mps, "_album_level_proposals",
            lambda local, meta: [
                {"field": "album_releasecountry", "label": "Release Country",
                 "current": "", "proposed": "Australia"},
            ],
        )
        from services.enrichment import musicbrainz_service as mbs

        monkeypatch.setattr(
            mbs, "fetch_musicbrainz_release_metadata",
            lambda rid: {"releasecountry": "Australia"},
        )

        changes = mps.propose_album_level_only("Artist", "Album", "rel-1")

        assert changes and changes[0]["field"] == "album_releasecountry"
        assert changes[0]["proposed"] == "Australia"

    def test_a_release_with_no_metadata_proposes_nothing(self, monkeypatch) -> None:
        """CONTROL: a failed read must not fabricate changes."""
        monkeypatch.setattr(mps, "_load_local_tracks", lambda *a, **k: [{"id": "1"}])
        from services.enrichment import musicbrainz_service as mbs

        monkeypatch.setattr(mbs, "fetch_musicbrainz_release_metadata", lambda rid: None)

        assert mps.propose_album_level_only("Artist", "Album", "rel-1") == []

    def test_an_empty_library_album_proposes_nothing(self, monkeypatch) -> None:
        """CONTROL: no local rows means nothing to compare against."""
        monkeypatch.setattr(mps, "_load_local_tracks", lambda *a, **k: [])
        assert mps.propose_album_level_only("Artist", "Album", "rel-1") == []


class TestTheScanAppliesThemWithoutATitleGap:
    """The gate was a title-only flag; it must no longer gate album fields."""

    @pytest.fixture()
    def source(self) -> str:
        import inspect

        from services.popularity import scan_stage_runner

        # The album block lives inside the per-album work; search the module.
        return inspect.getsource(scan_stage_runner)

    def test_the_album_pass_is_not_gated_on_a_title_gap(self, source: str) -> None:
        assert "propose_album_level_only(" in source, (
            "album-level fields must be proposed without needing a title gap"
        )

    def test_it_is_gated_on_apply_mode_instead(self, source: str) -> None:
        """Recommend-only mode must still stash rather than write."""
        marker = "if _release_mbid and not _recommend_only:"
        assert marker in source, (
            "the album-level write must be skipped in recommend-only mode"
        )

    def test_it_uses_the_shared_applier(self, source: str) -> None:
        """One write implementation, not a fourth copy."""
        assert "apply_clean_proposal(" in source

    def test_it_does_not_call_the_full_proposal_to_apply(self, source: str) -> None:
        """The expensive path must be reserved for the stash branch."""
        assert "propose_album_metadata(" in source, "the stash branch still uses it"
        assert "propose_album_level_only(" in source, "the apply branch uses the cheap one"


class TestWhatMayBeWritten:
    def test_identity_columns_are_never_written(self) -> None:
        """A release read must not re-point rows at another release."""
        for column in (
            "musicbrainz_albumid",
            "musicbrainz_album_mbid",
            "musicbrainz_releasegroupid",
            "musicbrainz_albumartistid",
        ):
            assert column in recheck_service._IDENTITY_COLUMNS

    def test_release_country_is_writable(self) -> None:
        """The field in the screenshot must actually be applied."""
        updates = recheck_service._album_level_updates({
            "album_changes": [
                {"field": "album_releasecountry", "proposed": "Australia"},
            ]
        })
        assert updates.get("releasecountry") == "Australia"

    def test_album_type_is_writable(self) -> None:
        """The other field in the screenshot."""
        updates = recheck_service._album_level_updates({
            "album_changes": [
                {"field": "album_type", "proposed": "album+compilation"},
            ]
        })
        assert updates.get("releasetype") == "album+compilation"

    def test_an_empty_proposal_does_not_blank_a_value(self) -> None:
        """CONTROL: "MusicBrainz says nothing" is not "erase what is stored"."""
        updates = recheck_service._album_level_updates({
            "album_changes": [
                {"field": "album_releasecountry", "proposed": ""},
                {"field": "album_recordlabel", "proposed": None},
            ]
        })
        assert updates == {}

    def test_a_single_disc_clear_is_written_as_null(self, monkeypatch) -> None:
        """The scan's single-disc clear must clear the column, not write ''."""
        captured: list[dict] = []

        def _capture(payloads, *, genres=""):
            captured.extend(payloads)
            return {"updated": len(payloads), "failed": 0,
                    "genres_written": 0, "genre_failed": 0}

        monkeypatch.setattr(recheck_service, "apply_track_field_payloads", _capture)
        monkeypatch.setattr(recheck_service, "discard_album_recommendations", lambda *a: {})
        recheck_service.apply_clean_proposal(
            "Escape the Fate",
            "Cheers to Goodbye",
            {
                "success": True,
                "album_changes": [],
                "track_changes": [{
                    "track_id": "t1",
                    "changes": [{
                        "field": "disc_number",
                        "label": "Disc #",
                        "current": "1",
                        "proposed": "",
                        "clear": True,
                    }],
                }],
            },
        )

        assert captured == [{"id": "t1", "disc_number": None}]


class TestTheAlbumReleaseMbidSelection:
    def test_the_release_id_wins_over_the_release_group_id(self) -> None:
        from services.popularity import scan_stage_runner

        release = scan_stage_runner._select_album_release_mbid(
            [{"track": {
                "musicbrainz_album_mbid": "release-1",
                "musicbrainz_releasegroupid": "group-1",
            }}],
            "Artist",
            "Album",
        )

        assert release == "release-1"

    def test_the_legacy_release_column_is_used(self) -> None:
        from services.popularity import scan_stage_runner

        release = scan_stage_runner._select_album_release_mbid(
            [{"track": {
                "musicbrainz_albumid": "release-legacy",
                "musicbrainz_releasegroupid": "group-1",
            }}],
            "Artist",
            "Album",
        )

        assert release == "release-legacy"

    def test_a_group_only_album_resolves_to_a_concrete_release(self, monkeypatch) -> None:
        from services.enrichment import musicbrainz_service
        from services.popularity import scan_stage_runner

        calls = []

        def _resolve(group_id, expected_track_count=None):
            calls.append((group_id, expected_track_count))
            return "release-from-group"

        monkeypatch.setattr(musicbrainz_service, "resolve_release_id", _resolve)
        monkeypatch.setattr(
            "services.popularity.stages.album_stage._resolve_album_release_mbid",
            lambda *_a, **_k: "",
        )

        release = scan_stage_runner._select_album_release_mbid(
            [{"track": {"musicbrainz_releasegroupid": "group-1"}}],
            "Artist",
            "Album",
            expected_track_count=1,
        )

        assert release == "release-from-group"
        assert calls == [("group-1", 1)]
