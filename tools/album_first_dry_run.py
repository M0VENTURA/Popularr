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
from services.enrichment.genre_approval import classify_genre_change  # noqa: E402
from services.enrichment.genre_vocabulary import get_vocabulary  # noqa: E402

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
            ("dropkick murphys", "celtic_punk"), ("monster magnet", "stoner_metal")]
COMP = re.compile(r"\b(greatest hits|best of|the best|anthology|collection|box set|"
                  r"essential|very best|singles collection|rarities|b-sides|bsides|hits)\b", re.I)
COV = re.compile(r"\b(covers?|tribute|karaoke)\b", re.I)

vocab = get_vocabulary()
SETTINGS = gs.SelectionSettings(**{**gs.SelectionSettings().__dict__,
    "source_weights": {**gs.DEFAULT_SOURCE_WEIGHTS, "lastfm": 0.0}})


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


def resolve(source_map, album_title="", family_majority=None):
    try:
        r = gs.select_album_or_track_genres(source_map, settings=SETTINGS, vocab=vocab,
                                            album_title=album_title or "",
                                            album_family_majority=family_majority)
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
    cur = core_of(canon_set(split_cell(r.get("genres") or r.get("genre_output_core"))))
    # Resolve the ambiguous bare "Hardcore" value against each provider's own
    # genre list BEFORE pool() strips the specificity-0 Rock/Punk context.
    # Existing Final Genres disambiguate a bare token when the provider list
    # itself only says "Rock" (Comeback Kid: Hardcore Punk, not metal Hardcore).
    for _src in ("discogs", "musicbrainz", "listenbrainz"):
        if _src in prov:
            prov[_src] = gs._remap_hardcore_in_context(
                prov[_src], vocab, existing_genres=cur
            )
    live = str(r.get("is_live") or "0").lower() in ("1", "true", "yes", "t")
    return {
        "artist": (r.get("artist") or "").strip(),
        "album_artist": (r.get("album_artist") or "").strip(),
        "album": (r.get("album") or "").strip(),
        "title": (r.get("title") or "").strip(),
        "is_live": live,
        "prov": prov,
        "groups": groups,
        "cur": cur,
    }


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
    args = ap.parse_args(argv)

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
        return out

    album_core, album_pool, assigned_by_album = {}, {}, {}
    for key, recs in albums.items():
        if kind[key] != "studio":
            album_core[key], album_pool[key] = None, {}
            continue
        pooled, _broad = pool(recs)
        album_pool[key] = pooled
        album_core[key] = promote(key, core_of(resolve(
            selector_map(pooled, pooled=True),
            album_title=recs[0]["album"],
            family_majority=album_majority(recs),
        )), pooled) if pooled else set()

    # ---- per-track assignment -------------------------------------------
    cat = Counter()
    approval_counts = Counter()
    retention = {t: Counter() for t in TARGETS}
    consistent = {"cur": [], "new": [], "album": []}
    fam_albums = defaultdict(lambda: {"n": 0, "before": Counter(), "after": Counter(),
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
                        "core": ";".join(sorted(core)),
                    }
                )
        for root_row in genre_audit.root_pressure_rows(prov, core, vocab):
            bucket = root_pressure[root_row["source"]]
            bucket["roots"] += 1
            if root_row["same_family_specific_selected"]:
                bucket["redundant"] += 1
            elif root_row["family_selected"]:
                bucket["sole_representative"] += 1
            else:
                bucket["family_absent"] += 1

    for key, recs in albums.items():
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
                    selector_map(rec["prov"]), album_title=rec["album"]
                ))
                if rec["prov"] else set()
            )
            if album_core[key] is not None:
                album_baseline.append(set(album_core[key]))
                core = set(own_core) if own_core else set(album_core[key])
            else:
                album_baseline.append(set(own_core))
                core = set(own_core)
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
            # rule 1: NEVER BLANK
            if not core and rec["cur"]:
                core = set(rec["cur"])
                needs_evidence += 1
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
                approval_counts[classify_genre_change(_before, _after)["class"]] += 1

            named = canon_set([x for vals in rec["prov"].values() for x in vals])
            for t in TARGETS:
                if t in named:
                    retention[t]["named"] += 1
                    retention[t]["kept"] += 1 if t in new else 0
                    retention[t]["before"] += 1 if t in cur else 0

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
    print("\nCHANGES (NEEDS_EVIDENCE excluded)")
    total = sum(cat.values())
    for k, v in cat.most_common():
        print(f"  {k:16s} {v:>7d}  ({v/total:.1%})")
    if approval_counts:
        print("\nAPPROVAL CLASSES (same gate as the apply)")
        for cls, count in approval_counts.most_common():
            print(f"  {cls:18s} {count:>7d}")
        print("  review_required must be held; auto_reject is never written.")
    print("\nTOP 20 FAMILY-CHANGE ALBUMS (studio only)")
    for _k, fe in sorted(((k, f) for k, f in fam_albums.items() if f["kind"] == "studio"),
                         key=lambda kv: -kv[1]["n"])[:20]:
        b = fe["before"].most_common(1)[0][0] if fe["before"] else "?"
        a = fe["after"].most_common(1)[0][0] if fe["after"] else "?"
        print(f"  {fe['n']:>4d}  {fe['artist'][:22]:22s} | {fe['album'][:30]:30s} | {b} -> {a}")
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
            print(f"  {t:26s} {c['kept']/c['named']:>6.1%}  (named {c['named']:,})")
        else:
            print(f"  {t:26s}      —  (never named by a source)")
    print("\nFIXTURES")
    for artist, expect in FIXTURES:
        studio = [
            (albums[k][0]["album"], sorted(assigned_by_album.get(k) or album_core[k] or set()))
            for k in albums
            if albums[k][0]["album_artist"].casefold() == artist
            and kind[k] == "studio"
        ]
        hit = any(expect in genres for _name, genres in studio)
        print(f"  {artist:18s} {expect:24s} {'OK' if hit else 'MISS'}")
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
            for album_name, genres in studio[:3]:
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
        for (child, parent), count in specific_loss.most_common(15):
            child_src = ", ".join(
                f"{source}:{n}"
                for source, n in specific_loss_child_src[(child, parent)].most_common()
            )
            parent_src = ", ".join(
                f"{source}:{n}"
                for source, n in specific_loss_parent_src[(child, parent)].most_common()
            )
            print(
                f"  {count:>7d}  {child:28s} -> {parent:22s} "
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

    if args.audit_csv and audit_rows:
        with open(args.audit_csv, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(audit_rows[0]))
            writer.writeheader()
            writer.writerows(audit_rows)
        print(f"\nAUDIT CSV: {args.audit_csv} ({len(audit_rows):,} rows)")


if __name__ == "__main__":
    main()
