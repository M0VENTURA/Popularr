"""The "N/M in this folder" checklist must not miss files that ARE there.

Reported: "The matching of tracks is not quite correct too for this section,
it's missing some tracks even though all are in the folder."

``tests/js/folder-track-match-probe.js`` extracts the SHIPPED
``_normaliseTrackKey`` / ``_trackKeyVariants`` / ``matchedTrackKeys`` /
``countMatched`` / ``trackListHtml`` and drives them with a fixture. A purely
structural test would pass even if the fold were subtly wrong, so the behaviour
is asserted by running the probe.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PROBE = REPO_ROOT / "tests" / "js" / "folder-track-match-probe.js"
MONITOR = "test_site/static/js/pages/monitor.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required for the JS probe"
)


def _run_probe() -> dict:
    out = subprocess.run(
        ["node", str(PROBE), str(REPO_ROOT / MONITOR)],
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
    return json.loads(lines[-1])


def test_every_folder_track_match_case_passes():
    result = _run_probe()
    assert "error" not in result, result
    failed = [check for check in result["checks"] if not check["pass"]]
    assert not failed, "track matching false negatives: " + json.dumps(failed, indent=2)
    assert result["total"] >= 10


def test_the_controls_are_exercised():
    """A fold that is TOO eager is also wrong — (Live) and substrings must not match."""
    result = _run_probe()
    names = {check["name"] for check in result["checks"]}
    assert any("(Live) is not collapsed" in name for name in names)
    assert any("Die does not match Dieter" in name for name in names)
