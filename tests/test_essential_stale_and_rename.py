"""Stale Essential Collections, and renaming the sort-form ones.

STALE (item 5)
--------------
Report 26 named "Visions of Atlantis (0 eligible)" and "Slash (4)" — collections
that EXIST while the artist no longer has enough eligible tracks. The coverage
report counted only what SHOULD exist, never what exists but should not, which
is why the numbers looked inconsistent.

⚠️ REMOVAL IS OPT-IN. These are reported always and deleted only when the caller
asks, because deletion is the one irreversible action here.

RENAME (item 4's other half)
----------------------------
Changing the name template alone leaves every existing playlist under its old
name: the builder would create a SECOND playlist and the orphan cleaner could
not match the old one to an owner. So the old names must be MOVED.
"""

from __future__ import annotations

import pytest

from services.popularity import essential_coverage_service as cov


class TestStaleDetection:
    def _stale(self, monkeypatch, counts, index, excluded=()):
        monkeypatch.setattr(cov, "eligible_artists", lambda min_stars=None: counts)
        monkeypatch.setattr(cov, "_existing_essentials", lambda: index)
        monkeypatch.setattr(cov, "_min_tracks", lambda: 12)
        return cov.stale_collections()

    def test_a_collection_whose_artist_has_zero_eligible_is_stale(self, monkeypatch):
        stale = self._stale(
            monkeypatch,
            {"someone": ("Someone", 40)},
            {"someone - essential collection": 12, "visions of atlantis - essential collection": 15},
        )
        names = [r["artist"] for r in stale]
        assert "visions of atlantis" in names
        row = next(r for r in stale if r["artist"] == "visions of atlantis")
        assert row["eligible_tracks"] == 0

    def test_a_collection_below_the_minimum_is_stale(self, monkeypatch):
        stale = self._stale(
            monkeypatch,
            {"slash": ("Slash", 4)},
            {"slash - essential collection": 12},
        )
        (row,) = stale
        assert row["eligible_tracks"] == 4
        assert row["indexed_tracks"] == 12

    def test_a_healthy_collection_is_not_stale(self, monkeypatch):
        stale = self._stale(
            monkeypatch,
            {"fine": ("Fine", 40)},
            {"fine - essential collection": 20},
        )
        assert stale == []

    def test_a_non_essential_playlist_is_ignored(self, monkeypatch):
        stale = self._stale(
            monkeypatch,
            {},
            {"rock - top tracks": 50, "new music": 30},
        )
        assert stale == []

    def test_stale_rows_carry_what_a_removal_needs(self, monkeypatch):
        stale = self._stale(
            monkeypatch, {"slash": ("Slash", 4)}, {"slash - essential collection": 12}
        )
        (row,) = stale
        assert set(row) == {"artist", "playlist", "indexed_tracks", "eligible_tracks"}


class TestRemovalIsOptIn:
    def test_the_job_parameter_defaults_to_off(self):
        import inspect

        from services.popularity import essential_rebuild_service as svc

        sig = inspect.signature(svc.create_rebuild_job)
        assert sig.parameters["remove_stale"].default is False

    def test_a_dry_run_counts_without_deleting(self, monkeypatch):
        from services.popularity import essential_rebuild_service as svc
        import services.popularity.stages.finalise_stage as fs

        monkeypatch.setattr(svc, "_JOBS", {})
        monkeypatch.setattr(
            svc.job_store, "exports_root", lambda: "/tmp/nonexistent-essentials"
        )
        monkeypatch.setattr(
            cov,
            "build_coverage_report",
            lambda **k: {"artists": [], "eligible": 0, "with_collection": 0,
                         "missing": 0, "min_stars": 4, "min_tracks": 12,
                         "by_reason": {}},
        )
        monkeypatch.setattr(
            cov,
            "stale_collections",
            lambda **k: [{"artist": "Slash", "playlist": "Slash - Essential Collection",
                          "indexed_tracks": 12, "eligible_tracks": 4}],
        )
        deleted: list[str] = []
        monkeypatch.setattr(
            fs, "_delete_playlist_from_navidrome", lambda name: deleted.append(name)
        )

        job = svc.create_rebuild_job.__wrapped__ if hasattr(
            svc.create_rebuild_job, "__wrapped__"
        ) else None
        plain = dict(id="x", status="pending", skipped_reasons={}, failures=[],
                     built=0)
        svc._worker(plain, only_missing=True, dry_run=True, remove_stale=True)
        assert deleted == [], "a dry run must not delete"
        assert plain["stale_removed"] == 1

    def test_the_route_accepts_the_flag(self):
        import inspect

        from routes import misc_routes

        body = inspect.getsource(misc_routes.api_essential_rebuild_start)
        assert "remove_stale" in body


class TestTheRenameCoversOldAndNewNames:
    def test_both_spellings_still_resolve_to_an_artist(self, monkeypatch):
        """⚠️ Without this, every pre-rename playlist becomes unaddressable."""
        from services.popularity.stages import finalise_stage as fs

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, *a, **k):
                class _R:
                    def fetchall(self):
                        return [("The Cardigans",)]

                return _R()

        monkeypatch.setattr(fs, "db_session", lambda: _Session())
        assert fs._artist_for_essential_playlist(
            "The Cardigans - Essential Collection"
        ) == "The Cardigans"
        assert fs._artist_for_essential_playlist(
            "Cardigans, The - Essential Collection"
        ) == "The Cardigans"

    def test_the_rename_uses_rename_playlist_not_delete(self):
        import inspect

        from services.popularity import essential_rename_service as ers

        body = inspect.getsource(ers.rename_sort_form_essentials)
        assert "rename_playlist" in body
        assert "delete_playlist" not in body.split("rename_playlist")[0], (
            "a rename must never resolve a failure by deleting the playlist"
        )

    def test_it_is_dry_runnable(self):
        import inspect

        from services.popularity import essential_rename_service as ers

        sig = inspect.signature(ers.rename_sort_form_essentials)
        assert sig.parameters["dry_run"].default is False
