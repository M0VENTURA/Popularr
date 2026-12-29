"""Add DB-backed scan leases/sessions and session-keyed history/state.

Revision ID: 068_scan_sessions_and_leases
Revises: 067_single_verdict_cache

WHY
---
Scan mutual exclusion previously lived in a host-local advisory file lock
(``scan_start_lock.py``) plus a process-local runtime registry, and progress /
history were keyed only by ``scan_type``. A DB-backed lease/session registry
makes one source of truth for:

  * who owns a scan family (atomic claim via ``scan_leases``),
  * liveness (lease expiry + heartbeat instead of a 6h timestamp heuristic),
  * progress and history identity (``session_id`` on ``scan_sessions``,
    ``scan_states`` and ``scan_history``),
  * stop ownership (a stop flags one session, not a scan type row).

Idempotent: every step checks the current schema before acting, so the
bootstrap path and an upgraded deployment converge on the same shape.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "068_scan_sessions_and_leases"
down_revision: Union[str, None] = "067_single_verdict_cache"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json_type_and_default():
    """JSONB on PostgreSQL, portable TEXT elsewhere (SQLite migration tests)."""
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    if is_pg:
        return (
            postgresql.JSONB(),
            sa.text("'{}'::jsonb"),
            postgresql.JSONB(),
            sa.text("'{}'::jsonb"),
            postgresql.JSONB(),
            sa.text("'{}'::jsonb"),
        )
    return (
        sa.Text(),
        sa.text("'{}'"),
        sa.Text(),
        sa.text("'{}'"),
        sa.Text(),
        sa.text("'{}'"),
    )


def _existing_columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table):
        return set()
    return {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())

    if not inspector.has_table("scan_leases"):
        op.create_table(
            "scan_leases",
            sa.Column("lock_key", sa.Text(), primary_key=True),
            sa.Column("session_id", sa.String(64), nullable=False),
            sa.Column("owner", sa.String(255)),
            sa.Column(
                "acquired_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "heartbeat_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True)),
        )
        op.create_index("idx_scan_leases_session", "scan_leases", ["session_id"])

    if not inspector.has_table("scan_sessions"):
        p_type, p_default, c_type, c_default, e_type, e_default = _json_type_and_default()
        op.create_table(
            "scan_sessions",
            sa.Column("session_id", sa.String(64), primary_key=True),
            sa.Column("lock_key", sa.Text(), nullable=False),
            sa.Column("scan_type", sa.Text(), nullable=False),
            sa.Column("status", sa.Text(), server_default=sa.text("'starting'")),
            sa.Column(
                "stop_requested",
                sa.Boolean(),
                server_default=sa.text("FALSE"),
            ),
            sa.Column("owner", sa.String(255)),
            sa.Column(
                "started_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "heartbeat_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
            sa.Column("completed_at", sa.DateTime(timezone=True)),
            sa.Column("current_artist", sa.Text()),
            sa.Column("progress", p_type, server_default=p_default),
            sa.Column("checkpoint", c_type, server_default=c_default),
            sa.Column("extra_data", e_type, server_default=e_default),
        )
        op.create_index(
            "idx_scan_sessions_scope",
            "scan_sessions",
            ["scan_type", sa.text("started_at DESC")],
        )
        op.create_index(
            "idx_scan_sessions_lock", "scan_sessions", ["lock_key", "status"]
        )

    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("scan_history"):
        history_cols = _existing_columns("scan_history")
        if "session_id" not in history_cols:
            op.add_column("scan_history", sa.Column("session_id", sa.String(64)))
        if "changed_albums" not in history_cols:
            op.add_column("scan_history", sa.Column("changed_albums", sa.Integer()))
        if "tracks_added" not in history_cols:
            op.add_column("scan_history", sa.Column("tracks_added", sa.Integer()))
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_scan_history_session "
            "ON scan_history (session_id)"
        )

    if inspector.has_table("scan_states"):
        state_cols = _existing_columns("scan_states")
        if state_cols and "session_id" not in state_cols:
            op.add_column("scan_states", sa.Column("session_id", sa.String(64)))

    if inspector.has_table("tracks"):
        track_cols = _existing_columns("tracks")
        if "release_group_disambiguation" not in track_cols:
            op.add_column(
                "tracks",
                sa.Column("release_group_disambiguation", sa.Text()),
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("scan_sessions"):
        op.drop_table("scan_sessions")
    if inspector.has_table("scan_leases"):
        op.drop_table("scan_leases")
    for table, columns in (
        ("scan_history", ("session_id", "changed_albums", "tracks_added")),
        ("scan_states", ("session_id",)),
        ("tracks", ("release_group_disambiguation",)),
    ):
        inspector = sa.inspect(op.get_bind())
        if not inspector.has_table(table):
            continue
        existing = _existing_columns(table)
        for col in columns:
            if col in existing:
                op.drop_column(table, col)
