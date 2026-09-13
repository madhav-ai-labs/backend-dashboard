"""
Refinement analysis: what was asked, what actually changed, and what drifted.

Model-free and side-effect-free. `drafting_router.refine_draft` owns the model
call and the commit; everything here is pure functions over two strings, which
is what makes it testable without Ollama and safe to run inside a stream.

### Why this exists

`POST /drafting/refine` asked the model for the COMPLETE revised document and
wrote whatever came back. Two consequences:

* A one-line instruction could quietly reword an entire pleading, and nothing
  measured that or said so.
* The panel answered every success with "Done — I've updated the draft", whether
  or not a single character had moved. A fabricated confirmation is the same
  defect as the statutory silent-rewrite this codebase removed last pass: the
  product asserting an outcome it has not verified.

So: classify what the instruction actually asked for, diff what happened, and
report the difference between the two. Legal substance — facts, names, dates,
provisions, citations, prayers, amounts — is watched separately and harder,
because those are the things that must never move by accident.

### The scope rule

Scope is decided by **what the instruction names**. Name a placeholder and it is
a field edit; name a quoted phrase, a paragraph number or a section and it is
scoped to that. Name nothing specific — "rewrite this to be more concise" — and
the instruction *is* broad, so breadth is intended and is never flagged.

That rule is deliberately mechanical. Guessing at intent from verbs would flag
legitimate broad edits, which the brief rules out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Iterable, Optional

from Backend.drafting import content as content_layer, statutory
from Backend.drafting.analyzer import _CITATION_RE
from Backend.drafting.templates_registry import TEMPLATES

# Status values the endpoint returns. `failed` is raised as an error by the
# router rather than produced here.
CHANGED = "changed"
NO_CHANGE = "no_change"
FAILED = "failed"

# Scope kinds, narrowest first.
FIELD = "field"
PHRASE = "phrase"
PARAGRAPH = "paragraph"
SECTION = "section"
DOCUMENT = "document"


# ---------------------------------------------------------------------------
# Document structure
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\d+[.)]\s*)?([A-Z][A-Z0-9 &/,'()-]{3,})\s*$")
_PARA_NUMBER_RE = re.compile(r"^\s*(\d+)[.)]\s")


@dataclass(frozen=True)
class Block:
    """One paragraph-sized unit of the draft, with the section it sits under."""

    index: int
    text: str
    section: Optional[str]
    number: Optional[int]  # the pleading's own paragraph number, when numbered


def split_blocks(text: str) -> list[Block]:
    """Split a draft into blocks, tracking the section heading each falls under.

    Blank-line separated — so the input is projected to plain text first.
    `content` is canonical HTML, which contains no blank lines at all: without
    the projection every draft read as ONE block, and a change summary could
    only ever say "revised 1 paragraph" however much had actually moved.

    A heading is its own block AND becomes the section for everything after it,
    so a changed heading is attributed to itself.
    """
    blocks: list[Block] = []
    section: Optional[str] = None
    for raw in re.split(r"\n\s*\n", content_layer.to_plain_text(text or "")):
        chunk = raw.strip()
        if not chunk:
            continue
        first_line = chunk.splitlines()[0].strip()
        heading = _HEADING_RE.match(first_line)
        if heading and len(chunk.splitlines()) == 1:
            section = heading.group(1).strip()
            blocks.append(Block(len(blocks), chunk, section, None))
            continue
        number_match = _PARA_NUMBER_RE.match(chunk)
        blocks.append(
            Block(
                len(blocks),
                chunk,
                section,
                int(number_match.group(1)) if number_match else None,
            )
        )
    return blocks


def normalise(text: str) -> str:
    """Whitespace-insensitive form, so reflowing alone is not a change.

    Public because the router compares documents with it too: a model that
    reflows the text it was told to leave alone must not read as an edit.
    """
    return re.sub(r"\s+", " ", text or "").strip()


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

# `replace "X" with "Y"` / `change 'X' to 'Y'` — straight or curly quotes.
_QUOTED_RE = re.compile(r"[\"'‘’“”]([^\"'‘’“”]{2,})[\"'‘’“”]")
_PLACEHOLDER_RE = re.compile(r"\[([A-Za-z0-9 _./-]{2,40})\]")
_PARA_REF_RE = re.compile(r"\b(?:para(?:graph)?s?\.?)\s*(\d+)", re.IGNORECASE)


@dataclass
class EditScope:
    kind: str
    targets: list[str] = field(default_factory=list)
    paragraph_numbers: list[int] = field(default_factory=list)
    sections: list[str] = field(default_factory=list)

    @property
    def is_broad(self) -> bool:
        return self.kind == DOCUMENT

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "targets": self.targets,
            "paragraph_numbers": self.paragraph_numbers,
            "sections": self.sections,
        }


def section_names(template_key: str | None) -> list[str]:
    """Every section this document type declares, for matching against prose."""
    tmpl = TEMPLATES.get(template_key or "")
    if not tmpl:
        return []
    return [
        *tmpl.get("sections", []),
        *tmpl.get("conditional_sections", []),
        *tmpl.get("optional_sections", []),
    ]


def _mentioned_sections(instruction: str, template_key: str | None,
                        content: str = "") -> list[str]:
    """Sections the instruction names, by the template's or the draft's own words.

    Matched on the distinctive part of a section name: "Prayer" out of
    "Prayer", "Grounds" out of "Grounds for Bail". A single common word like
    "Court" is not enough on its own -- it appears in half the section names and
    in most sentences.
    """
    lowered = instruction.lower()
    found: list[str] = []
    seen: set[str] = set()
    # The template's declared names and the draft's own headings both count --
    # deduped case-insensitively, or "Prayer" and "PRAYER" both land and the
    # summary names the same section twice.
    candidates = list(section_names(template_key))
    candidates += [b.section for b in split_blocks(content) if b.section]
    for name in candidates:
        if not name or name.strip().lower() in seen:
            continue
        seen.add(name.strip().lower())
        words = [w for w in re.findall(r"[a-z]{4,}", name.lower())
                 if w not in _SECTION_STOPWORDS]
        if not words:
            continue
        if any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in words):
            found.append(name)
    return found


_SECTION_STOPWORDS = {"details", "case", "header", "clause", "block", "the", "and", "with"}


def intended_scope(instruction: str, template_key: str | None = None,
                   content: str = "") -> EditScope:
    """What the instruction actually asked to change.

    Narrowest naming wins. An instruction that names nothing specific is a broad
    instruction by definition -- and a broad instruction is never flagged for
    being broad.
    """
    text = instruction or ""

    placeholders = [p.strip() for p in _PLACEHOLDER_RE.findall(text)]
    if placeholders:
        return EditScope(kind=FIELD, targets=placeholders)

    quoted = [q.strip() for q in _QUOTED_RE.findall(text)]
    if quoted:
        return EditScope(kind=PHRASE, targets=quoted)

    paragraphs = [int(n) for n in _PARA_REF_RE.findall(text)]
    if paragraphs:
        return EditScope(kind=PARAGRAPH, paragraph_numbers=paragraphs)

    # "Change the address to 4 MG Road" names a field without bracketing it.
    # Checked BEFORE sections, because naming a field is narrower than naming a
    # section and narrowest wins. Checked at all because, left to fall through,
    # it would read as DOCUMENT scope — and a DOCUMENT-scope edit is exempt from
    # every breadth check, so the instruction most likely to be a one-line
    # substitution would be the one instruction nothing watched.
    named = _DET_SET_FIELD.search(text)
    if named and _is_specific_field(named.group("fieldName").strip(), content):
        return EditScope(kind=FIELD, targets=[named.group("fieldName").strip()])

    sections = _mentioned_sections(text, template_key, content)
    if sections:
        return EditScope(kind=SECTION, sections=sections)

    return EditScope(kind=DOCUMENT)


# Words that make a phrase a description of the whole document rather than a
# field in it. "Change the entire petition to plain English" is a broad edit.
_BROAD_WORDS = {
    "entire", "whole", "complete", "full", "all", "everything", "every",
    "document", "draft", "petition", "application", "text", "wording", "tone",
    "language", "style", "formatting", "format",
}


def _is_specific_field(name: str, content: str) -> bool:
    """Is `name` a field of this draft, rather than a way of describing it?

    Two tests, both required. Short and not a broad word — and it has to
    actually appear in the draft, as a `[PLACEHOLDER]` or as plain text. A field
    the document does not contain is not a field edit; treating it as one would
    mark every real change out-of-scope and flag drift that never happened.
    """
    words = name.lower().split()
    if not words or len(words) > 3 or any(w in _BROAD_WORDS for w in words):
        return False
    if not content:
        return False
    if re.search(rf"\[\s*{re.escape(name)}\s*\]", content, re.IGNORECASE):
        return True
    return bool(re.search(rf"\b{re.escape(name)}\b", content, re.IGNORECASE))


# ---------------------------------------------------------------------------
# Deterministic edits -- no model, exact by construction
# ---------------------------------------------------------------------------

_DET_PLACEHOLDER_LINE = re.compile(
    r"^\s*\[([A-Za-z0-9 _./-]{2,40})\]\s*[-–—:=]\s*(.+?)\s*$"
)
_DET_REPLACE = re.compile(
    r"(?:replace|change|swap)\s+"
    r"[\"'‘’“”](?P<old>[^\"'‘’“”]{1,200})[\"'‘’“”]"
    r"\s+(?:with|to|for)\s+"
    r"[\"'‘’“”](?P<new>[^\"'‘’“”]{0,200})[\"'‘’“”]",
    re.IGNORECASE,
)
_DET_SET_FIELD = re.compile(
    r"(?:set|change|update|fill(?:\s+in)?)\s+(?:the\s+)?"
    r"(?:\[)?(?P<fieldName>[A-Za-z][A-Za-z ._-]{1,30}?)(?:\])?\s+"
    r"(?:to|as|with)\s+(?P<value>.+?)\s*$",
    re.IGNORECASE,
)


@dataclass
class DeterministicEdit:
    content: str
    rule: str
    old: str
    new: str


def _replace_placeholder(content: str, name: str, value: str) -> Optional[str]:
    """Fill every `[NAME]` occurrence, matching case-insensitively."""
    pattern = re.compile(rf"\[\s*{re.escape(name.strip())}\s*\]", re.IGNORECASE)
    if not pattern.search(content):
        return None
    return pattern.sub(value.replace("\\", r"\\"), content)


def try_deterministic(content: str, instruction: str) -> Optional[DeterministicEdit]:
    """Apply the instruction without a model, or return None to fall through.

    Covers the three shapes a lawyer actually types. Worth having for its own
    sake: it is instant, costs no generation, and cannot drift -- the edit is
    exactly the substitution asked for and nothing else can move.

    "Change the address to 4 MG Road" -- the example the hand-off called out --
    lands here whenever the draft carries an `[ADDRESS]` placeholder, which the
    drafting prompt's rule 9 guarantees for every unsupplied value.
    """
    if not content or not instruction:
        return None
    text = instruction.strip()

    match = _DET_PLACEHOLDER_LINE.match(text)
    if match:
        updated = _replace_placeholder(content, match.group(1), match.group(2))
        if updated and updated != content:
            return DeterministicEdit(updated, "placeholder", f"[{match.group(1)}]", match.group(2))
        return None

    match = _DET_REPLACE.search(text)
    if match:
        old, new = match.group("old"), match.group("new")
        if old and old in content:
            return DeterministicEdit(content.replace(old, new), "find_replace", old, new)
        return None

    match = _DET_SET_FIELD.search(text)
    if match:
        name = match.group("fieldName").strip()
        value = match.group("value").strip().rstrip(".")
        # Only when the draft really carries that placeholder. Without one there
        # is nothing unambiguous to substitute, so the model gets the job.
        updated = _replace_placeholder(content, name, value)
        if updated and updated != content:
            return DeterministicEdit(updated, "field", f"[{name}]", value)
        updated = _replace_placeholder(content, name.replace(" ", "_"), value)
        if updated and updated != content:
            return DeterministicEdit(updated, "field", f"[{name}]", value)
    return None


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

_SNIPPET = 240


def _clip(text: str) -> str:
    text = normalise(text)
    return text if len(text) <= _SNIPPET else text[: _SNIPPET - 1] + "…"


@dataclass
class Change:
    kind: str  # "edited" | "added" | "removed"
    section: Optional[str]
    paragraph: Optional[int]
    before: str
    after: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "section": self.section,
            "paragraph": self.paragraph,
            "before": self.before,
            "after": self.after,
        }


def diff_blocks(before: str, after: str) -> list[Change]:
    """Paragraph-level changes between two drafts.

    Whitespace-normalised, so reflowing a paragraph is not reported as an edit
    -- a change summary that cries wolf over line wrapping would be ignored, and
    then the real drift would be ignored with it.
    """
    old_blocks, new_blocks = split_blocks(before), split_blocks(after)
    matcher = SequenceMatcher(
        None, [normalise(b.text) for b in old_blocks], [normalise(b.text) for b in new_blocks]
    )
    changes: list[Change] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace":
            for offset in range(max(i2 - i1, j2 - j1)):
                old = old_blocks[i1 + offset] if i1 + offset < i2 else None
                new = new_blocks[j1 + offset] if j1 + offset < j2 else None
                if old and new:
                    changes.append(Change("edited", new.section or old.section,
                                          new.number or old.number,
                                          _clip(old.text), _clip(new.text)))
                elif new:
                    changes.append(Change("added", new.section, new.number, "", _clip(new.text)))
                elif old:
                    changes.append(Change("removed", old.section, old.number, _clip(old.text), ""))
        elif tag == "delete":
            for b in old_blocks[i1:i2]:
                changes.append(Change("removed", b.section, b.number, _clip(b.text), ""))
        elif tag == "insert":
            for b in new_blocks[j1:j2]:
                changes.append(Change("added", b.section, b.number, "", _clip(b.text)))
    return changes


def affected_sections(changes: Iterable[Change]) -> list[str]:
    seen: list[str] = []
    for change in changes:
        name = change.section
        if name and name not in seen:
            seen.append(name)
    return seen


# ---------------------------------------------------------------------------
# Legal-substance sentinels
# ---------------------------------------------------------------------------
#
# The brief names these explicitly: facts, names, dates, statutory provisions,
# citations, allegations, admissions, prayers/reliefs, amounts and procedural
# details must not move by accident. These are the ones that can be extracted
# reliably; the rest are covered by ordinary paragraph drift.

_DATE_RE = re.compile(
    r"\b(?:\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"
    r"|\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4})\b",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*[\d,]+(?:\.\d+)?(?:\s*(?:lakhs?|crores?))?", re.IGNORECASE)
_PARTY_RE = re.compile(r"^(.{2,80}?)\s*\.{2,}\s*(PETITIONER|RESPONDENT|APPELLANT|COMPLAINANT|ACCUSED|APPLICANT)",
                       re.IGNORECASE | re.MULTILINE)
_FIR_RE = re.compile(r"\bFIR\s*(?:No\.?|Number)?\s*[:\-]?\s*([\d]+\s*/\s*\d{2,4})", re.IGNORECASE)

SENTINEL_LABELS = {
    "provisions": "statutory provisions",
    "citations": "case citations",
    "dates": "dates",
    "amounts": "monetary amounts",
    "parties": "party names",
    "fir": "FIR particulars",
}


def extract_sentinels(text: str) -> dict[str, set[str]]:
    """The load-bearing facts of a pleading, in comparable form."""
    return {
        "provisions": {
            normalise(r.raw) for r in statutory.extract_references(text or "")
        },
        "citations": {normalise(c) for c in _CITATION_RE.findall(text or "")},
        "dates": {normalise(d) for d in _DATE_RE.findall(text or "")},
        "amounts": {normalise(a) for a in _AMOUNT_RE.findall(text or "")},
        "parties": {normalise(m.group(1)) for m in _PARTY_RE.finditer(text or "")},
        "fir": {normalise(f) for f in _FIR_RE.findall(text or "")},
    }


@dataclass
class SubstantiveDrift:
    kind: str
    label: str
    removed: list[str]
    added: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "label": self.label,
                "removed": self.removed, "added": self.added}


def substantive_drift(before: str, after: str, instruction: str) -> list[SubstantiveDrift]:
    """Legal substance that moved without the instruction naming it.

    A value the lawyer explicitly asked to change is not drift -- "change the
    FIR date to 2 March 2019" is supposed to move a date. Anything else that
    moves did so as a side effect, which is precisely what must never happen
    silently during an editing operation.
    """
    old, new = extract_sentinels(before), extract_sentinels(after)
    lowered = (instruction or "").lower()
    findings: list[SubstantiveDrift] = []
    for kind, label in SENTINEL_LABELS.items():
        removed = sorted(v for v in old[kind] - new[kind] if v)
        added = sorted(v for v in new[kind] - old[kind] if v)
        if not removed and not added:
            continue
        # A value the instruction names is a value the lawyer asked about.
        named_removed = [v for v in removed if v.lower() in lowered]
        named_added = [v for v in added if v.lower() in lowered]
        unasked_removed = [v for v in removed if v.lower() not in lowered]
        unasked_added = [v for v in added if v.lower() not in lowered]

        # ...and so is its counterpart. "Correct the FIR date to 15/02/2026"
        # names only the NEW date; the old one necessarily disappears, and
        # reporting that as unexplained drift would flag every deliberate
        # correction the lawyer makes. One counterpart is cancelled per named
        # value, so a second, unnamed date moving in the same edit still shows.
        unasked_removed = unasked_removed[len(named_added):]
        unasked_added = unasked_added[len(named_removed):]
        if not unasked_removed and not unasked_added:
            continue
        findings.append(SubstantiveDrift(kind, label, unasked_removed, unasked_added))
    return findings


# ---------------------------------------------------------------------------
# Drift assessment
# ---------------------------------------------------------------------------

@dataclass
class Drift:
    in_scope: bool
    scope: dict[str, Any]
    changed_paragraphs: int
    out_of_scope_paragraphs: int
    substantive: list[dict[str, Any]] = field(default_factory=list)
    note: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "in_scope": self.in_scope,
            "scope": self.scope,
            "changed_paragraphs": self.changed_paragraphs,
            "out_of_scope_paragraphs": self.out_of_scope_paragraphs,
            "substantive": self.substantive,
            "note": self.note,
        }


def _in_expected_scope(change: Change, scope: EditScope) -> bool:
    if scope.kind == DOCUMENT:
        return True
    if scope.kind == SECTION:
        return bool(change.section) and any(
            normalise(s).lower() in normalise(change.section).lower()
            or normalise(change.section).lower() in normalise(s).lower()
            for s in scope.sections
        )
    if scope.kind == PARAGRAPH:
        return change.paragraph in scope.paragraph_numbers
    # FIELD and PHRASE: the block must have carried the target before the edit.
    haystack = (change.before or change.after).lower()
    return any(t.lower().strip("[]") in haystack for t in scope.targets)


def assess_drift(before: str, after: str, instruction: str, changes: list[Change],
                 scope: EditScope) -> Drift:
    out_of_scope = [c for c in changes if not _in_expected_scope(c, scope)]
    substantive = substantive_drift(before, after, instruction)

    note: Optional[str] = None
    if substantive:
        note = (
            "This edit also changed legal substance that the instruction did not mention: "
            + "; ".join(s.label for s in substantive)
            + ". Check these before filing — they were applied, not corrected automatically."
        )
    elif out_of_scope and not scope.is_broad:
        note = (
            f"{len(out_of_scope)} paragraph(s) outside the part you named were also changed. "
            "The edit was applied; review the summary below."
        )

    return Drift(
        # A broad instruction is broad by request, so breadth alone is in scope.
        in_scope=not out_of_scope and not substantive,
        scope=scope.as_dict(),
        changed_paragraphs=len(changes),
        out_of_scope_paragraphs=len(out_of_scope),
        substantive=[s.as_dict() for s in substantive],
        note=note,
    )


# ---------------------------------------------------------------------------
# The summary sentence
# ---------------------------------------------------------------------------

def build_summary(status: str, changes: list[Change], sections: list[str],
                  drift: Optional[Drift] = None, rule: str | None = None) -> str:
    """One honest sentence describing what happened.

    Derived entirely from the measured diff. There is deliberately no path here
    that produces an encouraging sentence without a change to back it -- that is
    the whole reason this function exists rather than a template string in the
    panel.
    """
    if status == NO_CHANGE:
        return "No changes made — I couldn't identify a safe change matching your instruction."
    if status == FAILED:
        return "That change could not be applied. The draft is unchanged."

    edited = sum(1 for c in changes if c.kind == "edited")
    added = sum(1 for c in changes if c.kind == "added")
    removed = sum(1 for c in changes if c.kind == "removed")
    parts: list[str] = []
    if edited:
        parts.append(f"revised {edited} paragraph{'' if edited == 1 else 's'}")
    if added:
        parts.append(f"added {added}")
    if removed:
        parts.append(f"removed {removed}")
    body = ", ".join(parts) if parts else "made one change"

    where = ""
    if sections:
        shown = ", ".join(sections[:3])
        where = f" in {shown}" + ("…" if len(sections) > 3 else "")

    lead = "Applied exactly as a direct substitution: " if rule else ""
    sentence = f"{lead}{body}{where}."
    if drift and drift.note:
        sentence = f"{sentence} {drift.note}"
    return sentence[:1].upper() + sentence[1:] if not lead else sentence
