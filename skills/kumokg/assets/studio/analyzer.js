// Analyzer: the knowledge base as tables (entities, relations, predicates) with a field filter, plus a Datalog query
// console for deterministic reasoning over the committed graph. All filtering, sorting and paging runs on the server.
import { api, el, $, $$, toast, connectSSE, initTopbar, renderEvidence, triple, clsBadge, popover, clientLog, trapErrors,
  debounce } from "/assets/kumo.js";

trapErrors("analyzer");

const qp = new URLSearchParams(location.search);
const state = {
  tab: ["entities", "relations", "predicates", "query"].includes(qp.get("tab")) ? qp.get("tab") : "entities",
  filters: { entities: "", relations: "", predicates: "" },
  sort: {}, offset: 0, limit: 50, selected: null,
};
if (qp.get("filter") && state.tab !== "query") state.filters[state.tab] = qp.get("filter");

const COLUMNS = {
  entities: [["name", "Entity"], ["label", "Class"], ["degree", "Relations", "num"], ["refs", "Evidence", "num"], ["docs", "Sources", "num"]],
  relations: [["source_name", "Subject"], ["type", "Predicate"], ["target_name", "Object"], ["confidence", "Conf.", "num"],
    ["evidence_count", "Evid.", "num"], ["status", "Status"], ["quote", "First quote"]],
  predicates: [["type", "Predicate"], ["count", "Edges", "num"], ["pair_count", "Class pairs", "num"], ["mean_confidence", "Mean conf.", "num"],
    ["evidence", "Evidence", "num"], ["pairs", "Most common pairs"]],
};

const EXAMPLES = [
  ["Who authored which works", "?- Person(X), AUTHORED(X, W)."],
  ["What a text denies", '?- DENIES("Hermes Trismegistus", C).'],
  ["Affirmed by one source, denied by another", "?- AFFIRMS(A, C), DENIES(B, C), A != B."],
  ["Teachings, directly or through a work", 'teaches(X, C) :- AFFIRMS(X, C).\nteaches(X, C) :- AUTHORED(X, W), AFFIRMS(W, C).\n?- teaches("Hermes Trismegistus", C), not DENIES(_, C).'],
  ["Transitive identity", '?- IDENTIFIED_WITH+("Mercury", Y).'],
  ["Transformation chains (recursive rule)", "becomes(X, Y) :- TRANSFORMS_INTO(X, Y).\nbecomes(X, Z) :- becomes(X, Y), TRANSFORMS_INTO(Y, Z).\n?- becomes(X, Z), Substance(Z)."],
  ["High-confidence edges about an entity", '?- edge(E, X, P, Y), contains(Y, "materia"), confidence(E, C), C >= 0.8.'],
  ["Entities named in a source", '?- Work(W), doc(W, D), contains(D, "asclepius").'],
  ["Hubs of a class", "?- Concept(X), degree(X, D), D > 40."],
];

const fmtN = (n) => typeof n === "number" ? (Number.isInteger(n) ? n.toLocaleString() : n.toFixed(2)) : n;
const fill = (node, ...children) => node.replaceChildren(...children.flat(Infinity).filter(c => c !== undefined && c !== null && c !== false));

function syncUrl() {
  const p = new URLSearchParams();
  if (state.tab !== "entities") p.set("tab", state.tab);
  const f = state.tab === "query" ? "" : state.filters[state.tab];
  if (f) p.set("filter", f);
  history.replaceState(null, "", `/analyzer${p.toString() ? "?" + p : ""}`);
}

// ------------------------------------------------------------------------------------------ tables
let pending = 0;
async function loadTable() {
  const tab = state.tab;
  if (tab === "query") return;
  const sort = state.sort[tab] || {};
  const params = new URLSearchParams({ kind: tab, filter: state.filters[tab], offset: state.offset, limit: state.limit });
  if (sort.key) { params.set("sort", sort.key); if (sort.desc) params.set("desc", "1"); }
  const ticket = ++pending;
  $("#table-count").textContent = "Loading…";
  try {
    const r = await api(`/api/table?${params}`);
    if (ticket !== pending) return;
    renderTable(r);
    $("#filter").classList.remove("invalid");
  } catch (e) {
    if (ticket !== pending) return;
    $("#table-count").textContent = e.message;
    $("#filter").classList.add("invalid");
  }
}

function renderTable(r) {
  const tab = r.kind;
  const cols = COLUMNS[tab];
  const table = $("#table");
  table.tHead.replaceChildren(el("tr", {}, cols.map(([k, label, cls]) => el("th", {
    class: ["sortable", cls, r.sort === k ? (r.desc ? "desc" : "asc") : ""].filter(Boolean).join(" "),
    onclick: () => { const cur = state.sort[tab] || {}; state.sort[tab] = { key: k, desc: cur.key === k ? !cur.desc : cls === "num" }; state.offset = 0; loadTable(); },
  }, label))));
  const rows = r.rows.map(row => {
    const id = tab === "predicates" ? row.type : row.id;
    const sel = state.selected && state.selected.id === id;
    return el("tr", { class: "view" + (sel ? " editing" : ""), tabindex: "0", onclick: () => select(tab, row),
      onkeydown: (e) => { if (e.key === "Enter") select(tab, row); } }, cols.map(([k, , cls]) => el("td", { class: cls || null }, cellFor(tab, k, row))));
  });
  fill(table.tBodies[0], rows.length ? rows : el("tr", {}, el("td", { colspan: cols.length, class: "muted" }, "No rows match the filter.")));
  const end = Math.min(r.total, r.offset + r.rows.length);
  $("#table-count").textContent = r.total ? `${(r.offset + 1).toLocaleString()}–${end.toLocaleString()} of ${r.total.toLocaleString()}`
    + (r.total !== r.all ? ` (filtered from ${r.all.toLocaleString()})` : "") : `0 of ${r.all.toLocaleString()}`;
  $("#prev").disabled = r.offset <= 0;
  $("#next").disabled = end >= r.total;
  const field = tab === "entities" ? "class" : "pred";
  fill($("#facets"), r.facets.slice(0, 14).map(([v, n]) => el("button", { type: "button", class: "chip", title: `Add ${field}:${v} to the filter`,
    onclick: () => addFilter(`${field}:${v}`) }, v, el("span", { class: "muted" }, ` ${n.toLocaleString()}`))));
}

function cellFor(tab, k, row) {
  const v = row[k];
  if (tab === "entities" && k === "name") return el("div", {}, el("b", {}, v), row.aliases.length ? el("div", { class: "tiny muted" }, row.aliases.slice(0, 4).join(" · ") + (row.aliases.length > 4 ? " …" : "")) : null);
  if (k === "label") return clsBadge(v);
  if (tab === "relations" && (k === "source_name" || k === "target_name")) {
    const lab = k === "source_name" ? row.source_label : row.target_label;
    return el("span", { class: "row", style: { gap: "5px" } }, el("span", { class: "ent" }, v), clsBadge(lab));
  }
  if (k === "type") return el("span", { class: "pred" }, v);
  if (k === "status") return el("span", { class: `tag ${v === "approved" ? "ok" : v === "superseded" ? "violet" : "neutral"}` }, v);
  if (k === "quote") return el("span", { class: "small muted quote-cell", title: v }, v);
  if (k === "pairs") return el("span", { class: "small" }, v.map(([p, n]) => `${p} (${n})`).join(" · "));
  return fmtN(v);
}

function addFilter(token) {
  const cur = state.filters[state.tab].trim();
  if (cur.split(/\s+/).includes(token)) return;
  state.filters[state.tab] = cur ? `${cur} ${token}` : token;
  $("#filter").value = state.filters[state.tab];
  state.offset = 0;
  syncUrl();
  loadTable();
}

// ------------------------------------------------------------------------------------------ details
async function select(tab, row) {
  if (tab === "predicates") {
    setTab("relations", `pred:${row.type}`);
    return;
  }
  const id = row.id;
  state.selected = { kind: tab === "relations" ? "edge" : "node", id };
  $$("#table tbody tr").forEach(tr => tr.classList.remove("editing"));
  openDetail(state.selected.kind, id);
  loadTable();
}

async function openDetail(kind, id) {
  const panel = $("#detail");
  panel.classList.add("open");
  const body = $("#detail-body");
  body.replaceChildren(el("div", { class: "muted small" }, "Loading…"));
  try {
    const d = await api(`/api/evidence/${encodeURIComponent(id)}?relations=150`);
    $("#detail-title").textContent = d.kind === "node" ? d.name : d.type;
    const actions = el("div", { class: "row wrap" },
      d.kind === "node" ? [
        el("a", { class: "btn small", href: `/explorer?select=${encodeURIComponent(d.id)}` }, "Show in Explorer"),
        el("a", { class: "btn small", href: `/paths?from=${encodeURIComponent(d.id)}` }, "Find paths"),
        el("button", { type: "button", class: "small", onclick: () => setTab("relations", `node:"${d.name.replace(/"/g, "")}"`) }, "All relations"),
        el("button", { type: "button", class: "small", onclick: () => setQuery(`?- edge(X, P, Y), X = "${d.name.replace(/"/g, "")}".`) }, "Query"),
      ] : el("a", { class: "btn small", href: `/explorer?select=${encodeURIComponent(d.source)}` }, "Show in Explorer"));
    const head = d.kind === "node"
      ? el("dl", { class: "kv" }, el("dt", {}, "class"), el("dd", {}, clsBadge(d.label)),
          d.aliases && d.aliases.length ? [el("dt", {}, "aliases"), el("dd", {}, d.aliases.join(", "))] : null,
          Object.entries(d.properties || {}).filter(([, v]) => v !== null && v !== "" && !(Array.isArray(v) && !v.length))
            .map(([k, v]) => [el("dt", {}, k), el("dd", { class: "mono small" }, typeof v === "object" ? JSON.stringify(v) : String(v))]),
          el("dt", {}, "id"), el("dd", { class: "mono small" }, d.id))
      : el("div", { class: "stack" }, triple(d.source_name, d.type, d.target_name),
          el("dl", { class: "kv" }, el("dt", {}, "status"), el("dd", {}, d.status), el("dt", {}, "confidence"),
            el("dd", { class: "mono small" }, Number(d.confidence).toFixed(3)), el("dt", {}, "valid"),
            el("dd", { class: "mono small" }, `${d.valid_from || "—"} → ${d.valid_to || "open"}`), el("dt", {}, "id"), el("dd", { class: "mono small" }, d.id)));
    const inc = d.incident;
    fill(body, actions, head,
      inc && inc.total ? el("div", { class: "stack", style: { gap: "5px" } },
        el("h3", {}, inc.relations.length < inc.total ? `Relations (${inc.relations.length} of ${inc.total})` : `Relations (${inc.total})`),
        el("div", { class: "chips" }, inc.by_predicate.slice(0, 10).map(([p, n]) => el("span", { class: "chip" }, `${p} ${n}`))),
        inc.relations.map(e => el("div", { class: "result", onclick: () => openDetail("edge", e.id) },
          triple(e.source_name, e.type, e.target_name, e.source_label, e.target_label)))) : null,
      el("h3", {}, `Evidence (${d.evidence.length})`),
      d.evidence.length ? d.evidence.slice(0, 40).map(ev => renderEvidence(ev, d.surfaces)) : el("div", { class: "muted small" }, "No evidence recorded."),
      d.evidence.length > 40 ? el("div", { class: "muted small" }, `${d.evidence.length - 40} more not shown`) : null);
  } catch (e) {
    body.replaceChildren(el("div", { class: "muted" }, e.message));
  }
}

// ------------------------------------------------------------------------------------------ query console
async function runQuery() {
  const text = $("#query").value.trim();
  if (!text) return;
  localStorage.setItem("kumokg.analyzer.query", text);
  const status = $("#query-status");
  status.textContent = "Running…";
  try {
    const r = await api("/api/query", { json: { text, limit: Number($("#qlimit").value) || 200 } });
    renderResults(r);
    clientLog("analyzer", "query", { stats: { rows: r.count, ms: r.elapsed_ms } });
  } catch (e) {
    status.replaceChildren(el("span", { class: "tag bad" }, "error"), " ", e.message);
    fill($("#results").tBodies[0] || $("#results").createTBody());
    $("#results").tHead && $("#results").tHead.replaceChildren();
  }
}

function renderResults(r) {
  const status = $("#query-status");
  const derived = Object.entries(r.derived || {}).map(([k, n]) => `${k}: ${n.toLocaleString()} facts`).join(" · ");
  fill(status,
    r.boolean ? el("span", { class: `tag ${r.count ? "ok" : "bad"}` }, r.count ? "true" : "false")
      : el("span", { class: "tag neutral" }, `${r.count.toLocaleString()}${r.truncated ? "+" : ""} rows`),
    el("span", {}, `${r.elapsed_ms} ms`), derived ? el("span", {}, derived) : null,
    el("span", { class: "mono tiny", title: "Evaluation order chosen by the planner" }, "plan: " + r.plan.join(", ")),
    r.truncated ? el("span", { class: "tag warn" }, "row limit reached") : null,
    r.warnings.map(w => el("span", { class: "tag warn" }, w)));
  const table = $("#results");
  if (!table.tHead) table.createTHead();
  table.tHead.replaceChildren(el("tr", {}, r.columns.map(c => el("th", {}, c))));
  const body = table.tBodies[0] || table.createTBody();
  fill(body, r.rows.map(row => el("tr", {}, row.map(v => el("td", {}, resultCell(v))))));
}

function resultCell(v) {
  if (v && typeof v === "object" && v.id) return el("span", { class: "row", style: { gap: "5px" } },
    el("button", { type: "button", class: "linkish", onclick: () => openDetail("node", v.id) }, v.name), clsBadge(v.label));
  if (v && typeof v === "object" && v.edge) return el("button", { type: "button", class: "linkish mono small", onclick: () => openDetail("edge", v.edge) }, v.text);
  if (typeof v === "number") return fmtN(v);
  return el("span", { class: "small" }, String(v));
}

function setQuery(text) {
  $("#query").value = text;
  setTab("query");
  runQuery();
}

// ------------------------------------------------------------------------------------------ tabs + wiring
function setTab(tab, filter = null) {
  state.tab = tab;
  if (filter !== null && tab !== "query") state.filters[tab] = filter;
  state.offset = 0;
  $$("#tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  $("#table-panel").classList.toggle("hidden", tab === "query");
  $("#query-panel").classList.toggle("hidden", tab !== "query");
  $("#filter-form").classList.toggle("hidden", tab === "query");
  if (tab !== "query") { $("#filter").value = state.filters[tab]; loadTable(); }
  syncUrl();
}

function filterHelp(anchor) {
  const fields = {
    entities: [["words", "match name and aliases"], ["class:Person,Work", "any of these classes"], ["-class:Page", "exclude"],
      ["name:  alias:  id:", "substring of one field"], ["doc:asclepius", "has evidence from a source"], ["degree>10  refs>=5  docs>2", "numbers"]],
    relations: [["words", "match subject, object, predicate, quote"], ["pred:AFFIRMS,DENIES", "predicates"], ["src:hermes  tgt:\"prima materia\"", "endpoints"],
      ["node:mercury", "either endpoint"], ["srcclass:Person  tgtclass:Concept  class:Work", "endpoint classes"],
      ["doc:asclepius  quote:soul", "source and quote text"], ["status:superseded", "status"], ["conf>=0.8  evidence>2", "numbers"]],
    predicates: [["words", "match predicate and class pairs"], ["count>100  mean_confidence<0.7", "numbers"]],
  }[state.tab] || [];
  popover(anchor, el("div", {}, el("h3", {}, "Filter syntax"), el("table", { class: "read compact" }, el("tbody", {},
    fields.map(([k, v]) => el("tr", {}, el("td", { class: "mono small" }, k), el("td", { class: "small" }, v))))),
    el("div", { class: "tiny muted", style: { marginTop: "6px" } }, "All tokens must match. Quote values with spaces. Prefix a token with - to negate it.")), { align: "end" });
}

const refilter = debounce(() => { state.filters[state.tab] = $("#filter").value; state.offset = 0; syncUrl(); loadTable(); }, 250);
$("#filter").addEventListener("input", refilter);
$("#filter-form").addEventListener("submit", (e) => { e.preventDefault(); refilter(); });
$("#filter-help").addEventListener("click", (e) => filterHelp(e.currentTarget));
$("#tabs").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setTab(b.dataset.tab); });
$("#page-size").addEventListener("change", (e) => { state.limit = Number(e.target.value); state.offset = 0; loadTable(); });
$("#prev").addEventListener("click", () => { state.offset = Math.max(0, state.offset - state.limit); loadTable(); });
$("#next").addEventListener("click", () => { state.offset += state.limit; loadTable(); });
$("#close-detail").addEventListener("click", () => { $("#detail").classList.remove("open"); state.selected = null; });
$("#run").addEventListener("click", runQuery);
$("#query").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); runQuery(); } });
EXAMPLES.forEach(([label, text]) => $("#examples").append(el("option", { value: text }, label)));
$("#examples").addEventListener("change", (e) => { if (e.target.value) { $("#query").value = e.target.value; e.target.value = ""; runQuery(); } });
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
    e.preventDefault();
    (state.tab === "query" ? $("#query") : $("#filter")).focus();
  }
});

initTopbar("analyzer").then(() => {
  $("#query").value = qp.get("q") || localStorage.getItem("kumokg.analyzer.query") || EXAMPLES[0][1];
  setTab(state.tab);
  if (state.tab === "query" && qp.get("q")) runQuery();
});
connectSSE($("#sse"), (ev) => {
  if (ev.type === "graph_changed") { if (state.tab !== "query") loadTable(); toast(`Graph updated (${ev.reason || "change"})`); }
});
