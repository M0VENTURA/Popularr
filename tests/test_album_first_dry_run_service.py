"""The Config page's Album-first Dry Run wraps tools/album_first_dry_run.py.

The tool is run as a SUBPROCESS (it disables logging globally at import), and it
is READ-ONLY. These tests cover the wrapper: correct target, captured stdout,
and honest failure reporting.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from services.enrichment import album_first_dry_run_service as svc


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("ALBUM_FIRST_DRY_RUN_TIMEOUT_SECONDS", raising=False)
    svc.reset_for_tests()
    yield
    svc.reset_for_tests()


def test_the_tool_path_points_at_the_script():
    path = svc.tool_path()
    assert os.path.isfile(path), f"dry-run tool missing at {path}"
    assert path.replace("\\", "/").endswith("tools/album_first_dry_run.py")


def test_stdout_is_captured_as_the_report(monkeypatch):
    class _Done:
        returncode = 0
        stdout = "ALBUM-FIRST + v2 — READ-ONLY DRY RUN\ntracks 69,433 albums 5,500\n"
        stderr = ""

    monkeypatch.setattr(svc.subprocess, "run", lambda *a, **k: _Done())

    result = svc.run_album_first_dry_run()
    assert result["ok"] is True
    assert "ALBUM-FIRST" in result["report"]
    assert result["error"] == ""
    assert result["command"].replace("\\", "/").endswith("tools/album_first_dry_run.py")


def test_a_non_zero_exit_is_reported_as_a_failure(monkeypatch):
    class _Done:
        returncode = 1
        stdout = "partial output"
        stderr = "Traceback: database unavailable"

    monkeypatch.setattr(svc.subprocess, "run", lambda *a, **k: _Done())

    result = svc.run_album_first_dry_run()
    assert result["ok"] is False
    assert "database unavailable" in result["error"]
    assert result["report"] == "partial output"


def test_a_timeout_is_reported_without_raising(monkeypatch):
    def _boom(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="python", timeout=1)

    monkeypatch.setattr(svc.subprocess, "run", _boom)

    result = svc.run_album_first_dry_run(timeout=1)
    assert result["ok"] is False
    assert "timed out" in result["error"].lower()


def test_not_running_before_it_is_started():
    assert svc.is_running() is False
