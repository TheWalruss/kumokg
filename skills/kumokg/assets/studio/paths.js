// Paths: pick two entities and see how the knowledge base connects them. The server returns the shortest path and
// alternatives (Yen's k shortest simple paths); every hop shows its relation, direction and grounding quote.
import { api, el, $, toast, connectSSE, initTopbar, renderEvidence, triple, colorMap, classColor, clsBadge, clientLog,
  trapErrors, debounce, loadingEl } from "/assets/kumo.js";
import { GraphCanvas } from "/assets/graph-canvas.js";
import { bindStyle, mountBackdrop } from "/assets/mystic.js";

trapErrors("paths");

const picked = { from: null, to: null };
let result = null;
let active = 0;

const fill = (node, ...children) => node.replaceChildren(...children.flat(Infinity).filter(c => c !== undefined && c !== null && c !== false));
const gc = new GraphCanvas($("#graph"), { onSelect: (s) => s ? openDrawer(s) : closeDrawer() });
gc.setEdgeLabels(true);
gc.setColor((n) => classColor(n.label));
bindStyle(gc, () => gc.setColor((n) => classColor(n.label)));
mountBackdrop(gc, $("#stage"), "paths");

// ------------------------------------------------------------------------------------------ autocomplete
function autocomplete(input, slot) {
  const list = el("div", { class: "ac-list hidden", role: "listbox" });
  input.parentElement.append(list);
  let items = [];
  let cursor = -1;
  const close = () => { list.classList.add("hidden"); cursor = -1; };
  const choose = (it) => {
    picked[slot] = it;
    input.value = it.name;
    input.title = `${it.label} · ${it.id}`;
    close();
    if (picked.from && picked.to) find();
  };
  const render = () => {
    fill(list, items.map((it, i) => el("div", { class: "ac-item" + (i === cursor ? " on" : ""), role: "option",
      onmousedown: (e) => { e.preventDefault(); choose(it); } },
      el("span", { class: "ent" }, it.name), clsBadge(it.label),
      it.alias ? el("span", { class: "tiny muted" }, `as “${it.alias}”`) : null,
      el("span", { class: "spacer" }), el("span", { class: "mono tiny muted", title: "relations" }, it.degree))),
      !items.length ? el("div", { class: "ac-item muted small" }, "No entity matches") : null);
    list.classList.remove("hidden");
  };
  const lookup = debounce(async () => {
    const q = input.value.trim();
    if (!q) { close(); return; }
    try {
      items = (await api(`/api/suggest?${new URLSearchParams({ q, limit: "12" })}`)).items;
      cursor = items.length ? 0 : -1;
      render();
    } catch (e) { close(); }
  }, 140);
  input.addEventListener("input", () => { picked[slot] = null; lookup(); });
  input.addEventListener("focus", () => { if (input.value && !picked[slot]) lookup(); });
  input.addEventListener("blur", () => setTimeout(close, 120));
  input.addEventListener("keydown", (e) => {
    if (list.classList.contains("hidden") || !items.length) return;
    if (e.key === "ArrowDown") { e.preventDefault(); cursor = (cursor + 1) % items.length; render(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); cursor = (cursor - 1 + items.length) % items.length; render(); }
    else if (e.key === "Enter" && cursor >= 0) { e.preventDefault(); choose(items[cursor]); }
    else if (e.key === "Escape") close();
  });
  return { set: (it) => { picked[slot] = it; input.value = it ? it.name : ""; } };
}

const acFrom = autocomplete($("#from"), "from");
const acTo = autocomplete($("#to"), "to");

async function resolve(input, slot) {
  if (picked[slot]) return picked[slot];
  const q = input.value.trim();
  if (!q) return null;
  const { items } = await api(`/api/suggest?${new URLSearchParams({ q, limit: "1" })}`);
  if (items.length) { (slot === "from" ? acFrom : acTo).set(items[0]); return items[0]; }
  toast(`No entity matches “${q}”`, true);
  return null;
}

// ------------------------------------------------------------------------------------------ search
function params() {
  const p = new URLSearchParams({ from: picked.from.id, to: picked.to.id, hops: $("#hops").value, k: $("#k").value });
  if ($("#directed").checked) p.set("directed", "1");
  if ($("#catalogue").checked) p.set("catalogue", "1");
  const hide = $("#hide-preds").value.split(/[\s,]+/).map(x => x.trim().toUpperCase()).filter(Boolean);
  if (hide.length) p.set("hide_preds", hide.join(","));
  return p;
}

async function find() {
  const a = await resolve($("#from"), "from");
  const b = await resolve($("#to"), "to");
  if (!a || !b) return;
  if (a.id === b.id) { toast("Pick two different entities"); return; }
  const p = params();
  history.replaceState(null, "", `/paths?${p}`);
  fill($("#paths"), el("div", { class: "muted small" }, "Searching…"));
  $("#paths-meta").textContent = "";
  try {
    const t0 = performance.now();
    result = await api(`/api/paths?${p}`);
    const ms = Math.round(performance.now() - t0);
    active = 0;
    renderPaths(ms);
    clientLog("paths", "find", { stats: { paths: result.paths.length, shortest: result.shortest, ms } });
  } catch (e) {
    fill($("#paths"), el("div", { class: "small", style: { color: "var(--bad)" } }, e.message));
  }
}

function renderPaths(ms) {
  const r = result;
  $("#paths-title").textContent = r.paths.length ? `${r.source.name} → ${r.target.name}` : "No connection";
  $("#paths-meta").textContent = r.paths.length ? `${r.paths.length} path${r.paths.length > 1 ? "s" : ""} · shortest ${r.shortest} hop${r.shortest > 1 ? "s" : ""} · ${ms} ms` : "";
  if (!r.paths.length) {
    fill($("#paths"), el("div", { class: "empty" }, el("p", {}, r.message),
      r.reason === "too_far" ? el("p", { class: "small" }, "Raise “max hops”.") : null,
      r.reason === "disconnected" && !$("#catalogue").checked ? el("p", { class: "small" }, "Try allowing paths “via pages & catalogue”.") : null,
      r.reason === "disconnected" && $("#directed").checked ? el("p", { class: "small" }, "Try without “follow direction”.") : null));
    gc.setData([], []);
    return;
  }
  fill($("#paths"), r.paths.map((p, i) => pathCard(p, i)));
  drawGraph();
}

function entity(n) {
  return el("div", { class: "path-node" }, el("button", { type: "button", class: "linkish ent", onclick: (e) => { e.stopPropagation(); openDrawer({ kind: "node", id: n.id }); } }, n.name),
    clsBadge(n.label), el("span", { class: "tiny muted" }, `${n.degree} rel.`));
}

function hopRow(h) {
  return el("div", { class: "path-hop", onclick: (e) => { e.stopPropagation(); gc.select({ kind: "edge", id: h.id }); openDrawer({ kind: "edge", id: h.id }); } },
    el("div", { class: "row", style: { gap: "6px" } },
      el("span", { class: "arrow" }, h.forward ? "↓" : "↑"), el("span", { class: "pred" }, h.type),
      !h.forward ? el("span", { class: "tiny muted", title: "The relation points from the next entity to the previous one" }, "reversed") : null,
      el("span", { class: "mono tiny muted" }, Number(h.confidence).toFixed(2)),
      h.parallel > 1 ? el("span", { class: "tiny muted", title: h.alternatives.map(a => a.type).join(", ") }, `+${h.parallel - 1} more`) : null),
    h.quote ? el("div", { class: "small muted quote" }, `“${h.quote}”`) : null,
    h.citation ? el("div", { class: "mono tiny muted" }, h.citation) : null);
}

function pathCard(p, i) {
  const parts = [];
  p.nodes.forEach((n, j) => { parts.push(entity(n)); if (j < p.hops.length) parts.push(hopRow(p.hops[j])); });
  return el("div", { class: "path-card" + (i === active ? " on" : ""), tabindex: "0",
    onclick: () => { active = i; document.querySelectorAll(".path-card").forEach((c, k) => c.classList.toggle("on", k === i)); highlight(); },
    onmouseenter: () => highlight(i), onmouseleave: () => highlight() },
    el("div", { class: "row small" }, el("b", {}, i === 0 ? "Shortest" : `Alternative ${i}`),
      el("span", { class: "muted" }, `${p.length} hop${p.length > 1 ? "s" : ""} · mean confidence ${p.strength.toFixed(2)}`)),
    parts);
}

// Left-to-right layers: an entity sits at its earliest position on any path.
function drawGraph() {
  const nodes = new Map();
  const edges = new Map();
  const layer = new Map();
  result.paths.forEach((p) => {
    p.nodes.forEach((n, j) => {
      if (!nodes.has(n.id)) nodes.set(n.id, { id: n.id, kind: "node", name: n.name, label: n.label, degree: Math.min(n.degree, 40), community: -1 });
      layer.set(n.id, Math.min(layer.has(n.id) ? layer.get(n.id) : 99, j));
    });
    p.hops.forEach((h) => edges.set(h.id, { id: h.id, source: h.source, target: h.target, type: h.type, confidence: h.confidence, status: "approved" }));
  });
  const last = Math.max(...result.paths.map(p => p.length));
  layer.set(result.target.id, last);
  colorMap([...new Set([...nodes.values()].map(n => n.label))]);
  gc.setData([...nodes.values()], [...edges.values()]);
  const cols = new Map();
  for (const [id, l] of layer) { if (!cols.has(l)) cols.set(l, []); cols.get(l).push(id); }
  const pos = new Map();
  for (const [l, ids] of cols) ids.forEach((id, i) => pos.set(id, { x: l * 260, y: (i - (ids.length - 1) / 2) * 110 }));
  gc.setPositions(pos);
  highlight();
}

function highlight(i = active) {
  const p = result && result.paths[i];
  if (!p) { gc.setHighlight({}); gc.setComet(null); return; }
  gc.setHighlight({ nodes: p.nodes.map(n => n.id), edges: p.hops.map(h => h.id), path: p.hops.map(h => h.id) });
  gc.setComet(p.nodes.map(n => n.id));  // drawn in the mystical style only
}

// ------------------------------------------------------------------------------------------ drawer
async function openDrawer(sel) {
  const drawer = $("#drawer");
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  const body = $("#drawer-body");
  body.replaceChildren(loadingEl("Loading provenance…"));
  try {
    const d = await api(`/api/evidence/${encodeURIComponent(sel.id)}?relations=40`);
    $("#drawer-title").textContent = d.kind === "node" ? d.name : d.type;
    fill(body,
      d.kind === "node" ? el("div", { class: "row wrap" },
        el("a", { class: "btn small", href: `/explorer?select=${encodeURIComponent(d.id)}` }, "Show in Explorer"),
        el("button", { type: "button", class: "small", onclick: () => { acFrom.set({ id: d.id, name: d.name, label: d.label }); $("#to").focus(); } }, "Start from here"),
        el("button", { type: "button", class: "small", onclick: () => { acTo.set({ id: d.id, name: d.name, label: d.label }); if (picked.from) find(); } }, "Go to here"))
        : triple(d.source_name, d.type, d.target_name),
      d.kind === "node" ? el("div", {}, clsBadge(d.label), d.aliases && d.aliases.length ? el("span", { class: "small muted" }, "  " + d.aliases.join(", ")) : null) : null,
      el("h3", {}, `Evidence (${d.evidence.length})`),
      d.evidence.length ? d.evidence.slice(0, 30).map(ev => renderEvidence(ev, d.surfaces)) : el("div", { class: "muted small" }, "No evidence recorded."));
  } catch (e) {
    body.replaceChildren(el("div", { class: "muted" }, e.message));
  }
}

function closeDrawer() {
  $("#drawer").classList.remove("open");
  $("#drawer").setAttribute("aria-hidden", "true");
}

// ------------------------------------------------------------------------------------------ wiring
$("#path-form").addEventListener("submit", (e) => { e.preventDefault(); find(); });
$("#swap").addEventListener("click", () => {
  const a = picked.from, b = picked.to, av = $("#from").value, bv = $("#to").value;
  acFrom.set(b); acTo.set(a);
  if (!b) $("#from").value = bv;
  if (!a) $("#to").value = av;
  if (picked.from && picked.to) find();
});
for (const id of ["#hops", "#k", "#directed", "#catalogue"]) $(id).addEventListener("change", () => { if (picked.from && picked.to) find(); });
$("#hide-preds").addEventListener("change", () => { if (picked.from && picked.to) find(); });
$("#fit").addEventListener("click", () => gc.fit());
$("#edge-labels").addEventListener("click", (e) => {
  const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", String(on));
  gc.setEdgeLabels(on);
});
$("#close-drawer").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });

// Deep link: /paths?from=<id>&to=<id>&hops=6&k=5&directed=1&catalogue=1&hide_preds=MENTIONS
initTopbar("paths").then(async () => {
  const qp = new URLSearchParams(location.search);
  if (qp.get("hops")) $("#hops").value = qp.get("hops");
  if (qp.get("k")) $("#k").value = qp.get("k");
  $("#directed").checked = qp.get("directed") === "1";
  $("#catalogue").checked = qp.get("catalogue") === "1";
  if (qp.get("hide_preds")) $("#hide-preds").value = qp.get("hide_preds");
  for (const [slot, ac] of [["from", acFrom], ["to", acTo]]) {
    const id = qp.get(slot);
    if (!id) continue;
    try {
      const { items } = await api(`/api/suggest?${new URLSearchParams({ q: id, limit: "1" })}`);
      if (items.length) ac.set(items[0]);
    } catch (e) { /* an unknown id simply leaves the box empty */ }
  }
  if (picked.from && picked.to) find();
  else (picked.from ? $("#to") : $("#from")).focus();
});
connectSSE($("#sse"), (ev) => { if (ev.type === "graph_changed" && picked.from && picked.to) find(); });
