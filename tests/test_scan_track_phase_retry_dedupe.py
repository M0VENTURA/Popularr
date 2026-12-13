"""The track-phase retry must not save the same track twice."""

from __future__ import annotations

from services.popularity.scan_stage_runner import _dedupe_track_payloads


def test_the_second_pass_replaces_the_first_for_each_track():
    first = {"id": "t1", "stars": 3}
    second = {"id": "t1", "stars": 5}
    other = {"id": "t2", "stars": 4}

    out = _dedupe_track_payloads([first, second, other])

    assert out == [second, other]


def test_order_and_id_less_payloads_are_kept():
    first = {"id": "t1", "stars": 3}
    no_id = {"title": "unknown"}
    second = {"id": "t1", "stars": 5}

    out = _dedupe_track_payloads([first, no_id, second])

    assert out == [second, no_id]
