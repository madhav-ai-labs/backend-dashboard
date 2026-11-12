"""Where each part of a study answer came from, decided by the server.

    apply(blocks, evidence) -> blocks, each part marked with its provenance,
                               and a report of what was taken out

A study answer may draw on two very different things: passages that were
retrieved, and what the model knows in general. A reader has to be able to
tell them apart at a glance, and the difference must not depend on the model
describing its own work honestly. So it is decided here, from what is on the
page:

* A sentence that carries the label of a retrieved passage (`[E1]`) is
  **source-backed**. It is then held to the standard every other answer in
  this product is held to: the existing check (`rag/hallucination_guard.py`)
  confirms the label is real and that every judgment named, citation given and
  passage quoted is in the retrieved material.
* A sentence that carries no label is **general knowledge**. It is shown as
  such, marked as not verified, in a block of its own.
* The two never share a block. A paragraph that mixes them is split.

General knowledge is allowed to explain. It is not allowed to cite. A sentence
with no source that names a judgment, gives a reporter citation or puts words
in quotation marks is claiming an authority it has not shown, and a model that
does that is at its most likely to be inventing. Such a sentence is removed
from the answer and counted in `removed`; it is never shown with a warning
beside it.

A label covers the sentences leading up to it in the same paragraph, back to
the previous label: that is where a writer puts a citation. A sentence after
the last label of a paragraph is covered by nothing.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.rag import citation_verifier
from Backend.study import artifacts

#: Where a part of an answer came from. The first four can appear on a block;
#: the last two are sources this deployment does not consult, named so that an
#: answer can say so.
CLASSES: tuple[str, ...] = ("madhav_database", "user_material", "general_knowledge", "madhav_analysis",
                            "official_source", "web")
LABELS: dict[str, str] = {
    "madhav_database": "Madhav database",
    "user_material": "Your material",
    "general_knowledge": "General model knowledge — not verified against a source",
    "madhav_analysis": "Madhav's own note",
    "official_source": "Official source",
    "web": "Web source",
}
SOURCED: frozenset[str] = frozenset({"madhav_database", "user_material"})
MIXED = "mixed"

REMOVAL_REASONS: dict[str, str] = {
    "named_judgment": "It named a judgment without pointing to a source.",
    "citation": "It gave a citation without pointing to a source.",
    "quotation": "It quoted words without pointing to a source.",
}

_LABEL = re.compile(r"\[((?:E|S)\d+)\]")
_LABEL_RUN = re.compile(r"^(?:\s*[,;]?\s*\[(?:E|S)\d+\])+")
_BOUNDARY = re.compile(r"[.!?][\"”’)\]]*\s+")
# Not the end of a sentence: "State v. Rao", "S. 438", "Art. 21", "No. 3", "i.e. …".
_ABBREVIATION = re.compile(r"(?:\b(?:v|vs|mr|mrs|ms|dr|no|nos|s|ss|sec|secs|art|arts|cl|ch|ltd|co|inc|hon|j|jj|cj|cf|"
                           r"para|paras|p|pp|rs|etc|viz|ors|anr|vol|ed|edn|i\.e|e\.g|u\.s|a\.i\.r)|\b[A-Z])\.[\"”’)\]]*\s+$",
                           re.IGNORECASE)
_NO_LOOKUP = None


def sentences(text: str) -> list[str]:
    """A paragraph as sentences, each with the labels that follow it."""
    text = " ".join(str(text or "").split())
    out: list[str] = []
    start = 0
    for m in _BOUNDARY.finditer(text):
        if _ABBREVIATION.search(text[start:m.end()]):
            continue
        end = m.end()
        # "…before arrest. [E1] In deciding…": the label belongs to what it follows.
        run = _LABEL_RUN.match(text[end:])
        if run:
            end += run.end()
            while end < len(text) and text[end] == " ":
                end += 1
        out.append(text[start:end].strip())
        start = end
    if text[start:].strip():
        out.append(text[start:].strip())
    merged: list[str] = []
    for piece in out:
        if merged and (_LABEL_RUN.match(piece) and not _LABEL.sub("", piece).strip(" ,;.")):
            merged[-1] = f"{merged[-1]} {piece}"         # a label left on its own
        elif piece:
            merged.append(piece)
    return merged


def _classify(labels: list[str], classes: dict[str, str]) -> str:
    found = {classes[label] for label in labels}
    return "user_material" if found == {"user_material"} else "madhav_database"


def _unsourced_claim(text: str) -> str | None:
    """Why a sentence with no source may not stay, or None if it may."""
    if citation_verifier.authorities_in(text):
        return "named_judgment"
    if citation_verifier.citations_in(text):
        return "citation"
    if citation_verifier.quotations_in(text):
        return "quotation"
    return None


_STEM = re.compile(r"[a-z]{4,}")
# Words any sentence about law shares with any judgment. They are not evidence
# that a passage says what a sentence says.
_COMMON = frozenset(
    "court courts case cases judge judges judgment judgments decision decisions legal law laws held hold holds which "
    "would their there these those other such been have with from that this also under when where must shall should "
    "could about into than then were them they what being between because while does said made make makes given "
    "upon only more most some very whether person persons matter matters state states order orders section sections "
    "article articles applied apply applies means meaning rule rules principle principles right rights".split())
#: Below this share of a sentence's own words, the passage it cites is not taken to say it.
MIN_SUPPORT = 0.3


def _stems(text: str) -> set[str]:
    # The first five letters: "weighs" and "weigh", "accusation" and "accused" are one word here.
    return {w[:5] for w in _STEM.findall(str(text or "").casefold()) if w not in _COMMON}


def support(sentence: str, cited: str) -> tuple[int, int]:
    """(words of the sentence found in what it cites, words of the sentence)."""
    words = _stems(_LABEL.sub(" ", sentence))
    return len(words & _stems(cited)), len(words)


def _supported(sentence: str, cited: str) -> bool:
    """Does the passage a sentence cites contain what the sentence says?

    A label is a claim that a passage supports a sentence. A model told to
    label its sources will label everything, including what it knew anyway, and
    a reader then sees "source-backed" on a sentence its source never said. So
    the label is honoured only if the passage shares enough of the sentence's
    own words. This is a test of wording, not of meaning: it can miss a faithful
    paraphrase in different words, and such a sentence is then shown as general
    knowledge, which understates it. It cannot make an unsupported sentence
    look supported, which is the error that matters.
    """
    shared, total = support(sentence, cited)
    return total < 4 or shared >= max(2, -(-total * MIN_SUPPORT // 1))


class _Report:
    def __init__(self, classes: dict[str, str], texts: dict[str, str] | None = None) -> None:
        self.classes = classes
        self.texts = texts or {}
        self.removed: list[dict[str, str]] = []
        self.unknown_labels = 0
        #: Sentences that cited a passage which does not contain their words.
        self.unsupported_labels = 0
        #: Labels taken off an invented example.
        self.stripped = 0
        self.counts: dict[str, int] = {}

    def unit(self, text: str, *, inherited: list[str] | None = None, where: str | None = None,
             illustration: bool = False) -> dict[str, Any] | None:
        """One sentence, item or row: its text, its class and its sources. None if it is removed."""
        found = list(dict.fromkeys(_LABEL.findall(text)))
        unknown = [label for label in found if label not in self.classes]
        if unknown:
            self.unknown_labels += len(unknown)
        labels = [label for label in found if label in self.classes] or list(inherited or [])
        if labels and not illustration and self.texts and not _supported(text, " ".join(self.texts.get(l, "") for l in labels)):
            self.unsupported_labels += 1
            labels, unknown = [], found
        if illustration:
            # An invented example rests on no source, whatever label the model put on it.
            self.stripped += bool(found)
            labels, unknown = [], found
        for label in unknown:               # a label that supports nothing is taken off
            text = text.replace(f"[{label}]", "")
        if unknown:
            text = " ".join(text.split()).replace(" .", ".").replace(" ,", ",")
        if not _LABEL.sub("", text).strip(" .,;:—–-"):
            return None
        if labels:
            provenance = _classify(labels, self.classes)
        else:
            reason = _unsourced_claim(text)
            if reason and not (illustration and reason == "quotation"):
                # In a made-up example a character may speak; nobody may be cited.
                self.removed.append({"reason": reason, "where": where or ""})
                return None
            provenance = "general_knowledge"
        self.counts[provenance] = self.counts.get(provenance, 0) + 1
        return {"text": text, "provenance": provenance, "sources": labels}


def _paragraph_units(text: str, report: _Report, where: str | None, illustration: bool = False) -> list[dict[str, Any]]:
    pieces = sentences(text)
    if illustration:
        return [u for u in (report.unit(p, where=where, illustration=True) for p in pieces) if u is not None]
    # A label covers the sentences before it, back to the previous label.
    covering: list[list[str]] = [[] for _ in pieces]
    pending: list[int] = []
    for i, piece in enumerate(pieces):
        own = [label for label in dict.fromkeys(_LABEL.findall(piece)) if label in report.classes]
        if own:
            for j in pending:
                covering[j] = own
            pending = []
        else:
            pending.append(i)
    units = []
    for piece, inherited in zip(pieces, covering):
        unit = report.unit(piece, inherited=inherited, where=where)
        if unit is not None:
            units.append(unit)
    return units


def _merge(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Consecutive sentences of one class become one run of text."""
    runs: list[dict[str, Any]] = []
    for unit in units:
        if runs and runs[-1]["provenance"] == unit["provenance"]:
            runs[-1]["text"] += " " + unit["text"]
            runs[-1]["sources"] = list(dict.fromkeys(runs[-1]["sources"] + unit["sources"]))
        else:
            runs.append({**unit, "sources": list(unit["sources"])})
    return runs


def _of_items(items: list[dict[str, Any]]) -> tuple[str | None, list[str]]:
    classes = {i["provenance"] for i in items}
    sources = list(dict.fromkeys(s for i in items for s in i.get("sources") or []))
    return (classes.pop() if len(classes) == 1 else (MIXED if classes else None)), sources


def apply(blocks: list[dict[str, Any]], evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Mark every part of an answer with where it came from, and take out what
    claims an authority it does not show."""
    classes = {str(e["evidence_id"]): (e.get("source_class") or "madhav_database") for e in evidence if e.get("evidence_id")}
    texts = {str(e["evidence_id"]): " ".join(str(e.get(k) or "") for k in ("text", "case_title", "citation", "document_title"))
             for e in evidence if e.get("evidence_id")}
    report = _Report(classes, texts)
    out: list[dict[str, Any]] = []
    pending_heading: str | None = None

    def emit(block: dict[str, Any]) -> None:
        nonlocal pending_heading
        if pending_heading and not block.get("heading"):
            block = {**block, "heading": pending_heading}
        pending_heading = None
        out.append(block)

    for block in blocks:
        kind, where = block["type"], block.get("heading")
        if block.get("provenance") == "madhav_analysis":
            report.counts["madhav_analysis"] = report.counts.get("madhav_analysis", 0) + 1
            emit(block)
            continue
        if where:
            pending_heading = where
        if kind == "canvas":
            # Markup the model wrote. There is no sentence in it to check, and
            # it rests on nothing, so it is general knowledge every time.
            report.counts["general_knowledge"] = report.counts.get("general_knowledge", 0) + 1
            emit(block)
            continue
        if kind == "figure":
            # A drawing is read exactly as the same words would be read in
            # prose, and **one entry at a time**. Reading the whole figure as a
            # single unit would let one labelled entry carry the unlabelled
            # ones: a model that writes four entries and cites a source for one
            # of them would have the other three treated as sourced too. That
            # is the laundering this rule exists to stop.
            #
            # An entry that is removed takes the figure with it. Everywhere
            # else the offending sentence is dropped and the rest stands, but a
            # figure is already drawn -- its text is baked into the geometry --
            # so there is no version of it with that entry taken out. Losing
            # the drawing is the honest outcome; the words it was drawn from
            # are still in the answer above it.
            lines = [line for line in (block.get("text") or "").split("\n") if line.strip()]
            units = [report.unit(line, where=where) for line in lines] or [None]
            dropped = {n for n, unit in enumerate(units) if unit is None}
            if dropped:
                # An entry that breaks a rule is taken out and the figure is
                # drawn again from the rest, exactly as a paragraph keeps its
                # other sentences. It has to be drawn again rather than edited
                # because its text is baked into its geometry. If too little is
                # left to draw, the figure goes.
                redrawn = artifacts.without(block, dropped)
                if redrawn is None:
                    continue
                block = {**block, **redrawn,
                         **({"heading": block["heading"]} if block.get("heading") else {})}
                lines = [line for line in (block.get("text") or "").split("\n") if line.strip()]
                units = [report.unit(line, where=where) for line in lines]
                if not units or any(unit is None for unit in units):
                    continue
            classes = {unit["provenance"] for unit in units}
            # A list labels each item beside itself and a table labels each row.
            # A figure can do neither -- it is one drawing in one frame -- so a
            # figure whose entries do not agree takes the lower reading rather
            # than `mixed`: the whole of it is shown as not verified, which is
            # true of part of it, and the sources are dropped with it so that a
            # label cannot appear to vouch for a drawing it only half covers.
            # The prose above still carries the citations.
            one = len(classes) == 1
            emit({**{k: v for k, v in block.items() if k not in ("spec", "positions")},
                  "text": "\n".join(unit["text"] for unit in units),
                  "provenance": classes.pop() if one else "general_knowledge",
                  "sources": list(dict.fromkeys(s for unit in units for s in unit["sources"])) if one else []})
            continue
        base = {k: v for k, v in block.items() if k not in ("text", "items", "rows", "heading", "question", "answer")}
        if kind in ("paragraph", "example", "note", "quote"):
            for run in _merge(_paragraph_units(block.get("text") or "", report, where, illustration=kind == "example")):
                emit({**base, **run})
        elif kind in ("bullets", "steps", "timeline", "definitions", "relations"):
            items = []
            for item in block.get("items") or []:
                joined = " ".join(str(item.get(k) or "") for k in ("term", "from", "relation", "to", "date", "text"))
                unit = report.unit(joined, where=where)
                if unit is not None:
                    tidy = _tidy(unit, classes)
                    items.append({**item, **{k: tidy(item[k]) for k in ("term", "from", "relation", "to", "date", "text")
                                             if item.get(k)},
                                  "provenance": unit["provenance"], "sources": unit["sources"]})
            if items:
                provenance, sources = _of_items(items)
                emit({**base, "items": items, "provenance": provenance, "sources": sources})
        elif kind == "table":
            rows = []
            for row in block.get("rows") or []:
                unit = report.unit(" ".join(row.get("cells") or []), where=where)
                if unit is not None:
                    tidy = _tidy(unit, classes)
                    rows.append({"cells": [tidy(c) for c in row.get("cells") or []],
                                 "provenance": unit["provenance"], "sources": unit["sources"]})
            if rows:
                provenance, sources = _of_items(rows)
                emit({**base, "rows": rows, "provenance": provenance, "sources": sources})
        elif kind == "practice":
            parts = {}
            for key in ("question", "answer", "text"):
                runs = _merge(_paragraph_units(block.get(key) or "", report, "Practice"))
                parts[key] = " ".join(r["text"] for r in runs)
                parts.setdefault("_runs", []).extend(runs)
            runs = parts.pop("_runs")
            if parts["question"]:
                provenance, sources = _of_items(runs)
                emit({**base, **parts, "provenance": provenance, "sources": sources})
        else:
            emit({**block, "provenance": block.get("provenance") or "madhav_analysis"})
    for n, block in enumerate(out):
        block["id"] = f"b{n + 1}"
    sourced = [b for b in out if b.get("provenance") in SOURCED or b.get("provenance") == MIXED]
    general = [b for b in out if b.get("provenance") in ("general_knowledge", MIXED)]
    return {
        "blocks": out,
        "removed": report.removed,
        "unknown_labels": report.unknown_labels,
        "unsupported_labels": report.unsupported_labels,
        "stripped": report.stripped,
        "counts": report.counts,
        "grounding": "none" if not out else ("sourced" if sourced and not general else
                                             ("general" if general and not sourced else
                                              ("mixed" if sourced and general else "analysis"))),
    }


def _strip_unknown(text: Any, classes: dict[str, str]) -> str:
    out = str(text or "")
    for label in _LABEL.findall(out):
        if label not in classes:
            out = out.replace(f"[{label}]", "")
    return " ".join(out.split())


def _tidy(unit: dict[str, Any], classes: dict[str, str]):
    """How the text of an item or a cell is shown, given what its unit turned
    out to be: a part that rests on no source shows no label at all."""
    if unit["sources"]:
        return lambda text: _strip_unknown(text, classes)
    return lambda text: " ".join(_LABEL.sub("", str(text or "")).split()).replace(" .", ".").replace(" ,", ",")


def sourced_text(blocks: list[dict[str, Any]]) -> str:
    """The source-backed part of an answer, as text: what the existing check is run on."""
    parts: list[str] = []
    for block in blocks:
        if block.get("provenance") == "madhav_analysis" and block["type"] != "result_list":
            continue
        if block["type"] in ("paragraph", "example", "note", "quote"):
            if block.get("provenance") in SOURCED:
                parts.append(block.get("text") or "")
        elif block["type"] == "practice":
            if block.get("provenance") in SOURCED or block.get("provenance") == MIXED:
                parts.append(" ".join(str(block.get(k) or "") for k in ("question", "answer", "text")))
        elif block["type"] == "table":
            parts += [" ".join(r.get("cells") or []) for r in block.get("rows") or [] if r.get("provenance") in SOURCED]
        elif block["type"] == "result_list":
            parts += [f"{i.get('title') or ''} [{i['label']}]" for i in block.get("items") or [] if i.get("label")]
        else:
            parts += [" ".join(str(i.get(k) or "") for k in ("term", "from", "relation", "to", "date", "text"))
                      for i in block.get("items") or [] if i.get("provenance") in SOURCED]
    return "\n\n".join(p for p in parts if p.strip())


def flag_unsupported(blocks: list[dict[str, Any]], evidence: list[dict[str, Any]]) -> int:
    """Mark the source-backed blocks that name something their sources do not contain.

    The answer's label (`verified` or not) comes from the existing check run
    over the whole source-backed text. This says *which* block a problem is
    in, so a reader is not left to find it. It asks the corpus nothing: a
    judgment that is real but not in the passages is still unsupported here.
    """
    flagged = 0
    for block in blocks:
        if block.get("provenance") not in SOURCED and block.get("provenance") != MIXED:
            continue
        text = sourced_text([block])
        if not text:
            continue
        checked = citation_verifier.verify(text, evidence, corpus=citation_verifier.Corpus(authority=None, citation=None))
        problems = [a["text"] for a in checked["authorities"] + checked["citations"] if not a["supported"]]
        problems += ["a quotation" for q in checked["quotations"] if not q["found"]]
        if problems:
            block["unsupported"] = problems[:5]
            flagged += 1
    return flagged
