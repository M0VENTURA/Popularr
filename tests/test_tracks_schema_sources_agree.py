"""Every ``tracks`` column must be declared in ALL schema sources of truth.

The problem this pins
---------------------
``tracks.genre_status`` was added by migration ``051_genre_status`` and NOWHERE
else. So:

  * ``COLUMN_REGISTRY`` could not re-create it during schema bootstrap;
  * ``db/models.py`` did not declare it, and ``Track.__table__.create()`` —
    which the whole test suite uses to build its schema — therefore produced a
    ``tracks`` table without the column.

Both production readers/writers swallow the resulting ``OperationalError``
(``_persist_needs_evidence`` logs at debug;
``validate_genre_provenance`` has a bare ``except``), so the "NEEDS_EVIDENCE"
stamp silently never happened and no test noticed. ``audiodb_genres`` had
already failed this way once; its note in ``db/models.py`` records it.

How drift is detected
---------------------
Three sources are compared:

  1. ``COLUMN_REGISTRY["tracks"]`` — incremental bootstrap + the ``ensure
     columns`` path;
  2. ``Track.__table__`` — what tests build;
  3. migrations that ``add_column("tracks", ...)``, minus those a LATER
     revision drops.

⚠️ THE ADD/DROP RESOLUTION IS THE POINT. A naive scan for ``add_column``
reports ``recording_release_mbid`` as drift — 031 adds it, 032 drops it. Any
check that ignores the drop turns into a permanent false alarm, which is worse
than no check at all.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from db.models import Track
from db.schema import COLUMN_REGISTRY

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSIONS = REPO_ROOT / "migrations" / "versions"

_REVISION_RE = re.compile(r'^revision:\s*str\s*=\s*["\']([^"\']+)["\']', re.M)
_DOWN_RE = re.compile(r'^down_revision:[^=]*=\s*["\']([^"\']+)["\']', re.M)
_ADD_RE = re.compile(
    r'add_column\(\s*["\']tracks["\']\s*,\s*sa\.Column\(\s*["\']([a-zA-Z0-9_]+)["\']'
)
_DROP_RE = re.compile(
    r'drop_column\(\s*["\']tracks["\']\s*,\s*["\']([a-zA-Z0-9_]+)["\']'
)


def _migration_files() -> dict[str, tuple[str | None, str]]:
    """revision -> (down_revision, source text)."""
    out: dict[str, tuple[str | None, str]] = {}
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        rev_match = _REVISION_RE.search(text)
        if not rev_match:
            continue
        down_match = _DOWN_RE.search(text)
        out[rev_match.group(1)] = (
            down_match.group(1) if down_match else None,
            text,
        )
    return out


def _revision_order(migrations: dict[str, tuple[str | None, str]]) -> list[str]:
    """Revisions in chain order, oldest first, by walking ``down_revision``."""
    # Find the head(s): every revision that is not some other's down_revision.
    referenced = {
        down for down, _text in migrations.values() if down and down in migrations
    }
    heads = [rev for rev in migrations if rev not in referenced]
    order: list[str] = []
    seen: set[str] = set()

    def _walk(rev: str) -> None:
        if rev in seen or rev not in migrations:
            return
        seen.add(rev)
        down = migrations[rev][0]
        if down:
            _walk(down)
        order.append(rev)

    for head in sorted(heads):
        _walk(head)
    # Any revision unreachable from a head (branch/merge) is appended so its
    # columns are still considered rather than silently ignored.
    for rev in sorted(migrations):
        if rev not in seen:
            order.append(rev)
    return order


def _upgrade_body(text: str) -> str:
    """Only the ``upgrade()`` half of a migration.

    ⚠️ ALMOST EVERY MIGRATION HAS A ``downgrade()`` THAT DROPS THE SAME COLUMN
    IT ADDS (``051_genre_status`` drops ``genre_status``; ``011`` drops
    ``album_artist``; …). Scanning the whole file therefore "drops" nearly every
    migration-added column and the net set collapses to almost nothing — which
    is exactly what the first version of this check did. Only what ``upgrade()``
    does is part of the schema's history.
    """
    match = re.search(r"^def upgrade\(\)", text, re.M)
    if not match:
        return text
    rest = text[match.start() :]
    down = re.search(r"^def downgrade\(\)", rest, re.M)
    return rest[: down.start()] if down else rest


def _net_migration_columns() -> dict[str, str]:
    """column -> the LAST revision that leaves it present. Dropped ones absent.

    Replaying add/drop in chain order is what makes ``recording_release_mbid``
    (added 031, dropped 032) correctly NOT appear.
    """
    migrations = _migration_files()
    present: dict[str, str] = {}
    for rev in _revision_order(migrations):
        upgrade = _upgrade_body(migrations[rev][1])
        for column in _ADD_RE.findall(upgrade):
            present[column] = rev
        for column in _DROP_RE.findall(upgrade):
            present.pop(column, None)
    return present


def test_the_net_migration_scan_ignores_a_dropped_column():
    """Guard the guard: a naive scan would report this pair as drift."""
    net = _net_migration_columns()
    assert "recording_release_mbid" not in net, (
        "031 adds it and 032 drops it — replaying append-only would produce a "
        "permanent false positive"
    )


def test_it_finds_the_columns_migrations_really_leave_behind():
    net = _net_migration_columns()
    assert net, "the scan must find at least one migration-added column"
    # Spot-check a known live one so a broken regex cannot pass silently.
    assert "genre_status" in net


def test_every_migrated_column_is_in_the_registry():
    net = _net_migration_columns()
    registry = set(COLUMN_REGISTRY["tracks"])
    missing = sorted(set(net) - registry)
    assert not missing, (
        "these columns come from migrations but not COLUMN_REGISTRY, so schema "
        f"bootstrap cannot re-create them: {missing}"
    )


def test_every_migrated_column_is_in_the_model():
    """Tests build the table from the model; a missing column fails silently."""
    net = _net_migration_columns()
    model = {c.name for c in Track.__table__.columns}
    missing = sorted(set(net) - model)
    assert not missing, (
        "these columns exist in a migrated database but NOT in Track, so "
        f"Track.__table__.create() omits them and the test schema drifts: {missing}"
    )


def test_the_registry_and_the_model_agree():
    """The registry must never declare a column the model does not."""
    registry = set(COLUMN_REGISTRY["tracks"])
    model = {c.name for c in Track.__table__.columns}
    assert not (registry - model), (
        "COLUMN_REGISTRY declares columns the model lacks: "
        f"{sorted(registry - model)}"
    )


def test_genre_status_is_declared_everywhere():
    """The specific drift that made this test exist."""
    assert "genre_status" in COLUMN_REGISTRY["tracks"]
    assert "genre_status" in {c.name for c in Track.__table__.columns}


def test_the_needs_evidence_write_now_has_a_real_column():
    """The consequence, end to end: the UPDATE must not be a missing column."""
    from sqlalchemy import text

    from db.engine import db_session, get_engine

    Track.__table__.create(get_engine(), checkfirst=True)
    with db_session() as session:
        session.execute(text("DELETE FROM tracks"))
        session.execute(
            text(
                "INSERT INTO tracks (id, title, genres, genre_source) "
                "VALUES ('t-ne', 'X', 'Rock', 'original_file')"
            )
        )
        # The exact statement ``_persist_needs_evidence`` runs. Before the
        # column was declared it raised OperationalError, which the caller
        # swallowed at debug level.
        session.execute(
            text(
                "UPDATE tracks SET genre_status = 'NEEDS_EVIDENCE' "
                "WHERE CAST(id AS TEXT) = :id"
            ),
            [{"id": "t-ne"}],
        )
        session.commit()

    with db_session() as session:
        value = session.execute(
            text("SELECT genre_status FROM tracks WHERE id = 't-ne'")
        ).scalar()
    assert value == "NEEDS_EVIDENCE"

    with db_session() as session:
        session.execute(text("DELETE FROM tracks"))
