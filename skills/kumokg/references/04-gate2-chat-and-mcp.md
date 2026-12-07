# 04 · Gate 2 review, commit, GraphRAG chat, patches and MCP

## Gate 2 (HITL)

`$KG studio --workspace <ws> --gate gate2 --blocking` then tell the user once: "Review edges at <url>/gate2 and press
**Commit**." Tabs: *Conflicts & contradictions*, *Needs review*, *Auto-verified* (one-click **Bulk approve filtered**),
*Quarantined* (read-only). The Evidence Inspector shows highlighted quotes, table cell grids, JSON pointer paths and image
thumbnails with bounding boxes. Keys: `A` approve, `R` reject, `E` edit/flip, `J`/`K` next/prev, `Enter` commit.
Poll `status` quietly until `gates.gate2 == "committed"`.

## Autonomous / CLI decisions

```
$KG decide --workspace <ws> --auto                      # approve every auto-bucket proposal
$KG decide --workspace <ws> --file decisions.json       # [{"proposal_id": "p-...", "decision": "approve", "edit": {"predicate": "BUILT_BY", "flip": false}}]
$KG commit --workspace <ws>
```
Rejections become calibration negative examples; predicate edits, flips and renamed endpoints become correction and
alias rules that the next `verify`, heuristic run and exported batches apply automatically. Commit never deletes and
never writes quarantined proposals.

## Asking the graph

| mode | use when |
|---|---|
| `local` | entity lookups, "what does X do", 1-2 hop neighbourhoods (BM25 over names, aliases, predicates, quotes) |
| `ppr` | multi-hop "how is X connected to Y" questions; returns `paths` + the subgraph with provenance |
| `lazy-global` | themes/overviews ("what are the main groups?"): ranked community dossiers, no LLM at index time |

```
$KG query "How is Alice connected to the Queen of Hearts?" --workspace <ws> --mode ppr --hops 3 --max-tokens 1500
```
Answer template: state the answer, then each supporting fact with its quote and the `[source p.N]` citation from
`context`. If `context` lacks the fact, say the graph does not contain it; never fill gaps from memory.
Use `--as-of YYYY-MM-DD` (or an ISO datetime) for "as of" / historical questions.
Use `--collection <id>` to answer only from one collection's sources (see Collections below).

## Patches (chat corrections)

Every op is verified (quote must exist in a chunk) and atomic; the changelog keeps before/after; a running Studio
refreshes over SSE.

```json
{"message": "user correction", "ops": [
  {"op": "add-node", "label": "Character", "name": "Bill the Lizard", "quote": "Bill's got the other"},
  {"op": "add-alias", "node_id": "character:white-rabbit", "alias": "the Rabbit"},
  {"op": "add-edge", "source": "character:alice", "type": "ENCOUNTERS", "target": {"name": "Bill the Lizard"},
   "quote": "...", "chunk_id": "auto", "valid_from": null},
  {"op": "supersede-edge", "edge_id": "e-...", "valid_from": "1862-07-04T14:30", "new": {"target": "size:nine-feet"},
   "quote": "she was now more than nine feet high"},
  {"op": "retract-edge", "edge_id": "e-...", "valid_to": "2024-01-01", "reason": "source withdrawn"},
  {"op": "merge-nodes", "keep": "character:hatter", "merge": ["character:mad-hatter"]}]}
```
`$KG patch --file patch.json --workspace <ws>` (or flags: `patch supersede-edge --edge-id ... --target ... --valid-from ...
--quote "..."`). Closed-world violations fail unless `"allow_extension": true`. Facts without a source need
`"allow_unverified": true`; `doctor` will then report them as ungrounded. `$KG history --id <edge_id>` shows the audit trail.

## Live Explorer

`$KG studio --workspace <ws> --no-block --port 8765` -> `/explorer`: force-directed canvas (pan, zoom, drag, neighbourhood
highlight, label/community colours), search with PPR path highlighting, time-travel slider over `valid_from`/`valid_to`
breakpoints, provenance drawer, live SSE badge, health bar and one-click export of all 10 targets.

The Explorer never loads the whole graph. `/api/view` applies the filters (class, predicate, name text with optional
neighbours, source document, minimum confidence, modality, and connected / only connected / only unconnected, where
unconnected means no relation left after the other filters; `isolated_ignore=MENTIONS`, the "not counting mentions"
box, leaves page mentions out of that count) on the server and, when more entities match
than the detail budget (default 150 items), folds them into a deterministic Louvain cluster tree (leaves of at most 60
entities). Groups open on double-click, on zoom, or by themselves as a filter narrows the match; relations between
folded groups are drawn as counted links. Deep links: `/explorer?select=<id>&filter=<text>&doc=<doc_id>&hide=Page&isolated=only&isolated_ignore=MENTIONS`.

### How the Explorer groups entities

Grouping is structural and deterministic: the same graph and filters always give the same groups, and no LLM is
involved (`KBIndex.build_tree`).

1. **Weighted graph.** Every relation that passes the filters links its two entities with weight
   `max(0.05, confidence)`; parallel relations add up. Direction and predicate do not matter.
2. **Split.** A set of entities is split into its connected components. A component larger than 60 entities is cut
   into communities with Louvain modularity (fixed seed 42): sets of entities with more relations among themselves
   than to the rest. Entities without a relation inside the set go into one group per class, named "Unconnected
   <Class>". If Louvain finds no structure, the split falls back to class, then to equal slices by degree.
3. **Recurse.** Each part is split again until it has at most 60 entities (the leaves), up to 12 levels deep. A group
   has at most 30 sub-groups: the largest 29 are kept and the rest go into an "Other groups (n)" or "Small groups (n)"
   bucket.
4. **Names.** A group is named after its three best-connected entities, for example "Lead · Iron · Lusus Serius".
   Entities known only from tables (pages, catalogue rows) are ranked last, because they are hubs by construction. The
   name is a label for the cluster, not a claim from the texts. Ids are paths (`c6`, then `c6.1`, …), and the
   drawer shows where a group sits ("inside: …").
5. **What is drawn.** If all matching entities fit the detail budget (the Detail slider, 50–1,500 items, default
   150), they are drawn without groups. Otherwise the canvas starts from the top-level groups and opens groups while
   the item count stays within the budget: groups of at most 4 entities first, then the largest. Groups you open stay
   open; groups you fold stay folded, except on the way to a selected entity. Relations between a group and anything
   outside it are drawn as one link labelled with their count.
6. **Filters regroup.** A filter changes the set of entities and relations, so the tree is rebuilt for it and group
   ids change. A selected entity survives the change: after the filter is cleared it stays selected, with its own
   leaf group open and circled around it.

On the canvas a ring of class colours around a group disc shows its class mix, and the number is its entity count.
**Open group** (or a double-click) opens a group in place, draws a solid circle around its contents, gathers them into
that circle and zooms to it, with some of the surrounding graph still in view. Clicking a sub-group in the drawer
circles it with a dashed line and selects it, or highlights its members if it is already open. Its **Open** button
opens it instead.

### Time travel

The bar at the bottom of the canvas shows the graph as it was at a chosen moment. Relations can carry `valid_from`
and `valid_to`, the period a fact holds, and the slider steps through the distinct dates found in them ("change
points"). At a date only the relations valid then are drawn (`as_of` on `/api/view`); ▶ plays through the change
points. The **superseded** switch also draws relations that a later fact replaced or a correction retracted, as dashed
violet lines. A graph whose
relations carry no dates shows "0 change points", and time travel changes nothing.

`/analyzer` shows the graph as server-paged tables (entities, relations, predicates) with a field filter
(`class:Person pred:DENIES src:hermes doc:asclepius conf>=0.8 -class:Page`) and a Datalog query console
(`core/kbquery.py`): class and predicate goals, `PRED+(X, Y)` transitive closure, `edge/3,4`, `not`, comparisons and
recursive rules, evaluated deterministically with no LLM. Gate 1 lists every source with its size, chunks, entities,
relations and evidence references; a node property whose value is the source's file name (for example `source_file`)
links the file to its edition, work, authors and translations.

`/paths` finds how two entities are connected: pick both by name (autocomplete over names and aliases), and
`/api/paths` returns the shortest path plus alternatives up to two hops longer (Yen's k-shortest simple paths, at most
`hops` steps), each hop with its relation, confidence, quote and citation. Relations are walked in either direction
unless "follow direction" is set; entities known only from tables (pages, catalogue rows) are skipped as stepping
stones unless "via pages & catalogue" is set, and the Explorer filters apply. When no path exists the answer says
whether the filters, the hop limit or a disconnected graph is the reason. Deep link: `/paths?from=<id>&to=<id>`.

`--theme <dir>` (or `KUMOKG_STUDIO_THEME`) restyles every page: the folder's `theme.css` is linked after the built-in
stylesheet and its other files (fonts, images) are served from `/theme/`, so a theme can override the CSS custom
properties (`--bg`, `--panel`, `--text`, `--accent`, `--sans`, `--r`, ...) and any rule. `--class-palette` (a
comma-separated list of colours) replaces the entity-class colours on the canvas. Everything stays same-origin, so
fonts must be files in the theme folder, not links to a font service.

**Mystical style.** The top-bar button switches the graph pages between "Plain" and "Mystical": a night sky with
twinkling stars, glowing nodes, curved golden threads with particles flowing source → target, astrolabe rings around
groups with their names set along the arc, a serif face, an ouroboros while loading, and a comet that runs along the
chosen path on `/paths`. It shows the same items as Plain: DENIES, LACKS_ATTRIBUTE and SEPARATE_FROM are broken silver
threads, IDENTIFIED_WITH and SAME_AS bright gold, MENTIONS faint. An epigraph over the Explorer quotes the graph's own
evidence with its source and page (`/api/epigraph?names=A|B&predicates=AFFIRMS&min=60&max=200&n=<counter>`); clicking
it opens the relation. The choice is remembered per browser; `?style=mystic|plain` overrides it, `?snapshot` always uses
Plain, and reduced-motion settings stop the animation. A theme opts in as the default with `:root { --style-default:
mystic; }`, restyles it under `:root[data-style="mystic"]`, and refines it with an optional `mystic.json`:

```json
{"classColors": {"CelestialBody": "#d7deea"},
 "glyphs": {"names": {"Sun": "☉", "Mercury": "☿"}, "classes": {"Practice": "⚗"}},
 "threads": {"negative": ["DENIES"], "identity": ["IDENTIFIED_WITH"], "faint": ["MENTIONS"]},
 "epigraph": {"names": ["Emerald Tablet"], "predicates": ["AFFIRMS"], "min": 60, "max": 190, "every": 30},
 "backdrops": {"explorer": {"src": "/theme/images/a.jpg", "opacity": 0.2, "credit": "Artist, Title (1617)", "href": "https://..."}},
 "plates": [{"names": ["Sun"], "src": "/theme/images/b.jpg", "credit": "Title (16th century)", "href": "https://..."}]}
```

Glyphs are drawn on a node when it is large enough on screen; names match case-insensitively. A backdrop
(`explorer` or `paths`) is drawn faintly into the sky and should be light lines on black; its credit links from a corner
of the stage. A plate is shown at the top of a matching entity's drawer. Both appear in the Mystical style only. The
sky, threads and labels take their colours from `--mystic-sky`, `--mystic-nebula-1`, `--mystic-nebula-2`,
`--mystic-stars` (a list), `--mystic-spark`, `--mystic-thread`, `--mystic-thread-neg`, `--mystic-thread-id`,
`--mystic-label-bg`, `--mystic-label-line` and `--mystic-label-font`.

**Source titles.** An optional `.kumokg/source-titles.json` (`{"<doc_id or file name>": "Title"}`) names sources by
title instead of file name everywhere the Studio, search and citations name them. An optional
`.kumokg/source-links.json` (`{"<doc_id or file name>": "https://example.org/book?page={page}"}`) gives each source a
link: citations from the read tools (`kg_query`'s facts, `kg_ppr_multihop`'s edges, `kg_get_evidence`) then carry a
`url` with the cited page filled in, so an agent can link what it quotes.

## Collections

A collection is a named group of sources, such as one tradition or the books one author is known to have read. A
source can belong to several. They are stored in `.kumokg/collections.json` (`core/collection.py`):

```json
{"default": "hermetica",
 "collections": [{"id": "hermetica", "title": "Hermetica", "description": "...", "sources": ["<doc_id or file name>"],
                  "shared": ["<catalogue table>"], "mystic": true, "style": {"backdrops": {}, "plates": [], "epigraph": {}, "classColors": {}}}]}
```

Choosing a collection narrows the graph to what its sources say: an edge stays when some of its evidence comes from
them, with only that evidence, so every quote and citation stays inside the collection; nodes stay with their edges or
their own evidence there. `shared` sources (catalogue tables of editions, authors and pages that serve every
collection) count only from what the collection's own sources attest: their rows are followed outwards (a cited page
PART_OF its edition, TRANSLATION_OF its work) and one step inwards (the work's author), so other books' pages stay out.
The reserved id `all` is every source, unfiltered. Without a collection, the default is used
(`all` when the workspace has none).

- **Studio.** Every page has a collection picker in the top bar. The choice lasts for the browser session, across
  pages and queries, until it is changed (`?collection=<id>` in a URL sets it). The Collections page (`/collections`)
  creates and deletes collections, assigns sources, and overrides the theme's `mystic.json` keys (`backdrops`, `plates`,
  `epigraph`, `classColors`, `glyphs`, `threads`) per collection; images come from the theme folder, and a
  `credits.json` beside them (`{"file.jpg": {"credit": "...", "href": "..."}}`) supplies each one's credit. `"mystic":
  false` keeps a collection plain; `all` is always plain and has no settings. The health scorecard stays whole-workspace.
- **CLI.** `$KG collections --workspace <ws>` lists them; `--set <id> [--title ..] [--source <doc_id|file> ..]
  [--all-sources] [--add] [--default]` creates or updates one; `--delete <id>` removes one. `$KG query ... --collection <id>`.
- **MCP.** `kg_collections` lists them; `kg_query`, `kg_ppr_multihop`, `kg_get_evidence` and `kg_time_travel` take
  `collection`. An agent that should answer as one author or tradition (a persona ex libris) passes its collection on
  every call, and several such agents can debate, each grounded in its own sources.
- **Personas ex libris.** A collection may carry `"persona": {"name": "...", "prompt": "..."}`: the system prompt of
  an agent that gives voice to its primary authority (the author whose library it is, or the figure a tradition is
  named after) as their own works and what was written about them preserve it, and answers from its sources. Like the
  actor's mask (*persona*, that through which the voice sounds), it does not claim to be the person, which suits
  figures who cannot be a "ghost" (the Buddha) as well as historical authors. The prompt may use `{{persona}}`,
  `{{collection}}`, `{{collection_title}}`, `{{sources}}` (the collection's own sources, one per line) and `{{today}}`,
  filled in when it is used, so it follows the collection as sources are added. The Collections page edits, previews
  and copies it, starting from a template (`PERSONA_TEMPLATE`: period voice, aware of later history, quotes only what
  the tools return and attributes after the thought, keeps each text's stance, steps out of character for real-world
  help). Agents get it from the MCP server as the `persona` prompt (argument: the collection id; a slash command in
  Claude Code, `/mcp__<server>__persona <id>`) or the `kg_persona` tool; `kg_collections` names each collection's
  persona. In the Studio: `GET /api/persona?collection=<id>`, and `POST /api/persona/preview` with `{"item": {...}}`
  for an unsaved draft. Collections saved with the earlier key `ghost` (and prompts using `{{ghost}}`) still load.

## MCP server

```
uv run --project <skill_dir> --extra mcp kumokg serve-mcp --workspace <ws>
```
Tools: `kg_collections`, `kg_persona`, `kg_query`, `kg_ppr_multihop`, `kg_get_evidence`, `kg_time_travel`, `kg_patch`, `kg_doctor`,
`kg_export`. The read tools take an optional `collection` (see Collections). Prompt: `persona` (a collection's persona ex libris).
Register it in the harness MCP config with that command; without the extra the CLI exits 2 with an install hint.

## Doctor

`$KG doctor --workspace <ws>` -> grounding %, schema compliance %, contradictions (graph and pending), orphans, dangling
edges, coverage per source, communities, review queue, a 0-100 score and (without `--fast`) a source-integrity check that
re-derives every chunk from the original files.
