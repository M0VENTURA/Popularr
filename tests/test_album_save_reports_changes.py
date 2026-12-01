"""Regression: the album page's Save must report what it actually did.

Four defects combined so that a save which DID write data was reported as
"No changes were made." — or, worse, so that data the user typed was written
nowhere at all:

1. GENRES BYPASSED THE COUNTER.  Genres are written by
   ``db.repositories.metadata.update_track_genres``, not through the per-track
   ``payload``, so the loop never incremented ``updated_count``.  Saving an
   album whose only edit was the genre chips wrote the genres and then flashed
   "No changes were made."  Fixed by counting those writes (``genre_only_writes``)
   and reporting "Album genres saved — N track(s) updated."

2. NOTHING-TO-SAVE WAS MASKED.  When the album matched NO track rows at all,
   the same message appeared.  That claimed the values were already correct
   when nothing had even been considered.  Now warns "No tracks found for this
   album — nothing could be saved."

3. A SILENTLY DROPPED FIELD.  ``track_comment`` was read from the form and then
   never used — the same shape of bug.  It is NOT fixed by assigning it to a
   payload key, because the ``tracks`` table has NO ``comment`` column:
   ``save_to_db`` filters unknown keys out, so such an assignment would be a
   silent no-op that only looked like a fix.  The form field is also gone from
   every current template (it existed in ``old_system`` only).  This test pins
   that fact so nobody "fixes" it by writing to a non-existent column.

4. The album-level form fields that ARE applied are pinned too, so a future
   refactor of the loop cannot quietly drop one the way ``track_comment`` was.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_ROUTES = REPO_ROOT / "routes" / "ui_routes.py"
#: ⚠️ The save's ORCHESTRATION (the MusicBrainz backfill, the database phase's
#: deadline, the file phase call and the phase log) moved to this service; the
#: flash ladder stayed in the handler. These tests are about the SAVE, so the
#: window below spans the handler, the coordinator and the database service.
ALBUM_SAVE_COORDINATOR = (
    REPO_ROOT / "services" / "albums" / "album_save_coordinator.py"
)
#: ⚠️ The save's DATABASE phase (the payload build, the counters, the genre
#: fill) moved to this service; the flash ladder stayed in the handler. These
#: tests are about the SAVE, so the window below spans both.
ALBUM_SAVE_SERVICE = REPO_ROOT / "services" / "albums" / "album_save_service.py"


@pytest.fixture(scope="module")
def ui_source() -> str:
    return UI_ROUTES.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def album_save(ui_source: str) -> str:
    """The album save: the POST branch of ``album_detail`` AND its services.

    The window starts where the handler hands the whole save to the coordinator
    (the anchor used to be ``_write_loop_started = time.monotonic()``, which the
    coordinator took with it when the orchestration moved).
    """
    start = ui_source.index("_save_outcome = await run_album_save(")
    end = ui_source.index('flash("No changes were made.", "info")')
    return (
        ui_source[start:end]
        + "\n\n"
        + ALBUM_SAVE_COORDINATOR.read_text(encoding="utf-8")
        + "\n\n"
        + ALBUM_SAVE_SERVICE.read_text(encoding="utf-8")
    )


#: Leading comparison of the all-counters-zero condition, WITHOUT the ``if``.
#: Anchored on the comparison alone because the ``if`` and the comparison may
#: legitimately sit on different lines once the condition spans several counters
#: (``if (`` / newline / ``updated_count == 0`` / ``and …``). Matching the
#: one-line spelling turned a reformat into a failure while the behaviour was
#: unchanged; this anchor keeps the assertion about BRANCH ORDER and COUNTER
#: COVERAGE, which is what these tests actually verify.
ZERO_CONDITION = "updated_count == 0"


def _nothing_to_save_block(ui_source: str) -> str:
    """The zero-counters branch, from its condition through the fallbacks."""
    idx = ui_source.index(ZERO_CONDITION)
    # 2400, not 1600: the branch gained a kept-genres fallback ("every track
    # has its own track-level genres"), which pushed the final
    # "No changes were made." past the old window. What these tests protect is
    # the ORDER of the ladder, and that needs the whole ladder in view.
    return ui_source[idx: idx + 2400]


class TestGenresAreCounted:
    def test_genre_writes_are_counted(self, album_save: str):
        """``update_track_genres`` returns a rowcount that must be tallied.

        Without this the genres reached the database and the page still said
        nothing had changed.

        ⚠️ RE-BASELINED. The album-wide fill now runs in the DATABASE phase
        (``services/albums/album_save_service.py``) and goes through the BATCH
        writer — one statement for the album instead of one commit per track.
        Its rowcount must still land on the result the route flashes from, so
        the assertions name the counters rather than the retired per-track call.
        """
        assert "result = AlbumSaveResult()" in album_save
        assert (
            "_genre_rows, _genre_failed = apply_album_track_genres_batch("
            in album_save
        )
        assert "result.genre_only_writes += _genre_rows" in album_save
        # Failures are counted too, or a rejected JSONB write reads as a
        # successful no-op save.
        assert "result.genre_write_failures += _genre_failed" in album_save
        # And the tally is what gates the "final genres" file push.
        assert "if result.genre_only_writes:" in album_save

    def test_genre_only_save_reports_success(self, ui_source: str):
        """A genres-only save reports the genre write, not "no changes"."""
        window = _nothing_to_save_block(ui_source)
        assert "if genre_only_writes:" in window
        assert "Album genres saved" in window
        # The genre branch must come BEFORE the nothing-to-save fallbacks, or a
        # genres-only save would hit the warning first.
        assert window.index("if genre_only_writes:") < window.index("elif not tracks:")


class TestNothingToSaveIsNotMasked:
    def test_empty_album_warns_instead_of_claiming_no_changes(self, ui_source: str):
        window = _nothing_to_save_block(ui_source)
        assert "elif not tracks:" in window
        assert "No tracks found for this album" in window

    def test_no_changes_message_still_exists_as_the_final_fallback(self, ui_source: str):
        window = _nothing_to_save_block(ui_source)
        assert 'await flash("No changes were made.", "info")' in window
        # It must be the LAST branch (a real no-op), never the first.
        assert window.index("elif not tracks:") < window.index(
            'await flash("No changes were made.", "info")'
        )

    def test_the_zero_condition_consults_every_failure_counter(self, ui_source: str):
        """The guard the branch order depends on must include the failure counts.

        If ``db_failures`` / ``genre_write_failures`` were left out, a save whose
        writes were REFUSED would fall into this branch and be reported as
        "No changes were made." — the exact misreport this suite exists to
        prevent.
        """
        window = _nothing_to_save_block(ui_source)
        condition = window[: window.index(":\n")]
        for counter in (
            "updated_count == 0",
            "reverted_live_count == 0",
            "file_sync_failures == 0",
            "db_failures == 0",
            "genre_write_failures == 0",
        ):
            assert counter in condition, f"{counter} missing from the zero-check"


class TestNoCommentColumn:
    def test_tracks_table_has_no_comment_column(self):
        """Writing ``payload["comment"]`` would be silently dropped.

        ``save_to_db`` filters the payload to real columns, so a "fix" that
        assigns a comment key compiles, runs, and changes nothing.  The form
        field does not exist in the current templates either.
        """
        schema = (REPO_ROOT / "db" / "schema.py").read_text(encoding="utf-8")
        match = re.search(r'"tracks": \{(.*?)\n    \},', schema, re.S)
        assert match, "tracks column registry not found in db/schema.py"
        block = match.group(1)
        assert '"comment"' not in block, (
            "tracks gained a comment column — the album page's track_comment "
            "field can now be wired up for real"
        )

    def test_save_only_writes_known_columns(self):
        """The guard that makes an unknown payload key a no-op."""
        repo = (REPO_ROOT / "db" / "repositories" / "popularity_repository.py").read_text(
            encoding="utf-8"
        )
        assert "if k in columns and k != \"_navidrome_sync\"" in repo


class TestAlbumFieldsAreApplied:
    """The album-level values that ARE wired into the payload stay wired."""

    @pytest.mark.parametrize(
        "snippet",
        [
            'payload["release_title"] = context.release_title',
            'payload["release_year"] = int(context.release_year)',
            'payload["musicbrainz_album_mbid"] = context.album_mbid or None',
            'payload["musicbrainz_releasegroupid"] = _rg_value',
            'payload["musicbrainz_albumartistid"] = context.artist_mbid or None',
            'payload["musicbrainz_artistid"] = context.artist_mbid',
            'payload["discogs_album_id"] = context.discogs_id or None',
            'payload["musicbrainz_albumtype"] = context.album_type',
            # The FILE tag too — it is what Navidrome reads back, so a type
            # chosen on the album page must reach it or everything outside the
            # DB keeps showing the old release type.
            'payload["releasetype"] = normalize_primary_release_type(',
            'payload["writer"] = context.track_composer',
        ],
    )
    def test_field_is_written(self, album_save: str, snippet: str):
        assert snippet in album_save, f"album-level field stopped being applied: {snippet}"

    def test_original_year_is_preferred_over_edition_year(self, album_save: str):
        """``year`` is the ORIGINAL year; ``release_year`` is the edition's.

        Swapping them made every remaster claim to be the original release.
        """
        idx = album_save.index('payload["year"] = context.original_year')
        assert album_save.index('payload["year"] = context.release_year') > idx, (
            "the publication order changed — original_year must win"
        )


class TestTheMusicBrainzBackfillIsGated:
    """The reported save timeouts: two throttled MB calls ran on EVERY save.

    The backfill exists for the release picker — its values are the ones a
    newly-linked release contributes — so re-fetching the SAME release while
    only editing the type, year or genres bought nothing and cost seconds to
    tens of seconds (the shared MusicBrainz throttle sleeps for its slot, and a
    running scan owns that budget).
    """

    def test_it_only_fetches_when_the_release_changed(self):
        """The gate moved with the orchestration into the coordinator."""
        source = ALBUM_SAVE_COORDINATOR.read_text(encoding="utf-8")
        anchor = source.index("_prev_mbids = {")
        window = source[anchor: anchor + 900]

        assert "context.album_mbid != _prev_mbid" in window, (
            "the backfill no longer checks whether the release actually "
            "changed — every save would pay for two MusicBrainz calls again"
        )
        assert "asyncio.to_thread" in window, (
            "the fetch must not run on the event loop: in an async handler it "
            "stalls every other request in the worker"
        )
