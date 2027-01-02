"""
Per-track popularity/enrichment stage.

This is the ONLY place that connects:
- enrichment external APIs
- popularity scoring
- single detection
- persistence

Optimized for high-concurrency: heavy text-search fallbacks are gated to prevent
rate-limit exhaustion and 300s+ timeout stalls on large albums.
"""
from __future__ import annotations

import json
import threading
import time
import re
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Callable

import structlog

# API clients
from api_clients.lastfm import LastFmClient
from api_clients.listenbrainz import ListenBrainzClient
from api_clients.listenbrainz import get_recording_tags
from api_clients.musicbrainz_http import (
    circuit_drop_count as _mb_circuit_drops,
    circuit_remaining_seconds as _mb_remaining_seconds,
)

# Enrichment services
from services.enrichment.musicbrainz_service import (
    get_shared_mb_client,
    get_shared_mb_service,
)

# Popularity
from services.popularity.popularity_math import (
    apply_log_ratio_audit_to_stored_score,
    calculate_combined_popularity_score,
    calculate_listenbrainz_percentile,
    evaluate_listenbrainz_validity,
    evaluate_log_ratio_deviation,
    fmt_count as _fmt_count,
    is_interlude_lb_outlier,
    reconcile_listenbrainz_score,
)
from services.popularity.popularity_config import (
    get_interlude_lb_outlier_config,
    get_instrumental_weight_penalty,
    get_live_weight_penalty,
    get_log_ratio_config,
    get_metadata_score_floor,
    get_single_boost,
    resolve_weights,
)

# Provider aggregation helpers
from services.popularity.popularity_matching import normalize_for_aggregation


def _studio_sibling_genre_source(
    source_map: dict[str, Any],
    track: dict[str, Any],
    album_context: dict[str, Any] | None,
) -> None:
    """Borrow the STUDIO recording's provider genres for a live track.

    A live album's track often has almost no genre evidence of its own —
    MusicBrainz returns just "Live" (Katatonia, *Dead Air* "July (Live)"). The
    same song's studio recording carries the real provider genres. They are
    added at ALBUM level, so they support the live recording's own track-level
    evidence instead of overruling it.
    """
    try:
        is_live = (
            bool(track.get("is_live"))
            or bool((album_context or {}).get("live_album_type"))
            or bool((album_context or {}).get("is_live_album"))
        )
        if not is_live:
            return
        title = str(track.get("title") or "").strip()
        artist = str(track.get("album_artist") or track.get("artist") or "").strip()
        if not title or not artist:
            return
        try:
            from helpers.normalization_service import strip_live_acoustic_suffix

            base_title = strip_live_acoustic_suffix(title) or title
        except Exception:
            base_title = title
        match_key = normalize_for_aggregation(base_title)
        if not match_key:
            return

        from sqlalchemy import text

        from db.engine import db_session

        cols = (
            "musicbrainz_genres",
            "listenbrainz_genres",
            "discogs_genres",
            "discogs_styles",
            "lastfm_tags",
            "audiodb_genres",
            "wikidata_genres",
        )
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT title, " + ", ".join(cols) + " FROM tracks "
                    "WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                    "AND COALESCE(is_live, 0) = 0"
                ),
                {"artist": artist},
            ).mappings().all()
        best = None
        best_hits = 0
        for row in rows:
            if normalize_for_aggregation(str(row.get("title") or "")) != match_key:
                continue
            hits = sum(1 for col in cols if str(row.get(col) or "").strip())
            if hits > best_hits:
                best, best_hits = row, hits
        if best is None:
            return
        mapping = (
            ("musicbrainz_genres", "musicbrainz@album"),
            ("listenbrainz_genres", "listenbrainz@album"),
            ("discogs_genres", "discogs_genre@album"),
            ("discogs_styles", "discogs_style@album"),
            ("lastfm_tags", "lastfm@album"),
            ("audiodb_genres", "audiodb@album"),
            ("wikidata_genres", "wikidata@album"),
        )
        for col, key_name in mapping:
            raw = best.get(col)
            if raw and not source_map.get(key_name):
                source_map[key_name] = raw
    except Exception as exc:
        logger.debug(
            "Studio sibling genre lookup failed",
            title=str(track.get("title") or ""),
            error=str(exc),
        )
from services.popularity.popularity_sources import (
    _is_alternate_performance_title,
    album_recording_batch_key,
    get_aggregated_lastfm_popularity,
    get_aggregated_listenbrainz_popularity,
    get_lastfm_track_info,
    get_search_aggregated_lastfm_popularity,
    get_work_level_listenbrainz_popularity,
    resolve_performance_title,
    track_identity_key,
)

# Detection
from services.enrichment.single_detection_service import detect_single_for_track
from services.enrichment.cover_detection_service import detect_cover_song

# Track classification
from services.catalog.album_classification_service import (
    is_bonus_track_title,
    is_instrumental_track_title as is_instrumental_track,
    is_live_or_alternate_track_title,
)

# Genre aggregation
from services.enrichment.genre_aggregation_service import (
    _parse_genre_input,
    aggregate_genres,
    is_admin_genre,
    is_junk_genre,
    is_track_affiliation_tag,
)

# DB & Normalization
from db.repositories.tracks import insert_or_update_track
from helpers.normalization_service import (
    edition_annotations_compatible,
    extract_version_info,
    preserve_title_performance_markers,
    safe_int,
    safe_str,
    is_track_artist_placeholder,
    titles_are_close_for_rename,
    titles_match_for_review,
)

# Re-fetch threshold provider
from services.popularity.popularity_cache_policy import (
    get_cache_duration_hours,
    popularity_sources_are_complete,
    provider_lookup_is_fresh,
    should_use_cached_score,
)

logger = structlog.get_logger(__name__)
_LASTFM_CLIENTS: dict[tuple[str, int], Any] = {}
_LASTFM_CLIENT_LOCK = threading.Lock()

_SOURCE_LABELS = {
    "discogs": "Discogs",
    "musicbrainz": "MB",
    "musicbrainz_compilation": "MB-Comp",
    "discogs_video": "Video",
    "lastfm": "LF",
    "radio_edit": "Radio",
}


_ALBUM_LIVE_TYPE_FIELDS: tuple[str, ...] = (
    "musicbrainz_albumtype",
    "musicbrainz_type",
    "detected_album_type",
    "musicbrainz_album_type",
    "album_type",
    "releasetype",
    # Raw, pre-corroboration MusicBrainz secondary type (e.g. "album+live"),
    # set by album_stage._resolve_album_type()/enrich_album() regardless of
    # whether the corroboration guard accepted it for the persisted/display
    # "detected_album_type". A release MusicBrainz confirms as live but whose
    # local title/track-title heuristics don't corroborate gets its
    # "detected_album_type" safely downgraded to a plain "album" -- so that
    # field alone is NOT reliable evidence of liveness. This field is: it is
    # never downgraded, only ever set from MusicBrainz's own classification.
    "musicbrainz_secondary_type_raw",
)


def _album_type_indicates_live(
    *sources: dict[str, Any] | None,
) -> bool:
    """True if any known album-type field across the given dicts reads as live.

    MusicBrainz secondary types compose as e.g. ``"album+live"``, so this is a
    substring match rather than an exact one. Checked across every dict the
    caller has on hand (track row, effective track, album_context,
    album_result) because which one actually carries the type varies by scan
    mode and by whether the album stage has already run this pass.

    ``album_context.get("live_album_type")`` is included as a direct boolean/
    string signal on top of the substring scan: it is set by the scan
    runner's ``_refresh_album_live_context`` specifically to record a live
    classification, separate from ``detected_album_type``.

    ``musicbrainz_secondary_type_raw`` (in ``_ALBUM_LIVE_TYPE_FIELDS`` above)
    is the important one for a release where MusicBrainz says live but local
    title heuristics disagree: ``detected_album_type``/``musicbrainz_albumtype``
    get safely downgraded to a plain "album" in that case (by design, to avoid
    destructively retitling studio tracks), so checking only those fields
    would miss exactly the release this whole check exists for. The raw
    field is never downgraded, so it still reads "album+live" even when every
    other field in ``sources`` says "album".
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        _lat = source.get("live_album_type")
        if _lat:
            return True
        for field in _ALBUM_LIVE_TYPE_FIELDS:
            raw = source.get(field)
            if raw and "live" in str(raw).strip().lower():
                return True
    return False


def _album_type_indicates_remix(
    *sources: dict[str, Any] | None,
) -> bool:
    """True if any known album-type field reads as a REMIX release.

    Mirrors ``_album_type_indicates_live`` (same fields, same "varies by scan
    mode" reasoning): MusicBrainz composes secondary types as ``album+remix``,
    so this is a substring match. The raw secondary type is included because
    the display/persisted type can be downgraded when local evidence does not
    corroborate it — but the MusicBrainz classification still means the tracks
    are remixes.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        if source.get("remix_album_type"):
            return True
        for field in _ALBUM_LIVE_TYPE_FIELDS:
            raw = source.get(field)
            if not raw:
                continue
            value = str(raw).strip().lower()
            if "remix" in value or "re-mix" in value:
                return True
    return False


#: Variation tokens that make a TRACK a remix. ``mix`` is included because a
#: remix album routinely names the version after its remixer ("... (P. Diddy
#: Mix)") without ever writing the word "remix".
_REMIX_TITLE_TOKENS = frozenset({"remix", "remixed", "re-mix", "re-mixed", "mix"})


def _track_title_indicates_remix(title: str) -> bool:
    try:
        _base, variants = extract_version_info(str(title or ""))
    except Exception:
        return False
    return bool(variants & _REMIX_TITLE_TOKENS)


def _has_safe_live_recording_tag(payload: dict[str, Any]) -> bool:
    """Checks for explicit 'live' tags only on MBID-bound metadata sources."""
    for col in ("musicbrainz_genres", "musicbrainz_tags", "listenbrainz_genres"):
        raw = payload.get(col)
        if not raw:
            continue
        if isinstance(raw, str):
            val = raw.lower()
            if "live" not in val:
                continue
            try:
                tags = json.loads(val)
                if any(str(t).strip() == "live" for t in tags):
                    return True
            except Exception:
                if re.search(r'\blive\b', val):
                    return True
        elif isinstance(raw, (list, tuple)):
            if any(str(t).strip().lower() == "live" for t in raw):
                return True
    return False


def _single_chips(sources_raw: Any) -> str:
    """Render the matched/unmatched single-detection sources as chips."""
    try:
        sources = json.loads(sources_raw) if isinstance(sources_raw, str) else (sources_raw or [])
    except Exception:
        sources = []

    chips: list[str] = []
    for s in sources if isinstance(sources, list) else []:
        if not isinstance(s, dict):
            continue
        src = str(s.get("source") or "")
        # Popularity standout is RATING evidence, not single evidence. Keeping
        # it in this chip list made "Single: HIGH [MB: ✓, popularity_z_standout:
        # ✓]" read as if the z-score upgraded the single verdict.
        if src == "popularity_z_standout":
            continue
        label = _SOURCE_LABELS.get(src, src)
        if src == "musicbrainz":
            quality = str((s.get("metadata") or {}).get("match_quality") or "").strip()
            if quality:
                label = f"MB:{quality}"
        chips.append(f"{label}: {'✓' if bool(s.get('matched')) else '✖'}")
    return "[" + ", ".join(chips) + "]" if chips else ""


_as_str = safe_str
_as_int = safe_int


def _as_bool(value: Any) -> bool:
    """SQLite/Postgres can hand back ``0``, ``"0"`` or ``False``."""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


#: Explicit LIVE wording only. ``is_live_or_alternate_track_title`` also accepts
#: acoustic/unplugged/orchestral/demo, which are separate columns — persisting
#: those as `is_live` would mislabel them.
_LIVE_TITLE_RE = re.compile(
    r"(?:[\(\[]\s*live\b[^)\]]*[\)\]]|[-–—]\s*live\s*$)",
    re.IGNORECASE,
)

#: Process-level memo so a VA compilation's many tracks do not each open a DB
#: session to upsert the same performer.
#:
#: ⚠️ CAPPED. It was an unbounded ``set`` that grew by distinct track artist for
#: the life of the process, with nothing clearing it between scans. A plain set
#: cannot evict by recency, but a size cap is enough here: dropping an entry only
#: costs one redundant upsert, and that statement is idempotent
#: (``ON CONFLICT (name) DO UPDATE``).
_TRACK_ARTIST_REGISTRY_CACHE: set[str] = set()
_TRACK_ARTIST_REGISTRY_MAX = 20000
_TRACK_ARTIST_REGISTRY_LOCK = threading.Lock()


def _is_live_title(title: Any) -> bool:
    return bool(_LIVE_TITLE_RE.search(str(title or "")))


def _ensure_track_artist_registered(name: str, mbid: str | None = None) -> None:
    """Make a track-only performer visible in the artists registry.

    The album stage inserts the ALBUM artist; a performer who only exists as a
    track credit (a VA compilation, a guest, a split release) previously had no
    ``artists`` row at all. This upserts the PRIMARY track artist by name, with
    its MusicBrainz id when one was resolved.
    """
    name = str(name or "").strip()
    if not name:
        return
    key = name.casefold()
    with _TRACK_ARTIST_REGISTRY_LOCK:
        if key in _TRACK_ARTIST_REGISTRY_CACHE:
            return
    try:
        from sqlalchemy import text as _text

        from db.engine import db_session as _db_session

        with _db_session() as session:
            session.execute(
                _text(
                    "INSERT INTO artists (id, name, musicbrainz_artistid) "
                    "VALUES (:name, :name, :mbid) "
                    "ON CONFLICT (name) DO UPDATE SET "
                    "musicbrainz_artistid = COALESCE("
                    "NULLIF(EXCLUDED.musicbrainz_artistid, ''), "
                    "artists.musicbrainz_artistid)"
                ),
                {"name": name, "mbid": str(mbid or "")},
            )
            session.commit()
        with _TRACK_ARTIST_REGISTRY_LOCK:
            if len(_TRACK_ARTIST_REGISTRY_CACHE) >= _TRACK_ARTIST_REGISTRY_MAX:
                # Drop half to amortise the sweep; a dropped name just means one
                # more idempotent upsert next time it is seen.
                for _stale in list(_TRACK_ARTIST_REGISTRY_CACHE)[
                    : _TRACK_ARTIST_REGISTRY_MAX // 2
                ]:
                    _TRACK_ARTIST_REGISTRY_CACHE.discard(_stale)
            _TRACK_ARTIST_REGISTRY_CACHE.add(key)
    except Exception as exc:
        logger.debug(
            "Track artist registry upsert failed", artist=name, error=str(exc)
        )


def _safe_duration(value: Any) -> float | None:
    try:
        dur = float(value or 0)
    except (TypeError, ValueError):
        return None
    if dur <= 0:
        return None
    if dur > 600:
        dur = dur / 1000.0
    return dur


def _duration_below_floor(track: dict[str, Any]) -> bool:
    dur = _safe_duration(track.get("duration"))
    if dur is None:
        return False
    return dur < 30.0


def _provider_version_sensitive() -> bool:
    """Whether provider matching keeps live/remix/acoustic/demo identity.

    V2's ``live.version_sensitive_matching`` controls this for the scan that
    feeds both engines. V1 always keeps the strict behaviour.
    """
    try:
        from helpers.config_helpers import get_config

        block = (get_config() or {}).get("rating_v2") or {}
        if not block.get("enabled", True):
            return True
        return bool((block.get("live") or {}).get("version_sensitive_matching", True))
    except Exception:
        return True


def _stage_is_forced(options: dict[str, Any], key: str) -> bool:
    """Whether one advanced-scan stage should ignore its stored data.

    A forced scan historically forced every stage. The tickboxes refine that:
    when the UI sent ``stage_selection``, only ticked stages are forced and the
    rest behave like an ordinary scan (fill missing, reuse present). Without
    ``stage_selection`` an older caller keeps the old force-everything meaning.
    """
    if not bool(options.get("force")):
        return False
    if not bool(options.get("stage_selection")):
        return True
    return bool(options.get(key))


def _genre_entries_by_vote(entries: list[Any]) -> list[str]:
    """Provider genre/tag names ordered by their vote count.

    MusicBrainz and ListenBrainz expose ``count`` on every genre/tag. That
    count is real evidence (the release-group page shows ``pop 14``,
    ``dance-pop 4``, ``alternative rock 2``); discarding it made the scorer
    treat whichever name sorted first as the strongest. Missing counts keep
    the provider's original order.
    """
    ranked: list[tuple[int, int, str]] = []
    for index, entry in enumerate(entries or []):
        if isinstance(entry, dict):
            name = str(entry.get("tag") or entry.get("name") or "").strip()
            try:
                count = int(entry.get("count") or 0)
            except (TypeError, ValueError):
                count = 0
        else:
            name = str(entry or "").strip()
            count = 0
        if name:
            ranked.append((count, -index, name))
    ranked.sort(reverse=True)
    return list(dict.fromkeys(name for _, _, name in ranked))


def _select_mb_genres(
    *,
    is_va_compilation: bool,
    recording_genres: Callable[[], list[Any]],
    release_group_genres: Callable[[], list[Any]],
) -> list[Any]:
    """Which MusicBrainz genre set one track may use.

    ⭐ ON A VA COMPILATION THE RELEASE GROUP IS THE ALBUM. It must never stand in
    for a recording that has no genres of its own: every track would inherit the
    same compilation genres. Only the recording's genres count there; a track
    with none stays empty.

    Single-artist albums keep the release-group-first order (that release group
    is the album context the track belongs to), falling back to the recording.
    The callables are lazy so a release group with genres does not trigger an
    extra recording lookup.
    """
    if is_va_compilation:
        return list(recording_genres() or [])
    return list(release_group_genres() or recording_genres() or [])


def _discogs_release_genres_allowed(album_context: dict[str, Any] | None) -> bool:
    """Whether the album-level Discogs genre lookup may run for this album.

    Discogs genres/styles belong to the RELEASE. On a VA compilation that
    release is the compilation, so its genres are album-wide and must not be
    written onto each track. It also made the scan pathological: the cache key
    includes the TRACK artist, so a 95-track compilation issued 95 Discogs
    searches through the shared 1 req/s limiter and stalled the track phase.
    """
    return not bool((album_context or {}).get("is_va_compilation"))


def _single_detection_discogs_token(
    album_context: dict[str, Any] | None, token: str
) -> str:
    """The Discogs token single detection may use for this album.

    ⭐ ON A VA COMPILATION THERE IS NO USEFUL ARTIST CACHE. Single detection
    resolves the TRACK artist's Discogs releases; on a 95-track compilation that
    is 95 different artists, so the per-artist cache never hits and every track
    pays a Discogs artist/release lookup through the shared 1 req/s limiter.
    That is the reported stall (`track_worker` blocked in ``throttle_discogs``).
    MusicBrainz, ListenBrainz and Last.fm still run; only the Discogs arm is
    skipped.
    """
    if (album_context or {}).get("is_va_compilation"):
        return ""
    return token


def _release_types_for_scope(
    album_context: dict[str, Any] | None,
    album_result: dict[str, Any] | None,
) -> tuple[str, ...]:
    """The album's release-group types, for a genre's ``scope`` check.

    A genre may require a specific release type — ``soundtrack``, ``film_score``
    and ``video_game_music`` exist only on a Soundtrack release — so the value
    must reach ``aggregate_genres``. It did not, which meant the rule could
    never fire during a SCAN; only the resync passed it.
    """
    from services.enrichment.genre_scope import release_types

    for source in (album_result, album_context):
        if not isinstance(source, dict):
            continue
        found = release_types(
            source.get("musicbrainz_albumtype")
            or source.get("detected_album_type")
            or source.get("album_type")
        )
        if found:
            return found
    return ()


def _genre_track_limit() -> int:
    """How many MUSICAL genres to write onto one track (default 3).

    Reads ``config.yaml`` through the shared getter so the count is not
    hard-coded in every call site. FAILS OPEN to 3.
    """
    try:
        from helpers.config_helpers import get_genre_track_limit

        return int(get_genre_track_limit())
    except Exception:
        return 3


def _characterise_raw_genres(
    source_map: dict[str, Any] | None,
    *,
    max_genres: int = 3,
) -> list[str]:
    """Last-resort genres from provider evidence, STILL POLICY-COMPLIANT.

    The caller reaches this only when the normal selection produced no musical
    genre at all — every candidate lost to a confidence floor, and the artist
    catalogue had nothing. Its job is "never leave a track genreless".

    ⚠️ IT MUST NOT BE A RAW FREQUENCY COUNT.

    That was the old implementation, and it applied none of the collection
    policy. Reported on a Rage Against the Machine track, whose stored value came
    out ``Alternative Rock, Math Rock, Alternative Metal`` — the exact
    frequency-then-provider order of the raw vote — even though the selector,
    handed the same evidence, returns ``Alternative Metal`` alone. The same hole
    let a stray ``Alternative Metal`` tag survive beside a Chiodos track's
    ``Post-Hardcore``/``Emo`` and put it on the Alternative Metal playlist.

    So this re-runs the REAL selector (``select_album_or_track_genres``) with the
    confidence floors relaxed to zero, and with the pools left unconstrained.
    Policy still applies — metal-over-rock, ancestor condensation and generic
    parents all run inside it — only the "must earn its slot" gate is lifted,
    which is precisely the gate that rejected everything in the first place.

    Returns ``[]`` when the evidence contains no genre at all, so the caller's
    marker-only list still stands.
    """
    if not source_map:
        return []

    try:
        from services.enrichment.genre_selection import (
            SelectionSettings,
            _settings_from_config,
            select_album_or_track_genres,
        )

        base = _settings_from_config(None)
        relaxed = SelectionSettings(
            **{
                **base.__dict__,
                # Zero floors: this path exists because the floors rejected
                # everything. The policy above them is what we still want.
                "thresholds": {
                    position: 0.0 for position in base.thresholds
                },
                # Never let the relative floor re-introduce a rejection.
                "ancestor_replace_min_ratio": 0.0,
            }
        )
        result = select_album_or_track_genres(
            source_map,
            max_genres=max_genres,
            settings=relaxed,
        )
        selected = [
            str(g) for g in (result.get("genres") or [])
            if str(g).strip() and not is_track_affiliation_tag(str(g))
        ]
        if selected:
            return selected[:max_genres]
    except Exception as exc:
        logger.debug(
            "Relaxed genre selection failed — falling back to raw provider order",
            error=str(exc),
        )

    # Genuine last resort: the selector could not run at all. Keep the old
    # behaviour rather than leaving the track with only its markers.
    counts: dict[str, int] = {}
    order: dict[str, int] = {}
    for _src_key, raw_values in (source_map or {}).items():
        for raw_genre in _parse_genre_input(raw_values):
            value = str(raw_genre or "").strip()
            if (
                not value
                or is_track_affiliation_tag(value)
                or is_admin_genre(value)
                or is_junk_genre(value)
            ):
                continue
            counts[value] = counts.get(value, 0) + 1
            order.setdefault(value, len(order))
    return sorted(counts, key=lambda g: (-counts[g], order[g]))[:max_genres]


def _album_top_genres(
    album_tracks: list[dict[str, Any]] | None,
    *,
    max_genres: int = 3,
) -> list[str]:
    if not album_tracks:
        return []

    album_source_map: dict[str, list[str]] = {}
    from services.enrichment.genre_sources import GENRE_EVIDENCE_SOURCES

    _source_cols = list(GENRE_EVIDENCE_SOURCES)

    for _at in album_tracks:
        if not isinstance(_at, dict):
            continue
        for _src, _col in _source_cols:
            raw = _at.get(_col)
            if not raw:
                continue
            _parsed_list = _parse_genre_input(raw)
            if not isinstance(_parsed_list, list):
                continue
            for _g in _parsed_list:
                if isinstance(_g, dict):
                    _g = _g.get("name") or ""
                _name = str(_g or "").strip()
                if _name:
                    album_source_map.setdefault(_src, []).append(_name)

    if not album_source_map:
        return []

    try:
        from services.enrichment.genre_aggregation_service import (
            is_propagatable_genre,
        )
        top = aggregate_genres(album_source_map, max_genres=max_genres)
        # ⭐ An album-level INHERITANCE list must carry only MUSICAL genres.
        # One track's "cover" source would make every sparse sibling inherit
        # it, and the Christmas/Holiday family describes the album's occasion
        # rather than a fact about a track with no genres of its own. Same
        # rule as the album save's fill
        # (album_save_service.apply_album_track_genres_batch).
        return [g for g in top if is_propagatable_genre(g)]
    except Exception:
        return []


def _artist_dominant_genres(
    artist: str,
    *,
    max_genres: int = 3,
) -> list[str]:
    if not artist:
        return []
    # ⚠️ MEMOISED PER PROCESS. This is an ARTIST-level query (LIMIT 500 over the
    # artist's catalogue) but it was issued once per genre-less TRACK, with no
    # cache: an album of 12 tracks lacking musical genres ran the same scan 12
    # times, and a VA compilation re-ran it for every performer. The answer
    # cannot differ between sibling tracks, and nothing in a scan invalidates it.
    _key = (str(artist).casefold().strip(), int(max_genres))
    _cached = _bounded_cache_get(_ARTIST_DOMINANT_GENRES_CACHE, _key)
    if _cached is not _MISSING:
        return list(_cached)

    try:
        from db.engine import db_session as _db_session
        from sqlalchemy import text as _text

        rows: list[dict[str, Any]] = []
        with _db_session() as session:
            result = session.execute(
                _text("""
                    SELECT musicbrainz_genres, discogs_genres, lastfm_tags,
                           listenbrainz_genres, spotify_genres, navidrome_genres,
                           audiodb_genres, wikidata_genres
                    FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND (
                        COALESCE(musicbrainz_genres::text, '') <> ''
                        OR COALESCE(discogs_genres::text, '') <> ''
                        OR COALESCE(lastfm_tags::text, '') <> ''
                        OR COALESCE(listenbrainz_genres::text, '') <> ''
                        OR COALESCE(spotify_genres::text, '') <> ''
                        OR COALESCE(navidrome_genres::text, '') <> ''
                        OR COALESCE(audiodb_genres::text, '') <> ''
                        OR COALESCE(wikidata_genres::text, '') <> ''
                      )
                    LIMIT 500
                """),
                {"artist": artist},
            )
            rows = [dict(r._mapping) for r in result.fetchall() or []]
    except Exception:
        # Do NOT cache a failure: a transient DB error must not pin "no genres"
        # for the life of the process.
        return []

    genres = _album_top_genres(rows, max_genres=max_genres) if rows else []
    _bounded_cache_put(_ARTIST_DOMINANT_GENRES_CACHE, _key, list(genres))
    return list(genres)


def _build_effective_track(
    track: dict[str, Any],
    update_payload: dict[str, Any],
) -> dict[str, Any]:
    effective_track = dict(track)
    effective_track.update(update_payload)
    return effective_track


def _album_listener_distributions(
    *,
    album_context: dict[str, Any],
    album_tracks: list[dict[str, Any]] | None = None,
    prefetched_popularity: dict[str, dict[str, Any]] | None,
) -> tuple[list[float] | None, list[float] | None, list[tuple[int, int]]]:
    """Album-scoped listener distributions, computed ONCE per album.

    ⚠️ WHY THE MEMO. The computation is a pure function of the album's tracks
    and its prefetched popularity — identical for every sibling track — but it
    was called from ``_score_track_popularity``, again from
    ``_reconstruct_raw_blend`` (which re-enters the scorer on the CACHED path
    whenever ``raw_score`` is missing), and a third time from the singles block.
    That is O(tracks²) title normalisation per album, on every scan, for an
    answer that cannot differ between tracks.

    The memo is keyed on the identity of the two inputs INSIDE ``album_context``
    — the ctx dict is built once per album and handed to every track job, so it
    is the natural cache slot. Keying on ``id()`` is safe here because the
    entries live only as long as that dict does; nothing is retained globally.
    """
    cache = album_context.get("_listener_dist_cache") if isinstance(album_context, dict) else None
    if not isinstance(cache, dict):
        cache = {}
    key = (id(album_tracks), id(prefetched_popularity))
    if key in cache:
        return cache[key]
    if len(cache) > 8:
        # One entry per album in practice; a runaway ctx must not grow forever.
        cache.clear()
    cache[key] = _build_album_listener_distributions(
        album_context=album_context,
        album_tracks=album_tracks,
        prefetched_popularity=prefetched_popularity,
    )
    if isinstance(album_context, dict):
        album_context["_listener_dist_cache"] = cache
    return cache[key]


def _build_album_listener_distributions(
    *,
    album_context: dict[str, Any],
    album_tracks: list[dict[str, Any]] | None = None,
    prefetched_popularity: dict[str, dict[str, Any]] | None,
) -> tuple[list[float] | None, list[float] | None, list[tuple[int, int]]]:
    album_lf_listeners: list[float] | None = None
    album_lb_listens: list[float] | None = None
    album_lf_lb_pairs: list[tuple[int, int]] = []

    try:
        _album_titles = {
            normalize_for_aggregation(str(t.get("title") or ""))
            for t in (album_tracks or album_context.get("tracks") or [])
        }
        _excluded_titles = {
            normalize_for_aggregation(str(t.get("title") or ""))
            for t in (album_tracks or album_context.get("tracks") or [])
            if bool(t.get("exclude_from_stats"))
            or bool(t.get("is_live"))
            or is_live_or_alternate_track_title(str(t.get("title") or ""))
            or is_bonus_track_title(str(t.get("title") or ""))
            or _duration_below_floor(t)
        }

        _all_lf_vals: list[float] = []
        _all_lb_vals: list[float] = []
        _lf_vals: list[float] = []
        _lb_vals: list[float] = []

        for _k, _e in (prefetched_popularity or {}).items():
            _norm_k = normalize_for_aggregation(str(_k or ""))
            if _norm_k not in _album_titles:
                continue
            _lfv = int(_e.get("lastfm_listeners") or 0)
            _lbv = int(_e.get("listenbrainz_listens") or 0)
            if _lfv > 0:
                _all_lf_vals.append(float(_lfv))
            if _lbv > 0:
                _all_lb_vals.append(float(_lbv))
            if _norm_k not in _excluded_titles:
                if _lfv > 0:
                    _lf_vals.append(float(_lfv))
                if _lbv > 0:
                    _lb_vals.append(float(_lbv))
                if _lfv > 0 and _lbv > 0:
                    album_lf_lb_pairs.append((_lfv, _lbv))

        if len(_lf_vals) < 3:
            _lf_vals = _all_lf_vals
        if len(_lb_vals) < 3:
            _lb_vals = _all_lb_vals

        if len(_lf_vals) >= 3:
            album_lf_listeners = _lf_vals
        if len(_lb_vals) >= 3:
            album_lb_listens = _lb_vals
    except Exception:
        album_lf_listeners = None
        album_lb_listens = None

    return album_lf_listeners, album_lb_listens, album_lf_lb_pairs


def _album_recording_batch_keys(
    *,
    primary_artist: str,
    primary_title: str,
    batch_artist: str = "",
    batch_title: str = "",
    disc: Any = None,
    track_number: Any = None,
) -> list[str]:
    keys: list[str] = []
    for _artist, _title in ((primary_artist, primary_title), (batch_artist, batch_title)):
        if not _artist or not _title:
            continue
        for _key in (
            album_recording_batch_key(_artist, _title, disc, track_number),
            album_recording_batch_key(_artist, _title),
        ):
            if _key and _key not in keys:
                keys.append(_key)
    return keys


def _album_edition_annotation(
    album_context: dict[str, Any] | None,
    album_tracks: list[dict[str, Any]] | None = None,
) -> str | None:
    """The album's edition annotation, computed ONCE per album.

    ⚠️ WHY THE MEMO. This concatenates EVERY track title of the album and runs
    ``album_version_annotation`` over the result — an album-shaped answer — but
    it was called once per TRACK (from ``process_track``) to feed a MusicBrainz
    lookup that is then usually skipped on the cached path. On a 12-track album
    that is 12 identical passes over the same 12 titles.
    """
    context = album_context if isinstance(album_context, dict) else {}
    if "_edition_annotation" in context:
        return context["_edition_annotation"]

    album_name = _as_str(context.get("album"))

    titles: list[str] = []
    for source in (album_tracks, context.get("tracks")):
        for entry in (source or []):
            if isinstance(entry, dict):
                titles.append(_as_str(entry.get("title")))

    try:
        from helpers.normalization_service import album_version_annotation
        result = album_version_annotation(album_name, titles)
    except Exception as exc:
        logger.debug("Album version annotation lookup failed", error=str(exc))
        result = None
    if isinstance(album_context, dict):
        context["_edition_annotation"] = result
    return result


_GENRE_SOURCE_COLUMNS = (
    "musicbrainz_genres",
    "discogs_genres",
    "listenbrainz_genres",
    "spotify_genres",
    "lastfm_tags",
    "audiodb_genres",
    "wikidata_genres",
)


def _has_real_genres(track: dict[str, Any]) -> bool:
    for column in _GENRE_SOURCE_COLUMNS:
        raw = track.get(column)
        if not raw:
            continue
        if isinstance(raw, str):
            stripped = raw.strip()
            if not stripped or stripped.lower() in ("[]", "{}", "null", "none"):
                continue
            return True
        elif isinstance(raw, (list, dict)) and len(raw) > 0:
            return True
    return False


def _track_needs_metadata_enrichment(track: dict[str, Any]) -> bool:
    mbid = _as_str(track.get("recording_mbid") or track.get("mbid") or track.get("musicbrainz_trackid")).strip()
    if not mbid:
        return True
    if not _has_real_genres(track):
        return True
    return False


_ALBUM_TYPE_COLUMNS = frozenset({"musicbrainz_albumtype", "spotify_album_type", "releasetype"})
_ALBUM_MBID_COLUMNS = frozenset({
    "musicbrainz_album_mbid", "musicbrainz_albumid", "musicbrainz_releasegroupid",
})
# ``album`` is protected as well: the loaded row is read BEFORE the album
# stage and the deferred album rename, so on the full-row fallback (no
# snapshot) its stale album name was written straight back over a rename —
# the reported "Digimortal (digipak)" that never stuck. A payload that really
# sets the album (MusicBrainz filling an EMPTY album) still claims it.
_STALE_PROTECTED_COLUMNS = (
    frozenset({"title", "album", "album_artist"})
    | _ALBUM_TYPE_COLUMNS
    | _ALBUM_MBID_COLUMNS
)

_MB_RG_GENRE_CACHE: dict[str, tuple[list, list]] = {}
_MB_RECORDING_GENRE_CACHE: dict[str, tuple[list, list]] = {}
#: Discogs genres+styles per (artist, album) — release genres are ALBUM-level,
#: so one search serves every track of the album instead of one per track
#: (a 20-track album was 20 Discogs searches and hit the rate limit).
_DISCOGS_GENRE_CACHE: dict[tuple[str, str], list] = {}
_LB_RECORDING_TAGS_CACHE: dict[str, list] = {}
#: ``_artist_dominant_genres`` results, keyed ``(artist.casefold(), max_genres)``.
#:
#: ARTIST-level, but it was queried once per genre-less TRACK with no cache — the
#: same LIMIT-500 catalogue scan repeated for every sibling and every performer on
#: a compilation. Shares ``_GENRE_CACHE_LOCK`` and ``_GENRE_CACHE_MAX``.
_ARTIST_DOMINANT_GENRES_CACHE: dict[tuple[str, int], list] = {}
_GENRE_CACHE_MAX = 4000

# ⚠️ The scan runs up to 8 ``process_track`` workers at once. Unguarded, the
# eviction loop could raise "dictionary changed size during iteration", and
# reading ``cache[key]`` straight after the put could raise KeyError when
# another thread had just evicted it — either way the genre was silently
# skipped. All access goes through this lock, and callers keep the fetched
# value in a local instead of reading it back.
_GENRE_CACHE_LOCK = threading.Lock()
_MISSING = object()


def _bounded_cache_get(cache: dict[Any, Any], key: Any) -> Any:
    """Cached value for *key*, or ``_MISSING``. Promotes the entry (LRU).

    The promotion matters as much as the value: without it the eviction in
    ``_bounded_cache_put`` could only ever see insertion order, so the hottest
    keys were discarded first. See that function's note.
    """
    with _GENRE_CACHE_LOCK:
        if key not in cache:
            return _MISSING
        value = cache.pop(key)
        cache[key] = value
        return value


def _bounded_cache_put(cache: dict[Any, Any], key: Any, value: Any) -> None:
    """Store *key* → *value*, evicting the LEAST-RECENTLY-USED entry.

    ⚠️ ``next(iter(cache))`` WAS FIFO, NOT LRU — and that is what turned these
    caches into miss generators on a real library.

    The scan touches release groups and recordings in album order, so the
    entries inserted FIRST are the ones fetched again EARLIEST in the next pass.
    Evicting by insertion order therefore guaranteed the hottest keys were gone
    before they could be reused: ``_MB_RECORDING_GENRE_CACHE`` is keyed per
    RECORDING, so any library above ``_GENRE_CACHE_MAX`` recordings thrashed and
    every miss cost a rate-limited MusicBrainz ``get_recording`` (1 req/s).

    ``dict`` preserves insertion order and ``pop``/re-assign moves a key to the
    end, so a touch on read promotes it. ``_bounded_cache_get`` cannot do that
    under a plain ``dict`` without a write, so promotion happens here and in the
    read helpers that expect it.
    """
    with _GENRE_CACHE_LOCK:
        if key in cache:
            # Promote: drop and re-insert so this key is the newest.
            cache.pop(key, None)
        while len(cache) >= _GENRE_CACHE_MAX:
            try:
                cache.pop(next(iter(cache)))
            except (StopIteration, KeyError):
                break
        cache[key] = value


def _bounded_cache_touch(cache: dict[Any, Any], key: Any) -> Any:
    """Read *key*, promoting it to most-recently-used. ``_MISSING`` if absent."""
    with _GENRE_CACHE_LOCK:
        if key not in cache:
            return _MISSING
        value = cache.pop(key)
        cache[key] = value
        return value


#: "feat." credits — WORD-bounded. A plain ``"feat" in text`` also matched
#: "Feather", "Defeated" and "Feats", which flagged them as featured tracks
#: and changed their score.
_FEATURED_RE = re.compile(r"\b(?:feat|ft|featuring)\b\.?", re.IGNORECASE)


def _is_featured(*texts: Any) -> bool:
    return any(_FEATURED_RE.search(str(t or "")) for t in texts)


def _batch_mb_entry(
    options: dict[str, Any],
    *,
    artist: str,
    title: str,
    track: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The album-release batch entry for this track, by the batch's OWN keys.

    The batch is keyed by ``album_recording_batch_key`` (position-qualified
    first, then plain). Two fallbacks here used to build their own
    ``f"{artist}::{title}"`` string instead, which only matched if that
    happened to be the key format — the same lookup ``_resolve_track_mb_metadata``
    does correctly.
    """
    batch = options.get("mb_batch_metadata") or {}
    if not batch or not artist or not title:
        return None
    for key in _album_recording_batch_keys(
        primary_artist=artist,
        primary_title=title,
        disc=(track or {}).get("disc_number"),
        track_number=(track or {}).get("track_number"),
    ):
        entry = batch.get(key)
        if entry:
            return entry
    # Legacy key form, kept so nothing that matched before stops matching.
    return batch.get(f"{artist.lower()}::{title.lower()}")


# ── Persisting only what changed ─────────────────────────────────────────
_JSONISH_FIELDS = frozenset({
    "musicbrainz_genres", "discogs_genres", "lastfm_tags",
    "listenbrainz_genres", "spotify_genres", "essentia_genres",
    "manual_genres", "navidrome_genres", "single_sources", "writer",
    "audiodb_genres", "wikidata_genres", "mb_ignored_fields",
})


def _comparable(value: Any, field: str = "") -> Any:
    """A value normalised for "did this column change?" comparisons.

    JSON columns come back from the DB as lists but are written as JSON text,
    so both sides are parsed before comparing. Anything that cannot be
    normalised is compared as stripped text. A false "changed" only costs a
    redundant write; a false "unchanged" would lose data, so every doubt
    resolves to "changed".
    """
    if value is None:
        return None
    if field in _JSONISH_FIELDS or isinstance(value, (list, dict)):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return value.strip()
        if isinstance(value, (list, dict)):
            return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    if isinstance(value, float):
        return round(value, 6)
    return str(value).strip()


def _changed_columns(
    effective_track: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Columns of *effective_track* that differ from the load-time *snapshot*.

    Keys starting with ``_`` are in-memory scan state, never columns.
    """
    changed: dict[str, Any] = {}
    for key, value in effective_track.items():
        if key == "id" or str(key).startswith("_"):
            continue
        if key not in snapshot:
            changed[key] = value
            continue
        if _comparable(value, key) != _comparable(snapshot.get(key), key):
            changed[key] = value
    return changed


def _strip_album_type_columns(
    track: dict[str, Any],
    update_payload: dict[str, Any],
) -> dict[str, Any]:
    result = dict(track)
    result.update(update_payload)
    for col in _STALE_PROTECTED_COLUMNS:
        if col not in update_payload:
            result.pop(col, None)
    return result


def _looks_like_json_fragment(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    if stripped[0] in "[{" or stripped[-1] in "]}":
        return True
    if "''" in stripped:
        return True
    if '\\"' in stripped:
        return True
    return False


def _coerce_writer_list(raw: Any) -> list[str]:
    value: Any = raw

    for _ in range(5):
        if isinstance(value, list):
            break
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped or stripped.lower() in ("[]", "null", "none"):
                return []
            try:
                value = json.loads(stripped)
                continue
            except Exception:
                # A plain comma/semicolon string (the per-track MusicBrainz
                # writer is built with ", ".join) is a NAME LIST, not one name.
                # Keeping it whole made the scan write a single writer and the
                # review then propose a "change" that was only the split.
                value = [
                    part.strip()
                    for part in re.split(r"\s*[,;]\s*", stripped)
                    if part.strip()
                ]
                break
        else:
            return []
    else:
        return []

    if not isinstance(value, list):
        return []

    flat_writers: list[str] = []

    def _add_candidate(candidate: Any) -> None:
        if isinstance(candidate, (list, tuple)):
            for sub in candidate:
                _add_candidate(sub)
            return
        text = str(candidate or "").strip().strip("'\"").strip()
        if not text:
            return
        if _looks_like_json_fragment(text):
            return
        if text not in flat_writers:
            flat_writers.append(text)

    for item in value:
        _add_candidate(item)

    return flat_writers


LB_SECONDARY_MIN_LF_LISTENERS = 5000
LB_SECONDARY_LF_RATIO = 0.05


def _lb_zero_fallback_enabled() -> bool:
    """Whether a zero or implausibly low MBID-scoped LB count may be retried.

    A compilation-only or mismatched recording MBID often has no LB audience
    (or a tiny one, far below its album) while the canonical recording does;
    the fallback finds it. Set
    ``api_integrations.listenbrainz.zero_mbid_fallback: false`` to avoid the
    extra MusicBrainz search on large scans.
    """
    try:
        from helpers.config_helpers import get_config

        cfg = (
            (get_config() or {}).get("api_integrations", {}).get("listenbrainz", {})
            or {}
        )
        return bool(cfg.get("zero_mbid_fallback", True))
    except Exception:
        return True


def _lb_needs_title_fallback(
    *,
    listenbrainz_listens: int,
    album_lb_listens: list[int] | None,
) -> bool:
    """Whether the MBID-scoped LB count is zero or far below its album.

    Reuses ``evaluate_listenbrainz_validity``'s album-median rule rather than
    introducing a new threshold. A low-but-nonzero count (Seek & Destroy: 2
    listens on an album whose other tracks have 20k+) is as suspect as zero and
    should get the same title/artist recovery attempt.
    """
    count = int(listenbrainz_listens or 0)
    if count <= 0:
        return True
    try:
        _valid, reasons = evaluate_listenbrainz_validity(
            listenbrainz_listens=count,
            album_lb_listens=album_lb_listens,
            is_single=False,
        )
        return "lb_far_below_album_median" in reasons
    except Exception:
        return False


def _fallback_recording_mbid(fallback: dict[str, Any], current: str) -> str:
    """Adopt the fallback's recording MBID only when it unambiguously names one."""
    mbids = [
        str(mbid).strip()
        for mbid in ((fallback or {}).get("mbids") or [])
        if str(mbid).strip()
    ]
    if len(mbids) == 1 and mbids[0] != str(current or ""):
        return mbids[0]
    return str(current or "")


def _shared_lastfm_client(api_key: str) -> Any:
    """Reuse one LastFmClient per API key (and client class) so album caches survive."""
    key = (str(api_key or ""), id(LastFmClient))
    with _LASTFM_CLIENT_LOCK:
        client = _LASTFM_CLIENTS.get(key)
        if client is None:
            client = LastFmClient(api_key)
            _LASTFM_CLIENTS[key] = client
        return client


def _score_track_popularity(
    *,
    track_id: str,
    artist: str,
    title: str,
    lastfm_listeners: int,
    listenbrainz_listens: int,
    artist_max_lf_listeners: int,
    album_lb_listens: list[int] | None,
    album_context: dict[str, Any],
    album_tracks: list[dict[str, Any]] | None = None,
    prefetched_popularity: dict[str, dict[str, Any]] | None,
    release_date: str | None,
    is_single: bool,
    has_mb_meta: bool,
    is_featured_track: bool,
    is_live_track: bool,
    is_instrumental_track: bool = False,
    lastfm_playcount_available: bool = True,
    artist_lf_context: dict[str, Any] | None,
    track_duration: float | None = None,
) -> tuple[dict[str, Any], float]:
    lastfm_weight_override = None
    if artist_lf_context and (artist_lf_context.get("total") or 0) > 0 and lastfm_listeners > 0:
        try:
            from services.enrichment.single_detection_context_service import get_dynamic_lastfm_weight
            _live_lf_base, _, _ = resolve_weights()
            lastfm_weight_override = get_dynamic_lastfm_weight(
                artist_lf_context,
                int(lastfm_listeners or 0),
                _live_lf_base,
            )
        except Exception as exc:
            logger.debug("Dynamic LF weight failed", track_id=track_id, error=str(exc))

    try:
        cfg_single_boost = get_single_boost()
        cfg_floor = get_metadata_score_floor()
        cfg_live_penalty = get_live_weight_penalty()
        cfg_instrumental_penalty = get_instrumental_weight_penalty()
    except Exception:
        cfg_single_boost, cfg_floor, cfg_live_penalty, cfg_instrumental_penalty = 1.15, 5.0, 0.5, 0.8

    _album_lf_listeners, _album_lb_fresh, _album_lf_lb_pairs = (
        _album_listener_distributions(
            album_context=album_context,
            album_tracks=album_tracks,
            prefetched_popularity=prefetched_popularity,
        )
    )
    if _album_lb_fresh:
        album_lb_listens = _album_lb_fresh

    _score_lb = listenbrainz_listens
    try:
        _lb_valid, _lb_reasons = evaluate_listenbrainz_validity(
            listenbrainz_listens=listenbrainz_listens,
            lastfm_listeners=lastfm_listeners,
            album_lb_listens=album_lb_listens,
            album_lf_lb_pairs=_album_lf_lb_pairs or None,
            is_single=is_single,
        )
        if not _lb_valid:
            _score_lb = 0
    except Exception as exc:
        logger.debug("LB realism check failed", track_id=track_id, error=str(exc))

    _lr_cfg = get_log_ratio_config()
    _audit_verdict = "VALID"
    if _lr_cfg.get("enabled", True):
        try:
            _album_pairs: list[tuple[int, int]] = []
            _cur_norm = normalize_for_aggregation(str(title or ""))
            for _at in (album_tracks or []):
                _lfv = int(_at.get("lastfm_listeners") or 0)
                _lbv = int(_at.get("listenbrainz_listens") or 0)
                if _lfv <= 0 or _lbv <= 0:
                    continue
                if normalize_for_aggregation(str(_at.get("title") or "")) == _cur_norm:
                    if lastfm_listeners > 0 and listenbrainz_listens > 0:
                        _album_pairs.append((int(lastfm_listeners), int(listenbrainz_listens)))
                    continue
                _album_pairs.append((_lfv, _lbv))

            _audit_verdict = evaluate_log_ratio_deviation(
                lastfm_listeners=lastfm_listeners,
                listenbrainz_listens=listenbrainz_listens,
                album_lf_lb_pairs=_album_pairs or None,
                divergence_threshold=float(_lr_cfg.get("divergence_threshold", 0.85)),
                reject_lf_min_lb=int(_lr_cfg.get("reject_lf_min_lb", 50)),
                reject_lb_min_lf=int(_lr_cfg.get("reject_lb_min_lf", 100)),
            )
            if _audit_verdict == "REJECT_LF":
                _score_lb = listenbrainz_listens
        except Exception as exc:
            logger.debug("Log-MAD audit failed", track_id=track_id, error=str(exc))
            _audit_verdict = "VALID"

    try:
        _il_cfg = get_interlude_lb_outlier_config()
        if _il_cfg.get("enabled", True) and track_duration is not None:
            if is_interlude_lb_outlier(
                duration_seconds=track_duration,
                lastfm_listeners=lastfm_listeners,
                listenbrainz_listens=listenbrainz_listens,
                album_lf_lb_pairs=_album_lf_lb_pairs or None,
                # ListenBrainz-only comparison: this track's LB count against the
                # album's own LB counts. V2 has no Last.fm term, so the old
                # LB/LF-ratio test could not fire on a stale Last.fm count.
                album_lb_listens=album_lb_listens,
                max_duration_s=float(_il_cfg.get("max_duration_s", 180.0)),
                ratio_factor=float(_il_cfg.get("ratio_factor", 3.0)),
                min_lb=int(_il_cfg.get("min_lb", 500)),
            ):
                _score_lb = 0
                _audit_verdict = "REJECT_LB"
    except Exception as exc:
        logger.debug("Interlude LB outlier check failed", track_id=track_id, error=str(exc))

    _scored = calculate_combined_popularity_score(
        lastfm_listeners=lastfm_listeners,
        lastfm_artist_max_listeners=artist_max_lf_listeners,
        listenbrainz_listens=_score_lb,
        album_lb_listens=album_lb_listens,
        album_lf_listeners=_album_lf_listeners,
        age_source_value=_score_lb,
        release_date=release_date,
        is_single=is_single,
        has_metadata=has_mb_meta,
        is_featured_track=is_featured_track,
        is_live_track=is_live_track,
        is_instrumental_track=is_instrumental_track,
        lastfm_playcount_available=lastfm_playcount_available,
        lastfm_weight_override=lastfm_weight_override,
        source_audit=_audit_verdict,
        single_boost=cfg_single_boost,
        metadata_score_floor=cfg_floor,
        live_weight_penalty=cfg_live_penalty,
        instrumental_weight_penalty=cfg_instrumental_penalty,
    )

    if isinstance(_scored, tuple):
        score_data = _scored[0] if _scored else {}
    else:
        score_data = _scored

    if not isinstance(score_data, dict):
        logger.warning(
            "Unexpected score payload type from calculate_combined_popularity_score",
            track_id=track_id,
            payload_type=type(score_data).__name__,
        )
        score_data = {}

    # Actual calculation values for DEBUG (never a reconstructed formula).
    try:
        from helpers.scan_log import log_evidence
        from services.popularity.popularity_math import (
            LASTFM_SCORE_LISTENER_CEILING,
            LISTENER_ONLY_LASTFM_CEILING,
            calculate_lastfm_popularity_score,
        )

        _base_lf_w, _base_lb_w, _base_age_w = resolve_weights()
        log_evidence(
            "score.calculation",
            f"Score: {title}",
            track_id=track_id,
            artist=artist,
            lastfm_listeners=lastfm_listeners,
            listenbrainz_listens=listenbrainz_listens,
            lastfm_absolute_curve=round(
                calculate_lastfm_popularity_score(int(lastfm_listeners or 0)), 3
            ),
            lastfm_component=score_data.get("lastfm_score"),
            listenbrainz_component=score_data.get("listenbrainz_score"),
            combined=score_data.get("combined_score"),
            lastfm_ceiling_listeners=LASTFM_SCORE_LISTENER_CEILING,
            listener_only_ceiling=LISTENER_ONLY_LASTFM_CEILING,
            lastfm_playcount_available=lastfm_playcount_available,
            base_weights={"lastfm": _base_lf_w, "listenbrainz": _base_lb_w, "age": _base_age_w},
            is_live=is_live_track,
            is_instrumental=is_instrumental_track,
            single_boost=cfg_single_boost,
            live_weight_penalty=cfg_live_penalty,
            instrumental_weight_penalty=cfg_instrumental_penalty,
            source_audit=_audit_verdict,
        )
    except Exception as exc:
        logger.debug("Score evidence failed", track_id=track_id, error=str(exc))

    try:
        lb_percentile = calculate_listenbrainz_percentile(_score_lb, album_lb_listens) if album_lb_listens else 0.0
    except Exception:
        lb_percentile = 0.0

    return score_data, lb_percentile


def _reconstruct_raw_blend(
    *,
    track: dict[str, Any],
    title: str,
    artist: str,
    album_context: dict[str, Any],
    album_tracks: list[dict[str, Any]] | None,
    album_lb_listens: list[int] | None,
    prefetched_popularity: dict[str, dict[str, Any]] | None,
    artist_max_lf_listeners: int,
    artist_lf_context: dict[str, Any] | None,
    is_live_track: bool,
    track_duration: float | None,
) -> float:
    """Rebuild a pre-016 row's PRE-remap blend from its own stored data.

    Rows written before migration 016 have ``raw_score IS NULL``; their only
    stored score is ``final_score``, which the album-relative remap already
    REWROTE. The cached paths used to feed that remapped value back into the
    remap as if it were the raw blend — the erosion loop: the top track's z
    decays monotonically each pass and crosses below the 5★ bound
    (album_z ≥ 1.0), after which 5★ is unreachable and the album flattens
    into the mid bands. That is exactly the reported symptom:
    previously-scanned albums reset to 3★ on an ordinary non-forced scan
    while CLEAN albums — which take the fresh path and persist a genuine raw
    — rate correctly.

    ``_score_track_popularity`` is a PURE function of stored data (stored
    listeners, album context, cached verdict flags) — no network — so the
    true blend is rebuilt EXACTLY as a fresh scan would compute it and
    persisted (``raw_score``), repairing the damage in one pass and making
    every future pass stable. Returns 0.0 when the row lacks even stored
    listeners to reconstruct from — the caller then leaves the raw UNKNOWN
    (0), which the remap SKIPS (``raw <= 0``) rather than corrupting.
    """
    try:
        lastfm_listeners = _as_int(track.get("lastfm_listeners") or 0)
        listenbrainz_listens = _as_int(track.get("listenbrainz_listens") or 0)
        if lastfm_listeners <= 0 and listenbrainz_listens <= 0:
            return 0.0
        _title = _as_str(title or track.get("title"))
        _artist = _as_str(artist or track.get("artist"))
        _rec_mbid = _as_str(
            track.get("recording_mbid")
            or track.get("mbid")
            or track.get("musicbrainz_trackid")
            or ""
        )
        score_data, _lb_pct = _score_track_popularity(
            track_id=_as_str(track.get("id") or ""),
            artist=_artist,
            title=_title,
            lastfm_listeners=lastfm_listeners,
            listenbrainz_listens=listenbrainz_listens,
            artist_max_lf_listeners=artist_max_lf_listeners,
            album_lb_listens=album_lb_listens,
            album_context=album_context,
            album_tracks=album_tracks,
            prefetched_popularity=prefetched_popularity,
            release_date=_as_str(track.get("year") or track.get("release_year")) or None,
            is_single=bool(track.get("is_single")),
            has_mb_meta=bool(_rec_mbid),
            is_featured_track=_is_featured(_artist, _title),
            is_live_track=is_live_track,
            is_instrumental_track=is_instrumental_track(_title),
            artist_lf_context=artist_lf_context,
            track_duration=track_duration,
        )
        return float((score_data or {}).get("combined_score") or 0.0)
    except Exception as exc:
        logger.debug(
            "Raw blend reconstruction failed",
            track_id=track.get("id"),
            error=str(exc),
        )
        return 0.0


def _same_album_release(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if not edition_annotations_compatible(a, b):
        return False
    return (
        SequenceMatcher(None, a.lower(), b.lower()).ratio()
        >= 0.85
    )


def _field_ignored_for_track(track: dict[str, Any], field: str) -> bool:
    """True when the user permanently ignores ``field`` for this track.

    Reads ``mb_ignored_fields`` — the JSON array the Compare UI's Ignore
    button writes via ``ignore-mb-field``. A field ignored there must stay
    ignored by the scan too, otherwise the scan would clobber a decision the
    user explicitly made on the album page.
    """
    raw = track.get("mb_ignored_fields")
    if not raw:
        return False
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, list):
        return False
    return field in {str(item) for item in parsed}


def _metadata_update_allowed() -> bool:
    """True when the scan may ACT on MusicBrainz metadata.

    ``metadata_update.apply_during_scan`` (default true) decides whether the
    scan applies metadata it resolves or instead records it as a
    pending_mb_updates recommendation (recommend-only mode). The title
    promotion must not fire in recommend-only mode — the user asked to review
    changes there.
    """
    try:
        from helpers.config_helpers import get_metadata_update_config

        return bool((get_metadata_update_config() or {}).get("apply_during_scan", True))
    except Exception:
        # Fail open: an unreadable config must not silently stop the scan from
        # applying metadata it has always applied.
        return True


def _file_tag_artist(track: dict[str, Any]) -> str:
    """The ARTIST written in this track's own file, or ``""``.

    ⭐ REPORTED: individual recording MBIDs were not looked up on a Various
    Artists compilation that never matched a MusicBrainz release. Its rows can
    still carry the album placeholder as ``artist`` ("Various Artists"), and
    searching ``artist:"Various Artists"`` finds nothing — then the miss is
    stamped durably and locks the track out of the per-track lookup for the
    negative-cache TTL. The file's own ARTIST tag is the performer the operator
    sees, so it becomes the search artist.
    """
    file_path = str(track.get("file_path") or "").strip()
    if not file_path:
        return ""
    try:
        from helpers.metadata_reader import read_mp3_metadata
        from services.metadata.tag_file_service import resolve_music_file_path

        resolved = resolve_music_file_path(file_path) or file_path
        tags = read_mp3_metadata(resolved) or {}
    except Exception as exc:
        logger.debug(
            "Track MBID lookup: file artist read failed",
            file_path=file_path,
            error=str(exc),
        )
        return ""
    artist = str(tags.get("artist") or "").strip()
    if artist and not is_track_artist_placeholder(artist):
        return artist
    return ""


def _resolve_track_mb_metadata(
    *,
    track_id: str,
    track: dict[str, Any],
    track_title: str,
    track_artist: str,
    frozen_track: bool,
    force_meta: bool,
    options: dict[str, Any],
    batch_artist: str = "",
    batch_title: str = "",
    album_context: dict[str, Any] | None = None,
    album_result: dict[str, Any] | None = None,
    edition_annotation: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if options.get("album_release_resolved") or options.get(
        "album_release_checked_empty"
    ):
        # ⭐ DURABLE "CHECKED AGAINST THE ALBUM RELEASE" STAMP.
        #
        # Written even when this row did NOT map to a release track: an extra no
        # release track can claim must not force the album through again on every
        # scan. ``is_album_incomplete`` treats a fresh stamp as terminal for the
        # release-track/artist-ID requirement, exactly like
        # ``recording_mbid_checked_at`` does for a confirmed recording-search miss.
        payload["release_identity_checked_at"] = datetime.now(timezone.utc)
    _drops_before_resolution = int(_mb_circuit_drops() or 0)
    _resolution_attempted = False
    _resolution_outage = False
    _stored_artist_mbid = _as_str(
        track.get("musicbrainz_artistid") or track.get("musicbrainz_artist_id")
    ).strip()
    _stored_work_mbid = _as_str(
        track.get("musicbrainz_workid") or track.get("work_mbid")
    ).strip()
    _stored_mbid = _as_str(
        track.get("recording_mbid") or track.get("mbid") or track.get("musicbrainz_trackid")
    ).strip()
    title = _as_str(track_title or "")
    artist = _as_str(track_artist or "")

    _has_mbid = bool(_stored_mbid)
    _has_genres = _has_real_genres(track)
    _needs_enrichment = _track_needs_metadata_enrichment(track)
    _is_live_release = bool(
        _album_type_indicates_live(track, album_context, album_result)
        or is_live_or_alternate_track_title(title)
    )
    _force_meta = bool(force_meta) or _needs_enrichment
    if _is_live_release and _stored_mbid:
        # A live performance's stored MBID is authoritative, and forced scans
        # must not turn into one full recording.get per live track (S&M had 21
        # live tracks each waiting 60s on MusicBrainz). The album snapshot /
        # batch identity is used when available; any genuinely missing field
        # still resolves through a single direct MBID lookup without a search.
        _force_meta = False

    mb_data = None
    # An unconfirmed batch title match (see the deferred-to-approval branch
    # below). Carried out so ``process_track`` can stash it onto
    # ``tracks.pending_mb_updates`` — the dashboard's "metadata requiring
    # approval" panel.
    _title_recommendation: dict[str, Any] | None = None
    if title and artist:
        _batch_mb = options.get("mb_batch_metadata") or {}
        for _batch_key in _album_recording_batch_keys(
            primary_artist=artist,
            primary_title=title,
            batch_artist=batch_artist,
            batch_title=batch_title,
            disc=track.get("disc_number"),
            track_number=track.get("track_number"),
        ):
            mb_data = _batch_mb.get(_batch_key)
            if mb_data:
                break

        _batch_mbid = _as_str((mb_data or {}).get("recording_mbid")).strip()
        _batch_corrects = bool(_batch_mbid) and _batch_mbid != _stored_mbid

        # ⚠️ A RESOLVED RECORDING IS NOT A RESOLVED ROW.
        #
        # Reported: on Skindred — *You Got This*, a completed scan left every
        # track's "MusicBrainz Release Track ID: empty → <id>" pending, so the
        # album reviewed them all as unapplied changes even though
        # metadata_update.apply_during_scan is ON.
        #
        # The skip below was "has a recording MBID and has genres → nothing to
        # do", and it dropped the WHOLE batch entry — including the
        # ``release_track_mbid`` the album batch had just resolved. The release
        # track id is a SEPARATE identity from the recording id: an album already
        # in the library is fully resolved as recordings yet still has no
        # position on its release, which is the normal state after an import that
        # only carried recording ids.
        #
        # So the batch must also survive when it supplies a release-track id this
        # row does not have. Otherwise the value is thrown away before the
        # ``payload["musicbrainz_releasetrackid"]`` assignment can ever run.
        _batch_release_track = _as_str(
            (mb_data or {}).get("release_track_mbid")
        ).strip()
        _stored_release_track = _as_str(
            track.get("musicbrainz_releasetrackid")
        ).strip()
        _batch_fills_release_track = bool(_batch_release_track) and not _stored_release_track
        _batch_fills_artist = bool(
            _as_str((mb_data or {}).get("artist_mbid")).strip()
        ) and not _stored_artist_mbid
        _batch_fills_work = bool(
            _as_str((mb_data or {}).get("work_mbid")).strip()
        ) and not _stored_work_mbid
        _batch_has_metadata = bool(
            mb_data
            and any(
                mb_data.get(_key)
                for _key in (
                    "artist_mbid",
                    "writer",
                    "work_mbid",
                    "is_cover",
                    "is_cover_relation",
                )
            )
        )
        # A resolved recording + genres is not a complete metadata row: the
        # album completeness gate also requires the work MBID, and cover
        # detection uses it. Without this condition the scan kept forcing the
        # album as "missing work MBID" while this gate skipped the very lookup
        # that could fill it. A fresh work_mbid_checked_at stamp is terminal so
        # a recording genuinely without a work is not re-fetched forever.
        _needs_work_lookup = (
            bool(_stored_mbid)
            and not _is_live_release
            and not _stored_work_mbid
            and not _batch_fills_work
            and not bool(options.get("metadata_only"))
            and not provider_lookup_is_fresh(
                track.get("work_mbid_checked_at"), 7
            )
            # The album release snapshot already asked for work-rels on every
            # recording. If it found no work for this row, a per-track
            # recording fetch cannot improve on it — skip the fallback churn.
            and not (mb_data and options.get("album_release_resolved"))
        )

        if (frozen_track and not _force_meta) or (
            _has_mbid
            and _has_genres
            and not _force_meta
            and not _needs_work_lookup
            and not _batch_corrects
            and not _batch_fills_release_track
            and not _batch_fills_artist
            and not _batch_fills_work
        ):
            logger.debug("Skipping MB metadata lookup", track_id=track_id, reason="frozen or fully resolved")
            mb_data = None
        else:
            if _batch_corrects:
                logger.info(
                    "[MB] album-release recording identity applied",
                    track_id=track_id,
                    title=title,
                    stored_mbid=_stored_mbid or None,
                    release_mbid=_batch_mbid,
                )

            _from_batch = bool(mb_data)
            _resolution_attempted = bool(
                _batch_has_metadata
                or (
                    mb_data
                    and str(mb_data.get("identity_source") or "")
                    in {"release", "tracklist"}
                )
                or _needs_work_lookup
            )
            _batch_mb_snapshot = mb_data
            _lookup_returned_metadata = False
            _needs_metadata_fetch = bool(
                _force_meta
                and mb_data
                and (
                    not _batch_has_metadata
                    or (not mb_data.get("artist_mbid") and not _stored_artist_mbid)
                )
            )

            _recording_miss_fresh = bool(
                not _stored_mbid
                and not mb_data
                and provider_lookup_is_fresh(
                    track.get("recording_mbid_checked_at"), 7
                )
            )
            if not _recording_miss_fresh and (
                not mb_data or _needs_work_lookup or _needs_metadata_fetch
            ):
                _track_mbid = _as_str(
                    track.get("recording_mbid")
                    or track.get("mbid")
                    or track.get("musicbrainz_trackid")
                    or _batch_mbid
                ).strip()
                mb_service = get_shared_mb_service()
                _album_anchor = _as_str(
                    album_context.get("album") if isinstance(album_context, dict) else ""
                ).strip()
                # The album stage already classified a remix collection
                # ("album+remix"); carry that into the recording search, plus a
                # per-track title marker for a remix queued outside one.
                _is_remix_release = bool(
                    _album_type_indicates_remix(track, album_context, album_result)
                    or _track_title_indicates_remix(title)
                )

                # ⭐ The performer to SEARCH with. A VA compilation's row can
                # still say "Various Artists" — searching that finds nothing and
                # would stamp a durable miss. The file's own ARTIST tag is the
                # performer the operator sees. Computed LAZILY (only when a
                # search is actually needed) so an already-resolved album never
                # opens its files.
                _lookup_artist = artist
                if not _lookup_artist or is_track_artist_placeholder(_lookup_artist):
                    _lookup_artist = _file_tag_artist(track)

                # ── Durable "search completed, no result" stamp ────────────
                # Fired ONLY when lookup_recording_metadata's search CONFIRMS a
                # miss (never on a transient error): the same moment the
                # in-memory negative cache is recorded. Persisting the outcome
                # means a later scan can skip a track whose MusicBrainz
                # recording search already returned nothing — the in-memory
                # cache is per-process, so the queue worker and web worker
                # re-searched it on every pass. No performer means no search,
                # so no miss is stamped (the miss would be uninformative).
                def _stamp_recording_mbid_miss() -> None:
                    from datetime import datetime, timezone

                    payload["recording_mbid_checked_at"] = datetime.now(timezone.utc)

                if _lookup_artist:
                    _resolution_attempted = True
                    _looked_up_mb_data = mb_service.lookup_recording_metadata(
                        title,
                        _lookup_artist,
                        album=_album_anchor or None,
                        is_live_release=_is_live_release,
                        is_remix_release=_is_remix_release,
                        edition_annotation=edition_annotation,
                        mbid=_track_mbid or None,
                        duration_seconds=_safe_duration(track.get("duration")),
                        on_miss=_stamp_recording_mbid_miss,
                    )
                    if _looked_up_mb_data:
                        _lookup_returned_metadata = True
                        mb_data = _looked_up_mb_data
                    elif not _batch_mb_snapshot:
                        mb_data = _looked_up_mb_data
                else:
                    # Nothing searchable (no performer): mark the check as
                    # completed so the album is not forced forever.
                    _resolution_attempted = True
                _from_batch = bool(mb_data) and mb_data is _batch_mb_snapshot
                try:
                    # A lookup that returned metadata COMPLETED. A concurrent
                    # MusicBrainz request tripping the shared breaker during
                    # the same window must not erase this row's completion
                    # stamp: a recording with no work relation would otherwise
                    # remain "missing work MBID" and force the album to rerun
                    # on every scan.
                    _resolution_outage = bool(
                        not _lookup_returned_metadata
                        and (
                            int(_mb_circuit_drops() or 0) > _drops_before_resolution
                            or float(_mb_remaining_seconds() or 0.0) > 0.0
                        )
                    )
                except Exception:
                    _resolution_outage = False

        if mb_data:
            _apply_metadata = _metadata_update_allowed()
            recording_mbid = mb_data.get("recording_mbid")
            confidence = mb_data.get("confidence")

            if recording_mbid:
                payload["recording_mbid"] = recording_mbid
                payload["mbid"] = recording_mbid
            if confidence is not None:
                payload["musicbrainz_confidence"] = confidence

            if mb_data.get("work_mbid"):
                # ``work_mbid`` is the in-memory key the shallow cover check
                # reads; ``musicbrainz_workid`` is the REAL tracks column. Only
                # the latter survives ``_execute_save`` (it filters by column
                # names), so without this line the work id the metadata scan
                # just paid for was silently DROPPED and the deep cover pass
                # could never use it — it re-resolved the recording and
                # re-searched the work on every scan instead.
                payload["work_mbid"] = mb_data["work_mbid"]
                if not _stored_work_mbid:
                    payload["musicbrainz_workid"] = mb_data["work_mbid"]

            # ── RELEASE-TRACK ID ─────────────────────────────────────────────
            # The album batch resolved THIS row's position on the release, so
            # its track id is known. It is a different entity from the recording
            # id and belonged in the DB all along; without it the review's
            # "Release Track ID: old → new" had no writer behind it.
            _release_track_mbid = _as_str(
                (mb_data or {}).get("release_track_mbid")
            ).strip()
            if _release_track_mbid:
                payload["musicbrainz_releasetrackid"] = _release_track_mbid

            # ⭐ The "remix of" relation is read from the MusicBrainz recording
            # and lands here. ``is_remix`` is the authoritative flag — a title
            # that merely says "remix" is a hint, but a recording whose MB
            # relation says "recording X is a remix of recording Y" IS a remix
            # regardless of its title. Persist it so the track page, the
            # duplicate-artist grouping and the "is this the original?"
            # decision all agree.
            if mb_data.get("is_remix"):
                payload["is_remix"] = True

            if (
                (mb_data.get("is_cover") or mb_data.get("is_cover_relation"))
                and _apply_metadata
                and not _field_ignored_for_track(track, "is_cover")
                and not _as_bool(track.get("cover_manual_override"))
                and not _as_bool(track.get("is_cover"))
            ):
                payload["is_cover"] = True
                payload["is_cover_reason"] = "musicbrainz_cover_relation"

            if recording_mbid:
                # ⭐ When the config says APPLY during the scan, MusicBrainz's
                # writers are authoritative — including the album release's own
                # (``_from_batch``), which used to be discarded entirely: this
                # block was gated on ``not _from_batch``, so a completed scan
                # never applied the release writers and every later release
                # match re-proposed the same writer change.
                # When applying is OFF, the recommendation panel/stash owns the
                # change and the local writer is left untouched.
                _raw_existing_writer = track.get("writer")
                _sanitized_existing_writer = (
                    _coerce_writer_list(_raw_existing_writer)
                    if _raw_existing_writer else []
                )
                _mb_writers = _coerce_writer_list((mb_data or {}).get("writer"))
                if (
                    not _mb_writers
                    and not _from_batch
                    and not _sanitized_existing_writer
                    and _apply_metadata
                ):
                    # Only a track with NOTHING to keep pays for the extra
                    # request — a resolved/curated row must not fetch composers
                    # on every scan.
                    try:
                        # ROLE-AWARE where the client can do it: the flat
                        # composer list cannot say which name is the lyricist,
                        # and lyricist is its own column AND its own tag.
                        _roles_lookup = getattr(
                            mb_service, "get_credit_roles_for_recording", None
                        )
                        if callable(_roles_lookup):
                            _roles = _roles_lookup(recording_mbid) or {}
                            _mb_writers = _coerce_writer_list(_roles.get("writer"))
                            if not mb_data.get("composer"):
                                mb_data = dict(mb_data or {})
                                mb_data["composer"] = ", ".join(
                                    _roles.get("composer") or []
                                )
                            if not mb_data.get("lyricist"):
                                mb_data = dict(mb_data or {})
                                mb_data["lyricist"] = ", ".join(
                                    _roles.get("lyricist") or []
                                )
                        else:
                            _mb_writers = _coerce_writer_list(
                                mb_service.get_composers_for_recording(recording_mbid) or []
                            )
                    except Exception as exc:
                        logger.debug(
                            "Composer fetch failed", track_id=track_id, error=str(exc)
                        )

                if _apply_metadata and _mb_writers:
                    payload["writer"] = json.dumps(_mb_writers, ensure_ascii=False)
                elif _raw_existing_writer:
                    # Keep (and format-sanitise) the local writer; never blank it.
                    _existing_writer_already_clean = False
                    try:
                        _parsed_existing = (
                            json.loads(_raw_existing_writer)
                            if isinstance(_raw_existing_writer, str)
                            else _raw_existing_writer
                        )
                        _existing_writer_already_clean = (
                            isinstance(_parsed_existing, list)
                            and _parsed_existing == _sanitized_existing_writer
                        )
                    except Exception:
                        _existing_writer_already_clean = False
                    if not _existing_writer_already_clean:
                        payload["writer"] = json.dumps(
                            _sanitized_existing_writer, ensure_ascii=False
                        )

                # ── COMPOSER / LYRICIST ──────────────────────────────────────
                # Both are real columns with their own tag frames, and the album
                # review has always offered them ("Lyricist: empty → Brian
                # Fair"). The scan never wrote either, so with metadata applying
                # ON every album kept an endless review item the scan was
                # supposed to have already applied. Filled from the same batch
                # entry / role-aware lookup as ``writer``; an existing local
                # value is never blanked.
                for _role_field in ("composer", "lyricist"):
                    if _field_ignored_for_track(track, _role_field):
                        continue
                    _proposed = _as_str((mb_data or {}).get(_role_field)).strip()
                    if _proposed and _apply_metadata:
                        payload[_role_field] = _proposed

            # ⚠️ DEFINED OUTSIDE THE TITLE BLOCK.
            #
            # These are read by the batch-artist trust decision below even when
            # the entry carries no ``title`` (a stored identity, or a batch entry
            # used only to carry the recording MBID). They were assigned inside
            # ``if mb_data.get("title"):`` and the later read then raised
            # UnboundLocalError for exactly those entries.
            _release_title = ""
            _local_title = _as_str(track.get("title") or "").strip()
            _title_match_confirmed = False
            _title_apply_confirmed = False
            _title_differs = False

            if mb_data.get("title"):
                payload["musicbrainz_title"] = mb_data["title"]
                # ── PROMOTE the release tracklist title to the track title ──
                #
                # ``musicbrainz_title`` alone is a REVIEW column: the scan
                # learns the release's own name for this position (e.g. "My
                # First and Last (Chinese version)" on an album whose local
                # file says the plain "My First and Last") but never writes it,
                # so the DB and the file tags keep the wrong local spelling
                # forever. The album-release identity supplied by the batch
                # (``_from_batch``) is the HIGHEST-confidence source the scan
                # has — it is the album's OWN release, matched by position and
                # duration, not a title search — so promoting its title is the
                # same trust the code already places in its recording MBID.
                #
                # Gate: push the title ONLY when the match is CONFIRMED — the
                # identity came from the position-qualified alias (the local
                # track NUMBER matched a release position) AND the length guard
                # VERIFIED both durations within 5s. A title-keyed fallback, or
                # a position match whose length was never verified (either side
                # missing), is "potentially wrong": the release title is then
                # left as a RECOMMENDATION (stashed to the dashboard's
                # "metadata requiring approval" panel) rather than auto-applied.
                _raw_release_title = _as_str(mb_data["title"]).strip()
                _local_title = _as_str(track.get("title") or "").strip()
                try:
                    _local_is_cover = bool(int(track.get("is_cover") or 0))
                except (TypeError, ValueError):
                    _local_is_cover = bool(track.get("is_cover"))
                _release_title = preserve_title_performance_markers(
                    _local_title,
                    _raw_release_title,
                    preserve_cover=_local_is_cover,
                )
                _title_match_confirmed = bool(
                    (mb_data or {}).get("_title_match_confirmed")
                )
                # ⭐ TYPOGRAPHY IS NOT A TITLE CHANGE.
                #
                # These three gates compared with bare ``casefold()``, which
                # folds CASE ONLY. MusicBrainz almost always writes U+2019 where
                # a file carries U+0027, so:
                #
                #     Through a Child's Eyes  →  Through a Child’s Eyes
                #
                # read as a different title and was deferred to the "metadata
                # requiring approval" panel on EVERY scan (and, when the match
                # was confirmed, auto-applied as a file rename). ``titles_match_
                # for_review`` folds case, curly quotes, dashes and whitespace
                # while KEEPING performance and cover markers — the same rule the
                # Compare button and the proposal builder already use, so all
                # three surfaces now agree.
                _title_differs = not titles_match_for_review(
                    _local_title,
                    _raw_release_title,
                    local_is_cover=_local_is_cover,
                )
                # ⭐ A CLOSE TITLE IS ITS OWN CONFIRMATION.
                #
                # Reported: the scan left the title change for manual approval
                # on two albums where the names were plainly the same song —
                # "Fate of Norns" -> "The Fate of Norns" and "Risen From the
                # Sea (2000)" -> "Risen From the Sea" — while the rest of the
                # album matched MusicBrainz. The identity was not position +
                # length confirmed (the release fetch was a 503 / the length
                # check could not run), so the gate above refused to apply it.
                # A difference that is only a leading article, a trailing year
                # annotation or a performance marker IS the same title written
                # two ways: a misaligned release would carry a DIFFERENT name in
                # this row's slot, not a near-identical one.
                _title_close = bool(
                    _title_differs
                    and _release_title
                    and titles_are_close_for_rename(_local_title, _release_title)
                )
                _title_apply_confirmed = bool(
                    _title_match_confirmed or _title_close
                )
                if (
                    _from_batch
                    and not frozen_track
                    and _release_title
                    and _local_title
                    and _title_differs
                    and not _field_ignored_for_track(track, "title")
                    and _metadata_update_allowed()
                    and _title_apply_confirmed
                ):
                    if _title_close and not _title_match_confirmed:
                        logger.info(
                            "[MB] close title applied without length confirmation",
                            track_id=track_id,
                            old_title=_local_title,
                            new_title=_release_title,
                        )
                    payload["title"] = _release_title
                    logger.info(
                        "[MB] release tracklist title promoted to title",
                        track_id=track_id,
                        old_title=_local_title,
                        new_title=_release_title,
                    )
                elif (
                    _from_batch
                    and not frozen_track
                    and _release_title
                    and _local_title
                    and _title_differs
                    and not _field_ignored_for_track(track, "title")
                    and _metadata_update_allowed()
                    and not _title_apply_confirmed
                ):
                    # Unconfirmed match: NEVER rewrite the title. Offer it for
                    # review so the dashboard's "metadata requiring approval"
                    # panel can save/discard it.
                    _title_recommendation = {
                        "current": _local_title,
                        "proposed": _release_title,
                        "release_mbid": _as_str(
                            mb_data.get("release_group_mbid")
                            or mb_data.get("release_mbid")
                            or ""
                        ),
                        "release_title": _as_str(
                            mb_data.get("release_title") or ""
                        ),
                    }
                    logger.info(
                        "[MB] release tracklist title deferred to approval",
                        track_id=track_id,
                        old_title=_local_title,
                        proposed_title=_release_title,
                        reason="match not confirmed (track#/length)",
                    )

            # ── Batch-artist trust decision (shared by the artist + MBID
            # writes below). ──────────────────────────────────────────────
            # A batch entry that came from the release-tracklist position
            # alias and whose release title does NOT match the local title is
            # an UNCONFIRMED identity (the same condition the title block
            # refuses to auto-apply above).  Its artist therefore belongs to
            # the wrong slot of a misaligned release and must not be written
            # over the track's real performer.  A non-batch (search-resolved)
            # identity is always trustworthy: the search was run with the
            # local title+artist, so its artist IS the match.
            _batch_artist_untrustworthy = bool(
                _from_batch
                and not _title_apply_confirmed
                and bool(_release_title)
                and bool(_local_title)
                and _title_differs
            )

            _artist_mbid = mb_data.get("artist_mbid")
            # The MBID belongs to the batch/recording's artist, so it is only
            # trustworthy when the identity is: NOT a batch position alias, or
            # a CONFIRMED one.  An unconfirmed alias pointing at the wrong slot
            # would stamp a wrong artist MBID onto a real performer.
            if _artist_mbid and not _batch_artist_untrustworthy:
                if not _as_str(track.get("musicbrainz_artistid") or track.get("musicbrainz_artist_id")):
                    payload["musicbrainz_artistid"] = _artist_mbid

            _mb_isrc = _as_str(mb_data.get("isrc") or "").strip()
            if _mb_isrc and not _as_str(track.get("isrc") or "").strip():
                payload["isrc"] = _mb_isrc

            _existing_album = _as_str(track.get("album") or "").strip()
            _mb_album = _as_str(mb_data.get("album") or "").strip()
            if _mb_album and not _existing_album:
                payload["album"] = _mb_album

            _existing_artist = _as_str(track.get("artist") or "").strip()
            _mb_artist = _as_str(mb_data.get("artist") or "").strip()
            if _mb_artist:
                from helpers.normalization_service import (
                    normalize_artist,
                    strip_featured_artist,
                )

                # ── Batch-artist trust gate ───────────────────────────────
                # The TITLE only gets corrected/offered when the identity is
                # CONFIRMED (track# + verified length) — see the title block
                # above.  The ARTIST must obey the SAME rule: a batch position
                # alias whose title doesn't match the local one is pointing at
                # the WRONG slot of a misaligned release (a VA compilation
                # without an album MBID is exactly this case), and trusting its
                # artist would overwrite the track's real performer — e.g.
                # "Where Is My Mind?" (Pixies) aliased to slot artist "Ned's
                # Atomic Dustbin" — then feed that wrong name into the
                # recording search, which returns nothing and saves no MBID. A
                # batch-sourced search match (``_from_batch`` False) is already
                # resolved with the local title+artist, so it is trustworthy.
                if _batch_artist_untrustworthy:
                    logger.info(
                        "[MB] batch artist ignored — identity not confirmed",
                        track_id=track_id,
                        old=_existing_artist,
                        release_artist=_mb_artist,
                        release_title=_release_title,
                    )
                elif is_track_artist_placeholder(_existing_artist) and normalize_artist(
                    _mb_artist
                ) != normalize_artist(_existing_artist):
                    payload["artist"] = _mb_artist
                    logger.info(
                        "Compilation placeholder artist replaced from MusicBrainz",
                        track_id=track_id,
                        old=_existing_artist,
                        new=_mb_artist,
                    )
                elif not _existing_artist:
                    payload["artist"] = _mb_artist
                elif _force_meta and _mb_artist != _existing_artist:
                    if normalize_artist(_mb_artist) != normalize_artist(_existing_artist):
                        payload["artist"] = _mb_artist
                        logger.info(
                            "Artist corrected from MusicBrainz",
                            track_id=track_id,
                            old=_existing_artist,
                            new=_mb_artist,
                        )

                # ⭐ The album stage only registers the ALBUM artist. A performer
                # who exists solely as a track credit (VA compilation, guest,
                # split release) had no `artists` row at all. Register the
                # PRIMARY track artist when it differs from the album artist.
                if not _batch_artist_untrustworthy:
                    _primary_track_artist = strip_featured_artist(_mb_artist).strip()
                    _album_artist_for_registry = _as_str(
                        (album_context or {}).get("album_artist")
                        or (album_context or {}).get("artist")
                        or track.get("album_artist")
                        or ""
                    ).strip()
                    if _primary_track_artist and (
                        not _album_artist_for_registry
                        or normalize_artist(_primary_track_artist)
                        != normalize_artist(_album_artist_for_registry)
                    ):
                        _ensure_track_artist_registered(
                            _primary_track_artist, _artist_mbid or None
                        )

            _mb_vocalists = mb_data.get("vocalists") or []
            if isinstance(_mb_vocalists, str):
                try:
                    _mb_vocalists = json.loads(_mb_vocalists)
                except Exception:
                    _mb_vocalists = [
                        part.strip() for part in _mb_vocalists.split(",")
                    ]
            # Only overwrite the stored list when MusicBrainz actually returned
            # the field. Writing the empty list is deliberate: it clears the old
            # artist-credit/band fallback ("Pantera" as a vocalist) once a track
            # is re-enriched, so a band cannot keep a false vocalist playlist.
            if not _batch_artist_untrustworthy and "vocalists" in mb_data:
                payload["vocalists"] = json.dumps(
                    [
                        str(name).strip()
                        for name in _mb_vocalists
                        if str(name).strip()
                    ],
                    ensure_ascii=False,
                )

            _existing_year = _as_str(track.get("year") or "").strip()
            _mb_year = _as_str(mb_data.get("year") or "").strip()
            if _mb_year:
                _should_update_year = False
                if not _existing_year or _force_meta:
                    _should_update_year = True
                else:
                    try:
                        if int(str(_mb_year)[:4]) < int(str(_existing_year)[:4]):
                            _should_update_year = True
                    except ValueError:
                        pass

                if _should_update_year:
                    payload["year"] = _mb_year

            # Release Name is ALBUM scope, not track scope. A recording search
            # can resolve a recording from an unrelated compilation ("Kong 2"
            # for a Hottest 100 row) and writing its release title here made the
            # album display that release. Only the album's OWN position-verified
            # release tracklist may supply this value.
            _release_title_trusted = bool(
                _from_batch and _title_match_confirmed
            )
            _mb_release_title = _as_str(mb_data.get("release_title") or "").strip()
            if _release_title_trusted and _mb_release_title and (
                _force_meta or not _as_str(track.get("release_title") or "").strip()
            ):
                payload["release_title"] = _mb_release_title

            _mb_rg_disamb = _as_str(
                mb_data.get("release_group_disambiguation") or ""
            ).strip()
            if _release_title_trusted and _mb_rg_disamb and (
                _force_meta
                or not _as_str(
                    track.get("release_group_disambiguation") or ""
                ).strip()
            ):
                payload["release_group_disambiguation"] = _mb_rg_disamb

            _mb_release_year = mb_data.get("release_year")
            if _release_title_trusted and _mb_release_year and (
                _force_meta or not _as_str(track.get("release_year") or "").strip()
            ):
                try:
                    payload["release_year"] = int(str(_mb_release_year)[:4])
                except (TypeError, ValueError):
                    logger.debug(
                        "Discarded unparsable release year",
                        track_id=track_id,
                        value=_mb_release_year,
                    )

    # A metadata lookup that completed (batch release snapshot or a confirmed
    # search) stamps fields it could not supply so the completeness gate retries
    # them after the cache window, not forever. A provider outage deliberately
    # leaves these unset for the next scan.
    if _resolution_attempted and not _resolution_outage:
        _checked_now = datetime.now(timezone.utc)
        _effective_artist = _as_str(
            payload.get("musicbrainz_artistid") or _stored_artist_mbid
        ).strip()
        _effective_work = _as_str(
            payload.get("musicbrainz_workid") or _stored_work_mbid
        ).strip()
        if not _effective_artist:
            payload["artist_mbid_checked_at"] = _checked_now
        if not _effective_work:
            payload["work_mbid_checked_at"] = _checked_now

    return {
        "mb_data": mb_data,
        "payload": payload,
        "artist": _as_str(payload.get("artist") or artist),
        "title": _as_str(
            payload.get("musicbrainz_title")
            or payload.get("title")
            or title
        ),
        "has_genres": _has_genres,
        "force_meta": _force_meta,
        "title_recommendation": _title_recommendation,
    }


def process_track(
    *,
    track: dict[str, Any],
    track_context: dict[str, Any],
    album_context: dict[str, Any],
    album_result: dict[str, Any],
    options: dict[str, Any],
    album_lb_listens: list[int] | None = None,
    artist_max_lf_listeners: int = 0,
    artist_lf_context: dict[str, Any] | None = None,
    album_tracks: list[dict[str, Any]] | None = None,
    mb_cached_singles: set | None = None,
    mb_cached_promos: set | None = None,
    mb_singles_cache_complete: bool = False,
    discogs_cached_singles: set | None = None,
    discogs_cached_promos: set | None = None,
    prefetched_popularity: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    raw_track_id = track.get("id")
    if not raw_track_id:
        return None

    track_id = _as_str(raw_track_id)
    track_title = _as_str(track.get("title"))
    track_artist = _as_str(track.get("artist"))

    _resolved_is_live = bool(
        track.get("is_live")
        or track.get("album_context_live")
        or album_context.get("is_live_album")
        or _album_type_indicates_live(track, album_context, album_result)
        or is_live_or_alternate_track_title(track_title)
    )

    from helpers.logging_config import log_scan_detail, log_unified
    try:
        from helpers import scan_log as _scan_log

        _scan_log.track_started(
            track_title or "Unknown Track",
            artist=track_artist,
            album=_as_str(track.get("album")),
            track_id=track_id,
        )
    except Exception:
        pass
    _track_started = time.monotonic()
    # Per-track progress chatter. One line per track per stage meant a 13-track
    # album produced ~26 of these before any result was visible; the section
    # report shows the album's outcome instead. Available at debug level.
    log_scan_detail(
        f"[TRACK] ▶ Processing: \"{str(track_title or '').strip()}\" "
        f"({str(track_artist or '').strip()})"
    )

    _lf_enabled_cfg = True
    try:
        from helpers.config_helpers import get_config
        _cfg = get_config() or {}
        _lf_enabled_cfg = bool(
            (((_cfg.get("api_integrations") or {}).get("lastfm") or {}).get(
                "enabled", True
            ))
        )
        _features = _cfg.get("features", {})
        deep_pop_agg = bool(_features.get("deep_popularity_aggregation", False))
        deep_genre_search = bool(_features.get("deep_genre_search", False))
    except Exception:
        deep_pop_agg = False
        deep_genre_search = False

    _provider_refresh_only = bool(options.get("provider_refresh_only"))
    metadata_only = bool(options.get("metadata_only")) or _provider_refresh_only
    popularity_only = bool(options.get("popularity_only"))
    frozen_track = bool(options.get("frozen_track"))
    refresh_popularity = bool(options.get("refresh_popularity_if_due"))
    singles_detection_only = bool(options.get("singles_detection_only"))
    singles_pass = bool(options.get("singles_only")) or bool(options.get("singles_with_missing_popularity"))
    # Advanced full-scan switches. The legacy ``skip_*`` keys remain hard
    # skips for older callers; the UI now sends positive ``force_*`` flags plus
    # ``stage_selection``. Under a forced scan an UNTICKED stage must still run
    # when its data is missing, so only the ticked stages are forced.
    _skip_popularity = bool(options.get("skip_popularity_scoring"))
    _skip_singles = bool(options.get("skip_singles_detection"))
    _skip_covers = bool(options.get("skip_cover_detection"))
    _skip_genres = bool(options.get("skip_genre_detection"))
    _force_popularity = _stage_is_forced(options, "force_popularity_scoring")
    _force_singles = _stage_is_forced(options, "force_singles_detection")
    _force_covers = _stage_is_forced(options, "force_cover_detection")
    _force_genres = _stage_is_forced(options, "force_genre_detection")
    # Fill-only is stronger than ordinary freshness: an unticked stage during a
    # forced scan reuses ANY stored result, not just one inside its TTL.
    _fill_only = bool(options.get("force")) and bool(options.get("stage_selection"))
    _fill_only_popularity = _fill_only and not bool(options.get("force_popularity_scoring"))
    _fill_only_singles = _fill_only and not bool(options.get("force_singles_detection"))
    _fill_only_covers = _fill_only and not bool(options.get("force_cover_detection"))

    _has_stored_popularity = (
        float(track.get("final_score") or track.get("popularity") or 0) > 0
        or int(track.get("lastfm_listeners") or 0) >= 25
        or int(track.get("listenbrainz_listens") or 0) >= 25
    )

    update_payload: dict[str, Any] = {}
    score_data: dict[str, Any] = {}
    lb_percentile: float = 0.0
    lastfm_listeners: int = 0
    listenbrainz_listens: int = 0
    _popularity_scored_freshly = False
    _isrc_found: str = ""
    _pop_summary: str = ""
    _single_summary: str = ""

    # ⭐ FINALISE is not "skip all scoring": if EITHER provider count is still
    # zero, the track is missing popularity evidence and this pass must look it
    # up. If both are present, the stored score is reused and the whole scoring
    # block is skipped as before.
    _finalise_sources_incomplete = bool(
        options.get("finalise_only")
        and not popularity_sources_are_complete(track)
    )

    if singles_detection_only or (
        singles_pass
        and _has_stored_popularity
        and not refresh_popularity
        and not _finalise_sources_incomplete
    ):
        score_data = {
            "combined_score": float(
                track.get("final_score") or track.get("popularity") or track.get("popularity_score") or 0
            ),
            "lastfm_score": float(track.get("lastfm_score") or 0),
            "listenbrainz_score": float(track.get("listenbrainz_score") or 0),
            "age_score": float(track.get("age_score") or 0),
        }
        lastfm_listeners = _as_int(track.get("lastfm_listeners") or 0)
        listenbrainz_listens = _as_int(track.get("listenbrainz_listens") or 0)
        lb_percentile = float(track.get("lb_percentile") or 0)
        # The PRE-remap blend. ``raw_score`` holds it (migration 016); rows
        # written before it only have ``final_score``, which the album-relative
        # remap has ALREADY rewritten — feeding that back into the remap IS
        # the erosion loop (each pass decays the top track's z until the 5★
        # bound is unreachable). Rebuild the TRUE blend from the stored
        # listeners (pure function, no network) and persist it; when even
        # that is impossible the raw stays UNKNOWN (0) and the remap SKIPS
        # the row.
        _stored_raw = float(track.get("raw_score") or 0)
        if _stored_raw > 0:
            update_payload["_raw_combined"] = _stored_raw
        else:
            _recon_raw = _reconstruct_raw_blend(
                track=track,
                title=track_title,
                artist=track_artist,
                album_context=album_context,
                album_tracks=album_tracks,
                album_lb_listens=album_lb_listens,
                prefetched_popularity=prefetched_popularity,
                artist_max_lf_listeners=artist_max_lf_listeners,
                artist_lf_context=artist_lf_context,
                is_live_track=_resolved_is_live,
                track_duration=_safe_duration(track.get("duration")),
            )
            if _recon_raw > 0:
                update_payload["raw_score"] = _recon_raw
                update_payload["_raw_combined"] = _recon_raw
            else:
                update_payload["_raw_combined"] = 0.0

        try:
            _lr_cfg = get_log_ratio_config()
            if _lr_cfg.get("enabled", True):
                _album_pairs_stored: list[tuple[int, int]] = []
                for _at in (album_tracks or []):
                    _lfv = int(_at.get("lastfm_listeners") or 0)
                    _lbv = int(_at.get("listenbrainz_listens") or 0)
                    if _lfv > 0 and _lbv > 0:
                        _album_pairs_stored.append((_lfv, _lbv))

                _audit_verdict, _audit_score = apply_log_ratio_audit_to_stored_score(
                    lastfm_listeners=lastfm_listeners,
                    listenbrainz_listens=listenbrainz_listens,
                    album_lf_lb_pairs=_album_pairs_stored or None,
                    lastfm_score=float(track.get("lastfm_score") or 0),
                    listenbrainz_score=float(track.get("listenbrainz_score") or 0),
                    age_score=float(track.get("age_score") or 0),
                    divergence_threshold=float(_lr_cfg.get("divergence_threshold", 0.85)),
                )
                if _audit_score is not None:
                    _audited_final = float(_audit_score.get("combined_score") or 0)
                    if _audited_final <= 0:
                        _audited_final = float(score_data.get("combined_score") or 0)
                    _audit_score["combined_score"] = round(_audited_final, 3)
                    score_data.update(_audit_score)
                    update_payload["final_score"] = _audited_final
                    update_payload["popularity"] = _audited_final
                    # Recomputed from the stored LF/LB components, so it IS the
                    # raw blend — persist it rather than leaving only the
                    # remapped copy behind.
                    update_payload["raw_score"] = float(_audited_final or 0)
                    update_payload["_raw_combined"] = float(_audited_final or 0)
        except Exception as _lr_exc:
            logger.debug("Log-MAD stored audit failed", track_id=track_id, error=str(_lr_exc))

        try:
            _il_cfg_stored = get_interlude_lb_outlier_config()
            if _il_cfg_stored.get("enabled", True):
                _stored_duration = _safe_duration(track.get("duration"))
                if _stored_duration is not None:
                    _pairs_for_interlude: list[tuple[int, int]] = []
                    _lb_counts_for_interlude: list[int] = []
                    for _at in (album_tracks or []):
                        _lfv = int(_at.get("lastfm_listeners") or 0)
                        _lbv = int(_at.get("listenbrainz_listens") or 0)
                        if _lbv > 0:
                            _lb_counts_for_interlude.append(_lbv)
                        if _lfv > 0 and _lbv > 0:
                            _pairs_for_interlude.append((_lfv, _lbv))

                    if is_interlude_lb_outlier(
                        duration_seconds=_stored_duration,
                        lastfm_listeners=lastfm_listeners,
                        listenbrainz_listens=listenbrainz_listens,
                        album_lf_lb_pairs=_pairs_for_interlude or None,
                        album_lb_listens=_lb_counts_for_interlude or None,
                        max_duration_s=float(_il_cfg_stored.get("max_duration_s", 180.0)),
                        ratio_factor=float(_il_cfg_stored.get("ratio_factor", 3.0)),
                        min_lb=int(_il_cfg_stored.get("min_lb", 500)),
                    ):
                        _lf_only = float(track.get("lastfm_score") or 0)
                        _reblended = _lf_only if _lf_only > 0 else float(score_data.get("combined_score") or 0)
                        score_data["listenbrainz_score"] = 0.0
                        score_data["combined_score"] = round(max(0.0, min(100.0, _reblended)), 3)
                        update_payload["final_score"] = float(score_data["combined_score"])
                        update_payload["popularity"] = float(score_data["combined_score"])
                        # Re-blended from the stored Last.fm component: raw.
                        update_payload["raw_score"] = float(score_data["combined_score"])
                        update_payload["_raw_combined"] = float(score_data["combined_score"])
        except Exception as _il_exc:
            logger.debug("Interlude LB stored-outlier check failed", track_id=track_id, error=str(_il_exc))

    _album_annotation = _album_edition_annotation(album_context, album_tracks)

    _mb_meta = None
    #: The recording lookup's release-group secondary type. A track on a live
    #: release can carry no "(Live)" title at all, so the title check alone is
    #: not enough to classify/penalise it.
    _mb_is_live = False
    _genre_lookup_artist = None
    _genre_lookup_title = None
    if _provider_refresh_only:
        _genre_lookup_artist = _as_str(track.get("artist"))
        _genre_lookup_title = _as_str(track.get("title"))
    if (
        not popularity_only
        and not singles_detection_only
        and not _provider_refresh_only
    ) or bool(options.get("force_metadata")) or bool(
        options.get("metadata_completion")
    ):
        try:
            _mb_meta = _resolve_track_mb_metadata(
                track_id=track_id,
                track=track,
                track_title=_as_str(track.get("title")),
                track_artist=_as_str(track.get("artist")),
                frozen_track=frozen_track,
                force_meta=bool(options.get("force")) or bool(options.get("force_metadata")),
                options=options,
                batch_artist=_as_str(track_context.get("artist") or track.get("artist")),
                batch_title=_as_str(track_context.get("title") or track.get("title")),
                album_context=album_context,
                album_result=album_result,
                edition_annotation=_album_annotation,
            )
        except Exception as exc:
            logger.debug("MB pre-resolution failed", track_id=track_id, error=str(exc))

        if _mb_meta:
            _genre_lookup_artist = _mb_meta.get("artist")
            _genre_lookup_title = _mb_meta.get("title")
            update_payload.update(_mb_meta.get("payload") or {})
            _mb_is_live = bool((_mb_meta.get("mb_data") or {}).get("is_live"))
            if _mb_is_live:
                _resolved_is_live = True

            # An UNCONFIRMED release-tracklist title (a batch identity that was
            # NOT position+length verified) must never be auto-applied — it is
            # stashed for review instead, surfacing on the dashboard's
            # "metadata requiring approval" panel. The stash is a per-track
            # merge (never clears an album); skipped when metadata updating is
            # recommend-only, where the album-level stash already handles it.
            _title_rec = _mb_meta.get("title_recommendation")
            if _title_rec:
                try:
                    from services.metadata.pending_update_service import (
                        stash_track_title_recommendation,
                    )

                    stash_track_title_recommendation(
                        track_id=track_id,
                        artist=_as_str(_mb_meta.get("artist") or track_artist),
                        album=_as_str(track.get("album") or album_context.get("album")),
                        current_title=_as_str(_title_rec.get("current")),
                        proposed_title=_as_str(_title_rec.get("proposed")),
                        release_mbid=_as_str(_title_rec.get("release_mbid")),
                        release_title=_as_str(_title_rec.get("release_title")),
                    )
                except Exception as exc:
                    logger.warning(
                        "Track title recommendation stash failed",
                        track_id=track_id,
                        error=str(exc),
                    )
            
        if album_context.get("audiodb_genres"):
            update_payload["audiodb_genres"] = album_context["audiodb_genres"]
        if album_context.get("wikidata_genres"):
            update_payload["wikidata_genres"] = album_context["wikidata_genres"]

    # -------------------------------------------------------------------------
    # 1. POPULARITY
    # -------------------------------------------------------------------------
    if (
        not metadata_only
        and not singles_detection_only
        and not _skip_popularity
        and not (singles_pass and _has_stored_popularity and not refresh_popularity)
    ):
        try:
            effective_track = _build_effective_track(track, update_payload)
            
            from helpers.normalization_service import is_track_artist_placeholder
            
            _cand_track_art = _as_str(
                update_payload.get("artist") 
                or effective_track.get("artist") 
                or track.get("artist")
            ).strip()
            
            _cand_album_art = _as_str(
                effective_track.get("album_artist") 
                or album_context.get("album_artist")
            ).strip()

            if _cand_track_art and not is_track_artist_placeholder(_cand_track_art):
                artist = _cand_track_art
            elif _cand_album_art and not is_track_artist_placeholder(_cand_album_art):
                artist = _cand_album_art
            else:
                artist = _cand_track_art or _cand_album_art

            raw_title = _as_str(effective_track.get("title") or track.get("title"))
            title = _as_str(track_context.get("lastfm_title") or raw_title)
            release_date = _as_str(effective_track.get("year") or effective_track.get("release_year"))
            recording_mbid = (
                effective_track.get("recording_mbid")
                or effective_track.get("mbid")
                or effective_track.get("musicbrainz_trackid")
            )
            isrc = _as_str(effective_track.get("isrc") or "").strip()

            is_live_release = bool(
                effective_track.get("is_live")
                or effective_track.get("album_context_live")
                or album_context.get("is_live_album")
                or _album_type_indicates_live(track, effective_track, album_context, album_result)
                or _mb_is_live
                # ⭐ The SAME predicate the result flag uses. The old
                # bracketed-only regex missed "About A Girl - Live" (dash
                # form), so the track was persisted/scored as studio while
                # `_resolved_is_live` said live. `is_live_or_alternate_track_title`
                # handles brackets AND a trailing "- Live" without matching a
                # bare "Live ..." title or "Alive".
                or is_live_or_alternate_track_title(str(raw_title or title or ""))
            )

            _album_is_remix = _album_type_indicates_remix(
                track, album_context, album_result
            )
            _alt_rendition = bool(
                _is_alternate_performance_title(
                    _as_str(effective_track.get("musicbrainz_title") or "")
                )
                # A remix ALBUM can list a remix under a plain recording title
                # ("Take a Look Around" on New Old Songs). The release type is
                # then the only identity evidence; without it Last.fm matched
                # the studio hit's ~1.3M listeners.
                or _album_is_remix
            )
            _version_sensitive_provider = _provider_version_sensitive()
            _provider_live = bool(is_live_release and _version_sensitive_provider)
            _provider_alt = bool(_alt_rendition and _version_sensitive_provider)

            if isrc.startswith("[") and isrc.endswith("]"):
                from helpers.normalization_service import normalize_isrc
                isrc = normalize_isrc(isrc)
                if isrc:
                    update_payload["isrc"] = isrc

            if not isrc:
                _mb_entry = _batch_mb_entry(
                    options, artist=artist, title=str(raw_title or title or ""),
                    track=effective_track,
                )
                _batch_isrc = _as_str((_mb_entry or {}).get("isrc") or "").strip()
                if _batch_isrc:
                    isrc = _batch_isrc
                    update_payload["isrc"] = _batch_isrc

            if isrc:
                _isrc_found = isrc

            def _as_utc(value: Any) -> datetime | None:
                if isinstance(value, datetime):
                    if value.tzinfo is None:
                        return value.replace(tzinfo=timezone.utc)
                    return value.astimezone(timezone.utc)
                return None

            now_ts = datetime.now(timezone.utc)
            _track_year = effective_track.get("year") or effective_track.get("release_year")
            _cache_ttl = get_cache_duration_hours(_track_year)

            last_lf_ts = _as_utc(effective_track.get("lastfm_last_updated"))
            has_fresh_lf = (
                last_lf_ts is not None
                and (now_ts - last_lf_ts).total_seconds() < _cache_ttl * 3600
            )
            has_fresh_lb = (
                _as_utc(effective_track.get("listenbrainz_last_updated")) is not None
                and (now_ts - _as_utc(effective_track.get("listenbrainz_last_updated"))).total_seconds() < _cache_ttl * 3600
            )

            _force = _force_popularity
            _has_credible_data = (
                int(effective_track.get("listenbrainz_listens") or 0) >= 25
                or (
                    _lf_enabled_cfg
                    and int(effective_track.get("lastfm_listeners") or 0) >= 25
                )
            )
            # A cached score built while one of the popularity sources was
            # zero can freeze that source forever: the other source may be
            # large enough to make the score "credible", so the cache is
            # reused and the zeroed source is never re-queried.  Treat any
            # zero source as stale unless the user has explicitly frozen the
            # track, matching the non-cached branch's behaviour of re-fetching
            # zeroed sources.  The rule lives next to the other freshness
            # rules in ``popularity_cache_policy`` so it can be tested alone.
            _sources_complete = popularity_sources_are_complete(effective_track)
            _cached = (
                not _force
                and (frozen_track or should_use_cached_score(effective_track))
                and bool(effective_track.get("final_score") and _has_credible_data)
                and (frozen_track or _sources_complete)
            )
            if _fill_only_popularity and not _cached:
                _stored_popularity = float(
                    effective_track.get("final_score")
                    or effective_track.get("popularity")
                    or effective_track.get("raw_score")
                    or 0
                )
                _cached = _stored_popularity > 0

            if _cached:
                lastfm_listeners = _as_int(effective_track.get("lastfm_listeners") or 0)
                lastfm_playcount = _as_int(effective_track.get("lastfm_playcount") or 0)
                listenbrainz_listens = _as_int(effective_track.get("listenbrainz_listens") or 0)
                listenbrainz_users = _as_int(effective_track.get("listenbrainz_users") or 0)
                _score_lb = listenbrainz_listens
                _stored_score = float(effective_track.get("final_score") or effective_track.get("popularity") or 0)
                score_data = {
                    "combined_score": _stored_score,
                    "lastfm_score": float(effective_track.get("lastfm_score") or 0),
                    "listenbrainz_score": float(effective_track.get("listenbrainz_score") or 0),
                    "age_score": float(effective_track.get("age_score") or 0),
                }
                update_payload["_cached"] = True
                # Prefer the PERSISTED pre-remap blend (migration 016).
                # ``_stored_score`` is ``final_score``, which the previous run's
                # album-relative remap already rewrote — using it as the raw
                # input is exactly the loop that eroded album_z into the 3★
                # band on repeated non-forced album scans of PREVIOUSLY-SCANNED
                # albums (clean albums take the fresh path and never hit this).
                # Rebuild the true blend from the stored listeners instead and
                # persist it; unknown (0) → the remap skips the row.
                _stored_raw = float(effective_track.get("raw_score") or 0)
                if _stored_raw > 0:
                    update_payload["_raw_combined"] = _stored_raw
                else:
                    _recon_raw = _reconstruct_raw_blend(
                        track=effective_track,
                        title=title,
                        artist=artist,
                        album_context=album_context,
                        album_tracks=album_tracks,
                        album_lb_listens=album_lb_listens,
                        prefetched_popularity=prefetched_popularity,
                        artist_max_lf_listeners=artist_max_lf_listeners,
                        artist_lf_context=artist_lf_context,
                        is_live_track=_resolved_is_live,
                        track_duration=_safe_duration(effective_track.get("duration")),
                    )
                    if _recon_raw > 0:
                        update_payload["raw_score"] = _recon_raw
                        update_payload["_raw_combined"] = _recon_raw
                    else:
                        update_payload["_raw_combined"] = 0.0
                try:
                    lb_percentile = calculate_listenbrainz_percentile(_score_lb, album_lb_listens) if album_lb_listens else 0.0
                except Exception:
                    lb_percentile = 0.0
            else:
                lastfm_listeners = _as_int(effective_track.get("lastfm_listeners") or 0)
                lastfm_playcount = _as_int(effective_track.get("lastfm_playcount") or 0)

                # ⭐ The per-ROW alias FIRST. A normalised title cannot
                # identify a ROW, so on an album carrying two same-titled
                # tracks (both "Oogie Boogie's Song" on Nightmare Revisited)
                # the title key handed BOTH rows whichever count that one slot
                # held — the reported "both rows scored LB 26.3k". The
                # album-tracklist pass publishes each row's own counts under
                # ``track_identity_key``; read that before the title fallback,
                # which stays for a row with no usable position.
                _prefetch_key = normalize_for_aggregation(raw_title or title or "")
                _prefetch_entry = None
                if _prefetch_key:
                    _prefetch_entry = (prefetched_popularity or {}).get(
                        track_identity_key(
                            _prefetch_key,
                            effective_track.get("disc_number"),
                            effective_track.get("track_number"),
                        )
                    ) or (prefetched_popularity or {}).get(_prefetch_key)

                # ⭐⭐ THE ROW'S PERFORMANCE TITLE, BEFORE ANY PROVIDER IS ASKED.
                # Every provider match is a title match, so the title handed to
                # Last.fm decides WHICH recording the row is measured as. A
                # remix album's plainly titled rows — "My Way" on Limp Bizkit's
                # "New Old Songs", which the release calls "My Way (DJ Premier
                # Way remix)" — resolved to the STUDIO hit: the row was scored
                # on ~1.2M scrobbles while ListenBrainz, release-scoped, reported
                # the remix's ~10k. Same row, two different recordings, a ~100x
                # spread between the two sources.
                #
                # Two reasons this is resolved HERE and from the RELEASE title
                # rather than from ``musicbrainz_title`` later:
                #  * the album's own release names the rendition the row is (the
                #    same identity ``_build_album_recording_batch`` applies to the
                #    MusicBrainz metadata), and
                #  * ``musicbrainz_title`` is a DB column written by the PREVIOUS
                #    scan, so on a first pass it was empty and the flag below
                #    flipped between scans — the reported "first grab and later
                #    scan are completely different".
                _local_perf_title = _as_str(raw_title or title or "")
                _perf_title = _local_perf_title
                _release_title_hint = _as_str(
                    (_prefetch_entry or {}).get("release_track_title") or ""
                ).strip()
                if _release_title_hint:
                    _perf_title = resolve_performance_title(
                        _local_perf_title, _release_title_hint
                    ) or _local_perf_title
                if _perf_title != _local_perf_title:
                    # The release says this row is a different PERFORMANCE than
                    # the file name claims, so the provider gates must judge the
                    # release title, not the retitled one.
                    _alt_rendition = True

                if _force and _prefetch_entry and not _prefetch_entry.get("_album_tracklist"):
                    # ⚠️ Dropping a stale cached COUNT is right; dropping the
                    # IDENTITY with it is not. ``_perf_title`` above was taken
                    # before this line on purpose.
                    _prefetch_entry = None

                # ``listenbrainz_listens`` is not loaded until the ListenBrainz
                # block below, so it was always 0 here — the "both sources
                # thin" test reduced to ``lastfm_listeners < 25``. Use the
                # STORED count it was meant to read.
                _stored_lb_for_lf = _as_int(effective_track.get("listenbrainz_listens") or 0)
                _stored_lf = lastfm_listeners
                _stored_lf_play = lastfm_playcount
                if _lf_enabled_cfg and (
                    _force
                    or not has_fresh_lf
                    or lastfm_listeners == 0
                    or (lastfm_listeners < 25 and _stored_lb_for_lf < 25)
                ):
                    if (
                        _prefetch_entry
                        and _prefetch_entry.get("lastfm_listeners")
                        and not is_live_release
                        # The prefetch key is the LOCAL title. Once the release/
                        # recording identity proves this row is an alternate
                        # rendition, that count belongs to the studio original,
                        # so ask the provider again with the performance title.
                        and not _alt_rendition
                    ):
                        lastfm_listeners = _as_int(_prefetch_entry.get("lastfm_listeners") or 0)
                        _prefetch_playcount_available = _prefetch_entry.get(
                            "_playcount_available"
                        )
                        if _prefetch_playcount_available is None:
                            _prefetch_playcount_available = (
                                "lastfm_playcount" in _prefetch_entry
                            )
                        if _prefetch_playcount_available:
                            lastfm_playcount = _as_int(_prefetch_entry.get("lastfm_playcount") or 0)
                            update_payload["lastfm_playcount_available"] = True
                        else:
                            # Missing is UNKNOWN, not a measured zero.
                            lastfm_playcount = None
                            update_payload["lastfm_playcount_available"] = False
                        update_payload["lastfm_listeners"] = lastfm_listeners
                        update_payload["lastfm_playcount"] = lastfm_playcount
                        update_payload["lastfm_last_updated"] = now_ts
                        update_payload["_from_prefetch"] = True
                        if not effective_track.get("lastfm_tags") and _prefetch_entry.get("lastfm_tags"):
                            update_payload["lastfm_tags"] = json.dumps(_prefetch_entry["lastfm_tags"], ensure_ascii=False)
                    else:
                        try:
                            from helpers.config_helpers import get_config
                            _lf_cfg = get_config().get("api_integrations", {}).get("lastfm", {})
                            _lf_api_key = _lf_cfg.get("api_key", "")
                            # ⚠️ THE ENABLED FLAG IS HONOURED HERE TOO. Every
                            # other Last.fm caller (album_stage, genre
                            # aggregation) already checked it; this block only
                            # looked for a KEY. So switching Last.fm off in
                            # Config still let the popularity scan keep calling
                            # it — which, now that access is metered, is the one
                            # place a "disable" must actually disable.
                            _lf_enabled = _lf_cfg.get("enabled", True)
                            if _lf_api_key and _lf_enabled:
                                lf = _shared_lastfm_client(_lf_api_key)
                                agg = get_aggregated_lastfm_popularity(
                                    artist,
                                    _perf_title,
                                    lastfm_client=lf,
                                    isrc=isrc or None,
                                    recording_mbid=recording_mbid or None,
                                    is_live_release=_provider_live,
                                    target_is_alt_rendition=_provider_alt,
                                )
                                if agg and (agg.get("listeners") or 0) > 0:
                                    lastfm_listeners = _as_int(agg.get("listeners") or 0)
                                    # A missing playcount is UNKNOWN, not a
                                    # measured zero: keep the stored value
                                    # rather than overwriting it with 0.
                                    if agg.get("playcount_available", True):
                                        lastfm_playcount = _as_int(
                                            agg.get("track_play") or agg.get("playcount") or 0
                                        )
                                        update_payload["lastfm_playcount_available"] = True
                                    else:
                                        lastfm_playcount = None
                                        update_payload["lastfm_playcount_available"] = False
                                    if agg.get("match_type") == "canonical_remaster_fallback":
                                        logger.debug(
                                            "[POPULARITY_MATCH]",
                                            track_id=track_id,
                                            artist=artist,
                                            library_title=str(raw_title or title or ""),
                                            canonical_title=str(agg.get("lookup_title") or ""),
                                            source="lastfm",
                                            lookup="canonical_remaster_fallback",
                                            matched_title=str(agg.get("matched_title") or ""),
                                        )
                                    if not update_payload.get("lastfm_tags"):
                                        _agg_tags: list[str] = []
                                        for _mt in (agg.get("matched_tracks") or []):
                                            _tags_field = _mt.get("tags") or _mt.get("toptags") or {}
                                            _tag_list = _tags_field.get("tag", []) if isinstance(_tags_field, dict) else []
                                            if isinstance(_tag_list, dict):
                                                _tag_list = [_tag_list]
                                            for _tg in _tag_list or []:
                                                if isinstance(_tg, dict) and _tg.get("name"):
                                                    _name = str(_tg["name"]).strip()
                                                    if _name and _name not in _agg_tags:
                                                        _agg_tags.append(_name)
                                            if len(_agg_tags) >= 15:
                                                break
                                        if _agg_tags:
                                            update_payload["lastfm_tags"] = json.dumps(_agg_tags, ensure_ascii=False)
                                elif is_live_release:
                                    lastfm_listeners = 0
                                    lastfm_playcount = 0
                                    update_payload["lastfm_playcount_available"] = False
                                else:
                                    # ⚠️ ``_perf_title``, not the local title: this
                                    # fallback ran whenever the aggregate came back
                                    # empty, and querying the RETITLED name here put
                                    # the studio recording straight back — the remix
                                    # row kept the original's count through the one
                                    # path meant to catch a miss.
                                    #
                                    # ``get_lastfm_track_info`` applies the same
                                    # EXACT → safe-remaster tiering as the
                                    # aggregator, so a remaster title can reach
                                    # "Orpheus" without ever collapsing a protected
                                    # Live/Acoustic/Edit version.
                                    if not hasattr(lf, "get_track_info"):
                                        # Preserve the pre-existing failure
                                        # contract: keep stored counts and do
                                        # NOT stamp a fresh zero.
                                        raise RuntimeError("Last.fm client unavailable")
                                    lf_result = get_lastfm_track_info(
                                        artist,
                                        _perf_title,
                                        track_mbid=recording_mbid or None,
                                        lastfm_client=lf,
                                        is_live_release=_provider_live,
                                        target_is_alt_rendition=_provider_alt,
                                    )
                                    lastfm_listeners = _as_int(lf_result.get("listeners") if isinstance(lf_result, dict) else 0)
                                    if isinstance(lf_result, dict) and (
                                        lf_result.get("track_play") is not None
                                        or lf_result.get("playcount") is not None
                                    ):
                                        lastfm_playcount = _as_int(
                                            lf_result.get("track_play") or lf_result.get("playcount") or 0
                                        )
                                        update_payload["lastfm_playcount_available"] = True
                                    else:
                                        lastfm_playcount = None
                                        update_payload["lastfm_playcount_available"] = False

                                    toptags = lf_result.get("toptags", {}) if isinstance(lf_result, dict) else {}
                                    tag_list = toptags.get("tag", []) if isinstance(toptags, dict) else []
                                    if tag_list:
                                        update_payload["lastfm_tags"] = json.dumps(
                                            [t.get("name", "") for t in tag_list if isinstance(t, dict) and t.get("name")],
                                            ensure_ascii=False
                                        )

                                update_payload["lastfm_listeners"] = lastfm_listeners
                                update_payload["lastfm_playcount"] = lastfm_playcount
                                update_payload["lastfm_last_updated"] = now_ts
                        except Exception as exc:
                            # Keep the STORED counts. Zeroing them scored the
                            # track as if it had no listeners, and the lower
                            # ``final_score`` was saved — a brief Last.fm
                            # outage dragged down every track scanned in it.
                            # Nothing is stamped, so the next pass retries.
                            logger.debug(
                                "Last.fm fetch failed — keeping stored count",
                                track_id=track_id, error=str(exc),
                            )
                            lastfm_listeners = _stored_lf
                            lastfm_playcount = _stored_lf_play

                _is_feat_variant = _is_featured(artist, raw_title, title)
                if _lf_enabled_cfg and deep_pop_agg and _is_feat_variant and (bool(update_payload.get("_from_prefetch")) or lastfm_listeners == 0):
                    try:
                        from helpers.config_helpers import get_config as _get_cfg2
                        _lf_key2 = (_get_cfg2().get("api_integrations", {}).get("lastfm", {}) or {}).get("api_key", "") or ""
                        if _lf_key2:
                            _lf2 = _shared_lastfm_client(_lf_key2)
                            _search_agg = get_search_aggregated_lastfm_popularity(
                                artist, _perf_title, lastfm_client=_lf2,
                                is_live_release=_provider_live,
                                target_is_alt_rendition=_provider_alt,
                            ) or {}
                            _search_listeners = _as_int(_search_agg.get("listeners") or 0)
                            if _search_listeners > lastfm_listeners:
                                lastfm_listeners = _search_listeners
                                if _search_agg.get("playcount_available", True):
                                    lastfm_playcount = _as_int(_search_agg.get("track_play") or 0)
                                    update_payload["lastfm_playcount_available"] = True
                                else:
                                    update_payload["lastfm_playcount_available"] = False
                                update_payload["lastfm_listeners"] = lastfm_listeners
                                update_payload["lastfm_playcount"] = lastfm_playcount
                                update_payload["lastfm_last_updated"] = now_ts
                    except Exception as exc:
                        logger.debug("Last.fm search aggregation failed", track_id=track_id, error=str(exc))

                # --- ListenBrainz ---
                listenbrainz_listens = _as_int(effective_track.get("listenbrainz_listens") or 0)
                listenbrainz_users = _as_int(effective_track.get("listenbrainz_users") or 0)
                _lb_source = "stored_fresh"
                _lb_fallback_tried = False

                if _force or not has_fresh_lb or listenbrainz_listens == 0:
                    _lb_source = "none"

                    if (
                        _prefetch_entry
                        and _prefetch_entry.get("listenbrainz_listens")
                        and not _force
                    ):
                        _lb_source = "prefetch"
                        listenbrainz_listens = _as_int(_prefetch_entry.get("listenbrainz_listens") or 0)
                        listenbrainz_users = _as_int(_prefetch_entry.get("listenbrainz_users") or 0)
                        _album_rec_mbid = _prefetch_entry.get("recording_mbid")
                        if _album_rec_mbid and _album_rec_mbid != recording_mbid:
                            recording_mbid = _album_rec_mbid
                            update_payload["recording_mbid"] = _album_rec_mbid
                            update_payload["mbid"] = _album_rec_mbid
                    else:
                        # ⭐ A prefetch entry can carry the recording ID without
                        # a count (an album-tracklist identity, or a cached zero).
                        # Reuse the ID, but still ask LB — otherwise a zero is
                        # reported as "stored" forever and never refreshed.
                        if _prefetch_entry and not recording_mbid:
                            _pre_id = str(
                                _prefetch_entry.get("recording_mbid") or ""
                            ).strip()
                            if _pre_id:
                                recording_mbid = _pre_id
                                update_payload["recording_mbid"] = _pre_id
                                update_payload["mbid"] = _pre_id
                                _lb_source = "album_tracklist"
                        if not recording_mbid and (raw_title or title) and artist:
                            try:
                                if isrc:
                                    from services.popularity.popularity_sources import resolve_isrc_recording
                                    _isrc_rec = resolve_isrc_recording(
                                        isrc, title=raw_title or title, artist=artist,
                                        is_live_release=_provider_live,
                                    )
                                    if _isrc_rec and _isrc_rec.get("recording_mbid"):
                                        recording_mbid = _isrc_rec["recording_mbid"]
                                        _lb_source = "isrc_resolved"

                                if not recording_mbid:
                                    _mb_entry = _batch_mb_entry(
                                        options, artist=artist, title=str(raw_title or title or ""),
                                        track=effective_track,
                                    )
                                    if _mb_entry and _mb_entry.get("recording_mbid"):
                                        recording_mbid = _mb_entry["recording_mbid"]
                                    elif provider_lookup_is_fresh(
                                        track.get("recording_mbid_checked_at"), 7
                                    ):
                                        # Confirmed miss already stamped — do not
                                        # repeat the per-track search.
                                        pass
                                    else:
                                        # Durable "searched, found nothing" stamp for
                                        # the ListenBrainz popularity path (see the
                                        # metadata resolution path in
                                        # _resolve_track_mb_metadata for the reasoning).
                                        def _stamp_lb_mbid_miss() -> None:
                                            from datetime import datetime, timezone

                                            update_payload["recording_mbid_checked_at"] = datetime.now(timezone.utc)

                                        # ⭐ Strip the remaster qualifier for the MBID
                                        # lookup: a remaster is the SAME performance as
                                        # the original, and the canonical recording is
                                        # the one that carries the playcount and is the
                                        # single-release target. "Higher (remastered
                                        # 2024)" must resolve to the original "Higher"
                                        # Recording MBID, not the fresh, near-empty
                                        # remaster Recording MBID.
                                        from helpers.normalization_service import (
                                            strip_remaster_qualifier,
                                        )

                                        _lookup_title = strip_remaster_qualifier(
                                            str(raw_title or title or ""),
                                        )
                                        recording_mbid, _conf = get_shared_mb_service().get_suggested_mbid(
                                            _lookup_title,
                                            artist,
                                            is_live_release=_provider_live,
                                            edition_annotation=_album_annotation,
                                            duration_seconds=_safe_duration(
                                                effective_track.get("duration")
                                            ),
                                            on_miss=_stamp_lb_mbid_miss,
                                        )

                                if recording_mbid:
                                    if _lb_source == "none":
                                        _lb_source = "mbid_resolved"
                                    update_payload["recording_mbid"] = recording_mbid
                                    update_payload["mbid"] = recording_mbid
                            except Exception:
                                recording_mbid = None

                        # ⚠️ Fetched whenever this branch runs — i.e. the stored
                        # count is STALE, forced, or zero. It used to require
                        # ``listenbrainz_listens == 0``, so a track that ever
                        # had a count was NEVER re-fetched, yet the timestamp
                        # below still marked it fresh for another full cache
                        # period.
                        if recording_mbid:
                            _lb_source = "single_lookup"
                            try:
                                lb = ListenBrainzClient()
                                lb_result = lb.get_recording_popularity(recording_mbid)
                                if isinstance(lb_result, dict) and lb_result:
                                    listenbrainz_listens = _as_int(lb_result.get("total_listen_count") or 0)
                                    listenbrainz_users = _as_int(lb_result.get("total_user_count") or 0)
                                else:
                                    _lb_source = "error"
                                # An empty answer keeps the stored counts.

                                # ⚠️ A recording MBID can be a compilation-only
                                # recording with no LB audience, while the
                                # canonical recording of the same performance has
                                # plenty. A wrong/compilation-only recording MBID
                                # can also return a tiny count far below the
                                # album's other tracks (Seek & Destroy: 2 listens).
                                # When the MBID-scoped count is zero or an album
                                # outlier, resolve by title/artist and use it only
                                # if it finds a larger real count.
                                if _lb_zero_fallback_enabled() and _lb_needs_title_fallback(
                                    listenbrainz_listens=listenbrainz_listens,
                                    album_lb_listens=album_lb_listens,
                                ):
                                    _lb_fallback_tried = True
                                    _lb_fallback = get_aggregated_listenbrainz_popularity(
                                        str(raw_title or title or ""),
                                        artist,
                                        primary_mbid=None,
                                        # Force the title/artist search: an ISRC
                                        # can resolve to the same compilation-only
                                        # recording that just returned zero.
                                        isrc=None,
                                        is_live_release=_provider_live,
                                        target_is_alt_rendition=_provider_alt,
                                    ) or {}
                                    _fallback_listens = _as_int(
                                        _lb_fallback.get("total_listen_count") or 0
                                    )
                                    if _fallback_listens > listenbrainz_listens:
                                        listenbrainz_listens = _fallback_listens
                                        listenbrainz_users = _as_int(
                                            _lb_fallback.get("total_user_count") or 0
                                        )
                                        _fallback_mbid = _fallback_recording_mbid(
                                            _lb_fallback, recording_mbid
                                        )
                                        if _fallback_mbid and _fallback_mbid != recording_mbid:
                                            recording_mbid = _fallback_mbid
                                            update_payload["recording_mbid"] = _fallback_mbid
                                            update_payload["mbid"] = _fallback_mbid
                                        _lb_source = "title_fallback"
                                        logger.debug(
                                            "[POPULARITY_MATCH] LB low-mbid fallback",
                                            track_id=track_id,
                                            recording_mbid=recording_mbid,
                                            fallback_mbids=_lb_fallback.get("mbids"),
                                            listens=listenbrainz_listens,
                                            match_type=_lb_fallback.get("match_type"),
                                        )
                            except Exception as exc:
                                # Keep the stored counts and do NOT stamp, so
                                # the next pass retries. Zeroing them saved a
                                # 0 with a fresh timestamp.
                                logger.debug(
                                    "ListenBrainz fetch failed — keeping stored count",
                                    track_id=track_id, error=str(exc),
                                )
                                _lb_source = "error"

                    # ⭐ A VA/compilation track with NO MusicBrainz match has no
                    # recording MBID, so the block above never asks ListenBrainz
                    # at all. The artist and title are still known; a title+
                    # artist search is exactly the fallback that finds the
                    # canonical recording for these rows.
                    if (
                        not _lb_fallback_tried
                        and _lb_source != "error"
                        and _lb_zero_fallback_enabled()
                        and _lb_needs_title_fallback(
                            listenbrainz_listens=listenbrainz_listens,
                            album_lb_listens=album_lb_listens,
                        )
                    ):
                        _lb_fallback_tried = True
                        try:
                            _lb_fallback = get_aggregated_listenbrainz_popularity(
                                str(raw_title or title or ""),
                                artist,
                                primary_mbid=None,
                                isrc=None,
                                is_live_release=_provider_live,
                                target_is_alt_rendition=_provider_alt,
                            ) or {}
                            _fallback_listens = _as_int(
                                _lb_fallback.get("total_listen_count") or 0
                            )
                            if _fallback_listens > listenbrainz_listens:
                                listenbrainz_listens = _fallback_listens
                                listenbrainz_users = _as_int(
                                    _lb_fallback.get("total_user_count") or 0
                                )
                                _fallback_mbid = _fallback_recording_mbid(
                                    _lb_fallback, recording_mbid
                                )
                                if _fallback_mbid and _fallback_mbid != recording_mbid:
                                    recording_mbid = _fallback_mbid
                                    update_payload["recording_mbid"] = _fallback_mbid
                                    update_payload["mbid"] = _fallback_mbid
                                _lb_source = "title_fallback_no_mbid"
                                logger.debug(
                                    "[POPULARITY_MATCH] LB no-mbid title fallback",
                                    track_id=track_id,
                                    artist=artist,
                                    title=str(raw_title or title or ""),
                                    fallback_mbids=_lb_fallback.get("mbids"),
                                    listens=listenbrainz_listens,
                                )
                        except Exception as exc:
                            logger.debug(
                                "ListenBrainz no-mbid fallback failed",
                                track_id=track_id,
                                error=str(exc),
                            )

                    if _lb_source != "error":
                        update_payload["listenbrainz_listens"] = listenbrainz_listens
                        update_payload["listenbrainz_users"] = listenbrainz_users
                        update_payload["listenbrainz_last_updated"] = now_ts

                is_live_flag = bool(
                    is_live_release
                    or _has_safe_live_recording_tag(update_payload)
                )
                _resolved_is_live = bool(_resolved_is_live or is_live_flag)
                is_instrumental_flag = is_instrumental_track(raw_title or title)
                is_featured_flag = _is_featured(artist, raw_title or title)
                has_mb_meta = bool(recording_mbid)
                prior_single = bool(effective_track.get("is_single"))

                try:
                    from helpers.scan_log import log_evidence

                    log_evidence(
                        "listenbrainz.identity",
                        f"ListenBrainz identity: {title}",
                        track_id=track_id,
                        artist=artist,
                        recording_mbid=recording_mbid or None,
                        lastfm_listeners=lastfm_listeners,
                        listenbrainz_listens=listenbrainz_listens,
                        listenbrainz_source=_lb_source,
                        has_fresh_lb=bool(has_fresh_lb),
                    )
                except Exception:
                    pass

                score_data, lb_percentile = _score_track_popularity(
                    track_id=track_id,
                    artist=artist,
                    title=title,
                    lastfm_listeners=lastfm_listeners,
                    listenbrainz_listens=listenbrainz_listens,
                    artist_max_lf_listeners=artist_max_lf_listeners,
                    album_lb_listens=album_lb_listens,
                    album_context=album_context,
                    album_tracks=album_tracks,
                    prefetched_popularity=prefetched_popularity,
                    release_date=release_date,
                    is_single=bool(prior_single or effective_track.get("is_single")),
                    has_mb_meta=has_mb_meta,
                    is_featured_track=is_featured_flag,
                    is_live_track=is_live_flag,
                    is_instrumental_track=is_instrumental_flag,
                    lastfm_playcount_available=_as_bool(
                        update_payload.get(
                            "lastfm_playcount_available",
                            track.get("lastfm_playcount_available", True),
                        )
                    ),
                    artist_lf_context=artist_lf_context,
                    track_duration=_safe_duration(effective_track.get("duration")),
                )
                _popularity_scored_freshly = True

            update_payload.update(score_data)
            combined = score_data.get("combined_score", 0.0)
            update_payload["final_score"] = combined
            update_payload["popularity"] = combined
            _stored_inputs: list[str] = []
            try:
                _lb_component = float(
                    score_data.get("listenbrainz_score")
                    or update_payload.get("listenbrainz_score")
                    or track.get("listenbrainz_score")
                    or 0
                )
            except (TypeError, ValueError):
                _lb_component = 0.0
            if _lb_component > 0 or listenbrainz_listens > 0:
                _stored_inputs.append("lb")
            try:
                _lf_component = float(
                    score_data.get("lastfm_score")
                    or update_payload.get("lastfm_score")
                    or track.get("lastfm_score")
                    or 0
                )
            except (TypeError, ValueError):
                _lf_component = 0.0
            if _lf_component > 0:
                _stored_inputs.append("lastfm")
            try:
                _age_component = float(
                    score_data.get("age_score")
                    or update_payload.get("age_score")
                    or track.get("age_score")
                    or 0
                )
            except (TypeError, ValueError):
                _age_component = 0.0
            if _age_component > 0:
                _stored_inputs.append("age")
            update_payload["stored_score_inputs"] = _stored_inputs
            if not update_payload.get("_cached"):
                # Persist the PRE-remap blend — this is the whole point of
                # ``raw_score``. Without it the only copy of the raw blend
                # lived in memory, so the next run rebuilt it from
                # ``final_score`` (already remapped) and remapped again,
                # eroding album_z on every pass.
                _fresh_raw = float(score_data.get("combined_score") or 0)
                update_payload["_raw_combined"] = _fresh_raw
                update_payload["raw_score"] = _fresh_raw
        except Exception as e:
            logger.warning("Scoring failed", track_id=track_id, error=str(e), exc_info=True)

        try:
            _final_score = float(update_payload.get("final_score") or 0)
            _pop_summary = (
                f"Score: {_final_score:.1f} "
                f"(LF: {_fmt_count(lastfm_listeners)}, LB: {_fmt_count(listenbrainz_listens)})"
            )
        except Exception:
            _pop_summary = ""

    # -------------------------------------------------------------------------
    # 2. SINGLES DETECTION
    # -------------------------------------------------------------------------
    # A verdict is fresh for its TTL whatever it concluded. This used to ALSO
    # demand positive evidence (``is_single`` or a matched source), so the
    # commonest outcome — "not a single" — was never cacheable and every pass
    # re-ran Discogs + MusicBrainz for those tracks. The decision lives in
    # ``popularity_cache_policy.singles_detection_is_fresh`` next to the other
    # freshness rules, where it can be tested directly.
    _sd_fresh = False
    _has_single_data = bool(
        track.get("single_detection_last_updated")
        or track.get("single_manual_override")
        or track.get("is_single")
        or str(track.get("single_status") or "").strip().lower() not in ("", "none")
    )
    if _fill_only_singles and _has_single_data:
        _sd_fresh = True
    elif not _force_singles:
        try:
            from services.popularity.popularity_cache_policy import singles_detection_is_fresh

            _sd_fresh = singles_detection_is_fresh(track)
        except Exception:
            _sd_fresh = False

    if _sd_fresh:
        update_payload["is_single"] = bool(track.get("is_single", False))
        update_payload["single_confidence"] = str(track.get("single_confidence") or "low")
        update_payload["single_status"] = str(track.get("single_status") or "none")
        update_payload["single_sources"] = track.get("single_sources") or "[]"
        _single_summary = f"Single: {str(update_payload['single_confidence']).upper()} (cached)"

    if not metadata_only and not popularity_only and not _sd_fresh and not _skip_singles:
        try:
            from datetime import datetime as _dt, timezone as _tz
            sd_now = _dt.now(_tz.utc)

            effective_track = _build_effective_track(track, update_payload)
            sd_title = _as_str(effective_track.get("title") or "")
            
            from helpers.normalization_service import is_track_artist_placeholder
            _t_art = _as_str(effective_track.get("artist") or track.get("artist")).strip()
            _a_art = _as_str(effective_track.get("album_artist") or album_context.get("album_artist")).strip()
            if _t_art and not is_track_artist_placeholder(_t_art):
                sd_artist = _t_art
            elif _a_art and not is_track_artist_placeholder(_a_art):
                sd_artist = _a_art
            else:
                sd_artist = _t_art or _a_art

            sd_album = _as_str(album_context.get("album") or track.get("album") or "")
            sd_album_type = _as_str(album_result.get("detected_album_type") or options.get("album_type") or "")
            sd_popularity = float(
                effective_track.get("final_score")
                or effective_track.get("popularity")
                or effective_track.get("combined_score")
                or effective_track.get("popularity_score")
                or 0
            )
            album_track_count = len(album_context.get("tracks") or []) or 1

            _sd_album_lf, _sd_album_lb, _ = _album_listener_distributions(
                album_context=album_context,
                album_tracks=album_tracks,
                prefetched_popularity=prefetched_popularity,
            )
            if not _sd_album_lb and album_lb_listens:
                _sd_album_lb = list(album_lb_listens)

            try:
                if singles_pass and lastfm_listeners and _sd_album_lf:
                    _sd_album_lf = list(_sd_album_lf) + [float(lastfm_listeners)]
                if singles_pass and listenbrainz_listens and _sd_album_lb:
                    _sd_album_lb = list(_sd_album_lb) + [float(listenbrainz_listens)]
            except Exception:
                pass

            sd_discogs_token = ""
            try:
                import os as _os
                from helpers.config_helpers import get_config as _get_cfg
                sd_discogs_token = _os.environ.get("DISCOGS_TOKEN", "")
                if not sd_discogs_token:
                    sd_discogs_token = (_get_cfg().get("api_integrations", {}).get("discogs", {}) or {}).get("token", "") or ""
                if sd_discogs_token.lower() in ("your_discogs_token", "your_token", "placeholder"):
                    sd_discogs_token = ""
            except Exception:
                sd_discogs_token = ""

            sd_discogs_token = _single_detection_discogs_token(
                album_context, sd_discogs_token
            )

            sd_lastfm_client = None
            try:
                from helpers.config_helpers import get_config as _get_cfg
                _lf_block = (_get_cfg().get("api_integrations", {}).get("lastfm", {}) or {})
                _lf_key = _lf_block.get("api_key", "") or ""
                # Same rule as the popularity block above: a KEY alone is not
                # consent. Single detection must stop calling Last.fm when it is
                # switched off in Config.
                if _lf_key and _lf_block.get("enabled", True):
                    sd_lastfm_client = _shared_lastfm_client(_lf_key)
            except Exception:
                sd_lastfm_client = None

            _sd_eligible = True
            if sd_popularity > 0:
                try:
                    _sd_album_artist = _as_str(
                        effective_track.get("album_artist")
                        or album_context.get("album_artist")
                        or ""
                    ).strip().casefold()
                    _is_comp_album = bool(
                        album_context.get("is_va_compilation")
                        or _sd_album_artist in {
                            "various artists", "various", "va", "v/a",
                            "compilation", "soundtrack", "soundtracks",
                        }
                        or "various artists" in str(sd_album or "").casefold()
                    )
                    if not _is_comp_album:
                        _album_scores = [
                            float(t.get("popularity") or t.get("final_score") or 0)
                            for t in (album_context.get("tracks") or [])
                            if float(t.get("popularity") or t.get("final_score") or 0) > 0
                        ]
                        if len(_album_scores) >= 4:
                            _below = sum(1 for s in _album_scores if s <= sd_popularity)
                            if (_below / len(_album_scores)) < 0.5:
                                _sd_eligible = False
                except Exception:
                    _sd_eligible = True

            _sd_manual_override = False
            try:
                _sd_manual_override = bool(track.get("single_manual_override"))
            except Exception:
                _sd_manual_override = False

            if _sd_eligible and not _sd_manual_override:
                _sd_start = time.monotonic()
                from helpers.logging_config import log_scan_detail as _log_sd_detail
                _log_sd_detail(
                    f"[TRACK] ▶ Singles detection: \"{str(sd_title or '').strip()}\" "
                    f"({str(sd_artist or '').strip()}) — Discogs/MusicBrainz/Last.fm…"
                )

                sd_result = detect_single_for_track(
                    title=sd_title,
                    artist=sd_artist,
                    album_track_count=album_track_count,
                    popularity=sd_popularity,
                    album_type=sd_album_type or None,
                    album=sd_album,
                    album_release_date=(
                        effective_track.get("releasedate")
                        or effective_track.get("release_year")
                    ) or None,
                    is_va_compilation=bool(album_context.get("is_va_compilation")),
                    isrc=effective_track.get("isrc") or None,
                    recording_mbid=(
                        effective_track.get("recording_mbid")
                        or effective_track.get("mbid")
                        or effective_track.get("musicbrainz_trackid")
                    ) or None,
                    duration=(float(effective_track["duration"]) if effective_track.get("duration") else None),
                    use_advanced_detection=True,
                    persist_result=False,
                    mb_cached_singles=mb_cached_singles,
                    mb_cached_promos=mb_cached_promos,
                    mb_singles_cache_complete=mb_singles_cache_complete,
                    discogs_cached_singles=discogs_cached_singles,
                    discogs_cached_promos=discogs_cached_promos,
                    artist_mbid=(
                        effective_track.get("musicbrainz_artistid")
                        or effective_track.get("musicbrainz_artist_id")
                        or effective_track.get("lastfm_artist_mbid")
                    ),
                    listenbrainz_listens=int(listenbrainz_listens or 0),
                    lastfm_listeners=int(lastfm_listeners or 0),
                    album_lf_listeners=_sd_album_lf,
                    album_lb_listens=_sd_album_lb,
                    album_popularity_override=options.get("album_popularity_override"),
                    discogs_token=sd_discogs_token or None,
                    lastfm_client=sd_lastfm_client,
                    mb_client=get_shared_mb_client(),
                    artist_stats_override=(options.get("artist_stats_override") if isinstance(options, dict) else None),
                    artist_listen_override=(options.get("artist_listen_override") if isinstance(options, dict) else None),
                )

                _sd_elapsed = time.monotonic() - _sd_start
                try:
                    _sd_conf_log = str(sd_result.get("confidence") or "low").upper() if sd_result else "SKIPPED"
                    _sd_srcs_log = ",".join(
                        str(s.get("source") or "").replace("_", " ")
                        for s in (sd_result or {}).get("sources") or []
                        if isinstance(s, dict) and bool(s.get("matched"))
                    ) or "none"
                    _log_sd_detail(
                        f"[TRACK] ✓ Singles detection done: \"{str(sd_title or '').strip()}\" "
                        f"→ {_sd_conf_log} ({_sd_srcs_log}) in {_sd_elapsed:.1f}s"
                    )
                except Exception:
                    pass
            else:
                sd_result = None

            if sd_result:
                _sd_recording_mbid = str(
                    sd_result.get("recording_mbid") or ""
                ).strip()
                _sd_new_mbid = False
                if _sd_recording_mbid and not (
                    update_payload.get("recording_mbid")
                    or effective_track.get("recording_mbid")
                    or effective_track.get("mbid")
                    or effective_track.get("musicbrainz_trackid")
                ):
                    update_payload["recording_mbid"] = _sd_recording_mbid
                    update_payload["mbid"] = _sd_recording_mbid
                    _sd_new_mbid = True

                # The popularity stage may have run before single detection
                # resolved the MBID. Use the ID it just found so a full/popularity
                # pass does not leave the track with an MBID but no LB counts.
                if (
                    _sd_new_mbid
                    and not singles_detection_only
                    and not metadata_only
                    and int(update_payload.get("listenbrainz_listens") or 0) == 0
                ):
                    try:
                        _sd_lb = ListenBrainzClient().get_recording_popularity(
                            _sd_recording_mbid
                        )
                        if isinstance(_sd_lb, dict) and _sd_lb:
                            update_payload["listenbrainz_listens"] = _as_int(
                                _sd_lb.get("total_listen_count") or 0
                            )
                            update_payload["listenbrainz_users"] = _as_int(
                                _sd_lb.get("total_user_count") or 0
                            )
                            update_payload["listenbrainz_last_updated"] = now_ts
                    except Exception as exc:
                        logger.debug(
                            "ListenBrainz backfill after single MBID failed",
                            track_id=track_id,
                            recording_mbid=_sd_recording_mbid,
                            error=str(exc),
                        )

                update_payload["is_single"] = bool(sd_result.get("is_single", False))
                update_payload["single_confidence"] = sd_result.get("confidence", "low")
                update_payload["single_confidence_score"] = sd_result.get("confidence_score", 0.0)
                update_payload["single_status"] = sd_result.get("single_status", "none")
                update_payload["single_sources"] = json.dumps(
                    sd_result.get("sources", []),
                    ensure_ascii=False,
                )
                update_payload["single_detection_last_updated"] = sd_now
                _sd_conf_str = str(
                    update_payload.get("single_confidence", "low") or "low"
                ).upper()
                _sd_chips = _single_chips(update_payload.get("single_sources"))
                _single_summary = f"Single: {_sd_conf_str} {_sd_chips}".strip()
            else:
                if _sd_manual_override:
                    _single_summary = "Single: SKIPPED (manual override)"
                else:
                    update_payload["is_single"] = False
                    update_payload["single_confidence"] = "low"
                    update_payload["single_confidence_score"] = 0.0
                    update_payload["single_status"] = "none"
                    update_payload["single_sources"] = json.dumps([], ensure_ascii=False)
                    update_payload["single_detection_last_updated"] = sd_now
                    _single_summary = (
                        "Single: LOW (no source-backed single evidence)"
                        if _sd_eligible
                        else "Single: LOW (below top-50% album popularity)"
                    )
        except Exception as e:
            logger.debug("Single detection failed", track_id=track_id, error=str(e))
            _single_summary = f"Single: ERROR ({e})"

    # -------------------------------------------------------------------------
    # 3. METADATA - MusicBrainz / Discogs / ListenBrainz
    # -------------------------------------------------------------------------
    if not popularity_only and not singles_detection_only:
        _meta_start = time.monotonic()
        try:
            title = _genre_lookup_title
            artist = _genre_lookup_artist
            mb_data = (_mb_meta or {}).get("mb_data")
            _force_meta = bool((_mb_meta or {}).get("force_meta"))
            _is_va_compilation = bool(
                (album_context or {}).get("is_va_compilation")
            )
            try:
                from services.popularity.popularity_cache_policy import (
                    musicbrainz_genre_window_days,
                    discogs_genre_window_days,
                    provider_lookup_is_fresh,
                )

                _genre_now = datetime.now(timezone.utc)
                _mb_genre_days = musicbrainz_genre_window_days()
                _discogs_genre_days = discogs_genre_window_days()
                _mb_genre_fresh = provider_lookup_is_fresh(
                    track.get("musicbrainz_last_updated"),
                    _mb_genre_days,
                )
                _discogs_genre_fresh = provider_lookup_is_fresh(
                    track.get("discogs_last_updated"),
                    _discogs_genre_days,
                )
            except Exception:
                _genre_now = datetime.now(timezone.utc)
                _mb_genre_days = 0
                _discogs_genre_days = 0
                _mb_genre_fresh = False
                _discogs_genre_fresh = False

            def _has_source_genres(column: str) -> bool:
                raw = _build_effective_track(track, update_payload).get(column)
                if not raw:
                    return False
                if isinstance(raw, str):
                    stripped = raw.strip()
                    if not stripped or stripped.lower() in ("[]", "{}", "null", "none"):
                        return False
                    # A list containing ONLY affiliation markers ("Cover",
                    # "Remaster") is not source genre evidence. Treating it as
                    # "already fetched" skipped the provider call and left the
                    # track with no musical genre at all.
                    parsed = _parse_genre_input(raw)
                    if parsed:
                        return any(
                            name and not is_track_affiliation_tag(name)
                            for name in parsed
                        )
                    return True
                elif isinstance(raw, (list, tuple, set)):
                    if not raw:
                        return False
                    return any(
                        str(name).strip()
                        and not is_track_affiliation_tag(str(name))
                        for name in raw
                    )
                elif isinstance(raw, dict):
                    return bool(raw)
                return False

            # Rows from before the provider timestamp columns already hold
            # genres. With a positive provider window treat those as fresh and
            # stamp them now instead of forcing a boot-time tracks rewrite or a
            # full provider sweep. A window of 0 keeps its explicit "always
            # query" meaning.
            if (
                _mb_genre_days > 0
                and not track.get("musicbrainz_last_updated")
                and _has_source_genres("musicbrainz_genres")
            ):
                _mb_genre_fresh = True
                update_payload["musicbrainz_last_updated"] = _genre_now
            if (
                _discogs_genre_days > 0
                and not track.get("discogs_last_updated")
                and _has_source_genres("discogs_genres")
            ):
                _discogs_genre_fresh = True
                update_payload["discogs_last_updated"] = _genre_now

            # MusicBrainz Genres
            if title and artist and (_force_genres or not _mb_genre_fresh):
                _mb_drops_before = _mb_circuit_drops()
                try:
                    mb_raw = get_shared_mb_client()
                    _rg_mbid = str(track.get("musicbrainz_releasegroupid") or "").strip()
                    _rec_mbid = str(
                        (mb_data or {}).get("recording_mbid")
                        or track.get("recording_mbid")
                        or track.get("mbid")
                        or ""
                    ).strip()
                    _mb_genre_asked = bool(_rg_mbid or _rec_mbid)

                    def _release_group_genres() -> list[Any]:
                        if not _rg_mbid:
                            return []
                        cached = _bounded_cache_get(_MB_RG_GENRE_CACHE, _rg_mbid)
                        if cached is _MISSING:
                            rg = mb_raw.get_release_group(_rg_mbid, inc="genres+tags") or {}
                            cached = (rg.get("genres") or [], rg.get("tags") or [])
                            _bounded_cache_put(_MB_RG_GENRE_CACHE, _rg_mbid, cached)
                        return list(cached[0] or cached[1] or [])

                    def _recording_genres() -> list[Any]:
                        if not _rec_mbid:
                            return []
                        # ⭐ REUSE THE RECORDING METADATA ALREADY RESOLVED FOR
                        # THIS TRACK. ``mb_data`` (the album batch entry or
                        # ``lookup_recording_metadata``) already carries the
                        # recording's genres; the previous code paid another
                        # recording fetch per track for the same MBID.
                        if isinstance(mb_data, dict) and "genres" in mb_data:
                            return list(mb_data.get("genres") or [])
                        cached = _bounded_cache_get(_MB_RECORDING_GENRE_CACHE, _rec_mbid)
                        if cached is _MISSING:
                            rec = mb_raw.get_recording(_rec_mbid, inc="genres+tags") or {}
                            cached = (rec.get("genres") or [], rec.get("tags") or [])
                            _bounded_cache_put(_MB_RECORDING_GENRE_CACHE, _rec_mbid, cached)
                        return list(cached[0] or cached[1] or [])

                    # ⭐ On a VA COMPILATION the release group is the album, not
                    # the recording: using it painted every track with the same
                    # album genres — the reported "genres matched to other
                    # tracks on these compilations". Only the RECORDING's own
                    # genres count there; a track with none stays empty.
                    # Single-artist albums keep the release-group-first order.
                    mb_genres = _select_mb_genres(
                        is_va_compilation=_is_va_compilation,
                        recording_genres=_recording_genres,
                        release_group_genres=_release_group_genres,
                    )

                    if mb_genres:
                        _mb_names = _genre_entries_by_vote(mb_genres)
                        update_payload["musicbrainz_genres"] = json.dumps(_mb_names, ensure_ascii=False)
                    if (
                        _mb_genre_asked
                        and _mb_circuit_drops() == _mb_drops_before
                    ):
                        update_payload["musicbrainz_last_updated"] = _genre_now
                except Exception as e:
                    logger.debug("MusicBrainz genre fetch failed", track_id=track_id, error=str(e))

            # Discogs Genres
            # ⭐ SKIP THE ALBUM-LEVEL LOOKUP ON A VA COMPILATION. The release is
            # the compilation, so its genres are album-wide; the cache key also
            # includes the TRACK artist, so a large VA album issued one Discogs
            # search per track and stalled behind the shared 1 req/s limiter.
            if (
                title
                and artist
                and _discogs_release_genres_allowed(album_context)
                and (_force_genres or not _discogs_genre_fresh)
            ):
                try:
                    from api_clients.discogs_http import DiscogsHttpClient
                    from helpers.config_helpers import get_config as _get_disc_cfg
                    _discogs_cfg = (_get_disc_cfg().get("api_integrations", {}) or {}).get("discogs", {}) or {}
                    _discogs_token = str(_discogs_cfg.get("token") or "").strip()
                    if _discogs_token and _discogs_token.lower() not in ("your_discogs_token", "placeholder"):
                        # Discogs genres/styles belong to the RELEASE, so the
                        # search is for the album (one per album, cached) and
                        # only falls back to the track title when the album is
                        # unknown.
                        _disc_album = _as_str(
                            album_context.get("album") or track.get("album") or ""
                        ).strip()
                        _disc_subject = _disc_album or _as_str(title)
                        _disc_key = (_as_str(artist).casefold(), _disc_subject.casefold())
                        _disc_cache = _bounded_cache_get(_DISCOGS_GENRE_CACHE, _disc_key)
                        _disc_genres: list[str] = []
                        _disc_styles: list[dict[str, Any]] = []
                        if _disc_cache is _MISSING:
                            discogs = DiscogsHttpClient(token=_discogs_token)
                            results = discogs.search_database(
                                {"q": f"{artist} {_disc_subject}", "type": "release", "per_page": 1}
                            ) or []
                            if results:
                                _genres = results[0].get("genre", []) or []
                                _styles = results[0].get("style", []) or []
                                _disc_genres = list(dict.fromkeys(
                                    str(g).strip() for g in _genres if str(g).strip()
                                ))
                                _parent_genres = list(_disc_genres)
                                _disc_styles = list(dict.fromkeys(
                                    (
                                        json.dumps(
                                            {"name": str(style).strip(), "genres": _parent_genres},
                                            ensure_ascii=False,
                                            sort_keys=True,
                                        )
                                    )
                                    for style in _styles if str(style).strip()
                                ))
                                _disc_styles = [
                                    {
                                        "name": str(style).strip(),
                                        "genres": _parent_genres,
                                    }
                                    for style in _styles if str(style).strip()
                                ]
                            _disc_cache = {
                                "genres": _disc_genres,
                                "styles": _disc_styles,
                            }
                            _bounded_cache_put(_DISCOGS_GENRE_CACHE, _disc_key, _disc_cache)
                        elif isinstance(_disc_cache, dict):
                            _disc_genres = list(_disc_cache.get("genres") or [])
                            _disc_styles = list(_disc_cache.get("styles") or [])
                        elif isinstance(_disc_cache, list):
                            # Legacy in-process cache shape: genres + styles merged.
                            _disc_genres = list(_disc_cache)
                            _disc_styles = []
                        if _disc_genres:
                            update_payload["discogs_genres"] = json.dumps(
                                _disc_genres, ensure_ascii=False
                            )
                        if _disc_styles:
                            update_payload["discogs_styles"] = json.dumps(
                                _disc_styles, ensure_ascii=False
                            )
                        update_payload["discogs_last_updated"] = _genre_now
                except Exception as e:
                    logger.debug("Discogs genre fetch failed", track_id=track_id, error=str(e))

            # ListenBrainz Genres
            if title and artist and (not _has_source_genres("listenbrainz_genres") or _force_genres):
                try:
                    _lb_mbid = (mb_data or {}).get("recording_mbid") or track.get("recording_mbid")
                    if _lb_mbid:
                        # ⭐ THE RUNNER ALREADY BATCHED THIS ALBUM'S TAGS.
                        #
                        # ``scan_stage_runner`` performs ONE
                        # ``get_recording_tags_batch`` per album and used to store
                        # the result in ``options["lb_recording_tags_batch"]``
                        # that nothing read — then this block issued a separate
                        # one-MBID request per track for the same data. Use the
                        # batch first and seed the cache so later passes reuse it.
                        lb_tags = (options.get("lb_recording_tags_batch") or {}).get(
                            str(_lb_mbid), _MISSING
                        )
                        if lb_tags is not _MISSING:
                            _bounded_cache_put(
                                _LB_RECORDING_TAGS_CACHE, str(_lb_mbid), lb_tags
                            )
                        else:
                            lb_tags = _bounded_cache_get(
                                _LB_RECORDING_TAGS_CACHE, str(_lb_mbid)
                            )
                        if lb_tags is _MISSING:
                            lb_tags = get_recording_tags(_lb_mbid) or []
                            _bounded_cache_put(_LB_RECORDING_TAGS_CACHE, str(_lb_mbid), lb_tags)
                        names = _genre_entries_by_vote(lb_tags)
                        if names:
                            update_payload["listenbrainz_genres"] = json.dumps(names, ensure_ascii=False)
                except Exception as e:
                    logger.debug("ListenBrainz genre fetch failed", track_id=track_id, error=str(e))

        except Exception as e:
            logger.debug("Metadata fetch failed", track_id=track_id, error=str(e))

    # -------------------------------------------------------------------------
    # 4. COVER DETECTION
    # -------------------------------------------------------------------------
    _has_cover_data = bool(
        track.get("cover_last_checked")
        or track.get("is_cover")
        or track.get("cover_manual_override")
        or _as_str(track.get("is_cover_reason"))
        or _as_str(track.get("original_cover_artist"))
    )
    # ⚠️ A SETTLED VERDICT IS NOT RE-DERIVED ON EVERY SCAN.
    #
    # Reported as the missing half of the singles fix: ``singles_detection_is_fresh``
    # stops a completed "not a single" from being re-detected, but cover
    # detection had no equivalent. So every non-forced scan re-ran
    # ``detect_cover_song`` for EVERY track — and for a track carrying a
    # ``work_mbid`` that path constructs a fresh ``CoverDetector`` and fans out
    # work-rels, recording-rels and Last.fm listener lookups (up to ~50 requests)
    # per track, discarding the detector's per-instance caches each time.
    #
    # ``cover_last_checked`` records only a successfully completed assessment —
    # the deep pass stamps it on NEGATIVE results too (``_persist_checked``),
    # but deliberately leaves it unset when the pass was incomplete. A quick
    # positive verdict carries no completion stamp and is still confirmed by
    # the deep pass.
    _cover_settled = False
    if not _force_covers:
        try:
            # Imported locally, exactly as the singles freshness check is.
            from services.popularity.popularity_cache_policy import (
                cover_verdict_is_complete,
            )

            _cover_completion_track = track
            _snapshots = options.get("_db_snapshots")
            if isinstance(_snapshots, dict):
                _snapshot = _snapshots.get(track_id) or _snapshots.get(str(track_id))
                if isinstance(_snapshot, dict) and _snapshot.get("title"):
                    _cover_completion_track = {
                        **track,
                        "title": _snapshot.get("title"),
                    }
            _cover_settled = cover_verdict_is_complete(_cover_completion_track)
        except Exception:
            # A broken policy import must not stop cover detection from running.
            _cover_settled = False
        # ⚠️ THE BLOCK HAS TWO JOBS, and only one of them is detection.
        #
        # It also STRIPS cover wording from the title
        # (``title_had_cover_wording``), and that is not a detection at all —
        # skipping it leaves "(Artist Cover)" on a track the deep pass cannot
        # re-title. So a track whose title still carries that wording always
        # runs the block, whatever the freshness gate says.
        if track.get("title_had_cover_wording"):
            _cover_settled = False
    if (
        not popularity_only
        and not singles_detection_only
        and not _skip_covers
        and not _cover_settled
        and not (_fill_only_covers and _has_cover_data)
    ):
        try:
            effective_track = _build_effective_track(track, update_payload)
            title = _as_str(effective_track.get("title") or track.get("title") or "")
            if title:
                from helpers.normalization_service import is_track_artist_placeholder
                _t_art = _as_str(effective_track.get("artist") or track.get("artist")).strip()
                _a_art = _as_str(effective_track.get("album_artist") or album_context.get("album_artist")).strip()
                if _t_art and not is_track_artist_placeholder(_t_art):
                    cover_artist = _t_art
                elif _a_art and not is_track_artist_placeholder(_a_art):
                    cover_artist = _a_art
                else:
                    cover_artist = _t_art or _a_art
                    
                raw_track = track_context.get("track", {}) if isinstance(track_context, dict) else {}
                _stored_orig = _as_str(
                    raw_track.get("original_cover_artist")
                    or track.get("original_cover_artist")
                    or ""
                ).strip()
                cover_data = {
                    # ``id`` is REQUIRED context, never a placeholder: the old
                    # quick check fell back to id "1" and wrote to that row.
                    "id": track_id,
                    "artist": _t_art,
                    "album_artist": _a_art,
                    "album": _as_str(album_context.get("album") or track.get("album") or ""),
                    "is_cover": raw_track.get("is_cover") or track.get("is_cover"),
                    "original_cover_artist": _stored_orig,
                    "cover_manual_override": raw_track.get("cover_manual_override") or track.get("cover_manual_override") or False,
                    # ⭐ THIS PASS'S RESOLVED VALUES ARE PART OF THE CONTEXT.
                    #
                    # ``effective_track`` is the row as loaded; the album batch
                    # may have resolved the writer, ISRC, recording and work id
                    # moments ago but not yet persisted them. Without these
                    # fallbacks the quick check re-fetched what the batch already
                    # knew (and its work-first step could not run at all).
                    "writer": effective_track.get("writer") or (mb_data or {}).get("writer"),
                    "isrc": effective_track.get("isrc") or (mb_data or {}).get("isrc"),
                    "recording_mbid": (
                        effective_track.get("recording_mbid")
                        or effective_track.get("mbid")
                        or effective_track.get("musicbrainz_trackid")
                        or (mb_data or {}).get("recording_mbid")
                    ),
                    # The STORED work id (real column) as well as this pass's
                    # in-memory one, so the quick check can use MusicBrainz work
                    # relations on every scan, not only when metadata resolved
                    # the work during this pass.
                    "work_mbid": (
                        effective_track.get("work_mbid")
                        or effective_track.get("musicbrainz_workid")
                        or (mb_data or {}).get("work_mbid")
                    ),
                }
                _album_recording_details = options.get("album_recording_details") or {}
                _cover_recording_id = str(
                    cover_data.get("recording_mbid") or ""
                ).strip()
                _cover_recording_detail = (
                    _album_recording_details.get(_cover_recording_id)
                    if _cover_recording_id and isinstance(_album_recording_details, dict)
                    else None
                )
                if isinstance(_cover_recording_detail, dict):
                    cover_data["_mb_recording_detail"] = _cover_recording_detail
                force_cover = _force_covers

                _cover_wording_removed = bool(track.get("title_had_cover_wording"))
                _cover_manual_override = bool(cover_data.get("cover_manual_override"))
                # ⚠️ A cover the deep pass already CONFIRMED (flag + original
                # artist) keeps its "(X Cover)" title. Forcing a re-check here
                # bypassed the confirmed shortcut, the quick check (which cannot
                # confirm it from a title that ``prepare`` already stripped)
                # answered "no match", the stripped title was saved, and the
                # deep pass then skipped the track as settled — so the suffix
                # was lost on EVERY scan. Only an UNCONFIRMED track's wording is
                # re-assessed.
                _stored_confirmed = bool(cover_data["is_cover"]) and bool(_stored_orig)
                if _cover_wording_removed and not _cover_manual_override and not _stored_confirmed:
                    force_cover = True

                is_cover, reason = detect_cover_song(
                    title, cover_artist,
                    track_data=cover_data,
                    force=force_cover,
                )
                if is_cover:
                    update_payload["is_cover"] = True
                    # A cached verdict keeps the reason its detection recorded
                    # ("originally by …"); overwriting it with
                    # "already_confirmed" on every scan lost that provenance.
                    if reason not in ("already_confirmed", "manual_override"):
                        update_payload["is_cover_reason"] = reason
                    # The quick check's work lookup names the original artist.
                    # Stored only when none is known, so a user/deep-pass value
                    # is never replaced. The TITLE is left to the deep pass,
                    # which owns the "(X Cover)" suffix.
                    _quick_orig = _as_str(cover_data.get("_detected_original_artist") or "").strip()
                    if _quick_orig and not _stored_orig and not _cover_manual_override:
                        update_payload["original_cover_artist"] = _quick_orig
                    # Start from the track's REAL MusicBrainz genres — fetched
                    # this pass OR already stored. Reading only the payload
                    # started from [] whenever the fetch was skipped (genres
                    # already stored), so a detected cover had its genres
                    # REPLACED by just ["Cover"].
                    _mbg = (
                        update_payload.get("musicbrainz_genres")
                        or track.get("musicbrainz_genres")
                        or []
                    )
                    if isinstance(_mbg, str):
                        try:
                            _mbg = json.loads(_mbg)
                        except Exception:
                            _mbg = []
                    if not isinstance(_mbg, list):
                        _mbg = []
                    _cover_list = ["Cover"] + [
                        str(g) for g in _mbg if str(g).strip() and str(g) != "Cover"
                    ]
                    update_payload["musicbrainz_genres"] = json.dumps(_cover_list, ensure_ascii=False)
                elif _cover_wording_removed and not _cover_manual_override:
                    # ── STRIP THE WORDING ONLY — NEVER THE VERDICT ────────────
                    #
                    # ⚠️ This branch used to set ``is_cover = False`` and delete
                    # the "Cover" genre here. That was destructive and wrong.
                    #
                    # ``detect_cover_song`` is a SHALLOW, fast check. Its only
                    # real evidence path needs ``track_data["work_mbid"]``, which
                    # is not populated this early in a scan, so mid-scan it
                    # almost always falls through to ``(False, "no_match")``.
                    # The DEEP verification — MusicBrainz work relations and
                    # ISRC (``CoverDetectorImpl.detect_covers_for_album``) — does
                    # not run until the end of the album scan.
                    #
                    # So a ``no_match`` here means "not yet proven", not
                    # "disproven". Treating it as disproven cleared the flag on
                    # genuine covers whose titles carried "(X Cover)" (Kenny
                    # Rogers' "Ruby, Don't Take Your Love to Town", "Mahna,
                    # Mahna", "Multiply the Heartaches"), and it also removed the
                    # evidence the deep pass searches for:
                    # ``CoverDetectorImpl._is_already_confirmed_cover`` requires
                    # BOTH a truthy ``is_cover`` AND a "cover" genre, so clearing
                    # both here defeated the very check meant to confirm them.
                    #
                    # We keep ONLY the part that was ever the point: removing
                    # "(Original Artist Cover)" from the title. The verdict and
                    # the genre are left untouched for the deep detector to
                    # decide.

                    # ── Claim the CLEANED title ──────────────────────────────
                    # ``prepare_track_context`` already stripped the "(X Cover)"
                    # wording IN PLACE on the loaded row, but ``title`` is in
                    # ``_STALE_PROTECTED_COLUMNS``: ``_strip_album_type_columns``
                    # DROPS it unless ``update_payload`` claims it. That guard
                    # exists so a stale loaded title cannot clobber the album
                    # stage's rename of a GENUINE cover — but no rename applies
                    # on this path, so the cleaned title is authoritative.
                    #
                    # ⚠️ The comparison must NOT be against ``track.get("title")``:
                    # the loaded dict was already mutated to the cleaned value, so
                    # comparing against it can never differ and the claim never
                    # fires — the DB then keeps "TrackName (Artist Cover)" while
                    # the title never normalises.
                    _clean_title = _as_str(title).strip()
                    if _clean_title:
                        update_payload["title"] = _clean_title

                    logger.debug(
                        "[TRACK] cover wording stripped from title; verdict left "
                        "for deep detection",
                        track_id=track_id,
                        title=_clean_title,
                        detector_verdict=reason,
                    )
                # ── STAMP COMPLETION ON A SETTLED NEGATIVE ──────────────────
                #
                # ``cover_verdict_is_complete`` can only skip the quick check if
                # something RECORDS that the check completed. The deep pass
                # stamps negatives via ``_persist_checked``, but the quick path
                # never did — so on a library whose deep pass has not covered a
                # track, nothing was ever cacheable.
                #
                # ⚠️ NOT when the cover WORDING was stripped: that branch says the
                # title needs the deep pass to decide, so marking it settled
                # would freeze an unverified title. And not on a positive
                # verdict — a quick positive carries no completion stamp.
                if (
                    not is_cover
                    # ⚠️ ONLY A CONCLUSIVE NEGATIVE IS CACHEABLE. The shallow
                    # quick detector returns ``no_match`` for almost every
                    # track (no work/ISRC evidence is loaded this early). Stamping
                    # that as ``cover_last_checked`` made ``detect_covers_for_album``
                    # skip the whole album as “settled” — especially devastating on
                    # Various Artists compilations, which are full of covers. The
                    # deep pass (work relations / ISRC / writer evidence) owns
                    # negative stamps via ``_persist_checked``.
                    and reason == "work_original"
                    and not _cover_wording_removed
                    and not _cover_manual_override
                    and not track.get("cover_last_checked")
                ):
                    from datetime import datetime as _dt, timezone as _tz

                    update_payload["cover_last_checked"] = _dt.now(_tz.utc)
        except Exception as e:
            logger.debug("Cover detection failed", track_id=track_id, error=str(e))

    # -------------------------------------------------------------------------
    # 5. GENRE AGGREGATION
    # -------------------------------------------------------------------------
    # An unticked Genre stage under a forced scan still fills a track with no
    # stored MUSICAL genre, but must not recompute one that already exists. A
    # marker-only list ("Cover") is not usable genre data.
    _stored_genres = _parse_genre_input(track.get("genres"))
    _has_stored_musical_genres = any(
        genre and not is_track_affiliation_tag(str(genre))
        for genre in _stored_genres
    )
    if (
        not popularity_only
        and not singles_detection_only
        and not _skip_genres
        and str(track.get("genre_source") or "").strip().casefold() != "user_manual"
        and (
            _force_genres
            or not _has_stored_musical_genres
            or str(track.get("genre_source") or "").strip().casefold()
            not in ("popularr_generated", "user_manual")
        )
    ):
        try:
            effective_track = _build_effective_track(track, update_payload)
            source_map = {}
            # ⚠️ ``source@track``: these are THIS recording's own source columns,
            # which is the most specific evidence there is. Declaring the level
            # is what lets the selection engine weigh them above album and
            # artist evidence instead of treating all three as equal.
            for key, source_name in [
                ("musicbrainz_genres", "musicbrainz@track"),
                # Discogs top-level genres are root-only support; styles are the
                # slot evidence, with parent-genre context for ambiguous styles.
                ("discogs_genres", "discogs_genre@album"),
                ("discogs_styles", "discogs_style@album"),
                ("lastfm_tags", "lastfm@track"),
                ("listenbrainz_genres", "listenbrainz@track"),
                ("spotify_genres", "spotify@track"),
                # Navidrome is a LOW-AUTHORITY fallback for musical genres, but
                # it echoes the file tags this pipeline writes. Never let its
                # stored Cover/Remaster (or other affiliation) marker enter the
                # vote — those are re-derived from the track's own evidence.
                ("navidrome_genres", "navidrome@track"),
                # AudioDB and Wikidata lookups are artist-level.
                ("audiodb_genres", "audiodb@artist"),
                ("wikidata_genres", "wikidata@artist"),
                # ⭐ LOCAL AUDIO ANALYSIS.
                #
                # ``essentia_genres`` was already stored and already used by the
                # genre RESYNC and by VA/album aggregation, but this per-track
                # path — which is where most final genres are computed — ignored
                # it. The two paths therefore disagreed about the same track.
                #
                # It carries a deliberately low weight (0.45), so it cannot
                # outvote a provider; it corroborates, and it supplies a genre
                # when nothing else did (see ``essentia_fallback``).
                ("essentia_genres", "essentia@track"),
            ]:
                raw = effective_track.get(key) or track.get(key)
                if raw:
                    if key == "navidrome_genres":
                        parsed = _parse_genre_input(raw)
                        raw = [
                            g for g in parsed
                            if g and not is_track_affiliation_tag(str(g))
                        ]
                    if raw:
                        source_map[source_name] = raw

            # ⭐ A LIVE TRACK MAY BORROW ITS STUDIO COUNTERPART'S GENRE EVIDENCE
            # (album level — it supports the live track's own tags).
            _studio_sibling_genre_source(source_map, effective_track, album_context)

            _release_types = _release_types_for_scope(album_context, album_result)
            try:
                from services.enrichment.genre_finalise import (
                    canonical_studio_source_map,
                    is_compilation_or_playlist_album,
                )

                if is_compilation_or_playlist_album(
                    effective_track, album_context, _release_types
                ):
                    _canon_key = (
                        str(effective_track.get("canonical_song_id") or ""),
                        str(effective_track.get("recording_mbid") or ""),
                    )
                    if any(_canon_key):
                        _canon_cache = globals().setdefault(
                            "_CANONICAL_STUDIO_SOURCE_CACHE", {}
                        )
                        if _canon_key not in _canon_cache:
                            _canon_cache[_canon_key] = canonical_studio_source_map(
                                effective_track, allow_db=True
                            )
                            if len(_canon_cache) > 4096:
                                _canon_cache.pop(next(iter(_canon_cache)))
                        from services.enrichment.genre_finalise import _as_list as _gf_list

                        for _ck, _cv in (_canon_cache.get(_canon_key) or {}).items():
                            if _ck in source_map:
                                source_map[_ck] = _gf_list(source_map[_ck]) + list(_cv)
                            else:
                                source_map[_ck] = list(_cv)
            except Exception:
                pass
            aggregated = aggregate_genres(
                source_map,
                # ⭐ THREE musical genres, not two. Filter markers
                # (Cover/Live/Acoustic/Remaster/Christmas/Holiday) are appended
                # ON TOP of these by ``_append_extra_genres`` and never consume
                # one of the slots, so the stored list can be longer than this.
                # Config-driven so the count is not hard-coded here.
                max_genres=_genre_track_limit(),
                context_title=_as_str(effective_track.get("title")),
                context_album=_as_str(album_context.get("album")),
                # ⭐ The release-group type. A genre's ``scope`` may require it:
                # film_score / video_game_music / soundtrack only exist on a
                # Soundtrack release, and ``musical_theatre`` also accepts an
                # Audio drama. Without this the scan could never confirm them,
                # so the rule silently never applied during a real scan — only
                # the resync (which selects ``musicbrainz_albumtype``) had it.
                release_types=_release_types_for_scope(album_context, album_result),
                # ⭐ The FLAGS. A performance marker (Cover/Live/Acoustic/Remix)
                # may only be written into ``genres`` when its own is_* column
                # agrees, so a title heuristic cannot invent one.
                row=effective_track,
                album_context=album_context,
                artist_profile=(
                    options.get("artist_genre_profile")
                    if isinstance(options, dict) else None
                ),
            )
            try:
                from services.enrichment.genre_finalise import finalise_genres

                _finalised = finalise_genres(
                    aggregated,
                    row=effective_track,
                    album_context=album_context,
                    release_types=_release_types,
                    source_map=source_map,
                    track_title=_as_str(effective_track.get("title")),
                )
                aggregated = list(_finalised.get("genres") or [])
                for _flag, _value in (_finalised.get("flag_updates") or {}).items():
                    update_payload[_flag] = _value
            except Exception:
                _finalised = None
            # ⭐ A track must not end up with ONLY an edition/performance
            # marker ("Cover, Remaster"). If every sourced genre was filtered
            # out, inherit the track artist's dominant musical genres instead
            # of letting the marker become the album default. ``Remaster`` is
            # an attribute, not a genre.
            _musical = [
                g for g in (aggregated or [])
                if not is_track_affiliation_tag(g)
            ]
            if not _musical:
                _genre_fallback_artist = _as_str(
                    effective_track.get("artist")
                    or effective_track.get("album_artist")
                    or track.get("artist")
                    or track.get("album_artist")
                ).strip()
                _fallback_genres = _artist_dominant_genres(
                    _genre_fallback_artist,
                    max_genres=_genre_track_limit(),
                ) if _genre_fallback_artist else []
                if _fallback_genres:
                    aggregated = list(dict.fromkeys(
                        [*_fallback_genres, *(aggregated or [])]
                    ))
                    logger.debug(
                        "Track genres had no musical entry — inherited from artist",
                        track_id=track_id,
                        artist=_genre_fallback_artist,
                        added=_fallback_genres,
                    )
                # ⭐ Last-resort musical fallback from the PROVIDER evidence.
                # If selection rejected every candidate (confidence floors) and
                # the artist catalogue had nothing, do not let a marker such as
                # "Soundtrack" become the whole genre list while the detected
                # "alternative rock"/"rock" chips are present.
                #
                # ⚠️ IT MUST STILL GO THROUGH THE SELECTOR, NOT A RAW VOTE COUNT.
                #
                # This used to rank the raw provider values by frequency and
                # take the top N, which applied NONE of the collection policy —
                # no metal-over-rock, no ancestor condensation, no generic-parent
                # removal. Reported on a Rage Against the Machine track: the
                # stored value came out "Alternative Rock, Math Rock, Alternative
                # Metal" (that exact order — frequency, then provider order)
                # even though the selector, given the same evidence, returns
                # "Alternative Metal" alone.
                #
                # Re-running the selector with its confidence floors RELAXED is
                # what keeps the fallback's original purpose (never leave a
                # track genreless because the floors are strict) without letting
                # it contradict the policy every other path obeys.
                _musical_now = [
                    g for g in (aggregated or [])
                    if not is_track_affiliation_tag(g)
                ]
                if not _musical_now:
                    _raw_musical = _characterise_raw_genres(
                        source_map, max_genres=_genre_track_limit()
                    )
                    if _raw_musical:
                        _markers = [
                            g for g in (aggregated or [])
                            if is_track_affiliation_tag(g)
                        ]
                        aggregated = list(dict.fromkeys([*_raw_musical, *_markers]))
                        logger.debug(
                            "Track genres selected no musical entry — used raw provider genres",
                            track_id=track_id,
                            added=_raw_musical,
                            markers=_markers,
                        )
            # ⚠️ The album tag sync OWNS ``genres`` during a scan: it runs after
            # this stage and replaces the column with the album blend (or each
            # various-artists track's own list). Writing this stage's list
            # first made ``genres`` change TWICE per track per scan, so every
            # track was re-saved on every re-scan.
            #
            # This list is therefore written only when:
            #   * the track has NO genres yet (a fill — new tracks get genres
            #     straight away), or
            #   * album tag sync is switched off (this IS the final value), or
            #   * the track's per-track MARKERS changed (Cover/Live/Acoustic…).
            #     Those describe one recording, the album blend deliberately
            #     strips them, and the tag sync re-adds each track's markers
            #     from the track's own genres — so a newly detected cover must
            #     reach ``genres`` here or the "Cover" genre never appears.
            _sync_owns_genres = True
            try:
                from helpers.config_helpers import get_tagging_config

                _sync_owns_genres = bool(
                    (get_tagging_config() or {}).get("sync_album_tags_on_scan", True)
                )
            except Exception:
                _sync_owns_genres = True

            _stored_genre_list = _parse_genre_input(track.get("genres")) or []
            _stored_markers = {
                str(g).casefold() for g in _stored_genre_list if is_track_affiliation_tag(g)
            }
            _new_markers = {
                str(g).casefold() for g in (aggregated or []) if is_track_affiliation_tag(g)
            }
            _stored_musical = {
                str(g).casefold()
                for g in _stored_genre_list
                if not is_track_affiliation_tag(g)
            }
            _new_musical = {
                str(g).casefold()
                for g in (aggregated or [])
                if not is_track_affiliation_tag(g)
            }
            _needs_provenance = (
                str(track.get("genre_source") or "").strip().casefold()
                not in ("popularr_generated", "user_manual")
                or not (track.get("genre_source_groups") or "")
            )
            if aggregated and (
                not _sync_owns_genres
                or not _stored_genre_list
                or _needs_provenance
                or _new_markers != _stored_markers
                # A stored marker-only list ("Soundtrack") must not suppress
                # the musical genres this pass just found. The old check
                # compared MARKERS only, so the list stayed Soundtrack-only.
                or _new_musical != _stored_musical
            ):
                update_payload["genres"] = ", ".join(aggregated)
                update_payload["genre_source"] = "popularr_generated"
                update_payload["genre_source_groups"] = json.dumps(
                    (_finalised or {}).get("genre_source_groups") or {},
                    ensure_ascii=False,
                )
                update_payload["genre_pipeline_version"] = "3"
        except Exception as e:
            logger.debug("Genre aggregation failed", track_id=track_id, error=str(e))

    # -------------------------------------------------------------------------
    # 5.5 ALBUM YEAR UNIFICATION
    # -------------------------------------------------------------------------
    if not popularity_only and not singles_detection_only:
        try:
            _auth_year = album_context.get("authoritative_year")
            _auth_edition_year = album_context.get("authoritative_release_year")

            _album_years = []
            _album_edition_years = []
            for _at in (album_tracks or []):
                _y = _as_str(_at.get("year")).strip()
                if _y:
                    try:
                        _album_years.append(int(str(_y)[:4]))
                    except ValueError:
                        pass
                _ey = _as_str(_at.get("release_year")).strip()
                if _ey:
                    try:
                        _album_edition_years.append(int(str(_ey)[:4]))
                    except ValueError:
                        pass

            _pl_year = _as_str(update_payload.get("year")).strip()
            if _pl_year:
                try:
                    _album_years.append(int(str(_pl_year)[:4]))
                except ValueError:
                    pass

            if _auth_year is not None:
                _year_target = int(str(_auth_year)[:4])
            else:
                _year_target = min(_album_years) if _album_years else None

            if _year_target is not None:
                _curr_year = _as_str(update_payload.get("year") or track.get("year")).strip()

                _update_needed = False
                if not _curr_year:
                    _update_needed = True
                else:
                    try:
                        if int(str(_curr_year)[:4]) != _year_target:
                            _update_needed = True
                    except ValueError:
                        _update_needed = True

                if _update_needed:
                    update_payload["year"] = str(_year_target)

            if _auth_edition_year is not None:
                _edition_target = int(str(_auth_edition_year)[:4])
            elif _album_edition_years:
                _edition_counts = Counter(_album_edition_years)
                _best_edition_count = max(_edition_counts.values())
                _edition_target = min(
                    year for year, count in _edition_counts.items()
                    if count == _best_edition_count
                )
            else:
                _edition_target = None

            if _edition_target is not None:
                _curr_edition = _as_str(
                    update_payload.get("release_year") or track.get("release_year")
                ).strip()
                _edition_needs_update = False
                if not _curr_edition:
                    _edition_needs_update = True
                else:
                    try:
                        if int(str(_curr_edition)[:4]) != _edition_target:
                            _edition_needs_update = True
                    except ValueError:
                        _edition_needs_update = True

                if _edition_needs_update:
                    update_payload["release_year"] = _edition_target
        except Exception as e:
            logger.debug("Album year unification failed", track_id=track_id, error=str(e))

    # -------------------------------------------------------------------------
    # 6. PERSISTENCE
    # -------------------------------------------------------------------------
    if track.get("album_artist_from_scan_identity"):
        _scan_album_artist = _as_str(track.get("album_artist")).strip()
        if _scan_album_artist:
            update_payload.setdefault("album_artist", _scan_album_artist)

    # Persist the two diagnostics the popularity report needs. ``exclude``
    # explains a 0 score / 1★ row that still has source counts; availability
    # distinguishes a measured playcount of 0 from an unavailable one.
    _exclude_value = update_payload.get(
        "exclude_from_stats", track.get("exclude_from_stats")
    )
    if _exclude_value is not None:
        update_payload["exclude_from_stats"] = bool(_exclude_value)
    _playcount_value = update_payload.get(
        "lastfm_playcount", track.get("lastfm_playcount")
    )
    _playcount_available = update_payload.get("lastfm_playcount_available")
    if _playcount_available is None:
        _playcount_available = track.get("lastfm_playcount_available")
    if _playcount_available is None:
        try:
            _playcount_available = int(_playcount_value or 0) > 0
        except (TypeError, ValueError):
            _playcount_available = False
    # ⭐ The SOURCE flag wins. Deriving it from the value alone conflated
    # "Last.fm did not return a playcount" (NULL, unknown) with a measured zero,
    # and a listener-only row could still be scored as full-confidence.
    update_payload["lastfm_playcount_available"] = _as_bool(_playcount_available)

    # ⭐ PERSIST the live verdict. `_resolved_is_live` was only returned in the
    # result dict; the column was written by the album stage for LIVE ALBUMS
    # only, so an explicit "Song (Live)" / "Song - Live" track on a studio album
    # stayed `is_live = 0` and received studio popularity with no live penalty.
    if _resolved_is_live and (
        _is_live_title(track.get("title"))
        or _mb_is_live
        or bool(track.get("album_context_live"))
        or bool(album_context.get("is_live_album"))
        or _album_type_indicates_live(track, album_context, album_result)
    ):
        update_payload["is_live"] = 1

    effective_track = _strip_album_type_columns(track, update_payload)

    _jsonb_fields = [
        "musicbrainz_genres", "discogs_genres", "lastfm_tags",
        "listenbrainz_genres", "spotify_genres", "essentia_genres",
        "manual_genres", "navidrome_genres", "single_sources", "writer",
        "audiodb_genres", "wikidata_genres"
    ]
    for _j_field in _jsonb_fields:
        _val = effective_track.get(_j_field)
        if isinstance(_val, (list, dict)):
            effective_track[_j_field] = json.dumps(_val, ensure_ascii=False)
        elif _val is None:
            effective_track[_j_field] = "[]"

    # ── Write only what changed ─────────────────────────────────────────
    # The whole loaded row used to be written back. Any column edited by the
    # user DURING the scan (an album save on the page) was overwritten with the
    # scan's stale copy, and a flag the runner set out-of-band
    # (``popularity_frozen``) was reset to the stale value on every pass.
    #
    # The runner passes a copy of each row taken BEFORE
    # ``prepare_tracks_for_album`` (``options["_db_snapshots"]``, keyed by id),
    # so the in-place cleanups prepare makes (e.g. the cover-wording strip)
    # still count as changes and are saved. Without a snapshot the old
    # full-row write is used, so deploying this file alone changes nothing.
    _snapshots = options.get("_db_snapshots")
    _snapshot = (
        _snapshots.get(track_id) if isinstance(_snapshots, dict) else None
    )
    if isinstance(_snapshot, dict):
        _persist_row = _changed_columns(effective_track, _snapshot)
    else:
        _persist_row = effective_track

    # ⭐ A genre or popularity change invalidates the album's last FINALISE
    # pass. Persist that fact on the row, so the next finalise/rating pass
    # cannot skip the album as "unchanged" while its tags/playlists still
    # reflect the old data. The finalise stage sets this back to TRUE.
    _FINALISE_AFFECTING_COLUMNS = (
        "genres", "musicbrainz_genres", "discogs_genres",
        "listenbrainz_genres", "lastfm_tags", "spotify_genres",
        "essentia_genres", "audiodb_genres", "wikidata_genres",
        "popularity", "final_score", "raw_score",
        "is_cover", "original_cover_artist", "is_live", "is_compilation",
        "year", "release_year",
    )
    if _persist_row and any(
        _col in _persist_row for _col in _FINALISE_AFFECTING_COLUMNS
    ):
        _persist_row["stars_reconciled"] = False

    _persist_sink = options.get("_deferred_persist")
    if not _persist_row:
        pass  # nothing changed — no write at all
    elif _persist_sink is not None:
        try:
            _persist_sink.add({**_persist_row, "id": track_id})
        except Exception as e:
            logger.debug("Deferred persist enqueue failed", track_id=track_id, error=str(e))
    else:
        try:
            insert_or_update_track(track_id, _persist_row)
        except Exception as e:
            logger.warning("DB Persist failed", track_id=track_id, error=str(e))

    # -------------------------------------------------------------------------
    # 7. RETURN RESULT
    # -------------------------------------------------------------------------
    _result_final_score = float(update_payload.get("final_score") or score_data.get("combined_score") or 0)
    _album_artist = _as_str(
        track.get("album_artist")
        or album_context.get("album_artist")
        or album_context.get("artist")
        or track_artist
    )

    _resolved_track_artist = _as_str(
        update_payload.get("artist")
        or effective_track.get("artist")
        or track_artist
    ).strip() or track_artist

    if not _single_summary:
        _stored_conf = str(update_payload.get("single_confidence") or track.get("single_confidence") or "low").upper()
        _single_summary = f"Single: {_stored_conf} (stored)"

    try:
        _stored_stars = int(track.get("stars") or track.get("star_rating") or 0)
    except (TypeError, ValueError):
        _stored_stars = 0
    _v2_owns_ratings = False
    try:
        from helpers.config_helpers import get_rating_v2_config

        _v2_owns_ratings = bool(get_rating_v2_config().get("enabled"))
    except Exception:
        pass
    # The stars on the row are the PREVIOUS pass's, and V2 will replace them at
    # finalise. Showing them as "provisional" during a V2 scan read as if V1 had
    # just assigned them.
    _stars_part = (
        f" | Stars: {'★' * _stored_stars}"
        if 1 <= _stored_stars <= 5 and not _v2_owns_ratings
        else ""
    )
    _rating_label = "scored (V2 pending)" if _v2_owns_ratings else "provisional"

    _src_names: list[str] = []
    try:
        _src_raw = update_payload.get("single_sources") or track.get("single_sources") or []
        _src_parsed = json.loads(_src_raw) if isinstance(_src_raw, str) else _src_raw
        _src_names = [
            str(s.get("source") or "").replace("_", " ")
            for s in (_src_parsed or [])
            if isinstance(s, dict) and bool(s.get("matched"))
        ]
    except Exception:
        _src_names = []

    _isrc_part = f" | ISRC: {_isrc_found}" if _isrc_found else ""
    _track_total_elapsed = time.monotonic() - _track_started

    _consolidated = (
        f"[TRACK] 🎵 \"{str(track_title or '').strip()}\""
        f" | {_pop_summary or 'Score: —'}"
        f"{_stars_part}"
        f"{_isrc_part}"
        f" | {_single_summary}"
        f" | {_track_total_elapsed:.1f}s"
        f" | {_rating_label}"
    )
    if _src_names:
        _consolidated += f" | Matched: {', '.join(_src_names)}"

    if metadata_only:
        logger.debug(_consolidated)
    else:
        # One line per track is too much for a library scan. It is decision
        # evidence, so it belongs at DEBUG with the other per-track detail.
        try:
            from helpers.logging_config import log_scan_detail
            log_scan_detail(_consolidated)
        except Exception:
            pass

    _ret_raw_combined = float(
        update_payload.get("_raw_combined")
        or track.get("_raw_combined")
        or _result_final_score
        or 0.0
    )
    # ⭐⭐ LAST-MOMENT LISTENBRAINZ RECONCILIATION.
    #
    # ``listenbrainz_score`` is a pure function of ``listenbrainz_listens``,
    # so the two columns can only disagree if they were written at different
    # times — the score during scoring, the count backfilled later by the
    # album-tracklist prefetch. ``popularity_frozen`` then stops any rescore
    # and the contradiction is permanent. Measured on "Triple J's Hottest 100
    # (1996)": Bush's "Comedown" held 500,794 listens with score 0.0.
    #
    # Applied to BOTH branches (fresh and stored) and to ``update_payload`` —
    # the dict that is actually persisted — so the repair reaches the DB, not
    # only the in-memory result.
    _lb_payload_listens = int(
        update_payload.get("listenbrainz_listens")
        if update_payload.get("listenbrainz_listens") is not None
        else listenbrainz_listens or 0
    )
    _lb_payload_score = update_payload.get("listenbrainz_score")
    if _lb_payload_score is None:
        _lb_payload_score = score_data.get("listenbrainz_score", 0)
    _lb_reconciled = reconcile_listenbrainz_score(_lb_payload_listens, _lb_payload_score)
    if _lb_reconciled != float(_lb_payload_score or 0):
        logger.info(
            "ListenBrainz score reconciled from its listen count",
            track_id=track_id,
            listenbrainz_listens=_lb_payload_listens,
            stored_score=round(float(_lb_payload_score or 0), 3),
            reconciled_score=_lb_reconciled,
        )
        update_payload["listenbrainz_score"] = _lb_reconciled
        score_data["listenbrainz_score"] = _lb_reconciled

    _ret_is_single = bool(update_payload.get("is_single", track.get("is_single", False)))
    _ret_single_conf = str(update_payload.get("single_confidence") or track.get("single_confidence") or "low")
    _ret_single_srcs = update_payload.get("single_sources") or track.get("single_sources") or "[]"

    # ── Did this pass change a FILE-TAG-relevant column? ────────────────
    # The file-tag sync (sync_album_file_tags) re-opens every audio file with
    # mutagen on every scan. Scoping its work to the tracks whose DB tag
    # values ACTUALLY changed this pass turns a re-scan of an already-synced
    # album from ~90-120s of file reads into a near-no-op. The columns below
    # mirror what _db_tag_candidates reads.
    #
    # ⚠️ ``genres`` is deliberately NOT here. This stage writes its own
    # 2-genre list and the album tag sync then replaces it with the album
    # blend, so the two rarely agree and ``genres`` would flag nearly every
    # track on every scan — the very file re-reads this exists to avoid.
    # ``sync_album_file_tags`` detects genre changes itself, against the
    # genres each track held BEFORE the scan (``previous_genres``).
    _TAG_FILE_COLUMNS = (
        "title", "artist", "album", "album_artist", "originalyear", "originaldate",
        "track_number", "disc_number", "isrc", "writer", "lyrics",
        # ⚠️ COMPOSER / LYRICIST were missing, so a scan that changed ONLY one of
        # them flagged nothing and the file pass skipped the track — the value
        # reached the database and never the file.
        "composer", "lyricist",
        "recording_mbid", "mbid", "musicbrainz_albumid", "musicbrainz_album_mbid",
        "musicbrainz_releasegroupid", "musicbrainz_artistid",
        "musicbrainz_releasetrackid", "musicbrainz_workid",
        # A newly detected cover must reach the FILE too (Navidrome reads the
        # file): without these, a track whose only change was the cover verdict
        # was dropped from the tag sync.
        "is_cover", "original_cover_artist", "musicbrainz_genres",
    )
    # ⚠️ The baseline is the row AS LOADED — never ``effective_track``, which
    # already has ``update_payload`` merged in, so every comparison was a value
    # against itself and ``tag_changed`` was ALWAYS False. The load-time
    # snapshot is preferred over ``track`` because ``prepare_track_context``
    # rewrites some fields in place (the cover-wording title strip), and that
    # rewrite must reach the file too.
    _tag_baseline = _snapshot if isinstance(_snapshot, dict) else track
    _tag_changed = False
    for _col in _TAG_FILE_COLUMNS:
        if _col not in update_payload:
            continue
        _old = _comparable(_tag_baseline.get(_col), _col)
        _new = _comparable(update_payload.get(_col), _col)
        if str(_old or "").casefold() != str(_new or "").casefold():
            _tag_changed = True
            break

    return {
        "track_id": track_id,
        "artist": _resolved_track_artist,
        "album_artist": _album_artist,
        "album": track.get("album") or effective_track.get("album", ""),
        "title": track.get("title") or effective_track.get("title") or "",
        # True when the release tracklist title was promoted onto this track's
        # ``title`` this pass. The runner collects the ids so the file-tag
        # sync can REWRITE the TITLE tag (not just fill-if-missing) for
        # exactly these tracks.
        "title_corrected": bool((update_payload or {}).get("title")),
        # True when THIS pass wrote a different file-tag-relevant DB value for
        # the track (title/artist/album/genres/year/isrc/mbids/…). The runner
        # scopes sync_album_file_tags to exactly these ids, so an unchanged
        # album's files are not re-read on every scan.
        "tag_changed": _tag_changed,
        # The recording/work ids the metadata scan just resolved. Published so
        # the deep cover pass can overlay them onto its (stale, load-time) rows
        # and skip the per-track MusicBrainz searches — the same mechanism that
        # already overlays the resolved artist.
        "recording_mbid": update_payload.get("recording_mbid")
        or track.get("recording_mbid")
        or track.get("mbid")
        or track.get("musicbrainz_trackid")
        or "",
        "work_mbid": update_payload.get("musicbrainz_workid")
        or update_payload.get("work_mbid")
        or track.get("musicbrainz_workid")
        or "",
        "lastfm_listeners": int(lastfm_listeners or 0),
        "listenbrainz_listens": int(listenbrainz_listens or 0),
        "lb_percentile": float(lb_percentile or 0.0),
        "lastfm_playcount_available": bool(
            update_payload.get("lastfm_playcount_available")
        ),
        "popularity_score": _result_final_score,
        "final_score": _result_final_score,
        "_raw_combined": _ret_raw_combined,
        "lastfm_score": float(score_data.get("lastfm_score") or 0),
        "listenbrainz_score": float(score_data.get("listenbrainz_score") or 0),
        "is_single": _ret_is_single,
        "single_confidence": _ret_single_conf,
        "single_sources": _ret_single_srcs,
        "popularity_marked": bool(track.get("popularity_marked", False)),
        "is_live": bool(_resolved_is_live),
        "exclude_from_stats": bool(track.get("exclude_from_stats")),
    }
