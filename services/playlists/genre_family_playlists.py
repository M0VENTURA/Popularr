"""``<Family> - Great Covers``, ``<Family> Christmas`` and ``Top Christmas``.

These three families have no existing implementation. The genre Top Tracks
builder is kept where it is (with §4.1's eligibility added), but a family
COVERS list, a family CHRISTMAS list and the single Top Christmas list are new
playlists, so this module owns them end to end:

    rows  ->  genre_playlist_policy.plan_*  ->  create / skip / delete  ->  report

The planning half is pure (``services.playlists.genre_playlist_policy``); this
module only obtains the rows and performs the writes, through the SAME Navidrome
helpers the other builders use — so there is one playlist-writer implementation,
not a second one.

⭐ WHY FAMILY, NOT LEAF GENRE. The specification's §3 families are the grouping
(``Metal - Great Covers``), one playlist per family, and a track belongs to
exactly one. The older per-main-genre covers builder grouped on the vocabulary's
ROOT genres, which is a hierarchy rather than a flat family — "Hardcore Punk"
resolved to Punk there but to Punk here too, while "Post-Punk" resolved to
Post-Punk (a root-less branch) and here to Rock. One taxonomy is used now.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Iterable

import structlog

from services.playlists.genre_playlist_policy import (
    DECISION_CREATE,
    DECISION_DELETE,
    DECISION_KEEP,
    PlaylistPlan,
    plan_christmas_playlists,
    plan_cover_playlists,
    plan_report,
)

logger = structlog.get_logger(__name__)


def _policy() -> dict[str, Any]:
    from helpers.config_helpers import get_genre_playlist_policy_config

    return get_genre_playlist_policy_config()


def _family_config() -> dict[str, Any]:
    from helpers.config_helpers import get_genre_family_config

    return get_genre_family_config()


def _existing_playlist_names() -> set[str]:
    """Every playlist name currently on the configured Navidrome servers."""
    names: set[str] = set()
    try:
        from services.popularity.stages import finalise_stage

        for client in finalise_stage._navidrome_clients() or []:
            try:
                for playlist in client.fetch_all_playlists() or []:
                    name = str((playlist or {}).get("name") or "").strip()
                    if name:
                        names.add(name)
            except Exception as exc:
                logger.debug("Playlist listing failed", error=str(exc))
    except Exception as exc:
        logger.debug("Navidrome clients unavailable", error=str(exc))
    return names


def _fetch_rows(min_stars: int) -> list[dict[str, Any]]:
    """Candidate rows: every track at or above the lowest allowed star tier.

    Reuses the genre builder's own cached query, so the family playlists and the
    genre playlists read the SAME rows (and the same ``stars`` column).
    """
    from services.popularity.stages import finalise_stage

    return list(finalise_stage._fetch_genre_playlist_rows(max(1, int(min_stars))))


def _delete(plan: PlaylistPlan) -> bool:
    from services.popularity.stages import finalise_stage

    try:
        return bool(finalise_stage._delete_playlist_from_navidrome(plan.name))
    except Exception as exc:
        logger.warning("Family playlist delete failed", playlist=plan.name, error=str(exc))
        return False


def _sync(plan: PlaylistPlan) -> bool:
    from services.popularity.stages import finalise_stage

    song_ids = plan.song_ids
    if not song_ids:
        return False
    try:
        result = finalise_stage._sync_playlist_to_navidrome(
            plan.name,
            song_ids,
            rows=plan.tracks,
        )
    except Exception as exc:
        logger.warning("Family playlist sync failed", playlist=plan.name, error=str(exc))
        return False
    return bool(finalise_stage._playlist_sync_succeeded(result))


def plan_family_playlists(
    rows: list[dict[str, Any]] | None = None,
    *,
    existing: Iterable[str] | None = None,
    when: _dt.datetime | None = None,
) -> list[PlaylistPlan]:
    """Plan every family covers / Christmas / Top Christmas playlist.

    Pure apart from the row/existing-name lookups, so the Config page's preview
    and the rebuild cannot disagree.
    """
    cfg = _policy()
    if rows is None:
        lowest_star = min(
            [
                *(cfg["cover"]["allowed_stars"] or [4]),
                *(cfg["christmas"]["allowed_stars"] or [3]),
            ]
        )
        rows = _fetch_rows(int(lowest_star))
    if existing is None:
        existing = _existing_playlist_names()

    overrides = _family_config().get("parent_overrides") or {}
    excluded = cfg["excluded_artists"]

    plans: list[PlaylistPlan] = []
    if cfg["cover"].get("enabled"):
        plans.extend(
            plan_cover_playlists(
                rows,
                cover_cfg=cfg["cover"],
                dedupe=cfg["dedupe"],
                shuffle_cfg=cfg["shuffle"],
                excluded_artists=excluded,
                parent_overrides=overrides,
                existing=existing,
                when=when,
            )
        )
    plans.extend(
        plan_christmas_playlists(
            rows,
            christmas_cfg=cfg["christmas"],
            dedupe=cfg["dedupe"],
            shuffle_cfg=cfg["shuffle"],
            excluded_artists=excluded,
            parent_overrides=overrides,
            existing=existing,
            when=when,
        )
    )
    return plans


def rebuild_genre_family_playlists(
    *,
    rows: list[dict[str, Any]] | None = None,
    existing: Iterable[str] | None = None,
    when: _dt.datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply the family playlist plans and return the §9 report.

    ``dry_run`` plans and reports without touching Navidrome — that is what the
    Config page's preview uses.
    """
    plans = plan_family_playlists(rows, existing=existing, when=when)
    written = 0
    deleted = 0

    if not dry_run:
        for plan in plans:
            if plan.decision == DECISION_DELETE:
                if _delete(plan):
                    deleted += 1
                continue
            if plan.decision in (DECISION_CREATE, DECISION_KEEP) and plan.song_ids:
                if _sync(plan):
                    written += 1

    report = plan_report(plans)
    report["written"] = written
    report["deleted"] = deleted
    report["dry_run"] = dry_run
    logger.info(
        "Genre family playlists rebuilt",
        dry_run=dry_run,
        playlists=report["totals"]["playlists"],
        created=report["totals"]["created"],
        kept=report["totals"]["kept"],
        skipped=report["totals"]["skipped"],
        deleted=report["totals"]["deleted"],
        written=written,
    )
    return report
