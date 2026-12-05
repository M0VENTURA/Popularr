"""Search query construction: contractions, feat. credits and editions."""

from __future__ import annotations

from services.downloads.download_pipeline_service import build_search_query


def test_typographic_apostrophe_is_preserved():
    query = build_search_query({"artist": "Adele", "title": "Don’t You Remember"})
    assert query == "Adele - Don't You Remember"
    assert "Dont" not in query


def test_i_cant_keeps_the_contraction():
    query = build_search_query({"artist": "Bonnie Raitt", "title": "I Can’t Make You Love Me"})
    assert query == "Bonnie Raitt - I Can't Make You Love Me"
    assert "Cant" not in query


def test_featured_artist_is_stripped_from_the_primary_query():
    query = build_search_query({
        "artist": "Pitchshifter feat. Karl Middleton",
        "title": "Un-United Kingdom (20th Anniversary Brexit Edition)",
    })
    assert query.startswith("Pitchshifter - ")
    assert "feat." not in query
    assert "20th Anniversary" not in query
    assert "Un-United Kingdom" in query
