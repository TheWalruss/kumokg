"""KumoKG Studio: zero-build local HTTP + Server-Sent-Events server for Gate 1, Gate 2, the Explorer and exports.

Binds to 127.0.0.1 only, rejects foreign Host/Origin headers (DNS-rebinding / CSRF hardening), serves the static
pages from ``assets/studio`` and media thumbnails from ``.kumokg/media`` with path-traversal protection.
``GET /api/events`` streams ``graph_changed`` / gate events; mutations from ``kumokg patch`` or ``commit`` arrive via
``POST /api/notify`` (token-authenticated) and a ``graph.json`` mtime watcher as a fallback.
"""
from __future__ import annotations

import json
import mimetypes
import os
import queue
import secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from core.ir import Workspace, read_json, utcnow_iso, write_json

ASSETS_DIR = Path(__file__).resolve().parents[2] / "assets" / "studio"
PAGES = {"/gate1": "ontology-review.html", "/gate2": "edge-review.html", "/explorer": "explorer.html",
         "/analyzer": "analyzer.html", "/paths": "paths.html", "/collections": "collections.html"}
MAX_BODY = 8 * 1024 * 1024
# A theme is a folder with theme.css (linked into every page after styles.css) and the files it refers to, such as
# fonts. Only these types are served from it.
THEME_TYPES = {".css", ".json", ".woff2", ".woff", ".ttf", ".otf", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico", ".txt"}


class StudioState:
    def __init__(self, ws: Workspace, gate: str | None = None, blocking: bool = False, theme: Path | None = None):
        self.ws = ws
        self.theme = theme.resolve() if theme else None
        self.gate = gate
        self.blocking = blocking
        self.token = secrets.token_hex(16)
        self.done = threading.Event()
        self.result: dict[str, Any] = {}
        self.clients: list[queue.Queue] = []
        self.lock = threading.Lock()
        self.port = 0
        self.last_hash: str | None = None
        self._doctor_cache: tuple[str, dict] | None = None
        self.events_sent = 0
        self.client_log: list[dict[str, Any]] = []
        self._cache_lock = threading.Lock()
        self._cache_key: tuple | None = None
        self._kb = None
        self._gi = None
        self._vctx = None
        self._graph = None
        self._ont = None
        self._by_collection: dict[str, tuple[frozenset, Any, Any]] = {}

    # One read model per graph version, shared by all requests: parsing graph.json and rebuilding indexes per
    # request does not scale. The key covers every file the indexes read.
    def _files_key(self) -> tuple:
        ws = self.ws
        out = []
        for p in (ws.graph_path, ws.ontology_approved_path, ws.ontology_draft_path, ws.manifest_path, ws.chunks_path):
            try:
                st = p.stat()
                out.append((st.st_mtime_ns, st.st_size))
            except OSError:
                out.append(None)
        return tuple(out)

    def _ensure(self) -> None:
        key = self._files_key()
        if key == self._cache_key and self._kb is not None:
            return
        with self._cache_lock:
            key = self._files_key()
            if key == self._cache_key and self._kb is not None:
                return
            if not self.ws.graph_path.exists():
                raise FileNotFoundError("no committed graph yet: review at Gate 2, then `kumokg commit`")
            from core.kbindex import KBIndex
            from core.retrieval import GraphIndex
            from core.verifier import VerifyContext

            graph = self.ws.load_graph()
            ont = self.ws.load_ontology(True)
            kb = KBIndex(self.ws, graph=graph, ontology=ont)
            self._gi = GraphIndex(self.ws, graph=graph, ontology=ont)
            self._vctx = VerifyContext(self.ws)
            self._kb = kb
            self._graph, self._ont = graph, ont
            self._by_collection = {}
            self._cache_key = key

    # Collections (core.collection) narrow the read model to some sources. Each collection's indexes are built from
    # the filtered graph once per graph version and source list. None means the workspace default; "all" the whole graph.
    def indexes(self, collection: str | None = None) -> tuple[Any, Any]:
        from core.collection import filter_graph, scope

        self._ensure()
        cid, docs, shared = scope(self.ws, collection)
        if docs is None:
            return self._kb, self._gi
        fdocs = (frozenset(docs), frozenset(shared))
        with self._cache_lock:
            hit = self._by_collection.get(cid)
            if hit and hit[0] == fdocs:
                return hit[1], hit[2]
            from core.kbindex import KBIndex
            from core.retrieval import GraphIndex

            graph = filter_graph(self._graph, docs, shared)
            kb = KBIndex(self.ws, graph=graph, ontology=self._ont)
            kb.sources = [s for s in kb.sources if s.doc_id in docs]
            gi = GraphIndex(self.ws, graph=graph, ontology=self._ont)
            self._by_collection[cid] = (fdocs, kb, gi)
            return kb, gi

    def kb(self, collection: str | None = None):
        return self.indexes(collection)[0]

    def gi(self, collection: str | None = None):
        return self.indexes(collection)[1]

    def vctx(self):
        self._ensure()
        return self._vctx

    def warm(self) -> None:
        """Build the read model and the default cluster tree in the background, so the first page load is quick."""
        def run() -> None:
            try:
                self.kb().view({})
            except Exception:
                pass
        threading.Thread(target=run, name="kumokg-studio-warm", daemon=True).start()

    def broadcast(self, event: dict[str, Any]) -> int:
        event = {"ts": utcnow_iso(), **event}
        if event.get("type") == "graph_changed":
            if event.get("graph_hash") and event["graph_hash"] == self.last_hash and event.get("reason") == "watch":
                return 0
            self.last_hash = event.get("graph_hash") or self.last_hash
            self._doctor_cache = None
        with self.lock:
            clients = list(self.clients)
        for q in clients:
            q.put(event)
        self.events_sent += 1
        return len(clients)

    def finish(self, result: dict[str, Any]) -> None:
        self.result = result
        if self.blocking:
            self.done.set()


# --------------------------------------------------------------------------------------------
# Data helpers
# --------------------------------------------------------------------------------------------


def mapping_preview(ws: Workspace, ont) -> list[dict[str, Any]]:
    from core.modality_router import load_semistructured, read_table
    from core.structured_compiler import _iter_pattern

    m = ws.load_manifest()
    out = []
    for mp in ont.structured_mappings:
        rec = None
        if mp.kind in ("table", "json", "notebook"):
            rec = m.source_by_id(mp.source)
        rows: list[dict[str, Any]] = []
        columns: list[str] = []
        try:
            if mp.kind == "table" and rec:
                columns, all_rows = read_table(Path(rec.path), mp.table)
                rows = all_rows[:3]
            elif mp.kind == "json" and rec:
                objs = _iter_pattern(load_semistructured(Path(rec.path)), mp.table)[:3]
                rows = [{k: (v if not isinstance(v, (dict, list)) else json.dumps(v)[:60]) for k, v in o.items()} for _, o in objs]
                columns = sorted({k for r in rows for k in r})
        except Exception as exc:  # preview must never break Gate 1
            rows = [{"error": str(exc)}]
            columns = ["error"]
        out.append({"mapping_id": mp.mapping_id, "kind": mp.kind, "source_name": rec.name if rec else mp.source,
                    "columns": columns, "rows": [{c: (str(r.get(c))[:80] if r.get(c) is not None else "") for c in columns} for r in rows]})
    return out


def _context(text: str, a: int, b: int, n: int) -> dict[str, str]:
    """Context window around a match, trimmed to whole words."""
    s, e = max(0, a - n), min(len(text), b + n)
    before, after = text[s:a], text[b:e]
    if s > 0 and " " in before:
        before = before.split(" ", 1)[1]
    if e < len(text) and " " in after:
        after = after.rsplit(" ", 1)[0]
    return {"before": before, "match": text[a:b], "after": after}


def enrich_evidence(ws: Workspace, ev: dict[str, Any], ctx, docs: dict[str, str], context_chars: int = 220) -> dict[str, Any]:
    from core.modality_router import cell_source, load_semistructured, resolve_pointer
    from core.verifier import verify_evidence
    from core.ir import parse_evidence
    from core.worker_pool import find_span

    d = dict(ev)
    d["source_name"] = docs.get(ev["doc_id"], ev["doc_id"])
    try:
        d["check"] = verify_evidence(parse_evidence(ev), ctx)
    except Exception as exc:
        d["check"] = {"status": "rejected", "detail": str(exc)}
    kind = ev["kind"]
    try:
        if kind == "text":
            ch = ctx.chunks.get(ev["chunk_id"])
            if ch:
                span = find_span(ch.text, ev["verbatim_quote"])
                if span:
                    d["context"] = _context(ch.text, span[0], span[1], context_chars)
                d["page_or_span"] = ch.page_or_span
        elif kind == "web":
            text = ctx.web_text(ev["doc_id"])
            span = find_span(text, ev["verbatim_quote"])
            if span:
                d["context"] = _context(text, span[0], span[1], context_chars)
        elif kind == "table":
            rows = ctx.table_rows(ev["doc_id"], ev["sheet_or_table"])
            row = rows[ev["row_index"]] if 0 <= ev["row_index"] < len(rows) else {}
            d["row"] = {"columns": list(row.keys()), "values": [str(v) if v is not None else "" for v in row.values()]}
        elif kind == "json":
            doc = ctx.semi_doc(ev["doc_id"])
            parent_ptr = ev["json_pointer"].rsplit("/", 1)[0]
            parent = resolve_pointer(doc, parent_ptr) if parent_ptr else doc
            d["parent"] = json.dumps(parent, ensure_ascii=False, default=str, indent=1)[:900]
            d["path"] = [p for p in ev["json_pointer"].split("/")[1:]]
        elif kind == "notebook":
            cells = ctx.notebook(ev["doc_id"]).get("cells", [])
            if 0 <= ev["cell_index"] < len(cells):
                d["cell_source"] = cell_source(cells[ev["cell_index"]])[:2000]
        elif kind == "image":
            d["media_url"] = "/media/" + Path(ev["image_path"]).name
    except Exception as exc:
        d["enrich_error"] = str(exc)
    return d


def workspace_label(root: Path) -> str:
    """Short human label for a workspace folder: ``.kumokg_alice_demo`` -> ``alice_demo``."""
    name = root.name.lstrip(".")
    for prefix in ("kumokg_", "kumokg-"):
        if name.startswith(prefix) and len(name) > len(prefix):
            name = name[len(prefix):]
    return name or root.name


def active_sources(ws: Workspace, audit: dict[str, Any]) -> list[dict[str, Any]]:
    """Usable sources grouped by file kind, with page and chunk counts (excluded files never count as active)."""
    from collections import Counter

    chunks = Counter(c.doc_id for c in ws.load_chunks().values())
    groups: dict[str, dict[str, Any]] = {}
    for f in audit.get("files", []):
        if not f.get("doc_id") or f.get("status") not in ("usable", "needs_ocr_or_vlm"):
            continue
        kind = "WEB" if f.get("modality") == "web" else (f.get("ext") or "").lstrip(".").upper() or "FILE"
        g = groups.setdefault(kind, {"kind": kind, "modality": f.get("modality"), "files": 0, "pages": 0, "chunks": 0,
                                     "needs_ocr_or_vlm": 0})
        g["files"] += 1
        g["pages"] += int((f.get("details") or {}).get("page_count") or 0)
        g["chunks"] += chunks.get(f["doc_id"], 0)
        g["needs_ocr_or_vlm"] += f.get("status") == "needs_ocr_or_vlm"
    return sorted(groups.values(), key=lambda g: (-g["files"], g["kind"]))


def qs_limit(path: str, key: str, default: int) -> int:
    try:
        return int(parse_qs(urlparse(path).query).get(key, [default])[-1])
    except ValueError:
        return default


def entity_surfaces(ont, nodes: dict[str, Any], node_id: str | None, name: str, extra: Any = ()) -> list[str]:
    """Every surface form an entity may take in a quote (canonical, graph aliases, alias rules, raw claim names)."""
    from core.ir import normalize_name

    forms = {name, *extra}
    node = nodes.get(node_id) if node_id else None
    if node is not None:
        forms.update(node.aliases)
    key = normalize_name(name)
    for rule in (ont.alias_rules if ont else []):
        if normalize_name(rule.canonical) == key:
            forms.update(rule.aliases)
    return sorted({f.strip() for f in forms if f and len(f.strip()) >= 2}, key=lambda s: (-len(s), s))


# --------------------------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "KumoKGStudio/0.1"
    state: StudioState
    collection: str | None = None  # ?collection= of the current request (core.collection); None: the default

    def kb(self):
        return self.state.kb(self.collection)

    def gi(self):
        return self.state.gi(self.collection)

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the CLI quiet
        if os.environ.get("KUMOKG_STUDIO_LOG"):
            super().log_message(fmt, *args)

    # utils -----------------------------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj: Any, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, code: int, msg: str, hint: str | None = None) -> None:
        payload = {"ok": False, "error": msg}
        if hint:
            payload["hint"] = hint
        self._json(payload, code)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]")
        if host not in ("127.0.0.1", "localhost", "::1"):
            return False
        origin = self.headers.get("Origin")
        if origin and self.command == "POST":
            o = urlparse(origin)
            return o.hostname in ("127.0.0.1", "localhost") and (o.port or 80) == self.state.port
        return True

    def _read_body(self) -> bytes:
        """Consume the declared request body before any reply, including rejections. Closing a socket that still
        holds unread request bytes makes the OS send a TCP reset, which can destroy the response in flight."""
        try:
            n = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            n = 0
        if n > MAX_BODY:
            left = min(n, 4 * MAX_BODY)  # drain a bounded amount, then refuse and close
            while left > 0:
                chunk = self.rfile.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
            self.close_connection = True
            raise ValueError("request body too large")
        return self.rfile.read(n) if n else b""

    # routing ---------------------------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._error(403, "forbidden host")
        url = urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        qs = {k: v[-1] for k, v in parse_qs(url.query).items()}
        self.collection = qs.get("collection") or None
        try:
            if path == "/":
                # keep the query, so a link such as /?collection=jung opens that collection
                return self._redirect(self._default_page() + (f"?{url.query}" if url.query else ""))
            if path in PAGES:
                return self._static(PAGES[path])
            if path.startswith("/assets/"):
                return self._static(unquote(path[len("/assets/"):]))
            if path.startswith("/theme/"):
                return self._theme(unquote(path[len("/theme/"):]))
            if path.startswith("/media/"):
                return self._media(unquote(path[len("/media/"):]))
            if path == "/api/events":
                return self._sse()
            api = {
                "/api/status": self.api_status, "/api/ontology": self.api_ontology, "/api/candidates": self.api_candidates,
                "/api/graph": self.api_graph, "/api/doctor": self.api_doctor, "/api/search": self.api_search,
                "/api/adapters": self.api_adapters, "/api/communities": self.api_communities, "/api/history": self.api_history,
                "/api/client-log": self.api_client_log_get, "/api/view": self.api_view, "/api/cluster": self.api_cluster,
                "/api/link": self.api_link, "/api/sources": self.api_sources, "/api/table": self.api_table,
                "/api/suggest": self.api_suggest, "/api/paths": self.api_paths, "/api/epigraph": self.api_epigraph,
                "/api/collections": self.api_collections, "/api/style": self.api_style,
                "/api/theme-images": self.api_theme_images, "/api/persona": self.api_persona,
            }
            if path in api:
                return api[path](qs)
            if path.startswith("/api/evidence/"):
                return self.api_evidence(unquote(path[len("/api/evidence/"):]))
            if path.startswith("/api/proposal/"):
                return self.api_proposal(unquote(path[len("/api/proposal/"):]))
            return self._error(404, f"no route {path}")
        except FileNotFoundError as exc:
            return self._error(409, str(exc))
        except (KeyError, ValueError) as exc:
            return self._error(400, f"bad request: {exc}")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return None
        except Exception as exc:  # never drop the connection without a response
            return self._error(500, f"internal error ({type(exc).__name__}): {exc}")

    def do_POST(self) -> None:
        try:
            raw = self._read_body()
        except ValueError as exc:
            return self._error(413, str(exc))
        if not self._host_ok():
            return self._error(403, "forbidden host or origin")
        url = urlparse(self.path)
        path = url.path.rstrip("/")
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._error(400, f"invalid JSON body: {exc}")
        self.collection = (parse_qs(url.query).get("collection") or [None])[-1] or (
            body.get("collection") if isinstance(body, dict) and isinstance(body.get("collection"), str) else None)
        routes = {"/api/ontology/approve": self.api_approve, "/api/edges/decide": self.api_decide,
                  "/api/export": self.api_export, "/api/notify": self.api_notify,
                  "/api/contradictions/resolve": self.api_resolve_contradiction, "/api/client-log": self.api_client_log_post,
                  "/api/query": self.api_query, "/api/collections/save": self.api_collection_save,
                  "/api/collections/delete": self.api_collection_delete, "/api/persona/preview": self.api_persona_preview}
        if path not in routes:
            return self._error(404, f"no route {path}")
        try:
            return routes[path](body)
        except FileNotFoundError as exc:
            return self._error(409, str(exc))
        except (KeyError, ValueError) as exc:
            return self._error(400, str(exc))
        except Exception as exc:
            return self._error(500, f"internal error ({type(exc).__name__}): {exc}")

    def _redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _default_page(self) -> str:
        st = self.state
        if st.gate == "gate1":
            return "/gate1"
        if st.gate == "gate2":
            return "/gate2"
        ws = st.ws
        if ws.graph_path.exists():
            return "/explorer"
        if ws.verify_path.exists():
            return "/gate2"
        if ws.ontology_draft_path.exists() and not ws.ontology_approved_path.exists():
            return "/gate1"
        return "/explorer"

    def _static(self, name: str) -> None:
        target = (ASSETS_DIR / name).resolve()
        if not target.is_relative_to(ASSETS_DIR.resolve()) or not target.is_file():
            return self._error(404, "asset not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".js":
            ctype = "text/javascript"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        body = target.read_bytes()
        if target.suffix == ".html" and self.state.theme and (self.state.theme / "theme.css").is_file():
            body = body.replace(b"</head>", b'  <link rel="stylesheet" href="/theme/theme.css">\n</head>', 1)
        self._send(200, body, ctype, {
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                       "script-src 'self'; connect-src 'self'; frame-ancestors 'none'"})

    def _theme(self, name: str) -> None:
        root = self.state.theme
        if not root:
            return self._error(404, "no theme")
        target = (root / name).resolve()
        if not target.is_relative_to(root) or not target.is_file() or target.suffix.lower() not in THEME_TYPES:
            return self._error(404, "theme file not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix.lower() == ".woff2":
            ctype = "font/woff2"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype, {"Cache-Control": "max-age=3600"})

    def _media(self, name: str) -> None:
        media = self.state.ws.media_dir.resolve()
        target = (media / name).resolve()
        if not target.is_relative_to(media) or not target.is_file():
            return self._error(404, "media not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if not ctype.startswith("image/"):
            return self._error(403, "only images are served")
        self._send(200, target.read_bytes(), ctype)

    def _sse(self) -> None:
        q: queue.Queue = queue.Queue()
        with self.state.lock:
            self.state.clients.append(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            hello = {"type": "hello", "graph_hash": self.state.last_hash, "gate": self.state.gate, "ts": utcnow_iso()}
            self.wfile.write(f"retry: 2000\nevent: hello\ndata: {json.dumps(hello)}\n\n".encode())
            self.wfile.flush()
            while not self.state.done.is_set():
                try:
                    ev = q.get(timeout=10)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(f"event: {ev.get('type', 'message')}\ndata: {json.dumps(ev, default=str)}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with self.state.lock:
                if q in self.state.clients:
                    self.state.clients.remove(q)

    # GET APIs --------------------------------------------------------------------------
    def api_status(self, qs: dict) -> None:
        ws = self.state.ws
        m = ws.load_manifest()
        g = read_json(ws.graph_path, {}) or {}
        ont = ws.load_ontology(True) or ws.load_ontology(False)
        self._json({"ok": True, "workspace": str(ws.root), "workspace_name": workspace_label(ws.root), "phase": m.phase,
                    "mode": m.mode, "tier": m.extraction_tier, "gates": m.gates, "gate": self.state.gate,
                    "blocking": self.state.blocking, "classes": sorted(ont.class_names()) if ont else [],
                    "graph": {"nodes": len(g.get("nodes", [])), "edges": len(g.get("edges", [])),
                              "hash": (g.get("meta") or {}).get("content_hash")},
                    "sse_clients": len(self.state.clients)})

    def api_ontology(self, qs: dict) -> None:
        ws = self.state.ws
        draft = ws.load_ontology(False)
        approved = ws.load_ontology(True)
        use_approved = approved is not None and (
            draft is None or ws.ontology_approved_path.stat().st_mtime_ns >= ws.ontology_draft_path.stat().st_mtime_ns)
        ont = approved if use_approved else draft
        if ont is None:
            raise FileNotFoundError("no ontology draft yet: run `kumokg propose-ontology`")
        audit = read_json(ws.audit_path, {}) or {}
        m = ws.load_manifest()
        excluded = [{"name": Path(x["path"]).name if not str(x["path"]).startswith("http") else x["path"],
                     "doc_id": x.get("doc_id"), "reason": x["reason"], "detail": x.get("detail", "")}
                    for x in audit.get("excluded_sources", [])]
        self._json({"ok": True, "ontology": ont.model_dump(mode="json"), "approved": approved is not None,
                    "source": "approved" if use_approved else "draft", "draft_newer": approved is not None and not use_approved,
                    "approved_fingerprint": approved.fingerprint() if approved else None,
                    "mapping_preview": mapping_preview(ws, ont), "docs": ws.source_names(m),
                    "audit": {"sources_scanned": audit.get("sources_scanned"), "modality_breakdown": audit.get("modality_breakdown"),
                              "excluded": len(excluded), "needs_ocr_or_vlm": len(audit.get("needs_ocr_or_vlm", [])),
                              "active": active_sources(ws, audit), "excluded_sources": excluded,
                              "duplicates": audit.get("duplicates", [])}})

    def _graph_edges_by_proposal(self, proposals: list[dict] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """proposal id -> committed edge (by proposal id, else by identical triple), plus the full edge map."""
        from core.verifier import committed_edge_for, index_edges

        g = self.state.ws.load_graph()
        by_ref, by_triple = index_edges(g.edges)
        by_prop = dict(by_ref)
        for p in proposals or []:
            if p["proposal_id"] not in by_prop:
                e = committed_edge_for(p["proposal_id"], p["source"].get("id"), p["predicate"], p["target"].get("id"),
                                       by_ref, by_triple)
                if e is not None:
                    by_prop[p["proposal_id"]] = e
        return by_prop, g.edge_map()

    def api_candidates(self, qs: dict) -> None:
        from core.patcher import contradiction_resolved

        ws = self.state.ws
        rep = read_json(ws.verify_path, None)
        if rep is None:
            raise FileNotFoundError("no verify-report.json yet: run `kumokg verify`")
        decisions = ws.load_decisions()
        m = ws.load_manifest()
        docs = ws.source_names(m)
        by_prop, edges = self._graph_edges_by_proposal(rep["proposals"])
        contradictions = []
        open_refs: set[str] = set()
        for c in rep["contradictions"]:
            resolved = contradiction_resolved(c, decisions, edges)
            if not resolved:
                open_refs.update(v["ref"] for v in c["values"])
            contradictions.append({**c, "resolved": resolved,
                                   "values": [{**v, "decision": (decisions.get(v["ref"]) or {}).get("decision")} for v in c["values"]]})
        proposals = []
        for p in rep["proposals"]:
            d = decisions.get(p["proposal_id"])
            ge = by_prop.get(p["proposal_id"])
            proposals.append({k: p[k] for k in ("proposal_id", "source", "target", "predicate", "valid_from", "valid_to",
                                                 "bucket", "status", "confidence", "docs", "modalities", "extractors",
                                                 "reasons", "best_verdict", "ontology")}
                             | {"evidence_count": len(p["evidence"]), "candidate_count": len(p["candidate_ids"]),
                                "quote": next((e.get("verbatim_quote") or e.get("element_description") or "" for e in p["evidence"]), ""),
                                "decision": d, "graph_edge_id": ge.id if ge else None, "graph_status": ge.status if ge else None,
                                "open_conflict": p["proposal_id"] in open_refs})
        decided = sum(1 for p in rep["proposals"] if p["proposal_id"] in decisions)
        self._json({"ok": True, "summary": rep["summary"], "threshold": rep["threshold"], "proposals": proposals,
                    "contradictions": contradictions, "schema_extensions": rep["proposed_schema_extensions"],
                    "ambiguous": rep["entity_resolution"]["ambiguous_pairs"], "docs": docs,
                    "decided": decided, "decisions_total": len(decisions), "graph_exists": ws.graph_path.exists()})

    def api_proposal(self, pid: str) -> None:
        from core.ir import normalize_name
        from core.patcher import contradiction_resolved
        from core.verifier import VerifyContext

        ws = self.state.ws
        rep = read_json(ws.verify_path, {}) or {}
        props = {x["proposal_id"]: x for x in rep.get("proposals", [])}
        p = props.get(pid)
        if p is None:
            raise KeyError(pid)
        ctx = VerifyContext(ws)
        docs = ws.source_names()
        decisions = ws.load_decisions()
        graph = ws.load_graph()
        nodes = graph.node_map()
        by_prop, edges = self._graph_edges_by_proposal(rep.get("proposals", []))
        ont = ws.load_ontology(True)
        raw = {c.candidate_id: c for c in ws.load_candidates()} if p.get("candidate_ids") else {}
        src_extra, tgt_extra = set(), set()
        for cid in p.get("candidate_ids", []):
            c = raw.get(cid)
            if c is None or c.object is None:
                continue
            swapped = normalize_name(c.subject.name) == normalize_name(p["target"]["name"])
            (tgt_extra if swapped else src_extra).add(c.subject.name)
            (src_extra if swapped else tgt_extra).add(c.object.name)
        out = dict(p)
        out["evidence"] = [enrich_evidence(ws, e, ctx, docs) for e in p["evidence"]]
        out["decision"] = decisions.get(pid)
        out["surfaces"] = {"source": entity_surfaces(ont, nodes, p["source"]["id"], p["source"]["name"], src_extra),
                           "target": entity_surfaces(ont, nodes, p["target"]["id"], p["target"]["name"], tgt_extra)}
        ge = by_prop.get(pid)
        out["graph_edge"] = ({"id": ge.id, "status": ge.status, "valid_from": ge.valid_from, "valid_to": ge.valid_to,
                              "superseded_by": ge.superseded_by} if ge else None)
        contradictions = []
        for c in rep.get("contradictions", []):
            if not any(v["ref"] == pid for v in c["values"]):
                continue
            values = []
            for v in c["values"]:
                e = edges.get(v["ref"]) or by_prop.get(v["ref"])
                if e is None and v["ref"] in props:
                    t = props[v["ref"]]["target"]["id"]
                    e = next((x for x in graph.edges if x.source_id == c["source_id"] and x.type == c["predicate"]
                              and x.target_id == t and x.status == "approved"), None)
                values.append({**v, "decision": (decisions.get(v["ref"]) or {}).get("decision"), "is_proposal": v["ref"] in props,
                               "graph": ({"id": e.id, "status": e.status, "valid_from": e.valid_from, "valid_to": e.valid_to}
                                         if e else None)})

            def when(x):
                return (x["graph"] or {}).get("valid_from") or x.get("valid_from")

            dated = sorted((x for x in values if when(x)), key=when)
            undated = [x for x in values if not when(x)]
            active_later = [x for x in values if x["graph"] and x["graph"]["status"] == "approved" and x["graph"]["valid_from"]]
            contradictions.append({**c, "values": values, "resolved": contradiction_resolved(c, decisions, edges),
                                   "suggested_order": [x["ref"] for x in dated + undated],
                                   "suggested_switch_at": active_later[-1]["graph"]["valid_from"] if active_later else None})
        out["contradictions"] = contradictions
        self._json({"ok": True, "proposal": out})

    def api_graph(self, qs: dict) -> None:
        gi = self.gi()
        view = gi.view(as_of=qs.get("as_of") or None, include_superseded=qs.get("include_superseded") in ("1", "true"))
        self.state.last_hash = self.state.last_hash or view["graph_hash"]
        self._json({"ok": True, **view})

    def api_doctor(self, qs: dict) -> None:
        from core.verifier import doctor

        ws = self.state.ws
        g = read_json(ws.graph_path, {}) or {}
        key = (g.get("meta") or {}).get("content_hash", "") + "".join(
            str(p.stat().st_mtime_ns) if p.exists() else "0" for p in (ws.verify_path, ws.decisions_path))
        if self.state._doctor_cache and self.state._doctor_cache[0] == key and qs.get("refresh") != "1":
            return self._json(self.state._doctor_cache[1])
        card = doctor(ws, deep=qs.get("deep") == "1")
        payload = {"ok": True, **card}
        self.state._doctor_cache = (key, payload)
        self._json(payload)

    def api_search(self, qs: dict) -> None:
        from core.retrieval import query

        q = qs.get("q", "").strip()
        if not q:
            raise ValueError("missing q")
        res = query(self.state.ws, q, mode=qs.get("mode", "local"), hops=int(qs.get("hops", 2)),
                    as_of=qs.get("as_of") or None, max_tokens=int(qs.get("max_tokens", 1500)), fmt="json", gi=self.gi())
        kb = self.kb()
        ids = {n for p in res.get("paths") or [] for n in p} | {n["id"] for n in res.get("nodes", [])}
        res["names"] = {n: kb.name(n) for n in ids}
        self._json({"ok": True, **res})

    def api_evidence(self, item_id: str) -> None:
        ws = self.state.ws
        gi = self.gi()
        info = gi.evidence_for(item_id)
        ctx = self.state.vctx()
        info["evidence"] = [enrich_evidence(ws, {k: v for k, v in e.items() if k not in ("source_name", "citation", "context", "media_url")}, ctx, gi.docs)
                            | {"citation": e.get("citation")} for e in info["evidence"]]
        ont = ws.load_ontology(True)
        if info["kind"] == "edge":
            info["surfaces"] = {"source": entity_surfaces(ont, gi.nodes, info["source"], info["source_name"]),
                                "target": entity_surfaces(ont, gi.nodes, info["target"], info["target_name"])}
        else:
            info["surfaces"] = {"source": entity_surfaces(ont, gi.nodes, info["id"], info["name"]), "target": []}
            info["incident"] = self.kb().incident(item_id, limit=int(qs_limit(self.path, "relations", 200)))
        from core.patcher import history

        info["history"] = history(ws, item_id, limit=20)
        self._json({"ok": True, **info})

    def api_communities(self, qs: dict) -> None:
        self._json({"ok": True, "communities": self.gi().communities(qs.get("as_of") or None)})

    # scalable read model -------------------------------------------------------------------
    def api_view(self, qs: dict) -> None:
        """Filtered, budgeted Explorer view: clusters fold what does not fit (see core.kbindex)."""
        from core.kbindex import _csv

        kb = self.kb()
        view = kb.view(qs, expanded=_csv(qs.get("expanded")), collapsed=_csv(qs.get("collapsed")),
                       reveal=_csv(qs.get("reveal")), budget=int(qs.get("budget") or 150))
        self.state.last_hash = self.state.last_hash or view["graph_hash"]
        self._json({"ok": True, **view})

    def api_cluster(self, qs: dict) -> None:
        self._json({"ok": True, **self.kb().cluster(qs, qs["id"], limit=int(qs.get("limit", 200)))})

    def api_link(self, qs: dict) -> None:
        self._json({"ok": True, **self.kb().link(qs, qs["a"], qs["b"], limit=int(qs.get("limit", 100)))})

    def api_suggest(self, qs: dict) -> None:
        self._json({"ok": True, "items": self.kb().suggest(qs.get("q", ""), limit=int(qs.get("limit", 12)))})

    def api_epigraph(self, qs: dict) -> None:
        """A short verbatim quote for the mystical style's epigraph (assets/studio/mystic.js): evidence of an active
        relation that touches one of `names` ("|"-separated; any entity when empty) or uses one of `predicates`, between
        `min` and `max` characters long. `n` is a counter: the same n gives the same quote, so the client can rotate."""
        from core.ir import normalize_name

        gi = self.gi()
        names = {normalize_name(x) for x in (qs.get("names") or "").split("|") if x.strip()}
        preds = {p for p in (qs.get("predicates") or "").split(",") if p}
        lo, hi = int(qs.get("min", 60)), int(qs.get("max", 220))
        nodes = gi.graph.node_map()
        pool = []
        for e in gi.graph.edges:
            if not e.active_at(None) or e.source_id not in nodes or e.target_id not in nodes:
                continue
            s, t = nodes[e.source_id], nodes[e.target_id]
            named = bool(names) and (normalize_name(s.canonical_name) in names or normalize_name(t.canonical_name) in names)
            if not (named or (preds and e.type in preds) or (not names and not preds)):
                continue
            for ev in e.evidence:
                q = " ".join((getattr(ev, "verbatim_quote", "") or "").split())
                # verbatim, but not text that reads badly out of context (typed accents, markup, table pipes)
                if lo <= len(q) <= hi and q[0].isupper() and not any(c in q for c in "`|<>[]{}_*"):
                    pool.append((e, s, t, ev, q))
        if not pool:
            return self._json({"ok": True, "epigraph": None, "pool": 0})
        pool.sort(key=lambda x: (x[0].id, x[4]))
        e, s, t, ev, q = pool[(int(qs.get("n", 0)) * 7919) % len(pool)]
        self._json({"ok": True, "pool": len(pool), "epigraph": {
            "quote": q, "source_name": gi.docs.get(ev.doc_id, ev.doc_id), "page_no": getattr(ev, "page_no", None),
            "edge": e.id, "type": e.type, "source": s.id, "source_name_entity": s.canonical_name,
            "target": t.id, "target_name": t.canonical_name}})

    def api_paths(self, qs: dict) -> None:
        """Shortest paths between two entities (by id), with the quote behind every hop."""
        res = self.kb().paths(qs, qs["from"], qs["to"], k=int(qs.get("k", 5)), max_hops=int(qs.get("hops", 6)),
                                    directed=qs.get("directed") in ("1", "true"),
                                    skip_catalogue=qs.get("catalogue") not in ("1", "true"))
        self._json({"ok": True, **res})

    def api_sources(self, qs: dict) -> None:
        """Per-source sizes and graph yield (entities, relations, evidence references) plus linked bibliography."""
        ws = self.state.ws
        if ws.graph_path.exists():
            rows = self.kb().source_stats()
        else:
            from collections import Counter

            audit = {f.get("doc_id"): f for f in (read_json(ws.audit_path, {}) or {}).get("files", []) if f.get("doc_id")}
            chunks = Counter(c.doc_id for c in ws.load_chunks().values()) if ws.chunks_path.exists() else Counter()
            rows = [{"doc_id": s.doc_id, "name": s.name, "path": s.path, "rel_path": s.rel_path, "ext": s.ext,
                     "modality": s.modality, "size_bytes": s.size_bytes, "status": s.status,
                     "pages": int(((audit.get(s.doc_id) or {}).get("details") or {}).get("page_count") or 0),
                     "chunks": chunks.get(s.doc_id, 0), "entities": None, "relations": None, "references": None,
                     "bibliography": {"nodes": [], "triples": [], "summaries": []}, "top_entities": {}}
                    for s in ws.load_manifest().sources]
        self._json({"ok": True, "sources": rows, "graph": ws.graph_path.exists()})

    def api_table(self, qs: dict) -> None:
        res = self.kb().table(qs.get("kind", "entities"), qs.get("filter", ""), qs.get("sort") or None,
                                    qs.get("desc") in ("1", "true"), int(qs.get("offset", 0)), int(qs.get("limit", 50)))
        self._json({"ok": True, **res})

    def api_history(self, qs: dict) -> None:
        from core.patcher import history

        self._json({"ok": True, "changes": history(self.state.ws, qs.get("id") or None, int(qs.get("limit", 50)))})

    def api_adapters(self, qs: dict) -> None:
        from adapters.base import load_registry

        self._json({"ok": True, "adapters": load_registry()})

    # collections ---------------------------------------------------------------------------
    def api_collections(self, qs: dict) -> None:
        """Collections with their full definitions, the current one, and every source (for the picker and the
        Collections page)."""
        from core import collection as col

        ws = self.state.ws
        data = col.load(ws)
        try:
            current, stale = col.current_id(ws, self.collection), False
        except ValueError:  # e.g. a collection deleted in another tab: the client falls back to the default
            current, stale = col.current_id(ws, None), True
        members = {c["id"]: col.doc_ids(ws, c) for c in data["collections"]}
        shared = {c["id"]: col.doc_ids(ws, c, "shared") for c in data["collections"]}
        names = ws.source_names() if ws.manifest_path.exists() else {}
        sources = [{"doc_id": s.doc_id, "name": s.name, "title": names.get(s.doc_id, s.name), "rel_path": s.rel_path,
                    "collections": [cid for cid, docs in members.items() if s.doc_id in docs],
                    "shared_in": [cid for cid, docs in shared.items() if s.doc_id in docs]}
                   for s in (ws.load_manifest().sources if ws.manifest_path.exists() else [])]
        self._json({"ok": True, "default": data["default"] or col.ALL, "current": current, "stale": stale, "all": col.ALL,
                    "collections": [{**c, "source_count": len(members[c["id"]])} for c in data["collections"]],
                    "sources": sorted(sources, key=lambda s: s["title"].lower()),
                    "persona_template": col.PERSONA_TEMPLATE, "persona_placeholders": col.PERSONA_PLACEHOLDERS})

    def api_style(self, qs: dict) -> None:
        """The mystical style's settings for the current collection: the theme's mystic.json with the collection's
        `style` keys on top. `enabled` is false for a collection with "mystic": false and for "all" when the workspace
        has collections (the unfiltered view is plain)."""
        from core import collection as col

        ws = self.state.ws
        base = {}
        if self.state.theme and (self.state.theme / "mystic.json").is_file():
            try:
                base = json.loads((self.state.theme / "mystic.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                base = {}
        cid = col.current_id(ws, self.collection)
        c = col.get(ws, cid)
        enabled = (c.get("mystic", True) is not False) if c else not col.load(ws)["collections"]
        self._json({"ok": True, "collection": cid, "enabled": enabled, "style": {**base, **((c or {}).get("style") or {})},
                    "theme": base})

    def api_theme_images(self, qs: dict) -> None:
        """Images in the theme folder, for choosing backdrops and plates on the Collections page. A `credits.json`
        beside images ({"file.jpg": {"credit": "...", "href": "..."}}) gives each one its credit and link."""
        root = self.state.theme
        imgs = []
        if root:
            credits: dict[Path, dict] = {}
            for p in sorted(root.rglob("*")):
                if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".svg"):
                    if p.parent not in credits:
                        credits[p.parent] = read_json(p.parent / "credits.json", {}) or {}
                    c = credits[p.parent].get(p.name) or {}
                    imgs.append({"src": "/theme/" + p.relative_to(root).as_posix(), "name": p.name,
                                 "credit": c.get("credit"), "href": c.get("href")})
        self._json({"ok": True, "images": imgs})

    def api_collection_save(self, body: dict) -> None:
        from core import collection as col

        stored = col.upsert(self.state.ws, body.get("item") or {}, previous_id=body.get("previous_id") or None,
                            make_default=bool(body.get("make_default")))
        self.state.broadcast({"type": "collections_changed", "id": stored["id"]})
        self._json({"ok": True, "collection": stored})

    def api_persona(self, qs: dict) -> None:
        """The current collection's persona prompt with its placeholders filled in (see core.collection.persona_prompt)."""
        from core import collection as col

        self._json({"ok": True, **col.persona_prompt(self.state.ws, self.collection)})

    def api_persona_preview(self, body: dict) -> None:
        """The persona prompt of a collection being edited (body: {"item": {...}}), filled in, before it is saved."""
        from core import collection as col

        item = body.get("item") or {}
        if not isinstance(item, dict) or not item.get("id"):
            raise ValueError("item with an id is needed")
        self._json({"ok": True, **col.persona_prompt(self.state.ws, item)})

    def api_collection_delete(self, body: dict) -> None:
        from core import collection as col

        col.delete(self.state.ws, str(body.get("id") or ""))
        self.state.broadcast({"type": "collections_changed", "id": body.get("id")})
        self._json({"ok": True})

    # POST APIs -------------------------------------------------------------------------
    def api_query(self, body: dict) -> None:
        """Read-only Datalog query (core.kbquery); POST only because programs can be long."""
        from core.kbquery import QueryError, run_query

        try:
            res = run_query(self.kb(), str(body.get("text", "")), limit=int(body.get("limit", 200)))
        except QueryError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        self._json({"ok": True, **res})

    def api_approve(self, body: dict) -> None:
        from core.structured_compiler import approve_ontology

        data = body.get("ontology")
        if not isinstance(data, dict):
            raise ValueError("body must contain an 'ontology' object")
        ont = approve_ontology(self.state.ws, data)
        result = {"ok": True, "gate": "gate1", "fingerprint": ont.fingerprint(), "classes": len(ont.entity_classes),
                  "relations": len(ont.relations)}
        self._json(result)
        self.state.broadcast({"type": "gate1_approved", "fingerprint": ont.fingerprint()})
        if self.state.gate in (None, "gate1"):
            self.state.finish(result)

    def api_decide(self, body: dict) -> None:
        from core.patcher import commit, record_decisions

        ws = self.state.ws
        decisions = body.get("decisions") or []
        if not isinstance(decisions, list):
            raise ValueError("'decisions' must be a list")
        res: dict[str, Any] = {"ok": True, "decisions": record_decisions(ws, decisions, by="gate2")}
        if body.get("commit"):
            res["commit"] = commit(ws, by="gate2")
            self.state.broadcast({"type": "graph_changed", "reason": "gate2_commit", "graph_hash": res["commit"]["graph_hash"]})
        self._json(res)
        if body.get("commit") and self.state.gate in (None, "gate2"):
            self.state.finish(res)

    def api_export(self, body: dict) -> None:
        from adapters.base import run_export

        target = body.get("target")
        if not target:
            raise ValueError("missing 'target'")
        res = run_export(self.state.ws, target, provenance_mode=body.get("provenance_mode", "props"),
                         options=body.get("options") or {}, verify=True)
        self._json({"ok": res["parity"]["ok"], **res})

    def api_resolve_contradiction(self, body: dict) -> None:
        from core.patcher import resolve_contradiction

        res = resolve_contradiction(self.state.ws, body.get("contradiction_id", ""), body.get("action", ""),
                                    keep=body.get("keep"), order=body.get("order"), switch_at=body.get("switch_at"), by="gate2")
        self.state.broadcast({"type": "graph_changed", "reason": "contradiction_resolved", "graph_hash": res["graph_hash"]})
        self._json(res)

    def api_client_log_post(self, body: dict) -> None:
        entry = {"ts": utcnow_iso(), **{k: body.get(k) for k in ("page", "event", "level", "message", "stack", "stats") if k in body}}
        with self.state.lock:
            self.state.client_log.append(entry)
            del self.state.client_log[:-500]
        self._json({"ok": True})

    def api_client_log_get(self, qs: dict) -> None:
        with self.state.lock:
            rows = list(self.state.client_log)
        self._json({"ok": True, "entries": rows, "errors": sum(1 for r in rows if r.get("level") == "error")})

    def api_notify(self, body: dict) -> None:
        if self.headers.get("X-KumoKG-Token") != self.state.token:
            return self._error(401, "bad token")
        n = self.state.broadcast(body if isinstance(body, dict) else {"type": "message"})
        self._json({"ok": True, "delivered": n})


# --------------------------------------------------------------------------------------------
# Server lifecycle
# --------------------------------------------------------------------------------------------


class StudioServer:
    def __init__(self, ws: Workspace, port: int = 0, gate: str | None = None, blocking: bool = False, watch: bool = True,
                 theme: Path | None = None):
        ws.require()
        self.state = StudioState(ws, gate=gate, blocking=blocking, theme=theme)
        handler = type("BoundHandler", (Handler,), {"state": self.state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
        self.httpd.daemon_threads = True
        self.state.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.state.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._watch = watch
        self._watcher: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> "StudioServer":
        g = read_json(self.state.ws.graph_path, {}) or {}
        self.state.last_hash = (g.get("meta") or {}).get("content_hash")
        write_json(self.state.ws.studio_path, {"port": self.state.port, "url": self.url, "pid": os.getpid(),
                                               "token": self.state.token, "gate": self.state.gate, "started_at": utcnow_iso()})
        self._thread.start()
        if self._watch:
            self._watcher = threading.Thread(target=self._watch_graph, daemon=True)
            self._watcher.start()
            if self.state.ws.graph_path.exists():
                self.state.warm()
        return self

    def _watch_graph(self) -> None:
        path = self.state.ws.graph_path
        last = path.stat().st_mtime_ns if path.exists() else 0
        while not self._stop.wait(0.75):
            try:
                cur = path.stat().st_mtime_ns if path.exists() else 0
            except OSError:
                continue
            if cur != last:
                last = cur
                g = read_json(path, {}) or {}
                self.state.broadcast({"type": "graph_changed", "reason": "watch",
                                      "graph_hash": (g.get("meta") or {}).get("content_hash")})
                self.state.warm()

    def wait(self, timeout: float | None = None) -> dict[str, Any]:
        """Block until the gate completes (blocking mode) or until interrupted."""
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while not self.state.done.wait(0.25):
                if deadline is not None and time.monotonic() > deadline:
                    return {"ok": False, "timeout": True}
        except KeyboardInterrupt:
            return {"ok": False, "interrupted": True}
        time.sleep(0.3)
        return self.state.result

    def stop(self) -> None:
        self._stop.set()
        self.state.done.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        info = read_json(self.state.ws.studio_path, None)
        if info and info.get("port") == self.state.port:
            try:
                self.state.ws.studio_path.unlink()
            except OSError:
                pass


def run_studio(ws: Workspace, port: int = 8765, gate: str | None = None, blocking: bool = False,
               open_browser: bool = False, timeout: float | None = None, theme: Path | None = None) -> dict[str, Any]:
    server = StudioServer(ws, port=port, gate=gate, blocking=blocking, theme=theme).start()
    page = {"gate1": "/gate1", "gate2": "/gate2"}.get(gate or "", "/explorer")
    print(json.dumps({"ok": True, "studio": server.url, "open": server.url + page, "gate": gate, "blocking": blocking,
                      "theme": str(server.state.theme) if server.state.theme else None,
                      "pages": {k: server.url + k for k in PAGES}}), flush=True)
    if open_browser:
        import webbrowser

        webbrowser.open(server.url + page)
    try:
        if blocking:
            result = server.wait(timeout)
        else:
            result = server.wait(timeout) if timeout else _forever(server)
    finally:
        server.stop()
    return result


def _forever(server: StudioServer) -> dict[str, Any]:
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        return {"ok": True, "stopped": True}
