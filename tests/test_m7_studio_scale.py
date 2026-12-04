"""M7: Studio at scale: budgeted clustered views, Analyzer tables, the Datalog query engine and per-source stats."""
from __future__ import annotations

import random

import httpx
import pytest

from conftest import SKILL_DIR
from core import patcher, verifier, worker_pool as wp
from core.ir import Edge, Graph, Node, Ontology, RelationRule, EntityClass, TextEvidence, Workspace
from core.kbindex import LEAF_MAX, KBIndex, parse_filter
from core.kbquery import QueryError, parse, run_query
from studio.server import StudioServer

ASSETS = SKILL_DIR / "assets" / "studio"


def ev(i: int, doc: str = "doc-a") -> TextEvidence:
    return TextEvidence(doc_id=doc, chunk_id=f"{doc}::c{i:04d}", verbatim_quote=f"quote {i}")


def toy_graph() -> Graph:
    names = {"p:hermes": ("Hermes Trismegistus", "Person", ["Thrice-Great Hermes"]), "p:tat": ("Tat", "Person", []),
             "w:ch": ("Corpus Hermeticum", "Work", []), "w:asc": ("Asclepius", "Work", []),
             "c:mind": ("Mind", "Concept", []), "c:god": ("God", "Concept", []), "c:soul": ("Soul", "Concept", []),
             "c:body": ("Body", "Concept", []), "s:lead": ("Lead", "Substance", []), "s:silver": ("Silver", "Substance", []),
             "s:gold": ("Gold", "Substance", [])}
    nodes = [Node(id=k, labels=[lab], canonical_name=n, aliases=al) for k, (n, lab, al) in names.items()]
    triples = [("p:hermes", "AUTHORED", "w:ch"), ("p:hermes", "AUTHORED", "w:asc"), ("w:ch", "AFFIRMS", "c:mind"),
               ("w:ch", "AFFIRMS", "c:soul"), ("w:asc", "AFFIRMS", "c:god"), ("w:asc", "DENIES", "c:body"),
               ("w:ch", "DENIES", "c:soul"), ("p:tat", "AFFIRMS", "c:body"), ("s:lead", "TRANSFORMS_INTO", "s:silver"),
               ("s:silver", "TRANSFORMS_INTO", "s:gold"), ("c:mind", "IDENTIFIED_WITH", "c:god")]
    edges = [Edge(id=f"e{i}", source_id=s, target_id=t, type=p, confidence=0.5 + i / 40, evidence=[ev(i, "doc-a" if i % 2 else "doc-b")])
             for i, (s, p, t) in enumerate(triples)]
    return Graph(nodes=nodes, edges=edges)


def toy_kb(tmp_path) -> KBIndex:
    ont = Ontology(entity_classes=[EntityClass(name=c) for c in ("Person", "Work", "Concept", "Substance")],
                   relations=[RelationRule(source_class="Person", predicate="AUTHORED", target_class="Work")])
    return KBIndex(Workspace(tmp_path / "none"), graph=toy_graph(), ontology=ont)


def names(res: dict) -> list[list]:
    return sorted([c["name"] if isinstance(c, dict) and "name" in c else c for c in row] for row in res["rows"])


# ------------------------------------------------------------------------------------------------- query engine
def test_query_joins_constants_and_aliases(tmp_path):
    kb = toy_kb(tmp_path)
    r = run_query(kb, "?- Person(X), AUTHORED(X, W).")
    assert r["columns"] == ["X", "W"] and names(r) == [["Hermes Trismegistus", "Asclepius"], ["Hermes Trismegistus", "Corpus Hermeticum"]]
    by_alias = run_query(kb, 'AUTHORED("thrice-great hermes", W), AFFIRMS(W, C)')
    assert names(by_alias) == [["Asclepius", "God"], ["Corpus Hermeticum", "Mind"], ["Corpus Hermeticum", "Soul"]]
    assert run_query(kb, 'AUTHORED("Nobody", W)')["warnings"] == ["no entity named 'Nobody'"]
    # case-insensitive goal names, comparisons and built-ins
    r = run_query(kb, 'edge(E, X, P, Y), confidence(E, C), C >= 0.7, contains(Y, "o")')
    assert all(row[3]["name"].lower().count("o") for row in r["rows"]) and r["count"] >= 1
    assert names(run_query(kb, "Work(W), affirms(W, C), C != \"Mind\"")) == [["Asclepius", "God"], ["Corpus Hermeticum", "Soul"]]


def test_query_negation_closure_and_recursive_rules(tmp_path):
    kb = toy_kb(tmp_path)
    # stance is kept: Soul is both affirmed and denied by the Corpus, so it is not an undisputed teaching
    r = run_query(kb, 'teaches(X, C) :- AFFIRMS(X, C).\nteaches(X, C) :- AUTHORED(X, W), AFFIRMS(W, C).\n'
                      '?- teaches("Hermes Trismegistus", C), not DENIES(_, C).')
    assert names(r) == [["God"], ["Mind"]] and r["derived"] == {"teaches/2": 7}
    assert names(run_query(kb, 'TRANSFORMS_INTO+("Lead", Y)')) == [["Gold"], ["Silver"]]
    assert names(run_query(kb, 'TRANSFORMS_INTO+(X, "Gold")')) == [["Lead"], ["Silver"]]
    rec = run_query(kb, "becomes(X, Y) :- TRANSFORMS_INTO(X, Y).\nbecomes(X, Z) :- becomes(X, Y), TRANSFORMS_INTO(Y, Z).")
    assert rec["columns"] == ["A1", "A2"] and len(rec["rows"]) == 3
    assert run_query(kb, 'DENIES("Asclepius", "Body")')["boolean"] and run_query(kb, 'DENIES("Asclepius", "Body")')["count"] == 1
    assert run_query(kb, 'DENIES("Asclepius", "Mind")')["count"] == 0


@pytest.mark.parametrize("text, msg", [
    ("Foo(X)", "unknown goal"),
    ("not AFFIRMS(X, Y), X != Y", "never bound"),
    ("p(X) :- AFFIRMS(X, Y), not p(Y).\n?- p(X).", "not stratified"),
    ("p(X, Z) :- Person(X).", "head variables"),
    ("edge(X, P, Y) :- AUTHORED(X, Y), P = \"x\".", "built-in"),
    ("Person(X", "expected"),
])
def test_query_errors_are_explained(tmp_path, text, msg):
    with pytest.raises(QueryError, match=msg):
        run_query(toy_kb(tmp_path), text)


def test_parser_handles_comments_strings_and_numbers():
    prog = parse('% a comment\nr(X) :- Person(X), name(X, "a \\"quoted\\" name"), degree(X, D), D > 2.5.\n?- r(X).')
    assert len(prog.rules) == 1 and prog.rules[0].body[1].atom.args[1].value == 'a "quoted" name'
    assert prog.rules[0].body[3].right.value == 2.5


# ------------------------------------------------------------------------------------------------- tables
def test_table_filters_sort_and_paging(tmp_path):
    kb = toy_kb(tmp_path)
    rel = kb.table("relations", "pred:AFFIRMS,DENIES src:corpus -tgt:soul")
    assert rel["total"] == 1 and rel["rows"][0]["target_name"] == "Mind"
    assert kb.table("relations", "conf>=0.7 class:Substance")["total"] == 2 and kb.table("relations", "conf>0.7 class:Substance")["total"] == 1
    ent = kb.table("entities", "class:Concept", sort="name", desc=False, limit=2)
    assert ent["total"] == 4 and [r["name"] for r in ent["rows"]] == ["Body", "God"] and ent["facets"] == [("Concept", 4)]
    assert kb.table("entities", "class:Concept", sort="name", offset=2, limit=2)["rows"][0]["name"] == "Mind"
    assert kb.table("entities", "hermes")["total"] == 1 and kb.table("entities", "alias:thrice")["total"] == 1
    assert kb.table("predicates", "")["rows"][0]["type"] == "AFFIRMS"
    with pytest.raises(ValueError):
        parse_filter("bogus:1", "entities")
    with pytest.raises(ValueError):
        kb.table("entities", "degree>many")


# ------------------------------------------------------------------------------------------------- clustered views
def big_graph(n_comm: int = 8, size: int = 50, seed: int = 7) -> Graph:
    rnd = random.Random(seed)
    nodes, edges = [], []
    for c in range(n_comm):
        for i in range(size):
            nodes.append(Node(id=f"n{c}_{i}", labels=["Concept" if i % 3 else "Person"], canonical_name=f"Node {c}-{i}"))
        for i in range(size * 3):
            a, b = rnd.sample(range(size), 2)
            edges.append(Edge(id=f"e{c}_{i}", source_id=f"n{c}_{a}", target_id=f"n{c}_{b}", type="RELATES", evidence=[ev(i)]))
    for i in range(n_comm * 4):
        a, b = rnd.sample(range(n_comm), 2)
        edges.append(Edge(id=f"x{i}", source_id=f"n{a}_0", target_id=f"n{b}_1", type="BRIDGES", evidence=[ev(i)]))
    nodes += [Node(id=f"iso{i}", labels=["Work"], canonical_name=f"Lonely {i}") for i in range(70)]
    return Graph(nodes=nodes, edges=edges)


def test_view_folds_to_budget_and_accounts_for_every_entity(tmp_path):
    kb = KBIndex(Workspace(tmp_path / "none"), graph=big_graph(), ontology=Ontology())
    flat = kb.view({}, budget=1000)
    assert flat["mode"] == "flat" and len(flat["items"]) == 470 and not flat["links"]
    v = kb.view({}, budget=60)
    assert v["mode"] == "clustered" and len(v["items"]) <= 60
    covered = sum(i["size"] if i["kind"] == "cluster" else 1 for i in v["items"])
    assert covered == 470
    tree = kb._tree(kb._entry(__import__("core.kbindex", fromlist=["normalize_filters"]).normalize_filters({})))
    assert all(len(m) <= LEAF_MAX for m in tree.members.values())
    # every relation is either drawn, folded inside one item, or counted in an aggregated link
    visible = {i["id"] for i in v["items"]}
    assert all(e["source"] in visible and e["target"] in visible for e in v["edges"] + v["links"])
    owner = {}
    for i in v["items"]:
        for m in (tree.all_members(i["id"]) if i["kind"] == "cluster" else [i["id"]]):
            owner[m] = i["id"]
    inside = sum(1 for e in kb.edges if owner[e.source_id] == owner[e.target_id])
    assert len(v["edges"]) + sum(lk["count"] for lk in v["links"]) + inside == len(kb.edges)
    # unconnected entities are grouped by class instead of scattered
    assert any(i["kind"] == "cluster" and i["name"].startswith("Unconnected") for i in v["items"]) or \
        any(i["kind"] == "cluster" and "Small groups" in i["name"] for i in v["items"]) or \
        sum(1 for i in v["items"] if i["id"].startswith("iso")) == 70


def test_view_expand_collapse_reveal_and_filters(tmp_path):
    kb = KBIndex(Workspace(tmp_path / "none"), graph=big_graph(), ontology=Ontology())
    v = kb.view({}, budget=30)
    cl = next(i for i in v["items"] if i["kind"] == "cluster" and i["size"] > 10)
    opened = kb.view({}, expanded=[cl["id"]], budget=30)
    assert cl["id"] not in {i["id"] for i in opened["items"]} and any(cl["id"] in i["path"] for i in opened["items"])
    folded = kb.view({}, collapsed=[cl["id"]], budget=400)
    assert cl["id"] in {i["id"] for i in folded["items"]}
    shown = kb.view({}, reveal=["n3_7"], budget=30)
    assert "n3_7" in {i["id"] for i in shown["items"]}
    detail = kb.cluster({}, cl["id"])
    assert detail["size"] == cl["size"] and len(detail["members"]) == min(200, cl["size"])
    other = next(i for i in v["items"] if i["id"] != cl["id"])
    assert kb.link({}, cl["id"], other["id"])["total"] >= 0
    # a narrowing filter opens everything once it fits the budget
    narrow = kb.view({"q": "node 3-1"}, budget=30)
    assert narrow["mode"] == "flat" and {i["id"] for i in narrow["items"]} == {f"n3_{i}" for i in (1, *range(10, 20))}
    nb = kb.view({"q": "node 3-1", "nbrs": "1"}, budget=1000)
    assert nb["counts"]["nodes"] > narrow["counts"]["nodes"]
    assert kb.view({"preds": "BRIDGES"}, budget=1000)["counts"]["edges"] == 32
    assert kb.view({"hide_classes": "Work,Person"}, budget=1000)["counts"]["by_label"] == {"Concept": 264}
    assert kb.view({"hide_isolated": "1"}, budget=1000)["counts"]["nodes"] == 400
    assert kb.view({"isolated": "hide"}, budget=1000)["counts"]["nodes"] == 400
    only = kb.view({"isolated": "only"}, budget=1000)["counts"]
    assert only["nodes"] == kb.view({}, budget=2000)["counts"]["nodes"] - 400 > 0 and only["edges"] == 0
    # edges of an ignored predicate do not count as a connection (page mentions, say)
    some = kb.view({"isolated": "only", "isolated_ignore": "BRIDGES"}, budget=1000)["counts"]["nodes"]
    assert some >= only["nodes"]
    every = ",".join(p for p, _ in kb.view({}, budget=2000)["predicates"])
    assert kb.view({"isolated": "only", "isolated_ignore": every}, budget=2000)["counts"]["nodes"] ==         kb.view({}, budget=2000)["counts"]["nodes"]
    assert kb.view({"isolated": "hide", "isolated_ignore": every}, budget=1000)["counts"]["nodes"] == 0


def test_source_stats_link_bibliography(tmp_path, synthetic_ws):
    ws = synthetic_ws
    src = ws.load_manifest().sources[0]
    g = toy_graph()
    g.nodes.append(Node(id="ed:1", labels=["Work"], canonical_name="Corpus (1471)", properties={"source_file": src.name}))
    from core.ir import TableEvidence
    cell = TableEvidence(doc_id="tbl", sheet_or_table="editions", row_index=0, column_name="translation_of", cell_value="x")
    g.edges.append(Edge(id="b1", source_id="ed:1", target_id="w:ch", type="TRANSLATION_OF", evidence=[cell]))
    g.edges.append(Edge(id="b2", source_id="p:tat", target_id="ed:1", type="TRANSLATED", evidence=[cell]))
    g.edges.append(Edge(id="t1", source_id="p:tat", target_id="c:god", type="AFFIRMS", evidence=[ev(1, src.doc_id), ev(2, src.doc_id)]))
    kb = KBIndex(ws, graph=g, ontology=Ontology())
    row = next(s for s in kb.source_stats() if s["doc_id"] == src.doc_id)
    assert row["relations"] == 1 and row["references"] == 2 and row["entities"] == 2 and row["size_bytes"] == src.size_bytes
    bib = row["bibliography"]
    assert [n["id"] for n in bib["nodes"]] == ["ed:1"]
    got = {(t["source"]["name"], t["type"], t["target"]["name"]) for t in bib["triples"]}
    assert ("Corpus (1471)", "TRANSLATION_OF", "Corpus Hermeticum") in got and ("Tat", "TRANSLATED", "Corpus (1471)") in got
    assert row["top_entities"]["Person"][0]["name"] == "Tat"


# ------------------------------------------------------------------------------------------------- HTTP
@pytest.fixture()
def committed_server(synthetic_ws):
    wp.extract_heuristic(synthetic_ws)
    verifier.verify(synthetic_ws)
    patcher.auto_decide(synthetic_ws, buckets=("auto", "review"))
    patcher.commit(synthetic_ws)
    srv = StudioServer(synthetic_ws, port=0).start()
    yield srv
    srv.stop()


def test_scale_endpoints(committed_server):
    srv = committed_server
    with httpx.Client(base_url=srv.url, timeout=20) as c:
        page = c.get("/analyzer")
        assert page.status_code == 200 and "analyzer.js" in page.text and 'data-page="analyzer"' in page.text
        for p in ("/explorer", "/gate1", "/gate2"):
            assert 'href="/analyzer"' in c.get(p).text
        v = c.get("/api/view", params={"budget": 50}).json()
        assert v["ok"] and v["counts"]["visible"] <= max(50, v["counts"]["nodes"]) and v["items"]
        node = next(i for i in v["items"] if i["kind"] == "node")
        assert c.get("/api/view", params={"q": node["name"], "budget": 50}).json()["counts"]["nodes"] >= 1
        t = c.get("/api/table", params={"kind": "relations", "limit": 5}).json()
        assert t["ok"] and len(t["rows"]) <= 5 and t["total"] >= len(t["rows"])
        assert c.get("/api/table", params={"kind": "entities", "filter": "bogus:x"}).status_code == 400
        q = c.post("/api/query", json={"text": "?- edge(X, P, Y).", "limit": 3}, headers={"Origin": srv.url}).json()
        assert q["ok"] and q["columns"] == ["X", "P", "Y"] and q["count"] <= 3
        bad = c.post("/api/query", json={"text": "Nope(X)"}, headers={"Origin": srv.url})
        assert bad.status_code == 400 and "unknown goal" in bad.json()["error"]
        s = c.get("/api/sources").json()
        assert s["ok"] and s["graph"] and all({"size_bytes", "entities", "relations", "references", "bibliography"} <= set(r) for r in s["sources"])
        d = c.get(f"/api/evidence/{node['id']}").json()
        assert "incident" in d and d["incident"]["total"] >= 0
        # the read model is cached per graph version
        st = srv.state
        assert st.kb() is st.kb()


# ------------------------------------------------------------------------------------------------- paths
def test_suggest_ranks_exact_alias_prefix_substring(tmp_path):
    kb = toy_kb(tmp_path)
    assert [x["name"] for x in kb.suggest("gold")] == ["Gold"]
    top = kb.suggest("thrice-great hermes")[0]
    assert top["name"] == "Hermes Trismegistus" and top["alias"] == "Thrice-Great Hermes"
    assert [x["name"] for x in kb.suggest("so")][:1] == ["Soul"]
    assert kb.suggest("p:tat")[0]["name"] == "Tat" and kb.suggest("") == []


def test_paths_shortest_alternatives_direction_and_reachability(tmp_path):
    kb = toy_kb(tmp_path)
    r = kb.paths({}, "p:hermes", "c:god", k=5)
    assert r["shortest"] == 2
    first = r["paths"][0]
    assert [n["name"] for n in first["nodes"]] == ["Hermes Trismegistus", "Asclepius", "God"]
    assert [h["type"] for h in first["hops"]] == ["AUTHORED", "AFFIRMS"] and all(h["forward"] for h in first["hops"])
    assert first["hops"][0]["quote"].startswith("quote") and "doc-" in first["hops"][0]["citation"]
    alt = [[n["name"] for n in p["nodes"]] for p in r["paths"][1:]]
    assert ["Hermes Trismegistus", "Corpus Hermeticum", "Mind", "God"] in alt
    # walking against an edge is reported as a reversed hop; directed search refuses it
    back = kb.paths({}, "c:god", "p:hermes", k=1)
    assert [h["forward"] for h in back["paths"][0]["hops"]] == [False, False]
    assert kb.paths({}, "c:god", "p:hermes", directed=True)["reason"] == "disconnected"
    assert kb.paths({}, "s:lead", "s:gold", directed=True)["shortest"] == 2
    assert kb.paths({}, "s:lead", "p:hermes")["reason"] == "disconnected"
    assert kb.paths({}, "p:hermes", "c:god", max_hops=1)["reason"] == "too_far"
    assert kb.paths({"hide_preds": "AUTHORED"}, "p:hermes", "c:god")["reason"] == "disconnected"
    assert kb.paths({"hide_classes": "Work"}, "p:hermes", "w:ch")["reason"] == "filtered"
    with pytest.raises(KeyError):
        kb.paths({}, "nope", "c:god")


def test_paths_skip_catalogue_nodes_by_default(tmp_path):
    from core.ir import TableEvidence
    g = toy_graph()
    cell = TableEvidence(doc_id="pages", sheet_or_table="pages", row_index=0, column_name="name", cell_value="p. 1")
    g.nodes.append(Node(id="page:1", labels=["Page"], canonical_name="Book, p. 1", evidence=[cell]))
    g.edges += [Edge(id="m1", source_id="page:1", target_id="p:tat", type="MENTIONS", evidence=[ev(50)]),
                Edge(id="m2", source_id="page:1", target_id="s:gold", type="MENTIONS", evidence=[ev(51)])]
    kb = KBIndex(Workspace(tmp_path / "none"), graph=g, ontology=Ontology())
    assert kb.paths({}, "p:tat", "s:gold")["reason"] == "disconnected"
    via = kb.paths({}, "p:tat", "s:gold", skip_catalogue=False)
    assert [n["id"] for n in via["paths"][0]["nodes"]] == ["p:tat", "page:1", "s:gold"]
    # a catalogue node may still be an endpoint
    assert kb.paths({}, "page:1", "p:tat")["shortest"] == 1


def test_paths_endpoints(committed_server):
    srv = committed_server
    with httpx.Client(base_url=srv.url, timeout=20) as c:
        page = c.get("/paths")
        assert page.status_code == 200 and "paths.js" in page.text
        for p in ("/explorer", "/analyzer", "/gate1", "/gate2"):
            assert 'href="/paths"' in c.get(p).text
        v = c.get("/api/view", params={"budget": 500}).json()
        connected = [e for e in v["edges"]]
        assert connected
        a, b = connected[0]["source"], connected[0]["target"]
        name = next(i["name"] for i in v["items"] if i["id"] == a)
        sug = c.get("/api/suggest", params={"q": name}).json()
        assert sug["ok"] and sug["items"][0]["id"] == a
        r = c.get("/api/paths", params={"from": a, "to": b, "catalogue": "1"}).json()
        assert r["ok"] and r["shortest"] == 1 and r["paths"][0]["hops"][0]["id"]
        assert c.get("/api/paths", params={"from": a, "to": "missing"}).status_code == 400


def test_theme_folder_is_linked_and_served_safely(tmp_path, synthetic_ws):
    theme = tmp_path / "theme"
    (theme / "fonts").mkdir(parents=True)
    (theme / "theme.css").write_text(":root { --class-palette: #111, #222, #333, #444; }", encoding="utf-8")
    (theme / "fonts" / "a.woff2").write_bytes(b"wOF2")
    (theme / "secret.py").write_text("x = 1", encoding="utf-8")
    (tmp_path / "outside.css").write_text("body{}", encoding="utf-8")
    srv = StudioServer(synthetic_ws, port=0, watch=False, theme=theme).start()
    try:
        page = httpx.get(srv.url + "/explorer")
        assert page.status_code == 200 and '<link rel="stylesheet" href="/theme/theme.css">' in page.text
        css = httpx.get(srv.url + "/theme/theme.css")
        assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
        font = httpx.get(srv.url + "/theme/fonts/a.woff2")
        assert font.status_code == 200 and font.headers["content-type"] == "font/woff2"
        assert httpx.get(srv.url + "/theme/secret.py").status_code == 404
        assert httpx.get(srv.url + "/theme/%2e%2e/outside.css").status_code == 404
    finally:
        srv.stop()
    plain = StudioServer(synthetic_ws, port=0, watch=False).start()
    try:
        assert "/theme/theme.css" not in httpx.get(plain.url + "/explorer").text
        assert httpx.get(plain.url + "/theme/theme.css").status_code == 404
    finally:
        plain.stop()
