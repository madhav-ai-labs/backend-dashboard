"""Things a study answer can carry besides prose: a drawn figure, and a small
interactive piece built for the question.

    extract(text)            -> (text with the fences taken out, raw artifacts)
    figure(spec)             -> a figure block, or None
    canvas(title, body)      -> a canvas block, or None
    derive(blocks)           -> a figure built from blocks the model already wrote

Two kinds, and they are different in nature, so they are different in trust:

`figure` is **ours**. The model sends only data -- a list of dated entries, a
few labelled values, the limbs of a test -- and the geometry, the structure and
every coordinate are computed here, in Python. The model cannot write a single
character of markup into it. What comes out is an `<svg>` carrying no colour,
no font and no size of its own: every drawn part is marked with a class
(`mv-*`) and the frontend's stylesheet dresses it. That is deliberate -- the
design language lives in the frontend, and a backend that picked hexes would
quietly strip it -- and it is also why the same figure themes with the app for
free.

`canvas` is **the model's**. It is markup, styles and script the model wrote
for one question: a calculator, a sorter, a labelled thing to click through. It
is not sanitised, because it is not trusted and never runs anywhere it could do
harm: the frontend renders it in an iframe with `sandbox="allow-scripts"` and
no `allow-same-origin`, which puts it on an opaque origin with no reader for
the parent document, no cookie, and no route to this API. Measured in the
browser, not assumed. What is done here is narrower and worth stating plainly:
a size cap, a refusal of the handful of tags that would be pointless or
confusing inside a sandbox, and a note of two things the author should know --
whether it reaches for a resource it will never be allowed to load, and whether
it needs `eval`, which works in development and is refused by the production
policy.

Neither kind is ever presented as sourced. A figure takes the provenance of the
text it was drawn from, exactly as any other block does; a canvas is the
model's own writing and is marked as general knowledge, every time.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

# ---------------------------------------------------------------------------
# What the model may send
# ---------------------------------------------------------------------------

#: The shapes `figure` can draw. Each is laid out by its own function below.
FIGURE_KINDS: tuple[str, ...] = ("timeline", "bars", "flow", "tree", "compare", "cycle")

#: The fence languages that mean "this is an artifact, not prose".
_FENCE = re.compile(
    r"^[ \t]{0,3}(?P<ticks>`{3,}|~{3,})[ \t]*"
    r"(?P<lang>madhav-figure|madhav-canvas|study-figure|study-canvas)"
    r"[ \t]*(?P<info>[^\n]*)\n(?P<body>.*?)(?:^[ \t]{0,3}(?P=ticks)[ \t]*$|\Z)",
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)

#: Where an artifact was lifted out of the text, so it can be put back in order.
PLACEHOLDER = "⁣MADHAV-ARTIFACT-%d⁣"
_PLACEHOLDER_LINE = re.compile(r"⁣MADHAV-ARTIFACT-(\d+)⁣")

_MAX_ARTIFACTS = 4
_MAX_CANVAS_CHARS = 24_000
_MAX_TITLE = 80

# Tags with no honest use inside the sandbox. A frame cannot frame anything
# (the page's policy forbids it), a plugin cannot load, and `<base>` would only
# serve to confuse where a relative path points. Refusing them is cheaper than
# explaining why they did nothing.
_FORBIDDEN_TAGS = re.compile(r"<\s*(?:iframe|object|embed|base|portal|frameset|frame)\b", re.IGNORECASE)
_META_REFRESH = re.compile(r"<\s*meta[^>]*http-equiv\s*=\s*[\"']?refresh", re.IGNORECASE)
_EXTERNAL = re.compile(r"""(?:src|href)\s*=\s*["']?(?:https?:)?//|@import|url\(\s*["']?(?:https?:)?//""", re.IGNORECASE)
_EVAL = re.compile(r"\beval\s*\(|\bnew\s+Function\s*\(|\bsetTimeout\s*\(\s*[\"']", re.IGNORECASE)
_HAS_TAG = re.compile(r"<[a-zA-Z][^>]*>")

#: "1973 — something happened", for a chronology the model wrote as a plain
#: list rather than under the heading that would have made it a timeline. The
#: parser counts that as a fallback; there is no reason the reader should pay
#: for it as well.
_DATED_ITEM = re.compile(r"^\s*((?:c\.\s*)?(?:1[6-9]\d{2}|20\d{2})(?:\s*[-–—]\s*(?:1[6-9]\d{2}|20\d{2}))?)"
                         r"\s*(?:[—–:-]|\bto\b)\s*(.+)$")


def extract(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Take the artifact fences out of the model's text.

    Returns the text with each fence replaced by a one-line placeholder, and
    the raw artifacts in the order they appeared. This runs **before** anything
    else reads the text, because the ordinary parser strips anything shaped
    like a tag and would destroy a canvas on sight.
    """
    raw: list[dict[str, Any]] = []

    def take(match: re.Match[str]) -> str:
        if len(raw) >= _MAX_ARTIFACTS:
            return ""
        lang = match.group("lang").lower().split("-")[-1]
        raw.append({"kind": lang, "info": match.group("info").strip(), "body": match.group("body")})
        return "\n\n" + PLACEHOLDER % (len(raw) - 1) + "\n\n"

    return _FENCE.sub(take, str(text or "")), raw


def placeholder_index(line: str) -> int | None:
    """The artifact a placeholder line stands for, if that is what it is."""
    found = _PLACEHOLDER_LINE.search(str(line or ""))
    return int(found.group(1)) if found else None


def strip_placeholders(text: str) -> str:
    """The text as a reader would see it with the artifacts left out."""
    return " ".join(_PLACEHOLDER_LINE.sub(" ", str(text or "")).split())


def build(one: dict[str, Any]) -> dict[str, Any] | None:
    """A block from one raw artifact, or None if there is nothing usable in it."""
    if one.get("kind") == "figure":
        return figure(_spec(one.get("body")))
    return canvas(one.get("info"), one.get("body"))


def _spec(body: Any) -> dict[str, Any] | None:
    """The JSON a figure fence should hold. A model that wrapped it in prose,
    or trailed a comma, is given one more chance before it is given up on."""
    text = str(body or "").strip()
    if not text:
        return None
    for attempt in (text, text[text.find("{"): text.rfind("}") + 1] if "{" in text and "}" in text else ""):
        if not attempt:
            continue
        try:
            found = json.loads(attempt)
        except ValueError:
            try:
                found = json.loads(re.sub(r",\s*([}\]])", r"\1", attempt))
            except ValueError:
                continue
        if isinstance(found, dict):
            return found
    return None


# ---------------------------------------------------------------------------
# A canvas: the model's own markup, for the sandbox
# ---------------------------------------------------------------------------

def canvas(title: Any, body: Any) -> dict[str, Any] | None:
    """An interactive piece, as written, with what the author should know about it.

    Nothing is rewritten. Either it is let through whole or it is not let
    through at all, because a half-edited piece of script is worse than none:
    it would run, and it would be wrong in a way nobody wrote.
    """
    source = str(body or "").strip()
    if not source or len(source) > _MAX_CANVAS_CHARS or not _HAS_TAG.search(source):
        return None
    if _FORBIDDEN_TAGS.search(source) or _META_REFRESH.search(source):
        return None
    name = " ".join(str(title or "").split())[:_MAX_TITLE] or "Built for this question"
    notes: list[str] = []
    if _EXTERNAL.search(source):
        notes.append("It asks for a file from another site, which it is not allowed to load, so that part will be missing.")
    if _EVAL.search(source):
        notes.append("It builds code from text as it runs, which this deployment's policy refuses outside development.")
    return {
        "type": "canvas",
        "title": name,
        "html": source,
        "notes": notes,
        # The model's own writing. It is never shown as checked against a source.
        "provenance": "general_knowledge",
    }


# ---------------------------------------------------------------------------
# A figure: our geometry, the model's data
# ---------------------------------------------------------------------------

_WIDTH = 720
_PAD = 16
#: Average advance of the app's text, as a fraction of its size. Used to break
#: a line, because SVG will not do it and the real metrics are not here.
_ADVANCE = 0.545


def _clean(value: Any, limit: int = 240) -> str:
    """One line of plain text: no markup, no runs of space, bounded."""
    out = re.sub(r"<[^>\n]{1,200}>", "", str(value or "")).replace("`", "")
    out = re.sub(r"\*\*(.+?)\*\*", r"\1", out)
    out = " ".join(out.split())
    return out[:limit].rstrip()


def _esc(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


#: A source marker, as the model writes it in prose.
_SOURCE_LABEL = re.compile(r"\s*\[(?:E|S)\d+\]")


def _wrap(text: str, width_px: float, size: float, max_lines: int = 3) -> list[str]:
    """`text` broken to fit `width_px` at font size `size`.

    Source markers come off here, and only here. In prose `[E1]` is a control
    the reader presses to see the passage; drawn into a picture it is a control
    that does nothing, which reads as a fault. The markers stay in the figure's
    own words, which is what provenance is decided from and what a reader
    without the picture is given -- so the figure is still marked with where it
    came from, and the run it sits in says so above it.
    """
    per_line = max(6, int(width_px / (size * _ADVANCE)))
    words, lines, line = _SOURCE_LABEL.sub("", text).split(), [], ""
    for word in words:
        trial = f"{line} {word}".strip()
        if len(trial) <= per_line or not line:
            line = trial
        else:
            lines.append(line)
            line = word
            if len(lines) == max_lines:
                break
    if line and len(lines) < max_lines:
        lines.append(line)
    if not lines:
        return []
    if len(lines) == max_lines and len(" ".join(words)) > sum(len(x) for x in lines):
        lines[-1] = lines[-1][: max(1, per_line - 1)].rstrip() + "…"
    return lines


def _text(x: float, y: float, lines: list[str], cls: str, size: float, anchor: str = "start") -> list[str]:
    """A run of text as one `<text>` with a `<tspan>` per line."""
    if not lines:
        return []
    out = [f'<text class="{cls}" x="{x:.1f}" y="{y:.1f}" font-size="{size:g}" text-anchor="{anchor}">']
    for n, line in enumerate(lines):
        dy = 0 if n == 0 else size * 1.35
        out.append(f'<tspan x="{x:.1f}" dy="{dy:.1f}">{_esc(line)}</tspan>')
    out.append("</text>")
    return out


def _items(spec: dict[str, Any], limit: int) -> list[tuple[int, dict[str, Any]]]:
    """The usable entries, each with its position in `spec["items"]`.

    The position is carried because a figure can be drawn a second time from
    some of its entries (`without`), and that needs to know which entry each
    drawn line came from -- the drawn set is already narrower than what was
    sent, since an entry with nothing in it is passed over here.
    """
    found = spec.get("items")
    if not isinstance(found, list):
        return []
    return [(n, one) for n, one in enumerate(found) if isinstance(one, dict)][:limit]


def figure(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """A figure block from the model's data, or None if the data will not draw.

    The caller gets back the `<svg>` and the figure's text as well, because a
    drawing is not readable on its own: the text is what the provenance machinery
    reads, what `to_markdown` keeps, and what a reader with a screen reader hears.
    """
    if not isinstance(spec, dict):
        return None
    kind = str(spec.get("kind") or "").strip().lower()
    if kind not in FIGURE_KINDS:
        return None
    title = _clean(spec.get("title"), 90)
    caption = _clean(spec.get("caption"), 180)
    drawn = _DRAW[kind](spec, title, caption)
    if drawn is None:
        return None
    svg, lines, positions = drawn
    return {
        "type": "figure",
        "figure": kind,
        "title": title,
        "caption": caption,
        "svg": svg,
        # What the drawing says, in words: the alternative to the picture, and
        # the text whose provenance the figure then takes. One line per entry
        # drawn, in the order they were drawn.
        "text": "\n".join(lines),
        "items": [],
        # Enough to draw it again from fewer entries. `positions` says which
        # entry of `spec["items"]` each line came from, and is None for a kind
        # whose lines do not correspond to entries one for one (a tree).
        "spec": spec,
        "positions": positions,
    }


def without(block: dict[str, Any], drop: set[int]) -> dict[str, Any] | None:
    """The same figure, drawn again without the lines in `drop`.

    This is what lets a figure behave like prose when part of it breaks a rule.
    A paragraph that makes one claim it cannot support loses that sentence and
    the rest stands; before this, a figure in the same position lost everything,
    because its text is baked into its geometry and there was no way to take one
    entry out of a drawing that had already been made. So it is made again, from
    the entries that survived.

    `None` when there is nothing left worth drawing, which the caller treats as
    the figure being removed -- as does a kind whose lines are not entries
    (`positions is None`), where there is no sound way to choose what to leave out.
    """
    positions = block.get("positions")
    spec = block.get("spec")
    if not drop:
        return block
    if positions is None or not isinstance(spec, dict) or not isinstance(spec.get("items"), list):
        return None
    keep = {positions[n] for n in range(len(positions)) if n not in drop}
    items = [one for n, one in enumerate(spec["items"]) if n in keep]
    if not items:
        return None
    return figure({**spec, "items": items})


def _frame(title: str, caption: str, height: float, body: list[str], described: str) -> str:
    """The `<svg>` every figure is wrapped in: a viewBox, a name, and nothing else."""
    head: list[str] = []
    y = _PAD + 14
    if title:
        head += _text(_PAD, y, _wrap(title, _WIDTH - 2 * _PAD, 15, 2), "mv-title", 15)
        y += 15 * 1.35 * len(_wrap(title, _WIDTH - 2 * _PAD, 15, 2))
    foot: list[str] = []
    if caption:
        lines = _wrap(caption, _WIDTH - 2 * _PAD, 12, 2)
        foot += _text(_PAD, height + 14, lines, "mv-caption", 12)
        height += 14 + 12 * 1.35 * (len(lines) - 1) + _PAD
    total = height + _PAD
    return (
        f'<svg class="mv-figure" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_WIDTH} {total:.0f}" '
        f'width="100%" role="img" aria-label="{_esc(title or described)}" '
        f'preserveAspectRatio="xMidYMin meet">'
        + "".join(head) + "".join(body) + "".join(foot) + "</svg>"
    )


def _head_offset(title: str) -> float:
    if not title:
        return _PAD
    return _PAD + 14 + 15 * 1.35 * len(_wrap(title, _WIDTH - 2 * _PAD, 15, 2)) - 4


# --- timeline ---------------------------------------------------------------

def _timeline(spec: dict[str, Any], title: str, caption: str):
    rows = []
    for at, one in _items(spec, 12):
        label = _clean(one.get("label") or one.get("date"), 40)
        text = _clean(one.get("text") or one.get("title"), 220)
        if label or text:
            rows.append((at, label, text))
    if len(rows) < 2:
        return None
    axis_x = _PAD + 104
    y = _head_offset(title) + 10
    body = []
    said = []
    positions = []
    for _at, label, text in rows:
        lines = _wrap(text, _WIDTH - axis_x - 28 - _PAD, 13, 3)
        block_h = max(26, 13 * 1.35 * len(lines) + 12)
        cy = y + 11
        positions.append(cy)
        body += _text(axis_x - 20, cy + 4, _wrap(label, 96, 12, 2), "mv-when", 12, anchor="end")
        body += _text(axis_x + 20, cy + 4, lines, "mv-body", 13)
        body.append(f'<circle class="mv-node" cx="{axis_x}" cy="{cy}" r="5"/>')
        y += block_h
        said.append(f"{label} — {text}" if label and text else (label or text))
    rail = f'<line class="mv-rail" x1="{axis_x}" y1="{positions[0]}" x2="{axis_x}" y2="{positions[-1]}"/>'
    return _frame(title, caption, y, [rail] + body, "A timeline"), said, [at for at, _l, _t in rows]


# --- bars -------------------------------------------------------------------

def _bars(spec: dict[str, Any], title: str, caption: str):
    rows = []
    for at, one in _items(spec, 8):
        label = _clean(one.get("label"), 60)
        try:
            value = float(one.get("value"))
        except (TypeError, ValueError):
            continue
        if label and value >= 0:
            rows.append((at, label, value, _clean(one.get("note"), 80)))
    if len(rows) < 2:
        return None
    top = max(value for _a, _l, value, _n in rows) or 1.0
    label_w = 150
    track_x = _PAD + label_w + 12
    # The value sits at the end of its track, so the track can only be as long
    # as what is left once the longest value has its room. Measured, not
    # guessed at: a reserve picked by eye is how a note ends up cut in half.
    shown = [f"{value:g}" + (f" · {note}" if note else "") for _a, _l, value, note in rows]
    reserve = min(210.0, max(28.0, max(len(one) for one in shown) * 12 * _ADVANCE + 10))
    track_w = _WIDTH - track_x - _PAD - reserve
    fits = max(4, int((reserve - 10) / (12 * _ADVANCE)))
    y = _head_offset(title) + 12
    body, said = [], []
    for (_at, label, value, note), text in zip(rows, shown):
        lines = _wrap(label, label_w, 13, 2)
        height = max(24, 13 * 1.35 * len(lines) + 8)
        bar_y = y + height / 2 - 9
        width = max(3.0, track_w * (value / top))
        body += _text(_PAD + label_w, y + 13, lines, "mv-body", 13, anchor="end")
        body.append(f'<rect class="mv-track" x="{track_x}" y="{bar_y}" width="{track_w:.1f}" height="18" rx="4"/>')
        body.append(f'<rect class="mv-bar" x="{track_x}" y="{bar_y}" width="{width:.1f}" height="18" rx="4"/>')
        cut = text if len(text) <= fits else text[: fits - 1].rstrip() + "…"
        body += _text(track_x + track_w + 8, bar_y + 13, [cut], "mv-value", 12)
        y += height + 6
        said.append(f"{label}: {value:g}" + (f" ({note})" if note else ""))
    return _frame(title, caption, y, body, "A chart"), said, [at for at, _l, _v, _n in rows]


# --- flow -------------------------------------------------------------------

def _flow(spec: dict[str, Any], title: str, caption: str):
    rows = []
    for at, one in _items(spec, 7):
        label = _clean(one.get("label") or one.get("term"), 70)
        text = _clean(one.get("text"), 200)
        if label or text:
            rows.append((at, label, text))
    if len(rows) < 2:
        return None
    y = _head_offset(title) + 10
    inner = _WIDTH - 2 * _PAD - 56
    body, said = [], []
    for n, (_at, label, text) in enumerate(rows):
        head = _wrap(label, inner, 13.5, 2)
        lines = _wrap(text, inner, 12.5, 3)
        height = 16 + 13.5 * 1.35 * len(head) + (12.5 * 1.35 * len(lines) + 4 if lines else 0)
        body.append(f'<rect class="mv-card" x="{_PAD + 28}" y="{y:.1f}" width="{inner + 12}" height="{height:.1f}" rx="8"/>')
        body.append(f'<circle class="mv-step" cx="{_PAD + 14}" cy="{y + height / 2:.1f}" r="12"/>')
        body += _text(_PAD + 14, y + height / 2 + 4, [str(n + 1)], "mv-step-text", 12, anchor="middle")
        ty = y + 14 + 13.5 * 0.8
        body += _text(_PAD + 40, ty, head, "mv-lead", 13.5)
        if lines:
            body += _text(_PAD + 40, ty + 13.5 * 1.35 * len(head) + 2, lines, "mv-body", 12.5)
        y += height
        if n < len(rows) - 1:
            body.append(f'<path class="mv-arrow" d="M{_PAD + 14} {y + 2} L{_PAD + 14} {y + 12}"/>')
            body.append(f'<path class="mv-arrow-head" d="M{_PAD + 10} {y + 10} L{_PAD + 14} {y + 15} L{_PAD + 18} {y + 10} Z"/>')
            y += 18
        said.append(f"{n + 1}. {label}" + (f" — {text}" if text else ""))
    return _frame(title, caption, y, body, "A sequence of steps"), said, [at for at, _l, _t in rows]


# --- tree -------------------------------------------------------------------

def _tree(spec: dict[str, Any], title: str, caption: str):
    def read(nodes: Any, depth: int) -> list[dict[str, Any]]:
        if depth > 2 or not isinstance(nodes, list):
            return []
        out = []
        for one in nodes[:6]:
            if not isinstance(one, dict):
                continue
            label = _clean(one.get("label") or one.get("term"), 70)
            if not label:
                continue
            out.append({"label": label, "text": _clean(one.get("text"), 160),
                        "children": read(one.get("children"), depth + 1)})
        return out

    roots = read(spec.get("items"), 0)
    if not roots or sum(1 for r in roots for _c in (r["children"] or [1])) < 2:
        return None
    y = _head_offset(title) + 10
    body, said = [], []
    total = [0]

    def draw(node: dict[str, Any], depth: int, prefix: str) -> None:
        nonlocal y
        if total[0] >= 14:
            return
        total[0] += 1
        x = _PAD + depth * 30
        inner = _WIDTH - x - _PAD - 8
        head = _wrap(node["label"], inner, 13.5 if depth == 0 else 13, 2)
        lines = _wrap(node["text"], inner, 12.5, 2)
        size = 13.5 if depth == 0 else 13
        if depth:
            height = size * 1.35 * len(head) + (12.5 * 1.35 * len(lines) if lines else 0) + 6
            body.append(f'<rect class="mv-twig" x="{x - 10}" y="{y - 2:.1f}" width="3" height="{height:.1f}" rx="1.5"/>')
        body.extend(_text(x, y + size * 0.85, head, "mv-lead" if depth == 0 else "mv-body-strong", size))
        y += size * 1.35 * len(head)
        if lines:
            body.extend(_text(x, y + 12.5 * 0.85, lines, "mv-body", 12.5))
            y += 12.5 * 1.35 * len(lines)
        y += 8
        said.append(f"{prefix}{node['label']}" + (f" — {node['text']}" if node["text"] else ""))
        for child in node["children"]:
            draw(child, depth + 1, prefix + "  ")

    for root in roots:
        draw(root, 0, "")
        y += 6
    # No positions: a tree's lines are a flattened walk of nested nodes, so
    # there is no entry to take out of `items` that corresponds to one of them.
    # A tree that loses a line therefore loses the whole figure (`without`).
    return _frame(title, caption, y, [b for b in body if b], "A hierarchy"), said, None


# --- compare ----------------------------------------------------------------

def _compare(spec: dict[str, Any], title: str, caption: str):
    columns = [_clean(c, 40) for c in (spec.get("columns") or []) if _clean(c, 40)][:3]
    rows = []
    for at, one in _items(spec, 8):
        label = _clean(one.get("label") or one.get("term"), 60)
        cells = [_clean(c, 180) for c in (one.get("cells") or [])][: len(columns)]
        if label and len(cells) == len(columns) and any(cells):
            rows.append((at, label, cells))
    if len(columns) < 2 or len(rows) < 2:
        return None
    label_w = 140
    gap = 10
    col_w = (_WIDTH - 2 * _PAD - label_w - gap * len(columns)) / len(columns)
    y = _head_offset(title) + 12
    body, said = [], []
    for n, name in enumerate(columns):
        x = _PAD + label_w + gap + n * (col_w + gap)
        body += _text(x, y, _wrap(name, col_w, 12.5, 2), "mv-column", 12.5)
    y += 10
    for _at, label, cells in rows:
        head = _wrap(label, label_w, 13, 3)
        drawn = [_wrap(cell, col_w - 16, 12.5, 4) for cell in cells]
        height = max(13 * 1.35 * len(head), max((12.5 * 1.35 * len(d) for d in drawn), default=0)) + 20
        body.append(f'<line class="mv-row-rule" x1="{_PAD}" y1="{y:.1f}" x2="{_WIDTH - _PAD}" y2="{y:.1f}"/>')
        body += _text(_PAD, y + 20, head, "mv-body-strong", 13)
        for n, lines in enumerate(drawn):
            x = _PAD + label_w + gap + n * (col_w + gap)
            body.append(f'<rect class="mv-cell" x="{x - 8}" y="{y + 7:.1f}" width="{col_w:.1f}" height="{height - 12:.1f}" rx="6"/>')
            body += _text(x, y + 20, lines, "mv-body", 12.5)
        y += height
        # Each row names its own columns, so a row reads on its own: it has to,
        # because a row is the unit provenance judges and the unit that can be
        # taken out. A separate header line would belong to no row and would
        # leave the lines and the entries out of step.
        said.append(f"{label} — " + "; ".join(f"{name}: {cell}" for name, cell in zip(columns, cells) if cell))
    body.append(f'<line class="mv-row-rule" x1="{_PAD}" y1="{y:.1f}" x2="{_WIDTH - _PAD}" y2="{y:.1f}"/>')
    return _frame(title, caption, y + 4, body, "A comparison"), said, [at for at, _l, _c in rows]


# --- cycle ------------------------------------------------------------------

def _cycle(spec: dict[str, Any], title: str, caption: str):
    rows = []
    for at, one in _items(spec, 6):
        label = _clean(one.get("label") or one.get("term"), 44)
        if label:
            rows.append((at, label, _clean(one.get("text"), 120)))
    if len(rows) < 3:
        return None
    top = _head_offset(title) + 6
    size = 252.0
    cx, cy, radius = _WIDTH / 2, top + size / 2, size / 2 - 30
    body, said = [], []
    body.append(f'<circle class="mv-orbit" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}"/>')
    for n, (_at, label, text) in enumerate(rows):
        angle = -math.pi / 2 + n * 2 * math.pi / len(rows)
        px, py = cx + radius * math.cos(angle), cy + radius * math.sin(angle)
        body.append(f'<circle class="mv-node" cx="{px:.1f}" cy="{py:.1f}" r="7"/>')
        anchor = "middle" if abs(math.cos(angle)) < 0.35 else ("start" if math.cos(angle) > 0 else "end")
        ox = 0 if anchor == "middle" else (16 if anchor == "start" else -16)
        oy = 4 if abs(math.cos(angle)) >= 0.35 else (-16 if math.sin(angle) < 0 else 22)
        body += _text(px + ox, py + oy, _wrap(label, 180, 13, 2), "mv-body-strong", 13, anchor=anchor)
        said.append(f"{n + 1}. {label}" + (f" — {text}" if text else ""))
    return _frame(title, caption, top + size, body, "A cycle"), said, [at for at, _l, _t in rows]


_DRAW = {"timeline": _timeline, "bars": _bars, "flow": _flow, "tree": _tree,
         "compare": _compare, "cycle": _cycle}


# ---------------------------------------------------------------------------
# A figure from blocks the model already wrote
# ---------------------------------------------------------------------------

def derive(blocks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A figure drawn from an answer that did not ask for one.

    An answer whose shape is already a figure -- a run of dated entries, a
    comparison table, a numbered sequence -- can be drawn without the model
    doing anything differently, and without inventing a single value: every
    label and every line comes from a block that is already in the answer and
    has already been checked. It returns None unless there is enough to draw,
    which is most of the time; a thin drawing is worse than none.

    It runs **after** provenance, and takes the provenance of the block it drew
    from rather than being read again. The words have already been judged once;
    judging them a second time in a different shape could only disagree with
    the first, and the reader would be shown a drawing whose footing differs
    from the list it was drawn from.
    """
    for block in blocks:
        kind = block.get("type")
        items = [one for one in (block.get("items") or []) if isinstance(one, dict)]
        drawn = None
        if kind == "timeline" and len(items) >= 3:
            drawn = figure({"kind": "timeline", "title": block.get("heading") or "In order of date",
                            "items": [{"label": one.get("date"), "text": one.get("text")} for one in items]})
        elif kind == "bullets" and len(items) >= 3:
            dated = [_DATED_ITEM.match(_clean(one.get("text"), 260)) for one in items]
            if all(dated):
                drawn = figure({"kind": "timeline", "title": block.get("heading") or "In order of date",
                                "items": [{"label": m.group(1), "text": m.group(2)} for m in dated]})
        elif kind == "table" and len(block.get("columns") or []) >= 3 and len(block.get("rows") or []) >= 2:
            columns = [str(c) for c in block["columns"]]
            rows = [{"label": (row.get("cells") or [""])[0], "cells": (row.get("cells") or [])[1:]}
                    for row in block["rows"] if isinstance(row, dict)]
            drawn = figure({"kind": "compare", "title": block.get("heading") or "Side by side",
                            "columns": columns[1:], "items": rows})
        elif kind == "steps" and 3 <= len(items) <= 7:
            drawn = figure({"kind": "flow", "title": block.get("heading") or "In sequence",
                            "items": [{"label": _clean(one.get("text"), 70)} for one in items]})
        if drawn:
            # `spec` and `positions` exist only so a figure can be drawn again
            # from fewer entries, which has already happened to the block this
            # was derived from. They are dropped rather than sent on.
            return {**{k: v for k, v in drawn.items() if k not in ("spec", "positions")},
                    "derived_from": block.get("id"),
                    "provenance": block.get("provenance") or "general_knowledge",
                    "sources": list(block.get("sources") or [])}
    return None
