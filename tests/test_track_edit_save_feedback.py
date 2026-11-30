"""Saving a track from the edit modal must SHOW it is saving and then CLOSE.

⭐⭐ THE REPORT.

    "When editing a track on the album page, this window pops up, but doesn't
     show that its saving or disappear once saving has completed."

Both halves came from the same root cause: the Save button called

    onclick="saveComprehensiveEditedTrack()"

with NO argument, so the handler's ``btn`` parameter was ``undefined``.
``buttonState.withBusy(undefined, 'Saving…', fn)`` looks harmless but
``resolveButton(null)`` returns null and ``setBusy`` no-ops — so the request ran,
the database was written, and the user saw a completely motionless button. There
was no spinner, no disabled state, and no way to tell whether the click landed.

Three separate silent paths existed and are each pinned here, because fixing only
the first would have left the others:

  1. no ``this`` on the button        -> no busy state at all
  2. unguarded ``global.buttonState`` -> throws BEFORE the save if the helper
                                         script did not load (nothing happens)
  3. unguarded ``global.toast.warning`` -> throws AFTER a successful write, so
                                         the save landed and the modal stayed
                                         open over already-saved data

⚠️ THE MODAL MUST STAY OPEN ON FAILURE. Closing it would throw away the user's
edits and force them to retype everything to retry.
"""

from __future__ import annotations

import re

import pytest


@pytest.fixture(scope="module")
def album_js() -> str:
    with open(
        r"C:\Github\Popularr\test_site\static\js\pages\album.js", encoding="utf-8"
    ) as handle:
        return handle.read()


@pytest.fixture(scope="module")
def modal_html() -> str:
    with open(
        r"C:\Github\Popularr\test_site\templates\components\modals\_track_edit.html",
        encoding="utf-8",
    ) as handle:
        return handle.read()


def _body(source: str, name: str) -> str:
    """Source of one function, from its `function name(` to the next top-level one."""
    start = source.index(f"function {name}(")
    rest = source[start:]
    match = re.search(r"\n  (?:async )?function ", rest[1:])
    return rest if not match else rest[: match.start() + 1]


class TestTheButtonPassesItself:
    def test_the_comprehensive_save_button_passes_this(self, modal_html: str) -> None:
        """⭐ THE ROOT CAUSE: no argument meant `btn === undefined`."""
        assert 'onclick="saveComprehensiveEditedTrack(this)"' in modal_html, (
            "without `this` the handler cannot show a busy state — the save ran "
            "and the button never moved"
        )

    def test_the_old_silent_call_is_gone(self, modal_html: str) -> None:
        assert 'onclick="saveComprehensiveEditedTrack()"' not in modal_html

    def test_the_quick_edit_button_passes_this_too(self, modal_html: str) -> None:
        """The SAME defect in the simple modal — it saved silently as well."""
        assert 'onclick="saveEditedTrack(this)"' in modal_html
        assert 'onclick="saveEditedTrack()"' not in modal_html

    def test_both_buttons_have_an_id_for_the_fallback(self, modal_html: str) -> None:
        """The handler resolves the button from the DOM if no argument arrives."""
        assert 'id="editTrackSaveBtn"' in modal_html
        assert 'id="simpleEditTrackSaveBtn"' in modal_html


class TestTheHandlerCannotFailSilently:
    def test_it_resolves_its_own_button(self, album_js: str) -> None:
        body = _body(album_js, "saveComprehensiveEditedTrack")
        assert "getElementById('editTrackSaveBtn')" in body, (
            "a caller that omits the argument must still get a spinner"
        )

    def test_button_state_is_looked_up_defensively(self, album_js: str) -> None:
        """Path 2: an unconditional call throws BEFORE the request.

        With button-state.js absent, `global.buttonState.withBusy(...)` raises
        TypeError, so nothing is saved and the modal stays open — the user sees
        a dead button.
        """
        body = _body(album_js, "saveComprehensiveEditedTrack")
        assert "global.buttonState && typeof global.buttonState.withBusy" in body
        assert "async (_target, _label, fn) => fn()" in body, (
            "there must be a plain-call fallback so the save still happens"
        )

    def test_toast_warning_is_guarded(self, album_js: str) -> None:
        """Path 3: an unguarded toast throws AFTER a successful write."""
        body = _body(album_js, "saveComprehensiveEditedTrack")
        assert "global.toast && global.toast.warning" in body

    def test_the_quick_edit_has_the_same_guards(self, album_js: str) -> None:
        body = _body(album_js, "saveEditedTrack")
        assert "global.buttonState && typeof global.buttonState.withBusy" in body
        assert "global.toast && global.toast.warning" in body


class TestTheModalCloses:
    def test_it_hides_the_modal_on_success(self, album_js: str) -> None:
        body = _body(album_js, "saveComprehensiveEditedTrack")
        assert "global.modal.hide('editTrackModal')" in body

    def test_it_closes_only_after_the_write_succeeded(self, album_js: str) -> None:
        """CONTROL: closing on failure would discard the user's edits.

        The close is inside `finally` but guarded by the `saved` flag, which is
        only set after the response says success.
        """
        body = _body(album_js, "saveComprehensiveEditedTrack")
        assert "if (saved)" in body, (
            "the modal must stay open on failure so the typing is not lost"
        )

    def test_the_saved_flag_is_set_after_a_successful_response(self, album_js: str) -> None:
        body = _body(album_js, "saveComprehensiveEditedTrack")
        saved_at = body.index("saved = true")
        success_check = body.index("data.success")
        assert success_check < saved_at, (
            "`saved` must be set only after the response reports success"
        )

    def test_it_reloads_so_the_row_shows_the_new_values(self, album_js: str) -> None:
        body = _body(album_js, "saveComprehensiveEditedTrack")
        assert "global.location.reload()" in body

    def test_a_failed_request_reports_and_keeps_the_modal(self, album_js: str) -> None:
        body = _body(album_js, "saveComprehensiveEditedTrack")
        # The error branch notifies and does not touch `saved`.
        catch_block = body[body.index("catch (error)") :]
        assert "notifyError" in catch_block
        assert "saved = true" not in catch_block


class TestTheEndpointReportsWhatHappened:
    def test_a_file_sync_failure_is_distinguishable(self) -> None:
        """`file_synced` is what the UI branches on — it must be a real boolean."""
        import inspect

        from routes import track_routes

        source = inspect.getsource(track_routes.api_track_update_metadata)
        assert '"file_synced": file_synced' in source
        assert "bool(sync_track_tags_to_file(track_id))" in source, (
            "a None/garbage return must not be reported as a successful sync"
        )
