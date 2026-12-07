// Collections page: create collections (named groups of sources), assign sources to them, write each one's persona
// prompt, and adjust its mystical style (backdrops, plates, epigraph, class colours) on top of the theme's mystic.json. "All collections"
// is every source, unfiltered and plain, and has no settings. See core/collection.py.
import { api, el, $, toast, connectSSE, initTopbar, collectionState, setCollection, trapErrors } from "/assets/kumo.js";

trapErrors("collections");

const PAGES_WITH_BACKDROP = [["explorer", "Explorer"], ["paths", "Paths"]];
const SECTIONS = {
  backdrops: "Backdrops", plates: "Plates", epigraph: "Epigraph", classColors: "Class colours",
};

let info = null;        // /api/collections
let theme = {};         // the theme's mystic.json
let images = [];        // /api/theme-images
let classes = [];       // entity classes, for class colours
let draft = null;       // the collection being edited
let previousId = null;  // its stored id (null for a new one)
let dirty = false;

const clone = (x) => JSON.parse(JSON.stringify(x ?? null));
const slug = (s) => String(s || "").toLowerCase().normalize("NFKD").replace(/[̀-ͯ]/g, "")
  .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64);
const csv = (s) => String(s || "").split(",").map(x => x.trim()).filter(Boolean);
const touch = () => { dirty = true; $("#save") && ($("#save").disabled = false); };

async function loadAll() {
  [info, theme, images] = await Promise.all([
    api("/api/collections"),
    api(`/api/style?collection=all`).then(r => r.theme || {}).catch(() => ({})),
    api("/api/theme-images").then(r => r.images || []).catch(() => []),
  ]);
}

function renderList() {
  const box = $("#coll-list");
  const session = info.current;
  const item = (id, title, sub, extra) => el("a", {
    class: `coll-item${draft && (draft.id === id || previousId === id) ? " active" : ""}${id === "__all" ? " all" : ""}`,
    href: `/collections?id=${encodeURIComponent(id === "__all" ? info.all : id)}`,
  }, el("strong", {}, title), el("span", { class: "muted" }, sub), extra);
  box.replaceChildren(
    ...info.collections.map(c => item(c.id, c.title, `${c.source_count} source${c.source_count === 1 ? "" : "s"}`,
      el("span", { class: "coll-tags" },
        c.id === info.default ? el("span", { class: "chip" }, "default") : null,
        c.id === session ? el("span", { class: "chip accent" }, "in use") : null,
        c.mystic === false ? el("span", { class: "chip" }, "plain") : null))),
    item("__all", "All collections", `${info.sources.length} sources, unfiltered`,
      session === info.all ? el("span", { class: "coll-tags" }, el("span", { class: "chip accent" }, "in use")) : null),
    ...(info.collections.length ? [] : [el("p", { class: "muted" }, "No collections yet: every page shows all sources.")]));
}

// ---------------------------------------------------------------------------------------------------- editor
function renderAll() {
  $("#editor").replaceChildren(el("div", { class: "panel" },
    el("div", { class: "panel-head" }, el("h2", {}, "All collections")),
    el("div", { class: "panel-body prose" },
      el("p", {}, `Every source in the workspace (${info.sources.length}), with nothing filtered out. It is shown in the plain style and has no settings.`),
      el("p", {}, info.current === info.all ? "It is the collection in use in this session."
        : el("button", { type: "button", onclick: () => use(info.all) }, "Use all collections in this session")))));
}

function renderEditor() {
  const isNew = previousId === null;
  const members = new Set(draft.sources);
  const head = el("div", { class: "panel-head" },
    el("h2", {}, isNew ? "New collection" : draft.title || draft.id), el("span", { class: "spacer" }),
    !isNew && info.current !== previousId ? el("button", { type: "button", class: "small", onclick: () => use(previousId) }, "Use in this session") : null,
    !isNew ? el("button", { type: "button", class: "small ghost coll-delete", onclick: remove }, "Delete…") : null,
    el("button", { type: "button", class: "primary", id: "save", disabled: !dirty && !isNew, onclick: save }, "Save"));

  const field = (label, input, hint) => el("label", { class: "field" }, el("span", {}, label), input, hint ? el("small", { class: "muted" }, hint) : null);
  const title = el("input", { type: "text", value: draft.title || "", oninput: (e) => {
    draft.title = e.target.value;
    if (isNew && !idInput.dataset.edited) { draft.id = slug(draft.title); idInput.value = draft.id; }
    touch();
  } });
  const idInput = el("input", { type: "text", value: draft.id || "", pattern: "[a-z0-9][a-z0-9_-]*", spellcheck: "false",
    oninput: (e) => { draft.id = e.target.value.trim(); e.target.dataset.edited = "1"; touch(); } });
  const details = el("div", { class: "panel" }, el("div", { class: "panel-head" }, el("h3", {}, "Details")),
    el("div", { class: "panel-body form-grid" },
      field("Title", title),
      field("Id", idInput, "Used in links, queries and agents (MCP: collection=…)."),
      field("Description", el("textarea", { rows: 2, oninput: (e) => { draft.description = e.target.value; touch(); } }, draft.description || "")),
      el("label", { class: "check" }, el("input", { type: "checkbox", checked: draft._default, onchange: (e) => { draft._default = e.target.checked; touch(); } }),
        " Default collection (used when a session has not chosen one)"),
      el("label", { class: "check" }, el("input", { type: "checkbox", checked: draft.mystic !== false, onchange: (e) => {
        draft.mystic = e.target.checked; touch(); renderStyleBody(); } }), " Mystical style available")));

  // sources
  const list = el("div", { class: "src-list", role: "group", "aria-label": "Sources" });
  const count = el("span", { class: "muted" });
  const filter = el("input", { type: "search", placeholder: "Filter sources…", "aria-label": "Filter sources" });
  const shown = () => info.sources.filter(s => {
    const q = filter.value.trim().toLowerCase();
    return !q || `${s.title} ${s.name} ${s.rel_path}`.toLowerCase().includes(q);
  });
  // shared reference sources (catalogue tables) serve every collection: shown, but not chosen here
  const shared = new Set(draft.shared || []);
  const own = () => info.sources.filter(s => !shared.has(s.doc_id));
  const setCount = () => { count.textContent = `${draft.sources.length} of ${own().length} selected`; };
  const drawList = () => {
    list.replaceChildren(...shown().map(s => shared.has(s.doc_id)
      ? el("label", { class: "src-row shared", title: "A shared reference source: this collection keeps the rows that touch what its own sources say." },
        el("input", { type: "checkbox", checked: true, disabled: true }),
        el("span", { class: "src-title" }, s.title, s.title !== s.name ? el("small", { class: "muted" }, ` ${s.name}`) : null),
        el("span", { class: "coll-tags" }, el("span", { class: "chip" }, "shared")))
      : el("label", { class: "src-row" },
        el("input", { type: "checkbox", checked: members.has(s.doc_id), onchange: (e) => {
          if (e.target.checked) members.add(s.doc_id); else members.delete(s.doc_id);
          draft.sources = [...members]; setCount(); touch();
        } }),
        el("span", { class: "src-title" }, s.title, s.title !== s.name ? el("small", { class: "muted" }, ` ${s.name}`) : null),
        el("span", { class: "coll-tags" }, ...s.collections.filter(c => c !== previousId).map(c => el("span", { class: "chip" }, c))))));
    setCount();
  };
  filter.addEventListener("input", drawList);
  const bulk = (on) => { shown().forEach(s => (on ? members.add(s.doc_id) : members.delete(s.doc_id))); draft.sources = [...members]; drawList(); touch(); };
  const sources = el("div", { class: "panel" },
    el("div", { class: "panel-head" }, el("h3", {}, "Sources"), count, el("span", { class: "spacer" }), filter,
      el("button", { type: "button", class: "small ghost", onclick: () => bulk(true) }, "Select shown"),
      el("button", { type: "button", class: "small ghost", onclick: () => bulk(false) }, "Clear shown")),
    el("div", { class: "panel-body" },
      el("p", { class: "muted" }, "A source can belong to several collections. Pages show only what the selected sources say, with their quotes."),
      list));
  drawList();

  const style = el("div", { class: "panel", id: "style-panel" },
    el("div", { class: "panel-head" }, el("h3", {}, "Mystical style"),
      el("span", { class: "muted" }, "Each part follows the theme until you override it for this collection.")),
    el("div", { class: "panel-body", id: "style-body" }));

  $("#editor").replaceChildren(el("div", { class: "panel coll-head" }, head), details, sources, renderPersona(), style);
  renderStyleBody();
}

// The persona ex libris: a system prompt for an agent that gives voice to the collection's primary authority, as their
// works and what was written about them preserve it, and answers from its sources through the MCP tools. Placeholders
// are filled in when it is used (core/collection.py: persona_prompt).
function renderPersona() {
  const g = draft.persona || (draft.persona = { name: "", prompt: "" });
  const preview = el("pre", { class: "persona-preview" });
  preview.hidden = true;
  const area = el("textarea", { class: "persona-prompt", rows: 16, "aria-label": "Persona prompt",
    placeholder: "A system prompt for the persona. Start from the template, then make it this authority's own.",
    oninput: (e) => { g.prompt = e.target.value; preview.hidden = true; touch(); } }, g.prompt || "");
  const name = el("input", { type: "text", value: g.name || "", placeholder: "e.g. Carl Gustav Jung",
    oninput: (e) => { g.name = e.target.value; touch(); } });
  const filled = async () => (await api("/api/persona/preview", { json: { item: itemOf(draft) } })).prompt;
  const run = (fn) => async () => { try { await fn(); } catch (e) { toast(e.message, true); } };
  const template = () => {
    if (g.prompt && !confirm("Replace the prompt with the template?")) return;
    g.prompt = info.persona_template || ""; area.value = g.prompt; preview.hidden = true; touch();
  };
  const show = run(async () => {
    if (!preview.hidden) { preview.hidden = true; return; }
    preview.textContent = await filled(); preview.hidden = false;
  });
  const copy = run(async () => {
    await navigator.clipboard.writeText(await filled());
    toast(`Copied the persona prompt of ${draft.title || draft.id}`);
  });
  const placeholders = Object.entries(info.persona_placeholders || {}).flatMap(([k, v], i) =>
    [i ? "; " : "", el("code", {}, k), ` ${v}`]);
  const field = (label, input) => el("label", { class: "field" }, el("span", {}, label), input);
  return el("div", { class: "panel" },
    el("div", { class: "panel-head" }, el("h3", {}, "Persona ex libris"),
      el("span", { class: "muted" }, "The voice of this collection's primary authority, as the books preserve it."),
      el("span", { class: "spacer" }),
      el("button", { type: "button", class: "small ghost", onclick: template }, "Start from the template"),
      el("button", { type: "button", class: "small ghost", onclick: show }, "Preview"),
      el("button", { type: "button", class: "small", onclick: copy }, "Copy prompt")),
    el("div", { class: "panel-body persona-body" },
      field("Authority", name),
      field("Prompt", area),
      el("small", { class: "muted" }, "Filled in when used: ", ...placeholders, "."),
      preview,
      el("p", { class: "muted" }, "Agents get it from the workspace's MCP server, after you save: the ", el("code", {}, "persona"),
        " prompt with this collection's id (in Claude Code ", el("code", {}, `/mcp__<server>__persona ${draft.id || "<id>"}`),
        "; in Claude Desktop, + → Add from <server>), or the ", el("code", {}, "kg_persona"), " tool. Or copy it here.")));
}

const itemOf = (d) => { const { _default, source_count, ...item } = d; return item; };

function imageSelect(value, onchange, { none = "None" } = {}) {
  const sel = el("select", { onchange: (e) => onchange(e.target.value) },
    el("option", { value: "" }, none), ...images.map(i => el("option", { value: i.src }, i.name)));
  sel.value = value || "";
  return sel;
}

// The credit and link the theme gives an image (images/credits.json), or blanks to fill in.
function creditOf(src) {
  const i = images.find(x => x.src === src) || {};
  return { credit: i.credit || "", href: i.href || "" };
}

function thumb(src) {
  return src ? el("img", { class: "coll-thumb", src, alt: "", loading: "lazy" }) : el("span", { class: "coll-thumb empty" });
}

function renderStyleBody() {
  const body = $("#style-body");
  if (!body) return;
  if (draft.mystic === false) {
    body.replaceChildren(el("p", { class: "muted" }, "The mystical style is turned off for this collection: its pages are always plain."));
    return;
  }
  const st = draft.style;
  const section = (key, build) => {
    const on = key in st;
    const content = el("div", { class: `style-sec-body${on ? "" : " inherited"}` });
    const fill = () => content.replaceChildren(...[build(on ? st[key] : theme[key], on)].flat());
    const toggle = el("input", { type: "checkbox", checked: on, onchange: (e) => {
      if (e.target.checked) st[key] = clone(theme[key]) ?? (key === "plates" ? [] : {}); else delete st[key];
      touch(); renderStyleBody();
    } });
    fill();
    return el("fieldset", { class: "style-sec" },
      el("legend", {}, SECTIONS[key], " ", el("label", { class: "check small" }, toggle, " override")), content);
  };

  const backdrops = section("backdrops", (val, on) => PAGES_WITH_BACKDROP.map(([page, label]) => {
    const b = (val || {})[page] || {};
    const set = (patch) => {
      st.backdrops = st.backdrops || {};
      const next = { ...(st.backdrops[page] || {}), ...patch };
      if ("src" in patch) Object.assign(next, creditOf(patch.src));  // a credit belongs to its image
      if (!next.src) delete st.backdrops[page]; else st.backdrops[page] = next;
      touch(); renderStyleBody();
    };
    return el("div", { class: "style-row" }, thumb(b.src),
      el("div", { class: "style-fields" },
        el("strong", {}, label),
        el("div", { class: "row" }, imageSelect(b.src, (src) => set({ src })),
          el("label", { class: "inline" }, "Opacity ", el("input", { type: "range", min: 0.04, max: 0.4, step: 0.01, value: b.opacity ?? 0.16,
            disabled: !b.src, onchange: (e) => set({ opacity: Number(e.target.value) }) }))),
        el("input", { type: "text", placeholder: "Credit: artist, title (year)", value: b.credit || "", disabled: !b.src,
          onchange: (e) => set({ credit: e.target.value }) }),
        el("input", { type: "text", inputmode: "url", placeholder: "Link to the image's page", value: b.href || "", disabled: !b.src,
          onchange: (e) => set({ href: e.target.value }) }),
        el("small", { class: "muted" }, "Backdrops should be light lines on black (see the theme's image script).")));
  }).map(x => (st.backdrops ? x : disable(x))));

  const plates = section("plates", (val, on) => {
    const rows = (val || []).map((p, i) => {
      const set = (patch) => {
        st.plates[i] = { ...st.plates[i], ...patch, ...("src" in patch ? creditOf(patch.src) : {}) };
        touch(); if ("src" in patch) renderStyleBody();
      };
      return el("div", { class: "style-row" }, thumb(p.src),
        el("div", { class: "style-fields" },
          el("input", { type: "text", placeholder: "Entity names, comma-separated", value: (p.names || []).join(", "),
            onchange: (e) => set({ names: csv(e.target.value) }) }),
          imageSelect(p.src, (src) => set({ src })),
          el("input", { type: "text", placeholder: "Credit", value: p.credit || "", onchange: (e) => set({ credit: e.target.value }) }),
          el("input", { type: "text", inputmode: "url", placeholder: "Link", value: p.href || "", onchange: (e) => set({ href: e.target.value }) })),
        el("button", { type: "button", class: "small ghost", "aria-label": "Remove plate", onclick: () => { st.plates.splice(i, 1); touch(); renderStyleBody(); } }, "✕"));
    });
    return [el("p", { class: "muted" }, "A plate is shown at the top of an entity's panel in the Explorer."), ...rows,
      el("button", { type: "button", class: "small", onclick: () => { st.plates.push({ names: [], src: "" }); touch(); renderStyleBody(); } }, "Add plate")]
      .map(x => (st.plates ? x : disable(x)));
  });

  const epigraph = section("epigraph", (val) => {
    const e = val || {};
    const set = (patch) => { st.epigraph = { ...st.epigraph, ...patch }; touch(); };
    return [
      el("label", { class: "field" }, el("span", {}, "Quotes about these entities"),
        el("input", { type: "text", value: (e.names || []).join(", "), placeholder: "Any entity", onchange: (ev) => set({ names: csv(ev.target.value) }) })),
      el("label", { class: "field" }, el("span", {}, "…or using these relations"),
        el("input", { type: "text", value: (e.predicates || []).join(", "), placeholder: "e.g. AFFIRMS", onchange: (ev) => set({ predicates: csv(ev.target.value) }) })),
      el("div", { class: "row" },
        el("label", { class: "inline" }, "Length ", el("input", { type: "number", min: 20, max: 400, value: e.min ?? 60, onchange: (ev) => set({ min: Number(ev.target.value) }) }),
          " – ", el("input", { type: "number", min: 40, max: 600, value: e.max ?? 200, onchange: (ev) => set({ max: Number(ev.target.value) }) }), " characters"),
        el("label", { class: "inline" }, "Change every ", el("input", { type: "number", min: 5, max: 600, value: e.every ?? 30, onchange: (ev) => set({ every: Number(ev.target.value) }) }), " s")),
      el("small", { class: "muted" }, "Quotes always come from this collection's own sources."),
    ].map(x => (st.epigraph ? x : disable(x)));
  });

  const colours = section("classColors", (val) => el("div", { class: "colour-grid" }, ...classes.map(c => {
    const v = (val || {})[c] || "";
    return el("label", { class: "colour" },
      el("input", { type: "color", value: /^#[0-9a-f]{6}$/i.test(v) ? v : "#888888", disabled: !st.classColors,
        onchange: (e) => { st.classColors = { ...st.classColors, [c]: e.target.value }; touch(); } }),
      el("span", {}, c), v ? null : el("small", { class: "muted" }, " (palette)"));
  })));

  body.replaceChildren(backdrops, plates, epigraph, colours);
}

// Inherited sections are shown read-only.
function disable(node) {
  if (node instanceof Element) node.querySelectorAll("input, select, button, textarea").forEach(x => { x.disabled = true; });
  if (node instanceof HTMLInputElement || node instanceof HTMLSelectElement || node instanceof HTMLButtonElement) node.disabled = true;
  return node;
}

// ---------------------------------------------------------------------------------------------------- actions
function edit(id) {
  const c = info.collections.find(x => x.id === id);
  if (c) {
    draft = { ...clone(c), style: clone(c.style) || {}, _default: info.default === c.id };
    previousId = c.id;
  } else {
    draft = { id: "", title: "", description: "", sources: [], mystic: true, style: {}, _default: false };
    previousId = null;
  }
  dirty = false;
  renderList();
  renderEditor();
}

async function save() {
  if (!draft.id) return toast("Give the collection an id", true);
  const item = itemOf(draft);
  const { _default } = draft;
  try {
    const r = await api("/api/collections/save", { json: { item, previous_id: previousId, make_default: _default } });
    const renamedInUse = previousId && collectionState.id === previousId && r.collection.id !== previousId;
    toast(`Saved ${r.collection.title}`);
    if (renamedInUse) return setCollection(r.collection.id);
    if (previousId === null || r.collection.id !== previousId) history.replaceState(null, "", `/collections?id=${encodeURIComponent(r.collection.id)}`);
    await loadAll();
    edit(r.collection.id);
    if (r.collection.id === info.current) toast("Saved. Other open pages show the change when reloaded.");
  } catch (e) { toast(e.message, true); }
}

async function remove() {
  if (!confirm(`Delete the collection “${draft.title || draft.id}”? Its sources stay in the workspace.`)) return;
  try {
    await api("/api/collections/delete", { json: { id: previousId } });
    if (collectionState.id === previousId) return setCollection(null);
    history.replaceState(null, "", "/collections");
    await loadAll();
    route();
  } catch (e) { toast(e.message, true); }
}

function use(id) {
  setCollection(id);
}

function route() {
  const want = new URLSearchParams(location.search).get("id") || info.current;
  if (want === info.all) { draft = null; previousId = info.all; renderList(); return renderAll(); }
  edit(info.collections.some(c => c.id === want) ? want : (info.collections[0] || {}).id);
}

window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
$("#new-coll").addEventListener("click", () => { history.replaceState(null, "", "/collections"); edit(null); });

initTopbar("collections").then(async (st) => {
  classes = ((st && st.classes) || []).map(c => (typeof c === "string" ? c : c.name)).filter(Boolean);
  await loadAll();
  route();
  connectSSE($("#sse"), (ev) => { if (ev.type === "collections_changed" && !dirty) loadAll().then(renderList); });
});
