"""Check a harness agent's answer file before import: the errors an agent can still fix, said plainly.

`kumokg check-answers --workspace <ws> <out.jsonl>...` runs the checks `import-candidates` and `verify` would apply,
without changing the workspace, and every task file carries the command as `check_command`. Per claim:

Errors (the claim would be lost; fix it):
- the line is not JSON, or not a valid claim;
- `chunk_id` is unknown, or not one of the task's chunks (extraction batch) or of the pair's passages (link task);
- in a link task, `subject` / `object` are not one of the task's pairs, names and labels copied exactly;
- the quote is not in the chunk text, or quotes an inline note (core/inline_notes.py).

Warnings (the claim is kept but goes to Gate 2 review, or may):
- the quote matches only loosely (fuzzy), or is longer than 300 characters;
- the class is not in the ontology, or the edge is not in its grammar (schema review);
- a new entity's name is not found in its chunk, for a class with `attested_names`;
- the confidence is below the auto-approve threshold.

The task file is found next to the answer file: `link-0007.out.jsonl` -> `link-0007.json` (any suffix after the
first dot).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .attest import attested
from .ir import Workspace, normalize_name, read_json
from .verifier import VerifyContext, verify_evidence
from .worker_pool import Claim, SourceIndex, _iter_claim_lines, make_text_evidence

MAX_QUOTE = 300


def _task_for(path: Path) -> dict | None:
    task = path.with_name(path.name.split(".")[0] + ".json")
    return read_json(task, None) if task.exists() else None


def _label(ref: Any) -> str:
    return f"{ref.label}: {ref.name}" if ref and ref.label else (ref.name if ref else "")


def check_answers(ws: Workspace, files: list[str | Path]) -> dict[str, Any]:
    ws.require()
    ont = ws.require_ontology()
    threshold = float((ws.load_calibration().get("thresholds") or {}).get("auto_approve", 0.75))
    idx = SourceIndex(ws)
    ctx = VerifyContext(ws)
    known: set[tuple[str, str]] = set()
    if ws.graph_path.exists():
        for n in ws.load_graph().nodes:
            for name in [n.canonical_name, *n.aliases]:
                known.add((n.label, normalize_name(name)))
    for r in ont.alias_rules:
        for name in [r.canonical, *r.aliases, *r.editorial]:
            known.add((r.entity_class or "", normalize_name(name)))
    attested_classes = {c.name for c in ont.entity_classes if c.attested_names}
    classes = ont.class_names()
    out_files, total_err, total_warn = [], 0, 0
    for f in files:
        path = Path(f)
        if not path.exists():
            out_files.append({"file": str(path), "errors": [{"line": 0, "error": "file not found"}], "warnings": []})
            total_err += 1
            continue
        task = _task_for(path) or {}
        items = task.get("items") or []
        pairs: dict[frozenset, set[str]] = {}
        batch_chunks: set[str] | None = None
        if task.get("kind") == "link":
            for it in items:
                key = frozenset([(it["a"]["label"], it["a"]["name"]), (it["b"]["label"], it["b"]["name"])])
                pairs[key] = {p["chunk_id"] for p in it.get("passages", [])}
        elif items and "chunk_id" in items[0]:
            batch_chunks = {it["chunk_id"] for it in items}
        errors: list[dict] = []
        warnings: list[dict] = []
        claims = below = 0

        def err(ln: int, what: str, msg: str) -> None:
            errors.append({"line": ln, "claim": what, "error": msg})

        def warn(ln: int, what: str, msg: str) -> None:
            warnings.append({"line": ln, "claim": what, "warning": msg})

        for ln, obj in _iter_claim_lines(path):
            if isinstance(obj, Exception):
                err(ln, "", f"invalid JSON: {obj}")
                continue
            raws = obj["claims"] if isinstance(obj, dict) and isinstance(obj.get("claims"), list) else [obj]
            for raw in raws:
                claims += 1
                try:
                    c = Claim.model_validate(raw)
                except ValidationError as exc:
                    err(ln, "", f"invalid claim: {exc.errors()[0]['msg']}")
                    continue
                what = _label(c.subject) + (f" -[{c.predicate}]-> {_label(c.object)}" if c.kind == "edge" else
                                            f" .{c.predicate}" if c.kind == "attribute" else "")
                if c.image_item_id:
                    continue  # image claims are checked by verify (bounding boxes, hashes)
                ch = idx.chunks.get(c.chunk_id or "")
                if ch is None:
                    err(ln, what, f"unknown chunk_id {c.chunk_id!r}")
                    continue
                if batch_chunks is not None and c.chunk_id not in batch_chunks:
                    err(ln, what, "chunk_id is not one of this batch's chunks")
                if pairs and c.kind == "edge":
                    key = frozenset([(c.subject.label, c.subject.name), (c.object.label, c.object.name)])
                    if key not in pairs:
                        err(ln, what, "subject and object are not one of this task's pairs: copy each pair's names "
                                      "and labels exactly")
                    elif c.chunk_id not in pairs[key]:
                        err(ln, what, "chunk_id is not one of this pair's passages")
                ev = make_text_evidence(idx, ch, c.quote)
                res = verify_evidence(ev, ctx)
                if res["status"] == "rejected":
                    err(ln, what, f"quote: {res['detail']}")
                elif res["status"] != "verified":
                    warn(ln, what, f"quote matches only loosely ({res['detail']}): copy it character for character")
                if len(c.quote) > MAX_QUOTE:
                    warn(ln, what, f"quote is {len(c.quote)} characters (at most {MAX_QUOTE})")
                refs = [c.subject] + ([c.object] if c.kind == "edge" and c.object else [])
                for ref in refs:
                    if ref.label and ref.label not in classes:
                        if any(w["line"] == ln and repr(ref.label) in w["warning"] for w in warnings):
                            continue
                        warn(ln, what, f"class {ref.label!r} is not in the ontology: goes to schema review")
                    elif (ref.label in attested_classes and (ref.label, normalize_name(ref.name)) not in known
                          and not attested([ref.name], [ctx.clean_text(ch)])):
                        warn(ln, what, f"name {ref.name!r} is not found in the chunk: use the text's own term, or "
                                       "the claim goes to review")
                if (c.kind == "edge" and c.subject.label in classes and c.object.label in classes
                        and not ont.allows(c.subject.label, c.predicate, c.object.label)):
                    warn(ln, what, f"{c.subject.label} -[{c.predicate}]-> {c.object.label} is not in the ontology "
                                   "grammar: goes to schema review")
                if c.confidence < threshold:
                    below += 1
        total_err += len(errors)
        total_warn += len(warnings)
        out_files.append({"file": str(path), "task": task.get("batch_id"), "claims": claims, "errors": errors,
                          "warnings": warnings, "below_auto_approve": below})
    return {"ok": total_err == 0, "errors": total_err, "warnings": total_warn, "auto_approve_threshold": threshold,
            "files": out_files,
            "next": "fix every error, then run this again" if total_err else "kumokg import-candidates <files>"}
