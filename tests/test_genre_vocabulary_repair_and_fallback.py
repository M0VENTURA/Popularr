"""The mojibake guard must RECOVER, not just complain.

REPORTED
--------
The live ``/config/genre_vocabulary.json`` carried ten double-decoded strings:

    Neue Deutsche HÃ¤rte     nÃ¼ metal     reggaetÃ³n
    no[eÃ«]l                TÃ¼rkiye      amÃ©ricain
    1â€“4 wochen             5â€“8 wochen

The validator (correctly) rejected them — and then the loader USED THE FILE
ANYWAY, writing all ten problems as ERROR on every single load. The log shows
the same ten lines repeated for every request.

⭐ THE REQUIREMENT, verbatim from the review:

    "Define load behaviour when the guard fails: repair, or fall back to the
     shipped default with a dashboard warning — never 'no genres'."

So: try to repair in place (with a backup); if the file is STILL invalid, fall
back to the shipped default and say why. Never run on corrupt data, never end up
with an empty vocabulary.
"""

from __future__ import annotations

import json

import pytest

from services.enrichment import genre_vocabulary as gv
from services.enrichment import genre_vocabulary_repair as repair


CORRUPT = {
    "version": 6,
    "genres": [
        {"id": "ndh", "display": "Neue Deutsche H\u00c3\u00a4rte",
         "parent": None, "specificity": 3},
        {"id": "nu_metal", "display": "Nu Metal", "parent": None, "specificity": 2,
         "aliases": ["n\u00c3\u00bc metal", "n\u00c3\u00bc-metal"]},
    ],
    "geography": {"countries": {"turkish": "T\u00c3\u00bcrkiye"}},
    "noise_values": {"values": ["1\u00e2\u20ac\u201c4 wochen", "am\u00c3\u00a9ricain"]},
}


class TestTheRepairTableMatchesTheValidator:
    def test_every_guarded_sequence_has_a_repair(self):
        """⚠️ The validator and the repair must agree, or a file can be
        rejected and then "repaired" into something still rejected."""
        validator = {seq for seq, _ in gv._MOJIBAKE_SEQUENCES}
        fixer = {seq for seq, _ in repair.REPAIRS}
        assert validator <= fixer, (
            f"guarded but unrepairable: {sorted(validator - fixer)}"
        )


class TestTheRepair:
    def _write(self, tmp_path, data):
        path = tmp_path / "genre_vocabulary.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def test_it_fixes_the_reported_strings(self, tmp_path):
        path = self._write(tmp_path, CORRUPT)
        report = repair.repair_file(path)
        assert report["repaired"] is True
        fixed = json.loads(open(path, encoding="utf-8").read())

        assert fixed["genres"][0]["display"] == "Neue Deutsche H\u00e4rte"
        assert fixed["genres"][1]["aliases"][0] == "n\u00fc metal"
        assert fixed["geography"]["countries"]["turkish"] == "T\u00fcrkiye"
        assert fixed["noise_values"]["values"][0] == "1\u20134 wochen"
        assert fixed["noise_values"]["values"][1] == "am\u00e9ricain"

    def test_the_repaired_file_validates(self, tmp_path):
        path = self._write(tmp_path, CORRUPT)
        repair.repair_file(path)
        fixed = json.loads(open(path, encoding="utf-8").read())
        assert gv.validate_vocabulary(fixed) == []

    def test_it_takes_a_backup_first(self, tmp_path):
        """The repair rewrites every string; a legitimate 'Ã' would be lost."""
        path = self._write(tmp_path, CORRUPT)
        report = repair.repair_file(path)
        assert report["backup"]
        import os

        assert os.path.isfile(report["backup"])
        # The backup still holds the ORIGINAL, corrupt text.
        assert "H\u00c3\u00a4rte" in open(report["backup"], encoding="utf-8").read()

    def test_it_is_idempotent(self, tmp_path):
        path = self._write(tmp_path, CORRUPT)
        assert repair.repair_file(path)["repaired"] is True
        again = repair.repair_file(path)
        assert again["repaired"] is False
        assert again["changes"] == []

    def test_a_clean_file_is_not_touched(self, tmp_path):
        path = self._write(tmp_path, {"genres": [
            {"id": "rock", "display": "Rock", "parent": None, "specificity": 0}
        ]})
        before = open(path, encoding="utf-8").read()
        report = repair.repair_file(path)
        assert report["repaired"] is False
        assert open(path, encoding="utf-8").read() == before

    def test_dry_run_reports_without_writing(self, tmp_path):
        path = self._write(tmp_path, CORRUPT)
        before = open(path, encoding="utf-8").read()
        report = repair.repair_file(path, dry_run=True)
        assert report["changes"], "it should find the damage"
        assert report["repaired"] is False
        assert open(path, encoding="utf-8").read() == before

    def test_an_unreadable_file_is_not_rewritten(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not json", encoding="utf-8")
        report = repair.repair_file(str(path))
        assert report["repaired"] is False
        assert report["error"]
        assert path.read_text(encoding="utf-8") == "{not json"


class TestTheLoaderRecovers:
    @pytest.fixture(autouse=True)
    def _clean(self):
        gv.clear_vocabulary_cache()
        gv._LOGGED_ERROR_SETS.clear()
        yield
        gv.clear_vocabulary_cache()
        gv._LOGGED_ERROR_SETS.clear()

    def test_a_corrupt_override_is_repaired_and_used(self, tmp_path, monkeypatch):
        override = tmp_path / "genre_vocabulary.json"
        override.write_text(json.dumps(CORRUPT, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(gv, "override_vocabulary_path", lambda: str(override))

        vocab = gv.get_vocabulary()
        # It was repaired on disk, so the display is correct.
        assert vocab.genres["ndh"].display == "Neue Deutsche H\u00e4rte"
        assert vocab.notice, "a recovery must be visible, not silent"
        assert vocab.errors == ()

        on_disk = json.loads(override.read_text(encoding="utf-8"))
        assert on_disk["genres"][0]["display"] == "Neue Deutsche H\u00e4rte"

    def test_an_unrepairable_override_falls_back_to_the_shipped_default(
        self, tmp_path, monkeypatch
    ):
        """⭐ NEVER RUN ON CORRUPT DATA — and never 'no genres' either."""
        broken = {
            "genres": [
                # Not a mojibake sequence: the repair cannot fix it.
                {"id": "rock", "display": "Rock", "parent": "does_not_exist",
                 "specificity": 0}
            ]
        }
        override = tmp_path / "genre_vocabulary.json"
        override.write_text(json.dumps(broken), encoding="utf-8")
        monkeypatch.setattr(gv, "override_vocabulary_path", lambda: str(override))

        vocab = gv.get_vocabulary()
        assert vocab.genres, "the library must never end up with no genres"
        assert vocab.is_override is False, "it fell back to the default"
        assert "rock" in vocab.genres
        assert vocab.notice, "the fallback must be explained"

    def test_the_shipped_default_still_loads_normally(self):
        gv.clear_vocabulary_cache()
        vocab = gv.get_vocabulary()
        assert len(vocab.genres) > 100
        assert vocab.errors == ()


class TestLoggingIsNotSpam:
    @pytest.fixture(autouse=True)
    def _clean(self):
        gv.clear_vocabulary_cache()
        gv._LOGGED_ERROR_SETS.clear()
        yield
        gv.clear_vocabulary_cache()
        gv._LOGGED_ERROR_SETS.clear()

    def test_the_same_problem_set_is_logged_once(self):
        """⚠️ The reported spam: ten ERROR lines per load, on every request."""
        gv._LOGGED_ERROR_SETS.clear()
        errors = ["problem one", "problem two"]
        gv._log_validation_errors_once("/config/x.json", errors)
        gv._log_validation_errors_once("/config/x.json", errors)
        assert len(gv._LOGGED_ERROR_SETS) == 1

    def test_a_different_path_is_logged_again(self):
        gv._LOGGED_ERROR_SETS.clear()
        gv._log_validation_errors_once("/config/x.json", ["p"])
        gv._log_validation_errors_once("/config/y.json", ["p"])
        assert len(gv._LOGGED_ERROR_SETS) == 2
