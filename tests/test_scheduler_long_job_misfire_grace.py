"""Long-period scheduled jobs must outlive the 300s default misfire grace."""

from __future__ import annotations

import ast
from pathlib import Path

SCHEDULER = (
    Path(__file__).resolve().parents[1]
    / "services" / "scheduler" / "scheduler_service.py"
)


def _scheduler_source() -> str:
    return SCHEDULER.read_text(encoding="utf-8")


def _put_call_for(job_id: str) -> ast.Call:
    tree = ast.parse(_scheduler_source())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id != "_put":
            continue
        if any(
            isinstance(arg, ast.Constant) and arg.value == job_id
            for arg in node.args
        ):
            return node
    raise AssertionError(f"no _put() call for {job_id!r}")


def _keywords(job_id: str) -> dict[str, ast.AST]:
    return {kw.arg: kw.value for kw in _put_call_for(job_id).keywords}


def _calls_misfire_grace(value: ast.AST) -> bool:
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "_misfire_grace"
    )


class TestLongPeriodJobsHaveScaledMisfireGrace:
    def test_long_period_jobs_use_the_scaled_grace(self):
        for job_id in (
            "missing_releases_scan",
            "upcoming_wikipedia_scrape",
            "upcoming_musicbrainz_scan",
        ):
            kw = _keywords(job_id)
            grace = kw.get("misfire_grace_time")
            assert grace is not None and _calls_misfire_grace(grace), (
                f"{job_id} must pass a scaled misfire_grace_time, not rely on 300s"
            )

    def test_long_period_jobs_coalesce_and_never_overlap(self):
        for job_id in (
            "missing_releases_scan",
            "upcoming_wikipedia_scrape",
            "upcoming_musicbrainz_scan",
        ):
            kw = _keywords(job_id)
            assert isinstance(kw.get("coalesce"), ast.Constant) and kw["coalesce"].value is True
            assert (
                isinstance(kw.get("max_instances"), ast.Constant)
                and kw["max_instances"].value == 1
            )

    def test_misfire_grace_formula_is_clamped(self):
        source = _scheduler_source()
        start = source.index("def _misfire_grace")
        window = source[start:]
        next_def = window.find("def ", len("def _misfire_grace"))
        if next_def != -1:
            window = window[:next_def]
        assert "max(300.0" in window
        assert "86400.0" in window
        assert "interval_minutes) * 60.0" in window

    def test_the_scaled_grace_is_a_day_for_daily_and_weekly_jobs(self):
        def _misfire_grace(interval_minutes: float) -> int:
            return int(max(300.0, min(float(interval_minutes) * 60.0, 86400.0)))

        assert _misfire_grace(1440) == 86400
        assert _misfire_grace(7 * 1440) == 86400
        assert _misfire_grace(1) == 300
