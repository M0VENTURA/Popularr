"""
Canonical normalization for titles, artists, albums, and filenames.

✅ SINGLE SOURCE OF TRUTH
✅ No matching or business logic
✅ Used by queue, matching, enrichment, metadata
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

from helpers.config_helpers import get_queue_matching_config_v2


# =============================================================================
# UNICODE PUNCTUATION EQUIVALENTS
# =============================================================================

UNICODE_PUNCT_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",  # ‘’‚‛
    "\u201c": '"', "\u201d": '"', "\u2032": "'", "\u2033": '"',  # “”′″
    "\u2010": "-", "\u2011": "-", "\u2012": "-",  # ‐ ‑ ‒ (MusicBrainz hyphenates with U+2010)
    "\u2013": "-", "\u2014": "-", "\u2015": "-",  # – — ―
    "\u00a0": " ",  # non-breaking space
})


def normalize_unicode_punctuation(value: str) -> str:
    """Convert smart quotes, primes, dashes and NBSP to ASCII equivalents."""
    if not value:
        return value
    return value.translate(UNICODE_PUNCT_MAP)


# =============================================================================
# CORE NORMALIZATION
# =============================================================================

def clean_title(
    value: str,
    *,
    remove_brackets: bool = True,
    remove_single_release: bool = True,
    remove_remaster: bool = True,
) -> str:
    """Shared title cleanup pipeline."""
    if not value:
        return ""

    # Make an unbracketed trailing edition marker equivalent to its bracketed
    # form BEFORE ``remove_brackets`` runs. Without this the marker is invisible
    # to the strip and survives into the key: "X (Version)" keyed as "x" while
    # "X Version" keyed as "x version", so one album produced two identities.
    value = bracket_trailing_edition_marker(value)

    if remove_brackets:
        value = strip_parentheses(value, full=True)

    if remove_single_release:
        value = strip_single_release_suffix(value)

    if remove_remaster:
        value = strip_remaster_suffix(value)

    return value.strip()


def normalize_isrc(value: Any) -> str:
    """Normalize an ISRC / ISRC-list to a bare 12-char code (uppercased).

    Handles every wrapper a tag source or a TEXT column can put round a code:

    * a bare code — ``USRC17607839``;
    * the hyphenated human form — ``US-RC1-76-07839``;
    * a slash/comma/space separated list — ``A/B``, ``A, B``;
    * a wrapper — ``{A}``, ``["A"]``, ``['A']``, ``["A", "B"]``.

    ⚠️ THE BRACKETED-STRING FORM WAS BROKEN. The list/tuple/set branch below
    unpacks a real Python list, but a value that is already the STRING
    ``'["USRC17607840"]'`` fell through every delimiter in the split (there is no
    comma, slash or space in it), failed the 12-char match on the quotes and
    brackets, and was returned UNCHANGED by the final fallback. That is not a
    hypothetical input: it is exactly what a ``tracks.isrc`` TEXT column holds for
    a row that has never been through a scan, and it is what
    ``str()``-ing a tag list produced in the first place.

    So the string is compacted to alphanumerics BEFORE the code is searched for.
    That removes every wrapper at once — brackets, quotes, braces, slashes,
    spaces and the hyphens of the human form — which is why the hyphenated form
    now normalises too, rather than surviving as junk.

    The first valid code wins, which is the documented contract for a list.
    """
    if value is None:
        return ""

    if isinstance(value, (list, tuple, set)):
        for item in value:
            code = normalize_isrc(item)
            if code:
                return code
        return ""

    raw = str(value)
    # Compact to alphanumerics: strips brackets, quotes, braces, slashes, spaces
    # and hyphens in one pass, so the 12-char search below sees only the code(s).
    compact = re.sub(r"[^0-9A-Za-z]+", "", raw).upper()
    if not compact:
        return ""
    match = re.search(r"[A-Z]{2}[0-9A-Z]{3}[0-9]{7}", compact)
    if match:
        return match.group(0)
    # Nothing that looks like an ISRC: return the compacted uppercase form, which
    # is what an unrecognised value used to become (minus its wrappers).
    return compact


#: ⚠️ LOOK-ALIKE CHARACTERS THAT MAKE A NAME UNMATCHABLE.
#:
#: Reported from the discard list: *"Wrong artist — the file is credited to
#: 'KoЯn'"*. ``normalize_string`` lowercases and strips diacritics, but ``Я``
#: (U+042F, Cyrillic Capital Letter Ya) is a LETTER, not an accent, so it
#: survived — ``"KoЯn"`` normalised to ``"koяn"`` while ``"Korn"`` gave
#: ``"korn"``. ``_simple_similarity`` scored that 0.0 and the download was
#: deleted as a wrong artist, even though it was exactly the requested track.
#:
#: Deliberately a SHORT, curated map of characters that are visually identical
#: to a Latin letter and are commonly used as stylisation in band names. It is
#: NOT a general transliteration: mapping real Cyrillic/Greek text to Latin would
#: make genuinely different names collide, which is worse than a missed match.
#: Only applied when the character sits in an otherwise-Latin string (see
#: ``fold_confusables``).
_CONFUSABLE_CHARS = str.maketrans({
    "\u042f": "R",  # Я CYRILLIC CAPITAL LETTER YA
    "\u044f": "r",  # я CYRILLIC SMALL LETTER YA
    "\u0410": "A", "\u0430": "a",  # А а
    "\u0412": "B", "\u0432": "b",  # В в
    "\u0415": "E", "\u0435": "e",  # Е е
    "\u041a": "K", "\u043a": "k",  # К к
    "\u041c": "M", "\u043c": "m",  # М м
    "\u041d": "H", "\u043d": "h",  # Н н
    "\u041e": "O", "\u043e": "o",  # О о
    "\u0420": "P", "\u0440": "p",  # Р р
    "\u0421": "C", "\u0441": "c",  # С с
    "\u0422": "T", "\u0442": "t",  # Т т
    "\u0425": "X", "\u0445": "x",  # Х х
    "\u0406": "I", "\u0456": "i",  # І і
    "\u0391": "A", "\u03b1": "a",  # Α α
    "\u039f": "O", "\u03bf": "o",  # Ο ο
    "\u03a1": "P", "\u03c1": "p",  # Ρ ρ
    "\u03a5": "Y", "\u03c5": "u",  # Υ υ
    "\u017f": "s",  # ſ LATIN SMALL LETTER LONG S
    "\u0131": "i",  # ı DOTLESS I
})

#: True when the string is predominantly Latin script. A Cyrillic or Greek TITLE
#: must not be folded — only a Latin name wearing a look-alike letter.
_LATIN_MOSTLY_RE = re.compile(r"[A-Za-z]")


def fold_confusables(value: str) -> str:
    """Fold Latin-look-alike letters in an otherwise-Latin string.

    ``"KoЯn"`` → ``"Korn"``. Only applied when the string already contains Latin
    letters: a genuinely Cyrillic or Greek name ("Кино", "Σαββόπουλος") is left
    alone, because folding it would collide it with unrelated Latin names.
    """
    if not value:
        return ""
    text = str(value)
    if not _LATIN_MOSTLY_RE.search(text):
        return text
    return text.translate(_CONFUSABLE_CHARS)


def strip_diacritics(value: str) -> str:
    """Fold accented characters to their ASCII base letters.

    ``"Lïve"`` → ``"Live"``, ``"Motörhead"`` → ``"Motorhead"``, ``"Björk"`` →
    ``"Bjork"``.

    Providers require the caller to supply the *canonical* spelling.  Last.fm
    keys ``Lïve`` under ``Live``, MusicBrainz credits ``Motörhead`` as
    ``Motörhead`` but Last.fm's catalogue holds ``Motorhead``, and so on — so a
    lookup that passes the accented library spelling through verbatim can miss
    the real global row entirely and fall back to whatever near-empty local
    object the provider returns.  Folding before comparing (and as an extra
    lookup candidate) is what lets the accented and unaccented spellings reach
    the same data.

    Casing and punctuation are left untouched — this only removes combining
    marks, so it is safe to apply ahead of any other comparison.  Callers that
    also want case/punctuation folding should run ``normalize_string`` after.
    """
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def normalize_string(value: str) -> str:
    """Canonical normalization: lowercase, remove accents, remove punctuation, collapse whitespace."""
    if not value:
        return ""

    value = value.lower().strip()
    # Fold Latin look-alikes BEFORE anything else, so "KoЯn" and "Korn" reach the
    # same key. Lowercased first, which is why the map only needs the small
    # (post-lower) forms to be reachable — but both cases are listed above.
    value = fold_confusables(value)
    value = normalize_unicode_punctuation(value)

    value = strip_diacritics(value)

    value = re.sub(r"[^\w\s]", " ", value)

    return re.sub(r"\s+", " ", value).strip()


def normalize_filename(value: str) -> str:
    """Normalize filenames for matching: remove extension, normalize text."""
    if not value:
        return ""

    value = re.sub(r"\.[a-z0-9]{2,5}$", "", value, flags=re.IGNORECASE)
    return normalize_string(value)


def normalize_the_prefix(name: str) -> str:
    """Transform artist or playlist names starting with 'The ' to 'Name, The'.

    Example:
        'The Offspring' -> 'Offspring, The'
        'The Rasmus' -> 'Rasmus, The'
        'A Perfect Circle' -> 'A Perfect Circle' (unchanged)

    ⚠️ THIS IS THE SORT FORM, and it is the WRONG one for a playlist name. It is
    kept because existing playlists are stored with it (see
    ``essential_display_artist_name`` for the naming the Essential builder uses).
    """
    cleaned = str(name or "").strip()
    if cleaned.lower().startswith("the "):
        base_name = cleaned[4:].strip()
        if base_name:
            return f"{base_name}, The"
    return cleaned


def essential_display_artist_name(name: str) -> str:
    """The artist name to put in a USER-FACING playlist name.

    ⚠️ NOT ``normalize_the_prefix``. Reported on the Essential Collections:

        "Anix, The", "Cardigans, The", "Pretty Reckless, The"

    ...while the library (and Navidrome) show "The Anix", "The Cardigans",
    "The Pretty Reckless". The playlist name was being built from the SORT form,
    so the collection did not match the artist anywhere the user looks for it —
    and the same artist could then appear twice, once under each spelling.

    The display name is what the artist is actually called: "The Superjesus"
    stays "The Superjesus", never "Superjesus, The". An inverted sort form that
    reached a playlist name is restored to the natural "The ..." form, and
    Unicode hyphens/apostrophes/NBSP are folded to ASCII so one act cannot
    split into two playlist names.
    """
    text = normalize_unicode_punctuation(str(name or "")).strip()
    text = re.sub(r"\s+", " ", text)
    inverted = re.fullmatch(r"(.+?),\s*the", text, flags=re.IGNORECASE)
    if inverted:
        base = inverted.group(1).strip()
        if base:
            text = f"The {base}"
    return text


def essential_artist_key(name: str) -> str:
    """Identity key for duplicate detection ("The Anix" == "Anix, The" == "Anix").

    A leading "The " is NOT part of the identity: libraries and providers
    disagree about whether it belongs in the stored name, and leaving it in the
    key gave one act two Essential Collections (and a bogus "The - Essential
    Collection"). Unicode dashes and curly apostrophes are folded before the key
    is built, so "blink‐182" == "blink-182" and "Leaves’ Eyes" == "Leaves' Eyes".
    """
    text = essential_display_artist_name(name)
    text = text.casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text.startswith("the "):
        remainder = text[4:].strip()
        if remainder:
            text = remainder
    return text


# =============================================================================
# GENERIC CLEANING HELPERS
# =============================================================================

def strip_parentheses(value: str, full: bool = False) -> str:
    """Remove parentheses. full=True removes all bracket sections, full=False removes trailing only."""
    if not value:
        return ""

    if full:
        return re.sub(r"\s*\([^)]*\)", "", value).strip()

    return re.sub(r"\s*\([^)]*\)\s*$", "", value).strip()


def strip_brackets(value: str) -> str:
    """Remove both () and [] — useful for filenames."""
    return re.sub(r"(\(.*?\)|\[.*?\])", "", value or "").strip()


FEAT_SUFFIX_RE = re.compile(
    r"""
    \s+
    (?:\[|\()?\s*
    (?:feat\.?|ft\.?|featuring|with|w/|&|and)
    \s+
    [^\]\)\[]*
    (?:\]|\)|$)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def strip_featured_artist(value: str) -> str:
    if not value:
        return ""
    return FEAT_SUFFIX_RE.sub("", value).strip()


# A GUEST credit only: feat./ft./featuring. Deliberately EXCLUDES "with", "w/",
# "&" and "and", which ``strip_featured_artist`` keeps for the artist field
# because "X & Y" genuinely credits two artists.
#
# This exists for the duplicate-artist check, where the permissive version is
# UNSAFE: the UI's merge action rewrites every track of the variant it is given
# to the canonical name, so collapsing "Simon & Garfunkel" onto "Simon" would
# offer the user a one-click merge that DELETES the second credited artist.
# Collapsing only guest credits cannot do that — "Powerwolf feat. X" is the same
# act as "Powerwolf", whereas "A & B" is not "A".
#
# ⚠️ ``\s+`` before the marker, NOT ``\s*``. A credit always has whitespace
# around it, and allowing ZERO immediately before let the marker form ACROSS a
# word boundary: "Nothing Le[ft] to Lose" matched AT the "ft", so the title
# became "Nothing Le" and the rest was moved onto the artist as a guest. Every
# word ending in "ft" was affected — "Gi[ft] Horse", "Le[ft] Behind",
# "So[ft] & Wet". Its two siblings below (FEAT_SUFFIX_RE and
# TITLE_FEAT_SUFFIX_RE) already required ``\s+``; this one and
# TITLE_FEATURED_CREDIT_RE were the odd ones out.
GUEST_CREDIT_SUFFIX_RE = re.compile(
    r"\s+(?:\[|\()?\s*(?:feat\.?|ft\.?|featuring)\s+[^\]\)]*?(?:\]|\))?\s*$",
    re.IGNORECASE,
)


def strip_guest_credit(value: str) -> str:
    """Remove only a trailing guest credit (``feat.``/``ft.``/``featuring``).

    ⚠️ The ``or text`` below is UNREACHABLE by construction, and is kept as
    defence-in-depth rather than because it fires. ``text`` is ``.strip()``ed
    first, so it cannot begin with whitespace, and the pattern now requires a
    leading ``\\s+`` — so the match can never start at index 0 and the sub can
    never empty the string. Verified by search: 22,616 generated inputs, zero
    where the sub produced "". (Before the ``\\s+`` anchor was added it WAS
    reachable, which is where the guard came from.)

    It is kept because the failure it prevents — losing a name entirely — is
    silent and severe, and a future loosening of the pattern is exactly the
    change that would make it reachable again.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    cleaned = GUEST_CREDIT_SUFFIX_RE.sub("", text).strip()
    return cleaned or text


TITLE_FEAT_SUFFIX_RE = re.compile(
    r"""
    \s+
    (?:\[|\()?\s*
    (?:feat\.?|ft\.?|featuring)
    \s+
    [^\]\)\[]*
    (?:\]|\)|$)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def strip_featured_guest_suffix(value: str) -> str:
    """Strip a trailing featured-guest credit from a TITLE."""
    if not value:
        return value
    cleaned = TITLE_FEAT_SUFFIX_RE.sub("", value).strip()
    return cleaned or value


# =============================================================================
# SUFFIX STRIPPING
# =============================================================================

SINGLE_RELEASE_SUFFIX_RE = re.compile(
    r"\s*\(\s*(?:radio\s+(?:edit|mix|version)|single\s+(?:version|edit|mix)|album\s+version)\s*\)\s*$",
    re.IGNORECASE,
)

REMASTER_SUFFIX_RE = re.compile(
    # "Remastered", "Remastered 2026", "2026 Remaster", "Remastered Version"
    # and the bracketed/dashed forms of each. The trailing ``version`` is
    # optional and common in the wild ("Song (Remastered Version)") while
    # being invisible to the previous pattern, which silently left the marker
    # in place.
    r"\s*(?:-|\(|\[)?\s*(?:\d{4}\s*)?remaster(?:ed)?(?:\s*\d{4})?(?:\s+version)?\s*(?:\)|\])?\s*$",
    re.IGNORECASE,
)

#: The remaster WORD, wherever it appears inside a title.
REMASTER_MARKER_RE = re.compile(r"\bremaster(?:ed)?\b", re.IGNORECASE)

#: Mastering/reissue markers the STRIPPER acts on. Broader than
#: ``REMASTER_MARKER_RE`` so the "Mastered for iTunes" spelling is covered.
_MASTERING_MARKER_RE = re.compile(
    r"\bremaster(?:ed)?\b|\bmastered\s+for\s+itunes\b", re.IGNORECASE
)

#: Any bracketed qualifier group (used to remove ALL remaster annotations,
#: including one that sits before a later protected qualifier, e.g.
#: ``Song (2011 Remaster) (Live)``).
_QUALIFIER_GROUP_RE = re.compile(r"([(\[])([^)\]]*?)([)\]])")

#: The separator inside a compound qualifier: "radio edit / remastered 2024".
#: Commas are deliberately NOT separators: they are common inside a real venue
#: annotation ("Live at Wembley, London") and the single-part cleanup already
#: removes the mastering half from "radio edit, remastered 2024".
_QUALIFIER_PART_SEPARATOR_RE = re.compile(r"\s*/\s*")

#: Protected version descriptors. These name a DIFFERENT performance / mix /
#: arrangement, so a remaster strip must never remove them.
#:
#: Kept here (rather than in a second popularity-only table) because the
#: remaster stripper itself needs to know whether a leftover is meaningful.
_PROTECTED_VERSION_PATTERNS: dict[str, str] = {
    "live": r"\blive\b",
    "acoustic": r"\b(?:acoustic|unplugged|stripped)\b",
    "demo": r"\bdemo\b",
    "remix": r"\b(?:remix|remixed|mix|club mix|extended(?:\s+mix)?|dub mix|rework|bootleg)\b",
    "edit": r"\b(?:radio edit|single edit|extended edit|edit)\b",
    "instrumental": r"\binstrumental\b",
    "karaoke": r"\bkaraoke\b",
    "orchestral": r"\b(?:orchestral|orchestra|symphonic)\b",
    "strings": r"\bstrings\s+(?:version|arrangement)\b",
    "rerecording": r"\bre[- ]?record(?:ed|ing)\b",
    "session": r"\b(?:session|rehearsal|jam[- ]along)\b",
    "alternate": r"\b(?:alternate take|alternative take|alternate|alternative|take\s+\d+)\b",
    "piano": r"\bpiano version\b",
    "cover": r"\bcover\b",
}
_PROTECTED_VERSION_RES = {
    key: re.compile(pattern, re.IGNORECASE)
    for key, pattern in _PROTECTED_VERSION_PATTERNS.items()
}

#: Title annotations only: bracketed text or a dash suffix. Used so a song
#: literally titled "Live and Let Die" is not mistaken for a live version.
_TITLE_ANNOTATION_RE = re.compile(r"[\[(]([^\])]+)[\])]|\s+[-\u2013\u2014]\s+(.+)$")


def _protected_version_tokens_in_text(text: str) -> frozenset[str]:
    value = str(text or "")
    if not value:
        return frozenset()
    return frozenset(
        key for key, pattern in _PROTECTED_VERSION_RES.items() if pattern.search(value)
    )


def protected_version_tokens(title: str) -> frozenset[str]:
    """Protected version descriptors present in a title's annotations.

    Only bracketed / dash-suffixed annotations are inspected. A song called
    "Live and Let Die" therefore yields no tokens, while
    "Song (Live - 2011 Remaster)" yields ``{"live"}``.
    """
    annotations = " ".join(
        (match.group(1) or match.group(2) or "")
        for match in _TITLE_ANNOTATION_RE.finditer(str(title or ""))
    )
    return _protected_version_tokens_in_text(annotations)


def version_tokens_in_descriptor(text: str) -> frozenset[str]:
    """Protected version descriptors in ALREADY-EXTRACTED annotation text.

    Use this for a qualifier body ("Live at Wembley") that no longer carries
    its brackets; :func:`protected_version_tokens` inspects a full title.
    """
    return _protected_version_tokens_in_text(text)


#: Mastering/reissue wording. Deliberately requires a remaster/mastering word:
#: "Deluxe Edition" alone is NOT a mastering pass and must survive.
_MASTERING_PHRASE_SOURCE = r"""
    (?:(?:19|20)\d{2}\s+)?
    (?:
        (?:digital(?:ly)?|deluxe|expanded|edition|special|anniversary|
           collector'?s|collectors|limited|reissue|repress)\s+
    )*
    (?: remaster(?:ed)? | mastered\s+for\s+itunes )
    (?:\s+(?:version|edition))?
    (?:\s+(?:19|20)\d{2})?
"""
_MASTERING_PHRASE_RE = re.compile(
    _MASTERING_PHRASE_SOURCE, re.IGNORECASE | re.VERBOSE
)
_TRAILING_MASTERING_RE = re.compile(
    r"\s+" + _MASTERING_PHRASE_SOURCE + r"\s*$",
    re.IGNORECASE | re.VERBOSE,
)


def _strip_mastering_words(text: str) -> str:
    value = _MASTERING_PHRASE_RE.sub("", str(text or ""))
    value = re.sub(r"\s+", " ", value)
    return value.strip(" ,;/-").strip()


def has_remaster_marker(title: str) -> bool:
    """True when a title carries a remaster qualifier.

    A remaster is a mastering-engineering pass on the SAME performance, so the
    marker says "this edition of the studio recording" — NOT "a different
    recording". That is why it must never be treated as a live/acoustic/remix
    variant, and why the popularity pipeline resolves a remastered track to the
    canonical studio recording.
    """
    return bool(REMASTER_MARKER_RE.search(str(title or "")))


def has_mastering_marker(title: str) -> bool:
    """True for remaster OR the "Mastered for iTunes" spelling.

    ``has_remaster_marker`` stays narrow for callers that specifically mean a
    remaster; popularity fallback uses this broader predicate so the
    "mastered for iTunes" mastering pass is also safe to strip.
    """
    return bool(_MASTERING_MARKER_RE.search(str(title or "")))


def strip_remaster_qualifier(title: str) -> str:
    """Strip ONLY mastering/reissue wording, keeping genuine version identity.

    A compound qualifier names TWO things at once — the variant AND the
    mastering pass — and only the second half is a remaster:

        "Higher (radio edit / remastered 2024)"  ->  "Higher (radio edit)"
        "Song (Live - 2011 Remaster)"            ->  "Song (Live)"
        "Song (Acoustic Version - Remastered)"   ->  "Song (Acoustic Version)"

    A qualifier that is ONLY mastering/reissue metadata is dropped entirely:

        "Higher (remastered 2024)"        -> "Higher"
        "Higher (Deluxe Remaster)"        -> "Higher"
        "Higher (Digital Remaster)"       -> "Higher"
        "Higher - 2024 Remaster"          -> "Higher"

    ⭐ The protected half is load-bearing. Stripping the whole bracket would
    lose "radio edit" / "Live" / "Acoustic", which name a DIFFERENT
    performance that must stay separated. Conversely, leaving "Deluxe" or
    "Digital" behind would stop the track resolving to its canonical
    popularity entity even though those words describe the same performance.
    """
    value = str(title or "").strip()
    if not value:
        return ""

    def _replace_group(match: re.Match[str]) -> str:
        opener, inner, closer = match.group(1), match.group(2), match.group(3)
        if not _MASTERING_MARKER_RE.search(inner):
            return match.group(0)
        kept = _strip_remaster_from_qualifier(inner)
        return f"{opener}{kept}{closer}" if kept else ""

    # Process EVERY bracket group, so "(2011 Remaster) (Live)" becomes "(Live)".
    value = _QUALIFIER_GROUP_RE.sub(_replace_group, value)
    value = re.sub(r"\s{2,}", " ", value).strip()

    # An unbracketed trailing form: "Song - 2024 Remaster", "Song Digital Remaster".
    dash = re.search(r"\s*[-\u2013\u2014]\s*(.+)$", value)
    if dash and _MASTERING_MARKER_RE.search(dash.group(1)):
        head = value[: dash.start()].rstrip()
        kept = _strip_remaster_from_qualifier(dash.group(1))
        return f"{head} - {kept}".strip() if kept else (head or value)

    trailing = _TRAILING_MASTERING_RE.search(value)
    if trailing:
        return value[: trailing.start()].strip() or value

    # Legacy fallback for a trailing marker the phrase regex did not cover.
    return REMASTER_SUFFIX_RE.sub("", value).strip() or value


def _strip_remaster_from_qualifier(inner: str) -> str:
    """The qualifier's text with mastering wording removed.

    A compound qualifier is split on ``/``; parts carrying a mastering marker
    are cleaned and kept only when what remains names a protected version.
    A single part is cleaned the same way. This is what makes
    "Live - 2011 Remaster" survive as "Live" while "Deluxe Remastered 2011"
    disappears.
    """
    parts = [p for p in _QUALIFIER_PART_SEPARATOR_RE.split(inner or "") if p.strip()]
    if len(parts) > 1:
        kept: list[str] = []
        for part in parts:
            if not _MASTERING_MARKER_RE.search(part):
                kept.append(part.strip())
                continue
            cleaned = _strip_mastering_words(part)
            if cleaned and _protected_version_tokens_in_text(cleaned):
                kept.append(cleaned)
        return " / ".join(kept)

    cleaned = _strip_mastering_words(inner or "")
    if cleaned and _protected_version_tokens_in_text(cleaned):
        return cleaned
    return ""


def strip_single_release_suffix(value: str) -> str:
    return SINGLE_RELEASE_SUFFIX_RE.sub("", value or "").strip()


# =============================================================================
# VERSION / COVER MARKERS IN TITLES
# =============================================================================
#
# ⭐ WHY. The album-page comparison and the Lookup MBID review compare a
# library title against MusicBrainz's title and report any difference as a
# change. But a title may carry a marker that describes a PERFORMANCE VARIANT
# rather than different wording — "(Live)", "(Acoustic)", "(Remix)", or the
# app's own "(Artist Cover)" annotation that the cover detector writes onto a
# track. Reporting those as "the title changed" asks the user to overwrite
# information the metadata model ALREADY stores in dedicated columns
# (``is_live`` / ``is_acoustic`` / ``is_remix`` / ``is_cover``), so the review
# fills with bars that save nothing useful.
#
# ⚠️ THE MARKER IS INTENTIONALLY DETECTED ON **EITHER** SIDE, and that is a
# deliberate trade-off, not an oversight. The app CANNOT tell which take a file
# actually holds: a library "Song (Live)" against an MB release titled "Song"
# is either (a) the same recording, mis-tagged with the marker, or (b) a live
# take matched against a studio release. Deciding (b) would need audio
# evidence the comparison does not have, and the alternative — reporting the
# difference only when the ``is_live`` FLAG is already set — silently depends on
# a prior scan having run, so the same data would be reported or ignored
# depending on scan history. The user chose this behaviour explicitly.
#
# ⚠️ SCOPE IS A REAL TRADE-OFF: a genuine recording substitution whose titles
# differ ONLY by such a marker is no longer flagged. That is a deliberate
# suppress-the-marker-not-the-recording rule. Wording differences are still
# always flagged (see the tests), so this cannot silence a real rename.
#
# The bracketed forms are matched case-insensitively and tolerate the
# qualifiers seen in the wild: "(Live)", "(Recorded Live)", "(Live at Leeds)",
# "(Stripped Acoustic)", "(Artist Cover)", "(Single Edit)".
#
# ⭐ "EDIT" IS THE SAME KIND OF MARKER. MusicBrainz routinely titles a release's
# track "Song (single edit)" / "Song (edit)" while the library holds the plain
# title (or vice versa). Reporting that as a rename asked the user to overwrite
# a title with a release-specific qualifier — the reported "tracks with edit or
# single edit are not matching the main release". It is a SOFT marker in the
# same sense as the popularity matcher's ``{"version", "edit", "radio"}``: it
# may be absent from either side without making the two titles different songs.
# The word-boundary match keeps words that merely CONTAIN it ("Edited",
# "Edition") out of the rule.
_VERSION_MARKER_RE = re.compile(
    r"""
    [\(\[]                                  # opening bracket
    [^)\]]*                                 # optional qualifier, e.g. "Recorded"
    \b(?:
        live | acoustic | unplugged | remix | remixed | demo |
        instrumental | orchestral | karaoke | tribute | edit
    )\b
    [^)\]]*                                 # optional qualifier, e.g. "at Leeds"
    [\)\]]                                  # closing bracket
    """,
    re.IGNORECASE | re.VERBOSE,
)

# An unparenthesised trailing marker: "Song - Live", "Song – Live", "Song Live".
# Anchored to the END so "Live and Let Die" is untouched, and the separator is
# required so "Song Live" (a title) is not mistaken for a bare word.
#
# ⚠️ A DASH-FORM MARKER MAY CARRY A VENUE/DATE: a file titled
# "Sugar - Live at Irving Plaza, NYC, NY - January 1999" against MusicBrainz's
# "Sugar (live at Irving Plaza, NYC, NY – January 1999)". The parenthesised
# regex already removed the MB side; without the trailing qualifier here the two
# keys differed and the same album showed a permanent title correction.
_TRAILING_VERSION_MARKER_RE = re.compile(
    r"(?:\s*[-–—]\s*|\s+)(?:" + "|".join(
        ("live", "acoustic", "unplugged", "remix", "remixed")
    ) + r")(?:\s+(?:at|in|from|on)\s+.+)?\s*$",
    re.IGNORECASE,
)

# The cover detector writes "(Original Artist Cover)" / "(Artist Cover)".
_COVER_ANNOTATION_RE = re.compile(r"[\(\[]\s*[^)\]]*?\bcover\b[^)\]]*?[\)\]]", re.IGNORECASE)


def has_version_marker(title: str) -> bool:
    """True when a title carries a version/performance or cover marker.

    Detects bracketed markers ("(Live)", "(Recorded Live)", "(Acoustic)",
    "(Remix)", "(Single Edit)", "(Artist Cover)") and trailing unparenthesised
    ones ("Song - Live").
    """
    text = str(title or "").strip()
    if not text:
        return False
    return bool(
        _VERSION_MARKER_RE.search(text)
        or _COVER_ANNOTATION_RE.search(text)
        or _TRAILING_VERSION_MARKER_RE.search(text)
    )


def normalize_title_for_compare(title: str) -> str:
    """Comparison key that IGNORES version/cover markers.

    Used by the metadata comparison so a marker describing a performance
    variant is not reported as a title change. Markers are REMOVED (not just
    detected) so ``"Song (Live)"`` and ``"Song"`` produce the same key, and a
    genuine wording difference still differs.
    """
    text = _COVER_ANNOTATION_RE.sub(" ", str(title or ""))
    text = _VERSION_MARKER_RE.sub(" ", text)
    text = _TRAILING_VERSION_MARKER_RE.sub("", text)
    return normalize_string(text)


def has_cover_marker(title: str) -> bool:
    """True when a title carries a bracketed COVER annotation.

    Matches the forms the cover detector writes — ``(Artist Cover)``,
    ``(Original Artist Cover)``, ``(Nirvana Cover)`` — and the tagger spelling
    seen in the wild, ``(Cover Version)``.

    Unlike ``has_version_marker`` this looks ONLY for a cover claim. ``(Live)``
    and ``(Acoustic)`` describe a performance variant that the metadata model
    keeps in ``is_live`` / ``is_acoustic``; a cover claim asserts WHO
    performed the recording, which is exactly what the work relationship
    fetched during an MBID lookup can confirm or refute.
    """
    return bool(_COVER_ANNOTATION_RE.search(str(title or "")))


def strip_credited_artist_prefix(artist: Any, title: Any) -> str | None:
    """Remove a leading ``"<credited artist> - "`` from *title*, else ``None``.

    ``"Orpheus Omega / Triple Kill"`` + ``"Triple Kill - Stacy's Mom"``
    -> ``"Stacy's Mom"``.

    ⚠️ WHY THIS IS SHARED. A split/covers release often writes the performer
    into the track TITLE as well as the artist column. The queue cleaner has
    always normalised that form, but the MusicBrainz Compare matched with the
    raw title — so ``"Trike Kill - Sk8er Boi"`` did not equal MB's ``"Sk8r Boi"``,
    the name match missed, and the position fallback paired the file with
    whatever the release put at that number. One rule, used by both.

    ⚠️ Only a WHOLE credited artist is removed, only from the FRONT, and only
    when the tail still has content. That is what makes this safe on an
    ordinary title: "Triple Kill" is not a prefix of "Killing Me Softly", and
    stripping to an empty string is refused outright.
    """
    text = str(title or "").strip()
    if not text:
        return None

    try:
        names = split_artist_credit(str(artist or "")) or [str(artist or "")]
    except Exception:
        names = [str(artist or "")]

    # Longest first, so "Triple Kill" is preferred over "Triple".
    for name in sorted((n for n in names if n), key=len, reverse=True):
        prefix = f"{name} - "
        if not text.casefold().startswith(prefix.casefold()):
            continue
        tail = text[len(prefix):].strip(" -–—")
        if tail:
            return tail
    return None


def _title_annotation_markers(title: str) -> list[tuple[str, frozenset[str]]]:
    """Return raw trailing annotations and their protected version tokens."""
    markers: list[tuple[str, frozenset[str]]] = []
    for match in _TITLE_ANNOTATION_RE.finditer(str(title or "")):
        raw = match.group(0)
        body = match.group(1) or match.group(2) or ""
        tokens = version_tokens_in_descriptor(body)
        if tokens:
            markers.append((raw, tokens))
    return markers


def _performance_title_markers(title: str) -> list[tuple[str, frozenset[str]]]:
    """Non-cover version annotations on a title, in order."""
    return [
        (raw, tokens)
        for raw, tokens in _title_annotation_markers(title)
        if tokens - {"cover"}
    ]


def _has_stacked_performance_markers(title: str) -> bool:
    """True when a title repeats/stack performance annotations (e.g. a verbose
    live descriptor plus the canonical ``(Live)`` marker)."""
    return len(_performance_title_markers(title)) > 1


def preserve_title_performance_markers(
    local_title: str,
    proposed_title: str,
    *,
    preserve_cover: bool = False,
) -> str:
    """Keep local performance/version annotations when MusicBrainz proposes a title.

    MusicBrainz recordings on live releases often carry no ``(Live)`` suffix,
    so using the bare MB title would erase a local performance marker during a
    metadata lookup. Copy any local non-cover version markers that are missing
    from the proposed title, normalising live/acoustic annotations to their
    canonical labels instead of copying an old venue descriptor verbatim. A
    confirmed cover can also retain its ``(X Cover)`` annotation when its base
    wording changes.
    """
    local = str(local_title or "").strip()
    proposed = str(proposed_title or "").strip()
    if not local or not proposed:
        return proposed
    markers = _title_annotation_markers(local)
    existing_tokens = set(protected_version_tokens(proposed))
    additions: list[str] = []

    def _append(raw: str) -> None:
        snippet = raw.rstrip()
        if not snippet:
            return
        if not snippet[0].isspace() and not snippet.startswith(("-", "–", "—")):
            snippet = " " + snippet
        additions.append(snippet)

    for raw, tokens in markers:
        if "cover" in tokens:
            continue
        if tokens <= existing_tokens:
            continue
        if tokens <= {"live", "acoustic"}:
            for token, label in (("live", "(Live)"), ("acoustic", "(Acoustic)")):
                if token in tokens and token not in existing_tokens:
                    _append(label)
            existing_tokens |= tokens
            continue
        _append(raw)
        existing_tokens |= tokens

    if preserve_cover and not has_cover_marker(proposed):
        for raw, tokens in markers:
            if "cover" not in tokens:
                continue
            _append(raw)
            break

    return f"{proposed}{''.join(additions)}".strip() if additions else proposed


def titles_match_for_review(
    current: Any,
    proposed: Any,
    *,
    local_is_cover: bool = False,
) -> bool:
    """True when two titles should be treated as the SAME by the MB review.

    One rule, two call sites: the Lookup-MBID preview
    (``metadata_proposal_service``) and the Compare button
    (``musicbrainz_service._match_mb_tracks_to_library``).  They must never
    disagree, or the review and the Compare report different change counts for
    the same album — the second independent title rule is precisely what would
    let that drift.

    * A difference that is ONLY a soft version marker — ``(Live)``,
      ``(Acoustic)``, ``(Remix)``, ``(Single Edit)``, ``(Edit)`` … — is NOT
      reported: the model already keeps the performance variants in ``is_live``
      / ``is_acoustic`` / ``is_remix``, and an edit qualifier is release
      context rather than different wording. The only outcome of reporting one
      would be overwriting the marker, so ``(edit)`` / ``(single edit)`` are
      treated the same way as the performance markers.

    * A difference involving a COVER marker IS reported. "(Cover Version)"
      claims who performed the recording, and only the work relationship
      fetched with the lookup can confirm it — so the review must surface the
      difference (with that verdict attached) and let the user skip it when the
      claim is false, instead of swallowing it silently.

    * EXCEPT when the LOCAL track is already flagged as a cover
      (``local_is_cover``). The trailing "(X Cover)" is then the app's OWN
      annotation, written by cover detection. MusicBrainz's clean title is the
      same song, so proposing it would only strip the annotation — and a later
      cover-detection scan owns that verdict, removing it if it is wrong.
      Reported: a metadata compare renamed "Sometimes (Ours Cover)" to
      "Sometimes" on a confirmed cover.

    Two empty keys never count as a match: a title that normalises away to
    nothing must not swallow the change either.
    """
    current_text = str(current or "")
    proposed_text = str(proposed or "")
    if (
        local_is_cover
        and has_cover_marker(current_text)
        and not has_cover_marker(proposed_text)
    ):
        current_text = strip_cover_attribution(current_text)
    if has_cover_marker(current_text) or has_cover_marker(proposed_text):
        return False
    left = normalize_title_for_compare(current_text)
    right = normalize_title_for_compare(proposed_text)
    if not left or not right:
        return False
    if left != right:
        return False
    if _has_stacked_performance_markers(current_text):
        current_markers = _performance_title_markers(current_text)
        proposed_markers = _performance_title_markers(proposed_text)
        if len(proposed_markers) < len(current_markers):
            return False
    return True


#: A leading article is wording, not identity: "Fate of Norns" and "The Fate of
#: Norns" are the same track, and MusicBrainz often carries the article where
#: the file lost it (or the reverse).
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)


def titles_are_close_for_rename(current: Any, proposed: Any) -> bool:
    """True when two titles differ only by a leading article or a trailing year.

    ⭐ REPORTED: the scan left two title changes for manual approval even
    though the names were plainly the same song:

        "Fate of Norns"            ->  "The Fate of Norns"
        "Risen From the Sea (2000)" ->  "Risen From the Sea"

    Both are one title written two ways (a leading article, a trailing year
    annotation), while the rest of the album matched MusicBrainz. The scan's
    title gate normally needs a position + length confirmation before it
    rewrites a title; a difference THIS small is its own confirmation — a
    release that had a different song in the row's slot would not carry a
    near-identical name there.

    Only the article/year folds are applied on top of the shared
    ``normalize_title_for_compare`` key (which already folds case, punctuation
    and performance markers). Any real wording difference still returns False.
    """
    def _key(value: Any) -> str:
        text = _TRAILING_YEAR_RE.sub("", str(value or ""))
        key = normalize_title_for_compare(text)
        return _LEADING_ARTICLE_RE.sub("", key).strip()

    left = _key(current)
    right = _key(proposed)
    return bool(left) and left == right


def strip_remaster_suffix(value: str) -> str:
    return REMASTER_SUFFIX_RE.sub("", value or "").strip()


# ---------------------------------------------------------------------------
# UNBRACKETED trailing edition markers
#
# Every rule below requires the marker to be BRACKETED, and a large class of
# tag source writes it WITHOUT brackets:
#
#     "The Mirror's Truth Version"
#     "American Idiot Deluxe Edition"
#
# That is not cosmetic damage, because it breaks the two decisions that stop an
# album from duplicating:
#
#   * the LOOKUP KEY. normalize_title_for_lookup DROPS a bracketed annotation
#     ("X (Version)" -> "x") but KEEPS an unbracketed one ("X Version" ->
#     "x version"), so the SAME album under the two spellings yields two
#     DIFFERENT keys. The release then reads as missing while also being owned,
#     and every import writes another copy — the reported "overwriting as a new
#     version on every import".
#   * the REPAIR. repair_annotations / strip_album_edition_marker are no-ops on
#     the unbracketed form, so a metadata update never corrects the stored name
#     — the reported "isn't being corrected during a metadata update".
#
# The fix is not a second parallel rule set (whose vocabulary would drift): an
# unbracketed trailing marker is REWRITTEN into its bracketed form first, after
# which every rule already here applies unchanged. One transformation, one
# vocabulary.
# ---------------------------------------------------------------------------

#: Edition words that are unambiguous enough to ESTABLISH a trailing marker on
#: their own. A run must contain at least one of these to be bracketed at all.
_TRAILING_MARKER_STRONG = frozenset({
    "edition", "deluxe", "version", "remaster", "remastered", "anniversary",
    "expanded", "extended", "collector", "collectors", "reissue",
    "repress", "digital", "premium", "mastered",
})

#: Words that may be part of a marker run but can NEVER establish one.
#:
#: ⭐ WHY THIS SET EXISTS. Every word here is also an ordinary English word (or a
#: territory/medium word) that legitimately ENDS a real song title, and the
#: backward sweep used to accept any single member as a marker. It therefore
#: rewrote real titles into a parenthetical: "One of Us" became "One (of Us)",
#: "Anarchy In The UK" became "Anarchy In (The UK)", "Coming Clean" became
#: "Coming (Clean)", "Following My Own Tracks" became "Following My Own
#: (Tracks)". Because `repair_annotations()` writes its result back to
#: ``tracks.title`` and the same album pass pushes it into the audio file tags,
#: those titles were PERMANENTLY renamed — and the rewrite is idempotent, so the
#: damaged name then looks stable and is never revisited.
#:
#: These tokens stay in the sweep because a real regional/edition marker is
#: spelled with them — "Song US Version", "Song UK Edition", "Song Japanese
#: Edition" must still bracket. They simply need a strong word alongside them.
_TRAILING_MARKER_CONFIRM_ONLY = frozenset({
    "us", "uk", "japanese", "european", "itunes", "apple", "masters",
    "disc", "tracks", "track",
    "clean", "explicit", "special", "super", "standard", "epic", "press",
    "production", "limited", "ultimate", "bonus", "tour",
})

#: Everything the backward sweep may consume as part of a marker run.
_TRAILING_MARKER_TOKENS = _TRAILING_MARKER_STRONG | _TRAILING_MARKER_CONFIRM_ONLY

#: Glue allowed inside a marker run ("Collector's Edition", "20th Anniversary
#: Deluxe Edition", "Remastered 2016"). A run made ONLY of glue carries no
#: marker and is deliberately left alone — a marker keyword must ALSO be
#: present, which is what stops a real title ending in "… of" being mangled.
_TRAILING_MARKER_GLUE = frozenset({
    "the", "of", "and", "for", "no", "s",
})

#: The SAME form words the bracketed rule's leading lookahead excludes. A run
#: naming a FORM identifies a different RECORDING, not a different pressing of
#: the same one, so "X Live Version" must survive exactly as
#: "X (Live Version)" already does.
_FORM_TOKENS = frozenset({
    "live", "remix", "acoustic", "unplugged", "instrumental", "demo",
    "karaoke",
})


def _split_trailing_edition_marker(value: str) -> tuple[str, str]:
    """Split ``"X Deluxe Edition"`` into ``("X", "Deluxe Edition")``.

    Returns ``(value, "")`` when the tail carries no marker, so callers treat
    "nothing to do" and "no match" identically and can never blank a name.

    The run is found by walking BACKWARDS from the last word while each word is
    a marker token, glue, or a number. That is what keeps the sweep from
    swallowing real title words: in "The Mirror's Truth Version" only
    ``Version`` qualifies, because ``Truth`` is not a marker token.

    ⚠️ ALREADY-BRACKETED input is returned untouched. That is not a shortcut:
    every other rule in this module is balanced-group anchored and already
    handles "(Version)", so re-bracketing it here would produce the malformed
    "((Version))" — the double wrapping an earlier version of this function
    actually emitted.
    """
    text = str(value or "")
    if not text.strip():
        return text, ""

    # Let the bracket-anchored rules own a bracketed tail.
    if text.rstrip().endswith((")", "]")):
        return text, ""

    tokens = text.split()
    index = len(tokens)
    while index > 0:
        probe = tokens[index - 1].strip("'\u2019-").casefold()
        collapsed = re.sub(r"[^a-z0-9]+", "", probe)
        if not collapsed:
            # A bare punctuation token ("-") is not part of a marker.
            break
        if (
            collapsed.isdigit()
            or collapsed in _TRAILING_MARKER_TOKENS
            or collapsed in _TRAILING_MARKER_GLUE
            # Form words are consumed by the sweep so the run can be RECOGNISED
            # and then refused below. Stopping in front of them instead would
            # split "X Live Version" into head "X Live" + marker "Version",
            # rewriting it to "X Live (Version)" — which the bracketed
            # stripper then removes, silently deleting the form. The bracketed
            # equivalent "X (Live Version)" is preserved, and the two spellings
            # must behave identically.
            or collapsed in _FORM_TOKENS
        ):
            index -= 1
            continue
        break

    marker = " ".join(tokens[index:])
    if not marker:
        return text, ""

    marker_tokens = {
        re.sub(r"[^a-z0-9]+", "", token.casefold())
        for token in marker.split()
    }
    # A form names a different RECORDING — never strip it, mirroring the
    # bracketed rule's leading lookahead.
    if marker_tokens & _FORM_TOKENS:
        return text, ""
    # Require a STRONG marker word. A run of only glue/digits, or one built only
    # from CONFIRM-ONLY tokens, is an ordinary title ending — not an edition.
    # This is the guard that stops "One of Us" becoming "One (of Us)";
    # see _TRAILING_MARKER_CONFIRM_ONLY.
    if not (marker_tokens & _TRAILING_MARKER_STRONG):
        return text, ""

    head = " ".join(tokens[:index]).strip()
    if not head:
        # Everything was a marker ("Version"): keep the original rather than
        # handing back an empty name.
        return text, ""
    return head, marker


#: Tokens whose presence marks a trailing bracket as the bogus kind this module
#: used to create. Restricted to words that are NEVER a legitimate standalone
#: annotation — ``(Clean)``, ``(Explicit)`` and ``(Bonus)`` all mean something
#: real to a music library, so they are deliberately absent and their brackets
#: are never undone.
_TRAILING_UNBRACKET_TOKENS = frozenset({
    "us", "uk", "japanese", "european", "itunes", "apple", "masters",
    "disc", "tracks", "track", "super", "special",
})

#: Everything such a group may consist of — the corrupting tokens plus the glue
#: that got swept into them ("One (of Us)", "World (for Us)"). A group holding
#: anything else is left alone.
_TRAILING_UNBRACKET_SAFE = _TRAILING_UNBRACKET_TOKENS | _TRAILING_MARKER_GLUE

#: The final parenthetical group, used by the inverse repair below.
_TRAILING_GROUP_RE = re.compile(r"\s*\(\s*([^()]*?)\s*\)\s*$")


def unbracket_ambiguous_edition_marker(value: str) -> str:
    """Undo the bogus ``(us)`` / ``(clean)`` brackets this module used to write.

        "One (of Us)"          -> "One of Us"
        "Abandon (Us)"         -> "Abandon Us"
        "Anarchy In (The UK)"  -> "Anarchy In The UK"
        "Coming (Clean)"       -> unchanged  (a real clean-edit annotation)
        "Song (US Version)"    -> unchanged  (a real edition marker)
        "Song (Deluxe)"        -> unchanged  (a real edition marker)

    ⭐ WHY. ``bracket_trailing_edition_marker()`` used to treat any single word
    in its marker vocabulary as an edition marker, so real titles were rewritten
    into a parenthetical and — because ``repair_annotations()`` writes its result
    back to ``tracks.title`` and the album pass pushes it into the file tags —
    permanently renamed. Simply narrowing the vocabulary fixes FUTURE writes but
    leaves the damaged rows alone: the rewrite is idempotent, so a name that is
    already ``"One (of Us)"`` looks stable forever.

    The inverse is deliberately restricted to the tokens that can only ever
    CONFIRM a marker (`_TRAILING_MARKER_CONFIRM_ONLY` minus the ones that are
    legitimate standalone annotations — ``(Clean)``, ``(Explicit)``, ``(Bonus)``,
    ``(Deluxe)`` all mean something real, so they are left bracketed). A group
    that also contains a strong edition word is a genuine marker and survives.
    """
    text = str(value or "")
    match = _TRAILING_GROUP_RE.search(text)
    if not match:
        return text

    inner = match.group(1)
    tokens = [
        re.sub(r"[^a-z0-9]+", "", token.casefold())
        for token in inner.split()
    ]
    tokens = [token for token in tokens if token]
    if not tokens:
        return text
    if not any(token in _TRAILING_UNBRACKET_TOKENS for token in tokens):
        return text
    if any(token not in _TRAILING_UNBRACKET_SAFE for token in tokens):
        # Carries a strong edition word, a form word, or a real annotation —
        # the bracket is meaningful, so leave it alone.
        return text

    head = text[: match.start()].strip()
    if not head:
        return text
    return f"{head} {inner.strip()}"


def _bracket_dash_edition_marker(value: str) -> str:
    """Rewrite a trailing DASH-delimited edition marker into its bracketed form.

    ``"Song -Japanese ver.-"`` -> ``"Song (Japanese ver.)"`` and
    ``"Song - Deluxe Edition"`` -> ``"Song (Deluxe Edition)"``, so the
    balanced-group rules downstream can see it.

    Only a tail containing a recognised EDITION keyword converts. That is the
    whole safeguard: "Song - Part 2" and "AC/DC - Live" are ordinary titles and
    come back untouched, because neither tail names an edition.
    """
    text = str(value or "")
    if not text.strip():
        return text
    m = _EDITION_ANNOTATION_DASH_RE.search(text)
    if not m:
        return text
    inner = m.group(1).strip()
    if not any(kw in inner.casefold() for kw in _EDITION_ANNOTATION_KEYWORDS):
        return text
    head = text[: m.start()].strip()
    if not head:
        return text
    return f"{head} ({inner})"


def bracket_trailing_edition_marker(value: str) -> str:
    """Rewrite an unbracketed trailing edition marker into its bracketed form.

        "The Mirror's Truth Version"     -> "The Mirror's Truth (Version)"
        "American Idiot Deluxe Edition"  -> "American Idiot (Deluxe Edition)"
        "Helden X Hymnen Live Version"   -> unchanged (form marker)
        "The Wall"                       -> unchanged
        "One of Us"                      -> unchanged (ordinary title ending)

    Idempotent, and a no-op whenever there is nothing to normalise — so it is
    safe to run ahead of every rule in this module.

    ⚠️ The bogus brackets this function previously produced are undone first by
    :func:`unbracket_ambiguous_edition_marker`, so an already-damaged name heals
    on the next pass instead of being locked in by idempotency.
    """
    value = unbracket_ambiguous_edition_marker(value)
    head, marker = _split_trailing_edition_marker(value)
    if not marker:
        return value
    return f"{head} ({marker})"


# ---------------------------------------------------------------------------
# Edition annotations
#
# ONE keyword list drives every edition-annotation decision in this module.
#
# Previously `_ALBUM_EDITION_STRIP_RE` (used by `strip_album_edition_marker`)
# and `_EDITION_ANNOTATION_KEYWORDS` (used by `extract_edition_annotation`)
# carried DIFFERENT keyword sets. "tour" was present in the second and absent
# from the first, so "(tour edition)" was recognised as an edition annotation
# for compatibility checks but was invisible to the stripper - which is why
# "The Fall of Hearts (tour edition)" never collapsed.
# ---------------------------------------------------------------------------

_EDITION_ANNOTATION_KEYWORDS = frozenset({
    "anniversary", "bonus", "clean", "collector", "deluxe", "digital",
    "edition", "epic", "explicit", "expanded", "extended", "limited",
    "mastered for", "press", "production", "reissue", "repress", "remaster",
    "remastered", "special", "standard", "tour", "ultimate", "version",
    # LANGUAGE versions. ``_NEUTRAL_STUDIO_ANNOTATIONS`` has always known these
    # words, but the STRIPPER's keyword set did not, so "-Japanese ver.-" (the
    # reported form) was recognised by neither path. Abbreviations are listed
    # explicitly: "ver" is not a substring of "version", so no folding rule
    # could have derived them.
    "japanese ver", "jp ver", "jap ver", "korean ver", "kr ver",
    "english ver", "eng ver", "en ver", "chinese ver", "zh ver",
})

_ALBUM_EDITION_STRIP_RE = re.compile(
    r"\s*[\(\[]\s*(?:clean|explicit|deluxe(?:\s+edition)?|deluxe\s+version|"
    r"tour\s+edition|bonus(?:\s+edition|\s+track(?:s)?)?|"
    r"japanese\s+edition|uk\s+edition|us\s+edition|eu(?:ropean)?\s+edition|"
    r"special\s+edition|expanded\s+edition|extended\s+edition|"
    r"(?:\d+\s*(?:year\s*)?)?anniversary(?:\s+edition)?|"
    r"reissue|repress(?:ed|ing)?|limited\s+edition|collector(?:'s)?\s+edition|super\s+deluxe|"
    r"standard\s+edition|digital\s+edition|remaster(?:ed)?(?:\s+edition)?|"
    r"mastered\s+for\s+(?:itunes|apple\s+digital\s+masters)|"
    r"(?:bmg\s+)?club\s+edition|"
    r"(?:\d[\d,]*\s*枚限定生産特装盤|限定生産|完全生産限定|初回限定|"
    r"完全受注生産|數量限定|期間限定|予約限定|"
    r"limited\s+production(?:\s+edition)?|first\s+press(?:\s+edition)?|"
    r"premium\s+edition|special\s+price|"
    # A modifier-prefixed edition marker. Every alternative above pins the
    # WHOLE parenthetical, so real product names that put words BEFORE the
    # keyword never matched and the edition survived into the album name AND
    # every lookup key built from it:
    #     "American Idiot (Holiday Edition Deluxe)"       -> unchanged
    #     "Some Album (20th Anniversary Deluxe Edition)"  -> unchanged
    # This form matches when the parenthetical CONTAINS an unambiguous
    # edition/pressing word, in any order.
    #
    # The leading lookahead is the load-bearing part: markers naming a FORM
    # ("Live", "Remix", "Acoustic", "Unplugged", "Instrumental", "Demo",
    # "Karaoke") are deliberately PRESERVED — they distinguish different
    # RECORDINGS, not different pressings of the same one. A bare "version" is
    # deliberately NOT a keyword for the same reason: "(Acoustic Version)" and
    # "(Boogie Version)" must survive.
    r"(?![^)\]]*\b(?:live|remix|acoustic|unplugged|instrumental|demo|karaoke)\b)"
    r"[^)\]]*?\b(?:edition|deluxe|anniversary|expanded|extended|limited|"
    r"special|bonus|collector(?:'s)?|ultimate|standard|digital|premium|reissue|"
    # LANGUAGE VERSIONS: "-Japanese ver.-" / "(Korean Version)" name a different
    # vocal cut, which is an EDITION of the release, not a different song. Listed
    # as their own alternatives because "ver" is not a substring of "version".
    r"japanese\s+ver(?:sion)?|jap\s+ver(?:sion)?|jp\s+ver(?:sion)?|"
    r"korean\s+ver(?:sion)?|kr\s+ver(?:sion)?|english\s+ver(?:sion)?|"
    r"eng\s+ver(?:sion)?|chinese\s+ver(?:sion)?|"
    r"repress(?:ed|ing)?)\b"
    r"[^)\]]*))"
    r"\s*[\)\]]\s*$",
    re.IGNORECASE,
)

# A trailing pair of IDENTICAL parenthetical markers, e.g.
# "(tour edition) (tour edition)" or "(mastered for iTunes) (mastered for
# iTunes)". Tag sources that duplicate an edition marker once per re-tag
# produce this shape for markers NOT in the keyword list above - the generic
# rule collapses them regardless of language/content.
#
# FIXED: the previous pattern was
#     r"\s*(\([^()]*\))\s*\(\1\)\s*$"
# where group 1 captured the parentheses THEMSELVES, so the backreference
# `\(\1\)` demanded a literal "((tour edition))" - doubled parens. It could
# never match real input, so this rule had never once fired and every
# duplicated marker survived. The group now captures only the INNER text.
_REPEATED_TRAILING_MARKER_RE = re.compile(
    r"\s*\(([^()]*)\)\s*\(\s*\1\s*\)\s*$",
    re.IGNORECASE,
)

# A bare 4-digit YEAR as the FINAL trailing annotation, e.g. "… (2016)".
#
# This exists so the $ -anchored edition-marker rules above still fire when a
# year follows the marker. It matches ONLY a year that is its own group — a
# year inside a marker ("(20th Anniversary Edition)") is not matched, so the
# marker keyword rule still sees the whole group.
_TRAILING_YEAR_RE = re.compile(r"\s*[\(\[]\s*(\d{4})\s*[\)\]]\s*$")


def repair_malformed_annotations(value: str) -> str:
    """Reduce a title with UNBALANCED brackets to its plain leading title.

    Taggers (and hand-editing) produce runs of unmatched closers::

        Jomsviking (jewelcase version with "X" as bonus track (no. 09)))))
            (jewelcase version with "X" as bonus track (no. 09)) (2016)

    Every bracket rule in this module matches a BALANCED group, so that blob
    defeats all of them — the annotation survives into the album name and into
    every lookup key built from it, and the MusicBrainz search then asks for a
    title that cannot exist. That is what broke the album lookup.

    The test is deliberately the SIMPLE one — do the bracket COUNTS agree? — and
    the repair the simplest that can work: keep the text before the first
    opener.

    ⚠️ Counting matters. An earlier attempt truncated at the first ``(`` whose
    *remainder* held more closers than openers, which wrongly fired on a
    perfectly valid NESTED group: in ``"(a (b))"`` the remainder from the inner
    opener is ``"(b))"``, one opener and two closers. Only a whole-string
    imbalance means the title is genuinely malformed.

    A well-formed title — including one with a leading group that is part of
    the real name, "(What's the Story) Morning Glory?" — is returned UNCHANGED,
    so this is safe to run ahead of every bracket rule.
    """
    text = str(value or "")
    if text.count(")") == text.count("(") and text.count("]") == text.count("["):
        return text

    # Unbalanced: keep the plain leading title. Fall back to the input when
    # that would leave nothing (e.g. the opener is at position 0).
    head = re.split(r"[\(\[]", text, maxsplit=1)[0].strip()
    return head or text

# Any bracketed annotation, anywhere in the string.
_ANNOTATION_RE = re.compile(r"\s*([\(\[])([^)\]]*)([\)\]])")


def _annotation_key(text: str) -> str:
    """Punctuation- and case-insensitive comparison key for annotation text."""
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).strip()


def annotation_keys(name: str) -> list[str]:
    """Normalised keys for every bracketed annotation in ``name``."""
    return [
        key
        for key in (
            _annotation_key(m.group(2))
            for m in _ANNOTATION_RE.finditer(str(name or ""))
        )
        if key
    ]


def has_edition_annotation(name: str) -> bool:
    """True when ``name`` carries an edition/version style annotation.

    An UNBRACKETED trailing marker counts too ("X Version"): the bracketing
    step makes it visible to ``annotation_keys``, which reads bracketed groups
    only. Without it this returned False for the unbracketed spelling, so every
    caller that keys off it treated a versioned album as plain.
    """
    bracketed = bracket_trailing_edition_marker(str(name or ""))
    return any(
        any(keyword in key for keyword in _EDITION_ANNOTATION_KEYWORDS)
        for key in annotation_keys(bracketed)
    )


def dedupe_annotations(name: str) -> str:
    """Collapse repeated bracketed annotations, keeping the FIRST occurrence.

        "The Fall of Hearts (tour edition) (tour edition)"
            -> "The Fall of Hearts (tour edition)"

    Unlike `strip_album_edition_marker`, this PRESERVES one copy of the
    annotation - it is for repairing a stored/display album name, not for
    building a bare lookup key. Comparison is punctuation- and
    case-insensitive, so "(Tour Edition)" and "(tour edition)" collapse
    together. Distinct annotations are all preserved, in original order.
    """
    if not name:
        return ""

    seen: set[str] = set()

    def _sub(match: re.Match[str]) -> str:
        key = _annotation_key(match.group(2))
        if not key:
            return match.group(0)
        if key in seen:
            return ""
        seen.add(key)
        return match.group(0)

    collapsed = _ANNOTATION_RE.sub(_sub, str(name))
    return re.sub(r"\s{2,}", " ", collapsed).strip()


# Labels that describe a release FORM. Two annotations that both mention the
# same form are semantically duplicate even when their text differs, e.g.
# "(Recorded Live) (Live)" - which is exactly the damage the start-anchored
# guard in `album_stage._apply_live_remix_album_tagging()` creates.
_FORM_LABELS = (
    "live", "acoustic", "unplugged", "remix",
    "instrumental", "demo", "karaoke",
)


def collapse_redundant_form_labels(name: str) -> str:
    """Drop later annotations whose form label an earlier annotation states.

        "Song (Recorded Live) (Live)"    -> "Song (Recorded Live)"
        "Song (Live) (Live at Wembley)"  -> "Song (Live)"
        "Song (Live) (Acoustic)"         -> unchanged (different forms)

    The FIRST annotation wins, because it is the more specific one - it is
    the blindly-appended label we want to drop, not the descriptive one.
    """
    if not name:
        return ""

    seen: set[str] = set()

    def _sub(match: re.Match[str]) -> str:
        nonlocal seen
        inner = str(match.group(2) or "").casefold()
        forms = {
            label for label in _FORM_LABELS
            if re.search(rf"\b{label}\b", inner)
        }
        if not forms:
            return match.group(0)
        if forms & seen:
            return ""
        seen = seen | forms
        return match.group(0)

    collapsed = _ANNOTATION_RE.sub(_sub, str(name))
    return re.sub(r"\s{2,}", " ", collapsed).strip()


def repair_annotations(name: str) -> str:
    """Full annotation repair: identical duplicates AND redundant form labels.

    This is the function to use when repairing a STORED name. It preserves
    one copy of every distinct annotation, so editions are never lost.

    An unbracketed trailing marker is first normalised into its bracketed form,
    so a name like "X Version" reaches the dedupe/form-collapse rules at all
    and cannot keep growing a fresh copy on each metadata pass.
    """
    return collapse_redundant_form_labels(
        dedupe_annotations(bracket_trailing_edition_marker(str(name or "")))
    )


#: A trailing EP marker: ``Title EP``, ``Title - EP``, ``Title (EP)``,
#: ``Title [EP]`` (and ``E.P.`` / ``Extended Play``).  "EP" is a RELEASE TYPE
#: marker, not an edition annotation: it belongs in the album's release type,
#: not in its display name or search query.
_EP_MARKER_TAIL_RE = re.compile(
    r"(?:"
    r"\s*[\(\[]\s*(?:ep|e\.?p\.?|extended\s+play)\s*[\)\]]"
    r"|\s*[-–—:]\s*(?:ep|e\.?p\.?|extended\s+play)\s*\.?"
    r"|\s+(?:ep|e\.?p\.?|extended\s+play)\s*\.?"
    r")\s*$",
    re.IGNORECASE,
)


def strip_ep_marker(value: str) -> str:
    """Return ``value`` without a trailing EP release-type marker.

    ``"Fallen Archangel (EP)"`` -> ``"Fallen Archangel"``
    ``"Fallen Archangel - EP"`` -> ``"Fallen Archangel"``
    ``"Fallen Archangel [EP]"`` -> ``"Fallen Archangel"``
    ``"Fallen Archangel EP"``  -> ``"Fallen Archangel"``

    A title that is ONLY the marker is left alone, and a word merely ending
    in "ep" (``"Deep"``) is untouched.  Idempotent.
    """
    original = str(value or "")
    cleaned = original
    for _ in range(4):
        stripped = _EP_MARKER_TAIL_RE.sub("", cleaned).strip()
        if not stripped or stripped == cleaned:
            break
        cleaned = stripped
    return cleaned or original


def strip_album_edition_marker(value: str) -> str:
    """Return the album title with trailing edition marker(s) removed.

    Strips edition markers idempotently and REPEATEDLY so a mangled album
    name like "The General Strike (10 Year Anniversary) (10 Year
    Anniversary)" or "Doomsday Machine (reissue) (reissue) (reissue)"
    collapses to the clean release title — some tag sources duplicate the
    marker once per re-tag. A bare "(reissue)" / "(anniversary)" is an
    edition marker too, so it is stripped. Also handles:
      - "mastered for iTunes" / "(BMG club edition)" / "(deluxe version)"
      - "(tour edition)" / "(bonus)" / regional "(Japanese edition)"
      - Japanese limited-edition markers: "(5,000枚限定生産特装盤)",
        "(完全生産限定盤)", "(初回限定盤)" ...
      - ANY repeated identical trailing marker (generic dedup — catches
        markers outside the keyword list regardless of language).

    A TRAILING YEAR DOES NOT BLOCK THE STRIP. Navidrome and several taggers
    write the year as its own trailing annotation
    ("Jomsviking (jewelcase version with … bonus track) (2016)"), and the
    stripper used to be anchored with ``$`` — so the marker was no longer last
    and NOTHING was removed. That silently broke the album lookup for every
    edition keyword whenever a year was present, because the un-stripped name
    was then quoted into the MusicBrainz query. The year is now set aside,
    the markers stripped, and the year re-appended (it is not an edition
    marker and must not itself be discarded).

    NOTE: this removes the marker entirely, for building lookup keys. To
    repair a stored album name while KEEPING one copy of its edition, use
    `dedupe_annotations()` instead.
    """
    original = value or ""

    # A corrupted trailing bracket blob leaves unbalanced parens, which every
    # balanced-group rule below would skip — so the annotation would survive
    # into the lookup key. Repair it first.
    original = repair_malformed_annotations(original)

    # The DASH form ("Song -Japanese ver.-", "Song - Deluxe Edition") is rewritten
    # into its bracketed spelling HERE, for the same reason the unbracketed form
    # is rewritten below: every rule that follows is balanced-group anchored, so a
    # dash-delimited marker is otherwise invisible to all of them. Reported as
    # "-Japanese ver.- is searched as written". Only a recognised EDITION
    # keyword converts (an ordinary "Song - Part 2" is left alone).
    original = _bracket_dash_edition_marker(original)

    # An UNBRACKETED trailing marker ("X Version") is rewritten into its
    # bracketed form so the rules below can see it at all; every one of them is
    # balanced-group anchored, which is why the unbracketed spelling survived
    # every previous attempt at stripping it.
    original = bracket_trailing_edition_marker(original)
    cleaned = original

    # Set a trailing year aside so the $ -anchored marker rule still applies.
    # Only a bare 4-digit year in its own trailing group qualifies; a year
    # inside a marker ("(20th Anniversary Edition)") is left alone.
    trailing_year = ""
    year_match = _TRAILING_YEAR_RE.search(cleaned)
    if year_match:
        trailing_year = year_match.group(1)
        cleaned = cleaned[: year_match.start()].strip()

    prev = None
    for _ in range(8):  # bounded loop — never hang on pathological input
        stripped = _ALBUM_EDITION_STRIP_RE.sub("", cleaned).strip()
        # Generic dedup of an identical repeated trailing marker.
        stripped = _REPEATED_TRAILING_MARKER_RE.sub("", stripped).strip()
        # A trailing EP marker is a release-type marker, not part of the name.
        stripped = strip_ep_marker(stripped)
        if stripped == cleaned or stripped == prev:
            break
        prev = cleaned
        cleaned = stripped

    if not cleaned:
        # Everything was an edition marker: keep the original rather than
        # returning an empty album name.
        return original

    # Re-attach the year, but only when something survived. If the marker
    # strip consumed the whole name there was no real title to keep.
    return f"{cleaned} ({trailing_year})" if trailing_year else cleaned


def strip_appended_album_version(name: str, version: str | None) -> str:
    """Return ``name`` with a Navidrome-appended album VERSION suffix removed.

    This is the ``albumversion`` half of the edition-marker problem. Navidrome
    maps Picard's ``musicbrainz_albumcomment`` tag (the MusicBrainz release
    DISAMBIGUATION, e.g. "1999 Album") onto its internal ``albumversion`` tag
    (``resources/mappings.yaml``), then ``Album.FullName()`` appends it via
    ``appendSuffix`` whenever ``Subsonic.AppendAlbumVersion`` is on, so the
    Subsonic API only ever hands out the merged form:

        "17: Greatest Hits" + comment "1999 Album"
            -> AlbumID3.name = "17: Greatest Hits (1999 Album)"

    No edition-keyword list can catch that; the disambiguation is free text,
    but the API ALSO carries the same value in the album's separate ``version``
    field (``OpenSubsonicAlbumID3.Version``). So the suffix is removed by
    MATCHING the value Navidrome appended, exactly as it built it
    (``model/mediafile.go::appendSuffix``): a version that already carries its
    own bracket is appended bare, otherwise it is wrapped in parentheses.

    Idempotent, tolerant of case and of a version that is empty/mismatched
    (a mismatch means the name was NOT built by appending, so it is returned
    unchanged; this is never a blind "strip the last bracket" rule, which
    would eat a real subtitle like "(Live at Wembley)").

    NOTE: this removes the marker for building a lookup / storage key. The
    version itself is NOT lost; ``extract_album_metadata`` stores it in the
    ``albumversion`` column.
    """
    raw = str(name or "")
    ver = str(version or "").strip()
    if not ver or not raw.strip():
        return raw

    stripped = raw.rstrip()
    # Mirror appendSuffix: an already-bracketed version is appended bare,
    # anything else is wrapped in parentheses.
    if len(ver) >= 2 and ver[0] in "([" and ver[-1] in ")]":
        suffix = f" {ver}"
    else:
        suffix = f" ({ver})"

    if stripped.casefold().endswith(suffix.casefold()) and len(stripped) > len(suffix):
        return stripped[: -len(suffix)].rstrip()
    return raw


def is_redundant_rename(old_name: str, new_name: str) -> bool:
    """True when ``new_name`` adds nothing beyond duplicated annotations."""
    return (
        dedupe_annotations(old_name).casefold()
        == dedupe_annotations(new_name).casefold()
    )


def safe_album_rename(old_name: str, new_name: str) -> tuple[str, str]:
    """Validate a proposed album rename.

    Returns ``(resolved_name, reason)``. ``resolved_name`` is empty when the
    rename must NOT be applied; ``reason`` always explains the decision so
    callers can log it.

    Rejects, in order:
      - an empty proposal or empty current name;
      - a proposal that only repeats an annotation the album already has
        (the "(tour edition) (tour edition)" defect);
      - a proposal identical to the current name after normalisation;
      - a proposal that would DROP an edition annotation the library name
        carries — editions are how separate pressings stay distinct.

    A proposal that partly duplicates is salvaged to its collapsed form
    rather than rejected outright.
    """
    old_raw = str(old_name or "").strip()
    new_raw = str(new_name or "").strip()

    if not new_raw:
        return "", "proposed name empty"
    if not old_raw:
        return "", "current name empty"

    deduped = dedupe_annotations(new_raw)

    if deduped != new_raw:
        if deduped.casefold() == dedupe_annotations(old_raw).casefold():
            return "", f"proposal only duplicated annotations: {new_raw!r}"
        return deduped, f"collapsed duplicate annotations from {new_raw!r}"

    if is_redundant_rename(old_raw, new_raw):
        return "", "no change after annotation normalisation"

    old_keys = set(annotation_keys(old_raw))
    new_keys = set(annotation_keys(new_raw))
    lost = {
        key for key in (old_keys - new_keys)
        if any(keyword in key for keyword in _EDITION_ANNOTATION_KEYWORDS)
    }
    if lost:
        return "", f"would drop edition annotation(s): {sorted(lost)}"

    return new_raw, "ok"


def append_annotation_once(name: str, label: str) -> str:
    """Append ``(label)`` to ``name`` only if not already annotated with it.

    Matches the label ANYWHERE inside ANY bracketed group, so
    "Song (Recorded Live)" is correctly recognised as already-live and does
    NOT become "Song (Recorded Live) (Live)". The result is passed through
    `dedupe_annotations()`, so this also repairs names already damaged by
    the previous start-anchored check.
    """
    raw = str(name or "").strip()
    label = str(label or "").strip()
    if not raw or not label:
        return dedupe_annotations(raw)

    already = bool(
        re.search(
            rf"[\(\[][^)\]]*\b{re.escape(label)}\b[^)\]]*[\)\]]",
            raw,
            re.IGNORECASE,
        )
    )
    if already:
        return dedupe_annotations(raw)

    return dedupe_annotations(f"{raw} ({label})")


def live_title_label_for_album_type(album_type: Any) -> str:
    """The performance label a live-state album type requires, or ``""``."""
    lower = str(album_type or "").lower()
    if not re.search(r"\b(?:live|acoustic|unplugged)\b", lower):
        return ""
    if re.search(r"\b(?:acoustic|unplugged)\b", lower):
        return "Acoustic"
    return "Live"


def ensure_live_annotation_at_end(name: str, label: str) -> str:
    """Make a live/acoustic album title END with ``(<label>)``.

    Existing exact ``(Live)`` / ``[Live]`` annotations are moved to the end
    rather than duplicated (``Song (Live) (Cover)`` becomes
    ``Song (Cover) (Live)``), a trailing ``- Live`` dash form becomes
    ``(Live)``, and plain titles gain the suffix.
    """
    raw = dedupe_annotations(str(name or "").strip())
    label = str(label or "").strip()
    if not raw or not label:
        return raw
    escaped = re.escape(label)
    exact = re.compile(rf"[\(\[]\s*{escaped}\s*[\)\]]", re.IGNORECASE)
    if exact.search(raw):
        stripped = exact.sub("", raw)
        stripped = re.sub(r"\s+", " ", stripped).strip().strip(" -–—,;:")
        if not stripped:
            return f"({label})"
        return dedupe_annotations(f"{stripped} ({label})")
    dash_tail = re.compile(rf"\s*[-–—]\s*{escaped}\s*$", re.IGNORECASE)
    if dash_tail.search(raw):
        base = dash_tail.sub("", raw).strip()
        if not base:
            return f"({label})"
        return dedupe_annotations(f"{base} ({label})")
    return dedupe_annotations(f"{raw} ({label})")


def strip_search_keywords(value: str) -> str:
    """Remove parenthetical edition markers for *same-song different-cut* variants.

    Two things happen here, in order, and BOTH matter:

    1. **Malformed annotations are truncated.** A corrupted trailing blob —
       ``Jomsviking (… bonus track (no. 09))))) (… (no. 09)) (2016)`` — leaves
       unbalanced brackets that defeat every balanced-group rule in this
       module, so the whole annotation used to survive into the MusicBrainz
       query and the lookup could never match. See
       :func:`repair_malformed_annotations`.

    2. **Edition markers are stripped** via
       :func:`strip_album_edition_marker`, which recognises a known-edition
       vocabulary and tolerates a trailing year.

    ⚠️ The config ``search.strip_keywords`` list is OPTIONAL and additive. This
    function previously returned the input UNCHANGED whenever that list was
    empty — and it is unset by default — so on a default install it was a NO-OP
    and the album lookup searched with the raw, annotated name. The standard
    marker stripping now always runs; the config list only adds extra custom
    keywords on top.
    """
    if not value:
        return value or ""

    repaired = repair_malformed_annotations(value)
    cleaned = strip_album_edition_marker(repaired)

    # Optional EXTRA keywords from config, applied on top of the standard set.
    try:
        from helpers.config_helpers import get_config
        cfg = get_config() or {}
        keywords = (cfg.get("search") or {}).get("strip_keywords") or []
        if not keywords and cfg.get("strip_parentheses_filters"):
            keywords = cfg["strip_parentheses_filters"]
        keyword_set = {str(k).strip().lower() for k in keywords if str(k).strip()}
    except Exception:
        keyword_set = set()

    if not keyword_set:
        return cleaned

    def _repl(match: Any) -> str:
        return "" if match.group(1).strip().lower() in keyword_set else match.group(0)

    return re.sub(r"\(([^)]*)\)", _repl, cleaned).strip()


# =============================================================================
# VERSION / VARIANT EXTRACTION
# =============================================================================

def get_version_keywords() -> set[str]:
    """Variant tokens used during title parsing."""
    return {
        str(token).lower()
        for token in get_queue_matching_config_v2()[
            "title_variant_tokens"
        ]
    } | {"unplugged"}


ROMAN_NUMERAL_PATTERN = r'\s+(I{1,3}|IV|V|VI{0,3}|IX|X{1,3})\s*$'
PUNCTUATION_SUFFIX_PATTERN = re.compile(r'([!+?]+)\s*$')


def extract_version_info(title: str) -> tuple[str, set[str]]:
    """Extract base title + version tags without normalizing."""
    if not title:
        return "", set()

    title_lower = title.lower()

    found_versions = {
        keyword
        for keyword in get_version_keywords()
        if re.search(
            rf"\b{re.escape(keyword)}\b",
            title_lower,
        )
    }

    suffix_match = PUNCTUATION_SUFFIX_PATTERN.search(title)
    preserved_suffix = (
        suffix_match.group(1)
        if suffix_match
        else ""
    )

    base_title = clean_title(
        title,
        remove_brackets=True,
        remove_single_release=False,
        remove_remaster=False,
    )

    base_title = re.sub(
        r"\s*-\s*(?:edit|mix|version|live|remix).*",
        "",
        base_title,
        flags=re.IGNORECASE,
    ).strip()

    roman_match = re.search(
        ROMAN_NUMERAL_PATTERN,
        base_title,
        re.IGNORECASE,
    )

    if roman_match:
        base_title = (
            base_title[:roman_match.start()]
            .strip()
        )
        base_title += f" {roman_match.group(1).lower()}"

    base_title += preserved_suffix

    return (
        base_title.strip(),
        found_versions,
    )


_EDITION_ANNOTATION_RE = re.compile(r"[\(\[]([^\)\]]+)[\)\]]\s*$", re.IGNORECASE)

#: The DASH form: "Song -Japanese ver.-", "Song - Deluxe Edition".
#:
#: ⚠️ A DOCUMENTED GAP. ``_EDITION_ANNOTATION_RE`` requires brackets, so every
#: edition decision in the app was blind to a dash-delimited marker — reported as
#: "-Japanese ver.- is searched as written". ``_NEUTRAL_STUDIO_ANNOTATIONS``
#: already lists the language tags (``jp ver``, ``japanese ver``, …); only the
#: extraction could not reach them.
#:
#: Deliberately requires the LEADING dash and a trailing one, so a title that
#: merely contains a hyphen ("Song - Part 2") is not treated as an annotation.
_EDITION_ANNOTATION_DASH_RE = re.compile(
    r"\s+-\s*([^-]+?)\s*\.?\s*-?\s*$", re.IGNORECASE
)


def extract_edition_annotation(title: str) -> str | None:
    """Return the normalized trailing edition annotation, or None."""
    if not title:
        return None

    m = _EDITION_ANNOTATION_RE.search(title)
    inner = m.group(1).strip().lower() if m else ""
    if not inner:
        dash = _EDITION_ANNOTATION_DASH_RE.search(title)
        if not dash:
            return None
        inner = dash.group(1).strip().lower()
    if not any(kw in inner for kw in _EDITION_ANNOTATION_KEYWORDS):
        return None
    return re.sub(r"[^a-z0-9]+", " ", inner).strip()


_NEUTRAL_STUDIO_ANNOTATIONS = frozenset({
    "album version",
    "main version",
    "original version",
    "single version",
    "standard version",
    "standard edition",
    # ⚠️ "NON-ALBUM" / "BONUS TRACK" NAME NO DIFFERENT RECORDING.
    #
    # Reported: *"Britney Spears — (I've Just Begun) Having My Fun"* discarded as
    # *"Different edition — the file is 'non album bonus track' but the queue
    # item has none"*. The file was
    #   "…/16. (I've Just Begun) Having My Fun (Non-Album Bonus Track).mp3"
    # and the queue item (from MusicBrainz) was
    #   "(I've Just Begun) Having My Fun (Non-album)".
    #
    # "Non-album" is not in the edition KEYWORD set, so the queue title yielded no
    # annotation at all, while the file's trailing bracket yielded
    # "non album bonus track" — and `edition_annotations_compatible` treats
    # "one side annotated, the other plain" as a DIFFERENT edition. That rule is
    # right for "Deluxe Edition" and "Epic Edition", which really do denote other
    # releases (and often other masters). It is wrong here: a bonus/non-album
    # track is the SAME recording, and the annotation only says which release it
    # was issued on.
    #
    # These are folded to neutral so an annotated side compares as plain. It does
    # NOT weaken the edition gate: deluxe / epic / remaster / live / remix all
    # stay non-neutral and still refuse to collapse onto a plain title.
    "non album",
    "non album track",
    "non album bonus track",
    "non album bonus tracks",
    "bonus track",
    "bonus tracks",
    "bonus",
    "explicit",
    "explicit version",
    "clean",
    "clean version",
    "kr ver",
    "kr version",
    "korean version",
    "korean ver",
    "jp ver",
    "jp version",
    "japanese version",
    "japanese ver",
    "en ver",
    "eng ver",
    "english version",
    "english ver",
})


def is_neutral_studio_annotation(value: str) -> bool:
    """True when *value*'s trailing annotation names no different recording.

    "Album Version", "Single Version", "Japanese Version" etc. describe the
    ordinary studio recording, so a request carrying one must not DEMAND a
    variant marker from the candidate. A non-neutral annotation ("Radio Edit",
    "Fountains of Wayne Cover") does.
    """
    return (extract_edition_annotation(value) or "") in _NEUTRAL_STUDIO_ANNOTATIONS


def edition_annotations_compatible(title_a: str, title_b: str) -> bool:
    """True when the edition annotations on two titles are compatible."""
    ann_a = extract_edition_annotation(title_a)
    ann_b = extract_edition_annotation(title_b)
    # ⚠️ A FILENAME TAIL CAN SWALLOW THE SONG TITLE INTO THE "ANNOTATION".
    #
    # `extract_edition_annotation("Loreen - Euphoria - 04 - Euphoria single
    # version")` reads the whole last dash segment as the annotation —
    # "euphoria single version" — because it contains the edition keyword
    # "version". The queue title is "Euphoria (single version)", whose
    # annotation is the NEUTRAL "single version". Comparing the two strings
    # rejects the file even though both say the same thing.
    #
    # Narrow on purpose: this only helps when one side is a NEUTRAL studio
    # annotation ("single version", "album version", …) and the other merely
    # contains it. Non-neutral editions ("deluxe edition" vs "live version")
    # are compared exactly as before, so a genuinely different release is
    # still rejected.
    _neutral_a = bool(ann_a) and ann_a in _NEUTRAL_STUDIO_ANNOTATIONS
    _neutral_b = bool(ann_b) and ann_b in _NEUTRAL_STUDIO_ANNOTATIONS
    if ann_a and ann_b and (_neutral_a or _neutral_b):
        _neutral, _other = (ann_a, ann_b) if _neutral_a else (ann_b, ann_a)
        if _neutral in _other:
            return True
    if _neutral_a:
        ann_a = None
    if _neutral_b:
        ann_b = None
    if ann_a is None and ann_b is None:
        return True
    if ann_a is None or ann_b is None:
        return False
    return ann_a == ann_b


#: How many of an album's titles must carry the same annotation before it is
#: treated as the album's version. Two, so a single stray marker cannot
#: redefine the whole album, and a plain majority so a release whose titles
#: only PARTLY carry the marker still resolves all of them consistently.
_ALBUM_ANNOTATION_MIN_TRACKS = 2


def album_version_annotation(
    album_name: str = "",
    track_titles: Any = None,
) -> str | None:
    """The version annotation an ALBUM's titles agree on, or None.

    WHY THIS EXISTS — the reported "Helden X Hymnen" defect. A release's
    titles routinely carry the version marker on only SOME tracks: on the
    unplugged edition of an album, most titles read "Song (Unplugged
    Version)" but a few are tagged plainly as "Song". Every per-title check
    then goes wrong for exactly those tracks:

        edition_annotations_compatible("Song", "Song (Unplugged Version)")
            -> False   (local has no annotation, candidate has one)
        edition_annotations_compatible("Song", "Song")
            -> True    (both plain)

    so the recording search SKIPS the unplugged recording and takes the
    identically titled STUDIO one. The track then carries the studio
    recording's MBID, and every popularity figure read through it
    (ListenBrainz listens by MBID, Last.fm via the release-scoped match) is
    the studio recording's — the reported "used the wrong version of the
    tracks when doing the popularity scoring".

    The album's OWN annotation is the missing context, so it is derived here
    and used as the fallback for a title that carries none.

    The album NAME is checked first (cheap and authoritative when present,
    e.g. "... (Unplugged)"), then the album's track titles BY MAJORITY.
    """
    from_album = extract_edition_annotation(album_name)
    if from_album:
        return from_album

    counts: dict[str, int] = {}
    for raw in (track_titles or []):
        annotation = extract_edition_annotation(str(raw or ""))
        if annotation:
            counts[annotation] = counts.get(annotation, 0) + 1
    if not counts:
        return None

    # Deterministic tie-break on the annotation text so two equal counts
    # cannot resolve differently between runs.
    annotation, hits = max(counts.items(), key=lambda item: (item[1], item[0]))
    total = sum(counts.values())
    if hits < _ALBUM_ANNOTATION_MIN_TRACKS or hits * 2 < total:
        return None
    return annotation


# Album-level artist placeholders that are never a TRACK artist. Kept as a fixed
# list on purpose: these values are wrong in the ARTIST column whatever the
# compilation-detection settings say, so the behaviour must not depend on config.
TRACK_ARTIST_PLACEHOLDERS = frozenset({
    "various artists", "various", "va", "v/a", "v.a.", "soundtrack", "unknown artist",
})


def is_track_artist_placeholder(value: str | None) -> bool:
    """True when an ARTIST value is an album-level placeholder, not a performer.

    A compilation's tracks are by the individual performers, so "Various Artists"
    is the ALBUM's artist, never the track's. Two consequences this exists for:

    * a MusicBrainz recording search constrained to such an artist returns
      NOTHING — every track of "Little Nicky" was searched as
      ``artist:"Various Artists"`` and came back with ``candidate_count=0``, so
      the recording (and with it the song's real artist) was never found; and
    * when a match IS made by another route, the placeholder must be replaceable
      without a forced metadata pass, because it is not a user edit.
    """
    return str(value or "").strip().casefold() in TRACK_ARTIST_PLACEHOLDERS


def is_compilation_artist(artist: str | None) -> bool:
    """Determine whether an artist string represents a compilation/various-artists release."""
    if not artist:
        return False

    cfg = get_queue_matching_config_v2()

    if not cfg["detect_compilations"]:
        return False

    compilation_artists = {
        normalize_string(a)
        for a in cfg["compilation_artists"]
    }

    return (
        normalize_string(artist)
        in compilation_artists
    )


# =============================================================================
# PRIMARY NORMALIZATION PIPELINES
# =============================================================================

def normalize_title_for_lookup(title: str) -> str:
    """Canonical matching normalization."""
    return normalize_string(
        clean_title(
            title,
            remove_brackets=True,
            remove_single_release=True,
            remove_remaster=True,
        )
    )


def normalize_title_for_mbid_match(title: str) -> str:
    """Bracket-preserving canonical normalization for MusicBrainz MBID matching."""
    return normalize_string(
        clean_title(
            title,
            remove_brackets=False,
            remove_single_release=True,
            remove_remaster=True,
        )
    )


def normalize_title_for_lucene_query(title: str) -> str:
    """Punctuation-free title for MusicBrainz Lucene term queries.

    Punctuation is replaced with a SPACE (not deleted) so it still separates
    tokens: "GOLDEN HOUR: Part.4" must normalise to "golden hour part 4".
    Deleting it produced "golden hour part4", which no longer matches
    MusicBrainz's own tokenisation (the colon/period are token boundaries
    there) and made the unquoted release-group fallback miss punctuation-heavy
    titles.  Runs of whitespace left behind are collapsed at the end.
    """
    if not title:
        return ""

    value = re.sub(r"\s*\([^)]*\bcover\b[^)]*\)", "", title, flags=re.IGNORECASE)
    value = normalize_unicode_punctuation(value.lower())
    value = unicodedata.normalize("NFKD", value)
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = re.sub(r"[^\w\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_title_for_lastfm(title: str) -> str:
    """Lighter normalization for Last.fm."""
    if not title:
        return ""

    value = clean_title(
        title,
        remove_brackets=True,
        remove_single_release=False,
        remove_remaster=True,
    )

    value = (
        value.replace("“", "")
             .replace("”", "")
             .replace("«", "")
             .replace("»", "")
             .replace("–", "-")
             .replace("—", "-")
             .replace("…", "...")
    )

    return normalize_string(value)


def normalize_artist(value: str) -> str:
    value = strip_featured_artist(value)
    return normalize_string(value)


def artist_name_key(value: str) -> str:
    """Comparison key for artist NAMES: ``normalize_artist`` with all spaces removed.

    ⚠️ WHY THIS IS SEPARATE FROM ``normalize_artist``.

    ``normalize_string`` collapses whitespace to one space but never REMOVES it,
    so ``"Pitch Shifter"`` and ``"Pitchshifter"`` never compared equal — and that
    is the reported false rejection: the peer's folder was
    ``Pitchshifter/Pitch Shifter``, three downloads were deleted and the peer
    blocked for an "artist mismatch", and the queue's own rows use both spellings.

    ``normalize_artist`` is used for STORAGE and for dozens of identity
    comparisons, so it must keep the space (`"Simon & Garfunkel"` is not
    `"Simonandgarfunkel"` for display purposes). Only the SEARCH/MATCHING
    comparisons adopt this key, where the question is "is this the same act?"
    and the spacing of a band's name is not evidence either way.

    Returns ``""`` for an empty input, so callers can skip it.
    """
    return re.sub(r"\s+", "", normalize_artist(value))


#: Separators between two credited artists. Deliberately does NOT include a bare
#: ``&`` inside a name handled below — it splits, and "AC/DC" is protected by
#: requiring the ``/`` to be flanked by whitespace.
_ARTIST_CREDIT_SPLIT_RE = re.compile(
    r"\s*(?:,|;|\s&\s|\s+/\s+|\s&\s|\band\b)\s*",
    re.IGNORECASE,
)


def split_artist_credit(value: str) -> list[str]:
    """Split a combined artist credit into the individual artists.

    ``"BTOB, iKON, SF9, THE BOYZ, Stray Kids & ATEEZ"`` -> six names, and
    ``"Powerwolf feat. X"`` -> ``["Powerwolf", "X"]``.

    ⚠️ THE POINT IS THE SEARCH QUERY. A combined credit was sent to Soulseek
    verbatim, so the correct file (found under ``BTOB``) was rejected for
    ``no_artist_evidence`` — no result's artist ever equals the whole joined
    string. Searching the PRIMARY credit and accepting a match on ANY credit
    fixes both directions.

    A guest credit is split on its marker (`feat.`/`ft.`/`featuring`/`with`/
    `w/`) by the same regexes the rest of the app uses, rather than a fourth
    copy. Order is preserved: ``[0]`` is the primary artist.

    Returns ``[]`` for an empty input. A single artist comes back as a
    one-element list, so callers never need a fallback branch.
    """
    text = str(value or "").strip()
    if not text:
        return []

    # Guest credits first: "Powerwolf feat. X & Y" must not become
    # ["Powerwolf", "X", "Y"] with the feature treated as a peer credit.
    guest = re.split(
        r"\s+(?:\[|\()?\s*(?:feat\.?|ft\.?|featuring|with|w/)\s+",
        text,
        flags=re.IGNORECASE,
    )

    names: list[str] = []
    for part in guest:
        for name in _ARTIST_CREDIT_SPLIT_RE.split(part or ""):
            cleaned = str(name or "").strip(" .-")
            # A guest-credit bracket leaves debris like "X)" / "[X".
            cleaned = cleaned.strip("[]()")
            if cleaned and cleaned not in names:
                names.append(cleaned)
    return names


def primary_artist_credit(value: str) -> str:
    """The FIRST credited artist, or the input unchanged.

    The search query uses this: a combined credit searches as its primary act,
    which is what a file is actually filed under.
    """
    names = split_artist_credit(value)
    return names[0] if names else str(value or "").strip()


def clean_artist_name_for_storage(value: str) -> str:
    """Conservative canonicalization for artist/album_artist DB fields."""
    if not value:
        return ""

    cleaned = " ".join(str(value).strip().split())
    if not cleaned:
        return ""

    parts = [
        p.strip()
        for p in re.split(r"\s*[•·]+\s*|\s+[/|;]+\s+", cleaned)
        if p.strip()
    ]
    if len(parts) > 1:
        buckets: dict[str, int] = {}
        for part in parts:
            key = normalize_string(part)
            buckets[key] = buckets.get(key, 0) + 1
        most_common_key = max(buckets, key=lambda k: buckets[k])
        for part in parts:
            if normalize_string(part) == most_common_key:
                cleaned = part
                break

    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9' .-]*", cleaned):
        letters = re.sub(r"[^A-Za-z]+", "", cleaned)
        if letters and (letters.islower() or letters.isupper()):
            cleaned = cleaned.title()

    return " ".join(cleaned.split())


def normalize_album(value: str) -> str:
    return normalize_string(
        clean_title(
            value,
            remove_brackets=True,
            remove_single_release=False,
            remove_remaster=True,
        )
    )


# =============================================================================
# ALBUM-NAME MATCHING (tolerant, but only across real boundaries)
# =============================================================================
#
# ⭐ WHY. The album scan's filter used EXACT string equality, so requesting
# "17: Greatest Hits" never matched Navidrome's "17" (or its "Greatest Hits"),
# and the album was skipped — reported to the user as a name mismatch that did
# not exist. A page's title and Navidrome's own album name legitimately differ.
#
# ⚠️ MATCHING A DIFFERENT ALBUM IS WORSE THAN MATCHING NONE. Every tolerance
# below is anchored on a SEPARATOR, so "Absolution" does NOT match
# "Absolution II" or "Absolution Live" — those are different releases, and a
# loose rule would import the wrong one. A bare space is deliberately NOT a
# boundary.
#
# Separator runs are collapsed to ONE sentinel so that "17: Greatest Hits",
# "17 - Greatest Hits" and "17 (Greatest Hits)" all agree. A word-internal
# hyphen is NOT a separator ("Spider-Man", "Re-Animator").
_ALBUM_SEPARATOR_RE = re.compile(
    r"""
    \s*[:;,.·•|/\\]+\s*          # unambiguous punctuation, spaced or not
    | \s*[\(\[\{]\s*             # an opening bracket
    | \s*[\)\]\}]\s*             # a closing bracket
    | \s+[-–—]+\s+               # a DASHED separator: whitespace both sides
    """,
    re.VERBOSE,
)

#: Stands in for a separator run. A NULL byte cannot occur in a title, so it is
#: never confused with real content.
_ALBUM_SEPARATOR = "\x00"


def album_name_key(value: str) -> str:
    """Comparison key for an album name, with separator runs collapsed.

    Strips trailing edition markers (``strip_album_edition_marker``), folds case
    and whitespace, and replaces every separator run with one sentinel.
    """
    text = strip_album_edition_marker(str(value or ""))
    text = _ALBUM_SEPARATOR_RE.sub(_ALBUM_SEPARATOR, text.casefold())
    return " ".join(text.split()).strip(_ALBUM_SEPARATOR + " ")


def album_names_match(requested: str, candidate: str) -> bool:
    """True when ``candidate`` is the album the user asked for.

    Tolerant about case, spacing, a stripped edition marker and a
    number-ing/subtitle boundary; strict about everything else. Every permitted
    cut must land on a separator, which is what keeps "Absolution" from matching
    "Absolution II". See the notes above for why.

    ⚠️ A TRAILING separator subtitle is a DIFFERENT album, never a spelling of
    the requested one — reported: scanning "MTV Headbangers Ball" also scanned
    "MTV Headbangers Ball - Volume 2" (and the mirror: requesting the volume
    pulled the base album). Tolerance runs to NUMBERED PREFIXES ("17: X" ↔
    "17" ↔ "X"), not to sequels.

    ⚠️ Callers must handle MULTIPLE matches. Asking for "Greatest Hits" matches
    both "17: Greatest Hits" and "18: Greatest Hits", so this cannot identify a
    single album on its own — never assume exactly one hit.
    """
    if not str(requested or "").strip() or not str(candidate or "").strip():
        return False

    want = album_name_key(requested)
    have = album_name_key(candidate)
    if not want or not have:
        return False
    if want == have:
        return True

    sep = _ALBUM_SEPARATOR

    # `want` is `have` plus a separator-introduced suffix ("17" -> "17: X")
    # — but ONLY when the short side is a BARE NUMBER. Navidrome may tag the
    # album by its number alone (the reported Ricky Martin case), while a
    # wordy short side is a different album: "MTV Headbangers Ball - Volume 2"
    # must not pull the base "MTV Headbangers Ball" either.
    if (
        len(want) > len(have)
        and want.startswith(have)
        and want[len(have)] == sep
        and have.isdigit()
    ):
        return True
    # `want` is a separator-introduced SUFFIX of `have` ("X" vs "17: X").
    if len(want) > len(have) and want.endswith(have) and want[len(want) - len(have) - 1] == sep:
        return True
    # `want` is a separator-introduced suffix of `have` ("17: X" vs "X").
    if len(have) > len(want) and have.endswith(want) and have[len(have) - len(want) - 1] == sep:
        return True
    # NOTE: the former FIRST rule — `have` is `want` plus a trailing
    # separator suffix — is deliberately GONE. It is what made the base
    # album's scan swallow "… - Volume 2": a trailing subtitle describes a
    # SEQUEL/SIBLING release, and over-matching is the dangerous direction
    # (the module doctrine above).
    return False


def clean_album_name_for_storage(value: str) -> str:
    """Canonicalization for the album / stored display name.

    Collapses duplicated annotations while PRESERVING the edition, so
    "The Fall of Hearts (tour edition) (tour edition)" becomes
    "The Fall of Hearts (tour edition)" rather than losing the edition.
    Use this before writing an album name to the DB or to file tags.

    Uses `repair_annotations()` rather than `dedupe_annotations()` so
    semantically-duplicate annotations with differing text - "(Recorded
    Live) (Live)" - are collapsed too, not just literal repeats.
    """
    if not value:
        return ""
    return repair_annotations(" ".join(str(value).strip().split()))


# alias
normalize = normalize_title_for_lookup


# =============================================================================
# LIGHT HEURISTICS
# =============================================================================

def detect_cover_and_normalize_title(title: str) -> tuple[bool, str]:
    """Deprecated-lite title probe: is this a COVER, and its lookup form.

    The cover verdict is deliberately ATTRIBUTION-shaped: only a trailing
    bracketed "(X Cover)" / "[Cover Version]" counts. The previous test was a
    bare ``"cover" in title.lower()``, which flagged every song merely
    CONTAINING the word — "Cover Me" was reported as a cover, and a track
    titled "Song (Disturbed Cover)" was too. A falsely flagged cover then had
    its title stripped and its cover flag stored, which is the reported
    "falsely created as a cover". Use ``normalise_scan_track_identity`` when
    you also need the CLEANED title; this function never rewrites the title.
    """
    if not title:
        return False, ""

    normalized = normalize_title_for_lookup(title)
    is_cover = bool(_COVER_ATTRIBUTION_RE.search(title))

    return is_cover, normalized


def normalise_result(result: Any) -> tuple[dict[str, Any], int]:
    """Normalise different service return shapes into (dict, int)."""
    if isinstance(result, tuple) and len(result) == 2:
        payload, status = result
        if isinstance(payload, dict) and isinstance(status, int):
            payload.setdefault("success", status < 400)
            return payload, status

    if isinstance(result, dict):
        status = 200 if result.get("success", True) else 500
        result.setdefault("success", status < 400)
        return result, status

    if isinstance(result, bool):
        return {"success": result}, 200 if result else 500

    if result is None:
        return {"success": True, "result": None}, 200

    return {"success": True, "result": result}, 200


def is_remastered_only_variant(title: str) -> bool:
    if not title:
        return False

    t = title.lower()
    return "remaster" in t or "remastered" in t


def normalise_year_tag(raw_year: str | int | None) -> str:
    """Extract a clean 4-digit year from a potentially longer date string."""
    if not raw_year:
        return ""
    m = re.search(r"((?:19|20)\d{2})", str(raw_year))
    return m.group(1) if m else str(raw_year).strip()


# =============================================================================
# TITLE CLEANUP
# =============================================================================

_COVER_ATTRIBUTION_RE = re.compile(
    r"\s*[\(\[][^\)\]]*cover[^\)\]]*[\)\]]\s*$",
    re.IGNORECASE,
)


def strip_cover_attribution(title: str) -> str:
    """Strip cover attributions from a track title.

    Handles annotations that are no longer at the very end, such as
    ``"Song (Kate Bush Cover) (Live)"`` written by a later live-marker pass.
    """
    if not title:
        return ""
    result = _COVER_ANNOTATION_RE.sub(" ", title)
    result = re.sub(r"\s+", " ", result).strip()
    return result if result else title


_LIVE_SUFFIX_RE = re.compile(
    r"\s*[\(\[](?:[^)\]]*\b)?(?:Live|Acoustic|Unplugged)\b[^)\]]*[\)\]]\s*$",
    re.IGNORECASE,
)


def strip_live_acoustic_suffix(title: str) -> str:
    """Strip a trailing live/acoustic/unplugged annotation from a title.

    Matches the label anywhere inside the trailing bracket, so
    "Song (Recorded Live)" and "Song (Stripped Acoustic)" are handled, not
    only "Song (Live)".
    """
    if not title:
        return ""
    result = title
    for _ in range(4):
        stripped = _LIVE_SUFFIX_RE.sub("", result).strip()
        if stripped == result:
            break
        result = stripped
    return result or title


# =============================================================================
# COVER-DETECTION HELPERS
# =============================================================================

def canonical_track_title(value: str) -> str:
    """Normalize track titles so album/version variants still match canonical recordings."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"\s+-\s+.*$", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def normalize_name(value: str) -> str:
    """Normalize person/group names for robust matching."""
    if not value:
        return ""
    normalized = value.lower().strip()
    normalized = normalized.replace("'", "'")
    normalized = re.sub(r"\b(the|and)\b", " ", normalized)
    normalized = re.sub(r"[^a-z0-9\s]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _resolve_artist_alias(name: str) -> str:
    """Resolve one name through the artist-alias map; NEVER raise.

    Cover detection calls ``names_match`` in tight loops over MusicBrainz
    results, so this must degrade to the input (the pre-alias behaviour)
    whenever the alias service is unavailable — a broken alias map must not
    break matching. The service caches the whole table, so after the first
    load this is a dict lookup.
    """
    if not name:
        return name or ""
    try:
        from services.metadata.artist_alias_service import resolve_artist_alias

        return resolve_artist_alias(name)
    except Exception:
        return name


def names_match(left: str, right: str) -> bool:
    """Match names with token overlap to handle middle names and variants.

    ⭐ ALIAS MERGE: names registered as alternate names of the SAME artist
    (Electric Callboy / Eskimo Callboy) resolve to one canonical name first,
    so the cover detector cannot report a band's own recording under its other
    name as a cover. With no aliases registered the resolution is a lookup on
    an empty map and the behaviour is exactly what it was before.
    """
    left = _resolve_artist_alias(left) or left
    right = _resolve_artist_alias(right) or right
    left_norm = normalize_name(left)
    right_norm = normalize_name(right)
    if not left_norm or not right_norm:
        return False
    if left_norm == right_norm:
        return True
    left_tokens = {t for t in left_norm.split() if len(t) > 1}
    right_tokens = {t for t in right_norm.split() if len(t) > 1}
    if not left_tokens or not right_tokens:
        return False
    if left_tokens <= right_tokens or right_tokens <= left_tokens:
        return True
    intersection = left_tokens & right_tokens
    return len(intersection) >= max(2, min(len(left_tokens), len(right_tokens)))


def normalize_writer_credits(writers: list[str]) -> list[str]:
    """Split combined writer credits and dedupe names."""
    normalized: list[str] = []
    for writer in writers or []:
        text = str(writer or "").strip()
        if not text:
            continue
        parts = re.split(r"\s*[;/,&]|\s+and\s+", text, flags=re.IGNORECASE)
        for part in parts:
            name = re.sub(r"^\(+|\)+$", "", part.strip())
            if name and name not in normalized:
                normalized.append(name)
    return normalized


# =============================================================================
# DISCOGS CLEANUP
# =============================================================================

DISCOGS_ARTIST_ID_RE = re.compile(r"\[a\d+\]")

DISCOGS_ORPHANED_AKA_RE = re.compile(
    r"\baka\s*(?=\s*\(|,|\.|$)",
    re.IGNORECASE,
)

DISCOGS_LEADING_AKA_RE = re.compile(
    r"^\s*aka\s+",
    re.IGNORECASE,
)


def clean_discogs_biography(text: str) -> str:
    """Clean Discogs biography text."""
    if not text:
        return ""

    cleaned = DISCOGS_ARTIST_ID_RE.sub("", text)
    cleaned = DISCOGS_ORPHANED_AKA_RE.sub("", cleaned)
    cleaned = DISCOGS_LEADING_AKA_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)

    return cleaned.strip()


_TITLE_VARIANT_SPLIT_RE = re.compile(r"\s+(?:/|\+|//)\s+")
_TITLE_VARIANT_BRACKET_RE = re.compile(r"[\(\[]([^\)\]]+)[\)\]]")


def title_matching_variants(value: str) -> list[str]:
    """Alternative titles that legitimately name the same track.

    Covers two common MusicBrainz/file-tag forms:
    * bracket aliases: ``"멋 (The Real)"`` -> ``["멋 (The Real)", "The Real"]``;
    * medley / combined titles: ``"Karmageddon / Sultão das Matas"`` ->
      the full title and each side of `` / `` or `` + ``.
    """
    text = str(value or "").strip()
    if not text:
        return []
    out: list[str] = []

    def _add(candidate: str) -> None:
        cleaned = str(candidate or "").strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)

    def _expand(candidate: str) -> None:
        _add(candidate)
        parts = _TITLE_VARIANT_SPLIT_RE.split(candidate)
        if len(parts) > 1:
            for part in parts:
                _add(part)

    _expand(text)
    for bracketed in _TITLE_VARIANT_BRACKET_RE.findall(text):
        _expand(bracketed)
    return out


def normalize_core_title(value: str) -> str:
    """Strict title normalization for matching.

    ⚠️ A TITLE THAT IS ENTIRELY PARENTHESISED MUST NOT NORMALISE TO "".

    Reported from the discard list: *"(Dust)"* and *"(I Died)"*. Both queue item
    and file carry the same title, yet every one was discarded as "Different
    song". ``clean_title(remove_brackets=True)`` deleted the WHOLE title —
    ``"(Dust)"`` → ``""`` — and ``_simple_similarity("", "")`` returns 0.0, so a
    file could not match ITSELF. The bracket is punctuation around the real
    title here, not a removable annotation.

    So when stripping the brackets would leave nothing, the bracketed content IS
    the title. Only the no-content case falls through (a title that genuinely
    was nothing but an empty pair of brackets).
    """
    cleaned = clean_title(
        value,
        remove_brackets=True,
        remove_single_release=False,
        remove_remaster=False,
    )
    if not cleaned.strip():
        # Recover the text INSIDE the brackets rather than losing the title.
        bracketed = re.findall(r"[\(\[]([^\)\]]+)[\)\]]", str(value or ""))
        if bracketed:
            cleaned = " ".join(part.strip() for part in bracketed if part.strip())
    return normalize_string(cleaned)


def normalize_core_filename(value: str) -> str:
    value = re.sub(
        r"\.[a-z0-9]{2,5}$",
        "",
        value or "",
        flags=re.IGNORECASE,
    )
    value = strip_brackets(value)
    # ``normalize_string`` keeps ``_`` because ``\w`` includes it, which left
    # scene filenames like ``16-Dropkick_Murphys-Skinhead_on_the_MBTA`` as one
    # fused token ("dropkick_murphys", "skinhead_on_the_mbta") and rejected
    # correctly named files. Underscores are filename separators, not letters.
    value = value.replace("_", " ")
    return normalize_string(value)


# ============================================================
# TRACK PREFIX CLEANUP
# ============================================================

def strip_track_number_prefix(title: str) -> str:
    """Remove leading track numbers and trailing Soulseek IDs."""
    if not title:
        return title

    cleaned = re.sub(
        r'^\d+(?:\s*-\s*\d+)?\s*[-\.]\s*',
        '',
        title
    ).strip()

    cleaned = re.sub(r'_\d{12,}$', '', cleaned).strip()

    return cleaned if cleaned else title


# ============================================================
# TEXT NORMALIZATION FOR MATCHING
# ============================================================

def normalize_match_text(value: str) -> str:
    if not value:
        return ""

    normalized = value.lower().strip()
    normalized = strip_track_number_prefix(normalized)

    replacements = {
        "&": "and",
        "’": "'",
        "`": "'",
        "-": " ",
        "_": " ",
        "/": " ",
        "(": " ",
        ")": " ",
        "[": " ",
        "]": " ",
    }

    for src, dst in replacements.items():
        normalized = normalized.replace(src, dst)

    return " ".join(normalized.split())


# ============================================================
# TRACK/DISC EXTRACTION (FROM TAGS)
# ============================================================

def extract_track_disc(
    value: str,
    *,
    is_filename: bool = False,
) -> tuple[int | None, int | None]:
    """Extract (track_number, disc_number)."""
    if not value:
        return None, None

    text = value
    if is_filename:
        text = os.path.splitext(os.path.basename(value))[0]

    text = str(text).strip()

    match = re.match(
        r"^\s*(\d{1,2})\s*[-/\.]\s*(\d{1,3})",
        text,
    )
    if match:
        try:
            return int(match.group(2)), int(match.group(1))
        except ValueError:
            return None, None

    match = re.match(r"^\s*(\d{1,3})", text)
    if match:
        try:
            return int(match.group(1)), None
        except ValueError:
            return None, None

    return None, None


def _coerce_position_to_int(value: Any, default: int) -> int:
    """Convert MusicBrainz position strings into an integer."""
    raw = str(value or '').strip()
    if not raw:
        return default
    if raw.isdigit():
        return int(raw)
    match = re.search(r"\d+", raw)
    if match:
        return int(match.group(0))
    return default


def sanitize_path(value: str) -> str:
    """Sanitize any string to be safe for OS file systems."""
    if not value:
        return "Unknown"
    # ⚠️ BOTH separators are replaced: "/" is a directory separator on every
    # platform, so leaving it in a segment turned a name like "AC/DC" into two
    # directories.
    clean = re.sub(r'[<>:"|?*\\/]', '_', value)
    clean = "".join(ch for ch in clean if ord(ch) >= 32)
    return clean.strip().strip(".")


def normalize_album_artist(value: str) -> str:
    """Canonical VA/Various Artists handling."""
    key = " ".join(str(value or "").lower().split())
    if any(key == v or key.startswith(f"{v} ") for v in ["various", "various artists", "va", "v/a"]):
        return "Various Artists"
    return value.strip()


def safe_int(value: Any, default: int = 0) -> int:
    """Safely convert a value to int, returning *default* on failure."""
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_str(value: Any, default: str = "") -> str:
    """Safely convert a value to string, returning *default* on failure."""
    if value is None:
        return default
    return str(value)


def queue_duration_seconds(value: Any) -> float | None:
    """Normalize a download_queue ``duration`` value to seconds."""
    if value is None or value == "":
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value / 1000 if value >= 3000 else value


#: A track's duration is stored in SECONDS in ``tracks.duration``: both writers
#: copy Navidrome/Subsonic's own ``duration`` field, which the Subsonic API
#: specifies in seconds (``scanning/metadata_extractor.py`` and
#: ``db/repositories/navidrome.py``). MusicBrainz instead reports ``length`` in
#: MILLISECONDS. Anything at or below this many seconds is therefore treated as
#: seconds and left alone; above it, the value can only be milliseconds.
#:
#: The threshold is one HOUR on purpose: a genuine long track (an 11-minute
#: epic at 700s) must never be misread as 0.7s. Matches
#: ``popularity/stages/finalise_stage.py::_track_duration_seconds``.
_DURATION_MS_THRESHOLD_SECONDS = 3600


def track_duration_seconds(value: Any) -> float | None:
    """Normalise ANY track duration to SECONDS, or None when unusable.

    Use this for every duration COMPARISON. The two sources disagree on unit —
    ``tracks.duration`` is seconds, MusicBrainz ``length`` is milliseconds — and
    comparing them raw makes every track look different:

        abs(240 - 240000) > 2000   # always true, for an EXACT 4:00 match

    which is why a duration check can appear to be "not running" while in fact
    it fires on every track, correct or not.

    Returns None for a missing, empty, zero or negative value — a duration that
    is not known cannot be compared, and reporting it as a difference would be
    a false positive.
    """
    if value is None or value == "":
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    if seconds > _DURATION_MS_THRESHOLD_SECONDS:
        seconds = seconds / 1000.0
    return seconds if seconds > 0 else None


def format_duration_mmss(value: Any) -> str:
    """Render a duration (seconds OR milliseconds) as ``m:ss``.

    Returns ``""`` when the value is unusable, so callers can fall back to a
    placeholder rather than printing "None" or a raw millisecond count.
    """
    seconds = track_duration_seconds(value)
    if seconds is None:
        return ""
    total = int(round(seconds))
    return f"{total // 60}:{total % 60:02d}"


def is_valid_version(track_title: str, allow_live_remix: bool = False) -> bool:
    """Validate track version against blacklist and whitelist."""
    title = track_title.lower()
    blacklist = {"live", "remix", "mix", "edit", "rework", "bootleg"}
    whitelist = {"remaster"}
    if allow_live_remix:
        blacklist = blacklist - {"live", "remix"}
    if any(b in title for b in blacklist) and not any(w in title for w in whitelist):
        return False
    return True


# =============================================================================
# SCAN-TIME TRACK IDENTITY
#
# One pass that decides what a track IS, from the messy shapes a library
# carries, and returns the canonical fields the scan persists:
#
#   artist        "Evanescence feat. 12 Stones"
#                 — a featured credit found in the TITLE is MOVED onto the
#                   artist ("Bring Me To Life feat 12 stones" -> artist gains
#                   "feat. 12 Stones", title becomes "Bring Me To Life").
#   title         "Bring Me To Life"
#                 — the credit, a "(X Cover)" attribution and a remaster
#                   marker are all removed.
#   album_artist  "Evanescence"
#                 — the PRIMARY artist; never replaced by the track artist, and
#                   left completely alone for a various-artists compilation.
#
# Applied by the SCAN only (``services.popularity.scan_hooks``), which is where
# the reported problem lives: a Navidrome import stores whatever the file says,
# and the scan is what decides the canonical record the DB and the file tags
# then share.
# =============================================================================

# feat./ft./featuring ONLY. "with", "w/" and "&" are deliberately excluded from
# TITLES: "Me & You" and "Dance with the Devil" are song titles, not credits.
# (``strip_featured_artist`` must stay permissive on the ARTIST field, where
# "X & Y" really is a second credited artist.)
TITLE_FEATURED_CREDIT_RE = re.compile(
    r"""
    \s+
    (?:\[|\()?\s*
    (?:feat\.?|ft\.?|featuring)
    \s+
    (?P<guest>[^\]\)\[]+?)
    \s*
    (?:\]|\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

# A featured credit ALREADY on the artist field — narrow on purpose (see above),
# and used only to decide whether appending a guest would double it up.
_ARTIST_FEATURED_RE = re.compile(r"\b(?:feat\.?|ft\.?|featuring)\s+\S", re.IGNORECASE)

FEATURED_JOIN = "feat."


def _clean_featured_name(name: str) -> str:
    """Tidy a guest name lifted out of a title."""
    text = re.sub(r"\s+", " ", str(name or "").strip()).strip(" .,;:-–—")
    if not text:
        return ""
    # Capitalise ONLY an entirely lower-case credit ("12 stones" -> "12 Stones").
    # Casing is otherwise preserved, because ``str.title()`` destroys names like
    # "MC Solaar" and "will.i.am" — the guard below skips any credit holding a
    # character other than a word character, space, apostrophe or hyphen, and
    # "will.i.am" carries dots.
    if text == text.lower() and not re.search(r"[^\w\s'\-]", text):
        text = text.title()
    return text


def extract_featured_credit(title: str) -> tuple[str, str]:
    """Split a trailing "feat. X" credit off a TITLE.

    Returns ``(title_without_credit, guest)``; ``guest`` is "" when the title
    carries no credit, and the title is NEVER emptied — a title that is nothing
    but a credit is returned unchanged.
    """
    text = str(title or "").strip()
    if not text:
        return "", ""
    match = TITLE_FEATURED_CREDIT_RE.search(text)
    if not match:
        return text, ""
    guest = _clean_featured_name(match.group("guest"))
    cleaned = text[: match.start()].strip().rstrip("-–—,;:")
    if not guest or not cleaned.strip():
        return text, ""
    return cleaned.strip(), guest


def build_featured_artist(artist: str, guest: str) -> str:
    """Append a featured credit to an artist, never duplicating one."""
    base = str(artist or "").strip()
    guest = str(guest or "").strip()
    if not guest:
        return base
    if not base:
        return f"{FEATURED_JOIN} {guest}"
    if _ARTIST_FEATURED_RE.search(base):
        return base
    return f"{base} {FEATURED_JOIN} {guest}"


def normalise_scan_track_identity(
    *,
    artist: str,
    title: str,
    album_artist: str = "",
    is_va_compilation: bool = False,
) -> dict[str, Any]:
    """Canonical ``title`` / ``artist`` / ``album_artist`` for one scanned track.

    Reported cases this covers:

    * ``"Evanescence - Bring Me To Life feat 12 stones"`` becomes artist
      ``"Evanescence feat. 12 Stones"`` with title ``"Bring Me To Life"``, while
      the album artist stays ``"Evanescence"``.
    * a title falsely carrying a cover attribution — ``"Song (Disturbed
      Cover)"`` — loses the wording, and the flag it caused is reported back so
      the caller can clear a verdict that came from it.
    * ``"Song (Remastered)"`` / ``"Song (Remastered 2026)"`` /
      ``"Song - 2026 Remastered"`` lose the marker. Per the agreed rule the year
      inside the marker is DISCARDED — the track's years come from
      MusicBrainz, never from a title.

    ``album_artist`` is only ever the PRIMARY artist: an existing album artist
    keeps its own value (a featured credit on it is stripped), and it is filled
    from the primary track artist only when it was empty. A various-artists
    compilation keeps whatever album artist it has — a compilation's album
    artist is the compilation's, never the track's.
    """
    original_title = str(title or "").strip()
    original_artist = str(artist or "").strip()
    original_album_artist = str(album_artist or "").strip()

    clean_title = original_title
    had_cover = False
    had_remaster = False
    # Bounded loop: "Song (Disturbed Cover) (2011 Remastered)" is two trailing
    # markers, and stripping one exposes the next. Neither stripper can empty a
    # title (each returns its input when the result would be blank), so a
    # degenerate title like "(Remastered)" survives untouched.
    for _ in range(4):
        before = clean_title
        stripped = strip_remaster_suffix(clean_title)
        if stripped and stripped != clean_title:
            clean_title = stripped
            had_remaster = True
        stripped = strip_cover_attribution(clean_title)
        if stripped and stripped != clean_title:
            clean_title = stripped
            had_cover = True
        if clean_title == before:
            break
    clean_title = clean_title or original_title

    title_without_credit, guest = extract_featured_credit(clean_title)
    if guest:
        clean_title = title_without_credit

    new_artist = build_featured_artist(original_artist, guest)
    primary_artist = strip_featured_artist(new_artist).strip() or new_artist

    if is_va_compilation:
        final_album_artist = original_album_artist
    elif original_album_artist:
        final_album_artist = (
            strip_featured_artist(original_album_artist).strip() or primary_artist
        )
    else:
        final_album_artist = primary_artist

    return {
        "title": clean_title,
        "artist": new_artist,
        "album_artist": final_album_artist,
        "featured_artist": guest,
        "title_had_featured_credit": bool(guest),
        # True when the artist ALREADY carried a featured credit. Callers that
        # write ``album_artist`` must not act on it in that case: the album key
        # is ``COALESCE(NULLIF(album_artist,''), artist)``, so changing the
        # artist spelling (or filling an empty album artist) for a credit-laden
        # artist would move the whole album to a different key mid-scan.
        "artist_already_had_credit": bool(_ARTIST_FEATURED_RE.search(original_artist)),
        # True when a cover ATTRIBUTION was removed from the title — the caller
        # uses it to clear a cover verdict that wording had caused.
        "title_had_cover_wording": had_cover,
        "title_had_remaster_wording": had_remaster,
    }


def album_artist_key_variants(artist: str) -> list[str]:
    """Album-key spellings that must ALL be honoured for one artist.

    The album key used throughout the app is
    ``COALESCE(NULLIF(album_artist, ''), artist)``, and the scan RELOCATES a
    featured credit from the title onto ``artist``. For a row whose
    ``album_artist`` is empty that changes the key from "X feat. Y" to "X", so
    an album-scoped lookup issued with the pre-move spelling would silently find
    NOTHING for exactly the albums the relocation touched — no file-tag sync, no
    release MBID, no extended metadata. Callers therefore match against every
    spelling this returns.
    """
    keys: list[str] = []
    for candidate in (
        str(artist or "").strip(),
        strip_featured_artist(str(artist or "")).strip(),
    ):
        if candidate and candidate not in keys:
            keys.append(candidate)
    return keys


# =============================================================================
# DUPLICATE-TRACK DETECTION (shared)
# =============================================================================

#: File-name keywords that mark a DIFFERENT VERSION of the same song.
#: Two copies of a title are duplicates only when their file names carry the
#: SAME variant keywords (or none): ``Song.mp3`` + ``Song (instrumental).mp3``
#: are two recordings of one title, not a double download. Used by the
#: artist-corrections duplicate groups (``artist_service``) and the album
#: page's duplicate flags (``album_missing_service.find_duplicate_tracks``)
#: so both surfaces always agree on what "duplicate" means.
DUPLICATE_VARIANT_KEYWORDS: tuple[str, ...] = (
    "instrumental", "karaoke", "a cappella", "acapella",
    "acoustic", "demo", "orchestral", "symphonic",
)


def file_version_variant_key(file_path: str) -> frozenset[str]:
    """The version-variant keywords present in a file's NAME (lowercased)."""
    name = os.path.basename(str(file_path or "")).lower()
    return frozenset(
        kw for kw in DUPLICATE_VARIANT_KEYWORDS
        if re.search(r"\b" + re.escape(kw) + r"\b", name)
    )
