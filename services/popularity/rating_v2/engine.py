"""Pure Star Rating Engine V2.

No database, file, network or config-cache access lives here: callers pass
plain rows and a normalised config, which makes every rule directly testable.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
import logging
import math
import re
import statistics
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.evidence import (
    LB_LOW,
    catalogue_only_5star_allowed,
    campaign_confidence,
    choose_rating_mode,
    deep_cut_displaces,
    hysteresis_stars,
    lb_reliability,
    rating_confidence,
    shrunk_catalogue_percentile,
    single_class,
    single_identity_confidence,
    single_timing_class,
)
from services.popularity.rating_v2.identity import (
    canonical_song_id,
    config_version,
    core_album_id,
    is_core_track,
    rating_input_hash,
    recording_id,
    version_class,
)

_NON_VERSION_QUALIFIER_RE = re.compile(
    r"\s*[\(\[]\s*(?:"
    r"remaster(?:ed)?(?:\s+\d{4})?|"
    r"stereo|mono|"
    r"radio\s+(?:edit|mix|version)|"
    r"single\s+version|album\s+version|"
    r"deluxe(?:\s+edition)?|"
    r"bonus\s+track|"
    r"expanded(?:\s+edition)?|"
    r"special\s+edition|"
    r"explicit|clean|"
    r"anniversary(?:\s+edition)?|"
    r"reissue"
    r")\s*[\)\]]",
    re.IGNORECASE,
)
_TRAILING_QUALIFIER_RE = re.compile(
    r"\s*-\s*(?:remaster(?:ed)?(?:\s+\d{4})?|stereo|mono|radio\s+edit|"
    r"single\s+version|album\s+version|deluxe(?:\s+edition)?|"
    r"bonus\s+track|expanded(?:\s+edition)?)\s*$",
    re.IGNORECASE,
)
_PROTECTED_VERSION_RE = re.compile(
    r"\b(?:live|acoustic|unplugged|remix|remixed|demo)\b", re.IGNORECASE
)
_GENERIC_COMPILATION_RE = re.compile(
    r"\b(?:greatest\s+hits|best\s+of|essential|hits|"
    r"100\s+greatest|now\s+that'?s\s+what\s+i\s+call|"
    r"compilation|collection|anthology|mixtape)\b",
    re.IGNORECASE,
)
_VARIOUS_ARTISTS = frozenset({"various artists", "various", "v/a", "va"})


@dataclass
class RatingV2Result:
    track_id: str
    stars: int
    reason: str = ""
    catalogue_percentile: float | None = None
    album_percentile: float | None = None
    adjusted_score: float | None = None
    album_strength: float | None = None
    album_tier: str | None = None
    lb_signal: float | None = None
    age_adjusted_signal: float | None = None
    age_cohort_median: float | None = None
    age_cohort_label: str | None = None
    single_confidence: str = "low"
    five_star_route: str | None = None
    five_star_slot_rank: int | None = None
    upper_tier_count: int | None = None
    upper_tier_max: int | None = None
    coverage_ok: bool = True
    diagnostic: str | None = None
    base_star: int = 0
    demotion_reason: str | None = None
    #: Rating the engine proposed before the confidence/hysteresis gate ran.
    pre_gate_stars: int | None = None
    catalogue_identity: str | None = None
    catalogue_size: int | None = None
    single_override: str | None = None
    single_exception: bool = False
    preserved: bool = False
    va_mode: bool = False
    single_artist_compilation: bool = False
    absolute_popularity: float | None = None
    # ── Phase 2 diagnostics (SPEC §22, §37) ─────────────────────────────
    rating_mode: str | None = None
    lb_sample_confidence: str | None = None
    shrunk_catalogue_percentile: float | None = None
    album_percentile_status: str | None = None
    five_star_candidate: bool | None = None
    upper_tier_rank: int | None = None
    single_cap_exception: bool | None = None
    version_collision: bool | None = None
    rating_confidence: float | None = None
    rating_input_hash: str | None = None
    rating_config_version: str | None = None
    age_cohort_id: str | None = None
    age_cohort_version: str | None = None
    single_identity_confidence: float | None = None
    single_campaign_confidence: float | None = None
    single_confidence_class: str | None = None
    single_timing_class: str | None = None
    single_match_type: str | None = None
    single_release_date: str | None = None
    single_date_precision: str | None = None
    canonical_song_id: str | None = None
    recording_id: str | None = None
    version_class: str | None = None
    core_album_id: str | None = None
    is_core_track: bool | None = None
    rating_origin: str | None = None
    lb_signal_source: str | None = None
    lb_identity_suspect: bool = False
    lb_identity_reason: str | None = None
    album_class: str | None = None
    route_stars: int | None = None
    final_stars: int | None = None
    stored_score_inputs: list[str] | None = None
    fallback_pending: bool = False
    coverage_fraction: float | None = None
    identity_link: str | None = None
    tokens: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "v2_stars": self.stars,
            "v2_proposed_stars": self.pre_gate_stars,
            "v2_base_stars": self.base_star or None,
            "v2_demotion_reason": self.demotion_reason,
            "v2_catalogue_identity": self.catalogue_identity,
            "v2_catalogue_size": self.catalogue_size,
            "v2_single_override": self.single_override,
            "v2_reason": self.reason,
            "v2_catalogue_percentile": self.catalogue_percentile,
            "v2_album_percentile": self.album_percentile,
            "v2_adjusted_score": self.adjusted_score,
            "v2_album_strength": self.album_strength,
            "v2_album_tier": self.album_tier,
            "v2_lb_signal": self.lb_signal,
            "v2_age_adjusted_signal": self.age_adjusted_signal,
            "v2_age_cohort_median": self.age_cohort_median,
            "v2_age_cohort_label": self.age_cohort_label,
            "v2_single_confidence": self.single_confidence,
            "v2_five_star_route": self.five_star_route,
            "v2_five_star_slot_rank": self.five_star_slot_rank,
            "v2_upper_tier_count": self.upper_tier_count,
            "v2_upper_tier_max": self.upper_tier_max,
            "v2_coverage_ok": self.coverage_ok,
            "v2_diagnostic": self.diagnostic,
            "rating_mode": self.rating_mode,
            "lb_sample_confidence": self.lb_sample_confidence,
            "shrunk_catalogue_percentile": self.shrunk_catalogue_percentile,
            "album_percentile_status": self.album_percentile_status,
            "five_star_candidate": self.five_star_candidate,
            "upper_tier_rank": self.upper_tier_rank,
            "single_cap_exception": self.single_cap_exception,
            "version_collision": self.version_collision,
            "rating_confidence": self.rating_confidence,
            "rating_input_hash": self.rating_input_hash,
            "rating_config_version": self.rating_config_version,
            "age_cohort_id": self.age_cohort_id,
            "age_cohort_version": self.age_cohort_version,
            "single_identity_confidence": self.single_identity_confidence,
            "single_campaign_confidence": self.single_campaign_confidence,
            "single_confidence_class": self.single_confidence_class,
            "single_timing_class": self.single_timing_class,
            "single_match_type": self.single_match_type,
            "single_release_date": self.single_release_date,
            "single_date_precision": self.single_date_precision,
            "canonical_song_id": self.canonical_song_id,
            "recording_id": self.recording_id,
            "version_class": self.version_class,
            "core_album_id": self.core_album_id,
            "is_core_track": self.is_core_track,
            "rating_origin": self.rating_origin,
            "lb_signal_source": self.lb_signal_source,
            "lb_identity_suspect": bool(self.lb_identity_suspect),
            "lb_identity_reason": self.lb_identity_reason,
            "album_class": self.album_class,
            "v2_route_stars": self.route_stars,
            "v2_final_stars": (
                self.final_stars if self.final_stars is not None else self.stars
            ),
            "stored_score_inputs": self.stored_score_inputs,
        }


def _get(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    try:
        value = row.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _flag(row: Mapping[str, Any], key: str) -> bool:
    value = _get(row, key, 0)
    if isinstance(value, str):
        return value.strip().casefold() not in ("", "0", "false", "no", "off")
    return bool(value)


def track_id(row: Mapping[str, Any]) -> str:
    return str(_get(row, "track_id") or _get(row, "id") or "").strip()


def track_artist(row: Mapping[str, Any]) -> str:
    """The REAL performing artist; never the Various Artists container."""
    artist = str(_get(row, "artist") or "").strip()
    album_artist = str(_get(row, "album_artist") or "").strip()
    if artist and artist.casefold() not in _VARIOUS_ARTISTS:
        return artist
    if album_artist and album_artist.casefold() not in _VARIOUS_ARTISTS:
        return album_artist
    return artist or album_artist


def primary_artist(row: Mapping[str, Any]) -> str:
    """The catalogue owner, with featured guests stripped.

    ``Eminem feat. Ed Sheeran`` belongs to Eminem's catalogue. Treating the
    whole credit as an artist created a one-track catalogue at the 100th
    percentile and manufactured 5★ rows.
    """
    artist = track_artist(row)
    try:
        # feat./ft./featuring ONLY. "Michael Franti & Spearhead" is one act;
        # collapsing it to "Michael Franti" would invent a different catalogue.
        from helpers.normalization_service import strip_guest_credit

        return strip_guest_credit(artist) or artist
    except Exception:
        return artist


def release_date(row: Mapping[str, Any]) -> date | None:
    raw = str(_get(row, "releasedate") or "").strip()
    if raw:
        for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
            try:
                parsed = datetime.strptime(raw[: len(fmt.replace("%Y", "yyyy"))], fmt)
                return parsed.date()
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(raw.replace("Z", "")).date()
        except ValueError:
            pass
    year = _as_int(_get(row, "release_year") or _get(row, "year"), 0)
    if 1000 <= year <= 3000:
        # A year alone has no month. Mid-year avoids treating every old album as
        # January and every new one as December.
        return date(year, 7, 1)
    return None


def age_days(row: Mapping[str, Any], today: date | None = None) -> int | None:
    released = release_date(row)
    if released is None:
        return None
    today = today or date.today()
    return max(0, (today - released).days)


def lb_signal(row_or_listens: Any, users: Any = None) -> float | None:
    """ListenBrainz signal, or None when the provider has no data.

    Zero is NOT popularity. A row with no listens and no users is unknown and
    must be preserved/excluded, never rated 1★.
    """
    if isinstance(row_or_listens, Mapping):
        listens = _as_int(_get(row_or_listens, "listenbrainz_listens"), 0)
        users = _as_int(_get(row_or_listens, "listenbrainz_users"), 0)
    else:
        listens = _as_int(row_or_listens, 0)
        users = _as_int(users, 0)
    if listens <= 0 and users <= 0:
        return None
    return 0.70 * math.log1p(max(0, listens)) + 0.30 * math.log1p(max(0, users))


def percentile_rank(value: float, sorted_population: list[float]) -> float:
    """Fraction of the population at or below *value*.

    0.90 therefore means "top 10%", 0.60 "top 40%". Empty population -> 0.
    """
    if not sorted_population:
        return 0.0
    return bisect_right(sorted_population, value) / len(sorted_population)


def _percentiles_for(values: list[tuple[str, float]]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(value for _, value in values)
    return {rid: percentile_rank(value, ordered) for rid, value in values}


def canonical_title(title: str) -> str:
    """Strip non-identity edition labels but keep performance identity."""
    text = str(title or "").strip()
    text = _NON_VERSION_QUALIFIER_RE.sub("", text)
    text = _TRAILING_QUALIFIER_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text


def live_base_title(title: str) -> str:
    """The underlying song title for a live rendition.

    ``canonical_title`` intentionally keeps performance identity, so
    "Song (Live)" and "Song" are different recordings. For deciding whether a
    studio counterpart EXISTS, we need the base song.
    """
    text = str(title or "")
    text = re.sub(
        r"\s*(?:[\(\[]\s*live\b[^)\]]*[\)\]]|\s*[-–—]\s*live\b.*$)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return canonical_title(text)


def _version_base_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """The key of the canonical (studio) recording underneath a version."""
    artist = canonical_key(row)[0]
    title = str(_get(row, "title") or "")
    kind = version_kind(row)
    if kind == "live":
        base = live_base_title(title)
    elif kind == "remix":
        base = re.sub(
            r"\s*[\(\[]\s*[^)\]]*\bremix(?:ed)?\b[^)\]]*[\)\]]",
            "",
            title,
            flags=re.IGNORECASE,
        )
        base = re.sub(
            r"\s*[-–—]\s*[^-–—]*\bremix(?:ed)?\b.*$",
            "",
            base,
            flags=re.IGNORECASE,
        )
        base = canonical_title(base)
    else:
        base = canonical_title(title)
    return artist, base


def version_kind(row: Mapping[str, Any]) -> str | None:
    title = str(_get(row, "title") or "")
    album = str(_get(row, "album") or "")
    haystack = f"{title} {album}"
    # ⚠️ LIVE IS IDENTITY-EVIDENCED, NOT A BARE WORD. Matching "\blive\b"
    # anywhere classified studio songs like "Live and Learn", "Live for the
    # Kill" and "Let Live" as live VERSIONS, so the collision guard preserved
    # them and the canonical selection treated them as non-studio. A live version
    # now requires the same evidence the cap uses: the ``is_live`` /
    # ``album_context_live`` flag, or an explicit "(Live)"/"- Live" title marker.
    # The existing album classifier supplies ``album_context_live`` for a genuine
    # live ALBUM, so no album-name regex is needed here.
    if has_explicit_live_marker(row):
        return "live"
    if _flag(row, "is_remix") or re.search(r"\bremix(?:ed)?\b", haystack, re.IGNORECASE):
        return "remix"
    if _flag(row, "is_acoustic") or re.search(r"\bacoustic\b|\bunplugged\b", haystack, re.IGNORECASE):
        return "acoustic"
    if re.search(r"\bdemo\b", haystack, re.IGNORECASE):
        return "demo"
    if _flag(row, "alternate_take"):
        return "alternate"
    return None


def is_protected_version(row: Mapping[str, Any]) -> bool:
    return version_kind(row) is not None


def has_explicit_live_marker(row: Mapping[str, Any]) -> bool:
    """True when a live RECORDING is positively evidenced, not merely a title word.

    ``version_kind`` matches the bare word "live" anywhere in title or album, so
    "Live and Learn", "Live for the Kill" and "Let Live" are classified as live
    even though they are studio songs. Those false positives must NOT be
    hard-capped. A genuine rendition is evidenced by:

    * the ``is_live`` / ``album_context_live`` flag, or
    * an explicit live qualifier in the TITLE — ``(Live)``, ``[Live …]`` or
      ``- Live`` — which is how every "Song (Live)" release is tagged.
    """
    if _flag(row, "is_live") or _flag(row, "album_context_live"):
        return True
    title = str(_get(row, "title") or "")
    return bool(
        re.search(r"[\(\[]\s*live\b", title, re.IGNORECASE)
        or re.search(r"\s[-–—]\s*live\b", title, re.IGNORECASE)
    )


def is_various_artists_album(row: Mapping[str, Any], cfg: dict[str, Any]) -> bool:
    """True when this row belongs to the VA absolute-rating path."""
    va_cfg = cfg.get("various_artists") or {}
    if not va_cfg.get("enabled", True):
        return False
    required = str(va_cfg.get("require_album_artist") or "Various Artists").strip().casefold()
    album_artist = str(_get(row, "album_artist") or "").strip().casefold()
    return bool(album_artist) and (
        album_artist == required or album_artist in _VARIOUS_ARTISTS
    )


def va_base_star(absolute_popularity: float, cfg: dict[str, Any]) -> int:
    """The absolute 0–100 VA mapping: 90/70/40/15."""
    thresholds = cfg["various_artists"]["star_thresholds"]
    if absolute_popularity >= float(thresholds["star_5"]):
        return 5
    if absolute_popularity >= float(thresholds["star_4"]):
        return 4
    if absolute_popularity >= float(thresholds["star_3"]):
        return 3
    if absolute_popularity >= float(thresholds["star_2"]):
        return 2
    return 1


def _stored_absolute_popularity(
    row: Mapping[str, Any],
    score_population: list[float],
    listener_population: list[float],
) -> float | None:
    """Approximate the VA absolute score when ListenBrainz has no row.

    A VA compilation track can carry Last.fm data while its LB row is missing
    (LB throttled, recording MBID absent). Preserving it verbatim left the UI
    with no star at all when the stored ``stars`` was 0. Rank the stored raw
    blend — then raw Last.fm listeners — against the same library population
    so the fallback still means "how popular is this against the catalogue".
    """
    minimum = 5
    score = _as_float(_get(row, "raw_score"))
    if score is None or score <= 0:
        score = _as_float(_get(row, "final_score"))
    if score is not None and score > 0 and len(score_population) >= minimum:
        return percentile_rank(float(score), score_population) * 100.0
    listeners = _as_int(_get(row, "lastfm_listeners"), 0)
    if listeners > 0 and len(listener_population) >= minimum:
        return percentile_rank(float(listeners), listener_population) * 100.0
    return None


def catalogue_artist(row: Mapping[str, Any], cfg: dict[str, Any]) -> str:
    """The artist whose catalogue ranks this row.

    Compilations use the REAL track artist by default. The config override is
    for users who deliberately want the album credit (e.g. a curated imprint)
    to supply the catalogue instead.

    ⚠️ A Various Artists container is NEVER a catalogue, even when that
    override is off. Ranking "Bomb the World" against the entire
    Various-Artists pool makes every compilation track's percentile meaningless.
    """
    album_artist = str(_get(row, "album_artist") or "").strip()
    if album_artist.casefold() in _VARIOUS_ARTISTS:
        return primary_artist(row)
    is_compilation = _flag(row, "is_compilation")
    if is_compilation and cfg["compilations"].get("actual_track_artist_catalogue", True):
        return primary_artist(row)
    if album_artist:
        try:
            from helpers.normalization_service import strip_guest_credit

            return strip_guest_credit(album_artist) or album_artist
        except Exception:
            return album_artist
    return primary_artist(row)


def canonical_key(row: Mapping[str, Any]) -> tuple[str, str]:
    artist = re.sub(r"\s+", " ", primary_artist(row).strip().casefold())
    return artist, canonical_title(str(_get(row, "title") or ""))


def _catalogue_version_title(row: Mapping[str, Any]) -> tuple[str, str]:
    """Title + version for catalogue identity.

    A live album routinely ships plainly titled tracks ("Enter Sandman") whose
    only version evidence is ``is_live`` / ``album_context_live``. Keying the
    catalogue by title alone let those rows collide with the studio song, so
    they inherited the studio recording's catalogue percentile instead of being
    ranked from their own signal.
    """
    return (
        canonical_title(str(_get(row, "title") or "")),
        version_kind(row) or "",
    )


def album_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """Album identity prefers the release group over a concrete pressing.

    Different pressings/reissues of one album share a release group; keying the
    cap on the concrete release ID split one album into several cap budgets.
    """
    release_group = str(
        _get(row, "musicbrainz_releasegroupid")
        or _get(row, "musicbrainz_release_groupid")
        or _get(row, "release_group_mbid")
        or ""
    ).strip()
    if release_group:
        return ("releasegroup", release_group.casefold())
    release = str(
        _get(row, "musicbrainz_albumid")
        or _get(row, "musicbrainz_album_mbid")
        or ""
    ).strip()
    if release:
        return ("mbid", release.casefold())
    album_artist = str(_get(row, "album_artist") or track_artist(row) or "").strip().casefold()
    album = str(_get(row, "album") or "").strip().casefold()
    return ("name", f"{album_artist}\u0000{album}")


def _canonical_preference(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        1 if is_protected_version(row) else 0,
        1 if _flag(row, "is_compilation") else 0,
        0 if str(_get(row, "recording_mbid") or "").strip() else 1,
        -(lb_signal(row) or 0.0),
        -_as_int(_get(row, "stars"), 0),
        -(1 if _get(row, "file_path") else 0),
    )


def choose_canonical(rows: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]:
    return min(rows, key=_canonical_preference)


_ALBUM_TYPE_FIELDS = (
    "musicbrainz_albumtype",
    "musicbrainz_album_type",
    "spotify_album_type",
    "releasetype",
    "detected_album_type",
    "album_type",
)


def _album_is_live_album(rows: list[Mapping[str, Any]]) -> bool:
    """True when this album group is a live release, not just a live cut.

    Reuses the central ``is_live_album_context`` rule: an explicit live album
    type wins, otherwise at least 60% of the album's rows must be live. Live
    albums routinely have low ListenBrainz coverage, so V2 must not treat that
    coverage gap as a reason to keep pre-live/stale stars.
    """
    if not rows:
        return False
    type_text = " ".join(
        sorted(
            {
                str(_get(row, field) or "").strip().casefold()
                for row in rows
                for field in _ALBUM_TYPE_FIELDS
                if str(_get(row, field) or "").strip()
            }
        )
    )
    try:
        from services.popularity.popularity_math import (
            LIVE_ALBUM_TRACK_FRACTION,
            is_live_album_context,
        )

        return is_live_album_context(
            rows,
            album_type=type_text,
            fraction=LIVE_ALBUM_TRACK_FRACTION,
        )
    except Exception:
        if "live" in type_text:
            return True
        live_count = sum(
            1 for row in rows
            if _flag(row, "is_live") or _flag(row, "album_context_live")
        )
        return live_count >= math.ceil(len(rows) * 0.6)


def _is_user_manual_rating(row: Mapping[str, Any]) -> bool:
    """A genuine user choice. ``rating_manual`` is the authoritative flag."""
    if _flag(row, "rating_manual"):
        return True
    return (
        str(_get(row, "rating_source") or "").strip().casefold() == "user"
        or str(_get(row, "single_confidence") or "").strip().casefold() == "user"
    )


def _input_rating_origin(row: Mapping[str, Any]) -> str:
    if _is_user_manual_rating(row):
        return "user"
    explicit = str(_get(row, "rating_origin") or "").strip().casefold()
    if explicit in {"v2", "legacy", "fallback", "inherit"}:
        return explicit
    if explicit == "user":
        return "user"
    source = str(_get(row, "rating_source") or "").strip().casefold()
    if source in {"popularr_v2", "popularr_v2_engine", "v2"}:
        return "v2"
    try:
        if int(_get(row, "rating_engine_version") or 0) == 2:
            return "v2"
    except (TypeError, ValueError):
        pass
    return "legacy"


def _lastfm_enabled(cfg: Mapping[str, Any]) -> bool:
    override = cfg.get("lastfm_enabled")
    if override is not None:
        return bool(_flag({"x": override}, "x"))
    try:
        from services.popularity.popularity_config import (
            lastfm_integration_enabled,
        )

        return bool(lastfm_integration_enabled())
    except Exception:
        try:
            from helpers.config_helpers import get_config

            raw = get_config()
            return bool(
                ((raw.get("api_integrations") or {}).get("lastfm") or {}).get(
                    "enabled", False
                )
            )
        except Exception:
            return False


def _parse_stored_score_inputs(row: Mapping[str, Any]) -> list[str] | None:
    raw = _get(row, "stored_score_inputs")
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            import json

            decoded = json.loads(text)
        except Exception:
            cleaned = re.sub(r"[\[\]\"']", " ", text)
            decoded = [part.strip() for part in re.split(r"[,;|\s]+", cleaned)]
        else:
            raw = decoded
    if isinstance(raw, Mapping):
        tokens = []
        for key, value in raw.items():
            if value:
                tokens.append(str(key).strip().casefold())
        return sorted(set(t for t in tokens if t))
    if isinstance(raw, (list, tuple, set, frozenset)):
        return sorted({
            str(item).strip().casefold()
            for item in raw
            if str(item).strip()
        })
    token = str(raw).strip().casefold()
    return [token] if token else None


def _inferred_stored_score_inputs(row: Mapping[str, Any]) -> list[str]:
    tokens: set[str] = set()
    if (
        _as_int(_get(row, "listenbrainz_listens"), 0) > 0
        or _as_int(_get(row, "listenbrainz_users"), 0) > 0
        or _as_float(_get(row, "listenbrainz_score")) not in (None, 0.0)
    ):
        tokens.add("lb")
    if (
        _as_int(_get(row, "lastfm_listeners"), 0) > 0
        or _as_int(_get(row, "lastfm_playcount"), 0) > 0
        or _as_float(_get(row, "lastfm_score")) not in (None, 0.0)
    ):
        tokens.add("lastfm")
    if _as_float(_get(row, "age_score")) not in (None, 0.0):
        tokens.add("age")
    return sorted(tokens)


def _stored_score_inputs_for(row: Mapping[str, Any]) -> list[str] | None:
    explicit = _parse_stored_score_inputs(row)
    if explicit is not None:
        return explicit
    inferred = _inferred_stored_score_inputs(row)
    return inferred or None


def _stored_score_allowed(row: Mapping[str, Any], cfg: Mapping[str, Any]) -> bool:
    if _lastfm_enabled(cfg):
        return True
    inputs = _parse_stored_score_inputs(row)
    if inputs is None:
        # Old rows: only trust the stored score when no Last.fm evidence exists.
        return not (
            _as_int(_get(row, "lastfm_listeners"), 0) > 0
            or _as_int(_get(row, "lastfm_playcount"), 0) > 0
            or _as_float(_get(row, "lastfm_score")) not in (None, 0.0)
        )
    return "lastfm" not in inputs


def _stored_score_value(row: Mapping[str, Any]) -> float | None:
    for key in ("raw_score", "final_score", "popularity", "popularity_score"):
        value = _as_float(_get(row, key))
        if value is not None and value > 0:
            return float(value)
    return None


def _is_non_version_recording(row: Mapping[str, Any]) -> bool:
    kind = version_kind(row)
    if kind in {"live", "remix", "demo", "acoustic"}:
        return False
    vc = version_class(row).value
    return vc not in {
        "LIVE",
        "REMIX",
        "DEMO",
        "ACOUSTIC",
        "RADIO_EDIT",
        "ALTERNATE_LANGUAGE",
        "BONUS_TRACK",
    }


def _recording_identity_for_canonical(row: Mapping[str, Any]) -> str:
    recording = str(_get(row, "recording_mbid") or "").strip()
    if recording:
        return f"mbid:{recording.casefold()}"
    rid = str(_get(row, "recording_id") or recording_id(row) or "").strip()
    if rid:
        return f"rid:{rid.casefold()}"
    return f"row:{track_id(row)}"


def _canonical_song_key(row: Mapping[str, Any]) -> str:
    explicit = str(_get(row, "canonical_song_id") or "").strip()
    if explicit:
        return explicit
    if not str(_get(row, "title") or "").strip():
        return ""
    return canonical_song_id(row)


def _canonical_lb_signals(
    rows: list[Mapping[str, Any]],
) -> tuple[dict[str, float], dict[str, float]]:
    by_song: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    by_work: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    for row in rows:
        if not _is_non_version_recording(row):
            continue
        listens = _as_int(_get(row, "listenbrainz_listens"), 0)
        users = _as_int(_get(row, "listenbrainz_users"), 0)
        if listens <= 0 and users <= 0:
            continue
        song = _canonical_song_key(row)
        rec_key = _recording_identity_for_canonical(row)
        if song:
            previous = by_song[song].get(rec_key, (0, 0))
            by_song[song][rec_key] = (
                max(previous[0], listens), max(previous[1], users)
            )
        work = str(_get(row, "musicbrainz_workid") or "").strip().casefold()
        if work:
            previous = by_work[work].get(rec_key, (0, 0))
            by_work[work][rec_key] = (
                max(previous[0], listens), max(previous[1], users)
            )

    def _combined(recordings: Mapping[str, tuple[int, int]]) -> float | None:
        listens = sum(listens for listens, _users in recordings.values())
        users = max((users for _listens, users in recordings.values()), default=0)
        if listens <= 0 and users <= 0:
            return None
        return lb_signal({
            "listenbrainz_listens": listens,
            "listenbrainz_users": users,
        })

    return (
        {key: signal for key, recordings in by_song.items()
         if (signal := _combined(recordings)) is not None},
        {key: signal for key, recordings in by_work.items()
         if (signal := _combined(recordings)) is not None},
    )


def _artist_median_listens(rows: list[Mapping[str, Any]], cfg: Mapping[str, Any]) -> dict[str, float]:
    populations: dict[str, list[int]] = defaultdict(list)
    for row in rows:
        listens = _as_int(_get(row, "listenbrainz_listens"), 0)
        if listens <= 0:
            continue
        artist = catalogue_artist(row, cfg).casefold()
        populations[artist].append(listens)
    return {
        artist: float(statistics.median(values))
        for artist, values in populations.items()
        if values
    }


def _build_studio_counterpart_index(
    rows: list[Mapping[str, Any]],
    album_comp_cache: Mapping[tuple[str, str], bool],
    cfg: Mapping[str, Any],
) -> dict[str, list[Mapping[str, Any]]]:
    """Pre-index eligible studio candidates by canonical title (ONE pass).

    ``_find_studio_counterpart`` used to scan every prepared row (70k+) for
    every compilation track with a low ListenBrainz count, and re-evaluated
    ``_album_is_compilation`` for each candidate. That made the whole-library
    rating pass take ~17 minutes on a real catalogue. Filtering and bucketing
    once keeps the scan linear while producing the same first match in row
    order.
    """
    index: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for candidate in rows:
        if is_protected_version(candidate):
            continue
        if not _is_non_version_recording(candidate):
            continue
        if is_various_artists_album(candidate, cfg):
            continue
        if album_comp_cache.get(album_key(candidate), False):
            continue
        mbid = str(_get(candidate, "recording_mbid") or "").strip().casefold()
        if not mbid:
            continue
        title = canonical_title(str(_get(candidate, "title") or ""))
        if title:
            index[title].append(candidate)
    return index


def _find_studio_counterpart(
    row: Mapping[str, Any],
    candidates: Iterable[Mapping[str, Any]],
    cfg: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    row_mbid = str(_get(row, "recording_mbid") or "").strip().casefold()
    row_artist = primary_artist(row).casefold()
    row_title = canonical_title(str(_get(row, "title") or ""))
    row_duration = _as_float(_get(row, "duration"))
    row_artist_mbid = str(_get(row, "musicbrainz_artistid") or "").strip().casefold()
    for candidate in candidates:
        if candidate is row or is_protected_version(candidate):
            continue
        if not _is_non_version_recording(candidate):
            continue
        if cfg is not None and is_various_artists_album(candidate, cfg):
            continue
        c_mbid = str(_get(candidate, "recording_mbid") or "").strip().casefold()
        if not row_mbid or not c_mbid or row_mbid == c_mbid:
            continue
        c_artist_mbid = str(
            _get(candidate, "musicbrainz_artistid") or ""
        ).strip().casefold()
        if row_artist_mbid and c_artist_mbid:
            if row_artist_mbid != c_artist_mbid:
                continue
        elif primary_artist(candidate).casefold() != row_artist:
            continue
        if canonical_title(str(_get(candidate, "title") or "")) != row_title:
            continue
        c_duration = _as_float(_get(candidate, "duration"))
        if row_duration and c_duration and abs(row_duration - c_duration) > 3.0:
            continue
        return candidate
    return None


def _album_is_playlist_album(
    rows: list[Mapping[str, Any]], cfg: Mapping[str, Any] | None
) -> bool:
    if not rows:
        return False
    album = " ".join(
        sorted(
            {
                str(_get(row, "album") or "").strip()
                for row in rows
                if str(_get(row, "album") or "").strip()
            }
        )
    )
    patterns = (
        (cfg or {}).get("compilations", {}).get("playlist_album_patterns")
        or []
    )
    return any(
        re.search(pattern, album, re.IGNORECASE)
        for pattern in patterns
        if str(pattern).strip()
    )


def _album_is_compilation(rows: list[Mapping[str, Any]]) -> bool:
    if any(_flag(row, "is_compilation") for row in rows):
        return True
    if any(str(_get(row, "album_artist") or "").strip().casefold() in _VARIOUS_ARTISTS for row in rows):
        return True
    album = str(_get(rows[0], "album") or "") if rows else ""
    return bool(_GENERIC_COMPILATION_RE.search(album))


def _album_is_ranked(rows: list[Mapping[str, Any]], patterns: list[str]) -> bool:
    album = " ".join(
        {
            str(_get(row, "album") or "")
            for row in rows
        }
    )
    return any(re.search(pattern, album, re.IGNORECASE) for pattern in patterns)


def _album_core(rows: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """One canonical, non-version row per title for the album curve.

    A live-only / acoustic-only album has no non-version rows at all. Returning
    an empty list made every track in it report ``album_percentile = 0.0``,
    ``album_tier = weak`` and ``album_strength = None`` — then DEEP_CUT_2
    demoted well-known live tracks to 2★. Fall back to one canonical rendition
    per title from the album itself so the album still has a meaningful curve.
    """
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if is_protected_version(row):
            continue
        if _flag(row, "alternate_take"):
            continue
        recording_mbid = str(_get(row, "recording_mbid") or "").strip().casefold()
        grouped[
            f"mbid:{recording_mbid}"
            if recording_mbid
            else (
                canonical_song_id(row)
                or canonical_title(str(_get(row, "title") or ""))
            )
        ].append(row)
    core = [choose_canonical(candidates) for candidates in grouped.values()]
    if core:
        return core

    fallback: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if _flag(row, "alternate_take"):
            continue
        fallback[
            canonical_song_id(row)
            or canonical_title(str(_get(row, "title") or ""))
        ].append(row)
    return [choose_canonical(candidates) for candidates in fallback.values()]


def _age_bucket(age: int, windows: list[int]) -> int:
    for index, upper in enumerate(windows):
        if age <= upper:
            return index
    return len(windows)


def _bucket_label(index: int, windows: list[int]) -> str:
    lower = 0 if index == 0 else windows[index - 1] + 1
    if index >= len(windows):
        return f"{windows[-1] + 1}d+"
    return f"{lower}-{windows[index]}d"


def _median_for_bucket(
    bucket: int,
    buckets: dict[int, list[float]],
    cache: dict[tuple[int, int], tuple[float, str]],
    minimum: int,
    windows: list[int],
) -> tuple[float, str]:
    if not buckets:
        return 0.0, "global"
    # Bucket indexes run 0..len(windows), including the final "older" bucket.
    # Some buckets can be empty, so len(buckets) is NOT the maximum index.
    max_index = len(windows)
    for expansion in range(0, max_index + 1):
        key = (bucket, expansion)
        if key in cache:
            return cache[key]
        lo = max(0, bucket - expansion)
        hi = min(max_index, bucket + expansion)
        values: list[float] = []
        for index in range(lo, hi + 1):
            values.extend(buckets.get(index, []))
        if len(values) >= minimum or (lo == 0 and hi == max_index):
            median = float(statistics.median(values)) if values else 0.0
            labels = (
                _bucket_label(lo, windows)
                if lo == hi
                else f"{_bucket_label(lo, windows)}..{_bucket_label(hi, windows)}"
            )
            cache[key] = (median, labels)
            return cache[key]
    all_values = [value for values in buckets.values() for value in values]
    median = float(statistics.median(all_values)) if all_values else 0.0
    cache[(bucket, max_index + 1)] = (median, "global")
    return cache[(bucket, max_index + 1)]


def album_strength(core_rows: list[Mapping[str, Any]], signals: Mapping[str, float]) -> float | None:
    values = [signals[track_id(row)] for row in core_rows if track_id(row) in signals]
    if len(values) < 3:
        return None
    values.sort(reverse=True)
    strongest = max(1, math.ceil(len(values) * 0.5))
    return sum(values[:strongest]) / strongest


def album_tier(strength: float | None, best_strength: float | None, cfg: dict[str, Any]) -> str:
    if strength is None or best_strength is None or best_strength <= 0:
        return "weak"
    relative = strength / best_strength
    if relative >= 0.75:
        return "peak"
    if relative >= 0.40:
        return "solid"
    if relative >= 0.20:
        return "minor"
    return "weak"


def base_curve_star(adjusted_score: float, cfg: dict[str, Any]) -> int:
    curve = cfg["base_curve"]
    if adjusted_score >= curve["star_5_candidate"]:
        return 5
    if adjusted_score >= curve["star_4_candidate"]:
        return 4
    if adjusted_score >= curve["star_3"]:
        return 3
    if adjusted_score >= curve["star_2"]:
        return 2
    return 1


def apply_short_track_cap(result: RatingV2Result, row: Mapping[str, Any]) -> bool:
    """Hold very short tracks at the configured star ceiling.

    V1 applied ``statistics.short_track_star_cap`` in finalise; V2 replaced the
    V1 passes but never carried this rule, so 27–69 second interludes kept 4–5★
    (521 rows in the 2026-12-14 report). The cap is a final safety clamp, not a
    scoring input: an explicit user rating is still protected.
    """
    try:
        from helpers.config_helpers import get_short_track_star_cap_config

        cap = get_short_track_star_cap_config()
    except Exception:
        return False
    if not cap.get("enabled"):
        return False
    max_duration = float(cap.get("max_duration_seconds") or 0)
    max_stars = int(cap.get("max_stars") or 0)
    if max_duration <= 0 or max_stars < 1 or max_stars >= 5:
        return False
    if result.stars <= max_stars:
        return False
    if result.rating_origin == "user" or result.diagnostic == "USER_MANUAL_RATING" or (
        result.preserved and (
            "USER_MANUAL_RATING" in result.tokens or "PRESERVED_USER" in result.tokens
        )
    ):
        return False
    if str(result.single_confidence or "").strip().casefold() == "user":
        return False
    duration = _as_float(_get(row, "duration"))
    if duration is None or duration <= 0 or duration >= max_duration:
        return False
    result.stars = max_stars
    result.demotion_reason = "SHORT_TRACK_CAP"
    result.five_star_route = None
    result.five_star_slot_rank = None
    result.five_star_candidate = False
    _mark_final_token(result, "SHORT_TRACK_CAP")
    return True


def apply_deep_cut_two_star(
    result: RatingV2Result, cfg: Mapping[str, Any] | None
) -> bool:
    """Lower a true album deep cut from 3★ to 2★.

    ⭐ THE 3★ FLOOR IS NOT ALWAYS RIGHT. A non-single track in the album's
    lowest decile is a deep cut; V2's base curve/cap otherwise leaves it at 3★
    on a strong album (the reported "no tracks under 3★"). Only a track that
    is already 3★, sits at or below ``album_percentile_max``, and has no
    high/medium single evidence is eligible. Real singles, 4★/5★ tracks, VA
    compilations and preserved rows are untouched.
    """
    rule = (cfg or {}).get("deep_cut_two_star") or {}
    if not bool(rule.get("enabled", False)):
        return False
    if result.preserved or result.fallback_pending or not result.coverage_ok:
        return False
    if result.rating_origin == "user":
        return False
    if result.va_mode or result.single_artist_compilation:
        return False
    if int(result.stars or 0) != 3:
        return False
    pct = result.album_percentile
    if pct is None:
        return False
    try:
        threshold = float(rule.get("album_percentile_max", 0.15) or 0.0)
    except (TypeError, ValueError):
        threshold = 0.15
    if float(pct) > threshold:
        return False
    if str(result.single_confidence or "").strip().casefold() in {
        "high",
        "medium",
    }:
        return False
    result.stars = 2
    _mark_final_token(result, "DEEP_CUT_2")
    result.demotion_reason = result.demotion_reason or "DEEP_CUT_2"
    return True


def upper_tier_max(core_count: int, cfg: dict[str, Any]) -> int:
    limits = cfg["upper_tier_limits"]
    for band in limits["track_bands"]:
        if band["min_tracks"] <= core_count <= band["max_tracks"]:
            return max(0, band["max_4plus"])
    if core_count >= limits["large_album_min_tracks"]:
        return min(
            limits["large_album_maximum"],
            max(0, int(round(core_count * limits["large_album_ratio"]))),
        )
    return max(0, core_count)


def _track_band(core_count: int, cfg: dict[str, Any]) -> dict[str, Any] | None:
    for band in cfg["upper_tier_limits"]["track_bands"]:
        if band["min_tracks"] <= core_count <= band["max_tracks"]:
            return band
    return None


def five_star_slots(core_count: int, tier: str, cfg: dict[str, Any]) -> int:
    """5★ positions for this album size and strength tier.

    The ceiling is a SCARCE album resource: a 4-track EP gets ONE ordinary 5★
    (two only when the album is peak), not the same three a 10-track album has.
    """
    band = _track_band(core_count, cfg)
    key = "max_5_peak" if tier == "peak" else "max_5_normal"
    if band is not None and key in band:
        return max(0, int(band[key]))
    limits = cfg["upper_tier_limits"]
    if key in limits:
        return max(0, int(limits[key]))
    five = cfg["five_star"]
    return int(five["slots_peak"] if tier == "peak" else five["slots_normal"])


def single_exception_limit(core_count: int, cfg: dict[str, Any]) -> int:
    """Extra upper-tier slots confirmed/high singles may occupy (+0..+2)."""
    limits = cfg["upper_tier_limits"]
    if not limits.get("single_exceptions_enabled", True):
        return 0
    band = _track_band(core_count, cfg)
    if band is not None and "single_exceptions" in band:
        return max(0, int(band["single_exceptions"]))
    return max(0, int(limits.get("single_exceptions", 0)))


def _is_strong_single(value: Any) -> bool:
    """Confirmed or high-confidence single — may use the upper-tier exception."""
    return str(value or "").strip().casefold() in ("confirmed", "high", "user")


def _is_confirmed_single(value: Any) -> bool:
    """Exact MusicBrainz Single relationship (or a manual user verdict)."""
    return str(value or "").strip().casefold() in ("confirmed", "user")


_STRONG_SINGLE_CLASSES = frozenset({
    "HIGH", "CONFIRMED", "CONFIRMED_ALBUM_CYCLE", "USER",
})
_CONFIRMED_SINGLE_CLASSES = frozenset({
    "CONFIRMED", "CONFIRMED_ALBUM_CYCLE", "USER",
})


def _single_class_value(row: Mapping[str, Any]) -> str:
    return str(
        row.get("_v2_single_class")
        or _get(row, "single_confidence_class")
        or ""
    ).strip().upper()


def _effective_single_confidence(row: Mapping[str, Any]) -> str:
    legacy = str(_get(row, "single_confidence") or "low").strip().casefold()
    cls = _single_class_value(row)
    mapped = {
        "HIGH": "high",
        "CONFIRMED": "confirmed",
        "CONFIRMED_ALBUM_CYCLE": "confirmed",
        "USER": "user",
        "MEDIUM": "medium",
        "LOW": "low",
        "NONE": "low",
        "UNVERIFIED": "low",
    }.get(cls)
    return mapped or legacy


def _row_is_strong_single(row: Mapping[str, Any]) -> bool:
    cls = _single_class_value(row)
    if cls:
        return cls in _STRONG_SINGLE_CLASSES
    return _is_strong_single(_get(row, "single_confidence"))


def _row_is_confirmed_single(row: Mapping[str, Any]) -> bool:
    cls = _single_class_value(row)
    if cls:
        return cls in _CONFIRMED_SINGLE_CLASSES
    return _is_confirmed_single(_get(row, "single_confidence"))


def _result_is_strong_single(
    result: RatingV2Result, row: Mapping[str, Any] | None = None
) -> bool:
    cls = str(result.single_confidence_class or "").strip().upper()
    if not cls and row is not None:
        cls = _single_class_value(row)
    if cls:
        return cls in _STRONG_SINGLE_CLASSES
    return _is_strong_single(result.single_confidence)


def _result_is_confirmed_single(
    result: RatingV2Result, row: Mapping[str, Any] | None = None
) -> bool:
    cls = str(result.single_confidence_class or "").strip().upper()
    if not cls and row is not None:
        cls = _single_class_value(row)
    if cls:
        return cls in _CONFIRMED_SINGLE_CLASSES
    return _is_confirmed_single(result.single_confidence)


def _preserved(row: Mapping[str, Any], reason: str, diagnostic: str, signal: float | None) -> RatingV2Result:
    origin = _input_rating_origin(row)
    tokens = [reason]
    token = f"PRESERVED_{origin.upper()}"
    if token not in tokens:
        tokens.append(token)
    return RatingV2Result(
        track_id=track_id(row),
        stars=_as_int(_get(row, "stars"), 0),
        reason=reason,
        lb_signal=signal,
        single_confidence=str(_get(row, "single_confidence") or "low"),
        coverage_ok=False,
        diagnostic=diagnostic,
        preserved=True,
        tokens=tokens,
        rating_origin=origin,
        lb_signal_source=str(row.get("_v2_lb_signal_source") or "") or None,
        lb_identity_suspect=bool(row.get("_v2_lb_identity_suspect")),
        lb_identity_reason=str(row.get("_v2_lb_identity_reason") or "") or None,
        album_class=str((row.get("_v2_album_meta") or {}).get("album_class") or "") or None,
        stored_score_inputs=_stored_score_inputs_for(row),
        coverage_fraction=_as_float(row.get("_v2_coverage_fraction")),
    )


def _fill_unrated_preserved(
    result: RatingV2Result,
    row: Mapping[str, Any],
    cfg: dict[str, Any],
    absolute_population: list[float],
    score_population: list[float],
    listener_population: list[float],
    catalogue_too_small: bool = False,
) -> None:
    """Give a preserved row with no rating a star from remaining evidence.

    Coverage preservation is meant to keep an existing V1/manual value, not to
    leave a never-rated track blank. A short single (``album_tracks_min``) or a
    sparse album can fail coverage even when the track has its own LB signal.
    Prefer the credited artist's catalogue percentile with a neutral album
    term, then the absolute LB percentile, then stored provider popularity.
    """
    if result.stars > 0 or not result.preserved:
        return
    if result.diagnostic in ("USER_MANUAL_RATING", "LEGACY_OVERRIDE"):
        return
    # ⚠️ A FALLBACK IS NOT EVIDENCE. Missing ListenBrainz means the signal is
    # UNKNOWN, not "popular"; a catalogue/stored-score fallback may only fill a
    # missing star, never promote it to the top tiers. With no LB data it is
    # capped at 3★; with LB evidence a fallback may reach 4★, but never 5★.
    _no_lb_data = (
        result.diagnostic == "NO_LB_DATA"
        or result.lb_signal is None
    )
    _fallback_cap = 3 if _no_lb_data else 4
    cat = row.get("_v2_catalogue_pct")
    if cat is not None:
        adjusted = (
            cfg["scoring"]["catalogue_weight"] * float(cat)
            + cfg["scoring"]["album_weight"] * 0.5
        )
        stars = base_curve_star(adjusted, cfg)
        if catalogue_too_small:
            stars = min(stars, 4)
        stars = min(stars, _fallback_cap)
        result.stars = stars
        result.base_star = stars
        result.adjusted_score = adjusted
        result.tokens.append("UNRATED_CATALOGUE_FALLBACK")
        if _no_lb_data:
            result.tokens.append("FALLBACK_NO_LB_CAP3")
        result.preserved = False
        return
    absolute: float | None = None
    if result.lb_signal is not None and absolute_population:
        absolute = percentile_rank(
            float(result.lb_signal), absolute_population
        ) * 100.0
    if absolute is None:
        absolute = _stored_absolute_popularity(
            row, score_population, listener_population
        )
    if absolute is not None:
        stars = min(_fallback_cap, va_base_star(absolute, cfg))
        result.stars = stars
        result.base_star = stars
        result.absolute_popularity = absolute
        result.adjusted_score = absolute / 100.0
        result.tokens.append("UNRATED_ABSOLUTE_FALLBACK")
        if _no_lb_data:
            result.tokens.append("FALLBACK_NO_LB_CAP3")
        result.preserved = False


def _result_tokens(result: RatingV2Result) -> str:
    return " + ".join(dict.fromkeys(token for token in result.tokens if token))


def _mark_final_token(result: RatingV2Result, token: str) -> None:
    if not token:
        return
    result.tokens = [existing for existing in result.tokens if existing != token]
    result.tokens.append(token)


def finalize_rating_result(result: RatingV2Result) -> None:
    """Finalize reason, final stars and a stale 5★ route consistently."""
    result.reason = _result_tokens(result)
    if result.preserved and not result.reason:
        result.reason = result.diagnostic or "PRESERVED"
    if result.route_stars is None:
        result.route_stars = int(result.stars or 0)
    result.final_stars = int(result.stars or 0)
    if int(result.stars or 0) == 5:
        if not result.five_star_route:
            result.five_star_route = _five_star_route(result)
    else:
        result.five_star_route = None
        result.five_star_slot_rank = None


#: Tokens that are themselves a complete 5★ justification.
_FIVE_STAR_ROUTE_TOKENS: tuple[str, ...] = (
    "INHERIT_CANONICAL",
    "CATALOGUE_STANDOUT",
    "HIGH_SINGLE",
    "ALBUM_STANDOUT",
    "FIVE_STAR_SLOT",
    "SLOT_FILL",
    "FIVE_STAR_FILL",
    "COMPILATION_INHERIT",
    "RANKED_COMPILATION_PROMOTION",
    "SINGLE_ARTIST_COMPILATION_CANONICAL_5",
    "SINGLE_ARTIST_COMPILATION_HIGH_SINGLE_5",
    "VA_HIGH_SINGLE",
)


def _five_star_route(result: RatingV2Result) -> str:
    """A name for WHY this result is 5★. Never returns a blank string.

    A blank route made 5★ unexplainable in the comparison export (reported:
    4,319 5★ rows with an empty route). Every branch below names its source, so
    the reason is always readable straight from the route column.
    """
    tokens = set(result.tokens)
    if result.preserved:
        if (
            result.rating_origin == "user"
            or "USER_MANUAL_RATING" in tokens
            or "PRESERVED_USER" in tokens
        ):
            return "PRESERVED_USER_MANUAL_RATING"
        if "PRESERVED_LEGACY" in tokens or "LEGACY_OVERRIDE" in tokens:
            return "PRESERVED_LEGACY_OVERRIDE"
        return f"PRESERVED_{result.diagnostic or result.reason or 'UNKNOWN'}"
    if result.va_mode:
        if "VA_HIGH_SINGLE" in tokens:
            return "VA_HIGH_SINGLE"
        if result.absolute_popularity is not None and float(
            result.absolute_popularity
        ) >= 90.0:
            return "VA_ABSOLUTE_90_PLUS"
        return "VA_ABSOLUTE"
    if result.single_artist_compilation:
        if "COMPILATION_INHERIT" in tokens:
            return "COMPILATION_INHERIT"
        for name in (
            "SINGLE_ARTIST_COMPILATION_CANONICAL_5",
            "SINGLE_ARTIST_COMPILATION_HIGH_SINGLE_5",
        ):
            if name in tokens:
                return name
        return "SINGLE_ARTIST_COMPILATION_5"
    if "COMPILATION_INHERIT" in tokens:
        return "COMPILATION_INHERIT"
    for name in _FIVE_STAR_ROUTE_TOKENS:
        if name in tokens:
            return name
    return "BASE_5"


def _apply_album_upper_caps(
    album_groups: Mapping[tuple[str, str], list[Mapping[str, Any]]],
    album_meta: Mapping[tuple[str, str], dict[str, Any]],
    results: Mapping[str, RatingV2Result],
    cfg: Mapping[str, Any],
) -> None:
    """Enforce 5★ and 4★+ album ceilings, including preserved/legacy rows.

    Genuine user ratings are the only rows exempt from the cap. Pending
    fallback rows are skipped until the C4 fallback chain resolves them.
    """
    for key, group in album_groups.items():
        meta = album_meta[key]
        cap_core = int(meta.get("cap_core_count", meta["core_count"]))
        cap = upper_tier_max(cap_core, cfg)
        rated = [
            results[track_id(row)]
            for row in group
            if track_id(row) in results
            and results[track_id(row)].is_core_track
            and not results[track_id(row)].va_mode
            and (
                not results[track_id(row)].single_artist_compilation
                or results[track_id(row)].rating_origin == "inherit"
            )
            and not results[track_id(row)].fallback_pending
            and results[track_id(row)].rating_origin != "user"
        ]
        five = [result for result in rated if result.stars == 5]
        allowed_five = five_star_slots(cap_core, meta["tier"], cfg)
        five.sort(
            key=lambda result: (
                0 if not result.preserved else 1,
                float(result.catalogue_percentile or 0.0),
                float(result.album_percentile or 0.0),
                float(result.adjusted_score or 0.0),
            ),
            reverse=True,
        )
        for result in five[allowed_five:]:
            result.stars = 4
            result.demotion_reason = result.demotion_reason or "UPPER_TIER_CAP"
            _mark_final_token(result, "UPPER_TIER_CAP")
            result.five_star_candidate = False
            result.five_star_slot_rank = None
            result.five_star_route = None
        five = five[:allowed_five]
        fours = [result for result in rated if result.stars == 4]
        max_exceptions = single_exception_limit(cap_core, cfg)
        ordinary_budget = cap
        fours.sort(
            key=lambda result: (
                0 if not result.preserved else 1,
                0.0 if result.single_exception else 1.0,
                float(result.catalogue_percentile or 0.0),
                float(result.album_percentile or 0.0),
                float(result.adjusted_score or 0.0),
                str(result.canonical_song_id or ""),
            ),
            reverse=True,
        )
        keep_ordinary = max(0, ordinary_budget - len(five))
        kept = fours[:keep_ordinary]
        remaining = fours[keep_ordinary:]
        kept_single = 0
        for result in remaining:
            if result.single_exception and kept_single < max_exceptions:
                kept.append(result)
                kept_single += 1

        for _single in list(kept):
            if not _single.single_exception:
                continue
            for _cand in fours:
                if _cand in kept or _cand.single_exception:
                    continue
                if deep_cut_displaces(_cand, _single, cfg):
                    kept.remove(_single)
                    kept.append(_cand)
                    _single.stars = 3
                    _single.demotion_reason = "DEEP_CUT_DISPLACEMENT"
                    _single.tokens = ["DEEP_CUT_DISPLACEMENT"]
                    _cand.tokens.append("DEEP_CUT_DISPLACED")
                    break

        for result in fours:
            if result in kept:
                continue
            if result.stars >= 4:
                result.stars = 3
            result.demotion_reason = result.demotion_reason or "UPPER_TIER_CAP"
            if "DEEP_CUT_DISPLACEMENT" in result.tokens:
                _mark_final_token(result, "DEEP_CUT_DISPLACEMENT")
            else:
                _mark_final_token(result, "UPPER_TIER_CAP")
        for rank, result in enumerate(kept, start=1):
            result.upper_tier_rank = rank
            if result.single_exception:
                result.single_cap_exception = True
        count = sum(1 for result in rated if result.stars >= 4)
        for result in rated:
            result.upper_tier_count = count
            result.upper_tier_max = cap + min(
                sum(1 for r in fours if r.single_exception), max_exceptions
            )


def rate_library(
    rows: Iterable[Mapping[str, Any]],
    config: dict[str, Any] | None = None,
    *,
    today: date | None = None,
) -> dict[str, RatingV2Result]:
    """Rate every supplied track. Returns ``track_id -> RatingV2Result``."""
    cfg = config or get_rating_v2_config()
    prepared = [dict(row) for row in rows]
    prepared = [row for row in prepared if track_id(row)]
    if not prepared:
        return {}

    for row in prepared:
        own_signal = lb_signal(row)
        row["_v2_own_signal"] = own_signal
        row["_v2_signal"] = own_signal
        row["_v2_age"] = age_days(row, today)
        row["_v2_origin"] = _input_rating_origin(row)
        row["_v2_stored_score_inputs"] = _stored_score_inputs_for(row)
        row["_v2_lb_identity_suspect"] = False
        row["_v2_lb_identity_reason"] = None
        row["_v2_lb_signal_source"] = (
            "recording" if own_signal is not None else None
        )

    # ── Phase 2 evidence annotations (SPEC §5, §8, §12) ─────────────────
    _config_version = config_version(cfg)
    for row in prepared:
        row["_v2_lb_reliability"] = lb_reliability(
            _get(row, "listenbrainz_listens"),
            _get(row, "listenbrainz_users"),
            cfg,
        )
        row["_v2_config_version"] = _config_version
        _legacy_single = str(_get(row, "single_confidence") or "low")
        _identity = single_identity_confidence(_legacy_single)
        _single_date = _get(row, "single_release_date")
        _album_date = (
            _get(row, "originaldate")
            or _get(row, "releasedate")
            or _get(row, "release_year")
        )
        _timing = single_timing_class(
            _single_date,
            _album_date,
            cfg,
            single_precision=_get(row, "single_date_precision"),
        )
        _campaign = campaign_confidence(
            _timing, single_precision=_get(row, "single_date_precision")
        )
        row["_v2_single_identity"] = _identity
        row["_v2_single_campaign"] = _campaign
        row["_v2_single_timing"] = _timing.value
        _existing_class = str(_get(row, "single_confidence_class") or "").strip().upper()
        if _existing_class in {
            "HIGH", "CONFIRMED", "CONFIRMED_ALBUM_CYCLE", "USER",
            "MEDIUM", "LOW", "NONE", "UNVERIFIED",
        }:
            row["_v2_single_class"] = _existing_class
        else:
            row["_v2_single_class"] = single_class(
                _identity, _campaign, _timing, cfg, legacy_confidence=_legacy_single
            ).value

    # ── C1/C2: canonical LB signal and identity disagreement ────────────
    _pre_album_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in prepared:
        _pre_album_groups[album_key(row)].append(row)
    _album_comp_cache = {
        key: _album_is_compilation(list(group))
        for key, group in _pre_album_groups.items()
    }
    _album_playlist_cache = {
        key: _album_is_playlist_album(list(group), cfg)
        for key, group in _pre_album_groups.items()
    }
    _canonical_by_song, _canonical_by_work = _canonical_lb_signals(prepared)
    _artist_median_map = _artist_median_listens(prepared, cfg)
    _studio_counterpart_index: dict[str, list[Mapping[str, Any]]] | None = None
    for row in prepared:
        own_signal = row.get("_v2_own_signal")
        source = "recording" if own_signal is not None else None
        signal_value = own_signal
        suspect = False
        reason: str | None = None
        link_token = False
        if not _is_non_version_recording(row):
            row["_v2_signal"] = signal_value
            row["_v2_lb_signal_source"] = source
            continue

        song = _canonical_song_key(row)
        work = str(_get(row, "musicbrainz_workid") or "").strip().casefold()
        canonical_signal = _canonical_by_song.get(song) if song else None
        used_work = False
        if canonical_signal is None and work:
            canonical_signal = _canonical_by_work.get(work)
            used_work = canonical_signal is not None
        group_key = album_key(row)
        is_comp = _album_comp_cache.get(group_key, False)
        is_playlist = _album_playlist_cache.get(group_key, False)
        group_rows = _pre_album_groups.get(group_key) or []
        album_credits = {
            str(_get(item, "album_artist") or "").strip().casefold()
            for item in group_rows
            if str(_get(item, "album_artist") or "").strip()
        }
        group_is_va = bool(album_credits & _VARIOUS_ARTISTS)
        is_va = is_various_artists_album(row, cfg) or group_is_va
        is_single_artist_comp = bool(
            is_comp
            and not is_playlist
            and not group_is_va
            and cfg["single_artist_compilations"].get("enabled", True)
            and len(album_credits) == 1
        )
        own_listens = _as_int(_get(row, "listenbrainz_listens"), 0)

        # Detector A: a recording-level LB signal far below its canonical
        # aggregation is usually a mismatched recording identity.
        if (
            own_signal is not None
            and canonical_signal is not None
            and own_signal < canonical_signal - 2.0
        ):
            suspect = True
            reason = "RECORDING_VS_CANONICAL"
            signal_value = canonical_signal
            source = "work" if used_work else "canonical"

        # Detector A (compilation transcription): a near-silent compilation
        # recording with a studio counterpart can be linked by title, duration
        # and artist MBID even when the MBIDs differ.
        if is_comp and not is_playlist and own_listens > 0:
            median = _artist_median_map.get(
                catalogue_artist(row, cfg).casefold(), 0.0
            )
            if median > 0 and own_listens < 0.03 * median:
                if _studio_counterpart_index is None:
                    _studio_counterpart_index = _build_studio_counterpart_index(
                        prepared, _album_comp_cache, cfg
                    )
                counterpart = _find_studio_counterpart(
                    row,
                    _studio_counterpart_index.get(canonical_title(str(_get(row, "title") or "")), ()),
                    cfg,
                )
                if counterpart is not None:
                    link_token = True
                    suspect = True
                    reason = reason or "CANONICAL_LINK_CREATED"
                    row["_v2_identity_link"] = track_id(counterpart)
                    logger.debug(
                        "CANONICAL_LINK_CREATED track=%s studio=%s",
                        track_id(row), track_id(counterpart),
                    )
                    c_song = canonical_song_id(counterpart)
                    c_work = str(
                        _get(counterpart, "musicbrainz_workid") or ""
                    ).strip().casefold()
                    c_signal = _canonical_by_song.get(c_song)
                    if c_signal is None and c_work:
                        c_signal = _canonical_by_work.get(c_work)
                    if c_signal is None:
                        c_signal = lb_signal(counterpart)
                    if c_signal is not None:
                        signal_value = max(
                            c_signal,
                            signal_value if signal_value is not None else c_signal,
                        )
                        source = (
                            "work"
                            if c_signal is None
                            else "canonical"
                        )

        # C1: studio album tracks use max(own, canonical). Compilation / VA
        # rows use the canonical signal only when they lack their own signal
        # (or Detector A resolved a mismatch above).
        if not is_comp and not is_playlist and not is_va:
            if canonical_signal is not None and (
                own_signal is None or canonical_signal > own_signal
            ):
                signal_value = canonical_signal
                source = "work" if used_work else "canonical"
        elif is_single_artist_comp:
            # C3: single-artist compilations use the canonical C1 signal in
            # their own fallback rules when no canonical studio copy exists.
            if canonical_signal is not None and (
                own_signal is None or canonical_signal > own_signal
            ):
                signal_value = canonical_signal
                source = "work" if used_work else "canonical"
        # Other compilation / VA rows keep their own signal when present;
        # missing LB is resolved by C3 inheritance / C4-C5 fallback stages.

        row["_v2_signal"] = signal_value
        row["_v2_lb_signal_source"] = source if signal_value is not None else None
        row["_v2_lb_identity_suspect"] = suspect
        row["_v2_lb_identity_reason"] = reason
        if link_token:
            row["_v2_lb_identity_token"] = "CANONICAL_LINK_CREATED"

    # C2 Detector B: Last.fm disagreements are review evidence only; never
    # raise stars from Last.fm data alone.
    if _lastfm_enabled(cfg):
        lf_population: dict[str, list[float]] = defaultdict(list)
        lb_population: dict[str, list[float]] = defaultdict(list)
        for row in prepared:
            artist = catalogue_artist(row, cfg).casefold()
            listeners = _as_int(_get(row, "lastfm_listeners"), 0)
            if listeners > 0:
                lf_population[artist].append(float(listeners))
            own_signal = _as_float(row.get("_v2_own_signal"))
            if own_signal is not None:
                lb_population[artist].append(float(own_signal))
        for row in prepared:
            if not _is_non_version_recording(row):
                continue
            listeners = _as_int(_get(row, "lastfm_listeners"), 0)
            own_signal = _as_float(row.get("_v2_own_signal"))
            if listeners <= 0 or own_signal is None:
                continue
            artist = catalogue_artist(row, cfg).casefold()
            lf_values = sorted(lf_population.get(artist) or [])
            lb_values = sorted(lb_population.get(artist) or [])
            if not lf_values or not lb_values:
                continue
            lf_pct = percentile_rank(float(listeners), lf_values)
            lb_pct = percentile_rank(float(own_signal), lb_values)
            if lf_pct >= 0.90 and lb_pct <= 0.20:
                if not row.get("_v2_lb_identity_suspect"):
                    logger.info(
                        "lb_identity_review: Last.fm disagrees with ListenBrainz "
                        "(track=%s artist=%s lf_pct=%.2f lb_pct=%.2f)",
                        track_id(row), artist, lf_pct, lb_pct,
                    )
                    song = canonical_song_id(row)
                    work = str(
                        _get(row, "musicbrainz_workid") or ""
                    ).strip().casefold()
                    potential = _canonical_by_song.get(song)
                    via_work = False
                    if potential is None and work:
                        potential = _canonical_by_work.get(work)
                        via_work = potential is not None
                    if potential is not None:
                        row["_v2_signal"] = potential
                        row["_v2_lb_signal_source"] = (
                            "work" if via_work else "canonical"
                        )
                row["_v2_lb_identity_suspect"] = True
                row["_v2_lb_identity_reason"] = (
                    row.get("_v2_lb_identity_reason") or "LASTFM_DISAGREES"
                )

    # ── LB version collisions ────────────────────────────────────────────
    # A live recording without its own MBID, or one carrying EXACTLY the studio
    # listens/users pair, is not independent evidence.
    studio_pairs: dict[tuple[str, str], set[tuple[int, int, str]]] = defaultdict(set)
    studio_titles: set[tuple[str, str]] = set()
    for row in prepared:
        if is_protected_version(row):
            continue
        key = canonical_key(row)
        studio_titles.add(key)
        studio_pairs[key].add((
            _as_int(_get(row, "listenbrainz_listens"), 0),
            _as_int(_get(row, "listenbrainz_users"), 0),
            str(_get(row, "recording_mbid") or ""),
        ))
    for row in prepared:
        if not cfg["live"].get("version_sensitive_matching", True):
            break
        if version_kind(row) != "live":
            continue
        recording = str(_get(row, "recording_mbid") or "").strip()
        listens = _as_int(_get(row, "listenbrainz_listens"), 0)
        users = _as_int(_get(row, "listenbrainz_users"), 0)
        pair = studio_pairs.get(canonical_key(row), set())
        collision = False
        if not recording and (listens or users):
            collision = True
        elif (listens or users) and any(
            sl == listens and su == users and srecording != recording
            for sl, su, srecording in pair
        ):
            collision = True
        if collision:
            row["_v2_signal"] = None
            row["_v2_collision"] = True

    # ── Canonical artist catalogue ───────────────────────────────────────
    # SPEC §7/§9: catalogue observations come only from canonical, non-
    # compilation material. Greatest-hits/anthology/box-set/VA copies may
    # reference a canonical song but must not add an observation.
    _catalogue_excluded_albums = {
        _key for _key, _rows in _pre_album_groups.items()
        if _album_comp_cache.get(_key, False)
        or _album_playlist_cache.get(_key, False)
    }
    artist_groups: dict[str, dict[tuple[str, str], list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in prepared:
        if album_key(row) in _catalogue_excluded_albums:
            continue
        if is_various_artists_album(row, cfg):
            continue
        artist_groups[catalogue_artist(row, cfg).casefold()][_catalogue_version_title(row)].append(row)
    # ⭐ GROUP BY (CATALOGUE ARTIST, TITLE, VERSION) BEFORE CHOOSING THE CANONICAL ROW.
    #
    # The inner keys carry the TRACK artist (``canonical_key(row)``), so a live
    # or collaboration copy with a different credit but the same album artist
    # lands under a second inner key. Assigning ``canonical_rows[(artist, title)]``
    # once per inner key let the later key OVERWRITE the studio row, after which
    # every copy resolved to the live copy's low percentile (Metallica's S&M2
    # rows are credited "Metallica & San Francisco Symphony" with album_artist
    # "Metallica" and plain titles). Merging all candidates for the catalogue
    # title means ``choose_canonical`` compares them together and picks the
    # studio copy; the version component keeps plain-titled live tracks from
    # inheriting that studio copy's percentile.
    _catalogue_candidates: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for artist, keys in artist_groups.items():
        for (_title, _kind), candidates in keys.items():
            _catalogue_candidates[(artist, _title, _kind)].extend(candidates)
    canonical_rows: dict[tuple[str, str, str], dict[str, Any]] = {
        key: choose_canonical(candidates)
        for key, candidates in _catalogue_candidates.items()
    }

    # ── Age cohort medians (whole library) ───────────────────────────────
    age_cfg = cfg["age_normalisation"]
    windows = age_cfg["windows_days"]
    buckets: dict[int, list[float]] = defaultdict(list)
    known_ages: list[tuple[int, float]] = []
    all_signals: list[float] = []
    for row in canonical_rows.values():
        signal = row.get("_v2_signal")
        if signal is None:
            continue
        all_signals.append(float(signal))
        age = row.get("_v2_age")
        if age is not None:
            known_ages.append((int(age), float(signal)))
            buckets[_age_bucket(int(age), windows)].append(float(signal))
    global_median = float(statistics.median(all_signals)) if all_signals else 0.0
    median_cache: dict[tuple[int, int], tuple[float, str]] = {}
    for bucket in list(buckets):
        _median_for_bucket(
            bucket, buckets, median_cache, age_cfg["minimum_tracks"], windows
        )

    for row in prepared:
        signal = row.get("_v2_signal")
        if signal is None:
            row["_v2_age_signal"] = None
            row["_v2_cohort_median"] = None
            row["_v2_cohort_label"] = None
            continue
        age = row.get("_v2_age")
        if not age_cfg["enabled"]:
            row["_v2_age_signal"] = float(signal)
            row["_v2_cohort_median"] = 0.0
            row["_v2_cohort_label"] = "disabled"
        elif age is None:
            row["_v2_age_signal"] = float(signal) - global_median
            row["_v2_cohort_median"] = global_median
            row["_v2_cohort_label"] = "unknown"
        else:
            median, label = _median_for_bucket(
                _age_bucket(int(age), windows),
                buckets,
                median_cache,
                age_cfg["minimum_tracks"],
                windows,
            )
            row["_v2_age_signal"] = float(signal) - median
            row["_v2_cohort_median"] = median
            row["_v2_cohort_label"] = label

    # Population for the VA absolute score. Percentile is computed across the
    # whole library's age-adjusted signal, including canonical copies.
    _va_population = sorted(
        float(row["_v2_age_signal"])
        for row in prepared
        if row.get("_v2_age_signal") is not None
    )
    # Stored-provider populations for the no-LB VA fallback. Raw score and
    # Last.fm listeners are absolute popularity signals already in the library.
    _fallback_scores: list[float] = []
    _fallback_listeners: list[float] = []
    for _row in prepared:
        _score = _as_float(_get(_row, "raw_score"))
        if _score is None or _score <= 0:
            _score = _as_float(_get(_row, "final_score"))
        if _score is not None and _score > 0:
            _fallback_scores.append(float(_score))
        _listeners = _as_int(_get(_row, "lastfm_listeners"), 0)
        if _listeners > 0:
            _fallback_listeners.append(float(_listeners))
    _fallback_scores.sort()
    _fallback_listeners.sort()

    # ── Artist percentiles ───────────────────────────────────────────────
    catalogue_pct: dict[str, float] = {}
    catalogue_pct_measured: dict[str, float] = {}
    catalogue_size_by_artist: dict[str, int] = {}
    artist_population: dict[str, list[float]] = {}
    _canonical_by_artist: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (artist, _title, _kind), row in canonical_rows.items():
        _canonical_by_artist[artist].append(row)
    for artist, canonical in _canonical_by_artist.items():
        values = [
            (track_id(row), float(row["_v2_age_signal"]))
            for row in canonical
            if row.get("_v2_age_signal") is not None
        ]
        pcts = _percentiles_for(values)
        size = len(values)
        catalogue_size_by_artist[artist] = size
        artist_population[artist] = sorted(value for _rid, value in values)
        for row in canonical:
            rid = track_id(row)
            if rid in pcts:
                catalogue_pct_measured[rid] = pcts[rid]
                catalogue_pct[rid] = shrunk_catalogue_percentile(
                    pcts[rid], size, cfg
                )
    # Every copy of a canonical recording shares the catalogue position.
    for row in prepared:
        _artist_key = catalogue_artist(row, cfg).casefold()
        _title_key, _kind_key = _catalogue_version_title(row)
        canonical = canonical_rows.get((_artist_key, _title_key, _kind_key))
        cid = track_id(canonical) if canonical else ""
        if cid in catalogue_pct:
            # Thresholds use the MEASURED percentile (the 0.90/0.60 cut points
            # are defined on it). Shrinkage is persisted as a separate
            # confidence/reliability signal, as SPEC §8 describes.
            row["_v2_catalogue_pct"] = catalogue_pct_measured.get(cid)
            row["_v2_catalogue_pct_shrunk"] = catalogue_pct[cid]
            row["_v2_catalogue_size"] = catalogue_size_by_artist.get(_artist_key)

    # ⭐ AN ARTIST WITH NO CANONICAL CATALOGUE STILL NEEDS A YARDSTICK.
    #
    # SPEC §7/§9: compilation copies add no catalogue OBSERVATION. An artist
    # whose library presence is ONLY compilations (the reported ABBA case —
    # "Gold: Greatest Hits", "The ABBA Story") therefore has an empty canonical
    # catalogue: every track's catalogue percentile stayed None, the
    # single-artist-compilation branch took NO_CATALOGUE_DATA → the fallback
    # chain → 0★ with ``UNRATED_NO_LB`` even though the tracks carry real
    # ListenBrainz counts — and the confidence gate then held those drops at
    # 93-96% confidence ("No material evidence").
    #
    # Ranking the artist's own tracks against each other adds no observation to
    # the canonical catalogue — it is the SPEC §20 "compilation-only songs
    # scored against the artist catalogue" rule applied with the only
    # population the artist has.
    _artist_signal_rows: dict[str, list[float]] = defaultdict(list)
    for _row in prepared:
        _age_signal = _row.get("_v2_age_signal")
        if _age_signal is None:
            continue
        _artist_signal_rows[catalogue_artist(_row, cfg).casefold()].append(
            float(_age_signal)
        )
    for _artist, _values in _artist_signal_rows.items():
        if artist_population.get(_artist):
            continue
        artist_population[_artist] = sorted(_values)
        catalogue_size_by_artist.setdefault(_artist, len(_values))

    # Compilation-only songs have no canonical observation, but SPEC §20 says
    # they may still be scored against the artist catalogue. Rank their signal
    # in that population WITHOUT adding an observation.
    for row in prepared:
        if row.get("_v2_catalogue_pct") is not None:
            continue
        signal = row.get("_v2_age_signal")
        _artist_key = catalogue_artist(row, cfg).casefold()
        population = artist_population.get(_artist_key) or []
        if signal is None or not population:
            continue
        measured = percentile_rank(float(signal), population)
        row["_v2_catalogue_pct"] = measured
        row["_v2_catalogue_pct_shrunk"] = shrunk_catalogue_percentile(
            measured, len(population), cfg
        )
        row["_v2_catalogue_size"] = len(population)

    # ── Album groups: core curve, strength, tier ────────────────────────
    album_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in prepared:
        album_groups[album_key(row)].append(row)
    album_meta: dict[tuple[str, str], dict[str, Any]] = {}
    raw_strengths: dict[str, list[float]] = defaultdict(list)
    for key, group in album_groups.items():
        core = _album_core(group)
        signals = {
            track_id(row): float(row["_v2_signal"])
            for row in core
            if row.get("_v2_signal") is not None
        }
        values = [(rid, value) for rid, value in signals.items()]
        pcts = _percentiles_for(values)
        for row in group:
            rid = track_id(row)
            signal = row.get("_v2_signal")
            if signal is not None:
                row["_v2_album_pct"] = percentile_rank(
                    float(signal), sorted(signals.values())
                )
        is_comp = _album_is_compilation(group)
        is_playlist = (
            _album_playlist_cache.get(key, False)
            or _album_is_playlist_album(group, cfg)
        )
        is_live_album = _album_is_live_album(group)
        _album_credits = {
            str(_get(row, "album_artist") or "").strip().casefold()
            for row in group
            if str(_get(row, "album_artist") or "").strip()
        }
        _is_va = bool(_album_credits & _VARIOUS_ARTISTS)
        _type_text = " ".join(
            sorted({
                str(_get(row, field) or "").strip().casefold()
                for row in group
                for field in _ALBUM_TYPE_FIELDS
                if str(_get(row, field) or "").strip()
            })
        )
        _single_artist_comp = bool(
            is_comp
            and not is_playlist
            and not _is_va
            and cfg["single_artist_compilations"].get("enabled", True)
            and len(_album_credits) == 1
        )
        if is_playlist:
            album_class = "playlist_album"
        elif _is_va:
            album_class = "va"
        elif _single_artist_comp:
            album_class = "single_artist_comp"
        elif is_comp:
            album_class = "generic_comp"
        elif is_live_album:
            album_class = "live"
        elif re.search(r"\bep\b", _type_text):
            album_class = "ep"
        elif re.search(r"\bsingle\b", _type_text):
            album_class = "single"
        else:
            album_class = "studio"
        _is_compilation_effective = bool(is_comp or is_playlist)
        ranked = (
            not is_playlist
            and _album_is_ranked(group, cfg["compilations"]["ranked_title_patterns"])
        )
        _mb_track_count = 0
        for _track_total_field in (
            "mb_release_total_tracks",
            "musicbrainz_release_total_tracks",
            "release_total_tracks",
            "total_tracks",
            "tracktotal",
        ):
            _candidate_total = 0
            for _row in group:
                _raw_total = _get(_row, _track_total_field)
                if _raw_total is None:
                    continue
                _match = re.search(r"\d+", str(_raw_total))
                if _match:
                    _candidate_total = max(
                        _candidate_total, _as_int(_match.group(0), 0)
                    )
            if _candidate_total > 0:
                _mb_track_count = _candidate_total
                break
        _core_count = len(core)
        _cap_core_count = (
            _mb_track_count
            if _mb_track_count > _core_count
            else _core_count
        )
        strength = None
        if not _is_compilation_effective:
            strength = album_strength(core, signals)
            if strength is not None:
                raw_strengths[
                    catalogue_artist(group[0], cfg).casefold()
                ].append(strength)
        album_meta[key] = {
            "core_count": _core_count,
            "cap_core_count": _cap_core_count,
            "mb_track_count": _mb_track_count,
            "is_compilation": _is_compilation_effective,
            "is_playlist_album": is_playlist,
            "album_class": album_class,
            "is_live_album": is_live_album,
            "single_artist_compilation": _single_artist_comp,
            "ranked": ranked,
            "strength": strength,
            "tier": None,
        }

    artist_best: dict[str, float] = {
        artist: max(values) for artist, values in raw_strengths.items() if values
    }
    for key, meta in album_meta.items():
        group = album_groups[key]
        artist = catalogue_artist(group[0], cfg).casefold()
        meta["tier"] = album_tier(meta["strength"], artist_best.get(artist), cfg)
        for row in group:
            row["_v2_album_meta"] = meta
            row["single_artist_compilation"] = meta["single_artist_compilation"]
            row["_v2_is_compilation_effective"] = meta["is_compilation"]

    # ── Coverage + base results ─────────────────────────────────────────
    artist_totals: dict[str, int] = defaultdict(int)
    artist_valid: dict[str, int] = defaultdict(int)
    album_totals: dict[tuple[str, str], int] = defaultdict(int)
    album_valid: dict[tuple[str, str], int] = defaultdict(int)
    for row in prepared:
        artist = catalogue_artist(row, cfg).casefold()
        key = album_key(row)
        artist_totals[artist] += 1
        album_totals[key] += 1
        if row.get("_v2_signal") is not None:
            artist_valid[artist] += 1
            album_valid[key] += 1

    coverage_cfg = cfg["coverage"]
    results: dict[str, RatingV2Result] = {}
    for row in prepared:
        rid = track_id(row)
        signal = row.get("_v2_signal")
        key = album_key(row)
        meta = album_meta[key]
        artist = catalogue_artist(row, cfg).casefold()
        _artist_cov_row = (
            artist_valid[artist] / artist_totals[artist]
            if artist_totals[artist] else 0.0
        )
        _album_cov_row = (
            album_valid[key] / album_totals[key]
            if album_totals[key] else 0.0
        )
        row["_v2_coverage_fraction"] = min(_artist_cov_row, _album_cov_row)

        if _is_user_manual_rating(row):
            result = _preserved(row, "USER_MANUAL_RATING", "", signal)
            result.coverage_ok = True
            result.album_class = meta.get("album_class")
            result.va_mode = bool(
                is_various_artists_album(row, cfg)
                and not meta.get("is_playlist_album")
            )
            result.single_artist_compilation = bool(
                meta.get("single_artist_compilation")
            )
            results[rid] = result
            continue

        if (
            is_various_artists_album(row, cfg)
            and not meta.get("is_playlist_album")
        ):
            va_cfg = cfg["various_artists"]
            single = _effective_single_confidence(row)
            strong_single = _row_is_strong_single(row)

            if signal is None:
                diagnostic = (
                    "LB_VERSION_COLLISION"
                    if row.get("_v2_collision")
                    else "NO_LB_DATA"
                )
                if row.get("_v2_collision"):
                    # Must-not-change: the existing LB_VERSION_COLLISION rule
                    # preserves its pre-cap evidence; the live hard cap still
                    # applies afterwards.
                    result = _preserved(row, diagnostic, diagnostic, None)
                    if (
                        result.rating_origin == "legacy"
                        and bool(cfg["legacy_frozen"].get("migrate"))
                    ):
                        result.rating_origin = "v2"
                        result.tokens = [
                            "PRESERVED_V2" if token == "PRESERVED_LEGACY"
                            else token
                            for token in result.tokens
                        ]
                    result.va_mode = True
                    result.coverage_ok = True
                    result.album_class = meta.get("album_class")
                    results[rid] = result
                    continue
                origin = str(row.get("_v2_origin") or "legacy")
                if origin == "user":
                    result = _preserved(
                        row, "USER_MANUAL_RATING", "", None
                    )
                    result.va_mode = True
                    result.coverage_ok = True
                    result.album_class = meta.get("album_class")
                    result.lb_signal_source = row.get("_v2_lb_signal_source")
                    result.lb_identity_suspect = bool(
                        row.get("_v2_lb_identity_suspect")
                    )
                    result.lb_identity_reason = (
                        row.get("_v2_lb_identity_reason") or None
                    )
                    results[rid] = result
                    continue
                result = RatingV2Result(
                    track_id=rid,
                    stars=0,
                    lb_signal=None,
                    single_confidence=single,
                    coverage_ok=True,
                    base_star=0,
                    catalogue_identity=primary_artist(row),
                    catalogue_size=1,
                    single_override=single,
                    va_mode=True,
                    diagnostic=diagnostic,
                    rating_origin=origin,
                    lb_signal_source=row.get("_v2_lb_signal_source"),
                    lb_identity_suspect=bool(
                        row.get("_v2_lb_identity_suspect")
                    ),
                    lb_identity_reason=(
                        row.get("_v2_lb_identity_reason") or None
                    ),
                    album_class=meta.get("album_class"),
                    stored_score_inputs=row.get("_v2_stored_score_inputs"),
                    coverage_fraction=row.get("_v2_coverage_fraction"),
                    fallback_pending=True,
                )
                results[rid] = result
                continue

            age_signal = row.get("_v2_age_signal")
            if age_signal is None:
                age_signal = float(signal)
            absolute = (
                percentile_rank(float(age_signal), _va_population) * 100.0
                if _va_population
                else 0.0
            )
            base = va_base_star(absolute, cfg)
            stars = base
            tokens = [f"VA_ABSOLUTE={absolute:.1f}"]
            if strong_single:
                minimum = float(
                    va_cfg["singles"].get("minimum_high_single_absolute", 0.0) or 0.0
                )
                if absolute >= minimum:
                    stars = int(va_cfg["singles"]["high_stars"])
                    tokens.append("VA_HIGH_SINGLE")
                else:
                    stars = 4
                    tokens.append("HIGH_SINGLE_UNVERIFIED")
            elif single == "medium":
                stars = int(va_cfg["singles"]["medium_stars"])
                tokens.append("VA_MEDIUM_SINGLE")

            result = RatingV2Result(
                track_id=rid,
                stars=stars,
                adjusted_score=absolute / 100.0,
                lb_signal=float(signal) if signal is not None else None,
                age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
                age_cohort_median=_as_float(row.get("_v2_cohort_median")),
                age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
                single_confidence=single,
                coverage_ok=True,
                base_star=base,
                catalogue_identity=primary_artist(row),
                catalogue_size=1,
                single_override=single,
                va_mode=True,
                absolute_popularity=absolute,
                rating_origin="v2",
                lb_signal_source=row.get("_v2_lb_signal_source"),
                lb_identity_suspect=bool(row.get("_v2_lb_identity_suspect")),
                lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                album_class=meta.get("album_class"),
                route_stars=stars,
                stored_score_inputs=row.get("_v2_stored_score_inputs"),
                coverage_fraction=row.get("_v2_coverage_fraction"),
            )
            result.tokens = tokens
            if row.get("_v2_lb_identity_token"):
                result.tokens.append(row["_v2_lb_identity_token"])
            results[rid] = result
            continue

        catalogue_size = catalogue_size_by_artist.get(artist, artist_totals[artist])
        catalogue_too_small = (
            catalogue_size < int(cfg["coverage"]["minimum_catalogue_tracks"])
        )

        if meta["single_artist_compilation"]:
            cat = row.get("_v2_catalogue_pct")
            album = row.get("_v2_album_pct")
            if signal is None:
                origin = str(row.get("_v2_origin") or "legacy")
                if origin == "user":
                    result = _preserved(
                        row, "USER_MANUAL_RATING", "", None
                    )
                    result.single_artist_compilation = True
                    result.coverage_ok = True
                    result.album_class = meta.get("album_class")
                    results[rid] = result
                    continue
                diagnostic = (
                    "LB_VERSION_COLLISION"
                    if row.get("_v2_collision")
                    else "NO_LB_DATA"
                )
                result = RatingV2Result(
                    track_id=rid,
                    stars=0,
                    lb_signal=None,
                    single_confidence=_effective_single_confidence(row),
                    coverage_ok=True,
                    base_star=0,
                    catalogue_identity=artist,
                    catalogue_size=catalogue_size,
                    single_override=_effective_single_confidence(row),
                    single_artist_compilation=True,
                    diagnostic=diagnostic,
                    rating_origin=origin,
                    lb_signal_source=row.get("_v2_lb_signal_source"),
                    lb_identity_suspect=bool(
                        row.get("_v2_lb_identity_suspect")
                    ),
                    lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                    album_class=meta.get("album_class"),
                    stored_score_inputs=row.get("_v2_stored_score_inputs"),
                    coverage_fraction=row.get("_v2_coverage_fraction"),
                    fallback_pending=True,
                )
                results[rid] = result
                continue
            if cat is None or album is None:
                diagnostic = "NO_CATALOGUE_DATA"
                if _flag(row, "popularity_frozen") and not bool(
                    cfg["legacy_frozen"].get("migrate")
                ) and _as_int(_get(row, "stars"), 0) > 0:
                    result = _preserved(
                        row, "LEGACY_OVERRIDE", "", float(signal)
                    )
                    result.single_artist_compilation = True
                    result.album_class = meta.get("album_class")
                    results[rid] = result
                    continue
                result = RatingV2Result(
                    track_id=rid,
                    stars=0,
                    lb_signal=float(signal),
                    age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
                    age_cohort_median=_as_float(row.get("_v2_cohort_median")),
                    age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
                    single_confidence=_effective_single_confidence(row),
                    coverage_ok=True,
                    base_star=0,
                    catalogue_identity=artist,
                    catalogue_size=catalogue_size,
                    single_override=_effective_single_confidence(row),
                    single_artist_compilation=True,
                    diagnostic=diagnostic,
                    rating_origin=str(row.get("_v2_origin") or "legacy"),
                    lb_signal_source=row.get("_v2_lb_signal_source"),
                    lb_identity_suspect=bool(
                        row.get("_v2_lb_identity_suspect")
                    ),
                    lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                    album_class=meta.get("album_class"),
                    stored_score_inputs=row.get("_v2_stored_score_inputs"),
                    coverage_fraction=row.get("_v2_coverage_fraction"),
                    fallback_pending=True,
                )
                results[rid] = result
                continue

            sac = cfg["single_artist_compilations"]
            single = _effective_single_confidence(row)
            strong_single = _row_is_strong_single(row)
            adjusted = (
                cfg["scoring"]["catalogue_weight"] * float(cat)
                + cfg["scoring"]["album_weight"] * float(album)
            )
            base = base_curve_star(adjusted, cfg)
            stars = min(3, base)
            tokens = ["SINGLE_ARTIST_COMPILATION_BASE"]
            if not catalogue_too_small and float(cat) >= sac["five_star_catalogue_min"]:
                stars = 5
                tokens = ["SINGLE_ARTIST_COMPILATION_CANONICAL_5"]
            elif (
                not catalogue_too_small
                and strong_single
                and float(cat) >= 0.60
            ):
                stars = 5
                tokens = ["SINGLE_ARTIST_COMPILATION_HIGH_SINGLE_5"]
            elif float(cat) >= sac["four_star_catalogue_min"] or (
                float(cat) >= sac["four_star_alternate_catalogue_min"]
                and float(album) >= sac["four_star_alternate_album_min"]
            ):
                stars = 4
                tokens = ["SINGLE_ARTIST_COMPILATION_4"]

            result = RatingV2Result(
                track_id=rid,
                stars=stars,
                catalogue_percentile=float(cat),
                album_percentile=float(album),
                adjusted_score=adjusted,
                album_strength=None,
                album_tier=None,
                lb_signal=float(signal),
                age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
                age_cohort_median=_as_float(row.get("_v2_cohort_median")),
                age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
                single_confidence=single,
                coverage_ok=True,
                base_star=base,
                catalogue_identity=artist,
                catalogue_size=catalogue_size,
                single_override=single,
                single_artist_compilation=True,
                rating_origin="v2",
                lb_signal_source=row.get("_v2_lb_signal_source"),
                lb_identity_suspect=bool(row.get("_v2_lb_identity_suspect")),
                lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                album_class=meta.get("album_class"),
                route_stars=stars,
                stored_score_inputs=row.get("_v2_stored_score_inputs"),
                coverage_fraction=row.get("_v2_coverage_fraction"),
            )
            result.tokens = tokens
            if row.get("_v2_lb_identity_token"):
                result.tokens.append(row["_v2_lb_identity_token"])
            results[rid] = result
            continue

        artist_cov = artist_valid[artist] / max(1, artist_totals[artist])
        album_cov = album_valid[key] / max(1, album_totals[key])
        coverage_ok = (
            artist_cov >= coverage_cfg["artist_min"]
            and album_cov >= coverage_cfg["album_min"]
            and album_totals[key] >= coverage_cfg["album_tracks_min"]
        )
        _live_album = bool(meta.get("is_live_album"))
        origin = str(row.get("_v2_origin") or "legacy")
        if signal is None:
            diagnostic = (
                "LB_VERSION_COLLISION"
                if row.get("_v2_collision")
                else "NO_LB_DATA"
            )
            if row.get("_v2_collision"):
                result = _preserved(row, diagnostic, diagnostic, None)
                if (
                    result.rating_origin == "legacy"
                    and bool(cfg["legacy_frozen"].get("migrate"))
                ):
                    result.rating_origin = "v2"
                    result.tokens = [
                        "PRESERVED_V2" if token == "PRESERVED_LEGACY"
                        else token
                        for token in result.tokens
                    ]
                result.coverage_ok = coverage_ok
                result.album_class = meta.get("album_class")
                results[rid] = result
                continue
            if origin == "user":
                result = _preserved(
                    row, "USER_MANUAL_RATING", "", None
                )
                result.coverage_ok = coverage_ok
                result.album_class = meta.get("album_class")
                results[rid] = result
                continue
            if origin == "v2":
                result = _preserved(row, diagnostic, diagnostic, None)
                result.coverage_ok = coverage_ok
                result.album_class = meta.get("album_class")
                results[rid] = result
                continue
            if (
                _flag(row, "popularity_frozen")
                and _as_int(_get(row, "stars"), 0) > 0
                and not bool(cfg["legacy_frozen"].get("migrate"))
            ):
                result = _preserved(row, "LEGACY_OVERRIDE", "", None)
                result.coverage_ok = coverage_ok
                result.album_class = meta.get("album_class")
                results[rid] = result
                continue
            if _live_album:
                row["_v2_live_album_no_lb"] = True
            result = RatingV2Result(
                track_id=rid,
                stars=0,
                lb_signal=None,
                age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
                age_cohort_median=_as_float(row.get("_v2_cohort_median")),
                age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
                single_confidence=_effective_single_confidence(row),
                coverage_ok=coverage_ok,
                base_star=0,
                catalogue_identity=artist,
                catalogue_size=catalogue_size,
                single_override=_effective_single_confidence(row),
                album_strength=meta.get("strength"),
                album_tier=meta.get("tier"),
                diagnostic=diagnostic,
                rating_origin=origin,
                lb_signal_source=row.get("_v2_lb_signal_source"),
                lb_identity_suspect=bool(
                    row.get("_v2_lb_identity_suspect")
                ),
                lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                album_class=meta.get("album_class"),
                stored_score_inputs=row.get("_v2_stored_score_inputs"),
                coverage_fraction=row.get("_v2_coverage_fraction"),
                fallback_pending=True,
            )
            results[rid] = result
            continue
        if (
            not coverage_ok
            and coverage_cfg["preserve_existing_below_coverage"]
            and not _live_album
        ):
            if origin in {"user", "v2"}:
                result = _preserved(
                    row, "LOW_LB_COVERAGE", "LOW_LB_COVERAGE", float(signal)
                )
                result.album_class = meta.get("album_class")
                results[rid] = result
                continue
            result = RatingV2Result(
                track_id=rid,
                stars=0,
                catalogue_percentile=row.get("_v2_catalogue_pct"),
                album_percentile=row.get("_v2_album_pct"),
                lb_signal=float(signal),
                age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
                age_cohort_median=_as_float(row.get("_v2_cohort_median")),
                age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
                single_confidence=_effective_single_confidence(row),
                coverage_ok=False,
                base_star=0,
                catalogue_identity=artist,
                catalogue_size=catalogue_size,
                single_override=_effective_single_confidence(row),
                album_strength=meta.get("strength"),
                album_tier=meta.get("tier"),
                diagnostic="LOW_LB_COVERAGE",
                rating_origin=origin,
                lb_signal_source=row.get("_v2_lb_signal_source"),
                lb_identity_suspect=bool(
                    row.get("_v2_lb_identity_suspect")
                ),
                lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                album_class=meta.get("album_class"),
                stored_score_inputs=row.get("_v2_stored_score_inputs"),
                coverage_fraction=row.get("_v2_coverage_fraction"),
                fallback_pending=True,
            )
            results[rid] = result
            continue
        if _flag(row, "popularity_frozen") and _as_int(_get(row, "stars"), 0) > 0:
            if _is_user_manual_rating(row):
                results[rid] = _preserved(
                    row, "USER_MANUAL_RATING", "", float(signal)
                )
                results[rid].coverage_ok = True
                results[rid].album_class = meta.get("album_class")
                continue
            if not bool(cfg["legacy_frozen"].get("migrate")):
                results[rid] = _preserved(
                    row, "LEGACY_OVERRIDE", "", float(signal)
                )
                results[rid].coverage_ok = True
                results[rid].album_class = meta.get("album_class")
                continue
            row["_v2_legacy_frozen"] = True

        cat = row.get("_v2_catalogue_pct")
        album = row.get("_v2_album_pct")
        if cat is None or album is None:
            if (
                _flag(row, "popularity_frozen")
                and _as_int(_get(row, "stars"), 0) > 0
            ):
                if _is_user_manual_rating(row):
                    results[rid] = _preserved(
                        row, "USER_MANUAL_RATING", "", float(signal)
                    )
                    results[rid].coverage_ok = coverage_ok
                    results[rid].album_class = meta.get("album_class")
                    continue
                if not bool(cfg["legacy_frozen"].get("migrate")):
                    results[rid] = _preserved(
                        row, "LEGACY_OVERRIDE", "", float(signal)
                    )
                    results[rid].coverage_ok = coverage_ok
                    results[rid].album_class = meta.get("album_class")
                    continue
                row["_v2_legacy_frozen"] = True
            if origin == "v2":
                result = _preserved(row, "NO_CATALOGUE_DATA", "NO_CATALOGUE_DATA", float(signal))
                result.coverage_ok = coverage_ok
                result.album_class = meta.get("album_class")
                results[rid] = result
                continue
            diagnostic = "NO_CATALOGUE_DATA"
            result = RatingV2Result(
                track_id=rid,
                stars=0,
                catalogue_percentile=cat,
                album_percentile=album,
                lb_signal=float(signal),
                age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
                age_cohort_median=_as_float(row.get("_v2_cohort_median")),
                age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
                single_confidence=_effective_single_confidence(row),
                coverage_ok=coverage_ok,
                base_star=0,
                catalogue_identity=artist,
                catalogue_size=catalogue_size,
                single_override=_effective_single_confidence(row),
                album_strength=meta.get("strength"),
                album_tier=meta.get("tier"),
                diagnostic=diagnostic,
                rating_origin=origin,
                lb_signal_source=row.get("_v2_lb_signal_source"),
                lb_identity_suspect=bool(
                    row.get("_v2_lb_identity_suspect")
                ),
                lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
                album_class=meta.get("album_class"),
                stored_score_inputs=row.get("_v2_stored_score_inputs"),
                coverage_fraction=row.get("_v2_coverage_fraction"),
                fallback_pending=True,
            )
            results[rid] = result
            continue
        scoring = cfg["scoring"]
        adjusted = scoring["catalogue_weight"] * float(cat) + scoring["album_weight"] * float(album)
        base = base_curve_star(adjusted, cfg)
        if catalogue_too_small:
            base = min(base, 4)
        single = _effective_single_confidence(row)
        result = RatingV2Result(
            track_id=rid,
            stars=base,
            catalogue_percentile=float(cat),
            album_percentile=float(album),
            adjusted_score=adjusted,
            album_strength=album_meta[key]["strength"],
            album_tier=album_meta[key]["tier"],
            lb_signal=float(signal),
            age_adjusted_signal=_as_float(row.get("_v2_age_signal")),
            age_cohort_median=_as_float(row.get("_v2_cohort_median")),
            age_cohort_label=str(row.get("_v2_cohort_label") or "") or None,
            single_confidence=single,
            coverage_ok=True,
            base_star=base,
            catalogue_identity=artist,
            catalogue_size=catalogue_size,
            single_override=single,
            rating_origin="v2",
            lb_signal_source=row.get("_v2_lb_signal_source"),
            lb_identity_suspect=bool(row.get("_v2_lb_identity_suspect")),
            lb_identity_reason=row.get("_v2_lb_identity_reason") or None,
            album_class=meta.get("album_class"),
            route_stars=base,
            stored_score_inputs=row.get("_v2_stored_score_inputs"),
            coverage_fraction=row.get("_v2_coverage_fraction"),
        )
        result.tokens.append("BASE_CURVE")
        if catalogue_too_small:
            result.tokens.insert(0, "INSUFFICIENT_CATALOGUE")
        if row.get("_v2_lb_identity_token"):
            result.tokens.insert(0, row["_v2_lb_identity_token"])
        if _live_album and not coverage_ok:
            row["_v2_live_album_low_coverage"] = True
        if row.get("_v2_legacy_frozen"):
            result.tokens.insert(0, "LEGACY_FROZEN_MIGRATED")
        results[rid] = result

    # ── Phase 2 diagnostics post-pass (SPEC §22, §37, §38) ──────────────
    for row in prepared:
        result = results.get(track_id(row))
        if result is None:
            continue
        artist = catalogue_artist(row, cfg).casefold()
        key = album_key(row)
        _cat_cov = (
            artist_valid[artist] / artist_totals[artist]
            if artist_totals[artist] else 0.0
        )
        _alb_cov = (
            album_valid[key] / album_totals[key]
            if album_totals[key] else 0.0
        )
        _recording = str(_get(row, "recording_mbid") or "").strip()
        _row_meta = album_meta.get(key) or {}
        if result.va_mode:
            result.rating_mode = "VA_ABSOLUTE"
        elif _row_meta.get("is_compilation"):
            result.rating_mode = choose_rating_mode(
                {**row, "is_compilation": True}, cfg
            ).value
        else:
            result.rating_mode = choose_rating_mode(row, cfg).value
        result.coverage_fraction = min(_cat_cov, _alb_cov)
        row["_v2_coverage_fraction"] = result.coverage_fraction
        result.album_class = (
            _row_meta.get("album_class") or result.album_class
        )
        result.lb_signal_source = (
            row.get("_v2_lb_signal_source") or result.lb_signal_source
        )
        result.lb_identity_suspect = bool(
            row.get("_v2_lb_identity_suspect")
        )
        result.lb_identity_reason = (
            row.get("_v2_lb_identity_reason") or result.lb_identity_reason
        )
        result.stored_score_inputs = (
            row.get("_v2_stored_score_inputs")
            if row.get("_v2_stored_score_inputs") is not None
            else result.stored_score_inputs
        )
        if result.rating_origin is None:
            result.rating_origin = "v2"
        if result.rating_mode == "ARTIST_ALBUM":
            if result.album_tier is None:
                result.album_tier = _row_meta.get("tier")
            if result.album_strength is None:
                result.album_strength = _row_meta.get("strength")
        result.lb_sample_confidence = row.get("_v2_lb_reliability")
        result.shrunk_catalogue_percentile = row.get("_v2_catalogue_pct_shrunk")
        result.album_percentile_status = (
            "PARTIAL"
            if _alb_cov < float(cfg["coverage"]["album_min"])
            else "OK"
        )
        result.version_collision = bool(row.get("_v2_collision"))
        result.rating_config_version = row.get("_v2_config_version")
        result.age_cohort_id = str(row.get("_v2_cohort_label") or "") or None
        result.age_cohort_version = "1"
        result.single_identity_confidence = row.get("_v2_single_identity")
        result.single_campaign_confidence = row.get("_v2_single_campaign")
        result.single_confidence_class = row.get("_v2_single_class")
        result.single_timing_class = row.get("_v2_single_timing")
        result.single_match_type = str(_get(row, "single_status") or "") or None
        result.single_release_date = (
            str(_get(row, "single_release_date") or "") or None
        )
        result.single_date_precision = (
            str(_get(row, "single_date_precision") or "") or None
        )
        result.canonical_song_id = canonical_song_id(row)
        result.recording_id = recording_id(row)
        result.version_class = version_class(row).value
        result.core_album_id = core_album_id(row)
        result.is_core_track = is_core_track(row)
        result.rating_confidence = rating_confidence(
            recording_identity=(
                1.0 if _recording
                else 0.6 if row.get("_v2_catalogue_pct") is not None
                else 0.3
            ),
            lb_reliability_class=str(result.lb_sample_confidence or LB_LOW),
            catalogue_coverage=_cat_cov,
            album_coverage=_alb_cov,
            single_evidence=float(row.get("_v2_single_identity") or 0.0),
            cfg=cfg,
        )
        result.rating_input_hash = rating_input_hash(
            row,
            engine_version=2,
            config_fingerprint=str(row.get("_v2_config_version") or ""),
            context={
                "album_tier": result.album_tier,
                "album_percentile_status": result.album_percentile_status,
            },
        )

    # ── Duplicate canonical core rows ───────────────────────────────────
    # Two rows of the same canonical song in one album group (e.g. two
    # editions merged under the same album title) occupy ONE cap position.
    # Mark the non-canonical copies non-core so they neither consume a 5★/4★
    # slot nor trip DUPLICATE_CANONICAL_CAP; they inherit the canonical copy's
    # final stars at the end.
    duplicate_core_representatives: dict[str, str] = {}
    for key, group in album_groups.items():
        by_song: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in group:
            rid = track_id(row)
            result = results.get(rid)
            if result is None or not result.is_core_track:
                continue
            recording_mbid = str(
                _get(row, "recording_mbid") or ""
            ).strip().casefold()
            song = (
                f"mbid:{recording_mbid}"
                if recording_mbid
                else str(
                    result.canonical_song_id
                    or canonical_song_id(row)
                    or ""
                ).strip()
            )
            if song:
                by_song[song].append(row)
        for rows_for_song in by_song.values():
            if len(rows_for_song) <= 1:
                continue
            representative = choose_canonical(rows_for_song)
            representative_id = track_id(representative)
            for row in rows_for_song:
                rid = track_id(row)
                if rid == representative_id:
                    continue
                duplicate = results.get(rid)
                if duplicate is None:
                    continue
                duplicate.is_core_track = False
                duplicate_core_representatives[rid] = representative_id

    # ── 5★ candidates and album slots ───────────────────────────────────
    for key, group in album_groups.items():
        meta = album_meta[key]
        tier = meta["tier"] or "weak"
        cap_core = int(meta.get("cap_core_count", meta["core_count"]))
        slots = five_star_slots(cap_core, tier, cfg)
        candidates: list[tuple[tuple[float, ...], dict[str, Any], RatingV2Result, list[str]]] = []
        for row in group:
            rid = track_id(row)
            result = results.get(rid)
            if (
                result is None
                or result.preserved
                or result.fallback_pending
                or not result.coverage_ok
            ):
                continue
            if rid in duplicate_core_representatives:
                continue
            if result.va_mode or result.single_artist_compilation:
                continue
            _row_artist = catalogue_artist(row, cfg).casefold()
            if artist_totals[_row_artist] < int(
                cfg["coverage"]["minimum_catalogue_tracks"]
            ):
                continue
            cat = result.catalogue_percentile
            album = result.album_percentile
            if cat is None or album is None:
                continue
            routes: list[str] = []
            if (
                cat >= cfg["five_star"]["catalogue_standout_min"]
                and catalogue_only_5star_allowed(result.catalogue_size, cfg)
            ):
                routes.append("CATALOGUE_STANDOUT")
            if (
                _result_is_strong_single(result, row)
                and cat >= cfg["five_star"]["high_single_catalogue_min"]
            ):
                routes.append("HIGH_SINGLE")
                if _result_is_confirmed_single(result, row):
                    routes.append("CONFIRMED_SINGLE")
            _comp_album_standout = (
                not meta["is_compilation"]
                or cfg["compilations"].get("generic_may_promote", False)
            )
            if _comp_album_standout and album >= cfg["five_star"]["album_standout_album_min"]:
                catalogue_min = (
                    cfg["five_star"]["weak_album_catalogue_min"]
                    if tier == "weak"
                    else cfg["five_star"]["album_standout_catalogue_min"]
                )
                if cat >= catalogue_min:
                    routes.append("ALBUM_STANDOUT")
            if not routes:
                continue
            rank_key = (
                1.0 if "HIGH_SINGLE" in routes else 0.0,
                float(cat),
                float(album),
                float(result.adjusted_score or 0.0),
            )
            candidates.append((rank_key, row, result, routes))
        candidates.sort(key=lambda item: item[0], reverse=True)
        assigned_ids: set[str] = set()
        for rank, (_rank_key, _row, result, routes) in enumerate(candidates[:slots], start=1):
            result.stars = 5
            result.route_stars = 5
            result.five_star_route = "+".join(routes)
            result.five_star_slot_rank = rank
            result.five_star_candidate = True
            result.upper_tier_rank = rank
            result.tokens = routes + ["FIVE_STAR_SLOT"]
            assigned_ids.add(result.track_id)
        for _rank_key, _row, result, _routes in candidates[slots:]:
            result.route_stars = 5
            _row["_v2_slot_demoted"] = True

        # Optional explicit opt-in: fill unused 5★ slots with the strongest
        # remaining 4★-quality tracks. Slots stay CEILINGS by default; this is
        # deliberately off. Generic compilations are never filled because they
        # must not promote beyond their canonical copy.
        if cfg["five_star"].get("fill_slots") and len(assigned_ids) < slots:
            if not (meta["is_compilation"] and not meta["ranked"]):
                fill_pool: list[tuple[tuple[float, ...], RatingV2Result]] = []
                for row in group:
                    result = results.get(track_id(row))
                    if (
                        result is None
                        or result.preserved
                        or result.fallback_pending
                        or not result.coverage_ok
                    ):
                        continue
                    if track_id(row) in duplicate_core_representatives:
                        continue
                    if result.va_mode or result.single_artist_compilation:
                        continue
                    _row_artist = catalogue_artist(row, cfg).casefold()
                    if artist_totals[_row_artist] < int(
                        cfg["coverage"]["minimum_catalogue_tracks"]
                    ):
                        continue
                    if result.track_id in assigned_ids:
                        continue
                    if result.base_star < 4:
                        continue
                    if result.catalogue_percentile is None or result.album_percentile is None:
                        continue
                    fill_pool.append((
                        (
                            1.0 if _result_is_strong_single(result, row) else 0.0,
                            float(result.catalogue_percentile),
                            float(result.album_percentile),
                            float(result.adjusted_score or 0.0),
                        ),
                        result,
                    ))
                fill_pool.sort(key=lambda item: item[0], reverse=True)
                for fill_rank, (_key, result) in enumerate(
                    fill_pool[: max(0, slots - len(assigned_ids))],
                    start=len(assigned_ids) + 1,
                ):
                    result.stars = 5
                    result.route_stars = 5
                    result.five_star_route = "SLOT_FILL"
                    result.five_star_slot_rank = fill_rank
                    result.five_star_candidate = True
                    result.tokens = ["FIVE_STAR_FILL"]

    # ── 4★ / base fallback ──────────────────────────────────────────────
    for row in prepared:
        rid = track_id(row)
        result = results.get(rid)
        if (
            result is None
            or result.preserved
            or result.fallback_pending
            or not result.coverage_ok
        ):
            continue
        if (
            result.va_mode
            or result.single_artist_compilation
            or result.five_star_slot_rank is not None
            or rid in duplicate_core_representatives
        ):
            continue
        cat = result.catalogue_percentile
        album = result.album_percentile
        if cat is None or album is None:
            continue
        four = cfg["four_star"]
        normal = cat >= four["catalogue_min"] and album >= four["album_min"]
        _conf = str(result.single_confidence or "").strip().casefold()
        _strong_single = _result_is_strong_single(result, row)
        _medium_single = _conf == "medium"
        single = False
        if _strong_single or _medium_single:
            single = (
                cat >= four["single_catalogue_min"]
                or (
                    cat >= four["single_alternate_catalogue_min"]
                    and album >= four["single_alternate_album_min"]
                )
            )
        if normal or single:
            result.stars = 4
            result.route_stars = max(int(result.route_stars or 0), 4)
            result.single_exception = bool(_strong_single and single and not normal)
            result.tokens = ["FOUR_STAR_CATALOGUE_AND_ALBUM" if normal else "FOUR_STAR_SINGLE_EXCEPTION"]
        else:
            result.stars = result.base_star if result.base_star < 4 else 3
            if result.base_star == 4:
                result.tokens = ["BASE_CURVE", "FOUR_STAR_REQUIREMENT_FAILED"]
            elif result.base_star == 5:
                result.tokens = ["BASE_CURVE", "FIVE_STAR_ROUTE_FAILED"]
            else:
                result.tokens = ["BASE_CURVE"]

    # ── HIGH/confirmed single floor (BEFORE the album caps) ─────────────
    # A strong single may fail the 5★ route, but it is still a 4★ CANDIDATE.
    # The album cap is then allowed to demote it — that is the whole point of a
    # scarce upper tier: a 4-track EP with four singles still keeps only two
    # 4★+ tracks, not four.
    for row in prepared:
        result = results.get(track_id(row))
        if (
            result is None
            or result.preserved
            or result.fallback_pending
            or not result.coverage_ok
        ):
            continue
        if result.va_mode or result.single_artist_compilation:
            continue
        if not _result_is_strong_single(result, row):
            continue
        if result.stars < 4:
            result.stars = 4
            result.route_stars = max(int(result.route_stars or 0), 4)
            _four = cfg["four_star"]
            _cat = result.catalogue_percentile
            _album = result.album_percentile
            _meets_normal = (
                _cat is not None
                and _album is not None
                and float(_cat) >= _four["catalogue_min"]
                and float(_album) >= _four["album_min"]
            )
            if not _meets_normal:
                # The single-only path: eligible for the +0..+2 exception.
                result.single_exception = True
            result.tokens.append("HIGH_SINGLE_FLOOR")

    # ── Hysteresis (SPEC §23): V2 → V2 recalculation only ───────────────
    # Runs BEFORE the hard album caps: it may retain/promote a star, but the
    # album's 5★ / 4★+ ceilings must still be the final authority. Applied
    # after the caps it could re-introduce a 5★ or 4★ beyond the ceiling.
    for row in prepared:
        rid = track_id(row)
        result = results.get(rid)
        if (
            result is None
            or result.preserved
            or result.fallback_pending
            or not result.coverage_ok
        ):
            continue
        if rid in duplicate_core_representatives:
            continue
        if result.va_mode or result.single_artist_compilation:
            continue
        previous = _as_int(_get(row, "stars"), 0)
        previous_version = _as_int(_get(row, "rating_engine_version"), 0)
        if previous < 1 or previous_version != 2:
            continue
        adjusted = hysteresis_stars(
            previous,
            int(result.stars),
            result.catalogue_percentile,
            cfg,
            previous_engine_version=previous_version,
        )
        if adjusted != result.stars:
            result.stars = adjusted
            result.demotion_reason = result.demotion_reason or "HYSTERESIS"
            result.tokens.append("HYSTERESIS")
            _mark_final_token(result, "HYSTERESIS_HOLD")

    for row in prepared:
        result = results.get(track_id(row))
        if (
            result is not None
            and row.get("_v2_slot_demoted")
            and not result.preserved
            and not result.fallback_pending
            and int(result.stars or 0) < 5
        ):
            result.demotion_reason = result.demotion_reason or "SLOT_DEMOTED"
            result.tokens.append("SLOT_DEMOTED")

    _apply_album_upper_caps(album_groups, album_meta, results, cfg)

    # ── Live penalty ────────────────────────────────────────────────────
    for row in prepared:
        result = results.get(track_id(row))
        if (
            result is None
            or result.preserved
            or result.fallback_pending
            or result.rating_origin == "user"
            or not is_protected_version(row)
        ):
            continue
        if version_kind(row) != "live":
            continue
        live_cfg = cfg["live"]

        # ⭐ A live-only ORIGINAL is not a rendition of a studio track. No Leaf
        # Clover and Human have no competing studio recording, so capping them
        # like Enter Sandman (Live) throws away their real, recording-specific
        # popularity. Only apply the ceiling when a studio counterpart exists.
        has_studio_counterpart = (
            track_artist(row).casefold(),
            live_base_title(str(_get(row, "title") or "")),
        ) in studio_titles
        # A bare "live" word ("Live and Learn", "Live for the Kill") is not a
        # rendition. Only penalise a live recording that is positively evidenced
        # or has a studio counterpart to protect.
        if not has_studio_counterpart and not has_explicit_live_marker(row):
            continue
        if (
            not has_studio_counterpart
            and live_cfg.get("canonical_live_allows_unlimited", True)
        ):
            result.tokens.append("LIVE_CANONICAL")
            continue

        cap = int(live_cfg["max_stars"])
        cat = result.catalogue_percentile
        album = result.album_percentile
        recording = str(_get(row, "recording_mbid") or "").strip()
        specific_evidence = bool(
            recording
            and not row.get("_v2_collision")
            and row.get("_v2_signal") is not None
        )
        if specific_evidence and cat is not None:
            if float(cat) >= float(live_cfg["override_five_catalogue_min"]):
                cap = 5
                result.tokens.append("LIVE_RECORDING_OVERRIDE_5")
            elif (
                float(cat) >= float(live_cfg["override_four_catalogue_min"])
                and album is not None
                and float(album) >= float(live_cfg["override_four_album_min"])
            ):
                cap = max(cap, 4)
                result.tokens.append("LIVE_RECORDING_OVERRIDE_4")

        adjusted = max(1, result.stars - live_cfg["star_penalty"])
        adjusted = min(cap, adjusted)
        if adjusted != result.stars:
            result.stars = adjusted
            result.demotion_reason = "LIVE_PENALTY"
            _mark_final_token(result, "LIVE_PENALTY")

    # ── Canonical studio results (used by C3/C4 inheritance) ────────────
    canonical_results: dict[tuple[str, str], RatingV2Result] = {}
    for row in prepared:
        key = album_key(row)
        meta = album_meta[key]
        if meta["is_compilation"]:
            continue
        result = results.get(track_id(row))
        if result is None or result.fallback_pending:
            continue
        if not _is_non_version_recording(row):
            continue
        ckey = canonical_key(row)
        current = canonical_results.get(ckey)
        if current is None or (
            result.stars, result.adjusted_score or 0
        ) > (
            current.stars,
            current.adjusted_score or 0,
        ):
            canonical_results[ckey] = result

    # ── C4 missing-LB / low-coverage fallback chain ─────────────────────
    _lastfm_by_artist: dict[str, list[float]] = defaultdict(list)
    for row in prepared:
        listeners = _as_int(_get(row, "lastfm_listeners"), 0)
        if listeners > 0:
            _lastfm_by_artist[
                catalogue_artist(row, cfg).casefold()
            ].append(float(listeners))
    for values in _lastfm_by_artist.values():
        values.sort()

    for row in prepared:
        result = results.get(track_id(row))
        if result is None or not result.fallback_pending:
            continue
        origin = str(row.get("_v2_origin") or "legacy")
        diagnostic = result.diagnostic or "NO_LB_DATA"
        ckey = canonical_key(row)
        canonical = canonical_results.get(ckey)
        if canonical is result:
            canonical = None
        used = False

        # 1. Canonical studio copy rating.
        if (
            canonical is not None
            and not canonical.fallback_pending
            and (canonical.stars > 0 or canonical.rating_origin == "user")
        ):
            result.stars = canonical.stars
            result.base_star = canonical.base_star
            result.catalogue_percentile = canonical.catalogue_percentile
            result.album_percentile = canonical.album_percentile
            result.adjusted_score = canonical.adjusted_score
            result.album_strength = canonical.album_strength
            result.album_tier = canonical.album_tier
            result.age_adjusted_signal = canonical.age_adjusted_signal
            result.age_cohort_median = canonical.age_cohort_median
            result.age_cohort_label = canonical.age_cohort_label
            result.single_confidence = canonical.single_confidence
            result.single_confidence_class = canonical.single_confidence_class
            result.route_stars = canonical.route_stars or canonical.stars
            result.rating_origin = "inherit"
            result.identity_link = canonical.track_id
            result.coverage_ok = True
            result.tokens = [diagnostic, "INHERIT_CANONICAL"]
            used = True

        # 2. Stored score, gated on stored_score_inputs when Last.fm is off.
        if not used and _stored_score_allowed(row, cfg):
            score = _stored_score_value(row)
            if score is not None and score > 0:
                normalized = score / 100.0 if score > 1.5 else score
                normalized = max(0.0, min(1.0, normalized))
                stars = min(3, base_curve_star(normalized, cfg))
                result.stars = stars
                result.base_star = stars
                result.route_stars = stars
                result.adjusted_score = normalized
                result.rating_origin = "fallback"
                result.coverage_ok = True
                result.tokens = [
                    "STORED_SCORE_FALLBACK",
                    "FALLBACK_NO_LB_CAP3",
                ]
                used = True

        # 3. Last.fm listener percentile, only while Last.fm is enabled.
        if not used and _lastfm_enabled(cfg):
            listeners = _as_int(_get(row, "lastfm_listeners"), 0)
            if listeners > 0:
                population = _lastfm_by_artist.get(
                    catalogue_artist(row, cfg).casefold()
                ) or []
                if population:
                    pct = percentile_rank(float(listeners), population)
                    stars = min(3, base_curve_star(pct, cfg))
                    result.stars = stars
                    result.base_star = stars
                    result.route_stars = stars
                    result.adjusted_score = pct
                    result.rating_origin = "fallback"
                    result.coverage_ok = True
                    result.tokens = [
                        "FALLBACK_LASTFM",
                        "FALLBACK_NO_LB_CAP3",
                    ]
                    used = True

        # 4. Preserve only prior V2 ratings (and genuine user ratings).
        if not used and origin == "v2":
            result.stars = _as_int(_get(row, "stars"), 0)
            result.base_star = result.stars
            result.route_stars = result.stars
            result.rating_origin = "v2"
            result.preserved = True
            result.tokens = [diagnostic, "PRESERVED_V2"]
            used = True

        # 5. No evidence: unrated 0★ (live albums keep the existing 1★ floor).
        if not used:
            if row.get("_v2_live_album_no_lb"):
                result.stars = 1
                result.base_star = 1
                result.route_stars = 1
                result.tokens = [
                    diagnostic,
                    "UNRATED_NO_LB",
                    "LIVE_ALBUM_NO_LB_FLOOR",
                ]
            else:
                result.stars = 0
                result.base_star = 0
                result.route_stars = 0
                result.tokens = [diagnostic, "UNRATED_NO_LB"]
            result.rating_origin = "fallback"
            result.coverage_ok = True
            result.preserved = False

        result.fallback_pending = False
        result.final_stars = int(result.stars or 0)
        if result.rating_origin == "inherit":
            result.tokens = [t for t in result.tokens if t != "INHERIT_CANONICAL"]
            result.tokens.append("INHERIT_CANONICAL")

    # ── Compilations and playlist albums ─────────────────────────────────
    for row in prepared:
        key = album_key(row)
        meta = album_meta[key]
        if not meta["is_compilation"]:
            continue
        result = results.get(track_id(row))
        if (
            result is None
            or result.preserved
            or result.fallback_pending
            or result.rating_origin == "user"
            or not result.coverage_ok
        ):
            continue
        if result.va_mode:
            continue
        ckey = canonical_key(row)
        canonical = canonical_results.get(ckey)

        if meta["single_artist_compilation"]:
            if (
                canonical is not None
                and cfg["compilations"].get("inherit_canonical_rating", True)
            ):
                result.stars = canonical.stars
                result.base_star = canonical.base_star
                result.catalogue_percentile = canonical.catalogue_percentile
                result.album_percentile = canonical.album_percentile
                result.adjusted_score = canonical.adjusted_score
                result.album_strength = canonical.album_strength
                result.album_tier = canonical.album_tier
                result.age_adjusted_signal = canonical.age_adjusted_signal
                result.age_cohort_median = canonical.age_cohort_median
                result.age_cohort_label = canonical.age_cohort_label
                result.single_confidence = canonical.single_confidence
                result.single_confidence_class = canonical.single_confidence_class
                result.route_stars = canonical.route_stars or canonical.stars
                result.rating_origin = "inherit"
                result.identity_link = canonical.track_id
                result.tokens = ["COMPILATION_INHERIT", "INHERIT_CANONICAL"]
            else:
                if "COMPILATION_TRACK_ARTIST" not in result.tokens:
                    result.tokens.insert(0, "COMPILATION_TRACK_ARTIST")
            continue

        if meta["ranked"] and cfg["compilations"]["ranked_enabled"]:
            base_stars = canonical.stars if canonical is not None else result.stars
            cat = (
                canonical.catalogue_percentile
                if canonical is not None and canonical.catalogue_percentile is not None
                else result.catalogue_percentile
            )
            if cat is not None and cat >= cfg["compilations"]["ranked_five_star_catalogue_min"]:
                promoted = min(5, base_stars + cfg["compilations"]["ranked_max_promotion"])
                if promoted > base_stars:
                    result.stars = promoted
                    result.route_stars = promoted
                    _mark_final_token(result, "RANKED_COMPILATION_PROMOTION")
        elif canonical is not None and cfg["compilations"]["inherit_canonical_rating"]:
            result.stars = canonical.stars
            result.base_star = canonical.base_star
            result.catalogue_percentile = canonical.catalogue_percentile
            result.album_percentile = canonical.album_percentile
            result.adjusted_score = canonical.adjusted_score
            result.album_strength = canonical.album_strength
            result.album_tier = canonical.album_tier
            result.age_adjusted_signal = canonical.age_adjusted_signal
            result.age_cohort_median = canonical.age_cohort_median
            result.age_cohort_label = canonical.age_cohort_label
            result.single_confidence = canonical.single_confidence
            result.single_confidence_class = canonical.single_confidence_class
            result.route_stars = canonical.route_stars or canonical.stars
            result.rating_origin = "inherit"
            result.identity_link = canonical.track_id
            result.tokens = ["COMPILATION_INHERIT", "INHERIT_CANONICAL"]
        else:
            if "COMPILATION_TRACK_ARTIST" not in result.tokens:
                result.tokens.insert(0, "COMPILATION_TRACK_ARTIST")

    # C3 per-album 5★ guard for single-artist compilations that do not inherit.
    for key, group in album_groups.items():
        meta = album_meta[key]
        if not meta.get("single_artist_compilation"):
            continue
        cap_core = int(meta.get("cap_core_count", meta["core_count"]))
        max_fives = max(3, int(round(0.25 * cap_core)))
        five_results = [
            results[track_id(row)]
            for row in group
            if track_id(row) in results
            and results[track_id(row)].stars == 5
            and results[track_id(row)].rating_origin != "user"
            and results[track_id(row)].rating_origin != "inherit"
            and not results[track_id(row)].fallback_pending
        ]
        five_results.sort(
            key=lambda result: (
                float(result.catalogue_percentile or 0.0),
                float(result.album_percentile or 0.0),
                float(result.adjusted_score or 0.0),
            ),
            reverse=True,
        )
        for result in five_results[max_fives:]:
            result.stars = 4
            result.five_star_route = None
            result.five_star_slot_rank = None
            result.five_star_candidate = False
            result.demotion_reason = "SINGLE_ARTIST_COMPILATION_5STAR_GUARD"
            _mark_final_token(result, "UPPER_TIER_CAP")

    # C8: caps run again AFTER fallback and inheritance so preserved,
    # inherited or fallback stars cannot bypass the album ceiling.
    _apply_album_upper_caps(album_groups, album_meta, results, cfg)

    # ── Live cap LAST ───────────────────────────────────────────────────
    # Compilation/canonical inheritance runs above this point, so a live 5★
    # could previously be re-introduced after the penalty. Re-apply the final
    # live ceiling after every other promotion/inheritance rule.
    for row in prepared:
        result = results.get(track_id(row))
        if (
            result is None
            or result.fallback_pending
            or result.rating_origin == "user"
            or version_kind(row) != "live"
        ):
            continue
        live_cfg = cfg["live"]
        has_studio_counterpart = (
            primary_artist(row).casefold(),
            live_base_title(str(_get(row, "title") or "")),
        ) in studio_titles
        if not has_studio_counterpart and not has_explicit_live_marker(row):
            continue
        cap = int(live_cfg["max_stars"])
        specific_evidence = bool(
            str(_get(row, "recording_mbid") or "").strip()
            and not row.get("_v2_collision")
            and row.get("_v2_signal") is not None
        )
        before_live = int(result.stars or 0)
        result.stars = max(1, min(before_live, cap))
        if result.stars != before_live:
            result.demotion_reason = "LIVE_CAP"
            _mark_final_token(result, "LIVE_CAP_FINAL")
        if (
            _result_is_strong_single(result, row)
            and specific_evidence
            and result.stars < 4
        ):
            result.stars = 4
            _mark_final_token(result, "HIGH_SINGLE_FLOOR")

    # ── Versioned renditions never outrank their canonical version ──────
    # A remix or a live recording may inherit evidence or fallback popularity,
    # but it must not end above the studio/original version of the same song.
    canonical_version_stars: dict[tuple[str, str], int] = {}
    for row in prepared:
        if version_kind(row) is not None:
            continue
        result = results.get(track_id(row))
        if result is None:
            continue
        key = canonical_key(row)
        if not key[1]:
            continue
        current = canonical_version_stars.get(key)
        if current is None or result.stars > current:
            canonical_version_stars[key] = int(result.stars or 0)

    for row in prepared:
        if version_kind(row) not in ("remix", "live"):
            continue
        result = results.get(track_id(row))
        if (
            result is None
            or result.fallback_pending
            or result.rating_origin == "user"
        ):
            continue
        canonical_stars = canonical_version_stars.get(_version_base_key(row))
        if canonical_stars and result.stars > canonical_stars:
            result.stars = canonical_stars
            result.demotion_reason = (
                result.demotion_reason or "VERSION_CANONICAL_CAP"
            )
            _mark_final_token(result, "VERSION_CANONICAL_CAP")
            result.five_star_candidate = False
            result.five_star_route = None
            result.five_star_slot_rank = None

    # Duplicate canonical copies inherit the canonical row's final rating so
    # both library rows show the same song verdict. A preserved (user) rating
    # on the duplicate is not overwritten.
    for duplicate_id, representative_id in duplicate_core_representatives.items():
        duplicate = results.get(duplicate_id)
        representative = results.get(representative_id)
        if (
            duplicate is None
            or representative is None
            or duplicate.preserved
            or duplicate.rating_origin == "user"
            or representative.fallback_pending
        ):
            continue
        duplicate.stars = representative.stars
        duplicate.base_star = representative.base_star
        duplicate.catalogue_percentile = representative.catalogue_percentile
        duplicate.album_percentile = representative.album_percentile
        duplicate.adjusted_score = representative.adjusted_score
        duplicate.album_strength = representative.album_strength
        duplicate.album_tier = representative.album_tier
        duplicate.five_star_route = representative.five_star_route
        duplicate.five_star_slot_rank = representative.five_star_slot_rank
        duplicate.five_star_candidate = representative.five_star_candidate
        duplicate.single_exception = representative.single_exception
        duplicate.upper_tier_rank = representative.upper_tier_rank
        duplicate.upper_tier_count = representative.upper_tier_count
        duplicate.upper_tier_max = representative.upper_tier_max
        duplicate.route_stars = representative.route_stars
        duplicate.rating_origin = representative.rating_origin
        duplicate.tokens = list(representative.tokens) + ["DUPLICATE_CANONICAL_COPY"]
        duplicate.demotion_reason = representative.demotion_reason

    # ── Deep-cut 2★ (config) ────────────────────────────────────────────
    for row in prepared:
        result = results.get(track_id(row))
        if result is not None:
            apply_deep_cut_two_star(result, cfg)

    # ── Short-track final clamp (config) ────────────────────────────────
    for row in prepared:
        result = results.get(track_id(row))
        if result is not None:
            apply_short_track_cap(result, row)

    # Re-attach migration provenance without becoming the final reason token.
    # Classification/identity tokens must not become the final reason token:
    # the last token describes the step that set the final stars.
    for row in prepared:
        result = results.get(track_id(row))
        if result is None:
            continue
        identity_token = row.get("_v2_lb_identity_token")
        if identity_token:
            result.tokens = [t for t in result.tokens if t != identity_token]
            result.tokens.insert(0, identity_token)
        for annotation in ("LEGACY_FROZEN_MIGRATED", "LIVE_ALBUM_LOW_COVERAGE_RERATE"):
            if annotation in result.tokens:
                result.tokens = [t for t in result.tokens if t != annotation]
                result.tokens.insert(0, annotation)

    for row in prepared:
        result = results.get(track_id(row))
        if (
            result is not None
            and row.get("_v2_legacy_frozen")
            and not result.preserved
        ):
            if "LEGACY_FROZEN_MIGRATED" not in result.tokens:
                result.tokens.insert(0, "LEGACY_FROZEN_MIGRATED")
            if not result.diagnostic:
                result.diagnostic = "LEGACY_FROZEN_MIGRATED"

    for row in prepared:
        result = results.get(track_id(row))
        if (
            result is not None
            and row.get("_v2_live_album_low_coverage")
            and not result.preserved
            and "LIVE_ALBUM_LOW_COVERAGE_RERATE" not in result.tokens
        ):
            result.tokens.insert(0, "LIVE_ALBUM_LOW_COVERAGE_RERATE")

    for result in results.values():
        finalize_rating_result(result)

    return results
