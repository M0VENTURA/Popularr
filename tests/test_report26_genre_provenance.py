"""Report (26) findings: provider trust, unsourced rows, and the backfill.

Three of the report's items are pinned here:

1. Navidrome and Last.fm provider trust must be **0 in the effective runtime
   config**, not merely absent from defaults — the UI was showing 0.3 / 0.7.
2. The resync must REPORT why it left a row alone, distinguishing "no provider
   evidence" (which is why ``genre_source`` stays NULL by design) from
   "recomputed and identical" (a genuine match).
3. ``scripts.backfill_genre_source`` gives the NULL population a measurable
   denominator without ever mislabelling machine output as user data.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

import helpers.config_helpers as config_helpers
from services.enrichment import genre_selection as gs


class TestForbiddenProvidersAreZeroAtRuntime:
    """Item 1: a SAVED config must not be able to re-enable them."""

    def test_defaults_are_zero(self):
        assert gs.DEFAULT_SOURCE_WEIGHTS["navidrome"] == 0.0
        assert gs.DEFAULT_SOURCE_WEIGHTS["lastfm"] == 0.0

    def test_a_saved_config_cannot_restore_them(self, monkeypatch):
        """The reported UI values, fed back through the real loader."""
        monkeypatch.setattr(
            config_helpers,
            "get_genre_selection_config",
            lambda: {"source_weights": {"navidrome": 0.3, "lastfm": 0.7, "discogs": 0.9}},
        )

        settings = gs._settings_from_config(None)

        assert settings.source_weights["navidrome"] == 0.0, (
            "a saved config re-enabled Navidrome's genre, which is Popularr's "
            "own file-tag write read back"
        )
        assert settings.source_weights["lastfm"] == 0.0
        # A legitimate provider must still be honoured.
        assert settings.source_weights["discogs"] == 0.9

    def test_the_forcing_is_a_post_merge_invariant(self):
        """It must be applied AFTER the config merge, or config wins again."""
        import inspect

        body = inspect.getsource(gs._settings_from_config)
        merge_at = body.index("source_weights.update(")
        force_at = body.index('for _never in ("navidrome", "lastfm")')
        assert force_at > merge_at, (
            "the zero must be forced after the merge, not simply defaulted"
        )


class TestTheResyncReportsWhyRowsWereSkipped:
    """Item 2: 'excluded / skipped-as-MATCHES / not reached' must be countable."""

    def test_the_summary_exposes_unchanged_reasons(self):
        import inspect

        from services.enrichment import genre_resync_service as svc

        body = inspect.getsource(svc.resync_genres)
        assert '"unchanged_reasons"' in body
        for reason in (
            "no_evidence",
            "user_manual",
            "unchanged",
            "proposed_empty",
            "excluded_no_album",
        ):
            assert f'unchanged_reasons["{reason}"]' in body, (
                f"{reason} must be counted, or the report cannot say why a row "
                "was left alone"
            )

    def test_no_evidence_does_not_stamp_a_source(self):
        """The core reason 51k rows have NULL genre_source — by design."""
        import inspect

        from services.enrichment import genre_resync_service as svc

        body = inspect.getsource(svc.resync_genres)
        start = body.index("if not source_map:")
        end = body.index("with_evidence += 1", start)
        # Strip comments so the explanatory note naming ``genre_source`` is not
        # mistaken for an assignment to it.
        branch = "\n".join(
            line
            for line in body[start:end].splitlines()
            if not line.lstrip().startswith("#")
        )
        assert "genre_source" not in branch, (
            "a row with no provider evidence must NOT be labelled "
            "popularr_generated — that is what made coverage unmeasurable"
        )

    def test_rows_without_an_album_are_counted_not_silently_dropped(self):
        import inspect

        from services.enrichment import genre_resync_service as svc

        body = inspect.getsource(svc.resync_genres)
        assert "_rows_without_album" in body
        assert "COALESCE(album, '') = ''" in body, (
            "the count must name the same predicate _load_rows filters on"
        )


class TestTheBackfillLabelsTheNullPopulation:
    """Item 3: give every unsourced row a defensible label."""

    @pytest.fixture()
    def table(self):
        from db.models import Track
        from db.engine import get_engine, db_session

        Track.__table__.create(get_engine(), checkfirst=True)
        with db_session() as session:
            session.execute(text("DELETE FROM tracks"))
        yield
        with db_session() as session:
            session.execute(text("DELETE FROM tracks"))

    def _insert(self, track_id: str, **values) -> None:
        from db.engine import db_session

        columns = ", ".join(values)
        placeholders = ", ".join(f":{k}" for k in values)
        with db_session() as session:
            session.execute(
                text(
                    f"INSERT INTO tracks (id, {columns}) VALUES (:id, {placeholders})"
                ),
                {**values, "id": track_id},
            )

    def test_it_buckets_each_null_row(self, table):
        from scripts import backfill_genre_source as bf

        self._insert("t-file", genres="Rock", genre_source=None)
        self._insert("t-empty", genres="", genre_source=None)
        self._insert("t-manual", genres="Rock", manual_genres="Rock", genre_source=None)
        # Provider evidence present → the resync owns it; must be left alone.
        self._insert(
            "t-provider", genres="Metal", musicbrainz_genres="Metal",
            genre_source=None,
        )
        # Already labelled → untouched.
        self._insert(
            "t-done", genres="Pop", genre_source="popularr_generated",
        )

        result = bf.classify_unsourced()

        # The four NULL-source rows are classified; t-provider is recognised as
        # evidence-owned and named explicitly (not merely skipped silently).
        assert result["total"] == 4, (
            "only the four NULL-source rows are considered"
        )
        assert result["original_file"] == 1, "t-file: a file-provided value"
        assert result["no_data"] == 1, "t-empty: no genres and no evidence"
        assert result["user_manual"] == 1, "t-manual: manual genres present"

    def test_apply_stamps_the_labels_and_is_idempotent(self, table):
        from db.engine import db_session
        from scripts import backfill_genre_source as bf

        self._insert("t1", genres="Rock", genre_source=None)
        self._insert("t2", genres="", genre_source=None)

        first = bf.backfill_genre_source(dry_run=False)
        assert first["applied"] == 2

        with db_session() as session:
            rows = dict(
                session.execute(
                    text("SELECT id, genre_source FROM tracks")
                ).fetchall()
            )
        assert rows["t1"] == "original_file"
        assert rows["t2"] == "no_data"

        # Re-running finds nothing left to do.
        second = bf.backfill_genre_source(dry_run=False)
        assert second["applied"] == 0

    def test_a_row_with_provider_evidence_is_never_prelabelled(self, table):
        """Otherwise the resync would have to undo the label to do its job."""
        from db.engine import db_session
        from scripts import backfill_genre_source as bf

        self._insert(
            "t-ev", genres="Metal", discogs_genres="Metal", genre_source=None,
        )

        bf.backfill_genre_source(dry_run=False)

        with db_session() as session:
            value = session.execute(
                text("SELECT genre_source FROM tracks WHERE id = 't-ev'")
            ).scalar()
        assert value is None, (
            "a row with provider evidence belongs to the resync, not the backfill"
        )

    def test_dry_run_writes_nothing(self, table):
        from db.engine import db_session
        from scripts import backfill_genre_source as bf

        self._insert("t1", genres="Rock", genre_source=None)
        result = bf.backfill_genre_source(dry_run=True)

        assert result["applied"] == 0
        with db_session() as session:
            value = session.execute(
                text("SELECT genre_source FROM tracks WHERE id = 't1'")
            ).scalar()
        assert value is None
