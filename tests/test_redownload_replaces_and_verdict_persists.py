"""Redownload must replace the old file, and duplicate verdicts must persist.

Two reported asks:

> "when a track is selected to Redownload correct version, the old version
>  should be deleted automatically when the new one is imported"

> "after doing an album lookup, duplicate tracks aren't easily showing the
>  correct and wrong one. The correct information should be stored in the
>  database to easily show when a new track is added."

The replacement chain already existed end to end — the queue column
``download_queue.replace_track_id``, ``_delete_replaced_track`` and its call
after a verified import — but NOTHING ever set the value, so the cleanup always
no-opped. And the duplicate verdict was computed per request and discarded.
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class TestTheRedownloadButtonMarksTheFileItReplaces:
    def _button_source(self) -> str:
        source = (REPO / "test_site/static/js/services/metadata-review.js").read_text(
            encoding="utf-8"
        )
        start = source.index("function buildRedownloadButton(check)")
        return source[start : source.index("\n  }", start)]

    def test_it_sends_replace_track_id(self):
        body = self._button_source()
        assert "replace_track_id" in body, (
            "without this the whole replacement chain is dead code and the "
            "wrong-length file stays beside the new one"
        )

    def test_it_uses_the_check_row_id(self):
        body = self._button_source()
        assert "replace_track_id: check.track_id" in body, (
            "the replaced file is the row the button was rendered for"
        )

    def test_the_queue_route_forwards_it(self):
        """The backend already supported it — prove the wiring is intact."""
        source = (REPO / "services/queue/queue_processing_service.py").read_text(
            encoding="utf-8"
        )
        assert "replace_track_id=payload.get(\"replace_track_id\")" in source

    def test_the_cleanup_still_runs_after_a_verified_import(self):
        source = (
            REPO / "services/downloads/download_completion_service.py"
        ).read_text(encoding="utf-8")
        assert "_delete_replaced_track(" in source
        assert "replace_path=_replace_path" in source, (
            "the OLD path must be captured before the import, or a row adopted "
            "by recording MBID moves its file_path and the cleanup misses it"
        )


class TestTheDuplicateVerdictIsPersisted:
    def test_the_service_can_store_a_verdict(self):
        from services.metadata.duplicate_version_service import (
            persist_duplicate_verdict,
        )

        assert callable(persist_duplicate_verdict)

    def test_the_duplicate_list_persists_what_it_computed(self):
        source = (REPO / "services/metadata/album_missing_service.py").read_text(
            encoding="utf-8"
        )
        assert "persist_duplicate_verdict(" in source, (
            "a newly imported copy must get a verdict without a page re-request"
        )

    def test_the_verdict_columns_exist_in_the_schema(self):
        from db.schema import COLUMN_REGISTRY

        tracks = COLUMN_REGISTRY["tracks"]
        for column in (
            "duplicate_verdict",
            "duplicate_reason",
            "duplicate_checked_at",
            "duplicate_group_ids",
        ):
            assert column in tracks, f"{column} must be a tracks column"

    def test_the_migration_exists_and_chains_from_the_previous_head(self):
        migration = (
            REPO / "migrations/versions/055_duplicate_verdict.py"
        ).read_text(encoding="utf-8")
        assert 'revision: str = "055_duplicate_verdict"' in migration
        assert 'down_revision: Union[str, None] = "054_single_date_precision"' in migration
        for column in ("duplicate_verdict", "duplicate_reason", "duplicate_checked_at"):
            assert column in migration


class TestTheStoredVerdictIsUsedByThePage:
    def test_a_tie_falls_back_to_the_stored_verdict(self):
        source = (REPO / "test_site/static/js/pages/album.js").read_text(
            encoding="utf-8"
        )
        start = source.index("async function loadAlbumDuplicateFlags")
        body = source[start : start + 4000]
        assert "duplicate_verdict" in body, (
            "a pass that cannot re-score must still show the stored answer"
        )

    def test_the_positions_carry_the_stored_fields(self):
        source = (REPO / "services/metadata/album_missing_service.py").read_text(
            encoding="utf-8"
        )
        assert '"duplicate_verdict": t.get("duplicate_verdict")' in source
