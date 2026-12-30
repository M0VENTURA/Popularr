"""Configuration for Star Rating Engine V2.

The public section is top-level ``rating_v2``. ``enabled`` is the rollback
switch: false makes the star resync and scans use the existing V1 engine.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

DEFAULT_RATING_V2_CONFIG: dict[str, Any] = {
    "enabled": True,
    "provider": {"name": "listenbrainz"},
    "signal": {
        "listens_weight": 0.70,
        "users_weight": 0.30,
        "transform": "log1p",
    },
    "coverage": {
        "artist_min": 0.70,
        "album_min": 0.70,
        "album_tracks_min": 3,
        "minimum_catalogue_tracks": 8,
        "preserve_existing_below_coverage": True,
    },
    "age_normalisation": {
        "enabled": True,
        "method": "rolling_cohort_median",
        "minimum_tracks": 100,
        "windows_days": [60, 180, 365, 730],
    },
    "scoring": {
        "catalogue_weight": 0.65,
        "album_weight": 0.35,
    },
    "five_star": {
        "catalogue_standout_min": 0.90,
        "high_single_catalogue_min": 0.70,
        "album_standout_album_min": 0.80,
        "album_standout_catalogue_min": 0.70,
        "weak_album_catalogue_min": 0.90,
        "slots_normal": 3,
        "slots_peak": 4,
        "fill_slots": False,
    },
    "four_star": {
        "catalogue_min": 0.60,
        "album_min": 0.60,
        "single_catalogue_min": 0.60,
        "single_alternate_catalogue_min": 0.50,
        "single_alternate_album_min": 0.80,
    },
    # ── SPEC §2 typed blocks ─────────────────────────────────────────────
    # Stored now so Phase 2 reads typed values instead of inventing defaults.
    "listenbrainz": {
        "reliability": {
            "full_min_listens": 100,
            "full_min_users": 20,
            "partial_min_listens": 25,
            "partial_min_users": 5,
        },
    },
    "catalogue": {
        "reliability_k": 12,
        "minimum_tracks_for_catalogue_only_5star": 8,
    },
    "deep_cut_displacement": {
        "catalogue_advantage_min": 0.15,
        "album_advantage_min": 0.15,
    },
    "single_timing": {
        "pre_album_days": 180,
        "album_cycle_after_days": 365,
        "post_album_after_days": 730,
    },
    "single_evidence": {
        "musicbrainz_exact_single_rg": 0.50,
        "same_recording_mbid": 0.15,
        "same_canonical_song": 0.08,
        "discogs_exact_single": 0.20,
        "discogs_video_exact_title": 0.08,
        "discogs_video_official": 0.12,
        "discogs_video_fuzzy": 0.04,
        "discogs_video_fuzzy_min_similarity": 0.92,
    },
    "single_confidence": {
        "identity_high_min": 0.70,
        "identity_medium_min": 0.45,
        "campaign_high_min": 0.75,
        "campaign_medium_min": 0.50,
    },
    "rating_confidence": {
        "recording_identity_weight": 0.30,
        "lb_data_weight": 0.25,
        "catalogue_coverage_weight": 0.20,
        "album_coverage_weight": 0.15,
        "single_evidence_weight": 0.10,
        "high_min": 0.80,
        "medium_min": 0.60,
    },
    "hysteresis": {
        "enabled_for_v2_to_v2_only": True,
        "four_star_promote_catalogue": 0.62,
        "four_star_retain_catalogue": 0.58,
        "five_star_promote_catalogue": 0.92,
        "five_star_retain_catalogue": 0.88,
    },
    # ── Apply performance ────────────────────────────────────────────────
    # The expensive half of an apply is the 66k-row diagnostics rewrite and the
    # per-track file/Navidrome writes. These knobs make that cost explicit:
    # turning file tags / Navidrome / diagnostics off gives a fast DATABASE-only
    # apply (the rescan or a later star resync can push the files).
    "apply": {
        "write_file_tags": True,
        "sync_navidrome": True,
        "persist_diagnostics": True,
        "workers": 4,
        "navidrome_workers": 1,
        "navidrome_push_limit": 200,
        # 500 rows per UPDATE keeps each transaction (and its row locks) short
        # enough to commit between other writers. The old 2000 held locks across
        # a much larger slice, which is one of the contributors to the
        # PostgreSQL memory/lock pressure seen on a 69k-track library.
        "write_batch_size": 500,
    },
    "base_curve": {
        "star_5_candidate": 0.80,
        "star_4_candidate": 0.65,
        "star_3": 0.35,
        "star_2": 0.12,
    },
    # A 3★ track in the album's lowest decile with no high/medium single
    # evidence is a deep cut, not an album-track floor. Lower it to 2★. Real
    # singles and the rest of the album are untouched; this only removes the
    # "nothing under 3★" floor for non-singles.
    "deep_cut_two_star": {
        "enabled": True,
        "album_percentile_max": 0.15,
    },
    "upper_tier_limits": {
        "track_bands": [
            {"min_tracks": 1, "max_tracks": 1, "max_4plus": 1,
             "max_5_normal": 1, "max_5_peak": 1, "single_exceptions": 0},
            {"min_tracks": 2, "max_tracks": 2, "max_4plus": 2,
             "max_5_normal": 1, "max_5_peak": 1, "single_exceptions": 0},
            {"min_tracks": 3, "max_tracks": 5, "max_4plus": 2,
             "max_5_normal": 1, "max_5_peak": 2, "single_exceptions": 0},
            {"min_tracks": 6, "max_tracks": 8, "max_4plus": 3,
             "max_5_normal": 2, "max_5_peak": 3, "single_exceptions": 1},
            {"min_tracks": 9, "max_tracks": 12, "max_4plus": 5,
             "max_5_normal": 3, "max_5_peak": 4, "single_exceptions": 1},
            {"min_tracks": 13, "max_tracks": 16, "max_4plus": 6,
             "max_5_normal": 3, "max_5_peak": 4, "single_exceptions": 1},
            {"min_tracks": 17, "max_tracks": 20, "max_4plus": 8,
             "max_5_normal": 3, "max_5_peak": 4, "single_exceptions": 2},
        ],
        "large_album_min_tracks": 21,
        "large_album_ratio": 0.40,
        "large_album_maximum": 10,
        # Large albums (21+) keep 3/4 five-star slots and at most two single
        # exceptions; only the 4★+ ceiling scales with the track count.
        "max_5_normal": 3,
        "max_5_peak": 4,
        "single_exceptions": 2,
        "single_exceptions_enabled": True,
    },
    "live": {
        "version_sensitive_matching": True,
        "max_stars": 4,
        "star_penalty": 1,
        # DEPRECATED (decision 3): the LIVE hard maximum is universal. Kept as
        # a key so an old config cannot re-enable the exception; normalisation
        # forces it False.
        "canonical_live_allows_unlimited": False,
        # A live rendition may escape the cap only when the LB evidence belongs
        # to that recording (not leaked from the studio version) and it ranks
        # strongly in the artist catalogue.
        "override_five_catalogue_min": 0.70,
        "override_four_catalogue_min": 0.60,
        "override_four_album_min": 0.50,
    },
    "single_artist_compilations": {
        "enabled": True,
        "five_star_catalogue_min": 0.70,
        "five_star_album_min": 0.40,
        "four_star_catalogue_min": 0.40,
        "four_star_alternate_catalogue_min": 0.30,
        "four_star_alternate_album_min": 0.80,
    },
    "various_artists": {
        "enabled": True,
        "require_album_artist": "Various Artists",
        "star_thresholds": {
            "star_5": 90.0,
            "star_4": 70.0,
            "star_3": 40.0,
            "star_2": 15.0,
        },
        "singles": {
            "high_stars": 5,
            "medium_stars": 4,
            "low_use_score": True,
            "none_use_score": True,
            # A "high" single alone cannot promote a VA track to 5★ unless its
            # absolute popularity (0–100) clears this sanity floor. Below it the
            # single is UNVERIFIED and the track holds at 4★ for review.
            "minimum_high_single_absolute": 15.0,
        },
        "missing_data": {
            "treat_as_zero": False,
            "use_canonical_copy": True,
            "preserve_existing": True,
        },
    },
    "compilations": {
        "actual_track_artist_catalogue": True,
        "inherit_canonical_rating": True,
        "generic_may_promote": False,
        "ranked_enabled": True,
        "ranked_max_promotion": 1,
        "ranked_five_star_catalogue_min": 0.60,
        "ranked_title_patterns": [
            r"\btriple\s*j\b.*\bhottest\s*100\b",
            r"\bhottest\s*100\b",
        ],
        "playlist_album_patterns": [
            r"^spotify\b",
            r"release\s+radar",
            r"discover\s+weekly",
        ],
    },
    "migration_override": False,
    "lastfm_enabled": None,
    # Legacy/automatic freezes are NOT genuine user choices (and neither is a
    # rating that merely exists in a file/Navidrome). They are migrated by
    # default; genuine user ratings (``rating_source == "user"``) are still
    # preserved. Set False to restore "preserve every frozen row".
    "legacy_frozen": {
        "migrate": True,
    },
    "essential": {
        "min_stars": 4,
        "max_tracks": 50,
        "sort": [
            "catalogue_percentile_desc",
            "stars_desc",
            "album_percentile_desc",
            "adjusted_score_desc",
            "listenbrainz_users_desc",
        ],
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = deepcopy(value)
    return out


def _float(value: Any, default: float, *, lo: float | None = None, hi: float | None = None) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = float(default)
    if lo is not None:
        parsed = max(lo, parsed)
    if hi is not None:
        parsed = min(hi, parsed)
    return parsed


def _int(value: Any, default: int, *, lo: int | None = None) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        parsed = int(default)
    if lo is not None:
        parsed = max(lo, parsed)
    return parsed


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().casefold() not in ("", "0", "false", "no", "off", "disabled")
    return bool(value)


def _merge_band_defaults(bands: list[dict[str, int]]) -> list[dict[str, int]]:
    """Fill a band's 5★/exception limits from the shipped default for its range.

    A compact override (``"9-12:5"``) sets only the combined ceiling; without
    this, an EP would silently fall back to the GLOBAL 3/4 five-star slots.
    """
    defaults = DEFAULT_RATING_V2_CONFIG["upper_tier_limits"]["track_bands"]
    for band in bands:
        for default in defaults:
            if (
                default["min_tracks"] == band.get("min_tracks")
                and default["max_tracks"] == band.get("max_tracks")
            ):
                for key, value in default.items():
                    band.setdefault(key, value)
                break
    return bands


def _parse_bands(value: Any) -> list[dict[str, int]]:
    """Accept the compact config form, JSON-ish lists, or dicts.

    Compact: ``"3-5:2,6-8:3,9-12:5"``
    Dicts:   ``[{"min_tracks":3,"max_tracks":5,"max_4plus":2}]``
    """
    if isinstance(value, list):
        out: list[dict[str, int]] = []
        for entry in value:
            if isinstance(entry, dict):
                band = {
                    "min_tracks": _int(entry.get("min_tracks"), 0, lo=0),
                    "max_tracks": _int(entry.get("max_tracks"), 0, lo=0),
                    "max_4plus": _int(entry.get("max_4plus"), 0, lo=0),
                }
                for _key in ("max_5_normal", "max_5_peak", "single_exceptions"):
                    if _key in entry:
                        band[_key] = _int(entry.get(_key), 0, lo=0)
                out.append(band)
            elif isinstance(entry, (list, tuple)) and len(entry) >= 3:
                out.append({
                    "min_tracks": _int(entry[0], 0, lo=0),
                    "max_tracks": _int(entry[1], 0, lo=0),
                    "max_4plus": _int(entry[2], 0, lo=0),
                })
        if out:
            return _merge_band_defaults(out)
        value = ""

    if isinstance(value, str):
        # Two accepted forms:
        #   "3-5:2,6-8:3"                       (combined 4★+ ceiling only)
        #   "9-12:normal=3,peak=4,exceptions=1" (per-band 5★/exception limits)
        out = []
        for chunk in value.replace(";", "|").replace("\n", "|").split("|"):
            chunk = chunk.strip()
            if not chunk:
                continue
            # The per-band form separates bands with ';' which became '|', but
            # the plain form separates with ','. A chunk containing '=' is one
            # band; otherwise split the whole string on ','.
            out.append(chunk)
        if any("=" in chunk for chunk in out):
            bands: list[dict[str, int]] = []
            for chunk in out:
                if ":" not in chunk:
                    continue
                span, _, spec = chunk.partition(":")
                lo, sep, hi = span.replace("–", "-").strip().partition("-")
                if not sep:
                    continue
                band = {
                    "min_tracks": _int(lo, 0, lo=0),
                    "max_tracks": _int(hi, 0, lo=0),
                }
                for pair in spec.split(","):
                    key, _, raw = pair.partition("=")
                    key = key.strip().lower()
                    if key in ("normal", "max_5_normal"):
                        band["max_5_normal"] = _int(raw, 0, lo=0)
                    elif key in ("peak", "max_5_peak"):
                        band["max_5_peak"] = _int(raw, 0, lo=0)
                    elif key in ("exceptions", "single_exceptions"):
                        band["single_exceptions"] = _int(raw, 0, lo=0)
                    elif key in ("max_4plus", "4plus", ""):
                        band["max_4plus"] = _int(raw, 0, lo=0)
                bands.append(band)
            if bands:
                return _merge_band_defaults(bands)

        out = []
        for chunk in value.replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk or ":" not in chunk:
                continue
            span, _, limit = chunk.partition(":")
            lo, sep, hi = span.replace("–", "-").partition("-")
            if not sep:
                continue
            out.append({
                "min_tracks": _int(lo, 0, lo=0),
                "max_tracks": _int(hi, 0, lo=0),
                "max_4plus": _int(limit, 0, lo=0),
            })
        if out:
            return _merge_band_defaults(out)

    return deepcopy(DEFAULT_RATING_V2_CONFIG["upper_tier_limits"]["track_bands"])


def _apply_spec_aliases(block: Any) -> tuple[dict[str, Any], list[str]]:
    """Map SPEC §2 canonical keys onto the repo's internal keys.

    Canonical keys WIN when both are supplied (decision 6). Returns the adjusted
    block and the list of alias groups that were migrated, for deprecation
    reporting. The internal names remain until the UI is renamed.
    """
    if not isinstance(block, dict):
        return {}, []
    import copy

    b = copy.deepcopy(block)
    used: list[str] = []

    def _set_if(present: dict[str, Any], src: str, target: dict[str, Any], dst: str) -> None:
        if src in present:
            target[dst] = present[src]

    # listenbrainz.* -> signal.*
    lb = b.get("listenbrainz")
    if isinstance(lb, dict):
        sig = b.setdefault("signal", {})
        if isinstance(sig, dict):
            for src, dst in (
                ("listens_weight", "listens_weight"),
                ("users_weight", "users_weight"),
                ("transform", "transform"),
            ):
                _set_if(lb, src, sig, dst)
        if any(k in lb for k in ("listens_weight", "users_weight", "transform")):
            used.append("listenbrainz -> signal")

    # age_normalisation.minimum_cohort_tracks -> minimum_tracks
    age = b.get("age_normalisation")
    if isinstance(age, dict) and "minimum_cohort_tracks" in age:
        age["minimum_tracks"] = age["minimum_cohort_tracks"]
        used.append("age_normalisation.minimum_cohort_tracks -> minimum_tracks")

    # five_star spec names
    five = b.get("five_star")
    if isinstance(five, dict):
        for src, dst in (
            ("single_catalogue_min", "high_single_catalogue_min"),
            ("normal_album_slots", "slots_normal"),
            ("peak_album_slots", "slots_peak"),
            ("fill_unused_slots", "fill_slots"),
        ):
            _set_if(five, src, five, dst)
        if any(k in five for k in ("single_catalogue_min", "normal_album_slots",
                                   "peak_album_slots", "fill_unused_slots")):
            used.append("five_star spec names")

    # coverage spec names
    cov = b.get("coverage")
    if isinstance(cov, dict):
        for src, dst in (
            ("minimum_album_lb_coverage", "album_min"),
            ("minimum_artist_lb_coverage", "artist_min"),
            ("minimum_album_tracks", "album_tracks_min"),
        ):
            _set_if(cov, src, cov, dst)
        if any(k in cov for k in ("minimum_album_lb_coverage",
                                  "minimum_artist_lb_coverage",
                                  "minimum_album_tracks")):
            used.append("coverage spec names")

    # album_upper_tier -> upper_tier_limits
    aut = b.get("album_upper_tier")
    if isinstance(aut, dict):
        lim = b.setdefault("upper_tier_limits", {})
        if isinstance(lim, dict):
            bands = aut.get("bands")
            if isinstance(bands, list) and bands:
                mapped = []
                for band in bands:
                    if not isinstance(band, dict):
                        continue
                    entry = {
                        "min_tracks": band.get("min_tracks"),
                        "max_tracks": band.get("max_tracks"),
                        "max_4plus": band.get("max_4plus"),
                    }
                    if "max_high_single_extra" in band:
                        entry["single_exceptions"] = band["max_high_single_extra"]
                    mapped.append(entry)
                if mapped:
                    lim["track_bands"] = mapped
            for src, dst in (
                ("large_album_ratio", "large_album_ratio"),
                ("large_album_absolute_max", "large_album_maximum"),
                ("large_album_high_single_extra", "single_exceptions"),
            ):
                _set_if(aut, src, lim, dst)
        used.append("album_upper_tier -> upper_tier_limits")

    # live.hard_max_stars -> live.max_stars
    live = b.get("live")
    if isinstance(live, dict) and "hard_max_stars" in live:
        live["max_stars"] = live["hard_max_stars"]
        used.append("live.hard_max_stars -> live.max_stars")

    # various_artists.star_N_min_score -> star_thresholds.star_N
    va = b.get("various_artists")
    if isinstance(va, dict):
        thresholds = va.setdefault("star_thresholds", {})
        if isinstance(thresholds, dict):
            for n in (5, 4, 3, 2):
                src = f"star_{n}_min_score"
                if src in va:
                    thresholds[f"star_{n}"] = va[src]
                    used.append(f"various_artists.{src} -> star_thresholds.star_{n}")

    return b, used


def get_rating_v2_config(config: dict | None = None) -> dict[str, Any]:
    """Return the normalised ``rating_v2`` settings."""
    if config is None:
        from helpers.config_helpers import get_config

        config = get_config() or {}
    block = (config or {}).get("rating_v2") if isinstance(config, dict) else None
    block, _aliases_used = _apply_spec_aliases(block if isinstance(block, dict) else {})
    cfg = _deep_merge(DEFAULT_RATING_V2_CONFIG, block)

    # ⭐ V2 IS THE ONLY RATING ENGINE. A stored ``enabled: false`` (from an old
    # config) is ignored — there is no V1 rollback any more.
    cfg["enabled"] = True
    cfg["_deprecated_aliases"] = list(_aliases_used)
    provider = cfg.get("provider") if isinstance(cfg.get("provider"), dict) else {}
    provider["name"] = str(provider.get("name") or "listenbrainz").strip().casefold()
    cfg["provider"] = provider

    signal = cfg.get("signal") if isinstance(cfg.get("signal"), dict) else {}
    signal["listens_weight"] = _float(signal.get("listens_weight"), 0.70, lo=0.0, hi=1.0)
    signal["users_weight"] = _float(signal.get("users_weight"), 0.30, lo=0.0, hi=1.0)
    signal["transform"] = str(signal.get("transform") or "log1p").strip().casefold()
    cfg["signal"] = signal

    coverage = cfg.get("coverage") if isinstance(cfg.get("coverage"), dict) else {}
    coverage["artist_min"] = _float(coverage.get("artist_min"), 0.70, lo=0.0, hi=1.0)
    coverage["album_min"] = _float(coverage.get("album_min"), 0.70, lo=0.0, hi=1.0)
    coverage["album_tracks_min"] = _int(coverage.get("album_tracks_min"), 3, lo=1)
    coverage["minimum_catalogue_tracks"] = _int(
        coverage.get("minimum_catalogue_tracks"), 8, lo=1
    )
    coverage["preserve_existing_below_coverage"] = _flag(
        coverage.get("preserve_existing_below_coverage"), True
    )
    cfg["coverage"] = coverage

    age = cfg.get("age_normalisation") if isinstance(cfg.get("age_normalisation"), dict) else {}
    age["enabled"] = _flag(age.get("enabled"), True)
    age["method"] = str(age.get("method") or "rolling_cohort_median").strip().casefold()
    age["minimum_tracks"] = _int(age.get("minimum_tracks"), 100, lo=1)
    raw_windows = age.get("windows_days") or DEFAULT_RATING_V2_CONFIG["age_normalisation"]["windows_days"]
    windows: list[int] = []
    if isinstance(raw_windows, str):
        raw_windows = raw_windows.replace(";", ",").split(",")
    for raw in raw_windows if isinstance(raw_windows, (list, tuple)) else []:
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            continue
        if value > 0:
            windows.append(value)
    age["windows_days"] = sorted(set(windows)) or [60, 180, 365, 730]
    cfg["age_normalisation"] = age

    scoring = cfg.get("scoring") if isinstance(cfg.get("scoring"), dict) else {}
    scoring["catalogue_weight"] = _float(scoring.get("catalogue_weight"), 0.65, lo=0.0, hi=1.0)
    scoring["album_weight"] = _float(scoring.get("album_weight"), 0.35, lo=0.0, hi=1.0)
    cfg["scoring"] = scoring

    five = cfg.get("five_star") if isinstance(cfg.get("five_star"), dict) else {}
    for key, default in (
        ("catalogue_standout_min", 0.90),
        ("high_single_catalogue_min", 0.70),
        ("album_standout_album_min", 0.80),
        ("album_standout_catalogue_min", 0.70),
        ("weak_album_catalogue_min", 0.90),
    ):
        five[key] = _float(five.get(key), default, lo=0.0, hi=1.0)
    five["slots_normal"] = _int(five.get("slots_normal"), 3, lo=0)
    five["slots_peak"] = _int(five.get("slots_peak"), 4, lo=0)
    five["fill_slots"] = _flag(five.get("fill_slots"), False)
    cfg["five_star"] = five

    four = cfg.get("four_star") if isinstance(cfg.get("four_star"), dict) else {}
    for key, default in (
        ("catalogue_min", 0.60),
        ("album_min", 0.60),
        ("single_catalogue_min", 0.60),
        ("single_alternate_catalogue_min", 0.50),
        ("single_alternate_album_min", 0.80),
    ):
        four[key] = _float(four.get(key), default, lo=0.0, hi=1.0)
    cfg["four_star"] = four

    apply_cfg = cfg.get("apply") if isinstance(cfg.get("apply"), dict) else {}
    apply_cfg["write_file_tags"] = _flag(apply_cfg.get("write_file_tags"), True)
    apply_cfg["sync_navidrome"] = _flag(apply_cfg.get("sync_navidrome"), True)
    apply_cfg["persist_diagnostics"] = _flag(
        apply_cfg.get("persist_diagnostics"), True
    )
    apply_cfg["workers"] = _int(apply_cfg.get("workers"), 4, lo=1)
    apply_cfg["navidrome_workers"] = _int(
        apply_cfg.get("navidrome_workers"), 1, lo=1
    )
    apply_cfg["navidrome_push_limit"] = _int(
        apply_cfg.get("navidrome_push_limit"), 200, lo=1
    )
    apply_cfg["write_batch_size"] = _int(
        apply_cfg.get("write_batch_size"), 2000, lo=100
    )
    cfg["apply"] = apply_cfg

    curve = cfg.get("base_curve") if isinstance(cfg.get("base_curve"), dict) else {}
    for key, default in (
        ("star_5_candidate", 0.80),
        ("star_4_candidate", 0.65),
        ("star_3", 0.35),
        ("star_2", 0.12),
    ):
        curve[key] = _float(curve.get(key), default, lo=0.0, hi=1.0)
    cfg["base_curve"] = curve

    caps = cfg.get("upper_tier_limits") if isinstance(cfg.get("upper_tier_limits"), dict) else {}
    caps["track_bands"] = _parse_bands(
        caps.get("band_5star") if caps.get("band_5star") else caps.get("track_bands")
    )
    caps["large_album_min_tracks"] = _int(caps.get("large_album_min_tracks"), 21, lo=1)
    caps["large_album_ratio"] = _float(caps.get("large_album_ratio"), 0.40, lo=0.0, hi=1.0)
    caps["large_album_maximum"] = _int(caps.get("large_album_maximum"), 10, lo=0)
    caps["single_exceptions"] = _int(caps.get("single_exceptions"), 2, lo=0)
    caps["single_exceptions_enabled"] = _flag(caps.get("single_exceptions_enabled"), True)
    caps["max_5_normal"] = _int(caps.get("max_5_normal"), 3, lo=0)
    caps["max_5_peak"] = _int(caps.get("max_5_peak"), 4, lo=0)
    cfg["upper_tier_limits"] = caps

    live = cfg.get("live") if isinstance(cfg.get("live"), dict) else {}
    live["version_sensitive_matching"] = _flag(live.get("version_sensitive_matching"), True)
    live["max_stars"] = _int(live.get("max_stars"), 4, lo=1)
    live["star_penalty"] = _int(live.get("star_penalty"), 1, lo=0)
    live["canonical_live_allows_unlimited"] = False
    for key, default in (
        ("override_five_catalogue_min", 0.70),
        ("override_four_catalogue_min", 0.60),
        ("override_four_album_min", 0.50),
    ):
        live[key] = _float(live.get(key), default, lo=0.0, hi=1.0)
    cfg["live"] = live

    sac = (
        cfg.get("single_artist_compilations")
        if isinstance(cfg.get("single_artist_compilations"), dict)
        else {}
    )
    sac["enabled"] = _flag(sac.get("enabled"), True)
    for key, default in (
        ("five_star_catalogue_min", 0.70),
        ("five_star_album_min", 0.40),
        ("four_star_catalogue_min", 0.40),
        ("four_star_alternate_catalogue_min", 0.30),
        ("four_star_alternate_album_min", 0.80),
    ):
        sac[key] = _float(sac.get(key), default, lo=0.0, hi=1.0)
    cfg["single_artist_compilations"] = sac

    va = cfg.get("various_artists") if isinstance(cfg.get("various_artists"), dict) else {}
    va["enabled"] = _flag(va.get("enabled"), True)
    va["require_album_artist"] = str(
        va.get("require_album_artist") or "Various Artists"
    ).strip()
    thresholds = va.get("star_thresholds") if isinstance(va.get("star_thresholds"), dict) else {}
    for key, default in (
        ("star_5", 90.0), ("star_4", 70.0), ("star_3", 40.0), ("star_2", 15.0),
    ):
        thresholds[key] = _float(thresholds.get(key), default, lo=0.0, hi=100.0)
    va["star_thresholds"] = thresholds
    singles = va.get("singles") if isinstance(va.get("singles"), dict) else {}
    singles["high_stars"] = min(5, _int(singles.get("high_stars"), 5, lo=1))
    singles["medium_stars"] = min(5, _int(singles.get("medium_stars"), 4, lo=1))
    singles["low_use_score"] = _flag(singles.get("low_use_score"), True)
    singles["none_use_score"] = _flag(singles.get("none_use_score"), True)
    singles["minimum_high_single_absolute"] = _float(
        singles.get("minimum_high_single_absolute"), 15.0, lo=0.0, hi=100.0
    )
    va["singles"] = singles
    missing = va.get("missing_data") if isinstance(va.get("missing_data"), dict) else {}
    missing["treat_as_zero"] = _flag(missing.get("treat_as_zero"), False)
    missing["use_canonical_copy"] = _flag(missing.get("use_canonical_copy"), True)
    missing["preserve_existing"] = _flag(missing.get("preserve_existing"), True)
    va["missing_data"] = missing
    cfg["various_artists"] = va

    comp = cfg.get("compilations") if isinstance(cfg.get("compilations"), dict) else {}
    for key, default in (
        ("actual_track_artist_catalogue", True),
        ("inherit_canonical_rating", True),
        ("generic_may_promote", False),
        ("ranked_enabled", True),
    ):
        comp[key] = _flag(comp.get(key), default)
    comp["ranked_max_promotion"] = _int(comp.get("ranked_max_promotion"), 1, lo=0)
    comp["ranked_five_star_catalogue_min"] = _float(
        comp.get("ranked_five_star_catalogue_min"), 0.60, lo=0.0, hi=1.0
    )
    patterns = comp.get("ranked_title_patterns") or DEFAULT_RATING_V2_CONFIG["compilations"]["ranked_title_patterns"]
    if isinstance(patterns, str):
        patterns = [patterns]
    comp["ranked_title_patterns"] = [str(p) for p in patterns if str(p).strip()]
    playlist = (
        comp.get("playlist_album_patterns")
        if comp.get("playlist_album_patterns") is not None
        else DEFAULT_RATING_V2_CONFIG["compilations"]["playlist_album_patterns"]
    )
    if isinstance(playlist, str):
        playlist = [playlist]
    comp["playlist_album_patterns"] = [
        str(p) for p in playlist if str(p).strip()
    ]
    cfg["compilations"] = comp

    cfg["migration_override"] = _flag(cfg.get("migration_override"), False)
    if "lastfm_enabled" in cfg and cfg.get("lastfm_enabled") is not None:
        cfg["lastfm_enabled"] = _flag(cfg.get("lastfm_enabled"), False)
    else:
        cfg["lastfm_enabled"] = None

    legacy = cfg.get("legacy_frozen") if isinstance(cfg.get("legacy_frozen"), dict) else {}
    legacy["migrate"] = _flag(legacy.get("migrate"), True)
    cfg["legacy_frozen"] = legacy

    essential = cfg.get("essential") if isinstance(cfg.get("essential"), dict) else {}
    essential["min_stars"] = _int(essential.get("min_stars"), 4, lo=1)
    essential["max_tracks"] = _int(essential.get("max_tracks"), 50, lo=1)
    sort = essential.get("sort") or DEFAULT_RATING_V2_CONFIG["essential"]["sort"]
    if isinstance(sort, str):
        sort = [part.strip() for part in sort.split(",") if part.strip()]
    essential["sort"] = [str(part) for part in sort if str(part).strip()]
    cfg["essential"] = essential

    return cfg
