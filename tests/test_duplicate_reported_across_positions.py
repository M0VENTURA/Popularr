"""A second download must be reported even when it was renumbered.

⭐⭐ THE DEFECT.

``find_duplicate_tracks`` grouped on ``(title, track_artist, track_number,
disc_number)``, so two copies of one song were only reported when they ALSO
carried the same track number and the same disc number. That is not how a second
download arrives:

    same title, same number            -> reported
    same title, one renumbered         -> NOT reported
    same title, one missing the number -> NOT reported
    same title, one numbered disc 1    -> NOT reported

A Soulseek re-download is normally renumbered, and the disc case is exactly the
single-disc defect this collection also reports: one ripper writes ``disc 1``,
the other writes nothing, and the pair stops looking like a duplicate. That is
the reported "not showing the recommended one to remove or add when there is a
duplicate track".

The position is precisely what DIFFERS when something was downloaded twice, so
keying on it hid the case the check exists to find. Title + artist is the
identity; ``file_version_variant_key`` still keeps a real instrumental apart from
its vocal, which is why a title alone was not trusted before.
"""

from __future__ import annotations

import pytest

from services.metadata.album_missing_service import find_duplicate_tracks


def _group(tracks: list[dict], monkeypatch) -> dict:
    """Run the real grouping over *tracks*, with the DB reads faked out.

    ``find_duplicate_tracks`` reads the album's rows and the release's expected
    durations from the database. Both are replaced so the test exercises the
    GROUPING rule rather than the query.
    """
    import services.metadata.album_missing_service as mod

    class _Rows:
        def mappings(self):
            return self

        def all(self):
            return tracks

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *args, **kwargs):
            return _Rows()

    monkeypatch.setattr(mod, "db_session", lambda: _Session())
    monkeypatch.setattr(mod, "_album_scope_matches", lambda *a, **k: True)
    return mod.find_duplicate_tracks("D&W", "Touched by the Crimson King")


def _row(**overrides) -> dict:
    base = {
        "id": "a",
        "album": "Touched by the Crimson King",
        "title": "Wicked Witch",
        "track_number": "9",
        "disc_number": "",
        "file_path": "/music/D&W/09 - Wicked Witch.mp3",
        "track_artist": "D&W",
        "duration": 212,
        "stars": 5,
        "recording_mbid": "",
        "isrc": "",
        "musicbrainz_albumid": "",
        "year": "2005",
        "composer": "",
        "writer": "[]",
        "genres": "",
        "recordlabel": "",
        "last_scanned": "",
    }
    base.update(overrides)
    return base


class TestASecondDownloadIsReported:
    @pytest.mark.parametrize(
        "second_overrides",
        [
            pytest.param({}, id="identical-position"),
            pytest.param({"track_number": "10"}, id="renumbered"),
            pytest.param({"track_number": ""}, id="unnumbered"),
            pytest.param({"disc_number": "1", "id": "b"}, id="disc-1-on-one-copy"),
            pytest.param({"track_number": "3", "disc_number": "2"}, id="moved-to-disc-2"),
        ],
    )
    def test_two_copies_group_whatever_their_positions(
        self, second_overrides, monkeypatch
    ) -> None:
        rows = [
            _row(id="a"),
            _row(
                id="b",
                file_path="/music/D&W/10 - Wicked Witch.mp3",
                **{k: v for k, v in second_overrides.items() if k != "id"},
            ),
        ]
        result = _group(rows, monkeypatch)
        assert result["duplicate_group_count"] == 1, (
            f"two copies of one song must be one duplicate group; got "
            f"{result['duplicate_group_count']} (positions differ, but that is "
            "exactly what a second download changes)"
        )
        assert result["duplicate_extra_count"] == 1


class TestTheGuardStillHolds:
    def test_an_instrumental_beside_its_vocal_is_not_a_duplicate(
        self, monkeypatch
    ) -> None:
        """CONTROL: ``file_version_variant_key`` is why title alone is unsafe."""
        rows = [
            _row(id="a", file_path="/music/D&W/09 - Wicked Witch.mp3"),
            _row(id="b", file_path="/music/D&W/09 - Wicked Witch (Instrumental).mp3"),
        ]
        result = _group(rows, monkeypatch)
        assert result["duplicate_group_count"] == 0, (
            "an instrumental cut is a different recording, not a double download"
        )

    def test_different_titles_on_one_album_are_not_duplicates(
        self, monkeypatch
    ) -> None:
        rows = [
            _row(id="a", title="Wicked Witch"),
            _row(id="b", title="Beneath These Waves"),
        ]
        assert _group(rows, monkeypatch)["duplicate_group_count"] == 0

    def test_two_rows_pointing_at_one_file_are_not_a_double_download(
        self, monkeypatch
    ) -> None:
        """CONTROL: the same path twice is a stale ROW, not two copies."""
        rows = [
            _row(id="a"),
            _row(id="b"),
        ]
        assert _group(rows, monkeypatch)["duplicate_group_count"] == 0


class TestTheGroupNamesBothCopies:
    def test_every_copy_reports_its_own_position(self, monkeypatch) -> None:
        rows = [
            _row(id="a", track_number="9", disc_number="1"),
            _row(
                id="b",
                track_number="3",
                disc_number="2",
                file_path="/music/D&W/d2-03 Wicked Witch.mp3",
            ),
        ]
        group = _group(rows, monkeypatch)["duplicates"][0]
        positions = {p["track_id"]: (p["disc_number"], p["track_number"])
                     for p in group["positions"]}
        assert positions == {"a": ("1", "9"), "b": ("2", "3")}, (
            "the page needs each copy's own position to show which one to keep"
        )

    def test_a_keeper_is_recommended(self, monkeypatch) -> None:
        rows = [
            _row(id="a", duration=212),
            _row(id="b", duration=236, file_path="/music/D&W/10 b.mp3"),
        ]
        group = _group(rows, monkeypatch)["duplicates"][0]
        assert "recommendation" in group
        assert group["recommendation"].get("copies"), (
            "the duplicate must carry the per-copy comparison the page renders"
        )
