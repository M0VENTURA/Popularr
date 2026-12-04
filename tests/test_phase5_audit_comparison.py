"""Phase 5 comparison audit artifact generation."""

from __future__ import annotations

import csv
import json

from scripts.phase5_audit_comparison import build


def _row(artist, track, current, v2, confidence="high", reason="UPPER_TIER_CAP",
         diagnostic="", route=""):
    return {
        "Artist": artist, "Album": "LP", "Track": track,
        "Current Stars": str(current), "V2 Stars": str(v2),
        "Delta": str(v2 - current), "Single Confidence": confidence,
        "Reason": reason, "Diagnostic": diagnostic, "5★ Route": route,
        "Catalogue Size": "10",
    }


def test_builds_requested_audits(tmp_path):
    rows = [
        _row("A", "cap", 4, 3),
        _row("B", "compile", 4, 2,
             reason="SINGLE_ARTIST_COMPILATION_BASE"),
        _row("C", "big", 0, 5, confidence="low", reason="BASE_CURVE"),
        _row("D", "preserved", 4, 4, diagnostic="NO_LB_DATA"),
    ]
    report = build(rows, tmp_path)
    assert report["high_singles_below4"] == 2
    assert report["large_delta_cases"] == 2
    invariant = json.loads((tmp_path / "invariant-report.json").read_text())
    assert invariant["high_singles_below_4star"] == 2
    with (tmp_path / "high-singles-below-4.csv").open(encoding="utf-8") as handle:
        high = list(csv.DictReader(handle))
    assert {row["Reason Bucket"] for row in high} == {
        "UPPER_TIER_CAP", "SINGLE_ARTIST_COMPILATION_BASE",
    }
    with (tmp_path / "large-delta-audit.csv").open(encoding="utf-8") as handle:
        large = list(csv.DictReader(handle))
    assert len(large) == 2
    assert all(row["auto_apply_allowed"] == "BLOCKED_PENDING_FULL_EXPORT" for row in large)
