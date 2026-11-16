"""The table of authorities: what the draft actually cites, and where.

### Found, never guessed

Every entry comes from the document's own words — a case name matched by
`X v. Y`, a reported citation matched by the shape reporters actually use. The
patterns are the ones `casespace/research/planning.py` already uses on judgment
text, imported rather than rewritten: two citation regexes in one codebase is
how the research side and the drafting side come to disagree about what a
citation is.

Nothing here consults the corpus and nothing here verifies. A table of
authorities is a list of what this document cites, which is a question the
document can answer by itself. Whether those authorities say what the draft
claims is a different question, and it belongs to the research side, which can
actually read them.

### Why it reports paragraph numbers

A table of authorities in a filing is read by a judge looking for where an
authority was relied on. "Reported at" is a citation; "relied on at" is a
location, and the second is the useful half. The numbers are the pleading's own
computed clause numbers, so they match what the reader sees on the page.
"""

from __future__ import annotations

import re
from typing import Any

from Backend.utils.text import CASE_NAME as _CASE_NAME, CITATION as _CITATION
from Backend.drafting.content import iter_blocks

#: A statute reference: one or more sections, then the enactment they are of.
#:
#: Deliberately **not** `re.IGNORECASE`. With it, `[A-Z]` matches any letter,
#: so the enactment's name began at the lowercase "the" and the lazy quantifier
#: stopped at the first keyword — "Sections 437 and 439 of the Code of Criminal
#: Procedure, 1973" came out as "the Code". The name is therefore matched as
#: what it is: a run of capitalised words joined by lower-case connectives.
_STATUTE = re.compile(
    r"\b(?:[Ss]ections?|[Ss]{1,2}\.)\s+"
    r"(\d+[A-Z]*(?:\s*(?:,|and|to|&|-)\s*\d+[A-Z]*)*)"
    r"\s+of\s+(?:the\s+)?"
    r"((?:[A-Z][\w'’.]*)(?:\s+(?:of|and|the|[A-Z][\w'’.]*))*)"
    # 18xx too, and that is not pedantry: the Indian Penal Code is 1860, the
    # Evidence Act and the Contract Act are 1872, the Code of Civil Procedure
    # is 1908. A `19|20` year pattern silently drops the year from the three
    # enactments an Indian pleading cites most.
    r"(?:,\s*((?:1[6-9]|20)\d{2}))?"
)

#: An enactment is only an enactment if it says so. Without this a phrase like
#: "Sections 3 and 4 of His Lordship's Judgment" would be filed as a statute.
_ENACTMENT = re.compile(r"\b(?:Act|Code|Sanhita|Adhiniyam|Constitution|Rules|Regulations)\b")

#: `Order VII Rule 11 of the Code of Civil Procedure, 1908` — the ordinary way
#: a civil pleading cites the CPC, and not a "Section N of" at all, so it needs
#: its own pattern or the single most-cited provision in civil practice is
#: invisible to the table.
_ORDER_RULE = re.compile(
    r"\bOrder\s+([IVXLC]+|\d{1,2})\s+Rules?\s+(\d{1,3}[A-Z]*)"
    r"(?:\s+of\s+(?:the\s+)?((?:[A-Z][\w'’.]*)(?:\s+(?:of|and|the|[A-Z][\w'’.]*))*)"
    r"(?:,\s*((?:1[6-9]|20)\d{2}))?)?"
)

_ARTICLE = re.compile(r"\bArticles?\s+(\d{1,3}[A-Z]?)\b")


#: Abbreviations that legitimately end a party's name in a full stop. The
#: pattern must allow a trailing `.` — "v." and initials like "S.C." need it —
#: so a sentence-ending stop is captured too, and "…Union of India" and
#: "…Union of India." were filed as two different authorities.
_KEEPS_ITS_STOP = re.compile(r"\b(?:[A-Z]|Ltd|Pvt|Co|Anr|Ors|Inc|Corp|Govt|Sons|Bros)\.$")


#: Words a pleading puts *before* a case name. The shared pattern matches a run
#: of capitalised words, so a sentence beginning "See Maneka Gandhi v. …" hands
#: back "See Maneka Gandhi" as the petitioner — and the same authority then
#: appears twice in the table under two names.
_SIGNAL = re.compile(
    r"^(?:See(?:\s+also)?|In|Per|Also|And|Cf\.?|Followed(?:\s+in)?|Applied(?:\s+in)?|"
    r"Relying\s+on|Reliance\s+on|Citing|Compare|Accord)\s+",
    re.IGNORECASE,
)


def _tidy_name(name: str) -> str:
    """A case name without the sentence's own punctuation or lead-in."""
    cleaned = re.sub(r"\s+", " ", name).strip().rstrip(",;:")
    cleaned = _SIGNAL.sub("", cleaned).strip()
    if cleaned.endswith(".") and not _KEEPS_ITS_STOP.search(cleaned):
        cleaned = cleaned[:-1].rstrip()
    return cleaned


def _label(block: dict[str, Any]) -> str:
    """Where a block sits, as a reader would cite it."""
    number = block.get("number")
    if number:
        return str(number).rstrip(".")
    return ""


def collect(content: str) -> dict[str, list[dict[str, Any]]]:
    """Authorities cited in a draft, grouped the way a filing groups them.

    Returns `cases`, `statutes` and `articles`, each entry carrying the text as
    the document wrote it and the paragraph numbers it appears at.
    """
    cases: dict[str, dict[str, Any]] = {}
    statutes: dict[str, dict[str, Any]] = {}
    articles: dict[str, dict[str, Any]] = {}

    for block in iter_blocks(content or ""):
        text = block.get("text") or ""
        if not text:
            continue
        where = _label(block)

        for found in _CASE_NAME.finditer(text):
            name = _tidy_name(found.group(0))
            entry = cases.setdefault(name.lower(), {"name": name, "citations": [], "at": []})
            # A citation within the same block is this case's, which is how a
            # pleading writes one: "X v. Y, (2020) 4 SCC 1".
            tail = text[found.end(): found.end() + 80]
            cited = _CITATION.search(tail)
            if cited:
                reported = re.sub(r"\s+", " ", cited.group(0)).strip()
                if reported not in entry["citations"]:
                    entry["citations"].append(reported)
            if where and where not in entry["at"]:
                entry["at"].append(where)

        for found in _STATUTE.finditer(text):
            sections, act, year = found.group(1), found.group(2).strip(), found.group(3)
            # Trailing connectives belong to the sentence, not the enactment:
            # "…of the Code of Criminal Procedure and the" ends at "Procedure".
            act = re.sub(r"\s+(?:of|and|the)$", "", act).strip(" ,.")
            if not _ENACTMENT.search(act):
                continue
            title = f"{act}, {year}" if year else act
            entry = statutes.setdefault(title.lower(), {"name": title, "sections": [], "at": []})
            for section in re.split(r"\s*(?:,|and|to|-)\s*", sections):
                section = section.strip()
                if section and section not in entry["sections"]:
                    entry["sections"].append(section)
            if where and where not in entry["at"]:
                entry["at"].append(where)

        for found in _ORDER_RULE.finditer(text):
            order, rule, act, year = found.groups()
            act = re.sub(r"\s+(?:of|and|the)$", "", (act or "").strip()).strip(" ,.")
            # Without a named enactment it is the Code of Civil Procedure by
            # universal convention — but conventions are not facts, so it is
            # filed under what the document actually wrote.
            title = (f"{act}, {year}" if year else act) if act else "Order and Rule (enactment not named)"
            entry = statutes.setdefault(title.lower(), {"name": title, "sections": [], "at": []})
            reference = f"Order {order} Rule {rule}"
            if reference not in entry["sections"]:
                entry["sections"].append(reference)
            if where and where not in entry["at"]:
                entry["at"].append(where)

        for found in _ARTICLE.finditer(text):
            number = found.group(1)
            entry = articles.setdefault(number, {"name": f"Article {number}", "at": []})
            if where and where not in entry["at"]:
                entry["at"].append(where)

    def ordered(rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(rows.values(), key=lambda one: one["name"].lower())

    return {
        "cases": ordered(cases),
        "statutes": ordered(statutes),
        "articles": sorted(articles.values(), key=lambda one: int(re.sub(r"\D", "", one["name"]) or 0)),
    }


def as_html(found: dict[str, list[dict[str, Any]]]) -> str:
    """The table, as canonical HTML a draft can carry.

    Plain paragraphs and a table, not a live field: a field that silently
    rewrites itself inside a filed pleading is a liability, and a lawyer who
    wants it current can rebuild it.
    """
    if not any(found.values()):
        return ""

    def escape(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    parts = ['<h2 class="mv-heading-1">TABLE OF AUTHORITIES</h2>']

    def section(heading: str, rows: list[dict[str, Any]], detail: str) -> None:
        if not rows:
            return
        parts.append(f'<h3 class="mv-heading-2">{escape(heading)}</h3>')
        cells = ["<table><tbody><tr><th><p>Authority</p></th>"
                 f"<th><p>{escape(detail)}</p></th><th><p>Paragraph</p></th></tr>"]
        for row in rows:
            extra = ", ".join(row.get("citations") or row.get("sections") or [])
            at = ", ".join(row.get("at") or []) or "—"
            cells.append(
                f"<tr><td><p>{escape(row['name'])}</p></td>"
                f"<td><p>{escape(extra) or '—'}</p></td>"
                f"<td><p>{escape(at)}</p></td></tr>"
            )
        cells.append("</tbody></table>")
        parts.append("".join(cells))

    section("Cases", found["cases"], "Reported at")
    section("Statutes", found["statutes"], "Sections")
    section("Constitution", found["articles"], "")
    return "".join(parts)
