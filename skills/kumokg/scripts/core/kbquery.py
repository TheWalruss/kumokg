"""A small Datalog (Prolog-flavoured) query language over a committed graph: deterministic reasoning, no LLM.

    ?- Person(X), AUTHORED(X, W), DENIES(W, C).
    teaches(X, C) :- AFFIRMS(X, C).
    teaches(X, C) :- AUTHORED(X, W), AFFIRMS(W, C).
    ?- teaches("Hermes Trismegistus", C), not DENIES(_, C).

Goals
  ``Class(X)``                  X is an entity of that ontology class (``Person(X)``, ``Work(X)``)
  ``PRED(X, Y)``                an active edge X -PRED-> Y; ``PRED+(X, Y)`` follows it transitively
  ``edge(X, P, Y)``, ``edge(E, X, P, Y)``   any active edge, binding the predicate P and the edge id E
  ``node(X)``, ``label(X, L)``, ``name(X, N)``, ``alias(X, A)``, ``prop(X, K, V)``, ``degree(X, D)``
  ``confidence(E, C)``, ``doc(I, D)`` (source document of a node's or edge's evidence), ``quote(E, Q)``
  ``contains(T, "text")``       case-insensitive substring of a name / alias / string
  ``not G``                     negation as failure (``\\+ G`` also works); ``X = Y``, ``X != Y``, ``<``, ``>``, ``<=``, ``>=``
Rules ``head(X, Y) :- body.`` may be recursive; they are evaluated bottom-up (semi-naive) and must be stratified
with respect to ``not``. Variables start with an upper-case letter or ``_``; ``_`` alone is anonymous.
A quoted string in an entity position names an entity by id, canonical name or alias.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterator

import networkx as nx

from .kbindex import KBIndex, fold

MAX_ROWS = 5000
MAX_TUPLES = 300_000


class QueryError(ValueError):
    pass


# ----------------------------------------------------------------------------------------- syntax
@dataclass(frozen=True)
class Var:
    name: str


@dataclass(frozen=True)
class Const:
    value: Any
    quoted: bool = False


@dataclass
class Atom:
    name: str
    args: list[Any]
    plus: bool = False


@dataclass
class Literal:
    kind: str                 # "atom" | "cmp"
    atom: Atom | None = None
    neg: bool = False
    op: str = ""
    left: Any = None
    right: Any = None

    def vars(self) -> set[str]:
        terms = self.atom.args if self.atom else [self.left, self.right]
        return {t.name for t in terms if isinstance(t, Var)}


@dataclass
class Rule:
    head: Atom
    body: list[Literal]


@dataclass
class Program:
    rules: list[Rule] = field(default_factory=list)
    query: list[Literal] | None = None


_TOK = re.compile(r"""
    (?P<ws>\s+|%[^\n]*)
  | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
  | (?P<num>-?\d+(?:\.\d+)?(?![A-Za-z_]))
  | (?P<op>:-|\?-|\\\+|!=|<=|>=|=|<|>|\(|\)|,|\.|\+)
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
""", re.X)


def tokenize(text: str) -> list[tuple[str, str, int]]:
    out, pos = [], 0
    while pos < len(text):
        m = _TOK.match(text, pos)
        if not m:
            raise QueryError(f"unexpected character {text[pos]!r} at {pos}")
        kind = m.lastgroup
        if kind != "ws":
            out.append((kind, m.group(), pos))
        pos = m.end()
    return out


class Parser:
    def __init__(self, text: str):
        self.toks = tokenize(text)
        self.i = 0
        self.anon = 0

    def peek(self, k: int = 0) -> tuple[str, str, int] | None:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else None

    def take(self, value: str | None = None, kind: str | None = None) -> tuple[str, str, int]:
        t = self.peek()
        if t is None:
            raise QueryError(f"unexpected end of query (expected {value or kind})")
        if (value is not None and t[1] != value) or (kind is not None and t[0] != kind):
            raise QueryError(f"expected {value or kind} at {t[2]}, got {t[1]!r}")
        self.i += 1
        return t

    def program(self) -> Program:
        prog = Program()
        while self.peek() is not None:
            if self.peek()[1] == "?-":
                self.take("?-")
                prog.query = self.body()
                self._end()
                continue
            start = self.i
            try:
                head = self.atom()
                is_rule = self.peek() is not None and self.peek()[1] == ":-"
            except QueryError:
                is_rule = False
            if is_rule:
                self.take(":-")
                prog.rules.append(Rule(head, self.body()))
                self._end()
            else:
                self.i = start
                prog.query = self.body()
                self._end()
        return prog

    def _end(self) -> None:
        if self.peek() is not None and self.peek()[1] == ".":
            self.take(".")

    def body(self) -> list[Literal]:
        lits = [self.literal()]
        while self.peek() is not None and self.peek()[1] == ",":
            self.take(",")
            lits.append(self.literal())
        return lits

    def literal(self) -> Literal:
        t = self.peek()
        if t is None:
            raise QueryError("unexpected end of query (expected a goal)")
        if t[1] in ("not", "\\+"):
            self.take()
            a = self.atom()
            return Literal("atom", a, neg=True)
        nxt = self.peek(1)
        if t[0] == "id" and nxt is not None and nxt[1] in ("(", "+"):
            return Literal("atom", self.atom())
        left = self.term()
        op = self.take(kind="op")[1]
        if op not in ("=", "!=", "<", ">", "<=", ">="):
            raise QueryError(f"expected a comparison after {left}, got {op!r}")
        return Literal("cmp", op=op, left=left, right=self.term())

    def atom(self) -> Atom:
        name = self.take(kind="id")[1]
        plus = False
        if self.peek() is not None and self.peek()[1] == "+":
            self.take("+")
            plus = True
        self.take("(")
        args = [self.term()]
        while self.peek() is not None and self.peek()[1] == ",":
            self.take(",")
            args.append(self.term())
        self.take(")")
        return Atom(name, args, plus)

    def term(self) -> Any:
        kind, val, pos = self.take()
        if kind == "str":
            body = val[1:-1]
            return Const(re.sub(r"\\(.)", r"\1", body), quoted=True)
        if kind == "num":
            return Const(float(val) if "." in val else int(val))
        if kind == "id":
            if val == "_":
                self.anon += 1
                return Var(f"_{self.anon}")
            if val[0].isupper() or val[0] == "_":
                return Var(val)
            return Const(val)
        raise QueryError(f"expected a term at {pos}, got {val!r}")


def parse(text: str) -> Program:
    return Parser(text).program()


# ----------------------------------------------------------------------------------------- engine
class Relation:
    def __init__(self, arity: int):
        self.arity = arity
        self.tuples: set[tuple] = set()
        self._index: dict[int, dict[Any, list[tuple]]] = {}

    def add(self, rows: set[tuple]) -> None:
        if rows:
            self.tuples |= rows
            self._index.clear()

    def lookup(self, pos: int, value: Any) -> list[tuple]:
        idx = self._index.get(pos)
        if idx is None:
            idx = defaultdict(list)
            for t in self.tuples:
                idx[t[pos]].append(t)
            self._index[pos] = idx
        return idx.get(value, [])


BUILTINS = {("edge", 3), ("edge", 4), ("node", 1), ("label", 2), ("name", 2), ("alias", 2), ("prop", 3),
            ("degree", 2), ("confidence", 2), ("doc", 2), ("quote", 2), ("contains", 2)}


class Engine:
    def __init__(self, kb: KBIndex, timeout: float = 10.0):
        self.kb = kb
        self.deadline = time.monotonic() + timeout
        self.ticks = 0
        self.warnings: list[str] = []
        self.idb: dict[tuple[str, int], Relation] = {}
        self.rules: dict[tuple[str, int], list[Rule]] = defaultdict(list)
        self._resolved: dict[str, set[str]] = {}
        edges = [e for e in kb.edges if e.active_at(None) and e.source_id in kb.nodes and e.target_id in kb.nodes]
        self.edges = edges
        self.by_type: dict[str, list] = defaultdict(list)
        self.by_type_src: dict[tuple[str, str], list] = defaultdict(list)
        self.by_type_tgt: dict[tuple[str, str], list] = defaultdict(list)
        self.by_src: dict[str, list] = defaultdict(list)
        self.by_tgt: dict[str, list] = defaultdict(list)
        for e in edges:
            self.by_type[e.type].append(e)
            self.by_type_src[(e.type, e.source_id)].append(e)
            self.by_type_tgt[(e.type, e.target_id)].append(e)
            self.by_src[e.source_id].append(e)
            self.by_tgt[e.target_id].append(e)
        self.by_label: dict[str, list[str]] = defaultdict(list)
        for nid, n in kb.nodes.items():
            self.by_label[n.label].append(nid)
        self.classes = {fold(c): c for c in set(kb.ont.class_names()) | set(self.by_label)}
        self.preds = {fold(p): p for p in set(self.by_type) | {r.predicate for r in kb.ont.relations}}

    # ---- helpers
    def tick(self) -> None:
        self.ticks += 1
        if self.ticks & 4095 == 0 and time.monotonic() > self.deadline:
            raise QueryError("query timed out; add constants or class goals to narrow it")

    def ids(self, c: Const) -> set[str]:
        """Entity ids a constant may denote (by id, canonical name or alias)."""
        key = str(c.value)
        if key not in self._resolved:
            found = set(self.kb.resolve(key))
            if not found and c.quoted:
                self.warnings.append(f"no entity named {key!r}")
            self._resolved[key] = found
        return self._resolved[key]

    def value_matches(self, c: Const, v: Any) -> bool:
        if isinstance(v, str) and v in self.kb.nodes and isinstance(c.value, str):
            return v in self.ids(c)
        if isinstance(c.value, str) and isinstance(v, str):
            return fold(c.value) == fold(v)
        return c.value == v

    def resolve_atom(self, a: Atom) -> tuple[str, Any]:
        key = (a.name, len(a.args))
        if key in self.rules:
            if a.plus:
                raise QueryError(f"'+' applies to graph predicates, not to the rule {a.name}")
            return "idb", key
        if key in BUILTINS:
            return "builtin", key
        if len(a.args) == 1 and fold(a.name) in self.classes:
            return "class", self.classes[fold(a.name)]
        if len(a.args) == 2 and fold(a.name) in self.preds:
            return ("closure" if a.plus else "pred"), self.preds[fold(a.name)]
        hint = ""
        close = [p for p in list(self.preds.values()) + list(self.classes.values()) if fold(a.name)[:4] in fold(p)]
        if close:
            hint = " (did you mean " + ", ".join(sorted(close)[:5]) + "?)"
        raise QueryError(f"unknown goal {a.name}/{len(a.args)}{hint}")

    # ---- planning
    def size_hint(self, lit: Literal, bound: set[str], shared: set[str] | None = None) -> float:
        if lit.kind == "cmp":
            ok = lit.vars() <= bound or (lit.op == "=" and len(lit.vars() - bound) <= 1)
            return 0 if ok else float("inf")
        a = lit.atom
        unbound = [t for t in a.args if isinstance(t, Var) and t.name not in bound]
        if lit.neg:
            # variables that occur only inside the negation are existential ("no X such that ...")
            waiting = [t for t in unbound if shared is None or t.name in shared]
            return 0.5 if not waiting else float("inf")
        kind, ref = self.resolve_atom(a)
        if kind == "builtin" and ref[0] == "contains":
            return 0.5 if isinstance(a.args[0], Const) or a.args[0].name in bound else float("inf")
        n_bound = sum(1 for t in a.args if isinstance(t, Const) or t.name in bound)
        if kind == "class":
            base = len(self.by_label.get(ref, []))
        elif kind in ("pred", "closure"):
            base = len(self.by_type.get(ref, [])) * (5 if kind == "closure" else 1)
        elif kind == "idb":
            base = max(1, len(self.idb[ref].tuples)) if ref in self.idb else 1000
        elif ref[0] in ("edge",):
            base = len(self.edges)
        else:
            base = len(self.kb.nodes)
        return base / (50 ** n_bound) if n_bound else base

    def plan(self, body: list[Literal], bound: set[str]) -> list[Literal]:
        left, out, b = list(body), [], set(bound)
        shared = set().union(*(l.vars() for l in body if not l.neg)) if body else set()
        while left:
            best = min(range(len(left)), key=lambda i: (self.size_hint(left[i], b, shared), i))
            if self.size_hint(left[best], b, shared) == float("inf"):
                lit = left[best]
                what = f"not {lit.atom.name}(...)" if lit.neg else (lit.atom.name if lit.atom else f"comparison {lit.op}")
                raise QueryError(f"cannot evaluate {what}: its variables {sorted(lit.vars() - b)} are never bound by a "
                                 "positive goal")
            lit = left.pop(best)
            out.append(lit)
            if not lit.neg:
                b |= lit.vars()
        return out

    # ---- solving
    def solve(self, plan: list[Literal], env: dict[str, Any], i: int = 0, delta: tuple[int, Relation] | None = None) -> Iterator[dict]:
        if i == len(plan):
            yield env
            return
        lit = plan[i]
        if lit.kind == "cmp":
            for e2 in self.compare(lit, env):
                yield from self.solve(plan, e2, i + 1, delta)
            return
        if lit.neg:
            if next(self.atom_solutions(lit.atom, env, None), None) is None:
                yield from self.solve(plan, env, i + 1, delta)
            return
        rel = delta[1] if delta is not None and delta[0] == i else None
        for e2 in self.atom_solutions(lit.atom, env, rel):
            yield from self.solve(plan, e2, i + 1, delta)

    def compare(self, lit: Literal, env: dict) -> Iterator[dict]:
        def val(t):
            if isinstance(t, Var):
                return env.get(t.name, _UNBOUND)
            return t

        a, b = val(lit.left), val(lit.right)
        if lit.op == "=":
            if a is _UNBOUND and b is _UNBOUND:
                raise QueryError("X = Y needs one side bound")
            if a is _UNBOUND:
                for v in self._const_values(b):
                    yield {**env, lit.left.name: v}
                return
            if b is _UNBOUND:
                for v in self._const_values(a):
                    yield {**env, lit.right.name: v}
                return
            if self._eq(a, b):
                yield env
            return
        if lit.op == "!=":
            if not self._eq(a, b):
                yield env
            return
        x, y = self._plain(a), self._plain(b)
        try:
            ok = {"<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}[lit.op]
        except TypeError:
            ok = False
        if ok:
            yield env

    def _const_values(self, v: Any) -> list[Any]:
        if isinstance(v, Const):
            if v.quoted and isinstance(v.value, str) and self.ids(v):
                return sorted(self.ids(v))
            return [v.value]
        return [v]

    def _eq(self, a: Any, b: Any) -> bool:
        if isinstance(a, Const) and isinstance(b, Const):
            return a.value == b.value
        if isinstance(a, Const):
            return self.value_matches(a, b)
        if isinstance(b, Const):
            return self.value_matches(b, a)
        return a == b

    @staticmethod
    def _plain(v: Any) -> Any:
        return v.value if isinstance(v, Const) else v

    def bind(self, env: dict, terms: list[Any], values: tuple) -> dict | None:
        out = env
        for t, v in zip(terms, values):
            if isinstance(t, Const):
                if not self.value_matches(t, v):
                    return None
                continue
            cur = out.get(t.name, _UNBOUND)
            if cur is _UNBOUND:
                if out is env:
                    out = dict(env)
                out[t.name] = v
            elif cur != v:
                return None
        return out

    def known(self, t: Any, env: dict) -> list[Any] | None:
        """Candidate entity ids for an argument in an entity position, or None when it is free."""
        if isinstance(t, Const):
            return sorted(self.ids(t)) if isinstance(t.value, str) else [t.value]
        v = env.get(t.name, _UNBOUND)
        return None if v is _UNBOUND else [v]

    def atom_solutions(self, a: Atom, env: dict, delta: Relation | None) -> Iterator[dict]:
        kind, ref = self.resolve_atom(a)
        args = a.args
        if kind == "class":
            xs = self.known(args[0], env)
            pool = self.by_label.get(ref, [])
            for x in (pool if xs is None else [x for x in xs if x in self.kb.nodes and self.kb.nodes[x].label == ref]):
                self.tick()
                r = self.bind(env, args, (x,))
                if r is not None:
                    yield r
        elif kind == "pred":
            xs, ys = self.known(args[0], env), self.known(args[1], env)
            if xs is not None:
                cand = (e for x in xs for e in self.by_type_src.get((ref, x), []))
            elif ys is not None:
                cand = (e for y in ys for e in self.by_type_tgt.get((ref, y), []))
            else:
                cand = iter(self.by_type.get(ref, []))
            for e in cand:
                self.tick()
                r = self.bind(env, args, (e.source_id, e.target_id))
                if r is not None:
                    yield r
        elif kind == "closure":
            yield from self.closure(ref, args, env)
        elif kind == "idb":
            rel = delta if delta is not None else self.idb.get(ref)
            if rel is None:
                return
            pos = next((k for k, t in enumerate(args) if (isinstance(t, Var) and t.name in env)
                        or (isinstance(t, Const) and not t.quoted)), None)
            if pos is not None:
                key = env[args[pos].name] if isinstance(args[pos], Var) else args[pos].value
                rows = rel.lookup(pos, key)
            else:
                rows = rel.tuples
            for tup in list(rows):
                self.tick()
                r = self.bind(env, args, tup)
                if r is not None:
                    yield r
        else:
            yield from self.builtin(ref, args, env)

    def closure(self, pred: str, args: list[Any], env: dict) -> Iterator[dict]:
        xs, ys = self.known(args[0], env), self.known(args[1], env)

        def reach(start: str, forward: bool) -> list[str]:
            seen, stack, out = {start}, [start], []
            while stack:
                u = stack.pop()
                nbrs = self.by_type_src.get((pred, u), []) if forward else self.by_type_tgt.get((pred, u), [])
                for e in nbrs:
                    self.tick()
                    v = e.target_id if forward else e.source_id
                    if v not in seen:
                        seen.add(v)
                        out.append(v)
                        stack.append(v)
                    elif v == start and start not in out:
                        out.append(start)
            return out

        if xs is not None:
            for x in xs:
                for y in reach(x, True):
                    r = self.bind(env, args, (x, y))
                    if r is not None:
                        yield r
        elif ys is not None:
            for y in ys:
                for x in reach(y, False):
                    r = self.bind(env, args, (x, y))
                    if r is not None:
                        yield r
        else:
            for x in sorted({e.source_id for e in self.by_type.get(pred, [])}):
                for y in reach(x, True):
                    r = self.bind(env, args, (x, y))
                    if r is not None:
                        yield r

    def builtin(self, ref: tuple[str, int], args: list[Any], env: dict) -> Iterator[dict]:
        name, n = ref
        kb = self.kb
        if name == "edge":
            e_t, (x_t, p_t, y_t) = (args[0], args[1:]) if n == 4 else (None, args)
            if e_t is not None and self.known(e_t, env) is not None and not isinstance(e_t, Const):
                cand = [kb.emap[env[e_t.name]]] if env[e_t.name] in kb.emap else []
            elif e_t is not None and isinstance(e_t, Const):
                cand = [kb.emap[e_t.value]] if e_t.value in kb.emap else []
            else:
                xs, ys = self.known(x_t, env), self.known(y_t, env)
                p = env.get(p_t.name, _UNBOUND) if isinstance(p_t, Var) else p_t.value
                if xs is not None:
                    cand = [e for x in xs for e in self.by_src.get(x, [])]
                elif ys is not None:
                    cand = [e for y in ys for e in self.by_tgt.get(y, [])]
                elif p is not _UNBOUND:
                    cand = self.by_type.get(self.preds.get(fold(str(p)), str(p)), [])
                else:
                    cand = self.edges
            for e in cand:
                if not e.active_at(None):
                    continue
                self.tick()
                vals = (e.source_id, e.type, e.target_id)
                r = self.bind(env, list(args), ((e.id,) + vals) if n == 4 else vals)
                if r is not None:
                    yield r
            return
        if name == "contains":
            hay, needle = args
            hv = hay.value if isinstance(hay, Const) else env.get(hay.name, _UNBOUND)
            nv = needle.value if isinstance(needle, Const) else env.get(needle.name, _UNBOUND)
            if hv is _UNBOUND or nv is _UNBOUND:
                raise QueryError("contains(T, S) needs both arguments bound")
            text = kb.search_text.get(hv) if isinstance(hv, str) and hv in kb.nodes else fold(hv)
            if fold(nv) in (text or ""):
                yield env
            return
        if name in ("confidence", "quote"):
            es = self.known(args[0], env)
            pool = es if es is not None else list(kb.emap)
            for eid in pool:
                e = kb.emap.get(eid)
                if e is None:
                    continue
                self.tick()
                if name == "confidence":
                    vals = [e.confidence]
                else:
                    from .ir import evidence_text
                    vals = [" ".join(evidence_text(ev).split()) for ev in e.evidence]
                for v in vals:
                    r = self.bind(env, args, (eid, v))
                    if r is not None:
                        yield r
            return
        if name == "doc":
            items = self.known(args[0], env)
            if items is None:
                raise QueryError("doc(I, D) needs I bound (an entity or an edge id)")
            for it in items:
                obj = kb.nodes.get(it) or kb.emap.get(it)
                if obj is None:
                    continue
                for d in sorted({kb.docs.get(ev.doc_id, ev.doc_id) for ev in obj.evidence}):
                    r = self.bind(env, args, (it, d))
                    if r is not None:
                        yield r
            return
        # entity-valued built-ins
        xs = self.known(args[0], env)
        pool = xs if xs is not None else list(kb.nodes)
        for x in pool:
            node = kb.nodes.get(x)
            if node is None:
                continue
            self.tick()
            if name == "node":
                rows = [(x,)]
            elif name == "label":
                rows = [(x, node.label)]
            elif name == "name":
                rows = [(x, node.canonical_name)]
            elif name == "alias":
                rows = [(x, a) for a in node.aliases]
            elif name == "degree":
                rows = [(x, kb.degree.get(x, 0))]
            else:  # prop
                rows = []
                for k, v in node.properties.items():
                    for item in (v if isinstance(v, list) else [v]):
                        rows.append((x, k, item))
            for row in rows:
                r = self.bind(env, args, row)
                if r is not None:
                    yield r

    # ---- rules
    def load_rules(self, rules: list[Rule]) -> None:
        for r in rules:
            key = (r.head.name, len(r.head.args))
            if key in BUILTINS:
                raise QueryError(f"{r.head.name}/{len(r.head.args)} is a built-in and cannot be redefined")
            head_vars = {t.name for t in r.head.args if isinstance(t, Var)}
            body_vars = set().union(*(l.vars() for l in r.body if not l.neg))
            if not head_vars <= body_vars:
                raise QueryError(f"rule {r.head.name}: head variables {sorted(head_vars - body_vars)} do not occur in a "
                                 "positive body goal")
            self.rules[key].append(r)

    def evaluate_rules(self) -> None:
        G = nx.DiGraph()
        for key, rules in self.rules.items():
            G.add_node(key)
            for r in rules:
                for lit in r.body:
                    if lit.atom is not None and (lit.atom.name, len(lit.atom.args)) in self.rules:
                        dep = (lit.atom.name, len(lit.atom.args))
                        G.add_edge(dep, key, neg=lit.neg or G.get_edge_data(dep, key, {}).get("neg", False))
        C = nx.condensation(G)
        for comp in nx.topological_sort(C):
            members = set(C.nodes[comp]["members"])
            for u, v, d in G.edges(data=True):
                if d.get("neg") and u in members and v in members:
                    raise QueryError(f"rules {u[0]} and {v[0]} use negation inside a recursive cycle (not stratified)")
            self._stratum(members)

    def _stratum(self, preds: set[tuple[str, int]]) -> None:
        for p in preds:
            self.idb[p] = Relation(p[1])
        plans = []
        for p in sorted(preds):
            for r in self.rules[p]:
                plans.append((p, r, self.plan(r.body, set())))
        delta: dict[tuple[str, int], set[tuple]] = {p: set() for p in preds}
        for p, r, plan in plans:
            delta[p] |= self._fire(r, plan, None)
        for p in preds:
            self.idb[p].add(delta[p])
        while any(delta.values()):
            new: dict[tuple[str, int], set[tuple]] = {p: set() for p in preds}
            drel = {}
            for p in preds:
                rel = Relation(p[1])
                rel.add(delta[p])
                drel[p] = rel
            for p, r, plan in plans:
                for i, lit in enumerate(plan):
                    if lit.atom is None or lit.neg:
                        continue
                    key = (lit.atom.name, len(lit.atom.args))
                    if key in preds and drel[key].tuples:
                        new[p] |= self._fire(r, plan, (i, drel[key]))
            for p in preds:
                new[p] -= self.idb[p].tuples
                self.idb[p].add(new[p])
                if len(self.idb[p].tuples) > MAX_TUPLES:
                    raise QueryError(f"rule {p[0]} derived more than {MAX_TUPLES:,} facts; narrow it")
            delta = new

    def _fire(self, rule: Rule, plan: list[Literal], delta: tuple[int, Relation] | None) -> set[tuple]:
        out = set()
        for env in self.solve(plan, {}, 0, delta):
            row = []
            for t in rule.head.args:
                if isinstance(t, Var):
                    row.append(env[t.name])
                else:
                    ids = self.ids(t) if t.quoted else set()
                    row.append(sorted(ids)[0] if len(ids) == 1 else t.value)
            out.add(tuple(row))
        return out


class _Unbound:
    def __repr__(self) -> str:
        return "<unbound>"


_UNBOUND = _Unbound()


def run_query(kb: KBIndex, text: str, limit: int = 200, timeout: float = 10.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    prog = parse(text)
    eng = Engine(kb, timeout=timeout)
    eng.load_rules(prog.rules)
    if prog.query is None:
        if not prog.rules:
            raise QueryError("empty query")
        # rules only: show the last defined rule's facts
        last = prog.rules[-1].head
        prog.query = [Literal("atom", Atom(last.name, [Var(f"A{i + 1}") for i in range(len(last.args))]))]
    eng.evaluate_rules()
    plan = eng.plan(prog.query, set())
    cols: list[str] = []
    for lit in prog.query:
        terms = lit.atom.args if lit.atom else [lit.left, lit.right]
        for t in terms:
            if isinstance(t, Var) and not t.name.startswith("_") and t.name not in cols and not lit.neg:
                cols.append(t.name)
    limit = max(1, min(MAX_ROWS, int(limit)))
    seen: set[tuple] = set()
    rows = []
    truncated = False
    for env in eng.solve(plan, {}):
        key = tuple(env.get(c) for c in cols)
        if key in seen:
            continue
        seen.add(key)
        if len(rows) >= limit:
            truncated = True
            break
        rows.append(key)
    out_rows = [[cell(kb, v) for v in r] for r in rows]
    return {"columns": cols, "rows": out_rows, "count": len(out_rows), "truncated": truncated,
            "rules": sorted({f"{k[0]}/{k[1]}" for k in eng.rules}),
            "derived": {f"{k[0]}/{k[1]}": len(v.tuples) for k, v in eng.idb.items()},
            "plan": [describe(l) for l in plan], "warnings": eng.warnings,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1), "boolean": not cols}


def cell(kb: KBIndex, v: Any) -> Any:
    if isinstance(v, str) and v in kb.nodes:
        n = kb.nodes[v]
        return {"id": v, "name": n.canonical_name, "label": n.label}
    if isinstance(v, str) and v in kb.emap:
        e = kb.emap[v]
        return {"edge": v, "text": f"{kb.name(e.source_id)} -{e.type}-> {kb.name(e.target_id)}"}
    return v


def describe(lit: Literal) -> str:
    def t(x):
        if isinstance(x, Var):
            return x.name
        return f'"{x.value}"' if isinstance(x.value, str) else str(x.value)

    if lit.kind == "cmp":
        return f"{t(lit.left)} {lit.op} {t(lit.right)}"
    a = lit.atom
    s = f"{a.name}{'+' if a.plus else ''}({', '.join(t(x) for x in a.args)})"
    return f"not {s}" if lit.neg else s
