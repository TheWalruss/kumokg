// Mystical style, page side: hook a GraphCanvas to the style switch (kumo.js) and show an epigraph.
//
// The epigraph is a short verbatim quote from the graph's own evidence (/api/epigraph), with its source and page, so
// nothing on screen is decoration without a citation. The theme's mystic.json chooses where quotes come from:
//   "epigraph": {"names": ["Emerald Tablet", "All"], "predicates": ["AFFIRMS"], "min": 60, "max": 200, "every": 30}
// Clicking it selects the relation the quote is evidence for.
import { api, el, isMystic, styleState, mysticConfig, REDUCED_MOTION } from "/assets/kumo.js";

// Apply the current style to `gc` now, and again whenever it changes. `after` runs after each change (recolour, legend).
export function bindStyle(gc, after = () => {}) {
  const apply = () => { gc.setStyle(isMystic(), styleState.cfg || {}); after(); };
  window.addEventListener("kumo-style", apply);
  mysticConfig().then(apply);
  apply();
}

// An epigraph over the canvas, shown in the mystical style only. Returns { hide(bool) }.
export function mountEpigraph(stage, { onPick = () => {} } = {}) {
  const box = el("figure", { class: "epigraph", hidden: true, "aria-live": "polite" });
  stage.append(box);
  let n = Math.floor(Math.random() * 1000), timer = null, current = null, suppressed = false;

  async function show() {
    const cfg = (styleState.cfg && styleState.cfg.epigraph) || {};
    const p = new URLSearchParams({ n: String(n++), min: String(cfg.min || 60), max: String(cfg.max || 200) });
    if (cfg.names) p.set("names", cfg.names.join("|"));
    if (cfg.predicates) p.set("predicates", cfg.predicates.join(","));
    let ep = null;
    try { ep = (await api(`/api/epigraph?${p}`)).epigraph; } catch { ep = null; }
    if (!ep) { box.hidden = true; return; }
    current = ep;
    box.classList.remove("in");
    box.replaceChildren(
      el("blockquote", { title: `Evidence for: ${ep.source_name_entity} ${ep.type} ${ep.target_name}. Click to open it.` }, `“${ep.quote}”`),
      el("figcaption", {}, `${ep.source_name}${ep.page_no ? `, p. ${ep.page_no}` : ""}`));
    box.hidden = suppressed || !isMystic();
    requestAnimationFrame(() => box.classList.add("in"));
  }

  function schedule() {
    clearInterval(timer);
    timer = null;
    if (!isMystic()) { box.hidden = true; return; }
    show();
    const every = ((styleState.cfg && styleState.cfg.epigraph && styleState.cfg.epigraph.every) || 30) * 1000;
    if (!REDUCED_MOTION) timer = setInterval(show, every);
  }

  box.addEventListener("click", () => { if (current) onPick(current); });
  window.addEventListener("kumo-style", schedule);
  mysticConfig().then(schedule);
  return { hide(on) { suppressed = !!on; box.hidden = suppressed || !isMystic() || !current; } };
}
