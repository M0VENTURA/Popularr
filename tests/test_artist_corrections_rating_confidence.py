"""Rating V2 confidence-gate holds on the artist corrections page.

The Rating V2 card in Config reported a library-wide count of "proposed
change(s) held by the confidence gate". The per-artist detail now lives on the
corrections page: the rows whose star change was proposed by V2 but kept at the
previous rating (``REVIEW_LOW_CONFIDENCE`` / ``REVIEW_NO_MATERIAL_EVIDENCE``),
with the proposed vs applied star and the evidence behind it.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def review_db(tmp_path, monkeypatch):
    """Seed ``tracks`` and point the review query at it."""
    import services.popularity.rating_v2.report_service as report_service
    from db.models import Track

    url = f"sqlite:///{tmp_path / 'confidence.db'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Track.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def _session():
        session = factory()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    monkeypatch.setattr(report_service, "db_session", _session)
    try:
        yield engine
    finally:
        engine.dispose()


def _track(
    conn,
    tid,
    *,
    artist="Held Artist",
    title="Held Song",
    album="Held Album",
    track_number=1,
    stars=3,
    route_stars=4,
    demotion="REVIEW_LOW_CONFIDENCE",
    reason="NO_LB_DATA + REVIEW_LOW_CONFIDENCE",
    confidence=0.42,
    catalogue_percentile=0.35,
    album_percentile=0.61,
    album_tier="solid",
    origin="fallback",
    listens=12,
):
    conn.execute(
        text(
            "INSERT INTO tracks (id, artist, album_artist, album, title, "
            "disc_number, track_number, stars, v2_stars, v2_route_stars, "
            "v2_final_stars, v2_demotion_reason, v2_reason, v2_catalogue_percentile, "
            "v2_album_percentile, v2_album_tier, v2_adjusted_score, "
            "v2_single_confidence, rating_origin, rating_confidence, "
            "listenbrainz_listens, listenbrainz_users) "
            "VALUES (:id, :a, :a, :album, :title, 1, :tn, :stars, :stars, :route, "
            ":stars, :demotion, :reason, :cat, :alb, :tier, 0.5, 'low', :origin, "
            ":conf, :listens, 3)"
        ),
        {
            "id": tid,
            "a": artist,
            "album": album,
            "title": title,
            "tn": track_number,
            "stars": stars,
            "route": route_stars,
            "demotion": demotion,
            "reason": reason,
            "cat": catalogue_percentile,
            "alb": album_percentile,
            "tier": album_tier,
            "origin": origin,
            "conf": confidence,
            "listens": listens,
        },
    )


class TestArtistConfidenceReview:
    def test_returns_the_artists_held_rows_only(self, review_db):
        from services.popularity.rating_v2.report_service import (
            artist_confidence_review,
        )

        with review_db.begin() as conn:
            _track(conn, "h1", title="Held One", track_number=2,
                   demotion="REVIEW_LOW_CONFIDENCE", route_stars=4, stars=3)
            _track(conn, "h2", title="Held Two", track_number=1,
                   demotion="REVIEW_NO_MATERIAL_EVIDENCE", route_stars=5, stars=2)
            _track(conn, "applied", title="Applied Change", track_number=3,
                   demotion="", route_stars=3, stars=3)
            _track(conn, "other", artist="Other Artist", title="Other Held")

        result = artist_confidence_review("Held Artist")
        assert result["success"] is True
        assert result["held_count"] == 2
        titles = [row["title"] for row in result["held"]]
        assert titles == ["Held Two", "Held One"], (
            "held rows are ordered by album/disc/track; applied rows and other "
            "artists are excluded"
        )
        held = {row["title"]: row for row in result["held"]}
        one = held["Held One"]
        assert one["stars"] == 3
        assert one["proposed_stars"] == 4
        assert one["demotion_reason"] == "REVIEW_LOW_CONFIDENCE"
        assert one["rating_confidence"] == pytest.approx(0.42)
        assert one["catalogue_percentile"] == pytest.approx(0.35)
        assert one["album_tier"] == "solid"
        assert one["rating_origin"] == "fallback"
        assert held["Held Two"]["proposed_stars"] == 5
        assert held["Held Two"]["demotion_reason"] == "REVIEW_NO_MATERIAL_EVIDENCE"

    def test_a_missing_artist_is_rejected(self):
        from services.popularity.rating_v2.report_service import (
            artist_confidence_review,
        )

        result = artist_confidence_review("")
        assert result["success"] is False
        assert result["held"] == []
        assert result["held_count"] == 0


class TestTheRouteAndCorrectionsPage:
    async def test_endpoint_returns_the_artist_held_rows(self, client, monkeypatch):
        import services.popularity.rating_v2.report_service as report_service

        monkeypatch.setattr(
            report_service,
            "artist_confidence_review",
            lambda artist: {
                "success": True,
                "artist": artist,
                "held": [{"id": "h1", "title": "Held One", "stars": 3,
                          "proposed_stars": 4, "demotion_reason": "REVIEW_LOW_CONFIDENCE"}],
                "held_count": 1,
            },
        )
        resp = await client.get(
            "/api/artist/rating-confidence?artist=Held%20Artist"
        )
        body = await resp.get_json()
        assert resp.status_code == 200
        assert body["held_count"] == 1
        assert body["held"][0]["proposed_stars"] == 4

    async def test_endpoint_requires_the_artist_parameter(self, client):
        resp = await client.get("/api/artist/rating-confidence")
        assert resp.status_code == 400

    def test_corrections_page_has_the_confidence_section_and_loader(self):
        root = Path(__file__).resolve().parent.parent
        template = (
            root / "test_site" / "templates" / "Pages" / "artist_corrections.html"
        ).read_text(encoding="utf-8")
        script = (
            root / "test_site" / "static" / "js" / "pages" / "artist-corrections.js"
        ).read_text(encoding="utf-8")

        assert 'id="rating-confidence-section"' in template
        assert 'id="rating-confidence-tbody"' in template
        assert 'id="rating-confidence-badge"' in template
        assert "/api/artist/rating-confidence" in script
        assert "loadRatingConfidence" in script
        assert "held rating" in script
