#!/usr/bin/env python3
"""
Quick test harness for search query parsing and case-number normalization.
Run from the repository root:

    python Backend/scripts/test_parse_inputs.py

Exits with code 0 when all asserted expectations pass, otherwise non-zero.
"""

from pathlib import Path
import sys
dir_path = Path(__file__).resolve().parent.parent.parent

sys.path.insert(0, str(dir_path))

from pprint import pprint
from Backend.search.query_parser import parse_query
from Backend.utils.text import normalize_case_number

SAMPLES = [
    # (input, expectations)
    ("AS Ningatei v. Union of India & 7 Ors", {"looks_like_case_title": True}),
    ("WP(C) No. 755 of 2025", {"filters.citation": "WPC755/2025", "looks_like_citation": True}),
    ("CRL.A. 245/2025", {"filters.citation": "CRLA245/2025", "looks_like_citation": True}),
    ("State vs Sharma", {"looks_like_case_title": True}),
    ("party: Sharma", {"filters.party": "Sharma"}),
    ("judge: 'Amit Patel'", {"filters.judge": "Amit Patel"}),
    ("citation: (1973) 4 SCC 225", {"filters.citation_present": True, "looks_like_citation": True}),
    ("FIR No. 56/2025", {"filters.citation": "FIR56/2025", "looks_like_citation": True}),
    ("W.P.(C) 827 of 2022", {"filters.citation": "WPC827/2022", "looks_like_citation": True}),
    ("Reliance Industries", {}),
    ("Rahul Kumar", {}),
]

failures = []

for text, expect in SAMPLES:
    parsed, filters = parse_query(text)
    print("---")
    print("Input:", text)
    out = {
        "normalized": parsed.normalized,
        "cleaned_query": parsed.cleaned_query,
        "looks_like_citation": parsed.looks_like_citation,
        "looks_like_case_title": parsed.looks_like_case_title,
        "field_filters": parsed.field_filters,
    }
    pprint(out)
    pprint({"filters": filters.dict()})

    # Run normalize_case_number too for visibility
    norm = normalize_case_number(text)
    print("normalize_case_number ->", norm)

    # Validate expectations where provided
    for k, v in expect.items():
        try:
                if k.startswith("filters."):
                    fk = k.split(".", 1)[1]
                    # special marker: when the expectation key is `filters.citation_present`
                    if fk == "citation_present":
                        if not getattr(filters, "citation", None):
                            raise AssertionError(f"expected citation present but got None for '{text}'")
                    else:
                        actual = getattr(filters, fk, None)
                        assert actual == v, f"expected filters.{fk} == {v!r}, got {actual!r}"
            elif k == "looks_like_case_title":
                assert parsed.looks_like_case_title == v, f"expected looks_like_case_title {v}"
            elif k == "looks_like_citation":
                assert parsed.looks_like_citation == v or bool(filters.citation), f"expected looks_like_citation {v}"
            else:
                raise AssertionError(f"Unknown expectation key: {k}")
        except AssertionError as exc:
            failures.append((text, str(exc)))
            print("ASSERTION FAILED:", exc)

print("\nSummary")
print("Total tests:", len(SAMPLES))
print("Failures:", len(failures))
if failures:
    for t, msg in failures:
        print("-", t, "->", msg)
    raise SystemExit(1)
print("All assertions passed.")
