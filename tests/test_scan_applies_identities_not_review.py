"""In APPLY mode a scan writes identities; review keeps only unconfident titles.

REPORTED
--------
    "I ran a scan and even though its set to save in config during a scan,
     these are waiting for review"

with every track showing ``MusicBrainz Recording ID`` and
``MusicBrainz Release Track ID`` as staged changes.

ROOT CAUSE
----------
When a title gap made the scan fall back to a full proposal, it stashed the
WHOLE proposal — including the recording/release-track identities it was
supposed to have applied. A stash is a review, not a writer, so those values
sat behind a save button forever.

Now, in apply mode, the scan APPLIES everything except ``title`` (the one field
that failed the confidence gate) and stashes only the remaining title changes.
A stale stash from an earlier recommend-only scan is also cleared when the
album is in apply mode and has nothing left to offer.
"""

from __future__ import annotations

import pathlib

from services.metadata import metadata_proposal_service as mps
from services.metadata import recheck_service as rs

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCAN_RUNNER = REPO_ROOT / "services" / "popularity" / "scan_stage_runner.py"


def test_identity_changes_are_applied_and_only_titles_are_kept():
    proposal = {
        "success": True,
        "album_changes": [{"field": "album_releasecountry", "proposed": "AU"}],
        "track_changes": [
            {
                "track_id": "t1",
                "title": "Song",
                "changes": [
                    {"field": "mbid", "proposed": "rec-1"},
                    {"field": "musicbrainz_releasetrackid", "proposed": "rel-track-1"},
                    {"field": "title", "proposed": "Renamed"},
                ],
            }
        ],
        "counts": {"album_changes": 1, "tracks_changed": 1, "track_changes": 3},
    }

    review = mps.limit_proposal_to_fields(proposal, {"title"})

    assert review["album_changes"] == []
    assert len(review["track_changes"]) == 1
    assert [c["field"] for c in review["track_changes"][0]["changes"]] == ["title"]
    assert review["counts"]["tracks_changed"] == 1
    assert review["counts"]["track_changes"] == 1
    assert review["has_updates"] is True


def test_a_proposal_with_no_review_fields_is_empty():
    review = mps.limit_proposal_to_fields(
        {
            "album_changes": [{"field": "album_releasecountry"}],
            "track_changes": [{"track_id": "t1", "changes": [{"field": "mbid"}]}],
            "counts": {"album_changes": 1, "tracks_changed": 1},
        },
        {"title"},
    )

    assert review["track_changes"] == []
    assert review["has_updates"] is False
    assert review["counts"]["tracks_changed"] == 0


def test_excluded_fields_are_not_written_but_the_rest_are(monkeypatch):
    captured = {"payloads": None}

    monkeypatch.setattr(
        rs,
        "apply_track_field_payloads",
        lambda payloads, genres="": captured.__setitem__("payloads", payloads)
        or {"updated": 1},
    )
    monkeypatch.setattr(rs, "discard_album_recommendations", lambda *a, **k: None)
    monkeypatch.setattr(rs, "_sync_files", lambda ids: None)

    rs.apply_clean_proposal(
        "Artist",
        "Album",
        {
            "album_changes": [],
            "track_changes": [
                {
                    "track_id": "t1",
                    "changes": [
                        {"field": "mbid", "proposed": "rec-1"},
                        {"field": "musicbrainz_releasetrackid", "proposed": "rt-1"},
                        {"field": "title", "proposed": "Renamed"},
                    ],
                }
            ],
        },
        exclude_fields=frozenset({"title"}),
    )

    payload = captured["payloads"][0]
    assert payload["mbid"] == "rec-1"
    assert payload["musicbrainz_releasetrackid"] == "rt-1"
    assert "title" not in payload


def test_the_scan_applies_before_stashing_and_clears_a_stale_stash():
    source = SCAN_RUNNER.read_text(encoding="utf-8")
    start = source.index("_recommend_only = False")
    block = source[start:]

    assert "exclude_fields=frozenset({\"title\"})" in block, (
        "apply mode must write every change except the unconfident title"
    )
    assert "limit_proposal_to_fields(" in block, (
        "only the remaining title changes may be stashed"
    )
    assert "discard_album_recommendations(" in block, (
        "a stale recommendation stash must be cleared in apply mode"
    )
