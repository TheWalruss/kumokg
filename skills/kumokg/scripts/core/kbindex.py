"""Scalable read model of a committed graph for the Studio: filtered views, hierarchical clusters, tables, sources.

The Explorer never receives the whole graph. ``KBIndex.view`` applies the user's filters on the server and, when more
entities pass than the client's budget, folds them into a deterministic cluster tree (Louvain, recursively split
until every leaf holds at most ``LEAF_MAX`` entities and every branch at most ``BRANCH_MAX`` children). Clusters
are opened greedily, largest first, while the visible count stays within the budget, so a narrowing filter
automatically decomposes clusters. Relations between folded groups are aggregated into counted links.

One ``KBIndex`` is built per graph version and shared by all requests (see ``studio.server.StudioState``).
"""
from __future__ import annotations

import heapq
import json
import re
import threading
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path
from typing import Any, Iterable

import networkx as nx

from .ir import Edge, Graph, Node, Ontology, Workspace, evidence_text

LEAF_MAX = 60
BRANCH_MAX = 30
DEFAULT_BUDGET = 150
EDGE_BUDGET = 4000
LINK_BUDGET = 2500
STRUCTURED_KINDS = {"table", "json"}


def fold(s: Any) -> str:
    return " ".join(str(s).casefold().split())


def _csv(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


def _truthy(v: Any) -> bool:
    return str(v).lower() in ("1", "true", "yes", "on")


def normalize_filters(raw: dict[str, Any]) -> dict[str, Any]:
    """Canonical filter dict (also the cache key) from query-string style input."""
    f = {
        "classes": sorted(set(_csv(raw.get("classes")))),
        "hide_classes": sorted(set(_csv(raw.get("hide_classes")))),
        "preds": sorted(set(_csv(raw.get("preds")))),
        "hide_preds": sorted(set(_csv(raw.get("hide_preds")))),
        "hide_mods": sorted(set(_csv(raw.get("hide_mods")))),
        "q": fold(raw.get("q") or ""),
        "nbrs": _truthy(raw.get("nbrs")),
        "doc": str(raw.get("doc") or ""),
        "min_conf": float(raw.get("min_conf") or 0.0),
        "as_of": raw.get("as_of") or None,
        "superseded": _truthy(raw.get("superseded") or raw.get("include_superseded")),
        # unconnected entities (no relation left after the other filters): "" shows all, "hide" or "only"
        "isolated": ("hide" if _truthy(raw.get("hide_isolated")) else
                     str(raw.get("isolated") or "").lower() if str(raw.get("isolated") or "").lower() in ("hide", "only") else ""),
        # predicates that do not count as a connection for that filter ("MENTIONS": every entity is on some page)
        "isolated_ignore": sorted(set(_csv(raw.get("isolated_ignore")))),
    }
    return f


class ClusterTree:
    """Deterministic hierarchy over a node set. Cluster ids are paths: ``c3``, ``c3.1``, ... (root is ``c``)."""

    def __init__(self) -> None:
        self.children: dict[str, list[str]] = {}   # cluster -> child cluster ids
        self.members: dict[str, list[str]] = {}    # cluster -> direct node members
        self.size: dict[str, int] = {}
        self.info: dict[str, dict[str, Any]] = {}
        self.path: dict[str, list[str]] = {}       # node id -> cluster ids from the top level down (root excluded)
        self.parent: dict[str, str | None] = {}

    def all_members(self, cid: str) -> list[str]:
        out = list(self.members.get(cid, []))
        for c in self.children.get(cid, []):
            out.extend(self.all_members(c))
        return out



def alt_names(n: Node) -> list[str]:
    """Textual aliases, then editorial names (labels not from the sources), for lookup and search."""
    return [*n.aliases, *(n.properties.get("editorial_names") or [])]

class KBIndex:
    def __init__(self, ws: Workspace, graph: Graph | None = None, ontology: Ontology | None = None):
        self.ws = ws
        self.graph = graph if graph is not None else ws.load_graph()
        self.ont = ontology if ontology is not None else (ws.load_ontology(True) or ws.load_ontology(False) or Ontology())
        m = ws.load_manifest() if ws.exists() else None
        self.sources = list(m.sources) if m else []
        self.docs = {s.doc_id: s.name for s in self.sources}
        self.nodes: dict[str, Node] = self.graph.node_map()
        self.edges: list[Edge] = list(self.graph.edges)
        self.emap: dict[str, Edge] = {e.id: e for e in self.edges}
        self.hash = self.graph.content_hash()
        self.out: dict[str, list[Edge]] = defaultdict(list)
        self.inc: dict[str, list[Edge]] = defaultdict(list)
        for e in self.edges:
            self.out[e.source_id].append(e)
            self.inc[e.target_id].append(e)
        self.search_text = {nid: fold(" | ".join([n.canonical_name, *alt_names(n)])) for nid, n in self.nodes.items()}
        self.degree: Counter = Counter()
        for e in self.edges:
            if e.active_at(None):
                self.degree[e.source_id] += 1
                self.degree[e.target_id] += 1
        # provenance per node: evidence on the node itself plus on its active incident edges
        self.node_refs: Counter = Counter()
        self.node_docs: dict[str, set[str]] = defaultdict(set)
        self.node_mods: dict[str, set[str]] = defaultdict(set)
        for n in self.nodes.values():
            for ev in n.evidence:
                self.node_refs[n.id] += 1
                self.node_docs[n.id].add(ev.doc_id)
                self.node_mods[n.id].add(ev.kind)
        for e in self.edges:
            if not e.active_at(None):
                continue
            for ev in e.evidence:
                for nid in (e.source_id, e.target_id):
                    self.node_refs[nid] += 1
                    self.node_docs[nid].add(ev.doc_id)
                    self.node_mods[nid].add(ev.kind)
        self.labels = sorted({n.label for n in self.nodes.values()})
        self.predicates = Counter(e.type for e in self.edges if e.active_at(None))
        self.breakpoints = sorted({t for e in self.edges for t in (e.valid_from, e.valid_to) if t})
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._sources: list[dict[str, Any]] | None = None
        self._tables: dict[str, list[dict[str, Any]]] = {}

    # ------------------------------------------------------------------------------- small helpers
    def _structural(self, nid: str) -> bool:
        n = self.nodes.get(nid)
        return bool(n and n.evidence and all(ev.kind in STRUCTURED_KINDS for ev in n.evidence))

    def node_ref(self, nid: str) -> dict[str, Any]:
        n = self.nodes.get(nid)
        return {"id": nid, "name": n.canonical_name if n else nid, "label": n.label if n else "?"}

    def name(self, nid: str) -> str:
        n = self.nodes.get(nid)
        return n.canonical_name if n else nid

    def resolve(self, text: str) -> list[str]:
        """Node ids for an id, canonical name or alias (case- and space-insensitive)."""
        if text in self.nodes:
            return [text]
        key = fold(text)
        exact = [nid for nid, n in self.nodes.items() if fold(n.canonical_name) == key]
        if exact:
            return sorted(exact)
        return sorted(nid for nid, n in self.nodes.items() if any(fold(a) == key for a in alt_names(n)))

    def edge_dict(self, e: Edge, as_of: str | None = None) -> dict[str, Any]:
        return {"id": e.id, "source": e.source_id, "target": e.target_id, "type": e.type, "status": e.status,
                "active": e.active_at(as_of), "valid_from": e.valid_from, "valid_to": e.valid_to,
                "confidence": e.confidence, "superseded_by": e.superseded_by, "evidence_count": len(e.evidence)}

    def incident(self, nid: str, limit: int = 200) -> dict[str, Any]:
        """Active relations of one node, strongest first, for the provenance drawer."""
        edges = [e for e in self.out.get(nid, []) + self.inc.get(nid, []) if e.active_at(None)]
        edges.sort(key=lambda e: (-len(e.evidence), -e.confidence, e.type, e.id))
        by_pred = Counter(e.type for e in edges)
        rows = [{"id": e.id, "source": e.source_id, "source_name": self.name(e.source_id),
                 "source_label": self.node_ref(e.source_id)["label"], "type": e.type, "target": e.target_id,
                 "target_name": self.name(e.target_id), "target_label": self.node_ref(e.target_id)["label"],
                 "confidence": e.confidence, "evidence_count": len(e.evidence)} for e in edges[:limit]]
        return {"total": len(edges), "relations": rows, "by_predicate": by_pred.most_common(30)}

    # ------------------------------------------------------------------------------- filtering
    def _filtered(self, f: dict[str, Any]) -> tuple[list[str], list[Edge]]:
        classes, hide_classes = set(f["classes"]), set(f["hide_classes"])
        preds, hide_preds, hide_mods = set(f["preds"]), set(f["hide_preds"]), set(f["hide_mods"])
        as_of, doc = f["as_of"], f["doc"]

        def node_ok(n: Node) -> bool:
            if classes and n.label not in classes:
                return False
            if n.label in hide_classes:
                return False
            mods = self.node_mods.get(n.id)
            if hide_mods and mods and mods <= hide_mods:
                return False
            return True

        keep = {nid for nid, n in self.nodes.items() if node_ok(n)}
        edges = []
        for e in self.edges:
            if not (e.active_at(as_of) or (f["superseded"] and e.status in ("approved", "superseded"))):
                continue
            if e.source_id not in keep or e.target_id not in keep:
                continue
            if (preds and e.type not in preds) or e.type in hide_preds or e.confidence < f["min_conf"]:
                continue
            if doc and not any(ev.doc_id == doc for ev in e.evidence):
                continue
            edges.append(e)
        if doc:
            touched = {x for e in edges for x in (e.source_id, e.target_id)}
            keep = {nid for nid in keep if nid in touched or doc in self.node_docs.get(nid, ())}
        if preds:
            keep = {x for e in edges for x in (e.source_id, e.target_id)}
        if f["q"]:
            words = f["q"].split()
            hit = {nid for nid in keep if all(w in self.search_text[nid] for w in words)}
            if f["nbrs"]:
                extra = set()
                for e in edges:
                    if e.source_id in hit:
                        extra.add(e.target_id)
                    if e.target_id in hit:
                        extra.add(e.source_id)
                hit |= extra & keep
            keep = hit
        edges = [e for e in edges if e.source_id in keep and e.target_id in keep]
        if f["isolated"]:
            ignore = set(f.get("isolated_ignore") or ())
            touched = {x for e in edges if e.type not in ignore for x in (e.source_id, e.target_id)}
            if f["isolated"] == "hide":
                keep &= touched
            else:
                keep -= touched
                edges = []
        return sorted(keep), edges

    def _entry(self, f: dict[str, Any]) -> dict[str, Any]:
        key = json.dumps(f, sort_keys=True)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit
        nodes, edges = self._filtered(f)
        entry = {"nodes": nodes, "edges": edges, "tree": None, "tree_lock": threading.Lock()}
        deg: Counter = Counter()
        for e in edges:
            deg[e.source_id] += 1
            deg[e.target_id] += 1
        entry["degree"] = deg
        with self._lock:
            self._cache[key] = entry
            while len(self._cache) > 8:
                self._cache.popitem(last=False)
        return entry

    def _tree(self, entry: dict[str, Any]) -> ClusterTree:
        with entry["tree_lock"]:
            if entry["tree"] is None:
                entry["tree"] = self.build_tree(entry["nodes"], entry["edges"], entry["degree"])
            return entry["tree"]

    # ------------------------------------------------------------------------------- clustering
    def build_tree(self, node_ids: list[str], edges: list[Edge], degree: Counter) -> ClusterTree:
        G = nx.Graph()
        G.add_nodes_from(node_ids)
        for e in edges:
            if e.source_id == e.target_id:
                continue
            w = max(0.05, e.confidence)
            if G.has_edge(e.source_id, e.target_id):
                G[e.source_id][e.target_id]["weight"] += w
            else:
                G.add_edge(e.source_id, e.target_id, weight=w)
        tree = ClusterTree()
        rank = lambda nid: (-degree.get(nid, 0), self.name(nid).casefold(), nid)  # noqa: E731

        def label_of(nid: str) -> str:
            return self.nodes[nid].label if nid in self.nodes else "?"

        def split(members: list[str]) -> list[list[str]]:
            sub = G.subgraph(members)
            connected = [m for m in members if sub.degree(m) > 0]
            isolated = [m for m in members if sub.degree(m) == 0]
            parts: list[list[str]] = []
            if len(connected) > 1:
                comps = list(nx.connected_components(sub.subgraph(connected)))
                for comp in comps:
                    if len(comp) > LEAF_MAX:
                        found = nx.algorithms.community.louvain_communities(sub.subgraph(comp), weight="weight", seed=42)
                        parts.extend(sorted(p) for p in found)
                    else:
                        parts.append(sorted(comp))
            elif connected:
                parts.append(connected)
            by_label: dict[str, list[str]] = defaultdict(list)
            for m in isolated:
                by_label[label_of(m)].append(m)
            parts.extend(v for _, v in sorted(by_label.items()))
            if len(parts) == 1 and len(parts[0]) > LEAF_MAX:
                # Louvain found no structure: fall back to class, then to slices in degree order
                only = parts[0]
                groups: dict[str, list[str]] = defaultdict(list)
                for m in only:
                    groups[label_of(m)].append(m)
                if len(groups) > 1:
                    parts = [v for _, v in sorted(groups.items())]
                else:
                    ordered = sorted(only, key=rank)
                    step = max(LEAF_MAX, -(-len(ordered) // BRANCH_MAX))
                    parts = [ordered[i:i + step] for i in range(0, len(ordered), step)]
            return sorted((sorted(p, key=rank) for p in parts if p), key=lambda p: (-len(p), rank(p[0])))

        def describe(cid: str, members: list[str], kind: str = "community") -> None:
            labels = Counter(label_of(m) for m in members)
            # name a group after its best-connected text-grounded entities; nodes that only come from tables
            # (pages, catalogue rows) are hubs by construction and make poor names
            hubs = sorted(members, key=lambda m: (self._structural(m), rank(m)))[:3]
            sub_edges = G.subgraph(members).number_of_edges()
            if kind == "isolated":
                name = f"Unconnected {labels.most_common(1)[0][0]}"
            elif kind == "other":
                name = f"Other groups ({len(tree.children.get(cid, []))})"
            else:
                name = " · ".join(self.name(h) for h in hubs)
            tree.info[cid] = {"name": name, "kind": kind, "labels": dict(labels.most_common(6)),
                              "hubs": [self.node_ref(h) for h in hubs], "internal_edges": sub_edges}

        def make(cid: str, members: list[str], parent: str | None, ancestry: list[str], depth: int) -> None:
            tree.parent[cid] = parent
            tree.size[cid] = len(members)
            here = ancestry + ([cid] if cid != "c" else [])
            if len(members) <= LEAF_MAX or depth > 12:
                tree.members[cid] = sorted(members, key=rank)
                tree.children[cid] = []
                for m in members:
                    tree.path[m] = here
                return
            parts = split(members)
            direct = [p[0] for p in parts if len(p) == 1]
            groups = [p for p in parts if len(p) > 1]
            rest: list[list[str]] = []
            singles: list[str] = []
            if len(groups) + len(direct) > BRANCH_MAX:
                # keep the largest groups; fold the small remainder (and stray singletons) into one "Other" cluster
                keep_n = max(1, BRANCH_MAX - 1)
                rest, groups = groups[keep_n:], groups[:keep_n]
                singles, direct = direct, []
            tree.members[cid] = sorted(direct, key=rank)
            for m in direct:
                tree.path[m] = here
            kids = []
            for i, p in enumerate(groups):
                kid = f"{cid}{i}" if cid == "c" else f"{cid}.{i}"
                kids.append(kid)
                isolated = all(G.degree(m) == 0 for m in p)
                make(kid, p, cid, here, depth + 1)
                describe(kid, p, "isolated" if isolated else "community")
            if rest or singles:
                kid = f"{cid}{len(groups)}" if cid == "c" else f"{cid}.{len(groups)}"
                kids.append(kid)
                make_other(kid, rest, singles, cid, here, depth + 1)
            tree.children[cid] = kids

        def make_other(cid: str, rest: list[list[str]], singles: list[str], parent: str, ancestry: list[str], depth: int) -> None:
            """A bucket of many small groups: its children are those groups, packed BRANCH_MAX at a time."""
            tree.parent[cid] = parent
            members = [m for p in rest for m in p] + singles
            tree.size[cid] = len(members)
            here = ancestry + [cid]
            if len(members) <= LEAF_MAX:
                tree.members[cid] = sorted(members, key=rank)
                tree.children[cid] = []
                for m in members:
                    tree.path[m] = here
                describe(cid, members, "other")
                tree.info[cid]["name"] = f"Small groups ({len(members)})"
                return
            groups = list(rest)
            if singles:
                groups.extend(singles[i:i + LEAF_MAX] for i in range(0, len(singles), LEAF_MAX))
            kids: list[str] = []
            tree.members[cid] = []
            if len(groups) > BRANCH_MAX:
                per = -(-len(groups) // BRANCH_MAX)
                bundles = [groups[i:i + per] for i in range(0, len(groups), per)]
                for i, b in enumerate(bundles):
                    kid = f"{cid}.{i}"
                    kids.append(kid)
                    make_other(kid, b, [], cid, here, depth + 1)
            else:
                for i, p in enumerate(groups):
                    kid = f"{cid}.{i}"
                    kids.append(kid)
                    make(kid, p, cid, here, depth + 1)
                    describe(kid, p, "isolated" if all(G.degree(m) == 0 for m in p) else "community")
            tree.children[cid] = kids
            describe(cid, members, "other")

        make("c", list(node_ids), None, [], 0)
        return tree

    # ------------------------------------------------------------------------------- views
    def view(self, raw_filters: dict[str, Any], expanded: Iterable[str] = (), collapsed: Iterable[str] = (),
             reveal: Iterable[str] = (), budget: int = DEFAULT_BUDGET) -> dict[str, Any]:
        f = normalize_filters(raw_filters)
        budget = max(20, min(3000, int(budget or DEFAULT_BUDGET)))
        entry = self._entry(f)
        nodes, edges, deg = entry["nodes"], entry["edges"], entry["degree"]
        by_label = Counter(self.nodes[n].label for n in nodes)
        by_pred = Counter(e.type for e in edges)
        base = {"graph_hash": self.hash, "filters": f, "budget": budget, "labels": self.labels,
                "predicates": self.predicates.most_common(), "modalities": sorted({m for s in self.node_mods.values() for m in s}),
                "temporal_breakpoints": self.breakpoints, "docs": [{"doc_id": d, "name": n} for d, n in sorted(self.docs.items(), key=lambda kv: kv[1])],
                "counts": {"nodes_total": len(self.nodes), "edges_total": len(self.edges), "nodes": len(nodes), "edges": len(edges),
                           "by_label": dict(by_label.most_common()), "by_predicate": by_pred.most_common(80)}}
        if len(nodes) <= budget:
            items = [self._node_item(n, deg, [], -1) for n in nodes]
            out_edges = sorted(edges, key=lambda e: (-e.confidence, -len(e.evidence), e.id))[:EDGE_BUDGET]
            return base | {"mode": "flat", "items": items, "edges": [self.edge_dict(e, f["as_of"]) for e in out_edges],
                           "links": [], "open": [], "truncated_edges": max(0, len(edges) - len(out_edges)),
                           "counts": base["counts"] | {"visible": len(items)}}
        tree = self._tree(entry)
        # explicit expansions open their ancestors too; an explicit collapse wins, except on the path to a revealed node
        opened = {"c"}
        for cid in expanded:
            if cid in tree.size:
                opened.add(cid)
                opened.update(self._ancestors(tree, cid))
        needed = {c for r in reveal if r in tree.path for c in tree.path[r]}
        collapsed = set(collapsed) - needed
        opened = ((opened | needed) - collapsed) | {"c"}

        def visible_count() -> int:
            n = 0
            stack = ["c"]
            while stack:
                c = stack.pop()
                n += len(tree.members.get(c, []))
                for k in tree.children.get(c, []):
                    if k in opened:
                        stack.append(k)
                    else:
                        n += 1
            return n

        count = visible_count()
        heap: list[tuple[int, int, str]] = []

        def prio(k: str) -> tuple[int, int, str]:
            # groups of a handful of entities are not worth folding: open them first, then the largest
            return (0 if tree.size[k] <= 4 else 1, -tree.size[k], k)

        def push_frontier() -> None:
            stack = ["c"]
            while stack:
                c = stack.pop()
                for k in tree.children.get(c, []):
                    if k in opened:
                        stack.append(k)
                    elif k not in collapsed:
                        heapq.heappush(heap, prio(k))

        push_frontier()
        while heap:
            _, _, c = heapq.heappop(heap)
            if c in opened:
                continue
            cost = len(tree.children.get(c, [])) + len(tree.members.get(c, [])) - 1
            if count + cost > budget:
                continue
            opened.add(c)
            count += cost
            for k in tree.children.get(c, []):
                if k not in collapsed:
                    heapq.heappush(heap, prio(k))

        rep: dict[str, str] = {}
        for n in nodes:
            r = n
            for c in tree.path.get(n, []):
                if c not in opened:
                    r = c
                    break
            rep[n] = r
        top_index = {c: i for i, c in enumerate(tree.children.get("c", []))}
        items: list[dict[str, Any]] = []
        cluster_deg: Counter = Counter()
        real: list[Edge] = []
        links: dict[tuple[str, str], dict[str, Any]] = {}
        for e in edges:
            a, b = rep[e.source_id], rep[e.target_id]
            if a == b:
                continue
            if a == e.source_id and b == e.target_id:
                real.append(e)
                continue
            cluster_deg[a] += 1
            cluster_deg[b] += 1
            key = (a, b) if a < b else (b, a)
            lk = links.get(key)
            if lk is None:
                lk = links[key] = {"id": f"l:{key[0]}|{key[1]}", "kind": "link", "source": key[0], "target": key[1],
                                   "count": 0, "types": Counter(), "confidence": 0.0}
            lk["count"] += 1
            lk["types"][e.type] += 1
            lk["confidence"] = max(lk["confidence"], e.confidence)
        shown: set[str] = set()
        for n in nodes:
            r = rep[n]
            if r in shown:
                continue
            shown.add(r)
            path = tree.path.get(n, [])
            top = top_index.get(path[0], -1) if path else -1
            if r == n:
                items.append(self._node_item(n, deg, path, top))
            else:
                info = tree.info.get(r, {})
                cpath = path[:path.index(r)] if r in path else []
                items.append({"id": r, "kind": "cluster", "name": info.get("name", r), "cluster_kind": info.get("kind"),
                              "size": tree.size[r], "labels": info.get("labels", {}), "hubs": info.get("hubs", []),
                              "internal_edges": info.get("internal_edges", 0), "path": cpath, "community": top,
                              "degree": cluster_deg[r], "child_count": len(tree.children.get(r, [])) + len(tree.members.get(r, []))})
        real.sort(key=lambda e: (-e.confidence, -len(e.evidence), e.id))
        link_list = sorted(links.values(), key=lambda lk: (-lk["count"], lk["id"]))[:LINK_BUDGET]
        for lk in link_list:
            lk["types"] = lk["types"].most_common(4)
        return base | {"mode": "clustered", "items": items, "edges": [self.edge_dict(e, f["as_of"]) for e in real[:EDGE_BUDGET]],
                       "links": link_list, "open": sorted(opened - {"c"}), "truncated_edges": max(0, len(real) - EDGE_BUDGET),
                       "counts": base["counts"] | {"visible": len(items), "clusters": sum(1 for i in items if i["kind"] == "cluster")}}

    def _node_item(self, nid: str, deg: Counter, path: list[str], top: int) -> dict[str, Any]:
        n = self.nodes[nid]
        return {"id": nid, "kind": "node", "name": n.canonical_name, "label": n.label, "degree": deg.get(nid, 0),
                "total_degree": self.degree.get(nid, 0), "path": path, "community": top,
                "evidence_count": len(n.evidence), "refs": self.node_refs.get(nid, 0), "modalities": sorted(self.node_mods.get(nid, ()))}

    def cluster(self, raw_filters: dict[str, Any], cid: str, limit: int = 200) -> dict[str, Any]:
        f = normalize_filters(raw_filters)
        entry = self._entry(f)
        tree = self._tree(entry)
        if cid not in tree.size:
            raise KeyError(cid)
        members = tree.all_members(cid)
        deg = entry["degree"]
        mset = set(members)
        inner = Counter(e.type for e in entry["edges"] if e.source_id in mset and e.target_id in mset)
        members.sort(key=lambda m: (-deg.get(m, 0), self.name(m).casefold()))
        info = tree.info.get(cid, {})
        kids = [{"id": k, "name": tree.info.get(k, {}).get("name", k), "size": tree.size[k]} for k in tree.children.get(cid, [])]
        return {"id": cid, "name": info.get("name", cid), "kind": info.get("kind"), "size": len(members),
                "labels": dict(Counter(self.nodes[m].label for m in members).most_common()), "hubs": info.get("hubs", []),
                "path": [{"id": p, "name": tree.info.get(p, {}).get("name", p)} for p in self._ancestors(tree, cid)],
                "children": kids, "internal_predicates": inner.most_common(15), "internal_edges": sum(inner.values()),
                "members": [self.node_ref(m) | {"degree": deg.get(m, 0)} for m in members[:limit]]}

    @staticmethod
    def _ancestors(tree: ClusterTree, cid: str) -> list[str]:
        out = []
        p = tree.parent.get(cid)
        while p and p != "c":
            out.append(p)
            p = tree.parent.get(p)
        return out[::-1]

    def link(self, raw_filters: dict[str, Any], a: str, b: str, limit: int = 100) -> dict[str, Any]:
        """The relations folded into one aggregated link between two visible items (clusters or nodes)."""
        f = normalize_filters(raw_filters)
        entry = self._entry(f)

        def members(x: str) -> set[str]:
            if x in self.nodes:
                return {x}
            return set(self._tree(entry).all_members(x))

        A, B = members(a), members(b)
        rows = [e for e in entry["edges"] if (e.source_id in A and e.target_id in B) or (e.source_id in B and e.target_id in A)]
        rows.sort(key=lambda e: (-len(e.evidence), -e.confidence, e.id))
        return {"total": len(rows), "by_predicate": Counter(e.type for e in rows).most_common(20),
                "relations": [{"id": e.id, "source": e.source_id, "source_name": self.name(e.source_id), "type": e.type,
                               "target": e.target_id, "target_name": self.name(e.target_id), "confidence": e.confidence,
                               "evidence_count": len(e.evidence)} for e in rows[:limit]]}

    # ------------------------------------------------------------------------------- search + paths
    def suggest(self, q: str, limit: int = 12) -> list[dict[str, Any]]:
        """Entities for an autocomplete box: exact name, alias, prefix, word prefix, then substring; hubs first."""
        if q in self.nodes:
            return [self.node_ref(q) | {"degree": self.degree.get(q, 0), "alias": None}]
        key = fold(q)
        if not key:
            return []
        scored = []
        for nid, n in self.nodes.items():
            name = fold(n.canonical_name)
            alts = alt_names(n)
            aliases = [fold(a) for a in alts]
            if name == key:
                rank, via = 0, None
            elif key in aliases:
                rank, via = 1, alts[aliases.index(key)]
            elif name.startswith(key):
                rank, via = 2, None
            elif any(w.startswith(key) for w in name.split()):
                rank, via = 3, None
            elif key in name:
                rank, via = 4, None
            elif any(key in a for a in aliases):
                rank, via = 5, next(a for a, f in zip(alts, aliases) if key in f)
            else:
                continue
            scored.append((rank, -self.degree.get(nid, 0), len(name), nid, via))
        scored.sort()
        return [self.node_ref(nid) | {"degree": -d, "alias": via} for _, d, _, nid, via in scored[:limit]]

    def _path_graph(self, f: dict[str, Any], directed: bool, skip_catalogue: bool) -> nx.Graph:
        entry = self._entry(f)
        key = ("G", directed, skip_catalogue)
        with entry["tree_lock"]:
            G = entry.get(key)
            if G is None:
                G = nx.MultiDiGraph() if directed else nx.MultiGraph()
                G.add_nodes_from(entry["nodes"])
                for e in entry["edges"]:
                    if e.source_id != e.target_id:
                        G.add_edge(e.source_id, e.target_id, key=e.id)
                entry[key] = G
        return G

    def paths(self, raw_filters: dict[str, Any], a: str, b: str, k: int = 5, max_hops: int = 6, directed: bool = False,
              skip_catalogue: bool = True, slack: int = 2) -> dict[str, Any]:
        """Shortest connections between two entities: the shortest path and up to ``k`` - 1 alternatives no more than
        ``slack`` hops longer (Yen's algorithm over simple paths). Each hop carries its strongest relation and quote.
        With ``skip_catalogue``, entities known only from tables (pages, catalogue rows) are not used as stepping
        stones, so two terms are not "connected" merely by being mentioned on the same page."""
        from .retrieval import _evidence_ref

        for x in (a, b):
            if x not in self.nodes:
                raise KeyError(x)
        f = normalize_filters(raw_filters)
        base = self._path_graph(f, directed, False)
        if a not in base or b not in base:
            return {"source": self.node_ref(a), "target": self.node_ref(b), "paths": [], "reason": "filtered",
                    "message": "One of the two entities is hidden by the current filters."}
        G = base
        if skip_catalogue:
            drop = [n for n in base.nodes if n not in (a, b) and self._structural(n)]
            if drop:
                G = base.subgraph([n for n in base.nodes if n not in set(drop)])
        simple = nx.DiGraph(G) if directed else nx.Graph(G)
        k = max(1, min(20, int(k)))
        max_hops = max(1, min(12, int(max_hops)))
        found: list[list[str]] = []
        try:
            for p in nx.shortest_simple_paths(simple, a, b):
                if len(p) - 1 > max_hops or (found and len(p) - 1 > len(found[0]) - 1 + slack):
                    break
                found.append(p)
                if len(found) >= k:
                    break
        except nx.NetworkXNoPath:
            found = []
        if not found:
            reason = "too_far" if nx.has_path(simple, a, b) else "disconnected"
            return {"source": self.node_ref(a), "target": self.node_ref(b), "paths": [], "reason": reason,
                    "message": (f"No path within {max_hops} hops." if reason == "too_far"
                                else "These entities are not connected under the current settings.")}

        def hop(u: str, v: str) -> dict[str, Any]:
            cands = []
            data = G.get_edge_data(u, v) or {}
            cands += [(eid, True) for eid in data]
            if not directed:
                cands = [(eid, self.emap[eid].source_id == u) for eid, _ in cands]
            es = sorted(cands, key=lambda c: (-len(self.emap[c[0]].evidence), -self.emap[c[0]].confidence, c[0]))
            eid, forward = es[0]
            e = self.emap[eid]
            evd = e.evidence[0] if e.evidence else None
            return {"id": e.id, "type": e.type, "forward": forward, "source": e.source_id, "target": e.target_id,
                    "confidence": e.confidence, "evidence_count": len(e.evidence),
                    "quote": " ".join(evidence_text(evd).split())[:300] if evd else "",
                    "citation": _evidence_ref(evd, self.docs) if evd else "",
                    "alternatives": [{"id": x, "type": self.emap[x].type, "forward": fw} for x, fw in es[1:6]],
                    "parallel": len(es)}

        out = []
        for p in found:
            hops = [hop(u, v) for u, v in zip(p, p[1:])]
            out.append({"nodes": [self.node_ref(n) | {"degree": self.degree.get(n, 0)} for n in p], "hops": hops,
                        "length": len(p) - 1,
                        "strength": round(sum(h["confidence"] for h in hops) / len(hops), 3)})
        return {"source": self.node_ref(a), "target": self.node_ref(b), "paths": out, "shortest": out[0]["length"],
                "directed": directed, "skip_catalogue": skip_catalogue}

    # ------------------------------------------------------------------------------- sources
    def source_stats(self) -> list[dict[str, Any]]:
        if self._sources is not None:
            return self._sources
        ents: dict[str, set[str]] = defaultdict(set)
        rels: dict[str, set[str]] = defaultdict(set)
        refs: Counter = Counter()
        node_refs: dict[str, Counter] = defaultdict(Counter)
        for n in self.nodes.values():
            for ev in n.evidence:
                ents[ev.doc_id].add(n.id)
                refs[ev.doc_id] += 1
        for e in self.edges:
            if e.status != "approved":
                continue
            for ev in e.evidence:
                rels[ev.doc_id].add(e.id)
                ents[ev.doc_id].update((e.source_id, e.target_id))
                refs[ev.doc_id] += 1
                node_refs[ev.doc_id][e.source_id] += 1
                node_refs[ev.doc_id][e.target_id] += 1
        keys: dict[str, str] = {}
        for s in self.sources:
            for k in (s.doc_id, s.name, s.rel_path, Path(s.name).stem):
                if k:
                    keys.setdefault(fold(k), s.doc_id)
        linked: dict[str, list[str]] = defaultdict(list)
        for n in self.nodes.values():
            for v in n.properties.values():
                for x in (v if isinstance(v, list) else [v]):
                    if isinstance(x, str) and fold(x) in keys:
                        linked[keys[fold(x)]].append(n.id)
        chunks = Counter(c.doc_id for c in self.ws.load_chunks().values()) if self.ws.chunks_path.exists() else Counter()
        audit = {}
        try:
            from .ir import read_json
            audit = {f.get("doc_id"): f for f in (read_json(self.ws.audit_path, {}) or {}).get("files", []) if f.get("doc_id")}
        except Exception:
            audit = {}
        out = []
        for s in self.sources:
            a = audit.get(s.doc_id, {})
            ranked = [nid for nid, _ in node_refs[s.doc_id].most_common() if nid in self.nodes]
            top: dict[str, list[dict[str, Any]]] = {}
            for nid in ranked:
                lab = self.nodes[nid].label
                if lab in ("Page",) or len(top.get(lab, [])) >= 3:
                    continue
                top.setdefault(lab, []).append(self.node_ref(nid) | {"refs": node_refs[s.doc_id][nid]})
                if sum(len(v) for v in top.values()) >= 12:
                    break
            out.append({"doc_id": s.doc_id, "name": s.name, "path": s.path, "rel_path": s.rel_path, "ext": s.ext,
                        "modality": s.modality, "size_bytes": s.size_bytes, "status": s.status,
                        "pages": int((a.get("details") or {}).get("page_count") or 0), "chunks": chunks.get(s.doc_id, 0),
                        "entities": len(ents.get(s.doc_id, ())), "relations": len(rels.get(s.doc_id, ())),
                        "references": refs.get(s.doc_id, 0),
                        "bibliography": self._bibliography(sorted(set(linked.get(s.doc_id, [])))),
                        "top_entities": top})
        self._sources = out
        return out

    def _bibliography(self, linked: list[str]) -> dict[str, Any]:
        """Catalogue relations (backed by a table / JSON cell) within two hops of the nodes that name this source file."""
        if not linked:
            return {"nodes": [], "triples": [], "summaries": []}
        triples: dict[str, dict[str, Any]] = {}
        summaries: list[dict[str, Any]] = []
        frontier, seen = list(linked), set(linked)
        for hop in range(2):
            nxt = []
            for nid in frontier:
                groups: dict[tuple[str, str, str], list[Edge]] = defaultdict(list)
                for e in self.out.get(nid, []) + self.inc.get(nid, []):
                    if e.status != "approved" or not any(ev.kind in STRUCTURED_KINDS for ev in e.evidence):
                        continue
                    other = e.target_id if e.source_id == nid else e.source_id
                    d = "out" if e.source_id == nid else "in"
                    groups[(d, e.type, self.node_ref(other)["label"])].append(e)
                for (d, pred, lab), es in groups.items():
                    if len(es) > 6:
                        summaries.append({"node": self.node_ref(nid), "dir": d, "type": pred, "label": lab, "count": len(es)})
                        continue
                    for e in es:
                        triples[e.id] = {"id": e.id, "source": self.node_ref(e.source_id), "type": e.type,
                                         "target": self.node_ref(e.target_id), "hop": hop}
                        other = e.target_id if e.source_id == nid else e.source_id
                        if other not in seen:
                            seen.add(other)
                            nxt.append(other)
            frontier = nxt
        return {"nodes": [self.node_ref(n) for n in linked], "triples": list(triples.values()), "summaries": summaries}

    # ------------------------------------------------------------------------------- tables
    def _entity_rows(self) -> list[dict[str, Any]]:
        if "entities" not in self._tables:
            self._tables["entities"] = [{
                "id": n.id, "name": n.canonical_name, "label": n.label, "aliases": n.aliases, "degree": self.degree.get(n.id, 0),
                "refs": self.node_refs.get(n.id, 0), "docs": len(self.node_docs.get(n.id, ())),
                "_text": self.search_text[n.id], "_docs": {fold(self.docs.get(d, d)) for d in self.node_docs.get(n.id, ())}}
                for n in self.nodes.values()]
        return self._tables["entities"]

    def _relation_rows(self) -> list[dict[str, Any]]:
        if "relations" not in self._tables:
            rows = []
            for e in self.edges:
                s, t = self.nodes.get(e.source_id), self.nodes.get(e.target_id)
                quote = " ".join(evidence_text(e.evidence[0]).split())[:240] if e.evidence else ""
                docs = sorted({self.docs.get(ev.doc_id, ev.doc_id) for ev in e.evidence})
                rows.append({"id": e.id, "source": e.source_id, "source_name": s.canonical_name if s else e.source_id,
                             "source_label": s.label if s else "?", "type": e.type, "target": e.target_id,
                             "target_name": t.canonical_name if t else e.target_id, "target_label": t.label if t else "?",
                             "confidence": e.confidence, "status": e.status, "evidence_count": len(e.evidence),
                             "valid_from": e.valid_from, "valid_to": e.valid_to, "quote": quote, "docs": docs,
                             "_docs": {fold(d) for d in docs}, "_quote": fold(quote),
                             "_src": fold(s.canonical_name if s else ""), "_tgt": fold(t.canonical_name if t else "")})
            self._tables["relations"] = rows
        return self._tables["relations"]

    def _predicate_rows(self) -> list[dict[str, Any]]:
        if "predicates" not in self._tables:
            agg: dict[str, dict[str, Any]] = {}
            for e in self.edges:
                if not e.active_at(None):
                    continue
                s, t = self.nodes.get(e.source_id), self.nodes.get(e.target_id)
                r = agg.setdefault(e.type, {"type": e.type, "count": 0, "pairs": Counter(), "conf": 0.0, "evidence": 0})
                r["count"] += 1
                r["pairs"][f"{s.label if s else '?'} → {t.label if t else '?'}"] += 1
                r["conf"] += e.confidence
                r["evidence"] += len(e.evidence)
            rows = []
            for r in agg.values():
                rows.append({"type": r["type"], "count": r["count"], "pairs": r["pairs"].most_common(4),
                             "pair_count": len(r["pairs"]), "mean_confidence": round(r["conf"] / r["count"], 3),
                             "evidence": r["evidence"], "_text": fold(r["type"] + " " + " ".join(r["pairs"]))})
            self._tables["predicates"] = rows
        return self._tables["predicates"]

    def table(self, kind: str, filter_text: str = "", sort: str | None = None, desc: bool = False,
              offset: int = 0, limit: int = 50) -> dict[str, Any]:
        rows = {"entities": self._entity_rows, "relations": self._relation_rows, "predicates": self._predicate_rows}
        if kind not in rows:
            raise ValueError("kind must be entities, relations or predicates")
        data = rows[kind]()
        preds = parse_filter(filter_text, kind)
        hits = [r for r in data if all(p(r) for p in preds)]
        default = {"entities": ("degree", True), "relations": ("confidence", True), "predicates": ("count", True)}[kind]
        key = sort or default[0]
        if not sort:
            desc = default[1]
        if hits and key not in hits[0]:
            raise ValueError(f"unknown sort column {key!r}")

        def sk(r: dict[str, Any]) -> Any:
            v = r.get(key)
            if isinstance(v, (int, float)):
                return (0, v, "")
            if isinstance(v, list):
                return (0, len(v), "")
            return (1, 0, fold(v or ""))

        hits.sort(key=sk, reverse=desc)
        limit = max(1, min(500, int(limit)))
        offset = max(0, int(offset))
        page = [{k: v for k, v in r.items() if not k.startswith("_")} for r in hits[offset:offset + limit]]
        facet_key = {"entities": "label", "relations": "type", "predicates": None}[kind]
        facets = Counter(r[facet_key] for r in hits).most_common(40) if facet_key else []
        return {"kind": kind, "total": len(hits), "all": len(data), "offset": offset, "limit": limit, "sort": key,
                "desc": desc, "rows": page, "facets": facets}


_TOKEN = re.compile(r'(-?)(?:(\w+)(:|>=|<=|!=|>|<|=))?("([^"]*)"|\S+)')
_NUM_FIELDS = {"degree", "refs", "docs", "confidence", "conf", "evidence", "evidence_count", "count", "mean_confidence"}


def parse_filter(text: str, kind: str):
    """Field filters for Analyzer tables. Free words match names (entities), endpoints/predicate/quote (relations).

    ``class:Person,Work`` (any of), ``-class:Page`` (not), ``pred:AFFIRMS``, ``src:hermes``, ``tgt:"prima materia"``,
    ``srcclass:`` / ``tgtclass:``, ``doc:asclepius``, ``status:approved``, ``quote:soul``, ``alias:``,
    ``degree>10``, ``conf>=0.8``, ``refs>5``, ``evidence>2``.
    """
    preds = []
    for m in _TOKEN.finditer(text or ""):
        neg, field, op, raw, quoted = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        value = quoted if quoted is not None else raw
        if not field and raw in ("-",):
            continue
        p = _field_pred(kind, (field or "").lower(), op or "", value)
        preds.append((lambda r, p=p: not p(r)) if neg else p)
    return preds


def _field_pred(kind: str, field: str, op: str, value: str):
    vals = [fold(v) for v in value.split(",") if v.strip()] if op in (":", "=", "!=") else [fold(value)]
    any_of = lambda got: any(v == fold(got) for v in vals)  # noqa: E731
    contains = lambda hay: any(v in hay for v in vals)  # noqa: E731
    if field in _NUM_FIELDS or (op in (">", "<", ">=", "<=") and field):
        col = {"conf": "confidence", "evidence": "evidence_count" if kind == "relations" else "refs"}.get(field, field)
        try:
            num = float(value)
        except ValueError:
            raise ValueError(f"{field} needs a number, got {value!r}")
        ops = {">": lambda a: a > num, "<": lambda a: a < num, ">=": lambda a: a >= num, "<=": lambda a: a <= num,
               ":": lambda a: a == num, "=": lambda a: a == num, "!=": lambda a: a != num}
        if op not in ops:
            raise ValueError(f"bad operator for {field}")
        f = ops[op]
        return lambda r: isinstance(r.get(col), (int, float)) and f(r[col])
    neg = op == "!="
    if kind == "entities":
        if field in ("class", "label", "type"):
            p = lambda r: any_of(r["label"])  # noqa: E731
        elif field == "name":
            p = lambda r: contains(fold(r["name"]))  # noqa: E731
        elif field == "alias":
            p = lambda r: any(contains(fold(a)) for a in r["aliases"])  # noqa: E731
        elif field in ("doc", "source"):
            p = lambda r: any(contains(d) for d in r["_docs"])  # noqa: E731
        elif field == "id":
            p = lambda r: contains(fold(r["id"]))  # noqa: E731
        elif not field:
            p = lambda r: contains(r["_text"])  # noqa: E731
        else:
            raise ValueError(f"unknown entity field {field!r} (class, name, alias, doc, id, degree, refs, docs)")
    elif kind == "relations":
        if field in ("pred", "predicate", "type"):
            p = lambda r: any_of(r["type"])  # noqa: E731
        elif field in ("src", "source", "subject"):
            p = lambda r: contains(r["_src"])  # noqa: E731
        elif field in ("tgt", "target", "object"):
            p = lambda r: contains(r["_tgt"])  # noqa: E731
        elif field in ("srcclass", "sclass"):
            p = lambda r: any_of(r["source_label"])  # noqa: E731
        elif field in ("tgtclass", "tclass"):
            p = lambda r: any_of(r["target_label"])  # noqa: E731
        elif field in ("class", "label"):
            p = lambda r: any_of(r["source_label"]) or any_of(r["target_label"])  # noqa: E731
        elif field in ("node", "entity"):
            p = lambda r: contains(r["_src"]) or contains(r["_tgt"])  # noqa: E731
        elif field == "status":
            p = lambda r: any_of(r["status"])  # noqa: E731
        elif field in ("doc", "source_doc"):
            p = lambda r: any(contains(d) for d in r["_docs"])  # noqa: E731
        elif field == "quote":
            p = lambda r: contains(r["_quote"])  # noqa: E731
        elif not field:
            p = lambda r: contains(r["_src"]) or contains(r["_tgt"]) or contains(fold(r["type"])) or contains(r["_quote"])  # noqa: E731
        else:
            raise ValueError(f"unknown relation field {field!r} (pred, src, tgt, srcclass, tgtclass, class, node, "
                             "status, doc, quote, conf, evidence)")
    else:
        if field in ("pred", "type", ""):
            p = lambda r: contains(r["_text"])  # noqa: E731
        else:
            raise ValueError(f"unknown predicate field {field!r} (type, count, mean_confidence, evidence)")
    return (lambda r: not p(r)) if neg else p
