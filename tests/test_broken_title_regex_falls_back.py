"""A broken `exclude_title_regex` must fall back, not switch the filter off.

⭐⭐ THE REPORT.

Every scan logged:

    filters.exclude_title_regex is not a valid regex — intro/interlude exclusion
    is DISABLED until it is fixed
    pattern='(?i)(^intro$|\\x08intro$|interlude|\\\\[intro\\\\]|\\\\(intro\\\\|[untitled]))'
    error='unbalanced parenthesis at position 61'

The stored pattern is corrupted in TWO independent ways:

    \\b  (word boundary, matches "Dig Intro")
      became
    \\x08 (a literal BACKSPACE byte — matches nothing real)

    and "(intro|[untitled]))" has one ")" too many.

⚠️ WHY WARNING ALONE WAS NOT ENOUGH.

``re.search`` raised on EVERY title, so intro/interlude exclusion never ran for
that installation. Spoken-word intros and interludes carry tiny listen counts and
drag the album median down, which inflates every ordinary track's relative score
and poisons the artist baseline. The only visible symptom was wrong statistics —
there is no error anywhere, because the exception was being handled.

Falling back to the built-in pattern means a bad VALUE degrades to the default
instead of silently disabling the feature. The warning stays, because the user's
configuration is still wrong and only they can fix it.
"""

from __future__ import annotations

import pytest

from services.catalog.album_classification_service import (
    _WARNED_BAD_REGEX,
    should_exclude_track_from_stats,
)

#: Exactly the pattern from the reported log, with the escaping un-doubled.
CORRUPTED = r"(?i)(^intro$|\x08intro$|interlude|\[intro\]|\(intro\|[untitled]))"

INTROS = ["Dig Intro", "Intro", "Golden Ratio (Interlude)", "[Intro]", "(Intro)"]
REAL_SONGS = ["Back in Black", "Real Song", "Highway to Hell"]


@pytest.fixture(autouse=True)
def _clear_warning_cache():
    _WARNED_BAD_REGEX.clear()
    yield
    _WARNED_BAD_REGEX.clear()


class TestTheCorruptedPatternIsRejected:
    def test_it_really_is_invalid(self) -> None:
        """Establishes the premise: this is a broken regex, not a quirk."""
        import re

        with pytest.raises(re.error):
            re.compile(CORRUPTED)

    def test_the_default_pattern_is_valid(self) -> None:
        """CONTROL — the fallback target must itself compile."""
        import re

        from services.popularity.popularity_config import _INTRO_INTERLUDE_TITLE_RE

        re.compile(_INTRO_INTERLUDE_TITLE_RE)


class TestTheFilterKeepsWorking:
    def test_intros_are_still_excluded_despite_the_broken_value(self) -> None:
        """⭐ THE FIX: the configured value is ignored, not obeyed into failure."""
        for title in INTROS:
            assert should_exclude_track_from_stats(
                title=title, duration=200, exclude_title_regex=CORRUPTED,
                album_type="album",
            ) is True, f"{title!r} must still be excluded"

    def test_real_songs_are_still_kept(self) -> None:
        """CONTROL: the fallback must not over-match."""
        for title in REAL_SONGS:
            assert should_exclude_track_from_stats(
                title=title, duration=200, exclude_title_regex=CORRUPTED,
                album_type="album",
            ) is False, f"{title!r} must be kept"

    def test_the_fallback_matches_the_default_behaviour(self) -> None:
        """The broken value must behave EXACTLY like no value at all."""
        for title in INTROS + REAL_SONGS:
            assert should_exclude_track_from_stats(
                title=title, duration=200, exclude_title_regex=CORRUPTED,
                album_type="album",
            ) == should_exclude_track_from_stats(
                title=title, duration=200, album_type="album",
            ), title


class TestTheWarningIsStillHonest:
    def test_it_says_the_value_is_ignored_not_that_the_feature_is_off(self) -> None:
        """⚠️ THE OLD MESSAGE LIED once the fallback existed.

        "exclusion is DISABLED until it is fixed" and "your value is ignored,
        the built-in is used" describe different repair jobs. The second is true.
        """
        import inspect

        from services.catalog import album_classification_service as acs

        source = inspect.getsource(acs.warn_once_per_bad_regex)
        assert "IGNORED" in source or "ignored" in source
        assert "built-in" in source
        assert "DISABLED until it is fixed" not in source

    def test_it_still_reports_the_pattern_so_the_user_can_fix_it(self) -> None:
        import inspect

        from services.catalog import album_classification_service as acs

        source = inspect.getsource(acs.warn_once_per_bad_regex)
        assert "pattern=key" in source

    def test_it_still_warns_only_once(self) -> None:
        """CONTROL — this was compiled once per title; a warning each time would
        be hundreds of thousands of log lines."""
        assert should_exclude_track_from_stats(
            title="Intro", duration=200, exclude_title_regex=CORRUPTED,
            album_type="album",
        ) is True
        assert CORRUPTED in _WARNED_BAD_REGEX
        before = set(_WARNED_BAD_REGEX)
        should_exclude_track_from_stats(
            title="Intro", duration=200, exclude_title_regex=CORRUPTED,
            album_type="album",
        )
        assert _WARNED_BAD_REGEX == before
