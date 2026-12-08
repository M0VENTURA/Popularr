"""Vocabulary v7: the mojibake guard, and three safe genre additions.

WHY THE P0 GUARD EXISTS
-----------------------
A genre review found a draft vocabulary (v6) whose accented text was corrupt:

    "Neue Deutsche HÃ¤rte"   U+00C3 U+00A4
    "nÃ¼ metal"              U+00C3 U+00BC
    "reggaetÃ³n"             U+00C3 U+00B3
    "no[eÃ«]l"               U+00C3 U+00AB
    "1â€“4 wochen"           U+00E2 U+20AC U+201C
    "TÃ¼rkiye", "amÃ©ricain"

``display`` is written STRAIGHT INTO FILE TAGS, so saving that file would have
corrupted every affected track's metadata, and a corrupt
``confirm_title_patterns`` regex would silently stop the Christmas confirmation
from ever matching.

That draft was never committed. v7 was rebuilt from the CLEAN v5 file, so no
corrupted byte could be inherited.

WHAT IS DELIBERATELY **NOT** IN v7
----------------------------------
Each of these reverses a decision the test suite pins as a user requirement:

* ``post_punk`` staying out of the punk family (P1.1) — and ``punk_rock``
  (P1.2). "Punk Rock is the SAME genre as Punk (one playlist)"
  (``test_genre_redundancy_cleanup.TestPunkRockMergeAndTheHardcoreSplit``).
* ``'indie'`` as an ``indie_rock`` alias (P2). Removed on purpose: "indie" is
  used loosely for indie pop, indie folk and singer-songwriters
  (``test_genre_v5_declared_rules_are_enforced.TestTheIndieAliasIsGone``).

The assertions below pin that EXCLUSION, so a future edit cannot quietly
reintroduce it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.enrichment.genre_vocabulary import (
    _MOJIBAKE_SEQUENCES,
    normalize_token,
    validate_vocabulary,
)

VOCAB_PATH = (
    Path(__file__).resolve().parents[1]
    / "services"
    / "enrichment"
    / "genre_vocabulary.json"
)


@pytest.fixture(scope="module")
def vocab():
    return json.loads(VOCAB_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def by_id(vocab):
    return {g["id"]: g for g in vocab["genres"]}


class TestTheShippedVocabularyIsClean:
    """P0: the file that ships must contain no double-decoded UTF-8."""

    def test_it_validates(self, vocab):
        assert validate_vocabulary(vocab) == []

    def test_no_mojibake_bytes_anywhere(self):
        raw = VOCAB_PATH.read_text(encoding="utf-8")
        found = [seq for seq, _ in _MOJIBAKE_SEQUENCES if seq in raw]
        assert found == [], (
            "the shipped vocabulary carries double-decoded UTF-8: "
            f"{found} — display values are written into file tags"
        )

    def test_the_accented_values_are_the_correct_composed_characters(self, by_id):
        """Each is a single code point, not two Latin-1 bytes."""
        assert by_id["neue_deutsche_haerte"]["display"] == "Neue Deutsche H\u00e4rte"
        assert "reggaet\u00f3n" in by_id["reggaeton"]["aliases"]

    def test_nu_metal_aliases_use_the_umlaut(self, by_id):
        aliases = by_id["nu_metal"]["aliases"]
        assert any("n\u00fc" in a for a in aliases), (
            "expected 'nü metal' with U+00FC, not the mojibake pair"
        )

    def test_the_en_dash_noise_values_are_real_dashes(self, vocab):
        values = vocab["noise_values"]["values"]
        assert "1\u20134 wochen" in values
        assert "5\u20138 wochen" in values

    def test_geography_uses_the_correct_turkiye(self, vocab):
        assert vocab["geography"]["countries"]["turkish"] == "T\u00fcrkiye"


class TestTheMojibakeGuard:
    """The validator must REJECT a corrupt vocabulary before it is saved."""

    @pytest.mark.parametrize(
        "corrupt, intended",
        [
            ("Neue Deutsche H\u00c3\u00a4rte", "Härte"),
            ("n\u00c3\u00bc metal", "nü metal"),
            ("reggaet\u00c3\u00b3n", "reggaetón"),
            ("T\u00c3\u00bcrkiye", "Türkiye"),
            ("am\u00c3\u00a9ricain", "américain"),
            ("1\u00e2\u20ac\u201c4 wochen", "1–4 wochen"),
        ],
    )
    def test_a_corrupt_display_is_rejected(self, corrupt, intended):
        data = {
            "genres": [
                {"id": "x", "display": corrupt, "parent": None, "specificity": 2}
            ]
        }
        problems = validate_vocabulary(data)
        assert any("mojibake" in p for p in problems), (
            f"{corrupt!r} (should be {intended!r}) was accepted; it would be "
            "written into file tags"
        )

    def test_a_corrupt_alias_is_rejected(self):
        data = {
            "genres": [
                {
                    "id": "nu_metal",
                    "display": "Nu Metal",
                    "parent": None,
                    "specificity": 2,
                    "aliases": ["n\u00c3\u00bc metal"],
                }
            ]
        }
        assert any("mojibake" in p for p in validate_vocabulary(data))

    def test_a_corrupt_regex_is_rejected(self):
        """A bad pattern silently stops a confirmation rule from matching."""
        data = {
            "genres": [
                {
                    "id": "christmas",
                    "display": "Christmas",
                    "parent": None,
                    "specificity": 1,
                    "scope": {
                        "confirm_title_patterns": ["\\bno[e\u00c3\u00ab]l\\b"]
                    },
                }
            ]
        }
        assert any("mojibake" in p for p in validate_vocabulary(data))

    def test_a_corrupt_geography_value_is_rejected(self):
        data = {
            "genres": [
                {"id": "rock", "display": "Rock", "parent": None, "specificity": 0}
            ],
            "geography": {"countries": {"turkish": "T\u00c3\u00bcrkiye"}},
        }
        assert any("mojibake" in p for p in validate_vocabulary(data))

    def test_comments_are_not_flagged(self):
        """``_comment`` is prose and is never written to a tag."""
        data = {
            "_comment": ["this note says H\u00c3\u00a4rte on purpose"],
            "genres": [
                {"id": "rock", "display": "Rock", "parent": None, "specificity": 0}
            ],
        }
        assert validate_vocabulary(data) == []

    def test_correct_accents_are_accepted(self):
        data = {
            "genres": [
                {
                    "id": "neue_deutsche_haerte",
                    "display": "Neue Deutsche H\u00e4rte",
                    "parent": None,
                    "specificity": 3,
                }
            ]
        }
        assert validate_vocabulary(data) == []


class TestTheSafeAdditions:
    """P2: three genres the review asked for that conflict with nothing."""

    def test_pirate_metal(self, by_id):
        entry = by_id["pirate_metal"]
        assert entry["display"] == "Pirate Metal"
        assert entry["parent"] == "folk_metal"
        assert entry["specificity"] == 3

    def test_symphonic_death_metal(self, by_id):
        entry = by_id["symphonic_death_metal"]
        assert entry["display"] == "Symphonic Death Metal"
        assert entry["parents"] == ["death_metal", "symphonic_metal"]
        assert entry["specificity"] == 3

    def test_melodic_thrash(self, by_id):
        entry = by_id["melodic_thrash"]
        assert entry["display"] == "Melodic Thrash"
        assert entry["parent"] == "thrash_metal"
        assert entry["specificity"] == 3

    def test_their_parents_all_exist(self, vocab, by_id):
        for gid in ("pirate_metal", "symphonic_death_metal", "melodic_thrash"):
            entry = by_id[gid]
            for parent in entry.get("parents") or (
                [entry["parent"]] if entry.get("parent") else []
            ):
                assert parent in by_id, f"{gid}: dangling parent {parent!r}"

    def test_the_version_was_bumped(self, vocab):
        assert vocab["version"] == 7


class TestTheContradictingItemsAreExcluded:
    """P1.1 / P1.2 / P2-indie reverse tested decisions. Pin their ABSENCE."""

    def test_punk_rock_is_still_the_same_genre_as_punk(self, by_id):
        """"Punk Rock is the SAME genre as Punk (one playlist)" is the decision."""
        assert "punk_rock" not in by_id
        assert "punk rock" in (by_id["punk"].get("aliases") or [])
        assert "punk-rock" in (by_id["punk"].get("aliases") or [])

    def test_post_punk_still_belongs_to_the_punk_family(self, by_id):
        assert by_id["post_punk"]["parent"] == "punk"
        assert by_id["darkwave"]["family"] == "punk"
        assert by_id["coldwave"]["family"] == "punk"

    def test_punk_still_declares_no_redundancy_list(self, by_id):
        """v5 has none; the review's list would have suppressed rock-family genres."""
        assert "redundant_with" not in by_id["punk"]

    def test_bare_indie_still_does_not_mean_indie_rock(self, by_id):
        """"indie" is used loosely for indie pop / folk / singer-songwriters."""
        assert "indie" not in (by_id["indie_rock"].get("aliases") or [])
        assert normalize_token("indie") != normalize_token("indie rock")
