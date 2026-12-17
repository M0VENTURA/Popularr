"""Marker for the album file-tag sync revision.

The original revision performed a mass UPDATE over every MP3/M4A row to clear
``file_tags_synced_at``. On a large library that rewrite had to maintain every
index on ``tracks`` inside the startup migration transaction and could stall
container boot on row locks. The one-time re-sync is now enforced per album by
the runtime sync revision marker in ``album_tag_sync_service`` instead, so this
revision is intentionally a no-op kept only to preserve the Alembic chain.
"""

from __future__ import annotations

from typing import Sequence, Union

revision: str = "059_reset_album_file_tag_stamps"
down_revision: Union[str, None] = "058_tracks_release_identity_checked"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
