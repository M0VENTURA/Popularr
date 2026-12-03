"""Rating V2 diagnostics resume from the last committed batch."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text

from services.popularity.rating_v2.engine import RatingV2Result
from services.popularity.rating_v2.service import (
    _load_progress,
    _resume_computed_at,
    _save_progress,
    persist_v2_diagnostics,
)


def _res(tid: str) -> RatingV2Result:
    return RatingV2Result(track_id=tid, stars=3)


def test_diagnostics_resume_skips_already_committed_batches(db_session):
    db_session.execute(text("DELETE FROM rating_v2_progress"))
    db_session.commit()
    now = datetime.now().replace(microsecond=0)

    first = {"a": _res("a"), "b": _res("b")}
    assert persist_v2_diagnostics(first, computed_at=now, state_key="k") == 2
    progress = _load_progress("k")
    assert progress and progress.get("cursor_id") == "b"

    # Simulate a restart: same run (same computed_at), full result set again.
    all_results = {key: _res(key) for key in ("a", "b", "c", "d")}
    written = persist_v2_diagnostics(all_results, computed_at=now, state_key="k")
    assert written == 2, "a,b were already written; only c,d should be redone"


def test_a_new_computed_at_rewrites_everything(db_session):
    db_session.execute(text("DELETE FROM rating_v2_progress"))
    db_session.commit()
    now = datetime.now().replace(microsecond=0)
    persist_v2_diagnostics(
        {"a": _res("a"), "b": _res("b")}, computed_at=now, state_key="k"
    )
    all_results = {key: _res(key) for key in ("a", "b", "c", "d")}
    written = persist_v2_diagnostics(
        all_results, computed_at=now + timedelta(seconds=1), state_key="k"
    )
    assert written == 4


def test_resume_timestamp_is_reused_while_fresh(db_session):
    db_session.execute(text("DELETE FROM rating_v2_progress"))
    db_session.commit()
    now = datetime.now().replace(microsecond=0)
    _save_progress(
        "k", computed_at=now, cursor_id="a", total=2, status="running"
    )
    assert _resume_computed_at("k") == now


def test_a_stale_checkpoint_is_not_resumed(db_session):
    db_session.execute(text("DELETE FROM rating_v2_progress"))
    db_session.commit()
    old = datetime.now().replace(microsecond=0) - timedelta(hours=7)
    _save_progress(
        "k", computed_at=old, cursor_id="a", total=2, status="running"
    )
    db_session.execute(
        text(
            "UPDATE rating_v2_progress SET updated_at = :u WHERE state_key = 'k'"
        ),
        {"u": old},
    )
    db_session.commit()
    assert _resume_computed_at("k") is None
