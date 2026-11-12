"""From what the model wrote to typed blocks a screen can render.

    parse(text, presentation) -> list of blocks
    to_markdown(blocks)       -> the same content as plain Markdown

The model writes Markdown under headings a presentation gave it
(`study/presentations.py`). This reads that text and returns blocks from a
fixed vocabulary, `TYPES`. A screen renders a block by its type and never sees
markup the model wrote: there is no HTML block and no way to ask for one.

It is forgiving on purpose. A model that ignores the headings, writes a list
where a table was asked for, or stops half-way through a row still produces
text, and that text is kept as paragraphs rather than thrown away. `fallbacks`
on the result counts how often that happened, so a prompt that the model does
not follow shows up in diagnostics instead of in front of a reader.

Blocks here carry content only. Where each part came from is decided
afterwards, by `study/provenance.py`.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.study import artifacts
from Backend.study.presentations import Presentation, Section

TYPES: tuple[str, ...] = ("paragraph", "bullets", "steps", "table", "timeline", "definitions", "relations",
                          "example", "note", "quote", "practice", "result_list", "detail",
                          # Made rather than written: a figure drawn from the model's data, and an
                          # interactive piece the model wrote for one question. `study/artifacts.py`.
                          "figure", "canvas")

_HEADING = re.compile(r"^\s{0,3}(?:#{1,6}\s+(.+?)\s*#*|\*\*([^*]{2,80})\*\*:?)\s*$")
_ORDERED = re.compile(r"^\s{0,6}(\d{1,2})[.)]\s+(.*\S)\s*$")
_BULLET = re.compile(r"^\s{0,6}[-*•]\s+(.*\S)\s*$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_TABLE_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_DATED = re.compile(r"^\**\s*((?:c\.\s*|circa\s+)?(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:[A-Z][a-z]{2,8}\.?\s+)?(?:1[6-9]\d{2}|20\d{2})s?"
                    r"(?:\s*[-–]\s*(?:1[6-9]\d{2}|20\d{2}))?)\s*\**\s*(?:[—–:-]|\bto\b)\s*(.+)$")
_TERM = re.compile(r"^\**([^*:—–]{2,80}?)\**\s*(?::|—|–| - )\s*\**\s*(.+)$")
_RELATION = re.compile(r"^(.{2,90}?)\s*(?:—|–|->|→| - )\s*(.{2,60}?)\s*(?:—|–|->|→| - )\s*(.{2,400})$")
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_EMPH = re.compile(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])")
_TAG = re.compile(r"<[^>\n]{1,200}>")
_MAX_BLOCKS = 60
_MAX_ROWS = 24
_MAX_COLUMNS = 6
_MAX_ITEMS = 30


def clean(text: str) -> str:
    """Inline text as it will be shown: no markup of any kind. Emphasis marks
    and anything shaped like a tag are removed, never interpreted."""
    out = _BOLD.sub(lambda m: m.group(1) or m.group(2), str(text or ""))
    out = _EMPH.sub(lambda m: m.group(1), out)
    out = _TAG.sub("", out).replace("`", "")
    return " ".join(out.split())


def _norm(heading: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", clean(heading).casefold().split(" — ")[0].split(" - ")[0]).strip()


def _section_for(heading: str, presentation: Presentation) -> Section | None:
    wanted = _norm(heading)
    for section in presentation.sections:
        known = _norm(section.heading)
        if wanted == known or wanted.startswith(known) or (len(wanted) > 5 and known.startswith(wanted)):
            return section
    return None


def _split_sections(text: str, presentation: Presentation) -> list[tuple[str | None, Section | None, list[str]]]:
    """(heading as written, the section it is, its lines), in order."""
    out: list[tuple[str | None, Section | None, list[str]]] = [(None, None, [])]
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        m = _HEADING.match(line)
        heading = (m.group(1) or m.group(2)) if m else None
        # "**Term**: meaning" on one line is a definition, not a heading.
        if heading and (line.lstrip().startswith("#") or _section_for(heading, presentation) is not None):
            title = clean(heading).split(" — ")[0].strip(" :")
            out.append((title, _section_for(heading, presentation), []))
        else:
            out[-1][2].append(line)
    return [part for part in out if part[0] or any(ln.strip() for ln in part[2])]


def _elements(lines: list[str]) -> list[dict[str, Any]]:
    """The primitive shapes in a run of lines: paragraphs, lists, tables, quotes."""
    out: list[dict[str, Any]] = []
    para: list[str] = []

    def flush() -> None:
        if para:
            out.append({"type": "paragraph", "text": clean(" ".join(para))})
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            flush()
            i += 1
            continue
        if _TABLE_ROW.match(line):
            flush()
            rows: list[list[str]] = []
            while i < len(lines) and (_TABLE_ROW.match(lines[i]) or _TABLE_RULE.match(lines[i])):
                if not _TABLE_RULE.match(lines[i]):
                    rows.append([clean(cell) for cell in _TABLE_ROW.match(lines[i]).group(1).split("|")])
                i += 1
            out.append({"type": "table", "rows": rows})
            continue
        if (m := _ORDERED.match(line)) or (b := _BULLET.match(line)):
            flush()
            ordered = bool(m)
            items: list[str] = []
            while i < len(lines):
                mm = _ORDERED.match(lines[i]) if ordered else _BULLET.match(lines[i])
                if mm:
                    items.append(mm.group(2) if ordered else mm.group(1))
                elif lines[i].strip() and lines[i][:1] in " \t" and items and not (_BULLET.match(lines[i]) or _ORDERED.match(lines[i])):
                    items[-1] += " " + lines[i].strip()          # a wrapped line of the same item
                elif lines[i].strip() and (_BULLET.match(lines[i]) or _ORDERED.match(lines[i])) and lines[i][:1] in " \t" and items:
                    inner = _BULLET.match(lines[i]) or _ORDERED.match(lines[i])
                    items[-1] += "; " + inner.group(inner.lastindex)   # a nested point, kept with its parent
                else:
                    break
                i += 1
            out.append({"type": "steps" if ordered else "bullets", "items": [clean(x) for x in items if clean(x)]})
            continue
        if _QUOTE.match(line):
            flush()
            quoted: list[str] = []
            while i < len(lines) and _QUOTE.match(lines[i]):
                quoted.append(_QUOTE.match(lines[i]).group(1))
                i += 1
            out.append({"type": "quote", "text": clean(" ".join(quoted))})
            continue
        para.append(line.strip())
        i += 1
    flush()
    return [e for e in out if e.get("text") or e.get("items") or e.get("rows")]


def _table(element: dict[str, Any]) -> dict[str, Any] | None:
    rows = [r for r in element.get("rows") or [] if any(c for c in r)]
    if len(rows) < 2 or len(rows[0]) < 2:
        return None
    width = min(len(rows[0]), _MAX_COLUMNS)
    body = [(r + [""] * width)[:width] for r in rows[1:_MAX_ROWS + 1]]
    return {"type": "table", "columns": rows[0][:width], "rows": [{"cells": r} for r in body]}


def _texts(elements: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for e in elements:
        if e.get("text"):
            out.append(e["text"])
        out += e.get("items") or []
        out += [" — ".join(c for c in row if c) for row in e.get("rows") or []]
    return [t for t in out if t]


def _shape(kind: str, elements: list[dict[str, Any]], counter: dict[str, int]) -> list[dict[str, Any]]:
    """The blocks one section becomes. What does not fit its kind is kept as it was written."""
    if not elements:
        return []
    listed = [x for e in elements if e["type"] in ("bullets", "steps") for x in e["items"]]
    if kind == "short":
        first = next((e for e in elements if e["type"] == "paragraph"), None)
        head = {"type": "paragraph", "role": "short", "text": first["text"]} if first else None
        rest = [e for e in elements if e is not first]
        return ([head] if head else []) + _shape("prose", rest, counter)
    if kind in ("bullets", "steps"):
        if listed:
            return [{"type": kind, "items": [{"text": t} for t in listed[:_MAX_ITEMS]]}] + \
                   [e for e in elements if e["type"] not in ("bullets", "steps")]
        counter["fallbacks"] += 1
        return elements
    if kind == "table":
        made = next((t for t in (_table(e) for e in elements if e["type"] == "table") if t), None)
        if made:
            return [made] + [e for e in elements if e["type"] != "table"]
        counter["fallbacks"] += 1
        return [e for e in elements if e["type"] != "table"] or \
               [{"type": "paragraph", "text": t} for t in _texts(elements)]
    if kind == "timeline":
        dated, loose = [], []
        for text in listed or [e["text"] for e in elements if e["type"] == "paragraph"]:
            m = _DATED.match(text)
            (dated.append({"date": clean(m.group(1)), "text": clean(m.group(2))}) if m else loose.append(text))
        if dated:
            return [{"type": "timeline", "items": dated[:_MAX_ITEMS]}] + \
                   ([{"type": "bullets", "items": [{"text": t} for t in loose]}] if loose else [])
        counter["fallbacks"] += 1
        return elements
    if kind == "definitions":
        terms = []
        for text in listed:
            m = _TERM.match(text)
            if m:
                terms.append({"term": clean(m.group(1)), "text": clean(m.group(2))})
        if terms and len(terms) == len(listed):
            return [{"type": "definitions", "items": terms[:_MAX_ITEMS]}] + \
                   [e for e in elements if e["type"] not in ("bullets", "steps")]
        counter["fallbacks"] += 1
        return elements
    if kind == "relations":
        links = []
        for text in listed:
            m = _RELATION.match(text)
            if m:
                last, _, why = m.group(3).partition(":")
                links.append({"from": clean(m.group(1)), "relation": clean(m.group(2)), "to": clean(last),
                              "text": clean(why)})
        if links and len(links) == len(listed):
            return [{"type": "relations", "items": links[:_MAX_ITEMS]}]
        counter["fallbacks"] += 1
        return elements
    if kind in ("example", "note"):
        texts = _texts(elements)
        return [{"type": kind, "text": " ".join(texts)}] if texts else []
    return elements                       # prose, and anything unrecognised


def _practice(parts: dict[str, str]) -> list[dict[str, Any]]:
    if not parts.get("question"):
        return []
    return [{"type": "practice", "question": parts["question"], "answer": parts.get("answer") or "",
             "text": parts.get("why") or ""}]


def _place(blocks: list[dict[str, Any]], raw: list[dict[str, Any]], counter: dict[str, int]) -> list[dict[str, Any]]:
    """Put the artifacts back where their fences were.

    `artifacts.extract` left a marker on a line of its own for each one. A
    marker that survived puts its artifact in the reader's order; one the model
    chewed up on the way through does not lose the artifact, it only loses its
    place, so what is left over is added at the end rather than dropped.
    """
    if not raw:
        return blocks
    out: list[dict[str, Any]] = []
    placed: set[int] = set()

    def made(index: int, heading: str | None) -> None:
        if index in placed or index >= len(raw):
            return
        built = artifacts.build(raw[index])
        if built is None:
            counter["fallbacks"] += 1
            placed.add(index)
            return
        placed.add(index)
        out.append({**built, **({"heading": heading} if heading else {})})

    for block in blocks:
        index = artifacts.placeholder_index(block.get("text") or "")
        if index is None:
            out.append(block)
            continue
        rest = artifacts.strip_placeholders(block.get("text") or "")
        heading = block.get("heading")
        if rest:
            out.append({**block, "text": rest})
            heading = None
        made(index, heading)
    for index in range(len(raw)):
        made(index, None)
    return out


def parse(text: str, presentation: Presentation) -> dict[str, Any]:
    """Blocks from the model's Markdown. Never raises on what a model wrote."""
    counter = {"fallbacks": 0, "unknown_headings": 0}
    blocks: list[dict[str, Any]] = []
    practice: dict[str, str] = {}
    # Artifacts come out first: the ordinary reader below strips anything shaped
    # like a tag, which would quietly destroy a canvas before it was ever seen.
    text, raw_artifacts = artifacts.extract(text)
    sections = _split_sections(text, presentation)
    matched = sum(1 for _h, section, _l in sections if section is not None)
    for heading, section, lines in sections:
        elements = _elements(lines)
        if section is not None and section.kind in ("question", "answer", "why"):
            practice[section.kind] = " ".join(_texts(elements))
            continue
        if section is None and heading:
            counter["unknown_headings"] += 1
        made = _shape(section.kind if section else "prose", elements, counter)
        for n, block in enumerate(made):
            if heading and n == 0:
                block["heading"] = section.heading if section else heading
            if block["type"] in ("bullets", "steps") and block.get("items") and isinstance(block["items"][0], str):
                block["items"] = [{"text": t} for t in block["items"][:_MAX_ITEMS]]
            if block["type"] == "table" and "columns" not in block:
                shaped = _table(block)
                if shaped is None:
                    counter["fallbacks"] += 1
                    block = {"type": "paragraph", "text": " ".join(_texts([block])), **(
                        {"heading": block["heading"]} if block.get("heading") else {})}
                else:
                    block = {**shaped, **({"heading": block["heading"]} if block.get("heading") else {})}
            blocks.append(block)
    blocks += _practice(practice)
    if presentation.sections and not matched and blocks:
        counter["fallbacks"] += 1          # the headings were not used at all
    blocks = _place(blocks, raw_artifacts, counter)
    for n, block in enumerate(blocks[:_MAX_BLOCKS]):
        block["id"] = f"b{n + 1}"
    return {"blocks": blocks[:_MAX_BLOCKS], **counter, "sections_matched": matched,
            "artifacts": sum(1 for b in blocks[:_MAX_BLOCKS] if b["type"] in ("figure", "canvas"))}


def to_markdown(blocks: list[dict[str, Any]]) -> str:
    """The same content as plain Markdown: what is stored as the answer's text,
    and what a client that knows nothing of blocks can still show."""
    out: list[str] = []
    for block in blocks:
        if block.get("heading"):
            out.append(f"## {block['heading']}")
        kind = block["type"]
        if kind in ("paragraph", "example", "note"):
            out.append(block.get("text") or "")
        elif kind == "quote":
            out.append("> " + (block.get("text") or ""))
        elif kind == "bullets":
            out.append("\n".join(f"- {i['text']}" for i in block.get("items") or []))
        elif kind == "steps":
            out.append("\n".join(f"{n}. {i['text']}" for n, i in enumerate(block.get("items") or [], 1)))
        elif kind == "timeline":
            out.append("\n".join(f"- {i['date']} — {i['text']}" for i in block.get("items") or []))
        elif kind == "definitions":
            out.append("\n".join(f"- {i['term']}: {i['text']}" for i in block.get("items") or []))
        elif kind == "relations":
            out.append("\n".join(f"- {i['from']} — {i['relation']} — {i['to']}" + (f": {i['text']}" if i.get("text") else "")
                                 for i in block.get("items") or []))
        elif kind == "table":
            columns = block.get("columns") or []
            lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
            lines += ["| " + " | ".join(row.get("cells") or []) + " |" for row in block.get("rows") or []]
            out.append("\n".join(lines))
        elif kind == "practice":
            out.append(f"Question: {block.get('question')}\n\nAnswer: {block.get('answer')}\n\n{block.get('text') or ''}".strip())
        elif kind == "figure":
            # The drawing cannot go in plain text; what it says can, and that is
            # what a reader without it, or a client that knows no blocks, gets.
            out.append("\n".join(part for part in (block.get("title"), block.get("text"),
                                                   block.get("caption")) if part))
        elif kind == "canvas":
            out.append(f"[{block.get('title') or 'An interactive piece'} — built for this question. "
                       f"It needs a screen to use.]")
        elif kind == "result_list":
            out.append("\n".join(f"{n}. {i.get('title')}" + (f" ({i['year']})" if i.get("year") else "")
                                 + (f" [{i['label']}]" if i.get("label") else "")
                                 for n, i in enumerate(block.get("items") or [], 1)))
    return "\n\n".join(part for part in out if part.strip())
