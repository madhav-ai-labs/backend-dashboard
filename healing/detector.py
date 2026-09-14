"""Find metadata that the judgment itself contradicts — rules first, model second.

For one case at one source version:

1. **Evidence window.** The opening paragraphs, where the cause title, parties,
   court and case number live, and the closing ones, where the date usually is.
2. **Deterministic pass.** A field whose current value (as readers see it,
   corrections included) appears verbatim in that window is verified with no
   model call. If every field verifies, the case is `already_valid` and the job
   ends having cost nothing.
3. **Model pass, only for what is left** — fields missing or not found. Run as
   background work that yields to any user request between tokens.
4. **Mechanical evidence validation.** A model answer becomes a proposal only if
   the words it quotes are really in the passage it cites, the value it proposes
   is really in those words, and the value passes the field's shape check. A
   confident answer that fails any of these is discarded — and counted, so the
   rate at which the model invents support is visible.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from Backend.db import fetch_all
from Backend.healing import fields as F
from Backend.llm.adapter import generate_background_completion
from Backend.llm.scheduler import P2

log = logging.getLogger("madhav.healing.detector")

#: Paragraphs from the top of the judgment. The cause title block rarely runs
#: past this even in multi-party matters.
OPENING_PARAGRAPHS = 10
#: And from the bottom, where "Dated this 12th day of March, 2019" lives.
CLOSING_PARAGRAPHS = 3
#: Per passage, to keep the prompt inside a local model's useful context.
MAX_PASSAGE_CHARS = 1_800
#: A quote shorter than this is too easy to "find" by accident.
MIN_QUOTE_CHARS = 6

VERDICTS = ("correct", "incorrect", "missing", "cannot_determine")


@dataclass
class Passage:
    ref: str
    text: str
    paragraph_uid: str | None = None
    paragraph_number: int | None = None
    page_number: int | None = None
    chunk_uid: str | None = None
    position: str = "opening"
    #: Row ids. `metadata_correction_candidates.evidence_*_ids` are bigint[], so
    #: the uids above (which the viewer anchors on) are not what those columns take.
    paragraph_id: int | None = None
    chunk_id: int | None = None


@dataclass
class Proposal:
    field: str
    current_value: str | None
    suggested_value: str
    correction_class: str
    confidence: float
    reason: str
    passage: Passage
    quote: str
    highlight: dict[str, int] | None
    evidence_match: str  # exact | normalized

    def evidence_payload(self) -> dict[str, Any]:
        return {
            "passage": asdict(self.passage),
            "quote": self.quote,
            "highlight": self.highlight,
            "evidence_match": self.evidence_match,
        }


@dataclass
class Detection:
    outcome: str  # already_valid | no_discrepancy | proposals | model_unavailable
    field_states: dict[str, str]
    proposals: list[Proposal] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    model_called: bool = False
    raw_model_output: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "field_states": self.field_states,
            "proposals": [
                {"field": p.field, "suggested_value": p.suggested_value,
                 "correction_class": p.correction_class, "confidence": p.confidence}
                for p in self.proposals
            ],
            "rejected": self.rejected,
            "model_called": self.model_called,
        }


# ---------------------------------------------------------------------------
# Evidence window
# ---------------------------------------------------------------------------

def _clip(text: str) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= MAX_PASSAGE_CHARS else cleaned[:MAX_PASSAGE_CHARS]


def evidence_window(case_uid: str) -> list[Passage]:
    """The opening and closing of the judgment, labelled E1..En."""
    paragraphs = fetch_all(
        """
        (SELECT id, paragraph_uid, paragraph_number, page_number, COALESCE(para_text, clean_text) AS text, 'opening' AS position
         FROM legal_paragraphs WHERE case_uid = %s
         ORDER BY paragraph_number NULLS LAST, id LIMIT %s)
        UNION ALL
        (SELECT id, paragraph_uid, paragraph_number, page_number, COALESCE(para_text, clean_text) AS text, 'closing' AS position
         FROM legal_paragraphs WHERE case_uid = %s
         ORDER BY paragraph_number DESC NULLS LAST, id DESC LIMIT %s)
        """,
        [case_uid, OPENING_PARAGRAPHS, case_uid, CLOSING_PARAGRAPHS],
    )
    seen: set[str] = set()
    passages: list[Passage] = []
    for row in paragraphs:
        uid = row.get("paragraph_uid")
        if not row.get("text") or (uid and uid in seen):
            continue
        if uid:
            seen.add(uid)
        passages.append(Passage(
            ref="", text=_clip(row["text"]), paragraph_uid=uid,
            paragraph_number=row.get("paragraph_number"), page_number=row.get("page_number"),
            position=row["position"], paragraph_id=row.get("id"),
        ))

    if not passages:
        chunks = fetch_all(
            """
            SELECT id, chunk_uid, page_start, chunk_text FROM legal_semantic_chunks
            WHERE case_uid = %s ORDER BY chunk_index LIMIT 3
            """,
            [case_uid],
        )
        passages = [
            Passage(ref="", text=_clip(c["chunk_text"]), chunk_uid=c.get("chunk_uid"), page_number=c.get("page_start"),
                    chunk_id=c.get("id"))
            for c in chunks if c.get("chunk_text")
        ]

    # Opening first, then closing in reading order.
    opening = [p for p in passages if p.position == "opening"]
    closing = sorted((p for p in passages if p.position == "closing"),
                     key=lambda p: (p.paragraph_number is None, p.paragraph_number or 0))
    ordered = opening + closing
    for i, p in enumerate(ordered, start=1):
        p.ref = f"E{i}"
    return ordered


# ---------------------------------------------------------------------------
# Deterministic pass
# ---------------------------------------------------------------------------

VERIFIED, MISSING, UNVERIFIED = "verified", "missing", "unverified"


def deterministic_states(current: dict[str, Any], window: list[Passage]) -> dict[str, str]:
    """Which fields the judgment's own text already confirms."""
    text = "\n".join(p.text for p in window)
    states: dict[str, str] = {}
    for f in F.HEALABLE_FIELDS:
        value = current.get(f)
        if value in (None, ""):
            states[f] = MISSING
        elif F.value_appears_in(f, value, text) or (f == "case_title" and _title_sides_appear(value, text)):
            states[f] = VERIFIED
        else:
            states[f] = UNVERIFIED
    return states


def _title_sides_appear(title: Any, text: str) -> bool:
    """A cause title is verified when each side of its "v." appears in the text.

    Judgments almost never print the title as one contiguous string — the cause
    title block reads "Ram Kumar ... Appellant / Versus / The State of Bihar ...
    Respondent". Requiring the literal title would send nearly every case to the
    model to confirm something the page plainly says.
    """
    sides = [s.strip() for s in F.normalize(title).split(" v ")]
    return len(sides) == 2 and all(sides) and all(F.appears_in(side, text) for side in sides)


# ---------------------------------------------------------------------------
# Model pass
# ---------------------------------------------------------------------------

def build_prompt(current: dict[str, Any], states: dict[str, str], window: list[Passage]) -> str:
    asked = [f for f in F.HEALABLE_FIELDS if states.get(f) != VERIFIED]
    lines = ["RECORDED METADATA (verify only the fields listed under TASK)"]
    for f in asked:
        value = current.get(f)
        lines.append(f"- {f}: {json.dumps(None if value in (None, '') else str(value))}")
    lines += ["", "JUDGMENT EVIDENCE", ""]
    for p in window:
        where = f"Page {p.page_number}" if p.page_number else "Page not recorded"
        if p.paragraph_number is not None:
            where += f"; Paragraph {p.paragraph_number}"
        lines += [f"[{p.ref}] ({p.position}; {where})", p.text, ""]
    lines += [
        "TASK",
        "For each field listed above, decide whether the recorded value is what the "
        "evidence states.",
        "",
        "verdict is one of: correct | incorrect | missing | cannot_determine",
        "- correct: the evidence states the recorded value.",
        "- incorrect: the evidence states a DIFFERENT value. Give it as suggested_value.",
        "- missing: nothing is recorded, and the evidence states the value. Give it.",
        "- cannot_determine: the evidence does not settle it. Do not guess.",
        "",
        "For correct, incorrect and missing, evidence_ref is the [E#] label and "
        "evidence_quote is the exact words copied from that passage, containing the "
        "value. suggested_value must appear inside evidence_quote. judgment_date as "
        "YYYY-MM-DD. confidence is a number from 0 to 1.",
        "",
        "Respond with ONLY this JSON:",
        '{"fields": [{"field": "...", "verdict": "...", "suggested_value": "...", '
        '"evidence_ref": "E1", "evidence_quote": "...", "confidence": 0.0, "reason": "..."}]}',
    ]
    return "\n".join(lines)


def parse_model_output(raw: str) -> list[dict[str, Any]]:
    """The field verdicts from a model reply. Tolerates fences and chatter around the JSON."""
    if not raw:
        return []
    text = re.sub(r"```(?:json)?", "", raw)
    start = text.find("{")
    if start == -1:
        return []
    depth, end = 0, -1
    in_string, escape = False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end == -1:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return []
    items = data.get("fields") if isinstance(data, dict) else None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _highlight(text: str, quote: str) -> tuple[dict[str, int] | None, str]:
    """Where the quote sits in the passage, and how exactly it matched."""
    index = text.find(quote)
    if index != -1:
        return {"start": index, "end": index + len(quote)}, "exact"
    index = text.lower().find(quote.lower())
    if index != -1:
        return {"start": index, "end": index + len(quote)}, "exact"
    # Whitespace or punctuation differs: locate it on the normalised form, and
    # say so. The reviewer still sees the passage; there is just no offset.
    return None, "normalized"


def validate_item(
    item: dict[str, Any],
    *,
    current: dict[str, Any],
    states: dict[str, str],
    window: list[Passage],
) -> tuple[Proposal | None, str | None]:
    """A model verdict -> a proposal, or the reason it was discarded."""
    field_name = str(item.get("field") or "").strip()
    if field_name not in F.HEALABLE_FIELDS:
        return None, "not a healable field"
    if states.get(field_name) == VERIFIED:
        return None, "already verified by the deterministic pass"

    verdict = str(item.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        return None, f"unknown verdict {verdict!r}"
    if verdict in ("correct", "cannot_determine"):
        return None, verdict

    suggested = str(item.get("suggested_value") or "").strip()
    if not suggested:
        return None, "no suggested value"
    current_value = current.get(field_name)
    if current_value not in (None, "") and " ".join(str(current_value).split()) == " ".join(suggested.split()):
        return None, "the suggestion is the recorded value"

    passage = next((p for p in window if p.ref == str(item.get("evidence_ref") or "").strip().upper()), None)
    if not passage:
        return None, "cites a passage that was not supplied"

    quote = " ".join(str(item.get("evidence_quote") or "").split())
    if len(quote) < MIN_QUOTE_CHARS:
        return None, "quote too short to verify"
    if not F.appears_in(quote, passage.text):
        return None, "the quoted words are not in the cited passage"
    if not F.value_appears_in(field_name, suggested, quote):
        return None, "the suggested value is not in the quoted words"

    ok, why = F.validate(field_name, suggested, context=current)
    if not ok:
        return None, f"fails the {field_name} shape check: {why}"

    if field_name == "judgment_date":
        suggested = F.parse_date(suggested).isoformat()  # type: ignore[union-attr]

    try:
        confidence = max(0.0, min(1.0, float(item.get("confidence"))))
    except (TypeError, ValueError):
        return None, "no usable confidence"

    highlight, match = _highlight(passage.text, quote)
    return Proposal(
        field=field_name,
        current_value=None if current_value in (None, "") else str(current_value),
        suggested_value=suggested,
        correction_class=F.classify(field_name, current_value, suggested),
        confidence=confidence,
        reason=str(item.get("reason") or "").strip()[:600] or f"The judgment states a different {field_name}.",
        passage=passage,
        quote=quote,
        highlight=highlight,
        evidence_match=match,
    ), None


def detect(
    case_uid: str,
    current: dict[str, Any],
    *,
    priority: int = P2,
    generate: Callable[..., str] = generate_background_completion,
    llm_enabled: bool = True,
) -> Detection:
    """Run both passes for one case. `ModelYielded` propagates to the worker."""
    window = evidence_window(case_uid)
    if not window:
        return Detection("no_discrepancy", {f: UNVERIFIED for f in F.HEALABLE_FIELDS},
                         rejected=[{"field": None, "reason": "no judgment text to verify against"}])

    states = deterministic_states(current, window)
    if all(s == VERIFIED for s in states.values()):
        return Detection("already_valid", states)
    if not llm_enabled:
        return Detection("model_unavailable", states)

    prompt = build_prompt(current, states, window)
    raw = generate(prompt, style="metadata_verification", priority=priority)
    items = parse_model_output(raw)

    detection = Detection("no_discrepancy", states, model_called=True, raw_model_output=(raw or "")[:4000])
    if not items:
        detection.rejected.append({"field": None, "reason": "the model returned no parseable verdicts"})
    seen: set[str] = set()
    for item in items:
        proposal, why = validate_item(item, current=current, states=states, window=window)
        name = str(item.get("field") or "")
        if proposal and proposal.field not in seen:
            seen.add(proposal.field)
            detection.proposals.append(proposal)
        elif why and why not in ("correct", "cannot_determine"):
            detection.rejected.append({"field": name or None, "reason": why})
    if detection.proposals:
        detection.outcome = "proposals"
    return detection
