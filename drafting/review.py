"""
The LLM review layer — what rules cannot judge.

**Rules first, LLM second.** `analyzer.py` owns objective validation: placeholders
left in, sections absent, annexures unreferenced. Those are deterministic, fast
and authoritative, and they run whether or not a model exists. This module adds
only what regex cannot do — a brief of what the document actually says, and
clause suggestions carrying real replacement text.

Three rules govern everything here:

1. **A suggestion must be usable.** "This clause could be more precise" is not a
   suggestion; it is a complaint. A finding without `original` and `replacement`
   is dropped at the parse boundary rather than shown, because a card whose
   Apply button cannot do anything is worse than no card.
2. **Rules win.** A finding that restates something the rules already said is
   discarded. The LLM never re-reports a placeholder the regex found, and never
   contradicts a deterministic result.
3. **Nothing is applied.** Findings are recommendations. The draft changes only
   when the lawyer presses Apply, exactly as with statutory suggestions.

### Why JSONL

The model is asked for one JSON object per line. A line is complete the moment
its newline arrives, so a finding can be emitted while the model is still
writing the next one — the alternative is a single JSON array that cannot be
parsed until the last byte, which on a local model means two minutes of nothing.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Generator, Iterable, Iterator, Optional

from Backend.drafting import content as content_layer
from Backend.drafting.analyzer import rule_fingerprints
from Backend.drafting.templates_registry import TEMPLATES
from Backend.llm import prompt_safety

log = logging.getLogger("madhav.drafting.review")

BRIEF = "brief"
SUGGESTION = "suggestion"

# A local model asked for "as many as you find" will pad. Bounded so the panel
# stays readable and the stream stays short.
MAX_FINDINGS = 6

# Below this the "original" is too short to locate unambiguously in the
# document, and Apply would replace the wrong occurrence.
_MIN_ANCHOR = 12


@dataclass
class ReviewFinding:
    title: str
    body: str
    section: Optional[str] = None
    original: Optional[str] = None
    replacement: Optional[str] = None
    confidence: str = "medium"

    def as_insight(self, index: int) -> dict[str, Any]:
        """The shape the Insights panel renders, tagged as model-authored."""
        return {
            "id": f"ai-{index}-{re.sub(r'[^a-z0-9]+', '-', self.title.lower())[:40]}",
            "kind": "clause",
            "source": "llm",
            "severity": "suggestion",
            "confidence": self.confidence,
            "title": self.title,
            "body": self.body,
            "anchor": self.section or None,
            "original": self.original,
            "replacement": self.replacement,
        }


@dataclass
class ReviewResult:
    brief: str = ""
    findings: list[ReviewFinding] = field(default_factory=list)

    def as_dict(self, version: str) -> dict[str, Any]:
        return {
            "version": version,
            "status": "complete",
            "brief": self.brief,
            "findings": [f.as_insight(i) for i, f in enumerate(self.findings)],
        }


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def build_review_prompt(text: str, template: dict[str, Any],
                        already_found: Iterable[str]) -> str:
    """Ask for a brief, then usable suggestions, as one JSON object per line."""
    title = template.get("title") or "legal document"
    known = sorted({f for f in already_found if len(f) > 3})[:12]
    known_block = (
        "\nALREADY REPORTED by deterministic checks -- do NOT repeat any of these:\n"
        + "\n".join(f"- {k}" for k in known)
        if known else ""
    )
    sections = ", ".join((template.get("sections") or [])[:8])

    return f"""You are Madhav, a Senior Advocate reviewing a junior's draft {title} before it is filed.

Read the draft below and reply with ONE JSON OBJECT PER LINE. No prose outside the
JSON, no markdown fences, no numbering. Each line must be valid JSON on its own.

FIRST LINE -- a brief of THIS document, from what it actually says:
{{"kind": "brief", "text": "<2-4 sentences: what relief is sought, on what facts, on what grounds. Name the parties and the provision if the draft states them. Do NOT describe the template or the document type in the abstract.>"}}

THEN up to {MAX_FINDINGS} lines, each a concrete drafting improvement:
{{"kind": "suggestion", "title": "<6 words>", "body": "<why this weakens the draft>", "section": "<the heading it sits under>", "original": "<the EXACT sentence from the draft you would replace, copied verbatim>", "replacement": "<the full replacement sentence, in finished pleading form>", "confidence": "high|medium|low"}}

NON-NEGOTIABLE RULES:
1. `original` must be copied EXACTLY from the draft, word for word, or the
   suggestion cannot be applied and will be discarded.
2. `replacement` must be the complete, finished text -- never a description of
   what to write, never "consider adding...". If you cannot write the improved
   text, omit the finding.
3. Do not invent facts, dates, case citations, statutory provisions or party
   names that are not already in the draft.
4. Do not repeat anything in the ALREADY REPORTED list.
5. Judge the drafting -- weak reasoning, vague assertions, an unsupported
   submission, a prayer that does not follow from the grounds. Do not comment on
   formatting, numbering or placeholders; those are checked elsewhere.
6. {prompt_safety.RULE}
{known_block}

The document is expected to cover: {sections}

DRAFT:
{prompt_safety.fence(text, 'draft')}

BEGIN. First line is the brief object.
"""


# ---------------------------------------------------------------------------
# Streaming parse
# ---------------------------------------------------------------------------

_FENCE = re.compile(r"^\s*```(?:json)?\s*$")


def parse_jsonl(chunks: Iterator[str]) -> Generator[dict[str, Any], None, None]:
    """Yield each JSON object as soon as its line completes.

    Tolerant by design: a local model will sometimes wrap the output in a code
    fence, number the lines, or emit a blank one. A line that will not parse is
    skipped rather than aborting the review — one malformed finding should not
    cost the lawyer the other five.
    """
    buffer = ""
    for chunk in chunks:
        buffer += chunk
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            obj = _parse_line(line)
            if obj is not None:
                yield obj
    obj = _parse_line(buffer)
    if obj is not None:
        yield obj


def _parse_line(line: str) -> Optional[dict[str, Any]]:
    line = line.strip()
    if not line or _FENCE.match(line):
        return None
    # Strip a leading "1." / "- " the model may have added despite instructions.
    line = re.sub(r"^\s*(?:\d+[.)]|[-*])\s*", "", line)
    if not line.startswith("{"):
        return None
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def to_finding(obj: dict[str, Any], draft_text: str,
               already: set[str]) -> Optional[ReviewFinding]:
    """Validate one parsed object into a finding, or reject it.

    Rejection is the common case and that is fine. Everything here is a reason a
    card would have been useless or wrong on screen.
    """
    if _clean(obj.get("kind")).lower() != SUGGESTION:
        return None

    original = _clean(obj.get("original"))
    replacement = _clean(obj.get("replacement"))
    title = _clean(obj.get("title"))
    body = _clean(obj.get("body"))

    if not title or not body:
        return None

    # Rule 1: a suggestion without usable replacement text is a complaint.
    if not original or not replacement:
        log.debug("review: dropped a finding with no replacement text")
        return None
    if replacement == original:
        return None
    if len(original) < _MIN_ANCHOR:
        # Too short to anchor: Apply would hit the first coincidental match.
        return None

    # Rule 2: `original` must really be in the draft, or Apply silently no-ops.
    # Compared on normalised whitespace, since the model reflows what it quotes.
    if _clean(original).lower() not in _clean(draft_text).lower():
        log.debug("review: dropped a finding whose anchor is not in the draft")
        return None

    # Rule 3: never restate what the rules already reported.
    haystack = f"{title} {body} {original}".lower()
    if any(mark and mark in haystack for mark in already):
        log.debug("review: dropped finding duplicating a rule finding: %r", title)
        return None

    confidence = _clean(obj.get("confidence")).lower()
    return ReviewFinding(
        title=title,
        body=body,
        section=_clean(obj.get("section")) or None,
        original=original,
        replacement=replacement,
        confidence=confidence if confidence in {"high", "medium", "low"} else "medium",
    )


def review_stream(
    draft_html: str,
    template_key: str | None,
    rule_findings: list[dict[str, Any]],
    tokens: Iterator[str],
) -> Generator[tuple[str, Any], None, None]:
    """Drive one review, yielding `("brief"|"finding", payload)` as they arrive.

    The caller owns the model call and the SSE framing; this owns the parsing,
    validation and de-duplication, which is what makes it testable without one.
    """
    template = TEMPLATES.get(template_key or "", {})
    draft_text = content_layer.to_plain_text(draft_html)
    already = rule_fingerprints(rule_findings)

    emitted = 0
    seen_titles: set[str] = set()
    for obj in parse_jsonl(tokens):
        kind = _clean(obj.get("kind")).lower()
        if kind == BRIEF:
            brief = _clean(obj.get("text"))
            if brief:
                yield (BRIEF, brief)
            continue
        if emitted >= MAX_FINDINGS:
            break
        finding = to_finding(obj, draft_text, already)
        if not finding:
            continue
        key = finding.title.lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        emitted += 1
        yield (SUGGESTION, finding)


def stale_marker(stored: dict[str, Any] | None, current_version: str) -> dict[str, Any] | None:
    """A stored review, marked stale when the document has moved on.

    Findings quote text that may no longer exist. Showing them against newer
    content without saying so would point the lawyer at a sentence they have
    already changed.
    """
    if not stored:
        return None
    stale = stored.get("version") != current_version
    findings = [dict(f, stale=True) for f in stored.get("findings", [])] if stale else stored.get("findings", [])
    return {**stored, "stale": stale, "findings": findings}
