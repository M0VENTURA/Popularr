"""An invalid regex must be REFUSED at save time, with a usable reason.

⭐⭐ WHY THIS EXISTS ON TOP OF THE READ-SIDE FALLBACK.

A reported installation had ``filters.exclude_title_regex`` stored as

    (?i)(^intro$|\\x08intro$|interlude|\\[intro\\]|\\(intro\\|[untitled]))

corrupted twice: ``\\b`` (word boundary) had been round-tripped into a literal
``\\x08`` BACKSPACE, and the parentheses do not balance. ``re.search`` raised on
EVERY title, so intro/interlude exclusion silently never ran — dragging the album
median down and inflating every ordinary track's score, with no error anywhere.

The classifier now falls back to the built-in pattern, so the wrong value cannot
break a scan. But that only HIDES the mistake: the stored value is still wrong
and the user has no way to discover it. Validating on save is what turns a silent
wrong result into something the config page can report — with the position of the
error and the field name.

⚠️ AND IT MUST REPORT 400, NOT 500.

``save_config`` can only answer True/False, so an invalid regex used to render a
bare "Failed to save config" — indistinguishable from a disk or permissions
error.
"""

from __future__ import annotations

import pytest

from helpers.config_helpers import (
    save_config,
    validate_config_before_save,
)

#: Exactly the pattern from the reported log, un-doubled.
CORRUPTED = r"(?i)(^intro$|\x08intro$|interlude|\[intro\]|\(intro\|[untitled]))"

#: An arbitrary invalid pattern: NOT the known legacy corruption, so it must
#: still be refused rather than silently repaired.
INVALID = r"(?i)(^intro$|unclosed"

#: The documented default.
GOOD = r"(?i)(^intro$|\bintro$|interlude|\[intro\]|\(intro\))"


class TestTheCorruptedValueIsRepaired:
    def test_it_is_repaired_instead_of_blocking_the_save(self) -> None:
        data = {"filters": {"exclude_title_regex": CORRUPTED}}
        assert validate_config_before_save(data) is None
        assert data["filters"]["exclude_title_regex"] == GOOD, (
            "the legacy corrupt default must become the usable built-in pattern"
        )

    def test_an_unrelated_change_can_still_be_saved(self, tmp_path, monkeypatch) -> None:
        import helpers.config_helpers as ch

        target = tmp_path / "config.yaml"
        monkeypatch.setattr(ch, "_CONFIG_PATH", str(target))
        monkeypatch.setattr(ch, "clear_config_cache", lambda: None)

        data = {
            "api_integrations": {"lastfm": {"enabled": False}},
            "filters": {"exclude_title_regex": CORRUPTED},
        }
        assert ch.save_config(data) is True
        text = target.read_text(encoding="utf-8")
        assert "enabled: false" in text.lower()
        assert "untitled" not in text


class TestArbitraryInvalidValuesAreRefused:
    def test_it_is_rejected(self) -> None:
        message = validate_config_before_save(
            {"filters": {"exclude_title_regex": INVALID}}
        )
        assert message, "an unbalanced pattern must not be saveable"

    def test_the_message_names_the_field(self) -> None:
        message = validate_config_before_save(
            {"filters": {"exclude_title_regex": INVALID}}
        )
        assert "filters.exclude_title_regex" in message

    def test_the_message_says_where_the_error_is(self) -> None:
        """⚠️ No position means the user is hunting through a regex by eye."""
        message = validate_config_before_save(
            {"filters": {"exclude_title_regex": INVALID}}
        )
        assert "position" in message.lower() or "parenthesis" in message.lower()

    def test_it_says_what_to_do(self) -> None:
        message = validate_config_before_save(
            {"filters": {"exclude_title_regex": INVALID}}
        )
        lowered = message.lower()
        assert "fix" in lowered or "clear" in lowered


class TestValidValuesAreAccepted:
    def test_the_default_pattern_is_accepted(self) -> None:
        assert validate_config_before_save(
            {"filters": {"exclude_title_regex": GOOD}}
        ) is None

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_empty_means_use_the_built_in_default(self, value: str | None) -> None:
        """CONTROL — blank is a legitimate way to say "use the default"."""
        assert validate_config_before_save(
            {"filters": {"exclude_title_regex": value}}
        ) is None

    def test_no_filters_section_is_fine(self) -> None:
        assert validate_config_before_save({}) is None
        assert validate_config_before_save({"popularity": {"track_timeout_seconds": 30}}) is None

    def test_a_non_dict_filters_section_is_not_our_problem(self) -> None:
        """CONTROL: a malformed section is the schema's job, not this one's."""
        assert validate_config_before_save({"filters": "not a dict"}) is None


class TestSaveConfigRefuses:
    def test_an_invalid_regex_does_not_reach_the_file(self, tmp_path, monkeypatch) -> None:
        """⭐ THE POINT: a bad value must not be WRITTEN, only warned about."""
        import helpers.config_helpers as ch

        target = tmp_path / "config.yaml"
        monkeypatch.setattr(ch, "_CONFIG_PATH", str(target))
        monkeypatch.setattr(ch, "clear_config_cache", lambda: None)

        ok = save_config({"filters": {"exclude_title_regex": INVALID}})

        assert ok is False
        assert not target.exists(), "a refused save must not create the file"

    def test_a_valid_regex_does_reach_the_file(self, tmp_path, monkeypatch) -> None:
        """CONTROL — the happy path still writes."""
        import helpers.config_helpers as ch

        target = tmp_path / "config.yaml"
        monkeypatch.setattr(ch, "_CONFIG_PATH", str(target))
        monkeypatch.setattr(ch, "clear_config_cache", lambda: None)

        ok = save_config({"filters": {"exclude_title_regex": GOOD}})

        assert ok is True
        assert target.exists()
        assert "exclude_title_regex" in target.read_text(encoding="utf-8")


class TestTheRouteReportsIt:
    def test_the_route_validates_before_saving(self) -> None:
        """The user must see WHY, not a generic "Failed to save config"."""
        import inspect

        from routes import ui_routes

        source = inspect.getsource(ui_routes)
        assert "validate_config_before_save" in source

    def test_it_returns_400_not_500(self) -> None:
        """400 = the request was malformed. 500 = the server broke.

        A bad regex is the caller's mistake, and the message is only useful if it
        reaches the page rather than being reported as a server error.
        """
        import inspect

        from routes import ui_routes

        source = inspect.getsource(ui_routes)
        start = source.index("validate_config_before_save(data)")
        block = source[start: start + 400]
        assert "400" in block, "an invalid regex is a client error, not a 500"
        assert '"error": _invalid' in block or "'error': _invalid" in block
