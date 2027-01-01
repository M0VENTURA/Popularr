"""The scan verifies the release tracklist and binds only the matched rows.

Two behaviours pinned here:

1. ``resolve_release_id`` chooses the concrete edition by TRACKLIST SIMILARITY,
   not track count alone — two editions in one group can carry the same count
   with different songs.
2. ``_persist_album_type_to_tracks`` fans the release-group / release MBID onto
   ONLY the rows whose tracks appear on the chosen release; a row that is not
   on the release must not be attached to it (and when nothing matches, nothing
   is bound).
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session, get_engine
from db.models import MusicbrainzReleasePayload
from db.repositories import release_payload_cache as cache
from services.enrichment import musicbrainz_service as mbs
from services.popularity.stages import album_stage

GROUP_ID = "rg-scope-11111111"
RELEASE_ID = "rel-scope-11111111"
OTHER_RELEASE_ID = "rel-scope-22222222"


@pytest.fixture(autouse=True)
def _payload_table():
    MusicbrainzReleasePayload.__table__.create(get_engine(), checkfirst=True)
    from db.models import Track

    Track.__table__.create(get_engine(), checkfirst=True)
    with db_session() as session:
        session.execute(text("DELETE FROM tracks WHERE album = 'Scope Album'"))
    yield
    with db_session() as session:
        session.execute(text("DELETE FROM tracks WHERE album = 'Scope Album'"))


def _payload(*, release_id=RELEASE_ID, group_id=GROUP_ID, titles=("Alpha", "Beta")):
    return {
        "release_mbid": release_id,
        "release_group_mbid": group_id,
        "release_title": "Scope Album",
        "tracks": [
            {"mb_title": title, "track_number": i + 1, "mb_track_number": i + 1,
             "mb_disc_number": 1}
            for i, title in enumerate(titles)
        ],
    }


def _library(*titles):
    return [{"id": f"t{i}", "title": title} for i, title in enumerate(titles, 1)]


class TestReleaseEditionChosenByTracklistSimilarity:
    def test_the_cached_tracklist_release_wins_with_no_musicbrainz_call(
        self, monkeypatch
    ):
        cache.store_release_payload(RELEASE_ID, _payload())

        class _BoomHttp:
            def get_release(self, *_a, **_k):
                raise AssertionError("a cached tracklist needs no MusicBrainz call")

            def browse_releases_for_group(self, *_a, **_k):
                raise AssertionError("a cached tracklist needs no MusicBrainz call")

        class _Svc:
            http = _BoomHttp()

        monkeypatch.setattr(mbs, "_get_service", lambda: _Svc())

        resolved = mbs.resolve_release_id(
            GROUP_ID,
            expected_track_count=2,
            library_tracks=_library("Alpha", "Beta"),
        )
        assert resolved == RELEASE_ID

    def test_a_same_counted_edition_with_different_songs_does_not_win(
        self, monkeypatch
    ):
        """Count alone cannot tell these apart — the tracklist can."""
        cache.store_release_payload(
            OTHER_RELEASE_ID, _payload(release_id=OTHER_RELEASE_ID, titles=("X", "Y"))
        )
        cache.store_release_payload(
            RELEASE_ID, _payload(release_id=RELEASE_ID, titles=("Alpha", "Beta"))
        )

        # Remove the group-level shortcut so the BROWSE candidate ranking is
        # what is exercised.
        monkeypatch.setattr(
            cache, "get_cached_release_payload_by_group", lambda *_a, **_k: None
        )

        class _FakeHttp:
            def get_release(self, _rid, inc=None, timeout=None):
                return {}

            def browse_releases_for_group(self, _gid, inc=None, limit=None):
                return [
                    {"id": OTHER_RELEASE_ID, "status": "Official",
                     "media": [{"track-count": 2}]},
                    {"id": RELEASE_ID, "status": "Official",
                     "media": [{"track-count": 2}]},
                ]

        class _Svc:
            http = _FakeHttp()

        monkeypatch.setattr(mbs, "_get_service", lambda: _Svc())

        resolved = mbs.resolve_release_id(
            GROUP_ID,
            expected_track_count=2,
            library_tracks=_library("Alpha", "Beta"),
        )
        assert resolved == RELEASE_ID, (
            "the edition whose tracklist matches the library must win over a "
            "same-counted edition with different songs"
        )

        # CONTROL: without library tracks the count-only rule picks MB order.
        count_only = mbs.resolve_release_id(GROUP_ID, expected_track_count=2)
        assert count_only == OTHER_RELEASE_ID


class TestFanOutOnlyToMatchedRows:
    def test_only_rows_on_the_release_get_its_mbids(self, db_session, monkeypatch):
        cache.store_release_payload(RELEASE_ID, _payload())
        monkeypatch.setattr(mbs, "resolve_release_id", lambda *a, **k: "")
        monkeypatch.setattr(mbs, "fetch_musicbrainz_release_metadata", lambda *a, **k: None)

        for tid, title in (
            ("t1", "Alpha"),
            ("t2", "Beta"),
            ("t3", "Not On This Release"),
        ):
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, musicbrainz_albumtype, musicbrainz_releasegroupid, "
                    "musicbrainz_album_mbid, musicbrainz_albumid) "
                    "VALUES (:id, 'Artist', 'Artist', 'Scope Album', :title, "
                    ":path, 'album', '', '', '')"
                ),
                {"id": tid, "title": title, "path": f"/music/{tid}.flac"},
            )
        db_session.commit()

        tracks = [
            {"id": "t1", "title": "Alpha", "musicbrainz_albumtype": "album"},
            {"id": "t2", "title": "Beta", "musicbrainz_albumtype": "album"},
            {"id": "t3", "title": "Not On This Release", "musicbrainz_albumtype": "album"},
        ]
        album_stage._persist_album_type_to_tracks(
            "Artist", "Scope Album", tracks, "album", GROUP_ID
        )

        got = {
            row[0]: row[1]
            for row in db_session.execute(
                text("SELECT id, musicbrainz_releasegroupid FROM tracks")
            ).fetchall()
        }
        assert got["t1"] == GROUP_ID
        assert got["t2"] == GROUP_ID
        assert got["t3"] in (None, ""), (
            "a row that is not on the release must not get its release-group MBID"
        )
        assert tracks[2].get("musicbrainz_releasegroupid") in (None, "")

    def test_no_match_binds_nothing(self, db_session, monkeypatch):
        cache.store_release_payload(RELEASE_ID, _payload())
        monkeypatch.setattr(mbs, "resolve_release_id", lambda *a, **k: "")
        monkeypatch.setattr(mbs, "fetch_musicbrainz_release_metadata", lambda *a, **k: None)

        db_session.execute(
            text(
                "INSERT INTO tracks (id, artist, album_artist, album, title, "
                "file_path, musicbrainz_albumtype, musicbrainz_releasegroupid) "
                "VALUES ('nm1', 'Artist', 'Artist', 'Scope Album', 'Unrelated Row', "
                "'/music/nm1.flac', 'album', '')"
            )
        )
        db_session.commit()

        tracks = [
            {"id": "nm1", "title": "Unrelated Row", "musicbrainz_albumtype": "album"}
        ]
        album_stage._persist_album_type_to_tracks(
            "Artist", "Scope Album", tracks, "album", GROUP_ID
        )

        got = db_session.execute(
            text("SELECT musicbrainz_releasegroupid FROM tracks WHERE id = 'nm1'")
        ).scalar()
        assert got in (None, "")
        assert tracks[0].get("musicbrainz_releasegroupid") in (None, "")

    def test_release_mbid_fan_out_is_scoped_and_passes_library_tracks(
        self, db_session, monkeypatch
    ):
        cache.store_release_payload(RELEASE_ID, _payload())
        seen_kwargs: dict = {}

        def _resolve(*a, **k):
            seen_kwargs.update(k)
            return RELEASE_ID

        monkeypatch.setattr(mbs, "resolve_release_id", _resolve)
        monkeypatch.setattr(
            mbs, "fetch_musicbrainz_release_metadata", lambda _rid: _payload()
        )

        for tid, title in (
            ("rm1", "Alpha"),
            ("rm2", "Beta"),
            ("rm3", "Extra Row"),
        ):
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, musicbrainz_albumtype, musicbrainz_releasegroupid, "
                    "musicbrainz_album_mbid, musicbrainz_albumid) "
                    "VALUES (:id, 'Artist', 'Artist', 'Scope Album', :title, "
                    ":path, 'album', :rg, '', '')"
                ),
                {"id": tid, "title": title, "path": f"/music/{tid}.flac", "rg": GROUP_ID},
            )
        db_session.commit()

        tracks = [
            {"id": "rm1", "title": "Alpha", "musicbrainz_albumtype": "album",
             "musicbrainz_releasegroupid": GROUP_ID},
            {"id": "rm2", "title": "Beta", "musicbrainz_albumtype": "album",
             "musicbrainz_releasegroupid": GROUP_ID},
            {"id": "rm3", "title": "Extra Row", "musicbrainz_albumtype": "album",
             "musicbrainz_releasegroupid": GROUP_ID},
        ]
        album_stage._persist_album_type_to_tracks(
            "Artist", "Scope Album", tracks, "album", GROUP_ID
        )

        got = {
            row[0]: row[1]
            for row in db_session.execute(
                text("SELECT id, musicbrainz_album_mbid FROM tracks")
            ).fetchall()
        }
        assert got["rm1"] == RELEASE_ID
        assert got["rm2"] == RELEASE_ID
        assert got["rm3"] in (None, ""), (
            "a row that is not on the chosen release must not get its release MBID"
        )
        assert seen_kwargs.get("library_tracks"), (
            "resolve_release_id must receive the library tracks so the edition "
            "is chosen by tracklist similarity"
        )
