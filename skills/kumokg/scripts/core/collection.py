"""Collections: named groups of a workspace's sources, such as one tradition or one reader's library.

Stored in ``.kumokg/collections.json``::

    {"default": "hermetica",
     "collections": [{"id": "hermetica", "title": "Hermetica", "description": "...",
                      "sources": ["<doc_id or file name>", ...],
                      "mystic": true,
                      "style": {"backdrops": {...}, "plates": [...], "epigraph": {...}, "classColors": {...}}}]}

A source can belong to any number of collections. The reserved id ``all`` means every source, unfiltered.

Choosing a collection narrows the graph to what those sources say (:func:`filter_graph`): an edge is kept when some of
its evidence comes from them, with only that evidence, so every quote and citation stays inside the collection. Nodes
are kept when they have evidence there or touch a kept edge. ``style`` overrides top-level keys of the Studio theme's
``mystic.json`` for this collection; ``"mystic": false`` turns the mystical style off for it.
"""

from __future__ import annotations

import re
from typing import Any

from .ir import Graph, Workspace, read_json, write_json

ALL = "all"
FILE = "collections.json"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
STYLE_KEYS = ("backdrops", "plates", "epigraph", "classColors", "glyphs", "threads")


def load(ws: Workspace) -> dict[str, Any]:
    data = read_json(ws.p(FILE), None) or {}
    cols = [c for c in data.get("collections") or [] if isinstance(c, dict) and c.get("id")]
    return {"default": data.get("default"), "collections": cols}


def save(ws: Workspace, data: dict[str, Any]) -> None:
    write_json(ws.p(FILE), {"default": data.get("default"), "collections": data.get("collections") or []})


def get(ws: Workspace, cid: str | None) -> dict[str, Any] | None:
    return next((c for c in load(ws)["collections"] if c["id"] == cid), None)


def current_id(ws: Workspace, cid: str | None) -> str:
    """The collection to use: `cid`, else the workspace default, else ``all``. Raises ValueError for an unknown id."""
    data = load(ws)
    cid = (cid or "").strip() or data["default"] or ALL
    if cid != ALL and not any(c["id"] == cid for c in data["collections"]):
        raise ValueError(f"unknown collection {cid!r}; known: {', '.join([ALL] + [c['id'] for c in data['collections']])}")
    return cid


def doc_ids(ws: Workspace, col: dict[str, Any]) -> set[str]:
    """The doc_ids of a collection's sources. Entries may be doc_ids, file names or relative paths."""
    want = {str(s) for s in col.get("sources") or []}
    if not want or not ws.manifest_path.exists():
        return set()
    return {s.doc_id for s in ws.load_manifest().sources if want & {s.doc_id, s.name, s.rel_path}}


def resolve(ws: Workspace, cid: str | None) -> tuple[str, set[str] | None]:
    """(collection id, its doc_ids); doc_ids is None for ``all``."""
    cid = current_id(ws, cid)
    if cid == ALL:
        return cid, None
    return cid, doc_ids(ws, get(ws, cid) or {})


def filter_graph(graph: Graph, docs: set[str]) -> Graph:
    """The part of `graph` that the sources `docs` attest, with evidence from other sources removed."""
    edges, bare, keep = [], [], set()
    for e in graph.edges:
        if not e.evidence:
            bare.append(e)
            continue
        ev = [x for x in e.evidence if x.doc_id in docs]
        if ev:
            edges.append(e.model_copy(update={"evidence": ev}))
            keep.update((e.source_id, e.target_id))
    nodes = []
    for n in graph.nodes:
        ev = [x for x in n.evidence if x.doc_id in docs]
        if ev or n.id in keep:
            nodes.append(n.model_copy(update={"evidence": ev}))
            keep.add(n.id)
    # edges without evidence (structural links) stay when both ends are in the collection
    edges += [e for e in bare if e.source_id in keep and e.target_id in keep]
    return Graph(schema_version=graph.schema_version, nodes=nodes, edges=edges, meta=dict(graph.meta))


def load_graph(ws: Workspace, cid: str | None = None) -> Graph:
    """The workspace graph, narrowed to collection `cid` (default: the workspace default; ``all``: unfiltered)."""
    graph = ws.load_graph()
    _, docs = resolve(ws, cid)
    return graph if docs is None else filter_graph(graph, docs)


def summary(ws: Workspace) -> dict[str, Any]:
    """Every collection with its source count, plus the default; for UIs and agents."""
    data = load(ws)
    out = []
    for c in data["collections"]:
        out.append({"id": c["id"], "title": c.get("title") or c["id"], "description": c.get("description") or "",
                    "sources": len(doc_ids(ws, c)), "mystic": c.get("mystic", True) is not False})
    return {"default": data["default"] or ALL, "collections": out}


def upsert(ws: Workspace, col: dict[str, Any], previous_id: str | None = None, make_default: bool = False) -> dict[str, Any]:
    """Create or replace a collection (renaming it from `previous_id` if given). Returns the stored collection."""
    cid = str(col.get("id") or "").strip().lower()
    if not ID_RE.match(cid) or cid == ALL:
        raise ValueError("collection id: lower-case letters, digits, '-' or '_', not 'all'")
    style = col.get("style") or {}
    if not isinstance(style, dict) or set(style) - set(STYLE_KEYS):
        raise ValueError(f"style keys must be among {', '.join(STYLE_KEYS)}")
    sources = [str(s) for s in col.get("sources") or []]
    if ws.manifest_path.exists():  # store doc_ids; drop entries that name no source
        want = set(sources)
        sources = sorted(s.doc_id for s in ws.load_manifest().sources if want & {s.doc_id, s.name, s.rel_path})
    stored = {"id": cid, "title": str(col.get("title") or cid).strip(), "description": str(col.get("description") or "").strip(),
              "sources": sources, "mystic": col.get("mystic", True) is not False, "style": style}
    data = load(ws)
    old = previous_id or cid
    if cid != old and any(c["id"] == cid for c in data["collections"]):
        raise ValueError(f"a collection {cid!r} already exists")
    cols = [c for c in data["collections"] if c["id"] not in (old, cid)]
    pos = next((i for i, c in enumerate(data["collections"]) if c["id"] == old), len(cols))
    cols.insert(min(pos, len(cols)), stored)
    default = data["default"]
    if make_default or default == old or not default:
        default = cid
    save(ws, {"default": default, "collections": cols})
    return stored


def delete(ws: Workspace, cid: str) -> None:
    data = load(ws)
    cols = [c for c in data["collections"] if c["id"] != cid]
    if len(cols) == len(data["collections"]):
        raise ValueError(f"unknown collection {cid!r}")
    default = data["default"] if data["default"] != cid else (cols[0]["id"] if cols else None)
    save(ws, {"default": default, "collections": cols})
