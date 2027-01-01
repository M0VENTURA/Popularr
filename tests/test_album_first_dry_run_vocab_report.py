"""Vocabulary transparency sections in the album-first dry run."""

from __future__ import annotations

import csv

from services.enrichment import genre_audit
from services.enrichment.genre_vocabulary import get_vocabulary
from tools import album_first_dry_run as dry


def _vocab():
    return get_vocabulary()


def test_specific_loss_rows_include_specificity_and_family():
    vocab = _vocab()
    rows = genre_audit.specific_loss_rows(
        {"discogs": ["Traditional Doom Metal"], "musicbrainz": ["Doom Metal"]},
        {"doom_metal"},
        vocab,
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["child"] == "traditional_doom_metal"
    assert row["parent"] == "doom_metal"
    assert row["child_specificity"] > row["parent_specificity"]
    assert row["child_family"]
    assert row["parent_family"]


def test_root_pressure_reports_covered_by_children():
    vocab = _vocab()
    rows = genre_audit.root_pressure_rows(
        {"discogs": ["Rock"]}, {"hard_rock"}, vocab
    )
    assert len(rows) == 1
    assert rows[0]["covered_by"] == ["hard_rock"]


def test_dry_run_report_includes_vocabulary_transparency(tmp_path, capsys):
    path = tmp_path / "report.csv"
    header = [
        "id", "artist", "album_artist", "album", "title", "is_live",
        "genres", "musicbrainz_genres", "listenbrainz_genres", "lastfm_tags",
        "discogs_genres", "wikidata_genres", "audiodb_genres", "manual_genres",
    ]
    rows = [
        ["t1", "Probe", "Probe", "Album One", "Song A", "0",
         "Pop", '["Heavy Metal"]', '["Metal", "Heavy Metal"]', "", '["Metal"]', "", "", '["Not A Genre Xyz"]'],
        ["t2", "Probe", "Probe", "Album One", "Song B", "0",
         "Pop", '["Heavy Metal"]', '["Metal", "Heavy Metal"]', "", '["Metal"]', "", "", ""],
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)

    dry.main(["--csv", str(path)])
    out = capsys.readouterr().out
    for marker in (
        "VOCABULARY",
        "CLASSIFICATION FUNNEL (raw provider values)",
        "RESOLUTION RULE TRACE",
        "SPECIFICITY TREND BY APPROVAL CLASS",
        "FAMILY TRANSITIONS",
        "top root values (specificity-0)",
    ):
        assert marker in out, marker
    assert "Not A Genre Xyz" in out
    assert "version v7" in out or "version v" in out
    assert "folded" in out
    assert "demoted" in out


def _run_csv(tmp_path, capsys, rows):
    path = tmp_path / "report.csv"
    header = [
        "id", "artist", "album_artist", "album", "title", "is_live",
        "genres", "musicbrainz_genres", "listenbrainz_genres", "lastfm_tags",
        "discogs_genres", "wikidata_genres", "audiodb_genres", "manual_genres",
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    dry.main(["--csv", str(path)])
    return capsys.readouterr().out


def test_monster_magnet_fixture_accepts_stoner_rock(tmp_path, capsys):
    out = _run_csv(
        tmp_path,
        capsys,
        [
            ["t1", "Monster Magnet", "Monster Magnet", "Last Patrol", "Track 1",
             "0", "Stoner Rock", '["Stoner Rock"]', '["Stoner Rock"]', "",
             '["Stoner Rock"]', "", "", ""],
        ],
    )
    line = next(
        (l for l in out.splitlines() if "monster magnet" in l.lower()), ""
    )
    assert line, out
    assert "stoner_rock" in line and "OK" in line, line


def test_a_fixture_target_no_source_names_explains_that_it_cannot_be_derived(
    tmp_path, capsys
):
    # Only hard rock is named: stoner_rock is never named and cannot be derived.
    out = _run_csv(
        tmp_path,
        capsys,
        [
            ["t1", "Monster Magnet", "Monster Magnet", "Dopes to Infinity", "Track 1",
             "0", "Hard Rock", '["Hard Rock"]', '["Hard Rock"]', "",
             '["Hard Rock"]', "", "", ""],
        ],
    )
    assert "monster magnet" in out.lower()
    assert "never named by a source" in out
    assert "cannot be derived" in out


def test_the_funnel_splits_compound_provider_values_like_the_pipeline(
    tmp_path, capsys
):
    """The funnel used to classify the RAW value, calling resolved compounds unknown."""
    out = _run_csv(
        tmp_path,
        capsys,
        [
            ["t1", "Probe", "Probe", "Album One", "Song A", "0", "",
             '["alternative/indie rock"]', '["alternative/indie rock"]', "",
             '["alternative/indie rock"]', "", "", '["Zzz Unknown Genre"]'],
        ],
    )
    assert "alternative/indie rock" not in out, (
        "a compound value the selector resolves must not be reported unknown"
    )
    assert "Zzz Unknown Genre" in out, "a genuinely unknown value is still reported"


class TestScanSheetLoadingBanner:
    def test_loading_banner_wired_into_scan_sheet(self):
        js = "test_site/static/js/ui/scan-modal.js"
        css = "test_site/static/css/popularr.css"
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        js_text = (root / js).read_text(encoding="utf-8")
        css_text = (root / css).read_text(encoding="utf-8")
        assert "scan-run-banner" in js_text
        assert "showRunBanner(type, 'checking')" in js_text
        assert "showRunBanner(type, 'starting')" in js_text
        assert ".scan-run-banner" in css_text
        assert ".scan-run-banner .spinner-border" in css_text or ".scan-run-spinner" in css_text
