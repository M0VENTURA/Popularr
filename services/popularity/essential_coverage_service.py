"""Essential Collection COVERAGE: which eligible artists have one, and why not.

WHY THIS EXISTS
---------------
Report 26 found 227 of 604 artists with >=10 eligible 4/5★ tracks held an
Essential Collection (155 of 371 with >=20). The count hovered near 232 across
reports 22->26 while the MEMBERSHIP changed — 15 lost, 17 new — which looked
like a per-run limit.

There is no limit. ``_refresh_all_essential_collections`` selects every artist
with no ``LIMIT``, and no roster cap exists in config. What happens is:

  * the full-scan path never calls the global builder at all;
  * it builds only inside ``_close_artist_essential_section``, per artist
    section, and ONLY for artists the scan actually reached;
  * the freshness/skip window means a different subset of artists is "reached"
    on each run, so the membership churns while the total stays flat.

So coverage can only be fixed by something that reconciles the FULL eligible
set. That is what this module computes, and :mod:`rebuild_all_service` acts on.

⚠️ "ELIGIBLE" IS TWO DIFFERENT TESTS and this module is deliberately explicit
about which one it is answering:

  ``SQL_ELIGIBLE``   >= min_stars tracks for the artist. Cheap, and what the
                     builder's own artist query uses. An artist can pass this
                     and still produce NO playlist, because the builder applies
                     a further membership filter (version filter, exclusions,
                     the 80th-percentile reach gate) and deletes below 12 winners.
  ``BUILT``          the playlist actually has >= 1 track in the index.

Reporting both is the point: "eligible but not built" is the coverage gap, and
the reason column says which stage dropped it.
"""

from __future__ import annotations

from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session

logger = structlog.get_logger(__name__)

#: Reasons an eligible artist may have no collection. Stable strings: the
#: dashboard and the tests match on them.
REASON_HAS_COLLECTION = "has_collection"
REASON_BELOW_MIN_TRACKS = "below_min_tracks"
REASON_EXCLUDED_ARTIST = "excluded_artist"
REASON_BUILD_FAILED = "build_failed"
REASON_NOT_VISITED = "not_visited"
REASON_UNKNOWN = "unknown"

#: An EXISTING collection whose artist no longer has enough eligible tracks.
#: Report 26 named "Visions of Atlantis (0 eligible)" and "Slash (4)" — a
#: collection that exists while its artist has fallen below the minimum.
REASON_STALE = "stale"

#: The minimum the BUILDER enforces on its final list. Read from the builder
#: rather than duplicated: a report whose threshold drifted from the behaviour
#: would confidently explain a gap that is not there.
def _min_tracks() -> int:
    try:
        from services.popularity.stages.finalise_stage import _ESSENTIAL_MIN_TRACKS

        return int(_ESSENTIAL_MIN_TRACKS)
    except Exception:
        return 12


MIN_TRACKS = 12


def _star_floor() -> int:
    """The star floor the builder uses, honouring Rating V2 when enabled."""
    try:
        from helpers.config_helpers import get_rating_v2_config

        cfg = get_rating_v2_config() or {}
        if cfg.get("enabled"):
            return max(1, min(5, int((cfg.get("essential") or {}).get("min_stars") or 4)))
    except Exception as exc:
        logger.debug("Rating V2 config read failed", error=str(exc))
    return 4


def eligible_artists(min_stars: int | None = None) -> dict[str, tuple[str, int]]:
    """``casefold(artist) -> (display name, 4/5★ track count)``.

    The grouping is the builder's own: ``album_artist or artist``, plus the
    TRACK artist as a separate membership (an artist who only performs on other
    acts' albums still earns one). Deduped case-insensitively, preferring the
    higher count so a name spelled two ways does not lose its collection.

    The display name is kept because the playlist name and the exclusion list
    are matched on it — iterating casefolded keys alone silently produces
    lowercase playlist names.
    """
    floor = int(min_stars if min_stars is not None else _star_floor())
    counts: dict[str, tuple[str, int]] = {}
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    """
                    SELECT TRIM(COALESCE(NULLIF(album_artist, ''), artist)) AS name,
                           COUNT(*) AS n
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= :min_stars
                      AND COALESCE(exclude_from_stats, FALSE) = FALSE
                      AND TRIM(COALESCE(NULLIF(album_artist, ''), artist)) <> ''
                    GROUP BY 1

                    UNION ALL

                    SELECT TRIM(artist) AS name, COUNT(*) AS n
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= :min_stars
                      AND COALESCE(exclude_from_stats, FALSE) = FALSE
                      AND TRIM(artist) <> ''
                    GROUP BY 1
                    """
                ),
                {"min_stars": floor},
            ).fetchall() or []
    except Exception as exc:
        logger.warning("Eligible-artist query failed", error=str(exc))
        return {}

    for row in rows:
        name = str(row[0] or "").strip()
        if not name:
            continue
        n = int(row[1] or 0)
        key = name.casefold()
        previous = counts.get(key)
        if previous is None or n > previous[1]:
            counts[key] = (name, n)
    return counts


def _existing_essentials() -> dict[str, int]:
    """``playlist name (casefolded) -> track count`` for Essential Collections.

    Reads the playlist index, which is what ``playlists_included_in`` and the
    artist page read too — so a collection that exists on the server but has
    not been indexed yet is reported as absent. That is deliberate: it is the
    same view the reports take, and an unindexed playlist is invisible to the
    user anyway.
    """
    try:
        from db.repositories.playlists import _tables_exist

        with db_session() as session:
            if not _tables_exist(session):
                return {}
            rows = session.execute(
                text(
                    "SELECT name, song_count FROM playlists "
                    "WHERE COALESCE(TRIM(name), '') <> ''"
                )
            ).fetchall() or []
    except Exception as exc:
        logger.warning("Playlist index read failed", error=str(exc))
        return {}

    out: dict[str, int] = {}
    for name, song_count in rows:
        text_name = str(name or "").strip()
        if text_name:
            out[text_name.casefold()] = int(song_count or 0)
    return out


def _essential_playlist_name_for(artist: str) -> str:
    from services.popularity.stages.finalise_stage import _essential_playlist_name

    return _essential_playlist_name(artist)


def _is_excluded(artist: str) -> bool:
    from services.popularity.stages.finalise_stage import _is_excluded_essential_artist

    return _is_excluded_essential_artist(artist)


def stale_collections(
    *, min_stars: int | None = None
) -> list[dict[str, Any]]:
    """Existing Essential Collections whose artist no longer merits one.

    ⚠️ THIS IS THE OTHER DIRECTION, and it is why the coverage numbers looked
    inconsistent: the report counted what SHOULD exist, never what exists but
    should not. Report 26 named "Visions of Atlantis (0 eligible)" and
    "Slash (4)" — both have a live collection while the artist has 0 and 4
    eligible tracks respectively, well under the 12 the builder requires.

    Returns ``[{"artist", "playlist", "indexed_tracks", "eligible_tracks"}]``,
    where ``eligible_tracks`` is 0 when the artist does not appear in the
    eligible set at all.
    """
    counts = eligible_artists(min_stars=min_stars)
    minimum = _min_tracks()
    index = _existing_essentials()

    # artist identity -> eligible count, so a playlist can be matched to the
    # artist it belongs to even when the names differ in case or punctuation.
    by_identity: dict[str, tuple[str, int]] = {}
    for _key, (name, count) in counts.items():
        try:
            from helpers.normalization_service import essential_artist_key

            identity = essential_artist_key(name)
        except Exception:
            identity = name.casefold()
        by_identity[identity] = (name, count)

    stale: list[dict[str, Any]] = []
    for playlist_casefold, songs in index.items():
        if not playlist_casefold.endswith("essential collection"):
            continue
        artist = _artist_from_playlist_casefold(playlist_casefold)
        if not artist:
            continue
        try:
            from helpers.normalization_service import essential_artist_key

            count = by_identity.get(essential_artist_key(artist), ("", 0))[1]
        except Exception:
            count = by_identity.get(artist.casefold(), ("", 0))[1]
        if count < minimum:
            stale.append(
                {
                    "artist": artist,
                    "playlist": f"{artist} - Essential Collection",
                    "indexed_tracks": songs,
                    "eligible_tracks": count,
                }
            )
    stale.sort(key=lambda r: (r["eligible_tracks"], r["artist"]))
    return stale


def _artist_from_playlist_casefold(name_casefold: str) -> str:
    """The artist part of a casefolded Essential playlist name."""
    for suffix in (" - essential vocalist collection", " - essential collection"):
        if name_casefold.endswith(suffix):
            return name_casefold[: -len(suffix)].strip()
    return ""


def build_coverage_report(
    *, min_stars: int | None = None, explain: bool = False
) -> dict[str, Any]:
    """Every eligible artist, whether they have a collection, and why not.

    ``explain=True`` additionally runs the BUILDER in dry-run for every artist
    that is eligible but has no collection. That is the only way to tell the two
    causes apart — an artist the scan never reached, and an artist whose tracks
    are all dropped by the version filter / 80th-percentile gate. It costs a
    query per such artist, so it is off by default.

    Returns::

        {"min_stars": 4, "min_tracks": 12,
         "eligible": 604, "with_collection": 227, "missing": 377,
         "by_reason": {"below_min_tracks": 316, "has_collection": 227, ...},
         "artists": [ {...} per artist, gaps first ]}
    """
    counts = eligible_artists(min_stars=min_stars)
    index = _existing_essentials()
    minimum = _min_tracks()

    artists: list[dict[str, Any]] = []
    by_reason: dict[str, int] = {}
    with_collection = 0

    for key, (name, count) in counts.items():
        try:
            playlist_name = _essential_playlist_name_for(name)
        except Exception:
            playlist_name = f"{name} - Essential Collection"

        songs = index.get(playlist_name.casefold(), 0)
        has = songs > 0

        builds = None
        if has:
            reason = REASON_HAS_COLLECTION
            with_collection += 1
        elif count < minimum:
            reason = REASON_BELOW_MIN_TRACKS
        elif _is_excluded(name):
            reason = REASON_EXCLUDED_ARTIST
        else:
            reason = REASON_NOT_VISITED
            if explain:
                builds = _builder_would_write(name)

        by_reason[reason] = by_reason.get(reason, 0) + 1
        row = {
            "artist": name,
            "eligible_tracks": count,
            "playlist": playlist_name,
            "indexed_tracks": songs,
            "has_collection": has,
            "reason": reason,
        }
        if builds is not None:
            # ``builds`` is the FACT: the builder produced >= minimum winners.
            # ``not_visited`` + builds True is the scan-coverage bug, exactly:
            # the playlist should exist and does not.
            row["builder_would_write"] = builds
            if builds:
                row["reason"] = "missing_but_buildable"
                by_reason[reason] -= 1
                by_reason["missing_but_buildable"] = (
                    by_reason.get("missing_but_buildable", 0) + 1
                )
        artists.append(row)

    # Biggest gaps first: an artist with 100 eligible tracks and no collection is
    # the more useful row to see than one with 12.
    # ⚠️ ``has_collection`` ASCENDING, not ``not has_collection``: booleans sort
    # False before True, so the plain flag puts the gaps on top. Negating it put
    # the COVERED artists first, which is the exact opposite of the intent.
    artists.sort(
        key=lambda a: (a["has_collection"], -a["eligible_tracks"], a["artist"] or "")
    )

    return {
        "min_stars": int(min_stars if min_stars is not None else _star_floor()),
        "min_tracks": minimum,
        "eligible": len(counts),
        "with_collection": with_collection,
        "missing": len(counts) - with_collection,
        "by_reason": by_reason,
        "artists": artists,
    }


def _builder_would_write(artist: str) -> bool | None:
    """Run the real builder dry — True when it would write a collection."""
    try:
        from services.popularity.stages.finalise_stage import _sync_essential_playlist

        return bool(_sync_essential_playlist(artist, dry_run=True))
    except Exception as exc:
        logger.debug("Dry-run builder check failed", artist=artist, error=str(exc))
        return None
