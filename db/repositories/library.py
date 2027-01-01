"""Library statistics and artist listing queries."""


from __future__ import annotations
from typing import Any, List, Dict
from sqlalchemy import bindparam, text
from db.engine import db_session
import logging 

import structlog

logger = structlog.get_logger(__name__)

def fetch_artist_library_stats(conn: Any = None) -> tuple | None:
    """Fetch total library album/track/five-star counts."""
    with db_session() as session:
        result = session.execute(text("""
            SELECT
                COUNT(DISTINCT album) AS album_count,
                COUNT(*) AS track_count,
                COALESCE(SUM(CASE WHEN stars = 5 THEN 1 ELSE 0 END), 0) AS five_star_count
            FROM tracks
        """))
        return result.fetchone()


def fetch_all_artists_with_stats(conn: Any = None, has_album_artist: bool = False) -> list[Any]:
    """Fetch artists with album, track, five-star, and last-updated counts."""
    with db_session() as session:
        if has_album_artist:
            query = """
                WITH normalized_tracks AS (
                    SELECT
                        COALESCE(
                            NULLIF(TRIM(musicbrainz_album_mbid), ''),
                            LOWER(TRIM(album)) || '|' || COALESCE(NULLIF(TRIM(CAST(year AS TEXT)), ''), '')
                        ) AS album_key,
                        album,
                        CASE
                            WHEN album_artist IS NOT NULL AND TRIM(album_artist) != '' THEN TRIM(album_artist)
                            WHEN artist IS NOT NULL AND TRIM(artist) != '' THEN TRIM(artist)
                            ELSE NULL
                        END AS candidate_album_artist,
                        last_scanned AS artist_last_updated,
                        stars,
                        CASE
                            WHEN LOWER(TRIM(COALESCE(album_artist, ''))) IN (
                                'various artists', 'various', 'v/a', 'va',
                                'compilation', 'soundtrack', 'original soundtrack'
                            ) THEN 1 ELSE 0
                        END AS is_compilation_artist
                    FROM tracks
                    WHERE album IS NOT NULL AND TRIM(album) != ''
                ),
                ranked_album_artists AS (
                    SELECT
                        album_key,
                        candidate_album_artist,
                        COUNT(*) AS matched_track_count,
                        MAX(artist_last_updated) AS artist_last_updated,
                        MAX(is_compilation_artist) AS is_compilation_artist,
                        ROW_NUMBER() OVER (
                            PARTITION BY album_key
                            ORDER BY MAX(is_compilation_artist) DESC, COUNT(*) DESC, candidate_album_artist ASC
                        ) AS artist_rank
                    FROM normalized_tracks
                    WHERE candidate_album_artist IS NOT NULL AND candidate_album_artist != ''
                    GROUP BY album_key, candidate_album_artist
                ),
                canonical_albums AS (
                    SELECT album_key, candidate_album_artist AS canonical_album_artist, artist_last_updated
                    FROM ranked_album_artists
                    WHERE artist_rank = 1
                ),
                best_artist_name AS (
                    SELECT DISTINCT ON (LOWER(canonical_album_artist))
                        canonical_album_artist AS display_name
                    FROM canonical_albums
                    ORDER BY LOWER(canonical_album_artist)
                )
                SELECT
                    ban.display_name AS display_name,
                    COUNT(DISTINCT ca.album_key) AS album_count,
                    COUNT(nt.album_key) AS track_count,
                    COALESCE(SUM(CASE WHEN nt.stars = 5 THEN 1 ELSE 0 END), 0) AS five_star_count,
                    MAX(ca.artist_last_updated) AS last_updated
                FROM canonical_albums ca
                JOIN normalized_tracks nt ON nt.album_key = ca.album_key
                JOIN best_artist_name ban ON LOWER(ca.canonical_album_artist) = LOWER(ban.display_name)
                GROUP BY ban.display_name
                HAVING COUNT(DISTINCT ca.album_key) > 0
                ORDER BY display_name
            """
        else:
            query = """
                SELECT
                    artist AS display_name,
                    COUNT(DISTINCT album) AS album_count,
                    COUNT(*) AS track_count,
                    COALESCE(SUM(CASE WHEN stars = 5 THEN 1 ELSE 0 END), 0) AS five_star_count,
                    MAX(last_scanned) AS last_updated
                FROM tracks
                WHERE artist IS NOT NULL AND artist != ''
                GROUP BY artist
                HAVING COUNT(DISTINCT album) > 0
                ORDER BY display_name
            """
        result = session.execute(text(query))
        return result.fetchall() or []


def fetch_genre_mood_analytics(conn: Any = None, top_n: int = 50):
    """Fetch top genres, moods, and genre+mood combinations."""
    with db_session() as session:
        genres = session.execute(text("""
            SELECT genre, COUNT(*) AS count
            FROM tracks
            WHERE genre IS NOT NULL AND TRIM(genre) != ''
            GROUP BY genre
            ORDER BY count DESC
            LIMIT :limit
        """), {"limit": top_n}).fetchall() or []

        moods = session.execute(text("""
            SELECT mood, COUNT(*) AS count
            FROM tracks
            WHERE mood IS NOT NULL AND TRIM(mood) != ''
            GROUP BY mood
            ORDER BY count DESC
            LIMIT :limit
        """), {"limit": top_n}).fetchall() or []

        combos = session.execute(text("""
            SELECT genre, mood, COUNT(*) AS count
            FROM tracks
            WHERE genre IS NOT NULL AND mood IS NOT NULL
              AND TRIM(genre) != '' AND TRIM(mood) != ''
            GROUP BY genre, mood
            ORDER BY count DESC
            LIMIT :limit
        """), {"limit": top_n}).fetchall() or []

        return genres, moods, combos


def get_tracks_for_album(artist: str, album: str) -> List[Dict[str, Any]]:
    """Return all tracks for a given artist/album."""
    with db_session() as session:
        result = session.execute(text("""
            SELECT *
            FROM tracks
            WHERE TRIM(COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist))) = :artist
              AND album = :album
            ORDER BY disc_number NULLS FIRST, track_number NULLS FIRST
        """), {"artist": artist, "album": album})
        return [dict(r._mapping) for r in result.fetchall() or []]

#: The columns the scan-plan pre-pass reads (see ``get_scan_track_plan``).
#:
#: ⚠️ THIS MUST COVER EVERY FIELD THE DUE-CHECK READS. The completeness and
#: freshness predicates test fields with ``"x" in track`` guards, so a column
#: omitted here reads as "the row has no such field" and changes the answer.
SCAN_PLAN_COLUMNS: tuple[str, ...] = (
    # identity + grouping
    "id", "artist", "album_artist", "album", "title", "year", "release_year",
    # genres in / out (completeness + the scan's canonical cleanup)
    "genres",
    "lastfm_tags", "musicbrainz_genres", "discogs_genres", "listenbrainz_genres",
    "spotify_genres", "essentia_genres", "manual_genres", "navidrome_genres",
    # provider stamps + popularity counts
    "lastfm_last_updated", "listenbrainz_last_updated",
    "musicbrainz_last_updated", "discogs_last_updated",
    "lastfm_listeners", "listenbrainz_listens",
    "final_score", "stars", "stars_reconciled", "exclude_from_stats",
    # singles verdict
    "single_detection_last_updated", "is_single",
    # MusicBrainz / Discogs identity + their confirmed-miss stamps
    "musicbrainz_albumid", "musicbrainz_album_mbid",
    "musicbrainz_releasegroupid", "musicbrainz_albumtype",
    "musicbrainz_albumtype_checked_at", "album_lookup_skip",
    "musicbrainz_albumartistid", "album_artist_mbid_checked_at",
    "musicbrainz_artistid", "artist_mbid_checked_at",
    "recording_mbid", "mbid", "musicbrainz_trackid",
    "recording_mbid_checked_at",
    "musicbrainz_releasetrackid", "release_identity_checked_at",
    "musicbrainz_workid", "work_mbid_checked_at",
    "release_group_checked_at", "release_mbid_checked_at",
    "discogs_album_id", "discogs_album_id_checked_at",
    # file freshness (album_files_changed_since_scan)
    "file_path", "file_tags_synced_at", "navidrome_imported_at",
    "local_tags_written_at",
)


def _scan_scope_where(
    *,
    artist: str | None = None,
    artists: list[str] | None = None,
    track_id: str | None = None,
    track_ids: list[str] | None = None,
) -> tuple[list[str], dict[str, Any], bool] | None:
    """Shared scope clause for the scan queries.

    Returns ``(where, params, use_artist_list)``, or ``None`` when an explicit
    artist list is empty ("no artists" must never widen to the whole library).
    """
    artist_key = "COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist))"
    params: dict[str, Any] = {}
    where: list[str] = []
    use_artist_list = artists is not None

    # A track-scoped scan is scoped by ID, not by credit: guest slots and
    # Various Artists compilations must remain findable even when the route's
    # track artist differs from the album's filing artist.
    #
    # Artist/album scans use the FILING artist (album_artist fallback). Matching
    # track artist here would pull another artist's album into this artist's
    # scan whenever the artist guests on a track.
    track_id = str(track_id or "").strip()
    if track_id:
        params["track_id"] = track_id
        where.append("CAST(id AS TEXT) = :track_id")
    elif track_ids is not None:
        cleaned = [str(t) for t in track_ids if str(t or "").strip()]
        if not cleaned:
            return None
        params["track_ids"] = cleaned
        where.append("CAST(id AS TEXT) IN :track_ids")
    elif use_artist_list:
        cleaned = [str(a) for a in (artists or []) if str(a).strip()]
        if not cleaned:
            return None
        params["artists"] = cleaned
        where.append(f"{artist_key} IN :artists")
    elif artist:
        params["artist"] = artist
        where.append(f"{artist_key} = :artist")

    return where, params, use_artist_list


def get_scan_tracks(
    *,
    artist: str | None = None,
    artists: list[str] | None = None,
    track_id: str | None = None,
    track_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Every track row the scan loader needs, in ONE ordered query.

    ⭐ WHY THIS EXISTS. ``load_candidates`` used to build the scan's
    artist→album→track structure with ``get_all_artists()`` followed by
    ``get_albums_for_artist`` + ``get_tracks_for_album`` for every album: one
    query per album on every scan, plus a full DISTINCT-artists query per
    ARTIST when the full-scan orchestrator called the popularity runner once
    per artist. On a large library that was hundreds of round trips before the
    first album was processed.

    The ordering matches what the scan expects (filing artist, then album, then
    disc/track), so the caller can group the rows in insertion order.

    ``artists`` (an explicit artist list) wins over ``artist``; an EMPTY list
    means "no artists" and returns no rows — never the whole library.

    ``track_ids`` narrows the load to the albums the scan plan kept (see
    ``get_scan_track_plan``): the second pass of the two-step load.
    """
    artist_key = "COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist))"
    scope = _scan_scope_where(
        artist=artist, artists=artists, track_id=track_id, track_ids=track_ids
    )
    if scope is None:
        return []
    where, params, use_artist_list = scope
    use_track_id_list = track_ids is not None and not str(track_id or "").strip()

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    statement = text(
        f"""
        SELECT *
        FROM tracks
        {where_sql}
        ORDER BY {artist_key} ASC,
                 album ASC NULLS FIRST,
                 disc_number NULLS FIRST,
                 track_number NULLS FIRST
        """
    )
    if use_artist_list:
        statement = statement.bindparams(bindparam("artists", expanding=True))
    if use_track_id_list:
        statement = statement.bindparams(bindparam("track_ids", expanding=True))

    with db_session() as session:
        return [
            dict(row._mapping)
            for row in (session.execute(statement, params).fetchall() or [])
        ]


def get_scan_track_plan(
    *,
    artist: str | None = None,
    artists: list[str] | None = None,
    track_id: str | None = None,
) -> list[dict[str, Any]]:
    """Slim first pass of the scan load: one row per track, plan columns only.

    The scan's "which albums need a full load" decision reads about 50 fields
    (see ``SCAN_PLAN_COLUMNS``) — not the ~120 a ``SELECT *`` brings back, with
    the JSONB genre blobs and long text. This query is the cheap material the
    caller runs ``album_due_track_ids`` against; only the albums it keeps are
    then loaded in full via ``get_scan_tracks(track_ids=...)``.

    Same scope rules and ordering as ``get_scan_tracks``.
    """
    artist_key = "COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist))"
    scope = _scan_scope_where(artist=artist, artists=artists, track_id=track_id)
    if scope is None:
        return []
    where, params, use_artist_list = scope

    columns = ", ".join(SCAN_PLAN_COLUMNS)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    statement = text(
        f"""
        SELECT {columns}
        FROM tracks
        {where_sql}
        ORDER BY {artist_key} ASC,
                 album ASC NULLS FIRST,
                 disc_number NULLS FIRST,
                 track_number NULLS FIRST
        """
    )
    if use_artist_list:
        statement = statement.bindparams(bindparam("artists", expanding=True))

    with db_session() as session:
        return [
            dict(row._mapping)
            for row in (session.execute(statement, params).fetchall() or [])
        ]


def get_all_artists() -> list[str]:
    """Return all distinct artists based on album_artist fallback logic."""
    with db_session() as session:
        result = session.execute(text("""
            SELECT DISTINCT
                COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) AS artist_name
            FROM tracks
            WHERE COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) IS NOT NULL
              AND COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) != ''
            ORDER BY artist_name
        """))
        return [str(row[0]) for row in result.fetchall() or [] if row[0]]


def get_artists_missing_listenbrainz() -> list[str]:
    """Artists with at least one track that has no ListenBrainz data and was never asked.

    ``listenbrainz_last_updated`` is stamped when ListenBrainz was consulted
    and returned a result — including a genuine zero (``track_stage`` writes
    it whenever the source did not error). A track asked and answered zero
    keeps its stamp and is not re-queued.

    ⚠️⚠️ A NULL STAMP ALONE IS NOT "MISSING DATA".

    Reported: the "missing ListenBrainz data only" scan queued 360 artists
    whose tracks mostly already carried ListenBrainz counts. A track can hold
    ``listenbrainz_listens`` with a NULL stamp:

    * rows written before the stamp existed, and
    * rows whose count was copied by the ISRC popularity sync
      (``_sync_isrc_popularity`` copies ``listenbrainz_listens`` between
      tracks sharing ISRC + title and never touches the stamp).

    Such a track also FROZE: ``popularity_sources_are_complete`` treats
    ``listenbrainz_listens > 0`` as evidence, so the track is cached and the
    ListenBrainz block — the only place that writes the stamp — is skipped on
    every scan. The artist could therefore never leave this list.

    A track that already has data is not missing it, so the query requires
    BOTH no stamp and no listens.

    Uses the same filing-artist expression as :func:`get_all_artists` so the
    names line up with the scan loop.
    """
    try:
        with db_session() as session:
            result = session.execute(text("""
                SELECT DISTINCT
                    COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) AS artist_name
                FROM tracks
                WHERE COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) IS NOT NULL
                  AND COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) != ''
                  AND listenbrainz_last_updated IS NULL
                  AND COALESCE(listenbrainz_listens, 0) <= 0
                ORDER BY artist_name
            """))
            return [str(row[0]) for row in result.fetchall() or [] if row[0]]
    except Exception as exc:
        logger.warning("Artists missing ListenBrainz read failed", error=str(exc))
        return []

def get_albums_for_artist(artist: str) -> list[str]:
    """Return all albums for a given artist using album_artist fallback logic."""
    with db_session() as session:
        result = session.execute(text("""
            SELECT DISTINCT album
            FROM tracks
            WHERE COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) = :artist
              AND album IS NOT NULL
              AND TRIM(album) != ''
            ORDER BY album
        """), {"artist": artist})
        return [str(row[0]) for row in result.fetchall() or [] if row[0]]


def get_album_counts_by_artist() -> dict[str, int]:
    """Distinct album count per artist, in ONE query.

    Exists so a caller sizing work PER ARTIST does not have to query per
    artist: a full library scan needs the count for every artist it is about
    to process, and a per-artist loop would be hundreds of round-trips.

    Grouping matches :func:`get_all_artists` exactly
    (``COALESCE(NULLIF(TRIM(album_artist),''), TRIM(artist))``), so the keys
    line up with the names the scan iterates.  An artist whose name differs
    only by surrounding whitespace or case WILL still match after
    ``.strip()``, which is what the callers rely on.

    Returns ``{}`` on failure rather than raising: a scan must not die because
    a sizing hint could not be read.  Callers must treat a missing artist as
    "count unknown" and fall back to their un-scaled behaviour.
    """
    try:
        with db_session() as session:
            rows = session.execute(text("""
                SELECT COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) AS artist_name,
                       COUNT(DISTINCT album) AS album_count
                FROM tracks
                WHERE COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) IS NOT NULL
                  AND COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) != ''
                  AND album IS NOT NULL
                  AND TRIM(album) != ''
                GROUP BY 1
            """)).fetchall()
    except Exception as exc:
        logger.warning("Album counts per artist read failed", error=str(exc))
        return {}
    return {
        str(row[0]): int(row[1] or 0)
        for row in rows or []
        if row and row[0]
    }


def get_track_counts_by_artist() -> dict[str, int]:
    """Total TRACK count per artist, in ONE query.

    Counterpart of :func:`get_album_counts_by_artist` for the consolidated
    scan-timeout model: the full-scan loop sizes each artist's wall-clock
    budget from its total TRACK count (``track_timeout_seconds * tracks``
    plus fixed overhead), and a per-artist loop would be hundreds of
    round-trips.

    Grouping matches :func:`get_all_artists` exactly
    (``COALESCE(NULLIF(TRIM(album_artist),''), TRIM(artist))``), so the keys
    line up with the names the scan iterates.

    Returns ``{}`` on failure rather than raising: a scan must not die because
    a sizing hint could not be read.  Callers must treat a missing artist as
    "count unknown" and fall back to the fixed-overhead budget.
    """
    try:
        with db_session() as session:
            rows = session.execute(text("""
                SELECT COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) AS artist_name,
                       COUNT(*) AS track_count
                FROM tracks
                WHERE COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) IS NOT NULL
                  AND COALESCE(NULLIF(TRIM(album_artist), ''), TRIM(artist)) != ''
                GROUP BY 1
            """)).fetchall()
    except Exception as exc:
        logger.warning("Track counts per artist read failed", error=str(exc))
        return {}
    return {
        str(row[0]): int(row[1] or 0)
        for row in rows or []
        if row and row[0]
    }




def upsert_musicbrainz_release(
    release_id,
    release_title,
    artist,
    release_year,
    total_tracks,
    monitoring_folder_path,
    method="slskd",
    album_artist=None,
    release_source=None,
):
    """Create or update release entry in database."""

    try:
        with db_session() as session:

            result = session.execute(text("""
                SELECT id FROM musicbrainz_releases
                WHERE release_id = :rid
            """), {"rid": release_id})
            existing = result.fetchone()

            if existing:
                release_db_id = existing[0]

                session.execute(text("""
                    UPDATE musicbrainz_releases
                    SET status = 'active',
                        album_artist = COALESCE(NULLIF(:aa, ''), album_artist),
                        release_source = COALESCE(NULLIF(:rs, ''), release_source),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = :id
                """), {
                    "aa": album_artist,
                    "rs": release_source or "musicbrainz",
                    "id": release_db_id,
                })

                logging.info(f"[RELEASE_ENTRY] Updated {release_db_id}")

            else:
                result = session.execute(text("""
                    INSERT INTO musicbrainz_releases
                    (release_id, release_title, artist, release_year,
                     total_tracks, monitoring_folder_path,
                     status, method, album_artist, release_source,
                     created_at, updated_at)
                    VALUES (:rid, :rtitle, :artist, :ryear,
                            :ttracks, :mfp,
                            'active', :method, :aa, :rs,
                            CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    RETURNING id
                """), {
                    "rid": release_id,
                    "rtitle": release_title,
                    "artist": artist,
                    "ryear": release_year,
                    "ttracks": total_tracks,
                    "mfp": str(monitoring_folder_path),
                    "method": method,
                    "aa": album_artist,
                    "rs": release_source or "musicbrainz",
                })

                release_db_id = result.scalar()
                logging.info(f"[RELEASE_ENTRY] Created {release_db_id}")

        return release_db_id

    except Exception as e:
        logging.error(f"[RELEASE_ENTRY] Error: {e}")
        raise
