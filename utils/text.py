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
CASE_NAME = re.compile(r"\b([A-Z][A-Za-z.&'-]+(?:\s+[A-Z][A-Za-z.&'-]+){0,4})\s+(?:v\.?|vs\.?|versus)\s+"
                       r"([A-Z][A-Za-z.&'-]+(?:\s+(?:of\s+)?[A-Z][A-Za-z.&'-]+){0,4})")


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
