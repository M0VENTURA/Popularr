"""Shared PostgreSQL schema definitions for Popularr."""

from __future__ import annotations

# =============================================================================
# TABLE CREATION DEFINITIONS
# =============================================================================

TABLES_TO_ENSURE: dict[str, str] = {
    # Cross-process MusicBrainz request queue. Callers enqueue a request and
    # wait for its result; one dispatcher thread per process claims the highest
    # priority pending row (WebUI > download queue > background scan), then
    # executes it through the shared rate limiter / breaker.
    "musicbrainz_request_queue": """
    CREATE TABLE IF NOT EXISTS musicbrainz_request_queue (
    request_id TEXT PRIMARY KEY,
    priority INTEGER NOT NULL DEFAULT 3,
    endpoint TEXT NOT NULL,
    params TEXT,
    timeout DOUBLE PRECISION,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP
    )
    """,
    # Durable queue for cover lookups that hit a MusicBrainz outage (503 /
    # open circuit breaker). The cover pass records confirmed hits inline,
    # marks the pass incomplete, and never clears verdicts or writes tags while
    # rows are pending. A low-concurrency worker retries with progressive
    # backoff once the breaker is closed.
    "cover_retry_queue": """
        CREATE TABLE IF NOT EXISTS cover_retry_queue (
            retry_key TEXT PRIMARY KEY,
            track_id TEXT,
            scope_type TEXT NOT NULL DEFAULT 'track',
            scope_key TEXT,
            artist TEXT,
            album TEXT,
            work_mbid TEXT,
            recording_mbid TEXT,
            title TEXT,
            lookup_metadata TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TIMESTAMP,
            last_error TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    # Durable retry queue for background MusicBrainz tasks delayed by an
    # outage/breaker. Work is delayed, never dropped, and survives restarts.
    "musicbrainz_retry_queue": """
        CREATE TABLE IF NOT EXISTS musicbrainz_retry_queue (
            retry_key TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            payload TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 3,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TIMESTAMP,
            last_error TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    # Resume state for a long Rating V2 write. A DB restart mid-run no longer
    # forces the diagnostics to be rewritten from the first batch; the cursor is
    # the last track id committed and `computed_at` is the run's own timestamp.
    "rating_v2_progress": """
        CREATE TABLE IF NOT EXISTS rating_v2_progress (
            state_key TEXT PRIMARY KEY,
            computed_at TIMESTAMP,
            cursor_id TEXT,
            total INTEGER,
            status TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "slskd_owned_searches": """
        CREATE TABLE IF NOT EXISTS slskd_owned_searches (
            search_id TEXT PRIMARY KEY,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "rating_push_queue": """
        CREATE TABLE IF NOT EXISTS rating_push_queue (
            track_id TEXT PRIMARY KEY,
            stars INTEGER NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            last_error TEXT,
            next_attempt_at TIMESTAMP,
            updated_at TIMESTAMP
        )
    """,
    "artists": """CREATE TABLE IF NOT EXISTS artists (id TEXT PRIMARY KEY, name TEXT NOT NULL)""",
    "tracks": """CREATE TABLE IF NOT EXISTS tracks (id TEXT PRIMARY KEY)""",
    "artist_stats": """
        CREATE TABLE IF NOT EXISTS artist_stats (
            artist_id TEXT PRIMARY KEY, artist_name TEXT NOT NULL, 
            album_count INTEGER, track_count INTEGER, last_updated TEXT
        )
    """,
    "artist_tags": """
        CREATE TABLE IF NOT EXISTS artist_tags (
            id BIGSERIAL PRIMARY KEY,
            artist_name TEXT NOT NULL,
            tag TEXT NOT NULL,
            weight REAL DEFAULT 1.0,
            CONSTRAINT uq_artist_tag UNIQUE (artist_name, tag)
        )
    """,
    "artist_metadata": """
        CREATE TABLE IF NOT EXISTS artist_metadata (
            artist_name TEXT PRIMARY KEY,
            genres TEXT,
            lastfm_tags TEXT,
            musicbrainz_genres JSONB,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "artist_aliases": """
        CREATE TABLE IF NOT EXISTS artist_aliases (
            alias_key TEXT PRIMARY KEY,
            alias TEXT NOT NULL,
            artist_key TEXT NOT NULL,
            artist TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    # ── Playlist index ──────────────────────────────────────────────────
    #
    # Two tables on purpose. The obvious single denormalized table would
    # repeat each playlist's name/owner/changed stamp on every one of its rows
    # — which is where the incremental sync would have had to READ that stamp
    # from, meaning 500 rows compared to refresh one playlist. Splitting the
    # playlist row out keeps the "did this playlist move?" answer on exactly
    # one row, and an unchanged playlist costs zero writes.
    #
    # `changed` is Navidrome's own modification stamp for Subsonic playlists,
    # and a content digest for file-backed (.nsp/.m3u) ones, which have no
    # such stamp. It is the ONLY thing the sync compares before re-fetching.
    #
    # `playlists.playlist_id` mirrors how the rest of the app identifies a
    # playlist: the Subsonic id, or `file::<file_name>` for a file-backed one
    # (the same scheme routes/playlists.py already uses).
    "playlists": """
        CREATE TABLE IF NOT EXISTS playlists (
            playlist_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source TEXT NOT NULL,
            type TEXT,
            owner TEXT,
            is_public BOOLEAN,
            song_count INTEGER DEFAULT 0,
            comment TEXT,
            changed TEXT,
            managed_type TEXT,
            synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    # A playlist may legitimately contain the same track more than once, so
    # the key is the POSITION, not the track. `track_id` is indexed because
    # that is the artist-page lookup — and it is the Navidrome song id, which
    # is what `tracks.id` holds, so the join needs no mapping table.
    "playlist_entries": """
        CREATE TABLE IF NOT EXISTS playlist_entries (
            playlist_id TEXT NOT NULL,
            track_id TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (playlist_id, position)
        )
    """,
    # Song IDs Navidrome refused to store in a playlist. Keyed by SERVER as
    # well as playlist: IDs from two Navidrome servers must never be mixed.
    # A rejection is retained until a verified import/ID adoption clears it,
    # so the same invalid ID is not retried on every scan.
    "playlist_song_rejections": """
        CREATE TABLE IF NOT EXISTS playlist_song_rejections (
            server_key TEXT NOT NULL,
            playlist_name TEXT NOT NULL,
            song_id TEXT NOT NULL,
            track_hint TEXT,
            first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (server_key, playlist_name, song_id)
        )
    """,
    # User-authored rule playlists. The rule payload is stored as JSON so the
    # rule vocabulary can grow without a schema migration per new filter.
    "playlist_rules": """
        CREATE TABLE IF NOT EXISTS playlist_rules (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            rules TEXT NOT NULL DEFAULT '{}',
            enabled BOOLEAN DEFAULT TRUE,
            last_generated_at TIMESTAMP,
            last_track_count INTEGER,
            last_error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "scan_history": """
        CREATE TABLE IF NOT EXISTS scan_history (
            id BIGSERIAL PRIMARY KEY, scan_type TEXT, artist TEXT, album TEXT, 
            status TEXT, message TEXT, started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
            completed_at TIMESTAMP, duration_seconds DOUBLE PRECISION,
            changed_albums INTEGER, tracks_added INTEGER, session_id TEXT
        )
    """,
    #: One row per (scan_type, artist, album): when it last COMPLETED.
    #:
    #: ⚠️ DERIVED FROM ``scan_history``, not a second source of truth. The scan
    #: asks "is this album due?" 1-3 times per album, and ``scan_history`` is
    #: unbounded and cannot answer it from an index (see migration 057), so the
    #: answer is projected here and read in ONE query per scan.
    "album_scan_state": """
        CREATE TABLE IF NOT EXISTS album_scan_state (
            scan_type TEXT NOT NULL,
            artist_key TEXT NOT NULL,
            album_key TEXT NOT NULL,
            artist TEXT,
            album TEXT,
            last_status TEXT,
            last_scanned_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (scan_type, artist_key, album_key)
        )
    """,
    "download_queue": """
        CREATE TABLE IF NOT EXISTS download_queue (
            id BIGSERIAL PRIMARY KEY, artist TEXT, title TEXT, album TEXT, 
            status TEXT DEFAULT 'queued', source TEXT DEFAULT 'soulseek', 
            priority INTEGER DEFAULT 5, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "bookmarks": """
        CREATE TABLE IF NOT EXISTS bookmarks (
            id BIGSERIAL PRIMARY KEY, bookmark_type TEXT, type TEXT, entity_id TEXT, 
            name TEXT, artist_name TEXT, album_name TEXT, title TEXT, notes TEXT, 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "genre_updates": """
        CREATE TABLE IF NOT EXISTS genre_updates (
            id BIGSERIAL PRIMARY KEY, artist_name TEXT, album_name TEXT, track_id TEXT, 
            genres_before TEXT, genres_after TEXT, action_type TEXT, 
            affected_track_count INTEGER, change_summary TEXT, 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "track_popularity_cache": """
        CREATE TABLE IF NOT EXISTS track_popularity_cache (
            id BIGSERIAL PRIMARY KEY, artist TEXT NOT NULL, title TEXT NOT NULL, 
            lastfm_listeners INTEGER DEFAULT 0, lastfm_playcount BIGINT DEFAULT 0, 
            listenbrainz_listens INTEGER DEFAULT 0, listenbrainz_users INTEGER DEFAULT 0, 
            lastfm_tags JSONB,
            source TEXT DEFAULT 'bulk', updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            recording_mbid TEXT,
            release_track_title TEXT,
            CONSTRAINT uq_track_popularity_artist_title UNIQUE (artist, title)
        )
    """,
    "artist_release_cache": """
        CREATE TABLE IF NOT EXISTS artist_release_cache (
            id BIGSERIAL PRIMARY KEY,
            artist TEXT NOT NULL,
            title TEXT NOT NULL,
            release_type TEXT,
            category TEXT,
            source TEXT NOT NULL,
            release_id TEXT,
            year INTEGER,
            is_promo BOOLEAN DEFAULT FALSE,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            disambiguation TEXT,
            CONSTRAINT uq_artist_release_artist_title_source_release UNIQUE (artist, title, source, release_id)
        )
    """,
    "single_verdict_cache": """
        CREATE TABLE IF NOT EXISTS single_verdict_cache (
            cache_key TEXT PRIMARY KEY,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "slskd_search_logs": """
        CREATE TABLE IF NOT EXISTS slskd_search_logs (
            id BIGSERIAL PRIMARY KEY, created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP, 
            search_type TEXT, query TEXT, queue_id INTEGER, artist TEXT, title TEXT, 
            album TEXT, result_count INTEGER DEFAULT 0, duration_seconds REAL, 
            notes TEXT, selected_result JSONB, results JSONB
        )
    """,
    "folder_matches": """
        CREATE TABLE IF NOT EXISTS folder_matches (
            id BIGSERIAL PRIMARY KEY,
            folder_path TEXT NOT NULL,
            release_mbid TEXT NOT NULL,
            release_title TEXT,
            artist TEXT,
            release_year INTEGER,
            status TEXT DEFAULT 'matched',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_folder_matches_folder_path UNIQUE (folder_path)
        )
    """,
    "user_favourites": """
        CREATE TABLE IF NOT EXISTS user_favourites (
            id BIGSERIAL PRIMARY KEY,
            username TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            navidrome_id TEXT,
            is_favourite BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_user_favourites_entity UNIQUE (username, entity_type, entity_id)
        )
    """,
    # Keeps WHY a downloaded file was discarded. A table rather than a column on
    # ``download_queue`` because ``mark_failed`` returns the row to ``queued``
    # and the next attempt overwrites ``failure_reason`` — the discard exists
    # nowhere else, so the queue page cannot show it from the live row.
    # Denormalized (artist/title/album copied, no FK) so the record stays
    # readable after the queue row is deleted or re-pointed.
    "queue_rejections": """
        CREATE TABLE IF NOT EXISTS queue_rejections (
            id BIGSERIAL PRIMARY KEY,
            queue_id INTEGER,
            artist TEXT,
            title TEXT,
            album TEXT,
            reason TEXT NOT NULL,
            detail TEXT,
            found_artist TEXT,
            found_length_seconds REAL,
            expected_length_seconds REAL,
            found_title TEXT,
            filename TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "musicbrainz_releases": """
        CREATE TABLE IF NOT EXISTS musicbrainz_releases (
            id BIGSERIAL PRIMARY KEY, release_id TEXT NOT NULL UNIQUE, 
            release_title TEXT NOT NULL, artist TEXT NOT NULL, release_year INTEGER, 
            total_tracks INTEGER, monitoring_folder_path TEXT, final_folder_path TEXT, 
            status TEXT DEFAULT 'active', method TEXT, discovered_count INTEGER DEFAULT 0, 
            organized_count INTEGER DEFAULT 0, finalized_count INTEGER DEFAULT 0, 
            album_artist TEXT, genres TEXT, lastfm_genres JSONB, discogs_genres JSONB, 
            musicbrainz_genres JSONB, cover_art_url TEXT, release_source TEXT, 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, finalized_at TIMESTAMP
        )
    """,
    # Lossless cache of a FLATTENED MusicBrainz release payload (verbatim JSONB).
    #
    # ⚠️ DELIBERATELY SEPARATE from musicbrainz_releases/musicbrainz_release_tracks,
    # which are ALSO the download queue's tracking tables (they carry queue_id,
    # status, file_path and are FK'd to download_queue, and are aged out by
    # db_cleanup_service). That pairing made the old cache lossy — 8 columns for
    # ~25 fields — and its writer deletes the queue's rows. See
    # db/repositories/release_payload_cache.py.
    "musicbrainz_release_payloads": """
        CREATE TABLE IF NOT EXISTS musicbrainz_release_payloads (
            release_id TEXT PRIMARY KEY,
            payload JSONB NOT NULL,
            fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    # The RAW release document (media/tracks/recordings). The flattened payload
    # above cannot rebuild the scan's AlbumReleaseSnapshot; a release looked up
    # once is stored here and reused by future scans and download matching.
    "musicbrainz_release_raw_payloads": """
        CREATE TABLE IF NOT EXISTS musicbrainz_release_raw_payloads (
            release_id TEXT PRIMARY KEY,
            payload JSONB NOT NULL,
            fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "missing_releases": """
        CREATE TABLE IF NOT EXISTS missing_releases (
            id BIGSERIAL PRIMARY KEY, artist TEXT NOT NULL, release_id TEXT NOT NULL, 
            title TEXT, disambiguation TEXT, primary_type TEXT, first_release_date TEXT,
            cover_art_url TEXT, category TEXT, last_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            tracklist TEXT
        )
    """,
    "musicbrainz_release_tracks": """
        CREATE TABLE IF NOT EXISTS musicbrainz_release_tracks (
            id BIGSERIAL PRIMARY KEY, release_id TEXT NOT NULL, queue_id BIGINT, 
            disc_number INTEGER, track_number INTEGER, track_title TEXT, 
            track_artist TEXT, duration INTEGER, isrc TEXT, recording_title TEXT, 
            recording_mbid TEXT, composer TEXT, album_artist TEXT, year TEXT, 
            status TEXT DEFAULT 'queued', found_filename TEXT, file_path TEXT, 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
            FOREIGN KEY (release_id) REFERENCES musicbrainz_releases(release_id), 
            FOREIGN KEY (queue_id) REFERENCES download_queue(id)
        )
    """,
    "album_art": """
        CREATE TABLE IF NOT EXISTS album_art (
            id BIGSERIAL PRIMARY KEY, artist_name TEXT NOT NULL, album_name TEXT NOT NULL, 
            image_data BYTEA, image_mime_type TEXT, source TEXT, 
            downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
            CONSTRAINT unique_artist_album UNIQUE (artist_name, album_name)
        )
    """,
    "metadata_conflicts": """
        CREATE TABLE IF NOT EXISTS metadata_conflicts (
            id BIGSERIAL PRIMARY KEY,
            track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            field_name TEXT NOT NULL,
            local_value TEXT,
            remote_value TEXT,
            artist_name TEXT,
            album_name TEXT,
            track_title TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMP,
            resolved_by TEXT,
            CONSTRAINT uq_track_provider_field UNIQUE (track_id, provider, field_name)
        )
    """,
    "correction_ignores": """
        CREATE TABLE IF NOT EXISTS correction_ignores (
            id BIGSERIAL PRIMARY KEY,
            album_artist TEXT NOT NULL DEFAULT '',
            album TEXT NOT NULL,
            field TEXT NOT NULL,
            ignored_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_correction_ignore UNIQUE (album_artist, album, field)
        )
    """,
    "navidrome_album_state": """
        CREATE TABLE IF NOT EXISTS navidrome_album_state (
            album_id TEXT PRIMARY KEY,
            album_key TEXT,
            album_name TEXT,
            album_artist TEXT,
            song_count INTEGER,
            summary_hash TEXT,
            track_ids_hash TEXT,
            metadata_fingerprint TEXT,
            last_scan_marker TEXT,
            last_imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
    "upcoming_releases": """
        CREATE TABLE IF NOT EXISTS upcoming_releases (
            id BIGSERIAL PRIMARY KEY,
            artist_name TEXT NOT NULL,
            album_name TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'wikipedia',
            source_key TEXT,
            release_date TEXT,
            release_year INTEGER,
            artist_in_collection BOOLEAN DEFAULT FALSE,
            album_in_collection BOOLEAN DEFAULT FALSE,
            release_group_mbid TEXT,
            match_source TEXT,
            primary_type TEXT NOT NULL DEFAULT '',
            mbid_match_status TEXT DEFAULT 'unmatched',
            mbid_source TEXT,
            mbid_confidence TEXT,
            mbid_match_score REAL,
            mbid_last_checked_at TEXT,
            mbid_manual_override BOOLEAN DEFAULT FALSE,
            status TEXT DEFAULT 'discovered',
            last_seen_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_upcoming_artist_album_type UNIQUE (artist_name, album_name, primary_type)
        )
    """,
    "scan_states": """
        CREATE TABLE IF NOT EXISTS scan_states (
            scan_type TEXT PRIMARY KEY,
            is_running BOOLEAN DEFAULT FALSE,
            status TEXT DEFAULT 'idle',
            stop_requested BOOLEAN DEFAULT FALSE,
            current_artist TEXT,
            last_scanned_artist TEXT,
            extra_data JSONB DEFAULT '{}'::jsonb,
            session_id TEXT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        )
    """,
    # Cross-process scan mutual exclusion. One row per lock family (``global``,
    # ``navidrome``); expires_at is the crash-recovery contract.
    "scan_leases": """
        CREATE TABLE IF NOT EXISTS scan_leases (
            lock_key TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            owner TEXT,
            acquired_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            heartbeat_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP WITH TIME ZONE
        )
    """,
    # One row per scan run. Progress, stop ownership and history key off
    # ``session_id`` so an older run cannot touch a newer one.
    "scan_sessions": """
        CREATE TABLE IF NOT EXISTS scan_sessions (
            session_id TEXT PRIMARY KEY,
            lock_key TEXT NOT NULL,
            scan_type TEXT NOT NULL,
            status TEXT DEFAULT 'starting',
            stop_requested BOOLEAN DEFAULT FALSE,
            owner TEXT,
            started_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            heartbeat_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            lease_expires_at TIMESTAMP WITH TIME ZONE,
            completed_at TIMESTAMP WITH TIME ZONE,
            current_artist TEXT,
            progress JSONB DEFAULT '{}'::jsonb,
            checkpoint JSONB DEFAULT '{}'::jsonb,
            extra_data JSONB DEFAULT '{}'::jsonb
        )
    """,
    "artist_images": """
        CREATE TABLE IF NOT EXISTS artist_images (
            artist_name TEXT PRIMARY KEY,
            image_url TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """,
}

# =============================================================================
# COLUMN REGISTRIES (For incremental schema updates)
# =============================================================================

COLUMN_REGISTRY: dict[str, dict[str, str]] = {
    "tracks": {
        "artist_id": "TEXT", "artist": "TEXT", "album_artist": "TEXT", "album": "TEXT",
        "title": "TEXT", "duration": "DOUBLE PRECISION", "file_path": "TEXT",
        "track_number": "TEXT", "disc_number": "TEXT", "year": "TEXT", "release_year": "INTEGER",
        "releasecountry": "TEXT", "artist_country": "TEXT", "releasetype": "TEXT", "writer": "TEXT", "vocalists": "TEXT", 
        # Release-detail fields. The album form posts these and the scan
        # extracts them from file tags, but they had no column — so
        # save_to_db's "only known columns" filter silently discarded every
        # value, and the album page's inputs appeared to save then reset.
        "releasestatus": "TEXT", "releasedate": "TEXT", "recordlabel": "TEXT",
        "catalognumber": "TEXT", "barcode": "TEXT", "asin": "TEXT",
        "media": "TEXT", "copyright": "TEXT", "language": "TEXT",
        "explicitstatus": "TEXT", "originalyear": "TEXT", "originaldate": "TEXT",
        "tracktotal": "TEXT", "disctotal": "TEXT", "script": "TEXT",
        "discsubtitle": "TEXT", "albumversion": "TEXT",
        # Custom albums that are not on MusicBrainz/Discogs: '1' = skip the
        # album-release lookups (album type from MB, Discogs release id,
        # CAA/Discogs/AudioDB art, missing-track refresh against an MB
        # release). Written ALBUM-WIDE by the album save and the CSV
        # tracklist upload. '' = normal (lookups on).
        "album_lookup_skip": "TEXT",
        # SPECIFIC release/edition name, e.g. "Experience: Expanded
        # (Remixes and B-Sides)".  The release-GROUP name (the album's main
        # identity) stays in ``album``; this is the tagline shown beneath it.
        "release_title": "TEXT",
        # MusicBrainz release-group disambiguation, e.g. "Blue Album" for a
        # self-titled Weezer release. Distinguishes same-title releases in the
        # UI/grouping without changing the stored album title or file tags.
        "release_group_disambiguation": "TEXT",
        "work": "TEXT", "isrc": "TEXT", "base_track_id": "TEXT",
        "is_single": "BOOLEAN DEFAULT FALSE",
        "is_cover": "BIGINT DEFAULT 0", "is_cover_reason": "TEXT", "original_cover_artist": "TEXT",
        "cover_manual_override": "BOOLEAN DEFAULT FALSE", "cover_last_checked": "TIMESTAMP",
        "is_live": "BIGINT DEFAULT 0", "is_acoustic": "BIGINT DEFAULT 0", "is_remix": "BIGINT DEFAULT 0",
        "album_context_live": "BIGINT DEFAULT 0", "alternate_take": "BIGINT DEFAULT 0", 
        "is_compilation": "BIGINT DEFAULT 0",
        "iswc": "TEXT", "lyricist": "TEXT", "original_title": "TEXT",
        "single_confidence": "TEXT", "single_confidence_score": "DOUBLE PRECISION",
        "single_status": "TEXT", "single_sources": "JSONB", "single_sources_used": "TEXT",
        "single_detection_last_updated": "TIMESTAMP", "single_manual_override": "BOOLEAN DEFAULT FALSE",
        # Stamped in track_stage whenever a recording MusicBrainz search
        # COMPLETED and resolved to no MBID — the durable counterpart of the
        # in-memory negative _mbid_cache (which is per-process and therefore
        # re-searched by every worker). is_album_incomplete treats a fresh
        # stamp as terminal: re-running the search produces the same nothing,
        # so an album with one unresolvable track must not be forced through
        # the whole pipeline on every scan.
        "recording_mbid_checked_at": "TIMESTAMP",
        # Stamped for a track whenever sync_album_file_tags finished
        # reconciling its file tags against the DB — a later scan skips the
        # mutagen re-read when the DB row has not changed since.
        "file_tags_synced_at": "TIMESTAMP",
        # Stamped whenever the scan resolved the album's MusicBrainz RELEASE and
        # processed this track — whether or not the track mapped to a release
        # track. is_album_incomplete uses it to require
        # ``musicbrainz_releasetrackid``/``musicbrainz_artistid`` on a
        # release-bound album (a release already holds them) without rerunning an
        # album forever for extras no release track can map.
        "release_identity_checked_at": "TIMESTAMP",
        # Confirmed lookups that returned no usable value (as opposed to a
        # provider outage). is_album_incomplete treats a fresh stamp as terminal
        # so a permanently-unfillable album is not forced through every scan.
        "musicbrainz_albumtype_checked_at": "TIMESTAMP",
        "release_group_checked_at": "TIMESTAMP",
        "discogs_album_id_checked_at": "TIMESTAMP",
        "release_mbid_checked_at": "TIMESTAMP",
        "album_artist_mbid_checked_at": "TIMESTAMP",
        "artist_mbid_checked_at": "TIMESTAMP",
        "work_mbid_checked_at": "TIMESTAMP",
        # Two-phase star rating (2026-10-14). Per ALBUM (read as a group over
        # its tracks), not a per-track fact:
        #   * FALSE — the album's current ``stars`` were posted by the PER-ALBUM
        #     pass, i.e. provisionally, using only the artist context available
        #     at that moment (the albums scored so far this pass + whatever is
        #     already in the DB). Durable, but NOT final.
        #   * TRUE  — the artist-boundary RECONCILE pass ran and re-rated the
        #     album with the COMPLETE artist catalogue (the global 5★ lock and
        #     the popularity-marking cutoffs need every album).
        # The skip gate treats FALSE as "still needs the artist pass", so an
        # interrupted artist is reconciled on the next scan instead of keeping
        # provisional ratings forever. Defaults TRUE so rows that predate this
        # column (already fully reconciled by the old deferred flush) are not
        # forced through a full re-scan on upgrade.
        "stars_reconciled": "BOOLEAN DEFAULT TRUE",
        # ── Duplicate-version verdict (2026-12-08) ────────────────────────
        # ``recommend_duplicate_keeper`` decides which copy of a track that was
        # downloaded twice should be kept, and why. It used to be recomputed on
        # every page render and thrown away, so a NEWLY imported copy had no
        # verdict until something asked again, and nothing could answer "is
        # this row the wrong copy?" from the database.
        #
        # ``duplicate_verdict``   — 'keep' / 'delete' / NULL (no verdict yet).
        # ``duplicate_reason``    — the user-facing explanation.
        # ``duplicate_checked_at``— when this row was last scored.
        # ``duplicate_group_ids`` — the other copies it was judged against.
        #                           A verdict is stale when the group changes.
        #
        # ⚠️ ADVISORY ONLY. These never cause a delete; removal stays an
        # explicit action (or the replace-on-redownload flow).
        "duplicate_verdict": "TEXT",
        "duplicate_reason": "TEXT",
        "duplicate_checked_at": "TIMESTAMP",
        "duplicate_group_ids": "TEXT",
        # ── Local metadata authority / Navidrome reconciliation ───────────
        # When Popularr writes a correction into the FILE tags, the local DB
        # value must win over an older Navidrome index until Navidrome has
        # re-read the file. ``local_tags_written_at`` records that write;
        # ``metadata_dirty_for_navidrome`` keeps the requirement alive across
        # processes; ``navidrome_imported_at`` only advances after a VERIFIED
        # import that observed the expected values. ``metadata_source`` is
        # diagnostic provenance (popularr / navidrome / navidrome_confirmed).
        "local_tags_written_at": "TIMESTAMP",
        "metadata_dirty_for_navidrome": "BOOLEAN DEFAULT FALSE",
        "navidrome_imported_at": "TIMESTAMP",
        "metadata_source": "TEXT",
        "genres": "TEXT", "genre": "TEXT", "manual_genres": "JSONB", "navidrome_genres": "JSONB",
        # Provenance + a one-time pre-rebuild backup of ``genres``.
        "genre_source": "TEXT", "genres_backup": "TEXT",
        "genre_source_groups": "JSONB",
        # Evidence state for a track's genre value: ``MATCHES`` (nothing to do)
        # or ``NEEDS_EVIDENCE`` (no allowlisted provider column has a value).
        # Written by ``genre_resync_service._persist_needs_evidence`` and read by
        # ``rating_v2.phase5_validation.validate_genre_provenance``.
        #
        # ⚠️ ADDED BY MIGRATION 051 ONLY, and therefore missing from this
        # registry (and from ``db/models.py``) — so schema bootstrap could not
        # re-create it, and ``Track.__table__.create()``, which the whole test
        # suite uses to build its schema, produced a table without it. Both
        # callers swallow the resulting OperationalError, so the
        # NEEDS_EVIDENCE stamp silently never happened. Declared here (and in the
        # model) so every source of truth agrees.
        "genre_status": "TEXT",
        "spotify_genres": "JSONB", "listenbrainz_genres": "JSONB", "discogs_genres": "JSONB", 
        "discogs_styles": "JSONB",
        "musicbrainz_genres": "JSONB", "essentia_genres": "JSONB", 
        "audiodb_genres": "JSONB", "wikidata_genres": "JSONB", # <-- Added Here
        "mood": "TEXT", "mood_confidence": "DOUBLE PRECISION", "mood_source": "TEXT",
        "mood_last_updated": "TIMESTAMP", "danceability": "DOUBLE PRECISION",
        "bpm": "DOUBLE PRECISION", "essentia_last_updated": "TIMESTAMP", 
        "essentia_model_version": "TEXT", "essentia_scan_version": "TEXT",
        "stars": "INTEGER", "star_rating": "INTEGER",
        # A GENUINE user rating (Navidrome userRating, or a manual star edit in
        # the app), as opposed to a rating the engine computed — and as opposed
        # to a legacy/automatic ``popularity_frozen`` row. V2 exempts ONLY these
        # rows; legacy freezes stay migrate-eligible.
        "rating_manual": "BOOLEAN DEFAULT FALSE",
        # Explicit rating provenance. ``rating_source`` is the authority a
        # migration may trust: only ``user`` is permanently exempt.
        "rating_source": "TEXT",
        "rating_engine_version": "INTEGER",
        "rating_updated_at": "TIMESTAMP",
        "rating_migration_id": "TEXT",
        # The pre-V2 value, written once (COALESCE) so a migration is reversible.
        "previous_stars": "INTEGER",
        "popularity": "DOUBLE PRECISION", "final_score": "DOUBLE PRECISION",
        # The PRE-album-relative-remap blend. ``final_score``/``popularity`` hold
        # the remapped value, and the remap is a saturating sigmoid — applying it
        # twice pulls the album's extremes toward the middle. Without this column
        # the only copy of the raw blend was in memory, so the next run rebuilt
        # ``_raw_combined`` from ``final_score`` and re-remapped an already-remapped
        # score, eroding the top track's album_z on every pass until it fell under
        # ``star5_album_z`` and 5★ became unreachable.
        "raw_score": "DOUBLE PRECISION",
        "age_score": "DOUBLE PRECISION",
        "spotify_score": "DOUBLE PRECISION", 
        "lastfm_score": "DOUBLE PRECISION", "lastfm_listeners": "INTEGER", "lastfm_playcount": "BIGINT",
        "lastfm_playcount_available": "BOOLEAN",
        "lastfm_tags": "JSONB", "lastfm_last_updated": "TIMESTAMP",
        "listenbrainz_score": "DOUBLE PRECISION", "listenbrainz_listens": "INTEGER",
        "listenbrainz_users": "INTEGER", "listenbrainz_last_updated": "TIMESTAMP",
        "popularity_marked": "BOOLEAN DEFAULT FALSE", "popularity_frozen": "BOOLEAN DEFAULT FALSE",
        "popularity_frozen_at": "TIMESTAMP",
        # Persisted so the popularity report can explain why a row with visible
        # source counts has final_score 0 / 1★. The scan already computes this
        # verdict per track; it was previously memory-only.
        "exclude_from_stats": "BOOLEAN DEFAULT FALSE",
        # ── Rating Engine V2 diagnostics ─────────────────────────────────
        # Independent of the V1 ``stars``/``final_score`` columns so a
        # comparison report can exist without changing production ratings.
        "v2_stars": "INTEGER",
        "v2_base_stars": "INTEGER",
        "v2_demotion_reason": "TEXT",
        "v2_catalogue_identity": "TEXT",
        "v2_catalogue_size": "INTEGER",
        "v2_single_override": "TEXT",
        "v2_reason": "TEXT",
        "v2_catalogue_percentile": "DOUBLE PRECISION",
        "v2_album_percentile": "DOUBLE PRECISION",
        "v2_adjusted_score": "DOUBLE PRECISION",
        "v2_album_strength": "DOUBLE PRECISION",
        "v2_album_tier": "TEXT",
        "v2_lb_signal": "DOUBLE PRECISION",
        "v2_age_adjusted_signal": "DOUBLE PRECISION",
        "v2_age_cohort_median": "DOUBLE PRECISION",
        "v2_age_cohort_label": "TEXT",
        "v2_single_confidence": "TEXT",
        "v2_five_star_route": "TEXT",
        "v2_five_star_slot_rank": "INTEGER",
        "v2_upper_tier_count": "INTEGER",
        "v2_upper_tier_max": "INTEGER",
        "v2_coverage_ok": "BOOLEAN",
        "v2_diagnostic": "TEXT",
        "v2_computed_at": "TIMESTAMP",
        "rating_origin": "TEXT",
        "lb_signal_source": "TEXT",
        "lb_identity_suspect": "BOOLEAN DEFAULT FALSE",
        "lb_identity_reason": "TEXT",
        "album_class": "TEXT",
        "v2_route_stars": "INTEGER",
        "v2_final_stars": "INTEGER",
        "stored_score_inputs": "JSONB",
        # ── SPEC §1.2 / §9 identity + §12 single dimensions ──────────────
        "canonical_song_id": "TEXT",
        "recording_id": "TEXT",
        "version_class": "TEXT",
        "core_album_id": "TEXT",
        "is_core_track": "BOOLEAN",
        "single_identity_confidence": "DOUBLE PRECISION",
        "single_campaign_confidence": "DOUBLE PRECISION",
        "single_confidence_class": "TEXT",
        "single_timing_class": "TEXT",
        "single_match_type": "TEXT",
        "single_release_date": "TEXT",
        "single_date_precision": "TEXT",
        "single_cap_exception": "BOOLEAN",
        # ── SPEC §37 rating diagnostics + §38 hashes ─────────────────────
        "rating_config_version": "TEXT",
        "rating_mode": "TEXT",
        "lb_sample_confidence": "TEXT",
        "age_cohort_id": "TEXT",
        "age_cohort_version": "TEXT",
        "shrunk_catalogue_percentile": "DOUBLE PRECISION",
        "album_percentile_status": "TEXT",
        "five_star_candidate": "BOOLEAN",
        "upper_tier_rank": "INTEGER",
        "version_collision": "BOOLEAN",
        "rating_confidence": "DOUBLE PRECISION",
        "rating_input_hash": "TEXT",
        "provider_snapshot_at": "TIMESTAMP",
        "genre_input_hash": "TEXT",
        "genre_diagnostics": "TEXT",
        "genre_pipeline_version": "TEXT",
        "mbid": "TEXT", "suggested_mbid": "TEXT", "recording_mbid": "TEXT",
        "musicbrainz_id": "TEXT", "musicbrainz_trackid": "TEXT", "musicbrainz_albumid": "TEXT",
        "musicbrainz_album_mbid": "TEXT", "musicbrainz_artistid": "TEXT", "musicbrainz_albumartistid": "TEXT",
        "musicbrainz_releasegroupid": "TEXT", "musicbrainz_releasetrackid": "TEXT",
        "musicbrainz_workid": "TEXT", "musicbrainz_albumstatus": "TEXT", "musicbrainz_albumtype": "TEXT",
        "discogs_artist_id": "TEXT", "discogs_album_id": "TEXT",
        "spotify_album_type": "TEXT",
        "last_scanned": "TEXT", "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP", 
        "musicbrainz_last_updated": "TIMESTAMP", "discogs_last_updated": "TIMESTAMP",
        "pending_mb_updates": "TEXT", "mb_ignored_fields": "TEXT",
        "verification_status": "TEXT", "verification_checked_at": "TIMESTAMP", "verification_error": "TEXT",
        "navidrome_added_at": "TIMESTAMP",
        # Created by migration 001 in production; the registry and ORM both
        # lacked it (composer credits are written by the import's
        # displayComposer mapping).
        "composer": "TEXT",
    },
    "download_queue": {
        "source": "TEXT DEFAULT 'soulseek'", "source_id": "TEXT", "search_query": "TEXT",
        "import_group": "TEXT", "import_type": "TEXT DEFAULT 'song'",
        "album_artist": "TEXT", "track_number": "TEXT", "disc_number": "TEXT", 
        "year": "TEXT", "release_year": "INTEGER", "release_date": "TEXT", 
        "duration": "DOUBLE PRECISION", "cover_art_url": "TEXT", "queue_folder": "TEXT",
        "priority": "INTEGER DEFAULT 5", "status_changed_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
        "progress": "DOUBLE PRECISION DEFAULT 0", "speed": "BIGINT DEFAULT 0",
        "is_manual_download": "BOOLEAN DEFAULT FALSE",
        "found_filename": "TEXT", "file_path": "TEXT", 
        "matched_file_path": "TEXT", "music_file_path": "TEXT",
        "failure_reason": "TEXT", "retry_count": "INTEGER DEFAULT 0", 
        "retry_delay_minutes": "INTEGER DEFAULT 30", 
        "next_retry_at": "TIMESTAMP", "last_failure_time": "TIMESTAMP",
        "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP", "imported_at": "TIMESTAMP", 
        "verified_in_music_at": "TIMESTAMP", "moved_at": "TIMESTAMP", 
        "auto_delete_at": "TIMESTAMP", "copied_individually_at": "TIMESTAMP", 
        "release_id": "TEXT", "release_source": "TEXT", "release_mbid": "TEXT", 
        "recording_mbid": "TEXT", "musicbrainz_releasegroupid": "TEXT",
        # A redownload queued from a duration mismatch: the library track this
        # row REPLACES. After the new file verifies and imports, the old file
        # and its tracks row are removed. NULL for an ordinary download.
        "replace_track_id": "TEXT",
        "metadata_id": "BIGINT", "release_metadata_id": "BIGINT",
        "metadata": "JSONB DEFAULT '{}'::jsonb", "collection_track_id": "TEXT", 
        "collection_matched_at": "TEXT", "in_collection": "INTEGER DEFAULT 0", 
        "match_method": "TEXT", "match_confidence": "DOUBLE PRECISION",
        "copied_individually": "BOOLEAN DEFAULT FALSE",
        "slskd_username": "TEXT", "slskd_transfer_id": "TEXT", "slskd_state": "TEXT", 
        "slskd_queue_position": "INTEGER", "slskd_last_sync_at": "TIMESTAMP",
        # The "bytes actually moved" clock. ``updated_at`` is bumped by every
        # progress pass, so a live-but-frozen transfer looked alive forever; this
        # pair only changes when ``bytesTransferred`` itself changes.
        "slskd_bytes_seen": "BIGINT", "slskd_progress_at": "TIMESTAMP",
    },
    "upcoming_releases": {
        "release_year": "INTEGER", "source_key": "TEXT",
        "artist_in_collection": "BOOLEAN DEFAULT FALSE", "album_in_collection": "BOOLEAN DEFAULT FALSE",
        "mbid_match_status": "TEXT DEFAULT 'unmatched'", "mbid_source": "TEXT",
        "mbid_confidence": "TEXT", "mbid_match_score": "REAL", "mbid_last_checked_at": "TEXT",
        "mbid_manual_override": "BOOLEAN DEFAULT FALSE", "candidate_release_group_mbid": "TEXT",
        "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
        # Genre labels for the upcoming-releases row. ``musicbrainz_genres`` is
        # the raw provider list (names ordered by vote); ``main_genres`` is the
        # classified root ids the CSS colours by. Both are derived from the
        # release group and refreshed alongside the MBID match, so a row matched
        # before this column existed simply gets them on its next match.
        "musicbrainz_genres": "JSONB", "main_genres": "JSONB",
    },
    "artists": {
        "country": "TEXT", "bio": "TEXT", "image_url": "TEXT",
        "similar_artists_lastfm": "TEXT", "similar_artists_listenbrainz": "TEXT",
        "similar_artists_last_updated": "TEXT", "lastfm_artist_tags": "TEXT",
        "members": "TEXT", "members_last_updated": "TEXT",
        "musicbrainz_artistid": "TEXT", "discogs_artist_id": "TEXT",
    },
    "artist_stats": {
        "mean_popularity": "DOUBLE PRECISION", "median_popularity": "DOUBLE PRECISION",
        "popularity_stddev": "DOUBLE PRECISION", "popularity_mad": "DOUBLE PRECISION",
    },
    "musicbrainz_releases": {
        "album_artist": "TEXT", "genres": "TEXT", 
        "lastfm_genres": "JSONB", "discogs_genres": "JSONB", "musicbrainz_genres": "JSONB",
        "cover_art_url": "TEXT", "release_source": "TEXT"
    },
    "musicbrainz_release_tracks": {
        "composer": "TEXT", "album_artist": "TEXT", "year": "TEXT"
    },
    "artist_release_cache": {
        "is_promo": "BOOLEAN DEFAULT FALSE", "category": "TEXT",
        # Present in the CREATE TABLE since the table shipped, but a database
        # bootstrapped by an even older build lacks it and the incremental
        # sync only adds registry-listed columns. Without it the release-cache
        # freshness check (``MAX(updated_at)``) fails and every scan re-fetches.
        "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
        "disambiguation": "TEXT",
    },
    "missing_releases": {"tracklist": "TEXT", "disambiguation": "TEXT"},
    "track_popularity_cache": {
        "lastfm_tags": "JSONB",
        # Migration 018 adds this column, but the entrypoint swallows a failed
        # "upgrade head" (``|| true``), so a database whose migration chain
        # broke before 018 never gained it — and the popularity-cache upsert
        # references it unconditionally (INSERT + ON CONFLICT), so the WHOLE
        # artist batch fails with UndefinedColumn and no popularity data is
        # persisted at all. Listing it here makes the bootstrap's column sync
        # repair the table independently of the migration state.
        "recording_mbid": "TEXT",
        # Migration 020 adds this column: the RELEASE track title at the
        # position a row's identity was resolved from. The runner only
        # TRUSTS a cached album-tracklist identity when this title still
        # corroborates the LOCAL track title — a row cached from a different
        # EDITION of the album (a 46-track single disc vs an 80-track local
        # folder) carries no corroboration and is re-resolved once instead of
        # being re-applied forever.
        "release_track_title": "TEXT",
    },
    "scan_history": {
        "scan_type": "TEXT", "artist": "TEXT", "album": "TEXT", "status": "TEXT", "message": "TEXT",
        "started_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP", "completed_at": "TIMESTAMP", 
        "duration_seconds": "DOUBLE PRECISION", "changed_albums": "INTEGER",
        "tracks_added": "INTEGER", "session_id": "TEXT",
    },
    "scan_states": {
        "session_id": "TEXT",
    },
    "slskd_search_logs": {
        "search_type": "TEXT", "query": "TEXT", "queue_id": "INTEGER",
        "artist": "TEXT", "title": "TEXT", "album": "TEXT", "result_count": "INTEGER DEFAULT 0", 
        "duration_seconds": "REAL", "notes": "TEXT", "selected_result": "JSONB", "results": "JSONB",
    },
    "folder_matches": {
        "release_mbid": "TEXT", "release_title": "TEXT", "artist": "TEXT",
        "release_year": "INTEGER", "status": "TEXT DEFAULT 'matched'",
        "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    },
    "user_favourites": {
        "navidrome_id": "TEXT", "is_favourite": "BOOLEAN DEFAULT FALSE",
        "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    },
}

# =============================================================================
# INDEXES
# =============================================================================

INDEXES_TO_ENSURE: tuple[str, ...] = (
    # JSONB Migration: Safely alter existing text columns to JSONB natively before building GIN indexes
    """DO $$ 
    BEGIN 
        -- Migrate tracks table
        IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='tracks' AND column_name='musicbrainz_genres' AND data_type IN ('text', 'character varying')) THEN 
            ALTER TABLE tracks 
                ALTER COLUMN musicbrainz_genres TYPE JSONB USING (CASE WHEN musicbrainz_genres IS NULL OR trim(musicbrainz_genres) = '' THEN '[]'::jsonb WHEN left(trim(musicbrainz_genres), 1) IN ('[', '{') THEN musicbrainz_genres::jsonb ELSE to_jsonb(string_to_array(musicbrainz_genres, ',')) END),
                ALTER COLUMN discogs_genres TYPE JSONB USING (CASE WHEN discogs_genres IS NULL OR trim(discogs_genres) = '' THEN '[]'::jsonb WHEN left(trim(discogs_genres), 1) IN ('[', '{') THEN discogs_genres::jsonb ELSE to_jsonb(string_to_array(discogs_genres, ',')) END),
                ALTER COLUMN lastfm_tags TYPE JSONB USING (CASE WHEN lastfm_tags IS NULL OR trim(lastfm_tags) = '' THEN '[]'::jsonb WHEN left(trim(lastfm_tags), 1) IN ('[', '{') THEN lastfm_tags::jsonb ELSE to_jsonb(string_to_array(lastfm_tags, ',')) END),
                ALTER COLUMN single_sources TYPE JSONB USING (CASE WHEN single_sources IS NULL OR trim(single_sources) = '' THEN '[]'::jsonb WHEN left(trim(single_sources), 1) IN ('[', '{') THEN single_sources::jsonb ELSE to_jsonb(string_to_array(single_sources, ',')) END);
        END IF;

        -- Migrate track_popularity_cache
        IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='track_popularity_cache' AND column_name='lastfm_tags' AND data_type IN ('text', 'character varying')) THEN 
            ALTER TABLE track_popularity_cache 
                ALTER COLUMN lastfm_tags TYPE JSONB USING (CASE WHEN lastfm_tags IS NULL OR trim(lastfm_tags) = '' THEN '[]'::jsonb WHEN left(trim(lastfm_tags), 1) IN ('[', '{') THEN lastfm_tags::jsonb ELSE to_jsonb(string_to_array(lastfm_tags, ',')) END);
        END IF;

        -- Migrate musicbrainz_releases
        IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='musicbrainz_releases' AND column_name='musicbrainz_genres' AND data_type IN ('text', 'character varying')) THEN 
            ALTER TABLE musicbrainz_releases 
                ALTER COLUMN lastfm_genres TYPE JSONB USING (CASE WHEN lastfm_genres IS NULL OR trim(lastfm_genres) = '' THEN '[]'::jsonb WHEN left(trim(lastfm_genres), 1) IN ('[', '{') THEN lastfm_genres::jsonb ELSE to_jsonb(string_to_array(lastfm_genres, ',')) END),
                ALTER COLUMN discogs_genres TYPE JSONB USING (CASE WHEN discogs_genres IS NULL OR trim(discogs_genres) = '' THEN '[]'::jsonb WHEN left(trim(discogs_genres), 1) IN ('[', '{') THEN discogs_genres::jsonb ELSE to_jsonb(string_to_array(discogs_genres, ',')) END),
                ALTER COLUMN musicbrainz_genres TYPE JSONB USING (CASE WHEN musicbrainz_genres IS NULL OR trim(musicbrainz_genres) = '' THEN '[]'::jsonb WHEN left(trim(musicbrainz_genres), 1) IN ('[', '{') THEN musicbrainz_genres::jsonb ELSE to_jsonb(string_to_array(musicbrainz_genres, ',')) END);
        END IF;
    END $$;""",
    "CREATE INDEX IF NOT EXISTS idx_tracks_artist_id ON tracks (artist_id)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks (artist)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album_artist ON tracks (album_artist)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks (album)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_final_score ON tracks (final_score DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_v2_stars ON tracks (v2_stars DESC)",
    # The recording-identity popularity reuse joins on these two
    # (``popularity_cache_service.get_recording_identity_popularity``), so a
    # duplicate ISRC on a second album is answered from the first one's stored
    # counts instead of a second Last.fm + ListenBrainz round trip. Without an
    # index the join is a sequential scan of ``tracks`` per album — trading a
    # network call for the worse deal of the two.
    "CREATE INDEX IF NOT EXISTS idx_tracks_isrc ON tracks (isrc)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_recording_mbid ON tracks (recording_mbid)",
    "CREATE INDEX IF NOT EXISTS idx_download_queue_status ON download_queue (status)",
    "CREATE INDEX IF NOT EXISTS idx_download_queue_release_id ON download_queue (release_id)",
    # The queue page's "discarded downloads" list reads straight off this and is
    # ordered newest-first, so without these two the section is a full scan of a
    # table that only ever grows. Registered here as well as in migration 027
    # because a fresh install takes the BOOTSTRAP path, not alembic — the table
    # would exist with no indexes on it.
    "CREATE INDEX IF NOT EXISTS idx_queue_rejections_created_at ON queue_rejections (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_queue_rejections_reason ON queue_rejections (reason)",
    # The queue page's "discarded downloads" list reads straight off this and is
    # ordered newest-first, so without these two the section is a full scan of a
    # table that only ever grows. Registered here as well as in migration 027
    # because a fresh install takes the BOOTSTRAP path, not alembic — the table
    # would exist with no indexes on it.
    "CREATE INDEX IF NOT EXISTS idx_slskd_search_logs_created_at ON slskd_search_logs (created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_missing_releases_artist ON missing_releases (artist)",
    "CREATE INDEX IF NOT EXISTS idx_missing_releases_release_id ON missing_releases (release_id)",
    "CREATE INDEX IF NOT EXISTS idx_artist_aliases_artist_key ON artist_aliases (artist_key)",
    # The playlist index's one hot path: the artist page looks its tracks up by
    # id, so `playlist_entries.track_id` is the only index that page cannot do
    # without. Without it the query is a full scan of every playlist entry.
    "CREATE INDEX IF NOT EXISTS idx_playlist_entries_track_id ON playlist_entries (track_id)",
    # Kept for the sync side: a playlist's rows are replaced as a unit.
    "CREATE INDEX IF NOT EXISTS idx_playlist_entries_playlist_id ON playlist_entries (playlist_id)",
    "CREATE INDEX IF NOT EXISTS idx_playlists_name ON playlists (LOWER(name))",
    "CREATE INDEX IF NOT EXISTS idx_scan_history_scope ON scan_history (scan_type, artist, album, status, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_scan_history_session ON scan_history (session_id)",
    "CREATE INDEX IF NOT EXISTS idx_scan_sessions_scope ON scan_sessions (scan_type, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_scan_sessions_lock ON scan_sessions (lock_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album_scope ON tracks (LOWER(COALESCE(NULLIF(album_artist, ''), artist)), LOWER(COALESCE(album, '')))",
    "CREATE INDEX IF NOT EXISTS idx_tracks_artist_norm ON tracks (LOWER(COALESCE(NULLIF(album_artist, ''), artist)))",
    # The FIRST arm of the same OR: `_candidate_rows` (library copy + queue
    # reconcile) matches `LOWER(COALESCE(NULLIF(artist, ''), album_artist))`
    # OR the album_artist-first arm above. Without this half the planner cannot
    # bitmap-OR them and seq-scans `tracks` once per queue row (~500 rows per
    # maintenance pass — the 120 s hook timeout). See migration 072.
    "CREATE INDEX IF NOT EXISTS idx_tracks_track_artist_norm ON tracks (LOWER(COALESCE(NULLIF(artist, ''), album_artist)))",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album_norm ON tracks (LOWER(COALESCE(album, '')))",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album_artist_trim ON tracks (LOWER(TRIM(COALESCE(NULLIF(album_artist, ''), artist))))",
    # The OTHER arm of `_sync_essential_playlist`'s four-way OR. Without this the
    # planner cannot bitmap-OR all four arms and falls back to a sequential scan
    # of `tracks` — once per artist, ~1000 times on a large library. See
    # migrations/versions/038_tracks_artist_trim_idx.py.
    "CREATE INDEX IF NOT EXISTS idx_tracks_artist_trim ON tracks (LOWER(TRIM(artist)))",
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    "CREATE INDEX IF NOT EXISTS idx_tracks_title_trgm ON tracks USING gin (lower(coalesce(title, '')) gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_artist_trgm ON tracks USING gin (lower(coalesce(artist, '')) gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album_artist_trgm ON tracks USING gin (lower(coalesce(album_artist, '')) gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_album_trgm ON tracks USING gin (lower(coalesce(album, '')) gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_album_art_artist_album ON album_art (LOWER(artist_name), LOWER(album_name))",
    "CREATE INDEX IF NOT EXISTS idx_mb_releases_status ON musicbrainz_releases(status)",
    "CREATE INDEX IF NOT EXISTS idx_mb_releases_created ON musicbrainz_releases(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_mb_release_tracks_release ON musicbrainz_release_tracks(release_id)",
    "CREATE INDEX IF NOT EXISTS idx_mb_release_tracks_status ON musicbrainz_release_tracks(release_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_folder_matches_folder_path ON folder_matches (folder_path)",
    "CREATE INDEX IF NOT EXISTS idx_user_favourites_user ON user_favourites (username, entity_type)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_mb_genres_gin ON tracks USING gin (musicbrainz_genres)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_discogs_genres_gin ON tracks USING gin (discogs_genres)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_lastfm_tags_gin ON tracks USING gin (lastfm_tags)",
    # New JSONB GIN Indexes for fast querying
    "CREATE INDEX IF NOT EXISTS idx_tracks_audiodb_genres_gin ON tracks USING gin (audiodb_genres)",
    "CREATE INDEX IF NOT EXISTS idx_tracks_wikidata_genres_gin ON tracks USING gin (wikidata_genres)",
    "CREATE INDEX IF NOT EXISTS idx_mb_request_queue_pending ON musicbrainz_request_queue (status, priority, created_at)",
)

# =============================================================================
# LEGACY ALIASES (For external compatibility)
# =============================================================================

TRACK_COLUMNS_TO_ENSURE = COLUMN_REGISTRY["tracks"]
DOWNLOAD_QUEUE_COLUMNS_TO_ENSURE = COLUMN_REGISTRY["download_queue"]
MUSICBRAINZ_RELEASES_COLUMNS_TO_ENSURE = COLUMN_REGISTRY["musicbrainz_releases"]
MUSICBRAINZ_RELEASE_TRACKS_COLUMNS_TO_ENSURE = COLUMN_REGISTRY["musicbrainz_release_tracks"]

QUEUE_STARTUP_COLUMNS_TO_ENSURE = {
    key: DOWNLOAD_QUEUE_COLUMNS_TO_ENSURE[key]
    for key in (
        "priority", "release_id", "release_source", "track_number", "disc_number",
        "status_changed_at", "updated_at",
    )
}
