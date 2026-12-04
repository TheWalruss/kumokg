"""What changed between two builds of a graph: `kumokg diff --workspace <new> --against <old>`.

A rebuild after merges, renames or an ontology change touches thousands of edges, and the totals alone hide what
happened. The diff compares the two committed graphs and verify reports by name, not by id:

- **Nodes** added and removed, per class. A removed node whose name lives on in a new node (same name in another
  class, or now an alias) is reported as **merged** into it, not as lost.
- **Edges** added and removed, per predicate. An edge whose endpoints were merged and that exists on the merged node
  counts as **moved**, not as removed and added.
- **Review:** claims that entered or left the Gate 2 review bucket, with the reasons. A claim that was in the graph
  before and is in review now ("left the graph") is the usual side effect of a merge or a class change, so these
  are listed first.

Examples are capped (`examples` per list); the counts are complete.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from .ir import Workspace, normalize_name, read_json

NodeKey = tuple[str, str]


def _nodes(g) -> dict[str, NodeKey]:
    return {n.id: (n.label, n.canonical_name) for n in g.nodes}


def _fmt(k: NodeKey) -> str:
    return f"{k[0]}: {k[1]}"


def _efmt(e: tuple) -> str:
    return f"{_fmt(e[0])} -[{e[1]}]-> {_fmt(e[2])}"


def _review(ws: Workspace) -> dict[tuple, list[str]]:
    rep = read_json(ws.verify_path, {}) or {}
    out = {}
    for p in rep.get("proposals", []):
        if p.get("kind", "edge") == "edge" and p.get("bucket") == "review":
            s, t = p["source"], p["target"]
            out[((s["label"], s["name"]), p["predicate"], (t["label"], t["name"]))] = p.get("reasons", [])
    return out


def diff_workspaces(new: Workspace, old: Workspace, examples: int = 10) -> dict[str, Any]:
    gn, go = new.load_graph(), old.load_graph()
    nn, no = _nodes(gn), _nodes(go)
    new_keys, old_keys = set(nn.values()), set(no.values())
    # where a removed node's name lives on: same canonical name in another class first, then an alias
    by_name: dict[str, list[NodeKey]] = {}
    for n in gn.nodes:
        k = (n.label, n.canonical_name)
        by_name.setdefault(normalize_name(n.canonical_name), []).insert(0, k)
        for a in n.aliases:
            by_name.setdefault(normalize_name(a), []).append(k)
    merged: dict[NodeKey, NodeKey] = {}
    for k in old_keys - new_keys:
        hits = by_name.get(normalize_name(k[1]))
        if hits:
            merged[k] = next((h for h in hits if h[0] == k[0]), hits[0])
    mapped = lambda k: merged.get(k, k)  # noqa: E731

    def edges(g, names) -> set[tuple]:
        return {(names[e.source_id], e.type, names[e.target_id]) for e in g.edges
                if e.active_at(None) and e.source_id in names and e.target_id in names}

    en, eo = edges(gn, nn), edges(go, no)
    moved = {e for e in eo - en if (mapped(e[0]), e[1], mapped(e[2])) in en}
    removed = eo - en - moved
    moved_to = {(mapped(e[0]), e[1], mapped(e[2])) for e in moved}
    added = en - eo - moved_to

    def per_pred(es) -> dict[str, int]:
        return dict(Counter(e[1] for e in es).most_common())

    def per_class(ks) -> dict[str, int]:
        return dict(Counter(k[0] for k in ks).most_common())

    rn, ro = _review(new), _review(old)
    ro_mapped = {(mapped(k[0]), k[1], mapped(k[2])) for k in ro}
    eo_mapped = {(mapped(e[0]), e[1], mapped(e[2])) for e in eo}
    entered = [k for k in rn if k not in ro_mapped]
    from_graph = [k for k in entered if k in eo_mapped]
    left = [k for k in ro if (mapped(k[0]), k[1], mapped(k[2])) not in rn]
    into_graph = [k for k in left if (mapped(k[0]), k[1], mapped(k[2])) in en]
    reasons = Counter(r for k in entered for r in rn[k])
    cut = lambda xs: sorted(xs)[:examples]  # noqa: E731
    return {
        "nodes": {"before": len(no), "after": len(nn), "added": len(new_keys - old_keys),
                  "removed": len(old_keys - new_keys - set(merged)), "merged": len(merged),
                  "added_by_class": per_class(new_keys - old_keys),
                  "removed_by_class": per_class(old_keys - new_keys - set(merged)),
                  "merged_examples": [f"{_fmt(a)} -> {_fmt(b)}" for a, b in cut(merged.items())],
                  "removed_examples": [_fmt(k) for k in cut(old_keys - new_keys - set(merged))],
                  "added_examples": [_fmt(k) for k in cut(new_keys - old_keys)]},
        "edges": {"before": len(eo), "after": len(en), "added": len(added), "removed": len(removed),
                  "moved_by_merge": len(moved), "added_by_predicate": per_pred(added),
                  "removed_by_predicate": per_pred(removed),
                  "removed_examples": [_efmt(e) for e in cut(removed)],
                  "added_examples": [_efmt(e) for e in cut(added)]},
        "evidence": {"before": sum(len(e.evidence) for e in go.edges), "after": sum(len(e.evidence) for e in gn.edges)},
        "review": {"before": len(ro), "after": len(rn), "entered": len(entered), "left": len(left),
                   "entered_from_graph": len(from_graph), "left_into_graph": len(into_graph),
                   "entered_reasons": dict(reasons.most_common(8)),
                   "entered_from_graph_examples": [f"{_efmt(k)} ({'; '.join(rn[k])})" for k in cut(from_graph)],
                   "entered_examples": [f"{_efmt(k)} ({'; '.join(rn[k])})" for k in cut(set(entered) - set(from_graph))]},
    }
