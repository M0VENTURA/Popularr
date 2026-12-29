"""Behavioural sibling-context regressions for track-scoped album scans."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session


@pytest.fixture(autouse=True)
def _tracks_table():
    with db_session() as session:
        session.execute(
            text(
                "CREATE TABLE IF NOT EXISTS tracks ("
                "id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, "
                "album_artist TEXT, stars INTEGER, star_rating INTEGER, "
                "final_score DOUBLE PRECISION, raw_score DOUBLE PRECISION, "
                "popularity DOUBLE PRECISION, file_path TEXT)"
            )
        )
        session.execute(text("DELETE FROM tracks"))
    yield


def test_context_sibling_shapes_album_distribution_but_is_never_persisted(monkeypatch):
    from services.popularity import scan_stage_runner as runner
    from services.popularity.stages import finalise_stage as fs

    # One sibling was rated before; another was never assessed.
    rated_sibling = {
        "id": "sib-rated",
        "title": "Rated Sibling",
        "artist": "Artist",
        "album": "Album",
        "final_score": 80.0,
        "raw_score": 90.0,
        "stars": 2,
        "is_single": 1,
        "single_confidence": "high",
    }
    unrated_sibling = {"id": "sib-unrated", "title": "Unrated", "album": "Album"}

    ctx = runner._stored_context_result(rated_sibling)
    assert ctx is not None
    assert ctx["_context_only"] is True
    assert ctx["track_id"] == "sib-rated"
    assert ctx["popularity_score"] == 80.0
    assert ctx["_raw_combined"] == 90.0
    assert ctx["stars"] == 2

    assert runner._stored_context_result(unrated_sibling) is None, (
        "an unassessed sibling must not invent a distribution point"
    )

    # Context rows DO participate in the album distribution (that is the point).
    target = {
        "track_id": "target",
        "id": "target",
        "title": "Target",
        "album": "Album",
        "popularity_score": 10.0,
        "final_score": 10.0,
        "_raw_combined": 10.0,
        "stars": 0,
        "is_single": False,
        "single_confidence": "low",
        "exclude_from_stats": False,
    }
    rows = [target, ctx]
    scores = runner._album_reference_scores(rows)
    assert 80.0 in scores and 10.0 in scores, (
        "the sibling must shape the album/artist z-scores used to rate the target"
    )

    # Seed DB: sibling keeps its stored 2★; target starts unrated.
    with db_session() as session:
        session.execute(
            text(
                "INSERT INTO tracks (id, title, artist, album, album_artist, "
                "stars, final_score, raw_score, file_path) VALUES "
                "('sib-rated', 'Rated Sibling', 'Artist', 'Album', 'Artist', 2, 80.0, 90.0, '/tmp/1.mp3'), "
                "('target', 'Target', 'Artist', 'Album', 'Artist', 0, 10.0, 10.0, '/tmp/2.mp3')"
            )
        )

    written_files: list[tuple[str, int]] = []
    nav_synced: list[tuple[str, int]] = []

    import services.metadata.tag_file_service as tag_svc

    monkeypatch.setattr(
        tag_svc,
        "write_rating_to_file",
        lambda path, stars: written_files.append((path, stars)) or True,
    )
    # Unrelated favourites query touches a table the unit harness does not
    # create; stub it so the in-memory engine is not disposed.
    monkeypatch.setattr(
        "services.favourites_service.apply_favourite_rating_floor",
        lambda *a, **k: 0,
    )
    monkeypatch.setattr(
        "services.popularity.stages.finalise_stage.invalidate_genre_playlist_rows",
        lambda *a, **k: None,
    )

    # Navidrome sync is best-effort; neutralise it.
    import services.navidrome.rating_push_queue as push_q

    monkeypatch.setattr(
        push_q, "enqueue_many", lambda items: nav_synced.extend(list(items)) or 0
    )
    monkeypatch.setattr(push_q, "drain", lambda **kwargs: {"pushed": 0, "backlog": 0})

    fs.post_album_star_ratings(
        album_results=rows,
        artist="Artist",
        artist_scores=[10.0, 80.0, 60.0, 40.0],
        options={"write_tags": True, "sync_navidrome": False},
        stars_reconciled=True,
    )

    with db_session() as session:
        sibling_stars = session.execute(
            text("SELECT stars FROM tracks WHERE id = 'sib-rated'")
        ).scalar()
        target_stars = session.execute(
            text("SELECT stars FROM tracks WHERE id = 'target'")
        ).scalar()
        target_row = session.execute(
            text("SELECT title FROM tracks WHERE id = 'sib-rated'")
        ).scalar()

    assert int(sibling_stars) == 2, "context-only sibling's stored stars must not change"
    assert target_row == "Rated Sibling", "context sibling must never be re-tagged/renamed"
    assert int(target_stars) >= 1, "the processed target itself is still rated"

    written_paths = [path for path, _ in written_files]
    assert "/tmp/1.mp3" not in written_paths, (
        "a context-only sibling must never have its file tag rewritten"
    )
    assert all(sid != "sib-rated" for sid, _ in nav_synced), (
        "a context-only sibling must never be pushed to Navidrome"
    )
