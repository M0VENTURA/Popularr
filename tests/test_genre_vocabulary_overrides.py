"""Shipped vocabulary + base-versioned user overrides + effective vocabulary.

The override file used to be a full copy of the vocabulary, so a shipped update
never reached anyone with an override. These tests pin the migration layer:
the shipped file is the base, the override stores only the user's diff with a
``base_version``, and the effective vocabulary is merged on load with conflict
reporting. Legacy full overrides still load, but are reported as legacy.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from services.enrichment import genre_vocabulary as gv


SHIPPED = {
    "version": 7,
    "genres": [
        {"id": "rock", "display": "Rock", "parent": None, "specificity": 0},
        {"id": "metal", "display": "Metal", "parent": None, "specificity": 0},
        {
            "id": "heavy_metal",
            "display": "Heavy Metal",
            "parent": "metal",
            "specificity": 1,
        },
        {"id": "punk", "display": "Punk", "parent": None, "specificity": 0},
    ],
    "moods": [{"id": "dark", "display": "Dark", "family": "mood"}],
    "geography": {
        "countries": {"german": "German"},
        "regions": {"nordic": "Nordic Countries"},
    },
    "attributes": {},
    "noise_values": {"values": ["foo"]},
    "tokenizer": {},
    "evidence_policy": {},
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    shipped = tmp_path / "shipped.json"
    override = tmp_path / "override.json"
    shipped.write_text(json.dumps(SHIPPED, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(gv, "DEFAULT_VOCABULARY_PATH", str(shipped))
    monkeypatch.setattr(gv, "override_vocabulary_path", lambda: str(override))
    gv.clear_vocabulary_cache()
    yield shipped, override
    gv.clear_vocabulary_cache()


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class TestDiffOverrides:
    def test_a_diff_override_merges_with_the_shipped_base(self, env):
        _shipped, override = env
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "heavy_metal",
                            "display": "Heavy Metal",
                            "parent": "metal",
                            "specificity": 1,
                            "aliases": ["heavy metal"],
                        },
                        {
                            "id": "custom_genre",
                            "display": "Custom Genre",
                            "parent": "rock",
                            "specificity": 2,
                        },
                    ],
                    "removed_genres": ["punk"],
                    "geography": {"countries": {"german": "Deutschland"}},
                },
            },
        )

        vocab = gv.get_vocabulary()

        assert vocab.is_override is True
        assert vocab.override_format == "diff"
        assert vocab.base_version == 7
        assert vocab.shipped_version == 7
        assert vocab.conflicts == ()
        assert "custom_genre" in vocab.genres
        assert "punk" not in vocab.genres
        assert "rock" in vocab.genres, "untouched shipped genres must remain"
        assert vocab.genres["heavy_metal"].aliases == ("heavy metal",)
        assert vocab.countries["german"] == "Deutschland"

    def test_an_override_based_on_an_old_version_reports_conflicts(self, env):
        shipped, override = env
        shipped_data = copy.deepcopy(SHIPPED)
        shipped_data["version"] = 8
        shipped_data["genres"][2]["display"] = "Heavy Metal v8"
        _write(shipped, shipped_data)
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "heavy_metal",
                            "display": "Heavy Metal (user)",
                            "parent": "metal",
                            "specificity": 1,
                        }
                    ]
                },
            },
        )

        vocab = gv.get_vocabulary()

        assert vocab.base_version == 7
        assert vocab.shipped_version == 8
        assert vocab.genres["heavy_metal"].display == "Heavy Metal (user)"
        assert vocab.conflicts, "a stale base version must be reported"
        assert any("v7" in c and "v8" in c for c in vocab.conflicts)

    def test_an_invalid_diff_override_falls_back_to_shipped(self, env):
        _shipped, override = env
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "bad",
                            "display": "Bad",
                            "parent": "missing_parent",
                            "specificity": 1,
                        }
                    ]
                },
            },
        )

        vocab = gv.get_vocabulary()

        assert vocab.is_override is False
        assert vocab.override_format == "shipped"
        assert vocab.notice, "the fallback must be visible"
        assert "bad" not in vocab.genres
        assert "rock" in vocab.genres

    def test_diff_override_validation_requires_base_version(self):
        problems = gv._validate_diff_override({"overrides": {}})
        assert any("base_version" in p for p in problems)

    def test_a_corrupt_diff_override_is_repaired_and_used(self, env):
        _shipped, override = env
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "custom_genre",
                            "display": "Neue Deutsche H\u00c3\u00a4rte",
                            "parent": "rock",
                            "specificity": 2,
                        }
                    ]
                },
            },
        )

        vocab = gv.get_vocabulary()

        assert vocab.is_override is True
        assert vocab.override_format == "diff"
        assert vocab.genres["custom_genre"].display == "Neue Deutsche H\u00e4rte"
        assert vocab.notice, "a repair must be visible"


class TestLegacyFullOverrides:
    def test_a_stale_legacy_full_override_yields_to_shipped(self, env):
        shipped, override = env
        legacy = copy.deepcopy(SHIPPED)
        legacy["version"] = 6
        legacy["genres"] = [
            genre for genre in legacy["genres"] if genre["id"] != "punk"
        ]
        legacy["genres"][2]["display"] = "Heavy Metal (legacy)"
        _write(override, legacy)

        vocab = gv.get_vocabulary()

        assert vocab.is_override is False
        assert vocab.override_format == "shipped"
        assert vocab.base_version == 7
        assert vocab.shipped_version == 7
        assert vocab.genres["heavy_metal"].display == "Heavy Metal"
        assert "punk" in vocab.genres, "shipped v7 genres must take over"
        assert vocab.notice and "shipped v7 is in use" in vocab.notice
        assert any("Legacy full override" in c for c in vocab.conflicts)
        assert override.exists(), "the old override file is preserved until migrated"


class TestLegacyMigration:
    def _legacy(self, env):
        _shipped, override = env
        legacy = copy.deepcopy(SHIPPED)
        legacy["version"] = 6
        legacy["genres"] = [
            genre for genre in legacy["genres"] if genre["id"] != "punk"
        ]
        legacy["genres"][2]["display"] = "Heavy Metal (legacy)"
        legacy["genres"].append(
            {
                "id": "custom_genre",
                "display": "Custom Genre",
                "parent": "rock",
                "specificity": 2,
            }
        )
        _write(override, legacy)
        gv.clear_vocabulary_cache()
        return override

    def test_a_dry_run_reports_what_would_carry_over(self, env):
        override = self._legacy(env)
        before = override.read_text(encoding="utf-8")

        result = gv.migrate_legacy_override(write=False)

        assert result["success"] is True
        assert result["wrote"] is False
        assert result["legacy_version"] == 6
        assert result["shipped_version"] == 7
        assert result["changed"] == ["heavy_metal"]
        assert result["added"] == ["custom_genre"]
        assert override.read_text(encoding="utf-8") == before

    def test_write_migrates_to_a_diff_and_preserves_shipped_additions(self, env):
        override = self._legacy(env)

        result = gv.migrate_legacy_override(write=True)

        assert result["success"] is True
        assert result["wrote"] is True
        backup = Path(result["backup"])
        assert backup.exists(), "the legacy file must be backed up"
        saved = json.loads(override.read_text(encoding="utf-8"))
        assert gv._is_diff_override(saved)
        assert saved["base_version"] == 7

        vocab = gv.get_vocabulary()
        assert vocab.override_format == "diff"
        assert vocab.genres["heavy_metal"].display == "Heavy Metal (legacy)"
        assert "custom_genre" in vocab.genres
        assert "punk" in vocab.genres, (
            "a shipped-v7 genre the legacy file lacked must not be removed"
        )

    def test_an_already_migrated_override_is_refused(self, env):
        _shipped, override = env
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "custom_genre",
                            "display": "Custom Genre",
                            "parent": "rock",
                            "specificity": 2,
                        }
                    ]
                },
            },
        )

        result = gv.migrate_legacy_override()

        assert result["success"] is False
        assert "already a base-versioned diff" in result["error"]


class TestSavingAndReading:
    def test_save_writes_a_base_versioned_diff_not_a_full_copy(self, env):
        _shipped, override = env
        effective = copy.deepcopy(SHIPPED)
        effective["genres"] = [
            genre for genre in effective["genres"] if genre["id"] != "punk"
        ]
        effective["genres"][2]["display"] = "Heavy Metal (edited)"
        effective["genres"].append(
            {
                "id": "custom_genre",
                "display": "Custom Genre",
                "parent": "rock",
                "specificity": 2,
            }
        )

        result = gv.save_vocabulary_text(json.dumps(effective, ensure_ascii=False))

        assert result["success"] is True
        assert result["base_version"] == 7
        assert result["override_format"] == "diff"
        saved = json.loads(override.read_text(encoding="utf-8"))
        assert saved["base_version"] == 7
        assert "genres" not in saved, "the override must not be a full vocabulary copy"
        assert saved["overrides"]["removed_genres"] == ["punk"]
        changed_ids = {genre["id"] for genre in saved["overrides"]["genres"]}
        assert changed_ids == {"heavy_metal", "custom_genre"}

        vocab = gv.get_vocabulary()
        assert vocab.genres["heavy_metal"].display == "Heavy Metal (edited)"
        assert "custom_genre" in vocab.genres
        assert "punk" not in vocab.genres

    def test_read_override_text_returns_the_effective_full_vocabulary(self, env):
        _shipped, override = env
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "custom_genre",
                            "display": "Custom Genre",
                            "parent": "rock",
                            "specificity": 2,
                        }
                    ],
                    "removed_genres": ["punk"],
                },
            },
        )

        parsed = json.loads(gv.read_override_text())

        assert isinstance(parsed.get("genres"), list)
        ids = {genre["id"] for genre in parsed["genres"]}
        assert "rock" in ids
        assert "custom_genre" in ids
        assert "punk" not in ids
        assert parsed["version"] == 7

    def test_reset_removes_the_override(self, env):
        _shipped, override = env
        _write(
            override,
            {
                "base_version": 7,
                "overrides": {
                    "genres": [
                        {
                            "id": "custom_genre",
                            "display": "Custom Genre",
                            "parent": "rock",
                            "specificity": 2,
                        }
                    ]
                },
            },
        )
        assert gv.get_vocabulary().is_override is True

        result = gv.reset_vocabulary()

        assert result["success"] is True
        assert not override.exists()
        assert gv.get_vocabulary().is_override is False
