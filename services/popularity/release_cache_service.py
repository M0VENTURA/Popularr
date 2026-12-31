"""Artist release cache service.

Prefetches an artist's releases (albums / EPs / singles) from MusicBrainz and
Discogs into ``artist_release_cache`` so singles detection can match local
tracks against known single releases WITHOUT per-track API searches.

- MusicBrainz: two release-group searches (singles+EPs, then albums).
- Discogs: one artist-releases call (first 100 releases, role=Main), with
  format-based classification (Single / EP / Album).
- Persisted with a configurable freshness TTL (``prefetch_cache_days``,
  default 7); re-prefetch skips fresh artists PER SOURCE, so an empty
  Discogs result no longer forces a MusicBrainz re-fetch.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import text

from api_clients.musicbrainz_http import MusicBrainzHttpClient, escape_lucene_special_chars
from db.engine import db_session
# Imported as a MODULE (not ``from … import fetch_missing_release_tracklist``) so
# the name is resolved at call time: a test can patch the module attribute, and
# a future move of the function does not need this binding updated.
from services.metadata import artist_scan_service

logger = structlog.get_logger(__name__)

#: Fallback when ``features.prefetch_cache_days`` is unset. Kept as a module
#: constant so existing imports/tests keep working.
CACHE_FRESH_HOURS = 24 * 7

#: Reserved title used to remember "Discogs returned 0 releases for this
#: artist" so the prefetch gate can skip next time. Readers filter by
#: ``release_type IN ('single','ep')`` or match real track titles, so an
#: empty-typed sentinel row never leaks into single detection.
_DISCOGS_CHECKED_SENTINEL = "__discogs_checked__"


def _prefetch_cache_hours() -> float:
    """Effective prefetch freshness window in hours, from Config.

    ``features.prefetch_cache_days`` (default 7) is the single knob shared by
    the popularity and release caches, so it can be aligned with the Scan
    Behaviour windows. ``0`` means "always re-prefetch" (never fresh),
    matching the skip-window convention.
    """
    try:
        from helpers.config_helpers import get_feature

        days = get_feature("prefetch_cache_days", 7)
        return max(0.0, float(days or 0)) * 24.0
    except Exception:
        return float(CACHE_FRESH_HOURS)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _derive_musicbrainz_category(release_group: dict[str, Any]) -> str:
    """Derive the artist-page display category from a MusicBrainz release-group.

    Delegates to ``services.catalog.release_categories`` so this path and the
    in-library classifier cannot disagree — they previously did, which put the
    same release in different sections depending on whether it was owned.

    Returns a canonical category KEY.  Secondary types beyond live/compilation/
    remix (soundtrack, field recording, DJ-mix, mixtape, demo, spokenword,
    interview, audiobook, audio drama, score) now get their own section instead
    of being flattened into Studio Albums.
    """
    from services.catalog.release_categories import category_for_musicbrainz

    primary = release_group.get("primary-type") or release_group.get("primary_type") or ""
    # Search results can carry ``secondary-types`` as a comma-joined STRING
    # ("Live,Compilation"); the registry normalises that (iterating it
    # character-by-character never matched, which is what flattened every
    # live/compilation release into Studio).
    secondary = (
        release_group.get("secondary-types")
        or release_group.get("secondary_types")
        or []
    )
    return category_for_musicbrainz(str(primary), secondary)


def _derive_discogs_category(fmt_tokens: str) -> str:
    """Derive the artist-page display category from Discogs format tokens.

    Discogs format strings carry the type as explicit tokens ("CD, Album, Live",
    "2xLP, Compilation", "CD, Album, Remix").  Mapped onto the canonical
    registry so a Discogs release lands in the same section its MusicBrainz
    equivalent would.
    """
    from services.catalog.release_categories import category_for_musicbrainz

    tokens = set((fmt_tokens or "").lower().replace(",", " ").split())
    # Discogs spells it "DJ Mix" and "Mixtape" where MusicBrainz uses "DJ-mix"
    # and "Mixtape/Street"; map onto MusicBrainz's vocabulary before delegating.
    secondary: list[str] = []
    if "compilation" in tokens:
        secondary.append("compilation")
    if "soundtrack" in tokens:
        secondary.append("soundtrack")
    if "live" in tokens:
        secondary.append("live")
    if "remix" in tokens:
        secondary.append("remix")
    if "mixtape" in tokens or "street" in tokens:
        secondary.append("mixtape/street")
    if "dj" in tokens or "dj-mix" in tokens or "djmix" in tokens:
        secondary.append("dj-mix")
    if "spokenword" in tokens or "spoken word" in tokens:
        secondary.append("spokenword")

    if "ep" in tokens:
        return "ep"
    if "single" in tokens:
        return "single"
    return category_for_musicbrainz("album", secondary)


def _fallback_release_category(title: str) -> str:
    """Title-based category for cache rows persisted without one.

    Rows written before the ``category`` column existed (or from sources that
    did not expose a secondary type) only carry ``release_type`` — a live
    album / compilation / remix stored as plain ``album`` would otherwise be
    flattened into the Studio Albums bucket on the artist page.

    Returns a canonical category KEY; the registry owns the labels.  An
    unrecognisable title stays in Studio, which is the correct default when
    there is genuinely no signal to go on.
    """
    from services.catalog.release_categories import STUDIO_KEY

    try:
        from services.catalog.album_classification_service import (
            is_live_album_enhanced,
        )
    except Exception:
        is_live_album_enhanced = None

    text = (title or "").lower()
    if (is_live_album_enhanced and is_live_album_enhanced(title)) or (
        "unplugged" in text or "in concert" in text
    ):
        return "live_album"
    # ⚠️ NO COMPILATION GUESS FROM THE TITLE. This used to fall back to
    # ``detect_greatest_hits_album``, whose bare token match read real studio
    # albums as compilations. A cache row with no type stays STUDIO until a
    # scan fills the type in — absence of evidence is not evidence.
    if "soundtrack" in text or "ost" in text:
        return "soundtrack"
    if "remix" in text:
        return "remix_album"
    return STUDIO_KEY


def _cache_has_source(artist: str, source: str) -> bool:
    """True when the artist's release cache holds rows from ``source``."""
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "SELECT 1 FROM artist_release_cache "
                    "WHERE LOWER(artist) = LOWER(:artist) AND source = :source LIMIT 1"
                ),
                {"artist": artist, "source": source},
            )
            return result.fetchone() is not None
    except Exception:
        return False


def _artist_source_fresh(artist: str, source: str) -> bool:
    """True when the artist's ``source`` rows were refreshed within the TTL.

    Checked PER SOURCE so an artist whose Discogs fetch returned 0 rows does
    not force a MusicBrainz re-fetch on every scan (the old combined gate
    required a Discogs row to exist whenever a Discogs id was known, so a
    single empty Discogs result made the whole cache permanently "stale").
    """
    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "SELECT MAX(updated_at) AS latest FROM artist_release_cache "
                    "WHERE LOWER(artist) = LOWER(:artist) AND source = :source"
                ),
                {"artist": artist, "source": source},
            )
            row = result.fetchone()
        if not row or not row[0]:
            return False
        latest = row[0]
        hours = _prefetch_cache_hours()
        if hours <= 0:
            return False
        if isinstance(latest, str):
            # SQLite (and some drivers) return CURRENT_TIMESTAMP as text.
            try:
                latest = datetime.fromisoformat(latest.strip())
            except ValueError:
                return False
        if isinstance(latest, datetime):
            if latest.tzinfo is None:
                latest = latest.replace(tzinfo=timezone.utc)
            else:
                latest = latest.astimezone(timezone.utc)
            return (datetime.now(timezone.utc) - latest).total_seconds() < hours * 3600
        return False
    except Exception:
        return False


def _artist_cache_fresh(artist: str) -> bool:
    """True when the artist's MusicBrainz release rows were cached within the TTL.

    Retained for callers that only care about the primary (MusicBrainz) source.
    """
    return _artist_source_fresh(artist, "musicbrainz")


def artist_release_cache_is_fresh(artist: str, source: str = "musicbrainz") -> bool:
    """Public alias: were this artist's ``source`` release rows prefetched lately?

    Callers use it to trust the cached single/EP title list as the artist's
    complete MusicBrainz release-group answer (so a per-track release-group
    search for the same artist can be skipped).
    """
    return _artist_source_fresh(str(artist or "").strip(), source)


def get_cached_artist_release_rows(artist: str, source: str = "discogs") -> list[dict[str, Any]] | None:
    """Fresh ``artist_release_cache`` rows for the artist, or None.

    None means the cache is absent or stale (the caller should fetch the
    API). An empty list means fresh rows exist but none carry ``source``.
    Used by ``DiscogsService._get_artist_releases`` so single detection
    reuses the runner's prefetched artist page instead of re-fetching all
    Discogs pages per process.
    """
    if not _artist_source_fresh(artist, source):
        return None
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT artist, title, release_type, source, release_id, year, is_promo, category
                    FROM artist_release_cache
                    WHERE LOWER(artist) = LOWER(:artist) AND source = :source
                      AND title <> :sentinel
                """),
                {"artist": artist, "source": source, "sentinel": _DISCOGS_CHECKED_SENTINEL},
            )
            return [dict(r) for r in result.mappings().all()]
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Row read failed",
            artist=artist,
            error=str(exc),
        )
        return None


def upsert_artist_release_rows(artist: str, releases: list[dict[str, Any]]) -> None:
    """Persist Discogs release dicts (artist-releases shape) to the cache.

    Converts the in-memory release shape (``format`` list, ``id``) to the
    cache row shape (``release_type``, ``release_id``, ``is_promo``) using
    the same format-token rules as ``_fetch_discogs_releases`` — so rows
    written here and rows written by the prefetch classify identically, and
    ``DiscogsService`` can safely consume either on the next scan.
    """
    try:
        from services.enrichment.discogs_service import (
            ALBUM_FORMAT_TOKENS,
            SINGLE_FORMAT_TOKENS,
            release_format_key,
        )
    except Exception:
        return
    rows: list[dict[str, Any]] = []
    for rel in releases or []:
        if str(rel.get("role") or "Main").strip().lower() != "main":
            continue
        title = str(rel.get("title") or "").strip()
        if not title:
            continue
        fmt_tokens = release_format_key(rel.get("format")).split()
        if ALBUM_FORMAT_TOKENS.intersection(fmt_tokens):
            rtype = "album"
        elif SINGLE_FORMAT_TOKENS.intersection(fmt_tokens):
            rtype = "single"
        else:
            # No single/EP TYPE token on the row (the artist-releases
            # endpoint omits it, and ``resolve_master_formats`` only covers
            # the first ``_MAX_MASTER_FORMAT_RESOLUTIONS`` masters). This
            # used to GUESS "album" — a guess the upsert then re-applied on
            # every write, clobbering any scan-time on-demand correction
            # back to "album". Store "unknown" (""), which
            # ``_upsert_releases`` preserves over known values' absence and
            # ``_scan_releases`` resolves on demand; the confirmed answer is
            # written back by ``persist_resolved_discogs_single``.
            rtype = ""
        year = rel.get("year")
        if not isinstance(year, int) or year <= 0:
            year = None
        rows.append({
            "artist": artist,
            "title": title,
            "rtype": rtype,
            "category": _derive_discogs_category(release_format_key(rel.get("format"))),
            "source": "discogs",
            "release_id": str(rel.get("id") or "").strip() or None,
            "year": year,
            "is_promo": "promo" in fmt_tokens,
        })
    if rows:
        _upsert_releases(artist, rows)


def _upsert_releases(artist: str, rows: list[dict[str, Any]]) -> None:
    """Insert/refresh cache rows; an UNKNOWN classification never overwrites a known one.

    A format-less Discogs row is stored with ``release_type = ''`` (see
    ``_fetch_discogs_releases``). The ``ON CONFLICT`` clause below therefore
    preserves the existing ``release_type``/``is_promo`` pair whenever the
    incoming classification is unknown — without that, every 7-day re-prefetch
    would clobber a ``single`` confirmed by ``persist_resolved_discogs_single``
    back to unknown, and the next scan's fast path would miss it again. A
    FACT (album/single from real format tokens) always wins over an old value.
    """
    if not rows:
        return
    try:
        with db_session() as session:
            for row in rows:
                # ``rtype`` (upsert_artist_release_rows) or ``release_type``
                # (the _fetch_* prefetches) — both always present from current
                # callers. The old ``or …, "album")`` fallback silently
                # swallowed the legitimate UNKNOWN value "" (empty is falsy!)
                # and wrote the guessed "album" straight back, defeating the
                # unknown classification one layer down.
                _type = row.get("rtype")
                if _type is None:
                    _type = row.get("release_type")
                params = {
                    "artist": artist,
                    "title": row.get("title"),
                    "disambiguation": row.get("disambiguation"),
                    "rtype": str(_type or "").strip(),
                    "category": row.get("category", "Album"),
                    "source": row.get("source", "musicbrainz"),
                    "release_id": row.get("release_id"),
                    "year": row.get("year"),
                    "is_promo": bool(row.get("is_promo", False)),
                }
                existing = session.execute(
                    text("""
                        SELECT id FROM artist_release_cache
                        WHERE artist = :artist
                          AND title = :title
                          AND source = :source
                          AND COALESCE(release_id, '') = COALESCE(:release_id, '')
                        LIMIT 1
                    """),
                    params,
                ).fetchone()
                if existing:
                    session.execute(
                        text("""
                            UPDATE artist_release_cache
                            SET disambiguation = :disambiguation,
                                release_type = CASE
                                    WHEN :rtype = '' THEN release_type
                                    ELSE :rtype
                                END,
                                category = :category,
                                year = :year,
                                is_promo = CASE
                                    WHEN :rtype = '' THEN is_promo
                                    ELSE :is_promo
                                END,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = :id
                        """),
                        {**params, "id": existing[0]},
                    )
                else:
                    session.execute(
                        text("""
                            INSERT INTO artist_release_cache
                                (artist, title, disambiguation, release_type,
                                 category, source, release_id, year, is_promo,
                                 updated_at)
                            VALUES (:artist, :title, :disambiguation, :rtype,
                                    :category, :source, :release_id, :year,
                                    :is_promo, CURRENT_TIMESTAMP)
                        """),
                        params,
                    )
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Upsert failed",
            artist=artist,
            error=str(exc),
        )


def _fetch_musicbrainz_releases(artist: str) -> list[dict[str, Any]]:
    """Release-groups for singles/EPs and albums (two throttled calls)."""
    try:
        from services.enrichment.musicbrainz_service import (
            release_group_is_promotion_only,
            release_group_statuses,
        )

        client = MusicBrainzHttpClient(enabled=True)
        escaped = escape_lucene_special_chars(artist)
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        status_unknown_singles: list[dict[str, Any]] = []
        queries = {
            "single": f'artist:"{escaped}" AND (primarytype:single OR primarytype:ep)',
            "album": f'artist:"{escaped}" AND primarytype:album',
        }
        for query in queries.values():
            for rg in client.search_release_groups(query, limit=100) or []:
                title = str(rg.get("title") or "").strip()
                primary = str(rg.get("primary-type") or "").lower()
                if not title or primary not in ("album", "ep", "single"):
                    continue
                year = None
                fdate = str(rg.get("first-release-date") or "")
                if len(fdate) >= 4 and fdate[:4].isdigit():
                    year = int(fdate[:4])
                row = {
                    "title": title,
                    "disambiguation": str(rg.get("disambiguation") or "").strip(),
                    "release_type": primary,
                    "category": _derive_musicbrainz_category(rg),
                    "source": "musicbrainz",
                    "release_id": str(rg.get("id") or "").strip() or None,
                    "year": year,
                    "is_promo": release_group_is_promotion_only(rg),
                }
                key = (
                    str(row["release_id"] or title.casefold()),
                    primary,
                    row["disambiguation"].casefold(),
                )
                previous = merged.get(key)
                if previous is None or (previous.get("is_promo") and not row["is_promo"]):
                    merged[key] = row
                if primary in ("single", "ep") and not release_group_statuses(rg):
                    status_unknown_singles.append(rg)

        # ⭐ ONE ROW PER SINGLE: a promo-only release group and the official one
        # can share title, type and disambiguation under DIFFERENT release-group
        # ids (a promo pressing of the same single). They are the same single —
        # the official group wins and the promo duplicate is dropped instead of
        # surviving as a second row (which made the cached single list flag the
        # single as promo and displayed it twice).
        official_keys = {
            (
                str(row.get("title") or "").casefold(),
                str(row.get("release_type") or ""),
                str(row.get("disambiguation") or "").casefold(),
            )
            for row in merged.values()
            if not row.get("is_promo")
        }
        for key, row in list(merged.items()):
            if not row.get("is_promo"):
                continue
            row_key = (
                str(row.get("title") or "").casefold(),
                str(row.get("release_type") or ""),
                str(row.get("disambiguation") or "").casefold(),
            )
            if row_key in official_keys:
                merged.pop(key, None)

        # The release-group search index does not always carry nested release
        # statuses. Promotion release-groups must still be flagged so promo
        # singles are capped at medium confidence, not silently promoted high.
        if status_unknown_singles:
            promo_group_ids: set[str] = set()
            promo_titles: set[str] = set()
            try:
                promo_releases = client.search_releases(
                    f'artist:"{escaped}" AND status:promotion', limit=100
                ) or []
                group_ids: list[str] = []
                for rel in promo_releases:
                    if not isinstance(rel, dict):
                        continue
                    rg = rel.get("release-group")
                    if isinstance(rg, dict):
                        gid = str(rg.get("id") or "").strip()
                    else:
                        gid = str(
                            rel.get("release-group-id")
                            or (rg if isinstance(rg, str) else "")
                            or ""
                        ).strip()
                    if gid and gid not in group_ids:
                        group_ids.append(gid)
                for gid in group_ids[:50]:
                    try:
                        detail = client.get_release_group(gid, inc="releases")
                    except Exception:
                        continue
                    if not isinstance(detail, dict):
                        continue
                    if release_group_is_promotion_only(detail):
                        promo_group_ids.add(gid)
                        detail_title = str(detail.get("title") or "").strip()
                        if detail_title:
                            promo_titles.add(detail_title.casefold())
            except Exception:
                promo_group_ids.clear()
                promo_titles.clear()
            for row in merged.values():
                if row.get("release_type") not in ("single", "ep"):
                    continue
                if (
                    (row.get("release_id") and row["release_id"] in promo_group_ids)
                    or row.get("title", "").casefold() in promo_titles
                ):
                    row["is_promo"] = True
        return list(merged.values())
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] MB fetch failed",
            artist=artist,
            error=str(exc),
        )
        return []


def _fetch_discogs_releases(artist: str, discogs_artist_id: str) -> list[dict[str, Any]]:
    """One Discogs artist-releases call; classify by format (role=Main only)."""
    try:
        from api_clients.discogs_http import DiscogsHttpClient
        from helpers.config_helpers import get_config
        from services.enrichment.discogs_service import (
            ALBUM_FORMAT_TOKENS,
            SINGLE_FORMAT_TOKENS,
            release_format_key,
        )
        token = ""
        try:
            api_cfg: dict[str, Any] = get_config().get("api_integrations") or {}
            discogs_cfg: dict[str, Any] = api_cfg.get("discogs") or {}
            token = str(discogs_cfg.get("token") or "")
        except Exception:
            token = ""
        if not token or token.lower() in ("your_discogs_token", "your_token", "placeholder"):
            return []
        client = DiscogsHttpClient(token=token)
        # All pages — a single page of 100 can miss older singles of
        # catalogue-heavy artists (Discogs caps pages at 100 releases).
        releases = client.get_artist_releases_all(discogs_artist_id, max_pages=10) or []
        # Same master-format resolution the in-memory single-detection path
        # uses — format-less master rows would otherwise classify as albums.
        from services.enrichment.discogs_service import resolve_master_formats
        resolve_master_formats(releases, client)
        out: list[dict[str, Any]] = []
        for rel in releases:
            if str(rel.get("role") or "Main").strip().lower() != "main":
                continue
            title = str(rel.get("title") or "").strip()
            if not title:
                continue
            fmt_tokens = release_format_key(rel.get("format")).split()
            if ALBUM_FORMAT_TOKENS.intersection(fmt_tokens):
                rtype = "album"
            elif SINGLE_FORMAT_TOKENS.intersection(fmt_tokens):
                rtype = "single"
            else:
                # No single/EP TYPE token on the row (the artist-releases
                # endpoint omits it, and ``resolve_master_formats`` only covers
                # the first ``_MAX_MASTER_FORMAT_RESOLUTIONS`` masters). This
                # used to GUESS "album" — a guess the upsert then re-applied on
                # every prefetch, clobbering any scan-time on-demand
                # correction back to "album". Store "unknown" ("") instead;
                # ``_scan_releases`` resolves these rows on demand and
                # ``persist_resolved_discogs_single`` writes the answer back.
                rtype = ""
            year = None
            raw_year = rel.get("year")
            if isinstance(raw_year, int) and raw_year > 0:
                year = raw_year
            out.append({
                "title": title,
                "release_type": rtype,
                "category": _derive_discogs_category(release_format_key(rel.get("format"))),
                "source": "discogs",
                "release_id": str(rel.get("id") or "").strip() or None,
                "year": year,
                "is_promo": "promo" in fmt_tokens,
            })
        return out
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Discogs fetch failed",
            artist=artist,
            error=str(exc),
        )
        return []


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def prefetch_artist_releases(artist: str, discogs_artist_id: str = "") -> dict[str, Any]:
    """Pull an artist's releases into ``artist_release_cache``.

    Skips each SOURCE refreshed within the TTL. Returns per-source counts.

    The gate is PER SOURCE: MusicBrainz freshness is independent of Discogs.
    The old combined gate (``fresh AND (has discogs rows OR no discogs id)``)
    meant that whenever a Discogs id was known but the Discogs fetch returned
    0 rows, the cache was permanently "stale" and MusicBrainz was re-fetched
    on every scan — the reported "prefetch runs again every restart".
    """
    if not artist:
        return {"musicbrainz": 0, "discogs": 0}

    out: dict[str, Any] = {"musicbrainz": 0, "discogs": 0}

    if not _artist_source_fresh(artist, "musicbrainz"):
        mb_rows = _fetch_musicbrainz_releases(artist)
        _upsert_releases(artist, mb_rows)
        out["musicbrainz"] = len(mb_rows)

    if discogs_artist_id and not _artist_source_fresh(artist, "discogs"):
        discogs_rows = _fetch_discogs_releases(artist, discogs_artist_id)
        _upsert_releases(artist, discogs_rows)
        out["discogs"] = len(discogs_rows)
        # Remember the check even when Discogs returned nothing, so the next
        # scan can skip. The sentinel is filtered out of every reader (it has
        # no single/EP type and a reserved title that matches no track).
        if not discogs_rows:
            _mark_discogs_checked(artist)

    if out["musicbrainz"] or out["discogs"]:
        logger.info(
            "[RELEASE_CACHE] Artist releases cached",
            artist=artist,
            mb_count=out["musicbrainz"],
            discogs_count=out["discogs"],
        )
    return out


def _mark_discogs_checked(artist: str) -> None:
    """Record that the Discogs prefetch ran for ``artist`` (even with 0 rows).

    Writes one reserved row so ``_artist_source_fresh(artist, "discogs")``
    becomes True and the prefetch skips next time. Every reader excludes it:
    the single/EP title queries filter on ``release_type``, the missing-releases
    diff filters on ``source = 'musicbrainz'``, and single detection matches by
    real track title.
    """
    try:
        with db_session() as session:
            existing = session.execute(
                text("""
                    SELECT id FROM artist_release_cache
                    WHERE artist = :artist
                      AND title = :title
                      AND source = 'discogs'
                    LIMIT 1
                """),
                {"artist": artist, "title": _DISCOGS_CHECKED_SENTINEL},
            ).fetchone()
            if existing:
                session.execute(
                    text("""
                        UPDATE artist_release_cache
                        SET updated_at = CURRENT_TIMESTAMP
                        WHERE id = :id
                    """),
                    {"id": existing[0]},
                )
            else:
                session.execute(
                    text("""
                        INSERT INTO artist_release_cache
                            (artist, title, disambiguation, release_type, category,
                             source, release_id, year, is_promo, updated_at)
                        VALUES (:artist, :title, '', '', '', 'discogs', NULL, NULL,
                                FALSE, CURRENT_TIMESTAMP)
                    """),
                    {"artist": artist, "title": _DISCOGS_CHECKED_SENTINEL},
                )
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Discogs-checked marker write failed",
            artist=artist,
            error=str(exc),
        )


def get_artist_single_titles(artist: str, source: str | None = None) -> set[str]:
    """Single/EP titles known for the artist, lowercased.

    ``source``: ``"musicbrainz"``, ``"discogs"``, or None for both.
    """
    try:
        source_clause = ""
        params: dict[str, Any] = {"artist": artist}
        if source:
            source_clause = " AND source = :source"
            params["source"] = source
        with db_session() as session:
            result = session.execute(
                text(f"""
                    SELECT DISTINCT title FROM artist_release_cache
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND release_type IN ('single', 'ep')
                      {source_clause}
                """),
                params,
            )
            return {str(r[0]).strip().lower() for r in result.fetchall() or [] if r[0]}
    except Exception:
        return set()


def get_artist_promo_titles(artist: str, source: str = "discogs") -> set[str]:
    """Promotional single/EP titles known for the artist, lowercased."""
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT DISTINCT title FROM artist_release_cache
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND source = :source
                      AND release_type IN ('single', 'ep')
                      AND COALESCE(is_promo, FALSE) = TRUE
                """),
                {"artist": artist, "source": source},
            )
            return {str(r[0]).strip().lower() for r in result.fetchall() or [] if r[0]}
    except Exception:
        return set()


def persist_resolved_discogs_single(
    artist: str, release_id: str, is_promo: bool
) -> bool:
    """Record that a cached Discogs release was confirmed as a single.

    The artist-releases endpoint does not carry the single/EP TYPE token, so
    ``_fetch_discogs_releases`` stores such rows with an UNKNOWN classification
    (``release_type = ''``). When ``DiscogsService._scan_releases`` resolves a
    title-matching row's format on demand and confirms it as a single, this
    writes that answer back — otherwise it died with the process and every
    scan re-paid the Discogs release-detail call while the next scan's fast
    path (``get_artist_single_titles``) never saw the title.

    UPDATE-only by design: a global-search match whose release the artist's
    prefetch never cached must not invent cache rows — the prefetch owns the
    row set, this only corrects a classification. Returns True when a row was
    actually changed.
    """
    artist = str(artist or "").strip()
    release_id = str(release_id or "").strip()
    if not artist or not release_id:
        return False
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    UPDATE artist_release_cache
                    SET release_type = 'single',
                        is_promo = :is_promo,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND source = 'discogs'
                      AND release_id = :release_id
                      AND (COALESCE(release_type, '') <> 'single'
                           OR COALESCE(is_promo, FALSE) <> :is_promo)
                """),
                {
                    "artist": artist,
                    "release_id": release_id,
                    "is_promo": bool(is_promo),
                },
            )
            return bool(result.rowcount)
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Single classification write-back failed",
            artist=artist,
            release_id=release_id,
            error=str(exc),
        )
        return False


# ---------------------------------------------------------------------------
# Missing-releases gap detection + tracklists (cache-driven)
# ---------------------------------------------------------------------------

def _norm_release_title(title: str) -> str:
    """Normalize a release title for library-vs-cache comparison."""
    import re as _re
    return _re.sub(r"\s+", " ", (title or "").strip().lower())


def _library_albums(artist: str) -> set[str]:
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT DISTINCT album FROM tracks
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                      AND album IS NOT NULL AND TRIM(album) <> ''
                """),
                {"artist": artist},
            )
            return {_norm_release_title(r[0]) for r in result.fetchall() or [] if r[0]}
    except Exception:
        return set()


def _library_album_context(
    artist: str,
) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Library album titles, release-group ids and subtitles for *artist*."""
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT album, musicbrainz_releasegroupid,
                           release_group_disambiguation, albumversion, release_title
                    FROM tracks
                    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
                      AND album IS NOT NULL AND TRIM(album) <> ''
                """),
                {"artist": artist},
            )
            titles: set[str] = set()
            rgids: set[str] = set()
            subtitles: dict[str, set[str]] = {}
            for row in result.fetchall() or []:
                title = str(row[0] or "").strip()
                norm = _norm_release_title(title)
                if not norm:
                    continue
                titles.add(norm)
                rgid = str(row[1] or "").strip()
                if rgid:
                    rgids.add(rgid)
                for raw_sub in (row[2], row[3], row[4]):
                    sub = _norm_release_title(str(raw_sub or ""))
                    if sub and sub != norm:
                        subtitles.setdefault(norm, set()).add(sub)
            return titles, rgids, subtitles
    except Exception:
        return _library_albums(artist), set(), {}


def _release_identity_is_owned(
    norm_title: str,
    disambiguation: str,
    release_id: str,
    library_titles: set[str],
    library_rgids: set[str],
    library_subtitles: dict[str, set[str]],
) -> bool:
    if release_id and release_id in library_rgids:
        return True
    if norm_title not in library_titles:
        return False
    disambiguation_norm = _norm_release_title(disambiguation)
    if disambiguation_norm:
        return disambiguation_norm in (library_subtitles.get(norm_title) or set())
    return True


def _library_track_titles(artist: str) -> set[str]:
    """Normalised titles of every track by the artist already in the library."""
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT DISTINCT title FROM tracks
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                      AND title IS NOT NULL AND TRIM(title) <> ''
                """),
                {"artist": artist},
            )
            return {_norm_release_title(r[0]) for r in result.fetchall() or [] if r[0]}
    except Exception:
        return set()


def refresh_missing_releases_for_artist(artist: str) -> dict[str, Any]:
    """Compare the cached artist releases against the library and persist gaps."""
    if not artist:
        return {"missing": 0}
    library, library_rgids, library_subtitles = _library_album_context(artist)
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT DISTINCT title, disambiguation, release_type, category,
                                    year, release_id, source
                    FROM artist_release_cache
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND source = 'musicbrainz'
                """),
                {"artist": artist},
            )
            cached = [dict(r) for r in result.mappings().all()]
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Missing-releases read failed",
            artist=artist,
            error=str(exc),
        )
        return {"missing": 0}

    seen: set[str] = set()
    existing_categories: dict[str, str] = {}
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT title, category FROM missing_releases
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND category IS NOT NULL AND TRIM(category) <> ''
                """),
                {"artist": artist},
            )
            for row in result.fetchall() or []:
                t = str(row[0] or "").strip()
                cat = str(row[1] or "").strip()
                if t and cat:
                    existing_categories[_norm_release_title(t)] = cat
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Existing missing-releases categories read failed",
            artist=artist,
            error=str(exc),
        )

    missing_rows: list[dict[str, Any]] = []
    library_tracks = _library_track_titles(artist)
    for row in cached:
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        norm = _norm_release_title(title)
        disambiguation = str(row.get("disambiguation") or "").strip()
        release_id = str(row.get("release_id") or "").strip()
        if _release_identity_is_owned(
            norm, disambiguation, release_id,
            library, library_rgids, library_subtitles,
        ):
            continue
        identity_key = release_id or f"{norm}|{_norm_release_title(disambiguation)}"
        if identity_key in seen:
            continue
        seen.add(identity_key)
        status_key = f"{norm}|{_norm_release_title(disambiguation)}"
        rtype = str(row.get("release_type") or "album").lower()
        year = row.get("year")
        if rtype == "single":
            if norm in library_tracks:
                continue
            category = "Single"
        elif rtype == "ep":
            category = "EP"
        else:
            category = str(row.get("category") or "").strip()
            if not category:
                category = _fallback_release_category(title)
            if category.lower() == "album":
                existing = existing_categories.get(status_key) or existing_categories.get(norm)
                if existing and existing.lower() != "album":
                    category = existing
        missing_rows.append({
            "release_id": release_id or f"{artist}-{norm}",
            "title": title,
            "disambiguation": disambiguation,
            "primary_type": rtype,
            "first_release_date": str(year) if isinstance(year, int) else None,
            "category": category,
            "source": str(row.get("source") or "musicbrainz"),
        })

    try:
        with db_session() as session:
            existing = session.execute(
                text("""
                    SELECT id, title, disambiguation, release_id, category
                    FROM missing_releases
                    WHERE LOWER(artist) = LOWER(:artist)
                """),
                {"artist": artist},
            )
            replace_ids: list[int] = []
            for row in existing.fetchall() or []:
                rid = row[0]
                rtitle = str(row[1] or "")
                if not rtitle:
                    continue
                norm = _norm_release_title(rtitle)
                rdisambig = str(row[2] or "").strip()
                rrelease_id = str(row[3] or "").strip()
                rcategory = str(row[4] or "").strip().lower()
                identity_key = rrelease_id or f"{norm}|{_norm_release_title(rdisambig)}"
                if (
                    identity_key in seen
                    or _release_identity_is_owned(
                        norm, rdisambig, rrelease_id,
                        library, library_rgids, library_subtitles,
                    )
                    or (rcategory == "single" and norm in library_tracks)
                ):
                    replace_ids.append(rid)
            for rid in replace_ids:
                session.execute(
                    text("DELETE FROM missing_releases WHERE id = :id"),
                    {"id": rid},
                )
            for item in missing_rows:
                session.execute(
                    text("""
                        INSERT INTO missing_releases
                            (artist, release_id, title, disambiguation, primary_type,
                             first_release_date, category, last_checked)
                        VALUES (:artist, :release_id, :title, :disambiguation,
                                :primary_type, :fdate, :category, CURRENT_TIMESTAMP)
                    """),
                    {**item, "artist": artist, "fdate": item.get("first_release_date")},
                )
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Missing-releases persist failed",
            artist=artist,
            error=str(exc),
        )

    return {"missing": len(missing_rows)}


def populate_missing_release_tracklists(artist: str, limit: int = 5) -> dict[str, Any]:
    """Fetch tracklists for missing releases and store them for queue matching."""
    if not artist:
        return {"fetched": 0}

    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT release_id, title, primary_type, category
                    FROM missing_releases
                    WHERE LOWER(artist) = LOWER(:artist)
                      AND (tracklist IS NULL OR tracklist = '[]')
                    ORDER BY last_checked ASC NULLS FIRST
                    LIMIT :limit
                """),
                {"artist": artist, "limit": limit},
            )
            missing = [dict(r) for r in result.mappings().all()]
    except Exception as exc:
        logger.debug(
            "[RELEASE_CACHE] Missing-releases query failed",
            artist=artist,
            error=str(exc),
        )
        return {"fetched": 0}

    if not missing:
        return {"fetched": 0}

    fetched = 0
    for row in missing:
        release_id = str(row.get("release_id") or "").strip()
        if not release_id:
            continue
        # Delegated to the artist-scan service, which owns the missing-releases
        # table and knows that ``release_id`` holds a release-GROUP id.
        #
        # This loop used to call ``get_release(release_id, inc="recordings")``
        # directly on a freshly-constructed MusicBrainzHttpClient. Two problems,
        # both silent:
        #   1. a release-GROUP id 404s ``get_release``, so EVERY fetch raised,
        #      was caught, and left the row's tracklist NULL — the cache could
        #      never fill; and
        #   2. the raw client bypassed ``get_shared_mb_client()``, so these
        #      requests carried their own HTTP session (they still shared the
        #      module-level 1 req/s throttle, but nothing else).
        # ``fetch_missing_release_tracklist`` resolves the group via
        # ``_resolve_mb_release``, caches the result, and uses the shared client.
        titles = artist_scan_service.fetch_missing_release_tracklist(release_id, artist)
        if titles:
            fetched += 1

    return {"fetched": fetched}
