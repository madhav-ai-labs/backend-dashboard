"""What self-healing may touch, and the deterministic rules for comparing values.

Everything in this file is rule-based on purpose. The model is only ever asked
about what these rules cannot settle, and every value it proposes is checked
here before it can become a correction.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import Any

from Backend.research.source_version import HEALABLE_FIELDS

__all__ = [
    "HEALABLE_FIELDS", "FIELD_LABELS", "FIELD_IMPACT",
    "normalize", "tokens", "appears_in", "date_variants", "parse_date",
    "classify", "validate",
]

FIELD_LABELS: dict[str, str] = {
    "case_title": "Case title",
    "petitioner": "Petitioner",
    "respondent": "Respondent",
    "court_name": "Court",
    "judgment_date": "Judgment date",
    "case_number": "Case number",
}

#: How much a wrong value in this field misleads a reader. Lower sorts first in
#: the review queue: a wrong party name changes whose case it is; a wrong case
#: number sends someone to the wrong file.
FIELD_IMPACT: dict[str, int] = {
    "case_title": 0,
    "petitioner": 0,
    "respondent": 0,
    "court_name": 1,
    "judgment_date": 1,
    "case_number": 1,
}

#: Words that carry no identity in a comparison. "The State of Jharkhand" and
#: "State of Jharkhand" are the same party.
_FILLER = {"the"}

#: Every way a judgment writes "versus", folded to one token.
_VERSUS = re.compile(r"\b(?:versus|vs|v)\b")

_MONTHS = [
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
]


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def normalize(value: Any) -> str:
    """Case-, accent-, punctuation- and whitespace-insensitive form of a value."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = _VERSUS.sub("v", text)
    words = [w for w in text.split() if w not in _FILLER]
    return " ".join(words)


def tokens(value: Any) -> list[str]:
    return normalize(value).split()


def appears_in(value: Any, text: str) -> bool:
    """Does `value` occur in `text`, as whole words, after normalisation?"""
    needle = normalize(value)
    if not needle:
        return False
    return f" {needle} " in f" {normalize(text)} "


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

_DATE_PATTERNS = (
    "%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y",
    "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d %B, %Y", "%B %d, %Y",
)


def parse_date(value: Any) -> date | None:
    """A date from the forms judgments and ingestion actually use. None if unsure."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", str(value).strip(), flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text.replace(",", ", ")).replace(" ,", ",").strip()
    for pattern in _DATE_PATTERNS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def date_variants(d: date) -> set[str]:
    """Normalised spellings of one date, as they appear in judgment text."""
    month = _MONTHS[d.month - 1]
    day, mon, year = d.day, d.month, d.year
    suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    forms = {
        f"{day} {mon} {year}", f"{day:02d} {mon:02d} {year}", f"{day} {mon:02d} {year}",
        f"{day:02d} {mon} {year}", f"{year} {mon:02d} {day:02d}",
        f"{day} {month} {year}", f"{day}{suffix} {month} {year}", f"{day:02d} {month} {year}",
        f"{month} {day} {year}", f"{month} {day}{suffix} {year}",
        f"{day} {month[:3]} {year}", f"{month[:3]} {day} {year}",
    }
    return {normalize(f) for f in forms}


def date_appears_in(value: Any, text: str) -> bool:
    d = parse_date(value)
    if not d:
        return False
    haystack = f" {normalize(text)} "
    return any(f" {v} " in haystack for v in date_variants(d))


def value_appears_in(field: str, value: Any, text: str) -> bool:
    """Field-aware occurrence check: dates match any written form of the date."""
    if field == "judgment_date":
        return date_appears_in(value, text)
    return appears_in(value, text)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

FORMATTING, NOISE_REMOVAL, SUBSTANTIVE = "formatting", "noise_removal", "substantive"


def classify(field: str, current: Any, suggested: Any) -> str:
    """What kind of change this is — the axis the policy thresholds hang on.

    formatting     the same value, written differently: case, spacing,
                   punctuation, "The", "vs" for "v.". Nothing a reader relies on
                   changes.
    noise_removal  the proposal only removes words the current value has
                   ("Aryan Gupta Waz" -> "Aryan Gupta"). Still a change to what
                   the field says, so still reviewed.
    substantive    anything else — including filling a field that was empty,
                   which asserts something new.
    """
    if field == "judgment_date":
        a, b = parse_date(current), parse_date(suggested)
        return FORMATTING if a and b and a == b else SUBSTANTIVE
    if not normalize(current):
        return SUBSTANTIVE
    if normalize(current) == normalize(suggested):
        return FORMATTING
    cur, sug = tokens(current), tokens(suggested)
    remaining = list(cur)
    for word in sug:
        if word in remaining:
            remaining.remove(word)
        else:
            return SUBSTANTIVE
    return NOISE_REMOVAL if remaining else FORMATTING


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_EXPLICIT_VERSUS = re.compile(r"\b(?:vs\.?|versus)(?=\s)", re.IGNORECASE)
_COURT_WORDS = re.compile(r"\b(court|tribunal|commission|bench|forum|authority)\b", re.IGNORECASE)


def validate(field: str, value: Any, *, context: dict[str, Any] | None = None) -> tuple[bool, str | None]:
    """Is this a plausible value for this field at all? (ok, reason-if-not).

    Deliberately permissive about style and strict about shape: the point is to
    stop a model that returns a court name as a party, a sentence as a case
    number, or a date that is not a date.
    """
    context = context or {}
    text = "" if value is None else str(value).strip()
    if not text:
        return False, "empty value"
    if field != "judgment_date" and len(text) > 400:
        return False, "implausibly long"

    if field == "case_title":
        if not (_VERSUS.search(normalize(text)) or re.search(r"\bin re\b|\bin the matter of\b", text, re.IGNORECASE)):
            return False, "a case title names both sides (a 'v.' form) or reads 'In re'"
        return True, None

    if field in ("petitioner", "respondent"):
        # Explicit "vs" / "versus" only. A bare "V." is an initial far more often
        # than it is "versus" in an Indian party name ("V. R. Krishna Iyer").
        if _EXPLICIT_VERSUS.search(text):
            return False, "a single party name does not contain 'versus'"
        other = context.get("respondent" if field == "petitioner" else "petitioner")
        if other and normalize(other) == normalize(text):
            return False, "petitioner and respondent cannot be the same party"
        return True, None

    if field == "court_name":
        if not _COURT_WORDS.search(text):
            return False, "a court name names a court, tribunal, commission or bench"
        return True, None

    if field == "case_number":
        if not re.search(r"\d", text):
            return False, "a case number contains a number"
        if len(text) > 120:
            return False, "implausibly long for a case number"
        return True, None

    if field == "judgment_date":
        d = parse_date(text)
        if not d:
            return False, "not a recognisable date"
        if not (1947 <= d.year <= date.today().year + 1):
            return False, "outside the corpus's possible date range"
        return True, None

    return False, f"{field} is not a healable field"
