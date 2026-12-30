"""Node behaviour probe for the scan sheet loading banner."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = REPO_ROOT / "tests" / "js" / "scan-sheet-loading-probe.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS probe")
def test_scan_sheet_loading_banner_probe() -> None:
    result = subprocess.run(
        ["node", str(PROBE)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ALL PASS" in result.stdout
