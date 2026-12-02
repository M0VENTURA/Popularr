"""Final Genres — the ONE authority for the value written to ``tracks.genres``.

What a Final Genre value IS (spec §2)
-------------------------------------
``music + tags``, in that order::

    Heavy Metal; Progressive Metal; Cover; Live

* **Music genres** are the up-to-three genres the selection engine decided.
  Tags NEVER take one of those slots.
* **Tags** are the playlist/filter markers (Cover, Live, Acoustic, Remix,
  Christmas, Soundtrack, Comedy), appended AFTER the music and written in
  ``genres.tags.order``.

Every rule in §2 lives here, once:

1. canonical spelling — trim, ``‐``→``-``, synonyms, Title Case. A raw lowercase
   provider value must never reach the database;
2. tags vs music split, from ``genres.tags.order`` / ``genres.tags.aliases``;
3. at most ``genres.selection.max_genres`` music genres, with generic parents
   removed (``remove_generic_parents``);
4. album → artist fallback when a track has no music genre of its own, with
   ``NO_MUSIC_GENRE`` logged when neither produces one;
5. Holiday→Christmas (never both) and a deduplicated tag list;
6. Christmas detected from the title/album as well as the tags, logged
   ``CHRISTMAS_BY_TITLE``;
7. ``genres.selection.enforce_on_write`` — validate before persisting and FAIL
   the write rather than store a broken value.

⚠️ WHY THIS IS A MODULE AND NOT A HELPER. The write path has three callers (the
scan's album tag sync, the genre resync, and the raw pass-through writers such
as ``sync_confident_genres`` / ``sync_various_artists_track_genres``). When each
formatted its own string they disagreed — one joined on ", ", another appended
markers in a different order, a third skipped version-tag filtering entirely.
The specification's requirement is that raw-passthrough writers use the SAME
function, so there is exactly one formatter and it is this one.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

import structlog

logger = structlog.get_logger(__name__)

#: Separator between Final Genre entries.
#:
#: ⚠️ THE SPECIFICATION'S EXAMPLE IS ``Heavy Metal; Progressive Metal; Cover``
#: (the semicolon form ID3 readers use for a multi-value genre), but this
#: pipeline stores ``tracks.genres`` as a COMMA-separated string — every reader
#: in the app splits on ``[,;/\\|]``, and the file-tag writer reuses the same
#: string. Changing the stored separator would rewrite every genre column in
#: every library for no behavioural gain, so the separator is configurable
#: (``genres.selection.value_separator``) and defaults to the project's comma
#: form. The ORDER and COMPOSITION — music first, tags after, nothing duplicated
#: — are the specification's requirements and are enforced either way.
DEFAULT_GENRE_VALUE_SEPARATOR = ", "

#: §2: the title/album pattern that identifies a seasonal recording.
CHRISTMAS_TITLE_PATTERN = (
    r"christmas|xmas|x-mas|santa|sleigh|jingle|noel|mistletoe|rudolph|snowman|"
    r"silent night|holy night|feliz navidad|hark the herald|deck the hall|"
    r"o come all ye|away in a manger|winter wonderland"
)
_CHRISTMAS_TITLE_RE = re.compile(CHRISTMAS_TITLE_PATTERN, re.IGNORECASE)

#: Words that must stay lowercase inside a Title Cased genre name.
_SMALL_WORDS: frozenset[str] = frozenset({
    "a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or",
    "the", "to", "vs", "with", "n",
})

#: Spellings whose casing a Title Case rule would destroy.
_ACRONYM_DISPLAY: dict[str, str] = {
    "ebm": "EBM", "idm": "IDM", "edm": "EDM", "aor": "AOR", "r&b": "R&B",
    "rnb": "R&B", "mpb": "MPB", "uk garage": "UK Garage", "j-pop": "J-Pop",
    "jpop": "J-Pop", "k-pop": "K-Pop", "kpop": "K-Pop", "g-funk": "G-Funk",
    "lo-fi": "Lo-Fi", "nudisco": "Nu-Disco", "nu-disco": "Nu-Disco",
    "c-pop": "C-Pop", "t-pop": "T-Pop", "v-pop": "V-Pop", "y2k": "Y2K",
    "uk drill": "UK Drill", "djent": "Djent",
}

#: The non-music tokens this module knows, beyond ``genres.tags.order``.
BASE_TAG_TOKENS: tuple[str, ...] = (
    "Cover", "Live", "Acoustic", "Remix", "Christmas", "Soundtrack", "Comedy",
)

#: Extra provider spellings that mean one of the base tags.
BASE_TAG_ALIASES: dict[str, str | None] = {
    "covers": "Cover",
    "live recording": "Live",
    "live version": "Live",
    "unplugged": "Acoustic",
    "acoustic version": "Acoustic",
    "remixed": "Remix",
    "remix version": "Remix",
    "holiday": "Christmas",
    "holiday music": "Christmas",
    "christmas music": "Christmas",
    "xmas": "Christmas",
    "x mas": "Christmas",
    "noel": "Christmas",
    "soundtracks": "Soundtrack",
    "original soundtrack": "Soundtrack",
    "ost": "Soundtrack",
    "comedy rock": None,
}


def _normalise_key(value: Any) -> str:
    """Case/punctuation-insensitive comparison key for one genre token."""
    text = str(value or "").replace("\u2010", "-").replace("\u2011", "-")
    text = text.replace("\u2012", "-").replace("\u2013", "-").replace("\u2014", "-")
    text = text.casefold().strip()
    return " ".join(text.replace("-", " ").replace("&", " and ").split())


def title_case_genre(value: Any) -> str:
    """The canonical Title Case spelling of one genre token.

    ⭐ THIS IS A WRITE-PATH RULE, NOT A COSMETIC ONE. The collection's export had
    the same genre under several spellings because raw provider values
    (``alternative rock``, ``MELODIC DEATH METAL``) reached the database
    unchanged. Every Final Genre value is therefore written in Title Case.

    Acronyms and stylised names are honoured from an explicit map — a naive
    ``.title()`` turns ``R&B`` into ``R&B`` but ``UK Garage`` into ``Uk Garage``
    and ``K-Pop`` into ``K-Pop``. Anything the map does not know is title cased
    word by word, keeping small words ("and", "of", "the") lower inside the name
    and preserving ``&``.
    """
    text = str(value or "").strip()
    text = re.sub(r"\s+", " ", text.replace("\u2010", "-").replace("\u2011", "-"))
    text = text.replace("\u2012", "-").replace("\u2013", "-").replace("\u2014", "-")
    if not text:
        return ""

    known = _ACRONYM_DISPLAY.get(text.casefold()) or _ACRONYM_DISPLAY.get(_normalise_key(text))
    if known:
        return known

    def _word(word: str, *, first: bool) -> str:
        if not word:
            return word
        lowered = word.casefold()
        if not first and lowered in _SMALL_WORDS:
            return lowered
        out: list[str] = []
        capitalise = True
        for char in word:
            if char.isalpha():
                out.append(char.upper() if capitalise else char.lower())
                capitalise = False
            else:
                out.append(char)
                # A hyphen starts a new word ("Post-Punk"); an apostrophe does
                # not ("Children's"), and neither does "&" ("Rock & Roll").
                if char in "-/":
                    capitalise = True
        return "".join(out)

    parts: list[str] = []
    for index, token in enumerate(text.split(" ")):
        segments = token.split("-")
        rendered = "-".join(
            _word(segment, first=(index == 0 and seg_index == 0))
            for seg_index, segment in enumerate(segments)
        )
        parts.append(rendered)
    return " ".join(parts)


def _synonym_lookup(config: dict[str, Any]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for raw_key, raw_value in (config.get("synonyms") or {}).items():
        if raw_value is None:
            continue
        key = _normalise_key(raw_key)
        if key:
            lookup[key] = str(raw_value).strip()
    return lookup


def canonical_genre(value: Any, config: dict[str, Any] | None = None, *,
                    _synonyms: dict[str, str] | None = None) -> str:
    """Trim, unify dashes, apply synonyms and Title Case ONE genre value.

    Returns ``""`` for an empty value so callers can filter with a truth test.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.replace("\u2010", "-").replace("\u2011", "-")
    text = text.replace("\u2012", "-").replace("\u2013", "-").replace("\u2014", "-")
    text = " ".join(text.split())
    if config is None and _synonyms is None:
        # Read the shipped synonyms/aliases so a direct call canonically spells
        # "hip hop" as the configured "Hip-Hop" without every caller loading it.
        try:
            from helpers.config_helpers import get_final_genres_config

            config = get_final_genres_config()
        except Exception:  # pragma: no cover - defensive
            config = {}
    synonyms = _synonyms if _synonyms is not None else _synonym_lookup(config or {})
    mapped = synonyms.get(_normalise_key(text))
    if mapped:
        text = mapped
    return title_case_genre(text)


def tag_alias_map(config: dict[str, Any] | None = None) -> dict[str, str | None]:
    """``normalised spelling -> canonical tag (or None to drop)``."""
    aliases: dict[str, str | None] = dict(BASE_TAG_ALIASES)
    order = list((config or {}).get("tag_order") or BASE_TAG_TOKENS)
    for token in order:
        aliases[_normalise_key(token)] = str(token)
    for token in BASE_TAG_TOKENS:
        aliases.setdefault(_normalise_key(token), token)
    for raw_key, raw_value in ((config or {}).get("tag_aliases") or {}).items():
        aliases[_normalise_key(raw_key)] = (
            None if raw_value is None else title_case_genre(raw_value)
        )
    return aliases


def split_tags_and_music(
    values: Iterable[Any],
    *,
    config: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Split raw genre values into ``(music, tags)`` (§2.3).

    ``music`` keeps the caller's order, canonicalised and de-duplicated.
    ``tags`` is canonicalised, de-duplicated, and ordered by ``tag_order``.

    A value the alias table maps to ``None`` is DROPPED entirely — that is the
    ``comedy rock: null`` entry, which is neither a tag nor a music genre worth
    keeping.
    """
    cfg = config or {}
    aliases = tag_alias_map(cfg)
    synonyms = _synonym_lookup(cfg)

    music: list[str] = []
    tags: list[str] = []
    seen_music: set[str] = set()
    seen_tags: set[str] = set()

    for raw in values or []:
        name = str(raw or "").strip()
        if not name:
            continue
        key = _normalise_key(name)
        if not key:
            continue
        if key in aliases:
            target = aliases[key]
            if target is None:
                continue
            canonical = title_case_genre(target)
            tag_key = _normalise_key(canonical)
            if tag_key and tag_key not in seen_tags:
                seen_tags.add(tag_key)
                tags.append(canonical)
            continue
        canonical = canonical_genre(name, cfg, _synonyms=synonyms)
        if not canonical:
            continue
        music_key = _normalise_key(canonical)
        if music_key in seen_music:
            continue
        seen_music.add(music_key)
        music.append(canonical)

    return music, order_tags(tags, cfg)


def order_tags(tags: Iterable[Any], config: dict[str, Any] | None = None) -> list[str]:
    """Deduplicate *tags* and order them by ``genres.tags.order`` (§2.7).

    A tag the configured order does not name keeps its position AFTER the known
    ones, alphabetically — dropping it would lose a marker the playlist builder
    reads, and inventing a position would make the order depend on arrival.
    """
    order = [
        str(token).strip()
        for token in ((config or {}).get("tag_order") or BASE_TAG_TOKENS)
        if str(token).strip()
    ]
    rank = {_normalise_key(token): index for index, token in enumerate(order)}

    unique: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        name = title_case_genre(raw)
        key = _normalise_key(name)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(name)

    unique.sort(
        key=lambda name: (
            rank.get(_normalise_key(name), len(rank)),
            "" if _normalise_key(name) in rank else name.casefold(),
        )
    )
    return unique


# ---------------------------------------------------------------------------
# Generic-parent removal
# ---------------------------------------------------------------------------

def remove_generic_parents(music: Sequence[str]) -> list[str]:
    """Drop a genre that a more specific genre in the SAME list already covers.

    Uses the genre vocabulary's hierarchy and specificity, so
    ``Metal`` beside ``Melodic Death Metal`` becomes just the subgenre, and a
    root is dropped when any more specific genre of its own family is present.
    A genre the vocabulary does not know is always kept: this rule may only
    remove a real redundancy, never an unrecognised value.
    """
    names = [str(name).strip() for name in music or [] if str(name or "").strip()]
    if len(names) < 2:
        return names
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Genre vocabulary unavailable — keeping every genre", error=str(exc))
        return names

    entries = {}
    for name in names:
        try:
            classification = vocab.classify(name)
            entry = vocab.genres.get(str(classification.canonical or ""))
        except Exception:
            entry = None
        entries[name] = entry

    # ⚠️ ROOTS ONLY — this is the "generic parent" rule, not ancestor
    # condensation. ``Heavy Metal`` beside ``Progressive Metal`` is TWO readings
    # of the record and both must survive; only a specificity-0 family ROOT
    # ("Metal" beside "Progressive Metal") is redundant, because it spends a slot
    # restating the family name.
    drop: set[str] = set()
    for name, entry in entries.items():
        if entry is None or entry.specificity != 0:
            continue
        family = entry.family or entry.id
        for other_name, other in entries.items():
            if other_name == name or other is None:
                continue
            if (other.family or other.id) != family:
                continue
            if other.specificity > 0:
                drop.add(name)
                break
    return [name for name in names if name not in drop]


# ---------------------------------------------------------------------------
# Christmas detection
# ---------------------------------------------------------------------------

def christmas_by_title(title: Any = "", album: Any = "") -> bool:
    """Does the title or album name a seasonal recording? (§2, §4.3)"""
    text = f"{title or ''} {album or ''}".strip()
    if not text:
        return False
    return bool(_CHRISTMAS_TITLE_RE.search(text))


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclass
class GenreWriteReport:
    """Counts the specification asks for in §9.

    Written to by this module and by the playlist engine, so one reset covers a
    whole resync/rebuild and one snapshot is the report.
    """

    tracks_rewritten: int = 0
    no_music_genre: int = 0
    christmas_by_title: int = 0
    duplicate_merged: int = 0
    validation_failures: int = 0
    validation_messages: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tracks_rewritten": self.tracks_rewritten,
            "NO_MUSIC_GENRE": self.no_music_genre,
            "CHRISTMAS_BY_TITLE": self.christmas_by_title,
            "DUPLICATE_MERGED": self.duplicate_merged,
            "validation_failures": self.validation_failures,
            "validation_messages": list(self.validation_messages[:50]),
        }


_REPORT_LOCK = threading.Lock()
_REPORT = GenreWriteReport()


def reset_report() -> None:
    """Start a new reporting window."""
    global _REPORT
    with _REPORT_LOCK:
        _REPORT = GenreWriteReport()


def report_snapshot() -> dict[str, Any]:
    """The counts recorded since the last :func:`reset_report`."""
    with _REPORT_LOCK:
        return _REPORT.as_dict()


def _record(**increments: int) -> None:
    with _REPORT_LOCK:
        for key, value in increments.items():
            if key == "validation_message":
                continue
            setattr(_REPORT, key, getattr(_REPORT, key, 0) + int(value or 0))
        message = increments.get("validation_message")
        if message:
            _REPORT.validation_messages.append(str(message))


# ---------------------------------------------------------------------------
# Building the value
# ---------------------------------------------------------------------------

@dataclass
class FinalGenres:
    """The result of §2: the music genres, the tags, and the written value."""

    music: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    no_music_genre: bool = False
    christmas_by_title: bool = False
    separator: str = DEFAULT_GENRE_VALUE_SEPARATOR

    @property
    def value(self) -> str:
        return format_final_genres(self.music, self.tags, separator=self.separator)

    def as_dict(self) -> dict[str, Any]:
        return {
            "music": list(self.music),
            "tags": list(self.tags),
            "value": self.value,
            "violations": list(self.violations),
            "NO_MUSIC_GENRE": self.no_music_genre,
            "CHRISTMAS_BY_TITLE": self.christmas_by_title,
        }


def format_final_genres(
    music: Iterable[Any],
    tags: Iterable[Any],
    *,
    separator: str | None = None,
) -> str:
    """``music + tags`` joined for storage (§2.7). Music always comes first."""
    parts = [str(name).strip() for name in music or [] if str(name or "").strip()]
    parts.extend(str(name).strip() for name in tags or [] if str(name or "").strip())
    return (separator if separator is not None else DEFAULT_GENRE_VALUE_SEPARATOR).join(parts)


def _most_common(values: Iterable[str], limit: int) -> list[str]:
    """The first *limit* values by descending frequency, order preserved for ties."""
    order: list[str] = []
    counts: dict[str, int] = {}
    for value in values:
        key = _normalise_key(value)
        if not key:
            continue
        if key not in counts:
            counts[key] = 0
            order.append(value)
        counts[key] += 1
    ranked = sorted(order, key=lambda v: -counts[_normalise_key(v)])
    return ranked[: max(1, int(limit))]


def _album_fallback(
    album_track_genres: Sequence[Sequence[Any]] | None,
    *,
    config: dict[str, Any],
) -> list[str]:
    """The album's genre, when at least ``album_min_share`` of its tracks agree."""
    rows = [row for row in (album_track_genres or []) if row]
    if not rows:
        return []
    share_needed = float(config["fallback"]["album_min_share"])
    counts: dict[str, int] = {}
    display: dict[str, str] = {}
    for row in rows:
        seen: set[str] = set()
        music, _tags = split_tags_and_music(row, config=config)
        for name in music:
            key = _normalise_key(name)
            if key in seen:
                continue
            seen.add(key)
            counts[key] = counts.get(key, 0) + 1
            display.setdefault(key, name)
    if not counts:
        return []
    needed = share_needed * len(rows)
    qualified = [
        display[key] for key, count in counts.items() if count >= needed
    ]
    if not qualified:
        return []
    # Keep album order stable: frequency first, then the album's own ordering.
    qualified.sort(key=lambda name: (-counts[_normalise_key(name)], name.casefold()))
    return qualified


def _artist_fallback(
    artist_track_genres: Sequence[Sequence[Any]] | None,
    *,
    config: dict[str, Any],
) -> list[str]:
    """The artist's top-N genres across its tracks (§2.5)."""
    rows = [row for row in (artist_track_genres or []) if row]
    if not rows:
        return []
    collected: list[str] = []
    for row in rows:
        music, _tags = split_tags_and_music(row, config=config)
        collected.extend(music)
    return _most_common(collected, int(config["fallback"]["artist_top_n"]))


def build_final_genres(
    candidates: Iterable[Any],
    *,
    title: str = "",
    album: str = "",
    config: dict[str, Any] | None = None,
    album_track_genres: Sequence[Sequence[Any]] | None = None,
    artist_track_genres: Sequence[Sequence[Any]] | None = None,
    record: bool = True,
) -> FinalGenres:
    """Build one track's Final Genres per §2.

    ``candidates`` is every genre value known for the track (its own sources plus
    any markers). When it yields no MUSIC genre the configured fallback runs:
``album`` first (a genre carried by at least ``album_min_share`` of the album's
    tracks), then ``artist`` (the performer's ``artist_top_n`` genres). When both
    are empty the result is recorded as ``NO_MUSIC_GENRE``.
    """
    if config is None:
        try:
            from helpers.config_helpers import get_final_genres_config

            config = get_final_genres_config()
        except Exception:  # pragma: no cover - defensive
            config = {
                "max_genres": 3,
                "remove_generic_parents": True,
                "enforce_on_write": True,
                "tag_order": list(BASE_TAG_TOKENS),
                "tag_aliases": {},
                "fallback": {"order": ["album", "artist"], "album_min_share": 0.5, "artist_top_n": 3},
                "synonyms": {},
            }

    music, tags = split_tags_and_music(candidates, config=config)
    no_music = False

    if not music:
        for step in config["fallback"]["order"]:
            if step == "album":
                music = _album_fallback(album_track_genres, config=config)
            elif step == "artist":
                music = _artist_fallback(artist_track_genres, config=config)
            if music:
                logger.debug(
                    "Final genres took the fallback",
                    source=step, title=title, album=album, genres=music,
                )
                break
        if not music:
            no_music = True
            logger.warning(
                "NO_MUSIC_GENRE",
                title=title, album=album,
                hint="no music genre of its own and neither the album nor the "
                     "artist fallback produced one",
            )

    max_genres = max(1, int(config.get("max_genres") or 3))
    if config.get("remove_generic_parents", True):
        music = remove_generic_parents(music)
    music = music[:max_genres]

    # ⭐ Christmas from the TITLE or ALBUM is added as a tag, and logged — a
    # seasonal track the providers never tagged is still a Christmas track, and
    # silently adding the marker would make the playlist membership unexplainable.
    christmas_title = christmas_by_title(title, album)
    if christmas_title and not any(_normalise_key(tag) == "christmas" for tag in tags):
        tags = order_tags([*tags, "Christmas"], config)
        logger.info(
            "CHRISTMAS_BY_TITLE",
            title=title, album=album,
            hint="seasonal wording in the title/album added the Christmas tag",
        )

    tags = order_tags(tags, config)

    if record:
        _record(
            christmas_by_title=1 if christmas_title else 0,
            no_music_genre=1 if no_music else 0,
        )

    result = FinalGenres(
        music=list(music),
        tags=list(tags),
        no_music_genre=no_music,
        christmas_by_title=christmas_title,
        separator=str(config.get("value_separator") or DEFAULT_GENRE_VALUE_SEPARATOR),
    )
    result.violations = validate_final_genres(result)
    return result


# ---------------------------------------------------------------------------
# Validation (§2.8)
# ---------------------------------------------------------------------------

def validate_final_genres(
    value: "FinalGenres | str | Iterable[Any]",
    *,
    config: dict[str, Any] | None = None,
) -> list[str]:
    """Every way *value* breaks §2, as human-readable violations.

    Checked:
      * more music genres than ``max_genres``;
      * duplicate entries (case-insensitively);
      * a lowercase raw entry ("never raw lowercase");
      * a tag written BEFORE a music genre.

    Accepts the structured :class:`FinalGenres`, a stored string, or a list of
    entries — the write path and the audit read the same rule.
    """
    if config is None:
        try:
            from helpers.config_helpers import get_final_genres_config

            config = get_final_genres_config()
        except Exception:  # pragma: no cover - defensive
            config = {"max_genres": 3, "tag_order": list(BASE_TAG_TOKENS)}

    if isinstance(value, FinalGenres):
        music = list(value.music)
        tags = list(value.tags)
        entries = [*music, *tags]
    else:
        if isinstance(value, str):
            # ⚠️ ONE SEPARATOR PER VALUE, NEVER BOTH. A stored value is written
            # with exactly one separator (``, `` or ``; ``), and a genre name
            # contains neither — so choosing the separator the value actually
            # uses cannot tear a name apart. Splitting on both in sequence would
            # re-split the parts and report phantom duplicates.
            separator = ";" if ";" in value else ","
            entries = [part.strip() for part in value.split(separator) if part.strip()]
        else:
            entries = [str(part).strip() for part in value or [] if str(part or "").strip()]
        aliases = tag_alias_map(config)
        music, tags = [], []
        for entry in entries:
            if _normalise_key(entry) in aliases:
                tags.append(entry)
            else:
                music.append(entry)

    violations: list[str] = []
    max_genres = max(1, int(config.get("max_genres") or 3))
    if len(music) > max_genres:
        violations.append(
            f"{len(music)} music genres exceeds the maximum of {max_genres}"
        )

    seen: dict[str, int] = {}
    for entry in entries:
        key = _normalise_key(entry)
        seen[key] = seen.get(key, 0) + 1
    duplicates = sorted(key for key, count in seen.items() if count > 1)
    if duplicates:
        violations.append(f"duplicate entries: {', '.join(duplicates)}")

    lowered = [entry for entry in entries if entry[:1].islower()]
    if lowered:
        violations.append(f"lowercase entries: {', '.join(lowered)}")

    if entries:
        first_tag_index = next(
            (index for index, entry in enumerate(entries) if _normalise_key(entry) in tag_alias_map(config)),
            None,
        )
        if first_tag_index is not None:
            if any(
                _normalise_key(entry) not in tag_alias_map(config)
                for entry in entries[first_tag_index:]
            ):
                violations.append("a tag is written before a music genre")

    return violations


def enforce_final_genres(
    result: FinalGenres,
    *,
    config: dict[str, Any] | None = None,
) -> str:
    """Validate and return the value to WRITE, or ``""`` when it must not be.

    With ``genres.selection.enforce_on_write`` the write FAILS (returns ``""``)
    and the violation is logged with the track; otherwise the value is stored
    but the violation is still recorded. §2: "Never silently persist."
    """
    if config is None:
        try:
            from helpers.config_helpers import get_final_genres_config

            config = get_final_genres_config()
        except Exception:  # pragma: no cover - defensive
            config = {"enforce_on_write": True}

    if not result.violations:
        return result.value

    message = "; ".join(result.violations)
    _record(validation_failures=1, validation_message=message)
    logger.warning(
        "Final genre validation failed",
        violations=result.violations,
        music=result.music, tags=result.tags,
        enforced=bool(config.get("enforce_on_write", True)),
    )
    if config.get("enforce_on_write", True):
        return ""
    return result.value


def final_genre_value(
    candidates: Iterable[Any],
    *,
    title: str = "",
    album: str = "",
    config: dict[str, Any] | None = None,
    album_track_genres: Sequence[Sequence[Any]] | None = None,
    artist_track_genres: Sequence[Sequence[Any]] | None = None,
) -> str:
    """Build + validate + format in one call — the WRITE-PATH entry point.

    Returns the string to persist, or ``""`` when ``enforce_on_write`` rejected
    it. Every writer (scan, resync, raw pass-through helpers) uses this so the
    stored value cannot depend on which one ran.
    """
    result = build_final_genres(
        candidates,
        title=title,
        album=album,
        config=config,
        album_track_genres=album_track_genres,
        artist_track_genres=artist_track_genres,
    )
    return enforce_final_genres(result, config=config)


def music_genres_of(value: Any) -> list[str]:
    """The MUSIC genres in a stored Final Genre value (tags removed).

    ⚠️ CONFIG-FREE ON PURPOSE. This runs once per track in a playlist rebuild
    (tens of thousands of times), and the STORED value is already canonical, so
    the base tag table is the whole question — loading the config here would cost
    a config read per row and could re-map a tag on read.
    """
    music, _tags = split_tags_and_music(
        [part for part in re.split(r"[;,]", str(value or "")) if part.strip()],
        config={},
    )
    return music


def tags_of(value: Any) -> list[str]:
    """The TAGS in a stored Final Genre value (config-free, see above)."""
    _music, tags = split_tags_and_music(
        [part for part in re.split(r"[;,]", str(value or "")) if part.strip()],
        config={},
    )
    return tags
