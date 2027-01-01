"""Boot-time auto-migration of a stale legacy genre-vocabulary override.

A legacy FULL override whose version differs from the shipped vocabulary is
ignored by the loader and reported as a conflict — its edits stay inactive
until someone runs ``tools/migrate_genre_vocabulary_override.py``. Startup now
does it automatically (``auto_migrate_legacy_override``, called from
``db.bootstrap`` and the leader's app-services init), so the override's edits
ship on the next start with the legacy file backed up first.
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
        {"id": "heavy_metal", "display": "Heavy Metal", "parent": "metal", "specificity": 1},
        {"id": "punk", "display": "Punk", "parent": None, "specificity": 0},
    ],
    "moods": [{"id": "dark", "display": "Dark", "family": "mood"}],
    "geography": {"countries": {}, "regions": {}},
    "attributes": {},
    "noise_values": {"values": []},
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


def _write_legacy(override: Path) -> None:
    legacy = copy.deepcopy(SHIPPED)
    legacy["version"] = 6
    legacy["genres"] = [g for g in legacy["genres"] if g["id"] != "punk"]
    legacy["genres"][2]["display"] = "Heavy Metal (legacy)"
    legacy["genres"].append(
        {
            "id": "custom_genre",
            "display": "Custom Genre",
            "parent": "rock",
            "specificity": 2,
        }
    )
    override.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")


class TestAutoMigrateLegacyOverride:
    def test_a_stale_legacy_override_is_migrated_and_active(self, env):
        _shipped, override = env
        _write_legacy(override)
        assert gv.get_vocabulary().override_format == "shipped"

        result = gv.auto_migrate_legacy_override()

        assert result["success"] is True
        assert result["migrated"] is True
        assert result["wrote"] is True
        assert result["changed"] == ["heavy_metal"]
        assert result["added"] == ["custom_genre"]
        assert Path(result["backup"]).exists(), "the legacy file must be backed up"

        saved = json.loads(override.read_text(encoding="utf-8"))
        assert gv._is_diff_override(saved)
        assert saved["base_version"] == 7

        vocab = gv.get_vocabulary()
        assert vocab.override_format == "diff"
        assert vocab.conflicts == ()
        assert vocab.genres["heavy_metal"].display == "Heavy Metal (legacy)"
        assert "custom_genre" in vocab.genres
        assert "punk" in vocab.genres, "shipped additions must not be removed"

    def test_a_second_run_is_a_no_op(self, env):
        _shipped, override = env
        _write_legacy(override)

        assert gv.auto_migrate_legacy_override()["migrated"] is True
        again = gv.auto_migrate_legacy_override()

        assert again["success"] is True
        assert again["migrated"] is False
        assert "already a diff" in again["reason"]

    def test_no_override_file_is_a_no_op(self, env):
        result = gv.auto_migrate_legacy_override()

        assert result["success"] is True
        assert result["migrated"] is False
        assert "no override" in result["reason"]

    def test_a_same_version_legacy_override_is_left_alone(self, env):
        _shipped, override = env
        same = copy.deepcopy(SHIPPED)
        override.write_text(json.dumps(same, ensure_ascii=False), encoding="utf-8")

        result = gv.auto_migrate_legacy_override()

        assert result["success"] is True
        assert result["migrated"] is False
        assert "matches shipped" in result["reason"]

    def test_an_unreadable_override_never_raises(self, env):
        _shipped, override = env
        override.write_text("{not json", encoding="utf-8")

        result = gv.auto_migrate_legacy_override()

        assert result["success"] is False
        assert result["migrated"] is False
        assert "unreadable" in result["error"]


class TestStartupWiring:
    def test_db_bootstrap_runs_the_auto_migration(self, monkeypatch):
        import db.bootstrap as boot
        from services.enrichment import genre_vocabulary as gv_mod

        calls: list[bool] = []

        def _fake():
            calls.append(True)
            return {"success": True, "migrated": False, "reason": "no override file"}

        monkeypatch.setattr(gv_mod, "auto_migrate_legacy_override", _fake)
        boot._auto_migrate_genre_vocabulary_override_at_boot()
        assert calls == [True]

    def test_db_bootstrap_wiring_is_called_from_startup(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "db" / "bootstrap.py").read_text(encoding="utf-8")
        assert src.count("_auto_migrate_genre_vocabulary_override_at_boot()") >= 3, (
            "the helper must be defined and called from both startup paths"
        )

    def test_task_manager_runs_the_auto_migration(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "helpers" / "task_manager.py").read_text(encoding="utf-8")
        assert "auto_migrate_legacy_override" in src
