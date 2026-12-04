// KumoKG Explorer renderer: zero-dependency Canvas 2D graph engine.
// Curved quadratic edges with end arrowheads, collision-free pill labels, label-aware force physics (grid-bucketed),
// cluster super-nodes with class-composition rings, aggregated links, viewport culling and a label budget,
// ego-graph focus, Force / Radial / Clusters layouts with animated transitions, HiDPI, pan / zoom / drag.
// The geometry helpers are pure and exported so they can be unit-tested without a browser.

const GOLDEN = Math.PI * (3 - Math.sqrt(5));

export function rectsOverlap(a, b, pad = 0) {
  return a.x < b.x + b.w + pad && b.x < a.x + a.w + pad && a.y < b.y + b.h + pad && b.y < a.y + a.h + pad;
}

export function countOverlaps(rects, pad = 0) {
  let n = 0;
  for (let i = 0; i < rects.length; i++) for (let j = i + 1; j < rects.length; j++) if (rectsOverlap(rects[i], rects[j], pad)) n++;
  return n;
}

// Greedy, priority-ordered label placement. Each item: {id, w, h, priority, anchors: [{x, y}, ...]} (top-left corners
// in preference order). Placed labels never overlap each other (with `pad`); obstacles (node discs) are avoided when an
// anchor allows it. Returns the placed rectangles.
export function placeLabels(items, obstacles = [], pad = 2) {
  const cell = 64;
  const grid = new Map();
  const ogrid = new Map();
  const keys = (r) => {
    const out = [];
    for (let gx = Math.floor(r.x / cell); gx <= Math.floor((r.x + r.w) / cell); gx++)
      for (let gy = Math.floor(r.y / cell); gy <= Math.floor((r.y + r.h) / cell); gy++) out.push(gx + "," + gy);
    return out;
  };
  for (const o of obstacles) for (const k of keys(o)) { if (!ogrid.has(k)) ogrid.set(k, []); ogrid.get(k).push(o); }
  const hits = (g, r, p, own) => {
    for (const k of keys(r)) {
      const lst = g.get(k);
      if (lst) for (const o of lst) if (o.id !== own && rectsOverlap(r, o, p)) return true;
    }
    return false;
  };
  const placed = [];
  const order = [...items].sort((a, b) => b.priority - a.priority || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  for (const it of order) {
    let chosen = null;
    let fallback = null;
    for (const a of it.anchors) {
      const r = { id: it.id, x: a.x, y: a.y, w: it.w, h: it.h };
      if (hits(grid, r, pad, null)) continue;
      if (!hits(ogrid, r, 0, it.owner || it.id)) { chosen = r; break; }
      if (!fallback) fallback = r;
    }
    const r = chosen || fallback;
    if (!r) continue;
    placed.push(r);
    for (const k of keys(r)) { if (!grid.has(k)) grid.set(k, []); grid.get(k).push(r); }
  }
  return placed;
}

// Concentric rings around `centerId` by BFS distance; rings grow so neighbours keep >= `spacing` px apart.
export function radialLayout(nodes, edges, centerId, gap = 150, spacing = 120) {
  const adj = new Map(nodes.map(n => [n.id, []]));
  for (const e of edges) if (adj.has(e.source) && adj.has(e.target)) { adj.get(e.source).push(e.target); adj.get(e.target).push(e.source); }
  const byDeg = [...nodes].sort((a, b) => (b.degree || 0) - (a.degree || 0) || (a.id < b.id ? -1 : 1));
  const center = centerId && adj.has(centerId) ? centerId : (byDeg[0] && byDeg[0].id);
  const pos = new Map();
  if (!center) return pos;
  const level = new Map([[center, 0]]);
  const parent = new Map();
  const queue = [center];
  while (queue.length) {
    const u = queue.shift();
    for (const v of [...adj.get(u)].sort()) if (!level.has(v)) { level.set(v, level.get(u) + 1); parent.set(v, u); queue.push(v); }
  }
  const maxL = Math.max(0, ...level.values());
  for (const n of nodes) if (!level.has(n.id)) level.set(n.id, maxL + 1);
  const rings = new Map();
  for (const n of nodes) { const l = level.get(n.id); if (!rings.has(l)) rings.set(l, []); rings.get(l).push(n.id); }
  const angle = new Map([[center, 0]]);
  pos.set(center, { x: 0, y: 0 });
  let prevR = 0;
  const radii = [];
  for (const l of [...rings.keys()].sort((a, b) => a - b)) {
    if (l === 0) continue;
    const ids = rings.get(l);
    ids.sort((a, b) => (angle.get(parent.get(a)) ?? 99) - (angle.get(parent.get(b)) ?? 99) || (a < b ? -1 : 1));
    const r = Math.max(prevR + gap, (ids.length * spacing) / (2 * Math.PI));
    prevR = r;
    ids.forEach((id, i) => {
      const a = (i / ids.length) * Math.PI * 2 - Math.PI / 2 + l * 0.3;
      angle.set(id, a);
      pos.set(id, { x: Math.cos(a) * r, y: Math.sin(a) * r });
    });
    radii.push(r);
  }
  pos.center = center;
  pos.radii = radii;
  return pos;
}

// Community islands: members on a phyllotaxis spiral, islands packed outwards on a spiral without overlap.
export function clusterLayout(nodes, spacing = 64, gap = 70) {
  const groups = new Map();
  for (const n of nodes) {
    const c = n.community === undefined || n.community === null ? -1 : n.community;
    if (!groups.has(c)) groups.set(c, []);
    groups.get(c).push(n);
  }
  const ordered = [...groups.entries()].sort((a, b) => b[1].length - a[1].length || a[0] - b[0]);
  const pos = new Map();
  const islands = [];
  for (const [, members] of ordered) {
    members.sort((a, b) => (b.degree || 0) - (a.degree || 0) || (a.id < b.id ? -1 : 1));
    const R = spacing * 0.9 * Math.sqrt(members.length) + spacing * 0.6;
    let cx = 0, cy = 0;
    if (islands.length) {
      for (let t = 0.6; t < 400; t += 0.12) {
        const rr = 26 * t;
        const x = Math.cos(t) * rr, y = Math.sin(t) * rr;
        if (islands.every(p => Math.hypot(p.x - x, p.y - y) > p.R + R + gap)) { cx = x; cy = y; break; }
      }
    }
    islands.push({ x: cx, y: cy, R });
    members.forEach((n, k) => {
      const r = spacing * 0.9 * Math.sqrt(k);
      pos.set(n.id, { x: cx + Math.cos(k * GOLDEN) * r, y: cy + Math.sin(k * GOLDEN) * r });
    });
  }
  return pos;
}

function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

function bez(ax, ay, cx, cy, bx, by, t) {
  const u = 1 - t;
  return { x: u * u * ax + 2 * u * t * cx + t * t * bx, y: u * u * ay + 2 * u * t * cy + t * t * by };
}

function bezTangent(ax, ay, cx, cy, bx, by, t) {
  return { x: 2 * (1 - t) * (cx - ax) + 2 * t * (bx - cx), y: 2 * (1 - t) * (cy - ay) + 2 * t * (by - cy) };
}

function segDist(p, a, b) {
  const dx = b.x - a.x, dy = b.y - a.y;
  const t = Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / (dx * dx + dy * dy || 1)));
  return Math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy));
}

function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

// ---- mystical style helpers (see setStyle)
function hash01(s) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
  return ((h >>> 0) % 100000) / 100000;
}

function seeded(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6D2B79F5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}

// A soft radial glow of one colour, drawn once and reused (additive blending on a dark sky).
function glowSprite(cache, color) {
  if (cache.has(color)) return cache.get(color);
  const c = document.createElement("canvas");
  c.width = c.height = 96;
  const g = c.getContext("2d");
  const grad = g.createRadialGradient(48, 48, 0, 48, 48, 48);
  grad.addColorStop(0, color);
  grad.addColorStop(0.22, color);
  grad.addColorStop(0.5, color + "55");
  grad.addColorStop(1, color + "00");
  g.fillStyle = grad;
  g.fillRect(0, 0, 96, 96);
  cache.set(color, c);
  return c;
}

// The night sky: a fixed field of faint stars and two soft nebulae, tiled behind the graph. `col` holds the theme's
// colours: nebulae (two CSS colours with alpha) and stars (a list).
function skyTile(w, h, dpr, col) {
  const c = document.createElement("canvas");
  c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
  const g = c.getContext("2d");
  g.scale(dpr, dpr);
  const rnd = seeded(7);
  for (const [x, y, r, c] of [[0.22, 0.3, 0.55, col.nebula1], [0.78, 0.72, 0.5, col.nebula2]]) {
    const grad = g.createRadialGradient(x * w, y * h, 0, x * w, y * h, r * Math.max(w, h));
    grad.addColorStop(0, c); grad.addColorStop(1, "rgba(0,0,0,0)");
    g.fillStyle = grad; g.fillRect(0, 0, w, h);
  }
  const n = Math.round((w * h) / 1900);
  for (let i = 0; i < n; i++) {
    const x = rnd() * w, y = rnd() * h, big = rnd() > 0.965;
    g.globalAlpha = big ? 0.75 : 0.18 + rnd() * 0.42;
    g.fillStyle = col.stars[Math.floor(rnd() * col.stars.length)];
    g.beginPath(); g.arc(x, y, big ? 1.1 + rnd() * 0.6 : 0.3 + rnd() * 0.6, 0, Math.PI * 2); g.fill();
  }
  const twinkle = Array.from({ length: Math.round(n / 40) }, () => ({ x: rnd() * w, y: rnd() * h, p: rnd() * 6.28, s: 0.6 + rnd() * 1.4 }));
  return { canvas: c, w, h, twinkle };
}

// Text set along a circle, centred on `angle` (radians; -PI/2 is the top). Upright along the top, readable along the
// bottom when `below`.
function arcText(ctx, text, cx, cy, radius, angle, spacing, below = false) {
  const widths = [...text].map(ch => ctx.measureText(ch).width + spacing);
  const total = widths.reduce((a, b) => a + b, 0) - spacing;
  let a = below ? angle + total / radius / 2 : angle - total / radius / 2;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  [...text].forEach((ch, i) => {
    const half = (widths[i] - spacing) / 2 / radius;
    a += below ? -half : half;
    ctx.save();
    ctx.translate(cx + Math.cos(a) * radius, cy + Math.sin(a) * radius);
    ctx.rotate(below ? a - Math.PI / 2 : a + Math.PI / 2);
    ctx.fillText(ch, 0, 0);
    ctx.restore();
    a += below ? -(half + spacing / radius) : half + spacing / radius;
  });
  ctx.textAlign = "start";
  ctx.textBaseline = "alphabetic";
}

// Items are entities ({kind: "node"}) or folded groups of entities ({kind: "cluster", size, labels, path}); edges are
// relations or aggregated links between groups ({kind: "link", count, types}). The server decides what is visible
// (see /api/view), so the canvas only ever holds a budgeted number of items.
export class GraphCanvas {
  constructor(canvas, { onSelect, onHover, onActivate, onViewChange, instant = false } = {}) {
    this.canvas = canvas;
    this.instant = instant;  // reduced motion: layout changes apply without tweening
    this.ctx = canvas.getContext("2d");
    this.onSelect = onSelect || (() => {});
    this.onHover = onHover || (() => {});
    this.onActivate = onActivate || (() => {});      // double-click on an item (expand a cluster)
    this.onViewChange = onViewChange || (() => {});  // pan / zoom finished
    this.nodes = [];
    this.edges = [];
    this.byId = new Map();
    this.edgeById = new Map();
    this.adj = new Map();
    this.view = { k: 1, x: 0, y: 0 };
    this.alpha = 0;
    this.layout = "force";
    this.targets = null;
    this.hover = null;
    this.selected = null;
    this.highlight = { nodes: new Set(), edges: new Set(), path: new Set() };
    this.rings = [];       // circles drawn around groups: [{ id, name, strong }]
    this.follow = null;    // { match, until }: keep a set of items in frame while the layout spreads them out
    this.insetRight = 0;   // width of a panel covering the right edge; fitTo frames within the rest
    this.edgeLabels = false;
    this.egoLabelMax = 12;  // a focused hub with more incident edges lists predicates in the drawer, not on the canvas
    this.labelBudget = 450; // most label candidates considered per frame
    this.drag = null;
    this.colorOf = () => "#6f7d8f";
    this.labelColor = () => "#6f7d8f";
    this.visible = () => true;
    this.running = false;
    this.placed = [];
    this.labelCounts = { nodes: 0, edges: 0, candidates: 0 };
    this.mystic = false;    // mystical style (setStyle): night sky, glowing nodes, golden threads, astrolabe rings
    this.glow = new Map();
    this.sky = null;
    this.comet = null;
    this.backdrop = null;   // an engraving drawn faintly into the sky (setBackdrop)
    this.setStyle(false);
    this._bind();
    new ResizeObserver(() => this.resize()).observe(canvas);
    this.resize();
  }

  // ------------------------------------------------------------------ data
  resize() {
    const r = this.canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const first = !this.w || this.w <= 1;
    this.w = Math.max(1, r.width);
    this.h = Math.max(1, r.height);
    this.canvas.width = Math.round(this.w * dpr);
    this.canvas.height = Math.round(this.h * dpr);
    this.dpr = dpr;
    this.sky = null;
    if (first && this.w > 1) {
      if (this.nodes.length) this.fit();
      else { this.view.x = this.w / 2; this.view.y = this.h / 2; }
    }
    this.draw();
  }

  static radius(d) {
    if (d.kind === "cluster") return Math.min(64, 11 + Math.sqrt(d.size || 1) * 2.6);
    return 5 + Math.sqrt(d.degree || 0) * 2.3;
  }

  static display(d) {
    const name = d.name || d.id;
    if (d.kind !== "cluster") return name;
    const short = name.length > 42 ? name.slice(0, 40) + "…" : name;
    return `${short}  (${d.size})`;
  }

  setData(nodes, edges) {
    const old = this.byId;
    const ctx = this.ctx;
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.font = `550 12px ${cssVar("--sans", "sans-serif")}`;
    this.byId = new Map();
    // New items appear where the group they came out of (or the members they fold) used to be.
    const centroids = new Map();
    for (const d of nodes) {
      if (d.kind !== "cluster" || old.has(d.id)) continue;
      let x = 0, y = 0, n = 0;
      for (const o of old.values()) if ((o.path || []).includes(d.id)) { x += o.x; y += o.y; n++; }
      if (n) centroids.set(d.id, { x: x / n, y: y / n });
    }
    const spawned = new Map();
    const n = nodes.length || 1;
    this.nodes = nodes.map((d, i) => {
      const prev = old.get(d.id);
      let x, y;
      if (prev) { x = prev.x; y = prev.y; } else {
        let anchor = centroids.get(d.id) || null;
        if (!anchor) for (const a of [...(d.path || [])].reverse()) if (old.has(a)) { anchor = old.get(a); break; }
        if (anchor) {
          const key = `${anchor.x},${anchor.y}`;
          const k = (spawned.get(key) || 0) + 1;
          spawned.set(key, k);
          const r = 18 * Math.sqrt(k);
          x = anchor.x + Math.cos(k * GOLDEN) * r; y = anchor.y + Math.sin(k * GOLDEN) * r;
        } else {
          const a = (i / n) * Math.PI * 2 * 7.3;
          const rad = 40 + 12 * Math.sqrt(i);
          x = Math.cos(a) * rad; y = Math.sin(a) * rad;
        }
      }
      const node = { ...d, kind: d.kind || "node", x, y, vx: 0, vy: 0, fixed: prev ? prev.fixed : false, fresh: !prev };
      node.r = GraphCanvas.radius(node);
      node.text = GraphCanvas.display(node);  // `label` stays the entity class
      node.tw = ctx.measureText(node.text).width;
      this.byId.set(d.id, node);
      return node;
    });
    ctx.restore();
    this.edges = edges.filter(e => this.byId.has(e.source) && this.byId.has(e.target))
      .map(e => ({ ...e, kind: e.kind || "edge", s: this.byId.get(e.source), t: this.byId.get(e.target) }));
    this.edgeById = new Map(this.edges.map(e => [e.id, e]));
    this.adj = new Map(this.nodes.map(nd => [nd.id, new Set()]));
    for (const e of this.edges) { this.adj.get(e.source).add(e.target); this.adj.get(e.target).add(e.source); }
    const pairs = new Map();
    for (const e of this.edges) {
      const key = e.source < e.target ? `${e.source}|${e.target}` : `${e.target}|${e.source}`;
      if (!pairs.has(key)) pairs.set(key, []);
      pairs.get(key).push(e);
    }
    for (const list of pairs.values()) {
      list.sort((a, b) => (a.id < b.id ? -1 : 1));
      list.forEach((e, i) => {
        e.lane = i - (list.length - 1) / 2;
        e.reversed = e.source > e.target;
      });
    }
    if (this.selected && !this.byId.has(this.selected.id) && !this.edgeById.has(this.selected.id)) this.selected = null;
    const kept = this.nodes.filter(nd => !nd.fresh).length;
    if (!old.size || kept === 0) {
      // cold start: settle off-screen with a tick budget that shrinks as the item count grows
      this.alpha = 1;
      const ticks = Math.max(40, Math.min(450, Math.round(90000 / Math.max(1, this.nodes.length))));
      for (let i = 0; i < ticks && this.alpha > 0.02; i++) this._tick();
      this.fit();
      this.reheat(0.04);
    } else if (this.layout !== "force") {
      this.setLayout(this.layout, { animate: !this.instant });
    } else {
      this.reheat(0.45);
    }
  }

  setColor(fn, labelFn) { this.colorOf = fn; if (labelFn) this.labelColor = labelFn; this.draw(); }
  setVisible(fn) { this.visible = fn; if (this.layout === "force") this.reheat(0.3); else this.draw(); }
  setHighlight(h) { this.highlight = { nodes: new Set(h.nodes || []), edges: new Set(h.edges || []), path: new Set(h.path || []) }; this.draw(); }
  setEdgeLabels(on) { this.edgeLabels = !!on; this.draw(); }
  select(item) { this.selected = item; this.draw(); }

  // Mystical style. cfg (the theme's mystic.json): glyphs {names: {"sun": "☉"}, classes: {"Substance": "🜔"}},
  // threads {negative: [...], identity: [...], faint: [...]} (predicates drawn as broken silver threads, bright golden
  // threads and faint dust). The same items, edges and arrowheads are drawn in both styles.
  setStyle(on, cfg = {}) {
    this.mystic = !!on;
    const th = (cfg && cfg.threads) || {};
    this.negPreds = new Set(th.negative || ["DENIES", "LACKS_ATTRIBUTE", "SEPARATE_FROM"]);
    this.identPreds = new Set(th.identity || ["IDENTIFIED_WITH", "SAME_AS"]);
    this.faintPreds = new Set(th.faint || ["MENTIONS"]);
    const g = (cfg && cfg.glyphs) || {};
    this.glyphNames = new Map(Object.entries(g.names || {}).map(([k, v]) => [k.toLowerCase(), v]));
    this.glyphClasses = g.classes || {};
    this.glow.clear();
    this.sky = null;
    if (this.mystic && !this.instant && !this._ambient) {
      // ambient animation (particles, twinkling, the comet) at ~30 fps while the page is visible
      this._ambient = true;
      let last = 0;
      const step = (now) => {
        if (!this.mystic || this.instant) { this._ambient = false; return; }
        if (!this.running && !document.hidden && now - last > 33) { last = now; this.draw(); }
        requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    }
    this.draw();
  }

  // An image drawn faintly behind the graph in the mystical style: light lines on black, added to the sky, fitted
  // inside the canvas and moving a little with the view. null removes it.
  setBackdrop(img, { opacity = 0.16 } = {}) {
    this.backdrop = img ? { img, opacity } : null;
    this.draw();
  }

  glyphOf(n) {
    if (!this.mystic || n.kind === "cluster") return null;
    return this.glyphNames.get(String(n.name || "").toLowerCase()) || this.glyphClasses[n.label] || null;
  }

  // A comet that runs along a chain of entities (the Paths page), once every `every` ms while it is set.
  setComet(ids, { ms = 2400, every = 5200 } = {}) {
    this.comet = ids && ids.length > 1 ? { ids, ms, every, start: performance.now() } : null;
    this.draw();
  }

  _cometSegs() {
    const segs = [];
    const ids = this.comet.ids;
    for (let i = 0; i + 1 < ids.length; i++) {
      const e = this.edges.find(x => (x.source === ids[i] && x.target === ids[i + 1]) || (x.source === ids[i + 1] && x.target === ids[i]));
      if (!e) return null;
      segs.push({ e, rev: e.source !== ids[i] });
    }
    return segs;
  }

  _cometPoint(segs, p) {
    const i = Math.min(segs.length - 1, Math.floor(p * segs.length));
    let t = p * segs.length - i;
    const { e, rev } = segs[i];
    if (rev) t = 1 - t;
    const g = this._geom(e);
    return bez(g.ax, g.ay, g.cx, g.cy, g.bx, g.by, Math.max(0, Math.min(1, t)));
  }

  // ------------------------------------------------------------------ groups
  // Members of a group on the canvas: the group's own item if it is folded, otherwise every item inside it.
  groupMembers(id) { return this.nodes.filter(n => n.id === id || (n.path || []).includes(id)); }

  setRings(rings) {
    const before = this.rings.map(r => r.id).join("|");
    this.rings = (rings || []).filter(Boolean);
    // the layout gathers each circled group into a disc (see _tick), so a new circle needs a few more ticks
    if (this.layout === "force" && this.rings.length && this.rings.map(r => r.id).join("|") !== before) this.reheat(0.35);
    else this.draw();
  }

  ringGeom(id) {
    const ms = this.groupMembers(id).filter(n => this.visible(n));
    if (!ms.length) return null;
    let x = 0, y = 0;
    for (const n of ms) { x += n.x; y += n.y; }
    x /= ms.length; y /= ms.length;
    let r = 0;
    for (const n of ms) r = Math.max(r, Math.hypot(n.x - x, n.y - y) + this._r(n));
    return { x, y, r: r + 14 / Math.sqrt(this.view.k), members: ms };
  }

  // The view that frames `nodes` (the same arithmetic as fit()).
  _frame(nodes, pad = 70, maxK = 1.8) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) {
      x0 = Math.min(x0, n.x - Math.max(n.r, n.tw / 2 + 10)); x1 = Math.max(x1, n.x + Math.max(n.r, n.tw / 2 + 10));
      y0 = Math.min(y0, n.y - n.r - 20); y1 = Math.max(y1, n.y + n.r + 26);
    }
    const w = this.w - Math.min(this.insetRight, this.w * 0.6);
    const k = Math.min(maxK, Math.max(0.05, Math.min((w - pad * 2) / Math.max(1, x1 - x0), (this.h - pad * 2 - 60) / Math.max(1, y1 - y0))));
    return { k, x: w / 2 - ((x0 + x1) / 2) * k, y: (this.h - 50) / 2 - ((y0 + y1) / 2) * k };
  }

  // Zoom to the items `match` selects and keep them framed for `ms` while the force layout settles, easing the view
  // instead of jumping. Any pan, zoom or drag by the user stops the follow.
  // With `ring`, the frame is that group's circle plus a margin of its surroundings.
  fitTo(match, { ms = 2600, pad = 80, ring = null } = {}) {
    if (!this.nodes.some(match) || this.w <= 1) return;
    if (this.instant) { this.view = this._followFrame({ match, pad, ring }); this.draw(); this.onViewChange(this.view, { fit: true }); return; }
    this.follow = { match, pad, ring, until: performance.now() + ms };
    if (!this.running) { this.running = true; requestAnimationFrame(() => this._loop()); }
  }

  _followFrame(f) {
    const g = f.ring ? this.ringGeom(f.ring) : null;
    if (!g) return this._frame(this.nodes.filter(f.match), f.pad);
    const m = g.r * 0.35 + 40;  // context around the circle, and room for its name above it
    const box = [{ x: g.x - g.r - m, y: g.y - g.r - m - 20 }, { x: g.x + g.r + m, y: g.y + g.r + m }];
    return this._frame(box.map(p => ({ ...p, r: 0, tw: 0 })), f.pad, 1.4);
  }

  _stepFollow() {
    const f = this.follow;
    if (!f) return false;
    const ms = this.nodes.filter(f.match);
    if (!ms.length || performance.now() > f.until) {
      this.follow = null;
      this.onViewChange(this.view, { fit: true });
      return false;
    }
    const t = this._followFrame(f);
    const v = this.view;
    v.x += (t.x - v.x) * 0.16; v.y += (t.y - v.y) * 0.16; v.k += (t.k - v.k) * 0.16;
    return true;
  }

  focus(id, zoom = null) {
    const n = this.byId.get(id);
    if (!n) return;
    if (zoom) this.view.k = zoom;
    this.view.x = this.w / 2 - n.x * this.view.k;
    this.view.y = this.h / 2 - n.y * this.view.k;
    this.selected = { kind: n.kind === "cluster" ? "cluster" : "node", id };
    this.draw();
    this.onViewChange(this.view);
  }

  // ------------------------------------------------------------------ layouts
  // Fixed positions chosen by the page (for example a left-to-right path layout); dragging still works.
  setPositions(pos) {
    this.layout = "custom";
    this.targets = pos;
    for (const n of this.nodes) { const t = pos.get(n.id); if (t) { n.x = t.x; n.y = t.y; n.fixed = true; } }
    this.fit();
  }

  setLayout(mode, { animate = true } = {}) {
    if (mode === "custom") { if (this.targets) this.setPositions(this.targets); return; }
    this.layout = mode;
    const vis = this.nodes.filter(n => this.visible(n));
    if (mode === "force") {
      this.targets = null;
      for (const n of this.nodes) n.fixed = false;
      this.reheat(0.6);
      return;
    }
    const center = this.selected && this.selected.kind !== "edge" ? this.selected.id : null;
    const visEdges = this.edges.filter(e => this.visible(e.s) && this.visible(e.t));
    this.targets = mode === "radial" ? radialLayout(vis, visEdges, center) : clusterLayout(vis);
    if (!animate || this.instant) {
      for (const n of this.nodes) { const t = this.targets.get(n.id); if (t) { n.x = t.x; n.y = t.y; } }
      this.fit();
      return;
    }
    this._fitAfterTween = true;
    this.reheat(0.3);
  }

  reheat(a = 0.6) {
    this.alpha = Math.max(this.alpha, a);
    if (!this.running) { this.running = true; requestAnimationFrame(() => this._loop()); }
  }

  _loop() {
    let moving = false;
    if (this.targets) {
      for (const n of this.nodes) {
        if (this.drag && this.drag.node === n) continue;
        const t = this.targets.get(n.id);
        if (!t) continue;
        const dx = t.x - n.x, dy = t.y - n.y;
        if (Math.abs(dx) + Math.abs(dy) > 0.4) { n.x += dx * 0.18; n.y += dy * 0.18; moving = true; }
      }
      if (!moving && this._fitAfterTween) { this._fitAfterTween = false; this.fit(); }
    } else {
      const steps = this.nodes.length > 900 ? 1 : 2;
      for (let i = 0; i < steps; i++) this._tick();
      moving = this.alpha > 0.004;
    }
    if (this._stepFollow()) moving = true;
    this.draw();
    if (moving || this.drag) requestAnimationFrame(() => this._loop());
    else this.running = false;
  }

  // Force step. Repulsion only acts within 600 px, so a uniform grid of 600 px cells makes it exact and close to
  // linear in the number of items instead of quadratic.
  _tick() {
    const vis = this.nodes.filter(n => this.visible(n));
    const a = this.alpha;
    const rep = 1700;
    const lh = 22;
    const CELL = 600;
    const grid = new Map();
    vis.forEach((p, i) => {
      p._i = i;
      const key = `${Math.floor(p.x / CELL)},${Math.floor(p.y / CELL)}`;
      let cell = grid.get(key);
      if (!cell) { cell = []; grid.set(key, cell); }
      cell.push(p);
    });
    for (const p of vis) {
      const gx0 = Math.floor(p.x / CELL), gy0 = Math.floor(p.y / CELL);
      for (let gx = gx0 - 1; gx <= gx0 + 1; gx++) for (let gy = gy0 - 1; gy <= gy0 + 1; gy++) {
        const cell = grid.get(`${gx},${gy}`);
        if (!cell) continue;
        for (const q of cell) {
          if (q._i <= p._i) continue;
          const i = p._i, j = q._i;
          let dx = q.x - p.x, dy = q.y - p.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < 0.01) { dx = ((i * 7 + j) % 5 - 2) * 0.05 + 0.01; dy = ((i + j * 3) % 5 - 2) * 0.05 + 0.01; d2 = dx * dx + dy * dy; }
          if (d2 < 360000) {
            const d = Math.sqrt(d2);
            const mass = (p.kind === "cluster" ? 2.5 : 1) * (q.kind === "cluster" ? 2.5 : 1);
            const f = (rep * a * mass) / d2;
            p.vx -= (dx / d) * f; p.vy -= (dy / d) * f; q.vx += (dx / d) * f; q.vy += (dy / d) * f;
          }
          // label-aware collision: keep the label pills (drawn under each node) and cluster discs from overlapping
          const ox = (p.tw + q.tw) / 2 + 22 - Math.abs(dx);
          const oy = lh + Math.max(p.r, q.r) + 8 - Math.abs(dy);
          if (ox > 0 && oy > 0) {
            if (oy < ox) { const s = Math.sign(dy) || 1; p.vy -= s * oy * 0.12 * a; q.vy += s * oy * 0.12 * a; }
            else { const s = Math.sign(dx) || 1; p.vx -= s * ox * 0.06 * a; q.vx += s * ox * 0.06 * a; }
          }
        }
      }
    }
    for (const e of this.edges) {
      if (!this.visible(e.s) || !this.visible(e.t)) continue;
      const dx = e.t.x - e.s.x, dy = e.t.y - e.s.y;
      const d = Math.sqrt(dx * dx + dy * dy) || 0.01;
      const L = 110 + (e.s.r + e.t.r) + Math.min(80, (e.s.tw + e.t.tw) * 0.12);
      const w = e.kind === "link" ? Math.min(2, 0.4 + Math.log2(1 + (e.count || 1)) * 0.25) : 1;
      const f = (d - L) * 0.03 * a * w;
      const fx = (dx / d) * f, fy = (dy / d) * f;
      e.s.vx += fx; e.s.vy += fy; e.t.vx -= fx; e.t.vy -= fy;
    }
    const cent = new Map();
    for (const n of vis) {
      if (n.community === undefined || n.community < 0) continue;
      const c = cent.get(n.community) || { x: 0, y: 0, n: 0 };
      c.x += n.x; c.y += n.y; c.n += 1; cent.set(n.community, c);
    }
    // a circled group stays together: its members are drawn into a disc and other items are pushed out of it
    for (const ring of this.rings) {
      const inside = (n) => n.id === ring.id || (n.path || []).includes(ring.id);
      const mem = vis.filter(inside);
      if (mem.length < 2) continue;
      let cx = 0, cy = 0;
      for (const n of mem) { cx += n.x; cy += n.y; }
      cx /= mem.length; cy /= mem.length;
      const R = 70 + 46 * Math.sqrt(mem.length);
      const s = Math.max(a, 0.08);
      for (const n of vis) {
        const dx = n.x - cx, dy = n.y - cy, d = Math.sqrt(dx * dx + dy * dy) || 0.01;
        if (inside(n)) {
          const f = (d > R ? 0.06 * (d - R) : 0) + 0.012 * d;
          n.vx -= (dx / d) * f * s; n.vy -= (dy / d) * f * s;
        } else if (d < R + n.r + 30) {
          const f = 0.08 * (R + n.r + 30 - d);
          n.vx += (dx / d) * f * s; n.vy += (dy / d) * f * s;
        }
      }
    }
    // aspect-aware gravity: wide canvases get a wide layout instead of a circle in the middle
    const gx = 0.0035 * (this.w > 1 && this.h > 1 ? Math.min(1, (this.h / this.w) * 0.9) : 1);
    for (const n of vis) {
      n.vx -= n.x * gx * a; n.vy -= n.y * 0.0035 * a;
      const c = cent.get(n.community);
      if (c && c.n > 1) { n.vx += (c.x / c.n - n.x) * 0.005 * a; n.vy += (c.y / c.n - n.y) * 0.005 * a; }
      if (n.fixed || (this.drag && this.drag.node === n)) { n.vx = 0; n.vy = 0; continue; }
      n.vx *= 0.8; n.vy *= 0.8;
      n.x += Math.max(-30, Math.min(30, n.vx));
      n.y += Math.max(-30, Math.min(30, n.vy));
    }
    this.alpha *= 0.986;
  }

  // ------------------------------------------------------------------ view
  fit(pad = 70) {
    const vis = this.nodes.filter(n => this.visible(n));
    if (!vis.length || this.w <= 1) return;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of vis) {
      x0 = Math.min(x0, n.x - Math.max(n.r, n.tw / 2 + 10)); x1 = Math.max(x1, n.x + Math.max(n.r, n.tw / 2 + 10));
      y0 = Math.min(y0, n.y - n.r); y1 = Math.max(y1, n.y + n.r + 26);
    }
    const k = Math.min(1.8, Math.max(0.05, Math.min((this.w - pad * 2) / Math.max(1, x1 - x0), (this.h - pad * 2 - 60) / Math.max(1, y1 - y0))));
    this.view.k = k;
    this.view.x = this.w / 2 - ((x0 + x1) / 2) * k;
    this.view.y = (this.h - 50) / 2 - ((y0 + y1) / 2) * k;
    this.draw();
    this.onViewChange(this.view, { fit: true });
  }

  zoom(f, cx = this.w / 2, cy = this.h / 2) {
    const k2 = Math.min(8, Math.max(0.05, this.view.k * f));
    const wx = (cx - this.view.x) / this.view.k, wy = (cy - this.view.y) / this.view.k;
    const zoomIn = k2 > this.view.k;
    this.view.k = k2;
    this.view.x = cx - wx * k2;
    this.view.y = cy - wy * k2;
    this.draw();
    this.onViewChange(this.view, { zoomIn, zoomOut: !zoomIn, cx, cy });
  }

  // world radius: grows when zoomed far out (stays visible) and stops growing on screen past 2.5x zoom
  _r(n) { const k = this.view.k; return n.r * Math.max(1, 0.8 / k) * Math.min(1, 2.5 / k); }

  _toWorld(sx, sy) { return { x: (sx - this.view.x) / this.view.k, y: (sy - this.view.y) / this.view.k }; }
  _toScreen(x, y) { return { x: x * this.view.k + this.view.x, y: y * this.view.k + this.view.y }; }

  // Items on screen (with a margin), for culling and for zoom-driven expansion.
  onScreen(n, margin = 40) {
    const s = this._toScreen(n.x, n.y);
    const r = this._r(n) * this.view.k;
    return s.x + r > -margin && s.x - r < this.w + margin && s.y + r > -margin && s.y - r < this.h + margin;
  }

  screenRadius(n) { return this._r(n) * this.view.k; }

  screenPos(n) { return this._toScreen(n.x, n.y); }

  _geom(e) {
    const ax = e.s.x, ay = e.s.y, bx = e.t.x, by = e.t.y;
    const dx = bx - ax, dy = by - ay;
    const d = Math.hypot(dx, dy) || 1;
    let off = e.kind === "link" ? (this.mystic ? 0.1 : 0.04) * d : (this.mystic ? 0.15 : 0.07) * d + e.lane * 30;
    if (e.reversed) off = -off;
    const nx = -dy / d, ny = dx / d;
    return { ax, ay, bx, by, cx: (ax + bx) / 2 + nx * off, cy: (ay + by) / 2 + ny * off, d };
  }

  _hitNode(sx, sy) {
    const p = this._toWorld(sx, sy);
    let best = null, bd = Infinity;
    for (const n of this.nodes) {
      if (!this.visible(n)) continue;
      const d = Math.hypot(n.x - p.x, n.y - p.y);
      if (d < this._r(n) + 5 / this.view.k && d < bd) { best = n; bd = d; }
    }
    return best;
  }

  _hitEdge(sx, sy) {
    const p = this._toWorld(sx, sy);
    const tol = 5 / this.view.k;
    for (const e of this.edges) {
      if (!this.visible(e.s) || !this.visible(e.t)) continue;
      const g = this._geom(e);
      if (p.x < Math.min(g.ax, g.bx, g.cx) - tol || p.x > Math.max(g.ax, g.bx, g.cx) + tol
        || p.y < Math.min(g.ay, g.by, g.cy) - tol || p.y > Math.max(g.ay, g.by, g.cy) + tol) continue;
      let prev = bez(g.ax, g.ay, g.cx, g.cy, g.bx, g.by, 0);
      for (let i = 1; i <= 14; i++) {
        const q = bez(g.ax, g.ay, g.cx, g.cy, g.bx, g.by, i / 14);
        if (segDist(p, prev, q) < tol) return e;
        prev = q;
      }
    }
    return null;
  }

  _sel(n) { return { kind: n.kind === "cluster" ? "cluster" : "node", id: n.id }; }

  _bind() {
    const c = this.canvas;
    c.addEventListener("pointerdown", (ev) => {
      this.follow = null;
      c.setPointerCapture(ev.pointerId);
      const n = this._hitNode(ev.offsetX, ev.offsetY);
      this.drag = n ? { node: n, moved: false, sx: ev.offsetX, sy: ev.offsetY } : { pan: true, moved: false, sx: ev.offsetX, sy: ev.offsetY, vx: this.view.x, vy: this.view.y };
      c.classList.add("dragging");
    });
    c.addEventListener("pointermove", (ev) => {
      if (this.drag) {
        const dx = ev.offsetX - this.drag.sx, dy = ev.offsetY - this.drag.sy;
        if (Math.abs(dx) + Math.abs(dy) > 3) this.drag.moved = true;
        if (this.drag.node && this.drag.moved) {
          const p = this._toWorld(ev.offsetX, ev.offsetY);
          this.drag.node.x = p.x; this.drag.node.y = p.y; this.drag.node.fixed = true;
          if (this.targets) this.targets.set(this.drag.node.id, { x: p.x, y: p.y });
          this.reheat(this.layout === "force" ? 0.12 : 0.01);
        } else if (this.drag.pan) {
          this.view.x = this.drag.vx + dx; this.view.y = this.drag.vy + dy; this.draw();
        }
        return;
      }
      const n = this._hitNode(ev.offsetX, ev.offsetY);
      const hv = n ? this._sel(n) : (() => { const e = this._hitEdge(ev.offsetX, ev.offsetY); return e ? { kind: e.kind === "link" ? "link" : "edge", id: e.id } : null; })();
      if ((hv && hv.id) !== (this.hover && this.hover.id)) { this.hover = hv; this.onHover(hv); this.draw(); }
      c.style.cursor = hv ? "pointer" : "grab";
    });
    c.addEventListener("pointerleave", () => { if (this.hover) { this.hover = null; this.draw(); } });
    c.addEventListener("pointerup", (ev) => {
      const d = this.drag;
      this.drag = null;
      c.classList.remove("dragging");
      if (d && d.pan && d.moved) this.onViewChange(this.view, { pan: true });
      if (d && !d.moved) {
        const n = this._hitNode(ev.offsetX, ev.offsetY);
        const e = n ? null : this._hitEdge(ev.offsetX, ev.offsetY);
        this.selected = n ? this._sel(n) : e ? { kind: e.kind === "link" ? "link" : "edge", id: e.id } : null;
        this.onSelect(this.selected);
        this.draw();
      }
    });
    c.addEventListener("dblclick", (ev) => {
      const n = this._hitNode(ev.offsetX, ev.offsetY);
      if (n && n.kind === "cluster") this.onActivate(this._sel(n));
      else if (n) { n.fixed = false; this.reheat(0.3); } else this.fit();
    });
    c.addEventListener("wheel", (ev) => { ev.preventDefault(); this.follow = null; this.zoom(Math.exp(-ev.deltaY * 0.0015), ev.offsetX, ev.offsetY); }, { passive: false });
  }

  // A node in the mystical style: a glow in its class colour, a disc, and its glyph when there is room.
  _star(ctx, n, r, alpha, C, k, ego, focus, now, motion) {
    const col = this.colorOf(n);
    let a = alpha;
    if (motion && ego && focus && ego.has(n.id) && n.id !== focus.id) a *= 0.7 + 0.3 * Math.sin(now / 260 + hash01(n.id) * 6.28);
    const spr = glowSprite(this.glow, /^#[0-9a-f]{6}$/i.test(col) ? col : "#d4af6a");
    const gs = (n.kind === "cluster" ? 2.6 : 3.6) * r;
    ctx.globalCompositeOperation = "lighter";
    ctx.globalAlpha = a * (n.kind === "cluster" ? 0.45 : 0.8);
    ctx.drawImage(spr, n.x - gs / 2, n.y - gs / 2, gs, gs);
    ctx.globalCompositeOperation = "source-over";
    ctx.globalAlpha = a;
    const glyph = this.glyphOf(n);
    const core = n.kind === "cluster" ? r * 0.55 : glyph && r * k >= 6 ? r * 0.92 : r * 0.62;
    ctx.beginPath(); ctx.arc(n.x, n.y, core, 0, Math.PI * 2);
    ctx.fillStyle = col; ctx.fill();
    if (n.kind === "cluster") {
      // class composition as a thin outer band
      const total = Object.values(n.labels || {}).reduce((s, v) => s + v, 0) || 1;
      let start = -Math.PI / 2;
      ctx.lineWidth = Math.max(1.5, r * 0.07);
      for (const [lab, cnt] of Object.entries(n.labels || {})) {
        const sweep = (cnt / total) * Math.PI * 2;
        ctx.beginPath(); ctx.arc(n.x, n.y, r * 0.86, start, start + sweep);
        ctx.strokeStyle = this.labelColor(lab); ctx.stroke();
        start += sweep;
      }
    } else if (glyph && r * k >= 6) {
      ctx.fillStyle = C.ink;
      ctx.font = `${core * 1.35}px ${C.glyphFont}`;
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(glyph, n.x, n.y + core * 0.06);
      ctx.textAlign = "start"; ctx.textBaseline = "alphabetic";
    } else {
      ctx.beginPath(); ctx.arc(n.x - core * 0.25, n.y - core * 0.25, core * 0.38, 0, Math.PI * 2);
      ctx.fillStyle = C.spark; ctx.globalAlpha = a * 0.7; ctx.fill(); ctx.globalAlpha = a;
    }
    if (n.kind !== "cluster" && (n.degree || 0) === 0) {
      ctx.setLineDash([2 / k, 3 / k]);
      ctx.beginPath(); ctx.arc(n.x, n.y, r + 3 / Math.sqrt(k), 0, Math.PI * 2);
      ctx.strokeStyle = C.threadNeg; ctx.lineWidth = 0.8 / Math.sqrt(k); ctx.stroke();
      ctx.setLineDash([]);
    }
    const sel = this.selected && this.selected.id === n.id;
    if (sel || this.highlight.nodes.has(n.id) || (this.hover && this.hover.id === n.id)) {
      ctx.beginPath(); ctx.arc(n.x, n.y, r + 4 / Math.sqrt(k), 0, Math.PI * 2);
      ctx.strokeStyle = sel ? C.threadId : C.thread; ctx.lineWidth = 1.6 / Math.sqrt(k); ctx.stroke();
      if (sel) { ctx.beginPath(); ctx.arc(n.x, n.y, r + 7.5 / Math.sqrt(k), 0, Math.PI * 2); ctx.lineWidth = 0.7 / Math.sqrt(k); ctx.stroke(); }
    }
  }

  // A group ring in the mystical style: an astrolabe's double ring with a graduated band, the name set along the arc
  // (above for the opened group, below for a highlighted sub-group).
  _astrolabe(ctx, g, ring, C, k) {
    const col = ring.strong ? C.thread : C.threadNeg;
    const lw = 1 / k;
    ctx.globalAlpha = 0.05;
    ctx.fillStyle = col;
    ctx.beginPath(); ctx.arc(g.x, g.y, g.r, 0, Math.PI * 2); ctx.fill();
    ctx.globalAlpha = ring.strong ? 0.85 : 0.7;
    ctx.strokeStyle = col;
    const band = 9 / k;
    for (const [rr, w] of [[g.r, 1.4 * lw], [g.r + band, 0.8 * lw]]) {
      ctx.beginPath(); ctx.arc(g.x, g.y, rr, 0, Math.PI * 2); ctx.lineWidth = w; ctx.stroke();
    }
    if (!ring.strong) ctx.setLineDash([1.5 * lw, 3 * lw]);
    ctx.lineWidth = 0.7 * lw;
    ctx.beginPath();
    for (let i = 0; i < 72; i++) {
      const a = (i / 72) * Math.PI * 2;
      const len = i % 6 === 0 ? band : band * 0.45;
      ctx.moveTo(g.x + Math.cos(a) * g.r, g.y + Math.sin(a) * g.r);
      ctx.lineTo(g.x + Math.cos(a) * (g.r + len), g.y + Math.sin(a) * (g.r + len));
    }
    ctx.stroke();
    ctx.setLineDash([]);
    if (ring.name && !(g.members.length === 1 && g.members[0].id === ring.id)) {
      const fs = 13 / k;
      ctx.font = `italic 600 ${fs}px ${C.serif}`;
      const text = (ring.name.length > 48 ? ring.name.slice(0, 46) + "…" : ring.name);
      ctx.globalAlpha = 0.95;
      ctx.fillStyle = ring.strong ? C.threadId : C.threadNeg;
      arcText(ctx, text, g.x, g.y, g.r + band + fs * 0.9, ring.strong ? -Math.PI / 2 : Math.PI / 2, 1.6 / k, !ring.strong);
    }
    ctx.globalAlpha = 1;
  }

  labelStats() {
    return { drawn: this.placed.length, overlaps: countOverlaps(this.placed), nodeLabels: this.labelCounts.nodes,
      edgeLabels: this.labelCounts.edges, candidates: this.labelCounts.candidates, nodes: this.nodes.length, edges: this.edges.length,
      clusters: this.nodes.filter(n => n.kind === "cluster").length };
  }

  // ------------------------------------------------------------------ drawing
  draw() {
    const ctx = this.ctx;
    if (!ctx || !this.w) return;
    const C = {
      edge: cssVar("--border-strong", "#bfc7d4"), text: cssVar("--text", "#18202d"), muted: cssVar("--muted", "#7b8596"),
      panel: cssVar("--panel", "#fff"), accent: cssVar("--accent", "#2b59c3"), violet: cssVar("--violet", "#6b4bc1"),
      labelBg: cssVar("--label-bg", "rgba(13,17,23,0.86)"), border: cssVar("--border", "#d8dde6"),
      sans: cssVar("--sans", "sans-serif"), mono: cssVar("--mono", "monospace"),
    };
    const M = this.mystic;
    const now = performance.now();
    const motion = M && !this.instant;
    if (M) Object.assign(C, {
      sky: cssVar("--mystic-sky", "#07080d"), thread: cssVar("--mystic-thread", "#d4af6a"),
      threadNeg: cssVar("--mystic-thread-neg", "#aeb6c4"), threadId: cssVar("--mystic-thread-id", "#ffe39a"),
      ink: cssVar("--mystic-glyph-ink", "#14100a"), serif: cssVar("--mystic-label-font", cssVar("--serif", "Georgia, serif")),
      glyphFont: cssVar("--mystic-glyph-font", '"Noto Sans Symbols 2", "Noto Sans Symbols", "Segoe UI Symbol", "Segoe UI Historic", serif'),
      spark: cssVar("--mystic-spark", "#fff3c4"), labelBgM: cssVar("--mystic-label-bg", "rgba(7,8,13,0.62)"),
      labelLine: cssVar("--mystic-label-line", "rgba(212,175,106,0.28)"),
    });
    const dpr = this.dpr || 1;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, this.w, this.h);
    if (M) {
      ctx.fillStyle = C.sky;
      ctx.fillRect(0, 0, this.w, this.h);
      if (!this.sky || this.sky.w !== this.w || this.sky.h !== this.h) {
        this.sky = skyTile(this.w, this.h, dpr, {
          nebula1: cssVar("--mystic-nebula-1", "rgba(70,52,120,0.16)"), nebula2: cssVar("--mystic-nebula-2", "rgba(32,74,96,0.13)"),
          stars: cssVar("--mystic-stars", "#cfd8ff, #ffe2b0, #f5ecd7, #f5ecd7").split(",").map(s => s.trim()).filter(Boolean),
        });
      }
      if (this.backdrop && this.backdrop.img.complete && this.backdrop.img.naturalWidth) {
        const { img, opacity } = this.backdrop;
        const s = Math.min(this.w / img.naturalWidth, this.h / img.naturalHeight) * 0.96;
        const bw = img.naturalWidth * s, bh = img.naturalHeight * s;
        ctx.globalCompositeOperation = "lighter";
        ctx.globalAlpha = opacity;
        ctx.drawImage(img, (this.w - bw) / 2 + this.view.x * 0.015, (this.h - bh) / 2 + this.view.y * 0.015, bw, bh);
        ctx.globalAlpha = 1;
        ctx.globalCompositeOperation = "source-over";
      }
      // the sky drifts slowly and moves a little with the view (parallax), wrapping around
      const ox = ((this.view.x * 0.04 - (motion ? now * 0.003 : 0)) % this.w + this.w) % this.w;
      const oy = ((this.view.y * 0.04) % this.h + this.h) % this.h;
      for (const [dx, dy] of [[0, 0], [-this.w, 0], [0, -this.h], [-this.w, -this.h]]) {
        ctx.drawImage(this.sky.canvas, ox + dx, oy + dy, this.w, this.h);
      }
      if (motion) {
        ctx.fillStyle = C.spark;
        for (const s of this.sky.twinkle) {
          ctx.globalAlpha = 0.15 + 0.6 * (0.5 + 0.5 * Math.sin(now * 0.001 * s.s + s.p));
          const x = (s.x + ox) % this.w, y = (s.y + oy) % this.h;
          ctx.beginPath(); ctx.arc(x, y, 1.1, 0, Math.PI * 2); ctx.fill();
        }
        ctx.globalAlpha = 1;
      }
    }
    const k = this.view.k;
    const focus = this.hover || this.selected;
    let ego = null;
    let egoEdges = new Set();
    if (focus && (focus.kind === "node" || focus.kind === "cluster") && this.adj.has(focus.id)) {
      ego = new Set([focus.id, ...this.adj.get(focus.id)]);
      for (const e of this.edges) if (e.source === focus.id || e.target === focus.id) egoEdges.add(e.id);
    } else if (focus && (focus.kind === "edge" || focus.kind === "link")) {
      const e = this.edgeById.get(focus.id);
      if (e) { ego = new Set([e.source, e.target]); egoEdges = new Set([e.id]); }
    }
    const hubFocus = !!(focus && focus.kind !== "edge" && egoEdges.size > this.egoLabelMax);
    const hl = this.highlight;
    const anyHl = hl.nodes.size || hl.edges.size || hl.path.size;
    const nodeAlpha = (n) => {
      if (ego) return ego.has(n.id) ? 1 : 0.15;
      if (anyHl) return hl.nodes.has(n.id) ? 1 : 0.22;
      return n.kind !== "cluster" && (n.degree || 0) === 0 ? 0.4 : 1;
    };
    // world-space viewport, for culling
    const vw = { x0: (-40 - this.view.x) / k, y0: (-40 - this.view.y) / k, x1: (this.w + 40 - this.view.x) / k, y1: (this.h + 40 - this.view.y) / k };
    const inView = (n) => n.x + n.r > vw.x0 && n.x - n.r < vw.x1 && n.y + n.r > vw.y0 && n.y - n.r < vw.y1;

    ctx.save();
    ctx.translate(this.view.x, this.view.y);
    ctx.scale(k, k);
    const hub = this.layout === "radial" && this.targets && this.targets.radii ? this.byId.get(this.targets.center) : null;
    if (hub) {
      ctx.globalAlpha = 0.9;
      ctx.strokeStyle = C.edge;
      ctx.lineWidth = 1 / k;
      ctx.setLineDash([3 / k, 5 / k]);
      for (const r of this.targets.radii) { ctx.beginPath(); ctx.arc(hub.x, hub.y, r, 0, Math.PI * 2); ctx.stroke(); }
      ctx.setLineDash([]);
    }
    // group rings: the opened group (solid, name on top) and a highlighted sub-group (dashed, name below; none when the
    // sub-group is one folded disc that carries its own label)
    for (const ring of this.rings) {
      const g = this.ringGeom(ring.id);
      if (!g) continue;
      if (M) { this._astrolabe(ctx, g, ring, C, k); continue; }
      const col = ring.strong ? C.accent : C.violet;
      ctx.beginPath();
      ctx.arc(g.x, g.y, g.r, 0, Math.PI * 2);
      ctx.globalAlpha = ring.strong ? 0.05 : 0.07;
      ctx.fillStyle = col;
      ctx.fill();
      ctx.globalAlpha = ring.strong ? 0.8 : 0.85;
      ctx.strokeStyle = col;
      ctx.lineWidth = (ring.strong ? 2 : 1.8) / k;
      ctx.setLineDash(ring.strong ? [] : [7 / k, 4 / k]);
      ctx.stroke();
      ctx.setLineDash([]);
      if (ring.name && !(g.members.length === 1 && g.members[0].id === ring.id)) {
        const fs = 12 / k;
        ctx.font = `600 ${fs}px ${C.sans}`;
        const text = ring.name.length > 60 ? ring.name.slice(0, 58) + "…" : ring.name;
        const tw = ctx.measureText(text).width;
        const px = 7 / k, ph = fs + 8 / k, ly = ring.strong ? g.y - g.r - ph / 2 : g.y + g.r + ph / 2;
        ctx.globalAlpha = 0.95;
        ctx.fillStyle = C.panel;
        ctx.fillRect(g.x - tw / 2 - px, ly - ph / 2, tw + px * 2, ph);
        ctx.strokeStyle = col;
        ctx.lineWidth = 1 / k;
        ctx.strokeRect(g.x - tw / 2 - px, ly - ph / 2, tw + px * 2, ph);
        ctx.fillStyle = col;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(text, g.x, ly);
        ctx.textAlign = "start";
        ctx.textBaseline = "alphabetic";
      }
    }
    ctx.globalAlpha = 1;
    const edgeLabelCands = [];
    const particles = [];
    for (const e of this.edges) {
      if (!this.visible(e.s) || !this.visible(e.t)) continue;
      if (Math.max(e.s.x, e.t.x) < vw.x0 || Math.min(e.s.x, e.t.x) > vw.x1 || Math.max(e.s.y, e.t.y) < vw.y0 || Math.min(e.s.y, e.t.y) > vw.y1) continue;
      const g = this._geom(e);
      const link = e.kind === "link";
      const onPath = hl.path.has(e.id);
      const isHl = onPath || hl.edges.has(e.id);
      const inEgo = egoEdges.has(e.id);
      let alpha = link ? 0.42 : 0.7;
      if (ego) alpha = inEgo ? 0.95 : 0.1;
      else if (anyHl) alpha = isHl ? 0.95 : 0.12;
      const inactive = e.active === false || (e.active === undefined && e.status === "superseded");
      let color = inactive ? C.violet : onPath || isHl ? C.accent : inEgo ? C.text : C.edge;
      let base = link ? Math.min(7, 1 + Math.log2(e.count || 1) * 0.9) : 1.1;
      let dash = inactive ? [6 / k, 5 / k] : [];
      if (M) {
        // golden threads; a denial is a broken silver thread, an identity a bright one, a page mention faint dust
        const faint = this.faintPreds.has(e.type), neg = this.negPreds.has(e.type), ident = this.identPreds.has(e.type);
        color = inactive ? C.violet : neg ? C.threadNeg : ident ? C.threadId : C.thread;
        if (onPath || isHl) color = C.threadId;
        if (neg) dash = [2.5 / k, 3.5 / k];
        base = link ? base * 0.8 : ident ? 1.5 : faint ? 0.5 : 0.9;
        alpha *= faint && !inEgo && !isHl ? 0.25 : link ? 0.75 : 0.62;
        if (alpha > 0.3 && !faint && !link && particles.length < 600) particles.push({ e, g, hot: inEgo || isHl, color });
        ctx.globalCompositeOperation = "lighter";
      }
      ctx.globalAlpha = alpha;
      ctx.strokeStyle = color;
      ctx.lineWidth = (onPath ? 2.6 : isHl || inEgo ? Math.max(1.8, base) : base) / Math.sqrt(k);
      ctx.setLineDash(dash);
      ctx.beginPath();
      ctx.moveTo(g.ax, g.ay);
      ctx.quadraticCurveTo(g.cx, g.cy, g.bx, g.by);
      ctx.stroke();
      ctx.setLineDash([]);
      if (!link) {
        // arrowhead where the curve meets the target disc
        const tEnd = Math.max(0.5, 1 - (this._r(e.t) + 2.5 / k) / Math.max(1, g.d));
        const tip = bez(g.ax, g.ay, g.cx, g.cy, g.bx, g.by, tEnd);
        const tan = bezTangent(g.ax, g.ay, g.cx, g.cy, g.bx, g.by, tEnd);
        const ang = Math.atan2(tan.y, tan.x);
        const sz = (isHl || inEgo ? 7.5 : 6) / Math.sqrt(k);
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.moveTo(tip.x, tip.y);
        ctx.lineTo(tip.x - sz * Math.cos(ang - 0.42), tip.y - sz * Math.sin(ang - 0.42));
        ctx.lineTo(tip.x - sz * Math.cos(ang + 0.42), tip.y - sz * Math.sin(ang + 0.42));
        ctx.closePath();
        ctx.fill();
      }
      ctx.globalCompositeOperation = "source-over";
      const autoLabel = onPath || (inEgo && !hubFocus);
      if (autoLabel || (this.edgeLabels && alpha > 0.4)) {
        const mid = bez(g.ax, g.ay, g.cx, g.cy, g.bx, g.by, 0.5);
        const text = link ? `${e.count} · ${(e.types || []).slice(0, 2).map(t => t[0]).join(", ")}` : e.type;
        // focus/path predicates outrank ordinary node names; optional edge labels never displace a node name
        edgeLabelCands.push({ e, mid, text, priority: autoLabel ? 850000 : -1000 + (e.confidence || 0) * 100 + (e.count || 0), color: onPath || isHl ? C.accent : C.muted });
      }
    }
    if (motion) {
      // light running along each thread from source to target: the direction of the relation
      ctx.globalCompositeOperation = "lighter";
      const pr = 1.7 / Math.sqrt(k);
      for (const p of particles) {
        const ph = hash01(p.e.id);
        for (const off of p.hot ? [0, 0.33, 0.66] : [0]) {
          const t = ((now / 1000) * (p.hot ? 0.32 : 0.18) + ph + off) % 1;
          const q = bez(p.g.ax, p.g.ay, p.g.cx, p.g.cy, p.g.bx, p.g.by, t);
          ctx.globalAlpha = (p.hot ? 0.95 : 0.55) * Math.sin(Math.PI * t);
          ctx.fillStyle = C.spark;
          ctx.beginPath(); ctx.arc(q.x, q.y, p.hot ? pr * 1.3 : pr, 0, Math.PI * 2); ctx.fill();
        }
      }
      if (this.comet) {
        const segs = this._cometSegs();
        const c = this.comet;
        const p = ((now - c.start) % c.every) / c.ms;
        if (segs && p <= 1.15) {
          for (let i = 22; i >= 0; i--) {
            const q = p - i * 0.009;
            if (q < 0 || q > 1) continue;
            const pt = this._cometPoint(segs, q);
            ctx.globalAlpha = (1 - i / 23) * 0.9;
            ctx.fillStyle = i === 0 ? C.spark : C.threadId;
            ctx.beginPath(); ctx.arc(pt.x, pt.y, ((i === 0 ? 4.2 : 3.2) * (1 - i / 26)) / Math.sqrt(k), 0, Math.PI * 2); ctx.fill();
          }
        }
      }
      ctx.globalCompositeOperation = "source-over";
      ctx.globalAlpha = 1;
    }
    for (const n of this.nodes) {
      if (!this.visible(n) || !inView(n)) continue;
      const alpha = nodeAlpha(n);
      const r = this._r(n);
      ctx.globalAlpha = alpha;
      if (M) { this._star(ctx, n, r, alpha, C, k, ego, focus, now, motion); continue; }
      if (n.kind === "cluster") {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
        ctx.fillStyle = this.colorOf(n);
        ctx.globalAlpha = alpha * 0.22;
        ctx.fill();
        ctx.globalAlpha = alpha;
        // class composition ring
        const total = Object.values(n.labels || {}).reduce((s, v) => s + v, 0) || 1;
        let start = -Math.PI / 2;
        ctx.lineWidth = Math.max(2.5, r * 0.16);
        for (const [lab, cnt] of Object.entries(n.labels || {})) {
          const sweep = (cnt / total) * Math.PI * 2;
          ctx.beginPath();
          ctx.arc(n.x, n.y, r - ctx.lineWidth / 2, start, start + sweep);
          ctx.strokeStyle = this.labelColor(lab);
          ctx.stroke();
          start += sweep;
        }
        if (start < Math.PI * 1.5 - 0.01) {
          ctx.beginPath();
          ctx.arc(n.x, n.y, r - ctx.lineWidth / 2, start, Math.PI * 1.5);
          ctx.strokeStyle = C.muted;
          ctx.stroke();
        }
      } else {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
        ctx.fillStyle = this.colorOf(n);
        ctx.fill();
        ctx.lineWidth = 1.5 / Math.sqrt(k);
        ctx.strokeStyle = C.panel;
        ctx.stroke();
        if ((n.degree || 0) === 0) {
          ctx.setLineDash([3 / k, 3 / k]);
          ctx.beginPath();
          ctx.arc(n.x, n.y, r + 3 / Math.sqrt(k), 0, Math.PI * 2);
          ctx.strokeStyle = C.muted;
          ctx.lineWidth = 1 / Math.sqrt(k);
          ctx.stroke();
          ctx.setLineDash([]);
        }
      }
      const sel = this.selected && this.selected.id === n.id;
      if (sel || hl.nodes.has(n.id) || (this.hover && this.hover.id === n.id)) {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r + 3.5 / Math.sqrt(k), 0, Math.PI * 2);
        ctx.strokeStyle = sel ? C.text : C.accent;
        ctx.lineWidth = 2 / Math.sqrt(k);
        ctx.stroke();
      }
    }
    ctx.restore();
    ctx.globalAlpha = 1;

    // ---- cluster counts, drawn in screen space so they stay legible
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    for (const n of this.nodes) {
      if (n.kind !== "cluster" || !this.visible(n) || !inView(n)) continue;
      const rs = this._r(n) * k;
      if (rs < 9) continue;
      const s = this._toScreen(n.x, n.y);
      ctx.globalAlpha = nodeAlpha(n);
      ctx.font = `650 ${Math.min(15, Math.max(10, rs * 0.42))}px ${C.mono}`;
      ctx.fillStyle = C.text;
      ctx.fillText(n.size >= 10000 ? `${Math.round(n.size / 1000)}k` : String(n.size), s.x, s.y + 0.5);
    }
    ctx.globalAlpha = 1;

    // ---- screen-space labels with collision-free placement (budgeted: the best candidates only)
    let items = [];
    const obstacles = [];
    const labelH = 18;
    for (const n of this.nodes) {
      if (!this.visible(n) || !inView(n)) continue;
      const s = this._toScreen(n.x, n.y);
      const rs = Math.max(3, this._r(n) * k);
      obstacles.push({ id: "n:" + n.id, x: s.x - rs, y: s.y - rs, w: rs * 2, h: rs * 2 });
      const alpha = nodeAlpha(n);
      if (alpha < 0.3) continue;
      const w = n.tw + 14;
      const sel = this.selected && this.selected.id === n.id;
      const hov = this.hover && this.hover.id === n.id;
      let pr = n.kind === "cluster" ? 200 + Math.sqrt(n.size || 1) * 60 + rs : (n.degree || 0) * 100 + n.r;
      if (sel) pr = 1e6; else if (hov) pr = 9e5; else if (ego && ego.has(n.id)) pr = 8e5 + pr; else if (hl.nodes.has(n.id)) pr = 7e5 + pr;
      if (n.kind !== "cluster" && (n.degree || 0) === 0 && !sel && !hov) pr -= 1000;
      items.push({ id: "n:" + n.id, owner: "n:" + n.id, w, h: labelH, priority: pr, node: n, alpha,
        anchors: [{ x: s.x - w / 2, y: s.y + rs + 4 }, { x: s.x - w / 2, y: s.y - rs - 4 - labelH },
          { x: s.x + rs + 5, y: s.y - labelH / 2 }, { x: s.x - rs - 5 - w, y: s.y - labelH / 2 }] });
    }
    ctx.font = `500 10.5px ${C.mono}`;
    for (const c of edgeLabelCands) {
      const s = this._toScreen(c.mid.x, c.mid.y);
      if (s.x < -50 || s.x > this.w + 50 || s.y < -20 || s.y > this.h + 20) continue;
      const w = ctx.measureText(c.text).width + 10;
      const h = 15;
      items.push({ id: "e:" + c.e.id, w, h, priority: c.priority, edge: c, anchors: [{ x: s.x - w / 2, y: s.y - h / 2 },
        { x: s.x - w / 2, y: s.y - h - 2 }, { x: s.x - w / 2, y: s.y + 2 }] });
    }
    const candidates = items.length;
    // zoom-adaptive label budget: an overview names only its largest groups and hubs, detail grows as you zoom in
    const budget = Math.round(Math.min(this.labelBudget, 30 + 120 * k));
    const pinned = items.filter(i => i.priority >= 7e5);
    if (items.length > budget) items = [...pinned, ...items.filter(i => i.priority < 7e5).sort((a, b) => b.priority - a.priority).slice(0, Math.max(0, budget - pinned.length))];
    const placed = placeLabels(items, obstacles, 2);
    const byId = new Map(items.map(i => [i.id, i]));
    let nNodes = 0, nEdges = 0;
    for (const r of placed) {
      const it = byId.get(r.id);
      if (it.node) {
        nNodes++;
        ctx.globalAlpha = it.alpha;
        roundRect(ctx, r.x, r.y, r.w, r.h, 5);
        ctx.fillStyle = M ? C.labelBgM : C.labelBg;
        ctx.fill();
        ctx.strokeStyle = M ? C.labelLine : it.node.kind === "cluster" ? C.edge : C.border;
        ctx.lineWidth = 1;
        if (it.node.kind === "cluster" || M) ctx.setLineDash(M && it.node.kind !== "cluster" ? [] : [3, 2]);
        if (!M || it.node.kind === "cluster" || it.priority >= 8e5) ctx.stroke();
        ctx.setLineDash([]);
        ctx.font = M ? `${it.priority >= 8e5 ? "italic 600" : "500"} 13.5px ${C.serif}`
          : `${it.priority >= 8e5 ? 650 : it.node.kind === "cluster" ? 600 : 550} 12px ${C.sans}`;
        ctx.fillStyle = C.text;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(it.node.text, r.x + r.w / 2, r.y + r.h / 2 + 0.5);
      } else {
        nEdges++;
        ctx.globalAlpha = 0.95;
        roundRect(ctx, r.x, r.y, r.w, r.h, 4);
        ctx.fillStyle = C.labelBg;
        ctx.fill();
        ctx.font = `500 10.5px ${C.mono}`;
        ctx.fillStyle = it.edge.color;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(it.edge.text, r.x + r.w / 2, r.y + r.h / 2 + 0.5);
      }
    }
    ctx.globalAlpha = 1;
    this.placed = placed;
    this.labelCounts = { nodes: nNodes, edges: nEdges, candidates };
  }
}
