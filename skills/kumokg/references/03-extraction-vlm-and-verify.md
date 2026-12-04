# 03 · Extraction (harness / BYOK / heuristic), visual media and verification

Load this file after Gate 1 is approved.

## Tier 1: you are the extractor (zero config)

```
$KG media-prep --workspace <ws>            # scanned pages -> PNG (150 DPI), images, notebook charts -> vlm_batches.jsonl
$KG export-batches --workspace <ws>        # 6 chunks (5-8) or 3 images (2-4) per task file
```
Read `.kumokg/batches/index.json`, then open ONE batch file at a time. Each contains `instructions`, `ontology`,
`calibration`, `output_schema`, `items` and `output_file`. Write JSONL to `output_file`, one claim per line:

```json
{"chunk_id": "alice-7e23::c0004", "kind": "edge", "subject": {"name": "Alice", "label": "Character"},
 "predicate": "ENCOUNTERS", "object": {"name": "White Rabbit", "label": "Character"},
 "quote": "when suddenly a White Rabbit with pink eyes ran close by her", "confidence": 0.85}
{"chunk_id": "alice-7e23::c0004", "kind": "node", "subject": {"name": "White Rabbit", "label": "Character"},
 "aliases": ["Rabbit"], "quote": "a White Rabbit with pink eyes", "confidence": 0.95}
{"chunk_id": "...", "kind": "attribute", "subject": {"name": "Alice", "label": "Character"}, "predicate": "age",
 "value": 7, "quote": "seven and a half exactly"}
{"image_item_id": "scan-1a2b:p1", "kind": "edge", "subject": "Initech Labs", "predicate": "SUPPLIES",
 "object": "Acme Robotics", "element_description": "memo line 2: supply agreement", "bbox_norm": [0.1, 0.2, 0.9, 0.3]}
```

Extraction prompt you follow for every text chunk:
> Extract only facts the chunk states. Copy `quote` character-for-character (<= 300 chars) from that chunk. Use ontology
> labels/predicates; if a fact does not fit, still emit it with your best UPPER_SNAKE predicate (it goes to review).
> Use canonical names from `ontology.aliases`. Skip anything in `calibration.negative_examples`. Emit nothing rather than
> guessing.

Before importing, run the batch's `check_command`: `$KG check-answers --workspace <ws> <output_file>`. It changes
nothing and lists, per claim line, the **errors** that would lose the claim (invalid JSON or claim, unknown chunk or one
outside the batch, a quote not in the chunk or taken from an inline note, and in a link task a subject/object that is
not one of its pairs) and the **warnings** that send it to Gate 2 review (loose quote, class or edge outside the
ontology, a new name not found in the chunk, confidence below the auto-approve threshold). Fix every error and run it
again; it exits 1 while errors remain.

Then `$KG import-candidates --workspace <ws> <output_file>` (repeatable; duplicates ignored; the batch's chunks are
marked processed by `chunk_sha256`). `chunk_id: "auto"` locates the chunk from the quote. Re-run `export-batches` until
it reports 0 batches.

### Inline notes (editors' notes inside the text)

Some sources carry text that is not the source speaking, inside a sentence: a translator's glossary note, an editor's
gloss. A claim must not rest on it. The project lists the notes' literal text in `.kumokg/inline-notes.json`
(`{"notes": ["|In alchemy, this refers to ...", ...]}`; any run of whitespace matches). Then batch and link task files
show each chunk without its notes, `import-candidates` maps a quote from that text back to the raw chunk (the span
covers the skipped note), the verifier accepts a quote that skips a note and rejects one that quotes a note, and names
found only in a note do not count as attested. The chunk text itself is never changed, so evidence hashes stay
valid.

## Tier 2: BYOK pool

Copy `assets/templates/env.example` to `<ws>/.kumokg/.env`, set `KUMOKG_LLM_PRESET` (groq | openrouter | openai | ollama)
and `KUMOKG_LLM_API_KEY` (not needed for local Ollama). Then:
```
$KG extract --workspace <ws> --extractor byok --kind text|image|all [--concurrency 4] [--limit N]
```
Bounded `asyncio.Semaphore` concurrency, JSON-mode requests, schema validation with corrective retry, exponential
backoff on 429/5xx, and resume: processed `chunk_sha256` values are skipped on the next run.

## Offline baseline

`$KG extract --workspace <ws> --extractor heuristic` uses seed terms, aliases, structured names and cue phrases. It is
deterministic and good for smoke tests or bootstrapping; LLM claims are richer.

## Linking pass (after the graph is committed)

Extraction reads one chunk at a time, so entities that belong together can stay unrelated: "Gender" and "Principle
of Gender" may each have many relations but none to each other, and the only directed path between them may be a
six-hop detour. The linking pass asks for the text's own link:

```
$KG link-candidates --workspace <ws> [--classes A,B | --exclude-classes Page,Person] [--brief <rules.md>]
```

It pairs entity A with entity B when every content word of A's name occurs in B's name (same word up to inflection
and old spelling, never a shared stem: "Spirit" does not pair with "Spirituality"), the two have no direct relation,
and neither is known only from tables. A short common name keeps at most `--per-entity` (12) pairs, the best
documented first. For each pair it finds passages: chunks cited by A or B that name both, with A named outside B's
own name. It writes `.kumokg/links/`:

- `pairs.tsv`: every pair with its class, the current directed distance (up to `--max-hops`, 6) and a status:
  `queued`, `asked`, `no passage` (no chunk names both: review by hand) or `same name: merge?` (the names differ only
  by inflection, word order, articles or "of", as in "Shadow" / "Shadows" or "Eye of Mind" / "Eyes of the Mind", or
  are the same name in two classes: probably one entity, so `$KG patch merge-nodes`, not an edge). Same-name pairs
  are listed even when the two are already related and are never capped; a qualifier in parentheses ("Mercury
  (planet)") keeps two names apart.
- `link-NNNN.json`: task files of 12 pairs, each with the passages, the current paths both ways, the ontology and
  the `--brief` text. Answer them like extraction batches: one edge claim with a verbatim quote per pair whose
  passages state a relation, nothing otherwise (an empty output file is a valid answer). Then
  `$KG import-candidates --extractor link <out.jsonl>`, `$KG verify` and Gate 2.

Re-running is safe: pairs in a task file that has an output file are not asked again, and unanswered task files are
rewritten.

## Verification (`$KG verify --workspace <ws>`)

| evidence | grounding check |
|---|---|
| text / web / notebook | exact span, then whitespace/case/punctuation-normalised substring (`verified`), fuzzy >= 0.92 (`soft_verified`), else `rejected` |
| table | re-opens CSV/XLSX/Parquet/SQLite, compares `(row_index, column_name)` to `cell_value`, checks file hash |
| json | resolves the RFC 6901 pointer in JSON/YAML/XML (or vault frontmatter) and compares `raw_value` |
| image | file exists inside `.kumokg/media/` and SHA-256 matches -> `needs_visual` (human confirms at Gate 2) |

Then: ontology check (closed world -> `proposed_schema_extensions`), deterministic entity resolution (normalised names,
alias table, token overlap; genuinely ambiguous names are reported, not merged), grouping into proposals
(`source, predicate, target, valid_from`), contradiction detection on functional predicates/properties across sources,
and buckets: `conflict`, `review` (soft grounding, low confidence, schema extension, image, ambiguous), `auto`, `quarantine`.

Read only the compact summary the command prints. If `quarantine` is large, your quotes are not verbatim: fix the
prompt, not the verifier.

### What a rebuild changed (`$KG diff --workspace <ws> --against <other ws>`)

Copy the workspace before a rebuild (or a merge, rename or ontology change), then compare. Names, not ids, are
compared: a removed node whose name lives on in another node (another class, or an alias) is reported as merged, and
its edges that exist on the merged node as moved. Edges added and removed are counted per predicate, and review claims
are compared too: `entered_from_graph` lists claims that were in the graph and now wait in review, with the reasons
(the usual side effect of moving an entity to another class whose grammar does not allow its old edges).
