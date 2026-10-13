"""The only way words leave for a web provider.

    sanitise(text, matter=...) -> Sanitised(query, removed, refused)

A web search is a request to someone else's computer. What is sent must be a
generic legal question, and must say nothing about whose matter it is. This
module takes what a lawyer typed and returns the query that may be sent, or a
refusal, and says what it took out.

Removed, always:

* every name the matter records: its parties, its people and bodies, its
  client, its own title, the names of its documents;
* its numbers: case number, FIR number, filing and registration numbers, and
  anything shaped like one (`No. 118/2026`, `CRL.A. 442/2024`);
* personal identifiers of any kind (email, phone, Aadhaar, PAN, account
  numbers: the same redaction the model gateway uses);
* quoted text, which is how a passage of a document would travel;
* dates, addresses and amounts of money, which together identify a case.

Refused, rather than sent:

* anything long. A query is at most `MAX_CHARS`. A paragraph is a document,
  whatever it is called;
* anything with no legal subject left once the above is out;
* a matter that is privileged, or marked for local processing only.

It is rule-based and conservative on purpose: when it cannot tell whether a
word is a name, the word goes. A query made blander than it needed to be is a
worse search; a client's name on a third party's server cannot be taken back.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from Backend.authz.resources import Resource
from Backend.db import fetch_all, fetch_one
from Backend.llm import governance

MAX_CHARS = 200
MIN_TERMS = 2

_QUOTED = re.compile(r"[\"“][^\"”]*[\"”]|'[^']{12,}'")
_NUMBERED = re.compile(r"\b(?:no\.?|number|nos\.?)\s*[:.-]?\s*[\w./-]*\d[\w./-]*", re.IGNORECASE)
_CASE_NO = re.compile(r"\b[A-Z][A-Za-z.]{1,10}\.?\s?\(?[A-Za-z.]*\)?\s*\d{1,6}\s*(?:/|of)\s*(?:19|20)\d{2}\b")
_SLASHED = re.compile(r"\b\d{1,6}\s*/\s*(?:19|20)\d{2}\b")
_DATE = re.compile(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|"
                   r"Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?(?:\s+\d{4})?\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|"
                   r"Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s+\d{4})?\b", re.IGNORECASE)
_MONEY = re.compile(r"(?:₹|\brs\.?|\binr\b)\s*[\d,.]+\s*(?:lakh|lakhs|crore|crores|thousand|million)?|"
                    r"\b[\d,.]+\s*(?:lakh|lakhs|crore|crores)\b", re.IGNORECASE)
_HONORIFIC = re.compile(r"\b(?:shri|sh\.|smt\.?|mr\.?|mrs\.?|ms\.?|dr\.?|justice|inspector|adv\.?|advocate)\s+"
                        r"[A-Z][A-Za-z.]+(?:\s+[A-Z][A-Za-z.]+){0,3}")
_VERSUS = re.compile(r"\b[A-Z][\w.&'-]*(?:\s+[A-Z][\w.&'-]*){0,4}\s+(?:v\.?|vs\.?|versus)\s+"
                     r"[A-Z][\w.&'-]*(?:\s+(?:of\s+)?[A-Z][\w.&'-]*){0,4}")
_WORD = re.compile(r"[a-z][a-z'-]{2,}")
#: Capitalised words that are law, not people, and so may stay.
_LEGAL_CAPS = frozenset("""supreme court high tribunal india indian act code section article constitution penal
criminal civil procedure evidence bail fir ipc crpc cpc bns bnss bsa ndps pmla pocso union state government
magistrate sessions judge bench order rule rules limitation contract arbitration companies negotiable instruments
bharatiya nyaya sanhita nagarik suraksha sakshya adhiniyam article whether what when how does""".split())
_STOP = frozenset("""the and for with that this from have has had been will shall into under upon which their there
what when where whether find show give tell about does did any all are was were not but can could would should
after before since even though still such than then they them these those you your our out who whom how why its
person persons""".split())
_CAP_RUN = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")


@dataclass
class Sanitised:
    query: str = ""
    #: What kinds of thing were taken out, and how many of each. Never the things themselves.
    removed: dict[str, int] = field(default_factory=dict)
    refused: str | None = None

    @property
    def ok(self) -> bool:
        return self.refused is None and bool(self.query)


def matter_terms(matter: Resource) -> list[str]:
    """Every name and number the matter records, to be struck from a query.
    Read for this purpose only; none of it is returned to a caller."""
    out: list[str] = []
    row = fetch_one("SELECT title, client_name, case_number FROM workspace_matters WHERE id = %s", [matter.id]) or {}
    out += [str(v) for v in row.values() if v]
    out += [r["value_text"] for r in fetch_all(
        "SELECT value_text FROM matter_facts WHERE matter_id = %s AND field_key IN ('petitioner', 'respondent', "
        "'accused', 'complainant', 'client', 'opposing_party', 'opposing_counsel', 'assigned_lawyer', 'judges', "
        "'case_number', 'fir_number', 'filing_number', 'registration_number', 'client_reference', "
        "'internal_reference', 'title', 'police_station', 'incident_place', 'district')", [matter.id])]
    for r in fetch_all("SELECT name, aliases FROM matter_entities WHERE matter_id = %s", [matter.id]):
        out += [r["name"], *(r.get("aliases") or [])]
    from Backend.casespace import scope as cs_scope

    names = cs_scope.document_names(matter)
    out += [w for w in re.findall(r"[a-z][a-z0-9-]{4,}", names) if w not in _STOP][:60]
    terms: list[str] = []
    for value in out:
        text = " ".join(str(value or "").split())
        if len(text) >= 3:
            terms.append(text)
            # A full name is also struck word by word: "Rohan Kumar" must not survive as "Kumar".
            terms += [w for w in re.findall(r"[A-Za-z][A-Za-z'-]{2,}", text) if w.casefold() not in _LEGAL_CAPS
                      and w.casefold() not in _STOP]
    return sorted(set(terms), key=len, reverse=True)


def sanitise(text: str, *, matter: Resource | None = None, terms: list[str] | None = None) -> Sanitised:
    out = Sanitised()
    raw = " ".join(str(text or "").split())
    if not raw:
        out.refused = "There is nothing to search for."
        return out
    if matter is not None:
        if matter.classification == "privileged":
            out.refused = "This matter is privileged. Nothing about it is searched for on the web."
            return out
        if (matter.state or {}).get("processing") == governance.MATTER_LOCAL_ONLY:
            out.refused = "This matter is marked for processing on this deployment only, so the web is not searched."
            return out
    if len(raw) > MAX_CHARS * 3:
        out.refused = ("That is too long to send as a web search. A web search carries a short, general legal "
                       "question, never a passage of a document.")
        return out

    def strike(pattern: re.Pattern[str], kind: str, body: str) -> str:
        body, n = pattern.subn(" ", body)
        if n:
            out.removed[kind] = out.removed.get(kind, 0) + n
        return body

    body = strike(_QUOTED, "quoted_text", raw)
    body, counts = governance.redact(body)
    for kind, n in counts.items():
        out.removed[f"identifier_{kind}"] = n
    body = re.sub(r"\[REDACTED_[A-Z_]+\]", " ", body)
    for pattern, kind in ((_VERSUS, "party_names"), (_HONORIFIC, "person_names"), (_CASE_NO, "case_numbers"),
                          (_NUMBERED, "case_numbers"), (_SLASHED, "case_numbers"), (_DATE, "dates"),
                          (_MONEY, "amounts")):
        body = strike(pattern, kind, body)
    for term in (terms if terms is not None else matter_terms(matter) if matter is not None else []):
        body, n = re.subn(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", " ", body, flags=re.IGNORECASE)
        if n:
            out.removed["matter_terms"] = out.removed.get("matter_terms", 0) + n

    def names_only(m: re.Match[str]) -> str:
        words = m.group(0).split()
        if all(w.casefold() in _LEGAL_CAPS for w in words):
            return m.group(0)
        out.removed["capitalised_names"] = out.removed.get("capitalised_names", 0) + 1
        return " ".join(w for w in words if w.casefold() in _LEGAL_CAPS)

    body = _CAP_RUN.sub(names_only, body)
    body = " ".join(re.sub(r"[^\w\s()/.,'-]", " ", body).split()).strip(" ,.-/")
    if len(body) > MAX_CHARS:
        body = body[:MAX_CHARS].rsplit(" ", 1)[0]
        out.removed["truncated"] = 1
    terms_left = [w for w in _WORD.findall(body.casefold()) if w not in _STOP]
    if len(terms_left) < MIN_TERMS:
        out.refused = ("Once this matter's names and numbers were taken out, no general legal question was left "
                       "to search for. Ask the question in general terms.")
        return out
    out.query = body
    return out
