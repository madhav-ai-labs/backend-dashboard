"""Does the answer say only what its sources say?

    verify(answer, evidence)  ->  {status, checks, unsupported, authorities, citations, quotations}

"Verified" used to mean one thing: the answer contained some `[E1]`-shaped
marker. An answer that cited `[E1]` once and then named a judgment nobody
retrieved, with a reporter citation that does not exist and a quotation the
court never wrote, was shown with a green badge. For a lawyer that badge is the
difference between checking and not checking.

So the answer is read for the four things a reader would rely on, and each is
looked up:

* **Markers.** Every `[E3]` must be one of the passages that was retrieved. A
  marker with no passage behind it is a citation to nothing.
* **Named authorities.** Every "X v. Y" must appear in the retrieved material
  — the case's own title, or a judgment the passages themselves cite.
* **Reporter citations.** Every "(2019) 5 SCC 1" or "AIR 1973 SC 1461" must
  appear there too.
* **Quotations.** Every quoted passage of a sentence or more must be found in
  the passages, word for word (spacing and punctuation aside).

Something not found in the retrieved material is then looked for in the corpus.
That separates two different failures: a real judgment the answer brought in
from the model's memory (it exists; the retrieved passages do not support
it), and one that cannot be found at all.

    verified            every check passed
    partially_verified  everything named is real, but some of it is not in
                        the passages this answer was given
    unverified          no usable marker, a marker to nothing, a quotation that
                        is not in the source, or an authority that could not be
                        found anywhere

The checks only ever lower the status. Pattern matching over prose is
imprecise, so each rule is written to miss a doubtful match rather than invent
one: an unusual way of writing a case name may be flagged for the reader to
look at, and a fabricated one is never waved through.

Nothing here calls the model. It is deterministic, and it runs after
generation and before anything is stored.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

log = logging.getLogger("madhav.rag.verifier")

VERIFIED = "verified"
PARTIAL = "partially_verified"
UNVERIFIED = "unverified"

#: How many names and citations are looked up in the corpus for one answer.
#: Past this the rest are reported as unchecked, which lowers the status.
MAX_CORPUS_LOOKUPS = 8
#: A quotation shorter than this is a phrase, not a passage, and is not checked.
MIN_QUOTE_WORDS = 6

_MARKER = re.compile(r"\[((?:E|S)\d+)\]")

# "X v. Y", "X vs Y", "X versus Y". Each side is a run of capitalised words,
# joined only by the two small words a party name carries ("State of Jammu and
# Kashmir"), so "the court held v" is not one and a name ends where prose resumes.
_NAME_WORD = r"(?:[A-Z][\w.'&-]*|of|and|&)"
_SIDE = rf"(?:[A-Z][\w.'&-]*(?:\s+{_NAME_WORD}){{0,9}})"
_AUTHORITY = re.compile(rf"({_SIDE})\s+(?:v\.?|vs\.?|versus)\s+({_SIDE})")
#: Capitalised words that start a sentence or a clause, not a party's name.
_PROSE = (r"The|This|That|These|Those|It|In|On|At|As|Per|See|Also|However|Held|We|He|She|They|Hon'ble|"
          r"While|Unlike|Following|Under|Cf\.?|But|And|Relying|Similarly|Further|Thus|Therefore|Accordingly")
_LEADING_PROSE = re.compile(rf"^(?:(?:{_PROSE})\s+)+")
_TRAILING_PROSE = re.compile(rf"\s+(?:{_PROSE})(?:\s.*)?$")
_TRAILING_JOIN = re.compile(r"(?:\s+(?:of|and|&))+$")

_CITATIONS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\(\d{4}\)\s*\d{1,2}\s*SCC\s*(?:\((?:Cri|L&S|Civ)\)\s*)?\d{1,5}"),          # (2019) 5 SCC 1
    re.compile(r"\d{4}\s*SCC\s*OnLine\s*[A-Za-z]{2,5}\s*\d{1,6}"),                         # 2020 SCC OnLine SC 123
    re.compile(r"AIR\s*\d{4}\s*[A-Za-z]{2,5}\s*\d{1,5}"),                                  # AIR 1973 SC 1461
    re.compile(r"[\[(]\d{4}[\])]\s*\d{1,2}\s*SCR\s*\d{1,5}"),                              # [2019] 3 SCR 45
    re.compile(r"\d{4}\s*INSC\s*\d{1,5}"),                                                 # 2021 INSC 123
    re.compile(r"\(\d{4}\)\s*\d{1,2}\s*(?:SCALE|JT|Bom\s*CR|MLJ|KLT|ALD)\s*\d{1,5}"),
    re.compile(r"\d{4}\s*\(\d{1,2}\)\s*(?:SCC|SCALE|JT)\s*\d{1,5}"),                       # 2019 (5) SCC 1
    re.compile(r"\d{4}\s*(?:Cri\.?\s*L\.?\s*J\.?|CriLJ)\s*\d{1,5}"),                       # 2019 Cri LJ 123
)

#: Every quoted span, however short. The length test is applied afterwards
#: (`quotations_in`), not here: a pattern that refuses a short quotation at its
#: opening mark goes on to treat its *closing* mark as an opening one, and then
#: reads the prose between two quotations as if it were a quotation.
_QUOTED = re.compile(r"[\"“]([^\"“”]{1,1200})[\"”]")
#: A quoted span shorter than this is a term or a name, not a passage.
MIN_QUOTE_CHARS = 20

#: Words that say nothing about which case is meant.
_GENERIC = frozenset("""
    state union india of the and anr ors others another through its by for in on at govt government
    commissioner collector secretary director officer ltd limited pvt private co company corporation
    bank board authority municipal district sub inspector police station cbi nct delhi mr mrs ms shri smt
    dr m s the petitioner respondent appellant applicant accused complainant etc v vs versus
""".split())


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _squash(text: str) -> str:
    """Letters and digits only, single-spaced: how two renderings are compared."""
    return " ".join(_words(text))


def _significant(side: str) -> set[str]:
    return {w for w in _words(side) if w not in _GENERIC and len(w) > 2}


@dataclass(frozen=True)
class Authority:
    text: str
    left: str
    right: str


@dataclass
class Corpus:
    """Where a name or a citation is looked up once the evidence does not have it.

    Replaceable, so the checks can be exercised without a database and so a
    lookup that fails degrades to "could not be checked" rather than to a crash.
    """

    authority: Callable[[Authority], bool] | None = None
    citation: Callable[[str], bool] | None = None
    looked_up: int = field(default=0)


def _corpus_has_authority(authority: Authority) -> bool:
    from Backend.db import fetch_one

    left, right = sorted(_significant(authority.left), key=len, reverse=True), \
        sorted(_significant(authority.right), key=len, reverse=True)
    row = fetch_one(
        "SELECT 1 AS found FROM v_case_search_aliases WHERE normalized_alias = fn_normalize_case_query(%s) "
        "OR normalized_resolved_title = fn_normalize_case_query(%s) LIMIT 1", [authority.text, authority.text])
    if row:
        return True
    if not left or not right:
        return False
    # Both parties, each by its most distinctive word, in either column order.
    row = fetch_one(
        """
        SELECT 1 AS found FROM legal_cases
        WHERE (petitioner ILIKE %s AND respondent ILIKE %s) OR (petitioner ILIKE %s AND respondent ILIKE %s)
           OR (case_title ILIKE %s AND case_title ILIKE %s)
        LIMIT 1
        """,
        [f"%{left[0]}%", f"%{right[0]}%", f"%{right[0]}%", f"%{left[0]}%", f"%{left[0]}%", f"%{right[0]}%"])
    return bool(row)


def _corpus_has_citation(citation: str) -> bool:
    from Backend.db import fetch_one

    row = fetch_one(
        "SELECT 1 AS found FROM legal_cases WHERE primary_citation = %s OR neutral_citation = %s "
        "OR %s = ANY(COALESCE(all_citations, ARRAY[]::text[])) LIMIT 1", [citation, citation, citation])
    if row:
        return True
    row = fetch_one("SELECT 1 AS found FROM legal_citations WHERE citation_text = %s OR normalized_citation = %s "
                    "LIMIT 1", [citation, _squash(citation)])
    return bool(row)


def default_corpus() -> Corpus:
    return Corpus(authority=_corpus_has_authority, citation=_corpus_has_citation)


# ---------------------------------------------------------------------------
# Reading the answer
# ---------------------------------------------------------------------------

def authorities_in(text: str) -> list[Authority]:
    seen: dict[str, Authority] = {}
    for match in _AUTHORITY.finditer(text or ""):
        left, right = match.group(1).strip(" ,;:"), match.group(2).strip(" ,;:")
        # The sentence around the name is not part of it: "In State v. X" on the
        # left, "… v. Y The Court held" or a dangling "and" on the right.
        left = _LEADING_PROSE.sub("", left)
        right = _TRAILING_JOIN.sub("", _TRAILING_PROSE.sub("", right)).strip(" ,;:")
        if not left or not right:
            continue
        key = _squash(f"{left} v {right}")
        if key and key not in seen and (_significant(left) or _significant(right)):
            seen[key] = Authority(f"{left} v. {right}", left, right)
    return list(seen.values())


def citations_in(text: str) -> list[str]:
    found: dict[str, str] = {}
    for pattern in _CITATIONS:
        for match in pattern.finditer(text or ""):
            found.setdefault(_squash(match.group(0)), " ".join(match.group(0).split()))
    return list(found.values())


def quotations_in(text: str) -> list[str]:
    return [q.strip() for q in _QUOTED.findall(text or "")
            if len(q) >= MIN_QUOTE_CHARS and len(_words(q)) >= MIN_QUOTE_WORDS]


# ---------------------------------------------------------------------------
# Reading the evidence
# ---------------------------------------------------------------------------

def _evidence_text(item: dict[str, Any]) -> str:
    return str(item.get("text") or item.get("para_text") or "")


def _known_authorities(evidence: Iterable[dict[str, Any]]) -> list[Authority]:
    known: list[Authority] = []
    for item in evidence:
        title = str(item.get("case_title") or "")
        context = item.get("context") if isinstance(item.get("context"), dict) else {}
        parties = " v. ".join(str(context.get(k)) for k in ("petitioner", "respondent") if context.get(k))
        for source in (title, parties, _evidence_text(item)):
            known.extend(authorities_in(source))
            # A title is one authority even where the pattern does not parse it.
        if title:
            parts = re.split(r"\s+(?:v\.?|vs\.?|versus)\s+", title, maxsplit=1, flags=re.IGNORECASE)
            if len(parts) == 2:
                known.append(Authority(title, parts[0], parts[1]))
    return known


def _same_authority(mention: Authority, known: Authority) -> bool:
    ml, mr = _significant(mention.left), _significant(mention.right)
    kl, kr = _significant(known.left), _significant(known.right)
    if ml and mr:
        # Each party recognisable on its own side, in either order (an appeal
        # reverses them).
        return bool((ml & kl and mr & kr) or (ml & kr and mr & kl))
    return _squash(mention.text) in _squash(known.text) or _squash(known.text) in _squash(mention.text)


def _quote_found(quote: str, haystacks: list[str]) -> bool:
    # A model may elide the middle of what it quotes; each part must still be there.
    parts = [p for p in re.split(r"\s*(?:\.\.\.|…|\[\.\.\.\])\s*", quote) if len(_words(p)) >= 3]
    return bool(parts) and all(any(_squash(part) in hay for hay in haystacks) for part in parts)


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def verify(answer: str, evidence: list[dict[str, Any]], *, corpus: Corpus | None = None) -> dict[str, Any]:
    """Check an answer against the evidence it was generated from."""
    answer = answer or ""
    corpus = corpus if corpus is not None else default_corpus()
    labels = {str(e["evidence_id"]) for e in evidence if e.get("evidence_id")}
    cited = list(dict.fromkeys(_MARKER.findall(answer)))
    unknown = [m for m in cited if m not in labels]
    valid = [m for m in cited if m in labels]

    haystacks = [_squash(_evidence_text(e)) for e in evidence]
    all_evidence = " ".join(haystacks + [_squash(str(e.get("citation") or "")) for e in evidence])
    known = _known_authorities(evidence)

    unsupported: list[str] = []
    outside: list[str] = []          # real, but not in the retrieved passages
    if not valid:
        unsupported.append("The answer does not point to any of the retrieved passages.")
    for marker in unknown:
        unsupported.append(f"The answer cites [{marker}], which is not one of the retrieved passages.")

    def lookup(check: Callable[[Any], bool] | None, value: Any) -> bool | None:
        """True / False from the corpus, or None when it could not be asked."""
        if check is None or corpus.looked_up >= MAX_CORPUS_LOOKUPS:
            return None
        corpus.looked_up += 1
        try:
            return bool(check(value))
        except Exception as exc:
            log.warning("corpus lookup failed during verification: %s", type(exc).__name__)
            return None

    authorities = []
    for mention in authorities_in(answer):
        in_evidence = any(_same_authority(mention, k) for k in known) or _squash(mention.text) in all_evidence
        entry = {"text": mention.text, "supported": in_evidence, "where": "evidence" if in_evidence else None}
        if not in_evidence:
            found = lookup(corpus.authority, mention)
            if found:
                entry["where"] = "corpus"
                outside.append(f"{mention.text} is a real judgment, but the retrieved passages do not mention it.")
            elif found is None:
                outside.append(f"{mention.text} could not be checked against the retrieved passages.")
            else:
                unsupported.append(f"{mention.text} was not found in the retrieved passages or in the corpus.")
        authorities.append(entry)

    citations = []
    for citation in citations_in(answer):
        in_evidence = _squash(citation) in all_evidence
        entry = {"text": citation, "supported": in_evidence, "where": "evidence" if in_evidence else None}
        if not in_evidence:
            found = lookup(corpus.citation, citation)
            if found:
                entry["where"] = "corpus"
                outside.append(f"{citation} exists, but the retrieved passages do not carry it.")
            elif found is None:
                outside.append(f"{citation} could not be checked against the retrieved passages.")
            else:
                unsupported.append(f"The citation {citation} was not found in the retrieved passages or in the corpus.")
        citations.append(entry)

    quotations = []
    for quote in quotations_in(answer):
        found = _quote_found(quote, haystacks)
        quotations.append({"text": quote[:200], "found": found})
        if not found:
            unsupported.append("A quotation in the answer was not found in the retrieved passages: "
                               f"“{quote[:120]}{'…' if len(quote) > 120 else ''}”")

    status = UNVERIFIED if unsupported else (PARTIAL if outside else VERIFIED)
    return {
        "status": status,
        "unsupported": unsupported + outside,
        "authorities": authorities,
        "citations": citations,
        "quotations": quotations,
        "checks": {
            "markers_cited": len(valid), "markers_unknown": len(unknown),
            "authorities_checked": len(authorities),
            "authorities_unsupported": sum(1 for a in authorities if not a["supported"]),
            "citations_checked": len(citations),
            "citations_unsupported": sum(1 for c in citations if not c["supported"]),
            "quotations_checked": len(quotations),
            "quotations_missing": sum(1 for q in quotations if not q["found"]),
        },
    }
