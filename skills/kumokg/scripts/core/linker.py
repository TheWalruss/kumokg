"""Linking pass: find entities whose names overlap but which the graph does not relate, and ask for the text's link.

Extraction works one chunk at a time, so two entities that belong together ("Gender" and "Principle of Gender") can
end up with no relation, or connected only through a long detour. `link_candidates` finds such pairs
deterministically and writes task files for the harness agent, in the same claim format as extraction batches:

1. **Pairs.** Entity A's content words all occur in entity B's name ("gender" in "principle of gender"), matched with
   the spelling folding of `core.attest` and inflection, but not shared stems. Pairs with any direct active relation
   are skipped (unless the two names are the same, see below), and so are entities known only from tables (pages, catalogue rows). A short, common name ("Fire")
   overlaps with many others: at most `per_entity` pairs are kept for it, the best documented first.
2. **Context.** The shortest directed path each way (up to `max_hops`, default 6), so the agent and the reviewer see how far
   apart the two are now.
3. **Passages.** Chunks that cite A or B and name both: A outside B's own name, so "the Principle of Gender" alone
   does not count as a mention of "Gender". A link needs a passage that states it; pairs without one are listed in
   `pairs.tsv` for human review but not sent to the agent. So are pairs whose names differ only by inflection
   ("Shadow" / "Shadows"): they are probably one entity, a merge for a human (`patch merge-nodes`), not a relation.

The agent answers with ordinary edge claims (verbatim quote, ontology predicate) or with nothing for the pair; they
go through `import-candidates`, `verify` and Gate 2 like any other claim. A pair whose batch has an output file is
not asked again.
"""

from __future__ import annotations

import csv
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Iterable

from .attest import STOP, TextIndex, fold
from .ir import Workspace, read_json, utcnow_iso, write_json
from .kbindex import STRUCTURED_KINDS
from .ir import Ontology
from .inline_notes import InlineNotes
from .worker_pool import CLAIM_JSON_SCHEMA, check_command

LINK_INSTRUCTIONS = """You are linking related entities in a KumoKG knowledge graph.
Each item in `items` is a pair of entities, `a` and `b`, whose names overlap (every word of `a` occurs in `b`) but
which have no direct relation in the graph. `path_a_to_b` / `path_b_to_a` show how they are connected now (null: no
directed path within the hop limit). `passages` are chunks that name both.
For each pair:
1. Read the passages. If one of them states how `a` and `b` are related (one is a part, kind, aspect, cause or
   product of the other, the text equates them, opposes them, ...), emit ONE edge claim with the ontology predicate
   that fits, in the direction the text states it. `subject` / `object` use the pair's `name` and `label` exactly.
2. `quote` is an EXACT verbatim substring (<= 300 chars) of that passage that states the relation, and `chunk_id` is
   the passage's id. `confidence` reflects how explicitly the quote states it.
3. Name overlap is not evidence. If no passage states a relation, emit nothing for the pair. Never add a relation
   from general knowledge, and never turn a negated statement into a positive one.
4. If `project_brief` is present, its rules apply as well.
Write one JSON claim per line to `output_file` (an empty file is a valid answer: every pair was read, none is linked).
If you can run commands, run `check_command`, fix every error it reports and run it again until it reports none.
Then run: kumokg import-candidates --workspace <ws> --extractor link <output_file>
"""


def link_ontology(ont: Ontology) -> dict[str, Any]:
    """The part of the ontology a link task needs: classes and the relation grammar, one line per rule. Names are
    given with each pair, so aliases, seed terms and cue phrases stay out (they are most of a full ontology)."""
    return {"closed_world": ont.closed_world, "classes": sorted(c.name for c in ont.entity_classes),
            "relations": sorted({f"{r.source_class} -[{r.predicate}]-> {r.target_class}"
                                 + (f": {r.description}" if r.description else "") for r in ont.relations})}


def _key(word: str) -> str:
    """A coarse index key; candidates sharing it are confirmed with attest._same."""
    w = word
    for suf in ("ies", "es", "s", "e"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    if len(w) > 2 and w[-1] == w[-2]:
        w = w[:-1]
    return w[:5]


def _content(name: str) -> list[str]:
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name or "")
    return [w for w in fold(name).split() if w not in STOP]


def _inflected(a: str, b: str) -> bool:
    """The same word up to inflection and old spelling (plural, final e, doubled consonant), never a shared stem:
    "spirit" does not pair with "spirituality", nor "divine" with "divination"."""
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    d = short[-1:]
    return long_ in (short + "s", short + "es", short + "e", short + d, short + d + "e", short + d + "es") or (
        short.endswith("i") and long_ == short[:-1] + "ies") or (short.endswith("e") and long_ == short[:-1] + "es")


def _covers(small: list[str], big: list[str]) -> bool:
    return all(any(_inflected(s, b) for b in big) for s in small)


_LOOSE = {"the", "a", "an", "of"}  # words whose presence does not change what a name names


def _same_name(a: str, b: str) -> bool:
    """Two names for one thing, up to inflection, word order, articles and "of": "Eagle" / "Eagles", "Communion of
    Gods and Men" / "Communion of Men and Gods", "Incense Offering" / "Offering of Incense", "Eye of Mind" / "Eyes of
    the Mind", but not "All Things from God" / "All Things in God"."""
    qa, qb = [re.search(r"\(([^)]*)\)\s*$", x or "") for x in (a, b)]
    if (qa or qb) and fold(qa.group(1) if qa else "") != fold(qb.group(1) if qb else ""):
        return False  # a qualifier in parentheses ("Mercury (planet)") exists to tell two things apart
    fa, fb = [[w for w in fold(re.sub(r"\s*\([^)]*\)\s*$", "", x)).split() if w not in _LOOSE] for x in (a, b)]
    if len(fa) != len(fb) or sorted(w for w in fa if w in STOP) != sorted(w for w in fb if w in STOP):
        return False
    ca, cb = [w for w in fa if w not in STOP], [w for w in fb if w not in STOP]
    return _covers(ca, cb) and _covers(cb, ca)


def _paths(out: dict[str, list[tuple[str, str]]], src: str, targets: set[str], max_hops: int) -> dict[str, list]:
    """Shortest directed paths from src to each reachable target, as [id, PRED, id, PRED, id, ...]."""
    prev: dict[str, tuple[str, str] | None] = {src: None}
    found: dict[str, list] = {}
    q = deque([(src, 0)])
    while q and len(found) < len(targets):
        u, d = q.popleft()
        if d >= max_hops:
            continue
        for pred, v in out.get(u, ()):
            if v in prev:
                continue
            prev[v] = (u, pred)
            if v in targets:
                seq: list = [v]
                x = v
                while prev[x] is not None:
                    pu, pp = prev[x]
                    seq[:0] = [pu, pp]
                    x = pu
                found[v] = seq
            q.append((v, d + 1))
    return found


def find_pairs(ws: Workspace, classes: Iterable[str] | None = None, max_hops: int = 6, per_entity: int = 12,
               exclude_classes: Iterable[str] | None = None) -> tuple[list[dict], dict]:
    graph = ws.load_graph()
    nodes = graph.node_map()
    want, skip = set(classes or []), set(exclude_classes or [])
    active = [e for e in graph.edges if e.active_at(None)]

    def structural(nid: str) -> bool:
        n = nodes[nid]
        return bool(n.evidence) and all(ev.kind in STRUCTURED_KINDS for ev in n.evidence)

    ev_chunks: dict[str, set[str]] = defaultdict(set)
    for n in nodes.values():
        for ev in n.evidence:
            if getattr(ev, "chunk_id", None):
                ev_chunks[n.id].add(ev.chunk_id)
    text_backed: set[str] = set()
    for e in active:
        for ev in e.evidence:
            if ev.kind not in STRUCTURED_KINDS:
                text_backed.update((e.source_id, e.target_id))
            cid = getattr(ev, "chunk_id", None)
            if cid:
                ev_chunks[e.source_id].add(cid)
                ev_chunks[e.target_id].add(cid)
    eligible = {nid for nid, n in nodes.items()
                if (not want or n.label in want) and n.label not in skip and (nid in text_backed or not structural(nid))}
    words = {nid: _content(nodes[nid].canonical_name) for nid in eligible}
    words = {nid: w for nid, w in words.items() if w}
    postings: dict[str, set[str]] = defaultdict(set)
    for nid, ws_ in words.items():
        for w in ws_:
            postings[_key(w)].add(nid)
    linked = {frozenset((e.source_id, e.target_id)) for e in active}
    pairs: dict[frozenset, tuple[str, str]] = {}
    for a, wa in words.items():
        if len(wa) > 3:
            continue
        cands = set.intersection(*(postings[_key(w)] for w in wa)) - {a}
        for b in cands:
            wb = words[b]
            if len(wb) < len(wa) or (len(wb) == len(wa) and b < a):
                continue  # each pair once: the shorter name is `a`
            key = frozenset((a, b))
            if key in pairs or not _covers(wa, wb):
                continue
            if key in linked and not _same_name(nodes[a].canonical_name, nodes[b].canonical_name):
                continue  # related already; a probable duplicate is reported even when the two are linked
            pairs[key] = (a, b)
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for e in active:
        out[e.source_id].append((e.type, e.target_id))
    by_src: dict[str, set[str]] = defaultdict(set)
    for a, b in pairs.values():
        by_src[a].add(b)
        by_src[b].add(a)
    dist = {s: _paths(out, s, t, max_hops) for s, t in by_src.items()}

    def named(seq: list | None) -> list | None:
        if not seq:
            return None
        return [nodes[x].canonical_name if i % 2 == 0 else x for i, x in enumerate(seq)]

    chunks = ws.load_chunks()
    notes = InlineNotes.for_workspace(ws)
    clean: dict[str, str] = {}
    idx_cache: dict[str, TextIndex] = {}
    rows = []
    for a, b in pairs.values():
        na, nb = nodes[a], nodes[b]
        passages = []
        for cid in sorted(ev_chunks[a] | ev_chunks[b]):
            ch = chunks.get(cid)
            if ch is None:
                continue
            text = clean.get(cid) or clean.setdefault(cid, notes.strip(ch.text))  # a name in a note is no mention
            ix = idx_cache.get(cid) or idx_cache.setdefault(cid, TextIndex(text))
            if not ix.has(nb.canonical_name):
                continue
            rest = fold(text).replace(fold(re.sub(r"\s*\([^)]*\)\s*$", "", nb.canonical_name)), " ")
            if TextIndex(rest).has(na.canonical_name):
                passages.append(cid)
        ab, ba = dist.get(a, {}).get(b), dist.get(b, {}).get(a)
        rows.append({"a": a, "b": b, "a_name": na.canonical_name, "b_name": nb.canonical_name,
                     "a_label": na.label, "b_label": nb.label, "path_a_to_b": named(ab), "path_b_to_a": named(ba),
                     "hops": min([len(p) // 2 for p in (ab, ba) if p] or [0]), "passages": passages,
                     "same_name": _same_name(na.canonical_name, nb.canonical_name)})
    # per short name, keep the best documented pairs; then far apart first (no directed path, then the longest)
    rows.sort(key=lambda r: (r["a"], -len(r["passages"]), r["b_name"]))
    kept, seen, capped = [], defaultdict(int), 0
    for r in rows:
        if r["same_name"]:  # a probable duplicate is never capped away: it is a merge to decide, not a link to ask
            kept.append(r)
            continue
        seen[r["a"]] += 1
        if per_entity and seen[r["a"]] > per_entity:
            capped += 1
            continue
        kept.append(r)
    kept.sort(key=lambda r: (r["hops"] != 0, -r["hops"], -len(r["passages"]), r["a_name"], r["b_name"]))
    return kept, {"entities": len(words), "pairs": len(kept), "capped_per_entity": capped}


def link_candidates(ws: Workspace, classes: Iterable[str] | None = None, per_batch: int = 12, max_pairs: int = 0,
                    passages: int = 2, max_hops: int = 6, brief: str | Path | None = None, per_entity: int = 12,
                    exclude_classes: Iterable[str] | None = None) -> dict[str, Any]:
    ws.require()
    ont = ws.require_ontology()
    rows, stats = find_pairs(ws, classes, max_hops, per_entity, exclude_classes)
    d = ws.p("links")
    d.mkdir(parents=True, exist_ok=True)
    asked: set[str] = set(read_json(d / "asked.json", []) or [])
    for f in d.glob("link-*.json"):
        task = read_json(f, {}) or {}
        if Path(task.get("output_file", "")).exists():
            asked.update(f"{it['a']['id']}|{it['b']['id']}" for it in task.get("items", []))
        else:
            f.unlink()
    write_json(d / "asked.json", sorted(asked))
    with (d / "pairs.tsv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["a", "a_label", "b", "b_label", "hops_now", "passages", "status"])
        for r in rows:
            key = f"{r['a']}|{r['b']}"
            status = ("same name: merge?" if r["same_name"] else "asked" if key in asked
                      else "queued" if r["passages"] else "no passage")
            w.writerow([r["a_name"], r["a_label"], r["b_name"], r["b_label"], r["hops"] or "none",
                        len(r["passages"]), status])
    todo = [r for r in rows if r["passages"] and not r["same_name"] and f"{r['a']}|{r['b']}" not in asked]
    if max_pairs:
        todo = todo[:max_pairs]
    chunks = ws.load_chunks()
    notes = InlineNotes.for_workspace(ws)
    project_brief = Path(brief).read_text(encoding="utf-8") if brief else None
    start = 1 + max([int(f.stem.split("-")[1]) for f in d.glob("link-[0-9]*.json")] or [0])
    files = []
    for i in range(0, len(todo), per_batch):
        bid = f"link-{start + i // per_batch:04d}"
        out_file = d / f"{bid}.out.jsonl"
        items = [{"a": {"id": r["a"], "name": r["a_name"], "label": r["a_label"]},
                  "b": {"id": r["b"], "name": r["b_name"], "label": r["b_label"]},
                  "path_a_to_b": r["path_a_to_b"], "path_b_to_a": r["path_b_to_a"],
                  "passages": [{"chunk_id": c, "doc_id": chunks[c].doc_id, "text": notes.strip(chunks[c].text)}
                               for c in r["passages"][:passages]]}
                 for r in todo[i:i + per_batch]]
        task = {"batch_id": bid, "kind": "link", "instructions": LINK_INSTRUCTIONS, "output_file": str(out_file),
                "check_command": check_command(ws, out_file), "ontology": link_ontology(ont), "output_schema": CLAIM_JSON_SCHEMA, "created_at": utcnow_iso(),
                "items": items}
        if project_brief:
            task["project_brief"] = project_brief
        write_json(d / f"{bid}.json", task)
        files.append(str(d / f"{bid}.json"))
    no_passage = sum(1 for r in rows if not r["passages"] and not r["same_name"])
    return {**stats, "max_hops": max_hops, "no_path_within_max_hops": sum(1 for r in rows if not r["hops"]),
            "same_name": sum(1 for r in rows if r["same_name"]), "no_passage": no_passage, "already_asked": len(asked),
            "queued_pairs": len(todo), "batches": len(files), "pairs_file": str(d / "pairs.tsv"), "files": files}
