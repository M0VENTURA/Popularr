"""Self-titled releases must stay separate and show their MusicBrainz subtitle.

Reported: every Weezer album showed up labelled "Weezer" and all of them
merged into one album with ~100 tracks. MusicBrainz tells them apart with the
release-group DISAMBIGUATION ("Blue Album", "Green Album", …), but the
matcher ignored it, chose one candidate for every same-titled album, and fanned
that single release-group id out to every track with the same artist+album.
"""

from __future__ import annotations

import pytest

from helpers.album_titles import album_display_title, album_subtitle_for_row
from routes.ui_routes import plan_artist_release_cards
from services.enrichment import musicbrainz_service as mbs
from services.popularity.stages import album_stage


def _group(rg: str, disambiguation: str, first_date: str, *, score: float = 0.0) -> dict:
    return {
        "id": rg,
        "primary_type": "Album",
        "match_score": score,
        "secondary_types": [],
        "first_release_date": first_date,
        "disambiguation": disambiguation,
    }


class TestReleaseGroupScoringUsesLocalContext:
    @pytest.fixture()
    def svc(self, monkeypatch):
        mbs.clear_release_caches()
        service = mbs.get_shared_mb_service()
        original = service.http
        groups = [
            {
                "id": "rg-blue",
                "title": "Weezer",
                "disambiguation": "Blue Album",
                "primary-type": "Album",
                "first-release-date": "1994-05-10",
                "artist-credit": [{"name": "Weezer"}],
            },
            {
                "id": "rg-green",
                "title": "Weezer",
                "disambiguation": "Green Album",
                "primary-type": "Album",
                "first-release-date": "2001-05-15",
                "artist-credit": [{"name": "Weezer"}],
            },
        ]

        def fake_search(_query, limit=10, **_kwargs):
            return list(groups)

        service.http = type(
            "H",
            (),
            {"search_release_groups": staticmethod(fake_search)},
        )()
        monkeypatch.setattr(
            mbs,
            "_browse_group_releases",
            lambda *a, **k: [],
        )
        try:
            yield service
        finally:
            service.http = original
            mbs.clear_release_caches()

    def test_year_and_subtitle_pick_the_right_self_titled_release(self, svc):
        matches = svc.search_releasegroup_matches(
            "Weezer",
            "Weezer",
            limit=5,
            expected_track_count=10,
            expected_year=2001,
            disambiguation_hints=["Green Album"],
        )
        assert matches, "both same-titled groups should be candidates"
        assert matches[0]["id"] == "rg-green"
        assert matches[0]["disambiguation"] == "Green Album"
        assert all("disambiguation" in m for m in matches)


class TestLookupPassesLocalHints:
    def test_lookup_sends_year_count_and_subtitle_and_marks_tracks(
        self, monkeypatch
    ):
        calls: list[dict] = []

        class FakeService:
            def search_releasegroup_matches(self, artist, album, **kwargs):
                calls.append({"artist": artist, "album": album, **kwargs})
                return [_group("rg-green", "Green Album", "2001", score=1.0)]

        monkeypatch.setattr(
            album_stage, "get_shared_mb_service", lambda: FakeService()
        )
        monkeypatch.setattr(
            album_stage,
            "_call_with_heartbeat",
            lambda section, func, *args, **kwargs: func(*args, **kwargs),
        )
        monkeypatch.setattr(
            album_stage, "_tracklist_corroborates_release_group", lambda *a, **k: True
        )
        tracks = [
            {
                "id": f"t{i}",
                "title": f"Track {i}",
                "year": "2001",
                "albumversion": "Green Album",
                "musicbrainz_albumtype": "",
                "musicbrainz_releasegroupid": "",
            }
            for i in range(1, 11)
        ]

        mb_type, rg = album_stage._lookup_musicbrainz_album_type(
            "Weezer", "Weezer", "Weezer", tracks
        )

        assert (mb_type, rg) == ("album", "rg-green")
        assert calls[0]["expected_year"] == 2001
        assert calls[0]["expected_track_count"] == 10
        assert "Green Album" in calls[0]["disambiguation_hints"]
        assert all(t["release_group_disambiguation"] == "Green Album" for t in tracks)


class TestPersistenceDoesNotFanOutAcrossSameTitledAlbums:
    def test_release_group_and_disambiguation_stay_on_the_albums_own_rows(
        self, db_session
    ):
        from sqlalchemy import text

        rows = [
            ("blue-1", "Weezer", "Weezer", "Weezer", "Say It Ain't So", "rel-blue", "rg-old"),
            ("green-1", "Weezer", "Weezer", "Weezer", "Hash Pipe", "rel-green", "rg-old"),
        ]
        for tid, artist, album_artist, album, title, rel, rg in rows:
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, musicbrainz_album_mbid, musicbrainz_releasegroupid, "
                    "musicbrainz_albumtype) VALUES (:id, :artist, :album_artist, "
                    ":album, :title, :path, :rel, :rg, :atype)"
                ),
                {
                    "id": tid,
                    "artist": artist,
                    "album_artist": album_artist,
                    "album": album,
                    "title": title,
                    "path": f"/music/{tid}.flac",
                    "rel": rel,
                    "rg": rg,
                    "atype": "album",
                },
            )
        db_session.commit()

        album_stage._persist_album_type_to_tracks(
            "Weezer",
            "Weezer",
            [{"id": "blue-1", "musicbrainz_albumtype": "album",
              "musicbrainz_releasegroupid": "rg-old"}],
            "album",
            "rg-blue",
            replace_release_group=True,
            release_group_disambiguation="Blue Album",
        )

        got = {
            row[0]: (row[1], row[2])
            for row in db_session.execute(
                text(
                    "SELECT id, musicbrainz_releasegroupid, "
                    "release_group_disambiguation FROM tracks"
                )
            ).fetchall()
        }
        assert got["blue-1"] == ("rg-blue", "Blue Album")
        assert got["green-1"] == ("rg-old", None), (
            "another same-titled album must not inherit this release group"
        )


class TestAmbiguousStoredReleaseGroupIsHealed:
    def test_shared_stored_group_is_re_resolved_per_album(
        self, db_session, monkeypatch
    ):
        from sqlalchemy import text

        for tid, rel, title in (
            ("heal-blue-1", "rel-blue", "Say It Ain't So"),
            ("heal-green-1", "rel-green", "Hash Pipe"),
        ):
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, musicbrainz_album_mbid, musicbrainz_releasegroupid, "
                    "musicbrainz_albumtype, year) VALUES (:id, 'Weezer', 'Weezer', "
                    "'Weezer', :title, :path, :rel, 'rg-wrong', 'album', '2001')"
                ),
                {
                    "id": tid,
                    "title": title,
                    "path": f"/music/{tid}.flac",
                    "rel": rel,
                },
            )
        db_session.commit()

        class FakeService:
            def search_releasegroup_matches(self, artist, album, **kwargs):
                return [_group("rg-green", "Green Album", "2001", score=1.0)]

        monkeypatch.setattr(
            album_stage, "get_shared_mb_service", lambda: FakeService()
        )
        monkeypatch.setattr(
            album_stage,
            "_call_with_heartbeat",
            lambda section, func, *args, **kwargs: func(*args, **kwargs),
        )
        monkeypatch.setattr(
            album_stage, "_tracklist_corroborates_release_group", lambda *a, **k: True
        )
        monkeypatch.setattr(
            album_stage, "_needs_release_mbid", lambda *a, **k: False
        )

        blue_tracks = [{
            "id": "heal-blue-1",
            "title": "Say It Ain't So",
            "year": "2001",
            "musicbrainz_albumtype": "album",
            "musicbrainz_releasegroupid": "rg-wrong",
            "musicbrainz_album_mbid": "rel-blue",
        }]

        assert album_stage.ensure_album_type({
            "artist": "Weezer",
            "album": "Weezer",
            "album_artist": "Weezer",
            "spotify_album_type": None,
            "tracks": blue_tracks,
        }) is not None

        got = {
            row[0]: (row[1], row[2])
            for row in db_session.execute(
                text(
                    "SELECT id, musicbrainz_releasegroupid, "
                    "release_group_disambiguation FROM tracks"
                )
            ).fetchall()
        }
        assert got["heal-blue-1"] == ("rg-green", "Green Album")
        assert got["heal-green-1"][0] == "rg-wrong", (
            "only the album whose tracks were passed is rewritten"
        )


class TestArtistCardsAndDisplayTitles:
    def test_self_titled_albums_without_release_group_split_by_release_id(self):
        plan = plan_artist_release_cards([
            {"album": "Weezer", "musicbrainz_album_mbid": "rel-blue",
             "albumversion": "Blue Album", "year": "1994"},
            {"album": "Weezer", "musicbrainz_album_mbid": "rel-green",
             "albumversion": "Green Album", "year": "2001"},
        ])
        assert plan[("weezer", "rel:rel-blue")] == "weezer::rel:rel-blue"
        assert plan[("weezer", "rel:rel-green")] == "weezer::rel:rel-green"

    def test_self_titled_albums_without_any_mbid_split_by_subtitle(self):
        plan = plan_artist_release_cards([
            {"album": "Weezer", "albumversion": "Blue Album", "year": "1994"},
            {"album": "Weezer", "albumversion": "Green Album", "year": "2001"},
        ])
        assert plan[("weezer", "ver:blue album")] == "weezer::ver:blue album"
        assert plan[("weezer", "ver:green album")] == "weezer::ver:green album"

    def test_display_title_uses_disambiguation_then_version(self):
        assert album_display_title("Weezer", "Blue Album") == "Weezer (Blue Album)"
        assert album_display_title("Weezer", "", "Green Album") == "Weezer (Green Album)"
        assert album_display_title("Weezer", "Weezer") == "Weezer"
        assert album_subtitle_for_row(
            {"album": "Weezer", "albumversion": "Blue Album"}
        ) == "Blue Album"


@pytest.fixture(autouse=True)
def _sqlite_regexp_replace():
    """The album page's ORDER BY uses the Postgres regexp_replace function."""
    import re as _re

    from conftest import register_sqlite_regexp_replace
    from db.engine import get_engine

    def _regexp_replace(value, pattern, repl, flags=""):
        if value is None:
            return None
        try:
            return _re.sub(
                pattern, repl, str(value),
                flags=_re.IGNORECASE if "i" in flags else 0,
            )
        except Exception:
            return str(value)

    engine = get_engine()
    register_sqlite_regexp_replace(engine)
    try:
        with engine.connect() as conn:
            pooled = conn.connection
            dbapi = getattr(pooled, "dbapi_connection", None) or pooled.driver_connection
            dbapi.create_function("regexp_replace", -1, _regexp_replace)
    except Exception:
        pass
    yield


class TestAlbumPageScopesSelfTitledReleases:
    # A self-titled release is one whose album title IS the artist's name —
    # that is what earns a subtitle (see album_display_title). The fixture
    # therefore uses the real Weezer pairing: an album called "Weezer" by an
    # artist called "Weezer".
    ARTIST = "Weezer"

    def _seed(self, db_session, *, with_release_id: bool):
        from sqlalchemy import text

        rows = [
            ("st-blue", "Blue Album", "1994", "Say It Ain't So", "rel-blue-test"),
            ("st-green", "Green Album", "2001", "Hash Pipe", "rel-green-test"),
        ]
        for tid, version, year, title, rel in rows:
            db_session.execute(
                text(
                    "INSERT INTO tracks (id, artist, album_artist, album, title, "
                    "file_path, albumversion, year, musicbrainz_album_mbid) "
                    "VALUES (:id, :artist, :artist, 'Weezer', :title, :path, "
                    ":version, :year, :rel)"
                ),
                {
                    "id": tid,
                    "artist": self.ARTIST,
                    "title": title,
                    "path": f"/music/{tid}.flac",
                    "version": version,
                    "year": year,
                    "rel": rel if with_release_id else "",
                },
            )
        db_session.commit()

    async def test_default_page_shows_one_release_and_its_subtitle(
        self, client, db_session
    ):
        self._seed(db_session, with_release_id=True)
        resp = await client.get(f"/album/{self.ARTIST}/Weezer")
        body = await resp.get_data(as_text=True)
        assert resp.status_code == 200
        visible = "Say It Ain't So" in body, "Hash Pipe" in body
        assert sum(visible) == 1, (
            "a self-titled album page must not combine distinct releases"
        )
        assert "Weezer (Blue Album)" in body or "Weezer (Green Album)" in body

    async def test_release_scope_addresses_each_release(self, client, db_session):
        self._seed(db_session, with_release_id=True)
        resp = await client.get(f"/album/{self.ARTIST}/Weezer/rel-green-test")
        body = await resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "Hash Pipe" in body
        assert "Say It Ain't So" not in body
        assert "Weezer (Green Album)" in body

    async def test_version_scope_addresses_each_release_without_an_mbid(
        self, client, db_session
    ):
        from helpers.template_filters import encode_path_segment
        from helpers.album_titles import subtitle_scope

        self._seed(db_session, with_release_id=False)
        scope = encode_path_segment(subtitle_scope("Green Album"))
        resp = await client.get(f"/album/{self.ARTIST}/Weezer/{scope}")
        body = await resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "Hash Pipe" in body
        assert "Say It Ain't So" not in body
        assert "Weezer (Green Album)" in body
