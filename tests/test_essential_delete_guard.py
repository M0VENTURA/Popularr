"""Never delete an Essential Collection on evidence that is not evidence.

WHY
---
``_sync_essential_playlist`` deletes when ``len(winners) < _ESSENTIAL_MIN_TRACKS``
(12). ``winners`` is POST-filter, so a fetch that failed, a partial run, or a
``final_score IS NULL`` mid-scan is INDISTINGUISHABLE from the artist genuinely
dropping below the minimum — and deleting is the one destructive action in the
builder.

⚠️ Report 26 saw 15 collections disappear between runs. Whether any of those
were this bug is not provable from the CSV, which is exactly why the guard has
to exist before the cause is known.

The guard is ``_essential_fetch_was_complete``: the artist's rows were actually
read. Deletion requires that, plus a log line so it is never silent.
"""

from __future__ import annotations

import pytest

from services.popularity.stages import finalise_stage as fs


class TestTheDeleteGuardExists:
    def test_the_fetch_flag_is_named_in_the_source(self):
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        assert "_essential_fetch_was_complete" in body, (
            "the delete must be conditioned on the artist's rows having been read"
        )

    def test_the_delete_is_reached_only_after_the_guard(self):
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        guard = body.index("_essential_fetch_was_complete")
        delete = body.index("_delete_playlist_from_navidrome")
        assert guard < delete, "the guard must be checked before deleting"

    def test_a_deletion_is_logged(self):
        """⚠️ A silent delete is unfalsifiable. It has to say so."""
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        delete = body.index("_delete_playlist_from_navidrome")
        window = body[delete: delete + 900]
        assert "logger." in window, "the delete must be logged with its reason"


class TestTheFloorIsAppliedToFinalMembers:
    def test_the_floor_check_runs_after_star_filter_and_cap(self):
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        star_filter = body.index(
            "winners = [row for row in winners if int(row.get(\"stars\") or 0) >= min_stars]"
        )
        cap = body.index("winners = winners[:max_tracks]", star_filter)
        floor = body.index("if len(winners) < _ESSENTIAL_MIN_TRACKS:", cap)
        assert star_filter < cap < floor, (
            "the 12-track floor must govern the FINAL members, not an earlier list"
        )

    def test_a_capped_short_list_is_deleted_not_created(self, monkeypatch):
        class _Row:
            def __init__(self, mapping):
                self._mapping = mapping

        class _Result:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return [_Row(r) for r in self._rows]

        class _Session:
            def __init__(self, rows):
                self._rows = rows

            def execute(self, *args, **kwargs):
                return _Result(self._rows)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        rows = [
            {
                "id": f"id-{i}",
                "title": f"Track {i}",
                "album": "Album",
                "file_path": f"/music/{i}.mp3",
                "duration": 200,
                "stars": 5,
                "is_live": 0,
                "is_compilation": 0,
                "popularity_score": 50.0,
                "final_score": 50.0,
                "raw_final_score": 50.0,
                "lastfm_listeners": 1000 + i,
                "listenbrainz_listens": 0,
                "listenbrainz_users": 0,
                "v2_catalogue_percentile": None,
                "v2_album_percentile": None,
                "v2_adjusted_score": None,
                "single_confidence": "high",
                "canonical_song_id": None,
                "version_class": None,
                "exclude_from_stats": False,
                "year": "2000",
                "release_year": "2000",
                "artist": "Artist",
                "album_artist": "Artist",
                "genres": "Rock",
            }
            for i in range(12)
        ]

        import helpers.config_helpers as cfg_helpers

        monkeypatch.setattr(
            cfg_helpers,
            "get_config",
            lambda: {"playlists": {"essential_max_tracks": 11}},
        )
        monkeypatch.setattr(
            cfg_helpers,
            "get_rating_v2_config",
            lambda: {"enabled": False},
        )
        monkeypatch.setattr(fs, "db_session", lambda: _Session(rows))
        monkeypatch.setattr(fs, "_essential_include_featured_enabled", lambda: False)
        monkeypatch.setattr(fs, "_fetch_essential_featured_rows", lambda: [])
        monkeypatch.setattr(fs, "_weekly_shuffle", lambda rows, **kw: rows)
        synced: list[int] = []
        deleted: list[str] = []
        monkeypatch.setattr(
            fs,
            "_sync_playlist_to_navidrome",
            lambda name, ids, **kw: synced.append(len(ids)) or {"created": 1},
        )
        monkeypatch.setattr(
            fs,
            "_playlist_sync_succeeded",
            lambda result: True,
        )
        monkeypatch.setattr(
            fs,
            "_delete_playlist_from_navidrome",
            lambda name: deleted.append(name) or True,
        )
        monkeypatch.setattr(fs, "_filter_christmas_rows", lambda rows, name: rows)
        monkeypatch.setattr(fs, "_row_artist_is_excluded", lambda *a, **k: False)
        monkeypatch.setattr(fs, "_v2_enabled", False, raising=False)

        import helpers.config_helpers as ch

        monkeypatch.setattr(ch, "get_excluded_playlist_artists", lambda: set())
        monkeypatch.setattr(ch, "get_playlists_config", lambda: {})

        result = fs._sync_essential_playlist("Artist", artist_scores=[1.0] * 12)

        assert result is False
        assert synced == [], "a sub-12 final list must never be synced/created"
        assert deleted == ["Artist - Essential Collection"]


class TestADryRunWritesNothing:
    def test_dry_run_is_a_parameter(self):
        import inspect

        sig = inspect.signature(fs._sync_essential_playlist)
        assert "dry_run" in sig.parameters

    def test_dry_run_returns_before_the_delete(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            fs, "_delete_playlist_from_navidrome", lambda name: calls.append(name)
        )
        # No rows at all: the builder would delete on a live run.
        monkeypatch.setattr(fs, "db_session", _NoRowsSession)
        assert fs._sync_essential_playlist("Nobody", dry_run=True) is False
        assert calls == [], "a dry run must never delete"

    def test_dry_run_returns_before_the_write(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            fs, "_sync_playlist_to_navidrome",
            lambda *a, **k: calls.append("write") or {"created": 1},
        )
        monkeypatch.setattr(
            fs, "_delete_playlist_from_navidrome", lambda name: calls.append("delete")
        )
        monkeypatch.setattr(fs, "db_session", _NoRowsSession)
        fs._sync_essential_playlist("Nobody", dry_run=True)
        assert calls == [], "a dry run must never write or delete"


class _NoRowsSession:
    """A ``db_session`` stub whose queries return nothing."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *a, **k):
        class _Result:
            def fetchall(self):
                return []

        return _Result()
