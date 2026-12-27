from __future__ import annotations

import re
from typing import Any, Iterable

from Backend.drafting import content as content_layer
from Backend.drafting.templates_registry import TEMPLATES
from Backend.drafting.template_matcher import is_acceptable, resolve_template

"""
Deterministic review of a draft — the rules half of the Insights panel.

**Rules first, LLM second.** Everything here is objective, fast and model-free,
so the panel is useful before any model is installed and stays useful when one
is unavailable. `review.py` adds contextual judgement on top; it never overrides
a finding made here.

### The defect this file was rewritten to fix

Section checks searched the draft for the template's *label* -- the literal
words "Court & Case Header". A real pleading is headed "IN THE SESSIONS COURT AT
PUNE", which contains none of them, so the panel reported "Section not found"
against documents that plainly had the section. On a live draft it fired on
three of eleven sections, and the `\\b` boundaries around `&` were broken too.

Checks now read the document's **structure** -- its real headings, via
`content.sections()` -- and match by distinctive words rather than exact
strings. A section is reported missing only when nothing in the draft plausibly
corresponds to it.
"""

# Citations a draft might rely on, in the forms Indian judgments use.
#
# No leading \b: a word boundary cannot match before "(", so anchoring the whole
# pattern that way silently dropped every "(1980) 2 SCC 565" style citation —
# the most common form of all.
_CITATION_RE = re.compile(
    r"(?:\(\d{4}\)\s*\d+\s*[A-Z]{2,5}\s*\d+"
    r"|\bAIR\s+\d{4}\s+[A-Z]{2,4}\s+\d+"
    r"|\b\d{4}\s+INSC\s+\d+"
    r"|\b\d{4}\s+SCC\s+(?:OnLine\s+)?[A-Z]{0,4}\s*\d+)\b"
)

# Words that appear in half the section names and distinguish nothing. Matching
# on these is what made "Court & Case Header" collide with every sentence
# mentioning a court.
_STOPWORDS = frozenset({
    "the", "and", "or", "of", "for", "with", "any", "its", "this", "that",
    "details", "case", "header", "section", "sections", "clause", "block",
    "if", "where", "applicable", "relevant", "other", "from",
})

# Annexure labels are worth flagging when never referenced, but only the
# distinctive part: "vakalatnama" matters, "copy" does not.
_MIN_TOKEN = 4


def _tokens(text: str | None) -> set[str]:
    """Distinctive lowercase words, for loose matching."""
    return {
        w for w in re.findall(r"[a-z]{3,}", (text or "").lower())
        if w not in _STOPWORDS and len(w) >= 3
    }


def _mentions(text: str, phrase: str) -> bool:
    """Word-boundary match, so 'fir' does not hit 'first' or 'confirmed'.

    `\\b` is only a boundary next to a word character, so a phrase ending in a
    symbol needs the trailing anchor dropped or it can never match.
    """
    escaped = re.escape(phrase.strip())
    lead = r"\b" if phrase[:1].isalnum() else ""
    tail = r"\b" if phrase[-1:].isalnum() else ""
    return re.search(rf"{lead}{escaped}{tail}", text, re.IGNORECASE) is not None


def _finding(**kw: Any) -> dict[str, Any]:
    """A rule finding. `source` marks it authoritative against the LLM's."""
    return {"source": "rule", "severity": "info", **kw}


# ---------------------------------------------------------------------------
# Section matching
# ---------------------------------------------------------------------------

def _matches_section(expected: str, heading: str, body: str) -> bool:
    """Does this part of the draft plausibly correspond to the expected section?

    Two ways to qualify, because a legal drafter will not echo our labels:

    * the heading shares the expected section's distinctive words
      ("Grounds for Bail" ↔ "GROUNDS FOR BAIL"), or
    * the heading is a recognisable synonym for it, or
    * for an untitled opening block, the body carries the words instead.
    """
    wanted = _tokens(expected)
    if not wanted:
        return True  # nothing distinctive to look for; do not report it missing
    heading_tokens = _tokens(heading)
    if heading_tokens and (wanted & heading_tokens):
        return True
    for label, synonyms in _SYNONYMS.items():
        if label in {w.lower() for w in wanted} or label in expected.lower():
            if any(_mentions(f"{heading} {body}", s) for s in synonyms):
                return True
    return False


# A pleading names these things in its own words, not ours. Each entry says
# "if the template asks for X, any of these in the draft counts".
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "court": ("in the court of", "in the high court", "before the court",
              "in the sessions court", "court of sessions", "hon'ble court"),
    "verification": ("verification", "verified", "solemnly affirm", "declare"),
    "prayer": ("prayed", "prayer", "wherefore", "may be pleased to"),
    "applicant": ("applicant", "petitioner", "accused", "appellant"),
    "accused": ("accused", "applicant", "petitioner"),
    "custody": ("custody", "remand", "arrest", "incarcerat"),
    "arrest": ("arrest", "apprehend", "custody"),
    "grounds": ("grounds", "submitted that", "it is submitted"),
    "fir": ("fir", "first information report", "police station", "crime no"),
    "offence": ("offence", "section", "charged"),
    "conditions": ("conditions", "undertak", "surrender"),
    "annexures": ("annexure", "exhibit", "enclosed"),
    "parties": ("petitioner", "respondent", "plaintiff", "defendant", "versus"),
    "jurisdiction": ("jurisdiction", "competent", "territorial"),
    "facts": ("facts", "briefly stated", "background"),
    "precedents": ("v.", "vs", "reported", "held"),
    "relief": ("relief", "prayed", "seeks"),
    "marriage": ("marriage", "married", "solemnised", "solemnized"),
    "separation": ("separat", "living apart"),
    "medical": ("medical", "hospital", "treatment", "diagnos"),
}


def missing_sections(html: str, template: dict[str, Any]) -> list[str]:
    """Mandatory sections nothing in the draft corresponds to."""
    declared = template.get("sections") or []
    if not declared:
        return []
    parts = content_layer.sections(html)
    if not parts:
        return list(declared)
    return [
        section
        for section in declared
        if not any(_matches_section(section, p["heading"], p["text"]) for p in parts)
    ]


def empty_sections(html: str) -> list[str]:
    """Headings with no substantive text before the next one.

    A draft that stops at a heading is a real and common failure of a local
    model, and it is invisible to a word count of the whole document.
    """
    return [
        p["heading"]
        for p in content_layer.sections(html)
        if p["heading"] and len(re.sub(r"\s+", "", p["text"])) < 40
    ]


# ---------------------------------------------------------------------------
# Annexures
# ---------------------------------------------------------------------------

_ANNEXURE_REF_RE = re.compile(
    r"\b(?:annexure|annex|exhibit)\s*[-–—:]?\s*([A-Z]{1,3}[-–—]?\d{0,3}|\d{1,3})\b",
    re.IGNORECASE,
)


def annexure_findings(text: str, template: dict[str, Any]) -> list[dict[str, Any]]:
    """Both directions: declared but never referenced, referenced but not declared."""
    out: list[dict[str, Any]] = []
    expected = template.get("annexures") or []

    unreferenced = [item for item in expected if not _mentions(text, item)]
    if unreferenced:
        out.append(_finding(
            id="missing-annexures",
            kind="missing",
            severity="warning",
            title="Annexures not referenced",
            body=("The draft does not mention: " + ", ".join(unreferenced)
                  + ". Confirm these are filed or deliberately omitted."),
            items=unreferenced,
        ))

    # The other direction is the one nobody checks: a pleading that cites
    # "Annexure P-3" in its body but never lists it is a registry objection.
    referenced = sorted({m.group(0).strip() for m in _ANNEXURE_REF_RE.finditer(text)})
    listed_region = text.lower()
    orphan = [
        ref for ref in referenced
        if listed_region.count(ref.lower()) < 2  # cited once and never listed
    ]
    if orphan:
        out.append(_finding(
            id="orphan-annexures",
            kind="missing",
            severity="warning",
            title="Annexures cited but not listed",
            body=("Referred to in the body but not in a list of documents: "
                  + ", ".join(orphan[:6])
                  + ". A registry will object to an annexure that is cited and not filed."),
            items=orphan[:6],
        ))
    return out


# ---------------------------------------------------------------------------
# Authorities, looked up
# ---------------------------------------------------------------------------

#: How many citations one review looks up. A draft with more is told the rest
#: were not checked, rather than being held up by them.
MAX_AUTHORITY_LOOKUPS = 8


def authority_findings(text: str, *, lookup=None) -> list[dict[str, Any]]:
    """Reporter citations in the draft that the corpus does not hold.

    A model asked to draft will produce a citation that looks right. The
    generation prompt forbids inventing one, and this is the check that the
    prohibition held: every reporter citation in the draft is looked up, and
    the ones that cannot be found are listed for counsel.

    The wording is careful because the finding is narrow. The corpus is not
    every reporter, so "not found here" is a reason to open the report, not a
    verdict that the authority is false. A lookup that fails says nothing.

    `lookup` is `citation -> bool`, replaceable so the rule can be exercised
    without a database.
    """
    from Backend.rag import citation_verifier

    citations = citation_verifier.citations_in(text)
    if not citations:
        return []
    lookup = lookup or citation_verifier._corpus_has_citation
    unlocated: list[str] = []
    try:
        for citation in citations[:MAX_AUTHORITY_LOOKUPS]:
            if not lookup(citation):
                unlocated.append(citation)
    except Exception:
        return []        # the corpus could not be asked; say nothing rather than guess
    unchecked = len(citations) - min(len(citations), MAX_AUTHORITY_LOOKUPS)
    if not unlocated:
        return []
    count = len(unlocated)
    return [_finding(
        id="authority-unlocated",
        kind="precedent",
        severity="warning",
        title=f"{count} citation{'' if count == 1 else 's'} not found in the corpus",
        body=("Madhav could not find " + ("this" if count == 1 else "these")
              + " in the judgments it holds: " + ", ".join(unlocated[:6]) + ("…" if count > 6 else "")
              + ". That is not proof of an error — the corpus does not carry every reporter — but "
              + ("it" if count == 1 else "each") + " must be checked against the report itself before filing."
              + (f" {unchecked} further citation{'' if unchecked == 1 else 's'} "
                 f"{'was' if unchecked == 1 else 'were'} not checked." if unchecked else "")),
        items=unlocated[:6],
    )]


# ---------------------------------------------------------------------------
# Wording that says the document has been executed
# ---------------------------------------------------------------------------

# A draft is a draft. Each of these asserts something only a person can make
# true: that it was signed, sealed, certified, notarised or filed.
_EXECUTION_RE = re.compile(
    r"(?i)(?<![A-Za-z])("
    r"sd\s*/\s*-|s\s*/\s*d\b|\(\s*signed\s*\)|\[\s*signed\s*\]"
    r"|\[\s*seal\s*\]|\(\s*seal\s*\)|seal of the (?:court|notary|registry)|\bL\.\s?S\."
    r"|certified (?:to be )?(?:a )?true copy|certified copy issued"
    r"|digitally signed(?: by)?|e-?signed(?: by)?"
    r"|notari[sz]ed (?:before|by) me|attested (?:before|by) me|sworn before me"
    r"|e-?filed (?:on|vide)|filed (?:on|vide) (?:diary|filing|e-?filing) no"
    r")")


def execution_findings(text: str) -> list[dict[str, Any]]:
    """Signature, seal, certification and filing wording in a draft."""
    found = sorted({re.sub(r"\s+", " ", m.group(1)).strip() for m in _EXECUTION_RE.finditer(text)}, key=str.lower)
    if not found:
        return []
    return [_finding(
        id="execution-wording",
        kind="clause",
        severity="warning",
        title="Wording that says this has been signed or filed",
        body=("The draft contains: " + ", ".join(f"“{item}”" for item in found[:6])
              + ". A draft cannot say it has been signed, sealed, certified, notarised or filed. "
                "Remove it, or leave the place for it blank until the executed original carries it."),
        items=found[:6],
    )]


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------

def analyze_draft(draft: str, draft_type: str | None = None, *,
                  verify_authorities: bool = False) -> list[dict[str, Any]]:
    """Review a draft and return the deterministic insight cards.

    `draft` is canonical HTML; every check below runs against its plain-text or
    structural projection, never the markup.

    `verify_authorities` looks each reporter citation up in the corpus. It is
    the one check here that reads the database, so the product paths ask for it
    and a caller that only wants the structural rules does not pay for it.
    """
    insights: list[dict[str, Any]] = []
    if not draft or not draft.strip():
        return insights

    text = content_layer.to_plain_text(draft)
    if not text.strip():
        return insights

    # A weak fuzzy match is worse than no match: it would check the draft
    # against another document's section list and report every one as missing.
    match = resolve_template(draft_type) if draft_type else None
    template_key = match.template_key if (match and is_acceptable(match)) else None
    template = TEMPLATES.get(template_key or "", {})

    # 1. Mandatory sections nothing in the draft corresponds to.
    for section in missing_sections(draft, template)[:4]:
        insights.append(_finding(
            id=f"missing-section-{re.sub(r'[^a-z0-9]+', '-', section.lower())}",
            kind="missing",
            severity="warning",
            title=f"Section not found: {section}",
            body=(f"The {template.get('title', 'selected')} template expects a "
                  f"“{section}” section, and no heading or passage in the draft "
                  "corresponds to one."),
        ))

    # 2. Headings the draft reaches but never fills.
    hollow = empty_sections(draft)
    if hollow:
        insights.append(_finding(
            id="empty-sections",
            kind="missing",
            severity="warning",
            title=f"{len(hollow)} section{'' if len(hollow) == 1 else 's'} left empty",
            body=("These headings have no substantive text under them: "
                  + ", ".join(hollow[:5])
                  + ". A local model often stops at a heading."),
            items=hollow[:5],
        ))

    # 3. Annexures, both directions.
    if template:
        insights.extend(annexure_findings(text, template))

    # 4. Authorities relied on — flagged so they get verified before filing.
    citations = sorted(set(_CITATION_RE.findall(text)))
    if citations:
        insights.append(_finding(
            id="precedent-check",
            kind="precedent",
            title=f"{len(citations)} authorit{'y' if len(citations) == 1 else 'ies'} cited",
            # ⛔ This read "Verify each is still good law before filing".
            # "good law" is on the claims register, and `lib/data.ts` was
            # changed in phase 16 to say "No adverse treatment found" instead --
            # so the frontend had stopped using the phrase while the backend
            # went on putting it in front of the same lawyer. The register's
            # scan never caught it because that scan reads
            # `Frontend/{app,components,lib}` and has never read the backend.
            body=("Check how each has been treated since, before filing: "
                  + ", ".join(citations[:6]) + ("…" if len(citations) > 6 else "")),
            items=citations[:6],
        ))
    elif len(text.split()) > 120:
        insights.append(_finding(
            id="precedent-none",
            kind="precedent",
            title="No authorities cited",
            body="This draft relies on no reported decision. Consider adding supporting authority.",
        ))
    if verify_authorities and citations:
        insights.extend(authority_findings(text))

    # 4b. Wording that asserts the document has been executed or filed.
    insights.extend(execution_findings(text))

    # 5. Placeholders left in the body. Exactly what a rule is for, and the one
    #    check that was already right.
    placeholders = sorted(set(re.findall(r"[<\[]{1,2}\s*[A-Za-z ._-]{3,40}\s*[>\]]{1,2}", text)))
    if placeholders:
        insights.append(_finding(
            id="clause-placeholders",
            kind="clause",
            severity="warning",
            title=f"{len(placeholders)} placeholder{'' if len(placeholders) == 1 else 's'} left in the draft",
            body="Fill these before filing: " + ", ".join(placeholders[:6]),
            items=placeholders[:6],
        ))

    return insights


def rule_fingerprints(findings: Iterable[dict[str, Any]]) -> set[str]:
    """What the rules have already said, so the LLM does not say it again.

    Rules are authoritative for objective validation; an LLM finding that
    restates one is noise, and an LLM finding that contradicts one is worse.
    """
    marks: set[str] = set()
    for f in findings:
        marks.add(str(f.get("id", "")))
        for item in f.get("items") or []:
            marks.add(re.sub(r"\s+", " ", str(item)).strip().lower())
    return marks
