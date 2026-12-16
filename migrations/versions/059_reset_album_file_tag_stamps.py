"""Force one album tag re-sync for MP3/M4A files.

The MP3 writer silently dropped ``releasedate`` and ``albumversion`` because
they were missing from its extended album-tag allow-list. A file rewritten by
that writer could therefore lack the tag its older siblings still carried,
which splits the album in Navidrome (the fallback key includes
``releasedate``). Clear the per-track sync stamps for those formats so the
next album sync re-reads and repairs them once.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "059_reset_album_file_tag_stamps"
down_revision: Union[str, None] = "058_tracks_release_identity_checked"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("tracks"):
        return
    columns = {col["name"] for col in inspector.get_columns("tracks")}
    if not {"file_tags_synced_at", "file_path"}.issubset(columns):
        return
    lower_path = "LOWER(COALESCE(file_path, ''))"
    op.execute(
        sa.text(
            f"UPDATE tracks SET file_tags_synced_at = NULL "
            f"WHERE {lower_path} LIKE '%.mp3' OR {lower_path} LIKE '%.m4a'"
        )
    )


def downgrade() -> None:
    # Clearing a sync stamp is harmless and irreversible in the right
    # direction: a subsequent sync simply re-checks the file.
    pass
