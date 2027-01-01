"""Artist matching: MusicBrainz aliases + rename / Alternate-Name actions.

The duplicate-artists panel matched spellings by stored MusicBrainz artist id
or by an identical name. A library artist whose name is a MusicBrainz ALIAS of
the act (e.g. "Nick Cave and the Bad Seeds" vs "Nick Cave & the Bad Seeds") was
never offered, even though MusicBrainz says they are the same artist.

The endpoint now also resolves the act's MusicBrainz canonical name and aliases
and matches them against the library's filing-artist names. Each match can be
either renamed to the MusicBrainz canonical name (the existing merge) or
registered as an Alternate Name of the main artist
(``POST /api/duplicate-artists/alternate-names``).
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

MBID = "mb-nick-cave"
CANONICAL = "Nick Cave & the Bad Seeds"
ALIAS = "Nick Cave and the Bad Seeds"


@pytest.fixture()
def dup_db(tmp_path, monkeypatch):
    """Seed ``tracks`` and route ``routes.misc_routes.db_session`` at it."""
    import routes.misc_routes as misc
    from db.models import Track

    url = f"sqlite:///{tmp_path / 'alias.db'}"
    seed_engine = create_engine(url, connect_args={"check_same_thread": False})
    Track.__table__.create(seed_engine)

    def _seed(rows) -> None:
        """rows: (id, artist, mbid)."""
        with seed_engine.begin() as conn:
            conn.execute(text("DELETE FROM tracks"))
            for tid, artist, mbid in rows:
                conn.execute(
                    text(
                        "INSERT INTO tracks (id, artist, album_artist, album, title, "
                        "musicbrainz_albumartistid) VALUES (:id, :a, :a, 'Album', 'T', :m)"
                    ),
                    {"id": tid, "a": artist, "m": mbid},
                )

    request_engine = create_engine(url, connect_args={"check_same_thread": False})
    factory = sessionmaker(bind=request_engine, expire_on_commit=False)

    @contextmanager
    def _fake_db_session():
        session = factory()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    class _StubMb:
        def get_artist(self, mbid, inc=None):
            if str(mbid) != MBID:
                return {}
            return {
                "name": CANONICAL,
                "aliases": [{"name": ALIAS}],
            }

    monkeypatch.setattr(misc, "db_session", _fake_db_session)
    monkeypatch.setattr(misc, "get_shared_mb_client", lambda: _StubMb())
    try:
        yield _seed
    finally:
        request_engine.dispose()
        seed_engine.dispose()


class TestMusicBrainzAliasMatching:
    async def test_a_library_artist_named_by_a_mb_alias_is_matched(
        self, client, dup_db
    ):
        dup_db([
            ("nc-1", CANONICAL, MBID),
            ("nc-2", CANONICAL, MBID),
            ("nc-3", ALIAS, ""),
            ("other-1", "Unrelated Band", ""),
        ])
        resp = await client.get(f"/api/duplicate-artists/{CANONICAL}")
        payload = await resp.get_json()
        assert payload["success"] is True
        assert len(payload["duplicates"]) == 1, payload
        dup = payload["duplicates"][0]
        assert set(dup["variations"]) == {CANONICAL, ALIAS}
        assert dup["canonical_mb"] == CANONICAL
        assert dup["main_artist"] == CANONICAL
        assert dup["matched_by"][ALIAS] == "mb_alias"
        assert dup["track_counts"][ALIAS] == 1
        assert "Unrelated Band" not in dup["variations"]

    async def test_a_name_that_is_only_punctuation_different_is_matched(
        self, client, dup_db
    ):
        """The MB alias list is the authority; matching is punctuation-tolerant."""
        dup_db([
            ("nc-1", CANONICAL, MBID),
            ("nc-2", "Nick Cave and the Bad Seeds", ""),
        ])
        resp = await client.get(f"/api/duplicate-artists/{CANONICAL}")
        payload = await resp.get_json()
        assert len(payload["duplicates"]) == 1
        assert ALIAS in payload["duplicates"][0]["variations"]


class TestAddAsAlternateName:
    def test_worker_registers_the_variants_as_alternate_names(self, monkeypatch):
        from services.metadata import artist_alias_service as alias_service

        calls: list[tuple[str, str]] = []

        def _add_alias(artist, alias):
            calls.append((artist, alias))
            return {"success": True, "aliases": [alias]}, 200

        monkeypatch.setattr(alias_service, "add_alias", _add_alias)
        monkeypatch.setattr(
            alias_service, "get_alias_group",
            lambda artist: ({"success": True, "canonical": artist, "aliases": [ALIAS]}, 200),
        )

        from routes.misc_routes import _add_artist_alternate_names

        result = _add_artist_alternate_names(CANONICAL, [ALIAS])
        assert calls == [(CANONICAL, ALIAS)]
        assert result["added"] == [ALIAS]
        assert result["canonical"] == CANONICAL

    async def test_route_adds_alternate_names_and_reports_conflicts(self, client, monkeypatch):
        from services.metadata import artist_alias_service as alias_service

        def _add_alias(artist, alias):
            if alias == "Taken Name":
                return {"error": "'Taken Name' is already an alternate name of Other"}, 409
            return {"success": True, "aliases": [alias]}, 200

        monkeypatch.setattr(alias_service, "add_alias", _add_alias)
        monkeypatch.setattr(
            alias_service, "get_alias_group",
            lambda artist: ({"success": True, "canonical": artist, "aliases": []}, 200),
        )

        resp = await client.post(
            "/api/duplicate-artists/alternate-names",
            json={"artist": CANONICAL, "aliases": [ALIAS, "Taken Name"]},
        )
        body = await resp.get_json()
        assert resp.status_code == 200
        assert body["added"] == [ALIAS]
        assert body["failed"] and body["failed"][0]["alias"] == "Taken Name"
        assert body["success"] is False

    async def test_route_requires_artist_and_aliases(self, client):
        resp = await client.post(
            "/api/duplicate-artists/alternate-names", json={"artist": CANONICAL}
        )
        assert resp.status_code == 400


class TestLibraryWideDuplicateArtistSweep:
    async def test_lists_artists_sharing_one_mb_artist_id(self, client, dup_db):
        dup_db([
            ("a1", "blink-182", "mb-b"),
            ("a2", "blink-182", "mb-b"),
            ("a3", "Blink 182", "mb-b"),
            ("a4", "Other Act", "mb-o"),
            ("a5", "No MBID", ""),
        ])
        resp = await client.get("/api/duplicate-artists")
        payload = await resp.get_json()
        assert resp.status_code == 200
        assert payload["success"] is True
        assert payload["group_count"] == 1
        group = payload["groups"][0]
        assert group["mbid"] == "mb-b"
        assert group["main_artist"] == "blink-182"
        assert set(group["variations"]) == {"blink-182", "Blink 182"}
        assert group["track_counts"]["blink-182"] == 2
        assert group["total_tracks"] == 3

    async def test_placeholders_are_never_grouped(self, client, dup_db):
        dup_db([
            ("v1", "Various Artists", "mb-va"),
            ("v2", "Some Act", "mb-va"),
        ])
        payload = await (await client.get("/api/duplicate-artists")).get_json()
        assert payload["groups"] == []

    def test_the_corrections_page_loads_the_sweep(self):
        root = Path(__file__).resolve().parent.parent
        template = (
            root / "test_site" / "templates" / "Pages" / "corrections.html"
        ).read_text(encoding="utf-8")
        script = (
            root / "test_site" / "static" / "js" / "pages" / "corrections.js"
        ).read_text(encoding="utf-8")
        assert 'id="duplicate-artists-section"' in template
        assert 'id="duplicate-artists-tbody"' in template
        assert "/api/duplicate-artists" in script
        assert "loadDuplicateArtistGroups" in script


def test_the_ui_offers_the_alternate_name_action():
    js = (
        Path(__file__).resolve().parent.parent
        / "test_site" / "static" / "js" / "pages" / "artist-corrections.js"
    ).read_text(encoding="utf-8")
    assert "ac-add-artist-alias" in js
    assert "/api/duplicate-artists/alternate-names" in js
    assert "Add as Alternate Name" in js
