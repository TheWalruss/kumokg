"""Inline notes, check-answers and the graph diff."""
from __future__ import annotations

import json
import shutil

from core.answers import check_answers
from core.graphdiff import diff_workspaces
from core.inline_notes import InlineNotes
from core.ir import Chunk, Edge, Graph, Node, TextEvidence, Workspace, write_json, write_jsonl
from core.linker import link_candidates
from core.verifier import VerifyContext, verify_evidence
from core.worker_pool import SourceIndex, find_span, make_text_evidence

NOTE = "|In alchemy, this refers to the birth of new substances."
TEXT = ("Nature uses a twofold fire in the work of generation generation" + NOTE
        + ": internal and external. The internal Fire is a kind of Fire.")


def _setup(ws):
    write_jsonl(ws.chunks_path, [Chunk(chunk_id="k::c0001", doc_id="k", modality="text", page_or_span="1",
                                       char_start=0, char_end=len(TEXT), text=TEXT, sha256="sha1").model_dump(mode="json")])
    write_json(ws.p("inline-notes.json"), {"notes": [NOTE.replace(" new ", "  new\n")]})  # whitespace may differ
    ev = [TextEvidence(doc_id="k", chunk_id="k::c0001", verbatim_quote="The internal Fire is a kind of Fire.")]
    nodes = [Node(id="c:fire", labels=["Concept"], canonical_name="Fire"),
             Node(id="c:ifire", labels=["Concept"], canonical_name="Internal Fire"),
             Node(id="s:fire", labels=["Substance"], canonical_name="Fire", aliases=[]),
             Node(id="c:nature", labels=["Concept"], canonical_name="Nature")]
    edges = [Edge(id="e1", source_id="c:nature", target_id="c:fire", type="PRODUCES", evidence=ev),
             Edge(id="e2", source_id="s:fire", target_id="c:nature", type="ORIGINATES_FROM", evidence=ev)]
    ws.save_graph(Graph(nodes=nodes, edges=edges))


def test_inline_notes_strip_and_map():
    notes = InlineNotes([NOTE])
    clean, _ = notes.strip_map(TEXT)
    assert "In alchemy" not in clean and "generation generation: internal" in clean
    quote = "the work of generation generation: internal and external"
    s, e = notes.find_span(TEXT, quote, find_span)
    assert TEXT[s:e].startswith("the work") and NOTE in TEXT[s:e] and notes.strip_range(TEXT, s, e) == quote
    assert not InlineNotes([]) and InlineNotes([]).strip(TEXT) == TEXT


def test_quotes_skipping_a_note_verify_and_quoting_one_is_rejected(synthetic_ws):
    ws = synthetic_ws
    _setup(ws)
    idx, ctx = SourceIndex(ws), VerifyContext(ws)
    ch = idx.chunks["k::c0001"]
    ok = make_text_evidence(idx, ch, "Nature uses a twofold fire in the work of generation generation: internal")
    assert ok.char_start is not None and "In alchemy" not in ok.verbatim_quote
    assert verify_evidence(ok, ctx)["status"] == "verified"
    bad = make_text_evidence(idx, ch, "generation|In alchemy, this refers to the birth of new substances.")
    res = verify_evidence(bad, ctx)
    assert res["status"] == "rejected" and "inline note" in res["detail"]


def test_check_answers_and_clean_link_passages(synthetic_ws):
    ws = synthetic_ws
    _setup(ws)
    link_candidates(ws)
    task = json.loads((ws.p("links") / "link-0001.json").read_text(encoding="utf-8"))
    assert "check-answers" in task["check_command"]
    assert all("In alchemy" not in p["text"] for it in task["items"] for p in it["passages"])
    it = next(i for i in task["items"] if {i["a"]["name"], i["b"]["name"]} == {"Fire", "Internal Fire"})
    a, b = it["a"], it["b"]
    out = ws.p("links") / "link-0001.out.jsonl"

    def claim(quote, subj=b, obj=a, chunk="k::c0001"):
        return json.dumps({"chunk_id": chunk, "kind": "edge", "subject": {"name": subj["name"], "label": subj["label"]},
                           "predicate": "KIND_OF", "object": {"name": obj["name"], "label": obj["label"]},
                           "quote": quote, "confidence": 0.5})

    out.write_text("\n".join([
        claim("The internal Fire is a kind of Fire."),                       # fine (grammar warning only)
        claim("twofold fire in the work of generation generation: internal"),  # skips the note: fine
        claim("generation|In alchemy, this refers to the birth"),            # quotes the note
        claim("The internal Fire is a sort of Fire."),                       # not verbatim
        claim("The internal Fire is a kind of Fire.", subj={"name": "Fire", "label": "Substance"}),  # not the pair
        "{not json",
    ]), encoding="utf-8")
    res = check_answers(ws, [out])
    f = res["files"][0]
    by_line = {}
    for e in f["errors"]:
        by_line.setdefault(e["line"], []).append(e["error"])
    assert set(by_line) == {3, 4, 5, 6}
    assert "inline note" in by_line[3][0] and "quote" in by_line[4][0] and "pairs" in by_line[5][0]
    assert not res["ok"] and f["below_auto_approve"] == 5
    line1 = [w["warning"] for w in f["warnings"] if w["line"] == 1]
    assert len(line1) == 1 and "not in the ontology" in line1[0]  # the synthetic ontology has no Concept class


def test_diff_reports_merges_moves_and_review(synthetic_ws, tmp_path):
    ws = synthetic_ws
    _setup(ws)
    old = Workspace(tmp_path / "old")
    shutil.copytree(ws.root, old.root)
    write_json(old.verify_path, {"proposals": []})
    g = ws.load_graph()
    # merge Substance "Fire" into Concept "Fire": its edge moves; one edge is lost, one added
    g.nodes = [n for n in g.nodes if n.id != "s:fire"]
    ev = g.edges[0].evidence
    g.edges = [Edge(id="e2", source_id="c:fire", target_id="c:nature", type="ORIGINATES_FROM", evidence=ev),
               Edge(id="e3", source_id="c:ifire", target_id="c:fire", type="KIND_OF", evidence=ev)]
    ws.save_graph(g)
    write_json(ws.verify_path, {"proposals": [
        {"kind": "edge", "bucket": "review", "predicate": "PRODUCES", "reasons": ["confidence 0.50 < 0.60"],
         "source": {"label": "Concept", "name": "Nature"}, "target": {"label": "Concept", "name": "Fire"}}]})
    d = diff_workspaces(ws, old)
    assert d["nodes"]["merged"] == 1 and d["nodes"]["merged_examples"] == ["Substance: Fire -> Concept: Fire"]
    assert d["edges"]["moved_by_merge"] == 1 and d["edges"]["added_by_predicate"] == {"KIND_OF": 1}
    assert d["edges"]["removed_by_predicate"] == {"PRODUCES": 1}
    assert d["review"]["entered_from_graph"] == 1 and "confidence" in d["review"]["entered_from_graph_examples"][0]
