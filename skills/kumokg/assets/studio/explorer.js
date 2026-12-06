// Explorer: a budgeted, server-filtered graph canvas. The server (/api/view) applies the filters and folds whatever does
// not fit the detail budget into groups; groups open on double-click, on zoom, or by themselves as filters narrow the
// match. Search + PPR paths, floating timeline, layouts, provenance drawer, health, export.
import { api, el, $, toast, connectSSE, initTopbar, collectionState, renderEvidence, triple, colorMap, classColor, fmtPct, PALETTE,
  popover, closePopover, clientLog, trapErrors, debounce, clsBadge, loadingEl } from "/assets/kumo.js";
import { GraphCanvas } from "/assets/graph-canvas.js";
import { bindStyle, mountEpigraph, mountBackdrop, plateFor } from "/assets/mystic.js";

trapErrors("explorer");

let view = null;
let doctorCard = null;
let mode = "local";
let colorBy = "label";
let breakpoints = [];
let asOf = null;
let selectedAdapter = null;
let lastSearch = null;
let playTimer = null;
let reported = false;
let ticket = 0;

const filters = { q: "", nbrs: false, doc: "", minConf: 0, isolated: "", isoIgnore: false };
const hiddenLabels = new Set();
const hiddenPreds = new Set();
const hiddenMods = new Set();
const expanded = new Set();
const collapsed = new Set();
let reveal = [];
let budget = 150;
let ring = null;     // the group opened last: { id, name }, drawn as a solid circle
let subRing = null;  // a sub-group picked in the group drawer, drawn dashed

// replaceChildren() stringifies arrays and nulls ("[object HTMLDivElement]", "null"); flatten and skip empties like el() does.
const fill = (node, ...children) => node.replaceChildren(...children.flat(Infinity).filter(c => c !== undefined && c !== null && c !== false));
const fmtN = (n) => Number(n || 0).toLocaleString();

const reducedMotion = new URLSearchParams(location.search).has("snapshot") || matchMedia("(prefers-reduced-motion: reduce)").matches;
const gc = new GraphCanvas($("#graph"), {
  onSelect: (s) => openDrawer(s), instant: reducedMotion,
  onActivate: (s) => { if (s.kind === "cluster") openGroup(s.id); },
  onViewChange: (v, how) => onZoom(how || {}),
});

// mystical or plain drawing (kumo.js style switch); the epigraph quotes the graph's own evidence
bindStyle(gc, () => { gc.setColor(nodeColor, classColor); if (view) renderLegend(); });
mountBackdrop(gc, $("#stage"), "explorer");
// class chips in an open drawer take the new colours too
window.addEventListener("kumo-style", () => { if (gc.selected && $("#drawer").classList.contains("open")) openDrawer(gc.selected); });
const epigraph = mountEpigraph($("#stage"), {
  onPick: (ep) => { const s = { kind: "edge", id: ep.edge }; gc.select(s); openDrawer(s); },
});

function nodeColor(n) {
  if (colorBy === "community") return n.community >= 0 ? PALETTE[n.community % PALETTE.length] : "#9aa3b0";
  if (n.kind === "cluster") {
    const top = Object.entries(n.labels || {}).sort((a, b) => b[1] - a[1])[0];
    return top ? classColor(top[0]) : "#9aa3b0";
  }
  return classColor(n.label);
}

// ------------------------------------------------------------------------------------------ data
function filterParams() {
  const p = new URLSearchParams();
  if (asOf) p.set("as_of", asOf);
  if ($("#superseded").checked) p.set("superseded", "1");
  if (filters.q) p.set("q", filters.q);
  if (filters.q && filters.nbrs) p.set("nbrs", "1");
  if (filters.doc) p.set("doc", filters.doc);
  if (filters.minConf > 0) p.set("min_conf", String(filters.minConf));
  if (filters.isolated) p.set("isolated", filters.isolated);
  if (filters.isolated && filters.isoIgnore) p.set("isolated_ignore", "MENTIONS");
  if (hiddenLabels.size) p.set("hide_classes", [...hiddenLabels].join(","));
  if (hiddenMods.size) p.set("hide_mods", [...hiddenMods].join(","));
  if (hiddenPreds.size && view) {
    const all = view.predicates.map(([p]) => p);
    const shown = all.filter(x => !hiddenPreds.has(x));
    if (shown.length < hiddenPreds.size) p.set("preds", shown.length ? shown.join(",") : "__none__");
    else p.set("hide_preds", [...hiddenPreds].join(","));
  }
  return p;
}

async function loadView() {
  const p = filterParams();
  p.set("budget", String(budget));
  if (expanded.size) p.set("expanded", [...expanded].join(","));
  if (collapsed.size) p.set("collapsed", [...collapsed].join(","));
  if (reveal.length) p.set("reveal", reveal.join(","));
  const mine = ++ticket;
  $("#counts").textContent = "loading…";
  const v = await api(`/api/view?${p}`);
  if (mine !== ticket) return;
  view = v;
  syncIsoIgnore();
  colorMap(view.labels);
  breakpoints = view.temporal_breakpoints;
  gc.setData(view.items, [...view.edges, ...view.links]);
  gc.setColor(nodeColor, classColor);
  const c = view.counts;
  fill($("#counts"), `${fmtN(c.visible)} shown · `,
    el("span", { title: `${fmtN(c.nodes_total)} entities in the graph` }, c.nodes === c.nodes_total ? `${fmtN(c.nodes)} entities` : `${fmtN(c.nodes)} of ${fmtN(c.nodes_total)} entities`),
    c.clusters ? ` in ${fmtN(c.clusters)} groups` : "", ` · ${fmtN(c.edges)} relations`,
    view.truncated_edges ? el("span", { class: "tag warn", title: "Lowest-confidence relations are not drawn" }, `${fmtN(view.truncated_edges)} not drawn`) : null);
  renderLegend();
  renderPreds();
  renderTimeline();
  if (!reported) {
    reported = true;
    setTimeout(() => clientLog("explorer", "render", { stats: gc.labelStats() }), 1200);
  }
}

const reload = debounce(() => loadView().catch(showError), 200);
const reloadGraph = debounce(() => { loadView().catch(showError); loadHealth(); }, 250);

function showError(e) { toast(e.message, true); }

function applyRings() {
  gc.setRings([ring && { ...ring, strong: true }, subRing && { ...subRing, strong: false }]);
}

const inGroup = (id) => (n) => n.id === id || (n.path || []).includes(id);

// Filters change the folding, so group ids from the previous view no longer apply. A selected entity keeps its place:
// it is revealed in the new view (its groups open), framed with the group that holds it, and stays selected.
function refilter() {
  const sel = gc.selected && gc.selected.kind === "node" ? gc.selected.id : null;
  expanded.clear();
  collapsed.clear();
  ring = subRing = null;
  applyRings();
  if (sel) reveal = [...new Set([...reveal, sel])];
  reloadKeeping(sel);
}

const reloadKeeping = debounce(async (sel) => {
  try {
    await loadView();
    if (!sel || !gc.byId.has(sel)) return;
    const grp = (gc.byId.get(sel).path || []).at(-1);
    gc.select({ kind: "node", id: sel });
    if (grp) {
      ring = { id: grp, name: "" };
      applyRings();
      gc.fitTo(inGroup(grp), { ring: grp });
      groupName(grp).then(name => { if (ring && ring.id === grp) { ring.name = name; applyRings(); } });
    } else {
      gc.focus(sel);
    }
  } catch (e) { showError(e); }
}, 200);

async function groupName(id) {
  const n = gc.byId.get(id);
  if (n && n.name) return n.name;
  const p = filterParams();
  p.set("id", id);
  try { return (await api(`/api/cluster?${p}`)).name; } catch { return ""; }
}

// Open a group: show its contents in place, circle them, and zoom to the circle.
async function openGroup(id, name = null) {
  name = name || (gc.byId.get(id) || {}).name || await groupName(id);
  expanded.add(id);
  collapsed.delete(id);
  ring = { id, name };
  subRing = null;
  await loadView().catch(showError);
  applyRings();
  gc.fitTo(inGroup(id), { ring: id });
}

// Point at a sub-group of a group without opening it: open the parent if needed, then circle and select the
// sub-group (or, if it is already open, circle its members).
async function highlightSubgroup(parent, kid, row) {
  if (!gc.nodes.some(inGroup(kid.id))) await openGroup(parent.id, parent.name);
  subRing = { id: kid.id, name: kid.name };
  applyRings();
  document.querySelectorAll("#drawer-body .result.on").forEach(x => x.classList.remove("on"));
  if (row) row.classList.add("on");
  if (gc.byId.has(kid.id)) {
    gc.select({ kind: "cluster", id: kid.id });
    gc.setHighlight({});
  } else {
    gc.select(null);
    gc.setHighlight({ nodes: gc.groupMembers(kid.id).map(n => n.id) });
  }
  const g = gc.ringGeom(kid.id);
  if (g && !g.members.every(n => gc.onScreen(n, -20))) gc.fitTo(inGroup(ring ? ring.id : kid.id), { ring: ring ? ring.id : kid.id });
}

function collapse(id) {
  collapsed.add(id);
  expanded.delete(id);
  for (const x of [...expanded]) if (x.startsWith(id + ".")) expanded.delete(x);
  if (ring && (ring.id === id || ring.id.startsWith(id + "."))) ring = null;
  if (subRing && (subRing.id === id || subRing.id.startsWith(id + "."))) subRing = null;
  applyRings();
  reload();
}

// Zooming in on a large group opens it; zooming far out folds groups the user opened whose members shrank to a speck.
const onZoom = debounce((how) => {
  if (!view || view.mode !== "clustered" || !$("#zoom-expand").checked || how.fit) return;
  const minSide = Math.min(gc.w, gc.h);
  if (how.zoomIn) {
    const big = gc.nodes.filter(n => n.kind === "cluster" && gc.onScreen(n, 0) && gc.screenRadius(n) > Math.max(70, minSide * 0.13))
      .sort((a, b) => gc.screenRadius(b) - gc.screenRadius(a)).slice(0, 2);
    if (big.length) { big.forEach(n => { expanded.add(n.id); collapsed.delete(n.id); }); reload(); }
  } else if (how.zoomOut) {
    let changed = false;
    for (const id of [...expanded]) {
      const members = gc.nodes.filter(n => (n.path || []).includes(id));
      if (!members.length) continue;
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const m of members) { const s = gc.screenPos(m); x0 = Math.min(x0, s.x); x1 = Math.max(x1, s.x); y0 = Math.min(y0, s.y); y1 = Math.max(y1, s.y); }
      if (Math.max(x1 - x0, y1 - y0) < 50) { expanded.delete(id); collapsed.add(id); changed = true; }
    }
    if (changed) reload();
  }
}, 380);

function renderLegend() {
  const counts = view.counts.by_label || {};
  const box = $("#labels");
  box.innerHTML = "";
  if (colorBy === "community") {
    const comms = {};
    view.items.forEach(n => { if (n.community >= 0) comms[n.community] = (comms[n.community] || 0) + (n.kind === "cluster" ? n.size : 1); });
    Object.entries(comms).sort((a, b) => b[1] - a[1]).slice(0, 12).forEach(([c, n]) => box.append(el("div", { class: "legend-row" },
      el("span", { class: "swatch", style: { background: PALETTE[c % PALETTE.length] } }), `Group ${Number(c) + 1}`, el("span", { class: "n" }, fmtN(n)))));
    box.append(el("div", { class: "tiny muted", style: { marginTop: "4px" } }, "Filter by class:"));
  }
  view.labels.forEach(l => box.append(el("label", { class: "legend-row check" },
    el("input", { type: "checkbox", checked: !hiddenLabels.has(l), onchange: (e) => { e.target.checked ? hiddenLabels.delete(l) : hiddenLabels.add(l); refilter(); } }),
    clsBadge(l), el("span", { class: "n" }, hiddenLabels.has(l) ? "hidden" : fmtN(counts[l] || 0)))));
  const mbox = $("#modalities");
  mbox.innerHTML = "";
  view.modalities.forEach(m => mbox.append(el("label", { class: "check small chip" },
    el("input", { type: "checkbox", checked: !hiddenMods.has(m), onchange: (e) => { e.target.checked ? hiddenMods.delete(m) : hiddenMods.add(m); refilter(); } }), m)));
  const docSel = $("#f-doc");
  if (docSel.options.length <= 1) view.docs.forEach(d => docSel.append(el("option", { value: d.doc_id }, d.name)));
  docSel.value = filters.doc;
}

let showAllPreds = false;
function renderPreds() {
  const shownCounts = new Map(view.counts.by_predicate);
  const q = ($("#pred-q").value || "").toLowerCase();
  const rows = view.predicates.filter(([p]) => !q || p.toLowerCase().includes(q));
  const limit = showAllPreds || q ? rows.length : 24;
  fill($("#preds"), rows.slice(0, limit).map(([p, total]) => el("label", { class: "legend-row check", title: `${fmtN(total)} active edges in the graph` },
    el("input", { type: "checkbox", checked: !hiddenPreds.has(p), onchange: (e) => { e.target.checked ? hiddenPreds.delete(p) : hiddenPreds.add(p); refilter(); } }),
    el("span", { class: "mono small" }, p), el("span", { class: "n" }, hiddenPreds.has(p) ? "hidden" : fmtN(shownCounts.get(p) || 0)))),
    rows.length > limit ? el("button", { type: "button", class: "linkish small", onclick: () => { showAllPreds = true; renderPreds(); } }, `show all ${rows.length}`) : null);
  $("#pred-count").textContent = hiddenPreds.size ? `${hiddenPreds.size} hidden` : `${view.predicates.length}`;
}

// ------------------------------------------------------------------------------------------ health pill
async function loadHealth() {
  try {
    doctorCard = await api("/api/doctor");
    const d = doctorCard;
    const score = Number(d.score);
    const cls = score >= 95 ? "ok" : score >= 80 ? "warn" : "bad";
    // the scorecard is for the whole workspace, whichever collection the page is narrowed to
    const ci = collectionState.info;
    const narrowed = ci && ci.current !== ci.all;
    $("#health-pill").replaceChildren(`${narrowed ? "Workspace: " : ""}${fmtN(d.nodes)} nodes · ${fmtN(d.edges.total)} edges · Health `,
      el("span", { class: `score ${cls}` }, score.toFixed(score % 1 ? 1 : 0)), " ▾");
    $("#health-pill").title = narrowed ? "Health scorecard of the whole workspace graph, all collections" : "Graph health scorecard";
  } catch (e) {
    $("#health-pill").textContent = "health unavailable";
  }
}

function healthPopover() {
  const d = doctorCard;
  if (!d) return;
  const metric = (k, v, cls = "") => el("div", { class: "metric" }, el("span", {}, k), el("span", { class: `v ${cls}` }, v));
  const g = d.grounding.pct, s = d.schema_compliance.pct;
  const content = el("div", {},
    el("div", { class: "row", style: { marginBottom: "6px" } }, el("h3", {}, "Graph health scorecard"), el("span", { class: "spacer" }),
      el("span", { class: "mono small muted" }, d.graph_hash)),
    metric("Health score", Number(d.score).toFixed(1), d.score >= 95 ? "ok" : "warn"),
    metric("Quote grounding (committed edges)", fmtPct(g), g >= 100 ? "ok" : g >= 90 ? "warn" : "bad"),
    metric("Schema compliance", fmtPct(s), s >= 100 ? "ok" : "warn"),
    metric("Contradictions", d.contradiction_count, d.contradiction_count ? "bad" : "ok"),
    metric("Orphan nodes · dangling edges", `${d.orphan_nodes.length} · ${d.dangling_edges.length}`, d.orphan_nodes.length || d.dangling_edges.length ? "warn" : "ok"),
    metric("Communities", d.communities),
    metric("Edges active · superseded", `${d.edges.active} · ${d.edges.superseded}`),
    metric("Review queue (undecided)", d.review_queue.undecided_proposals, d.review_queue.undecided_proposals ? "warn" : ""),
    d.contradictions.length ? el("div", { style: { marginTop: "8px" } }, el("h3", {}, "Open contradictions"),
      d.contradictions.slice(0, 4).map(c => el("div", { class: "item small" }, el("b", {}, c.source_name), " ", el("span", { class: "pred" }, c.predicate),
        el("span", { class: "muted" }, " · " + c.values.map(v => v.target_name || v.value).join(" vs ")),
        el("div", {}, el("a", { href: "/gate2" }, "Resolve at Gate 2 →"))))) : null);
  popover($("#health-pill"), content, { align: "end" });
}

// ------------------------------------------------------------------------------------------ timeline
function fmtPoint(t) {
  const [date, time] = String(t).split("T");
  return { date, time: time ? time.slice(0, 5) : null };
}

function renderTimeline() {
  const track = $("#track");
  track.querySelectorAll(".mk").forEach(m => m.remove());
  // many change points would crowd the rail: show at most 40, evenly spaced, plus "Now"
  const step = Math.max(1, Math.ceil(breakpoints.length / 40));
  const pts = breakpoints.filter((_, i) => i % step === 0 || breakpoints[i] === asOf);
  const points = [...pts, null];
  const idx = asOf === null ? points.length - 1 : Math.max(0, pts.indexOf(asOf));
  const sameDate = pts.length && pts.every(b => fmtPoint(b).date === fmtPoint(pts[0]).date);
  points.forEach((p, i) => {
    const left = points.length === 1 ? 50 : 4 + (i / (points.length - 1)) * 92;
    const f = p ? fmtPoint(p) : null;
    const label = p === null ? "Now" : sameDate && f.time ? f.time : f.date + (f.time ? ` ${f.time}` : "");
    track.append(el("button", { type: "button", class: `mk${i === idx ? " on" : ""}${i < idx ? " past" : ""}`, style: { left: `${left}%` },
      title: p === null ? "Current state" : `as of ${p}`, onclick: () => setAsOf(p) }, el("span", {}, points.length > 12 && p !== null && i !== idx ? "" : label)));
  });
  $("#rail-fill").style.width = points.length === 1 ? "100%" : `${(idx / (points.length - 1)) * 100}%`;
  const f = asOf ? fmtPoint(asOf) : null;
  $("#asof-label").textContent = asOf ? `Time travel · ${f.time || f.date}` : "Time travel · now";
  $("#asof-date").textContent = sameDate && breakpoints.length ? fmtPoint(breakpoints[0]).date : (asOf ? f.date : `${breakpoints.length} change points`);
}

function setAsOf(p) {
  asOf = p;
  renderTimeline();
  refilter();
}

function togglePlay() {
  if (playTimer) { clearInterval(playTimer); playTimer = null; $("#play").textContent = "▶"; return; }
  const points = [...breakpoints, null];
  let i = asOf === null ? 0 : breakpoints.indexOf(asOf) + 1;
  if (asOf === null) setAsOf(points[0]);
  $("#play").textContent = "❚❚";
  playTimer = setInterval(() => {
    if (i >= points.length) { togglePlay(); return; }
    setAsOf(points[i]);
    i += 1;
  }, 1400);
}

// ------------------------------------------------------------------------------------------ search
async function runSearch(q, quiet = false) {
  lastSearch = q;
  const params = new URLSearchParams({ q, mode, max_tokens: "1500" });
  if (asOf) params.set("as_of", asOf);
  const box = $("#results");
  if (!quiet) box.replaceChildren(el("div", { class: "muted small" }, "Searching…"));
  try {
    const r = await api(`/api/search?${params}`);
    const ids = [...new Set([...r.seeds.map(s => s.id), ...r.nodes.map(n => n.id), ...r.edges.slice(0, 10).flatMap(e => [e.source, e.target])])].slice(0, 30);
    const before = reveal.join(",");
    reveal = ids;
    if (reveal.join(",") !== before) await loadView();
    gc.setHighlight({ nodes: ids, edges: r.edges.map(e => e.id), path: r.path_edges || [] });
    const names = r.names || {};
    fill(box,
      el("div", { class: "row small muted" }, el("span", { class: "chip" }, r.mode), `${r.edges.length} facts · ~${r.tokens_estimate} tokens · ${r.latency_ms} ms`),
      (r.paths || []).length ? el("div", { class: "stack", style: { gap: "4px" } }, el("h3", {}, "Multi-hop paths"),
        r.paths.slice(0, 4).map(p => el("div", { class: "result mono small", onclick: () => gc.focus(p[p.length - 1]) }, p.map(id => names[id] || id).join(" → ")))) : null,
      el("h3", {}, "Facts"),
      r.edges.slice(0, 12).map(e => el("div", { class: "result", onclick: () => { gc.select({ kind: "edge", id: e.id }); openDrawer({ kind: "edge", id: e.id }); } },
        triple(e.source_name, e.type, e.target_name), e.quote ? el("div", { class: "muted small", style: { marginTop: "3px" } }, `“${e.quote.replace(/\s+/g, " ")}”`) : null,
        el("div", { class: "mono tiny muted" }, e.citation || ""))),
      !r.edges.length ? el("div", { class: "muted small" }, "No grounded facts matched.") : null);
  } catch (e) {
    box.replaceChildren(el("div", { class: "small", style: { color: "var(--bad)" } }, e.message));
  }
}

// Bring an entity onto the canvas (opening the groups that hold it), then select it.
async function revealAndSelect(id) {
  if (!gc.byId.has(id)) {
    reveal = [...new Set([...reveal, id])];
    await loadView();
  }
  if (gc.byId.has(id)) gc.focus(id);
  gc.select({ kind: "node", id });
  openDrawer({ kind: "node", id });
}

// ------------------------------------------------------------------------------------------ drawer
const isEmpty = (v) => v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length)
  || (typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length);

const entityButton = (id, name, label) => el("span", { class: "row", style: { gap: "5px" } },
  el("button", { type: "button", class: "linkish", onclick: () => revealAndSelect(id) }, name), label ? clsBadge(label) : null);

async function openDrawer(sel) {
  if (!sel) { closeDrawer(); return; }
  const drawer = $("#drawer");
  drawer.classList.add("open");
  epigraph.hide(true);
  drawer.setAttribute("aria-hidden", "false");
  gc.insetRight = drawer.offsetWidth;  // zooming to a group frames it in the part of the canvas the drawer leaves free
  const body = $("#drawer-body");
  body.replaceChildren(loadingEl());
  try {
    if (sel.kind === "cluster") return await clusterDrawer(sel.id, body);
    if (sel.kind === "link") return await linkDrawer(sel.id, body);
    const d = await api(`/api/evidence/${encodeURIComponent(sel.id)}?relations=120`);
    $("#drawer-title").textContent = d.kind === "node" ? d.name : d.type;
    const item = gc.byId.get(d.id);
    const path = item && item.path ? item.path : [];
    const head = d.kind === "node"
      ? el("dl", { class: "kv" }, el("dt", {}, "class"), el("dd", {}, clsBadge(d.label)),
          d.aliases && d.aliases.length ? [el("dt", {}, "aliases"), el("dd", {}, d.aliases.join(", "))] : null,
          Object.entries(d.properties || {}).filter(([, v]) => !isEmpty(v))
            .map(([k, v]) => [el("dt", {}, k), el("dd", { class: "mono small" }, typeof v === "object" ? JSON.stringify(v) : String(v))]),
          el("dt", {}, "id"), el("dd", { class: "mono small" }, d.id))
      : el("div", { class: "stack" }, triple(d.source_name, d.type, d.target_name),
          el("dl", { class: "kv" }, el("dt", {}, "status"), el("dd", {}, el("span", { class: `tag ${d.status === "approved" ? "ok" : "violet"}` }, d.status)),
            el("dt", {}, "valid"), el("dd", { class: "mono small" }, `${d.valid_from || "—"} → ${d.valid_to || "open"}`),
            el("dt", {}, "confidence"), el("dd", { class: "mono small" }, Number(d.confidence).toFixed(3)),
            d.superseded_by ? [el("dt", {}, "superseded by"), el("dd", {}, el("a", { href: "#", onclick: (e) => { e.preventDefault(); openDrawer({ kind: "edge", id: d.superseded_by }); } }, d.superseded_by))] : null,
            el("dt", {}, "id"), el("dd", { class: "mono small" }, d.id)));
    const inc = d.incident;
    fill(body,
      el("div", { class: "row wrap" },
        d.kind === "node" ? el("a", { class: "btn small", href: `/analyzer?tab=relations&filter=${encodeURIComponent(`node:"${d.name.replace(/"/g, "")}"`)}` }, "Relations in Analyzer") : null,
        d.kind === "node" ? el("a", { class: "btn small", href: `/paths?from=${encodeURIComponent(d.id)}` }, "Find paths") : null,
        d.kind === "node" && path.length ? el("button", { type: "button", class: "small", onclick: () => collapse(path[path.length - 1]) }, "Fold into its group") : null,
        d.kind === "edge" ? [entityButton(d.source, d.source_name), entityButton(d.target, d.target_name)] : null),
      d.kind === "node" ? plateFor(d.name) : null,
      head,
      inc && inc.total ? el("div", { class: "stack", style: { gap: "5px" } },
        el("h3", {}, inc.relations.length < inc.total ? `Relations (${inc.relations.length} of ${inc.total})` : `Relations (${inc.total})`),
        inc.total > gc.egoLabelMax ? el("div", { class: "chips" }, inc.by_predicate.slice(0, 10).map(([p, n]) => el("span", { class: "chip" }, `${p} ${n}`))) : null,
        inc.relations.map(e => el("div", { class: "result", onclick: () => { gc.select({ kind: "edge", id: e.id }); openDrawer({ kind: "edge", id: e.id }); } },
          triple(e.source_name, e.type, e.target_name, e.source_label, e.target_label)))) : null,
      el("h3", {}, `Evidence (${d.evidence.length})`),
      d.evidence.length ? d.evidence.slice(0, 60).map(ev => renderEvidence(ev, d.surfaces)) : el("div", { class: "muted small" }, "No evidence recorded."),
      d.evidence.length > 60 ? el("div", { class: "muted small" }, `${d.evidence.length - 60} more evidence records not shown`) : null,
      d.history && d.history.length ? el("div", { class: "stack", style: { gap: "4px" } }, el("h3", {}, "Change history"),
        d.history.slice().reverse().map(h => el("div", { class: "small" }, el("span", { class: "mono muted" }, h.ts.replace("T", " ").replace("Z", "")), " · ",
          el("b", {}, h.op), " · ", h.author, h.message ? el("div", { class: "muted" }, h.message) : null))) : null);
  } catch (e) {
    body.replaceChildren(el("div", { class: "muted" }, e.message));
  }
}

async function clusterDrawer(id, body) {
  const p = filterParams();
  p.set("id", id);
  const c = await api(`/api/cluster?${p}`);
  $("#drawer-title").textContent = `Group of ${fmtN(c.size)}`;
  fill(body,
    el("div", { class: "row wrap" },
      el("button", { type: "button", class: "primary small", onclick: async (ev) => {
        const b = ev.currentTarget;
        if (gc.nodes.some(n => (n.path || []).includes(id))) {
          ring = { id, name: c.name }; subRing = null; applyRings(); gc.fitTo(inGroup(id), { ring: id });
        } else {
          await openGroup(id, c.name);
          b.textContent = "Zoom to group";
        }
      } }, gc.nodes.some(n => (n.path || []).includes(id)) ? "Zoom to group" : "Open group"),
      c.path.length ? el("button", { type: "button", class: "small", onclick: () => collapse(c.path[c.path.length - 1].id) }, "Fold parent group") : null),
    el("div", { class: "small" }, el("b", {}, c.name)),
    c.path.length ? el("div", { class: "tiny muted" }, "inside: ", c.path.map(x => x.name).join(" › ")) : null,
    el("div", { class: "chips" }, Object.entries(c.labels).map(([l, n]) => el("span", { class: "row", style: { gap: "3px" } }, clsBadge(l), el("span", { class: "tiny muted" }, fmtN(n))))),
    c.internal_edges ? el("div", { class: "stack", style: { gap: "4px" } }, el("h3", {}, `Relations inside (${fmtN(c.internal_edges)})`),
      el("div", { class: "chips" }, c.internal_predicates.map(([pr, n]) => el("span", { class: "chip" }, `${pr} ${n}`)))) : null,
    c.children.length ? el("div", { class: "stack", style: { gap: "4px" } }, el("h3", {}, `Sub-groups (${c.children.length})`),
      el("div", { class: "tiny muted" }, "Click a sub-group to circle it on the canvas."),
      c.children.map(k => {
        const row = el("div", { class: "result small row", onclick: () => highlightSubgroup({ id, name: c.name }, k, row) },
          el("b", {}, k.name), el("span", { class: "muted" }, ` · ${fmtN(k.size)}`), el("span", { class: "spacer" }),
          el("button", { type: "button", class: "ghost small", title: "Open this sub-group",
            onclick: (ev) => { ev.stopPropagation(); openGroup(k.id, k.name); } }, "Open"));
        return row;
      })) : null,
    el("h3", {}, c.members.length < c.size ? `Members (top ${c.members.length} of ${fmtN(c.size)})` : `Members (${c.size})`),
    el("div", { class: "stack", style: { gap: "2px" } }, c.members.map(m => el("div", { class: "row small" }, entityButton(m.id, m.name, m.label),
      el("span", { class: "spacer" }), el("span", { class: "mono tiny muted" }, m.degree)))));
}

async function linkDrawer(id, body) {
  const e = gc.edgeById.get(id);
  if (!e) { body.replaceChildren(el("div", { class: "muted" }, "This link is no longer on the canvas.")); return; }
  const p = filterParams();
  p.set("a", e.source);
  p.set("b", e.target);
  const r = await api(`/api/link?${p}`);
  $("#drawer-title").textContent = `${fmtN(r.total)} relations`;
  fill(body,
    el("div", { class: "small" }, el("b", {}, e.s.text), el("span", { class: "muted" }, "  ⇄  "), el("b", {}, e.t.text)),
    el("div", { class: "chips" }, r.by_predicate.map(([pr, n]) => el("span", { class: "chip" }, `${pr} ${n}`))),
    r.relations.map(x => el("div", { class: "result", onclick: () => { openDrawer({ kind: "edge", id: x.id }); } }, triple(x.source_name, x.type, x.target_name))),
    r.relations.length < r.total ? el("div", { class: "muted small" }, `${fmtN(r.total - r.relations.length)} more not listed`) : null);
}

function closeDrawer() {
  $("#drawer").classList.remove("open");
  epigraph.hide(false);
  $("#drawer").setAttribute("aria-hidden", "true");
  gc.insetRight = 0;
  gc.select(null);
  if (subRing) { subRing = null; applyRings(); gc.setHighlight({}); }
}

// ------------------------------------------------------------------------------------------ export
async function openExport() {
  $("#export-modal").classList.remove("hidden");
  const grid = $("#adapters");
  try {
    const { adapters } = await api("/api/adapters");
    grid.replaceChildren(...adapters.map(a => el("div", { class: "adapter" + (selectedAdapter === a.name ? " on" : ""), tabindex: "0", role: "button",
      onclick: () => { selectedAdapter = a.name; openExport(); }, onkeydown: (e) => { if (e.key === "Enter") { selectedAdapter = a.name; openExport(); } } },
      el("b", {}, a.name), el("span", { class: "small" }, a.title), el("span", { class: "muted tiny" }, a.formats.join(", ")))));
    $("#pg-mode").disabled = selectedAdapter !== "postgres";
    $("#nep-mode").disabled = selectedAdapter !== "neptune";
  } catch (e) {
    grid.replaceChildren(el("div", { class: "muted" }, e.message));
  }
}

async function runExport() {
  if (!selectedAdapter) return toast("Pick a target first");
  const out = $("#export-result");
  out.replaceChildren(el("div", { class: "muted small" }, `Exporting to ${selectedAdapter}…`));
  const options = {};
  if (selectedAdapter === "postgres") options.pg_mode = $("#pg-mode").value;
  if (selectedAdapter === "neptune") options.neptune_mode = $("#nep-mode").value;
  try {
    const r = await api("/api/export", { json: { target: selectedAdapter, provenance_mode: $("#prov").value, options } });
    out.replaceChildren(renderExport(r));
  } catch (e) {
    out.replaceChildren(e.data && e.data.parity ? renderExport(e.data) : el("div", { class: "small", style: { color: "var(--bad)" } }, e.message));
  }
}

function renderExport(r) {
  const p = r.parity;
  return el("div", { class: "stack" },
    el("div", { class: "row wrap" }, el("span", { class: `tag ${p.ok ? "ok" : "bad"}` }, p.ok ? "Parity verified" : "Parity failed"),
      el("span", { class: "mono small" }, `nodes ${p.nodes_found}/${p.nodes_expected} · edges ${p.edges_found}/${p.edges_expected} · dangling ${p.dangling}`),
      el("span", { class: "mono tiny muted" }, r.out_dir)),
    p.errors && p.errors.length ? el("div", { class: "small", style: { color: "var(--bad)" } }, p.errors.join("; ")) : null,
    el("table", { class: "data" }, el("thead", {}, el("tr", {}, el("th", {}, "file"), el("th", {}, "bytes"), el("th", {}, "sha256"))),
      el("tbody", {}, r.files.map(f => el("tr", {}, el("td", { class: "mono small" }, f.path), el("td", { class: "mono small" }, f.bytes), el("td", { class: "mono tiny muted" }, f.sha256.slice(0, 16) + "…"))))));
}

// ------------------------------------------------------------------------------------------ wiring
$("#search-form").addEventListener("submit", (e) => { e.preventDefault(); const q = $("#q").value.trim(); if (q) runSearch(q); });
$("#mode").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  mode = b.dataset.mode;
  document.querySelectorAll("#mode button").forEach(x => x.classList.toggle("on", x === b));
  if (lastSearch) runSearch(lastSearch);
});
$("#clear-search").addEventListener("click", () => {
  lastSearch = null; $("#q").value = ""; $("#results").innerHTML = ""; gc.setHighlight({});
  const sel = gc.selected && gc.selected.kind === "node" ? gc.selected.id : null;
  reveal = sel ? [sel] : [];
  reload();
});
$("#colorby").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  colorBy = b.dataset.c;
  document.querySelectorAll("#colorby button").forEach(x => x.classList.toggle("on", x === b));
  gc.setColor(nodeColor, classColor); renderLegend();
});
$("#layout-mode").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  document.querySelectorAll("#layout-mode button").forEach(x => x.classList.toggle("on", x === b));
  gc.setLayout(b.dataset.l);
  setTimeout(() => clientLog("explorer", "layout", { stats: { layout: b.dataset.l, ...gc.labelStats() } }), 1500);
});
$("#edge-labels").addEventListener("click", (e) => {
  const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", String(on));
  e.currentTarget.classList.toggle("primary", on);
  e.currentTarget.classList.toggle("ghost", !on);
  gc.setEdgeLabels(on);
});
$("#f-q").addEventListener("input", debounce(() => { filters.q = $("#f-q").value.trim(); refilter(); }, 300));
$("#f-nbrs").addEventListener("change", (e) => { filters.nbrs = e.target.checked; if (filters.q) refilter(); });
$("#f-isolated").addEventListener("change", (e) => { filters.isolated = e.target.value; syncIsoIgnore(); refilter(); });
$("#f-isoign").addEventListener("change", (e) => { filters.isoIgnore = e.target.checked; if (filters.isolated) refilter(); });
// "not counting mentions" only makes sense with the unconnected filter on and MENTIONS edges in the graph
function syncIsoIgnore() {
  const has = !!(view && (view.predicates || []).some(([p]) => p === "MENTIONS"));
  $("#f-isoign-row").hidden = !(filters.isolated && (has || filters.isoIgnore));
}
$("#f-doc").addEventListener("change", (e) => { filters.doc = e.target.value; refilter(); });
$("#f-conf").addEventListener("input", (e) => { $("#f-conf-v").textContent = Number(e.target.value).toFixed(2); });
$("#f-conf").addEventListener("change", (e) => { filters.minConf = Number(e.target.value); refilter(); });
$("#reset-filters").addEventListener("click", () => {
  Object.assign(filters, { q: "", nbrs: false, doc: "", minConf: 0, isolated: "", isoIgnore: false });
  $("#f-isoign").checked = false; $("#f-isoign-row").hidden = true;
  hiddenLabels.clear(); hiddenPreds.clear(); hiddenMods.clear();
  $("#f-q").value = ""; $("#f-nbrs").checked = false; $("#f-isolated").value = ""; $("#f-doc").value = ""; $("#f-conf").value = "0";
  $("#f-conf-v").textContent = "0.00";
  refilter();
});
$("#labels-all").addEventListener("click", () => { hiddenLabels.clear(); refilter(); });
$("#labels-none").addEventListener("click", () => { view.labels.forEach(l => hiddenLabels.add(l)); refilter(); });
$("#preds-all").addEventListener("click", () => { hiddenPreds.clear(); refilter(); });
$("#preds-none").addEventListener("click", () => { view.predicates.forEach(([p]) => hiddenPreds.add(p)); refilter(); });
$("#pred-q").addEventListener("input", () => view && renderPreds());
$("#budget").addEventListener("input", (e) => { $("#budget-v").textContent = e.target.value; });
$("#budget").addEventListener("change", (e) => { budget = Number(e.target.value); reload(); });
$("#collapse-all").addEventListener("click", () => {
  expanded.clear();
  (view ? view.open : []).forEach(id => collapsed.add(id));
  reveal = [];
  ring = subRing = null;
  applyRings();
  reload();
});
$("#superseded").addEventListener("change", () => refilter());
$("#play").addEventListener("click", togglePlay);
$("#zoom-in").addEventListener("click", () => gc.zoom(1.25));
$("#zoom-out").addEventListener("click", () => gc.zoom(0.8));
$("#fit").addEventListener("click", () => gc.fit());
$("#close-drawer").addEventListener("click", closeDrawer);
$("#health-pill").addEventListener("click", healthPopover);
$("#open-export").addEventListener("click", openExport);
$("#close-export").addEventListener("click", () => $("#export-modal").classList.add("hidden"));
$("#export-modal").addEventListener("click", (e) => { if (e.target.id === "export-modal") $("#export-modal").classList.add("hidden"); });
$("#run-export").addEventListener("click", runExport);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { $("#export-modal").classList.add("hidden"); closeDrawer(); closePopover(); }
  if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) { e.preventDefault(); $("#q").focus(); }
});

// Deep links: /explorer?layout=radial|clusters&labels=1&as_of=<instant>&superseded=1&select=<node id>&q=<question>&mode=ppr
//             &filter=<name text>&doc=<doc id>&hide=<Class,Class>&budget=<n>
async function applyDeepLink() {
  const qp = new URLSearchParams(location.search);
  const layout = qp.get("layout");
  if (layout && ["force", "radial", "clusters"].includes(layout)) {
    const b = document.querySelector(`#layout-mode button[data-l="${layout}"]`);
    if (b) b.click();
  }
  if (qp.get("labels") === "1") $("#edge-labels").click();
  const select = qp.get("select");
  if (select) await revealAndSelect(select);
  if (qp.get("mode") === "ppr") document.querySelector('#mode button[data-mode="ppr"]').click();
  if (qp.get("q")) { $("#q").value = qp.get("q"); runSearch(qp.get("q")); }
}

initTopbar("explorer").then(async () => {
  const qp = new URLSearchParams(location.search);
  if (qp.get("as_of")) asOf = qp.get("as_of");
  if (qp.get("superseded") === "1") $("#superseded").checked = true;
  if (qp.get("filter")) { filters.q = qp.get("filter"); $("#f-q").value = filters.q; }
  if (qp.get("doc")) filters.doc = qp.get("doc");
  if (["hide", "only"].includes(qp.get("isolated"))) { filters.isolated = qp.get("isolated"); $("#f-isolated").value = filters.isolated; }
  if (qp.get("isolated_ignore") === "MENTIONS") { filters.isoIgnore = true; $("#f-isoign").checked = true; }
  if (qp.get("hide")) qp.get("hide").split(",").filter(Boolean).forEach(l => hiddenLabels.add(l));
  if (qp.get("budget")) { budget = Math.max(50, Math.min(1500, Number(qp.get("budget")) || 150)); $("#budget").value = budget; $("#budget-v").textContent = budget; }
  loadHealth();
  try {
    await loadView();
    await applyDeepLink();
  } catch (e) {
    $("#graph").replaceWith(el("div", { class: "empty" }, el("h2", {}, "No committed graph yet"), el("p", {}, e.message),
      el("p", { class: "mono small" }, "Review proposals at Gate 2, then commit.")));
  }
});
connectSSE($("#sse"), (ev) => {
  if (ev.type === "graph_changed") { reloadGraph(); toast(`Graph updated (${ev.reason || "change"})`); }
});
