"""Entity names must come from the sources: the attestation matcher, the verifier check and editorial names."""
from __future__ import annotations

import json

from core import patcher, verifier, worker_pool as wp
from core.attest import attested, fold
from core.ir import AliasRule, write_json
from core.kbindex import KBIndex

RHUMEL = ("whatever plant, beast, or mineral of the macrocosm has a signature of the parts of the microcosm, that is "
          "beneficial to those parts. So if it has the form or ſignature of the heart, then it hastens to the heart. "
          "The doctrine of the philosophers is otherwise silent here.")


def test_matcher_folds_spelling_but_not_vocabulary():
    assert fold("Æther ſulphur Mercurius") == "aether sulfur mercurius"
    assert attested(["Signatures"], [RHUMEL]) == "Signatures"
    assert attested(["Signature of the Heart"], [RHUMEL])
    # every word must be there, close together: "doctrine" occurs, but far from "signature"
    assert attested(["Doctrine of Signatures"], [RHUMEL]) is None
    assert attested(["Botanic Physiognomy"], [RHUMEL]) is None
    assert attested(["Sulfur"], ["the incombustible Sulphur"])
    assert attested(["Mercury (planet)"], ["Mercurius rules the sixth day"])
    assert attested(["Transmutation"], ["he would trans-\nmute the base metals"])
    assert attested(["Universal Spirit"], ["the Spirit which is universal"])
    assert attested(["Soul"], ["the Souls of men"]) and attested(["Soul"], ["the soulless body"]) is None
    assert attested(["Nous", "Mind"], ["the Mind of the Father"]) == "Mind"
    assert attested(["Eye of the Mind"], ["the eye of the Minde"]) and attested(["Fulness of Evil"], ["the fulnesse of evill"])
    assert attested(["Sin"], ["the sinne of Adam"]) and attested(["Son"], ["the Sonne"]) and attested(["Sun"], ["sunne"])


def _claims(ws, lines):
    out = ws.p("claims.jsonl")
    out.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    wp.import_candidates(ws, [out])


def test_unattested_new_names_go_to_review_and_editorial_names_resolve(synthetic_ws):
    ws = synthetic_ws
    ont = ws.require_ontology()
    ont.get_class("Project").attested_names = True
    write_json(ws.ontology_approved_path, ont.model_dump(mode="json"))
    ch = next(c for c in ws.load_chunks().values() if "Elena Voss leads Project Atlas" in " ".join(c.text.split()))
    quote = "Elena Voss leads Project Atlas, the flagship autonomy program"
    _claims(ws, [
        {"chunk_id": ch.chunk_id, "kind": "edge", "subject": {"name": "Elena Voss", "label": "Person"}, "predicate": "LEADS",
         "object": {"name": "Autonomy Initiative", "label": "Project"}, "quote": quote, "confidence": 0.95},
        {"chunk_id": ch.chunk_id, "kind": "edge", "subject": {"name": "Elena Voss", "label": "Person"}, "predicate": "LEADS",
         "object": {"name": "Flagship Autonomy Program", "label": "Project"}, "quote": quote, "confidence": 0.95},
    ])
    rep = verifier.verify(ws)
    by_target = {p["target"]["name"]: p for p in rep["proposals"] if p["predicate"] == "LEADS"}
    invented = by_target["Autonomy Initiative"]
    assert invented["bucket"] == "review"
    assert "name not found in the source text: Autonomy Initiative" in invented["reasons"]
    assert not any("name not found" in r for r in by_target["Flagship Autonomy Program"]["reasons"])
    assert rep["summary"]["unattested_names"] == 1
    assert rep["unattested_names"] == [{"id": "project:autonomy-initiative", "name": "Autonomy Initiative"}]

    # curate the name: the modern label becomes an editorial name of the text's own term
    ont.alias_rules.append(AliasRule(canonical="Flagship Autonomy Program", entity_class="Project",
                                     editorial=["Autonomy Initiative"]))
    write_json(ws.ontology_approved_path, ont.model_dump(mode="json"))
    rep = verifier.verify(ws)
    leads = [p for p in rep["proposals"] if p["predicate"] == "LEADS" and p["source"]["name"] == "Elena Voss"]
    assert {p["target"]["name"] for p in leads} >= {"Flagship Autonomy Program"}
    assert "Autonomy Initiative" not in {p["target"]["name"] for p in leads}
    assert rep["summary"]["unattested_names"] == 0
    patcher.auto_decide(ws, buckets=("auto", "review"))
    patcher.commit(ws)
    g = ws.load_graph()
    node = g.node_map()["project:flagship-autonomy-program"]
    assert node.properties["editorial_names"] == ["Autonomy Initiative"]
    assert "Autonomy Initiative" not in node.aliases
    hit = KBIndex(ws, graph=g, ontology=ws.require_ontology()).suggest("Autonomy Initiative")[0]
    assert hit["id"] == "project:flagship-autonomy-program" and hit["alias"] == "Autonomy Initiative"


def test_check_is_off_unless_the_class_asks_for_it(synthetic_ws):
    ws = synthetic_ws
    ch = next(c for c in ws.load_chunks().values() if "Elena Voss leads Project Atlas" in " ".join(c.text.split()))
    _claims(ws, [{"chunk_id": ch.chunk_id, "kind": "edge", "subject": {"name": "Elena Voss", "label": "Person"},
                  "predicate": "LEADS", "object": {"name": "Autonomy Initiative", "label": "Project"},
                  "quote": "Elena Voss leads Project Atlas, the flagship autonomy program", "confidence": 0.95}])
    rep = verifier.verify(ws)
    p = next(p for p in rep["proposals"] if p["target"]["name"] == "Autonomy Initiative")
    assert not any("name not found" in r for r in p["reasons"]) and rep["summary"]["unattested_names"] == 0
