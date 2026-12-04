"""Is an entity name attested in a source text?

A name counts as attested when every content word of it occurs in the text within a short window, after folding
the spelling variants of early printed and translated texts: accents, long s, ligatures, u/v, i/j, y/i, ph/f, a
final e ("minde", "soule", "sinne"), and words broken across lines. Words match exactly, as singular and plural, or by a shared stem ("signature" /
"signatures", "transmutation" / "transmute", "Mercurius" / "Mercury"). A trailing qualifier in parentheses, as in
"Mercury (planet)", is not part of the name.

The test is deliberately lenient about spelling and inflection and strict about vocabulary: "Doctrine of Signatures"
is not attested by a text that only speaks of "signatures".
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Iterable

STOP = {"the", "of", "a", "an", "and", "in", "on", "to", "at", "by", "for", "from", "with", "as", "or", "into", "upon",
        "de", "la", "le", "les", "du", "des", "der", "die", "das", "und", "et", "von", "van", "s"}
_LIG = str.maketrans({"ſ": "s", "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "ß": "ss", "’": "'", "ʼ": "'"})


def fold(text: str) -> str:
    """Lower-case ASCII words with the spelling variants folded; words broken across lines are joined."""
    t = unicodedata.normalize("NFKD", (text or "").translate(_LIG))
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = re.sub(r"(\w)[-¬]\s*\n\s*(\w)", r"\1\2", t)
    t = re.sub(r"'s\b", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = t.replace("v", "u").replace("j", "i").replace("y", "i").replace("ph", "f")
    return " ".join(t.split())


def _words(name: str) -> list[str]:
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name or "")
    return [w for w in fold(name).split() if w not in STOP]


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    if long_ in (short + "s", short + "es") or (short.endswith("i") and long_ == short[:-1] + "ies"):
        return True
    # early-modern final e and doubled consonants: minde, soule, fulnesse, sinne, evill
    if long_ in (short + "e", short + "es", short + short[-1:], short + short[-1:] + "e", short + short[-1:] + "es"):
        return True
    if len(short) < 5:
        return False
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= max(5, len(short) - 3)


class TextIndex:
    """Folded words of one text with their positions, for repeated name lookups."""

    def __init__(self, text: str):
        self.words = fold(text).split()
        self.pos: dict[str, list[int]] = {}
        for i, w in enumerate(self.words):
            self.pos.setdefault(w, []).append(i)
        self.by_prefix: dict[str, list[str]] = {}
        for w in self.pos:
            self.by_prefix.setdefault(w[:4], []).append(w)

    def positions(self, word: str) -> list[int]:
        out: list[int] = []
        if len(word) >= 4:
            cands = self.by_prefix.get(word[:4], [])
        else:
            d = word[-1]
            cands = [w for w in (word, word + "s", word + "es", word + "e", word + d, word + d + "e", word + d + "es")
                     if w in self.pos]
        for w in cands:
            if _same(word, w):
                out.extend(self.pos[w])
        return sorted(out)

    def has(self, name: str) -> bool:
        words = _words(name)
        if not words:
            return False
        hits = [self.positions(w) for w in words]
        if any(not h for h in hits):
            return False
        if len(words) == 1:
            return True
        window = max(6, 3 * len(words))
        events = sorted((p, i) for i, ps in enumerate(hits) for p in ps)
        need, have, lo = len(words), {}, 0
        for hi, (p, i) in enumerate(events):
            have[i] = have.get(i, 0) + 1
            while len(have) == need:
                if p - events[lo][0] <= window:
                    return True
                j = events[lo][1]
                have[j] -= 1
                if not have[j]:
                    del have[j]
                lo += 1
        return False


@lru_cache(maxsize=4096)
def _index(text: str) -> TextIndex:
    return TextIndex(text)


def attested(names: Iterable[str], texts: Iterable[str]) -> str | None:
    """The first of `names` attested in any of `texts`, or None."""
    idx = [_index(t) for t in texts if t]
    for n in names:
        if n and any(ix.has(n) for ix in idx):
            return n
    return None
