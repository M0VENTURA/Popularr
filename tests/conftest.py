"""
Pytest configuration and shared fixtures for Popularr.

Provides:
- ``app`` fixture — Quart application instance
- ``client`` fixture — authenticated HTTP test client for requests
- ``unauthed_client`` fixture — HTTP test client with NO session
- ``db_session`` fixture — isolated database session per test
- ``sample_track`` fixture — a sample track record for testing
"""

from __future__ import annotations

import os
import re
import pytest

os.environ.setdefault("CONFIG_PATH", "/dev/null")
# The app bootstraps its log file at import time (``ensure_default_log_files``);
# point it at a writable scratch path so test environments without /config do
# not blow up on import.
import tempfile
os.environ.setdefault("LOG_PATH", os.path.join(tempfile.mkdtemp(), "app.log"))
# ⭐ Runtime STATE lives in ``<SCAN_STATE_DIR>`` (default ``/state``): the API
# rate-limiter counters, scan progress files, and the DURABLE playlist-push
# signatures. Without this the suite writes into a real ``/state`` when one
# exists (and silently fails to when it does not), so the playlist-skip tests
# would pass or fail depending on who ran them last.
os.environ.setdefault("SCAN_STATE_DIR", tempfile.mkdtemp(prefix="popularr-state-"))
# Production is PostgreSQL-only; an explicit DATABASE_URL keeps the unit
# test suite self-contained on an in-memory SQLite engine.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
# Mark the app as "configured" (Navidrome present) so the auth gate treats
# tests as normal operation rather than first-run setup.  Without this every
# request would be redirected to the setup wizard.
os.environ.setdefault("POPULARLR_NAV_URL", "http://navidrome:4533")
os.environ.setdefault("POPULARLR_NAV_USER", "admin")
os.environ.setdefault("POPULARLR_NAV_PASS", "password")
# A unit test must never block for the production 10-minute crash-recovery
# wait. The scan pipeline reads this at call time.
os.environ.setdefault("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "1")


@pytest.fixture(autouse=True)
def _legacy_rating_engine_for_existing_tests(monkeypatch):
    """Default the test suite to V1 unless a test opts into V2.

    Production ships ``rating_v2.enabled: true``. Thousands of existing tests
    pin V1 behaviour, so they must not suddenly route through a new engine just
    because the default changed. V2-specific tests monkeypatch this back on.
    """
    import helpers.config_helpers as config_helpers

    real = config_helpers.get_rating_v2_config

    def _v1_by_default(config=None):
        cfg = real(config)
        cfg["enabled"] = False
        return cfg

    monkeypatch.setattr(config_helpers, "get_rating_v2_config", _v1_by_default)


@pytest.fixture(autouse=True)
def _reset_db_outage_breaker():
    """Never let one test's simulated outage leak into the next test."""
    from db.engine import reset_db_outage

    reset_db_outage()
    yield
    reset_db_outage()


@pytest.fixture(autouse=True)
def _reset_single_verdict_cache():
    """Keep recording-scoped single-verdict cache state isolated per test."""
    from services.enrichment import single_detection_service as sds

    sds.reset_negative_single_verdict_cache()
    yield
    sds.reset_negative_single_verdict_cache()


@pytest.fixture(autouse=True)
def _reset_rating_v2_preview_snapshot():
    """Keep the latest preview snapshot isolated between tests."""
    from services.popularity.rating_v2.report_service import clear_preview_snapshot
    from services.enrichment.genre_playlist_resync_service import (
        clear_preview_snapshot as clear_genre_preview_snapshot,
    )

    clear_preview_snapshot()
    clear_genre_preview_snapshot()
    yield
    clear_preview_snapshot()
    clear_genre_preview_snapshot()


@pytest.fixture(autouse=True)
def _reset_musicbrainz_http_failure_window():
    """Reset the rolling 5xx failure window between tests."""
    from api_clients import musicbrainz_http as mbhttp

    mbhttp._HTTP_FAILURE_EVENTS.clear()
    yield
    mbhttp._HTTP_FAILURE_EVENTS.clear()


@pytest.fixture(autouse=True)
def _reset_shared_provider_cache_store():
    """Keep the cross-process provider cache store isolated between tests."""
    try:
        from api_clients import musicbrainz_cache_store as store

        store.clear_all()
    except Exception:
        store = None
    yield
    if store is not None:
        try:
            store.clear_all()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _reset_download_library_index_cache():
    """Keep the downloads-side caches (library index, discovered metadata) isolated."""
    reset_fns = []
    try:
        from services.downloads import download_folder_service as dfs

        reset_fns.append(dfs.invalidate_library_index)
    except Exception:
        pass
    try:
        from services.downloads import download_scan_service as dss

        reset_fns.append(dss.clear_discovered_metadata_cache)
    except Exception:
        pass
    for reset in reset_fns:
        try:
            reset()
        except Exception:
            pass
    yield
    for reset in reset_fns:
        try:
            reset()
        except Exception:
            pass


def register_sqlite_regexp_replace(engine) -> None:
    """Register a ``REGEXP_REPLACE`` function on a SQLite engine.

    Postgres-only SQL in the upcoming-releases dedupe
    (``LOWER(REGEXP_REPLACE(...))``) has no SQLite equivalent.  Registering the
    function on the test engine lets the unit suite exercise the same SQL the
    production Postgres path runs.
    """
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _add_regexp_replace(dbapi_connection, connection_record):
        def _regexp_replace(value, pattern, repl, flags=""):
            if value is None:
                return None
            try:
                return re.sub(pattern, repl, str(value), flags=re.IGNORECASE if "i" in flags else 0)
            except Exception:
                return str(value)

        try:
            dbapi_connection.create_function("regexp_replace", -1, _regexp_replace)
        except Exception:
            pass

# ---------------------------------------------------------------------------
# App fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def _ensure_test_schema():
    """Create the minimal schema on the shared in-memory SQLite engine.

    ``import app`` runs ``initialize_app_services`` whose
    ``reset_stale_scan_states`` ORM query fails against the empty test DB;
    the resulting ``db_session`` transient-error path disposes the engine,
    wiping an in-memory database.  The ``app`` fixture re-creates the schema
    after the import, and the function-scoped ``_recreate_test_schema``
    autouse below re-creates it before EVERY test so any mid-suite dispose
    never leaves a later test without a ``tracks`` table.
    """
    yield


@pytest.fixture(autouse=True)
def _recreate_test_schema():
    """Idempotently ensure the ``tracks`` table exists before each test.

    The ``db_session`` context manager disposes the engine on any transient
    DB error (see ``db.engine``), which erases an in-memory database.  Rather
    than fight the ordering of session-scoped fixtures, this cheap
    ``checkfirst`` create runs before every single test.
    """
    from db.engine import get_engine
    from db.models import Track
    from db.schema import TABLES_TO_ENSURE
    from sqlalchemy import text as _text

    engine = get_engine()
    Track.__table__.create(engine, checkfirst=True)
    # The import's cover-art embed reads ``album_art`` (its shortcut reads
    # ``missing_releases``). A miss used to be fatal TWICE over: db_session
    # DISPOSES the shared in-memory engine on OperationalError, wiping every
    # table — so the NEXT test's teardown died with "no such table: tracks".
    # Recreated here for the same reason ``tracks`` itself is.
    #
    # ``scan_history`` is in TABLES_TO_ENSURE but its Postgres DDL uses
    # ``BIGSERIAL PRIMARY KEY``, which SQLite parses as an ordinary column type
    # and therefore never autoincrements. ``record_scan`` updates a row BY ID,
    # so a NULL id would make the started→completed UPDATE match nothing. The
    # SQLite override keeps ids meaningful for the tests that exercise it.
    _sqlite_ddl_overrides = {
        "scan_history": """
            CREATE TABLE IF NOT EXISTS scan_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, scan_type TEXT, artist TEXT,
                album TEXT, status TEXT, message TEXT,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP, duration_seconds DOUBLE PRECISION,
                changed_albums INTEGER, tracks_added INTEGER, session_id TEXT
            )
        """,
        # The production DDL uses PostgreSQL's ``'{}'::jsonb`` cast and
        # ``TIMESTAMP WITH TIME ZONE``; SQLite needs plain TEXT/TIMESTAMP.
        "scan_states": """
            CREATE TABLE IF NOT EXISTS scan_states (
                scan_type TEXT PRIMARY KEY,
                is_running BOOLEAN DEFAULT 0,
                status TEXT DEFAULT 'idle',
                stop_requested BOOLEAN DEFAULT 0,
                current_artist TEXT,
                last_scanned_artist TEXT,
                session_id TEXT,
                extra_data TEXT DEFAULT '{}',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """,
        "scan_leases": """
            CREATE TABLE IF NOT EXISTS scan_leases (
                lock_key TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                owner TEXT,
                acquired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                heartbeat_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP
            )
        """,
        "scan_sessions": """
            CREATE TABLE IF NOT EXISTS scan_sessions (
                session_id TEXT PRIMARY KEY,
                lock_key TEXT NOT NULL,
                scan_type TEXT NOT NULL,
                status TEXT DEFAULT 'starting',
                stop_requested BOOLEAN DEFAULT 0,
                owner TEXT,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                heartbeat_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                lease_expires_at TIMESTAMP,
                completed_at TIMESTAMP,
                current_artist TEXT,
                progress TEXT DEFAULT '{}',
                checkpoint TEXT DEFAULT '{}',
                extra_data TEXT DEFAULT '{}'
            )
        """,
    }
    with engine.begin() as conn:
        for _name in (
                      "cover_retry_queue",
                      "musicbrainz_retry_queue",
                      "album_art", "missing_releases", "artist_aliases",
                      "navidrome_album_state",
                      # The playlist index (migration 025). In this list rather
                      # than the ORM because the tables are declared in
                      # TABLES_TO_ENSURE only. Their absence is SILENT: the
                      # repository returns [] / {} / 0 whenever the tables are
                      # missing (so one stray query cannot dispose the shared
                      # in-memory engine), which means a test for the artist
                      # page's playlist section would assert an empty result and
                      # PASS while proving nothing.
                      "playlists", "playlist_entries", "playlist_song_rejections",
                      # The dashboard scan-history panel. ``record_scan`` is
                      # exercised by tests/test_scan_history_completion.py.
                      "scan_history",
                      # The skip-gate projection (migration 057). ``record_scan``
                      # writes it and ``was_album_scanned`` reads it; without the
                      # table the helper correctly falls back to scan_history, so
                      # a test for the fast path would silently prove nothing.
                      "album_scan_state",
                      # Navidrome import gate reads the live scan row. Its absence
                      # raised OperationalError, which disposed the shared engine
                      # and wiped every later table mid-test.
                      "scan_states",
                      "scan_leases",
                      "scan_sessions",
                      # Rating V2 crash-resume checkpoint (migration 046).
                      "rating_v2_progress"):
            _ddl = _sqlite_ddl_overrides.get(_name) or TABLES_TO_ENSURE.get(_name)
            if _ddl:
                conn.execute(_text(_ddl))
    # Durable cover-retry rows + the in-process rescan hold must not leak
    # between tests (an outage test intentionally leaves pending rows behind).
    try:
        from services.enrichment.cover_retry_queue import release_rescan_hold

        release_rescan_hold()
    except Exception:
        pass
    try:
        with engine.begin() as conn:
            conn.execute(_text("DELETE FROM cover_retry_queue"))
            conn.execute(_text("DELETE FROM musicbrainz_retry_queue"))
            for _scan_table in (
                "scan_leases",
                "scan_sessions",
                "scan_states",
                "scan_history",
            ):
                try:
                    conn.execute(_text(f"DELETE FROM {_scan_table}"))
                except Exception:
                    pass
    except Exception:
        pass
    yield
    try:
        from services.enrichment.cover_retry_queue import release_rescan_hold

        release_rescan_hold()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _no_real_navidrome_rescan(monkeypatch):
    """Route tests must never fire a real Navidrome rescan (or its HTTP).

    Album/track/tag saves request a coalesced background rescan
    (``services.scanning.navidrome_rescan_service.request_rescan``) since
    the "import puts the old data back" fix.  Left unpatched, EVERY route
    test that saves metadata would spawn a daemon thread opening a real
    connection to the fake ``POPULARLR_NAV_URL``.

    The stub just reports "accepted".  Tests that exercise the rescan
    logic itself hold a module-level reference captured at import time
    (before this patch applies) or re-patch with their own recorder.
    """
    from services.scanning import navidrome_rescan_service as _rescan_svc

    monkeypatch.setattr(_rescan_svc, "request_rescan", lambda *args, **kwargs: True)


@pytest.fixture(autouse=True)
def _no_real_navidrome_playlist_index(monkeypatch):
    """The popularity-report routes must not sync playlists from a real server.

    ⚠️ EVERY ONE OF THEM HANGS FOR ~2 MINUTES WITHOUT THIS. The artist, album and
    collection report routes all call ``ensure_playlist_index()`` so the
    ``playlists_included_in`` column is not blank. That reaches
    ``finalise_stage.refresh_playlist_index``, which opens a real Navidrome
    connection to the fake ``POPULARLR_NAV_URL`` — two attempts per host, each
    waiting out a DNS failure. A suite of twenty report tests spent over two
    minutes in ``getaddrinfo``, and every one of them then failed with an empty
    CSV, which reads as "the report is broken" rather than "the test tried to
    reach a server that is not there".

    ⚠️ PATCHED AT THE SOURCE, NOT IN THE ROUTES. The routes import
    ``ensure_playlist_index`` by name at module scope, so patching the service
    would not affect an already-bound reference. ``refresh_playlist_index`` is
    the single call they all funnel into, and it is imported lazily inside
    ``ensure_playlist_index`` — so patching it covers all three routes.

    Reports that assert on the column re-patch this with their own fake.
    """
    from services.popularity.stages import finalise_stage as _finalise

    monkeypatch.setattr(
        _finalise, "refresh_playlist_index", lambda *args, **kwargs: {}
    )


@pytest.fixture(autouse=True)
def _tag_writes_inline_by_default(request, monkeypatch):
    """Unit tests exercise the INLINE file-tag path unless they opt in.

    ``tagging.defer_file_writes`` defaults ON in production, which queues the
    per-file writes onto a daemon thread. A test that asserts what reached the
    files would then race that thread (and usually assert against nothing).

    ⚠️ A test that requests the ``deferred_tag_writes`` fixture opts OUT: it
    wants the queue, so this fixture must not overwrite its patch. (pytest
    applies autouse fixtures before the test's own, so re-patching here would
    silently win — hence the explicit request check.)
    """
    from services.metadata import tag_write_queue as _queue

    _queue.reset_tag_write_state()

    if "deferred_tag_writes" not in request.fixturenames:
        from services.metadata import album_tag_sync_service as _svc

        monkeypatch.setattr(_svc, "_defer_file_writes", lambda: False)

    yield

    _queue.wait_for_tag_writes(timeout=5.0)
    _queue.reset_tag_write_state()


@pytest.fixture
def deferred_tag_writes():
    """Marker fixture: this test wants the BACKGROUND tag-write path.

    The consumer patches ``album_tag_sync_service._defer_file_writes`` itself;
    requesting this name is what tells the autouse inline fixture to stand down.
    """
    return True


@pytest.fixture(autouse=True)
def _reset_host_timeout_cooldowns():
    """No host may still be "cooling down" from the previous test.

    ``api_clients.http_utils`` opens a per-host window after two consecutive
    requests time out on every attempt (so a dead peer costs the scan ~0s
    instead of attempts x read-timeout). That window is deliberately GLOBAL — it
    is the whole point — which means one test's simulated outage would otherwise
    make the next test's *successful* call to the same host raise
    ``httpx.ReadTimeout`` and fail for no reason it can see.
    """
    from api_clients import http_utils

    # getattr-guarded: if the cooldown were ever removed, its own tests must
    # fail on their assertions rather than every test erroring in this fixture.
    windows = getattr(http_utils, "_HOST_TIMEOUT_COOLDOWN", None)
    strikes = getattr(http_utils, "_HOST_TIMEOUT_STRIKES", None)
    errors = getattr(http_utils, "_HOST_COOLDOWN_ERROR", None)
    for _state in (windows, strikes, errors):
        if _state is not None:
            _state.clear()
    yield
    for _state in (windows, strikes, errors):
        if _state is not None:
            _state.clear()


@pytest.fixture(scope="session")
def app():
    """Create and configure the Quart application for testing.

    Schema is (re)created AFTER importing ``app`` because the import itself
    disposes the engine (``initialize_app_services`` → ``reset_stale_scan_states``
    queries the missing ``scan_states`` table → transient-error dispose wipes
    the in-memory DB).  The create is idempotent (``checkfirst``), so always
    running it here survives any earlier dispose.
    """
    from app import app as _app
    from db.engine import get_engine
    from db.models import Track

    engine = get_engine()
    Track.__table__.create(engine, checkfirst=True)
    engine._popularr_test_schema_ready = True

    _app.config["TESTING"] = True
    return _app


@pytest.fixture
async def client(app):
    """Create an authenticated HTTP test client (session has a username)."""
    client = app.test_client()
    async with client.session_transaction() as sess:
        sess["username"] = "testuser"
    return client


@pytest.fixture
async def unauthed_client(app):
    """Create an HTTP test client with NO authenticated session."""
    return app.test_client()


# ---------------------------------------------------------------------------
# Database fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db_session():
    """Provide an isolated database session per test.

    The in-memory SQLite engine is shared across connections (StaticPool, see
    ``db.engine``).  Schema is (re)created idempotently on every request — the
    ``db_session`` context manager disposes the engine on transient errors,
    which wipes an in-memory DB, so relying on a one-time flag would leave
    later tests without a ``tracks`` table.
    """
    from db.engine import get_engine
    from db.models import Track

    engine = get_engine()
    Track.__table__.create(engine, checkfirst=True)

    from db.engine import db_session as _db_session
    with _db_session() as session:
        yield session


@pytest.fixture
def sample_track(db_session):
    """Insert and return a sample track record."""
    from sqlalchemy import text as _text
    db_session.execute(
        _text("""
            INSERT INTO tracks (id, artist, album, title, file_path)
            VALUES (:id, :artist, :album, :title, :file_path)
            ON CONFLICT DO NOTHING
        """),
        {
            "id": "test-track-001",
            "artist": "Test Artist",
            "album": "Test Album",
            "title": "Test Track",
            "file_path": "/music/test.mp3",
        },
    )
    db_session.commit()
    return {"id": "test-track-001", "artist": "Test Artist", "album": "Test Album", "title": "Test Track"}
