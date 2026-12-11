"""A MusicBrainz lookup with nothing to write must say so.

Reported: *"When I do an MBID lookup on the album page, but there are no fields
to be updated, it still sits there with apply. It should return no updates to
apply."*

The proposal endpoint always returned a payload, and the review module always
rendered its banner ("0 album fields and 0 tracks can be updated") with a
save/discard affordance. Now the server reports ``has_updates`` and the review
clears itself when that is false.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PROBE = REPO_ROOT / "tests" / "js" / "proposal-updates-probe.js"
REVIEW_JS = "test_site/static/js/services/metadata-review.js"
ALBUM_JS = "test_site/static/js/pages/album.js"


@pytest.fixture()
def proposal(monkeypatch):
    import importlib

    module = importlib.import_module("services.metadata.metadata_proposal_service")
    mbs = importlib.import_module("services.enrichment.musicbrainz_service")

    monkeypatch.setattr(module, "_load_local_tracks", lambda *a, **k: [{"id": "t1"}])
    monkeypatch.setattr(
        mbs,
        "compare_musicbrainz_release",
        lambda *a, **k: {"success": True, "comparison": [], "mb_release_mbid": "rel-1"},
    )
    monkeypatch.setattr(
        mbs, "fetch_musicbrainz_release_metadata", lambda *a, **k: {"release_title": "X"}
    )
    return module


def test_proposal_without_writable_changes_reports_no_updates(proposal, monkeypatch):
    monkeypatch.setattr(proposal, "_album_level_proposals", lambda *a, **k: [])
    monkeypatch.setattr(proposal, "_track_proposals", lambda *a, **k: [])
    monkeypatch.setattr(proposal, "_duration_checks", lambda *a, **k: [{"track_id": "t1"}])

    result = proposal.propose_album_metadata("Artist", "Album", "rel-1")

    assert result["success"] is True
    assert result["has_updates"] is False
    # Duration mismatches are informational, never "updates".
    assert result["counts"]["duration_mismatches"] == 1


def test_proposal_with_an_album_change_reports_updates(proposal, monkeypatch):
    monkeypatch.setattr(
        proposal,
        "_album_level_proposals",
        lambda *a, **k: [{"field": "album_title", "proposed": "X"}],
    )
    monkeypatch.setattr(proposal, "_track_proposals", lambda *a, **k: [])
    monkeypatch.setattr(proposal, "_duration_checks", lambda *a, **k: [])

    result = proposal.propose_album_metadata("Artist", "Album", "rel-1")

    assert result["has_updates"] is True


def test_proposal_with_a_track_change_reports_updates(proposal, monkeypatch):
    monkeypatch.setattr(proposal, "_album_level_proposals", lambda *a, **k: [])
    monkeypatch.setattr(
        proposal,
        "_track_proposals",
        lambda *a, **k: [{"track_id": "t1", "changes": [{"field": "title"}]}],
    )
    monkeypatch.setattr(proposal, "_duration_checks", lambda *a, **k: [])

    result = proposal.propose_album_metadata("Artist", "Album", "rel-1")

    assert result["has_updates"] is True


def test_review_module_skips_the_banner_when_there_is_nothing_to_apply():
    source = (REPO_ROOT / REVIEW_JS).read_text(encoding="utf-8")

    assert "function proposalHasUpdates(" in source
    assert "if (!hasUpdates) {" in source
    # The no-updates branch must not stage, stash or paint bars.
    start = source.index("if (!hasUpdates) {")
    end = source.index("\n    }", start)
    branch = source[start:end]
    assert "clearAll();" in branch
    assert "renderDurationChecks" in branch
    assert "return data;" in branch
    assert "stageTrackChanges(" not in branch
    assert "showBanner(" not in branch


def test_album_page_reports_no_updates_in_both_lookup_paths():
    source = (REPO_ROOT / ALBUM_JS).read_text(encoding="utf-8")

    assert source.count("No metadata updates to apply") >= 1
    assert "proposalHasUpdates" in source
    assert "no metadata updates to apply" in source


pytestmark_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required for the JS probe"
)


@pytestmark_node
def test_proposal_has_updates_probe_passes():
    out = subprocess.run(
        ["node", str(PROBE), str(REPO_ROOT / REVIEW_JS)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        shell=True,
    )
    assert out.returncode == 0, f"probe failed:\n{out.stdout}\n{out.stderr}"
    lines = [
        line for line in out.stdout.strip().splitlines() if line.strip().startswith("{")
    ]
    assert lines, f"probe produced no JSON:\n{out.stdout}\n{out.stderr}"
    result = json.loads(lines[-1])
    assert "error" not in result, result
    failed = [check for check in result["checks"] if not check["pass"]]
    assert not failed, "proposalHasUpdates regressions: " + json.dumps(failed, indent=2)
