"""Collections: named groups of a workspace's sources, such as one tradition or one reader's library.

Stored in ``.kumokg/collections.json``::

    {"default": "hermetica",
     "collections": [{"id": "hermetica", "title": "Hermetica", "description": "...",
                      "sources": ["<doc_id or file name>", ...],
                      "shared": ["<doc_id or file name>", ...],
                      "mystic": true,
                      "style": {"backdrops": {...}, "plates": [...], "epigraph": {...}, "classColors": {...}}}]}

A source can belong to any number of collections. The reserved id ``all`` means every source, unfiltered.

Choosing a collection narrows the graph to what those sources say (:func:`filter_graph`): an edge is kept when some of
its evidence comes from them, with only that evidence, so every quote and citation stays inside the collection. Nodes
are kept when they have evidence there or touch a kept edge.

``shared`` lists reference sources that serve every collection, such as catalogue tables of editions, authors and pages.
Their rows count only where they touch what the collection's own sources attest: a page's PART_OF link stays when
that page is cited, but the pages of books outside the collection do not come along. ``style`` overrides top-level keys of the Studio theme's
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


def doc_ids(ws: Workspace, col: dict[str, Any], key: str = "sources") -> set[str]:
    """The doc_ids of a collection's `sources` (or `shared` sources). Entries may be doc_ids, file names or paths."""
    want = {str(s) for s in col.get(key) or []}
    if not want or not ws.manifest_path.exists():
        return set()
    return {s.doc_id for s in ws.load_manifest().sources if want & {s.doc_id, s.name, s.rel_path}}


def resolve(ws: Workspace, cid: str | None) -> tuple[str, set[str] | None]:
    """(collection id, its doc_ids); doc_ids is None for ``all``."""
    cid, docs, _ = scope(ws, cid)
    return cid, docs


def scope(ws: Workspace, cid: str | None) -> tuple[str, set[str] | None, set[str]]:
    """(collection id, its own doc_ids, its shared doc_ids); own doc_ids is None for ``all``."""
    cid = current_id(ws, cid)
    if cid == ALL:
        return cid, None, set()
    col = get(ws, cid) or {}
    own = doc_ids(ws, col)
    return cid, own, doc_ids(ws, col, "shared") - own


def filter_graph(graph: Graph, docs: set[str], shared: set[str] | frozenset = frozenset()) -> Graph:
    """The part of `graph` that the sources `docs` attest, with evidence from other sources removed. Evidence from
    `shared` sources keeps an edge only when one of its ends is attested by `docs`."""
    both = set(docs) | set(shared)
    edges, bare, by_shared, keep = [], [], [], set()
    for e in graph.edges:
        if not e.evidence:
            bare.append(e)
            continue
        if any(x.doc_id in docs for x in e.evidence):
            edges.append(e.model_copy(update={"evidence": [x for x in e.evidence if x.doc_id in both]}))
            keep.update((e.source_id, e.target_id))
        elif shared and any(x.doc_id in shared for x in e.evidence):
            by_shared.append(e)
    keep.update(n.id for n in graph.nodes if any(x.doc_id in docs for x in n.evidence))
    # Reference rows reach out from what the collection's own sources attest: along outgoing links as far as they go
    # (a cited page PART_OF its edition, TRANSLATION_OF its work), then one incoming link onto anything kept (the
    # work's author). Rows about other books (their pages) point out of those books and so stay out.
    taken: set[str] = set()
    grew = True
    while grew:
        grew = False
        for e in by_shared:
            if e.id not in taken and e.source_id in keep:
                taken.add(e.id)
                grew |= e.target_id not in keep
                keep.add(e.target_id)
    reached = set(keep)  # one step only: what this step adds does not pull in more
    for e in by_shared:
        if e.id not in taken and e.target_id in reached:
            taken.add(e.id)
            keep.add(e.source_id)
    edges += [e.model_copy(update={"evidence": [x for x in e.evidence if x.doc_id in shared]})
              for e in by_shared if e.id in taken]
    nodes = []
    for n in graph.nodes:
        if n.id in keep:
            nodes.append(n.model_copy(update={"evidence": [x for x in n.evidence if x.doc_id in both]}))
    # edges without evidence (structural links) stay when both ends are in the collection
    edges += [e for e in bare if e.source_id in keep and e.target_id in keep]
    return Graph(schema_version=graph.schema_version, nodes=nodes, edges=edges, meta=dict(graph.meta))


def load_graph(ws: Workspace, cid: str | None = None) -> Graph:
    """The workspace graph, narrowed to collection `cid` (default: the workspace default; ``all``: unfiltered)."""
    graph = ws.load_graph()
    _, docs, shared = scope(ws, cid)
    return graph if docs is None else filter_graph(graph, docs, shared)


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
    shared = [str(s) for s in col.get("shared") or []]
    if ws.manifest_path.exists():
        want = set(shared)
        shared = sorted(s.doc_id for s in ws.load_manifest().sources if want & {s.doc_id, s.name, s.rel_path})
    stored = {"id": cid, "title": str(col.get("title") or cid).strip(), "description": str(col.get("description") or "").strip(),
              "sources": sources, **({"shared": shared} if shared else {}),
              "mystic": col.get("mystic", True) is not False, "style": style}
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
