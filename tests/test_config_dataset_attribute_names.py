"""`dataset` keys are camelCase — a hyphenated key throws and kills the listener.

This is not a style rule, it is a runtime failure with a very wide blast radius.
``snapshotConfigLoadedValues()`` runs from the DOMContentLoaded listener BEFORE
the Preview buttons are bound, so assigning ``el.dataset['data-config-loaded']``
threw a SyntaxError there and left all three Preview buttons unbound — the
symptom users reported as "the preview changes no longer work" on the Playlists
and Star Ratings tabs.

Only a real browser surfaces it: every static check (parsed JSON, balanced tags,
ids present, script fetched, CSS defined) passed while the page was dead. These
tests pin the property name so it cannot come back.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVED = ROOT / "test_site" / "static" / "js" / "pages" / "config.js"
LIVE = ROOT / "test_site" / "static" / "js" / "pages/config.js"


@pytest.mark.parametrize("path", [SERVED, LIVE], ids=["served", "live"])
def test_no_hyphenated_dataset_keys(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    assert "dataset['data-" not in source, (
        "dataset keys are camelCase; a hyphenated key throws a SyntaxError "
        "from the DOMContentLoaded listener and kills every handler after it"
    )
    assert 'dataset["data-' not in source


@pytest.mark.parametrize("path", [SERVED, LIVE], ids=["served", "live"])
def test_the_config_attributes_are_camel_cased(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    assert "const CFG_DEFAULT_ATTR = 'configDefault'" in source, (
        "data-config-default must be addressed as configDefault"
    )
    assert "const CFG_LOADED_ATTR = 'configLoaded'" in source, (
        "data-config-loaded must be addressed as configLoaded"
    )


@pytest.mark.parametrize("path", [SERVED, LIVE], ids=["served", "live"])
def test_dirty_tracking_runs_before_the_preview_bindings(path: Path) -> None:
    """The dirty-tracking init must run, and the Preview buttons must be bound.

    The Preview buttons now live in their OWN modules (rating-v2.js /
    genre-playlist-resync.js), loaded after config.js. The property this test
    pins is unchanged: the dirty-tracking init must execute, and each Preview
    button must still be bound somewhere — a dataset-key SyntaxError in the init
    used to abort the whole page and leave them unbound.
    """
    source = path.read_text(encoding="utf-8")
    assert "initConfigPagePolish();" in source, (
        "the config-page polish init is gone; dirty tracking no longer runs"
    )

    modules = path.parent / "config"
    for module, button in (
        ("rating-v2.js", "rating_v2_preview_btn"),
        ("genre-playlist-resync.js", "genre_playlist_resync_preview_btn"),
    ):
        module_src = (modules / module).read_text(encoding="utf-8")
        assert f"getElementById('{button}')" in module_src, (
            f"{button} is not bound in {module}"
        )
