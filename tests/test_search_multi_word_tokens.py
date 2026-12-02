"""Universal search must match multi-word queries across punctuation."""

from __future__ import annotations

import app  # noqa: F401 - import the package graph before route modules

from routes.misc_routes import _search_token_filter, _search_token_params


def test_hottest_100_2004_becomes_three_tokens():
    tokens, params = _search_token_params("Hottest 100 (2004)")
    assert tokens == ["hottest", "100", "2004"]
    assert params == {
        "tok0": "%hottest%",
        "tok1": "%100%",
        "tok2": "%2004%",
    }


def test_every_token_must_appear_across_the_searchable_fields():
    tokens, _ = _search_token_params("hottest 100 2004")
    clause = _search_token_filter(tokens, ["album", "artist"])
    assert clause.startswith(" OR (")
    assert clause.count(" AND ") == 2, "three tokens -> two AND joins"
    assert clause.count(":tok0") == 2, "album OR artist"
    assert ":tok1" in clause and ":tok2" in clause
