from __future__ import annotations

from sqlalchemy import text

from helpers.album_titles import album_display_title
from helpers.normalization_service import (
    preserve_title_performance_markers,
    titles_match_for_review,
)
from routes import musicbrainz_routes as mb_routes
from services.albums.album_save_coordinator import (
    AlbumSaveCoordinator,
    AlbumSaveCoordinatorHooks,
)
from services.albums.album_save_service import (
    AlbumSaveContext,
    AlbumSaveHooks,
    AlbumSaveService,
)
from services.catalog.artist_release_entries import (
    build_missing_and_upcoming_entries,
)
from services.enrichment.musicbrainz_service import _match_mb_tracks_to_library
from services.metadata.artist_scan_service import _build_missing_release_items
from services.metadata.metadata_proposal_service import _track_proposals


LIVE_TITLE = "I Don’t Like the Drugs (but the Drugs Like Me)"
VERBOSE_LIVE_TITLE = (
    f"{LIVE_TITLE} "
    "(live, 1999-04-28: Five Seasons Center, Cedar Rapids, IA, USA) (Live)"
)


class TestStackedLiveTitleRecommendation:
    def test_a_stacked_live_title_is_recommended_for_normalisation(self):
        assert titles_match_for_review("Song (Live)", "Song") is True
        assert titles_match_for_review(VERBOSE_LIVE_TITLE, LIVE_TITLE) is False
        assert preserve_title_performance_markers(
            VERBOSE_LIVE_TITLE, LIVE_TITLE
        ) == f"{LIVE_TITLE} (Live)"

    def test_the_metadata_proposal_surfaces_the_title_change(self):
        local = {
            "id": "t1",
            "title": VERBOSE_LIVE_TITLE,
            "track_number": "1",
            "disc_number": "1",
            "mbid": "",
            "writer": "",
            "musicbrainz_genres": "",
            "genres": "",
            "mb_ignored_fields": None,
            "is_cover": 0,
            "is_live": 1,
            "is_acoustic": 0,
            "is_remix": 0,
        }
        comparison = [{
            "library_track_id": "t1",
            "matched": True,
            "mb_title": LIVE_TITLE,
            "mb_track_number": 1,
            "mb_disc_number": 1,
            "mb_recording_mbid": "rec-1",
            "release_track_mbid": "",
        }]
        metadata = {
            "tracks": [{
                "mb_title": LIVE_TITLE,
                "mb_recording_mbid": "rec-1",
                "mb_disc_number": 1,
                "mb_track_number": 1,
                "musicbrainz_genres": "",
                "writer": "",
            }]
        }

        proposals = _track_proposals([local], comparison, metadata)
        title_change = next(
            change for change in proposals[0]["changes"]
            if change["field"] == "title"
        )
        assert title_change["current"] == VERBOSE_LIVE_TITLE
        assert title_change["proposed"] == f"{LIVE_TITLE} (Live)"

    def test_the_compare_path_agrees_with_the_proposal(self):
        library = [{
            "id": "t1",
            "title": VERBOSE_LIVE_TITLE,
            "disc_number": "1",
            "track_number": "1",
            "mbid": "",
            "duration": 0,
            "mb_ignored_fields": None,
            "is_cover": 0,
        }]
        mb_tracks = [{
            "mb_title": LIVE_TITLE,
            "mb_disc_number": 1,
            "mb_track_number": 1,
            "mb_recording_mbid": "rec-1",
            "mb_duration": 0,
        }]
        comparison, _extra = _match_mb_tracks_to_library(mb_tracks, library)
        assert "title" in comparison[0]["diff_fields"]


def _rg(rgid: str, disambiguation: str, year: str = "2016-04-01") -> dict:
    return {
        "id": rgid,
        "title": "Weezer",
        "disambiguation": disambiguation,
        "primary-type": "Album",
        "secondary-types": [],
        "first-release-date": year,
    }


class TestSameTitleReleaseGroupsStayDistinct:
    def test_missing_release_builder_keeps_other_owned_title_groups(self):
        groups = [
            _rg("rg-blue", "Blue Album", "1994-05-10"),
            _rg("rg-white", "White Album", "2016-04-01"),
            _rg("rg-red", "Red Album", "2008-06-03"),
        ]
        missing = _build_missing_release_items(
            groups,
            existing_norm={"weezer"},
            existing_release_ids={"rg-blue"},
            existing_subtitles={"weezer": {"blue album"}},
        )
        by_id = {item["id"]: item for item in missing}
        assert set(by_id) == {"rg-white", "rg-red"}
        assert by_id["rg-white"]["disambiguation"] == "White Album"
        assert by_id["rg-red"]["disambiguation"] == "Red Album"

    def test_artist_release_entries_keep_and_label_same_title_missing_rows(self):
        rows = [
            {"title": "Weezer", "disambiguation": "White Album",
             "release_id": "rg-white", "first_release_date": "2016-04-01",
             "category": "album"},
            {"title": "Weezer", "disambiguation": "Red Album",
             "release_id": "rg-red", "first_release_date": "2008-06-03",
             "category": "album"},
        ]
        entries = build_missing_and_upcoming_entries(
            missing_rows=rows,
            owned_titles=["Weezer"],
            owned_release_ids=["rg-blue"],
            owned_album_subtitles={"Weezer": ["Blue Album"]},
        )
        assert {entry["album_display_title"] for entry in entries} == {
            album_display_title("Weezer", "White Album"),
            album_display_title("Weezer", "Red Album"),
        }

    async def test_local_cached_search_returns_each_same_title_group(
        self, client, monkeypatch
    ):
        from db.engine import db_session as app_db_session

        class _UnavailableMB:
            def is_available(self) -> bool:
                return False

            def get(self, *_args, **_kwargs):
                return {}

        monkeypatch.setattr(mb_routes, "_get_mb_client", lambda: _UnavailableMB())
        with app_db_session() as session:
            session.execute(text("CREATE TABLE IF NOT EXISTS missing_releases ("
                                  "id INTEGER PRIMARY KEY, artist TEXT, release_id TEXT, "
                                  "title TEXT, disambiguation TEXT, primary_type TEXT, "
                                  "first_release_date TEXT, cover_art_url TEXT, "
                                  "category TEXT, last_checked TIMESTAMP, tracklist TEXT)"))
            session.execute(text("CREATE TABLE IF NOT EXISTS musicbrainz_releases ("
                                  "release_id TEXT PRIMARY KEY, total_tracks INTEGER)"))
            session.execute(text(
                "DELETE FROM missing_releases WHERE artist = 'Weezer'"
            ))
            session.execute(text(
                "INSERT INTO missing_releases "
                "(artist, release_id, title, disambiguation, primary_type, "
                "first_release_date, category) VALUES "
                "('Weezer', 'rg-white', 'Weezer', 'White Album', 'Album', "
                "'2016-04-01', 'album'), "
                "('Weezer', 'rg-red', 'Weezer', 'Red Album', 'Album', "
                "'2008-06-03', 'album')"
            ))

        try:
            resp = await client.post(
                "/api/musicbrainz/search",
                json={"artist": "Weezer", "album": "Weezer"},
            )
            data = await resp.get_json()
            by_id = {r["id"]: r for r in data["releases"]}
            assert set(by_id) >= {"rg-white", "rg-red"}
            assert by_id["rg-white"]["disambiguation"] == "White Album"
            assert by_id["rg-red"]["disambiguation"] == "Red Album"
        finally:
            with app_db_session() as session:
                session.execute(text(
                    "DELETE FROM missing_releases WHERE artist = 'Weezer'"
                ))


class TestAlbumSaveRefreshesStaleEditionTitle:
    def test_backfill_change_updates_disambiguation_and_clears_old_version(self):
        captured: dict = {}

        def _write_bulk(payloads):
            captured.update(payloads[0])
            return True

        track = {
            "id": "t1",
            "title": "Track",
            "artist": "Weezer",
            "album": "Weezer",
            "album_artist": "Weezer",
            "file_path": "/music/t1.flac",
            "musicbrainz_album_mbid": "old-release",
            "musicbrainz_releasegroupid": "old-rg",
            "release_group_disambiguation": "Old Deluxe",
            "albumversion": "Weezer (deluxe edition)",
            "musicbrainz_albumtype": "album",
        }
        context = AlbumSaveContext(
            tracks=[track],
            artist_name="Weezer",
            album_name="Weezer",
            album_mbid="new-release",
            album_rg_mbid="rg-white",
            mb_release_group_disambiguation="White Album",
            release_group_changed=True,
            form_fields=frozenset(),
        )
        service = AlbumSaveService(
            AlbumSaveHooks(
                upsert_tracks_bulk=_write_bulk,
                track_carries_live_state=lambda _track: False,
                revert_track_live_state=lambda _tid: False,
            )
        )
        result = service.apply(context)

        assert result.updated_count == 1
        assert captured["release_group_disambiguation"] == "White Album"
        assert captured["albumversion"] is None

    async def test_coordinator_passes_the_new_disambiguation_to_the_db_phase(self):
        captured: list[AlbumSaveContext] = []

        class _Phases:
            def backfill(self, album_mbid, album_type, release_values):
                return {
                    "albumartist_mbid": "",
                    "albumtype": "album",
                    "albumstatus": "",
                    "releasecountry": "",
                    "originalyear": "",
                    "release_group_disambiguation": "White Album",
                    "track_map": {},
                }

            def db_phase(self, context, hooks):
                captured.append(context)
                from services.albums.album_save_contract import AlbumSaveResult
                return AlbumSaveResult(updated_count=1)

            async def file_phase(self, context, *, hooks=None):
                from services.albums.album_save_file_phase import AlbumFilePhaseResult
                return AlbumFilePhaseResult()

        track = {
            "id": "t1",
            "musicbrainz_album_mbid": "old-release",
            "musicbrainz_releasegroupid": "old-rg",
        }
        context = AlbumSaveContext(
            tracks=[track],
            artist_name="Weezer",
            album_name="Weezer",
            album_mbid="new-release",
            album_rg_mbid="rg-white",
        )
        hooks = AlbumSaveCoordinatorHooks(
            fetch_mb_backfill=_Phases().backfill,
            run_db_phase=_Phases().db_phase,
            run_file_phase=_Phases().file_phase,
        )
        await AlbumSaveCoordinator(hooks).save(context)

        assert captured[0].release_group_changed is True
        assert captured[0].mb_release_group_disambiguation == "White Album"
