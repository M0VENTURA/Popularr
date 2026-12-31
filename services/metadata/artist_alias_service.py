"""Artist alternate names — one artist under many names.

Renamed or rebranded artists exist under more than one name (Electric Callboy
was Eskimo Callboy). The library can hold both, and every identity comparison
in the app compares artist NAMES — so a recording credited to the band's other
name looked like somebody else and was flagged as a cover of its own band.

This service owns the mapping and the identity merge:

* ``resolve_artist_alias(name)`` — the canonical display name for one artist
  name (the input, unchanged, when it is not a registered alias). Chains are
  followed with a cycle guard, so A→B added before B→C still resolves A→C.
* ``get_alias_group`` / ``add_alias`` / ``remove_alias`` — the page's CRUD,
  returning ``(payload, status)`` in the house style.
* The whole (tiny) table is cached with a TTL and invalidated on every write,
  because ``resolve_artist_alias`` runs inside ``names_match`` during cover
  detection — a hot path that must never issue one query per comparison.

Failure is deliberately boring: if the table cannot be read, resolution
returns the input unchanged. A missing alias map degrades to the pre-alias
behaviour (two names compared as two names), never to a crash.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any

import structlog

from db.repositories import artist_aliases as repo

logger = structlog.get_logger(__name__)

#: How long a loaded alias map is trusted before re-reading. Writes invalidate
#: immediately (``invalidate_alias_cache``), so the TTL only bounds edits made
#: OUTSIDE the app (a manual SQL fix) — it is not the freshness mechanism.
_CACHE_TTL_SECONDS = 30.0

#: MusicBrainz artist aliases change rarely; the identity group is stable.
_MB_ALIAS_TTL_SECONDS = 24.0 * 60.0 * 60.0
#: A failed lookup is retried after a short cooldown instead of on every item.
_MB_ALIAS_FAILURE_TTL_SECONDS = 5.0 * 60.0

_CACHE_LOCK = threading.Lock()
_alias_map: dict[str, str] | None = None
_alias_rows: list[dict[str, Any]] | None = None
_alias_map_at: float = 0.0

_MB_ALIAS_LOCK = threading.Lock()
_mb_alias_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_mb_alias_failed: dict[str, float] = {}
_artist_mbid_cache: dict[str, tuple[float, str]] = {}
_MBID_CACHE_TTL_SECONDS = 5.0 * 60.0

#: A guest credit: "X feat. Y", "X ft. Y", "X featuring Y", "X w/ Y".
#: Matches the markers ``split_artist_credit`` already splits on.
_GUEST_CREDIT_RE = re.compile(
    r"\s+(?:\[|\()?\s*(?:feat\.?|ft\.?|featuring|with|w/)\s+",
    re.IGNORECASE,
)
#: A multi-artist credit: "X & Y", "X, Y", "X / Y", "X and Y".
#:
#: Skipped for MusicBrainz NAME RESOLUTION (not for matching): an artist search
#: for the joined string always returns nothing, and splitting it is unsafe
#: because "Simon & Garfunkel" / "Hall & Oates" are single artists — resolving
#: the primary half alone would answer with the WRONG artist. The raw name is
#: still part of the match set; it just doesn't buy a useless MB round-trip.
_MULTI_ARTIST_CREDIT_RE = re.compile(
    r"\s+&\s+|\s+/\s+|,\s|\s+and\s+", re.IGNORECASE
)


def _musicbrainz_lookup_name(name: str) -> str:
    """The name to ask MusicBrainz about, or "" when there is nothing to ask.

    A guest credit resolves its PRIMARY artist ("The Specials feat. Rico" →
    "The Specials"), which usually exists on MusicBrainz and brings the real
    alias group. A peer-combined credit ("A & B", "A, B") is skipped: MB cannot
    resolve the joined string, and splitting could resolve the wrong act.
    """
    text = str(name or "").strip()
    if not text:
        return ""
    if _GUEST_CREDIT_RE.search(text):
        try:
            from helpers.normalization_service import split_artist_credit

            parts = split_artist_credit(text)
        except Exception:
            parts = []
        primary = str(parts[0] if parts else "").strip()
        return primary if primary and _key(primary) != _key(text) else ""
    if _MULTI_ARTIST_CREDIT_RE.search(text):
        return ""
    return text


def _musicbrainz_lookup_names(names: list[str]) -> list[str]:
    """Remap/drop combined credits, preserving order and de-duplicating."""
    out: list[str] = []
    seen: set[str] = set()
    for name in names:
        candidate = _musicbrainz_lookup_name(name)
        key = _key(candidate)
        if candidate and key not in seen:
            seen.add(key)
            out.append(candidate)
    return out


def _key(name: str) -> str:
    """The lookup key: trimmed, casefolded. (``lower`` matches the SQL side.)"""
    return str(name or "").strip().lower()


def _musicbrainz_key(name: str) -> str:
    """Spacing/punctuation-insensitive key for MusicBrainz artist names."""
    return re.sub(r"[\W_]+", " ", str(name or "").casefold()).strip()


def invalidate_alias_cache() -> None:
    """Drop the cached map — called after every write."""
    global _alias_map, _alias_rows
    with _CACHE_LOCK:
        _alias_map = None
        _alias_rows = None


def clear_musicbrainz_alias_cache() -> None:
    """Drop cached MusicBrainz alias groups (tests / explicit refreshes)."""
    with _MB_ALIAS_LOCK:
        _mb_alias_cache.clear()
        _mb_alias_failed.clear()
        _artist_mbid_cache.clear()


def _get_map() -> dict[str, str]:
    """The alias map: casefolded alias → canonical display name.

    One SELECT of the whole table per TTL window (or per write). On a read
    error the LAST GOOD map is kept; a first-load error yields an empty map
    (stamped, so a persistent failure costs one query per TTL, not one per
    comparison).
    """
    global _alias_map, _alias_rows, _alias_map_at
    with _CACHE_LOCK:
        now = time.monotonic()
        if _alias_map is not None and (now - _alias_map_at) < _CACHE_TTL_SECONDS:
            return _alias_map
        try:
            rows = repo.load_all_aliases()
            _alias_rows = [dict(row) for row in rows]
            _alias_map = {
                _key(row.get("alias_key")): str(row.get("artist") or "")
                for row in rows
                if _key(row.get("alias_key"))
            }
        except Exception as exc:
            logger.debug("Artist alias cache load failed", error=str(exc))
            if _alias_map is None:
                _alias_map = {}
                _alias_rows = []
        _alias_map_at = now
        return _alias_map


def resolve_artist_alias(name: str) -> str:
    """Canonical display name for one artist name.

    Returns the input unchanged when the name is not a registered alias, so
    callers with no aliases registered behave exactly as before. Chains are
    followed with a seen-set cycle guard (max 6 hops — a chain that deep is a
    cycle, not a real merge).
    """
    key = _key(name)
    if not key:
        return name or ""
    alias_map = _get_map()
    if key not in alias_map:
        return name
    seen: set[str] = {key}
    resolved = alias_map[key]
    for _ in range(6):
        next_key = _key(resolved)
        if not next_key or next_key in seen or next_key not in alias_map:
            break
        seen.add(next_key)
        resolved = alias_map[next_key]
    return resolved


def _local_group_names(name: str) -> list[str]:
    """Input, its canonical name, and every local alternate name in its group."""
    raw = str(name or "").strip()
    if not raw:
        return []
    canonical = resolve_artist_alias(raw)
    canonical_key = _key(canonical)
    _get_map()
    with _CACHE_LOCK:
        rows = list(_alias_rows or [])
    out: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        display = str(value or "").strip()
        key = _key(display)
        if display and key not in seen:
            seen.add(key)
            out.append(display)

    _add(raw)
    _add(canonical)
    for row in rows:
        display = str(row.get("alias") or "").strip()
        if not display:
            continue
        if _key(resolve_artist_alias(display)) == canonical_key:
            _add(display)
    return out


def _cached_mb_group(names: list[str]) -> list[str]:
    now = time.monotonic()
    with _MB_ALIAS_LOCK:
        for name in names:
            entry = _mb_alias_cache.get(_musicbrainz_key(name))
            if not entry:
                continue
            cached_at, group = entry
            if now - cached_at < _MB_ALIAS_TTL_SECONDS and group:
                return list(group)
    return []


def _remember_mb_group(group: list[str], aliases_for_lookup: list[str]) -> None:
    now = time.monotonic()
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in group:
        display = str(value or "").strip()
        key = _key(display)
        if display and key not in seen:
            seen.add(key)
            cleaned.append(display)
    if not cleaned:
        return
    stored = tuple(cleaned)
    keys = {_musicbrainz_key(name) for name in [*cleaned, *aliases_for_lookup]}
    keys = {key for key in keys if key}
    with _MB_ALIAS_LOCK:
        for key in keys:
            _mb_alias_cache[key] = (now, stored)
            _mb_alias_failed.pop(key, None)


def _musicbrainz_data_names(data: dict[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        display = str(value or "").strip()
        key = _key(display)
        if display and key not in seen:
            seen.add(key)
            out.append(display)

    _add(data.get("name"))
    for alias in data.get("aliases") or []:
        if isinstance(alias, dict):
            _add(alias.get("name"))
    return out


def _fetch_mb_artist_data(client: Any, mbid: str) -> dict[str, Any]:
    if not mbid:
        return {}
    try:
        data = client.get_artist(mbid, inc="aliases", timeout=10.0)
    except TypeError:
        try:
            data = client.get_artist(mbid, inc="aliases")
        except Exception:
            return {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _matches_mb_artist(query: str, data: dict[str, Any]) -> bool:
    target = _musicbrainz_key(query)
    if not target:
        return False
    candidates = [
        data.get("name"),
        data.get("sort-name"),
        *[
            alias.get("name")
            for alias in (data.get("aliases") or [])
            if isinstance(alias, dict)
        ],
    ]
    return any(_musicbrainz_key(value) == target for value in candidates if value)


def _lookup_mb_alias_group(
    names: list[str],
    *,
    allow_search: bool,
    require_known_mbid: bool,
) -> tuple[list[str], bool]:
    attempted = False
    try:
        client = None
        mbid = ""
        now = time.monotonic()
        for name in names:
            key = _key(name)
            cached_mbid = None
            with _MB_ALIAS_LOCK:
                entry = _artist_mbid_cache.get(key)
                if entry and (now - entry[0]) < _MBID_CACHE_TTL_SECONDS:
                    cached_mbid = entry[1]
            if cached_mbid is not None:
                mbid = cached_mbid
            else:
                try:
                    from db.repositories.metadata import fetch_artist_mbid

                    mbid = fetch_artist_mbid(None, name) or ""
                except Exception:
                    mbid = ""
                with _MB_ALIAS_LOCK:
                    _artist_mbid_cache[key] = (now, mbid)
            if mbid:
                break

        if not mbid and not require_known_mbid and allow_search:
            from api_clients.musicbrainz_http import escape_lucene_special_chars
            from services.enrichment.musicbrainz_service import get_shared_mb_client

            client = get_shared_mb_client()
            if callable(getattr(client, "is_available", None)) and not client.is_available():
                return [], False
            attempted = True
            for query_name in names[:2]:
                escaped = escape_lucene_special_chars(query_name)
                for query in (f'artist:"{escaped}"', f'alias:"{escaped}"'):
                    try:
                        results = client.search_artists(query, limit=5) or []
                    except Exception:
                        results = []
                    for result in results[:2]:
                        if not isinstance(result, dict):
                            continue
                        candidate_mbid = str(result.get("id") or "").strip()
                        if not candidate_mbid:
                            continue
                        result_names = _musicbrainz_data_names(result)
                        if any(
                            _musicbrainz_key(value) == _musicbrainz_key(query_name)
                            for value in [*result_names, result.get("sort-name")]
                            if value
                        ):
                            detail = _fetch_mb_artist_data(client, candidate_mbid)
                            if detail and _matches_mb_artist(query_name, detail):
                                return _musicbrainz_data_names(detail), True
                        else:
                            detail = _fetch_mb_artist_data(client, candidate_mbid)
                            if detail and _matches_mb_artist(query_name, detail):
                                return _musicbrainz_data_names(detail), True
        elif mbid:
            from services.enrichment.musicbrainz_service import get_shared_mb_client

            client = get_shared_mb_client()
            if callable(getattr(client, "is_available", None)) and not client.is_available():
                return [], False
            attempted = bool(getattr(client, "enabled", True))
            detail = _fetch_mb_artist_data(client, mbid)
            if detail:
                return _musicbrainz_data_names(detail), True
    except Exception as exc:
        logger.debug("MusicBrainz artist alias lookup failed", error=str(exc))
    return [], attempted


def get_artist_match_names(
    name: str,
    *,
    include_musicbrainz: bool = True,
    allow_network: bool = False,
    search_musicbrainz: bool = False,
    require_known_mbid: bool = False,
) -> list[str]:
    """Every artist name that can refer to ``name`` for matching/search.

    Includes the input, its locally configured canonical name and Alternate
    Names, plus MusicBrainz artist aliases when available. Network lookup is
    opt-in: callers pass ``allow_network=True`` (and ``search_musicbrainz=True``
    to resolve an artist by name when no library MBID is known). The result is
    cached in memory, so hot matching loops pay nothing after the first lookup.
    """
    raw = str(name or "").strip()
    if not raw:
        return []

    out: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        display = str(value or "").strip()
        key = _key(display)
        if display and key not in seen:
            seen.add(key)
            out.append(display)

    local = _local_group_names(raw)
    for value in local:
        _add(value)

    if include_musicbrainz:
        cached = _cached_mb_group(out)
        if cached:
            for value in cached:
                _add(value)
        elif allow_network:
            cache_key = _musicbrainz_key(raw)
            failed_at = 0.0
            with _MB_ALIAS_LOCK:
                failed_at = _mb_alias_failed.get(cache_key, 0.0)
            if not failed_at or (time.monotonic() - failed_at) >= _MB_ALIAS_FAILURE_TTL_SECONDS:
                # ⚠️ Do NOT search MusicBrainz for a combined credit: "X feat. Y"
                # and "X & Y" never resolve as an artist name and each cost two
                # rate-limited requests (artist: + alias:) — the reported 128
                # alias-service lookups, almost all 503s. A guest credit asks
                # about its PRIMARY artist instead; a peer-combined credit is
                # skipped (see ``_musicbrainz_lookup_name``).
                _lookup_names = _musicbrainz_lookup_names(out)
                mb_names: list[str] = []
                attempted = False
                if _lookup_names:
                    mb_names, attempted = _lookup_mb_alias_group(
                        _lookup_names,
                        allow_search=bool(search_musicbrainz),
                        require_known_mbid=bool(require_known_mbid),
                    )
                if mb_names:
                    _remember_mb_group(mb_names, out)
                    for value in mb_names:
                        _add(value)
                elif attempted:
                    with _MB_ALIAS_LOCK:
                        _mb_alias_failed[cache_key] = time.monotonic()

    return out


def get_alias_group(artist: str) -> tuple[dict[str, Any], int]:
    """Every name in this artist's group, minus the one asked for.

    Both pages of a merged pair show the SAME group: asking by either name
    resolves to the canonical artist first, so the Electric Callboy page lists
    "Eskimo Callboy" and the Eskimo Callboy page lists "Electric Callboy".

    Membership follows RESOLUTION, not the stored pointer: under a chain
    (A→B, B→C) the row for A points at B, but A belongs to C's group because
    that is where it resolves. Listing by ``artist_key`` alone would show A on
    B's page but never on C's — two pages of one group disagreeing.
    """
    artist = str(artist or "").strip()
    if not artist:
        return {"error": "artist is required"}, 400

    try:
        rows = repo.load_all_aliases()
    except Exception as exc:
        logger.error("Failed to list artist aliases", artist=artist, error=str(exc))
        return {"error": str(exc)}, 500

    canonical = resolve_artist_alias(artist)
    canonical_key = _key(canonical)

    # The group is the canonical name plus every alias that RESOLVES into it.
    # The page's OWN name is excluded — a list of one name (itself) is noise.
    members: dict[str, str] = {canonical_key: canonical}
    for row in rows:
        display = str(row.get("alias") or "").strip()
        if not display:
            continue
        if _key(resolve_artist_alias(display)) == canonical_key:
            members[_key(display)] = display

    aliases = sorted(
        (display for key, display in members.items() if key != _key(artist)),
        key=str.lower,
    )
    return {
        "success": True,
        "artist": artist,
        "canonical": canonical,
        "aliases": aliases,
    }, 200


def add_alias(artist: Any, alias: Any) -> tuple[dict[str, Any], int]:
    """Link ``alias`` to ``artist``'s group. Idempotent when already linked."""
    artist = str(artist or "").strip()
    alias = str(alias or "").strip()
    if not artist or not alias:
        return {"error": "artist and alias are required"}, 400
    if _key(artist) == _key(alias):
        return {"error": "an artist cannot be an alternate name of itself"}, 400

    canonical = resolve_artist_alias(artist)
    alias_resolved = resolve_artist_alias(alias)

    # Already in this group (either name asked, either spelling given): report
    # success with the group so the UI just re-renders it.
    if _key(alias_resolved) == _key(canonical):
        group, code = get_alias_group(artist)
        return {**group, "already": True}, code

    existing = None
    try:
        existing = repo.find_alias(_key(alias))
    except Exception as exc:
        logger.error("Artist alias lookup failed", alias=alias, error=str(exc))
        return {"error": str(exc)}, 500

    if existing:
        if _key(existing.get("artist")) == _key(canonical):
            group, code = get_alias_group(artist)
            return {**group, "already": True}, code
        # A name can only belong to one artist — re-pointing it silently would
        # tear the merge out from under whoever owns it today.
        return {
            "error": (
                f"'{alias}' is already an alternate name of "
                f"{existing.get('artist')}"
            ),
        }, 409

    try:
        inserted = repo.insert_alias(
            alias_key=_key(alias),
            alias=alias,
            artist_key=_key(canonical),
            artist=canonical,
        )
    except Exception as exc:
        logger.error(
            "Artist alias insert failed",
            artist=artist, alias=alias, error=str(exc),
        )
        return {"error": str(exc)}, 500

    if not inserted:
        # Lost a race for the key: same response as the conflict above.
        owner = repo.find_alias(_key(alias)) or {}
        return {
            "error": (
                f"'{alias}' is already an alternate name of "
                f"{owner.get('artist') or 'another artist'}"
            ),
        }, 409

    invalidate_alias_cache()
    group, code = get_alias_group(artist)
    return group, code


def remove_alias(artist: Any, alias: Any) -> tuple[dict[str, Any], int]:
    """Unlink a name from ``artist``'s group. Idempotent (gone == done).

    Two shapes of removal, because the group list shows the CANONICAL name as
    an entry on an alias's own page:

    * removing a SIBLING alias unlinks that name from the group;
    * removing the group's canonical name (or the page's own name) from an
      alias's page unlinks the page's own artist — the row binding it into
      the group — because there is no "canonical's row" to delete: under a
      plain pair the canonical never has one.
    """
    artist = str(artist or "").strip()
    alias = str(alias or "").strip()
    if not artist or not alias:
        return {"error": "artist and alias are required"}, 400

    canonical = resolve_artist_alias(artist)
    if _key(alias) in (_key(canonical), _key(artist)):
        target_alias_key = _key(artist)
    else:
        target_alias_key = _key(alias)

    try:
        repo.delete_alias_by_key(target_alias_key)
    except Exception as exc:
        logger.error(
            "Artist alias delete failed",
            artist=artist, alias=alias, error=str(exc),
        )
        return {"error": str(exc)}, 500

    invalidate_alias_cache()
    group, code = get_alias_group(artist)
    return group, code
