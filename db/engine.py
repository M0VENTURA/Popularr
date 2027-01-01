"""SQLAlchemy engine, session factory, and helper utilities.

Provides both synchronous (Session) and asynchronous (AsyncSession) session 
management for the Popularr database, powered by PostgreSQL & SQLAlchemy 2.0.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from typing import Any, AsyncGenerator, Generator

import structlog
from pydantic import computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import MetaData, create_engine, text as _text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool
from tenacity import (
    AsyncRetrying,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration (Powered by pydantic-settings)
# ---------------------------------------------------------------------------

_PG_FROM_FILE_LOADED = False


def _load_pg_from_config_file(settings: "DatabaseSettings") -> None:
    """Fall back to config.yaml's ``database:`` section when PG_* env vars are absent.

    The first-run setup wizard writes the user's PostgreSQL credentials to
    ``config.yaml`` under ``database: {host, port, user, password, name}``
    (and sets ``os.environ["PG_*"]`` for the current process only).  On the
    next boot those env vars are gone, so without this fallback the app
    would reconnect to the default ``localhost/popularr`` instead of the DB
    the wizard configured.  This runs once, lazily, before the first engine
    connection is built; explicit ``PG_*`` env vars or a ``DATABASE_URL``
    always take precedence (we only fill fields that are still at their
    defaults / empty).
    """
    global _PG_FROM_FILE_LOADED
    if _PG_FROM_FILE_LOADED:
        return
    _PG_FROM_FILE_LOADED = True

    # Respect explicit env configuration — never override a set PG_* value.
    has_env = bool(
        os.environ.get("PG_HOST")
        or os.environ.get("PG_PORT")
        or os.environ.get("PG_USER")
        or os.environ.get("PG_PASSWORD")
        or os.environ.get("PG_DATABASE")
        or os.environ.get("DATABASE_URL")
    )
    if has_env:
        return

    try:
        config_path = os.environ.get("CONFIG_PATH", "/config/config.yaml")
        if not os.path.isfile(config_path):
            return
        import yaml
        with open(config_path, "r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
        db_cfg = cfg.get("database") or {}
        if not isinstance(db_cfg, dict):
            return

        if not settings.database_url and db_cfg.get("host"):
            settings.database_url = ""  # built from fields below
        if db_cfg.get("host"):
            settings.pg_host = str(db_cfg["host"]).strip()
        try:
            settings.pg_port = int(db_cfg.get("port") or settings.pg_port)
        except (TypeError, ValueError):
            pass
        if db_cfg.get("user"):
            settings.pg_user = str(db_cfg["user"]).strip()
        if db_cfg.get("password"):
            settings.pg_password = str(db_cfg["password"])
        if db_cfg.get("name"):
            settings.pg_database = str(db_cfg["name"]).strip()
    except Exception:
        # Never fail boot on a config-file read problem — fall back to defaults.
        pass


class DatabaseSettings(BaseSettings):
    """Database configuration parsed from environment variables or .env."""

    # The setup wizard (routes/ui_routes.py) persists the user's DB
    # credentials to config.yaml under ``database: {host, port, user,
    # password, name}`` in ADDITION to setting ``os.environ["PG_*"]``.  The
    # env vars are in-process only, so on the next boot the wizard's saved
    # credentials would be lost unless the DB settings fall back to the
    # config file.  ``_PG_*_FROM_FILE`` is populated lazily by
    # ``_load_pg_from_config_file`` before the first connection is built —
    # only used when the corresponding ``PG_*`` env var / .env value is
    # absent, so explicit env configuration always wins.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = ""
    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_user: str = "popularr"
    pg_password: str = ""
    pg_database: str = "popularr"

    db_pool_size: int = 10
    db_pool_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle_seconds: int = 50
    sqlalchemy_echo: bool = False
    auto_migrate: bool = True

    @computed_field
    @property
    def sync_url(self) -> str:
        if self.database_url:
            return self.database_url
        _load_pg_from_config_file(self)
        from urllib.parse import quote_plus
        pwd = quote_plus(self.pg_password) if self.pg_password else ""
        auth = f"{self.pg_user}:{pwd}" if pwd else self.pg_user
        return f"postgresql+psycopg2://{auth}@{self.pg_host}:{self.pg_port}/{self.pg_database}"

    @computed_field
    def async_url(self) -> str:
        url = self.sync_url
        if url.startswith("postgresql+psycopg2://"):
            return url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url


db_settings = DatabaseSettings()


# ---------------------------------------------------------------------------
# Base model
# ---------------------------------------------------------------------------

class Base(DeclarativeBase):
    """Declarative base for all Popularr ORM models."""
    pass


# ---------------------------------------------------------------------------
# Engine factories
# ---------------------------------------------------------------------------

_ENGINE: Engine | None = None
_SESSION_FACTORY: sessionmaker[Session] | None = None
_ASYNC_ENGINE: AsyncEngine | None = None
_ASYNC_SESSION_FACTORY: async_sessionmaker[AsyncSession] | None = None

# Postgres advisory-lock key that serialises concurrent ``alembic upgrade``
# calls across hypercorn workers at boot.
_MIGRATION_ADVISORY_LOCK_KEY = 0x504F50524C52  # "POPRLR" as an int


def _build_connect_args(url: str) -> dict[str, Any]:
    """Return DBAPI connect_args for the given URL.

    Only PostgreSQL gets a bounded ``connect_timeout`` — a recovering/
    offline Postgres would otherwise block forever on a half-open TCP
    connection (the reported scan stall where the worker printed "Artist
    scan started: X" then never advanced after a backend crash-restart).
    SQLite (test/dev in-memory DB) does not accept ``connect_timeout``, so
    it is omitted for non-postgres URLs.

    ⚠️⚠️ ``options`` ALSO SETS SERVER-SIDE LOCK AND STATEMENT TIMEOUTS.

    ``connect_timeout`` bounds only the TCP handshake. Once connected, a plain
    ``UPDATE`` that hits a row another transaction still holds waits for that
    transaction — with NO limit, for as long as it lives. That is the reported
    three-hour scan stall: album 7 of 5417 logged "Still checking … Dark
    Christmas" 802 times over 3h22m and never advanced, while nothing in the log
    reported an error, because a blocked statement is not an error — it is a
    wait that never ends.

    The cover-detection batch writer is exactly the shape that gets caught: it
    opens ONE transaction and runs a SELECT + several UPDATEs per track, so its
    row locks are held far longer than a single statement needs, and any other
    writer touching those rows queues behind it.

    * ``lock_timeout`` (15s) makes a blocked LOCK fail loudly with a
      ``LockNotAvailable`` error instead of hanging. The caller's existing retry
      path then gets a chance to re-run it.
    * ``statement_timeout`` (120s) is the backstop for a query that is simply
      slow — a runaway join or a seq scan on a table that grew. It is well above
      any legitimate single statement here (the slowest observed are sub-second)
      so it cannot cut a healthy query short.

    ⚠️ KEEP THESE ABOVE the values the app expects to tolerate. A timeout that
    fires during normal work would turn a slow scan into a failing one, which is
    a worse outcome than the wait it prevents.
    """
    if str(url).startswith("postgresql"):
        return {
            "connect_timeout": 10,
            "options": "-c lock_timeout=15000 -c statement_timeout=120000",
        }
    return {}


def get_engine() -> Engine:
    """Return the singleton SQLAlchemy engine."""
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE

    sync_url = db_settings.sync_url

    # ⚠️⚠️ SQLITE IN-MEMORY NEEDS StaticPool, NOT QueuePool.
    #
    # `sqlite:///:memory:` gives EVERY CONNECTION ITS OWN, SEPARATE, EMPTY
    # DATABASE. A QueuePool therefore hands out a fresh empty database whenever
    # it opens a second connection, and `dispose()` (which `db_session()` calls
    # on a transient error, and which the test suite does on teardown) discards
    # the one connection holding the schema.
    #
    # Consequence before this change: the unit suite's shared test database was
    # only "shared" while a single pooled connection happened to survive. Any
    # second connection saw `no such table: tracks`, and later tests failed with
    # no relation to what they asserted — a purely ORDER-DEPENDENT failure. The
    # suite's own conftest docstring already CLAIMED StaticPool while the engine
    # actually built a QueuePool.
    #
    # StaticPool keeps exactly one connection and reuses it for every checkout,
    # which is what "one shared in-memory database" requires. It is scoped to
    # sqlite (a file-backed sqlite URL is unaffected either way, but StaticPool
    # would serialise it needlessly), so PostgreSQL keeps the QueuePool it
    # needs.
    is_memory_sqlite = str(sync_url).startswith("sqlite") and ":memory:" in str(sync_url)

    kwargs: dict[str, Any] = {
        "echo": db_settings.sqlalchemy_echo,
        "pool_pre_ping": True,
        "connect_args": _build_connect_args(sync_url),
    }
    if is_memory_sqlite:
        kwargs["poolclass"] = StaticPool
        kwargs["connect_args"] = {**kwargs["connect_args"], "check_same_thread": False}
    else:
        kwargs.update({
            "poolclass": QueuePool,
            "pool_size": db_settings.db_pool_size,
            "max_overflow": db_settings.db_pool_overflow,
            "pool_timeout": db_settings.db_pool_timeout,
            "pool_recycle": db_settings.db_pool_recycle_seconds,
        })

    _ENGINE = create_engine(sync_url, **kwargs)
    logger.info("SQLAlchemy engine created (postgresql)")
    return _ENGINE


def get_session_factory() -> sessionmaker[Session]:
    global _SESSION_FACTORY
    if _SESSION_FACTORY is None:
        _SESSION_FACTORY = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _SESSION_FACTORY


def get_async_engine() -> AsyncEngine:
    global _ASYNC_ENGINE
    if _ASYNC_ENGINE is not None:
        return _ASYNC_ENGINE

    kwargs: dict[str, Any] = {
        "echo": db_settings.sqlalchemy_echo,
        "pool_size": db_settings.db_pool_size,
        "max_overflow": db_settings.db_pool_overflow,
        "pool_timeout": db_settings.db_pool_timeout,
        "pool_pre_ping": True,
        "pool_recycle": db_settings.db_pool_recycle_seconds,
        "connect_args": _build_connect_args(db_settings.async_url),
    }

    _ASYNC_ENGINE = create_async_engine(db_settings.async_url, **kwargs)
    logger.info("Async SQLAlchemy engine created (postgresql/asyncpg)")
    return _ASYNC_ENGINE


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    global _ASYNC_SESSION_FACTORY
    if _ASYNC_SESSION_FACTORY is None:
        _ASYNC_SESSION_FACTORY = async_sessionmaker(bind=get_async_engine(), expire_on_commit=False)
    return _ASYNC_SESSION_FACTORY


def dispose_engine() -> dict[str, Any]:
    """Close every pooled connection WITHOUT discarding the engine.

    This exists for a clean PostgreSQL shutdown, and the distinction from
    ``_ENGINE = None`` matters.

    ``docker stop`` sends SIGTERM to the postmaster, and PostgreSQL treats
    SIGTERM as a **smart shutdown**: it stops accepting new work and then WAITS
    FOR EVERY CLIENT TO DISCONNECT. An idle pooled connection is still a client,
    so an app holding one keeps the database waiting until Docker's stop timeout
    expires and the container is SIGKILLed — which is exactly the unclean stop
    that leaves the next start doing crash recovery.

    Disposing the pool closes those connections, so the postmaster finds nothing
    left to wait for and completes its shutdown immediately.

    The engine OBJECT is deliberately kept: SQLAlchemy opens a fresh connection
    on the next checkout, so the app recovers by itself when the database comes
    back and no restart is required. Re-creating the engine instead would drop
    the memoised session factory and any session bound to the old engine.

    Returns a small report, because "did the connections actually close" is the
    one thing an operator needs to know before stopping the database.
    """
    report: dict[str, Any] = {"disposed": False, "errors": []}

    for name, engine in (("sync", _ENGINE), ("async", _ASYNC_ENGINE)):
        if engine is None:
            continue
        try:
            engine.dispose()
            report["disposed"] = True
        except Exception as exc:
            report["errors"].append(f"{name}: {exc}")

    return report


# ---------------------------------------------------------------------------
# Session Context Managers
# ---------------------------------------------------------------------------

def _is_transient_db_error(exc: BaseException) -> bool:
    """Return True for connection-level DB errors worth retrying.

    Includes PostgreSQL crash-recovery phrases ("database system was
    interrupted", "in recovery mode", "terminating connection") so a pooled
    connection killed by a backend crash is treated as transient: the engine
    is disposed and the next acquisition retries against a fresh pool.
    """
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True

    try:
        from db.utils import is_transient_pg_startup_error
        if is_transient_pg_startup_error(exc):
            return True
    except Exception:
        pass

    orig = getattr(exc, "orig", None)
    if orig is not None:
        cls_name = type(orig).__name__.lower()
        return any(k in cls_name for k in ("operationalerror", "interfaceerror", "connectionerror"))
    return False


class DatabaseUnavailable(RuntimeError):
    """Raised while the process-wide DB outage breaker is open.

    Deliberately NOT an ``OperationalError``: callers must be able to tell
    "the database is recovering, do not hammer it" apart from a query error.
    """

    def __init__(self, retry_after: float):
        self.retry_after = max(0.0, float(retry_after))
        super().__init__(
            "database unavailable (recovering from a restart); "
            f"retry in {self.retry_after:.0f}s"
        )


# ---------------------------------------------------------------------------
# Crash-recovery circuit breaker
# ---------------------------------------------------------------------------
# ⚠️ WHY THIS EXISTS. When PostgreSQL PANICs/restarts, every scan artist
# continued to open connections, retry 6 times, fail, and move on. With 1,000+
# artists that is a constant connection storm while the server is replaying
# WAL — it lengthens recovery and floods every log. The first connection-level
# failure opens a short breaker; all other callers fail fast without touching
# the server, and a single probe per few seconds checks for recovery.
_DB_OUTAGE_LOCK = threading.Lock()
_DB_OUTAGE_UNTIL = 0.0
_DB_OUTAGE_BACKOFF = 0.0
_DB_OUTAGE_PROBE_AT = 0.0
_DB_OUTAGE_PROBE_IN_FLIGHT = False
#: How long the NEXT probe must wait, growing while the outage persists.
#:
#: ⚠️ REPORTED: "Popularr reconnects every ~5 s, which caused most of the error
#: lines during recovery." The outage window already backed off 10 → 60 s, but
#: the probe COOLDOWN was the fixed ``_DB_OUTAGE_PROBE_INTERVAL_SECONDS``, so the
#: breaker retried at a flat 5 s cadence no matter how long recovery took.
#: Doubling it (5 → 10 → 20 → 40 → 60) keeps the log readable while still
#: reconnecting promptly: the first probe after a crash remains 5 s, and a
#: 30-second recovery costs about four attempts instead of six.
_DB_OUTAGE_PROBE_BACKOFF = 0.0
#: Nested ``db_session`` calls on the probe's own thread must be allowed to
#: use the connection the outer probe is holding. Depth is per-thread.
_DB_PROBE_LOCAL = threading.local()
_DB_OUTAGE_INITIAL_SECONDS = 10.0
_DB_OUTAGE_MAX_SECONDS = 60.0
_DB_OUTAGE_PROBE_INTERVAL_SECONDS = 5.0
#: Cap on the growing probe cooldown (see ``_DB_OUTAGE_PROBE_BACKOFF``).
_DB_OUTAGE_PROBE_MAX_SECONDS = 60.0


def db_outage_retry_after() -> float:
    """Seconds until the breaker will let another caller try a connection.

    ⚠️ THIS MUST COVER THE PROBE GATE, NOT JUST THE OUTAGE DEADLINE — the two
    must never disagree, because every caller's "pause" is built on this value:

        is_db_outage_active()  ==  db_outage_retry_after() > 0
        wait_for_db_available() sleeps while it is > 0

    ``_claim_db_probe`` refuses a caller for THREE reasons, and only the first
    was reflected here:

      1. the outage window has not elapsed (``now < _DB_OUTAGE_UNTIL``);
      2. another caller is currently probing (``_DB_OUTAGE_PROBE_IN_FLIGHT``);
      3. the probe cooldown between attempts (``now < _DB_OUTAGE_PROBE_AT``).

    Once the outage deadline passed, this returned 0 while 2/3 still refused, so
    ``is_db_outage_active()`` read False and ``wait_for_db_available()`` returned
    True INSTANTLY. The full-scan retry loop therefore re-entered
    ``scan_artist_to_db`` immediately and got ``DatabaseUnavailable(... retry in
    0s)`` again — the reported log storm of hundreds of identical failures per
    second for one artist (``processed=0``) for as long as PostgreSQL was
    recovering. Every probe-cooldown window spun instead of waiting.

    ``_DB_OUTAGE_PROBE_BACKOFF`` (growing 5 → 60 s) is used for an in-flight
    probe because it owns an attempt of unknown duration; reporting a flat
    positive wait keeps those callers quiet until the next window opens.

    ⚠️ It is the GROWING value, not the fixed ``_DB_OUTAGE_PROBE_INTERVAL_SECONDS``.
    Reporting the constant while ``_claim_db_probe`` gated on the grown one made
    every waiter wake far earlier than the gate would admit, so it re-entered and
    was refused again — the same spin the clamp below exists to prevent.
    """
    now = time.monotonic()
    with _DB_OUTAGE_LOCK:
        if _DB_OUTAGE_UNTIL <= 0.0:
            return 0.0
        if _DB_OUTAGE_PROBE_IN_FLIGHT:
            return max(
                0.0,
                _DB_OUTAGE_UNTIL - now,
                _DB_OUTAGE_PROBE_BACKOFF or _DB_OUTAGE_PROBE_INTERVAL_SECONDS,
            )
        # Covers both the remaining outage window and the probe cooldown: a
        # caller may only connect when BOTH have elapsed.
        return max(0.0, _DB_OUTAGE_UNTIL - now, _DB_OUTAGE_PROBE_AT - now)


def is_db_outage_active() -> bool:
    return db_outage_retry_after() > 0.0


def _is_connection_level_db_error(exc: BaseException) -> bool:
    """True only for connection/startup failures, never a lock or query error.

    ⚠️ Do NOT use ``is_transient_pg_startup_error`` here: it treats EVERY
    SQLAlchemy ``OperationalError`` as transient, including SQLite's
    ``no such table``. That opened the breaker during unit tests (and would
    open it for any unrelated query error), pausing the scan for no reason.
    """
    msg = str(exc or "").lower()
    return any(
        phrase in msg
        for phrase in (
            "the database system is in recovery mode",
            "the database system is starting up",
            "the database system is not yet accepting connections",
            "the database system was interrupted",
            "is shutting down",
            "cannot connect now",
            "terminating connection",
            "could not connect to server",
            "connection refused",
            "server closed the connection unexpectedly",
            "connection timed out",
            "unexpected eof on client connection",
        )
    )


def _note_db_outage(exc: BaseException) -> None:
    """Open or extend the breaker after a real connection failure."""
    if not _is_connection_level_db_error(exc):
        return

    global _DB_OUTAGE_UNTIL, _DB_OUTAGE_BACKOFF, _DB_OUTAGE_PROBE_AT
    global _DB_OUTAGE_PROBE_BACKOFF

    with _DB_OUTAGE_LOCK:
        now = time.monotonic()
        was_open = _DB_OUTAGE_UNTIL > 0.0
        if was_open and now < _DB_OUTAGE_UNTIL:
            # A fail-fast caller (or an early probe) is not new evidence.
            return
        _DB_OUTAGE_BACKOFF = min(
            max(_DB_OUTAGE_BACKOFF * 2.0, _DB_OUTAGE_INITIAL_SECONDS),
            _DB_OUTAGE_MAX_SECONDS,
        )
        # ⚠️ THE PROBE COOLDOWN GROWS TOO. It used to be pinned to the 5 s
        # constant, so the reconnect cadence stayed flat however long the outage
        # lasted — the reported "reconnects every ~5 s" log noise.
        _DB_OUTAGE_PROBE_BACKOFF = min(
            max(_DB_OUTAGE_PROBE_BACKOFF * 2.0, _DB_OUTAGE_PROBE_INTERVAL_SECONDS),
            _DB_OUTAGE_PROBE_MAX_SECONDS,
        )
        _DB_OUTAGE_UNTIL = now + _DB_OUTAGE_BACKOFF
        _DB_OUTAGE_PROBE_AT = now + min(
            _DB_OUTAGE_PROBE_BACKOFF, _DB_OUTAGE_BACKOFF
        )
        seconds = _DB_OUTAGE_BACKOFF

    if was_open:
        logger.debug(
            "Database still unavailable — breaker extended",
            retry_after_seconds=round(seconds, 1),
        )
    else:
        logger.warning(
            "Database unavailable — pausing database access",
            retry_after_seconds=round(seconds, 1),
            error=str(exc)[:300],
        )


def reset_db_outage() -> None:
    """Close the breaker (a connection succeeded). Also used by tests."""
    global _DB_OUTAGE_UNTIL, _DB_OUTAGE_BACKOFF, _DB_OUTAGE_PROBE_AT
    global _DB_OUTAGE_PROBE_BACKOFF
    global _DB_OUTAGE_PROBE_IN_FLIGHT

    with _DB_OUTAGE_LOCK:
        was_open = _DB_OUTAGE_UNTIL > 0.0
        _DB_OUTAGE_UNTIL = 0.0
        _DB_OUTAGE_BACKOFF = 0.0
        _DB_OUTAGE_PROBE_AT = 0.0
        _DB_OUTAGE_PROBE_BACKOFF = 0.0
        _DB_OUTAGE_PROBE_IN_FLIGHT = False
        try:
            _DB_PROBE_LOCAL.depth = 0
        except Exception:
            pass
    if was_open:
        logger.info("Database available again — resuming database access")


def _claim_db_probe() -> bool:
    """May this caller attempt a connection?

    Closed breaker → yes. Open breaker → only one probe per interval; every
    other caller raises ``DatabaseUnavailable`` without opening a socket.
    """
    global _DB_OUTAGE_PROBE_IN_FLIGHT, _DB_OUTAGE_PROBE_AT
    with _DB_OUTAGE_LOCK:
        now = time.monotonic()
        if _DB_OUTAGE_UNTIL <= 0.0:
            return True
        # The probe's own nested sessions reuse its connection.
        if getattr(_DB_PROBE_LOCAL, "depth", 0) > 0:
            _DB_PROBE_LOCAL.depth += 1
            return True
        if _DB_OUTAGE_PROBE_IN_FLIGHT:
            return False
        if now < _DB_OUTAGE_PROBE_AT:
            return False
        _DB_OUTAGE_PROBE_IN_FLIGHT = True
        _DB_PROBE_LOCAL.depth = 1
        # ⚠️ The GROWING cooldown, not the fixed constant: this is what spaces
        # retries out to 60 s during a long recovery.
        _DB_OUTAGE_PROBE_AT = now + (
            _DB_OUTAGE_PROBE_BACKOFF or _DB_OUTAGE_PROBE_INTERVAL_SECONDS
        )
        return True


def _release_db_probe() -> None:
    global _DB_OUTAGE_PROBE_IN_FLIGHT
    with _DB_OUTAGE_LOCK:
        depth = getattr(_DB_PROBE_LOCAL, "depth", 0)
        if depth <= 0:
            # Not the probe: do NOT clear another thread's in-flight flag.
            return
        depth -= 1
        _DB_PROBE_LOCAL.depth = depth
        if depth == 0:
            _DB_OUTAGE_PROBE_IN_FLIGHT = False


def wait_for_db_available(
    *,
    timeout_seconds: float | None = None,
    poll_seconds: float = 1.0,
) -> bool:
    """Block (without connecting) until the breaker closes.

    Returns False when ``timeout_seconds`` elapses first. The caller's next
    session acquisition becomes the probe.
    """
    deadline = (
        None
        if timeout_seconds is None
        else time.monotonic() + max(0.0, float(timeout_seconds))
    )
    while True:
        retry_after = db_outage_retry_after()
        if retry_after <= 0.0:
            return True
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(min(max(retry_after, 0.25), max(0.25, poll_seconds)))


# Number of acquisition attempts + backoff for transient DB errors.
# PostgreSQL crash-recovery can take 10-30s ("database system was
# interrupted ... in recovery mode"); the retry must ride through that
# window or every session acquisition fails and the scan worker dies with a
# "connection ... failed: FATAL: the database system is in recovery mode"
# error right after the server comes back up.
# Backoff: 0.5s, 1s, 2s, 4s, 8s, 10s (capped) - ~25s total across 6 attempts.
_DB_RETRY_ATTEMPTS = 6
_DB_RETRY_BASE_SECONDS = 0.5
_DB_RETRY_MAX_SECONDS = 10.0


def _is_deadlock_error(exc: BaseException) -> bool:
    """True for PostgreSQL ``deadlock_detected`` (40P01) or ``lock_not_available``
    (55P03 — ``canceling statement due to lock timeout``).

    ⚠️ BOTH ARE TRANSACTION-SCOPED CONTENTION, NOT A CONNECTION EVENT.
    ``db_session`` retries only SESSION ACQUISITION; a deadlock or lock timeout
    raised by a statement inside the block aborts the transaction and
    propagates. The caller must roll back and retry the WHOLE unit of work —
    which is what ``run_with_deadlock_retry`` does.

    ⚠️ LOCK TIMEOUTS WERE MISSING. Every connection runs with
    ``lock_timeout=15000``, so a writer that waits 15 s on a row another
    writer is holding fails with ``psycopg2.errors.LockNotAvailable`` (55P03)
    rather than waiting forever. Reported in the scan: the album-relative
    score persist and the file-tag sync stamp both failed that way while the
    background tag writer held the same album's rows. Recognising only 40P01
    let those retryable contentions drop the write on the floor.
    """
    seen: set[int] = set()
    current: Any = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # psycopg2 / psycopg: ``.pgcode`` on the DBAPI error.
        if str(getattr(current, "pgcode", "") or "") in ("40P01", "55P03"):
            return True
        text_value = str(current).lower()
        if "deadlock detected" in text_value:
            return True
        if "canceling statement due to lock timeout" in text_value:
            return True
        current = getattr(current, "orig", None)
    return False


def run_with_deadlock_retry(fn: Any, *, attempts: int = 4) -> Any:
    """Run ``fn`` — which must open its OWN ``db_session`` — retrying contention.

    ⭐⭐ WHY THIS EXISTS. Reported (PostgreSQL)::

        ERROR: deadlock detected
        Process 1413: INSERT INTO tracks (…) … ON CONFLICT (id) DO UPDATE …
        Process 1378: UPDATE tracks SET musicbrainz_album_mbid = …
                      WHERE … album_artist = 'Adema' AND album = 'Planets'

    Several writers legitimately target "every row of one album" by a
    predicate. Each acquires row locks in the order the planner scans, and two
    such writers can take the rows in different physical orders — a cycle
    Postgres resolves by killing one session. The application-level remedy is
    to RETRY the losing unit of work; a deadlock is expected under concurrency
    and the loser simply redoes it.

    The same applies to a LOCK TIMEOUT (55P03): with ``lock_timeout=15000`` a
    writer blocked behind another writer's row locks gives up after 15 s, and
    the write is simply lost unless the unit of work is retried.

    ``fn`` must be idempotent-ish: it runs its own transaction, so a retry
    re-executes from the top. All the writers this wraps (album-wide UPDATEs,
    a bulk upsert, a stamp) are.
    """
    last: BaseException | None = None
    for attempt in range(max(1, attempts)):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised below
            if not _is_deadlock_error(exc) or attempt >= attempts - 1:
                raise
            last = exc
            # Jittered exponential backoff so two retrying writers do not
            # collide again in the same instant.
            import random

            delay = min(0.15 * (2 ** attempt), 2.0) + random.uniform(0.0, 0.15)
            logger.warning(
                "Deadlock/lock timeout detected — retrying the unit of work",
                attempt=attempt + 1,
                max_attempts=attempts,
                retry_in_s=round(delay, 3),
            )
            time.sleep(delay)
    if last is not None:  # pragma: no cover - loop always returns or raises
        raise last
    return None


@contextmanager
def db_session(retries: int = _DB_RETRY_ATTEMPTS) -> Generator[Session, None, None]:
    """Sync context manager yielding a Session, auto-committing on success.

    While the outage breaker is open, callers that are not the current probe
    fail fast with ``DatabaseUnavailable`` — they never open a socket.
    """
    if not _claim_db_probe():
        raise DatabaseUnavailable(db_outage_retry_after())

    def _acquire_session() -> Session:
        return get_session_factory()()

    def _dispose_before_retry(retry_state: Any) -> None:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        if exc is not None:
            _note_db_outage(exc)
        if _ENGINE:
            _ENGINE.dispose()
        logger.warning(
            "Transient database error, retrying session acquisition",
            attempt=retry_state.attempt_number,
            exception=str(exc) if exc is not None else None,
        )

    session = None
    try:
        session = Retrying(
            stop=stop_after_attempt(max(1, retries)),
            wait=wait_exponential(multiplier=_DB_RETRY_BASE_SECONDS, exp_base=2, min=0.3, max=_DB_RETRY_MAX_SECONDS),
            retry=retry_if_exception(_is_transient_db_error),
            reraise=True,
            before_sleep=_dispose_before_retry,
        )(_acquire_session)

        yield session
        session.commit()
        reset_db_outage()
    except Exception as exc:
        if session is not None:
            try:
                session.rollback()
            except Exception:
                pass
        # ⚠️ A DEADLOCK IS NOT A CONNECTION OUTAGE.
        #
        # It is transaction-scoped: after the rollback above the connection is
        # perfectly healthy. Treating it like one — opening the outage breaker
        # and disposing the WHOLE pool — forced every worker to reconnect at
        # once, which is both needless and destabilising (a reconnect storm; the
        # driver's connection ping was where a native crash surfaced). Let the
        # caller retry the work (``run_with_deadlock_retry``) on the SAME pool.
        if _is_transient_db_error(exc) and not _is_deadlock_error(exc):
            _note_db_outage(exc)
            if _ENGINE:
                _ENGINE.dispose()
        raise
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        _release_db_probe()


@asynccontextmanager
async def async_db_session(retries: int = _DB_RETRY_ATTEMPTS) -> AsyncGenerator[AsyncSession, None]:
    """Async context manager yielding an AsyncSession (asyncpg).

    Shares the same outage breaker as the sync path.
    """
    if not _claim_db_probe():
        raise DatabaseUnavailable(db_outage_retry_after())

    async def _acquire_session() -> AsyncSession:
        return get_async_session_factory()()

    def _dispose_before_retry(retry_state: Any) -> None:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        if exc is not None:
            _note_db_outage(exc)
        if _ASYNC_ENGINE:
            _ASYNC_ENGINE.sync_engine.dispose()
        logger.warning(
            "Transient async database error, retrying session acquisition",
            attempt=retry_state.attempt_number,
            exception=str(exc) if exc is not None else None,
        )

    session = None
    try:
        session = await AsyncRetrying(
            stop=stop_after_attempt(max(1, retries)),
            wait=wait_exponential(multiplier=_DB_RETRY_BASE_SECONDS, exp_base=2, min=0.3, max=_DB_RETRY_MAX_SECONDS),
            retry=retry_if_exception(_is_transient_db_error),
            reraise=True,
            before_sleep=_dispose_before_retry,
        )(_acquire_session)

        yield session
        await session.commit()
        reset_db_outage()
    except Exception as exc:
        if session is not None:
            try:
                await session.rollback()
            except Exception:
                pass
        if _is_transient_db_error(exc):
            _note_db_outage(exc)
            if _ASYNC_ENGINE:
                _ASYNC_ENGINE.sync_engine.dispose()
        raise
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass
        _release_db_probe()


# ---------------------------------------------------------------------------
# Flask / App Helpers
# ---------------------------------------------------------------------------

def get_db() -> Session:
    """Flask-compatible session provider (Memoized to request context)."""
    import flask
    
    # Check if we are inside an active Flask request context
    if flask.has_app_context():
        if "db" not in flask.g:
            flask.g.db = get_session_factory()()
        return flask.g.db
    
    # Fallback for scripts running entirely outside Flask context
    return get_session_factory()()


def close_db(exc: BaseException | None = None) -> None:
    """Flask teardown: close any session stored in `g`."""
    import flask
    if not flask.has_app_context():
        return
        
    db: Session | None = flask.g.pop("db", None)
    if db is not None:
        if exc is not None:
            db.rollback()
        else:
            db.commit()
        db.close()


def get_base_metadata() -> MetaData:
    """Return the declarative base metadata for Alembic."""
    return Base.metadata


def run_migrations_on_startup() -> bool:
    """Run `alembic upgrade head` to apply any pending migrations."""
    if not db_settings.auto_migrate:
        logger.info("AUTO_MIGRATE=False — skipping database migrations")
        return True

    try:
        from alembic import command
        from alembic.config import Config

        _root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        alembic_cfg_path = os.path.join(_root, "alembic.ini")

        if not os.path.isfile(alembic_cfg_path):
            logger.warning("alembic.ini not found — skipping migrations", path=alembic_cfg_path)
            return True

        alembic_cfg = Config(alembic_cfg_path)
        _lock_conn: Connection | None = None

        try:
            _lock_conn = get_engine().connect()
            _lock_conn.execute(_text("SELECT pg_advisory_lock(:k)"), {"k": _MIGRATION_ADVISORY_LOCK_KEY})
            # CRITICAL FIX: Close the active transaction to prevent Postgres 
            # idle-in-transaction timeout from severing the socket mid-migration
            _lock_conn.commit() 
        except Exception as _lk_exc:
            logger.warning("Migration advisory lock unavailable — proceeding without it", error=str(_lk_exc))
            if _lock_conn:
                _lock_conn.close()
                _lock_conn = None

        try:
            command.upgrade(alembic_cfg, "head")
            logger.info("Database migrations applied successfully (up to head)")
        finally:
            if _lock_conn is not None:
                try:
                    _lock_conn.execute(_text("SELECT pg_advisory_unlock(:k)"), {"k": _MIGRATION_ADVISORY_LOCK_KEY})
                    _lock_conn.commit()
                except Exception:
                    pass
                _lock_conn.close()

        return True

    except Exception as exc:
        logger.error("Database migration failed", error=str(exc), exc_info=True)
        return False
