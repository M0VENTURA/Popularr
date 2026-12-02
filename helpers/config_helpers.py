"""
Configuration helpers for Popularr.

Handles loading YAML config + caching.
"""

from __future__ import annotations
from typing import Any
import yaml
import os
import re

# -----------------------------------------------------------------------------
# Cache
# -----------------------------------------------------------------------------

_CONFIG_CACHE = None


# -----------------------------------------------------------------------------
# Core loader
# -----------------------------------------------------------------------------

#: How close two lengths must be to count as the SAME recording, in seconds.
#: The default every duration check used to hardcode for itself.
_LENGTH_TOLERANCE_DEFAULT_SECONDS = 5.0

#: Bounds for a configured tolerance. Zero is allowed and means "exact match
#: only" — a legitimate choice for a library of untouched rips. A negative
#: tolerance is meaningless, and an enormous one would disable the check
#: entirely while still LOOKING configured, so both ends are clamped.
_LENGTH_TOLERANCE_MAX_SECONDS = 120.0


def get_length_tolerance_seconds() -> float:
    """How close two durations must be to count as the same recording.

    Config section: ``queue.matching.tolerance_duration_sec`` in config.yaml

    ⭐ ONE NUMBER, ONE PLACE. This tolerance is asked in FIVE places that each
    used to answer it differently, and the disagreements were user-visible:

    * the album page's "Length differs" notice (5s)
    * the download queue's pre-copy verify (20s)
    * whether an existing library file may stand in for a download (a 2% ratio)
    * the candidate scorer's length bonus (a 10% ratio, still a bonus)
    * the queue metadata matcher's strong-reject (a hardcoded 30s)

    A file 19 seconds off a 4-minute track therefore PASSED the queue's own
    acceptance gate while the album page reported it as a different version of
    the recording. Two verdicts, one file.

    ⚠️ THE SECTION IS ``queue.matching`` BECAUSE THAT KEY ALREADY HAD A UI. Two
    other sections (``matching.duration_tolerance_seconds`` and
    ``downloads.matching.duration_tolerance_seconds``) carry the same name and
    are read by NOBODY — they were configurable on paper only. Rather than add a
    fourth, this reads the one a user can actually see and set on the Config
    page, and the dead pair is documented as superseded.

    NOTE: ``queue.matching.strict_duration_sec`` (2s) is a DIFFERENT thing and is
    deliberately not touched — it is the high-confidence ACCEPT band ("exact
    title + this close == very strong evidence"), not a tolerance for rejecting.

    Returns seconds as a float. An unreadable config, a bad value or a missing
    key all fall back to 5.0 rather than raising: a matching check must never
    fail the operation it is checking.
    """
    try:
        raw = (
            (get_config() or {})
            .get("queue", {})
            .get("matching", {})
            .get("tolerance_duration_sec", _LENGTH_TOLERANCE_DEFAULT_SECONDS)
        )
        value = float(raw)
    except (TypeError, ValueError):
        return _LENGTH_TOLERANCE_DEFAULT_SECONDS
    except Exception:
        return _LENGTH_TOLERANCE_DEFAULT_SECONDS
    if value < 0:
        return 0.0
    return min(value, _LENGTH_TOLERANCE_MAX_SECONDS)


def get_matching_config() -> dict[str, Any]:
    """Legacy shim over ``get_length_tolerance_seconds`` — see the note there.

    Kept because the key set is referenced in the docs; it no longer reads
    ``matching.*`` itself, so the two getters cannot drift apart.
    """
    cfg = get_config()

    matching = cfg.get("matching", {})

    return {
        "min_accept_score": matching.get(
            "min_accept_score",
            0.45,
        ),
        "duration_tolerance_seconds": get_length_tolerance_seconds(),
        "early_accept_length_tolerance": matching.get(
            "early_accept_length_tolerance",
            2,
        ),
        "top_n_candidates": matching.get(
            "top_n_candidates",
            50,
        ),
    }


def _read_yaml(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
            return yaml.safe_load(content) or {}, content
    except FileNotFoundError:
        return {}, ""
    except yaml.YAMLError:
        return {}, ""


# ---------------------------------------------------------------------------
# Environment variable overrides
# ---------------------------------------------------------------------------
# Any ``POPULARLR_*`` env var overrides a config.yaml key at load time.
# This lets operators set critical values without a config file.
#
# Mapping rules (examples):
#   POPULARLR_NAV_URL            → navidrome_users[0].base_url
#   POPULARLR_NAV_USER           → navidrome_users[0].user
#   POPULARLR_NAV_PASS           → navidrome_users[0].pass
#   POPULARLR_LASTFM_API_KEY     → api_integrations.lastfm.api_key
#   POPULARLR_DISCOGS_TOKEN      → api_integrations.discogs.token
#   POPULARLR_DOWNLOADS_FOLDER   → downloads.folder
#   POPULARLR_AUTO_IMPORT        → watcher.auto_import_enabled
#   POPULARLR_SCAN_INTERVAL      → watcher.scan_interval
#   POPULARLR_ESSENTIA_ENABLED   → essentia.tag_moods
#
# Boolean env vars accept "1", "true", "yes" (case-insensitive) for True,
# everything else is False.
# ---------------------------------------------------------------------------

_POPULARLR_PREFIX = "POPULARLR_"
_TRUE_STRINGS = frozenset({"1", "true", "yes"})


def _apply_env_overrides(cfg: dict) -> None:
    """Mutate ``cfg`` in-place with values from ``POPULARLR_*`` env vars."""

    # ── Navidrome (first user) ───────────────────────────────────────
    nav_url = _pop_env("NAV_URL")
    nav_user = _pop_env("NAV_USER")
    nav_pass = _pop_env("NAV_PASS")
    if nav_url or nav_user or nav_pass:
        users = cfg.setdefault("navidrome_users", [])
        if not users:
            users.append({})
        first = users[0]
        if nav_url:
            first["base_url"] = nav_url
        if nav_user:
            first["user"] = nav_user
        if nav_pass:
            first["pass"] = nav_pass
        if not first.get("display_name"):
            first["display_name"] = first.get("user", "Admin")

    # ── API integrations ─────────────────────────────────────────────
    _set_if("LASTFM_API_KEY", cfg, "api_integrations", "lastfm", "api_key")
    _set_if("DISCOGS_TOKEN", cfg, "api_integrations", "discogs", "token")
    _set_if("AUDIODB_API_KEY", cfg, "api_integrations", "audiodb", "api_key")

    # ── Downloads ────────────────────────────────────────────────────
    _set_if("DOWNLOADS_FOLDER", cfg, "downloads", "folder")

    # ── Watcher / automation ─────────────────────────────────────────
    _set_bool_if("AUTO_IMPORT", cfg, "watcher", "auto_import_enabled")
    _set_bool_if("AUTO_POPULARITY_SCAN", cfg, "watcher", "auto_popularity_scan")
    _set_int_if("SCAN_INTERVAL", cfg, "watcher", "scan_interval")

    # ── Essentia ─────────────────────────────────────────────────────
    _set_bool_if("ESSENTIA_ENABLED", cfg, "essentia", "tag_moods")
    _set_if("ESSENTIA_MODELS_DIR", cfg, "essentia", "models_dir")
    _set_if("ESSENTIA_SCRIPT_PATH", cfg, "essentia", "script_path")


def _pop_env(suffix: str) -> str | None:
    """Read a ``POPULARLR_<suffix>`` env var, or return None.

    Reads WITHOUT removing the variable: ``os.environ.pop`` previously
    consumed the value on the first config load, so any later
    ``clear_config_cache()`` (config save from another path, partial saves,
    runtime reloads) silently lost the env overrides and fell back to the
    file's values.  Env overrides are now deterministic — they win on every
    load until the variable is unset, matching how the rest of the app
    treats environment configuration.
    """
    val = os.environ.get(f"{_POPULARLR_PREFIX}{suffix}", "").strip()
    return val if val else None


def _set_if(env_suffix: str, cfg: dict, *keys: str) -> None:
    """Set ``cfg[keys[0]][keys[1]]... = env_val`` if the env var exists."""
    val = _pop_env(env_suffix)
    if val is not None:
        d = cfg
        for k in keys[:-1]:
            d = d.setdefault(k, {})
        d[keys[-1]] = val


def _set_bool_if(env_suffix: str, cfg: dict, *keys: str) -> None:
    """Like ``_set_if`` but converts the value to a bool."""
    raw = _pop_env(env_suffix)
    if raw is not None:
        d = cfg
        for k in keys[:-1]:
            d = d.setdefault(k, {})
        d[keys[-1]] = raw.lower() in _TRUE_STRINGS


def _set_int_if(env_suffix: str, cfg: dict, *keys: str) -> None:
    """Like ``_set_if`` but converts the value to an int."""
    raw = _pop_env(env_suffix)
    if raw is not None:
        try:
            d = cfg
            for k in keys[:-1]:
                d = d.setdefault(k, {})
            d[keys[-1]] = int(raw)
        except ValueError:
            pass


# -----------------------------------------------------------------------------
# Public API
# -----------------------------------------------------------------------------

def get_config() -> dict[str, Any]:
    """
    Load config.yaml with caching, with Pydantic Settings as defaults.

    Pydantic ``Settings`` (loaded from ``POPULARLR_*`` env vars) provide
    the base values.  The YAML file overrides those defaults.  Finally,
    legacy ``POPULARLR_*`` env vars (via ``_apply_env_overrides``) can
    still override everything.

    This layered approach:
    1. Settings (env vars + code defaults) — type-safe, auto-complete
    2. ``config.yaml`` — file-based overrides
    3. Legacy ``_apply_env_overrides`` — backward compatibility
    """

    global _CONFIG_CACHE

    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE

    # ── Layer 1: Pydantic Settings (env vars + code defaults) ──────
    from helpers.settings import get_settings
    s = get_settings()

    cfg: dict[str, Any] = {
        "pg_host": s.pg_host,
        "pg_port": s.pg_port,
        "pg_user": s.pg_user,
        "pg_password": s.pg_password,
        "pg_database": s.pg_database,
        "database_url": s.database_url,
        "db_pool_size": s.db_pool_size,
        "db_pool_overflow": s.db_pool_overflow,
        "db_pool_timeout": s.db_pool_timeout,
        "music_root": s.music_root,
        "music_folder": s.music_folder,
        "downloads_folder": s.downloads_folder,
        "config_path": s.config_path,
        "log_path": s.log_path,
        "nav_url": s.nav_url,
        "nav_user": s.nav_user,
        "nav_pass": s.nav_pass,
        "lastfm_api_key": s.lastfm_api_key,
        "lastfm_api_secret": s.lastfm_api_secret,
        "discogs_token": s.discogs_token,
        "essentia_enabled": s.essentia_enabled,
        "essentia_script_path": s.essentia_script_path,
        "essentia_models_dir": s.essentia_models_dir,
        "auto_import": s.auto_import,
        "bind": s.bind,
        "workers": s.workers,
        "log_level": s.log_level,
        "state_dir": s.state_dir,
        "use_local_assets": s.use_local_assets,
    }

    # ── Layer 2: YAML file ─────────────────────────────────────────
    config_path = os.environ.get("CONFIG_PATH", s.config_path)
    yaml_cfg, _ = _read_yaml(config_path)
    _deep_merge(cfg, yaml_cfg)

    # ── Layer 3: Legacy env var overrides ──────────────────────────
    _apply_env_overrides(cfg)

    # ── Layer 4: Sync flat Pydantic keys to nested api_integrations ──
    # Required so standard Docker environment variables map to the nested
    # structures expected by the pipeline APIs (Discogs and Last.fm)
    api_int = cfg.setdefault("api_integrations", {})

    if cfg.get("lastfm_api_key") and not api_int.get("lastfm", {}).get("api_key"):
        api_int.setdefault("lastfm", {})["api_key"] = cfg["lastfm_api_key"]
    if cfg.get("lastfm_api_secret") and not api_int.get("lastfm", {}).get("api_secret"):
        api_int.setdefault("lastfm", {})["api_secret"] = cfg["lastfm_api_secret"]

    if cfg.get("discogs_token") and not api_int.get("discogs", {}).get("token"):
        api_int.setdefault("discogs", {})["token"] = cfg["discogs_token"]

    _CONFIG_CACHE = cfg

    return _CONFIG_CACHE


def _deep_merge(base: dict, override: dict) -> None:
    """Merge ``override`` into ``base`` recursively (in-place)."""
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def clear_config_cache():
    """Force reload on next get_config()"""
    global _CONFIG_CACHE
    _CONFIG_CACHE = None


def get_navidrome_config():
    """Return Navidrome connection settings.

    Delegates to :func:`get_navidrome_first_user`, which resolves the first
    USABLE Navidrome account in priority order:

      1. First user in ``navidrome_users`` with base_url + user + pass set —
         this is where the config UI and setup wizard write real credentials.
      2. The legacy top-level ``navidrome`` dict — but ONLY when it carries
         real connection fields.  Since the config UI also persists
         operational flags there (``auto_public_playlists``,
         ``playlist_cover_art``), a bare ``navidrome:`` section with no
         ``base_url`` must NOT be returned — otherwise callers build a
         Navidrome client with ``base_url=None`` and every request fails
         with "Navidrome base_url is empty".
      3. The flat settings/env keys (``nav_url``/``nav_user``/``nav_pass``,
         i.e. ``POPULARLR_NAV_URL`` etc).

    Returns:
        Dict with ``base_url``/``user``/``pass`` keys, or ``{}`` when no
        usable Navidrome connection is configured.
    """
    return get_navidrome_first_user()


def needs_setup(cfg: dict | None = None) -> bool:
    """True while first-run setup hasn't been completed (no usable Navidrome).

    Setup is considered complete once a Navidrome user with ``base_url`` +
    ``user`` + ``pass`` exists, either in the multi-user ``navidrome_users``
    list, the legacy single-user ``navidrome`` dict, or the flat settings/env
    keys (``nav_url`` / ``nav_user`` / ``nav_pass``).  This mirrors the
    legacy ``_needs_setup`` helper so the auth gate and the setup wizard
    agree on whether the first-run flow is still pending.
    """
    cfg = cfg if cfg is not None else get_config()
    nav_users = cfg.get("navidrome_users", [])
    if isinstance(nav_users, list) and nav_users:
        first = nav_users[0]
        return not all([first.get("base_url"), first.get("user"), first.get("pass")])
    nav = cfg.get("navidrome", {}) or {}
    if nav:
        return not all([nav.get("base_url"), nav.get("user"), nav.get("pass")])
    # Settings/env-provided flat keys (POPULARLR_NAV_URL / _USER / _PASS).
    return not all([cfg.get("nav_url"), cfg.get("nav_user"), cfg.get("nav_pass")])


# -----------------------------------------------------------------------------
# Optional (used in app.txt)
# -----------------------------------------------------------------------------

def get_all_services_status():
    """
    Placeholder — returns enabled services.
    (Extend later if needed)
    """
    cfg = get_config()

    return {
        k: v for k, v in cfg.items()
        if isinstance(v, dict)
    }


def is_service_enabled(service_name: str) -> bool:
    cfg = get_config()
    service = cfg.get(service_name, {})

    if isinstance(service, dict):
        return service.get("enabled", False)

    return False


# -----------------------------------------------------------------------------
# Config persistence & helpers
# ---------------------------------------------------------------------------

_CONFIG_PATH = os.environ.get("CONFIG_PATH", "/config/config.yaml")


def get_watcher_settings() -> dict[str, Any]:
    """Get watcher service settings from config.

    Returns:
        Dict with watcher settings or defaults.
    """
    cfg = get_config()
    watcher = cfg.get("watcher", {})
    return {
        "scan_interval": int(watcher.get("scan_interval", 30)),
        "navidrome_sync_wait": int(watcher.get("navidrome_sync_wait", 600)),
        "auto_import_enabled": bool(watcher.get("auto_import_enabled", True)),
        "auto_popularity_scan": bool(watcher.get("auto_popularity_scan", True)),
        "downloads_watcher_enabled": bool(watcher.get("downloads_watcher_enabled", True)),
    }


def read_config_from_disk() -> dict[str, Any]:
    """Read the on-disk config, bypassing the in-memory cache.

    Exists so a writer can carry across sections it does not itself produce.
    ``save_config`` REPLACES ``config.yaml`` wholesale, and the Config page's
    collector only emits the sections it renders — so any top-level section the
    page does not know about would be **deleted** by an ordinary save. The live
    example was ``scheduler:``, which held every scheduled-scan interval: they
    were silently reset to their defaults each time Settings was saved.
    """
    try:
        cfg, _ = _read_yaml(_CONFIG_PATH)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _reject_invalid_regexes(config_data: dict) -> str | None:
    """Validate the config's regex fields before they are written.

    Returns an error message, or ``None`` when every pattern is usable.

    ⭐⭐ WHY VALIDATE ON SAVE INSTEAD OF JUST AT READ TIME.

    A reported installation had ``filters.exclude_title_regex`` stored as

        (?i)(^intro$|\\x08intro$|interlude|\\[intro\\]|\\(intro\\|[untitled]))

    which is corrupted twice — ``\\b`` (word boundary) had been round-tripped into
    a literal backslash-x-0-8 BACKSPACE, and the parentheses do not balance.
    ``re.search`` therefore raised on EVERY title and intro/interlude exclusion
    silently never ran, which dragged the album median down and inflated every
    ordinary track's score.

    Reading is now defensive (the classifier falls back to the built-in pattern),
    but that only HIDES the mistake. The value itself is still wrong, and the
    user has no way to discover that except by reading this code. Refusing the
    save — with the reason and the position — is what turns a silent wrong result
    into something the config page can report.
    """
    filters = config_data.get("filters")
    if not isinstance(filters, dict):
        return None

    pattern = filters.get("exclude_title_regex")
    if not isinstance(pattern, str) or not pattern.strip():
        # Empty means "use the built-in default", which is always valid.
        return None

    try:
        re.compile(pattern)
    except re.error as exc:
        return (
            f"filters.exclude_title_regex is not a valid regular expression "
            f"({exc}). Fix or clear the pattern — an invalid value would silently "
            f"disable intro/interlude exclusion."
        )
    return None


def validate_config_before_save(config_data: dict) -> str | None:
    """Public wrapper: the reason a save would be refused, or ``None``.

    ``save_config`` can only say True/False, so the route rendered a generic
    "Failed to save config" and the operator had no way to learn that the
    problem was their regex. Callers that CAN surface a message should call this
    first and show what it returns.
    """
    invalid = _reject_invalid_regexes(config_data)
    if invalid:
        return invalid
    # Schema-declared sections (currently Playlists) enforce the same bounds the
    # form renders, so a hand-edited YAML cannot save a value the page refuses.
    try:
        from helpers.config_schema import validate_schema_config

        return validate_schema_config(config_data)
    except Exception:
        return None


def save_config(config_data: dict) -> bool:
    """Persist a config dict back to the YAML file and clear the cache.

    Args:
        config_data: Complete configuration dictionary to save.

    Returns:
        True on success, False on failure.
    """
    invalid = _reject_invalid_regexes(config_data)
    if invalid:
        _log_config_error("save_config rejected", _CONFIG_PATH, ValueError(invalid))
        return False
    try:
        os.makedirs(os.path.dirname(_CONFIG_PATH), exist_ok=True)
        with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
            yaml.safe_dump(config_data, f, default_flow_style=False, sort_keys=False)
        clear_config_cache()
        return True
    except Exception as exc:
        # Previously a bare `return False` — a failed save gave the caller no
        # reason at all, so a permissions/disk error looked identical to a
        # validation refusal and nothing appeared in the log.
        _log_config_error("save_config failed", _CONFIG_PATH, exc)
        return False


def save_partial_config(partial_data: dict) -> bool:
    """Merge partial configuration into the existing config and persist.

    Reads the current config from the YAML file (bypassing the in-memory
    cache), deep-merges *partial_data* into it, writes the result back,
    and clears the cache so the next ``get_config()`` call picks it up.

    Args:
        partial_data: A subset of configuration keys to merge in.

    Returns:
        True on success, False on failure.
    """
    try:
        # Read the current on-disk config (or start with an empty dict)
        existing, _ = _read_yaml(_CONFIG_PATH)
        _deep_merge(existing, partial_data)
        os.makedirs(os.path.dirname(_CONFIG_PATH), exist_ok=True)
        with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
            yaml.safe_dump(existing, f, default_flow_style=False, sort_keys=False)
        clear_config_cache()
        return True
    except Exception as exc:
        _log_config_error("save_partial_config failed", _CONFIG_PATH, exc)
        return False


def _log_config_error(message: str, path: str, exc: Exception) -> None:
    """Best-effort error logging for config writes.

    Imported lazily and defensively: config helpers are imported very early
    in startup, potentially before logging is configured, so a failure here
    must never mask the original config error.
    """
    try:
        import structlog
        structlog.get_logger(__name__).warning(
            message,
            config_path=path,
            error=f"{type(exc).__name__}: {exc}",
        )
    except Exception:
        try:
            print(f"[config_helpers] {message} ({path}): {type(exc).__name__}: {exc}")
        except Exception:
            pass


# Minimum candidate score for a Soulseek result to be accepted as a valid match.
# Scores below this threshold trigger fallback queries (e.g. using album_artist).
_SLSKD_MIN_ACCEPT_SCORE = 0.45

# Automatic-search performance tuning: track-length-aware candidate pruning.
# Only the top-N candidates (after length-based prioritisation) receive full
# scoring.  This prevents candidate explosion on popular/ambiguous queries.
_AUTO_SEARCH_TOP_N_CANDIDATES = 50

# Early-acceptance length tolerance: when artist and title match exactly and
# the candidate duration is within this many seconds, the match is accepted
# immediately without scoring the remaining candidates.
_AUTO_SEARCH_EARLY_ACCEPT_LENGTH_TOLERANCE = 2


# Shared constants for orphan-token detection used in both
# _score_soulseek_candidate and _filename_matches_queue_item.
_ORPHAN_AUDIO_EXT_TOKENS = frozenset(
    {"mp3", "flac", "wav", "ogg", "aac", "m4a", "wma", "opus", "aiff"}
)
_ORPHAN_NUM_RE = re.compile(r'^\d{1,4}$')

# Artist names that indicate a compilation/various-artists release.  When both
# the queue item's artist and album_artist are one of these values the
# individual track artist is unknown and any non-empty file artist is accepted
# by the metadata matcher.
_GENERIC_COMPILATION_ARTISTS = frozenset({
    'various artists', 'various artist', 'various', 'va', 'v/a',
    'unknown artist', 'unknown',
    'soundtrack', 'ost',
})

# Strips "feat."/"ft."/"featuring" suffixes from artist strings when building
# fallback search queries so that "KNEECAP feat. Fawzi" becomes "KNEECAP".
_FEAT_SUFFIX_RE = re.compile(
    r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$',
    re.IGNORECASE,
)

# Strip leading disc-track prefixes (e.g. "1-15 - ", "16. ", "07 ") and trailing
# Soulseek UID suffixes (e.g. "_639091010921933965") so that the core title
# and artist can be matched against the cleaned basename.
_TRACK_NUMBER_PREFIX_RE = re.compile(
    r'^(?:\d+-\d+|\d+)\s*[\.\s\-]*\s*',
)
_SOULSEEK_UID_SUFFIX_RE = re.compile(
    r'_\d{12,}$',
)


# Music-directory filesystem index cache (used by check_target_folder_exists)
# so large libraries are not walked repeatedly during batch pre-scans.
_MUSIC_DIR_FILES_CACHE_TTL_SECONDS = 60.0
_music_dir_files_cache: list[str] | None = None
_music_dir_files_cache_ts: float = 0.0

# Downloads-directory file list cache (used by _cleanup_sibling_downloads)
# to avoid repeated recursive walks.
_DOWNLOADS_DIR_FILES_CACHE_TTL_SECONDS = 30.0
_downloads_dir_files_cache: list[str] | None = None
_downloads_dir_files_cache_ts: float = 0.0

# Background pre-scan task tuning
_PRE_SCAN_INTERVAL_SECONDS = 120
_PRE_SCAN_BATCH_SIZE = 50

# Maximum seconds to wait for a Soulseek search to complete.  Polling stops as
# soon as slskd reports is_complete=True, so this is only a safety ceiling for
# searches that never finish (e.g. slskd unreachable mid-search).
_SLSKD_SEARCH_MAX_WAIT_SECONDS = 60

# Reduced maximum wait for fallback queries.  Fallback searches are lower-
# specificity alternatives tried when the primary query found nothing; a
# shorter ceiling limits the worst-case per-track search time.  Kept SHORT
# (20s) — the fallback explosion guard caps queries per track, and each
# fallback waiting 60s still burned 10-60 min/track for un-locatable
# (often pre-release) tracks in the search log.
_SLSKD_FALLBACK_SEARCH_MAX_WAIT_SECONDS = 20


def get_queue_search_tuning() -> dict[str, Any]:
    """Get queue search duration tuning (Config section ``queue``).

    Keys (all under ``queue`` in config.yaml):

    - ``search_max_wait_seconds`` (60): ceiling for the PRIMARY query.
    - ``fallback_search_max_wait_seconds`` (20): ceiling for fallback queries.
    - ``search_empty_abort_seconds`` (30): a search that has streamed ZERO
      results for this long is CANCELLED early instead of being waited out —
      slskd keeps empty searches ``InProgress`` until they time out, and the
      full ceiling on every query is what made a hopeless track burn ~9
      minutes (150s + 20 x 20s).  ``0`` disables the early abort.
    - ``search_empty_shrink_after`` (4): after this many CONSECUTIVE empty
      queries, the remaining queries wait only
      ``search_shrunken_wait_seconds`` — every more-specific variant already
      failed to surface anything, so the tail of the fallback list should not
      burn the full ceiling each.
    - ``search_shrunken_wait_seconds`` (8): the reduced wait once the shrink
      threshold has been reached.
    - ``max_fallback_queries`` (4): how many alternative queries a track may
      issue after the primary. Each is a FULL search with its own wait ceiling,
      so the reported 57s average came from a fixed tail of 8. ``0`` disables
      fallbacks entirely.
    """
    cfg = get_config()
    queue = cfg.get("queue", {}) if isinstance(cfg, dict) else {}
    return {
        "search_max_wait_seconds": int(
            queue.get("search_max_wait_seconds", _SLSKD_SEARCH_MAX_WAIT_SECONDS)
            or _SLSKD_SEARCH_MAX_WAIT_SECONDS
        ),
        "fallback_search_max_wait_seconds": int(
            queue.get("fallback_search_max_wait_seconds", _SLSKD_FALLBACK_SEARCH_MAX_WAIT_SECONDS)
            or _SLSKD_FALLBACK_SEARCH_MAX_WAIT_SECONDS
        ),
        "search_empty_abort_seconds": float(
            queue.get("search_empty_abort_seconds", 30) or 0
        ),
        "search_empty_shrink_after": int(queue.get("search_empty_shrink_after", 4) or 0),
        "search_shrunken_wait_seconds": int(queue.get("search_shrunken_wait_seconds", 8) or 0),
        "max_fallback_queries": int(queue.get("max_fallback_queries", 4) or 0),
    }


# Cached SlskdClient instance — config does not change at runtime so we build
# the object once and reuse it for the lifetime of the process.
_slskd_client_cache = None


def get_metadata_config():
    """Return metadata extraction configuration."""
    return {
        "enabled": True,
        "enable_flac": True,
        "enable_musicbrainz_tags": True,
        "enable_extended_tags": True,
    }


def get_queue_matching_config_legacy() -> dict:
    """Legacy queue matching config getter (deprecated).

    Deprecated: Use get_queue_matching_config_v2() instead.
    """
    cfg = get_config()

    matching = cfg.get("queue_matching", {}) or {}

    return {
        "detect_live_tracks": bool(
            matching.get(
                "detect_live_tracks",
                True,
            )
        ),

        "detect_remix_tracks": bool(
            matching.get(
                "detect_remix_tracks",
                True,
            )
        ),

        "detect_compilations": bool(
            matching.get(
                "detect_compilations",
                True,
            )
        ),

        "title_variant_tokens": set(
            matching.get(
                "title_variant_tokens",
                [
                    "acoustic",
                    "demo",
                    "edit",
                    "instrumental",
                    "intro",
                    "live",
                    "mix",
                    "orchestral",
                    "radio",
                    "remaster",
                    "remastered",
                    "remix",
                    "version",
                ],
            )
        ),

        "soft_variant_tokens": set(
            matching.get(
                "soft_variant_tokens",
                [
                    "version",
                    "edit",
                    "radio",
                ],
            )
        ),

        "compilation_artists": set(
            matching.get(
                "compilation_artists",
                [
                    "various artists",
                    "various artist",
                    "various",
                    "va",
                    "v/a",
                    "unknown artist",
                    "unknown",
                    "soundtrack",
                    "ost",
                ],
            )
        ),
    }


# -----------------------------------------------------------------------------
# Standout / star rating configuration
# -----------------------------------------------------------------------------

# Album RATIO standout defaults (the "shape of popularity" 5★ gate).
#
# These are MULTIPLIERS, not z-scores or raw counts. A z-score measures
# deviation relative to the album's own spread, which SHRINKS on a small flat
# album — so a 3-listener gap on counts of 8..14 looks like a large z-score
# while the numbers are indistinguishable from noise. Ratios are scale-free:
# "is #1 three times the median?" means the same at 100 listeners or 10M.
#
#   1. runner_up — top / #2.      Is #1 separated from its nearest rival?
#   2. median    — top / median.  How far above the album's standard fare?
#   3. floor     — top / bottom.  Total dynamic range of the album.
#
# `min_passed` is how many of the three must hold (default: all three).
# Lower it to require only two — e.g. a live album often has a flat bottom
# (crowd noise on every track) which makes the floor ratio weak even when the
# hit is obvious.
#
# Reference case (Anti-Flag acoustic; counts 14, 13, 13, ~11, 8):
#   runner_up 1.07x (needs 1.5)  median 1.27x (needs 3.0)  floor 1.75x (needs 10)
#   -> fails all three, correctly: no standout on that album.
_DEFAULT_ALBUM_RATIO_STANDOUT: dict[str, float] = {
    "enabled": 1,
    "runner_up_min": 1.5,
    "median_min": 3.0,
    "floor_min": 10.0,
    "min_passed": 3,
    "live_runner_up_min": 1.5,
    "live_median_min": 2.0,
    "live_floor_min": 5.0,
    "live_min_passed": 2,
}

# Live-album rating defaults.
#
# Live releases are rated against the ARTIST's catalogue (artist-z), not
# against their own tracks.  Album-relative z is self-referential: it lets the
# best cut on a mediocre live record score like the best cut on a landmark
# studio album.  Most live tracks sit at negative artist-z and fall naturally
# into the 1-3 bands; genuine singles rise on their own merit.
#
# Album-z acts ONLY as a gate (blocking 4-5★ when a weak-catalogue artist's
# live album merely beats their own low median) and as a promotion path (a
# decisive standout within its own release that is also respectable
# catalogue-wide).  It never lifts a rating on its own.
#
# These are surfaced here so the whole block has sane values with NO config
# file present.  finalise_stage applies its own identical fallbacks per key,
# so a partial user block is merged rather than replacing the lot.
_DEFAULT_LIVE_ALBUM_SCALING: dict[str, Any] = {
    "enabled": True,
    "mode": "artist_and_album",   # artist_and_album | artist_z
    "max_stars": 3,               # ceiling for an ordinary live track
    "artist_z_star5": 1.50,
    "artist_z_star4": 1.00,
    "artist_z_star3": -0.25,
    "artist_z_star2": -1.20,
    "album_z_gate": 2.00,         # gate AND promotion threshold
    "promote_artist_z_min": 0.50,
    "min_catalogue": 8,           # below this, artist-z is noise
    "max_5star_slots": 1,
    "max_4star_slots": 2,
    "track_fraction": 0.60,       # share of live tracks that marks a release
}


# Compilation rating against the artist's ONLINE global catalogue.
#
# A compilation ("Various Artists") groups many credited recording artists
# under one shared folder. Each track must be rated against ITS OWN artist's
# catalogue -- but the local database only knows the songs this library
# happens to own, which for a soundtrack/compilation is often one or two per
# artist. With no local distribution to rank against, a genuinely huge song
# (the artist's global #1) cannot be distinguished from filler.
#
# This block lets the compilation rater consult the artist's catalogue ONLINE
# (Last.fm ``artist.getTopTracks``, ordered by global playcount) and score the
# track by its RANK within it. ``rank_percentile_5star`` is the cut-off: a
# track inside the artist's top 2% worldwide is their signature song.
#
# ``min_local_catalogue`` mirrors the existing thin-catalogue threshold: when
# the local catalogue already has this many usable scores it is trusted and the
# online lookup is skipped, so a well-represented artist's ratings do not
# change.
_DEFAULT_COMPILATION_ONLINE_CATALOGUE: dict[str, Any] = {
    "enabled": 1,
    "min_local_catalogue": 5,
    "rank_percentile_5star": 0.02,
    "rank_percentile_4star": 0.10,
    "rank_percentile_3star": 0.35,
    "rank_percentile_2star": 0.65,
    "min_catalogue_size": 5,
    # Absolute bar a VA compilation's 5★ must ALSO clear. The online
    # artist-catalogue percentile is scale-free, so "#1 of 9 songs" reached 5★
    # at 713 listeners while the album's real hits sat below it. BOTH bars must
    # be cleared (2026-10-27: they used to be alternatives, which made the
    # listener bar unreachable — see the changelog).
    #
    # ⚠️ VA ONLY. A single-artist compilation (greatest hits / covers record)
    # is rated on the artist's own local CAT-Z bands, not the online chart, so
    # these bars are NOT applied to it. Measured on Feuerschwanz "Todsünden":
    # every CAT-Z 5★ candidate sat at 7.6k-25.3k Last.fm listeners and the
    # listener floor demoted all of them to 4★.
    "top_tier_min_score": 55.0,
    "top_tier_min_listeners": 250000,
    # ⭐⭐ THE SAME GUARD ONE TIER DOWN (also VA only). Demoting a 5★ to 4★ on
    # the top-tier bar left tracks with NO popularity evidence holding 4★:
    # measured on "Triple J's Hottest 100 (1996)", Allen Ginsberg's "Ballad of
    # the Skeletons"
    # (final_score 0.0, 26 Last.fm listeners, 0 ListenBrainz listens) was 4★
    # because a scale-free "#1 of N" rank reached 5★ and the gate shaved one
    # tier off. A track clearing neither of these bars drops to the ABSOLUTE
    # ladder instead (a 26-listener track lands on 1★). 0 on both disables it.
    "high_tier_min_score": 45.0,
    "high_tier_min_listeners": 1000,
    # The mirror guard: a track in the compilation's own top band (by the
    # cross-artist raw blend) floors at this many stars, so a heavyweight's
    # deep discography cannot bury their genuine hit. 0 disables it.
    "standout_floor_percentile": 0.10,
    "standout_floor_stars": 4,
}


def get_compilation_online_catalogue_config(config: dict | None = None) -> dict[str, Any]:
    """Return the online-catalogue settings for compilation star rating.

    Merged over the defaults so every key is always present, even with no
    config file (a partial user block overrides only the keys it names).
    """
    cfg = config if isinstance(config, dict) else get_config()
    sd = cfg.get("single_detection", {}) if isinstance(cfg, dict) else {}
    block = sd.get("compilation_online_catalogue") if isinstance(sd, dict) else None

    rules = dict(_DEFAULT_COMPILATION_ONLINE_CATALOGUE)
    if isinstance(block, dict):
        rules.update(block)

    out: dict[str, Any] = {"enabled": 1 if _as_truthy(rules.get("enabled", 1)) else 0}
    for key in (
        "min_local_catalogue",
        "rank_percentile_5star",
        "rank_percentile_4star",
        "rank_percentile_3star",
        "rank_percentile_2star",
        "min_catalogue_size",
        "top_tier_min_score",
        "top_tier_min_listeners",
        "high_tier_min_score",
        "high_tier_min_listeners",
        "standout_floor_percentile",
        "standout_floor_stars",
    ):
        try:
            out[key] = float(rules.get(key, _DEFAULT_COMPILATION_ONLINE_CATALOGUE[key]))
        except (TypeError, ValueError):
            out[key] = float(_DEFAULT_COMPILATION_ONLINE_CATALOGUE[key])
    return out


#: ⭐⭐ ALBUM STAR CURVE — the shape of a rating across ONE release.
#:
#: A star rating is supposed to describe a track's place ON ITS ALBUM, so an
#: album should spread across the 1-5 range instead of collapsing into one or
#: two tiers. Measured on the collection report (4,456 genuine releases): the
#: banded z-score path already produced 3-5 tiers on most albums, but the
#: BOTTOM tier was routinely missing — "d'Artagnan / Felsenfest" had 8 of 20
#: tracks at 2★ and NONE at 1★, because the absolute ladder's lowest band
#: (score < 35) is unreachable for a track that has any listeners at all.
#:
#: The curve assigns the tier from the track's PERCENTILE inside its album, so
#: the shape is guaranteed. The catalog_cap_* keys then stop a weak album's
#: best track from being crowned: a 5★ must ALSO be in the top decile of the
#: artist's whole catalogue. The cap only ever DEMOTES — it never promotes a
#: track the curve did not already put there.
_DEFAULT_ALBUM_STAR_CURVE: dict[str, Any] = {
    # ⚠️ DEFAULT OFF. Enabling this replaces the z-band base tier for every
    # regular album, so shipping it on would silently re-rate the whole
    # library on the next scan. Turn it on from the Config page, then run the
    # Star Rating Resync (which previews every change first).
    "enabled": 0,
    # Within-album percentile needed for each tier (top of the album = 1.0).
    # Tuned tighter than the original 0.80/0.55/0.30/0.12: the first cut put
    # 20% of every album in the 5★ bracket and 45% at 4★+, which reproduced
    # the "nearly the whole upper half of the album is 4★" clustering.
    "curve_5star_percentile": 0.85,
    "curve_4star_percentile": 0.65,
    "curve_3star_percentile": 0.35,
    "curve_2star_percentile": 0.12,
    # Artist-catalogue percentile each tier must ALSO clear. 0 disables a tier's
    # catalogue check.
    "catalogue_cap_5star": 0.85,
    "catalogue_cap_4star": 0.60,
    "catalogue_cap_3star": 0.30,
    "catalogue_cap_2star": 0.10,
    # Absolute Last.fm listener floor for 5★. The catalogue percentile is
    # scale-free, so without a floor a 10-listener track still reaches 5★ by
    # being top-decile of a 10-listener artist (measured: 386 five-star tracks
    # under 10,000 listeners). 0 disables the floor.
    "five_star_min_listeners": 0,
    # Albums with fewer scored tracks than this keep the existing z-band path;
    # a 1-2 track single has no distribution to curve across.
    "min_album_tracks": 3,
}


def get_album_star_curve_config(config: dict | None = None) -> dict[str, Any]:
    """Return the album star-curve settings (``single_detection.album_star_curve``)."""
    cfg = config if isinstance(config, dict) else get_config()
    sd = cfg.get("single_detection", {}) if isinstance(cfg, dict) else {}
    block = sd.get("album_star_curve") if isinstance(sd, dict) else None

    rules = dict(_DEFAULT_ALBUM_STAR_CURVE)
    if isinstance(block, dict):
        rules.update(block)

    out: dict[str, Any] = {"enabled": 1 if _as_truthy(rules.get("enabled", 1)) else 0}
    for key in (
        "curve_5star_percentile",
        "curve_4star_percentile",
        "curve_3star_percentile",
        "curve_2star_percentile",
        "catalogue_cap_5star",
        "catalogue_cap_4star",
        "catalogue_cap_3star",
        "catalogue_cap_2star",
        "five_star_min_listeners",
        "min_album_tracks",
    ):
        try:
            out[key] = float(rules.get(key, _DEFAULT_ALBUM_STAR_CURVE[key]))
        except (TypeError, ValueError):
            out[key] = float(_DEFAULT_ALBUM_STAR_CURVE[key])
    return out


#: ⭐ STAR RESYNC — re-rate from stored data, with NO provider calls.
#:
#: Scoring changes (weights, bands, the album curve above) only reach the
#: library through a scan, and a full scan re-queries Last.fm/ListenBrainz for
#: every track. That is the wrong tool: the popularity inputs are already in
#: the ``tracks`` table, so re-rating is a pure recomputation.
#:
#: This drives the SAME ``post_album_star_ratings`` entry point a scan uses, so
#: every cap, floor, slot limit and genre invalidation still applies — it is
#: not a second rating implementation.
_DEFAULT_STAR_RESYNC: dict[str, Any] = {
    "enabled": 1,
    # Write the new rating into the music file's tags as well as the database.
    "write_file_tags": 1,
    # Push the new rating to Navidrome (Subsonic ``setRating``).
    "sync_navidrome": 1,
    # Albums committed per transaction batch. Larger is faster; smaller keeps
    # the connection pool free under concurrent scans.
    "albums_per_batch": 25,
}


def get_star_resync_config(config: dict | None = None) -> dict[str, Any]:
    """Return the star-resync settings (``single_detection.star_resync``)."""
    cfg = config if isinstance(config, dict) else get_config()
    sd = cfg.get("single_detection", {}) if isinstance(cfg, dict) else {}
    block = sd.get("star_resync") if isinstance(sd, dict) else None

    rules = dict(_DEFAULT_STAR_RESYNC)
    if isinstance(block, dict):
        rules.update(block)

    def _flag(key: str) -> int:
        return 1 if _as_truthy(rules.get(key, _DEFAULT_STAR_RESYNC[key])) else 0

    out: dict[str, Any] = {
        "enabled": _flag("enabled"),
        "write_file_tags": _flag("write_file_tags"),
        "sync_navidrome": _flag("sync_navidrome"),
    }
    try:
        out["albums_per_batch"] = max(1, int(float(rules.get("albums_per_batch", 25))))
    except (TypeError, ValueError):
        out["albums_per_batch"] = 25
    return out


#: ⭐⭐ COMPILATION ABSOLUTE LADDER — the tier a compilation track earns from
#: its own audience, plus whether the artist-catalogue percentile may GRANT a
#: tier or only CAP one.
#:
#: Two measured defects this addresses (861 compilations / 10,408 scored rows):
#:
#: 1. The percentile GRANTS tiers. `_online_catalogue_stars` ranks a track
#:    inside its OWN artist's Last.fm catalogue, so "#1 of 9 songs" reached 5★.
#:    Measured on the collection: stored 5★ tracks exist at **26 listeners**
#:    ("Ballad of the Skeletons") and **60 listeners**. Being the biggest song
#:    of a tiny artist is not a hit. Making the percentile a CAP only means it
#:    can still demote ("this is not even 60th percentile for this artist") but
#:    can never promote a track the absolute evidence does not support.
#:
#: 2. The ladder's bands are unevenly spaced and start too high. The shipped
#:    rungs are 1.5M / 500k / 75k / 10k listeners, i.e. 7.5x, 6.7x, 3.0x apart,
#:    and NOTHING below 10,000 listeners resolves at all. Measured effect: 24%
#:    of compilations collapse to a single tier. Re-spacing to 7.5x throughout
#:    (900k / 120k / 15k / 2k) takes that to 13% and raises distinct tiers per
#:    compilation from 2.33 to 2.54 while leaving cross-album consistency at
#:    98% (the same track still grades the same on every album it appears on —
#:    the property that disqualifies the within-album percentile, which managed
#:    only 39%).
#:
#: ⚠️ DEFAULT OFF. Turning this on changes compilation ratings, so preview with
#: the Star Rating Resync before enabling it.
_DEFAULT_COMPILATION_LADDER: dict[str, Any] = {
    "enabled": 0,
    # Absolute Last.fm reach required for each tier.
    "five_star_listeners": 900000,
    "four_star_listeners": 120000,
    "three_star_listeners": 15000,
    "two_star_listeners": 2000,
    # 1 when the artist-catalogue percentile may only DEMOTE a track. 0 keeps
    # the legacy behaviour where a rank can grant 5★ on its own.
    "catalogue_is_cap_only": 1,
}


def get_compilation_ladder_config(config: dict | None = None) -> dict[str, Any]:
    """Return the compilation absolute-ladder settings."""
    cfg = config if isinstance(config, dict) else get_config()
    sd = cfg.get("single_detection", {}) if isinstance(cfg, dict) else {}
    block = sd.get("compilation_ladder") if isinstance(sd, dict) else None

    rules = dict(_DEFAULT_COMPILATION_LADDER)
    if isinstance(block, dict):
        rules.update(block)

    out: dict[str, Any] = {
        "enabled": 1 if _as_truthy(rules.get("enabled", 0)) else 0,
        "catalogue_is_cap_only": (
            1 if _as_truthy(rules.get("catalogue_is_cap_only", 1)) else 0
        ),
    }
    for key in (
        "five_star_listeners",
        "four_star_listeners",
        "three_star_listeners",
        "two_star_listeners",
    ):
        try:
            out[key] = float(rules.get(key, _DEFAULT_COMPILATION_LADDER[key]))
        except (TypeError, ValueError):
            out[key] = float(_DEFAULT_COMPILATION_LADDER[key])
    return out


def _as_truthy(value: Any) -> bool:
    """Interpret config booleans/ints/strings the way the Config page writes them."""
    if isinstance(value, str):
        return value.strip().casefold() not in ("", "0", "false", "no", "off")
    return bool(value)


#: Songs shorter than ``max_duration_seconds`` are capped at ``max_stars``.
#: A 50-second track is a skit, an interlude or a hidden-track joke — Last.fm
#: and ListenBrainz count these as full "listens", so a short track riding a
#: popular album can out-score the album's real songs on raw play counts and
#: land 4★/5★.  The cap is a FINAL clamp applied after every other star path
#: (era slots, live-album caps, single-driven floors) so nothing restores the
#: rating.  Algorithmic ratings only — a user override or a heart still wins.
_DEFAULT_SHORT_TRACK_STAR_CAP: dict[str, Any] = {
    "enabled": 1,
    "max_duration_seconds": 70.0,
    "max_stars": 2,
}


def get_short_track_star_cap_config(config: dict | None = None) -> dict[str, Any]:
    """Return the short-track star cap settings.

    Reads ``statistics.short_track_star_cap`` keys:
    - ``enabled`` (default True) — master switch
    - ``max_duration_seconds`` (default 70) — tracks shorter than this are capped
    - ``max_stars`` (default 2) — the ceiling applied to those tracks

    Merged over the defaults so every key is always present, even with no
    config file (a partial user block overrides only the keys it names).
    ``0`` disables: a zero duration threshold or a star cap of 0/1 means the
    caller should skip the clamp entirely.
    """
    cfg = config if isinstance(config, dict) else get_config()
    stats = cfg.get("statistics", {}) if isinstance(cfg, dict) else {}
    block = stats.get("short_track_star_cap") if isinstance(stats, dict) else None

    rules = dict(_DEFAULT_SHORT_TRACK_STAR_CAP)
    if isinstance(block, dict):
        rules.update(block)

    out: dict[str, Any] = {"enabled": 1 if _as_truthy(rules.get("enabled", 1)) else 0}

    try:
        out["max_duration_seconds"] = float(
            rules.get("max_duration_seconds", _DEFAULT_SHORT_TRACK_STAR_CAP["max_duration_seconds"]) or 0
        )
    except (TypeError, ValueError):
        out["max_duration_seconds"] = float(_DEFAULT_SHORT_TRACK_STAR_CAP["max_duration_seconds"])

    try:
        out["max_stars"] = int(
            rules.get("max_stars", _DEFAULT_SHORT_TRACK_STAR_CAP["max_stars"]) or 0
        )
    except (TypeError, ValueError):
        out["max_stars"] = int(_DEFAULT_SHORT_TRACK_STAR_CAP["max_stars"])

    return out


def get_standout_config() -> dict[str, Any]:
    """Get standout track detection and star rating configuration.

    Returns:
        Dict containing standout detection thresholds and star rating criteria.

    Default Values:
        - album_zscore_threshold: 0.8 (minimum z-score for standout detection)
        - artist_zscore_threshold: 2.2 (minimum z-score for artist-level outliers)
        - artist_top_percentile: 0.10 (top 10% of artist catalog)
        - artist_min_tracks: 10 (minimum tracks required for artist stats)
        - star_5: {"album_z": 1.0, "artist_z": 1.2, "artist_pct": 0.10}
        - star_4: {"album_z": 0.5, "artist_z": 1.0, "artist_pct": 0.20}
        - star_3: {"album_z": -0.5}
        - star_2: {"album_z": -1.2}
        - star_1: {"album_z": -1.2, "default": True}

    Nested blocks (merged with defaults, passed through to finalise_stage):
        - album_scaling: era rules + era boundary ratios
        - live_album_scaling: live-album artist-z bands, album-z gate,
          promotion threshold, and per-release 5★/4★ slot caps
    """
    cfg = get_config()
    sd_config = cfg.get("single_detection", {})

    defaults = {
        "album_zscore_threshold": 0.8,
        "artist_zscore_threshold": 2.2,
        "artist_top_percentile": 0.10,
        "artist_top_percentile_large": 0.25,
        "artist_catalog_large_threshold": 30,
        "artist_medium_bump_percentile": 0.20,
        "artist_min_tracks": 10,
        "popularity_5star_z_threshold": 2.0,
        "lb_unreliable_5star_threshold": 0.50,
        "listener_5star_z_threshold": 1.0,
        "standout_gap_z": 0.75,
        "star_epsilon_score_points": 0.5,
        "live_4star_requires_single": True,
        # Various-artists compilation guard: a compilation must have a
        # tracklist resembling the candidate release-group before its MBID is
        # bound or its album type adopted.  See
        # album_stage._tracklist_corroborates_release_group.
        "compilation_tracklist_guard": True,
        "compilation_tracklist_floor": 0.6,
        "star_5": {"album_z": 1.0, "artist_z": 1.2, "artist_pct": 0.10},
        "star_4": {"album_z": 0.5, "artist_z": 1.0, "artist_pct": 0.20},
        "star_3": {"album_z": -0.5},
        "star_2": {"album_z": -1.2},
        "star_1": {"album_z": -1.2, "default": True},
    }

    # Merge user config with defaults
    result = defaults.copy()
    for key in ("album_zscore_threshold", "artist_zscore_threshold",
                "artist_top_percentile", "artist_top_percentile_large",
                "artist_catalog_large_threshold",
                "artist_medium_bump_percentile",
                "artist_min_tracks",
                "popularity_5star_z_threshold", "lb_unreliable_5star_threshold",
                "listener_5star_z_threshold",
                "standout_gap_z", "star_epsilon_score_points",
                "live_4star_requires_single",
                "compilation_tracklist_guard", "compilation_tracklist_floor"):
        if key in sd_config:
            result[key] = sd_config[key]

    for star_key in ("star_5", "star_4", "star_3", "star_2", "star_1"):
        if star_key in sd_config and isinstance(sd_config[star_key], dict):
            result.setdefault(star_key, {}).update(sd_config[star_key])

    # The 3-step album scaling model (era rules + boundaries) is not a star
    # tier — pass the whole block through so era gating in finalise_stage
    # honours config.html values.  Without this, every saved era setting
    # (catalog top %, album top N, max 5★ slots, era boundaries) was silently
    # dropped and the scan always used the hardcoded defaults.
    if isinstance(sd_config.get("album_scaling"), dict):
        result["album_scaling"] = sd_config["album_scaling"]

    # Live-album rating rules (artist-z bands, album-z gate, slot caps).
    #
    # Same passthrough requirement as album_scaling above: finalise_stage
    # reads this via ``get_standout_config().get("live_album_scaling")``, so
    # omitting it here means every saved live-album setting is discarded and
    # the scan silently falls back to hardcoded defaults — with the LIVE
    # ALBUM log banner still reporting "source: defaults".
    #
    # Unlike album_scaling, the defaults are merged in rather than the block
    # being passed through raw, so the key is ALWAYS present and correctly
    # populated even with no config file.  A partial user block overrides
    # only the keys it names.
    live_scaling = dict(_DEFAULT_LIVE_ALBUM_SCALING)
    user_live_scaling = sd_config.get("live_album_scaling")
    if isinstance(user_live_scaling, dict):
        live_scaling.update(user_live_scaling)
    result["live_album_scaling"] = live_scaling

    # Album ratio standout gate (the "shape of popularity" 5★ test). Merged
    # the same way as live_album_scaling: always present, partial user block
    # overrides only the keys it names. finalise_stage reads these via
    # ``get_standout_config()["album_ratio_standout"]``.
    ratio_rules = dict(_DEFAULT_ALBUM_RATIO_STANDOUT)
    user_ratio_rules = sd_config.get("album_ratio_standout")
    if isinstance(user_ratio_rules, dict):
        ratio_rules.update(user_ratio_rules)
    result["album_ratio_standout"] = ratio_rules

    return result


# -----------------------------------------------------------------------------
# Tag Writing Configuration
# -----------------------------------------------------------------------------

def get_tagging_config() -> dict[str, Any]:
    """Get file-tag writing policy from the ``tagging`` config block.

    Lets Popularr act as a read-only database scanner / UI when the user
    runs an external tagger (Beets, MusicBrainz Picard) or the music folder
    is on a read-only/network mount:

    ```yaml
    tagging:
      write_tags_to_file: true        # master toggle: touch audio files at all
      defer_file_writes: true         # queue the per-file tag writes so a scan
                                      # does not block on disk I/O
      skip_unchanged_ratings: true    # skip rating tag writes + Navidrome syncs
                                      # when the scan's star rating is unchanged
                                      # (biggest disk-write source in scans)
      write_options:
        ratings_only: false           # only write POPM/RATING, never text frames
        fill_missing_only: false      # only fill frames that are currently empty
        embed_lyrics: false           # write lyrics to USLT/SYLT frames
      preserve_file_timestamps: true  # restore mtime/atime after a write
    ```

    ``defer_file_writes`` exists because a tag write is a read-modify-write of a
    whole audio file (3-4 file passes on a network mount). Run inline, that disk
    I/O dominated the scan's wall clock and made a scan slow enough to block
    another scan from starting. Off restores the previous synchronous behaviour.

    Defaults preserve the legacy behaviour (writes enabled, timestamps
    preserved); the config page exposes all of them.
    """
    cfg = get_config() or {}
    tagging = cfg.get("tagging") or {}
    if not isinstance(tagging, dict):
        tagging = {}
    opts = tagging.get("write_options") or {}
    if not isinstance(opts, dict):
        opts = {}
    try:
        write_enabled = bool(tagging.get("write_tags_to_file", True))
    except Exception:
        write_enabled = True
    return {
        "write_tags_to_file": write_enabled,
        "defer_file_writes": bool(tagging.get("defer_file_writes", True)),
        "skip_unchanged_ratings": bool(tagging.get("skip_unchanged_ratings", True)),
        "sync_album_tags_on_scan": bool(tagging.get("sync_album_tags_on_scan", True)),
        "ratings_only": bool(opts.get("ratings_only", False)),
        "fill_missing_only": bool(opts.get("fill_missing_only", False)),
        "embed_lyrics": bool(opts.get("embed_lyrics", False)),
        "preserve_file_timestamps": bool(tagging.get("preserve_file_timestamps", True)),
    }


# -----------------------------------------------------------------------------
# Metadata Update Configuration
# -----------------------------------------------------------------------------

_DEFAULT_METADATA_UPDATE_FIELDS = {
    "album_name": False,
    "year": False,
    "album_artist": False,
    "genres": False,
    "cover_art": False,
    "lyrics": False,
}

# Valid ``album_name_source`` values.  ``dedupe`` MUST be present: it is the
# repair path that collapses duplicated annotations while PRESERVING the
# edition.  It was previously absent from this allow-list, so a config
# setting ``album_name_source: dedupe`` silently fell through to ``album``
# and stripped the edition instead — the exact opposite of the request, with
# nothing logged to explain it.
_VALID_ALBUM_NAME_SOURCES = ("dedupe", "album", "release", "release_group")


def get_metadata_update_config() -> dict[str, Any]:
    """Get the "Updating Metadata" scan-behaviour config block.

    Controls whether the popularity scan rewrites metadata and, when it
    does, whether the write goes to the DATABASE only or also to the audio
    FILES (``update_on_files`` per field).

    ```yaml
    metadata_update:
      album_name_source: dedupe       # dedupe | album | release_group (release = alias)
      album_name_update_target: db    # db | files
      apply_during_scan: true         # false = recommend instead of applying
      update_on_files:
        album_name: false
        year: false
        album_artist: false
        genres: false
        cover_art: false
        lyrics: false
    ```

    ``album_name_source`` decides what the album name is set to when the
    scan cleans it:
      - ``dedupe`` (default): collapse DUPLICATED annotations while
        PRESERVING the edition ("The Fall of Hearts (tour edition) (tour
        edition)" → "The Fall of Hearts (tour edition)").  This is the
        repair path — it only ever removes an annotation that repeats an
        earlier one, so no distinct annotation can be lost.
      - ``album``: the current album name with trailing edition markers
        stripped ENTIRELY ("Doomsday Machine (reissue) (reissue)" →
        "Doomsday Machine").  Legacy behaviour — this DISCARDS the edition,
        so two pressings of one release collapse to the same name.
      - ``release_group`` (alias ``release``): the MusicBrainz RELEASE-GROUP
        title, i.e. the album's main identity ("Experience"), when a
        confident match exists (falls back to ``dedupe``).

    NOTE: neither value applies the SPECIFIC release/edition title.  A release
    group has many releases, so the edition name ("Experience: Expanded
    (Remixes and B-Sides)") is stored separately on the track as
    ``release_title`` and surfaced as a tagline beneath the album name.  The
    ``release`` spelling is retained because it is persisted in existing
    config.yaml files; it behaves identically to ``release_group``.

    ``album_name_update_target`` decides where the cleaned/renamed album
    name is written:
      - ``db`` (default): update the tracks table only.
      - ``files``: update the tracks table AND rewrite the ALBUM tag on the
        audio files (Navidrome reads file tags, so it then re-serves the new
        name too).

    NOTE: for the ALBUM tag to reach disk BOTH
    ``album_name_update_target: files`` AND ``update_on_files.album_name:
    true`` are required.  With target ``db`` the rename stays in the
    database and Navidrome keeps serving the old name from the file tags.

    ``apply_during_scan`` (default ``true``) decides whether the scan ACTS on
    the MusicBrainz metadata it resolves.  When set to ``false`` the scan does
    not write it; it STASHES the recommendations on the album's track rows
    (``tracks.pending_mb_updates``) instead, so an album or artist page can
    offer them with save/discard.  This is the "recommend, don't apply" mode.
    """
    cfg = get_config() or {}
    block = cfg.get("metadata_update") or {}
    if not isinstance(block, dict):
        block = {}

    source = str(block.get("album_name_source") or "dedupe").strip().lower()
    if source not in _VALID_ALBUM_NAME_SOURCES:
        source = "dedupe"

    target = str(block.get("album_name_update_target") or "db").strip().lower()
    if target not in ("db", "files"):
        target = "db"

    update_on_files = block.get("update_on_files") or {}
    if not isinstance(update_on_files, dict):
        update_on_files = {}

    fields = dict(_DEFAULT_METADATA_UPDATE_FIELDS)
    for key, default in fields.items():
        if key in update_on_files:
            try:
                fields[key] = bool(update_on_files[key])
            except Exception:
                fields[key] = default

    return {
        "album_name_source": source,
        "album_name_update_target": target,
        "update_on_files": fields,
        # ``apply_during_scan`` — when false the scan stops APPLYING MusicBrainz
        # metadata and instead STASHES its recommendations on the track rows
        # (tracks.pending_mb_updates) for the user to save or discard later from
        # the album/artist pages. Defaults to true (existing behaviour), so an
        # existing config.yaml that lacks the key is unaffected.
        "apply_during_scan": (
            _as_truthy(block.get("apply_during_scan"))
            if "apply_during_scan" in block
            else True
        ),
    }


# -----------------------------------------------------------------------------
# Album MBID sanity guard
# -----------------------------------------------------------------------------
# Before an album MusicBrainz ID is trusted, the LOCAL artist/album text is
# compared against the ID's own resolved text.  A stored ID used to be applied
# to every track and every audio file with NO check at all, so one bad ID from
# an errant batch-tagging run could merge two unrelated albums into a single
# release (the reported Metallica / d'Artagnan "66-track super album").
#
#   min_similarity      0.65 keeps legitimate variation matching — edition
#                       markers, "&"/"feat." credits, "Vol. 1" vs "Volume 1",
#                       punctuation and case are normalised away before the
#                       comparison — while rejecting a genuinely different
#                       record.  Lower it only if real albums are refused.
#   allow_disc_folders  an album may span several folders ONLY when every extra
#                       folder is a disc folder ("CD1", "Disc 2") of the same
#                       parent.  Any other multi-folder album is two albums
#                       sharing a name, and the fan-out is refused.
_DEFAULT_ALBUM_MBID_GUARD: dict[str, Any] = {
    "enabled": True,
    "min_similarity": 0.65,
    "allow_disc_folders": True,
}


def get_album_mbid_guard_config() -> dict[str, Any]:
    """Get the album-MBID sanity-guard config block.

    Config section: ``metadata_update.album_mbid_guard`` in config.yaml

    ```yaml
    metadata_update:
      album_mbid_guard:
        enabled: true
        min_similarity: 0.65
        allow_disc_folders: true
    ```

    Merged the same way as every other nested block: the block is ALWAYS
    present and a partial user block overrides only the keys it names, so a
    value saved on the Config page can never silently revert to a default.
    """
    cfg = get_config() or {}
    block = (cfg.get("metadata_update") or {}).get("album_mbid_guard")

    guard = dict(_DEFAULT_ALBUM_MBID_GUARD)
    if isinstance(block, dict):
        if "enabled" in block:
            try:
                guard["enabled"] = bool(block.get("enabled"))
            except Exception:
                pass
        if "allow_disc_folders" in block:
            try:
                guard["allow_disc_folders"] = bool(block.get("allow_disc_folders"))
            except Exception:
                pass
        try:
            value = float(block.get("min_similarity"))
        except (TypeError, ValueError):
            value = None
        if value is not None:
            # Clamp to a sane band: 0 would disable the guard silently, and
            # anything above 1 could never match.
            guard["min_similarity"] = max(0.05, min(1.0, value))
    return guard


# -----------------------------------------------------------------------------
# Playlist Configuration
# -----------------------------------------------------------------------------

#: How many MUSICAL genres are written onto a track's metadata.
#:
#: FOUR, raised from three. The selection pipeline now takes a wider candidate
#: POOL (``genres.selection.selection_pool``, default 6), applies the cleanup
#: rules (outlier rejection, metal-over-rock, redundant parents/ancestors) and
#: only then trims to this final count — so the extra slot is filled by a genre
#: that survived every rule rather than by whatever happened to rank fourth.
#: Each position still has to earn its place via its confidence and relative
#: floors, so a weakly-supported genre never fills it.
#:
#: Filter markers — Cover / Live / Acoustic / Remaster / Christmas / Holiday —
#: are appended ON TOP of these and never consume one of the slots, so the
#: stored list can be longer than this number.
GENRE_TRACK_LIMIT_DEFAULT = 4


def get_genre_track_limit() -> int:
    """How many MUSICAL genres to write onto one track (default 4).

    Config section: ``genres`` → ``max_genres_per_track``.

    Falls back to ``genres.selection.max_genres`` (the selection engine's own
    position limit, also default 4) so an install that already tuned that value
    does not have to set two keys, then to :data:`GENRE_TRACK_LIMIT_DEFAULT`.

    ⚠️ Clamped to 1..10. A nonsense value must not silently narrow every track
    to one genre or blow the tag frame up.
    """
    cfg = get_config() or {}
    genres = cfg.get("genres") or {}
    if not isinstance(genres, dict):
        genres = {}

    for key, container in (("max_genres_per_track", genres),):
        if key in container:
            try:
                return max(1, min(10, int(container[key])))
            except (TypeError, ValueError):
                pass

    selection = genres.get("selection") or {}
    if isinstance(selection, dict) and "max_genres" in selection:
        try:
            return max(1, min(10, int(selection["max_genres"])))
        except (TypeError, ValueError):
            pass

    return GENRE_TRACK_LIMIT_DEFAULT


def get_playlist_shuffle_config() -> dict[str, Any]:
    """Weekly rotation of a generated playlist's ORDER.

    Config section: ``playlists`` → ``weekly_shuffle_enabled`` (master switch)
    plus one switch per playlist FAMILY under ``shuffle_scopes``.

    The rotation is applied AFTER the playlist has been ranked and capped, so
    it changes the ORDER ONLY — the same tracks, in a different sequence, once
    per ISO week. That distinction is what keeps the sync quiet: membership
    changes still drive an immediate rewrite, while the order only moves when
    the week rolls over.

    ⭐ WHY THE PER-FAMILY SWITCHES EXIST. Rotation means opposite things to the
    two playlist families:

    * a **Top Tracks** playlist is a *shopping list* — a chart of what is
      hottest right now. A chart that always reads in the same order goes stale
      even when nothing about the music changed, so it rotates.
    * an **Essential Collection** is a *ranked best-of for one artist* — the
      whole point is that track 1 is their strongest and track 50 their
      weakest. Rotating it destroys the only information it carries, so it does
      NOT rotate by default.

    A single global switch could not express that: turning rotation on to keep
    the genre charts fresh also scrambled every artist's best-of.
    """
    cfg = get_config() or {}
    playlists = cfg.get("playlists") or {}
    if not isinstance(playlists, dict):
        playlists = {}
    return {
        "enabled": bool(playlists.get("weekly_shuffle_enabled", True)),
        "scopes": {
            # A chart: rotates by default.
            "genre_top_tracks": bool(playlists.get("weekly_shuffle_genre_top_tracks", True)),
            # A "what's new" discovery feed: rotates by default.
            "new_music": bool(playlists.get("weekly_shuffle_new_music", True)),
            # A ranked best-of: ORDER IS THE POINT, so it stays put.
            "essential": bool(playlists.get("weekly_shuffle_essential", False)),
        },
    }


# -----------------------------------------------------------------------------
# Final Genres + genre-playlist selection policy
# (documentation/genre-playlist-selection-spec.md §1)
# -----------------------------------------------------------------------------
#
# ⭐ NEW KEYS ARE MAPPED ONTO THEIR EXISTING EQUIVALENTS, NEVER DUPLICATED.
#
# The specification names a ``genres.*``/``playlists.*`` block with its own
# defaults. Several of those values ALREADY exist under the older flat
# ``playlists.genre_playlists_*`` names, and an install that tuned them must not
# silently lose its tuning to a spec default. The order is therefore:
#
#   1. the NEW key, when the user has actually written it;
#   2. the EXISTING equivalent, when it is present;
#   3. the SPEC default.
#
# The getters below are the single place that precedence is implemented, so the
# playlist builders, the resync and the config page cannot disagree.

#: ``genres.selection.max_genres`` — how many MUSICAL genres a track may keep.
FINAL_GENRES_MAX_DEFAULT = 3

#: ``genres.tags.order`` — the order appended tags are written in (§2.7).
FINAL_GENRE_TAG_ORDER: tuple[str, ...] = (
    "Cover", "Live", "Acoustic", "Remix", "Christmas", "Soundtrack", "Comedy",
)

#: ``genres.tags.aliases`` — provider spellings that are TAGS, not music, and
#: the token each one collapses to. ``None`` means "drop the value entirely"
#: (``comedy rock`` is neither a tag nor a music genre worth keeping).
FINAL_GENRE_TAG_ALIASES: dict[str, str | None] = {
    "holiday": "Christmas",
    "holiday music": "Christmas",
    "christmas music": "Christmas",
    "xmas": "Christmas",
    "live recording": "Live",
    "remixed": "Remix",
    "ost": "Soundtrack",
    "comedy rock": None,
}

#: ``genres.fallback`` — what to use when a track has no music genre of its own.
FINAL_GENRES_FALLBACK_DEFAULT: dict[str, Any] = {
    "order": ["album", "artist"],
    "album_min_share": 0.5,
    "artist_top_n": 3,
}

#: ``genres.synonyms`` — the specification's canonical spellings. Merged UNDER
#: the existing ``get_genre_synonyms()`` so a user mapping still wins.
FINAL_GENRES_SYNONYM_DEFAULTS: dict[str, str] = {
    "hip hop": "Hip-Hop",
    "hip-hop": "Hip-Hop",
    "britpop": "Brit Pop",
    "synth-pop": "Synthpop",
    "synth pop": "Synthpop",
    "rock and roll": "Rock & Roll",
    "children's music": "Children's Music",
    "hardcore hip hop": "Hardcore Hip-Hop",
}

#: ``genres.parent_overrides`` — genres whose FAMILY is decided by another genre.
FINAL_GENRES_PARENT_OVERRIDES: dict[str, str] = {
    "Post-Punk": "Alternative Rock",
    "Post-Punk Revival": "Alternative Rock",
    "Dance-Punk": "Alternative Rock",
    "Punk Blues": "Blues Rock",
    "Coldwave": "Alternative Rock",
    "Gothic Rock": "Alternative Rock",
}

#: ``playlists.dedupe`` — duplicate-merge policy (§6).
PLAYLIST_DEDUPE_DEFAULT: dict[str, Any] = {
    "enabled": True,
    "key": ["artist_normalised", "title_normalised"],
    "strip_title_qualifiers": [
        "remaster", "remastered", "radio edit", "radio mix", "single version",
        "album version", "deluxe", "edition", "extended", "expanded", "edited",
        "mono", "stereo", "explicit", "clean", "bonus track", r"\d{4} mix",
    ],
    "keep_separate_tags": ["Live", "Acoustic", "Remix"],
    # ⭐ §6's PROSE HAS A STEP §1's LIST OMITS: "then original studio over
    # compilation/Greatest Hits/Best of/soundtrack". Without it a 5★
    # greatest-hits copy can beat the 3★ album original on the star step alone,
    # which is the "wrong version" complaint the rule exists to settle.
    "canonical_preference": [
        "non_live", "studio", "highest_stars", "highest_final_score",
    ],
}

#: The spec's own defaults per playlist kind (§1).
GENRE_PLAYLIST_DEFAULTS: dict[str, Any] = {
    "min_tracks": 75,
    "delete_below": 60,
    "max_tracks": 300,
    "allowed_stars": [5, 4],
    "max_per_artist": 5,
    "match_genres_considered": 3,
    "exclude_tags": ["Christmas", "Live"],
    "order_mode": "random",
}

COVER_PLAYLIST_DEFAULTS: dict[str, Any] = {
    "min_tracks": 50,
    "max_tracks": 150,
    "allowed_stars": [5, 4],
    "max_per_artist": 5,
    "require_tags": ["Cover"],
    "exclude_tags": ["Christmas"],
    "order_mode": "random",
}

CHRISTMAS_PLAYLIST_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "min_tracks": 50,
    "max_tracks": 150,
    "allowed_stars": [5, 4, 3],
    "max_per_artist": 10,
    "require_tags": ["Christmas"],
    "order_mode": "random",
}

TOP_CHRISTMAS_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "name": "Top Christmas",
    "max_tracks": 150,
}


def _cfg_block(container: Any, key: str) -> dict[str, Any]:
    """A nested config mapping, or ``{}``.

    A hand-edited ``genres.genre: true`` must not raise on ``.get`` — the same
    defensive rule the rest of this module uses for YAML-typed slips.
    """
    if not isinstance(container, dict):
        return {}
    value = container.get(key)
    return value if isinstance(value, dict) else {}


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_or(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _flag(value: Any, default: bool) -> bool:
    """A YAML/UI boolean, accepting the string spellings a config page writes."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().casefold()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _int_list(value: Any, default: list[Any]) -> list[Any]:
    """A list-valued config key, or the default when it is not a list."""
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str) and value.strip():
        return [part.strip() for part in value.split(",") if part.strip()]
    return list(default)


def _str_map(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        str(k).strip(): (None if v is None else str(v).strip())
        for k, v in value.items()
        if str(k).strip()
    }


def get_genre_family_config(config: dict | None = None) -> dict[str, Any]:
    """Family classification inputs (§3): ``genres.parent_overrides``.

    Read from ``genres.parent_overrides``, falling back to the same block under
    ``genres.selection`` (where a first cut of this feature put it) and then to
    the specification's shipped list.
    """
    cfg = config if isinstance(config, dict) else (get_config() or {})
    genres = _cfg_block(cfg, "genres")
    overrides = _str_map(genres.get("parent_overrides")) or _str_map(
        _cfg_block(genres, "selection").get("parent_overrides")
    )
    return {"parent_overrides": overrides or dict(FINAL_GENRES_PARENT_OVERRIDES)}


def get_final_genres_config(config: dict | None = None) -> dict[str, Any]:
    """The FINAL GENRES write policy (§1 ``genres.selection`` / ``tags`` /
    ``fallback`` / ``synonyms`` / ``parent_overrides``).

    Returns::

        {
          "max_genres": 3,                    # musical genres, never tags
          "remove_generic_parents": True,
          "enforce_on_write": True,           # validate before persisting
          "tag_order": [...], "tag_aliases": {...},
          "fallback": {"order": [...], "album_min_share": .5, "artist_top_n": 3},
          "synonyms": {...}, "parent_overrides": {...},
        }

    ``max_genres`` mirrors :func:`get_genre_track_limit`, which already reads
    ``genres.max_genres_per_track`` then ``genres.selection.max_genres`` — so a
    value tuned in either place applies to the write path too.
    """
    cfg = config if isinstance(config, dict) else (get_config() or {})
    genres = _cfg_block(cfg, "genres")
    selection = _cfg_block(genres, "selection")
    tags = _cfg_block(genres, "tags")
    fallback = _cfg_block(genres, "fallback")
    selection_cfg = get_genre_selection_config() if not isinstance(config, dict) else {}

    max_genres = selection.get("max_genres")
    if max_genres is None:
        max_genres = genres.get("max_genres_per_track")
    # ⚠️ THE SPEC DEFAULT IS 3, NOT THE ENGINE'S CODE DEFAULT. The selection
    # engine's own ``max_genres`` default (4) is a tuning constant of the
    # scoring pipeline; the written Final Genre list is capped at 3 by the
    # specification, and a track that already holds a configured value keeps it.
    if max_genres is None:
        max_genres = FINAL_GENRES_MAX_DEFAULT

    synonyms = dict(FINAL_GENRES_SYNONYM_DEFAULTS)
    try:
        synonyms.update(get_genre_synonyms() or {})
    except Exception:
        pass
    synonyms.update(_str_map(genres.get("synonyms")))

    fallback_order = [
        str(v).strip().lower()
        for v in _int_list(fallback.get("order"), FINAL_GENRES_FALLBACK_DEFAULT["order"])
        if str(v).strip()
    ]

    return {
        "max_genres": max(1, min(10, _int_or(max_genres, FINAL_GENRES_MAX_DEFAULT))),
        "remove_generic_parents": _flag(
            selection.get("remove_generic_parents", selection_cfg.get("remove_generic_parents")),
            True,
        ),
        "enforce_on_write": _flag(selection.get("enforce_on_write"), True),
        # The stored ``tracks.genres`` separator. Defaults to the project's
        # comma form; the specification's example uses the ID3 semicolon form
        # ("Heavy Metal; Progressive Metal; Cover"), which is honoured when this
        # is set to "; ".
        "value_separator": str(
            selection.get("value_separator") or ", "
        ),
        "tag_order": [
            str(v).strip()
            for v in _int_list(tags.get("order"), list(FINAL_GENRE_TAG_ORDER))
            if str(v).strip()
        ] or list(FINAL_GENRE_TAG_ORDER),
        "tag_aliases": {
            **FINAL_GENRE_TAG_ALIASES,
            **_str_map(tags.get("aliases")),
        },
        "fallback": {
            "order": [
                str(v).strip().lower()
                for v in _int_list(
                    fallback.get("order"), list(FINAL_GENRES_FALLBACK_DEFAULT["order"])
                )
                if str(v).strip()
            ] or list(fallback_order or FINAL_GENRES_FALLBACK_DEFAULT["order"]),
            "album_min_share": max(
                0.0,
                min(
                    1.0,
                    _float_or(
                        fallback.get("album_min_share"),
                        float(FINAL_GENRES_FALLBACK_DEFAULT["album_min_share"]),
                    ),
                ),
            ),
            "artist_top_n": max(
                1,
                _int_or(
                    fallback.get("artist_top_n"),
                    int(FINAL_GENRES_FALLBACK_DEFAULT["artist_top_n"]),
                ),
            ),
        },
        "synonyms": synonyms,
        "parent_overrides": get_genre_family_config(cfg)["parent_overrides"],
    }


def get_genre_playlist_policy_config(config: dict | None = None) -> dict[str, Any]:
    """Eligibility/selection/ordering policy for the generated playlists (§1).

    Returns ``{"excluded_artists", "dedupe", "genre", "cover", "christmas",
    "shuffle"}`` with the new keys MAPPED onto their existing equivalents:

    ================================  ==========================================
    new key                           existing equivalent (used when present)
    ================================  ==========================================
    ``genre.min_tracks``              ``genre_playlists_create_threshold``
    ``genre.delete_below``            ``genre_playlists_delete_threshold``
    ``genre.max_tracks``              ``genre_playlists_max_tracks``
    ``genre.allowed_stars``           ``genre_playlists_min_stars`` .. 5
    ``genre.max_per_artist``          ``genre_playlists_max_per_artist``
    ``genre.match_genres_considered`` ``genre_playlists_max_genres``
    ``genre.order_mode``              ``playlist_order_mode``
    ``cover.min_tracks``              ``covers_genre_playlists_min_tracks``
    ``cover.max_tracks``              ``covers_genre_playlists_max_tracks``
    ``christmas.max_per_artist``      ``genre_playlists_max_per_artist``
    ``shuffle.interleave_artists``    ``playlist_interleave_artists``
    ================================  ==========================================
    """
    cfg = config if isinstance(config, dict) else (get_config() or {})
    playlists = _cfg_block(cfg, "playlists")

    genre_block = _cfg_block(playlists, "genre")
    cover_block = _cfg_block(playlists, "cover")
    christmas_block = _cfg_block(playlists, "christmas")
    top_christmas_block = _cfg_block(christmas_block, "top_christmas")
    dedupe_block = _cfg_block(playlists, "dedupe")
    shuffle_block = _cfg_block(playlists, "shuffle")

    genre = dict(GENRE_PLAYLIST_DEFAULTS)
    genre["min_tracks"] = max(
        1,
        _int_or(
            genre_block.get("min_tracks"),
            _int_or(playlists.get("genre_playlists_create_threshold"), GENRE_PLAYLIST_DEFAULTS["min_tracks"]),
        ),
    )
    genre["delete_below"] = max(
        1,
        _int_or(
            genre_block.get("delete_below"),
            _int_or(playlists.get("genre_playlists_delete_threshold"), GENRE_PLAYLIST_DEFAULTS["delete_below"]),
        ),
    )
    genre["max_tracks"] = max(
        0,
        _int_or(
            genre_block.get("max_tracks"),
            _int_or(playlists.get("genre_playlists_max_tracks"), GENRE_PLAYLIST_DEFAULTS["max_tracks"]),
        ),
    )
    genre["max_per_artist"] = max(
        0,
        _int_or(
            genre_block.get("max_per_artist"),
            _int_or(playlists.get("genre_playlists_max_per_artist"), GENRE_PLAYLIST_DEFAULTS["max_per_artist"]),
        ),
    )
    genre["match_genres_considered"] = max(
        1,
        _int_or(
            genre_block.get("match_genres_considered"),
            _int_or(playlists.get("genre_playlists_max_genres"), GENRE_PLAYLIST_DEFAULTS["match_genres_considered"]),
        ),
    )
    if "allowed_stars" in genre_block:
        genre["allowed_stars"] = sorted(
            {int(v) for v in _int_list(genre_block.get("allowed_stars"), [5, 4]) if str(v).strip().isdigit() and 1 <= int(v) <= 5},
            reverse=True,
        ) or [5, 4]
    else:
        # The existing equivalent is a FLOOR ("minimum stars"), so it expands to
        # every tier at or above it — which is the same membership.
        floor = max(1, min(5, _int_or(playlists.get("genre_playlists_min_stars"), 4)))
        genre["allowed_stars"] = [s for s in (5, 4, 3, 2, 1) if s >= floor]
    genre["exclude_tags"] = [
        str(v).strip() for v in _int_list(genre_block.get("exclude_tags"), ["Christmas", "Live"]) if str(v).strip()
    ]
    genre["order_mode"] = str(
        genre_block.get("order_mode")
        or playlists.get("playlist_order_mode")
        or GENRE_PLAYLIST_DEFAULTS["order_mode"]
    ).strip().lower()

    cover = dict(COVER_PLAYLIST_DEFAULTS)
    cover["enabled"] = _flag(
        cover_block.get("enabled", playlists.get("covers_genre_playlists_enabled")), False
    )
    cover["min_tracks"] = max(
        1,
        _int_or(
            cover_block.get("min_tracks"),
            _int_or(playlists.get("covers_genre_playlists_min_tracks"), COVER_PLAYLIST_DEFAULTS["min_tracks"]),
        ),
    )
    cover["max_tracks"] = max(
        0,
        _int_or(
            cover_block.get("max_tracks"),
            _int_or(playlists.get("covers_genre_playlists_max_tracks"), COVER_PLAYLIST_DEFAULTS["max_tracks"]),
        ),
    )
    cover["allowed_stars"] = sorted(
        {int(v) for v in _int_list(cover_block.get("allowed_stars"), [5, 4]) if str(v).strip().isdigit() and 1 <= int(v) <= 5},
        reverse=True,
    ) or [5, 4]
    cover["max_per_artist"] = max(
        0,
        _int_or(cover_block.get("max_per_artist"), COVER_PLAYLIST_DEFAULTS["max_per_artist"]),
    )
    cover["require_tags"] = [
        str(v).strip() for v in _int_list(cover_block.get("require_tags"), ["Cover"]) if str(v).strip()
    ]
    cover["exclude_tags"] = [
        str(v).strip() for v in _int_list(cover_block.get("exclude_tags"), ["Christmas"]) if str(v).strip()
    ]
    cover["order_mode"] = str(cover_block.get("order_mode") or "random").strip().lower()
    cover["name_template"] = str(
        playlists.get("covers_genre_playlists_name_template") or "{genre} - Great Covers"
    )
    cover["selection"] = normalise_main_genre_selection(
        playlists.get("covers_genre_playlists_genres")
    )

    christmas = dict(CHRISTMAS_PLAYLIST_DEFAULTS)
    christmas["enabled"] = _flag(christmas_block.get("enabled"), True)
    christmas["min_tracks"] = max(
        1, _int_or(christmas_block.get("min_tracks"), CHRISTMAS_PLAYLIST_DEFAULTS["min_tracks"])
    )
    christmas["max_tracks"] = max(
        0, _int_or(christmas_block.get("max_tracks"), CHRISTMAS_PLAYLIST_DEFAULTS["max_tracks"])
    )
    christmas["allowed_stars"] = sorted(
        {int(v) for v in _int_list(christmas_block.get("allowed_stars"), [5, 4, 3]) if str(v).strip().isdigit() and 1 <= int(v) <= 5},
        reverse=True,
    ) or [5, 4, 3]
    christmas["max_per_artist"] = max(
        0,
        _int_or(
            christmas_block.get("max_per_artist"),
            _int_or(playlists.get("genre_playlists_max_per_artist"), CHRISTMAS_PLAYLIST_DEFAULTS["max_per_artist"]),
        ),
    )
    christmas["require_tags"] = [
        str(v).strip() for v in _int_list(christmas_block.get("require_tags"), ["Christmas"]) if str(v).strip()
    ]
    christmas["order_mode"] = str(christmas_block.get("order_mode") or "random").strip().lower()
    christmas["name_template"] = str(christmas_block.get("name_template") or "{family} Christmas")
    christmas["top_christmas"] = {
        "enabled": _flag(top_christmas_block.get("enabled"), True),
        "name": str(top_christmas_block.get("name") or TOP_CHRISTMAS_DEFAULTS["name"]).strip()
        or str(TOP_CHRISTMAS_DEFAULTS["name"]),
        "max_tracks": max(
            0,
            _int_or(
                top_christmas_block.get("max_tracks"), int(TOP_CHRISTMAS_DEFAULTS["max_tracks"])
            ),
        ),
    }

    dedupe = {
        "enabled": _flag(dedupe_block.get("enabled"), True),
        "key": [str(v).strip() for v in _int_list(dedupe_block.get("key"), list(PLAYLIST_DEDUPE_DEFAULT["key"])) if str(v).strip()]
        or list(PLAYLIST_DEDUPE_DEFAULT["key"]),
        "strip_title_qualifiers": [
            str(v) for v in _int_list(
                dedupe_block.get("strip_title_qualifiers"),
                list(PLAYLIST_DEDUPE_DEFAULT["strip_title_qualifiers"]),
            )
        ],
        "keep_separate_tags": [
            str(v).strip()
            for v in _int_list(
                dedupe_block.get("keep_separate_tags"),
                list(PLAYLIST_DEDUPE_DEFAULT["keep_separate_tags"]),
            )
            if str(v).strip()
        ],
        "canonical_preference": [
            str(v).strip()
            for v in _int_list(
                dedupe_block.get("canonical_preference"),
                list(PLAYLIST_DEDUPE_DEFAULT["canonical_preference"]),
            )
            if str(v).strip()
        ],
    }

    shuffle_cfg = get_playlist_shuffle_config() if not isinstance(config, dict) else {}
    shuffle = {
        "interleave_artists": _flag(
            shuffle_block.get("interleave_artists", playlists.get("playlist_interleave_artists")),
            True,
        ),
        "reshuffle": str(shuffle_block.get("reshuffle") or "weekly").strip().lower(),
        "enabled": _flag(
            shuffle_block.get("enabled", shuffle_cfg.get("enabled")), True
        ),
    }

    excluded = playlists.get("excluded_artists")
    if isinstance(excluded, dict):
        excluded = list(excluded.keys())
    if isinstance(excluded, str):
        excluded = [excluded]
    if not isinstance(excluded, (list, tuple, set, frozenset)):
        excluded = []

    return {
        "excluded_artists": [str(v).strip() for v in excluded if str(v).strip()],
        "dedupe": dedupe,
        "genre": genre,
        "cover": cover,
        "christmas": christmas,
        "shuffle": shuffle,
    }


#: ⚠️ REMOVED: ``get_genre_exclusion_config`` and ``DEFAULT_METAL_EXCLUDED_FROM``.
#:
#: The "Genre Exclusions" settings (config section
#: ``playlists.genre_exclusions``) were removed at the collection's request.
#:
#: They judged a track's "identity" from its SOURCE columns
#: (``_track_own_genre_tokens``: ``lastfm_tags``, ``musicbrainz_genres``, …) and
#: never from the cleaned ``genres`` value — the same stale-source defect that
#: had already been fixed for POOLING. Once Final Genres were arbitrated per
#: track (rock/metal mutually exclusive), that made the feature:
#:
#:   1. REDUNDANT — a track whose final genres say "Alternative Metal" cannot
#:      pool into "Alternative Rock" anyway, so nothing was left to exclude; and
#:   2. HARMFUL — a track correctly tagged "Alternative Rock" but carrying a
#:      stale "Nu Metal" source tag was judged metal and removed from the rock
#:      playlist.
#:
#: Playlists now pool purely from Final Genres. An existing
#: ``playlists.genre_exclusions`` block in config.yaml is ignored.


#: Main genres a fresh installs' per-genre Great Covers playlists cover.
_COVERS_GENRE_DEFAULT_SELECTION: tuple[str, ...] = ("rock", "pop", "punk", "metal")


def normalise_main_genre_selection(raw: Any) -> list[str]:
    """Canonical main-genre ids from a config list or comma-separated string.

    ``None`` (key absent) means the default selection. An explicit empty list is
    a real choice — no per-genre playlists — and stays empty.
    """
    if raw is None:
        return list(_COVERS_GENRE_DEFAULT_SELECTION)
    if isinstance(raw, str):
        raw = re.split(r"[,;|]+", raw)
    if not isinstance(raw, (list, tuple, set)):
        return list(_COVERS_GENRE_DEFAULT_SELECTION)
    out: list[str] = []
    for value in raw:
        text = str(value or "").strip()
        if not text:
            continue
        # Resolve through the vocabulary so aliases ("R&B") and even a
        # hand-written subgenre ("Nu Metal") become the MAIN genre id. The
        # Config page only offers roots, but a hand-edited YAML need not.
        key = ""
        try:
            from services.playlists.main_genres import classify_main_genre

            resolved = classify_main_genre([text])
            if resolved:
                key = str(resolved.get("id") or "")
        except Exception:
            key = ""
        if not key:
            key = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")
        if key and key not in out:
            out.append(key)
    return out


def get_playlists_config() -> dict[str, Any]:
    """Get playlist generation settings.

    Config section: ``playlists`` in config.yaml

    Returns:
        Dict of playlist toggles, name templates and size limits.

    Default Values:
        - essential_playlists_enabled: True
        - essential_max_tracks: 50
        - essential_name_template: "{artist} - Essential Collection"
        - essential_include_featured: True
        - genre_playlists_enabled: True
        - genre_playlists_delete_enabled: True
        - genre_playlists_name_template: "{genre} - Top Tracks"
        - genre_playlists_min_stars: 4
        - genre_playlists_max_genres: 3
        - genre_playlists_create_threshold: 100
        - genre_playlists_delete_threshold: 80
        - genre_playlists_max_tracks: 300
        - covers_genre_playlists_enabled: False
        - covers_genre_playlists_name_template: "{genre} - Great Covers"
        - covers_genre_playlists_genres: ["rock", "pop", "punk", "metal"]
        - covers_genre_playlists_min_tracks: 12
        - covers_genre_playlists_max_tracks: 100
        - new_music_playlist_enabled: True
        - exclude_christmas_from_playlists: True
        - christmas_playlist_marker: "christmas"

    NOTE: ``genre_playlists_max_tracks`` (300) is deliberately larger than
    ``genre_playlists_create_threshold`` (100).  A genre with between 100 and
    300 qualifying tracks therefore yields a playlist containing its ENTIRE
    qualifying pool rather than a curated top slice.  Lower the max, or raise
    the create threshold, if you want every genre playlist to be a selection.
    Set it to ``0`` for NO cap (every qualifying track is included).

    NOTE: ``exclude_christmas_from_playlists`` keeps Christmas music out of every
    generated playlist EXCEPT those whose name contains
    ``christmas_playlist_marker`` (default "christmas"), which is what lets the
    "Christmas - Top Tracks" / "Christmas Pop - Top Tracks" playlists exist
    while ordinary genre, Essential and New Music playlists stay seasonal-free.

    NOTE: ``playlists.genre_exclusions`` is no longer read. The Genre Exclusions
    feature was removed — playlists pool purely from Final Genres, which are
    arbitrated per track so a rock and a metal classification never co-exist.
    An old config.yaml may still carry the block; it is ignored and dropped on
    the next save.
    """
    cfg = get_config() or {}
    p = cfg.get("playlists") or {}
    if not isinstance(p, dict):
        p = {}
    # 0 must survive as 0 ("no cap") — the old ``int(... or 300)`` turned a
    # configured 0 back into 300, so the documented no-cap option could never
    # be expressed. Mirrors ``_resolve_genre_max_tracks`` in finalise_stage.
    try:
        _genre_max_tracks = int(p.get("genre_playlists_max_tracks", 300))
    except (TypeError, ValueError):
        _genre_max_tracks = 300
    try:
        _decade_max_tracks = int(p.get("decade_playlists_max_tracks", 200))
    except (TypeError, ValueError):
        _decade_max_tracks = 200
    try:
        _mood_max_tracks = int(p.get("mood_playlists_max_tracks", 150))
    except (TypeError, ValueError):
        _mood_max_tracks = 150
    try:
        # 4, matching ``finalise_stage._resolve_max_per_artist`` and the Config
        # page. The collection's rule is a 3-or-4 track cap; 25 was so high it
        # behaved like "no cap".
        _max_per_artist = int(p.get("genre_playlists_max_per_artist", 4))
    except (TypeError, ValueError):
        _max_per_artist = 4
    return {
        "essential_playlists_enabled": bool(p.get("essential_playlists_enabled", True)),
        "essential_max_tracks": max(1, int(p.get("essential_max_tracks", 50) or 50)),
        "essential_name_template": str(
            p.get("essential_name_template") or "{artist} - Essential Collection"
        ),
        "essential_include_featured": bool(p.get("essential_include_featured", True)),
        # ── Essential Vocalist Collections ────────────────────────────────
        # Cross-project vocalist best-ofs (a vocalist's own project plus guest
        # appearances on other artists' releases). Defaults are the requirements:
        # 15 distinct 4–5★ recordings, 4 release groups, cross-project depth and
        # a meaningful share outside the dominant project.
        "essential_vocalists_enabled": _as_truthy(
            p.get("essential_vocalists_enabled", True)
        ),
        "essential_vocalists_name_template": str(
            p.get("essential_vocalists_name_template")
            or "{artist} - Essential Vocalist Collection"
        ),
        "essential_vocalists_include_featured": _as_truthy(
            p.get("essential_vocalists_include_featured", True)
        ),
        "essential_vocalists_min_tracks": max(
            1, int(p.get("essential_vocalists_min_tracks", 15) or 15)
        ),
        "essential_vocalists_min_release_groups": max(
            1, int(p.get("essential_vocalists_min_release_groups", 4) or 4)
        ),
        "essential_vocalists_min_projects_with_five": max(
            1, int(p.get("essential_vocalists_min_projects_with_five", 2) or 2)
        ),
        "essential_vocalists_min_project_tracks": max(
            1, int(p.get("essential_vocalists_min_project_tracks", 5) or 5)
        ),
        "essential_vocalists_min_projects": max(
            1, int(p.get("essential_vocalists_min_projects", 3) or 3)
        ),
        "essential_vocalists_min_outside_dominant": max(
            1, int(p.get("essential_vocalists_min_outside_dominant", 5) or 5)
        ),
        "essential_vocalists_min_outside_ratio": max(
            0.0,
            min(
                1.0,
                float(p.get("essential_vocalists_min_outside_ratio", 0.25) or 0.25),
            ),
        ),
        "essential_vocalists_max_tracks": max(
            1, int(p.get("essential_vocalists_max_tracks", 50) or 50)
        ),
        "genre_playlists_enabled": bool(p.get("genre_playlists_enabled", True)),
        "genre_playlists_delete_enabled": bool(p.get("genre_playlists_delete_enabled", True)),
        "genre_playlists_name_template": str(
            p.get("genre_playlists_name_template") or "{genre} - Top Tracks"
        ),
        "genre_playlists_min_stars": max(1, int(p.get("genre_playlists_min_stars", 4) or 4)),
        # ⭐ Also pool each track into its MAIN (root) genre, alongside the leaf
        # playlist it already joins: Metalcore -> Metal, Grunge -> Rock,
        # Emo -> Punk. Default ON because the rollup is what makes "Metal",
        # "Punk" and "Rock" lists complete; turning it off restores the
        # leaf-only behaviour exactly.
        "genre_playlists_parent_rollups": bool(
            p.get("genre_playlists_parent_rollups", True)
        ),
        # ⚠️ DEFAULTS TO THE TRACK LIMIT, not a hardcoded 3.
        #
        # This is how many of a track's FINAL genres may pool into a playlist.
        # While the track wrote 3 musical genres and this capped at 3 the two
        # agreed by luck; raising the track limit to 4 made the fourth genre
        # invisible to the playlist builder — the track showed four genres in
        # Navidrome but only ever appeared in three genre playlists, which is
        # the reported "the playlists don't match the Final Genres".
        #
        # Deriving it means the two cannot drift again. An explicit value in
        # config still wins, so a user who WANTS a narrower pooling set keeps it.
        "genre_playlists_max_genres": max(
            1,
            int(
                p.get(
                    "genre_playlists_max_genres",
                    get_genre_track_limit(),
                )
                or get_genre_track_limit()
            ),
        ),
        "genre_playlists_create_threshold": max(
            1, int(p.get("genre_playlists_create_threshold", 100) or 100)
        ),
        "genre_playlists_delete_threshold": max(
            1, int(p.get("genre_playlists_delete_threshold", 80) or 80)
        ),
        "genre_playlists_max_tracks": max(0, _genre_max_tracks),
        "genre_playlists_max_per_artist": max(0, _max_per_artist),
        "playlist_order_mode": str(p.get("playlist_order_mode") or "final_score").strip().lower(),
        "playlist_interleave_artists": bool(p.get("playlist_interleave_artists", True)),
        "new_music_playlist_enabled": bool(p.get("new_music_playlist_enabled", True)),
        "decade_playlists_enabled": bool(p.get("decade_playlists_enabled", True)),
        "decade_playlists_name_template": str(
            p.get("decade_playlists_name_template") or "{decade}s - Top Tracks"
        ).strip() or "{decade}s - Top Tracks",
        "decade_playlists_min_tracks": max(
            1, int(p.get("decade_playlists_min_tracks", 50) or 50)
        ),
        "decade_playlists_max_tracks": max(0, _decade_max_tracks),
        "hit_singles_playlist_enabled": bool(p.get("hit_singles_playlist_enabled", True)),
        "hit_singles_playlist_name": str(
            p.get("hit_singles_playlist_name") or "Hit Singles"
        ).strip() or "Hit Singles",
        "hit_singles_max_tracks": max(
            1, int(p.get("hit_singles_max_tracks", 250) or 250)
        ),
        "hidden_gems_playlist_enabled": bool(p.get("hidden_gems_playlist_enabled", False)),
        "hidden_gems_playlist_name": str(
            p.get("hidden_gems_playlist_name") or "Hidden Gems"
        ).strip() or "Hidden Gems",
        "hidden_gems_max_tracks": max(
            1, int(p.get("hidden_gems_max_tracks", 200) or 200)
        ),
        "new_releases_playlist_enabled": bool(p.get("new_releases_playlist_enabled", False)),
        "new_releases_playlist_name": str(
            p.get("new_releases_playlist_name") or "New Releases"
        ).strip() or "New Releases",
        "new_releases_max_tracks": max(
            1, int(p.get("new_releases_max_tracks", 100) or 100)
        ),
        "covers_playlist_enabled": bool(p.get("covers_playlist_enabled", False)),
        "covers_playlist_name": str(
            p.get("covers_playlist_name") or "Great Covers"
        ).strip() or "Great Covers",
        "covers_max_tracks": max(
            1, int(p.get("covers_max_tracks", 150) or 150)
        ),
        # The star floor a cover must reach to be considered at all.
        # ⭐ 4, NOT 3: at 3 a 2-star cover with 39 listeners reached the pool,
        # because its ALBUM-relative score was the highest on its own release.
        # `max(0, ...)` so 0 still means "no floor" rather than being coerced.
        "covers_min_stars": max(0, int(p.get("covers_min_stars", 4) or 0)),
        # ── Per-genre Great Covers ────────────────────────────────────────
        # Off by default: the library-wide "Great Covers" playlist is the
        # default shape. When on, one playlist per MAIN genre (root vocabulary
        # entries only — subgenres resolve to their family root).
        "covers_genre_playlists_enabled": bool(
            p.get("covers_genre_playlists_enabled", False)
        ),
        "covers_genre_playlists_name_template": str(
            p.get("covers_genre_playlists_name_template") or "{genre} - Great Covers"
        ).strip() or "{genre} - Great Covers",
        "covers_genre_playlists_genres": normalise_main_genre_selection(
            p.get("covers_genre_playlists_genres")
        ),
        "covers_genre_playlists_min_tracks": max(
            1, int(p.get("covers_genre_playlists_min_tracks", 12) or 12)
        ),
        "covers_genre_playlists_max_tracks": max(
            1, int(p.get("covers_genre_playlists_max_tracks", 100) or 100)
        ),
        "acoustic_playlist_enabled": bool(p.get("acoustic_playlist_enabled", False)),
        "acoustic_playlist_name": str(
            p.get("acoustic_playlist_name") or "Acoustic Essentials"
        ).strip() or "Acoustic Essentials",
        "acoustic_max_tracks": max(
            1, int(p.get("acoustic_max_tracks", 150) or 150)
        ),
        "high_energy_playlist_enabled": bool(p.get("high_energy_playlist_enabled", False)),
        "high_energy_playlist_name": str(
            p.get("high_energy_playlist_name") or "High Energy & Upbeat"
        ).strip() or "High Energy & Upbeat",
        "high_energy_max_tracks": max(
            1, int(p.get("high_energy_max_tracks", 200) or 200)
        ),
        "mood_playlists_enabled": bool(p.get("mood_playlists_enabled", False)),
        "mood_playlists_name_template": str(
            p.get("mood_playlists_name_template") or "{mood} - Mix"
        ).strip() or "{mood} - Mix",
        "mood_playlists_min_tracks": max(
            1, int(p.get("mood_playlists_min_tracks", 40) or 40)
        ),
        "mood_playlists_max_tracks": max(0, _mood_max_tracks),
        "exclude_christmas_from_playlists": bool(
            p.get("exclude_christmas_from_playlists", True)
        ),
        "christmas_playlist_marker": str(
            p.get("christmas_playlist_marker") or "christmas"
        ).strip().lower() or "christmas",
    }


def get_favourite_playlists_config() -> dict[str, Any]:
    """Get the per-user favourite playlist settings.

    Config section: ``playlists`` in config.yaml

    Returns:
        Dict of toggles and the minimum star rating.

    Default Values:
        - favourite_playlists_enabled: True
        - favourite_min_stars: 4
        - favourite_artists_name: "Favourite Artists"
        - favourite_albums_name: "Favourite Albums"
        - sync_favourites_from_navidrome: False

    NOTE: these playlists are PER USER. One Navidrome user's stars produce
    playlists written to THAT user's own Navidrome account, so two accounts on
    one server never see each other's (Navidrome refuses a write to a playlist
    the calling user does not own — Subsonic code 50).
    """
    cfg = get_config() or {}
    p = cfg.get("playlists") or {}
    if not isinstance(p, dict):
        p = {}
    # ⚠️ NOT ``int(p.get("favourite_min_stars", 4) or 4)``: a configured 0 is a
    # REAL value (1 means "every track qualifies"), and ``0 or 4`` silently made
    # it 4 — the same falsy-value trap ``_resolve_genre_max_tracks``
    # (``genre_playlists_max_tracks``) and ``_genre_min_weight`` each document.
    try:
        _min_stars = int(p.get("favourite_min_stars", 4))
    except (TypeError, ValueError):
        _min_stars = 4
    return {
        "favourite_playlists_enabled": bool(p.get("favourite_playlists_enabled", True)),
        "favourite_min_stars": max(1, min(5, _min_stars)),
        "favourite_artists_name": str(
            p.get("favourite_artists_name") or "Favourite Artists"
        ).strip() or "Favourite Artists",
        "favourite_albums_name": str(
            p.get("favourite_albums_name") or "Favourite Albums"
        ).strip() or "Favourite Albums",
        "sync_favourites_from_navidrome": bool(
            p.get("sync_favourites_from_navidrome", True)
        ),
    }


# ---------------------------------------------------------------------------
# Artists excluded from generated playlists
# ---------------------------------------------------------------------------

#: Artists that must never be generated into a playlist, whatever else is on.
#:
#: ⚠️ DISTINCT FROM ``_ESSENTIAL_EXCLUDED_ARTISTS`` in ``finalise_stage``.
#: That frozenset is a CODE constant for placeholder credits ("Various Artists",
#: "Soundtrack", …) — names that are not really an artist. This is a USER list:
#: real artists the operator does not want playlist entries for (comedy acts,
#: audiobooks, an unfavourite band, …). Keeping them apart means a user can
#: remove an entry they added without deleting a placeholder guard the code
#: depends on, and vice versa.
_EXCLUDED_PLAYLIST_ARTISTS_KEY = "excluded_artists"


def _normalise_excluded_artist(name: Any) -> str:
    """Comparison key for the excluded-artist list.

    Casefolded and trimmed so "Candlemass", "candlemass " and "CANDLEMASS" are
    one entry. Punctuation is NOT folded: unlike a track title, an artist name
    is a stable identifier here, and folding "AC/DC" to "acdc" would make it
    collide with a genuinely different act called "ACDC".
    """
    return str(name or "").strip().casefold()


def get_excluded_playlist_artists() -> set[str]:
    """Artists the user excluded from generated playlists, as comparison keys.

    Config section: ``playlists.excluded_artists`` in config.yaml — a list of
    artist names.

    Returns a set of :func:`_normalise_excluded_artist` keys, because every
    caller only ever asks "is this artist excluded?".

    ⚠️ A non-list value is treated as empty rather than iterated. A hand-edited
    ``excluded_artists: Candlemass`` (a bare string) would otherwise iterate
    CHARACTER BY CHARACTER and exclude every artist whose name is a single
    letter — a silent, spectacular failure from a plausible typo.
    """
    cfg = get_config() or {}
    p = cfg.get("playlists") or {}
    if not isinstance(p, dict):
        return set()
    raw = p.get(_EXCLUDED_PLAYLIST_ARTISTS_KEY)
    if isinstance(raw, dict):
        # ``{artist: true}`` is a shape a YAML edit can easily produce; its
        # KEYS carry the same meaning as the list, so accept it.
        raw = list(raw.keys())
    if isinstance(raw, str) or not isinstance(raw, (list, tuple, set, frozenset)):
        if isinstance(raw, str) and raw.strip():
            raw = [raw]
        else:
            return set()
    return {k for k in (_normalise_excluded_artist(v) for v in raw) if k}


def set_excluded_playlist_artists(artists: Any) -> bool:
    """Replace ``playlists.excluded_artists`` and persist it.

    Sorted and de-duplicated so the stored list is stable: a UI that re-saves an
    unchanged set must not reorder the file, and an idempotent save must not
    produce a spurious diff.

    Uses :func:`save_partial_config` (a deep MERGE into the on-disk config)
    rather than :func:`save_config`, whose argument is the COMPLETE config —
    passing a section to it would delete every other key in config.yaml.
    """
    if isinstance(artists, str):
        artists = [artists]
    if not isinstance(artists, (list, tuple, set, frozenset)):
        return False

    cleaned: dict[str, str] = {}
    for value in artists:
        display = str(value or "").strip()
        key = _normalise_excluded_artist(display)
        if key and key not in cleaned:
            cleaned[key] = display
    ordered = [cleaned[k] for k in sorted(cleaned)]
    return save_partial_config({"playlists": {_EXCLUDED_PLAYLIST_ARTISTS_KEY: ordered}})


def is_artist_excluded_from_playlists(artist: str) -> bool:
    """True when *artist* is on the user's playlist-exclusion list."""
    return _normalise_excluded_artist(artist) in get_excluded_playlist_artists()


# -----------------------------------------------------------------------------
# Genre Aggregation Configuration
# -----------------------------------------------------------------------------

def get_genre_weights() -> dict[str, float]:
    """Get genre source weighting for aggregation.

    Returns:
        Dict mapping genre source names to their weights.

    Default Values:
        - musicbrainz: 0.40 (40% weight - most authoritative)
        - discogs: 0.25 (25% weight)
        - audiodb: 0.20 (20% weight)
        - essentia: 0.20 (20% weight - audio analysis)
        - listenbrainz: 0.15 (15% weight - MB-tagged, community)
        - navidrome: 0.30 (30% weight - local library tags)
        - manual: 0.30 (30% weight - explicit user edits)
        - lastfm: 0.10 (10% weight)
        - spotify: 0.05 (5% weight)

    NOTE on ``navidrome``: the aggregation service treats Navidrome tags as a
    TIE-BREAKER ONLY — they contribute no vote weight and can never introduce
    a genre on their own.  This weight is therefore unused by the current
    ranking path and is retained for compatibility.
    """
    cfg = get_config()
    genre_config = cfg.get("genres", {}).get("weights", {})

    defaults = {
        "musicbrainz": 0.40,
        "discogs": 0.25,
        "audiodb": 0.20,
        "essentia": 0.20,
        "listenbrainz": 0.15,
        "navidrome": 0.30,
        "manual": 0.30,
        "lastfm": 0.10,
        "spotify": 0.05,
    }

    return {
        key: float(genre_config.get(key, default))
        for key, default in defaults.items()
    }


def get_genre_synonyms() -> dict[str, str]:
    """Get genre synonym mappings for normalization.

    Returns:
        Dict mapping variant genre names to canonical forms.

    Default Mappings:
        - "hip hop" → "hip-hop"
        - "r&b" → "rnb"
        - "rhythm and blues" → "rnb"
    """
    cfg = get_config()
    user_synonyms = cfg.get("genres", {}).get("synonyms", {})

    defaults = {
        "hip hop": "hip-hop",
        "r&b": "rnb",
        "rhythm and blues": "rnb",
    }

    # User synonyms override defaults
    return {**defaults, **user_synonyms}


def get_genre_aggregation_config() -> dict[str, Any]:
    """Get genre aggregation tuning (junk filter + minimum vote weight).

    Config section: ``genres`` in config.yaml

    Returns:
        Dict with keys ``junk_filter`` (bool) and ``min_weight`` (float).

    Default Values:
        - junk_filter: True  (drop "seen live", years, mood words, etc.)
        - min_weight: 0.25   (minimum decayed vote weight to qualify)

    NOTE on ``min_weight``: the aggregation service applies a rank decay of
    ``1 / log2(rank + 2)`` to every vote, so this threshold is compared
    against DECAYED totals, not raw source weights.  A source weighted 0.30
    clears 0.25 at rank 0 (0.30) but fails at rank 1 (0.19).  Lower this
    value if genre lists come back shorter than expected.
    """
    cfg = get_config() or {}
    genres = cfg.get("genres") or {}
    if not isinstance(genres, dict):
        genres = {}
    try:
        min_weight = max(0.0, float(genres.get("min_weight", 0.25) or 0.25))
    except (TypeError, ValueError):
        min_weight = 0.25
    return {
        "junk_filter": bool(genres.get("junk_filter", True)),
        "min_weight": min_weight,
    }


#: Rock genres kept beside Nu Metal under the metal-over-rock policy.
#:
#: Deliberately a SHORT list: Nu Metal is a metal/rock hybrid, so stripping the
#: genuine companion would delete the crossover the tag names. Extending this to
#: every rock genre would make the exception swallow the policy.
#:
#: ⚠️ ``alternative_rock`` WAS REMOVED — "Nu Metal should be able to be aligned
#: with Hard Rock, but not Alternative Rock". Nu Metal descends from Alternative
#: Rock, so pairing them restated one identity at two specificities instead of
#: naming the crossover.
_DEFAULT_NU_METAL_COMPANIONS: tuple[str, ...] = ("hard_rock",)


def get_genre_selection_config() -> dict[str, Any]:
    """Get the genre SELECTION engine's tuning.

    Config section: ``genres.selection`` in config.yaml

    This drives the canonical-vocabulary engine (``genre_selection``): it
    classifies every value before scoring, weights evidence by entity level
    (track / album / artist), condenses the hierarchy, and requires each of the
    up-to-three positions to earn its place.

    Returns:
        Dict with ``enabled``, ``max_genres``, ``source_weights``,
        ``entity_weights``, the bonus/penalty terms, the confidence
        ``thresholds``, the family-slot limit, and the ``keep_together`` /
        ``conditional_keep`` pair lists.

    ⚠️ ``source_weights`` here are SEPARATE from the legacy ``genres.weights``
    block. The legacy values were tuned for the old vote-counting engine (which
    put Last.fm above ListenBrainz); these are the report's recommended provider
    trust levels, where MusicBrainz proper genres lead and a manual correction
    outranks everything. Both blocks coexist so switching engines switches the
    whole model rather than half of it.

    ``enabled`` defaults to True — the new engine is the intended behaviour — and
    setting it False restores the previous vote-counting selection exactly.
    """
    cfg = get_config() or {}
    genres = cfg.get("genres") or {}
    if not isinstance(genres, dict):
        genres = {}
    selection = genres.get("selection") or {}
    if not isinstance(selection, dict):
        selection = {}

    def _num(key: str, default: float) -> float:
        try:
            return float(selection.get(key, default))
        except (TypeError, ValueError):
            return default

    def _int(key: str, default: int) -> int:
        try:
            return int(selection.get(key, default))
        except (TypeError, ValueError):
            return default

    def _policy_flag(value: Any, default: bool) -> bool:
        """One flag from a value that may be a bool, a string, or a policy object.

        ⚠️ A DICT IS NOT A BOOL. ``bool({"enabled": False})`` is True, so writing
        ``root_fallback_only: {enabled: false}`` in the vocabulary would have left
        the rule switched ON with no error anywhere. ``enabled`` is read
        explicitly when the value is a mapping.
        """
        if isinstance(value, dict):
            value = value.get("enabled", default)
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        text = str(value).strip().casefold()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        return default

    thresholds = selection.get("thresholds")
    if not isinstance(thresholds, dict):
        thresholds = {}

    def _threshold(key: str, default: float) -> float:
        try:
            return float(thresholds.get(key, default))
        except (TypeError, ValueError):
            return default

    def _ratio(key: str, default: float) -> float:
        """A fraction, clamped to ``[0, 1]``.

        Out-of-range values are clamped rather than accepted: a ``1.5`` here
        would silently disable the metal-over-rock policy entirely (nothing can
        exceed 150% of the rock score), and a negative one would make it
        unconditional — the exact bug this setting exists to prevent.
        """
        try:
            value = float(selection.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(0.0, min(1.0, value))

    def _weights(key: str) -> dict[str, float]:
        block = selection.get(key)
        if not isinstance(block, dict):
            return {}
        out: dict[str, float] = {}
        for name, value in block.items():
            try:
                out[str(name)] = float(value)
            except (TypeError, ValueError):
                continue
        return out

    def _pairs(key: str) -> list[list[str]]:
        block = selection.get(key)
        if not isinstance(block, list):
            return []
        out: list[list[str]] = []
        for item in block:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out.append([str(item[0]).strip(), str(item[1]).strip()])
            elif isinstance(item, str) and "|" in item:
                a, _, b = item.partition("|")
                out.append([a.strip(), b.strip()])
        return out

    def _companions() -> list[str]:
        """Rock genres kept beside Nu Metal, canonicalised through the vocabulary.

        Accepts ids ("hard_rock") or display names ("Hard Rock"), so a
        hand-edited config cannot silently disable the exception by writing the
        readable spelling.
        """
        listed = selection.get("nu_metal_rock_companions")
        if not isinstance(listed, list):
            return list(_DEFAULT_NU_METAL_COMPANIONS)
        out: list[str] = []
        for item in listed:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
        return out or list(_DEFAULT_NU_METAL_COMPANIONS)

    return {
        "enabled": bool(selection.get("enabled", True)),
        "max_genres": max(1, _int("max_genres", 4)),
        "source_weights": _weights("source_weights"),
        "entity_weights": _weights("entity_weights"),
        "agreement_2": _num("agreement_2", 0.30),
        "agreement_3": _num("agreement_3", 0.20),
        "specificity_bonus": _num("specificity_bonus", 0.05),
        "artist_only_penalty": _num("artist_only_penalty", 0.15),
        "microgenre_single_source_penalty": _num(
            "microgenre_single_source_penalty", 0.10
        ),
        "thresholds": {
            "first": _threshold("first", 0.60),
            "second": _threshold("second", 0.45),
            "third": _threshold("third", 0.35),
            # Present because the final count is up to four now.
            "fourth": _threshold("fourth", _threshold("third", 0.35)),
        },
        "family_slot_limit": max(1, _int("family_slot_limit", 2)),
        "family_override_sources": max(1, _int("family_override_sources", 2)),
        "keep_together": _pairs("keep_together"),
        "conditional_keep": _pairs("conditional_keep"),

        # ── Candidate pool and collection policy ──────────────────────────
        # ``selection_pool`` is taken from the ranking BEFORE cleanup, so the
        # policy has alternatives to promote when it removes a genre.
        "selection_pool": max(1, _int("selection_pool", 6)),
        # An accepted metal genre (other than Nu Metal) removes rock-family
        # genres from the final musical set.
        "metal_suppresses_rock": bool(
            selection.get("metal_suppresses_rock", True)
        ),
        # ...but only when the metal evidence is comparable to the rock side.
        # A thin metal tag must not delete a stronger rock body of evidence.
        "metal_over_rock_min_ratio": _ratio("metal_over_rock_min_ratio", 0.8),
        # HOW that comparison is made. "share" (the default) requires metal to be
        # the MAJORITY of the rock+metal evidence; "pair" is the older per-pair
        # ratio above.
        "metal_over_rock_mode": str(
            selection.get("metal_over_rock_mode") or "share"
        ).strip().lower(),
        # The share metal must hold before it removes rock-family genres.
        "metal_over_rock_min_share": _ratio("metal_over_rock_min_share", 0.6),
        # Generic roots are excluded from that share: a bare "Rock" tag outscores
        # the subgenres, so counting it lets the umbrella decide the question.
        "metal_over_rock_exclude_roots": bool(
            selection.get("metal_over_rock_exclude_roots", True)
        ),
        # Bare family genres (Rock, Punk, Electronic, Pop) are a FALLBACK only:
        # they take a slot only when nothing more specific qualifies.
        #
        # ⚠️ MAY BE A POLICY OBJECT. The vocabulary now writes
        # ``{"enabled": true, "same_family_only": true}``, and ``bool()`` on a
        # non-empty dict is True for ANY dict — so ``{"enabled": false}`` would
        # have silently left the rule ON. Read ``enabled`` explicitly.
        "root_fallback_only": _policy_flag(
            selection.get("root_fallback_only"), True
        ),
        # Limit the rule to the SAME family: "Rock + Hard Rock" -> Hard Rock, but
        # "Punk + Hard Rock" keeps Punk. Requires the vocabulary's dict form.
        "root_fallback_same_family_only": _policy_flag(
            (selection.get("root_fallback_only") or {}).get("same_family_only")
            if isinstance(selection.get("root_fallback_only"), dict)
            else None,
            True,
        ),
        # If condensing leaves no genre for position 1, re-select without it.
        "restore_parent_if_empty": bool(
            selection.get("restore_parent_if_empty", True)
        ),
        # Artist-only evidence may confirm a family, never introduce one.
        "artist_only_same_family": bool(
            selection.get("artist_only_same_family", True)
        ),
        # Honour each vocabulary entry's own ``redundant_with`` list after the
        # slots are decided (freed slots are NOT refilled).
        "declared_redundancy": bool(selection.get("declared_redundancy", True)),
        # Position 3 may accept one source group when MusicBrainz AND
        # ListenBrainz both name the genre at track level and its family is new.
        "position3_new_family": bool(
            selection.get("position3_new_family", True)
        ),
        # Heavy Metal is absorbed by a narrower metal genre only when that
        # genre carries comparable support. Without it one stray "nu metal"
        # tag deleted a three-source Heavy Metal reading.
        "umbrella_absorb_min_ratio": _ratio("umbrella_absorb_min_ratio", 0.6),
        # A genre needs this many INDEPENDENT providers to take a slot.
        "min_independent_sources": max(1, _int("min_independent_sources", 2)),
        # Nu Metal alone is a metal/rock hybrid, so it keeps its approved
        # companions instead of suppressing them.
        "nu_metal_exception": bool(selection.get("nu_metal_exception", True)),
        "nu_metal_rock_companions": _companions(),
        # Drop a specificity-0 family root when a more specific genre of the
        # same family is selected.
        "remove_generic_parents": bool(
            selection.get("remove_generic_parents", True)
        ),
    }


# -----------------------------------------------------------------------------
# Queue Matching Configuration
# -----------------------------------------------------------------------------

def get_queue_matching_config_v2() -> dict[str, Any]:
    """Get queue matching thresholds, variant tokens, and compilation settings.

    Consolidates legacy ``get_queue_matching_config_legacy()`` into v2.
    The legacy function is deprecated and will be removed.

    Config section: ``queue.matching`` in config.yaml

    Returns:
        Dict containing matching thresholds, variant configurations,
        compilation detection settings, and track variant tokens.

    Default Values:
        - threshold: 0.65
        - partial_match: 0.7
        - strict_duration_sec: 2
        - tolerance_duration_sec: 5
        - soft_variants: {"edit", "radio", "version", "mix"}
        - hard_variants: {"live", "acoustic", "remix", "demo", "instrumental"}
        - detect_live_tracks: True
        - detect_remix_tracks: True
        - detect_compilations: True
        - title_variant_tokens: {acoustic, demo, edit, instrumental, intro,
          live, mix, orchestral, radio, remaster, remastered, remix, version}
        - soft_variant_tokens: {version, edit, radio}
        - compilation_artists: {various artists, various, va, v/a, soundtrack, ost, ...}
    """
    cfg = get_config()
    queue_config = cfg.get("queue", {}).get("matching", {})

    return {
        # Matching thresholds
        "threshold": float(queue_config.get("threshold", 0.65)),
        "partial_match": float(queue_config.get("partial_match", 0.7)),
        "strict_duration_sec": int(queue_config.get("strict_duration_sec", 2)),
        "tolerance_duration_sec": int(queue_config.get("tolerance_duration_sec", 5)),

        # Variant tokens (used by matching + normalization)
        "soft_variants": set(queue_config.get("soft_variants", ["edit", "radio", "version", "mix"])),
        "hard_variants": set(queue_config.get("hard_variants", ["live", "acoustic", "remix", "demo", "instrumental"])),

        # --- Merged from legacy ---
        "detect_live_tracks": bool(queue_config.get("detect_live_tracks", True)),
        "detect_remix_tracks": bool(queue_config.get("detect_remix_tracks", True)),
        "detect_compilations": bool(queue_config.get("detect_compilations", True)),

        "title_variant_tokens": set(
            queue_config.get(
                "title_variant_tokens",
                [
                    "acoustic", "demo", "edit", "instrumental", "intro",
                    "live", "mix", "orchestral", "radio",
                    "remaster", "remastered", "remix", "version",
                ],
            )
        ),

        "soft_variant_tokens": set(
            queue_config.get(
                "soft_variant_tokens",
                ["version", "edit", "radio"],
            )
        ),

        "compilation_artists": set(
            queue_config.get(
                "compilation_artists",
                [
                    "various artists", "various artist", "various",
                    "va", "v/a", "unknown artist", "unknown",
                    "soundtrack", "ost",
                ],
            )
        ),
    }


def get_slskd_timeouts() -> dict[str, Any]:
    """Get slskd transfer timeout configuration.

    Returns:
        Dict containing timeout values for various transfer states.

    Default Values:
        - min_retry_delay_minutes: 60
        - long_retry_delay_minutes: 1440 (24 hours)
        - remotely_queued_timeout_minutes: 60
        - active_state_timeout_minutes: 240 (4 hours)
        - inter_item_delay_seconds: 5
        - state_timeouts: {...} (per-state timeouts)
    """
    cfg = get_config()
    slskd_config = cfg.get("slskd", {}).get("timeouts", {})

    return {
        "min_retry_delay_minutes": int(slskd_config.get("min_retry_delay_minutes", 60)),
        "long_retry_delay_minutes": int(slskd_config.get("long_retry_delay_minutes", 1440)),
        "remotely_queued_timeout_minutes": int(slskd_config.get("remotely_queued_timeout_minutes", 60)),
        "active_state_timeout_minutes": int(slskd_config.get("active_state_timeout_minutes", 240)),
        # How long a transfer may move NO BYTES before it counts as dead. The
        # ``*_timeout_minutes`` above all measure a timestamp that every progress
        # poll refreshes, so a peer that stops sending after accepting the
        # request is invisible to them; this is the only window that sees it.
        # ``0`` disables the check.
        "no_progress_timeout_minutes": float(
            slskd_config.get("no_progress_timeout_minutes", 20)
        ),
        "inter_item_delay_seconds": int(slskd_config.get("inter_item_delay_seconds", 5)),
        "state_timeouts": slskd_config.get("state_timeouts", {
            "Requested": 30,
            "Queued, Remotely": 60,
            "Queued, Locally": 60,
            "Initializing": 120,
            "InProgress": 240,
            "Queued": 60,
            "In Progress": 240,
            "Downloading": 240,
        }),
    }


def get_slskd_search_cleanup_interval() -> int:
    """How many Soulseek searches between automatic stale-search cleanups.

    Config section: ``slskd.search_cleanup_interval`` in config.yaml

    The cleanup costs a ``GET /searches`` round-trip, and slskd serialises API
    operations — so running it before EVERY search delayed the search itself
    for no benefit.  It now runs once per window of N searches (search #1,
    #N+1, …).

    A value of ``0`` or less DISABLES the automatic cleanup ("never"), which is
    deliberately different from ``1`` ("before every search").

    Default: 10
    """
    try:
        cfg = get_config() or {}
        raw = (cfg.get("slskd") or {}).get("search_cleanup_interval", 10)
        return int(raw)
    except Exception:
        return 10


# -----------------------------------------------------------------------------
# Last.fm Service Configuration
# -----------------------------------------------------------------------------

def get_lastfm_config() -> dict[str, Any]:
    """Get Last.fm service configuration.

    Returns:
        Dict containing Last.fm API settings and cache configuration.

    Default Values:
        - min_artist_plays: 20
        - min_similarity_score: 0.46
        - max_similar_per_artist: 5
        - max_albums_per_artist: 5
        - recent_months: 3
        - cache_ttl_hours: 24
        - max_retries: 3
        - retry_backoff: 1.5
        - rate_limit_delay: 0.5
    """
    cfg = get_config()
    lastfm_config = cfg.get("lastfm", {})

    return {
        "min_artist_plays": int(lastfm_config.get("min_artist_plays", 20)),
        "min_similarity_score": float(lastfm_config.get("min_similarity_score", 0.46)),
        "max_similar_per_artist": int(lastfm_config.get("max_similar_per_artist", 5)),
        "max_albums_per_artist": int(lastfm_config.get("max_albums_per_artist", 5)),
        "recent_months": int(lastfm_config.get("recent_months", 3)),
        "cache_ttl_hours": int(lastfm_config.get("cache_ttl_hours", 24)),
        "max_retries": int(lastfm_config.get("max_retries", 3)),
        "retry_backoff": float(lastfm_config.get("retry_backoff", 1.5)),
        "rate_limit_delay": float(lastfm_config.get("rate_limit_delay", 0.5)),
        # ⚠️ THE DAILY CALL CEILING. Last.fm is moving to metered access; this is
        # the number that stops a rescan spending an unbounded amount. ``0``
        # disables the ceiling. Enforced in
        # ``services.infrastructure.api_rate_limiter.throttle_lastfm``.
        "daily_call_limit": int(lastfm_config.get("daily_call_limit", 50000)),
    }


# -----------------------------------------------------------------------------
# Download Matching Configuration
# -----------------------------------------------------------------------------

def get_download_matching_config() -> dict[str, Any]:
    """Get download matching engine configuration.

    Returns:
        Dict containing download matching thresholds and settings.

    Note:
        These settings control how downloaded files are matched to existing
        library tracks and releases.

    ⚠️ ``duration_tolerance_seconds`` DELEGATES to
    ``get_length_tolerance_seconds`` rather than reading ``downloads.matching``
    itself. There used to be TWO sections claiming this key (``matching`` and
    ``downloads.matching``) and two getters reading them — and NOTHING called
    either, so the option was inert while looking configurable. One reader means
    one answer, and the album page's duration notice now agrees with the queue's
    acceptance gate.
    """
    cfg = get_config()
    download_config = cfg.get("downloads", {}).get("matching", {})

    return {
        "min_accept_score": float(download_config.get("min_accept_score", 0.45)),
        "duration_tolerance_seconds": get_length_tolerance_seconds(),
        "early_accept_length_tolerance": int(download_config.get("early_accept_length_tolerance", 2)),
        "top_n_candidates": int(download_config.get("top_n_candidates", 50)),
    }


# -----------------------------------------------------------------------------
# Filesystem Configuration
# -----------------------------------------------------------------------------

def get_supported_audio_formats() -> set[str]:
    """Get set of supported audio file extensions.

    Returns:
        Set of lowercase file extensions (e.g., {'.mp3', '.flac'}).

    Default Formats:
        .mp3, .flac, .m4a, .mp4, .ogg, .opus, .wav, .aac, .wma, .aiff, .aif,
        .ape, .wv, .dsf, .dff

    ⚠️ THIS LIST MUST COVER EVERY FORMAT THE REST OF THE APP CAN HANDLE.

    It was ``{.mp3, .flac, .m4a, .ogg, .wav, .aac, .wma}``, which omitted
    ``.opus`` and ``.mp4`` even though ``services/metadata/tag_file_service``
    writes tags to both. The scans use this set to decide what counts as audio,
    so an Opus album was not "unsupported" — it was INVISIBLE: the downloads
    monitor reported no folders for a directory full of playable files, and the
    library scanner skipped them entirely.

    The lossless/DSD extensions are included for the same reason: a library
    holding them sees those albums as empty folders today.
    """
    cfg = get_config()
    user_formats = cfg.get("filesystem", {}).get("audio_formats", [])

    defaults = {
        ".mp3", ".flac", ".m4a", ".mp4", ".ogg", ".opus",
        ".wav", ".aac", ".wma", ".aiff", ".aif", ".ape", ".wv",
        ".dsf", ".dff",
    }

    if user_formats:
        # User formats completely override defaults
        return {ext.lower() if ext.startswith('.') else f'.{ext.lower()}' for ext in user_formats}

    return defaults


# -----------------------------------------------------------------------------
# Artist Biography Configuration
# -----------------------------------------------------------------------------

def get_musician_terms() -> set[str]:
    """Get terms used to identify musician entities in Wikidata.

    Returns:
        Set of occupation/description terms that indicate a musical artist.

    Note:
        Used for entity disambiguation when multiple Wikidata results
        are returned for an artist name search.
    """
    cfg = get_config()
    user_terms = cfg.get("wikidata", {}).get("musician_terms", [])

    defaults = {
        "singer", "musician", "band", "rapper", "composer", "songwriter",
        "guitarist", "drummer", "bassist", "pianist", "vocalist", "producer",
        "dj", "disc jockey", "recording artist", "musical group", "rock group",
        "pop group", "hip-hop", "hip hop", "jazz", "blues", "country artist",
        "folk singer", "opera", "conductor", "orchestra",
    }

    if user_terms:
        return set(user_terms) | defaults

    return defaults


# =============================================================================
# Missing config getters for config.html page sections
#
# These bridge the gap between what config_helpers.py exposes and what
# config.html renders.  Every top-level section on the config page should
# have a corresponding ``get_*`` function here.
# =============================================================================


# ---------------------------------------------------------------------------
# API Integrations (api_integrations.*)
# ---------------------------------------------------------------------------

def get_api_integrations() -> dict[str, Any]:
    """Get API integration settings (Spotify, Last.fm, Discogs, etc.).

    Config section: ``api_integrations`` in config.yaml

    Returns:
        Dict of ``{service_name: {enabled, api_key, ...}}``.
    """
    cfg = get_config()
    return cfg.get("api_integrations", {})


def get_gemini_config() -> dict[str, Any]:
    """Get the Google Gemini settings.

    Config section: ``api_integrations.gemini`` in config.yaml

    Returns:
        Dict with ``enabled`` (bool), ``api_key`` (str) and ``model`` (str).

    Default Values:
        - enabled: False   (opt-in: it is a billable third-party API)
        - api_key: ""
        - model: "gemini-2.5-flash-image"

    ⚠️ ``api_key`` is read from ``api_integrations.gemini.api_key`` ONLY. It is
    deliberately NOT also accepted from the legacy top-level ``gemini_api_key``
    that a couple of the other services still honour: this key is billable, and
    a key that can arrive from two places cannot be reasoned about (nor
    redacted reliably) when one of them is stale.
    """
    cfg = get_config() or {}
    integration = cfg.get("api_integrations") or {}
    section = integration.get("gemini") if isinstance(integration, dict) else None
    if not isinstance(section, dict):
        section = {}
    model = str(section.get("model") or "").strip() or "gemini-2.5-flash-image"
    return {
        "enabled": bool(section.get("enabled", False)),
        "api_key": str(section.get("api_key", "") or ""),
        "model": model,
    }


def get_genre_cover_config() -> dict[str, Any]:
    """Get the AI genre-playlist cover settings.

    Config section: ``playlists`` in config.yaml

    Returns:
        Dict with ``enabled``, ``regenerate`` and ``prompt_template``.

    Default Values:
        - genre_playlist_ai_cover_enabled: True
        - genre_playlist_ai_cover_regenerate: False
        - genre_playlist_ai_cover_prompt: "{genre}" template (see the service)

    NOTE: applies to the TOP GENRE playlists only. The Essential Collections
    (artist playlists) keep the artist-image cover they already get.

    ⭐⭐ WHY ``enabled`` DEFAULTS TO TRUE (the reversal is deliberate).

    Gemini has EXACTLY ONE consumer in this app: the genre-playlist covers
    (``api_clients/gemini.py`` is imported by nothing else). So a second
    toggle in a DIFFERENT config section asked the user to say the same thing
    twice — "I want Gemini artwork" — and the second one was the one that was
    easy to miss.

    The reported symptom was exactly that: the Gemini key was configured, the
    log said *"Genre playlist covers: OFF — tick 'AI covers for Top Genre
    playlists'"*, and no artwork ever appeared. The billing guard is already
    where it belongs — ``api_integrations.gemini.enabled`` plus a key — so
    the covers toggle is a SECOND opt-in for the SAME billable API, which
    strands the feature instead of protecting it.

    So the toggle now DEFAULTS ON, and the billable-API opt-in remains the
    Gemini integration itself (which is off, with no key, until the user
    supplies one). Turning the covers OFF is still possible — the Config
    page's checkbox writes ``false`` — for anyone who configured Gemini for
    another reason or simply does not want the artwork.
    """
    cfg = get_config() or {}
    p = cfg.get("playlists") or {}
    if not isinstance(p, dict):
        p = {}
    return {
        "enabled": bool(p.get("genre_playlist_ai_cover_enabled", True)),
        "regenerate": bool(p.get("genre_playlist_ai_cover_regenerate", False)),
        "prompt_template": str(p.get("genre_playlist_ai_cover_prompt") or "").strip(),
    }


def get_api_integration(service: str) -> dict[str, Any]:
    """Get settings for a single API integration.

    Args:
        service: Service name e.g. ``"spotify"``, ``"lastfm"``.

    Returns:
        Dict with ``enabled``, ``api_key``, and service-specific fields.
    """
    return get_api_integrations().get(service, {})


# ---------------------------------------------------------------------------
# slskd / Soulseek basic (slskd.*)
# ---------------------------------------------------------------------------

def get_slskd_config() -> dict[str, Any]:
    """Get slskd (Soulseek) base configuration.

    Config section: ``slskd`` in config.yaml

    Returns:
        Dict with keys ``enabled``, ``web_url``, ``api_key``.
        For timeout settings see ``get_slskd_timeouts()``.
    """
    cfg = get_config()
    s = cfg.get("slskd", {})
    return {
        "enabled": bool(s.get("enabled", False)),
        "web_url": str(s.get("web_url", "") or ""),
        "api_key": str(s.get("api_key", "") or ""),
    }


# ---------------------------------------------------------------------------
# Essentia mood/genre scan (essentia.*)
# ---------------------------------------------------------------------------

def get_essentia_config() -> dict[str, Any]:
    """Get Essentia ML mood/genre scan configuration.

    Config section: ``essentia`` in config.yaml

    Returns:
        Dict with script paths, thresholds, and feature toggles.
    """
    cfg = get_config()
    e = cfg.get("essentia", {})
    return {
        "script_path": str(e.get("script_path", "") or ""),
        "models_dir": str(e.get("models_dir", "") or ""),
        "mood_threshold": float(e.get("mood_threshold", 0.005)),
        "per_file_timeout": int(e.get("per_file_timeout", 300)),
        "json_output_dir": str(e.get("json_output_dir", "") or ""),
        "tag_moods": bool(e.get("tag_moods", True)),
        "parse_json_features": bool(e.get("parse_json_features", True)),
        "delete_json_after_import": bool(e.get("delete_json_after_import", True)),
        "tag_genres": bool(e.get("tag_genres", False)),
        "num_genres": int(e.get("num_genres", 3)),
        "genre_threshold": float(e.get("genre_threshold", 15.0)),
        "genre_format": str(e.get("genre_format", "parent_child")),
    }


# ---------------------------------------------------------------------------
# Downloads base settings (downloads.*) — folder, export, format, conversion
# ---------------------------------------------------------------------------

def get_downloads_config() -> dict[str, Any]:
    """Get base download folder/format settings.

    Config section: ``downloads`` in config.yaml

    Returns:
        Dict with folder paths, naming format, and conversion options.
        For matching thresholds see ``get_download_matching_config()``.
    """
    cfg = get_config()
    d = cfg.get("downloads", {})
    return {
        "folder": str(d.get("folder", "") or ""),
        "external_export_path": str(d.get("external_export_path", "") or ""),
        "file_name_format": str(
            d.get("file_name_format",
                  "{album_artist}/{year} - {album}/{track_number}. {artist} - {title}")
            or ""
        ),
        "quality_filter": d.get("quality_filter", {}),
        "conversion": d.get("conversion", {}),
    }


# ---------------------------------------------------------------------------
# Download quality filter
# ---------------------------------------------------------------------------

def get_download_quality_filter() -> dict[str, Any]:
    """Get download quality filter settings.

    Config section: ``downloads.quality_filter`` in config.yaml

    Returns:
        Dict with ``enabled``, ``reject_others``, ``priorities``,
        ``bitrate_tolerance``.
    """
    cfg = get_config()
    qf = cfg.get("downloads", {}).get("quality_filter", {})
    return {
        "enabled": bool(qf.get("enabled", False)),
        "reject_others": bool(qf.get("reject_others", True)),
        "priorities": qf.get("priorities", []),
        "bitrate_tolerance": int(qf.get("bitrate_tolerance", 5)),
    }


# ---------------------------------------------------------------------------
# Queue metadata heal
# ---------------------------------------------------------------------------

def get_metadata_heal_config() -> dict[str, Any]:
    """Get the queue-metadata heal settings.

    Config section: ``downloads.metadata_heal`` in config.yaml

    This heal re-aligns tracks that were imported from the download queue with
    the release their queue row names, for the case where the import wrote a
    different release's album identity (year, release MBID, release group …).

    Returns:
        Dict with ``enabled``, ``run_on_startup``, and ``limit``.

    ``limit`` is a CAP ON QUEUE ROWS EXAMINED per run, because each release
    needs a MusicBrainz lookup and that client is rate-limited at 1 request per
    second — an unbounded first run would crawl. ``0`` means no cap; the run is
    idempotent, so successive runs make progress rather than repeating work.
    """
    cfg = get_config()
    mh = cfg.get("downloads", {}).get("metadata_heal", {})
    try:
        limit = int(mh.get("limit", 200) or 0)
    except (TypeError, ValueError):
        limit = 200
    return {
        "enabled": bool(mh.get("enabled", False)),
        "run_on_startup": bool(mh.get("run_on_startup", True)),
        "limit": max(0, limit),
    }


# ---------------------------------------------------------------------------
# Safe shutdown
# ---------------------------------------------------------------------------

def get_safe_shutdown_config() -> dict[str, Any]:
    """Get the safe-shutdown settings.

    Config section: ``maintenance.safe_shutdown`` in config.yaml

    This quiesces the application so PostgreSQL can be stopped cleanly for an
    update: the scheduler is paused, running scans are asked to stop, the queue
    worker goes idle, and the connection pool is released. Releasing the pool is
    what lets the postmaster's SIGTERM "smart shutdown" finish promptly instead
    of waiting on an idle client until Docker SIGKILLs it.

    Returns:
        Dict with ``enabled``, ``drain_timeout_seconds``,
        ``auto_cancel_after_minutes``, and ``release_connections``.

    ``drain_timeout_seconds`` bounds the wait for in-flight work. A queue item can
    legitimately be mid-move of a large file, and abandoning that is worse than
    reporting it, so a timeout reports what is still running rather than forcing
    the shutdown.

    ``auto_cancel_after_minutes`` bounds how long the quiesced state may persist.
    ``0`` disables the expiry. It defaults to a real value on purpose: a flag that
    never expires would leave the app permanently dormant after a forgotten
    shutdown, which would look like a hang with no visible cause.
    """
    cfg = get_config()
    ss = cfg.get("maintenance", {}).get("safe_shutdown", {})

    def _positive_int(key: str, default: int) -> int:
        try:
            return max(0, int(ss.get(key, default)))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": bool(ss.get("enabled", True)),
        "drain_timeout_seconds": _positive_int("drain_timeout_seconds", 60),
        "auto_cancel_after_minutes": _positive_int("auto_cancel_after_minutes", 120),
        "release_connections": bool(ss.get("release_connections", True)),
    }


# ---------------------------------------------------------------------------
# Album save: background disk phase
# ---------------------------------------------------------------------------

def get_album_save_background_config() -> dict[str, Any]:
    """Get the album-save background-tagging settings.

    Config section: ``album_save.background`` in config.yaml

    An album save rewrites every track's audio file. Past a certain track count
    that outlives Cloudflare's 100s origin timeout (the reported **524**), so the
    disk phase is handed to a background service and the response returns as soon
    as the DATABASE half is committed.

    Returns:
        Dict with ``enabled`` and ``track_threshold``.

    ``track_threshold`` is the number of files at which the disk phase moves off
    the request. Below it the save is exactly what it always was — small albums
    finish well inside the window, and keeping them synchronous means the user
    sees the file tags confirmed in the response they already have.

    ``0`` (or ``enabled: false``) keeps EVERY save inline, which is the pre-change
    behaviour and the right fallback if the background service ever misbehaves.
    """
    cfg = get_config()
    block = cfg.get("album_save", {}).get("background", {})
    try:
        threshold = int(block.get("track_threshold", 40))
    except (TypeError, ValueError):
        threshold = 40
    return {
        "enabled": bool(block.get("enabled", True)),
        "track_threshold": max(0, threshold),
    }


# ---------------------------------------------------------------------------
# Download conversion settings
# ---------------------------------------------------------------------------

def get_download_conversion_config() -> dict[str, Any]:
    """Get download conversion (FLAC→MP3) settings.

    Config section: ``downloads.conversion`` in config.yaml

    Returns:
        Dict with ``enabled``, ``mode``, ``mp3_bitrate_kbps``,
        ``original_handling``, ``original_subfolder``.
    """
    cfg = get_config()
    cv = cfg.get("downloads", {}).get("conversion", {})
    return {
        "enabled": bool(cv.get("enabled", False)),
        "mode": str(cv.get("mode", "flac_to_mp3")),
        "mp3_bitrate_kbps": int(cv.get("mp3_bitrate_kbps", 320)),
        "original_handling": str(cv.get("original_handling", "move_to_original")),
        "original_subfolder": str(cv.get("original_subfolder", "Original")),
    }


# ---------------------------------------------------------------------------
# FLAC conversion modes
# ---------------------------------------------------------------------------
#: ``downloads.conversion.mode`` → the container it converts FLAC into.
#: ``"none"`` (move as-is) is deliberately absent: it converts nothing.
_FLAC_CONVERSION_MODES = {
    "flac_to_mp3": "mp3",
    "flac_to_m4a": "m4a",
}


def conversion_target(mode: Any) -> str:
    """``"mp3"`` / ``"m4a"`` for a conversion mode, ``""`` when it is off.

    One mapping replaces every inline ``mode == "flac_to_mp3"`` comparison in
    the codebase — each one written by hand is a place a NEW mode silently
    falls back to the default. ``download_organize_helpers`` WHITELISTS the
    modes it accepts, so before this existed an unknown value was dropped back
    to ``flac_to_mp3`` rather than rejected.
    """
    return _FLAC_CONVERSION_MODES.get(str(mode or "").strip().lower(), "")


def is_flac_conversion(mode: Any) -> bool:
    """True when ``mode`` converts FLAC files rather than moving them as-is."""
    return bool(conversion_target(mode))


# ---------------------------------------------------------------------------
# Generic feature flags (features.*)
# ---------------------------------------------------------------------------

# Feature flags whose default is True when absent from config.  ``get_feature``
# already honours a caller-supplied default, so this only documents the
# scan-behaviour flags that ship enabled.
#
# repair_album_annotations:
#   Collapse duplicated bracketed annotations in album names and track titles
#   inline during a metadata/full scan ("The Fall of Hearts (tour edition)
#   (tour edition)" → "The Fall of Hearts (tour edition)").  One copy of every
#   distinct annotation is preserved, so editions are never lost.  Set false to
#   disable the inline repair without a code change.
_DEFAULT_FEATURE_FLAGS: dict[str, Any] = {
    "repair_album_annotations": True,
}


_DEFAULT_SCAN_LOGGING: dict[str, Any] = {
    "progress": {
        "show_track_starts": True,
        "show_track_completions": True,
        "heartbeat_seconds": 15,
    },
    "results": {
        "show_final_ratings": True,
        "show_final_genres": True,
        "genre_display": "defaults_with_exceptions",
        "show_provisional_scores": False,
    },
    "playlists": {
        "show_created": True,
        "show_updated": True,
        "show_failed": True,
        "show_unchanged_individually": False,
    },
    "diagnostics": {"provider_payloads": False},
}


def get_scan_logging_config(config: dict | None = None) -> dict[str, Any]:
    """Resolved ``logging.progress/results/playlists/diagnostics`` block.

    Defaults keep the normal scan readable without tuning: track starts and
    completions on, final ratings/genres on, playlist created/updated/failed on,
    unchanged playlists only in DEBUG, provider payload tracing off.
    """
    cfg = config if isinstance(config, dict) else (get_config() or {})
    block = cfg.get("logging") if isinstance(cfg, dict) else None
    block = block if isinstance(block, dict) else {}

    def _merged(name: str) -> dict[str, Any]:
        merged = dict(_DEFAULT_SCAN_LOGGING[name])
        user = block.get(name)
        if isinstance(user, dict):
            merged.update(user)
        return merged

    progress = _merged("progress")
    results = _merged("results")
    playlists = _merged("playlists")
    diagnostics = _merged("diagnostics")

    try:
        heartbeat = int(progress.get("heartbeat_seconds", 15) or 15)
    except (TypeError, ValueError):
        heartbeat = 15
    heartbeat = max(1, min(3600, heartbeat))

    genre_display = str(
        results.get("genre_display") or "defaults_with_exceptions"
    ).strip().lower()
    if genre_display not in {"defaults_with_exceptions", "per_track", "none"}:
        genre_display = "defaults_with_exceptions"

    return {
        "progress": {
            "show_track_starts": _as_truthy(
                progress.get("show_track_starts", True)
            ),
            "show_track_completions": _as_truthy(
                progress.get("show_track_completions", True)
            ),
            "heartbeat_seconds": heartbeat,
        },
        "results": {
            "show_final_ratings": _as_truthy(
                results.get("show_final_ratings", True)
            ),
            "show_final_genres": _as_truthy(
                results.get("show_final_genres", True)
            ),
            "genre_display": genre_display,
            "show_provisional_scores": _as_truthy(
                results.get("show_provisional_scores", False)
            ),
        },
        "playlists": {
            "show_created": _as_truthy(playlists.get("show_created", True)),
            "show_updated": _as_truthy(playlists.get("show_updated", True)),
            "show_failed": _as_truthy(playlists.get("show_failed", True)),
            "show_unchanged_individually": _as_truthy(
                playlists.get("show_unchanged_individually", False)
            ),
        },
        "diagnostics": {
            "provider_payloads": _as_truthy(
                diagnostics.get("provider_payloads", False)
            )
        },
    }


def get_features_config() -> dict[str, Any]:
    """Get all feature flags and toggles.

    Config section: ``features`` in config.yaml

    Returns:
        Dict of feature flags including sync, scheduler, daily-release,
        and mature-track settings.  Flags in ``_DEFAULT_FEATURE_FLAGS`` are
        present even when absent from the config file, so a fresh install
        gets the intended behaviour with no config edit.

    ⚠️ DELIBERATELY NOT CACHED. ``get_feature`` is called from the scan hot path
    (~10 per album in the skip gate, once per track via ``should_freeze_track``),
    which looks like a caching win — but the merged dict is ~60 keys and copying
    it measures at 0.37 µs either way (3.7 ms across a 1000-album scan). A cache
    here would buy nothing measurable while adding a second global that must be
    invalidated in lockstep with ``_CONFIG_CACHE``.
    """
    cfg = get_config()
    features = cfg.get("features", {})
    if not isinstance(features, dict):
        features = {}
    merged = dict(_DEFAULT_FEATURE_FLAGS)
    merged.update(features)
    return merged


def get_feature(key: str, default: Any = None) -> Any:
    """Get a single feature flag value.

    Args:
        key: Dot-separated path e.g. ``"sync_ratings_to_all_users"``
             or ``"retry_scheduler.interval_seconds"``.
        default: Fallback value.
    """
    cfg = get_features_config()
    parts = key.split(".")
    val: Any = cfg
    for part in parts:
        if isinstance(val, dict):
            val = val.get(part)
        else:
            return default
    return val if val is not None else default


# ---------------------------------------------------------------------------
# Navidrome base config (navidrome.*)  — not per-user, the shared part
# ---------------------------------------------------------------------------

def get_navidrome_base_config() -> dict[str, Any]:
    """Get base Navidrome server settings (not per-user).

    Config section: ``navidrome`` in config.yaml minus per-user overrides.

    Returns:
        Dict of shared Navidrome settings (host, port, protocol).
    """
    n = get_navidrome_config()
    return dict(n)


# ---------------------------------------------------------------------------
# Upcoming releases sources (upcoming_releases_sources or similar)
# ---------------------------------------------------------------------------

def get_upcoming_releases_sources() -> list[dict[str, Any]]:
    """Get Wikipedia scraping sources for upcoming album releases.

    Config section: ``upcoming_releases.sources`` in config.yaml — the same
    key the config page (``static/js/config.js``) reads and writes. The old
    top-level ``upcoming_releases_sources`` key is honoured as a fallback.

    Each source dict should contain:
        - ``key``: Unique source key (e.g. ``"2026_rock"``)
        - ``name``: Display name
        - ``url``: Wikipedia URL
        - ``columns``: Comma-separated column order (day, artist, album, genre)
        - ``enabled``: Whether the source should be scraped (default True)

    Returns:
        List of source dicts.
    """
    cfg = get_config()
    sources = (cfg.get("upcoming_releases") or {}).get("sources")
    if not isinstance(sources, list):
        sources = cfg.get("upcoming_releases_sources", [])
    return sources


# ---------------------------------------------------------------------------
# Search strip keywords (search.strip_keywords or normalization config)
# ---------------------------------------------------------------------------

def get_search_strip_keywords() -> list[str]:
    """Get keywords that trigger parenthetical-content removal during API searches.

    Config section: ``search.strip_keywords`` in config.yaml

    Returns:
        List of keyword strings (e.g. ``["remastered", "radio edit"]``).
    """
    cfg = get_config()
    return cfg.get("search", {}).get("strip_keywords", [
        "remastered", "remaster", "radio edit", "single version",
        "album version", "bonus track", "bonus",
    ])


# ---------------------------------------------------------------------------
# Navidrome users (navidrome_users[])
# ---------------------------------------------------------------------------

def get_navidrome_users() -> list[dict[str, Any]]:
    """Get all configured Navidrome user accounts.

    Each user may include display_name, base_url, user (username), pass,
    spotify_username, spotify_client_id, spotify_client_secret,
    lastfm_username, listenbrainz_user_token.

    Returns:
        List of user dicts.
    """
    cfg = get_config()
    return cfg.get("navidrome_users", [])


def get_navidrome_users_normalized() -> list[dict[str, str]]:
    """All configured Navidrome accounts, normalized to ``base_url``/``user``/``pass``.

    Falls back to the legacy top-level ``navidrome`` section when
    ``navidrome_users`` is empty, accepts ``username``/``password`` aliases,
    strips trailing slashes from ``base_url`` and drops entries without a
    URL — previously each consumer re-implemented this with subtly different
    fallbacks.
    """
    cfg = get_config()
    raw = cfg.get("navidrome_users") or []
    if not raw:
        nav = cfg.get("navidrome") or {}
        if isinstance(nav, dict) and (nav.get("base_url") or nav.get("user")):
            raw = [nav]
    normalized: list[dict[str, str]] = []
    for u in raw:
        if not isinstance(u, dict):
            continue
        entry = {
            "base_url": str(u.get("base_url", "") or "").rstrip("/"),
            "user": str(u.get("user", u.get("username", "")) or ""),
            "pass": str(u.get("pass", u.get("password", "")) or ""),
            # Optional: restrict this account to one Navidrome library
            # (id from getMusicFolders). Empty keeps the old single-library
            # behaviour.
            "music_folder_id": str(u.get("music_folder_id", "") or "").strip(),
        }
        if entry["base_url"]:
            normalized.append(entry)
    return normalized


def get_navidrome_first_user() -> dict[str, str]:
    """Primary Navidrome account as a normalized dict (``{}`` when unset).

    Returns ``{}`` when no USABLE Navidrome user exists — i.e. every
    configured user has an empty ``base_url`` / ``user`` / ``pass`` (e.g. a
    setup-wizard stub row).  Callers MUST treat ``{}`` as "not configured":
    building a client from empty fields produces requests to ``/rest/...``
    (no host) which fail with ``unknown url type`` — exactly the failure
    that left the import scan importing 0 artists and the ``tracks`` table
    permanently bare.

    Env fallback (``NAV_BASE_URL``/``NAV_USER``/``NAV_PASS``) is included so
    container/env-based installs resolve the same way as config-file ones.
    """
    users = get_navidrome_users_normalized()
    if users:
        first = users[0] or {}
        if all([first.get("base_url"), first.get("user"), first.get("pass")]):
            return first
        # First configured user is empty — keep scanning for a usable one
        # before giving up (some installs leave a stub row and put the real
        # creds in a later entry).
        for u in users[1:]:
            if u and all([u.get("base_url"), u.get("user"), u.get("pass")]):
                return u
        return {}
    base_url = os.environ.get("NAV_BASE_URL", "").strip().rstrip("/")
    user = os.environ.get("NAV_USER", "").strip()
    pw = os.environ.get("NAV_PASS", "").strip()
    if base_url and user and pw:
        return {
            "base_url": base_url,
            "user": user,
            "pass": pw,
            "music_folder_id": os.environ.get("NAV_MUSIC_FOLDER_ID", "").strip(),
        }
    return {}


# =============================================================================
# MusicBrainz User-Agent
# =============================================================================

_DEFAULT_MUSICBRAINZ_USER_AGENT = "Popularr/1.0 +https://github.com/M0VENTURA/Popularr"


def get_musicbrainz_user_agent() -> str:
    """Get the MusicBrainz API User-Agent string.

    Returns:
        User-Agent string identifying the application to MusicBrainz.
        MusicBrainz requires a unique UA for API access.

    Default:
        "Popularr/1.0 +https://github.com/M0VENTURA/Popularr"
    """
    cfg = get_config()
    return str(
        cfg.get("musicbrainz", {})
        .get("user_agent", _DEFAULT_MUSICBRAINZ_USER_AGENT)
    )


# =============================================================================
# AudioDB Configuration
# =============================================================================

def get_audiodb_config() -> dict[str, Any]:
    """Get AudioDB API configuration.

    Config section: ``api_integrations.audiodb`` in config.yaml

    Returns:
        Dict with keys ``api_key`` (str) and ``enabled`` (bool).

    Default API Key:
        "195003" (AudioDB demo/public key)
    """
    cfg = get_config()
    audiodb = cfg.get("api_integrations", {}).get("audiodb", {})
    return {
        "api_key": str(audiodb.get("api_key", "195003") or ""),
        "enabled": bool(audiodb.get("enabled", True)),
    }


# =============================================================================
# Database & State Directories
# =============================================================================

def get_config_directory() -> str:
    """The directory holding ``config.yaml`` — the persistent config volume.

    User-editable DATA that is not itself YAML lives beside the config file, in
    the ``config_data`` volume, so it survives a container rebuild. The genre
    vocabulary is the first such file; keeping it here rather than in the repo
    tree is what lets a user edit it from the Config page without the next
    ``docker compose build`` overwriting it.

    Returns:
        Absolute path string. Defaults to ``/config`` (``CONFIG_PATH``'s dirname).
    """
    return os.path.dirname(os.environ.get("CONFIG_PATH", "/config/config.yaml"))


def get_state_directory() -> str:
    """Get the directory for runtime state/progress files.
    Holds non-database JSON state: API rate-limiter counters, scan progress,
    playlist sessions, etc.  This is NOT the application database — the app is
    PostgreSQL-only and the DB connection is configured via PG_* / config.yaml.

    Returns:
        Absolute path string.

    Default:
        Value of env var ``SCAN_STATE_DIR``, or ``/state``.
    """
    return os.environ.get("SCAN_STATE_DIR", "/state")


def get_api_rate_limiter_state_file() -> str:
    """Get the file path for API rate limiter state persistence.

    Returns:
        Absolute path string.

    Default:
        ``/state/api_rate_limiter_state.json``
    """
    return os.path.join(get_state_directory(), "api_rate_limiter_state.json")


def get_navidrome_progress_file() -> str:
    """Get the file path for Navidrome scan progress tracking.

    Returns:
        Absolute path string (may be overridden by env var).

    Default:
        ``/state/navidrome_scan_progress.json``
    """
    return os.environ.get(
        "NAVIDROME_PROGRESS_FILE",
        os.path.join(get_state_directory(), "navidrome_scan_progress.json"),
    )


# =============================================================================
# Pre-scan Batch Configuration
# =============================================================================

def get_pre_scan_config() -> dict[str, Any]:
    """Get pre-scan task tuning parameters.

    Config section: ``filesystem.pre_scan`` in config.yaml

    Returns:
        Dict with keys ``interval_seconds``, ``batch_size``.

    Default Values:
        - interval_seconds: 120
        - batch_size: 50
    """
    cfg = get_config()
    pre_scan = cfg.get("filesystem", {}).get("pre_scan", {})
    return {
        "interval_seconds": int(pre_scan.get("interval_seconds", 120)),
        "batch_size": int(pre_scan.get("batch_size", 50)),
    }


# =============================================================================
# Filesystem Cache Configuration
# =============================================================================

def get_filesystem_cache_config() -> dict[str, Any]:
    """Get filesystem cache TTL configuration.

    Config section: ``filesystem.cache`` in config.yaml

    Returns:
        Dict with keys ``music_dir_cache_ttl``, ``downloads_dir_cache_ttl``.

    Default Values:
        - music_dir_cache_ttl: 60.0 seconds
        - downloads_dir_cache_ttl: 30.0 seconds
    """
    cfg = get_config()
    cache = cfg.get("filesystem", {}).get("cache", {})
    return {
        "music_dir_cache_ttl": float(cache.get("music_dir_cache_ttl", 60.0)),
        "downloads_dir_cache_ttl": float(cache.get("downloads_dir_cache_ttl", 30.0)),
    }


# =============================================================================
# Thread Pool Configuration
# =============================================================================

def get_thread_pool_config() -> dict[str, Any]:
    """Get thread pool size configuration.

    Config section: ``system.thread_pools`` in config.yaml

    Returns:
        Dict with keys ``max_workers`` (default: 20).

    Default Values:
        - max_workers: 20
    """
    cfg = get_config()
    pool = cfg.get("system", {}).get("thread_pools", {})
    return {
        "max_workers": int(pool.get("max_workers", 20)),
    }


# =============================================================================
# Scan Pipeline Configuration
# =============================================================================

def get_scan_pipeline_config() -> dict[str, Any]:
    """Get scan pipeline tuning parameters.

    Config section: ``scanning.pipeline`` in config.yaml

    Returns:
        Dict with keys ``batch_size``, ``page_size``, ``max_workers``,
        ``library_sync_batch_size``.

    Default Values:
        - batch_size: 50
        - page_size: 500
        - max_workers: 10
        - library_sync_batch_size: 1000
    """
    cfg = get_config()
    pipeline = cfg.get("scanning", {}).get("pipeline", {})
    return {
        "batch_size": int(pipeline.get("batch_size", 50)),
        "page_size": int(pipeline.get("page_size", 500)),
        "max_workers": int(pipeline.get("max_workers", 10)),
        "library_sync_batch_size": int(pipeline.get("library_sync_batch_size", 1000)),
    }


def get_track_timeout_seconds() -> int:
    """THE single scan-timeout knob: the per-track wall-clock allowance (s).

    Consolidated (2026-10-13): the old per-album and per-artist dials are
    gone — every scan budget is now DERIVED from this one value:

    * Per-album budget = ``track_timeout_seconds * track_count`` — each track
      of the album gets this much wall-clock, so a big compilation that must
      look up every track online is never cut off mid-progress, while a
      genuinely hung album is still bounded by the same product.  The fast
      one-shot album phases (enrichment, post-singles) get the flat allowance.
      See ``scan_stage_runner._resolve_album_budget`` / ``_scale_album_budget``.
    * Per-artist budget = fixed overhead (1800 s: Navidrome import + the
      Essentia pass, which have no per-track granularity) plus
      ``track_timeout_seconds`` times the artist's TOTAL track count — so
      "Various Artists", one artist holding every compilation in the library,
      is sized by its real work and never abandoned for being large.
      See the artist-budget block in ``popularity_pipeline``.

    ``0`` disables the safety net ENTIRELY: no album is ever skipped and no
    artist is ever abandoned.

    Config section: ``popularity.track_timeout_seconds`` in config.yaml.

    Default: 30 (s).  Clamped 10-600.
    """
    cfg = get_config()
    try:
        raw = (cfg.get("popularity") or {}).get("track_timeout_seconds", 30)
    except Exception:
        raw = 30
    if raw is None:
        return 30
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 30
    if value <= 0:
        # Explicit opt-out: no scan timeouts at all.
        return 0
    return max(10, min(value, 600))


def get_prefetch_budget_seconds() -> int:
    """Return the per-artist prefetch / post-singles enrichment budget (seconds).

    The per-artist prefetch and the per-album post-singles enrichment make
    synchronous network calls (Last.fm / ListenBrainz bulk lookups, MusicBrainz
    + Discogs release fetches, missing-release tracklists).  Each runs inside
    ``_bounded_call`` with a hard wall-clock budget; when the budget expires
    the call is abandoned and its caches stay cold for that album.  The
    default is kept LOW so a stalled bulk call is abandoned quickly and the
    scan keeps moving — the old system's key advantage.  Heavy catalogs can
    raise it in config.

    Config section: ``popularity.prefetch_budget_seconds`` in config.yaml.

    Default: 180 (3 min).  Clamped 120-1800.
    """
    cfg = get_config()
    try:
        budget = int((cfg.get("popularity") or {}).get("prefetch_budget_seconds", 180) or 180)
    except (TypeError, ValueError):
        budget = 180
    return max(120, min(budget, 1800))


# =============================================================================
# Matching & Threshold Configuration
# =============================================================================

def get_matching_thresholds() -> dict[str, Any]:
    """Get general matching threshold defaults.

    Config section: ``matching`` in config.yaml

    Returns:
        Dict with keys ``fuzzy_threshold``, ``score_threshold``.

    Default Values:
        - fuzzy_threshold: 0.80
        - score_threshold: 0.60
    """
    cfg = get_config()
    matching = cfg.get("matching", {})
    return {
        "fuzzy_threshold": float(matching.get("fuzzy_threshold", 0.80)),
        "score_threshold": float(matching.get("score_threshold", 0.60)),
    }


# =============================================================================
# Download Quality / Search Configuration
# =============================================================================

def get_search_quality_config() -> dict[str, Any]:
    """Get download search quality defaults.

    Config section: ``downloads.quality`` in config.yaml

    Returns:
        Dict with keys ``min_bitrate``, ``min_sample_rate``,
        ``min_length_seconds``, ``allow_low_quality_fallback``,
        ``fallback_min_bitrate``, ``allowed_formats``.

    Default Values:
        - min_bitrate: 192
        - min_sample_rate: 44100
        - min_length_seconds: 30
        - allow_low_quality_fallback: False
        - fallback_min_bitrate: 128
        - allowed_formats: {"flac", "mp3"}

    ``allowed_formats`` is the set of container extensions a DOWNLOAD may be
    accepted in (bare, lowercase, no dot). Only FLAC and MP3 are enabled by
    default: every other container — AIFF, WAV, ALAC, DSF, APE, WV — either
    cannot be written with tags by ``tag_file_service`` (its writer supports
    only mp3/flac/m4a/mp4, so an AIFF landed with NO metadata applied) or is
    otherwise not wanted in the library. A file whose type is not allowed is
    REJECTED at search time (never offered as a match) and, if one slips
    through, rejected from the queue at completion instead of being imported
    tagless. An empty list disables the check (accept any type).
    """
    cfg = get_config()
    quality = cfg.get("downloads", {}).get("quality", {})
    _raw_formats = quality.get("allowed_formats", ["flac", "mp3", "m4a"])
    # Normalise to bare lowercase extensions so ".FLAC", "FLAC" and "flac"
    # all mean the same type (the config page and a hand-edited config.yaml
    # can spell it either way).
    allowed_formats = {
        str(ext).strip().lower().lstrip(".")
        for ext in (_raw_formats or [])
        if str(ext).strip()
    }
    return {
        "min_bitrate": int(quality.get("min_bitrate", 192)),
        "min_sample_rate": int(quality.get("min_sample_rate", 44100)),
        "min_length_seconds": int(quality.get("min_length_seconds", 30)),
        "allow_low_quality_fallback": bool(quality.get("allow_low_quality_fallback", False)),
        "fallback_min_bitrate": int(quality.get("fallback_min_bitrate", 128)),
        "allowed_formats": allowed_formats,
    }


def get_search_fuzzy_config() -> dict[str, Any]:
    """Get library-search fuzzy matching configuration.

    Config section: ``search.fuzzy`` in config.yaml

    Returns:
        Dict with keys ``enabled`` (default True).

    When enabled (default), ``POST /api/search`` ranks results with
    ``pg_trgm`` similarity as a tiebreaker after the exact/prefix/contains
    tiers, so typo'd queries ("Sipce Girls") still surface "Spice Girls".
    Requires the ``pg_trgm`` extension + GIN trigram indexes (migration 010);
    when the extension is absent the endpoint transparently falls back to
    the legacy ranking.
    """
    cfg = get_config()
    fuzzy = cfg.get("search", {}).get("fuzzy", {})
    return {
        "enabled": bool(fuzzy.get("enabled", True)),
    }


# =============================================================================
# Queue Worker Configuration
# =============================================================================

def get_logging_config() -> dict[str, Any]:
    """Get logging configuration.

    Config section: ``logging`` in config.yaml (with a legacy fallback to the
    top-level ``log_level`` key / ``LOG_LEVEL`` env var).

    Returns:
        Dict with key ``level`` — one of ``debug``, ``info``, ``warning``,
        ``error``.  Defaults to ``info`` (debug off).
    """
    cfg = get_config()
    logging_cfg = cfg.get("logging", {}) or {}
    raw = logging_cfg.get("level") or cfg.get("log_level")
    if not raw:
        raw = os.environ.get("LOG_LEVEL") or os.environ.get("SPTNR_LOG_LEVEL") or "info"
    level = str(raw).strip().lower()
    valid = {"debug", "info", "warning", "error", "critical"}
    if level not in valid:
        level = "info"
    return {"level": level}


def get_queue_worker_config() -> dict[str, Any]:
    """Get background queue worker configuration.

    Config section: ``queue.worker`` in config.yaml

    Returns:
        Dict with keys ``interval_seconds``, ``batch_size``,
        ``max_in_flight``.

    Default Values:
        - interval_seconds: 60
        - batch_size: 50
        - max_in_flight: 15
    """
    cfg = get_config()
    worker = cfg.get("queue", {}).get("worker", {})
    return {
        "interval_seconds": int(worker.get("interval_seconds", 60)),
        "batch_size": int(worker.get("batch_size", 50)),
        "max_in_flight": int(worker.get("max_in_flight", 15)),
    }


# =============================================================================
# End of config helpers
# =============================================================================
