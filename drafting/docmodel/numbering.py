"""Clause numbering: computed from structure, never typed into the text.

### Why this exists at all

A pleading's paragraphs are numbered, and until now the *model* was asked to
type those numbers as literal characters (rule 3 of the drafting prompt). That
works until somebody edits: delete clause 3 of forty and every number after it
is wrong, and nothing in the system knows. Renumbering by hand is exactly the
chore a lawyer leaves for Word.

So a clause now says only that it is a clause, and at what level. The number is
derived — here, by CSS counters in the editor, and by real `w:numPr` numbering
in the exported `.docx`. Delete clause 3 and the rest renumber with no edit to
the document at all.

### The trap this module is shaped around

Numbering that lives *only* in the renderer is a regression, and a quiet one.
`refine.py` scopes an edit by the pleading's own paragraph number, read out of
the plain-text projection; `statutory.py` extracts from the same text. If the
numbers exist only as CSS, a refine instruction like "tighten paragraph 7" is
handed a document with no paragraph 7 in it.

So the projections **materialise** the number: `to_plain_text`, `iter_blocks`
and `html_to_markdown` all emit "3. The applicant…" exactly as before. The
document stores structure; everything that reads words still sees numbers.

### Formats

`%1`, `%2` … refer to the counter at each level, which is OOXML's own
convention (`w:lvlText`), so one definition drives the CSS counters, the text
projections and Word's `numbering.xml` without being translated three times.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

#: The deepest level a scheme may define. Word allows nine; a pleading that
#: needs more than five has a structural problem a numbering format cannot fix.
MAX_LEVEL = 4

_PLACEHOLDER = re.compile(r"%([1-9])")

_ROMAN = [
    (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
    (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
]


def _roman(value: int) -> str:
    out, left = [], max(1, value)
    for size, glyph in _ROMAN:
        while left >= size:
            out.append(glyph)
            left -= size
    return "".join(out)


def _alpha(value: int) -> str:
    """1 -> a, 26 -> z, 27 -> aa. Spreadsheet-style, which is what Word does."""
    out, left = "", max(1, value)
    while left > 0:
        left, remainder = divmod(left - 1, 26)
        out = chr(ord("a") + remainder) + out
    return out


def format_counter(value: int, style: str) -> str:
    """One counter, in the style a level asks for."""
    style = (style or "decimal").lower()
    if style in ("lower-roman", "lowerroman"):
        return _roman(value)
    if style in ("upper-roman", "upperroman"):
        return _roman(value).upper()
    if style in ("lower-alpha", "loweralpha", "lower-letter"):
        return _alpha(value)
    if style in ("upper-alpha", "upperalpha", "upper-letter"):
        return _alpha(value).upper()
    return str(value)


class Counter:
    """Walks a document, handing out the next label at each level.

    Stateful on purpose: a clause's number depends on every clause before it,
    which is the whole reason it cannot be stored on the block.
    """

    def __init__(self, scheme: dict[str, Any] | None) -> None:
        self._levels: list[dict[str, Any]] = list((scheme or {}).get("levels") or [])
        self._counts: list[int] = [0] * (MAX_LEVEL + 1)

    @property
    def defined(self) -> bool:
        return bool(self._levels)

    def level(self, depth: int) -> dict[str, Any]:
        if not self._levels:
            return {}
        return self._levels[min(depth, len(self._levels) - 1)]

    def next_label(self, depth: int) -> str:
        """The label for the next item at `depth`, advancing the counters."""
        if not self._levels:
            return ""
        depth = max(0, min(depth, MAX_LEVEL))
        start = int(self.level(depth).get("start", 1) or 1)
        self._counts[depth] = (self._counts[depth] or start - 1) + 1
        # A new item at this level restarts everything beneath it: 1.1, 1.2,
        # then 2.1 — not 2.3, which is what leaving them alone would produce.
        for deeper in range(depth + 1, MAX_LEVEL + 1):
            self._counts[deeper] = 0
        return self.label(depth)

    def label(self, depth: int) -> str:
        """The current label at `depth`, without advancing."""
        level = self.level(depth)
        text = str(level.get("text") or "")
        if not text:
            return ""

        def one(found: re.Match[str]) -> str:
            at = int(found.group(1)) - 1
            if at > depth:
                return ""
            value = self._counts[at] or int(self.level(at).get("start", 1) or 1)
            return format_counter(value, str(self.level(at).get("format") or "decimal"))

        return _PLACEHOLDER.sub(one, text)


#: Which style names are numbered, and by which scheme and level. Derived from
#: the resolved profile rather than written here, so adding a numbered style to
#: the profile is enough.
def numbered_styles(formatting: dict[str, Any]) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    for style in formatting.get("styles") or []:
        numbering = style.get("numbering")
        if not numbering:
            continue
        name = str(style.get("name") or "")
        if name:
            out[name] = (str(numbering.get("scheme")), int(numbering.get("level", 0)))
    return out


#: `class` on a block -> the style name in the profile.
def style_of(class_value: str | None) -> str:
    cleaned = (class_value or "").strip()
    if not cleaned.startswith("mv-"):
        return ""
    return cleaned[3:].replace("-", "")


def style_to_class(name: str) -> str:
    """`heading1` -> `mv-heading-1`, matching the profile's own `html` selector."""
    spaced = re.sub(r"(\d+)$", r"-\1", name)
    return f"mv-{spaced}"


class DocumentNumbering:
    """One pass over a document, labelling every numbered block it meets."""

    def __init__(self, formatting: dict[str, Any]) -> None:
        self._styles = numbered_styles(formatting)
        schemes = (formatting.get("numbering") or {}).get("schemes") or {}
        self._counters = {name: Counter(scheme) for name, scheme in schemes.items()}

    def label_for(self, class_value: str | None, level_attr: str | None) -> str:
        """The label for a block, or "" if it is not a numbered one."""
        style = style_of(class_value)
        if style not in self._styles:
            return ""
        scheme_name, default_level = self._styles[style]
        counter = self._counters.get(scheme_name)
        if counter is None or not counter.defined:
            return ""
        depth = default_level
        if level_attr is not None and str(level_attr).strip().isdigit():
            depth = int(str(level_attr).strip())
        return counter.next_label(depth)


def apply_numbering(blocks: Iterable[dict[str, Any]], formatting: dict[str, Any]) -> None:
    """Prefix each numbered block's `text` with its computed label, in place.

    Used by the text projections. The label and the words are joined by a single
    space, which is what the old literal numbering produced, so every downstream
    reader — paragraph-number scoping in `refine`, statutory extraction, the
    DOCX exporter's plain fallback — sees exactly the text it saw before.
    """
    numbering = DocumentNumbering(formatting)
    for block in blocks:
        label = numbering.label_for(block.get("class"), block.get("level_attr"))
        if not label:
            continue
        block["number"] = label
        text = block.get("text") or ""
        block["text"] = f"{label} {text}".strip()
        runs = block.get("runs")
        if isinstance(runs, list):
            runs.insert(0, {"text": f"{label} ", "bold": False, "italic": False})
