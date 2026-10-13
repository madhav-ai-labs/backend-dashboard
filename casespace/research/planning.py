"""The research plan: what a question was understood to ask, and how it will be looked for.

    plan(question, frame=..., options=...) -> dimensions, routes, assumptions, formulations

A lawyer types a question in their own words. Before anything is searched it is
turned into a plan the lawyer can read and change: which provisions, relief and
stage it seems to be about; which ways of searching will be used; what was
assumed; and other ways the same point is written in judgments.

Everything here is done by fixed rules. No model reads the question, so the
plan is the same every time for the same question and the same matter, costs
nothing, and can be shown at once.

Three kinds of thing are in a plan and they are not to be confused:

* **Dimensions** are read from the question's own words.
* **Assumptions** are what was added from the matter, or decided because of
  what this deployment holds. Each is stated and each can be switched off.
* **Formulations** are generated: other phrasings of the same legal point, and
  the corresponding provision of the 2023 codes. They are labelled as
  generated, are searched as alternatives, and are for the lawyer to verify.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from Backend.casespace import extraction
from Backend.casespace.research import coverage

PLAN_VERSION = "matter-research-plan-1"

_SECTION = re.compile(r"\b(?:[Ss]ections?|[Ss]ec\.|[Uu]/[Ss]\.?|[Ss]\.)\s*(\d{1,4}[A-Z]{0,2}(?:\(\d+\))?)"
                      r"(?:\s*(?:of\s+(?:the\s+)?)?(" + extraction._ACTS + r"))?")
_ARTICLE = re.compile(r"\b[Aa]rticles?\s+(\d{1,3}[A-Z]?)\b")
_CITATION = re.compile(r"\(?\b(?:19|20)\d{2}\)?\s+\d{1,2}\s+SCC\s+\d+|\bAIR\s+(?:19|20)\d{2}\s+SC\s+\d+|"
                       r"\b(?:19|20)\d{2}\s+INSC\s+\d+|\[\s*(?:19|20)\d{2}\s*\]\s+\d+\s+SCR\s+\d+", re.IGNORECASE)
_CASE_NAME = re.compile(r"\b([A-Z][A-Za-z.&'-]+(?:\s+[A-Z][A-Za-z.&'-]+){0,4})\s+(?:v\.?|vs\.?|versus)\s+"
                        r"([A-Z][A-Za-z.&'-]+(?:\s+(?:of\s+)?[A-Z][A-Za-z.&'-]+){0,4})")
_PHRASE = re.compile(r"[\"“]([^\"”]{3,120})[\"”]")
_JUDGE = re.compile(r"\b(?:Justice|J\.)\s+([A-Z][A-Za-z.]+(?:\s+[A-Z][A-Za-z.]+){0,3})")
_YEAR = r"((?:19|20)\d{2})"
_AFTER = re.compile(r"\b(?:after|since|from|post)\s+" + _YEAR, re.IGNORECASE)
_BEFORE = re.compile(r"\b(?:before|until|up to|prior to|pre)\s+" + _YEAR, re.IGNORECASE)
_BETWEEN = re.compile(r"\bbetween\s+" + _YEAR + r"\s+and\s+" + _YEAR, re.IGNORECASE)
_LAST = re.compile(r"\b(?:last|past)\s+(\d{1,2}|two|three|five|ten)\s+years\b", re.IGNORECASE)
_NUMBER = {"two": 2, "three": 3, "five": 5, "ten": 10}
_WORD = re.compile(r"[a-z][a-z'-]{2,}")
_STOP = frozenset("""the and for with that this from have has had been will shall into under upon which their there
what when where whether cases case find show give tell about does did any all are was were not but can could
would should court courts judgment judgments decision decisions held holding law legal question issue after
before since even though still such than then they them these those you your our out who whom how why its""".split())

#: What is asked of the court, by the words lawyers use for it.
RELIEFS: dict[str, tuple[str, ...]] = {
    "anticipatory bail": ("anticipatory bail", "pre-arrest bail", "pre arrest bail"),
    "default bail": ("default bail", "statutory bail", "compulsive bail"),
    "interim bail": ("interim bail",),
    "bail": ("bail",),
    "quashing": ("quash", "quashing", "quashed"),
    "discharge": ("discharge", "discharged"),
    "suspension of sentence": ("suspension of sentence",),
    "injunction": ("injunction", "restrain"),
    "stay": ("stay of", "stayed", "interim stay"),
    "specific performance": ("specific performance",),
    "maintenance": ("maintenance", "alimony"),
    "compensation": ("compensation", "damages"),
    "eviction": ("eviction", "evict"),
    "divorce": ("divorce", "dissolution of marriage"),
    "writ": ("writ of", "mandamus", "certiorari", "habeas corpus"),
    "condonation of delay": ("condonation of delay", "condone the delay"),
}
#: Where in a case's life the question arises.
STAGES: dict[str, tuple[str, ...]] = {
    "investigation": ("during investigation", "pending investigation", "investigation is"),
    "after chargesheet": ("chargesheet", "charge sheet", "charge-sheet", "final report"),
    "cognizance": ("cognizance",),
    "framing of charge": ("framing of charge", "charges framed", "charge framed"),
    "trial": ("during trial", "trial has", "trial court", "in the trial"),
    "appeal": ("in appeal", "pending appeal", "appellate"),
    "revision": ("revision",),
    "execution": ("execution of decree", "execution proceedings"),
    "after conviction": ("after conviction", "post-conviction", "convicted"),
}
#: Which way the lawyer wants it to have gone.
OUTCOMES: dict[str, tuple[str, ...]] = {
    "granted": ("granted", "allowed", "succeeded", "upheld", "accepted"),
    "refused": ("refused", "rejected", "dismissed", "declined", "denied", "failed"),
}
TREATMENT_WORDS = ("overruled", "still good law", "good law", "followed", "distinguished", "doubted", "reversed")
RECENCY_WORDS = ("recent", "latest", "current position", "new judgment", "this year", "lately")

#: Other ways the same point is written. Generated alternatives, searched as
#: such; each is for the lawyer to verify. The 2023-code equivalents are the
#: provisions that replaced the 1973 Code's.
CONCEPTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("anticipatory bail", ("pre-arrest bail", "Section 438 CrPC", "Section 482 BNSS")),
    ("regular bail", ("Section 439 CrPC", "Section 483 BNSS")),
    ("default bail", ("statutory bail", "Section 167(2) CrPC", "Section 187(3) BNSS")),
    ("chargesheet", ("charge sheet", "final report under Section 173 CrPC", "police report")),
    ("charge sheet", ("chargesheet", "final report under Section 173 CrPC")),
    ("quashing", ("Section 482 CrPC", "inherent powers", "Section 528 BNSS")),
    ("contradiction", ("discrepancy", "inconsistency", "material omission")),
    ("contradictions", ("discrepancies", "inconsistencies", "material omissions")),
    ("delay in fir", ("delay in lodging the FIR", "delayed first information report")),
    ("circumstantial evidence", ("chain of circumstances",)),
    ("last seen", ("last seen together",)),
    ("confession", ("extra-judicial confession",)),
    ("recovery", ("disclosure statement", "Section 27 Evidence Act")),
    ("test identification parade", ("TIP", "identification parade")),
    ("hostile witness", ("witness turned hostile",)),
    ("dying declaration", ("Section 32 Evidence Act",)),
    ("cheque dishonour", ("dishonour of cheque", "Section 138 NI Act")),
    ("cheque bounce", ("dishonour of cheque", "Section 138 NI Act")),
    ("maintenance", ("Section 125 CrPC", "Section 144 BNSS")),
    ("temporary injunction", ("Order 39 Rules 1 and 2", "interim injunction")),
    ("condonation of delay", ("sufficient cause", "Section 5 Limitation Act")),
    ("natural justice", ("audi alteram partem", "opportunity of hearing")),
    ("parity", ("co-accused granted bail",)),
    ("custodial interrogation", ("custodial questioning",)),
)

#: The ways of looking. `available` is asked of the deployment, not assumed.
ROUTES: dict[str, str] = {
    "keyword": "Primary authorities: the question's own words in Supreme Court judgments",
    "exact_phrase": "The exact phrase",
    "provision": "Judgments discussing the provision",
    "citation": "The cited judgment",
    "case_name": "The named judgment",
    "meaning": "Passages close in meaning to the question",
    "formulation": "Other ways the point is written",
}
#: Ways of looking the plan would use and cannot on this deployment.
UNAVAILABLE_ROUTES: dict[str, str] = {
    "statute": "statute_text", "amendment": "amendment_history", "high_court": "high_court_judgments", "web": "web",
}


_LEAD = re.compile(
    r"^(?:please\s+)?(?:can you\s+)?(?:find|show|give|get|list|search for|look for|what are|what is|what|which|"
    r"are there|is there|tell me about|i need|i want)\s+(?:me\s+)?(?:all\s+|any\s+|the\s+|some\s+)?"
    r"(?:(?:supreme court|high court)\s+)?(?:cases?|judgments?|decisions?|authorities|rulings?|precedents?)?\s*"
    r"(?:where|in which|that|which|on|about|discussing|discuss|explaining|explain|involving|dealing with|regarding|"
    r"for)?\s+", re.IGNORECASE)


def core(question: str) -> str:
    """The question without the words that ask for it ("find cases where…").
    What is searched is the point, not the request."""
    text = " ".join(str(question or "").split()).strip(" ?.")
    trimmed = _LEAD.sub("", text + " ", count=1).strip(" ?.")
    return trimmed if len(key_terms(trimmed)) >= 2 else text


def _find(vocabulary: dict[str, tuple[str, ...]], low: str) -> list[str]:
    found = []
    for name, words in vocabulary.items():
        if any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low) for w in words):
            found.append(name)
    # "anticipatory bail" is not also plain "bail".
    return [n for n in found if not any(n != other and n in other for other in found)]


def provisions_in(text: str) -> list[str]:
    out: list[str] = []
    for m in _SECTION.finditer(text or ""):
        act = extraction._ACT_NAMES.get((m.group(2) or "").casefold().rstrip("."), (m.group(2) or "").rstrip("."))
        name = f"Section {m.group(1)}" + (f" {act}" if act else "")
        if name not in out:
            out.append(name)
    for m in _ARTICLE.finditer(text or ""):
        name = f"Article {m.group(1)}"
        if name not in out:
            out.append(name)
    return out


def key_terms(text: str, limit: int = 8) -> list[str]:
    words = []
    for w in _WORD.findall(str(text or "").casefold()):
        if w not in _STOP and w not in words:
            words.append(w)
    return words[:limit]


def understand(question: str) -> dict[str, Any]:
    """The dimensions a question's own words give. Nothing is added."""
    text = " ".join(str(question or "").split())
    low = text.casefold()
    year_from = year_to = None
    if m := _BETWEEN.search(text):
        year_from, year_to = sorted((int(m.group(1)), int(m.group(2))))
    else:
        if m := _AFTER.search(text):
            year_from = int(m.group(1))
        if m := _BEFORE.search(text):
            year_to = int(m.group(1))
        if m := _LAST.search(text):
            n = _NUMBER.get(m.group(1).casefold()) or int(m.group(1))
            year_from = date.today().year - n
    level = [name for name, words in (("supreme_court", ("supreme court",)), ("high_court", ("high court",)),
                                      ("tribunal", ("tribunal",))) if any(w in low for w in words)]
    return {
        "provisions": provisions_in(text),
        "relief": _find(RELIEFS, low),
        "stage": _find(STAGES, low),
        "desired_outcome": _find(OUTCOMES, low),
        "authority_level": level,
        "year_from": year_from, "year_to": year_to,
        "recency": any(w in low for w in RECENCY_WORDS),
        "treatment": [w for w in TREATMENT_WORDS if w in low],
        "judge": [m.group(1) for m in _JUDGE.finditer(text)],
        "phrases": [m.group(1).strip() for m in _PHRASE.finditer(text)],
        "citations": [m.group(0).strip() for m in _CITATION.finditer(text)],
        "case_names": [f"{m.group(1)} v. {m.group(2)}" for m in _CASE_NAME.finditer(text)],
        "terms": key_terms(text),
    }


def formulations(question: str, limit: int = 3) -> list[dict[str, Any]]:
    """Other ways the question's legal point is written, each a full query."""
    low = question.casefold()
    out: list[dict[str, Any]] = []
    for concept, alternatives in CONCEPTS:
        m = re.search(r"(?<![a-z])" + re.escape(concept) + r"(?![a-z])", low)
        if m is None:
            continue
        for alt in alternatives:
            text = (question[:m.start()] + alt + question[m.end():]).strip()
            if text.casefold() != low and not any(f["text"].casefold() == text.casefold() for f in out):
                out.append({"text": text, "replaces": question[m.start():m.end()], "with": alt, "generated": True,
                            "basis": "Another way the same point is written in judgments. Verify that it is "
                                     "the same point before relying on what it finds."})
            if len(out) >= limit:
                return out
    return out


def plan(question: str, *, frame: dict[str, Any] | None = None, options: dict[str, Any] | None = None
         ) -> dict[str, Any]:
    """The plan for one question in one matter.

    `options` are the lawyer's switches: `use_matter_context` (default true),
    `use_formulations` (default true), `use_meaning` (default true), and
    explicit `year_from` / `year_to`, which win over what the words suggest.
    """
    options = options or {}
    text = " ".join(str(question or "").split())
    dims = understand(text)
    frame = frame if options.get("use_matter_context", True) else None
    assumptions: list[dict[str, Any]] = []
    routes: list[dict[str, Any]] = []
    not_run: list[dict[str, str]] = []

    year_from = options.get("year_from") or dims["year_from"]
    year_to = options.get("year_to") or dims["year_to"]
    if dims["recency"] and not year_from:
        year_from = date.today().year - 3
        assumptions.append({"key": "recency", "text": f"“Recent” was read as {year_from} onwards.", "editable": True})

    point = core(text)
    routes.append({"route": "keyword", "label": ROUTES["keyword"], "query": point})
    for phrase in dims["phrases"][:2]:
        routes.append({"route": "exact_phrase", "label": ROUTES["exact_phrase"], "query": f"\"{phrase}\""})
    for cite in dims["citations"][:2]:
        routes.append({"route": "citation", "label": ROUTES["citation"], "query": cite})
    for name in dims["case_names"][:2]:
        routes.append({"route": "case_name", "label": ROUTES["case_name"], "query": name})

    provisions = list(dims["provisions"])
    if not provisions and frame and frame.get("provisions"):
        provisions = list(frame["provisions"])[:3]
        assumptions.append({"key": "use_matter_provisions", "editable": True,
                            "text": "The question names no provision, so this matter's were used: "
                                    + ", ".join(provisions) + "."})
    context_terms = " ".join((dims["relief"] + dims["stage"])[:2] or dims["terms"][:3])
    for provision in provisions[:3]:
        routes.append({"route": "provision", "label": ROUTES["provision"],
                       "query": f"{provision} {context_terms}".strip(), "provision": provision})
    if options.get("use_formulations", True):
        for item in formulations(point):
            routes.append({"route": "formulation", "label": ROUTES["formulation"], "query": item["text"],
                           "generated": True, "replaces": item["replaces"], "with": item["with"]})
    if options.get("use_meaning", True) and len(dims["terms"]) >= 3:
        routes.append({"route": "meaning", "label": ROUTES["meaning"], "query": point})

    if frame:
        if frame.get("stage") and not dims["stage"]:
            assumptions.append({"key": "matter_stage", "editable": False,
                                "text": f"This matter is at this stage: {frame['stage']}. It was not added to the "
                                        "search; results are not limited to that stage."})
        if frame.get("unsettled"):
            assumptions.append({"key": "unsettled", "editable": False,
                                "text": "The matter's sources disagree about " + ", ".join(frame["unsettled"])
                                        + ", so that was not used."})
    courts = [c["court"] for c in coverage.corpus()["courts"]]
    if "high_court" in dims["authority_level"] or "tribunal" in dims["authority_level"]:
        assumptions.append({"key": "court_scope", "editable": False,
                            "text": "The question asks about a court that is not in this deployment. "
                                    f"Only judgments of {', '.join(courts)} were searched; they may discuss the "
                                    "point without being decisions of the court you asked about."})
    elif frame and frame.get("court") and not any(c.casefold() in str(frame["court"]).casefold() for c in courts):
        assumptions.append({"key": "court_scope", "editable": False,
                            "text": f"This matter is before {frame['court']}. Decisions of that court are not in "
                                    f"this deployment; only judgments of {', '.join(courts)} were searched."})
    if dims["judge"]:
        assumptions.append({"key": "judge", "editable": False,
                            "text": "A judge was named. Judge metadata in this corpus is not reliable, so the "
                                    "search was not limited by judge."})
    if dims["desired_outcome"]:
        assumptions.append({"key": "outcome", "editable": False,
                            "text": "The outcome you asked for (" + ", ".join(dims["desired_outcome"]) + ") is "
                                    "searched as words. Outcomes are not recorded for judgments in this corpus, "
                                    "so each result's outcome must be read from the judgment."})

    for route, source in UNAVAILABLE_ROUTES.items():
        wanted = (route == "statute" and provisions) or (route == "amendment" and (provisions or dims["recency"])) \
            or (route == "high_court" and "high_court" in dims["authority_level"]) \
            or (route == "web" and dims["recency"])
        reason = coverage.not_searched_reason(source)
        if wanted and reason:
            not_run.append({"route": route, "source": source, "reason": reason})

    strategy = list(dict.fromkeys(r["label"].split(":")[0] for r in routes))
    return {
        "version": PLAN_VERSION, "question": text, "searched_as": point, "dimensions": dims,
        "filters": {k: v for k, v in (("year_from", year_from), ("year_to", year_to)) if v},
        "routes": routes, "not_run": not_run, "assumptions": assumptions,
        "strategy": "Research strategy: " + " + ".join(strategy),
        "matter_context_used": bool(frame),
    }
