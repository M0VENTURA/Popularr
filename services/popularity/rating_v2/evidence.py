"""Rating V2 evidence, reliability and policy helpers (SPEC §5, §8, §12–§17, §22–§23)."""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Mapping

from services.popularity.rating_v2.types import (
    RatingMode,
    SingleClass,
    SingleTimingClass,
)

#: LB sample reliability classes.
LB_FULL = "FULL"
LB_PARTIAL = "PARTIAL"
LB_LOW = "LOW"


def _get(row: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
    try:
        return row.get(key, default)
    except AttributeError:
        return getattr(row, key, default)


def lb_reliability(
    listens: Any, users: Any, cfg: Mapping[str, Any] | None = None
) -> str:
    """FULL / PARTIAL / LOW per SPEC §5.2."""
    rel = ((cfg or {}).get("listenbrainz") or {}).get("reliability") or {}
    listens = int(listens or 0)
    users = int(users or 0)
    if listens >= int(rel.get("full_min_listens", 100)) and users >= int(
        rel.get("full_min_users", 20)
    ):
        return LB_FULL
    if listens >= int(rel.get("partial_min_listens", 25)) and users >= int(
        rel.get("partial_min_users", 5)
    ):
        return LB_PARTIAL
    return LB_LOW


def shrunk_catalogue_percentile(
    measured: float | None,
    catalogue_size: int,
    cfg: Mapping[str, Any] | None = None,
) -> float | None:
    """SPEC §8: reliability * measured + (1 - reliability) * 0.50."""
    if measured is None:
        return None
    k = float(((cfg or {}).get("catalogue") or {}).get("reliability_k", 12) or 12)
    size = max(0, int(catalogue_size or 0))
    reliability = size / (size + k) if (size + k) > 0 else 0.0
    return reliability * float(measured) + (1.0 - reliability) * 0.50


def catalogue_only_5star_allowed(
    catalogue_size: int, cfg: Mapping[str, Any] | None = None
) -> bool:
    """SPEC §8 minimum catalogue observations for a catalogue-only 5★.

    The effective floor is the configured coverage minimum (8 by default, and
    tunable in tests), never smaller than the catalogue-specific key.
    """
    coverage = int(
        ((cfg or {}).get("coverage") or {}).get("minimum_catalogue_tracks", 8)
        or 8
    )
    spec_min = int(
        ((cfg or {}).get("catalogue") or {}).get(
            "minimum_tracks_for_catalogue_only_5star", 8
        )
        or 8
    )
    return int(catalogue_size or 0) >= max(1, min(coverage, spec_min))


def single_identity_confidence(legacy_confidence: Any) -> float:
    """Identity certainty from the existing detector verdict (SPEC §12.4).

    ``user`` is an explicit user action (identity 1.0). ``confirmed`` is an
    exact MusicBrainz Single release group (1.0). ``high`` may be MB or strong
    corroboration (0.75), ``medium`` 0.55, anything else 0.20.
    """
    value = str(legacy_confidence or "").strip().casefold()
    return {
        "user": 1.0,
        "confirmed": 1.0,
        "high": 0.75,
        "medium": 0.55,
        "low": 0.20,
        "": 0.20,
    }.get(value, 0.20)


def _parse_date(value: Any) -> _dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return _dt.datetime.strptime(text[: len(fmt) + 2], fmt).date()
        except ValueError:
            continue
    try:
        return _dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def single_timing_class(
    single_date: Any,
    album_date: Any,
    cfg: Mapping[str, Any] | None = None,
    *,
    single_precision: str | None = None,
) -> SingleTimingClass:
    """SPEC §12.3 deterministic timing windows.

    YEAR-only single evidence is compared at year precision: same year or the
    year before the album is ALBUM_CYCLE (not POST); +1 year is POST; +2 or more
    is RETROSPECTIVE.
    """
    if str(single_precision or "").upper() == "YEAR":
        try:
            sy = int(re.search(r"\d{4}", str(single_date or "")).group(0))
            ay = int(re.search(r"\d{4}", str(album_date or "")).group(0))
        except (AttributeError, TypeError, ValueError):
            return SingleTimingClass.UNKNOWN
        delta_years = sy - ay
        if delta_years <= 0:
            return SingleTimingClass.ALBUM_CYCLE_SINGLE
        if delta_years == 1:
            return SingleTimingClass.POST_ALBUM_SINGLE
        return SingleTimingClass.RETROSPECTIVE_SINGLE
    sd = _parse_date(single_date)
    ad = _parse_date(album_date)
    if sd is None or ad is None:
        return SingleTimingClass.UNKNOWN
    timing = (cfg or {}).get("single_timing") or {}
    pre = int(timing.get("pre_album_days", 180))
    cycle = int(timing.get("album_cycle_after_days", 365))
    post = int(timing.get("post_album_after_days", 730))
    delta = (sd - ad).days
    if delta < -pre:
        return SingleTimingClass.POSSIBLE_MISMATCH
    if delta <= 0:
        return SingleTimingClass.PRE_ALBUM_SINGLE
    if delta <= cycle:
        return SingleTimingClass.ALBUM_CYCLE_SINGLE
    if delta <= post:
        return SingleTimingClass.POST_ALBUM_SINGLE
    return SingleTimingClass.RETROSPECTIVE_SINGLE


def campaign_confidence(
    timing: SingleTimingClass,
    *,
    single_precision: str | None = None,
) -> float:
    base = {
        SingleTimingClass.PRE_ALBUM_SINGLE: 1.00,
        SingleTimingClass.ALBUM_CYCLE_SINGLE: 1.00,
        SingleTimingClass.POST_ALBUM_SINGLE: 0.70,
        SingleTimingClass.RETROSPECTIVE_SINGLE: 0.35,
        SingleTimingClass.POSSIBLE_MISMATCH: 0.0,
        SingleTimingClass.UNKNOWN: 0.0,
    }.get(timing, 0.0)
    if str(single_precision or "").upper() == "YEAR" and timing == SingleTimingClass.ALBUM_CYCLE_SINGLE:
        return 0.75
    return base


def single_class(
    identity: float,
    campaign: float,
    timing: SingleTimingClass,
    cfg: Mapping[str, Any] | None = None,
    *,
    legacy_confidence: Any = "",
) -> SingleClass:
    """SPEC §12.4 mapping.

    Unknown timing: preserve the legacy engine's verdict (a HIGH detector
    result stays HIGH) so this phase does not silently weaken singles; a
    future detector that emits timing can tighten it.
    """
    conf = (cfg or {}).get("single_confidence") or {}
    if str(legacy_confidence or "").strip().casefold() == "user":
        return SingleClass.USER
    if timing == SingleTimingClass.UNKNOWN:
        legacy = str(legacy_confidence or "").strip().casefold()
        if legacy in ("confirmed", "user"):
            return SingleClass.CONFIRMED_ALBUM_CYCLE
        if legacy == "high":
            return SingleClass.HIGH
        if legacy == "medium":
            return SingleClass.MEDIUM
        return SingleClass.LOW
    if (
        identity >= float(conf.get("identity_high_min", 0.70))
        and campaign >= float(conf.get("campaign_high_min", 0.75))
        and timing
        in (SingleTimingClass.PRE_ALBUM_SINGLE, SingleTimingClass.ALBUM_CYCLE_SINGLE)
    ):
        return SingleClass.CONFIRMED_ALBUM_CYCLE
    if (
        identity >= float(conf.get("identity_high_min", 0.70))
        and campaign >= float(conf.get("campaign_medium_min", 0.50))
    ):
        return SingleClass.HIGH
    if identity >= float(conf.get("identity_medium_min", 0.45)):
        return SingleClass.MEDIUM
    return SingleClass.LOW


def rating_confidence(
    *,
    recording_identity: float,
    lb_reliability_class: str,
    catalogue_coverage: float,
    album_coverage: float,
    single_evidence: float,
    cfg: Mapping[str, Any] | None = None,
) -> float:
    """SPEC §22 weighted 0-1 confidence."""
    weights = (cfg or {}).get("rating_confidence") or {}
    lb = {LB_FULL: 1.0, LB_PARTIAL: 0.6, LB_LOW: 0.2}.get(
        str(lb_reliability_class).upper(), 0.2
    )
    score = (
        float(weights.get("recording_identity_weight", 0.30)) * max(0.0, min(1.0, recording_identity))
        + float(weights.get("lb_data_weight", 0.25)) * lb
        + float(weights.get("catalogue_coverage_weight", 0.20)) * max(0.0, min(1.0, catalogue_coverage))
        + float(weights.get("album_coverage_weight", 0.15)) * max(0.0, min(1.0, album_coverage))
        + float(weights.get("single_evidence_weight", 0.10)) * max(0.0, min(1.0, single_evidence))
    )
    return max(0.0, min(1.0, score))


def choose_rating_mode(row: Mapping[str, Any] | Any, cfg: Mapping[str, Any] | None = None) -> RatingMode:
    """SPEC §1.3 mode selection (VA checked by the engine first)."""
    if bool(_get(row, "single_artist_compilation")):
        return RatingMode.CANONICAL_INHERITANCE
    if bool(_get(row, "is_compilation")):
        return RatingMode.CANONICAL_INHERITANCE
    if str(_get(row, "version_class") or "").upper() not in ("", "STUDIO"):
        return RatingMode.VERSION_RELEASE
    return RatingMode.ARTIST_ALBUM


def confidence_gate(
    previous: int,
    proposed: int,
    confidence: float | None,
    material_change: bool,
    cfg: Mapping[str, Any] | None = None,
) -> tuple[int, str | None]:
    """SPEC §22 apply gate.

    Returns ``(stars, rejection_reason)``. A rejected change keeps the previous
    rating and names why; ``None`` means the proposed value may be applied.
    """
    prev = int(previous or 0)
    new = int(proposed or 0)
    if prev <= 0 or prev == new:
        return new, None
    rc = (cfg or {}).get("rating_confidence") or {}
    medium_min = float(rc.get("medium_min", 0.60))
    high_min = float(rc.get("high_min", 0.80))
    conf = float(confidence or 0.0)
    delta = abs(new - prev)
    if delta <= 1:
        if conf >= medium_min:
            return new, None
        return prev, "REVIEW_LOW_CONFIDENCE"
    if conf >= high_min and material_change:
        return new, None
    if conf < high_min:
        return prev, "REVIEW_LOW_CONFIDENCE"
    return prev, "REVIEW_NO_MATERIAL_EVIDENCE"


def material_evidence_change(
    row: Mapping[str, Any] | Any, result: Any
) -> bool:
    """SPEC §22 material-change test for a delta >= 2 migration."""
    # Preview writes diagnostic columns (including rating_input_hash) without
    # applying stars. Only trust that stored snapshot as "prior evidence" when
    # the stored V2 proposal has actually been applied to the current stars;
    # otherwise a preview would poison the next run into answering "no material
    # change" against its own unapplied output.
    prior_stars = _get(row, "stars")
    prior_v2_stars = _get(row, "v2_stars")
    if prior_stars is not None and prior_v2_stars is not None:
        try:
            if int(prior_stars) != int(prior_v2_stars):
                return True
        except (TypeError, ValueError):
            pass
    # A legacy row with no V2 record has no prior evidence to preserve.
    if not str(_get(row, "rating_input_hash") or "").strip():
        return True
    old_recording = str(_get(row, "recording_id") or "").strip()
    new_recording = str(getattr(result, "recording_id", "") or "").strip()
    if old_recording and new_recording and old_recording != new_recording:
        return True
    old_class = str(_get(row, "single_confidence_class") or "").strip().upper()
    new_class = str(getattr(result, "single_confidence_class", "") or "").strip().upper()
    rank = {
        "": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3,
        "CONFIRMED_ALBUM_CYCLE": 4, "USER": 4,
    }
    if rank.get(new_class, 0) > rank.get(old_class, 0):
        return True
    if bool(_get(row, "version_collision")) and not bool(
        getattr(result, "version_collision", False)
    ):
        return True
    old_cat = str(_get(row, "v2_catalogue_identity") or "")
    new_cat = str(getattr(result, "catalogue_identity", "") or "")
    if old_cat and new_cat and old_cat != new_cat:
        return True
    try:
        old_signal = float(_get(row, "v2_lb_signal") or 0.0)
        new_signal = float(getattr(result, "lb_signal", 0.0) or 0.0)
        if old_signal > 0 and abs(new_signal - old_signal) >= 0.2 * old_signal:
            return True
    except (TypeError, ValueError):
        pass
    return False


def hysteresis_stars(
    previous: int,
    proposed: int,
    catalogue_percentile: float | None,
    cfg: Mapping[str, Any] | None = None,
    *,
    previous_engine_version: int | None = None,
) -> int:
    """SPEC §23: V2->V2 recalculation only.

    Returns the adjusted stars. The caller applies this AFTER the normal rating
    and before version caps.
    """
    hyst = (cfg or {}).get("hysteresis") or {}
    if not hyst.get("enabled_for_v2_to_v2_only", True):
        return proposed
    if int(previous_engine_version or 0) != 2:
        return proposed
    cat = float(catalogue_percentile or 0.0)
    if proposed == 5 and previous == 4:
        return 5 if cat >= float(hyst.get("five_star_promote_catalogue", 0.92)) else 4
    if proposed == 4 and previous == 5:
        return 5 if cat >= float(hyst.get("five_star_retain_catalogue", 0.88)) else 4
    if proposed == 4 and previous == 3:
        return 4 if cat >= float(hyst.get("four_star_promote_catalogue", 0.62)) else 3
    if proposed == 3 and previous == 4:
        return 4 if cat >= float(hyst.get("four_star_retain_catalogue", 0.58)) else 3
    return proposed


def deep_cut_displaces(
    non_single: Any, single: Any, cfg: Mapping[str, Any] | None = None
) -> bool:
    """SPEC §17: a stronger non-single may displace a weaker 4★ single."""
    dc = (cfg or {}).get("deep_cut_displacement") or {}
    cat_adv = float(non_single.catalogue_percentile or 0.0) - float(
        single.catalogue_percentile or 0.0
    )
    album_adv = float(non_single.album_percentile or 0.0) - float(
        single.album_percentile or 0.0
    )
    return (
        cat_adv >= float(dc.get("catalogue_advantage_min", 0.15))
        and album_adv >= float(dc.get("album_advantage_min", 0.15))
    )
