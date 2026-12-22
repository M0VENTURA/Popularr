"""Rename Essential Collections stored under the SORT form to the DISPLAY form.

WHY
---
``_essential_playlist_name`` used to call ``normalize_the_prefix``, so the
collection for "The Anix" was created as::

    Anix, The - Essential Collection

while the library, Navidrome, the artist page and every report say "The Anix".
Reported as "Anix, The", "Cardigans, The", "Pretty Reckless, The" alongside a
correct "The Superjesus" — one act could even end up with TWO collections, one
under each spelling.

⚠️ A NAME CHANGE IS NOT FREE. The builder creates playlists by name; renaming
the TEMPLATE alone would leave every existing playlist under its old name, so it
would never be updated again (the builder would create a second one) and the
orphan cleaner could not match it to an owner. So the existing playlists must be
moved, not abandoned.

⚠️ DELETION IS THE LAST RESORT AND IS OPT-IN. ``delete_renamed`` is False by
default: this pass RENAMES, and a rename failure is reported rather than
resolving itself by destroying the user's playlist.
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)

SORT_SUFFIX = " - Essential Collection"


def _sort_form_name(artist: str, template: str) -> str:
    from helpers.normalization_service import normalize_the_prefix

    return str(template).replace("{artist}", normalize_the_prefix(artist)).strip()


def _display_form_name(artist: str, template: str) -> str:
    from helpers.normalization_service import essential_display_artist_name

    return str(template).replace("{artist}", essential_display_artist_name(artist)).strip()


def rename_sort_form_essentials(
    *, delete_renamed: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """Move every sort-form Essential Collection to its display-form name.

    Returns ``{"considered", "renamed", "deleted", "failed", "skipped",
    "changes": [{"from", "to", "action"}]}``.
    """
    stats: dict[str, Any] = {
        "considered": 0,
        "renamed": 0,
        "deleted": 0,
        "failed": 0,
        "skipped": 0,
        "conflicts": 0,
        "changes": [],
        "dry_run": bool(dry_run),
    }

    try:
        from services.popularity.stages.finalise_stage import (
            _artist_for_essential_playlist,
            _essential_playlist_name,
            _navidrome_clients,
        )
    except Exception as exc:
        logger.warning("Essential rename: builder helpers unavailable", error=str(exc))
        return stats

    try:
        clients = list(_navidrome_clients())
    except Exception as exc:
        logger.warning("Essential rename: no Navidrome clients", error=str(exc))
        return stats

    for client in clients:
        try:
            playlists = client.fetch_all_playlists() or []
        except Exception as exc:
            logger.warning("Essential rename: could not list playlists", error=str(exc))
            continue

        for playlist in playlists:
            current = str(playlist.get("name") or "").strip()
            if not current or not current.casefold().endswith(SORT_SUFFIX.casefold()):
                continue
            artist = _artist_for_essential_playlist(current)
            if not artist:
                continue
            stats["considered"] += 1
            target = _essential_playlist_name(artist)
            if target.casefold() == current.casefold():
                stats["skipped"] += 1
                continue
            existing_target = next(
                (
                    str(other.get("name") or "").strip()
                    for other in playlists
                    if str(other.get("name") or "").strip().casefold()
                    == target.casefold()
                    and str(other.get("id") or "").strip()
                    != str(playlist.get("id") or "").strip()
                ),
                "",
            )
            if existing_target:
                stats["conflicts"] += 1
                stats["changes"].append({
                    "from": current,
                    "to": target,
                    "action": "conflict (target exists)",
                })
                continue

            change = {"from": current, "to": target, "action": "rename"}
            if dry_run:
                stats["changes"].append(change)
                continue

            playlist_id = str(playlist.get("id") or "").strip()
            if not playlist_id:
                stats["failed"] += 1
                change["action"] = "failed (no id)"
                stats["changes"].append(change)
                continue

            try:
                renamed = bool(client.rename_playlist(playlist_id, target))
            except Exception as exc:
                logger.warning(
                    "Essential rename failed", name=current, target=target, error=str(exc)
                )
                renamed = False

            if renamed:
                stats["renamed"] += 1
                stats["changes"].append(change)
                # The push-dedupe remembers the OLD name; leaving it there makes
                # the builder think the new-name playlist is a fresh one.
                try:
                    from services.popularity.stages.finalise_stage import (
                        _forget_playlist_push,
                    )

                    _forget_playlist_push(current)
                except Exception:
                    pass
                logger.info(
                    "Renamed Essential Collection to the display form",
                    old=current,
                    new=target,
                )
            else:
                stats["failed"] += 1
                change["action"] = "failed"
                stats["changes"].append(change)

    return stats
