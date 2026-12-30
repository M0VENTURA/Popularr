"""Which ``evidence_policy`` keys the selector actually reads.

⭐ WHY THIS EXISTS
------------------
``evidence_policy`` documents a dozen selection rules. The loader used to
DISCARD the whole block, so every rule in it was inert and editing the file
changed nothing. That was fixed for SOME keys — but there was no test preventing
the rest from sitting there as prose that no code honours, and ``tag_dilution``
was found declaring a precise formula that nothing applies.

So every key is classified here, and the test proves each classification:

  READ         the selector reads it from the vocabulary block
  UNUSED       declared as spec, deliberately not implemented, marked "_unused"
  CONFIG_OWNED a rule whose numbers live in config.yaml, not in this block

⚠️ MATCH A CODE SHAPE, NOT A BARE NAME. Grepping a name has matched comments and
docstrings three times in this codebase, so the source is stripped of comments
and docstrings before matching, and the pattern must be a real key access.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from services.enrichment.genre_vocabulary import validate_vocabulary

ROOT = Path(__file__).resolve().parents[1]
VOCAB_PATH = ROOT / "services" / "enrichment" / "genre_vocabulary.json"
SELECTOR = ROOT / "services" / "enrichment" / "genre_selection.py"
CONFIG = ROOT / "helpers" / "config_helpers.py"

READ = "READ"
UNUSED = "UNUSED"
CONFIG_OWNED = "CONFIG_OWNED"

#: evidence_policy key -> (classification, where it is honoured, pattern).
#:
#: ``pattern`` is a regex asserted against COMMENT-STRIPPED source, so deleting
#: the code fails this test instead of leaving a stale claim behind.
CLASSIFICATION: dict[str, tuple[str, Path | None, str | None]] = {
    # ---- read straight off the vocabulary block -------------------------
    "positions": (READ, SELECTOR, r'policy\.get\("positions"\)'),
    "collection_policy": (READ, SELECTOR, r'policy\.get\("collection_policy"\)'),
    "source_value_level": (READ, SELECTOR, r'policy\.get\("source_value_level"\)'),
    "release_type_weights": (READ, SELECTOR, r'policy\.get\("release_type_weights"\)'),
    "position_4": (READ, SELECTOR, r'policy\.get\("position_4"\)'),
    # ---- declared as spec, deliberately not implemented ------------------
    "tag_dilution": (UNUSED, None, None),
    "artist_only": (UNUSED, None, None),
    "corroboration": (UNUSED, None, None),
    "hybrid_support": (UNUSED, None, None),
    "default_scope": (UNUSED, None, None),
    "source_levels": (UNUSED, None, None),
    # ---- the numbers for these live in config.yaml ----------------------
    #: ``entity_weights``/``level_weights`` are compiled into
    #: ``DEFAULT_ENTITY_WEIGHTS`` and read from the settings object, not re-read
    #: from this block; ``source_groups`` is compiled into ``SOURCE_GROUP_OF``.
    "level_weights": (CONFIG_OWNED, CONFIG, r"evidence_level_weights"),
    "source_groups": (CONFIG_OWNED, ROOT / "services" / "enrichment" / "genre_vocabulary.py", r"SOURCE_GROUP_OF"),
    "markers": (CONFIG_OWNED, SELECTOR, r'policy\.get\("markers"\)'),
}

#: Keys that must carry an explicit "_unused" note in the JSON.
MUST_BE_MARKED = {k for k, (kind, _, _) in CLASSIFICATION.items() if kind == UNUSED}


def _strip_comments(source: str) -> str:
    """Drop ``#`` comments and docstrings so a mention cannot satisfy a check."""
    without_docstrings = re.sub(r'"""[\s\S]*?"""', "", source)
    return "\n".join(line.split("#", 1)[0] for line in without_docstrings.splitlines())


@pytest.fixture(scope="module")
def policy() -> dict:
    return json.loads(VOCAB_PATH.read_text(encoding="utf-8"))["evidence_policy"]


def test_every_declared_key_is_classified(policy):
    """A new key must be classified — never silently inert."""
    declared = {k for k in policy if not str(k).startswith("_")}
    assert declared - set(CLASSIFICATION) == set(), (
        f"unclassified evidence_policy keys: {sorted(declared - set(CLASSIFICATION))}; "
        "say whether the selector reads them, or mark them '_unused'"
    )
    assert set(CLASSIFICATION) - declared == set(), (
        f"classification for keys the vocabulary no longer has: "
        f"{sorted(set(CLASSIFICATION) - declared)}"
    )


def test_every_read_claim_names_real_code(policy):
    """A READ must point at code that still exists, not at a stale docstring."""
    for key, (kind, path, pattern) in CLASSIFICATION.items():
        if kind != READ:
            continue
        assert path is not None and pattern is not None
        source = _strip_comments(path.read_text(encoding="utf-8"))
        assert re.search(pattern, source), (
            f"evidence_policy.{key} is classified READ but {pattern!r} is not in "
            f"{path.name}"
        )


def test_config_owned_keys_are_honoured_from_config(policy):
    """A CONFIG_OWNED rule must have a real reader somewhere."""
    for key, (kind, path, pattern) in CLASSIFICATION.items():
        if kind != CONFIG_OWNED:
            continue
        assert path is not None and pattern is not None
        source = _strip_comments(path.read_text(encoding="utf-8"))
        assert re.search(pattern, source), (
            f"evidence_policy.{key} is classified CONFIG_OWNED but {pattern!r} is "
            f"not in {path.name}"
        )


@pytest.mark.parametrize("key", sorted(MUST_BE_MARKED))
def test_an_unimplemented_key_says_so(policy, key):
    """Failed loudly rather than reading as live behaviour."""
    block = policy[key]
    assert "_unused" in block, (
        f"evidence_policy.{key} has no implementation, so it must carry an "
        "'_unused' note saying so"
    )
    assert "NOT IMPLEMENTED" in block["_unused"].upper()


def test_the_vocabulary_still_validates(policy):
    data = json.loads(VOCAB_PATH.read_text(encoding="utf-8"))
    assert validate_vocabulary(data) == []
