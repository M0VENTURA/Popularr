"""Genre-playlist eligibility, selection, duplicate merge and ordering (§4–§7).

This module is PURE: it takes rows (dicts) and config, and returns plans. It
performs no database query, no Navidrome call and no file write, so every rule
in §4–§7 can be tested on its own and the same rules serve the genre builder,
the family covers/Christmas builders and the report.

The four rules, and why they are one pipeline
---------------------------------------------
§6 (duplicate merge) runs BEFORE §4 (eligibility) and §5 (selection), because a
3★ single and a 5★ compilation copy of one recording are ONE track: merging
first is what stops the compilation copy taking a slot, and what lets the
canonical copy carry the higher star tier.

§5 then walks the allowed star tiers from the top down, and §7 reorders the
survivors once per ISO week. Ordering is last because it must never change
membership.
"""

from __future__ import annotations

import datetime as _dt
import random
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

import structlog

from services.playlists.genre_families import (
    FAMILY_UNCLASSIFIED,
    classify_family,
    family_of,
    is_broad_genre,
    is_punk_plural,
    normalize_genre_name,
    playlist_family,
    punk_family_genre_count,
)

logger = structlog.get_logger(__name__)

#: Log tag for a merged duplicate (§6, §9).
DUPLICATE_MERGED = "DUPLICATE_MERGED"

#: Playlist kinds.
KIND_GENRE = "genre"
KIND_COVER = "cover"
KIND_CHRISTMAS = "christmas"
KIND_TOP_CHRISTMAS = "top_christmas"

#: Decisions a plan can carry.
DECISION_CREATE = "create"
DECISION_KEEP = "keep"
DECISION_SKIP = "skip"
DECISION_DELETE = "delete"

#: Title qualifiers stripped from the duplicate key by default. ``None`` entries
#: in the config list are ignored; each is a REGEX matched inside brackets or
#: after " - ".
_DEFAULT_STRIP_QUALIFIERS: tuple[str, ...] = (
    "remaster", "remastered", "radio edit", "radio mix", "single version",
    "album version", "deluxe", "edition", "extended", "expanded", "edited",
    "mono", "stereo", "explicit", "clean", "bonus track", r"\d{4} mix",
)

#: Words in an album title that mark a re-release rather than the original.
_COMPILATION_TITLE_RE = re.compile(
    r"greatest hits|best of|\bthe best\b|collection|anthology|compilation|"
    r"soundtrack|hits",
    re.IGNORECASE,
)

#: Guest / reinterpretation credits that name the SAME act (see
#: ``services.popularity.stages.finalise_stage._CAP_CREDIT_SUFFIX_RE``).
_GUEST_SUFFIX_RE = re.compile(
    r"\s+(?:(?:re-?interpreted|reinterpreted|re-?imagined|reimagined)\s+by\s+.*"
    r"|(?:feat\.?|ft\.?|featuring|with)\s+.*)\s*$",
    re.IGNORECASE,
)

_CONJUNCTION_RE = re.compile(r"\s*(?:&|\+|\u00d7)\s*")


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_artist(artist: Any) -> str:
    """The PRIMARY ARTIST key the cap and the dedupe rule count (§5, §6).

    "Case/accents/& vs and/feat removed" — one act must have one key, so
    ``Motörhead``/``Motorhead``, ``Nick Cave & the Bad Seeds``/``Nick Cave and
    the Bad Seeds`` and ``Band feat. Guest``/``Band`` cannot each buy a separate
    allowance.

    ⚠️ ``&`` IS FOLDED, NOT SPLIT. "Simon & Garfunkel" and "Simon and Garfunkel"
    are one duo (one key); neither half becomes "Simon".
    """
    text = _strip_accents(str(artist or "")).strip()
    if not text:
        return ""
    text = _GUEST_SUFFIX_RE.sub("", text).strip() or text
    text = _CONJUNCTION_RE.sub(" and ", text)
    text = text.casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _qualifier_patterns(qualifiers: Iterable[Any]) -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    for raw in qualifiers or _DEFAULT_STRIP_QUALIFIERS:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            patterns.append(re.compile(text, re.IGNORECASE))
        except re.error:
            patterns.append(re.compile(re.escape(text), re.IGNORECASE))
    return patterns


def _matches_qualifier(text: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def normalize_title(
    title: Any,
    *,
    qualifiers: Iterable[Any] | None = None,
) -> str:
    """The duplicate-merge title key (§6).

    ``strip_title_qualifiers`` removals apply to bracketed groups
    ("Song (Remastered 2011)") and to a trailing " - <qualifier>" suffix. Only
    words that MATCH a qualifier are removed, so "(Live)" and "(Acoustic)" stay
    in the key — that is what keeps a live take separate from the studio
    recording, which §6 requires.
    """
    text = _strip_accents(str(title or "")).strip().casefold()
    if not text:
        return ""
    patterns = _qualifier_patterns(qualifiers if qualifiers is not None else _DEFAULT_STRIP_QUALIFIERS)

    def _drop_bracket(match: re.Match[str]) -> str:
        return " " if _matches_qualifier(match.group(1), patterns) else match.group(0)

    text = re.sub(r"[\(\[]([^)\]]*)[\)\]]", _drop_bracket, text)
    # A trailing " - qualifier" suffix ("Song - 2011 Remaster").
    text = re.sub(
        r"\s+-\s+([^-]+)$",
        lambda m: " " if _matches_qualifier(m.group(1), patterns) else m.group(0),
        text,
    )
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _row_music_genres(row: dict[str, Any], *, considered: int = 3) -> list[str]:
    """The MUSIC genres of a row's FINAL value, first ``considered`` only."""
    from services.enrichment.final_genres import music_genres_of

    return music_genres_of(row.get("genres"))[: max(0, int(considered))]


def _row_tags(row: dict[str, Any]) -> list[str]:
    from services.enrichment.final_genres import tags_of

    return tags_of(row.get("genres"))


def _row_stars(row: dict[str, Any]) -> int:
    try:
        return int(row.get("stars") or 0)
    except (TypeError, ValueError):
        return 0


def _row_final_score(row: dict[str, Any]) -> float:
    try:
        return float(row.get("final_score") or row.get("popularity_score") or 0)
    except (TypeError, ValueError):
        return 0.0


def _row_listeners(row: dict[str, Any]) -> int:
    try:
        return int(row.get("lastfm_listeners") or 0)
    except (TypeError, ValueError):
        return 0


def _row_artist(row: dict[str, Any]) -> str:
    return str(row.get("artist") or row.get("album_artist") or "")


def _is_live(row: dict[str, Any]) -> bool:
    if bool(row.get("is_live")):
        return True
    return "live" in {normalize_genre_name(tag) for tag in _row_tags(row)}


def _is_studio_album(row: dict[str, Any]) -> bool:
    if int(row.get("is_compilation") or 0):
        return False
    return not _COMPILATION_TITLE_RE.search(str(row.get("album") or ""))


# ---------------------------------------------------------------------------
# §6 Duplicate merge
# ---------------------------------------------------------------------------

def _keep_separate_suffix(row: dict[str, Any], keep_tags: Sequence[str]) -> str:
    """The tag suffix that keeps a performance version in its OWN group."""
    tags = {normalize_genre_name(tag) for tag in _row_tags(row)}
    for tag in keep_tags or ():
        if normalize_genre_name(tag) in tags:
            return normalize_genre_name(tag)
    return ""


def duplicate_key(
    row: dict[str, Any],
    *,
    dedupe: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """``(artist_key, title_key)`` for the duplicate-merge rule (§6).

    A Live/Acoustic/Remix performance appends its tag to the KEY, so the live
    take is never merged into the studio recording — it is a different
    recording, not a duplicate of it.
    """
    cfg = dedupe or {}
    artist_key = normalize_artist(_row_artist(row))
    title_key = normalize_title(
        row.get("title"),
        qualifiers=cfg.get("strip_title_qualifiers") or _DEFAULT_STRIP_QUALIFIERS,
    )
    suffix = _keep_separate_suffix(row, cfg.get("keep_separate_tags") or ())
    if suffix:
        title_key = f"{title_key}::{suffix}"
    return artist_key, title_key


def canonical_rank(
    row: dict[str, Any],
    preference: Sequence[str] | None = None,
) -> tuple:
    """Sort key choosing the CANONICAL copy of a duplicated recording (§6).

    "Keep canonical: non-live, then original studio over compilation/Greatest
    Hits/Best of/soundtrack, then highest stars, then highest final_score."
    The configured ``canonical_preference`` names those steps; an unknown step
    is ignored rather than guessed at.

    Public because the genre Top Tracks builder already groups duplicates with
    a more thorough union-find (it also matches on track id) and only needs THIS
    half — which copy of a proven group survives.
    """
    preference = preference or (
        "non_live", "studio", "highest_stars", "highest_final_score"
    )
    keys: list[Any] = []
    for step in preference or ():
        step_key = str(step).strip().lower()
        if step_key == "non_live":
            keys.append(1 if _is_live(row) else 0)
        elif step_key == "studio":
            keys.append(0 if _is_studio_album(row) else 1)
        elif step_key == "highest_stars":
            keys.append(-_row_stars(row))
        elif step_key == "highest_final_score":
            keys.append(-_row_final_score(row))
    # Stable, content-based tie-break so two runs over the same data merge the
    # same way (a row id, then the title).
    keys.append(str(row.get("id") or ""))
    keys.append(str(row.get("title") or "").casefold())
    return tuple(keys)


def merge_duplicates(
    rows: Sequence[dict[str, Any]],
    *,
    dedupe: dict[str, Any] | None = None,
    report: bool = True,
) -> list[dict[str, Any]]:
    """One row per RECORDING, canonical copy only (§6).

    Every survivor carries ``_merged_ids`` (all copies) and ``_merged_count``.
    Its ``stars`` becomes the MAXIMUM across the group — "all copies inherit
    canonical stars for playlist purposes" — so a 5★ compilation copy and a 3★
    single both qualify at the tier the recording actually earned.
    """
    cfg = dedupe or {}
    if not cfg.get("enabled", True) or not rows:
        return list(rows)

    preference = cfg.get("canonical_preference") or (
        "non_live", "studio", "highest_stars", "highest_final_score"
    )

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str]] = []
    for row in rows:
        key = duplicate_key(row, dedupe=cfg)
        if not key[0] and not key[1]:
            # A row with neither artist nor title cannot be proved a duplicate.
            key = (str(row.get("id") or id(row)), "")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    merged: list[dict[str, Any]] = []
    merged_groups = 0
    for key in order:
        group = groups[key]
        canonical = min(group, key=lambda row: canonical_rank(row, preference))
        output = dict(canonical)
        best_stars = max((_row_stars(row) for row in group), default=0)
        output["stars"] = max(best_stars, _row_stars(canonical))
        output["_merged_ids"] = [str(row.get("id") or "") for row in group]
        output["_merged_count"] = len(group)
        output["_merged_artist_key"] = key[0]
        if len(group) > 1:
            merged_groups += 1
            if report:
                logger.info(
                    DUPLICATE_MERGED,
                    artist=key[0],
                    title=key[1],
                    kept=str(canonical.get("id") or ""),
                    merged=[str(row.get("id") or "") for row in group if row is not canonical],
                    stars=output["stars"],
                )
        merged.append(output)

    if merged_groups and report:
        try:
            from services.enrichment.final_genres import _record

            _record(duplicate_merged=merged_groups)
        except Exception:  # pragma: no cover - reporting only
            pass
    return merged


# ---------------------------------------------------------------------------
# §4 Eligibility
# ---------------------------------------------------------------------------

def _excluded_artist_keys(excluded: Iterable[Any]) -> set[str]:
    return {normalize_artist(name) for name in excluded or () if normalize_artist(name)}


def artist_excluded(row: dict[str, Any], excluded: Iterable[Any]) -> bool:
    """Is this row's artist on ``playlists.excluded_artists``? (§4 common)"""
    keys = _excluded_artist_keys(excluded)
    if not keys:
        return False
    for field_name in ("artist", "album_artist"):
        key = normalize_artist(row.get(field_name))
        if key and key in keys:
            return True
    return False


def _tag_set(row: dict[str, Any]) -> set[str]:
    return {normalize_genre_name(tag) for tag in _row_tags(row)}


def row_has_tag(row: dict[str, Any], tag: Any) -> bool:
    return normalize_genre_name(tag) in _tag_set(row)


def is_christmas_row(row: dict[str, Any]) -> bool:
    """A seasonal row, from its tags, its stored genres OR its title/album.

    The title/album fallback is what catches a Christmas record whose providers
    never tagged it — the same signal ``CHRISTMAS_BY_TITLE`` records on write.
    """
    from services.enrichment.final_genres import christmas_by_title

    if row_has_tag(row, "Christmas"):
        return True
    if christmas_by_title(row.get("title"), row.get("album")):
        return True
    return False


def genre_eligible(
    row: dict[str, Any],
    genre: Any,
    *,
    considered: int = 3,
    parent_overrides: dict[str, Any] | None = None,
    exclude_tags: Sequence[str] = ("Christmas", "Live"),
) -> bool:
    """May this row appear in the ``<genre> - Top Tracks`` playlist? (§4.1)

    Common rules first: the genre must be one of the row's first
    ``considered`` MUSIC genres (tags never match a genre), the artist must not
    be excluded, and the row must not carry an excluded tag.

    Then the genre's own rule:

    * **specific genre** — presence is enough;
    * **broad genre** (Rock, Metal, Pop, Hardcore, Industrial, Electronic, Folk,
      Alternative Rock, plus the Punk pair) — the genre must be the row's only
      music genre, or its first with no different-family genre beside it, or it
      must have a same-family companion;
    * **Punk / Punk Rock** — eligible when Punk Rock is present, or the row has
      at least two Punk-family genres, or Punk is the only music genre.

    Live is excluded "unless no non-live version exists" — that is resolved by
    the caller, which merges duplicates first: a live-only recording survives
    because nothing else can represent it.
    """
    music = _row_music_genres(row, considered=considered)
    if not music:
        return False
    target = normalize_genre_name(genre)
    keys = [normalize_genre_name(name) for name in music]
    if target not in keys:
        return False

    excluded_tag_keys = {normalize_genre_name(tag) for tag in exclude_tags or ()}
    if excluded_tag_keys & _tag_set(row):
        return False

    if is_punk_plural(genre):
        if any(key == "punk rock" for key in keys):
            return True
        if punk_family_genre_count(music, parent_overrides=parent_overrides) >= 2:
            return True
        return len(music) == 1

    if is_broad_genre(genre):
        if len(music) == 1:
            return True
        target_family = family_of(genre, parent_overrides=parent_overrides)
        families = [
            family_of(name, parent_overrides=parent_overrides) for name in music
        ]
        if keys[0] == target and all(family == target_family for family in families):
            return True
        return any(
            key != target and family == target_family
            for key, family in zip(keys, families)
        )

    # A specific genre: presence is the rule.
    return True


def cover_eligible(
    row: dict[str, Any],
    family: str,
    *,
    considered: int = 3,
    parent_overrides: dict[str, Any] | None = None,
    require_tags: Sequence[str] = ("Cover",),
    exclude_tags: Sequence[str] = ("Christmas",),
    excluded_artists: Iterable[Any] = (),
) -> bool:
    """May this row appear in ``<Family> - Great Covers``? (§4.2)

    Tagged Cover, not Christmas, and the row's family must match. An
    ``Unclassified`` cover is excluded: a family playlist cannot own a track
    whose family it cannot name.
    """
    if family == FAMILY_UNCLASSIFIED:
        return False
    if artist_excluded(row, excluded_artists):
        return False
    tags = _tag_set(row)
    if not all(normalize_genre_name(tag) in tags for tag in require_tags or ()):
        return False
    if any(normalize_genre_name(tag) in tags for tag in exclude_tags or ()):
        return False
    if is_christmas_row(row):
        return False
    row_family = playlist_family(
        _row_music_genres(row, considered=considered),
        parent_overrides=parent_overrides,
        considered=considered,
    )
    return row_family == family


def christmas_eligible(
    row: dict[str, Any],
    *,
    family: str | None = None,
    require_tags: Sequence[str] = ("Christmas",),
    excluded_artists: Iterable[Any] = (),
    considered: int = 3,
    parent_overrides: dict[str, Any] | None = None,
) -> bool:
    """May this row appear in a Christmas playlist? (§4.3)

    ``family=None`` is ``Top Christmas``: every Christmas track, whatever its
    family. A family playlist additionally requires the family to match.
    """
    if artist_excluded(row, excluded_artists):
        return False
    tags = _tag_set(row)
    if not any(normalize_genre_name(tag) in tags for tag in require_tags or ()):
        # The tag is the requirement; the title/album signal alone is NOT enough
        # for a playlist that is defined by the tag (§8.14 checks membership).
        return False
    if family is None:
        return True
    return (
        playlist_family(
            _row_music_genres(row, considered=considered),
            parent_overrides=parent_overrides,
            considered=considered,
        )
        == family
    )


# ---------------------------------------------------------------------------
# §5 Selection
# ---------------------------------------------------------------------------

def _selection_sort_key(row: dict[str, Any]) -> tuple:
    """final_score desc, then lastfm_listeners desc, artist, title (§5)."""
    return (
        -_row_final_score(row),
        -_row_listeners(row),
        _row_artist(row).casefold(),
        str(row.get("title") or "").casefold(),
    )


def select_tracks(
    rows: Sequence[dict[str, Any]],
    *,
    allowed_stars: Sequence[int] = (5, 4),
    max_tracks: int = 300,
    max_per_artist: int = 5,
) -> list[dict[str, Any]]:
    """Pick a playlist's tracks, star tier by star tier (§5).

    For each allowed star tier, descending: sort that tier's pool by final
    score, then listeners, then artist and title; walk it, skipping an artist
    already at ``max_per_artist``, and stop at ``max_tracks``.

    ⭐ THE TIER ORDER IS THE POINT. A 5★ track always outranks a 4★ one, however
    the scores compare — with a single sort on score, a 4★ track from a louder
    album could push a 5★ off the list.
    """
    selected: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    cap = int(max_per_artist or 0)
    limit = int(max_tracks or 0)

    for star in sorted({int(s) for s in allowed_stars or ()}, reverse=True):
        tier = [row for row in rows if _row_stars(row) == star]
        for row in sorted(tier, key=_selection_sort_key):
            if limit > 0 and len(selected) >= limit:
                return selected
            key = normalize_artist(_row_artist(row))
            if cap > 0 and counts.get(key, 0) >= cap:
                continue
            counts[key] = counts.get(key, 0) + 1
            selected.append(row)
        if limit > 0 and len(selected) >= limit:
            return selected
    return selected


# ---------------------------------------------------------------------------
# §7 Ordering
# ---------------------------------------------------------------------------

def iso_week(when: _dt.datetime | None = None) -> str:
    """The ISO year-week that seeds a rotation, e.g. ``2026-W44``."""
    moment = when or _dt.datetime.now(_dt.timezone.utc)
    iso = moment.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def shuffle_seed(playlist_name: str, *, when: _dt.datetime | None = None) -> str:
    """``<iso-week>::<playlist name>`` — the documented seed (§7)."""
    return f"{iso_week(when)}::{str(playlist_name or '').casefold()}"


def weekly_shuffle(
    rows: Sequence[dict[str, Any]],
    playlist_name: str,
    *,
    when: _dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Deterministic per-playlist, per-ISO-week shuffle (§7).

    Stable within a week and different between weeks, in every process and
    after every restart: ``random.Random`` derives its state from a SHA-512 of
    the seed STRING, so no stored state is needed.
    """
    if len(rows or []) < 2:
        return list(rows)
    rng = random.Random(shuffle_seed(playlist_name, when=when))
    shuffled = list(rows)
    rng.shuffle(shuffled)
    return shuffled


def interleave_artists(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One pass swapping an adjacent same-artist pair with the nearest later
    different artist (§7).

    A single pass, as specified — not a bucket rotation. The playlist keeps its
    ranking except where two neighbours share an artist and a later row can
    break the run.
    """
    out = list(rows or [])
    index = 0
    while index < len(out) - 1:
        if normalize_artist(_row_artist(out[index])) != normalize_artist(_row_artist(out[index + 1])):
            index += 1
            continue
        current = normalize_artist(_row_artist(out[index]))
        swap_at = None
        for probe in range(index + 2, len(out)):
            if normalize_artist(_row_artist(out[probe])) != current:
                swap_at = probe
                break
        if swap_at is None:
            index += 1
            continue
        out[index + 1], out[swap_at] = out[swap_at], out[index + 1]
        index += 1
    return out


def order_tracks(
    rows: Sequence[dict[str, Any]],
    playlist_name: str,
    *,
    shuffle: bool = True,
    interleave: bool = True,
    when: _dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Apply §7 to a finished selection (membership is already settled)."""
    ordered = list(rows)
    if shuffle:
        ordered = weekly_shuffle(ordered, playlist_name, when=when)
    if interleave:
        ordered = interleave_artists(ordered)
    return ordered


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

@dataclass
class PlaylistPlan:
    """One playlist's pool, selection, counts and create/skip/delete decision."""

    name: str
    kind: str
    tracks: list[dict[str, Any]] = field(default_factory=list)
    pool_size: int = 0
    star_counts: dict[int, int] = field(default_factory=dict)
    distinct_artists: int = 0
    decision: str = DECISION_SKIP
    reason: str = ""
    min_tracks: int = 0
    delete_below: int = 0

    @property
    def selected(self) -> int:
        return len(self.tracks)

    @property
    def song_ids(self) -> list[str]:
        return [
            str(row.get("id") or "").strip()
            for row in self.tracks
            if str(row.get("id") or "").strip()
        ]

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "pool": self.pool_size,
            "selected": self.selected,
            "star_counts": {str(k): v for k, v in sorted(self.star_counts.items(), reverse=True)},
            "distinct_artists": self.distinct_artists,
            "decision": self.decision,
            "reason": self.reason,
            "min_tracks": self.min_tracks,
            "delete_below": self.delete_below,
        }


def _count_stars(rows: Sequence[dict[str, Any]]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for row in rows:
        star = _row_stars(row)
        counts[star] = counts.get(star, 0) + 1
    return counts


def decide(plan: PlaylistPlan, *, exists: bool) -> PlaylistPlan:
    """Apply the create/skip/delete thresholds (§5, §6 of the spec's §1 block).

    "If selected < min_tracks: do not create; if exists and selected <
    delete_below delete." An existing playlist that is merely stale (between
    delete_below and min_tracks) is left alone rather than churned.
    """
    selected = plan.selected
    if exists:
        if plan.delete_below and selected < plan.delete_below:
            plan.decision = DECISION_DELETE
            plan.reason = (
                f"{selected} track(s) is below the {plan.delete_below}-track delete threshold"
            )
        elif selected < plan.min_tracks:
            plan.decision = DECISION_KEEP
            plan.reason = (
                f"{selected} track(s) is below the {plan.min_tracks}-track minimum; "
                "the existing playlist is left as it is"
            )
        else:
            plan.decision = DECISION_KEEP
            plan.reason = "refreshed"
        return plan

    if selected < plan.min_tracks:
        plan.decision = DECISION_SKIP
        plan.reason = (
            f"{selected} track(s) is below the {plan.min_tracks}-track minimum"
        )
        return plan

    plan.decision = DECISION_CREATE
    plan.reason = "created"
    return plan


def _finish(
    plan: PlaylistPlan,
    rows: Sequence[dict[str, Any]],
    *,
    allowed_stars: Sequence[int],
    max_tracks: int,
    max_per_artist: int,
    min_tracks: int,
    delete_below: int,
    shuffle: bool,
    interleave: bool,
    when: _dt.datetime | None,
    existing: Iterable[str] | None,
) -> PlaylistPlan:
    plan.pool_size = len(rows)
    selected = select_tracks(
        rows,
        allowed_stars=allowed_stars,
        max_tracks=max_tracks,
        max_per_artist=max_per_artist,
    )
    plan.star_counts = _count_stars(selected)
    plan.distinct_artists = len({normalize_artist(_row_artist(row)) for row in selected})
    plan.tracks = order_tracks(
        selected, plan.name, shuffle=shuffle, interleave=interleave, when=when
    )
    plan.min_tracks = min_tracks
    plan.delete_below = delete_below
    names = {
        str(name).strip().casefold() for name in (existing or ())
    }
    decide(plan, exists=plan.name.strip().casefold() in names)
    return plan


def plan_genre_playlist(
    genre: Any,
    rows: Sequence[dict[str, Any]],
    *,
    name_template: str = "{genre} - Top Tracks",
    genre_cfg: dict[str, Any] | None = None,
    dedupe: dict[str, Any] | None = None,
    shuffle_cfg: dict[str, Any] | None = None,
    excluded_artists: Iterable[Any] = (),
    parent_overrides: dict[str, Any] | None = None,
    existing: Iterable[str] | None = None,
    when: _dt.datetime | None = None,
) -> PlaylistPlan:
    """Plan one ``<Genre> - Top Tracks`` playlist (§4.1 → §7)."""
    cfg = dict(genre_cfg or {})
    considered = int(cfg.get("match_genres_considered", 3))

    eligible = [
        row
        for row in merge_duplicates(rows, dedupe=dedupe)
        if not artist_excluded(row, excluded_artists)
        and genre_eligible(
            row,
            genre,
            considered=considered,
            parent_overrides=parent_overrides,
            exclude_tags=cfg.get("exclude_tags") or ("Christmas", "Live"),
        )
    ]
    display = str(genre).strip()
    name = str(name_template or "{genre} - Top Tracks").replace("{genre}", display).strip()
    return _finish(
        PlaylistPlan(name=name, kind=KIND_GENRE),
        eligible,
        allowed_stars=cfg.get("allowed_stars") or (5, 4),
        max_tracks=int(cfg.get("max_tracks") or 0),
        max_per_artist=int(cfg.get("max_per_artist") or 0),
        min_tracks=int(cfg.get("min_tracks") or 1),
        delete_below=int(cfg.get("delete_below") or 0),
        shuffle=str(cfg.get("order_mode") or "random").lower() == "random",
        interleave=bool((shuffle_cfg or {}).get("interleave_artists", True)),
        when=when,
        existing=existing,
    )


def plan_cover_playlists(
    rows: Sequence[dict[str, Any]],
    *,
    cover_cfg: dict[str, Any],
    dedupe: dict[str, Any] | None = None,
    shuffle_cfg: dict[str, Any] | None = None,
    excluded_artists: Iterable[Any] = (),
    parent_overrides: dict[str, Any] | None = None,
    existing: Iterable[str] | None = None,
    families: Iterable[str] | None = None,
    when: _dt.datetime | None = None,
    considered: int = 3,
) -> list[PlaylistPlan]:
    """Plan one ``<Family> - Great Covers`` playlist per family (§4.2)."""
    cfg = dict(cover_cfg or {})
    if not cfg.get("enabled", True):
        return []
    merged = merge_duplicates(rows, dedupe=dedupe)
    template = str(cfg.get("name_template") or "{genre} - Great Covers")
    wanted = (
        [str(f) for f in families]
        if families is not None
        else sorted(
            {
                playlist_family(
                    _row_music_genres(row, considered=considered),
                    parent_overrides=parent_overrides,
                    considered=considered,
                )
                for row in merged
            }
            - {FAMILY_UNCLASSIFIED}
        )
    )

    # The existing config has always carried an explicit family list for
    # cover playlists. Honour it; an empty list keeps "every family".
    selection = {
        str(value).strip().casefold()
        for value in (cfg.get("selection") or [])
        if str(value).strip()
    }
    if selection:
        wanted = [
            family for family in wanted if str(family).strip().casefold() in selection
        ]

    plans: list[PlaylistPlan] = []
    for family in wanted:
        eligible = [
            row
            for row in merged
            if cover_eligible(
                row,
                family,
                considered=considered,
                parent_overrides=parent_overrides,
                require_tags=cfg.get("require_tags") or ("Cover",),
                exclude_tags=cfg.get("exclude_tags") or ("Christmas",),
                excluded_artists=excluded_artists,
            )
        ]
        name = template.replace("{genre}", family).replace("{family}", family).strip()
        plans.append(
            _finish(
                PlaylistPlan(name=name, kind=KIND_COVER),
                eligible,
                allowed_stars=cfg.get("allowed_stars") or (5, 4),
                max_tracks=int(cfg.get("max_tracks") or 0),
                max_per_artist=int(cfg.get("max_per_artist") or 0),
                min_tracks=int(cfg.get("min_tracks") or 1),
                # The spec gives covers no separate delete floor; a playlist that
                # cannot reach its creation minimum is deleted, which is the same
                # rule the other families use one tier down.
                delete_below=int(cfg.get("min_tracks") or 1),
                shuffle=str(cfg.get("order_mode") or "random").lower() == "random",
                interleave=bool((shuffle_cfg or {}).get("interleave_artists", True)),
                when=when,
                existing=existing,
            )
        )
    return plans


def plan_christmas_playlists(
    rows: Sequence[dict[str, Any]],
    *,
    christmas_cfg: dict[str, Any],
    dedupe: dict[str, Any] | None = None,
    shuffle_cfg: dict[str, Any] | None = None,
    excluded_artists: Iterable[Any] = (),
    parent_overrides: dict[str, Any] | None = None,
    existing: Iterable[str] | None = None,
    families: Iterable[str] | None = None,
    when: _dt.datetime | None = None,
    considered: int = 3,
) -> list[PlaylistPlan]:
    """Plan ``<Family> Christmas`` plus the single ``Top Christmas`` (§4.3)."""
    cfg = dict(christmas_cfg or {})
    if not cfg.get("enabled", True):
        return []

    merged = merge_duplicates(rows, dedupe=dedupe)
    template = str(cfg.get("name_template") or "{family} Christmas")
    wanted = (
        [str(f) for f in families]
        if families is not None
        else sorted(
            {
                playlist_family(
                    _row_music_genres(row, considered=considered),
                    parent_overrides=parent_overrides,
                    considered=considered,
                )
                for row in merged
                if is_christmas_row(row)
            }
            - {FAMILY_UNCLASSIFIED}
        )
    )

    plans: list[PlaylistPlan] = []
    for family in wanted:
        eligible = [
            row
            for row in merged
            if christmas_eligible(
                row,
                family=family,
                require_tags=cfg.get("require_tags") or ("Christmas",),
                excluded_artists=excluded_artists,
                considered=considered,
                parent_overrides=parent_overrides,
            )
        ]
        name = template.replace("{family}", family).replace("{genre}", family).strip()
        plans.append(
            _finish(
                PlaylistPlan(name=name, kind=KIND_CHRISTMAS),
                eligible,
                allowed_stars=cfg.get("allowed_stars") or (5, 4, 3),
                max_tracks=int(cfg.get("max_tracks") or 0),
                max_per_artist=int(cfg.get("max_per_artist") or 0),
                min_tracks=int(cfg.get("min_tracks") or 1),
                delete_below=int(cfg.get("min_tracks") or 1),
                shuffle=str(cfg.get("order_mode") or "random").lower() == "random",
                interleave=bool((shuffle_cfg or {}).get("interleave_artists", True)),
                when=when,
                existing=existing,
            )
        )

    top = dict(cfg.get("top_christmas") or {})
    if top.get("enabled", True):
        eligible = [
            row
            for row in merged
            if christmas_eligible(
                row,
                family=None,
                require_tags=cfg.get("require_tags") or ("Christmas",),
                excluded_artists=excluded_artists,
            )
        ]
        plans.append(
            _finish(
                PlaylistPlan(name=str(top.get("name") or "Top Christmas"), kind=KIND_TOP_CHRISTMAS),
                eligible,
                allowed_stars=cfg.get("allowed_stars") or (5, 4, 3),
                max_tracks=int(top.get("max_tracks") or cfg.get("max_tracks") or 0),
                max_per_artist=int(cfg.get("max_per_artist") or 0),
                min_tracks=int(cfg.get("min_tracks") or 1),
                delete_below=int(cfg.get("min_tracks") or 1),
                shuffle=str(cfg.get("order_mode") or "random").lower() == "random",
                interleave=bool((shuffle_cfg or {}).get("interleave_artists", True)),
                when=when,
                existing=existing,
            )
        )
    return plans


def plan_report(plans: Iterable[PlaylistPlan]) -> dict[str, Any]:
    """The §9 per-playlist report: pool/selected/stars/artists/decision."""
    plans = list(plans)
    totals = {
        "playlists": len(plans),
        "created": sum(1 for p in plans if p.decision == DECISION_CREATE),
        "kept": sum(1 for p in plans if p.decision == DECISION_KEEP),
        "skipped": sum(1 for p in plans if p.decision == DECISION_SKIP),
        "deleted": sum(1 for p in plans if p.decision == DECISION_DELETE),
    }
    return {"totals": totals, "playlists": [plan.as_dict() for plan in plans]}
