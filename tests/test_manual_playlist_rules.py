"""Manual playlist rules: storage, matching and Navidrome sync."""

from __future__ import annotations

from sqlalchemy import text

from db.engine import db_session
from services.playlists import manual_playlist_service as svc


def _clear_tracks():
    with db_session() as session:
        session.execute(text("DELETE FROM tracks"))
        session.commit()


def _insert_track(
    *,
    tid: str,
    title: str,
    artist: str,
    genres: str,
    stars: int = 5,
    country: str = "",
    year: str = "2020",
    is_cover: int = 0,
    is_live: int = 0,
    final_score: float = 50.0,
    exclude_from_stats: bool = False,
    mood: str = "",
    mood_confidence: float | None = None,
    bpm: float | None = None,
    danceability: float | None = None,
    is_acoustic: int = 0,
    is_remix: int = 0,
):
    with db_session() as session:
        session.execute(
            text(
                "INSERT INTO tracks "
                "(id, title, artist, album, genres, stars, artist_country, year, "
                "is_cover, is_live, is_acoustic, is_remix, final_score, "
                "exclude_from_stats, mood, mood_confidence, bpm, danceability) "
                "VALUES (:id, :title, :artist, 'Album', :genres, :stars, :country, "
                ":year, :cover, :live, :acoustic, :remix, :score, :excluded, "
                ":mood, :mood_confidence, :bpm, :danceability)"
            ),
            {
                "id": tid,
                "title": title,
                "artist": artist,
                "genres": genres,
                "stars": stars,
                "country": country,
                "year": year,
                "cover": is_cover,
                "live": is_live,
                "acoustic": is_acoustic,
                "remix": is_remix,
                "score": final_score,
                "excluded": exclude_from_stats,
                "mood": mood,
                "mood_confidence": mood_confidence,
                "bpm": bpm,
                "danceability": danceability,
            },
        )
        session.commit()


def _rule(**overrides):
    rules = {
        "genres": ["Gothic Metal"],
        "genre_match": "any",
        "min_stars": 4,
        "countries": [],
        "cover_mode": "any",
        "live_mode": "any",
        "year_from": None,
        "year_to": None,
        "limit": 100,
        "sort": "popularity",
        "include_excluded": False,
    }
    rules.update(overrides)
    return {"name": "Rule Playlist", "enabled": True, "rules": rules}


def test_generate_rule_tracks_filters_all_supported_fields():
    _clear_tracks()
    _insert_track(
        tid="au-goth", title="Australian Gothic", artist="Aussie Band",
        genres="Gothic Metal", country="Australia", year="2018",
    )
    _insert_track(
        tid="de-goth", title="German Gothic", artist="German Band",
        genres="Gothic Metal", country="Germany", year="2018",
    )
    _insert_track(
        tid="au-cover", title="Cover", artist="Aussie Band",
        genres="Gothic Metal", country="Australia", year="2018", is_cover=1,
    )
    _insert_track(
        tid="au-old", title="Old", artist="Aussie Band",
        genres="Gothic Metal", country="Australia", year="1999",
    )
    _insert_track(
        tid="au-low", title="Low", artist="Aussie Band",
        genres="Gothic Metal", country="Australia", year="2018", stars=3,
    )
    _insert_track(
        tid="au-live", title="Live", artist="Aussie Band",
        genres="Gothic Metal", country="Australia", year="2018", is_live=1,
    )
    _insert_track(
        tid="au-excluded", title="Excluded", artist="Aussie Band",
        genres="Gothic Metal", country="Australia", year="2018",
        exclude_from_stats=True,
    )

    rule = _rule(
        countries=["Australia"],
        cover_mode="exclude",
        live_mode="studio",
        year_from=2000,
        year_to=2024,
    )
    tracks = svc.generate_rule_tracks(rule)
    assert [track["id"] for track in tracks] == ["au-goth"]


def test_mood_and_audio_filters_work():
    _clear_tracks()
    _insert_track(
        tid="dark-fast", title="Dark Fast", artist="A",
        genres="Industrial Metal", mood="Dark; Aggressive", mood_confidence=0.8,
        bpm=150, danceability=0.7, is_acoustic=0, is_remix=0,
    )
    _insert_track(
        tid="dark-slow", title="Dark Slow", artist="B",
        genres="Industrial Metal", mood="Dark", mood_confidence=0.4,
        bpm=80, danceability=0.2,
    )
    _insert_track(
        tid="calm", title="Calm", artist="C",
        genres="Industrial Metal", mood="Calm", mood_confidence=0.9,
        bpm=120, danceability=0.5,
    )
    rule = _rule(
        genres=["Industrial Metal"],
        moods=["Dark"],
        mood_min_confidence=0.7,
        bpm_min=130,
        bpm_max=170,
        danceability_min=0.6,
    )
    assert [track["id"] for track in svc.generate_rule_tracks(rule)] == ["dark-fast"]


def test_priority_weights_rank_without_hard_filtering():
    _clear_tracks()
    _insert_track(
        tid="germany", title="Germany", artist="A",
        genres="Gothic Metal", country="Germany", stars=4,
    )
    _insert_track(
        tid="australia", title="Australia", artist="B",
        genres="Gothic Metal", country="Australia", stars=4,
    )
    rule = _rule(
        genres=["Gothic Metal"],
        countries=["Australia"],
        min_stars=4,
        priorities={
            "genres": "must",
            "min_stars": "must",
            "countries": "high",
        },
    )
    tracks = svc.generate_rule_tracks(rule)
    assert [track["id"] for track in tracks] == ["australia", "germany"]
    assert tracks[0]["priority_score"] > tracks[1]["priority_score"]


def test_priority_ignore_disables_a_setting():
    _clear_tracks()
    _insert_track(
        tid="australia", title="Australia", artist="A",
        genres="Gothic Metal", country="Australia",
    )
    _insert_track(
        tid="germany", title="Germany", artist="B",
        genres="Gothic Metal", country="Germany",
    )
    rule = _rule(
        countries=["Australia"],
        priorities={"countries": "off"},
    )
    assert {track["id"] for track in svc.generate_rule_tracks(rule)} == {
        "australia", "germany",
    }


def test_genre_match_all_and_any_work():
    _clear_tracks()
    _insert_track(
        tid="both", title="Both", artist="A", genres="Gothic Metal; Industrial Metal",
    )
    _insert_track(tid="one", title="One", artist="B", genres="Gothic Metal")
    rule_any = _rule(genres=["Gothic Metal", "Industrial Metal"], genre_match="any")
    assert {t["id"] for t in svc.generate_rule_tracks(rule_any)} == {"both", "one"}
    rule_all = _rule(genres=["Gothic Metal", "Industrial Metal"], genre_match="all")
    assert [t["id"] for t in svc.generate_rule_tracks(rule_all)] == ["both"]


def test_rule_parent_genre_matches_child_genres():
    _clear_tracks()
    _insert_track(
        tid="tech", title="Technical", artist="A", genres="Technical Thrash Metal",
    )
    _insert_track(tid="rock", title="Rock", artist="B", genres="Classic Rock")
    assert [
        t["id"] for t in svc.generate_rule_tracks(_rule(genres=["Thrash Metal"]))
    ] == ["tech"]
    assert [
        t["id"] for t in svc.generate_rule_tracks(_rule(genres=["Metal"]))
    ] == ["tech"]


def test_rule_options_include_parent_genres_from_children():
    _clear_tracks()
    _insert_track(
        tid="tech", title="Technical", artist="A", genres="Technical Thrash Metal",
    )
    options = svc.get_rule_options()
    assert "Thrash Metal" in options["genres"]
    assert "Metal" in options["genres"]


def test_rule_direct_genre_match_survives_ancestry_expansion():
    _clear_tracks()
    _insert_track(
        tid="xmas", title="Holiday Song", artist="A", genres="Christmas; Rock",
    )
    assert [
        t["id"] for t in svc.generate_rule_tracks(_rule(genres=["Christmas"]))
    ] == ["xmas"]


def test_save_list_and_delete_rule_round_trip():
    _clear_tracks()
    saved = svc.save_rule(_rule(genres=["Gothic Metal"], countries=["Germany"]))
    assert saved["id"]
    listed = svc.list_rules()
    assert any(rule["id"] == saved["id"] for rule in listed)
    assert svc.delete_rule(saved["id"]) is True
    assert all(rule["id"] != saved["id"] for rule in svc.list_rules())


def test_sync_rule_playlist_uses_generated_track_ids(monkeypatch):
    _clear_tracks()
    _insert_track(tid="t1", title="One", artist="A", genres="Gothic Metal")
    _insert_track(tid="t2", title="Two", artist="B", genres="Gothic Metal")
    saved = svc.save_rule(_rule(genres=["Gothic Metal"]))

    calls = []
    monkeypatch.setattr(
        "services.playlists.playlist_navidrome_service.sync_playlist_by_name",
        lambda client, name, ids, **kwargs: calls.append((client, name, ids)) or {
            "success": True, "created": False, "updated": 1, "unchanged": False,
        },
    )
    result = svc.sync_rule_playlist(saved, object())
    assert result["success"] is True
    assert result["track_count"] == 2
    assert calls and calls[0][1] == "Rule Playlist"
    assert set(calls[0][2]) == {"t1", "t2"}
    refreshed = svc.get_rule(saved["id"])
    assert refreshed["last_track_count"] == 2


def test_options_and_country_backfill():
    _clear_tracks()
    with db_session() as session:
        session.execute(text("CREATE TABLE IF NOT EXISTS artists (id TEXT, name TEXT, country TEXT)"))
        session.execute(text("DELETE FROM artists"))
        session.execute(
            text(
                "INSERT INTO artists (id, name, country) VALUES "
                "('a1', 'Aussie Band', 'Australia'), "
                "('a2', 'German Band', 'Germany')"
            )
        )
        session.commit()
    _insert_track(
        tid="t1", title="One", artist="Aussie Band", genres="Gothic Metal",
        country="", year="2020",
    )
    _insert_track(
        tid="t2", title="Two", artist="German Band feat. Guest", genres="Gothic Metal",
        country="", year="2020",
    )
    _insert_track(
        tid="t3", title="Three", artist="Aussie Band", genres="Gothic Metal",
        country="Canada", year="2020",
    )
    options = svc.get_rule_options()
    assert "Gothic Metal" in options["genres"]
    assert options["year_min"] == 2020
    backfill = svc.backfill_track_artist_countries()
    assert backfill["success"] is True
    assert backfill["updated"] == 2
    with db_session() as session:
        rows = dict(
            session.execute(
                text("SELECT id, artist_country FROM tracks")
            ).fetchall()
        )
    assert rows["t1"] == "Australia"
    assert rows["t2"] == "Germany"
    assert rows["t3"] == "Canada", "an existing country must not be overwritten"


async def test_options_route_does_not_run_country_backfill(client, monkeypatch):
    calls = []
    monkeypatch.setattr(
        svc,
        "backfill_track_artist_countries",
        lambda **kwargs: calls.append(kwargs) or {"success": True},
    )
    resp = await client.get("/api/playlist-rules/options")
    assert resp.status_code == 200
    assert calls == [], (
        "loading the rule modal must not block on the country backfill update"
    )


class _ChunkDialect:
    name = "sqlite"


class _ChunkBind:
    dialect = _ChunkDialect()


class _ChunkResult:
    rowcount = 2


class _ChunkSession:
    def __init__(self, captured=None):
        self.captured = captured if captured is not None else []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_bind(self):
        return _ChunkBind()

    def execute(self, statement, params=None):
        self.captured.append((str(statement), dict(params or {})))
        return _ChunkResult()

    def commit(self):
        pass


def test_country_chunk_retries_lock_timeout(monkeypatch):
    calls = []

    class _Locked:
        def __enter__(self):
            raise Exception("canceling statement due to lock timeout (LockNotAvailable)")

        def __exit__(self, *exc):
            return False

    def _session():
        calls.append(1)
        if len(calls) == 1:
            return _Locked()
        return _ChunkSession()

    monkeypatch.setattr(svc, "db_session", _session)
    monkeypatch.setattr(svc.time, "sleep", lambda _seconds: None)

    updated = svc._apply_country_chunk("United Kingdom", ["a", "b"])

    assert updated == 2
    assert len(calls) == 2, "a row-lock timeout must be retried with a fresh session"


def test_postgres_country_chunk_skips_locked_rows(monkeypatch):
    captured = []

    class _PgDialect:
        name = "postgresql"

    class _PgBind:
        dialect = _PgDialect()

    class _PgSession(_ChunkSession):
        def get_bind(self):
            return _PgBind()

    monkeypatch.setattr(svc, "db_session", lambda: _PgSession(captured))

    updated = svc._apply_country_chunk("United Kingdom", ["a", "b"])

    assert updated == 2
    sql = captured[0][0]
    assert "FOR UPDATE SKIP LOCKED" in sql, (
        "the backfill must skip rows Navidrome import currently holds locked"
    )
