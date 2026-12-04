"""Build Phase 5 audits from a rating-v2 comparison CSV.

This is read-only: it consumes an exported comparison and never touches the
database. It intentionally marks invariants that the comparison cannot prove as
NOT_EVALUABLE instead of silently claiming success.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value or "").strip()))
    except (TypeError, ValueError):
        return default


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _diagnostic(row: dict[str, Any]) -> str:
    return _norm(row.get("Diagnostic") or row.get("diagnostic")).upper()


def _reason(row: dict[str, Any]) -> str:
    return _norm(row.get("Reason") or row.get("reason")).upper()


def _preserved(row: dict[str, Any]) -> bool:
    diag = _diagnostic(row)
    return diag in {"NO_LB_DATA", "LOW_LB_COVERAGE"}


def _high(row: dict[str, Any]) -> bool:
    return _norm(row.get("Single Confidence") or row.get("single_confidence")).casefold() == "high"


def _v2(row: dict[str, Any]) -> int:
    return _int(row.get("V2 Stars") or row.get("v2_stars"))


def _current(row: dict[str, Any]) -> int:
    return _int(row.get("Current Stars") or row.get("current_stars"))


def _delta(row: dict[str, Any]) -> int:
    raw = row.get("Delta") or row.get("delta")
    if str(raw or "").strip() != "":
        return _int(raw)
    return _v2(row) - _current(row)


def _primary_artist(value: Any) -> str:
    text = _norm(value)
    return re.split(r"\s+(?:feat\.?|featuring)\s+", text, maxsplit=1, flags=re.I)[0]


def _write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _reason_bucket(row: dict[str, Any]) -> str:
    reason = _reason(row)
    if "UPPER_TIER_CAP" in reason:
        return "UPPER_TIER_CAP"
    if "SINGLE_ARTIST_COMPILATION_BASE" in reason:
        return "SINGLE_ARTIST_COMPILATION_BASE"
    if "DEEP_CUT_DISPLACEMENT" in reason:
        return "DEEP_CUT_DISPLACEMENT"
    if "VERSION_COLLISION" in reason:
        return "LB_VERSION_COLLISION"
    if "HYSTERESIS" in reason:
        return "HYSTERESIS"
    return "OTHER"


def build(rows: list[dict[str, Any]], out: Path) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    total = len(rows)
    current = Counter(_current(row) for row in rows)
    target = Counter(_v2(row) for row in rows)
    deltas = Counter(_delta(row) for row in rows)
    reason_counts = Counter(_reason(row) for row in rows)
    diagnostic_counts = Counter(_diagnostic(row) for row in rows)
    single_counts = Counter(
        _norm(row.get("Single Confidence") or row.get("single_confidence")).casefold()
        for row in rows
    )

    high_below = [
        row for row in rows
        if _high(row) and _v2(row) < 4 and not _preserved(row)
    ]
    high_audit = []
    for row in high_below:
        bucket = _reason_bucket(row)
        high_audit.append({
            "Artist": row.get("Artist"),
            "Album": row.get("Album"),
            "Track": row.get("Track"),
            "Current Stars": _current(row),
            "V2 Stars": _v2(row),
            "Delta": _delta(row),
            "Reason": row.get("Reason"),
            "Diagnostic": row.get("Diagnostic"),
            "Reason Bucket": bucket,
            "Cap/exception visible": "NO",
            "Canonical match status": (
                "UNMATCHED_FALLBACK" if bucket == "SINGLE_ARTIST_COMPILATION_BASE"
                else "NOT_EXPORTED"
            ),
            "Review priority": (
                "HIGH" if bucket == "SINGLE_ARTIST_COMPILATION_BASE" else "NORMAL"
            ),
        })
    _write_csv(
        out / "high-singles-below-4.csv", high_audit,
        ["Artist", "Album", "Track", "Current Stars", "V2 Stars", "Delta",
         "Reason", "Diagnostic", "Reason Bucket", "Cap/exception visible",
         "Canonical match status", "Review priority"],
    )

    large = [row for row in rows if abs(_delta(row)) >= 2]
    large_audit = []
    for row in large:
        large_audit.append({
            "Artist": row.get("Artist"),
            "Album": row.get("Album"),
            "Track": row.get("Track"),
            "Current Stars": _current(row),
            "V2 Stars": _v2(row),
            "Delta": _delta(row),
            "V2 Base Stars": row.get("V2 Base Stars"),
            "Reason": row.get("Reason"),
            "Diagnostic": row.get("Diagnostic"),
            "Single Confidence": row.get("Single Confidence"),
            "rating confidence": "NOT_EXPORTED",
            "material evidence change": "NOT_EXPORTED",
            "auto_apply_allowed": "BLOCKED_PENDING_FULL_EXPORT",
            "first V2 observation": "NOT_EXPORTED",
            "identity correction": "NOT_EXPORTED",
            "single-class upgrade": "NOT_EXPORTED",
            "collision resolution": "NOT_EXPORTED",
            "LB refresh percentage": "NOT_EXPORTED",
        })
    _write_csv(
        out / "large-delta-audit.csv", large_audit,
        ["Artist", "Album", "Track", "Current Stars", "V2 Stars", "Delta",
         "V2 Base Stars", "Reason", "Diagnostic", "Single Confidence",
         "rating confidence", "material evidence change", "auto_apply_allowed",
         "first V2 observation", "identity correction", "single-class upgrade",
         "collision resolution", "LB refresh percentage"],
    )

    # Album audit from the CSV's committed star outputs. Core-album truth is not
    # in the comparison, so cap compliance is reported as NOT_EVALUABLE.
    albums: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        albums[(_primary_artist(row.get("Artist")), _norm(row.get("Album")))].append(row)
    album_audit = []
    for (artist, album), tracks in sorted(albums.items()):
        five = sum(1 for row in tracks if _v2(row) == 5)
        four = sum(1 for row in tracks if _v2(row) == 4)
        album_audit.append({
            "Artist": artist,
            "Album": album,
            "Exported Tracks": len(tracks),
            "V2 5star": five,
            "V2 4star": four,
            "V2 4plus": five + four,
            "Cap status": (
                "NOT_EVALUABLE_NO_CORE_OR_EXCEPTION_FIELDS"
                if five + four > 8 else "WITHIN_EXPORTED_BOUND"
            ),
            "Exception consumed": "NOT_EXPORTED",
            "Duplicate canonical": "NOT_EXPORTED",
            "Non-studio core": "NOT_EXPORTED",
        })
    _write_csv(
        out / "album-cap-audit.csv", album_audit,
        ["Artist", "Album", "Exported Tracks", "V2 5star", "V2 4star",
         "V2 4plus", "Cap status", "Exception consumed", "Duplicate canonical",
         "Non-studio core"],
    )

    # Singles: every calculated HIGH single and the compilation fallback cohort.
    compilation = [
        row for row in rows
        if "SINGLE_ARTIST_COMPILATION_BASE" in _reason(row)
    ]
    _write_csv(
        out / "single-audit.csv",
        [{
            "Artist": row.get("Artist"), "Album": row.get("Album"),
            "Track": row.get("Track"), "Current Stars": _current(row),
            "V2 Stars": _v2(row), "Delta": _delta(row),
            "Single Confidence": row.get("Single Confidence"),
            "5star Route": row.get("5★ Route") or row.get("5* Route"),
            "Reason": row.get("Reason"), "Diagnostic": row.get("Diagnostic"),
            "canonical_match_status": "UNMATCHED_FALLBACK",
            "canonical_match_confidence": "NOT_EXPORTED",
            "fallback_reason": "SINGLE_ARTIST_COMPILATION_BASE",
        } for row in compilation],
        ["Artist", "Album", "Track", "Current Stars", "V2 Stars", "Delta",
         "Single Confidence", "5star Route", "Reason", "Diagnostic",
         "canonical_match_status", "canonical_match_confidence",
         "fallback_reason"],
    )

    small = []
    for row in rows:
        if (_v2(row) == 5 and not _preserved(row)
                and _int(row.get("Catalogue Size"), 9999) < 8):
            album = _norm(row.get("Album"))
            route = _norm(row.get("5★ Route") or row.get("5* Route"))
            is_va = bool(re.search(
                r"100 greatest|now that'?s what i call|compilation|various artists|"
                r"\bhits\b|triple j|spotify|mtv|soundtrack|music from|collection|"
                r"tribute|hottest 100|alternative 90s|nu metal for|metal christmas|"
                r"anger management|energy booster|women of|heavy workout|hard rock|"
                r"metalcore classics|metal essentials|skatepark|the pit|"
                r"northern spirits|epic and melodic|handpicked|alternative nation|"
                r"hardest 100|power and the passion",
                album, re.I,
            )) or route.startswith("VA_")
            small.append({
                "Artist": row.get("Artist"), "Album": row.get("Album"),
                "Track": row.get("Track"),
                "Catalogue Size": row.get("Catalogue Size"),
                "5star Route": row.get("5★ Route") or row.get("5* Route"),
                "Reason": row.get("Reason"),
                "VA": "yes" if is_va else "no",
                "Route independent of CATALOGUE_STANDOUT_ONLY": (
                    "NO" if "CATALOGUE_STANDOUT_ONLY" in _reason(row)
                    else "YES_OR_NOT_APPLICABLE"
                ),
            })
    _write_csv(
        out / "small-catalogue-5star.csv", small,
        ["Artist", "Album", "Track", "Catalogue Size", "5star Route", "Reason",
         "VA", "Route independent of CATALOGUE_STANDOUT_ONLY"],
    )

    medium_base5 = [
        row for row in rows
        if _norm(row.get("Single Confidence")).casefold() == "medium"
        and _v2(row) == 5 and not _preserved(row)
        and "BASE_5" in _norm(row.get("5★ Route") or row.get("5* Route"))
    ]
    _write_csv(
        out / "medium-base5.csv",
        [{
            "Artist": row.get("Artist"), "Album": row.get("Album"),
            "Track": row.get("Track"), "Current Stars": _current(row),
            "V2 Stars": _v2(row), "Delta": _delta(row),
            "Single Confidence": row.get("Single Confidence"),
            "5star Route": row.get("5★ Route") or row.get("5* Route"),
            "Reason": row.get("Reason"), "Diagnostic": row.get("Diagnostic"),
        } for row in medium_base5],
        ["Artist", "Album", "Track", "Current Stars", "V2 Stars", "Delta",
         "Single Confidence", "5star Route", "Reason", "Diagnostic"],
    )

    rashomon = [
        row for row in rows
        if _norm(row.get("Album")).casefold() == "rashomon"
        and "ibaraki" in _primary_artist(row.get("Artist")).casefold()
    ]
    _write_csv(
        out / "rashomon-audit.csv",
        [{
            "Artist": row.get("Artist"), "Album": row.get("Album"),
            "Track": row.get("Track"), "Current Stars": _current(row),
            "V2 Stars": _v2(row), "Delta": _delta(row),
            "5star Route": row.get("5★ Route") or row.get("5* Route"),
            "Reason": row.get("Reason"), "Diagnostic": row.get("Diagnostic"),
            "cap_exception_consumed": "NOT_EXPORTED",
            "core_track": "NOT_EXPORTED",
            "version_class": "NOT_EXPORTED",
        } for row in rashomon],
        ["Artist", "Album", "Track", "Current Stars", "V2 Stars", "Delta",
         "5star Route", "Reason", "Diagnostic", "cap_exception_consumed",
         "core_track", "version_class"],
    )

    canonical_duplicates = {
        "status": "NOT_EVALUABLE",
        "reason": "comparison CSV has no canonical_song_id",
        "rows": [],
    }
    (out / "canonical-duplicates.json").write_text(
        json.dumps(canonical_duplicates, indent=2), encoding="utf-8"
    )
    core_album = {
        "status": "NOT_EVALUABLE",
        "reason": (
            "comparison CSV has no is_core_track, version_class, album tier, "
            "cap ceiling or exception fields"
        ),
        "violations": [],
    }
    (out / "core-album-violations.json").write_text(
        json.dumps(core_album, indent=2), encoding="utf-8"
    )
    suppressed = {
        "status": "NOT_EVALUABLE",
        "reason": (
            "comparison CSV has no committed final genres, parent/child evidence "
            "or genre suppression provenance"
        ),
        "rows": [],
    }
    (out / "suppressed-subgenre-retention.json").write_text(
        json.dumps(suppressed, indent=2), encoding="utf-8"
    )
    shadow = {
        "status": "BLOCKED",
        "reason": (
            "playlist shadow audit requires the production database and verified "
            "playlist membership; comparison CSV has no playlist data"
        ),
        "invariants": {
            "below_4star": None,
            "lower_star_selected": None,
            "canonical_duplicates": None,
            "artist_cap_violations": None,
            "marker_leakage": None,
        },
    }
    (out / "playlist-shadow-audit.json").write_text(
        json.dumps(shadow, indent=2), encoding="utf-8"
    )

    live_five = [
        row for row in rows if _v2(row) == 5 and (
            "LIVE" in _reason(row) or "LIVE" in _diagnostic(row)
        )
    ]
    medium_five = [
        row for row in rows
        if _norm(row.get("Single Confidence")).casefold() == "medium"
        and _v2(row) == 5 and not _preserved(row)
    ]
    medium_routes = Counter(
        _norm(row.get("5★ Route") or row.get("5* Route") or "UNKNOWN")
        for row in medium_five
    )
    invariant = {
        "source": "rating-v2-comparison.csv",
        "total_tracks": total,
        "live_5star_count": len(live_five),
        "medium_5star_calculated_count": len(medium_five),
        "medium_5star_routes": dict(medium_routes),
        "high_singles_below_4star": len(high_below),
        "high_singles_below_4star_by_reason": dict(
            Counter(_reason_bucket(row) for row in high_below)
        ),
        "large_delta_count": len(large),
        "large_delta_by_bucket": dict(
            Counter("PROMOTION" if _delta(row) > 0 else "DEMOTION" for row in large)
        ),
        "small_catalogue_5star_count": len(small),
        "small_catalogue_5star_non_va_count": sum(
            1 for row in small if row["VA"] == "no"
        ),
        "medium_base5_count": len(medium_base5),
        "rashomon_tracks": len(rashomon),
        "rashomon_cap_exception_consumed": "NOT_EXPORTED",
        "canonical_duplicates": "NOT_EVALUABLE",
        "core_album_violations": "NOT_EVALUABLE",
        "suppressed_subgenre_retention": "NOT_EVALUABLE",
        "shadow_playlist_invariants": "BLOCKED",
        "canonical_duplicate": "NOT_EVALUABLE_COMPARISON_LACKS_CANONICAL_IDS",
        "artist_cap_violations": "NOT_EVALUABLE_COMPARISON_LACKS_CAP_FIELDS",
        "core_genre_marker_leakage": "NOT_EVALUABLE_COMPARISON_LACKS_GENRES",
        "playlists_below_4star": "NOT_EVALUABLE_NO_PLAYLIST_DATA",
        "hard_invariant_status": "BLOCKED_PENDING_FULL_PHASE5_EXPORT",
    }
    (out / "invariant-report.json").write_text(
        json.dumps(invariant, indent=2), encoding="utf-8"
    )

    report = {
        "total_tracks": total,
        "current_distribution": {str(k): current[k] for k in range(6)},
        "v2_distribution": {str(k): target[k] for k in range(6)},
        "delta_distribution": {str(k): deltas[k] for k in sorted(deltas)},
        "changed_tracks": sum(v for k, v in deltas.items() if k),
        "reason_top": dict(reason_counts.most_common(20)),
        "diagnostic_counts": dict(diagnostic_counts),
        "single_confidence_counts": dict(single_counts),
        "legacy_frozen_migrated": diagnostic_counts.get("LEGACY_FROZEN_MIGRATED", 0),
        "high_singles_below4": len(high_below),
        "compilation_base_cases": len(compilation),
        "large_delta_cases": len(large),
        "medium_base5_count": len(medium_base5),
        "rashomon_tracks": len(rashomon),
        "rashomon_cap_exception_consumed": "NOT_EXPORTED",
        "canonical_duplicates": "NOT_EVALUABLE",
        "core_album_violations": "NOT_EVALUABLE",
        "suppressed_subgenre_retention": "NOT_EVALUABLE",
        "shadow_playlist_invariants": "BLOCKED",
        "zero_to_active": len([
            row for row in rows
            if _current(row) == 0 and _v2(row) > 0
        ]),
        "routing": {
            "live_5star": len(live_five),
            "medium_5star_calculated": len(medium_five),
            "medium_5star_routes": dict(medium_routes),
        },
        "artifacts": [
            "high-singles-below-4.csv", "large-delta-audit.csv",
            "album-cap-audit.csv", "single-audit.csv",
            "small-catalogue-5star.csv", "invariant-report.json",
            "medium-base5.csv", "rashomon-audit.csv",
            "canonical-duplicates.json", "core-album-violations.json",
            "suppressed-subgenre-retention.json", "playlist-shadow-audit.json",
        ],
    }
    (out / "phase5_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("csv_path")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    with open(args.csv_path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    report = build(rows, Path(args.out))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
