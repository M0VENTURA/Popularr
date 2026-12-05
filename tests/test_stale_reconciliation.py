"""Stale reconciliation queue is idempotent and review-visible."""

from __future__ import annotations

from sqlalchemy import text

from services.scanning import stale_reconciliation as stale


def test_enqueue_is_idempotent(db_session):
    stale.ensure_table()
    stale.enqueue(["s1"], artist="A", album="LP", reason="unconfirmed_local_edit")
    stale.enqueue(["s1"], artist="A", album="LP", reason="still_unconfirmed")
    rows = db_session.execute(
        text("SELECT track_id, state, reason FROM stale_track_reconciliation")
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][1] == "REVIEW_REQUIRED"
    assert rows[0][2] == "still_unconfirmed"
