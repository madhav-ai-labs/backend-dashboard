"""The wording check for research Madhav writes.

    review(text, evidence) -> what in it claims more than its sources do

A research answer can be grounded sentence by sentence and still mislead by
its tone: "the law is settled", "this proves", "the court will". The Research
specification (§84) lists the words to avoid. This check finds them in text
Madhav generated for a matter's research, and finds sentences that state
something without naming a source.

It does not rewrite anything. A flagged phrase is returned with the sentence
it is in, so the reader sees exactly what was said and why it was marked, and
a lawyer adopting the text can change it. A phrase inside quotation marks that
is in the sources is the court's own wording and is not flagged: the rule is
about Madhav's voice, not the judgment's.

Applied to this package's output only. The existing Research Mode's answers
are not passed through it.
"""
from __future__ import annotations

import re
from typing import Any

#: Certainty the sources cannot give, and what to say instead.
OVERCLAIMS: tuple[tuple[str, str], ...] = (
    (r"\bdefinitely\b", "Say what the source states."),
    (r"\bguarantee[ds]?\b", "Nothing in research is guaranteed."),
    (r"\b(?:conclusively\s+)?proves?\b", "A judgment holds or discusses; whether it proves a point is for the lawyer."),
    (r"\bwill (?:certainly |surely |definitely )?(?:win|succeed|prevail)\b", "An outcome cannot be predicted."),
    (r"\b(?:the\s+)?(?:judge|court|bench) will\b", "What a court will do cannot be predicted."),
    (r"\b(?:the\s+)?law is (?:well[- ])?settled\b", "Say which judgments hold it, and that later treatment should be checked."),
    (r"\bit is (?:well[- ])?settled\b", "Say which judgments hold it."),
    (r"\bunquestionabl[ey]\b", "Say what the source states."),
    (r"\bundoubtedly\b", "Say what the source states."),
    (r"\bwithout (?:any )?doubt\b", "Say what the source states."),
    (r"\bclearly establishes\b", "Say what the court held."),
    (r"\bstrongest (?:case|authority)\b", "Prefer “recommended for first review”."),
    (r"\b(?:is|remains) good law\b", "Say what treatment was found, within what was searched, as of when."),
    (r"\byour case will\b", "An outcome cannot be predicted."),
    (r"\b(?:always|never) (?:grants?|refuses?|allows?|rejects?)\b", "A pattern in identified decisions is not a rule."),
    (r"\bbinding on\b", "Whether an authority binds a given court is for the lawyer to verify."),
)
_PATTERNS = tuple((re.compile(p, re.IGNORECASE), advice) for p, advice in OVERCLAIMS)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\[\"“(])|\n+")
_LABEL = re.compile(r"\[(?:E|S|F|D)\d+\]")
_QUOTED = re.compile(r"[\"“]([^\"”]{12,})[\"”]")
_HEADING = re.compile(r"^\s*(?:#{1,6}\s|\*\*[^*]+\*\*\s*$|[-*]\s*$)")


def _squash(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.split(str(text or "")) if s.strip()]


def review(text: str, evidence: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """What in a generated research text overstates, or states without a source.

    `evidence` are the passages the text was written from (`text` on each). A
    quoted phrase found in one of them is the source's wording.
    """
    sources = [_squash(e.get("text") or "") for e in (evidence or [])]
    flags: list[dict[str, str]] = []
    unsupported: list[str] = []
    for sentence in sentences(text):
        if _HEADING.match(sentence):
            continue
        quoted = [q for q in _QUOTED.findall(sentence) if any(_squash(q) in s for s in sources)]
        outside = sentence
        for q in quoted:
            outside = outside.replace(q, " ")
        for pattern, advice in _PATTERNS:
            m = pattern.search(outside)
            if m:
                flags.append({"phrase": m.group(0), "sentence": sentence[:400], "advice": advice})
        words = re.findall(r"[A-Za-z]{3,}", _LABEL.sub("", sentence))
        if len(words) >= 5 and not _LABEL.search(sentence) and not sentence.rstrip().endswith("?"):
            unsupported.append(sentence[:400])
    return {
        "overclaims": flags,
        # Sentences that state something and name no source. Some are fair
        # (a sentence saying what was not found); each is for the reader to weigh.
        "unsupported_sentences": unsupported,
        "clean": not flags and not unsupported,
        "note": None if not flags else "Some wording here claims more certainty than the sources give. "
                                       "It is marked; nothing was changed.",
    }
