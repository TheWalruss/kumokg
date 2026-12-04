"""Inline notes: editorial text that sits inside a source's own text but is not the source speaking.

A translation may carry a translator's glossary note inside a sentence ("the work of generation
generation|In alchemy, this refers to the birth of new substances.: internal and external"). The note is not what
the source says, so a claim must not rest on it, and an extractor should not be shown it at all. The chunk text is
left as it is (its hash pins the evidence), and the project lists the notes' literal text in
`.kumokg/inline-notes.json`:

    {"description": "...", "notes": ["|In alchemy, this refers to the birth of new substances.", ...]}

Then:

- task files (extraction batches, linking passages) show each chunk with its notes removed;
- `import-candidates` maps a quote taken from that text back to the raw chunk, its span covering the skipped note;
- the verifier accepts a quote that skips a note and rejects one that quotes a note;
- `check-answers` reports both before import.

Whitespace inside a note may differ from the chunk text; any run of whitespace matches.
"""

from __future__ import annotations

import re
from typing import Callable

from .ir import Workspace, read_json

FILE = "inline-notes.json"


def load_notes(ws: Workspace) -> list[str]:
    data = read_json(ws.p(FILE), None) or {}
    notes = data.get("notes") if isinstance(data, dict) else data
    return sorted({n.strip() for n in notes or [] if isinstance(n, str) and len(n.strip()) >= 3},
                  key=lambda n: (-len(n), n))


class InlineNotes:
    """Finds a project's inline notes in chunk text. Falsy when the project has none."""

    def __init__(self, notes: list[str] | None = None):
        # Notes grouped by first character: only positions holding one of those characters are tried, so a few
        # thousand notes cost little on text where the marker ("|") is rare.
        groups: dict[str, list[str]] = {}
        for n in notes or []:
            groups.setdefault(n[0], []).append(r"\s+".join(re.escape(t) for t in n.split()))
        self._by_first = {c: re.compile("|".join(ps)) for c, ps in groups.items()}
        self._regions: dict[str, list[tuple[int, int]]] = {}

    @classmethod
    def for_workspace(cls, ws: Workspace) -> "InlineNotes":
        return cls(load_notes(ws))

    def __bool__(self) -> bool:
        return bool(self._by_first)

    def regions(self, text: str) -> list[tuple[int, int]]:
        """(start, end) of every note in `text`, in order and not overlapping."""
        if not self._by_first:
            return []
        if text in self._regions:
            return self._regions[text]
        out: list[tuple[int, int]] = []
        i, n = 0, len(text)
        while i < n:
            rx = self._by_first.get(text[i])
            m = rx.match(text, i) if rx else None
            if m and m.end() > i:
                out.append((i, m.end()))
                i = m.end()
            else:
                i += 1
        if len(self._regions) > 4096:
            self._regions.clear()
        self._regions[text] = out
        return out

    def strip_map(self, text: str) -> tuple[str, list[int]]:
        """Text without its notes, and for each of its characters the index in `text` (plus len(text) at the end)."""
        regs = self.regions(text)
        if not regs:
            return text, list(range(len(text) + 1))
        parts, index, pos = [], [], 0
        for s, e in regs:
            parts.append(text[pos:s])
            index.extend(range(pos, s))
            pos = e
        parts.append(text[pos:])
        index.extend(range(pos, len(text)))
        index.append(len(text))
        return "".join(parts), index

    def strip(self, text: str) -> str:
        return self.strip_map(text)[0] if self else text

    def strip_range(self, text: str, start: int, end: int) -> str:
        """text[start:end] without the parts that belong to a note."""
        out, pos = [], start
        for s, e in self.regions(text):
            if e <= start or s >= end:
                continue
            out.append(text[pos:max(s, start)])
            pos = min(e, end)
        out.append(text[pos:end])
        return "".join(out)

    def overlaps(self, text: str, start: int, end: int) -> bool:
        return any(s < end and e > start for s, e in self.regions(text))

    def find_span(self, raw: str, quote: str, finder: Callable[[str, str], tuple[int, int] | None]) \
            -> tuple[int, int] | None:
        """Span in `raw` of a quote taken from the text without notes (the span covers any note it skips)."""
        if not self:
            return None
        clean, index = self.strip_map(raw)
        sp = finder(clean, quote)
        if not sp or sp[1] <= sp[0]:
            return None
        return index[sp[0]], index[sp[1] - 1] + 1
