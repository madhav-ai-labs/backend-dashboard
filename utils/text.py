from __future__ import annotations

import re
from typing import  List

_WORD_RE = re.compile(r"[A-Za-z0-9]+")
DEFAULT_SNIPPET_LIMIT = 420

# ---------------------------------------------------------------------------
# How an Indian authority is written
# ---------------------------------------------------------------------------
# These live here, in a module that holds no tenant data and reads no table,
# because two packages need them and neither may import the other: research
# inside a matter plans a search with them, and the drafting engine builds a
# table of authorities with them. `scratchpad/authz_leakage_check.py` fails the
# build if `drafting` imports `casespace`, and rightly — an import is a doorway,
# whatever travels through it. One definition in neutral ground keeps the two
# readings identical without opening that door.

#: A reporter citation: `(2017) 10 SCC 1`, `AIR 1973 SC 1461`, `2023 INSC 456`,
#: `[1950] 1 SCR 88`.
CITATION = re.compile(r"\(?\b(?:19|20)\d{2}\)?\s+\d{1,2}\s+SCC\s+\d+|\bAIR\s+(?:19|20)\d{2}\s+SC\s+\d+|"
                      r"\b(?:19|20)\d{2}\s+INSC\s+\d+|\[\s*(?:19|20)\d{2}\s*\]\s+\d+\s+SCR\s+\d+", re.IGNORECASE)

#: `Kesavananda Bharati v. State of Kerala` — up to five capitalised words each
#: side of the v. Deliberately case-sensitive: with IGNORECASE the `[A-Z]`
#: classes match any letter and the pattern swallows ordinary prose.
#: A case name as a judgment or a pleading prints it.
#:
#: ⚠️ **The two sides are deliberately not symmetric, and the asymmetry was a bug
#: on the petitioner's side until 21 December 2026.** Only the respondent half
#: allowed a lower-case connective, so a party name carrying one was cut at it:
#: measured over every document on this database, "Union of India v. Rattan
#: Malik" came out as "India v. Rattan Malik", "Jeeta and Anr. v. State of
#: Punjab" as "Anr. v. State of Punjab", and "Tarlok and Others v. State of
#: Haryana" as "Others v. State of Haryana" — **39 of 92 names were truncated**,
#: and the drafting table of authorities has been printing them that way.
#:
#: `and`, `of` and `&` are therefore allowed on the left. ⚠️ **They are not
#: allowed on the right, and that is measured rather than tidy**: adding `and`
#: to the respondent half made "Rakesh Kumar Paul v. State of Assam" run on into
#: "…and Om Prakash", swallowing the start of the next citation. With the left
#: side alone, 53 spans are unchanged, 39 regain their prefix, and nothing else
#: moves.
CASE_NAME = re.compile(r"\b([A-Z][A-Za-z.&'-]+(?:\s+(?:of\s+|and\s+|&\s+)?[A-Z][A-Za-z.&'-]+){0,5})"
                       r"\s+(?:v\.?|vs\.?|versus)\s+"
                       r"([A-Z][A-Za-z.&'-]+(?:\s+(?:of\s+)?[A-Z][A-Za-z.&'-]+){0,4})")


#: A party name that still carries the sentence's own closing stop, where the
#: stop belongs to the name ("Ltd.", "Anr.") rather than to the sentence.
_KEEPS_ITS_STOP = re.compile(r"\b(?:[A-Z]|Ltd|Pvt|Co|Anr|Ors|Inc|Corp|Govt|Sons|Bros)\.$")

#: Words a pleading puts *before* a case name. `CASE_NAME` matches a run of
#: capitalised words, so a sentence beginning "See Maneka Gandhi v. …" hands back
#: "See Maneka Gandhi" as the petitioner — and the same authority then appears
#: twice under two names.
_SIGNAL = re.compile(
    r"^(?:See(?:\s+also)?|In|Per|Also|And|Cf\.?|Followed(?:\s+in)?|Applied(?:\s+in)?|"
    r"Relying\s+on|Reliance\s+on|Citing|Compare|Accord)\s+",
    re.IGNORECASE,
)

#: Words that mean the span is a court's own heading run together with what
#: follows it, not a party's name.
#:
#: ⚠️ **This is what tells a paper's own cause title from an authority it cites,
#: and without it every uploaded judgment proposes itself as its own
#: authority.** Measured over every document on this database 21 December 2026:
#: a judgment's extracted text reads "SUPREME COURT OF INDIA\nKesavananda
#: Bharati v. State of Kerala", the newline joins as a space, and `CASE_NAME`
#: returns **"SUPREME COURT OF INDIA Kesavananda Bharati"** as the petitioner.
#: Four of the twelve documents did exactly that, and in each the span was both
#: the paper's own matter *and* a mangled name. Rejecting a party that contains
#: a court removes all four and keeps every genuinely cited authority — the
#: judgments' own citations of Golaknath, Indira Gandhi, Gopalan, M. P. Sharma,
#: Kharak Singh and ADM Jabalpur all survive.
_IS_A_COURT = re.compile(r"\b(?:supreme\s+court|high\s+court|court\s+of|tribunal|bench\s+at|"
                         r"jurisdiction|in\s+the\s+matter\s+of)\b", re.IGNORECASE)

#: A word written in capitals, long enough not to be an initialism.
#:
#: ⚠️ **The court test alone is not enough, because `CASE_NAME` caps each party
#: at six words and a long all-capitals court heading pushes the word "COURT"
#: outside that window.** "IN THE HIGH COURT OF KERALA AT ERNAKULAM\\nSameer
#: Padmanabhan v. State of Kerala" yields a petitioner of "OF KERALA AT
#: ERNAKULAM Sameer Padmanabhan", which contains no court word at all. Counting
#: capitals catches it: measured over every document here, a span that swallowed
#: a heading carries **two or three** such words and a real party name carries
#: **nought or one** — "ADM Jabalpur" and "MS Daphira Wallang" are the only
#: names with any, and both have exactly one. Two is therefore the line, and it
#: keeps those two.
_SHOUTED = re.compile(r"\b[A-Z]{3,}\b")

#: A word a sentence begins with, left hanging on the end of a party's name.
#: "State of U.P. The respondent cited…" gives a respondent of "State of U.P.
#: The", because the abbreviation's full stop does not end the pattern.
_TRAILING_ARTICLE = re.compile(r"\s+(?:The|This|That|It|He|She|They|And|But|In|On|At)$")


#: A reporter's abbreviation left hanging on the end of a party's name.
#:
#: The citation follows the name with no punctuation between often enough that
#: the respondent absorbs its first word: measured here, "Inspector of Customs
#: v. MS Daphira Wallang ILR 2010 KAR 190" gave a respondent of "MS Daphira
#: Wallang ILR". Only the abbreviation is removed, never a word that could be
#: part of a name, and only at the very end.
_TRAILING_REPORTER = re.compile(r"\s+(?:ILR|SCC|AIR|SCR|INSC|JT|SCALE|CriLJ|Cri\.?L\.?J\.?)$", re.IGNORECASE)


def tidy_case_name(name: str) -> str:
    """A case name without the sentence's own punctuation, lead-in or reporter."""
    cleaned = re.sub(r"\s+", " ", name or "").strip().rstrip(",;:")
    cleaned = _SIGNAL.sub("", cleaned).strip()
    cleaned = _TRAILING_REPORTER.sub("", cleaned).strip()
    cleaned = _TRAILING_ARTICLE.sub("", cleaned).strip()
    if cleaned.endswith(".") and not _KEEPS_ITS_STOP.search(cleaned):
        cleaned = cleaned[:-1].rstrip()
    return cleaned


def is_party_name(side: str) -> bool:
    """Whether one side of a `CASE_NAME` match reads as a party rather than a court.

    Used to refuse a span that swallowed a court's heading. It answers a
    question about *this* string only and consults nothing else, so both the
    drafting table of authorities and a matter's document reader can ask it and
    get the same answer.
    """
    text = (side or "").strip()
    if not text or _IS_A_COURT.search(text):
        return False
    return len(_SHOUTED.findall(text)) < 2


def normalize_query(text: str | None) -> str:
    value = (text or "").lower()
    value = re.sub(r"\bin\s+(vs\.?|v\.?|versus|v/s)\b", " v ", value)
    value = re.sub(r"\b(vs\.?|v\.?|versus|v/s)\b", " v ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def extract_phrases(query: str) -> List[str]:
    return [m.group(1).strip() for m in re.finditer(r'"([^"]+)"', query or "") if m.group(1).strip()]


def strip_quoted_phrases(query: str) -> str:
    return re.sub(r'"[^"]+"', " ", query or "")


def extract_negative_terms(query: str) -> List[str]:
    terms: List[str] = []
    for m in re.finditer(r"(?:\bNOT\b|-)\s*(?:\"([^\"]+)\"|([A-Za-z0-9_./:-]+))", query or "", flags=re.I):
        terms.append((m.group(1) or m.group(2) or "").strip())
    return [t for t in terms if t]


def remove_boolean_operators(query: str) -> str:
    q = strip_quoted_phrases(query)
    q = re.sub(r"\b(AND|OR|NOT|NEAR/\d+|W/\d+|PRE/\d+|/S|/P)\b", " ", q, flags=re.I)
    q = re.sub(r"[()]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def words(text: str) -> List[str]:
    return _WORD_RE.findall((text or "").lower())


def contains_near(text: str, left: str, right: str, distance: int = 5, ordered: bool = False) -> bool:
    ws = words(text)
    lwords = words(left)
    rwords = words(right)
    if not lwords or not rwords:
        return False
    # Use first token for efficient approximate proximity check.
    lpos = [i for i, w in enumerate(ws) if w == lwords[0]]
    rpos = [i for i, w in enumerate(ws) if w == rwords[0]]
    for i in lpos:
        for j in rpos:
            if ordered and not (i <= j):
                continue
            if abs(i - j) <= distance:
                return True
    return False


def short_snippet(text: str | None, limit: int = DEFAULT_SNIPPET_LIMIT) -> str:
    value = re.sub(r"\s+", " ", text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def clean_title_for_filename(title: str | None) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", title or "artifact")
    return value.strip("_")[:80] or "artifact"


def normalize_case_number(text: str | None) -> str:
    """Return a compact normalized form of a case/citation identifier.

    Examples:
      - "W.P.(C) 1234/2026" -> "WPC1234/2026"
      - "CRL.A. 245/2025" -> "CRLA245/2025"
      - "WP(C) No. 755 of 2025" -> "WPC755/2025"

    This is a lightweight normalizer intended for matching and de-duplication
    rather than authoritative citation formatting.
    """
    if not text:
        return ""
    v = text.strip()
    # Uppercase for stable comparisons
    v = v.upper()
    # Common tokens to simplify
    v = re.sub(r"\bNO\.?\b", "", v)
    v = re.sub(r"\bOF\b", "/", v)
    # Remove dots and parentheses around abbreviations like W.P.(C)
    v = re.sub(r"[\.\(\)]", "", v)
    # Replace multiple spaces with single
    v = re.sub(r"\s+", "", v)
    # Ensure formats like ABC123/2025 keep the slash; strip any other punctuation
    v = re.sub(r"[^A-Z0-9/\\-]+", "", v)
    return v
