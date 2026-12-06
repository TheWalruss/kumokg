// KumoKG Studio shared module: API + SSE helpers, DOM builder, class palette, evidence renderer, popovers, telemetry.

// The collection (a named group of sources, core/collection.py) every page is narrowed to. It lasts for the browser
// session (sessionStorage) across pages and queries until the reader picks another; ?collection= in a URL sets it.
// null means the workspace's default collection; "all" means every source, unfiltered.
const COLLECTION_KEY = "kumokg.collection";
function initialCollection() {
  const q = new URLSearchParams(location.search).get("collection");
  try {
    if (q) sessionStorage.setItem(COLLECTION_KEY, q);
    return q || sessionStorage.getItem(COLLECTION_KEY) || null;
  } catch { return q || null; }
}
export const collectionState = { id: initialCollection(), info: null };

// Switch collection and reload the page, so everything on it is narrowed the same way.
export function setCollection(id) {
  try { if (id) sessionStorage.setItem(COLLECTION_KEY, id); else sessionStorage.removeItem(COLLECTION_KEY); } catch { /* private mode */ }
  const u = new URL(location.href);
  u.searchParams.delete("collection");
  location.replace(u.toString());
}

function withCollection(path) {
  if (!collectionState.id || !path.startsWith("/api/") || /[?&]collection=/.test(path)) return path;
  return path + (path.includes("?") ? "&" : "?") + "collection=" + encodeURIComponent(collectionState.id);
}

export async function api(path, opts = {}) {
  path = withCollection(path);
  const init = { headers: { "Accept": "application/json" }, ...opts };
  if (opts.json !== undefined) {
    init.method = init.method || "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.json);
    delete init.json;
  }
  const res = await fetch(path, init);
  let data;
  try { data = await res.json(); } catch { data = { ok: false, error: `HTTP ${res.status}` }; }
  if (!res.ok || data.ok === false) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.data = data;
    err.status = res.status;
    throw err;
  }
  return data;
}

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "style" && typeof v === "object") {
      for (const [sk, sv] of Object.entries(v)) {
        if (sk.startsWith("--")) node.style.setProperty(sk, sv);
        else node.style[sk] = sv;
      }
    } else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else if (k === "html") node.innerHTML = v;
    else if (v === true) node.setAttribute(k, "");
    else node.setAttribute(k, v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === undefined || c === null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function toast(msg, bad = false, ms = 2800) {
  const t = el("div", { class: "toast" + (bad ? " bad" : ""), role: "status" }, msg);
  document.body.append(t);
  setTimeout(() => t.remove(), ms);
}

export function debounce(fn, ms = 200) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

// ------------------------------------------------------------------------------------------ display style
// "plain" (the default) or "mystic": a night sky with glowing nodes, golden threads, astrolabe rings, glyphs and an
// epigraph (assets/studio/mystic.js). Both show the same information; only the drawing differs. The choice comes from
// ?style=, then the reader's last choice (localStorage), then the theme's `--style-default: mystic`. Snapshots
// (?snapshot) are plain unless ?style= says otherwise. The theme's mystic.json adds glyphs, class colours and the
// epigraph's sources.
const STYLE_KEY = "kumokg.style";
export const REDUCED_MOTION = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
export const styleState = { mode: "plain", cfg: null, locked: collectionState.id === "all" };

function initialStyle() {
  const q = new URLSearchParams(location.search);
  if (styleState.locked) return "plain";
  if (["mystic", "plain"].includes(q.get("style"))) return q.get("style");
  if (q.has("snapshot")) return "plain";
  try { const s = localStorage.getItem(STYLE_KEY); if (s === "mystic" || s === "plain") return s; } catch { /* private mode */ }
  return getComputedStyle(document.documentElement).getPropertyValue("--style-default").trim() === "mystic" ? "mystic" : "plain";
}
styleState.mode = initialStyle();
document.documentElement.dataset.style = styleState.mode;

export const isMystic = () => styleState.mode === "mystic";

export function setStyleMode(mode, { save = true } = {}) {
  styleState.mode = mode === "mystic" && !styleState.locked ? "mystic" : "plain";
  document.documentElement.dataset.style = styleState.mode;
  if (save) try { localStorage.setItem(STYLE_KEY, styleState.mode); } catch { /* private mode */ }
  refreshPalette();
  document.querySelectorAll(".style-toggle").forEach(syncToggle);
  window.dispatchEvent(new CustomEvent("kumo-style", { detail: styleState }));
}

function syncToggle(b) {
  const on = isMystic();
  b.setAttribute("aria-pressed", String(on));
  b.textContent = on ? "☉ Mystical" : "Plain";
  b.title = on ? "Mystical display: click for the plain, scholarly display" : "Plain display: click for the mystical display";
}

// The mystical style's settings ({glyphs, classColors, threads, epigraph, backdrops, plates}) for the current
// collection: the theme's mystic.json with the collection's own choices on top (/api/style), loaded once. A collection
// can turn the style off, and "all" is always plain; then the style is locked to plain and the toggle hidden.
let cfgPromise = null;
export function mysticConfig() {
  if (!cfgPromise) {
    cfgPromise = api("/api/style").catch(() => null)
      .then(r => {
        styleState.cfg = (r && r.style) || {};
        if (r && r.enabled === false) {
          styleState.locked = true;
          if (styleState.mode !== "plain") setStyleMode("plain", { save: false });
        }
        document.querySelectorAll(".style-toggle").forEach(b => { b.hidden = styleState.locked; });
        refreshPalette();
        return styleState.cfg;
      });
  }
  return cfgPromise;
}

// A small ouroboros (mystical) or plain text, for "loading" states.
export function loadingEl(text = "Loading…") {
  if (!isMystic()) return el("div", { class: "muted" }, text);
  const svg = `<svg class="ouroboros" viewBox="0 0 48 48" aria-hidden="true"><circle cx="24" cy="24" r="15" fill="none"
    stroke="currentColor" stroke-width="2.4" stroke-dasharray="80 14" stroke-linecap="round"/><path d="M33.5 12.6 l5.2 -1.2
    -1.4 5.3 z" fill="currentColor"/><circle cx="24" cy="24" r="10" fill="none" stroke="currentColor" stroke-width=".6"
    stroke-dasharray="1 3" opacity=".7"/></svg>`;
  return el("div", { class: "loading-mystic", role: "status" }, el("span", { html: svg }), el("span", { class: "muted" }, text));
}

// ------------------------------------------------------------------------------------------ class palette
// A theme can replace it with a comma-separated --class-palette custom property (and, for the mystical style, with
// --class-palette under html[data-style="mystic"], or per class with mystic.json's classColors).
const DEFAULT_PALETTE = ["#4c7be0", "#2f9e6e", "#d0574d", "#c2902a", "#8a63d2",
  "#1f9bb0", "#c45391", "#6f7d8f", "#7f9a2a", "#d07a2c", "#4f93c9", "#9b6a4a"];
function readPalette() {
  const p = (getComputedStyle(document.documentElement).getPropertyValue("--class-palette") || "")
    .split(",").map((c) => c.trim()).filter(Boolean);
  return p.length >= 4 ? p : DEFAULT_PALETTE;
}
export let PALETTE = readPalette();
const classIndex = new Map();
let classOverride = {};
function refreshPalette() {
  PALETTE = readPalette();
  classOverride = (isMystic() && styleState.cfg && styleState.cfg.classColors) || {};
}

export function setClasses(names) {
  [...new Set(names)].sort().forEach((n) => { if (!classIndex.has(n)) classIndex.set(n, classIndex.size); });
}

export function classColor(name) {
  if (classOverride[name]) return classOverride[name];
  if (!classIndex.has(name)) classIndex.set(name, classIndex.size);
  return PALETTE[classIndex.get(name) % PALETTE.length];
}

export function clsBadge(name) {
  return el("span", { class: "cls", style: { "--c": classColor(name) }, title: `class ${name}` }, name);
}

export function colorMap(keys) {
  setClasses(keys);
  return new Map([...keys].map(k => [k, classColor(k)]));
}

export function fmtPct(v) { return v === null || v === undefined ? "–" : `${Number(v).toFixed(v >= 99.95 || v === 0 ? 0 : 1)}%`; }

export function shortDoc(name, max = 22) {
  if (!name || name.length <= max) return name || "";
  const dot = name.lastIndexOf(".");
  const ext = dot > 0 ? name.slice(dot + 1) : "";
  return name.slice(0, Math.max(6, max - ext.length - 2)).trimEnd() + "…" + ext;
}

export function triple(src, pred, tgt, srcLabel, tgtLabel) {
  const ent = (name, label) => label ? el("span", { class: "row", style: { gap: "5px" } }, el("span", { class: "ent" }, name), clsBadge(label)) : el("span", { class: "ent" }, name);
  return el("div", { class: "triple" }, ent(src, srcLabel), el("span", { class: "arrow" }, "→"), el("span", { class: "pred" }, pred),
    el("span", { class: "arrow" }, "→"), ent(tgt, tgtLabel));
}

// ------------------------------------------------------------------------------------------ reason tags
const TAG_RULES = [
  [/conflict resolved/i, "Conflict resolved", "ok"],
  [/functional/i, "Functional conflict", "warn"],
  [/relation grammar|unknown class|not defined on/i, "Schema extension", "violet"],
  [/fuzzy|soft/i, "Fuzzy quote", "warn"],
  [/visual/i, "Visual check", "accent"],
  [/confidence ([\d.]+)/i, (m) => `Low confidence ${m[1]}`, "neutral"],
  [/entity resolution/i, "Ambiguous entity", "warn"],
  [/calibration: rejected/i, "Previously rejected", "bad"],
  [/direction flipped/i, "Auto-flipped", "accent"],
  [/some evidence dropped/i, "Partial evidence", "neutral"],
  [/self-loop/i, "Self-loop", "warn"],
  [/not found|ungrounded|no evidence|pronoun/i, "Ungrounded", "bad"],
  [/defined .* -> .*; direction looks reversed/i, "Reversed direction", "warn"],
];

export function reasonTag(reason) {
  for (const [rx, label, cls] of TAG_RULES) {
    const m = reason.match(rx);
    if (m) return el("span", { class: `tag ${cls}`, title: reason }, typeof label === "function" ? label(m) : label);
  }
  return el("span", { class: "tag neutral", title: reason }, reason.length > 28 ? reason.slice(0, 26) + "…" : reason);
}

export function reasonTags(reasons) {
  const seen = new Set();
  return reasons.map(reasonTag).filter(t => { const k = t.textContent; if (seen.has(k)) return false; seen.add(k); return true; });
}

// ------------------------------------------------------------------------------------------ quote formatting
const escRx = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// Display-only formatting: collapse whitespace and turn Gutenberg "* * * *" runs into a quiet divider.
// The stored quote is never modified.
export function prettyText(text, surfaces = null) {
  const flat = (text || "").replace(/\s+/g, " ");
  const out = [];
  const parts = flat.split(/((?:\*\s*){3,})/);
  for (const part of parts) {
    if (/^(?:\*\s*){3,}$/.test(part)) { out.push(el("span", { class: "divider", "aria-label": "section break" }, "⁂")); continue; }
    out.push(...highlightEntities(part, surfaces));
  }
  return out;
}

export function highlightEntities(text, surfaces) {
  if (!surfaces || !text) return [text];
  const forms = [];
  for (const s of surfaces.source || []) forms.push([s, "ent-s"]);
  for (const t of surfaces.target || []) forms.push([t, "ent-o"]);
  if (!forms.length) return [text];
  forms.sort((a, b) => b[0].length - a[0].length);
  const rx = new RegExp(`(?<![A-Za-z0-9])(${forms.map(f => escRx(f[0]).replace(/\s+/g, "\\s+")).join("|")})(?![A-Za-z0-9])`, "gi");
  const lower = new Map(forms.map(([f, c]) => [f.toLowerCase().replace(/\s+/g, " "), c]));
  const out = [];
  let last = 0;
  for (const m of text.matchAll(rx)) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const cls = lower.get(m[0].toLowerCase().replace(/\s+/g, " ")) || "ent-s";
    out.push(el("span", { class: cls, title: cls === "ent-s" ? "subject" : "object" }, m[0]));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const KIND_LABEL = { text: "TEXT", table: "TABLE", json: "JSON", notebook: "NOTEBOOK", image: "IMAGE", web: "WEB" };

function checkChip(check) {
  if (!check) return null;
  const cls = { verified: "ok", soft_verified: "warn", needs_visual: "accent", rejected: "bad" }[check.status] || "";
  return el("span", { class: `chip ${cls}`, title: check.detail || "" }, check.status.replace("_", " "));
}

export function renderEvidence(ev, surfaces = null) {
  const head = el("div", { class: "ev-head" },
    el("span", { class: "chip" }, KIND_LABEL[ev.kind] || ev.kind),
    el("span", { title: ev.source_name || ev.doc_id }, shortDoc(ev.source_name || ev.doc_id, 30)),
    ev.page_no ? el("span", { class: "chip" }, `p. ${ev.page_no}`) : null,
    ev.chunk_id ? el("button", { class: "copy", title: `chunk ${ev.chunk_id} — click to copy`, onclick: () => copy(ev.chunk_id) }, "id") : null,
    ev.citation && ev.kind !== "text" ? el("span", { class: "muted small mono" }, ev.citation) : null,
    el("span", { class: "spacer" }), checkChip(ev.check));
  const body = el("div", { class: "ev-body" });
  if (ev.kind === "text" || ev.kind === "web") {
    if (ev.context) {
      body.append(el("div", { class: "quote" }, ev.context.before ? ["…", prettyText(ev.context.before, surfaces)] : "",
        el("mark", {}, prettyText(ev.context.match, surfaces)), ev.context.after ? [prettyText(ev.context.after, surfaces), "…"] : ""));
    } else {
      body.append(el("div", { class: "quote" }, el("mark", {}, prettyText(ev.verbatim_quote, surfaces))));
    }
    if (ev.url) body.append(el("div", { class: "muted small mono", style: { marginTop: "6px" } }, ev.url));
  } else if (ev.kind === "table") {
    body.append(el("div", { class: "pointer", style: { marginBottom: "8px" } },
      el("span", {}, ev.sheet_or_table), el("i", {}, "row"), el("span", {}, ev.row_index), el("i", {}, "col"), el("span", {}, ev.column_name)));
    if (ev.row) {
      const tbl = el("table", { class: "grid-cells" },
        el("tr", {}, ev.row.columns.map(c => el("th", {}, c))),
        el("tr", {}, ev.row.values.map((v, i) => el("td", { class: ev.row.columns[i] === ev.column_name ? "hit" : "" }, v.length > 60 ? v.slice(0, 60) + "…" : v))));
      body.append(el("div", { class: "scroll-x" }, tbl));
    } else {
      body.append(el("div", {}, el("mark", {}, String(ev.cell_value))));
    }
  } else if (ev.kind === "json") {
    const parts = (ev.path || ev.json_pointer.split("/").slice(1));
    body.append(el("div", { class: "pointer", style: { marginBottom: "8px" } }, el("i", {}, "$"),
      parts.map((p, i) => [el("span", {}, decodeURIComponent(p)), i < parts.length - 1 ? el("i", {}, "/") : null])));
    body.append(el("div", { class: "row" }, el("span", { class: "muted small" }, "value"), el("mark", { class: "mono" }, JSON.stringify(ev.raw_value))));
    if (ev.parent) body.append(el("pre", { class: "code", style: { marginTop: "8px" } }, ev.parent));
  } else if (ev.kind === "notebook") {
    body.append(el("div", { class: "pointer", style: { marginBottom: "8px" } }, el("span", {}, `cell ${ev.cell_index}`),
      el("span", {}, ev.cell_type), el("span", {}, `lines ${ev.line_span[0]}–${ev.line_span[1]}`)));
    if (ev.cell_source) {
      const lines = ev.cell_source.split("\n");
      const pre = el("pre", { class: "code" });
      lines.forEach((ln, i) => {
        const n = i + 1;
        const hit = n >= ev.line_span[0] && n <= ev.line_span[1];
        pre.append(hit ? el("span", { class: "hl" }, ln) : ln, i < lines.length - 1 ? "\n" : "");
      });
      body.append(pre);
    } else {
      body.append(el("div", { class: "quote" }, el("mark", {}, ev.verbatim_quote)));
    }
  } else if (ev.kind === "image") {
    const url = ev.media_url || `/media/${ev.image_path}`;
    const box = el("div", { class: "thumb" }, el("img", { src: url, alt: ev.element_description, loading: "lazy" }));
    if (ev.bbox_norm) {
      const [x0, y0, x1, y1] = ev.bbox_norm;
      box.append(el("div", { class: "bbox", style: { left: `${x0 * 100}%`, top: `${y0 * 100}%`, width: `${(x1 - x0) * 100}%`, height: `${(y1 - y0) * 100}%` } }));
    }
    body.append(box, el("div", { style: { marginTop: "6px" } }, el("span", { class: "muted small" }, "element: "), ev.element_description));
  }
  return el("div", { class: "ev" }, head, body);
}

export function copy(text) {
  try {
    navigator.clipboard.writeText(text).then(() => toast(`Copied ${text}`), () => toast(text));
  } catch {
    toast(text);
  }
}

// ------------------------------------------------------------------------------------------ popover
let openPop = null;

export function closePopover() {
  if (openPop) { openPop.remove(); openPop = null; }
}

export function popover(anchor, content, { align = "start" } = {}) {
  closePopover();
  const pop = el("div", { class: "popover", role: "dialog" }, content);
  document.body.append(pop);
  const r = anchor.getBoundingClientRect();
  const w = pop.offsetWidth;
  let left = align === "end" ? r.right - w : r.left;
  left = Math.max(12, Math.min(left, window.innerWidth - w - 12));
  pop.style.left = `${left}px`;
  pop.style.top = `${r.bottom + 8}px`;
  openPop = pop;
  setTimeout(() => {
    const away = (e) => {
      if (!pop.contains(e.target) && !anchor.contains(e.target)) { closePopover(); document.removeEventListener("mousedown", away); }
    };
    document.addEventListener("mousedown", away);
  }, 0);
  return pop;
}

document.addEventListener("keydown", (e) => { if (e.key === "Escape") closePopover(); });

// ------------------------------------------------------------------------------------------ SSE + topbar
export function connectSSE(badge, onEvent) {
  let es;
  let retry = 1000;
  const set = (state, text) => {
    if (!badge) return;
    badge.className = `badge ${state}`;
    badge.replaceChildren(el("span", { class: "dot" }), text);
  };
  const open = () => {
    es = new EventSource("/api/events");
    es.addEventListener("hello", () => { retry = 1000; set("live", "Live"); });
    const handler = (e) => {
      let data = {};
      try { data = JSON.parse(e.data); } catch { /* keep-alive comment */ }
      set("live flash", "Live · updated");
      setTimeout(() => badge && badge.classList.remove("flash"), 900);
      onEvent && onEvent(data);
    };
    ["graph_changed", "gate1_approved", "collections_changed", "message"].forEach(t => es.addEventListener(t, handler));
    es.onerror = () => {
      set("down", "Reconnecting…");
      es.close();
      setTimeout(open, retry);
      retry = Math.min(retry * 2, 15000);
    };
  };
  if (new URLSearchParams(location.search).has("snapshot")) {
    set("", "Snapshot");  // static capture mode (headless screenshots): no long-lived stream
    return () => {};
  }
  set("", "Connecting…");
  open();
  return () => es && es.close();
}

// The collection picker in the top bar, with a link to configure the chosen collection.
async function mountCollectionPicker(bar) {
  const nav = bar.querySelector(".nav");
  if (nav && !nav.querySelector('[data-page="collections"]')) {
    nav.append(el("a", { href: "/collections", "data-page": "collections" }, "Collections"));
  }
  let info;
  try { info = await api("/api/collections"); } catch { return; }
  collectionState.info = info;
  if (info.stale) { setCollection(null); return; }
  if (!info.collections.length) return;  // a workspace without collections: nothing to choose
  const sel = el("select", { class: "collection-picker", "aria-label": "Collection", title: "Collection: the sources every page is narrowed to" },
    ...info.collections.map(c => el("option", { value: c.id }, `${c.title} (${c.source_count})`)),
    el("option", { value: info.all }, `All collections (${info.sources.length})`));
  sel.value = info.current;
  sel.addEventListener("change", () => setCollection(sel.value));
  const cfg = el("a", { class: "collection-config", href: `/collections?id=${encodeURIComponent(info.current)}`,
    title: "Configure this collection: its sources and its mystical style", "aria-label": "Configure collection" }, "⚙");
  cfg.hidden = info.current === info.all;
  const box = el("span", { class: "collection-box" }, sel, cfg);
  const chip = bar.querySelector("#ws-chip");
  if (chip) chip.after(box); else bar.append(box);
}

export async function initTopbar(active) {
  document.querySelectorAll(".nav a").forEach(a => a.classList.toggle("active", a.dataset.page === active));
  const bar = document.querySelector(".topbar");
  if (bar && !bar.querySelector(".style-toggle")) {
    const b = el("button", { type: "button", class: "style-toggle", onclick: () => setStyleMode(isMystic() ? "plain" : "mystic") });
    syncToggle(b);
    b.hidden = styleState.locked;
    const pill = bar.querySelector("#health-pill");
    if (pill) bar.insertBefore(b, pill); else bar.append(b);
  }
  if (bar && !bar.querySelector(".collection-box")) await mountCollectionPicker(bar);
  bar && bar.querySelectorAll('.nav a[data-page="collections"]').forEach(a => a.classList.toggle("active", active === "collections"));
  mysticConfig().then(() => { if (isMystic()) window.dispatchEvent(new CustomEvent("kumo-style", { detail: styleState })); });
  try {
    const st = await api("/api/status");
    const chip = document.getElementById("ws-chip");
    if (chip) {
      chip.textContent = st.workspace_name || st.workspace;
      chip.title = `${st.workspace}\nphase ${st.phase} · ${st.mode} / ${st.tier}`;
    }
    setClasses(st.classes || []);
    return st;
  } catch (e) {
    return null;
  }
}

// ------------------------------------------------------------------------------------------ telemetry (local only)
export function clientLog(page, event, extra = {}) {
  try {
    fetch("/api/client-log", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page, event, level: extra.level || "info", ...extra }) }).catch(() => {});
  } catch { /* never let telemetry break the page */ }
}

export function trapErrors(page) {
  window.addEventListener("error", (e) => clientLog(page, "error", { level: "error", message: String(e.message), stack: e.error && e.error.stack }));
  window.addEventListener("unhandledrejection", (e) => clientLog(page, "error", { level: "error", message: String(e.reason && e.reason.message || e.reason), stack: e.reason && e.reason.stack }));
}
