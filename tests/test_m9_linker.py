"""Linking pass: entities whose names overlap but which the graph does not relate become harness task files."""
from __future__ import annotations

import csv
import json

from core.ir import Chunk, Edge, Graph, Node, TextEvidence, write_jsonl
from core.linker import _inflected, _same_name, link_candidates

TEXTS = {
    "k::c0001": "The Principle of Gender. Gender is in everything; everything has its Masculine and Feminine Principles.",
    "k::c0002": "The Principle of Vibration. Nothing rests; everything moves; everything vibrates.",
    "k::c0003": "The Shadows of the cave. A shadow is cast by the fire.",
}


def _setup(ws):
    write_jsonl(ws.chunks_path, [Chunk(chunk_id=cid, doc_id="k", modality="text", page_or_span="1", char_start=0,
                                       char_end=len(t), text=t, sha256=f"sha{i}").model_dump(mode="json")
                                 for i, (cid, t) in enumerate(TEXTS.items())])
    names = {"c:gender": "Gender", "c:pog": "Principle of Gender", "c:vib": "Vibration", "c:pov": "Principle of Vibration",
             "c:all": "All", "c:shadow": "Shadow", "c:shadows": "Shadows", "c:spirit": "Spirit",
             "c:spirituality": "Spirituality", "c:fire": "Fire"}
    nodes = [Node(id=k, labels=["Concept"], canonical_name=v) for k, v in names.items()]

    def ev(cid):
        return [TextEvidence(doc_id="k", chunk_id=cid, verbatim_quote=TEXTS[cid][:20])]

    edges = [Edge(id="e1", source_id="c:pog", target_id="c:all", type="LEADS_TO", evidence=ev("k::c0001")),
             Edge(id="e2", source_id="c:all", target_id="c:gender", type="LACKS_ATTRIBUTE", evidence=ev("k::c0001")),
             Edge(id="e3", source_id="c:pov", target_id="c:vib", type="PART_OF", evidence=ev("k::c0002")),
             Edge(id="e4", source_id="c:shadow", target_id="c:fire", type="ORIGINATES_FROM", evidence=ev("k::c0003")),
             Edge(id="e5", source_id="c:shadows", target_id="c:fire", type="ORIGINATES_FROM", evidence=ev("k::c0003")),
             Edge(id="e6", source_id="c:spirit", target_id="c:spirituality", type="OPPOSES", evidence=ev("k::c0002"))]
    ws.save_graph(Graph(nodes=nodes, edges=edges))


def test_matching_is_inflection_not_stem():
    assert _inflected("shadow", "shadows") and _inflected("soul", "soule") and _inflected("sin", "sinne")
    assert not _inflected("spirit", "spirituality") and not _inflected("divine", "divination")
    assert _same_name("Communion of Gods and Men", "Communion of Men and Gods")
    assert not _same_name("All Things from God", "All Things in God")
    assert _same_name("Incense Offering", "Offering of Incense") and _same_name("Eye of Mind", "Eyes of the Mind")
    assert _same_name("Bird of Hermes", "Hermes' Bird") and not _same_name("Power of God", "Power in God")
    assert not _same_name("Mercury (planet)", "Mercury") and _same_name("Mercury (planet)", "Mercury (Planet)")


def test_link_candidates_pairs_passages_and_resume(synthetic_ws, tmp_path):
    ws = synthetic_ws
    _setup(ws)
    brief = tmp_path / "brief.md"
    brief.write_text("Use CONCERNS for a principle about a concept.", encoding="utf-8")
    res = link_candidates(ws, brief=brief)
    rows = list(csv.DictReader((ws.p("links") / "pairs.tsv").open(encoding="utf-8"), delimiter="\t"))
    by = {(r["a"], r["b"]): r for r in rows}
    # related by name, unrelated in the graph, named together in a passage: queued, with the detour as context
    assert by[("Gender", "Principle of Gender")]["status"] == "queued"
    assert by[("Gender", "Principle of Gender")]["hops_now"] == "2"
    # already related directly: not a candidate
    assert ("Vibration", "Principle of Vibration") not in by
    # one entity under two forms: a merge for a human, not a relation
    assert by[("Shadow", "Shadows")]["status"] == "same name: merge?"
    # a shared stem is not a shared word
    assert ("Spirit", "Spirituality") not in by
    assert res["queued_pairs"] == 1 and res["batches"] == 1 and res["same_name"] == 1
    task = json.loads((ws.p("links") / "link-0001.json").read_text(encoding="utf-8"))
    item = task["items"][0]
    assert item["a"]["name"] == "Gender" and item["passages"][0]["chunk_id"] == "k::c0001"
    assert item["path_a_to_b"] is None and item["path_b_to_a"] == ["Principle of Gender", "LEADS_TO", "All",
                                                                    "LACKS_ATTRIBUTE", "Gender"]
    assert task["project_brief"].startswith("Use CONCERNS") and "Name overlap is not evidence" in task["instructions"]
    # an answered batch is not asked again; an unanswered one is rewritten
    assert link_candidates(ws)["queued_pairs"] == 1
    (ws.p("links") / "link-0001.out.jsonl").write_text("", encoding="utf-8")
    again = link_candidates(ws)
    assert again["queued_pairs"] == 0 and again["already_asked"] == 1
