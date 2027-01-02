"""ALBUM-FIRST + v2 — READ-ONLY dry run. Writes nothing, ever.

Run inside the app container (the DB is not reachable from the host):

    python tools/album_first_dry_run.py                 # database
    python tools/album_first_dry_run.py --csv report.csv   # offline CSV fallback

Rules implemented (per the approved review)
  1. NEVER BLANK — if the resolved set is empty and the track already has genres,
     keep them and mark NEEDS_EVIDENCE. Applies to studio and VA.
  2. METAL/ROCK ARBITRATION AT ALBUM LEVEL — the album only swings to a family
     when a MAJORITY of its tracks individually favour that family.
  3. PUNK — a bare "Hardcore" value from Discogs/MusicBrainz/ListenBrainz on a
     list that also names Rock/Punk (and no metal-family value) maps to
     `hardcore_punk` via
     `services.enrichment.genre_selection._hardcore_is_punk_in_context`.

⚠️ NOT APPLIED, NOT WRITTEN. ``session.rollback()`` and no UPDATE is emitted.
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:  # the selector logs per-album debug lines through structlog
    import structlog

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.enrichment import genre_audit  # noqa: E402
from services.enrichment import genre_selection as gs  # noqa: E402
from services.enrichment.genre_approval import (  # noqa: E402
    classify_genre_change,
    family_corroboration,
)
from services.enrichment.genre_vocabulary import (  # noqa: E402
    get_vocabulary,
    normalize_token,
)

SOURCE_COLUMNS = {
    "musicbrainz_genres": ("musicbrainz", "metabrainz"),
    "listenbrainz_genres": ("listenbrainz", "metabrainz"),
    "lastfm_tags": ("lastfm", "lastfm"),
    "discogs_genres": ("discogs", "discogs"),
    "wikidata_genres": ("wikidata", "wikidata"),
    "audiodb_genres": ("audiodb", "audiodb"),
    "manual_genres": ("manual", "manual"),
}
TARGETS = ["melodic_metalcore", "melodic_death_metal", "viking_metal",
           "traditional_doom_metal", "symphonic_black_metal", "epic_doom_metal",
           "melodic_black_metal", "progressive_death_metal", "melodic_hardcore",
           "deathcore", "celtic_metal", "pagan_metal", "technical_death_metal",
           "technical_thrash_metal"]
FIXTURES = [("killswitch engage", "melodic_metalcore"), ("gojira", "progressive_death_metal"),
           ("candlemass", "traditional_doom_metal"), ("opeth", "progressive_death_metal"),
           ("cruachan", "celtic_metal"), ("finntroll", "viking_metal"),
           ("dropkick murphys", "celtic_punk"),
           # Monster Magnet's stored evidence names stoner/hard/psychedelic/space
           # ROCK, never "stoner metal" — and ``stoner_metal`` has no compose_from
           # recipe, so it can only be selected when a source names it. The
           # fixture asserts what the evidence supports (Last Patrol -> Stoner
           # Rock); expecting stoner_metal was an unreachable expectation.
           ("monster magnet", "stoner_rock")]
COMP = re.compile(r"\b(greatest hits|best of|the best|anthology|collection|box set|"
                  r"essential|very best|singles collection|rarities|b-sides|bsides|hits)\b", re.I)
COV = re.compile(r"\b(covers?|tribute|karaoke)\b", re.I)

vocab = get_vocabulary()
SETTINGS = gs.SelectionSettings(**{**gs.SelectionSettings().__dict__,
    "source_weights": {**gs.DEFAULT_SOURCE_WEIGHTS, "lastfm": 0.0}})

_VOCAB_KINDS = ("genre", "mood", "geography", "attribute", "content", "junk", "unknown")
_VOCAB_KIND_COUNTS = defaultdict(Counter)
_VOCAB_ALIAS_FOLDS = Counter()
_VOCAB_ALIAS_BY_SOURCE = Counter()
_VOCAB_UNKNOWN = Counter()
_VOCAB_JUNK = Counter()
_RULE_COUNTS = Counter()
_REMOVAL_REASONS = Counter()
_REMOVAL_TRIGGERS = Counter()
_ANCESTOR_CACHE: dict[str, set[str]] = {}


def _reset_report_stats() -> None:
    _VOCAB_KIND_COUNTS.clear()
    _VOCAB_ALIAS_FOLDS.clear()
    _VOCAB_ALIAS_BY_SOURCE.clear()
    _VOCAB_UNKNOWN.clear()
    _VOCAB_JUNK.clear()
    _RULE_COUNTS.clear()
    _REMOVAL_REASONS.clear()
    _REMOVAL_TRIGGERS.clear()
    _ANCESTOR_CACHE.clear()


def _record_raw_classification(source: str, raw) -> None:
    """Tally one provider value's classification for the funnel table.

    ⚠️ SPLIT LIKE THE PIPELINE. The selector splits compound provider values
    ("alternative/indie rock", "Funk / Soul") before classifying — it resolves
    them to Alternative Rock + Indie Rock, Funk + Soul. Recording the RAW value
    here (as this used to) reported those as "unknown" even though they
    resolve, so the funnel's unknown column and "top unknown values" overstated
    the gaps; the report's unmapped-values diagnostic had the same bug and was
    fixed the same way. A value the splitter drops outright ("& Country" —
    a split leftover) records nothing, exactly like the pipeline.
    """
    try:
        from services.enrichment.genre_normalization import split_genre_value
    except Exception:
        split_genre_value = None
    tokens = split_genre_value(raw) if split_genre_value else [raw]
    for token in tokens:
        _record_one_classification(source, token)


def _record_one_classification(source: str, raw) -> None:
    try:
        classified = vocab.classify(raw)
    except Exception:
        return
    kind = str(getattr(classified, "kind", "") or "unknown")
    if kind not in _VOCAB_KINDS:
        kind = "unknown"
    _VOCAB_KIND_COUNTS[source][kind] += 1
    canonical = str(getattr(classified, "canonical", "") or "")
    if kind == "genre" and canonical:
        key = normalize_token(raw)
        if key and key != canonical:
            _VOCAB_ALIAS_FOLDS[(key, canonical)] += 1
            _VOCAB_ALIAS_BY_SOURCE[source] += 1
    elif kind == "unknown":
        _VOCAB_UNKNOWN[(source, str(raw))] += 1
    elif kind == "junk":
        _VOCAB_JUNK[str(raw)] += 1


def _ancestors_of(cid: str) -> set[str]:
    if cid not in _ANCESTOR_CACHE:
        entry = vocab.genres.get(cid)
        try:
            _ANCESTOR_CACHE[cid] = set(entry.ancestors(vocab.genres)) if entry else set()
        except Exception:
            _ANCESTOR_CACHE[cid] = set()
    return _ANCESTOR_CACHE[cid]


def _specificity_trend(before: set[str], after: set[str]) -> str:
    before, after = set(before), set(after)
    demoted = any(
        cid not in after and bool(_ancestors_of(cid) & after) for cid in before
    )
    refined = any(
        cid not in before and bool(_ancestors_of(cid) & before) for cid in after
    )
    if demoted and refined:
        return "mixed"
    if demoted:
        return "demoted"
    if refined:
        return "refined"
    return "other"


def _split_one_cell(v):
    if v is None:
        return []
    if isinstance(v, dict):
        for key in ("name", "display", "genre", "title"):
            if v.get(key):
                return [str(v[key]).strip()]
        return [str(x).strip() for x in v.values() if str(x).strip()]
    if isinstance(v, (list, tuple, set)):
        out = []
        for item in v:
            out.extend(_split_one_cell(item))
        return out
    text = str(v).strip()
    if not text or text.lower() in {"[]", "{}", "null", "none"}:
        return []
    if text[0] in "[{":
        parsed = None
        for loader in (json.loads, ast.literal_eval):
            try:
                parsed = loader(text)
                break
            except Exception:
                continue
        if isinstance(parsed, (list, tuple, set)):
            out = []
            for item in parsed:
                out.extend(_split_one_cell(item))
            return out
        if isinstance(parsed, dict):
            return _split_one_cell(parsed)
    # Stored provider columns also use JSON lists; legacy/CSV cells use
    # pipes/semicolons; the written ``genres`` column is comma-joined.
    return [p.strip() for p in re.split(r"[|;,]", text) if p.strip()]


def split_cell(v):
    out = []
    seen = set()
    for item in _split_one_cell(v):
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def canon(d):
    try:
        c = vocab.classify(d)
        return c.canonical if c and c.canonical else None
    except Exception:
        return None


def canon_set(displays):
    return {c for c in (canon(d) for d in displays) if c}


def spec(cid):
    e = vocab.genres.get(cid)
    return e.specificity if e else 0


def is_marker(cid):
    e = vocab.genres.get(cid)
    try:
        return bool(e and e.scope.is_marker)
    except Exception:
        return cid in {"christmas", "soundtrack", "comedy"}


def family_of(cid):
    e = vocab.genres.get(cid)
    if not e:
        return ""
    try:
        return e.family_of(vocab.genres) or ""
    except Exception:
        return e.family or ""


def core_of(ids):
    return {i for i in ids if not is_marker(i)}


def dominant_family(ids):
    """The family holding most of a genre set — NOT the first alphabetically.

    Ties are broken alphabetically so the metric is deterministic: set iteration
    order otherwise made a 1-1 tie look like a change.
    """
    counts = Counter(family_of(i) for i in ids if family_of(i))
    if not counts:
        return ""
    top = max(counts.values())
    return sorted(f for f, n in counts.items() if n == top)[0]


#: Entity level of each stored column for the canonical selector. Pooled album
#: evidence is ``@album`` for track/release sources and ``@artist`` for the
#: artist-scoped lookups; a single track's own evidence uses its real level
#: (Discogs = release, AudioDB/Wikidata = artist).
_ENTITY_BY_SOURCE = {"discogs": "album", "audiodb": "artist", "wikidata": "artist"}


def selector_map(prov, *, pooled=False):
    out = {}
    for src, vals in (prov or {}).items():
        entity = _ENTITY_BY_SOURCE.get(src, "track")
        if pooled and entity == "track":
            entity = "album"
        out[f"{src}@{entity}"] = vals
    return out


def resolve(source_map, album_title="", family_majority=None, mood=None, mood_source=""):
    try:
        r = gs.select_album_or_track_genres(source_map, settings=SETTINGS, vocab=vocab,
                                            album_title=album_title or "",
                                            album_family_majority=family_majority,
                                            mood=mood, mood_source=mood_source)
        for removal in r.get("removed") or []:
            if not isinstance(removal, dict):
                continue
            reason = str(removal.get("reason") or "UNKNOWN")
            trigger = str(removal.get("trigger") or "")
            _REMOVAL_REASONS[reason] += 1
            if trigger:
                _REMOVAL_TRIGGERS[(reason, trigger)] += 1
        return canon_set(r.get("genres") or [])
    except Exception:
        return set()


def track_family(rec):
    """The family a TRACK's own evidence favours (rule 2's unit of account).

    Uses the selector's own weighted candidates (and prefers a specific genre
    over a bare family root) instead of counting raw provider tokens equally —
    that raw count made a rock-heavy tag list outvote a Heavy Metal album.
    """
    return gs.dominant_evidence_family(
        rec["prov"],
        settings=SETTINGS,
        vocab=vocab,
        album_title=rec["album"],
    )


def album_majority(recs):
    """Share of the album's TRACKS favouring each family."""
    if not recs:
        return None
    counts = Counter(track_family(r) for r in recs)
    total = len(recs)
    return {fam: n / total for fam, n in counts.items() if fam}


# ---------------------------------------------------------------------------
# DATA LOADING
# ---------------------------------------------------------------------------
def load_db():
    from sqlalchemy import text

    from db.engine import db_session

    with db_session() as session:
        existing = {r[0] for r in session.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name='tracks'"
        )).fetchall()}
        wanted = ["id", "artist", "album_artist", "album", "title", "is_live", "genres",
                  *SOURCE_COLUMNS]
        cols = [c for c in wanted if c in existing]
        rows = session.execute(text(f"SELECT {', '.join(cols)} FROM tracks")).mappings().all()
        session.rollback()  # read-only guarantee
    return [dict(r) for r in rows]


def load_csv(path):
    return list(csv.DictReader(open(path, encoding="utf-8-sig", newline="")))


def build_record(r):
    prov, groups = {}, {}
    for col, (src, grp) in SOURCE_COLUMNS.items():
        vals = split_cell(r.get(col))
        if vals:
            prov[src] = vals
            groups[src] = grp
            for value in vals:
                _record_raw_classification(src, value)
    cur = core_of(canon_set(split_cell(r.get("genres") or r.get("genre_output_core"))))
    # Resolve the ambiguous bare "Hardcore" value against each provider's own
    # genre list BEFORE pool() strips the specificity-0 Rock/Punk context.
    # Existing Final Genres disambiguate a bare token when the provider list
    # itself only says "Rock" (Comeback Kid: Hardcore Punk, not metal Hardcore).
    for _src in ("discogs", "musicbrainz", "listenbrainz"):
        if _src in prov:
            before = list(prov[_src])
            after = gs._remap_hardcore_in_context(
                prov[_src], vocab, existing_genres=cur
            )
            if after != before:
                _RULE_COUNTS["hardcore_context_remaps"] += 1
                _RULE_COUNTS[f"hardcore_context_remaps_{_src}"] += 1
            prov[_src] = after
    live = str(r.get("is_live") or "0").lower() in ("1", "true", "yes", "t")
    return {
        "id": (r.get("id") or r.get("track_id") or "").strip(),
        "artist": (r.get("artist") or "").strip(),
        "album_artist": (r.get("album_artist") or "").strip(),
        "album": (r.get("album") or "").strip(),
        "title": (r.get("title") or "").strip(),
        "is_live": live,
        "prov": prov,
        "groups": groups,
        "cur": cur,
        "mood": str(r.get("mood") or "").strip(),
        "mood_source": str(r.get("mood_source") or "").strip(),
    }


def _short(value, width: int) -> str:
    text = str(value or "")
    return text if len(text) <= width else text[: max(1, width - 1)] + "…"


def _vocab_source_label() -> str:
    path = str(getattr(vocab, "source_path", "") or "")
    if not path:
        return "?"
    try:
        rel = os.path.relpath(path, str(Path(__file__).resolve().parents[1]))
        if not rel.startswith(".."):
            return rel.replace("\\", "/")
    except Exception:
        pass
    return path


def _print_vocabulary_header() -> None:
    base = getattr(vocab, "base_version", None) or getattr(vocab, "shipped_version", None)
    shipped = getattr(vocab, "shipped_version", None)
    origin = "user override" if getattr(vocab, "is_override", False) else "shipped default"
    fmt = getattr(vocab, "override_format", "shipped")
    version_text = f"v{base}" if base is not None else "v?"
    if shipped is not None and shipped != base:
        version_text += f" (shipped v{shipped})"
    print("\nVOCABULARY")
    print(
        f"  version {version_text} · {origin} · {len(vocab.genres):,} genres "
        f"· format={fmt}"
    )
    print(f"  source: {_vocab_source_label()}")
    entries = list(vocab.genres.values())
    multi_parent = sum(1 for entry in entries if len(entry.parents or ()) > 1)
    redundant_with = sum(1 for entry in entries if entry.redundant_with)
    compose_from = sum(1 for entry in entries if entry.compose_from)
    single_source_ok = sum(1 for entry in entries if entry.single_source_ok)
    declared_scope = sum(1 for entry in entries if not entry.scope.is_default)
    print(
        f"  schema: multi-parent={multi_parent:,} · redundant_with={redundant_with:,} "
        f"· compose_from={compose_from:,} · single_source_ok={single_source_ok:,} "
        f"· declared-scope={declared_scope:,}"
    )
    errors = list(getattr(vocab, "errors", ()) or ())
    conflicts = list(getattr(vocab, "conflicts", ()) or ())
    print(
        f"  load errors: {len(errors):,} · conflicts: {len(conflicts):,} "
        "· broken entries are ignored by the loader"
    )
    for error in errors[:5]:
        print(f"    error: {_short(error, 100)}")
    for conflict in conflicts[:5]:
        print(f"    conflict: {_short(conflict, 100)}")
    notice = str(getattr(vocab, "notice", "") or "").strip()
    if notice:
        print(f"  notice: {notice}")


def _print_classification_funnel() -> None:
    print("\nCLASSIFICATION FUNNEL (raw provider values)")
    if not _VOCAB_KIND_COUNTS:
        print("  no provider values")
        return
    headers = ["genre", "mood", "geography", "attribute", "content", "junk", "unknown"]
    print(
        f"  {'source':12s} {'raw':>8s} "
        + " ".join(f"{label:>9s}" for label in headers)
        + f" {'folded':>8s}"
    )
    for source in sorted(_VOCAB_KIND_COUNTS):
        counts = _VOCAB_KIND_COUNTS[source]
        raw = sum(counts.values())
        folded = _VOCAB_ALIAS_BY_SOURCE.get(source, 0)
        print(
            f"  {source:12s} {raw:>8,} "
            + " ".join(f"{counts.get(label, 0):>9,}" for label in headers)
            + f" {folded:>8,}"
        )
    if _VOCAB_UNKNOWN:
        top = ", ".join(
            f"{_short(raw, 32)} [{source}] ({count:,})"
            for (source, raw), count in _VOCAB_UNKNOWN.most_common(8)
        )
        print(f"  top unknown values: {top}")
    if _VOCAB_JUNK:
        top = ", ".join(
            f"{_short(raw, 32)} ({count:,})"
            for raw, count in _VOCAB_JUNK.most_common(6)
        )
        print(f"  top junk/noise values: {top}")
    if _VOCAB_ALIAS_FOLDS:
        top = ", ".join(
            f"{_short(raw, 28)} -> {canonical} ({count:,})"
            for (raw, canonical), count in _VOCAB_ALIAS_FOLDS.most_common(10)
        )
        print(f"  top alias folds: {top}")


def _print_rule_trace() -> None:
    print("\nRESOLUTION RULE TRACE")
    rows = (
        ("NEEDS_EVIDENCE kept (rule 1)", "needs_evidence_kept"),
        ("hardcore context remaps", "hardcore_context_remaps"),
        ("specific child promotions (rule 3)", "specific_child_promotions"),
        ("same-family specific restored", "specific_same_family_restored"),
        ("album cores built", "album_cores_built"),
        ("albums with mixed family majority", "albums_mixed_family_majority"),
        ("tracks resolved from own evidence", "tracks_resolved_from_own_evidence"),
        ("tracks using album-core fallback", "tracks_used_album_core_fallback"),
    )
    for label, key in rows:
        print(f"  {label:42s} {_RULE_COUNTS.get(key, 0):>8,}")
    remap_parts = [
        f"{source}:{count:,}"
        for source, count in (
            (source, _RULE_COUNTS.get(f"hardcore_context_remaps_{source}", 0))
            for source in ("discogs", "musicbrainz", "listenbrainz")
        )
        if count
    ]
    if remap_parts:
        print(f"    hardcore remap sources: {', '.join(remap_parts)}")
    if _REMOVAL_REASONS:
        print("  candidate removals (all selector resolutions):")
        max_reason_width = max(len(reason) for reason in _REMOVAL_REASONS)
        width = max(32, max_reason_width)
        for reason, count in _REMOVAL_REASONS.most_common(14):
            print(f"    {reason:{width}s} {count:>8,}")
        if _REMOVAL_TRIGGERS:
            print("  top removal triggers:")
            for (reason, trigger), count in _REMOVAL_TRIGGERS.most_common(8):
                print(
                    f"    {reason:28s} <- {_short(trigger, 40):40s} {count:>7,}"
                )


def _print_specificity_trends(approval_counts: Counter, approval_specificity) -> None:
    if not approval_counts:
        return
    print("\nSPECIFICITY TREND BY APPROVAL CLASS")
    print(
        f"  {'class':18s} {'total':>7s} {'demoted':>9s} {'refined':>9s} "
        f"{'mixed':>7s} {'other':>7s}"
    )
    for cls, _count in approval_counts.most_common():
        row = approval_specificity.get(cls, Counter())
        print(
            f"  {cls:18s} {sum(row.values()):>7,} {row.get('demoted', 0):>9,} "
            f"{row.get('refined', 0):>9,} {row.get('mixed', 0):>7,} "
            f"{row.get('other', 0):>7,}"
        )


def _print_family_transitions(matrix: Counter) -> None:
    print("\nFAMILY TRANSITIONS")
    if not matrix:
        print("  none")
        return
    for (before, after), count in matrix.most_common(12):
        print(f"  {count:>7,}  {before or '?'} -> {after or '?'}")


def _print_root_examples(root_values: Counter, covered) -> None:
    if not root_values:
        return
    print("  top root values (specificity-0):")
    for (source, root), count in root_values.most_common(10):
        cover_counts = covered.get((source, root), Counter())
        cover_text = ", ".join(
            f"{child}:{n:,}" for child, n in cover_counts.most_common(4)
        ) or "-"
        print(
            f"    {source:12s} {root:22s} {count:>7,}  covered_by[{cover_text}]"
        )


def main(argv=None):
    """CLI entry point — silences logging only while the dry run executes."""
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return _main(argv)
    finally:
        logging.disable(previous_disable)


def _main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="")
    ap.add_argument(
        "--audit-csv",
        default="",
        help="write one row per lost specific genre (child, parent, sources, core)",
    )
    ap.add_argument(
        "--tracks-csv",
        default="",
        help=(
            "write one row per CHANGED track (before, after, approval class and "
            "reasons, dominant family, corroborating groups) — the per-track V2 "
            "comparison CSV"
        ),
    )
    args = ap.parse_args(argv)
    _reset_report_stats()
    track_csv_rows: list[dict[str, Any]] = []

    raw = load_csv(args.csv) if args.csv else load_db()
    rows = [build_record(r) for r in raw]

    albums = defaultdict(list)
    for rec in rows:
        albums[(rec["album_artist"].casefold(), rec["album"].casefold())].append(rec)

    kind = {}
    for key, recs in albums.items():
        artist, title = recs[0]["album_artist"], recs[0]["album"]
        distinct = {r["artist"].casefold() for r in recs if r["artist"]}
        live = sum(1 for r in recs if r["is_live"]) * 2 >= len(recs)
        if artist.casefold() == "various artists" or len(distinct) > 1:
            kind[key] = "va_compilation"
        elif live:
            kind[key] = "live"
        elif COMP.search(title) or COV.search(title):
            kind[key] = "covers" if COV.search(title) else "artist_compilation"
        else:
            kind[key] = "studio"

    def pool(recs):
        sel, broad = defaultdict(list), set()
        for rec in recs:
            for src, vals in rec["prov"].items():
                for v in vals:
                    cid = canon(v)
                    if src == "discogs" and cid and spec(cid) == 0:
                        broad.add(cid)  # rule 1: broad = support only
                        continue
                    if v not in sel[src]:
                        sel[src].append(v)
        return dict(sel), broad

    child_album = defaultdict(Counter)
    child_groups = defaultdict(lambda: defaultdict(set))
    for key, recs in albums.items():
        for rec in recs:
            gbc = defaultdict(set)
            for src, vals in rec["prov"].items():
                for v in vals:
                    cid = canon(v)
                    if cid:
                        gbc[cid].add(rec["groups"][src])
            for cid, grps in gbc.items():
                child_album[cid][key] += 1
                child_groups[cid][key].update(grps)

    def promote(album_key, core, pooled):
        out, named = set(core), canon_set(sum(pooled.values(), [])) if pooled else set()
        siblings = albums[album_key]
        added = 0
        for child in named:
            if child in out:
                continue
            entry = vocab.genres.get(child)
            if entry is None or entry.specificity < 1 or is_marker(child):
                continue
            if not any(a in out for a in entry.ancestors(vocab.genres)):
                continue
            rank_ok = False
            for vals in pooled.values():
                ids = [i for i in (canon(v) for v in vals) if i]
                if child in ids and (len(ids) <= 3 or ids.index(child) + 1 <= (len(ids) + 1) // 2):
                    rank_ok = True
                    break
            if not rank_ok:
                share = child_album[child].get(album_key, 0) / len(siblings) if siblings else 0
                if share >= 0.75:
                    rank_ok = True
            if rank_ok:
                out.add(child)
                added += 1
        if added:
            _RULE_COUNTS["specific_child_promotions"] += added
        return out

    album_core, album_pool, assigned_by_album = {}, {}, {}
    for key, recs in albums.items():
        if kind[key] != "studio":
            album_core[key], album_pool[key] = None, {}
            continue
        pooled, _broad = pool(recs)
        album_pool[key] = pooled
        if not pooled:
            album_core[key] = set()
            continue
        majority = album_majority(recs)
        if majority and len([fam for fam, share in majority.items() if share > 0]) > 1:
            _RULE_COUNTS["albums_mixed_family_majority"] += 1
        album_core[key] = promote(
            key,
            core_of(resolve(
                selector_map(pooled, pooled=True),
                album_title=recs[0]["album"],
                family_majority=majority,
            )),
            pooled,
        )
        _RULE_COUNTS["album_cores_built"] += 1

    # ---- per-track assignment -------------------------------------------
    cat = Counter()
    approval_counts = Counter()
    approval_specificity = defaultdict(Counter)
    family_transitions = Counter()
    retention = {t: Counter() for t in TARGETS}
    retention_lost_to = defaultdict(Counter)
    consistent = {"cur": [], "new": [], "album": []}
    fam_albums = defaultdict(lambda: {"n": 0, "before": Counter(), "after": Counter(),
                                      "before_genres": Counter(), "after_genres": Counter(),
                                      "album": "", "artist": "", "kind": ""})
    needs_evidence = 0

    # ── Audit accumulators (specific child vs selected parent) ───────────
    # Named-but-dropped specific genres, broken down by the sources that named
    # each side. This is what answers "would the lower-voted specific be more
    # accurate?" and "is Discogs supplying the broad parent?".
    ancestor_cache: dict[str, set[str]] = {}
    specific_loss = Counter()                        # (child, parent) -> tracks
    specific_loss_child_src = defaultdict(Counter)   # pair -> source -> tracks
    specific_loss_parent_src = defaultdict(Counter)
    specific_loss_votes = Counter()                  # lower / equal / higher
    specific_loss_parent_unnamed = Counter()         # parent synthesized, not named
    specific_loss_examples = defaultdict(list)
    root_pressure = defaultdict(Counter)             # source -> counters
    root_pressure_values = Counter()                 # (source, root) -> tracks
    root_pressure_covered = defaultdict(Counter)     # (source, root) -> child -> tracks
    audit_rows: list[dict[str, str]] = []

    def record_audit(prov, core, example, scope):
        """Accumulate one evidence set (album-pooled for studio, else track)."""
        for audit_row in genre_audit.specific_loss_rows(
            prov, core, vocab, ancestor_cache=ancestor_cache
        ):
            pair = (audit_row["child"], audit_row["parent"])
            specific_loss[pair] += 1
            for source in audit_row["child_sources"]:
                specific_loss_child_src[pair][source] += 1
            for source in audit_row["parent_sources"]:
                specific_loss_parent_src[pair][source] += 1
            if not audit_row.get("parent_named", True):
                # The parent was never named — it was synthesized (a family
                # root, an album-majority restoration, a composed component).
                # "The parent had more votes" is meaningless for it.
                specific_loss_parent_unnamed["n"] += 1
            elif audit_row["lower_voted"]:
                specific_loss_votes["lower"] += 1
            elif audit_row["equal_voted"]:
                specific_loss_votes["equal"] += 1
            else:
                specific_loss_votes["higher"] += 1
            if len(specific_loss_examples[pair]) < 2:
                specific_loss_examples[pair].append(
                    {
                        "artist": example.get("album_artist")
                        or example.get("artist")
                        or "",
                        "album": example.get("album") or "",
                        "title": example.get("title") or "",
                        "child_sources": audit_row["child_sources"],
                        "parent_sources": audit_row["parent_sources"],
                        "scope": scope,
                    }
                )
            if args.audit_csv:
                audit_rows.append(
                    {
                        "scope": scope,
                        "artist": example.get("album_artist")
                        or example.get("artist")
                        or "",
                        "album": example.get("album") or "",
                        "title": example.get("title") or "",
                        "child": audit_row["child"],
                        "parent": audit_row["parent"],
                        "child_sources": ";".join(audit_row["child_sources"]),
                        "parent_sources": ";".join(audit_row["parent_sources"]),
                        "child_source_count": str(audit_row["child_source_count"]),
                        "parent_source_count": str(audit_row["parent_source_count"]),
                        "child_specificity": str(audit_row["child_specificity"]),
                        "parent_specificity": str(audit_row["parent_specificity"]),
                        "child_family": audit_row["child_family"],
                        "parent_family": audit_row["parent_family"],
                        "core": ";".join(sorted(core)),
                    }
                )
        for root_row in genre_audit.root_pressure_rows(prov, core, vocab):
            bucket = root_pressure[root_row["source"]]
            bucket["roots"] += 1
            root_key = (root_row["source"], root_row["root"])
            root_pressure_values[root_key] += 1
            for child in root_row.get("covered_by") or []:
                root_pressure_covered[root_key][child] += 1
            if root_row["same_family_specific_selected"]:
                bucket["redundant"] += 1
            elif root_row["family_selected"]:
                bucket["sole_representative"] += 1
            else:
                bucket["family_absent"] += 1

    for key, recs in albums.items():
        # The same album-level family majority the pooled core above was built
        # with — the per-track own-evidence resolve needs it too, or the
        # metal-over-rock arbitration's majority gate is skipped (None) and a
        # track loses its metal genre to a generic Rock that is then dropped.
        majority = album_majority(recs)
        # ⭐ STUDIO ALBUMS ARE AUDITED ON THE POOLED ALBUM EVIDENCE, once.
        # The composed core is album-wide, so auditing each TRACK's own tags
        # against it made a parent named on another track look source-less.
        if album_core[key] is not None and album_pool.get(key):
            record_audit(album_pool[key], album_core[key], recs[0], "album")
        assigned = []
        album_baseline = []
        for rec in recs:
            used_fallback = False
            # Production keeps a track's OWN evidence when it resolves and
            # falls back to the album blend only otherwise. Assigning one
            # pooled album_core to every track was what made the consistency
            # gain structural rather than an accuracy measure.
            own_core = (
                core_of(resolve(
                    selector_map(rec["prov"]), album_title=rec["album"],
                    family_majority=majority,
                    mood=rec.get("mood"), mood_source=rec.get("mood_source"),
                ))
                if rec["prov"] else set()
            )
            if album_core[key] is not None:
                album_baseline.append(set(album_core[key]))
                if own_core:
                    _RULE_COUNTS["tracks_resolved_from_own_evidence"] += 1
                    core = set(own_core)
                elif album_core[key]:
                    _RULE_COUNTS["tracks_used_album_core_fallback"] += 1
                    core = set(album_core[key])
                else:
                    core = set()
            else:
                album_baseline.append(set(own_core))
                core = set(own_core)
                if own_core:
                    _RULE_COUNTS["tracks_resolved_from_own_evidence"] += 1
            # rule 3: keep more-specific same-family genres with >=2 groups
            if core:
                fam_max = defaultdict(int)
                for g in core:
                    fam_max[family_of(g)] = max(fam_max[family_of(g)], spec(g))
                for src, vals in rec["prov"].items():
                    for v in vals:
                        cid = canon(v)
                        if not cid or cid in core or is_marker(cid):
                            continue
                        fam = family_of(cid)
                        if fam not in fam_max or spec(cid) <= fam_max[fam]:
                            continue
                        grps = {rec["groups"][s] for s, vv in rec["prov"].items()
                                if cid in {canon(x) for x in vv}}
                        if len(grps) >= 2:
                            core.add(cid)
                            _RULE_COUNTS["specific_same_family_restored"] += 1
            # rule 1: NEVER BLANK
            if not core and rec["cur"]:
                core = set(rec["cur"])
                needs_evidence += 1
                _RULE_COUNTS["needs_evidence_kept"] += 1
                used_fallback = True

            # ⭐ TRACK-SCOPED AUDIT ONLY WHEN THERE IS NO ALBUM CORE.
            # A studio album was audited above on its pooled evidence; auditing
            # the track again would double-count it and reintroduce the
            # "parent named on another track looks source-less" artifact.
            if album_core[key] is None and not used_fallback:
                record_audit(rec["prov"], core, rec, "track")

            assigned.append(core)
            assigned_by_album.setdefault(key, set()).update(core)
            cur, new = rec["cur"], core
            if cur != new:
                cf = dominant_family(cur)
                nf = dominant_family(new)
                if not cur and new:
                    cat["filled"] += 1
                elif cur and not new:
                    cat["lost"] += 1
                elif cf == nf:
                    cat["same_family"] += 1
                else:
                    cat["family_change"] += 1
                    family_transitions[(cf, nf)] += 1
                    fe = fam_albums[key]
                    fe["n"] += 1
                    fe["before"][cf] += 1
                    fe["after"][nf] += 1
                    fe["album"], fe["artist"], fe["kind"] = rec["album"], rec["album_artist"], kind[key]

                # ⭐ THE SAME APPROVAL GATE THE REAL APPLY USES. Without it the
                # preview showed absurd proposals as ordinary changes: the
                # multi-family A Killer's Confession/Adele blends are
                # AUTO_REJECT, and a dominant family change is REVIEW_REQUIRED
                # (hold it; do not write it automatically).
                _before = "; ".join(
                    sorted(vocab.genres[i].display for i in cur if i in vocab.genres)
                )
                _after = "; ".join(
                    sorted(vocab.genres[i].display for i in new if i in vocab.genres)
                )
                _corroborating = family_corroboration(_after, rec["prov"])
                _approval_result = classify_genre_change(
                    _before,
                    _after,
                    evidence={
                        "after_groups": _corroborating,
                        "album_inherited": not bool(own_core),
                    },
                )
                approval = _approval_result["class"]
                approval_counts[approval] += 1
                approval_specificity[approval][_specificity_trend(cur, new)] += 1
                if args.tracks_csv:
                    track_csv_rows.append({
                        "artist": rec["artist"],
                        "album_artist": rec["album_artist"],
                        "album": rec["album"],
                        "title": rec["title"],
                        "track_id": rec.get("id") or "",
                        "before": _before,
                        "after": _after,
                        "approval": approval,
                        "approval_reasons": ";".join(_approval_result["reasons"]),
                        "family_before": cf,
                        "family_after": nf,
                        "family_changed": "1" if cf != nf else "",
                        "album_inherited": "" if own_core else "1",
                        "corroborating_groups": ";".join(sorted(_corroborating)),
                    })
                if cf and nf and cf != nf:
                    fe["before_genres"][_before] += 1
                    fe["after_genres"][_after] += 1

            named = canon_set([x for vals in rec["prov"].values() for x in vals])
            for t in TARGETS:
                if t in named:
                    retention[t]["named"] += 1
                    retention[t]["kept"] += 1 if t in new else 0
                    retention[t]["before"] += 1 if t in cur else 0
                    if t not in new:
                        selected_ancestors = _ancestors_of(t) & new
                        if selected_ancestors:
                            lost_parent = max(
                                selected_ancestors,
                                key=lambda ancestor: (spec(ancestor), ancestor),
                            )
                        elif any(t in _ancestors_of(cid) for cid in new):
                            lost_parent = "refined-to-child"
                        else:
                            lost_parent = "not-selected"
                        retention_lost_to[t][lost_parent] += 1

        def share(sets):
            sets = [frozenset(s) for s in sets if s]
            return Counter(sets).most_common(1)[0][1] / len(sets) if sets else None
        c0 = share([r["cur"] for r in recs])
        c1 = share(assigned)
        c_album = share(album_baseline)
        if c0 is not None:
            consistent["cur"].append(c0)
        if c1 is not None:
            consistent["new"].append(c1)
        if c_album is not None:
            consistent["album"].append(c_album)

    if args.tracks_csv:
        # ⭐ THE PER-TRACK V2 COMPARISON CSV (review recommendation): before ->
        # after with the approval class + reasons, the dominant families, and
        # the independent groups corroborating the NEW family — the data needed
        # to audit which cross-family changes are justified.
        try:
            with open(args.tracks_csv, "w", newline="", encoding="utf-8") as _fh:
                _fields = [
                    "artist", "album_artist", "album", "title", "track_id",
                    "before", "after", "approval", "approval_reasons",
                    "family_before", "family_after", "family_changed",
                    "album_inherited", "corroborating_groups",
                ]
                _writer = csv.DictWriter(_fh, fieldnames=_fields)
                _writer.writeheader()
                _writer.writerows(track_csv_rows)
            print(f"tracks CSV written: {args.tracks_csv} ({len(track_csv_rows)} row(s))")
        except Exception as _csv_exc:  # pragma: no cover - IO failure
            print(f"could not write --tracks-csv: {_csv_exc}")

    avg = lambda xs: sum(xs) / len(xs) if xs else 0.0  # noqa: E731
    print("ALBUM-FIRST + v2 — READ-ONLY DRY RUN")
    print(f"tracks {len(rows):,}  albums {len(albums):,}")
    print(
        f"consistency: current {avg(consistent['cur']):.1%} -> "
        f"per-track {avg(consistent['new']):.1%}"
    )
    print(
        f"consistency (album-core structural bound): "
        f"{avg(consistent['album']):.1%}"
    )
    print(f"NEEDS_EVIDENCE kept (rule 1): {needs_evidence:,}")
    _print_vocabulary_header()
    _print_classification_funnel()
    _print_rule_trace()

    print("\nCHANGES (NEEDS_EVIDENCE excluded)")
    total = sum(cat.values())
    if total:
        for k, v in cat.most_common():
            print(f"  {k:16s} {v:>7d}  ({v/total:.1%})")
    else:
        print("  none")
    if approval_counts:
        print("\nAPPROVAL CLASSES (same gate as the apply)")
        for cls, count in approval_counts.most_common():
            print(f"  {cls:18s} {count:>7d}")
        print("  review_required must be held; auto_reject is never written.")
        _print_specificity_trends(approval_counts, approval_specificity)
    print("\nTOP 20 FAMILY-CHANGE ALBUMS (studio only)")
    for _k, fe in sorted(((k, f) for k, f in fam_albums.items() if f["kind"] == "studio"),
                         key=lambda kv: -kv[1]["n"])[:20]:
        b = fe["before"].most_common(1)[0][0] if fe["before"] else "?"
        a = fe["after"].most_common(1)[0][0] if fe["after"] else "?"
        before_genres = fe["before_genres"].most_common(1)[0][0] if fe["before_genres"] else "?"
        after_genres = fe["after_genres"].most_common(1)[0][0] if fe["after_genres"] else "?"
        print(f"  {fe['n']:>4d}  {fe['artist'][:22]:22s} | {fe['album'][:30]:30s} | {b} -> {a}")
        print(f"        before[{_short(before_genres, 70)}] -> after[{_short(after_genres, 70)}]")
    _print_family_transitions(family_transitions)
    print("\nRETENTION")
    # ⚠️ PRINT EVERY TARGET, not only the ones with a non-zero ``named`` count.
    #
    # The old loop skipped a target with no DIRECT source value, which made the
    # report look like the library simply had none of it. In fact a target can
    # be absent from ``named`` yet still appear in an album's composed core (the
    # selection engine derives it from parent/child evidence) — and, conversely,
    # a fixture can MISS precisely because the sub-genre is never NAMED for that
    # artist. Hiding the zeros made those two cases indistinguishable, which is
    # what this section exists to diagnose.
    for t in TARGETS:
        c = retention[t]
        if c["named"]:
            lost = retention_lost_to.get(t, Counter())
            lost_text = ", ".join(
                f"{parent}:{count:,}" for parent, count in lost.most_common(3)
            ) or "-"
            print(
                f"  {t:26s} {c['kept']/c['named']:>6.1%}  "
                f"(named {c['named']:,} · was {c['before']/c['named']:>5.1%} · "
                f"lost -> {lost_text})"
            )
        else:
            print(f"  {t:26s}      —  (never named by a source)")
    print("\nFIXTURES")
    for artist, expect in FIXTURES:
        studio = [
            (albums[k][0]["album"], sorted(assigned_by_album.get(k) or album_core[k] or set()), k)
            for k in albums
            if albums[k][0]["album_artist"].casefold() == artist
            and kind[k] == "studio"
        ]
        hit = any(expect in genres for _name, genres, _k in studio)
        print(f"  {artist:18s} {expect:24s} {'OK' if hit else 'MISS'}")
        if hit:
            for album_name, genres, album_key in studio:
                if expect not in genres:
                    continue
                pooled = album_pool.get(album_key) or {}
                sources = sorted(
                    source for source, values in pooled.items()
                    if expect in canon_set(values)
                )
                print(
                    f"      {'':18s} {album_name[:34]:34s} -> {', '.join(genres)}"
                )
                print(
                    f"      {'':18s} sources: {', '.join(sources) or 'composed by vocabulary'}"
                )
                break
        if not hit:
            # ⭐ SAY WHAT WAS CHOSEN INSTEAD. A bare "MISS" cannot distinguish
            # "the artist has no studio albums in the library" from "the
            # evidence never names this sub-genre" from "the family majority
            # swung elsewhere" — three very different fixes.
            if not studio:
                print(f"      {'':18s} (no STUDIO album for this artist in the library)")
            _entry = vocab.genres.get(expect)
            if _entry is not None and len([p for p in (_entry.parents or ()) if p]) < 2:
                print(
                    f"      {'':18s} (single-parent target — composition needs two "
                    "components; it must be named by a source)"
                )
            if studio:
                _named_any = any(
                    expect in canon_set(vals)
                    for _album_name, _genres, _album_key in studio
                    for vals in (album_pool.get(_album_key) or {}).values()
                )
                if not _named_any:
                    _entry_parents = [
                        p for p in ((_entry.parents if _entry is not None else ()) or ()) if p
                    ]
                    if _entry is not None and _entry.compose_from:
                        print(
                            f"      {'':18s} (never named by a source; a compose_from "
                            "recipe exists but its components were not both selected)"
                        )
                    elif len(_entry_parents) >= 2:
                        print(
                            f"      {'':18s} (never named by a source and no "
                            "compose_from recipe — it cannot be derived, only named: "
                            "the fixture expectation is not reachable from this evidence)"
                        )
            for album_name, genres, _album_key in studio[:3]:
                shown = ", ".join(genres) if genres else "<none resolved>"
                print(f"      {'':18s} {album_name[:34]:34s} -> {shown}")

    print("\nSPECIFIC SUBGENRE LOSS (named specific, broader parent selected)")
    total_loss = sum(specific_loss.values())
    if not total_loss:
        print("  none")
    else:
        votes = specific_loss_votes
        named_votes = sum(votes.values())
        print(
            f"  {total_loss:,} losses across {len(specific_loss):,} child/parent "
            "pairs (studio: album-pooled; others: per track)"
        )
        if named_votes:
            print(
                "  specific had FEWER naming sources than a NAMED parent: "
                f"{votes['lower']:,} ({votes['lower'] / named_votes:.1%}) · "
                f"equal: {votes['equal']:,} · more: {votes['higher']:,}"
            )
        if specific_loss_parent_unnamed["n"]:
            print(
                "  parent not named by any source (root/fallback, not an "
                f"outvoted child): {specific_loss_parent_unnamed['n']:,}"
            )
        family_losses = sum(
            count for (child, parent), count in specific_loss.items()
            if family_of(child) != family_of(parent)
        )
        if family_losses:
            print(
                f"  family-changing child/parent losses: {family_losses:,} "
                "(the parent lands in a DIFFERENT family than the child)"
            )
            family_pairs = [
                (pair, count) for pair, count in specific_loss.items()
                if family_of(pair[0]) != family_of(pair[1])
            ]
            for (child, parent), count in sorted(
                family_pairs, key=lambda item: -item[1]
            )[:5]:
                print(
                    f"    {count:>7d}  {child}(s{spec(child)},{family_of(child)}) -> "
                    f"{parent}(s{spec(parent)},{family_of(parent)})"
                )
        for (child, parent), count in specific_loss.most_common(15):
            child_src = ", ".join(
                f"{source}:{n}"
                for source, n in specific_loss_child_src[(child, parent)].most_common()
            )
            parent_src = ", ".join(
                f"{source}:{n}"
                for source, n in specific_loss_parent_src[(child, parent)].most_common()
            )
            family_mark = " [FAMILY CHANGE]" if family_of(child) != family_of(parent) else ""
            print(
                f"  {count:>7d}  {child:28s} (s{spec(child)},{family_of(child)}) -> "
                f"{parent:22s} (s{spec(parent)},{family_of(parent)}){family_mark} "
                f"child[{child_src}] parent[{parent_src}]"
            )
        print("  examples:")
        for (child, parent), _count in specific_loss.most_common(3):
            example = specific_loss_examples[(child, parent)][0]
            print(
                f"    {example['artist'][:20]:20s} | {example['album'][:28]:28s} | "
                f"{example['title'][:26]:26s} | {child} <- "
                f"{','.join(example['child_sources'])} ; {parent} <- "
                f"{','.join(example['parent_sources'])}"
            )

    print("\nSOURCE ROOT PRESSURE (specificity-0 values; studio album-pooled)")
    if not root_pressure:
        print("  none")
    else:
        print(
            f"  {'source':12s} {'roots':>8s} {'redundant':>18s} "
            f"{'sole-family':>12s} {'family absent':>14s}"
        )
        for source in sorted(root_pressure):
            bucket = root_pressure[source]
            roots = bucket["roots"] or 1
            print(
                f"  {source:12s} {bucket['roots']:>8,} "
                f"{bucket['redundant']:>10,} ({bucket['redundant'] / roots:>5.1%}) "
                f"{bucket['sole_representative']:>12,} "
                f"{bucket['family_absent']:>14,}"
            )
        _print_root_examples(root_pressure_values, root_pressure_covered)

    if args.audit_csv and audit_rows:
        with open(args.audit_csv, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(audit_rows[0]))
            writer.writeheader()
            writer.writerows(audit_rows)
        print(f"\nAUDIT CSV: {args.audit_csv} ({len(audit_rows):,} rows)")


if __name__ == "__main__":
    main()
