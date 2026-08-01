from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from Backend.models import SearchFilters
from Backend.utils.text import (
    extract_negative_terms,
    extract_phrases,
    normalize_query,
    remove_boolean_operators,
    normalize_case_number,
)

FIELD_PATTERN = re.compile(
    r"\b(court|year|from|to|act|section|article|judge|party|petitioner|respondent|citation|title):\s*(\"[^\"]+\"|'[^']+'|[^\s]+)",
    re.I,
)
PROX_PATTERN = re.compile(r"(?:\"([^\"]+)\"|(\w+))\s+(NEAR|W|PRE)/(\d+)\s+(?:\"([^\"]+)\"|(\w+))", re.I)


@dataclass
class ParsedQuery:
    original: str
    cleaned_query: str
    normalized: str
    phrases: List[str] = field(default_factory=list)
    negative_terms: List[str] = field(default_factory=list)
    field_filters: Dict[str, str] = field(default_factory=dict)
    proximity: List[Tuple[str, str, int, bool]] = field(default_factory=list)  # left, right, distance, ordered
    looks_like_citation: bool = False
    looks_like_case_title: bool = False


def _strip_quotes(value: str) -> str:
    return value.strip().strip('"').strip("'")


def parse_query(query: str, incoming_filters: Optional[SearchFilters] = None) -> tuple[ParsedQuery, SearchFilters]:
    q = query or ""
    fields: Dict[str, str] = {}
    for match in FIELD_PATTERN.finditer(q):
        fields[match.group(1).lower()] = _strip_quotes(match.group(2))

    cleaned = FIELD_PATTERN.sub(" ", q)
    phrases = extract_phrases(cleaned)
    neg = extract_negative_terms(cleaned)
    prox: List[Tuple[str, str, int, bool]] = []
    for m in PROX_PATTERN.finditer(cleaned):
        left = m.group(1) or m.group(2) or ""
        right = m.group(5) or m.group(6) or ""
        op = (m.group(3) or "").upper()
        prox.append((_strip_quotes(left), _strip_quotes(right), int(m.group(4)), op == "PRE"))

    cleaned = re.sub(r"(?:\"[^\"]+\"|\w+)\s+(?:NEAR|W|PRE)/\d+\s+(?:\"[^\"]+\"|\w+)", " ", cleaned, flags=re.I)
    text_query = remove_boolean_operators(cleaned)
    text_query = re.sub(r"\s+", " ", text_query).strip()
    normalized = normalize_query(query)

    looks_like_citation = bool(re.search(r"\b(AIR|SCC|SCR|CriLJ|All\s+LJ|DLT|BomCR|MadLJ|KLT|MhLJ)\b|\d{4}\s*\(\d+\)", q, re.I))
    looks_like_case_title = bool(re.search(r"\b(vs\.?|v\.?|versus|v/s)\b", q, re.I))

    # Detect common case-number formats (e.g. "WP(C) No. 755 of 2025", "CRL.A. 245/2025")
    case_no_like = bool(re.search(r"\b(?:No\.?|NO\.?|\b)\s*\d{1,5}\b.*(?:/\d{4}|of\s*\d{4})|\b\d{1,5}/\d{4}\b", q, re.I))

    filters = incoming_filters.model_copy(deep=True) if incoming_filters else SearchFilters()
    if "court" in fields:
        filters.court = fields["court"]
    if "year" in fields and fields["year"].isdigit():
        filters.year = int(fields["year"])
    if "from" in fields and fields["from"].isdigit():
        filters.year_from = int(fields["from"])
    if "to" in fields and fields["to"].isdigit():
        filters.year_to = int(fields["to"])
    if "act" in fields:
        filters.act = fields["act"]
    if "section" in fields:
        filters.section = fields["section"]
    if "article" in fields:
        filters.article = fields["article"]
    if "judge" in fields:
        filters.judge = fields["judge"]
    if "party" in fields:
        filters.party = fields["party"]
    if "petitioner" in fields:
        filters.petitioner = fields["petitioner"]
    if "respondent" in fields:
        filters.respondent = fields["respondent"]
    if "citation" in fields:
        filters.citation = fields["citation"]
    # If the free text looks like a case number, normalize and set as citation filter
    if not filters.citation and (case_no_like or re.search(r"/\d{4}\b", q)):
        norm = normalize_case_number(q)
        if norm:
            filters.citation = norm
            looks_like_citation = True
    if neg:
        filters.negative_terms = list(set((filters.negative_terms or []) + neg))

    return ParsedQuery(
        original=query,
        cleaned_query=text_query,
        normalized=normalized,
        phrases=phrases,
        negative_terms=neg,
        field_filters=fields,
        proximity=prox,
        looks_like_citation=looks_like_citation,
        looks_like_case_title=looks_like_case_title,
    ), filters
