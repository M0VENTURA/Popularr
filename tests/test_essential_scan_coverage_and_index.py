"""A scan must reconcile the FULL Essential set, and the index must see it.

REPORT 26
---------
227 of 604 artists with >=10 eligible 4/5★ tracks held an Essential Collection.
The membership churned between reports (15 lost, 17 new) while the total stayed
near 232 — which reads as a per-run limit but is not one.

WHAT WAS ACTUALLY WRONG

1. ``popularity_pipeline`` never called ``_refresh_all_essential_collections``
   at all. A scan built an Essential only inside
   ``_close_artist_essential_section`` — per artist, and only for the artists the
   scan REACHED. The freshness/skip window makes a different subset reachable
   each run, so coverage rotated.

2. Even once reconciled, the playlists must be created BEFORE the global
   rebuild, because that rebuild ends with ``sync_playlist_index`` — the only
   thing that fills ``playlists``/``playlist_entries``, which is what
   ``playlists_included_in`` reads. Essentials created after the index sync are
   invisible to every report ("Ad Infinitum never appears in any report").
"""

from __future__ import annotations

import inspect
import re

import pytest

from services.scanning.pipelines import popularity_pipeline as pipe


def _strip_comments(source: str) -> str:
    without_docstrings = re.sub(r'"""[\s\S]*?"""', "", source)
    return "\n".join(line.split("#", 1)[0] for line in without_docstrings.splitlines())


class TestTheScanReconcilesTheWholeSet:
    def test_the_pipeline_calls_the_global_refresh(self):
        """⚠️ THE ROOT CAUSE. It never did, so a scan alone never closed the gap."""
        source = _strip_comments(inspect.getsource(pipe))
        assert "_refresh_all_essential_collections" in source

    def test_it_is_guarded_by_a_complete_scan(self):
        """The refresh can DELETE below-minimum collections, so a partial run
        must never reach it."""
        source = inspect.getsource(pipe)
        idx = source.index("Essential collections reconciled across")
        window = source[max(0, idx - 3000): idx]
        assert 'status == "complete"' in window, (
            "a gated or aborted scan must not reconcile"
        )

    def test_it_runs_BEFORE_the_playlist_index_sync(self):
        """⭐ AD INFINITUM. Creating them after the sync leaves them invisible."""
        source = _strip_comments(inspect.getsource(pipe))
        reconcile = source.index("_refresh_all_essential_collections")
        rebuild = source.index("_run_global_playlist_rebuild", reconcile)
        assert reconcile < rebuild, (
            "the global rebuild ends with sync_playlist_index; Essentials must "
            "exist before it runs or playlists_included_in will never name them"
        )


class TestTheIndexActuallySeesEssentials:
    """``playlists_included_in`` reads the index, not Navidrome."""

    def test_the_index_writer_is_sync_playlist_index(self):
        from services.playlists import playlist_index_service as pis

        source = inspect.getsource(pis.sync_playlist_index)
        assert "replace_playlist" in source

    def test_nothing_else_writes_the_index(self):
        """If another writer appeared, the ordering argument above would lapse."""
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        writers = []
        for path in (root / "services").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "_repo.replace_playlist(" in text or "repo.replace_playlist(" in text:
                writers.append(path.name)
        assert writers == ["playlist_index_service.py"], (
            f"the index has more than one writer now: {writers}"
        )


class TestTheDeleteGuardBlocksAPartialRun:
    def test_the_fetch_flag_is_checked(self):
        from services.popularity.stages import finalise_stage as fs

        body = inspect.getsource(fs._sync_essential_playlist)
        guard = body.index("_essential_fetch_was_complete")
        delete = body.index("_delete_playlist_from_navidrome")
        assert guard < delete
