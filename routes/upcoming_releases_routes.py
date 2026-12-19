"""Upcoming releases routes — migrated from old app.py.

Uses ``services.enrichment.musicbrainz_service`` for all MusicBrainz lookups
to ensure proper rate limiting, User-Agent, and Lucene-escaping.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

import structlog
from quart import Blueprint, jsonify, request
from sqlalchemy import text

from api_clients.discogs_http import DiscogsHttpClient
from api_clients.musicbrainz_http import MusicBrainzHttpClient, escape_lucene_special_chars
from db.engine import db_session
from helpers.config_helpers import get_api_integration
from services.upcoming_releases.matching_service import match_to_musicbrainz
from services.upcoming_releases.musicbrainz_fetcher_service import (
    GLOBAL_SOURCE_NAME,
    get_refresh_status,
    start_musicbrainz_refresh,
)
from services.upcoming_releases.wikipedia_scraper_service import get_release_window, scrape

logger = structlog.get_logger(__name__)

upcoming_bp = Blueprint("upcoming_releases", __name__, url_prefix="/api/upcoming-releases")

# Shared MusicBrainz client (lazy-init, respects 1 req/sec rate limit)
_mb_client: MusicBrainzHttpClient | None = None


def _get_mb_client() -> MusicBrainzHttpClient:
    global _mb_client
    if _mb_client is None:
        _mb_client = MusicBrainzHttpClient(enabled=True)
    return _mb_client


def _search_musicbrainz_release_group(artist: str, album: str, track: str = "") -> list[dict[str, Any]]:
    """Search MusicBrainz release-groups with proper rate limiting and escaping."""
    client = _get_mb_client()
    parts = []
    if artist:
        parts.append(f'artist:"{escape_lucene_special_chars(artist)}"')
    if album:
        parts.append(f'release:"{escape_lucene_special_chars(album)}"')
    if track:
        parts.append(f'recording:"{escape_lucene_special_chars(track)}"')
        
    query = " AND ".join(parts) if parts else (escape_lucene_special_chars(artist or album or track))
    return client.search_release_groups(query, limit=20)


def _fetch_release_group_genres(release_group_mbid: str) -> list[str]:
    """Genre/tag names for a release group, strongest first. Never raises.

    One extra MusicBrainz call per match, through the shared rate-limited
    client — the same ``get_release_group(..., inc="genres+tags")`` the scan's
    genre pass uses, so the names an upcoming row shows are the same names the
    library would end up with.

    Deliberately best-effort: a candidate confirmed while MusicBrainz is rate
    limited simply gets its label on a later refresh. Failing the match itself
    because a cosmetic label could not be fetched would be the wrong trade.
    """
    if not release_group_mbid:
        return []
    try:
        rg = _get_mb_client().get_release_group(release_group_mbid, inc="genres+tags") or {}
    except Exception as exc:
        logger.debug(
            "Upcoming release genre fetch failed",
            release_group_mbid=release_group_mbid,
            error=str(exc),
        )
        return []

    # Same precedence the scan uses: the curated ``genres`` list wins over the
    # free-form ``tags``, which is a folksonomy rather than a vocabulary.
    entries = rg.get("genres") or rg.get("tags") or []

    from services.catalog.upcoming_genre_labels import genre_names_by_vote

    return genre_names_by_vote(entries)


def _genre_columns(release_group_mbid: str) -> dict[str, Any]:
    """The two genre columns for one release, ready for an UPDATE."""
    names = _fetch_release_group_genres(release_group_mbid)
    if not names:
        return {}
    return _genre_columns_from_names(names)


def _decode_genre_json(release: dict[str, Any]) -> dict[str, Any]:
    """The release's genre labels as plain lists.

    ``musicbrainz_genres`` is stored as JSON; the column comes back from SQLite
    as a string and from PostgreSQL's JSONB as an already-decoded list, so both
    shapes are accepted. ``sub_genres`` is recomputed here rather than stored, so
    improving the genre vocabulary improves every existing row.
    """
    from services.catalog.upcoming_genre_labels import describe_release_genres

    raw = release.get("musicbrainz_genres")
    names: list[Any]
    if isinstance(raw, str):
        try:
            names = json.loads(raw) if raw.strip() else []
        except (TypeError, ValueError):
            names = []
    elif isinstance(raw, (list, tuple)):
        names = list(raw)
    else:
        names = []

    if not names:
        return {"main_genres": [], "sub_genres": []}
    return describe_release_genres(names)


def _genre_columns_from_names(names: list[Any]) -> dict[str, Any]:
    """The two genre-column values for one row, ready for an UPDATE."""
    from services.catalog.upcoming_genre_labels import describe_release_genres

    labels = describe_release_genres(names)
    return {
        "genres_json": json.dumps(list(names), ensure_ascii=False),
        "main_json": json.dumps(labels["main_genres"], ensure_ascii=False),
    }


def _persist_match_result(release_id: int, result: dict[str, Any]) -> None:
    """Persist a pipeline match outcome (matched / candidate / unmatched)."""
    status = result.get("status", "unmatched")
    score = float(result.get("score") or 0.0)
    now = datetime.now().isoformat()
    candidates = result.get("candidates") or []
    
    with db_session() as session:
        if status == "matched" and candidates:
            best = candidates[0]
            release_date = (best.get("first_release_date") or "")[:10]
            primary_type = str(
                best.get("primary-type") or best.get("primary_type") or best.get("category") or ""
            )
            # Genre labels are fetched OUTSIDE the transaction: it is a network
            # call and holding the write open for it would be a lock held
            # across a MusicBrainz round trip.
            genres = _genre_columns(str(best.get("mbid") or ""))
            session.execute(
                text("""UPDATE upcoming_releases SET
                        release_group_mbid = :mbid,
                        match_source = 'auto_match',
                        mbid_match_status = 'matched',
                        mbid_match_score = :score,
                        mbid_confidence = 'high',
                        mbid_source = 'auto_match',
                        mbid_last_checked_at = :checked,
                        candidate_release_group_mbid = NULL,
                        release_date = CASE
                            WHEN release_date IS NULL OR (:date IS NOT NULL AND :date < release_date)
                                THEN :date
                            ELSE release_date
                        END,
                        primary_type = :ptype,
                        musicbrainz_genres = COALESCE(:genres_json, musicbrainz_genres),
                        main_genres = COALESCE(:main_json, main_genres)
                    WHERE id = :id"""),
                {"mbid": best.get("mbid"), "score": score, "checked": now,
                 "date": release_date or None, "ptype": primary_type, "id": release_id,
                 "genres_json": genres.get("genres_json"),
                 "main_json": genres.get("main_json")},
            )
            try:
                session.commit()
            except Exception:
                pass
        elif status == "candidate" and candidates:
            best = candidates[0]
            session.execute(
                text("""UPDATE upcoming_releases SET
                        candidate_release_group_mbid = :mbid,
                        mbid_match_status = 'candidate',
                        mbid_match_score = :score,
                        mbid_confidence = 'medium',
                        mbid_source = 'auto_candidate',
                        mbid_last_checked_at = :checked
                    WHERE id = :id"""),
                {"mbid": best.get("mbid"), "score": score, "checked": now, "id": release_id},
            )
            try:
                session.commit()
            except Exception:
                pass
        else:
            session.execute(
                text("""UPDATE upcoming_releases SET
                        mbid_match_status = 'unmatched',
                        mbid_match_score = :score,
                        mbid_confidence = NULL,
                        mbid_source = NULL,
                        mbid_last_checked_at = :checked,
                        candidate_release_group_mbid = NULL
                    WHERE id = :id"""),
                {"score": score, "checked": now, "id": release_id},
            )
            try:
                session.commit()
            except Exception:
                pass


@upcoming_bp.route("", methods=["GET"])
def api_upcoming_releases() -> Any:
    """Get upcoming releases with collection/queue annotations and pagination."""
    try:
        release_filter = (request.args.get("filter", "") or "all").strip().lower()
        if release_filter not in ("all", "collection", "discovered"):
            release_filter = "all"
            
        if (request.args.get("collection") or "").strip().lower() == "true":
            release_filter = "collection"
            
        source_filter = (request.args.get("source", "") or "").strip()
        include_queue = request.args.get("include_queue", "").strip().lower() == "true"
        page = max(1, request.args.get("page", 1, type=int))
        limit = max(1, min(request.args.get("limit", 50, type=int), 1000))
        hide_in_library = request.args.get("hide_in_library", "1").strip().lower() != "0"
        window_days = max(0, request.args.get("window", 0, type=int))
        # ⚠️ ``split=recent`` INTERLEAVES RECENT-PAST AND UPCOMING.
        #
        # The dashboard's card is 50 rows. Ordering strictly "future first" is
        # right for a dedicated Upcoming page, but on a card it meant the last
        # few weeks — releases that came out days ago, which the user still
        # wants to see and still might not have — never appeared at all
        # (reported: "it's not showing the last 3 weeks"). ``split`` keeps both
        # halves on one page by fetching each side and merging them.
        split_mode = (request.args.get("split") or "").strip().lower()
        if split_mode not in ("", "recent"):
            split_mode = ""

        where_sql = ""
        params: dict[str, Any] = {}
        
        if source_filter and source_filter != "all":
            if source_filter == "musicbrainz_daily_collection":
                where_sql = " WHERE source = 'MusicBrainz Daily Collection'"
            else:
                where_sql = " WHERE COALESCE(source_key, source) = :source_key"
                params["source_key"] = source_filter

        try:
            _win_start, _win_end = get_release_window()
            _date_clause = (
                " (release_date IS NULL"
                " OR release_date BETWEEN :win_start AND :win_end"
                " OR (LENGTH(release_date) = 4 AND release_date BETWEEN :win_start_year AND :win_end_year))"
            )
            where_sql = (
                f" WHERE {_date_clause}"
                if not where_sql
                else where_sql + f" AND {_date_clause}"
            )
            params["win_start"] = _win_start.strftime("%Y-%m-%d")
            params["win_end"] = _win_end.strftime("%Y-%m-%d")
            params["win_start_year"] = _win_start.strftime("%Y")
            params["win_end_year"] = _win_end.strftime("%Y")
        except Exception:
            pass

        if window_days > 0:
            _today = datetime.now().date()
            _tight_clause = (
                " (release_date IS NULL"
                " OR release_date BETWEEN :win7_start AND :win7_end"
                " OR (LENGTH(release_date) = 4 AND release_date BETWEEN :win7_start_year AND :win7_end_year))"
            )
            where_sql = (
                f" WHERE {_tight_clause}"
                if not where_sql
                else where_sql + f" AND {_tight_clause}"
            )
            params["win7_start"] = (_today - timedelta(days=window_days)).isoformat()
            params["win7_end"] = (_today + timedelta(days=window_days)).isoformat()
            params["win7_start_year"] = str((_today - timedelta(days=window_days)).year)
            params["win7_end_year"] = str((_today + timedelta(days=window_days)).year)

        if hide_in_library:
            # Keyed on ARTIST+ALBUM, which is the right test: a NEW album by an
            # artist you own does not match (its album name is new), so it still
            # shows. Only the exact album you already have is hidden.
            _lib_clause = """NOT EXISTS (
                SELECT 1 FROM (
                    SELECT DISTINCT
                        LOWER(REGEXP_REPLACE(
                            COALESCE(NULLIF(t.album_artist, ''), t.artist),
                            '[^a-zA-Z0-9]', '', 'g')) AS artist_key,
                        LOWER(REGEXP_REPLACE(t.album, '[^a-zA-Z0-9]', '', 'g')) AS album_key
                    FROM tracks t
                ) lib
                WHERE lib.artist_key = LOWER(REGEXP_REPLACE(
                        upcoming_releases.artist_name, '[^a-zA-Z0-9]', '', 'g'))
                  AND lib.album_key = LOWER(REGEXP_REPLACE(
                        upcoming_releases.album_name, '[^a-zA-Z0-9]', '', 'g'))
            )"""
            where_sql = (
                f" WHERE {_lib_clause}"
                if not where_sql
                else where_sql + f" AND {_lib_clause}"
            )

        total_where_sql = where_sql
        count_params = dict(params)

        # ⚠️ HOW MUCH IS STORED BUT OUTSIDE THE DISPLAY WINDOW.
        #
        # The display window (28 back / 14 forward by default) is NARROWER than
        # what the MusicBrainz fetch persists (42 / 120). Without this count the
        # extra rows were silent: "it only pulls upcoming releases for artists
        # that already exist" is what a user concludes when discovery has stored
        # hundreds of releases and the table shows a couple of dozen.
        outside_window = 0

        # ⚠️ "UPCOMING" MUST MEAN SOONEST-FIRST, NOT OLDEST-FIRST.
        #
        # Reported: "it's late November and it shows October and one week of
        # November". The display window opens 28 days BACK, and the query
        # ordered purely ascending from that start — so page 1 (limit 50) was
        # filled by the OLDEST rows in the window, i.e. releases that had
        # already come out. Nothing genuinely upcoming ever reached the top.
        #
        # Sorting is therefore: releases dated TODAY OR LATER first, soonest
        # first; then the past, most recent first. A year-only date ("2026") is
        # a TEXT prefix and would otherwise sort before every dated release of
        # that year, so those come after the dated rows.
        _today_iso = datetime.now().date().isoformat()
        _upcoming_order = (
            "ORDER BY "
            "CASE WHEN release_date IS NULL THEN 3 "
            "     WHEN LENGTH(release_date) = 4 THEN 2 "
            "     WHEN release_date >= :today_iso THEN 0 "
            "     ELSE 1 END ASC, "
            "CASE WHEN release_date >= :today_iso "
            "     THEN release_date END ASC NULLS LAST, "
            "CASE WHEN release_date < :today_iso "
            "     THEN release_date END DESC NULLS LAST, "
            "release_date ASC NULLS LAST, "
            "id ASC "
            "LIMIT :limit OFFSET :offset"
        )

        _order_clause = _upcoming_order

        with db_session() as session:
            total = session.execute(
                text(f"SELECT COUNT(*) FROM upcoming_releases{total_where_sql}"),
                count_params,
            ).scalar() or 0

            # Stored rows that the date window excludes — the ones that make
            # discovery look like it only covers collection artists.
            try:
                _all_total = int(
                    session.execute(
                        text("SELECT COUNT(*) FROM upcoming_releases")
                    ).scalar()
                    or 0
                )
                outside_window = max(0, _all_total - int(total))
            except Exception:
                outside_window = 0

            result = session.execute(
                text(f"SELECT * FROM upcoming_releases{where_sql} {_order_clause}"),
                {
                    **params,
                    "today_iso": _today_iso,
                    "limit": limit + 1,
                    "offset": (page - 1) * limit,
                },
            )
            rows = list(result.fetchall())

            if split_mode == "recent" and page == 1:
                # ⚠️ FUTURE FIRST, BUT NOT FUTURE ONLY.
                #
                # A 50-row card ordered strictly future-first shows months of
                # upcoming releases and NOTHING from the last few weeks —
                # reported as "it's not showing the last 3 weeks". Fetch the two
                # halves with their own LIMITs (so neither can crowd the other
                # out) and merge: upcoming soonest-first, then the recently
                # released most-recent-first.
                _half = max(1, limit // 2)
                _past_rows = session.execute(
                    text(
                        f"SELECT * FROM upcoming_releases{total_where_sql} "
                        "AND release_date IS NOT NULL "
                        "AND LENGTH(release_date) = 10 "
                        "AND release_date < :today_iso "
                        "ORDER BY release_date DESC, id ASC "
                        "LIMIT :limit OFFSET 0"
                    ),
                    {**params, "today_iso": _today_iso, "limit": _half},
                ).fetchall()

                _seen = {r._mapping["id"] for r in _past_rows}
                _future_rows = [
                    r for r in rows if r._mapping["id"] not in _seen
                ][: max(1, limit - len(_past_rows))]
                rows = _future_rows + list(_past_rows)

        has_more = len(rows) > limit
        rows = rows[:limit]
        releases = [dict(r._mapping) for r in rows]
        releases, _deduped_count = _dedupe_upcoming_releases(releases)
        if _deduped_count:
            try:
                total = max(0, int(total or 0) - _deduped_count)
            except (TypeError, ValueError):
                pass

        if release_filter == "discovered":
            # ⚠️ THIS WAS INVERTED. It EXCLUDED "MusicBrainz Daily Collection"
            # and kept everything else — but the global pass used to write its
            # rows under that exact label, so "Discovered" showed collection
            # rows and hid the discovered ones. The global pass now labels its
            # own rows, and this keeps only those.
            releases = [
                r for r in releases
                if (r.get("source") or "") == GLOBAL_SOURCE_NAME
                or not r.get("artist_in_collection")
            ]

        artist_names = list({r.get("artist_name", "") or "" for r in releases if r.get("artist_name")})

        def _norm(value: str | None) -> str:
            return re.sub(r"[^a-zA-Z0-9]", "", (value or "").lower())

        artists_in_collection: set[str] = set()
        if artist_names:
            try:
                with db_session() as session:
                    placeholders = ", ".join(f":a{i}" for i in range(len(artist_names)))
                    params = {f"a{i}": _norm(name) for i, name in enumerate(artist_names)}
                    batch = session.execute(
                        text(f"""SELECT DISTINCT LOWER(REGEXP_REPLACE(
                                                COALESCE(NULLIF(album_artist, ''), artist),
                                                '[^a-zA-Z0-9]', '', 'g')) AS aname
                                FROM tracks
                                WHERE LOWER(REGEXP_REPLACE(
                                                COALESCE(NULLIF(album_artist, ''), artist),
                                                '[^a-zA-Z0-9]', '', 'g')) IN ({placeholders})"""),
                        params,
                    )
                    artists_in_collection = {str(row[0]) for row in batch.fetchall()}
            except Exception:
                pass

        album_pairs = [(r.get("artist_name", "") or "", r.get("album_name", "") or "")
                       for r in releases if r.get("artist_name") and r.get("album_name")]
        albums_in_collection: set[tuple[str, str]] = set()
        if album_pairs:
            try:
                with db_session() as session:
                    wanted_sql = " UNION ALL ".join(
                        f"SELECT :a{i} AS a, :b{i} AS b"
                        for i in range(len(album_pairs))
                    )
                    pair_params = {}
                    for i, (a, b) in enumerate(album_pairs):
                        pair_params[f"a{i}"] = _norm(a)
                        pair_params[f"b{i}"] = _norm(b)
                    batch2 = session.execute(
                        text(f"""WITH lib AS (
                                            SELECT DISTINCT
                                                LOWER(REGEXP_REPLACE(COALESCE(NULLIF(album_artist, ''), artist), '[^a-zA-Z0-9]', '', 'g')) AS a,
                                                LOWER(REGEXP_REPLACE(album, '[^a-zA-Z0-9]', '', 'g')) AS b
                                            FROM tracks
                                          ), wanted AS ({wanted_sql})
                                     SELECT DISTINCT lib.a, lib.b
                                     FROM lib JOIN wanted ON lib.a = wanted.a AND lib.b = wanted.b"""),
                        pair_params,
                    )
                    albums_in_collection = {(str(row[0]), str(row[1])) for row in batch2.fetchall()}
            except Exception:
                pass

        queued_pairs: set[tuple[str, str]] = set()
        if include_queue and album_pairs:
            try:
                with db_session() as session:
                    wanted_sql = " UNION ALL ".join(
                        f"SELECT :qa{i} AS a, :qb{i} AS b"
                        for i in range(len(album_pairs))
                    )
                    q_params = {}
                    for i, (a, b) in enumerate(album_pairs):
                        q_params[f"qa{i}"] = _norm(a)
                        q_params[f"qb{i}"] = _norm(b)
                    batch3 = session.execute(
                        text(f"""WITH q AS (
                                            SELECT DISTINCT
                                                LOWER(REGEXP_REPLACE(artist, '[^a-zA-Z0-9]', '', 'g')) AS a,
                                                LOWER(REGEXP_REPLACE(album, '[^a-zA-Z0-9]', '', 'g')) AS b
                                            FROM download_queue
                                            WHERE status IN ('queued', 'downloading', 'processing')
                                          ), wanted AS ({wanted_sql})
                                     SELECT DISTINCT q.a, q.b
                                     FROM q JOIN wanted ON q.a = wanted.a AND q.b = wanted.b"""),
                        q_params,
                    )
                    queued_pairs = {(str(row[0]), str(row[1])) for row in batch3.fetchall()}
            except Exception:
                pass

        for release in releases:
            artist_name = _norm(release.get("artist_name"))
            album_name = _norm(release.get("album_name"))
            release["artist_in_collection"] = artist_name in artists_in_collection
            release["album_in_collection"] = (artist_name, album_name) in albums_in_collection

            # Genre labels, decoded from the stored JSON. Kept as a separate
            # key from the raw columns so the JSON string never reaches the
            # browser: `main_genres` is what the row colours by, and
            # `sub_genres` is derived on read from the stored names rather than
            # persisted — a vocabulary update then improves old rows too.
            _main = _decode_genre_json(release)
            release["main_genres"] = _main["main_genres"]
            release["sub_genres"] = _main["sub_genres"]
            
            if include_queue and artist_name and album_name:
                in_queue = (artist_name, album_name) in queued_pairs
                release["in_queue"] = in_queue
                release["queue_status"] = "queued" if in_queue else None
            else:
                release["in_queue"] = False
                release["queue_status"] = None

        if release_filter == "collection":
            releases = [r for r in releases if r.get("artist_in_collection")]

        return jsonify({
            "success": True,
            "releases": releases,
            "total": total,
            "outside_window": outside_window,
            "split": split_mode or "upcoming",
            "page": page,
            "limit": limit,
            "has_more": has_more,
        })
    except Exception as exc:
        logger.error("Failed to fetch upcoming releases", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


def _dedupe_upcoming_releases(releases: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Collapse duplicate upcoming rows by MusicBrainz release-group id.

    A legacy/global write could leave two rows for the same release group: one
    blank-artist row and one with the resolved artist.  The unique key is
    (artist, album, primary_type), so the blank artist made both rows legal.
    Group by the release-group MBID first (falling back to the normalised
    artist/album/type tuple), prefer the row with the resolved artist, and fill
    any missing fields from the duplicate.
    """
    grouped: dict[tuple[str, ...], dict[str, Any]] = {}
    order: list[tuple[str, ...]] = []

    def _norm(value: Any) -> str:
        return re.sub(r"[^a-zA-Z0-9]", "", str(value or "").lower())

    def _key(row: dict[str, Any]) -> tuple[str, ...]:
        mbid = str(row.get("release_group_mbid") or "").strip().lower()
        if mbid:
            return ("mbid", mbid)
        return (
            "pair",
            _norm(row.get("artist_name")),
            _norm(row.get("album_name")),
            str(row.get("primary_type") or "").strip().lower(),
        )

    def _rank(row: dict[str, Any]) -> tuple[int, ...]:
        return (
            1 if str(row.get("artist_name") or "").strip() else 0,
            1 if str(row.get("album_name") or "").strip() else 0,
            1 if row.get("release_date") else 0,
            1 if str(row.get("release_group_mbid") or "").strip() else 0,
            -int(row.get("id") or 0),
        )

    def _is_blank(value: Any) -> bool:
        return value is None or (isinstance(value, str) and not value.strip()) or value == []

    for raw in releases:
        row = dict(raw)
        key = _key(row)
        if key not in grouped:
            grouped[key] = row
            order.append(key)
            continue
        current = grouped[key]
        if _rank(row) > _rank(current):
            preferred, other = row, current
            grouped[key] = preferred
        else:
            preferred, other = current, row
        for field, value in other.items():
            if _is_blank(preferred.get(field)) and not _is_blank(value):
                preferred[field] = value

    deduped = [grouped[key] for key in order]
    return deduped, max(0, len(releases) - len(deduped))


@upcoming_bp.route("/sources", methods=["GET"])
def api_upcoming_sources() -> Any:
    """Distinct release sources with counts, for the Source filter dropdown.

    ⚠️ The global pass used to write the COLLECTION label, so this dropdown
    showed a single MusicBrainz bucket and the two passes could not be told
    apart — the "Discovered" filter could never match anything. Discovery rows
    now carry their own label and get their own key here.
    """
    try:
        with db_session() as session:
            rows = session.execute(
                text("""
                    SELECT
                        CASE
                            WHEN source = 'MusicBrainz Daily Collection'
                                THEN 'musicbrainz_daily_collection'
                            WHEN source = 'MusicBrainz Discovery'
                                THEN 'musicbrainz_discovery'
                            ELSE COALESCE(source_key, source)
                        END AS key,
                        CASE
                            WHEN source IN (
                                'MusicBrainz Daily Collection',
                                'MusicBrainz Discovery'
                            )
                                THEN source
                            ELSE COALESCE(source_key, source)
                        END AS label,
                        COUNT(*) AS count
                    FROM upcoming_releases
                    GROUP BY key, label
                    ORDER BY count DESC, label ASC
                """)
            ).fetchall()
            
        sources = [{"key": str(r._mapping["key"]), "label": str(r._mapping["label"]), "count": int(r._mapping["count"] or 0)} for r in rows]
        return jsonify({"success": True, "sources": sources})
    except Exception as exc:
        logger.error("Failed to fetch upcoming release sources", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/<int:release_id>/match", methods=["POST"])
async def api_match_upcoming_release(release_id: int) -> Any:
    """Match an upcoming release to a MusicBrainz release-group."""
    data = (await request.get_json(silent=True)) or {}
    rg_mbid = (data.get("release_group_mbid") or "").strip()
    source = (data.get("source") or "manual_selection").strip()

    try:
        if rg_mbid:
            with db_session() as session:
                session.execute(
                    text("""UPDATE upcoming_releases SET
                            release_group_mbid = :mbid,
                            match_source = :source,
                            mbid_match_status = 'matched',
                            mbid_confidence = 'high',
                            mbid_source = :source,
                            mbid_last_checked_at = :checked,
                            candidate_release_group_mbid = NULL
                        WHERE id = :id"""),
                    {"mbid": rg_mbid, "source": source, "id": release_id, "checked": datetime.now().isoformat()},
                )
                session.commit()
            return jsonify({"success": True, "release_group_mbid": rg_mbid, "match_source": source})

        with db_session() as session:
            row = session.execute(
                text("SELECT id, artist_name, album_name, release_date FROM upcoming_releases WHERE id = :id"),
                {"id": release_id},
            ).fetchone()
            
        if row is None:
            return jsonify({"error": "release not found"}), 404

        mapping = row._mapping
        artist = str(mapping.get("artist_name") or "").strip()
        album = str(mapping.get("album_name") or "").strip()
        if not artist or not album:
            return jsonify({"error": "release has no artist/album to search"}), 400

        result = match_to_musicbrainz(artist, album, str(mapping.get("release_date") or "").strip() or None)
        _persist_match_result(release_id, result)

        return jsonify({
            "success": True,
            "status": result["status"],
            "score": result["score"],
            "release_group_mbid": result["mbid"],
            "artist": artist,
            "album": album,
            "candidates": result["candidates"],
        })
    except Exception as exc:
        logger.error("Failed to match upcoming release", release_id=release_id, error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/scrape", methods=["POST"])
def api_scrape_upcoming_releases() -> Any:
    """Scrape Wikipedia for upcoming releases and store in DB."""
    try:
        results = scrape()
        total = results.get("total_found", 0)
        new_count = results.get("total_new", 0)
        updated_count = results.get("total_updated", 0)

        mb_started = False
        try:
            mb_started = start_musicbrainz_refresh()
        except Exception as exc:
            logger.warning("MusicBrainz upcoming refresh start failed", error=str(exc))

        message = f"Scraped {total} releases ({new_count} new, {updated_count} updated)"
        message += "; MusicBrainz refresh " + ("started" if mb_started else "already running")

        logger.info(
            "Scraped upcoming releases",
            total=total, new=new_count, updated=updated_count, mb_started=mb_started
        )
        return jsonify({
            "success": True,
            "message": message,
            "results": results,
            "musicbrainz": {"started": mb_started},
        })
    except Exception as exc:
        logger.error("Failed to scrape Wikipedia", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/scrape/status", methods=["GET"])
def api_upcoming_scrape_status() -> Any:
    """Live status of the background MusicBrainz refresh."""
    try:
        return jsonify(get_refresh_status())
    except Exception as exc:
        logger.error("Failed to read scrape status", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/refresh-musicbrainz", methods=["POST"])
def api_refresh_upcoming_releases_musicbrainz() -> Any:
    """Refresh upcoming releases with MusicBrainz metadata."""
    try:
        with db_session() as session:
            result = session.execute(
                text("""SELECT id, artist_name, album_name, release_date
                        FROM upcoming_releases
                       WHERE release_group_mbid IS NULL
                         AND COALESCE(mbid_manual_override, FALSE) = FALSE
                       ORDER BY id""")
            )
            rows = result.fetchall()

        matched = 0
        candidates = 0
        unmatched = 0
        
        for row in rows:
            mapping = row._mapping
            release_id = mapping.get("id")
            artist = mapping.get("artist_name") or ""
            album = mapping.get("album_name") or ""
            release_date = mapping.get("release_date") or ""
            
            if not artist or not album:
                continue

            try:
                mresult = match_to_musicbrainz(artist, album, str(release_date).strip() or None)
            except Exception:
                continue

            try:
                _persist_match_result(release_id, mresult)
                status = mresult.get("status")
                if status == "matched":
                    matched += 1
                elif status == "candidate":
                    candidates += 1
                else:
                    unmatched += 1
            except Exception as persist_exc:
                logger.warning("Failed to persist match result", release_id=release_id, error=str(persist_exc))

        logger.info(
            "Refreshed upcoming releases from MusicBrainz",
            total=len(rows), matched=matched, candidates=candidates, unmatched=unmatched,
        )
        return jsonify({
            "success": True,
            "message": f"Refreshed {len(rows)} releases ({matched} matched, {candidates} candidates)",
            "matched": matched,
            "candidates": candidates,
            "unmatched": unmatched,
            "total": len(rows),
        })
    except Exception as exc:
        logger.error("Failed to refresh from MusicBrainz", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/clear", methods=["POST"])
def api_clear_upcoming_releases() -> Any:
    """Clear all upcoming releases from the database."""
    try:
        with db_session() as session:
            session.execute(text("DELETE FROM upcoming_releases"))
            session.commit()
        return jsonify({"success": True})
    except Exception as exc:
        logger.error("Failed to clear upcoming releases", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/add", methods=["POST"])
async def api_add_upcoming_release() -> Any:
    """Add a release found in the MusicBrainz search modal to the upcoming list."""
    try:
        data = (await request.get_json(silent=True)) or {}
    except Exception:
        return jsonify({"error": "Invalid JSON body"}), 400

    artist = str(data.get("artist") or "").strip()
    album = str(data.get("album") or data.get("title") or "").strip()
    if not artist or not album:
        return jsonify({"error": "artist and album are required"}), 400

    release_date = str(data.get("release_date") or data.get("date") or "").strip()[:10]
    mbid = str(data.get("release_group_mbid") or data.get("mbid") or "").strip()
    primary_type = str(data.get("primary_type") or "").strip().lower()
    release_year = int(release_date[:4]) if len(release_date) >= 4 and release_date[:4].isdigit() else None
    now = datetime.now().isoformat()

    try:
        with db_session() as session:
            dup = session.execute(
                text("""
                    SELECT id FROM upcoming_releases
                    WHERE LOWER(REGEXP_REPLACE(artist_name, '[^a-zA-Z0-9]', '', 'g'))
                          = LOWER(REGEXP_REPLACE(:artist, '[^a-zA-Z0-9]', '', 'g'))
                      AND LOWER(REGEXP_REPLACE(album_name, '[^a-zA-Z0-9]', '', 'g'))
                          = LOWER(REGEXP_REPLACE(:album, '[^a-zA-Z0-9]', '', 'g'))
                      AND (LOWER(COALESCE(TRIM(primary_type), '')) = :ptype
                           OR COALESCE(NULLIF(TRIM(primary_type), ''), '') = '')
                    ORDER BY CASE
                        WHEN LOWER(COALESCE(TRIM(primary_type), '')) = :ptype THEN 0
                        ELSE 1
                    END
                    LIMIT 1
                """),
                {"artist": artist, "album": album, "ptype": primary_type},
            ).fetchone()

            if dup:
                session.execute(
                    text("""
                        UPDATE upcoming_releases SET
                            last_seen_at = CURRENT_TIMESTAMP,
                            release_date = CASE
                                WHEN upcoming_releases.release_date IS NULL
                                     OR :date IS NULL
                                     THEN COALESCE(:date, upcoming_releases.release_date)
                                WHEN :date < upcoming_releases.release_date
                                     THEN :date
                                ELSE upcoming_releases.release_date
                            END,
                            release_year = COALESCE(:year, upcoming_releases.release_year),
                            release_group_mbid = COALESCE(:mbid, upcoming_releases.release_group_mbid),
                            primary_type = COALESCE(:ptype, upcoming_releases.primary_type)
                        WHERE id = :id
                    """),
                    {"id": dup[0], "date": release_date or None, "year": release_year,
                     "mbid": mbid or None, "ptype": primary_type or None},
                )
                session.commit()
                return jsonify({"success": True, "merged": True, "id": dup[0]})

            result = session.execute(
                text("""
                    INSERT INTO upcoming_releases (
                        artist_name, album_name, release_date, release_year, source,
                        primary_type, release_group_mbid, mbid_match_status, mbid_source,
                        mbid_confidence, mbid_match_score, mbid_last_checked_at, status,
                        last_seen_at, updated_at
                    ) VALUES (
                        :artist, :album, :date, :year, 'Manual (MusicBrainz search)',
                        :ptype, :mbid, 'matched', 'manual_search', 'high',
                        1.0, :checked, 'discovered',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT (artist_name, album_name, primary_type) DO UPDATE SET
                        last_seen_at = CURRENT_TIMESTAMP,
                        release_date = CASE
                            WHEN upcoming_releases.release_date IS NULL
                                 OR EXCLUDED.release_date IS NULL
                                 THEN COALESCE(EXCLUDED.release_date, upcoming_releases.release_date)
                            WHEN EXCLUDED.release_date < upcoming_releases.release_date
                                 THEN EXCLUDED.release_date
                            ELSE upcoming_releases.release_date
                        END,
                        release_year = COALESCE(EXCLUDED.release_year, upcoming_releases.release_year),
                        release_group_mbid = COALESCE(EXCLUDED.release_group_mbid, upcoming_releases.release_group_mbid),
                        primary_type = COALESCE(EXCLUDED.primary_type, upcoming_releases.primary_type)
                    RETURNING id
                """),
                {
                    "artist": artist, "album": album, "date": release_date or None,
                    "year": release_year, "ptype": primary_type,
                    "mbid": mbid or None, "checked": now,
                },
            )
            row = result.fetchone()
            session.commit()
            return jsonify({"success": True, "merged": False, "id": row[0] if row else None})
    except Exception as exc:
        logger.error("Failed to add upcoming release", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/search-musicbrainz", methods=["POST"])
async def api_search_musicbrainz_release() -> Any:
    """Search MusicBrainz for a release (artist, album, or track)."""
    data = (await request.get_json()) or {}
    artist = data.get("artist", "").strip()
    album = data.get("album", "").strip()
    track = data.get("track", "").strip()
    
    if not artist and not album and not track:
        return jsonify({"error": "provide artist, album, or track"}), 400

    try:
        results = _search_musicbrainz_release_group(artist, album, track)
        return jsonify({"success": True, "results": results})
    except Exception as exc:
        logger.error("MusicBrainz search failed", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500


@upcoming_bp.route("/search-discogs", methods=["POST"])
async def api_search_discogs_release() -> Any:
    """Search Discogs for a release."""
    data = (await request.get_json()) or {}
    artist = (data.get("artist") or "").strip()
    album = (data.get("album") or "").strip()
    
    if not artist or not album:
        return jsonify({"success": True, "results": []})
        
    try:
        discogs_cfg = get_api_integration("discogs")
        token = discogs_cfg.get("token") or ""
        
        if token:
            client = DiscogsHttpClient(token=token)
            params = {"q": f"{artist} {album}", "type": "release", "per_page": 10}
            results = client.search_database(params)
            return jsonify({"success": True, "results": results})
            
        return jsonify({"success": True, "results": []})
    except Exception as exc:
        logger.error("Discogs search failed", error=str(exc), exc_info=True)
        return jsonify({"error": str(exc)}), 500
