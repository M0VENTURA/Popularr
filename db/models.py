"""SQLAlchemy ORM models for Popularr.

Auto-generated and hand-tuned from the db/schema.py definitions.
Upgraded to modern SQLAlchemy 2.0 type-hinted Mapped columns.

Conventions:
    - Mapped[Type] declarations are used over legacy Column() definitions.
    - Optional types (e.g., Mapped[str | None]) translate automatically to nullable=True.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Double,
    Float,
    ForeignKey,
    Integer,
    JSON,
    LargeBinary,
    Sequence,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db.engine import Base


# =============================================================================
# artists
# =============================================================================

class Artist(Base):
    __tablename__ = "artists"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    country: Mapped[str | None] = mapped_column(String)
    bio: Mapped[str | None] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(String)
    similar_artists_lastfm: Mapped[str | None] = mapped_column(Text)
    similar_artists_listenbrainz: Mapped[str | None] = mapped_column(Text)
    similar_artists_last_updated: Mapped[str | None] = mapped_column(String)

    def __repr__(self) -> str:
        return f"<Artist(id={self.id!r}, name={self.name!r})>"


# =============================================================================
# artist_stats
# =============================================================================

class ArtistStat(Base):
    __tablename__ = "artist_stats"

    artist_id: Mapped[str] = mapped_column(String, primary_key=True)
    artist_name: Mapped[str] = mapped_column(String)
    album_count: Mapped[int | None] = mapped_column(Integer)
    track_count: Mapped[int | None] = mapped_column(Integer)
    last_updated: Mapped[str | None] = mapped_column(String)

    def __repr__(self) -> str:
        return f"<ArtistStat(artist_id={self.artist_id!r})>"


# =============================================================================
# tracks — the largest table in the system
# =============================================================================

class Track(Base):
    __tablename__ = "tracks"

    id: Mapped[str] = mapped_column(String, primary_key=True)

    # Base Identifiers & Metadata
    artist_id: Mapped[str | None] = mapped_column(String)
    artist: Mapped[str | None] = mapped_column(String)
    album_artist: Mapped[str | None] = mapped_column(String)
    album: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    duration: Mapped[float | None] = mapped_column(Double)
    file_path: Mapped[str | None] = mapped_column(String)
    track_number: Mapped[str | None] = mapped_column(String)
    disc_number: Mapped[str | None] = mapped_column(String)
    year: Mapped[str | None] = mapped_column(String)
    release_year: Mapped[int | None] = mapped_column(Integer)
    releasecountry: Mapped[str | None] = mapped_column(String)
    artist_country: Mapped[str | None] = mapped_column(String)

    # Flags & Modifiers
    is_single: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    is_cover: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    is_cover_reason: Mapped[str | None] = mapped_column(String)
    original_cover_artist: Mapped[str | None] = mapped_column(String)
    cover_manual_override: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    cover_last_checked: Mapped[datetime | None] = mapped_column(DateTime)
    is_live: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    is_acoustic: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    is_remix: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    album_context_live: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    alternate_take: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    is_compilation: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    base_track_id: Mapped[str | None] = mapped_column(String)

    # Single Detection
    single_confidence: Mapped[str | None] = mapped_column(Text)
    single_confidence_score: Mapped[float | None] = mapped_column(Double)
    single_status: Mapped[str | None] = mapped_column(Text)
    single_sources: Mapped[str | None] = mapped_column(Text)
    single_sources_used: Mapped[str | None] = mapped_column(Text)
    single_detection_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    single_manual_override: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))

    # When a recording MusicBrainz search COMPLETED with no result (durable
    # counterpart of the per-process in-memory negative _mbid_cache) — see
    # db/schema.py for why is_album_incomplete treats a fresh stamp as
    # terminal. And when sync_album_file_tags last reconciled this track's
    # file tags against the DB.
    recording_mbid_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    file_tags_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    # When the scan last checked this row against its album's MusicBrainz
    # RELEASE (mapped or not). A fresh stamp means a missing
    # musicbrainz_releasetrackid is a genuine extra, not an unapplied update —
    # see db/schema.py and is_album_incomplete.
    release_identity_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    musicbrainz_albumtype_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    release_group_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    discogs_album_id_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    release_mbid_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    album_artist_mbid_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    artist_mbid_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    work_mbid_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    # ── Local metadata authority / Navidrome reconciliation ───────────────
    # See db/schema.py. A local file-tag correction keeps these fields dirty
    # until a VERIFIED Navidrome import observes the corrected values.
    local_tags_written_at: Mapped[datetime | None] = mapped_column(DateTime)
    metadata_dirty_for_navidrome: Mapped[bool | None] = mapped_column(
        server_default=text("FALSE")
    )
    navidrome_imported_at: Mapped[datetime | None] = mapped_column(DateTime)
    metadata_source: Mapped[str | None] = mapped_column(String)

    # Two-phase star rating (2026-10-14). FALSE = the album's stars were posted
    # by the PER-ALBUM pass (provisional, partial artist context); TRUE = the
    # artist-boundary reconcile pass re-rated it with the complete catalogue.
    # Read as a GROUP over an album's tracks — see db/schema.py.
    stars_reconciled: Mapped[bool | None] = mapped_column(server_default=text("TRUE"))

    # Duplicate-version verdict (2026-12-08). ``recommend_duplicate_keeper``
    # decides which copy of a track downloaded twice should be kept, and why.
    # Stored so a NEWLY imported copy has a verdict immediately, and so the
    # album page can show it without re-scoring every file. Advisory only —
    # these never cause a delete. See db/schema.py.
    duplicate_verdict: Mapped[str | None] = mapped_column(Text)
    duplicate_reason: Mapped[str | None] = mapped_column(Text)
    duplicate_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    #: The other copies this row was judged against (comma-separated ids), so a
    #: verdict can be recognised as stale when the group changes.
    duplicate_group_ids: Mapped[str | None] = mapped_column(Text)

    # Genres & Classifications
    genres: Mapped[str | None] = mapped_column(Text)
    #: Provenance of ``genres``: ``user_manual`` (a genuine user edit, preserved
    #: by a rebuild), ``popularr_generated`` (written by the scan/resync) or NULL
    #: (legacy/imported). Distinguishes a real choice from generated output.
    genre_source: Mapped[str | None] = mapped_column(String)
    #: The pre-rebuild ``genres`` value. ``_persist`` fills it ONCE
    #: (``COALESCE(genres_backup, genres)``), so a rebuild is reversible.
    genres_backup: Mapped[str | None] = mapped_column(Text)
    #: Per-genre contributing source groups (JSON object genre -> [groups]).
    genre_source_groups: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON, "sqlite")
    )
    #: Evidence state for this track's genre value: ``MATCHES`` (nothing to do)
    #: or ``NEEDS_EVIDENCE`` (no allowlisted provider column has a value).
    #: Written by ``genre_resync_service._persist_needs_evidence``; read by
    #: ``rating_v2.phase5_validation.validate_genre_provenance``.
    #:
    #: ⚠️ DECLARED HERE because migration 051 was its ONLY definition. Omitting
    #: it made ``Track.__table__.create()`` — which the whole test suite uses to
    #: build its schema — produce a ``tracks`` table without the column, and both
    #: callers swallow the resulting ``OperationalError``, so the NEEDS_EVIDENCE
    #: stamp silently never happened there. Same failure mode the
    #: ``audiodb_genres`` note below records.
    genre_status: Mapped[str | None] = mapped_column(Text)
    genre: Mapped[str | None] = mapped_column(String)
    manual_genres: Mapped[str | None] = mapped_column(Text)
    navidrome_genres: Mapped[str | None] = mapped_column(Text)
    spotify_genres: Mapped[str | None] = mapped_column(Text)
    lastfm_tags: Mapped[str | None] = mapped_column(Text)
    listenbrainz_genres: Mapped[str | None] = mapped_column(Text)
    discogs_genres: Mapped[str | None] = mapped_column(Text)
    #: Discogs styles kept separate from top-level genres, with parent genre
    #: context per style: [{name: "Hardcore", genres: ["Rock"]}].
    discogs_styles: Mapped[list[Any] | None] = mapped_column(
        JSONB().with_variant(JSON, "sqlite")
    )
    musicbrainz_genres: Mapped[str | None] = mapped_column(Text)
    essentia_genres: Mapped[str | None] = mapped_column(Text)
    # AudioDB/Wikidata genres were added by db/schema.py's _ensure_columns with
    # their registry type (JSONB), never by migration 001, so unlike the genre
    # columns above they are genuinely JSONB in a live database and hold a JSON
    # LIST.  Omitting them here made Track.__table__.create() — which the whole
    # test suite uses to build its schema — produce a tracks table without
    # them, so every query naming them raised OperationalError that callers
    # such as the genre aggregation swallow as a warning.
    audiodb_genres: Mapped[list[str] | None] = mapped_column(
        JSONB().with_variant(JSON, "sqlite")
    )
    wikidata_genres: Mapped[list[str] | None] = mapped_column(
        JSONB().with_variant(JSON, "sqlite")
    )
    tags_last_updated: Mapped[str | None] = mapped_column(String)

    # Mood & Audio Features
    mood: Mapped[str | None] = mapped_column(String)
    mood_confidence: Mapped[float | None] = mapped_column(Double)
    mood_source: Mapped[str | None] = mapped_column(String)
    mood_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    danceability: Mapped[float | None] = mapped_column(Double)
    bpm: Mapped[float | None] = mapped_column(Double)
    essentia_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    essentia_model_version: Mapped[str | None] = mapped_column(String)
    essentia_scan_version: Mapped[str | None] = mapped_column(String)

    # Scoring, Popularity & Playcounts
    stars: Mapped[int | None] = mapped_column(Integer)
    star_rating: Mapped[int | None] = mapped_column(Integer)
    #: A genuine USER rating (Navidrome userRating or a manual star edit), as
    #: opposed to an engine-computed value or a legacy/automatic freeze. V2
    #: preserves only these rows; see ``rating_v2.engine``.
    rating_manual: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    #: Explicit provenance. Only ``user`` is permanently exempt from V2.
    rating_source: Mapped[str | None] = mapped_column(String)
    rating_engine_version: Mapped[int | None] = mapped_column(Integer)
    rating_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    rating_migration_id: Mapped[str | None] = mapped_column(String)
    #: The pre-V2 stars, written once so a migration is reversible.
    previous_stars: Mapped[int | None] = mapped_column(Integer)
    popularity: Mapped[float | None] = mapped_column(Double)
    final_score: Mapped[float | None] = mapped_column(Double)
    # PRE-album-relative-remap blend; see db/schema.py for why it cannot be
    # recovered from ``final_score``.
    raw_score: Mapped[float | None] = mapped_column(Double)
    age_score: Mapped[float | None] = mapped_column(Double)
    spotify_score: Mapped[float | None] = mapped_column(Double)
    lastfm_score: Mapped[float | None] = mapped_column(Double)
    listenbrainz_score: Mapped[float | None] = mapped_column(Double)
    popularity_marked: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    popularity_frozen: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    popularity_frozen_at: Mapped[datetime | None] = mapped_column(DateTime)
    exclude_from_stats: Mapped[bool | None] = mapped_column(
        server_default=text("FALSE")
    )

    # ── Rating Engine V2 diagnostics ─────────────────────────────────────
    # V2 is a second, independent engine. These columns never replace the V1
    # star columns; they make every V2 decision explainable and allow a
    # V1-vs-V2 comparison without touching production ratings.
    v2_stars: Mapped[int | None] = mapped_column(Integer)
    v2_base_stars: Mapped[int | None] = mapped_column(Integer)
    v2_demotion_reason: Mapped[str | None] = mapped_column(String(128))
    v2_catalogue_identity: Mapped[str | None] = mapped_column(String(255))
    v2_catalogue_size: Mapped[int | None] = mapped_column(Integer)
    v2_single_override: Mapped[str | None] = mapped_column(String(32))
    v2_reason: Mapped[str | None] = mapped_column(Text)
    v2_catalogue_percentile: Mapped[float | None] = mapped_column(Double)
    v2_album_percentile: Mapped[float | None] = mapped_column(Double)
    v2_adjusted_score: Mapped[float | None] = mapped_column(Double)
    v2_album_strength: Mapped[float | None] = mapped_column(Double)
    v2_album_tier: Mapped[str | None] = mapped_column(String(16))
    v2_lb_signal: Mapped[float | None] = mapped_column(Double)
    v2_age_adjusted_signal: Mapped[float | None] = mapped_column(Double)
    v2_age_cohort_median: Mapped[float | None] = mapped_column(Double)
    v2_age_cohort_label: Mapped[str | None] = mapped_column(String(32))
    v2_single_confidence: Mapped[str | None] = mapped_column(String(16))
    v2_five_star_route: Mapped[str | None] = mapped_column(String(64))
    v2_five_star_slot_rank: Mapped[int | None] = mapped_column(Integer)
    v2_upper_tier_count: Mapped[int | None] = mapped_column(Integer)
    v2_upper_tier_max: Mapped[int | None] = mapped_column(Integer)
    v2_coverage_ok: Mapped[bool | None] = mapped_column(Boolean)
    v2_diagnostic: Mapped[str | None] = mapped_column(String(32))
    v2_computed_at: Mapped[datetime | None] = mapped_column(DateTime)
    rating_origin: Mapped[str | None] = mapped_column(String(32))
    lb_signal_source: Mapped[str | None] = mapped_column(String(32))
    lb_identity_suspect: Mapped[bool | None] = mapped_column(
        Boolean, server_default=text("FALSE")
    )
    lb_identity_reason: Mapped[str | None] = mapped_column(String(128))
    album_class: Mapped[str | None] = mapped_column(String(32))
    v2_route_stars: Mapped[int | None] = mapped_column(Integer)
    v2_final_stars: Mapped[int | None] = mapped_column(Integer)
    stored_score_inputs: Mapped[list[str] | None] = mapped_column(
        JSONB().with_variant(JSON, "sqlite")
    )
    # SPEC §1.2 / §9 identity and §12 single dimensions
    canonical_song_id: Mapped[str | None] = mapped_column(String)
    recording_id: Mapped[str | None] = mapped_column(String)
    version_class: Mapped[str | None] = mapped_column(String)
    core_album_id: Mapped[str | None] = mapped_column(String)
    is_core_track: Mapped[bool | None] = mapped_column(Boolean)
    single_identity_confidence: Mapped[float | None] = mapped_column(Double)
    single_campaign_confidence: Mapped[float | None] = mapped_column(Double)
    single_confidence_class: Mapped[str | None] = mapped_column(String)
    single_timing_class: Mapped[str | None] = mapped_column(String)
    single_match_type: Mapped[str | None] = mapped_column(String)
    single_release_date: Mapped[str | None] = mapped_column(String)
    single_date_precision: Mapped[str | None] = mapped_column(String)
    single_cap_exception: Mapped[bool | None] = mapped_column(Boolean)
    # SPEC §37 diagnostics / §38 hashes
    rating_config_version: Mapped[str | None] = mapped_column(String)
    rating_mode: Mapped[str | None] = mapped_column(String)
    lb_sample_confidence: Mapped[str | None] = mapped_column(String)
    age_cohort_id: Mapped[str | None] = mapped_column(String)
    age_cohort_version: Mapped[str | None] = mapped_column(String)
    shrunk_catalogue_percentile: Mapped[float | None] = mapped_column(Double)
    album_percentile_status: Mapped[str | None] = mapped_column(String)
    five_star_candidate: Mapped[bool | None] = mapped_column(Boolean)
    upper_tier_rank: Mapped[int | None] = mapped_column(Integer)
    version_collision: Mapped[bool | None] = mapped_column(Boolean)
    rating_confidence: Mapped[float | None] = mapped_column(Double)
    rating_input_hash: Mapped[str | None] = mapped_column(String)
    provider_snapshot_at: Mapped[datetime | None] = mapped_column(DateTime)
    genre_input_hash: Mapped[str | None] = mapped_column(String)
    genre_diagnostics: Mapped[str | None] = mapped_column(Text)
    genre_pipeline_version: Mapped[str | None] = mapped_column(String)

    # External Provider IDs
    mbid: Mapped[str | None] = mapped_column(String)
    suggested_mbid: Mapped[str | None] = mapped_column(String)
    recording_mbid: Mapped[str | None] = mapped_column(String)
    musicbrainz_id: Mapped[str | None] = mapped_column(String)
    musicbrainz_trackid: Mapped[str | None] = mapped_column(String)
    musicbrainz_albumid: Mapped[str | None] = mapped_column(String)
    musicbrainz_album_mbid: Mapped[str | None] = mapped_column(String)
    musicbrainz_artistid: Mapped[str | None] = mapped_column(String)
    musicbrainz_albumartistid: Mapped[str | None] = mapped_column(String)
    musicbrainz_releasegroupid: Mapped[str | None] = mapped_column(String)
    musicbrainz_releasetrackid: Mapped[str | None] = mapped_column(String)
    musicbrainz_workid: Mapped[str | None] = mapped_column(String)
    musicbrainz_albumstatus: Mapped[str | None] = mapped_column(String)
    musicbrainz_albumtype: Mapped[str | None] = mapped_column(String)
    discogs_artist_id: Mapped[str | None] = mapped_column(String)

    # System & Sync
    writer: Mapped[str | None] = mapped_column(String)
    #: Confirmed recording-level VOCALISTS (JSON list). Populated from
    #: MusicBrainz performer/vocal relations, with the recording artist credit
    #: as the fallback. The Essential Vocalist collection uses it to include a
    #: vocalist's guest performances on other artists' releases.
    vocalists: Mapped[str | None] = mapped_column(String)
    isrc: Mapped[str | None] = mapped_column(String)
    work: Mapped[str | None] = mapped_column(String)
    pending_mb_updates: Mapped[str | None] = mapped_column(Text)
    mb_ignored_fields: Mapped[str | None] = mapped_column(Text)
    last_scanned: Mapped[str | None] = mapped_column(String)
    verification_status: Mapped[str | None] = mapped_column(String)
    verification_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    verification_error: Mapped[str | None] = mapped_column(String)

    # ── Registry sync ────────────────────────────────────────────────────────
    # Columns db/schema.py's COLUMN_REGISTRY declares (and _ensure_columns
    # grows in production) that Track.__table__ was MISSING. The test suite
    # builds its tracks table from THIS model, so every query naming them
    # failed with "no such column" in tests while production had them — the
    # same drift class as the 2026-09-28 genre-column fix (86b1ea4c).
    # `composer` is the reverse direction: migration 001 created it in
    # production, but neither the registry nor the ORM declared it.
    composer: Mapped[str | None] = mapped_column(String)
    lyricist: Mapped[str | None] = mapped_column(String)
    albumversion: Mapped[str | None] = mapped_column(String)
    asin: Mapped[str | None] = mapped_column(String)
    barcode: Mapped[str | None] = mapped_column(String)
    catalognumber: Mapped[str | None] = mapped_column(String)
    copyright: Mapped[str | None] = mapped_column(String)
    discsubtitle: Mapped[str | None] = mapped_column(String)
    disctotal: Mapped[str | None] = mapped_column(String)
    tracktotal: Mapped[str | None] = mapped_column(String)
    explicitstatus: Mapped[str | None] = mapped_column(String)
    iswc: Mapped[str | None] = mapped_column(String)
    language: Mapped[str | None] = mapped_column(String)
    media: Mapped[str | None] = mapped_column(String)
    original_title: Mapped[str | None] = mapped_column(String)
    originaldate: Mapped[str | None] = mapped_column(String)
    originalyear: Mapped[str | None] = mapped_column(String)
    recordlabel: Mapped[str | None] = mapped_column(String)
    release_title: Mapped[str | None] = mapped_column(String)
    # MusicBrainz release-group disambiguation ("Blue Album" on self-titled
    # Weezer releases). Display/grouping only — never written into file tags.
    release_group_disambiguation: Mapped[str | None] = mapped_column(String)
    # Custom albums not on MusicBrainz/Discogs: '1' = skip the album-release
    # lookups (see album_lookup_skip_service).
    album_lookup_skip: Mapped[str | None] = mapped_column(String)
    releasedate: Mapped[str | None] = mapped_column(String)
    releasestatus: Mapped[str | None] = mapped_column(String)
    releasetype: Mapped[str | None] = mapped_column(String)
    script: Mapped[str | None] = mapped_column(String)
    spotify_album_type: Mapped[str | None] = mapped_column(String)
    discogs_album_id: Mapped[str | None] = mapped_column(String)
    navidrome_added_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    musicbrainz_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    lastfm_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    listenbrainz_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    discogs_last_updated: Mapped[datetime | None] = mapped_column(DateTime)
    lastfm_listeners: Mapped[int | None] = mapped_column(Integer)
    listenbrainz_listens: Mapped[int | None] = mapped_column(Integer)
    listenbrainz_users: Mapped[int | None] = mapped_column(Integer)
    lastfm_playcount: Mapped[int | None] = mapped_column(BigInteger)
    lastfm_playcount_available: Mapped[bool | None] = mapped_column(Boolean)

    def __repr__(self) -> str:
        return f"<Track(id={self.id!r}, title={self.title!r}, artist={self.artist!r})>"


# =============================================================================
# scan_history
# =============================================================================

class ScanHistory(Base):
    __tablename__ = "scan_history"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("scan_history_id_seq"), primary_key=True)
    scan_type: Mapped[str | None] = mapped_column(String)
    artist: Mapped[str | None] = mapped_column(String)
    album: Mapped[str | None] = mapped_column(String)
    status: Mapped[str | None] = mapped_column(String)
    message: Mapped[str | None] = mapped_column(String)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_seconds: Mapped[float | None] = mapped_column(Double)
    changed_albums: Mapped[int | None] = mapped_column(Integer)
    tracks_added: Mapped[int | None] = mapped_column(Integer)
    session_id: Mapped[str | None] = mapped_column(String(64), index=True)

    def __repr__(self) -> str:
        return f"<ScanHistory(id={self.id}, artist={self.artist!r}, status={self.status!r})>"


# =============================================================================
# album_scan_state
# =============================================================================

class AlbumScanState(Base):
    """When each (scan_type, artist, album) last COMPLETED.

    ⚠️ A PROJECTION OF ``scan_history``, not a second source of truth. The scan
    asks "is this album due?" 1-3 times per album; ``scan_history`` is unbounded
    and cannot answer from an index, so the answer is read from here in ONE
    query per scan. ``artist_key``/``album_key`` are casefolded, matching the
    case-insensitive lookups the history query had to do in SQL.
    """

    __tablename__ = "album_scan_state"

    scan_type: Mapped[str] = mapped_column(String, primary_key=True)
    artist_key: Mapped[str] = mapped_column(String, primary_key=True)
    album_key: Mapped[str] = mapped_column(String, primary_key=True)
    artist: Mapped[str | None] = mapped_column(String)
    album: Mapped[str | None] = mapped_column(String)
    last_status: Mapped[str | None] = mapped_column(String)
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )

    def __repr__(self) -> str:
        return (
            f"<AlbumScanState({self.scan_type!r}, {self.artist_key!r}, "
            f"{self.album_key!r}, at={self.last_scanned_at!r})>"
        )


# =============================================================================
# scan_states 
# =============================================================================

class ScanState(Base):
    __tablename__ = "scan_states"

    scan_type: Mapped[str] = mapped_column(String, primary_key=True)
    is_running: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    status: Mapped[str | None] = mapped_column(String, server_default=text("'idle'"))
    stop_requested: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    current_artist: Mapped[str | None] = mapped_column(String)
    last_scanned_artist: Mapped[str | None] = mapped_column(String)
    extra_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    session_id: Mapped[str | None] = mapped_column(String(64), index=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), 
        server_default=text("CURRENT_TIMESTAMP"), 
        onupdate=func.now()
    )

    def __repr__(self) -> str:
        return f"<ScanState(scan_type={self.scan_type!r}, status={self.status!r})>"


# =============================================================================
# scan_leases / scan_sessions
# =============================================================================

class ScanLease(Base):
    """Cross-process mutual exclusion for a scan family, stored in the DB.

    One row per ``lock_key`` (``global``, ``navidrome``). A lease is claimed,
    renewed by the owning session's heartbeat, and expires when the worker dies.
    The row is the sole authority: no process-local registry or host file lock
    participates in the decision.
    """

    __tablename__ = "scan_leases"

    lock_key: Mapped[str] = mapped_column(String, primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    owner: Mapped[str | None] = mapped_column(String(255))
    acquired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<ScanLease(lock_key={self.lock_key!r}, session={self.session_id!r})>"


class ScanSession(Base):
    """One scan run: identity, ownership, lease, progress and stop state.

    ``session_id`` keys progress writes and ``scan_history`` rows so an older
    run can never update or stop a newer run of the same ``scan_type``.
    """

    __tablename__ = "scan_sessions"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    lock_key: Mapped[str] = mapped_column(String, index=True)
    scan_type: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str | None] = mapped_column(String, server_default=text("'starting'"))
    stop_requested: Mapped[bool | None] = mapped_column(Boolean, server_default=text("FALSE"))
    owner: Mapped[str | None] = mapped_column(String(255))
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_artist: Mapped[str | None] = mapped_column(String)
    progress: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    checkpoint: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    extra_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )

    def __repr__(self) -> str:
        return (
            f"<ScanSession(session_id={self.session_id!r}, "
            f"scan_type={self.scan_type!r}, status={self.status!r})>"
        )


# =============================================================================
# download_queue
# =============================================================================

class DownloadQueue(Base):
    __tablename__ = "download_queue"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("download_queue_id_seq"), primary_key=True)
    artist: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    album: Mapped[str | None] = mapped_column(String)
    status: Mapped[str | None] = mapped_column(String, server_default=text("'queued'"))
    source: Mapped[str | None] = mapped_column(String, server_default=text("'soulseek'"))
    priority: Mapped[int | None] = mapped_column(Integer, server_default=text("5"))
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    # Extended columns
    album_artist: Mapped[str | None] = mapped_column(String)
    track_number: Mapped[str | None] = mapped_column(String)
    disc_number: Mapped[str | None] = mapped_column(String)
    year: Mapped[str | None] = mapped_column(String)
    release_year: Mapped[int | None] = mapped_column(Integer)
    release_id: Mapped[str | None] = mapped_column(String)
    release_source: Mapped[str | None] = mapped_column(String)
    release_mbid: Mapped[str | None] = mapped_column(String)
    recording_mbid: Mapped[str | None] = mapped_column(String)
    # Redownload replacement: the library track whose file is removed after
    # this queue row imports successfully.
    replace_track_id: Mapped[str | None] = mapped_column(String)
    # Album-scoped MusicBrainz identity stored at QUEUE time.  It used to live
    # only inside the ``metadata`` JSONB, so a queue path that skipped that blob
    # left the row with no release group and the imported file split into its
    # own album (see migration 017).
    musicbrainz_releasegroupid: Mapped[str | None] = mapped_column(String)
    cover_art_url: Mapped[str | None] = mapped_column(String)
    duration: Mapped[float | None] = mapped_column(Double)
    found_filename: Mapped[str | None] = mapped_column(String)
    file_path: Mapped[str | None] = mapped_column(String)
    matched_file_path: Mapped[str | None] = mapped_column(String)
    music_file_path: Mapped[str | None] = mapped_column(String)
    failure_reason: Mapped[str | None] = mapped_column(String)
    retry_count: Mapped[int | None] = mapped_column(Integer, server_default=text("0"))
    # NOTE: ``max_retries`` was removed in migration 015 — it was never enforced
    # (mark_failed ignores any ceiling), so retries are deliberately unbounded.
    retry_delay_minutes: Mapped[int | None] = mapped_column(Integer, server_default=text("30"))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_failure_time: Mapped[datetime | None] = mapped_column(DateTime)
    imported_at: Mapped[datetime | None] = mapped_column(DateTime)
    copied_individually: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    copied_individually_at: Mapped[datetime | None] = mapped_column(DateTime)
    match_confidence: Mapped[float | None] = mapped_column(Double)
    match_method: Mapped[str | None] = mapped_column(String)
    metadata_data: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB, server_default=text("'{}'::jsonb"))
    metadata_id: Mapped[int | None] = mapped_column(BigInteger)
    release_metadata_id: Mapped[int | None] = mapped_column(BigInteger)
    collection_track_id: Mapped[str | None] = mapped_column(String)
    collection_matched_at: Mapped[str | None] = mapped_column(String)
    in_collection: Mapped[int | None] = mapped_column(Integer, server_default=text("0"))
    auto_delete_at: Mapped[datetime | None] = mapped_column(DateTime)
    queue_folder: Mapped[str | None] = mapped_column(String)
    is_manual_download: Mapped[bool | None] = mapped_column(server_default=text("FALSE"))
    slskd_username: Mapped[str | None] = mapped_column(String)
    slskd_transfer_id: Mapped[str | None] = mapped_column(String)
    slskd_state: Mapped[str | None] = mapped_column(String)
    slskd_queue_position: Mapped[int | None] = mapped_column(Integer)
    slskd_last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)
    # The "bytes actually moved" clock: written only when the observed byte
    # count CHANGES, so this ages while a frozen transfer sits there.
    slskd_bytes_seen: Mapped[int | None] = mapped_column(BigInteger)
    slskd_progress_at: Mapped[datetime | None] = mapped_column(DateTime)
    search_query: Mapped[str | None] = mapped_column(String)
    source_id: Mapped[str | None] = mapped_column(String)
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    def __repr__(self) -> str:
        return f"<DownloadQueue(id={self.id}, title={self.title!r}, status={self.status!r})>"


# =============================================================================
# bookmarks
# =============================================================================

class Bookmark(Base):
    __tablename__ = "bookmarks"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("bookmarks_id_seq"), primary_key=True)
    bookmark_type: Mapped[str | None] = mapped_column(String)
    type: Mapped[str | None] = mapped_column(String)
    entity_id: Mapped[str | None] = mapped_column(String)
    name: Mapped[str | None] = mapped_column(String)
    artist_name: Mapped[str | None] = mapped_column(String)
    album_name: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    notes: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    def __repr__(self) -> str:
        return f"<Bookmark(id={self.id}, name={self.name!r})>"


# =============================================================================
# genre_updates
# =============================================================================

class GenreUpdate(Base):
    __tablename__ = "genre_updates"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("genre_updates_id_seq"), primary_key=True)
    artist_name: Mapped[str | None] = mapped_column(String)
    album_name: Mapped[str | None] = mapped_column(String)
    track_id: Mapped[str | None] = mapped_column(String)
    genres_before: Mapped[str | None] = mapped_column(String)
    genres_after: Mapped[str | None] = mapped_column(String)
    action_type: Mapped[str | None] = mapped_column(String)
    affected_track_count: Mapped[int | None] = mapped_column(Integer)
    change_summary: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    def __repr__(self) -> str:
        return f"<GenreUpdate(id={self.id}, action={self.action_type!r})>"


# =============================================================================
# slskd_search_logs
# =============================================================================

class SlskdSearchLog(Base):
    __tablename__ = "slskd_search_logs"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("slskd_search_logs_id_seq"), primary_key=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"))
    search_type: Mapped[str | None] = mapped_column(String)
    query: Mapped[str | None] = mapped_column(String)
    queue_id: Mapped[int | None] = mapped_column(Integer)
    artist: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    album: Mapped[str | None] = mapped_column(String)
    result_count: Mapped[int | None] = mapped_column(Integer, server_default=text("0"))
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(String)
    selected_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    results: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    def __repr__(self) -> str:
        return f"<SlskdSearchLog(id={self.id}, query={self.query!r})>"


# =============================================================================
# musicbrainz_releases
# =============================================================================

class MusicbrainzRelease(Base):
    __tablename__ = "musicbrainz_releases"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("musicbrainz_releases_id_seq"), primary_key=True)
    release_id: Mapped[str] = mapped_column(String, unique=True)
    release_title: Mapped[str] = mapped_column(String)
    artist: Mapped[str] = mapped_column(String)
    release_year: Mapped[int | None] = mapped_column(Integer)
    total_tracks: Mapped[int | None] = mapped_column(Integer)
    monitoring_folder_path: Mapped[str | None] = mapped_column(String)
    final_folder_path: Mapped[str | None] = mapped_column(String)
    status: Mapped[str | None] = mapped_column(String, server_default=text("'active'"))
    method: Mapped[str | None] = mapped_column(String)
    discovered_count: Mapped[int | None] = mapped_column(Integer, server_default=text("0"))
    organized_count: Mapped[int | None] = mapped_column(Integer, server_default=text("0"))
    finalized_count: Mapped[int | None] = mapped_column(Integer, server_default=text("0"))
    album_artist: Mapped[str | None] = mapped_column(String)
    genres: Mapped[str | None] = mapped_column(String)
    cover_art_url: Mapped[str | None] = mapped_column(String)
    release_source: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime)

    tracks: Mapped[list["MusicbrainzReleaseTrack"]] = relationship(
        back_populates="release",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<MusicbrainzRelease(id={self.id}, release_id={self.release_id!r})>"


# =============================================================================
# musicbrainz_release_tracks
# =============================================================================

class MusicbrainzReleaseTrack(Base):
    __tablename__ = "musicbrainz_release_tracks"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("musicbrainz_release_tracks_id_seq"), primary_key=True)
    release_id: Mapped[str] = mapped_column(String, ForeignKey("musicbrainz_releases.release_id"))
    queue_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("download_queue.id"))
    disc_number: Mapped[int | None] = mapped_column(Integer)
    track_number: Mapped[int | None] = mapped_column(Integer)
    track_title: Mapped[str | None] = mapped_column(String)
    track_artist: Mapped[str | None] = mapped_column(String)
    duration: Mapped[int | None] = mapped_column(Integer)
    isrc: Mapped[str | None] = mapped_column(String)
    recording_title: Mapped[str | None] = mapped_column(String)
    recording_mbid: Mapped[str | None] = mapped_column(String)
    composer: Mapped[str | None] = mapped_column(String)
    album_artist: Mapped[str | None] = mapped_column(String)
    year: Mapped[str | None] = mapped_column(String)
    status: Mapped[str | None] = mapped_column(String, server_default=text("'queued'"))
    found_filename: Mapped[str | None] = mapped_column(String)
    file_path: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    release: Mapped["MusicbrainzRelease"] = relationship(back_populates="tracks")

    def __repr__(self) -> str:
        return f"<MusicbrainzReleaseTrack(id={self.id}, title={self.track_title!r})>"


# =============================================================================
# musicbrainz_release_payloads
# =============================================================================

class MusicbrainzReleasePayload(Base):
    """A flattened MusicBrainz release payload, stored verbatim as JSON.

    ⚠️ DELIBERATELY NOT ``musicbrainz_release_tracks``. That table is ALSO the
    download queue's tracking table (queue_id/status/file_path, FK'd to
    download_queue, pruned by retention), and it stores only 8 of the ~25
    fields ``_flatten_release`` returns — so reading a release back from it
    silently dropped ``artist_mbid``, ``release_track_mbid``, ``work_mbid``,
    ``writer``/``composer``/``lyricist`` and the totals. Storing the payload as
    JSON means a cache hit is identical to a live fetch, and nothing can drift
    when ``_flatten_release`` grows a field.

    See ``db/repositories/release_payload_cache.py``.
    """

    __tablename__ = "musicbrainz_release_payloads"

    release_id: Mapped[str] = mapped_column(String, primary_key=True)
    payload: Mapped[dict | None] = mapped_column(JSON)
    fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )

    def __repr__(self) -> str:
        return f"<MusicbrainzReleasePayload(release_id={self.release_id!r})>"


class MusicbrainzReleaseRawPayload(Base):
    """The RAW MusicBrainz release document, stored verbatim as JSON.

    Sits beside ``musicbrainz_release_payloads`` (the flattened form): the scan's
    ``AlbumReleaseSnapshot`` parses ``media[].tracks[].recording`` off the raw
    document, so caching the flattened payload alone could not serve a later
    scan without re-fetching from MusicBrainz. A release looked up once is
    persisted here and reused by future scans and download matching.

    See ``db/repositories/release_payload_cache.py``.
    """

    __tablename__ = "musicbrainz_release_raw_payloads"

    release_id: Mapped[str] = mapped_column(String, primary_key=True)
    payload: Mapped[dict | None] = mapped_column(JSON)
    fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )

    def __repr__(self) -> str:
        return f"<MusicbrainzReleaseRawPayload(release_id={self.release_id!r})>"


# =============================================================================
# missing_releases
# =============================================================================

class MissingRelease(Base):
    __tablename__ = "missing_releases"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("missing_releases_id_seq"), primary_key=True)
    artist: Mapped[str] = mapped_column(String)
    release_id: Mapped[str] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    primary_type: Mapped[str | None] = mapped_column(String)
    first_release_date: Mapped[str | None] = mapped_column(String)
    cover_art_url: Mapped[str | None] = mapped_column(String)
    category: Mapped[str | None] = mapped_column(String)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    tracklist: Mapped[str | None] = mapped_column(String)

    def __repr__(self) -> str:
        return f"<MissingRelease(id={self.id}, release_id={self.release_id!r})>"


# =============================================================================
# album_art
# =============================================================================

class AlbumArt(Base):
    __tablename__ = "album_art"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("album_art_id_seq"), primary_key=True)
    artist_name: Mapped[str] = mapped_column(String)
    album_name: Mapped[str] = mapped_column(String)
    image_data: Mapped[bytes | None] = mapped_column(LargeBinary)
    image_mime_type: Mapped[str | None] = mapped_column(String)
    source: Mapped[str | None] = mapped_column(String)
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    def __repr__(self) -> str:
        return f"<AlbumArt(id={self.id}, artist={self.artist_name!r}, album={self.album_name!r})>"


# =============================================================================
# missing_album_tracks
# =============================================================================

class MissingAlbumTrack(Base):
    __tablename__ = "missing_album_tracks"

    id: Mapped[int] = mapped_column(BigInteger, Sequence("missing_album_tracks_id_seq"), primary_key=True)
    artist_name: Mapped[str] = mapped_column(String, nullable=False)
    album_name: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    
    track_number: Mapped[str | None] = mapped_column(String)
    track_artist: Mapped[str | None] = mapped_column(String)
    year: Mapped[str | None] = mapped_column(String)
    release_id: Mapped[str | None] = mapped_column(String)
    recording_mbid: Mapped[str | None] = mapped_column(String)
    
    duration: Mapped[int | None] = mapped_column(Integer)
    disc_number: Mapped[int | None] = mapped_column(Integer, server_default=text("1"))
    #: A trailing/bonus track on the release. Bonus tracks are still offered for
    #: download, but they are not an "album is incomplete" correction.
    is_bonus: Mapped[bool] = mapped_column(Boolean, server_default=text("FALSE"), nullable=False)
    ignored: Mapped[bool] = mapped_column(Boolean, server_default=text("FALSE"), nullable=False)
    
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))

    __table_args__ = (
        UniqueConstraint(
            "artist_name", 
            "album_name", 
            "title", 
            "disc_number", 
            name="uq_missing_album_tracks"
        ),
    )

    def __repr__(self) -> str:
        return f"<MissingAlbumTrack(id={self.id}, artist={self.artist_name!r}, title={self.title!r})>"


# =============================================================================
# playlist_song_rejections
# =============================================================================

class PlaylistSongRejection(Base):
    """A Navidrome song ID the server refused to store in a playlist."""

    __tablename__ = "playlist_song_rejections"

    server_key: Mapped[str] = mapped_column(String, primary_key=True)
    playlist_name: Mapped[str] = mapped_column(String, primary_key=True)
    song_id: Mapped[str] = mapped_column(String, primary_key=True)
    track_hint: Mapped[str | None] = mapped_column(String)
    first_seen: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    last_seen: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )


# =============================================================================
# cover_retry_queue
# =============================================================================

class CoverRetryQueue(Base):
    """Durable retry queue for cover lookups hit by a MusicBrainz outage."""

    __tablename__ = "cover_retry_queue"

    retry_key: Mapped[str] = mapped_column(String, primary_key=True)
    track_id: Mapped[str | None] = mapped_column(String)
    scope_type: Mapped[str] = mapped_column(String, nullable=False, default="track")
    scope_key: Mapped[str | None] = mapped_column(String)
    artist: Mapped[str | None] = mapped_column(String)
    album: Mapped[str | None] = mapped_column(String)
    work_mbid: Mapped[str | None] = mapped_column(String)
    recording_mbid: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)
    lookup_metadata: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
