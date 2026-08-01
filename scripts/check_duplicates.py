#!/usr/bin/env python3
"""
Check for duplicate or inconsistent case metadata in the backend.

Usage:
  python Backend/scripts/check_duplicates.py [--url URL] [--input FILE] [--limit N] [--show N]

By default the script will GET `http://localhost:8000/cases?limit=5000` and
inspect the returned cases. If that endpoint is unavailable you can pass
`--input somefile.json` where the file is either a JSON object with a
`results` array or a raw array of case objects.

The script groups cases by normalized case number and by normalized title+court+year
and reports groups with more than one case (likely duplicates).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

try:
    import requests
except Exception:
    requests = None

# Ensure repo root is importable when running from project root
from pathlib import Path as _P
_repo_root = _P(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_repo_root))

from Backend.utils.text import normalize_case_number, normalize_query


def fetch_cases_from_url(url: str, limit: int = 5000) -> List[Dict[str, Any]]:
    q = url
    # backend enforces a maximum limit (router allows up to 100)
    limit = min(limit, 100)
    if "?" not in q:
        q = f"{q.rstrip('/')}/?limit={limit}"
    if requests:
        r = requests.get(q, timeout=10)
        r.raise_for_status()
        data = r.json()
    else:
        # fallback to urllib
        from urllib.request import urlopen
        with urlopen(q, timeout=10) as fh:
            data = json.load(fh)
    if isinstance(data, dict) and "results" in data:
        return data["results"]
    if isinstance(data, list):
        return data
    raise RuntimeError("Unexpected case list format from endpoint")


def load_cases_from_file(path: Path) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and "results" in data:
        return data["results"]
    if isinstance(data, list):
        return data
    raise RuntimeError("Input JSON must be an object with 'results' or an array of cases")


def key_for_title(case: Dict[str, Any]) -> str:
    title = case.get("case_title") or case.get("case_title_raw") or ""
    court = (case.get("court_name") or "").lower().strip()
    year = str(case.get("judgment_year") or case.get("year") or "")
    return f"{normalize_query(title)}|{court}|{year}"


def analyze(cases: List[Dict[str, Any]], show: int = 5) -> Dict[str, Any]:
    total = len(cases)
    by_case_number = defaultdict(list)
    by_title = defaultdict(list)
    by_primary_citation = defaultdict(list)

    counts_with_case_number = 0
    for c in cases:
        # pick fields from common names
        case_number_raw = c.get("case_number") or c.get("primary_citation") or c.get("case_no") or ""
        norm_case_no = normalize_case_number(case_number_raw) if case_number_raw else ""
        if norm_case_no:
            counts_with_case_number += 1
            by_case_number[norm_case_no].append(c)

        # normalized primary citation too
        primary = (c.get("primary_citation") or "")
        norm_primary = normalize_case_number(primary) if primary else ""
        if norm_primary:
            by_primary_citation[norm_primary].append(c)

        # title key
        tkey = key_for_title(c)
        by_title[tkey].append(c)

    duplicate_case_numbers = {k: v for k, v in by_case_number.items() if len(v) > 1}
    duplicate_titles = {k: v for k, v in by_title.items() if len(v) > 1}
    duplicate_primary = {k: v for k, v in by_primary_citation.items() if len(v) > 1}

    result = {
        "total_cases": total,
        "cases_with_case_number": counts_with_case_number,
        "unique_normalized_case_numbers": len(by_case_number),
        "duplicate_case_number_groups": len(duplicate_case_numbers),
        "duplicate_title_groups": len(duplicate_titles),
        "duplicate_primary_citation_groups": len(duplicate_primary),
        "sample_case_number_duplicates": {},
        "sample_title_duplicates": {},
    }

    # Build samples
    def summarize_case(c: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "case_uid": c.get("case_uid") or c.get("case_id"),
            "case_title": c.get("case_title"),
            "court_name": c.get("court_name"),
            "primary_citation": c.get("primary_citation"),
            "case_number": c.get("case_number"),
            "judgment_year": c.get("judgment_year"),
        }

    for i, (k, group) in enumerate(sorted(duplicate_case_numbers.items(), key=lambda x: -len(x[1]))):
        if i >= show:
            break
        result["sample_case_number_duplicates"][k] = [summarize_case(c) for c in group[:10]]

    for i, (k, group) in enumerate(sorted(duplicate_titles.items(), key=lambda x: -len(x[1]))):
        if i >= show:
            break
        # split the title key to show the original title text (best-effort)
        result["sample_title_duplicates"][k] = [summarize_case(c) for c in group[:10]]

    return result


def quality_check_case(c: Dict[str, Any]) -> Dict[str, Any]:
    """Return a small quality report for a single case."""
    defects: List[str] = []
    # basic required fields
    if not c.get("case_title"):
        defects.append("missing_case_title")
    if not c.get("court_name"):
        defects.append("missing_court_name")

    # case number / citation checks
    primary = (c.get("primary_citation") or "")
    case_number = c.get("case_number") or primary
    norm_cn = normalize_case_number(case_number) if case_number else ""
    if case_number and not norm_cn:
        defects.append("case_number_unparseable")

    # petitioner/respondent
    if not c.get("petitioner") and not c.get("respondent"):
        defects.append("missing_parties")

    # judgment year sanity
    jy = c.get("judgment_year")
    if jy:
        try:
            jy_int = int(jy)
            if jy_int < 1900 or jy_int > 2100:
                defects.append("judgment_year_suspicious")
        except Exception:
            defects.append("judgment_year_invalid")
    else:
        defects.append("missing_judgment_year")

    # judges sanity (not boilerplate)
    judges = c.get("judges") or []
    if isinstance(judges, list) and len(judges) > 0:
        # detect obviously bad OCR strings
        bad_tokens = [j for j in judges if any(tok in (j or "").upper() for tok in ["THE ", "IS ", "WITH THIS", "PARTIES"]) ]
        if bad_tokens:
            defects.append("judges_look_noisy")
    else:
        defects.append("missing_judges")

    score = max(0, 100 - 10 * len(defects))
    return {"case_uid": c.get("case_uid") or c.get("case_id"), "score": score, "defects": defects, "normalized_case_number": norm_cn}


def analyze_with_quality(cases: List[Dict[str, Any]], show: int = 5) -> Dict[str, Any]:
    base = analyze(cases, show=show)
    # compute per-case quality
    quality: List[Dict[str, Any]] = []
    for c in cases:
        quality.append(quality_check_case(c))
    low_quality = [q for q in quality if q["score"] < 70]
    base["total_low_quality_cases"] = len(low_quality)
    base["low_quality_samples"] = sorted(low_quality, key=lambda x: x["score"])[:show]
    base["quality_details_count"] = len(quality)
    base["quality_summary"] = {
        "avg_score": sum(q["score"] for q in quality) / max(1, len(quality)),
    }
    base["quality_details"] = quality
    return base


def main(argv: List[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Check backend cases for duplicates and normalization issues")
    p.add_argument("--url", help="Backend cases endpoint (default: http://localhost:8000/cases)", default="http://localhost:8000/cases")
    p.add_argument("--input", help="Read cases from a local JSON file instead of the backend")
    p.add_argument("--limit", help="Limit when fetching from backend (max 100)", type=int, default=100)
    p.add_argument("--show", help="How many sample duplicate groups to show", type=int, default=5)
    p.add_argument("--out", help="Write full duplicate report JSON to this file")
    args = p.parse_args(argv)

    try:
        if args.input:
            cases = load_cases_from_file(Path(args.input))
        else:
            cases = fetch_cases_from_url(args.url, limit=args.limit)
    except Exception as exc:
        print("Failed to load cases:", exc, file=sys.stderr)
        return 2

    report = analyze(cases, show=args.show)

    # Print short summary
    print("Total cases:", report["total_cases"]) 
    print("Cases with case number:", report["cases_with_case_number"]) 
    print("Unique normalized case numbers:", report["unique_normalized_case_numbers"]) 
    print("Duplicate normalized case-number groups:", report["duplicate_case_number_groups"]) 
    print("Duplicate title groups:", report["duplicate_title_groups"]) 

    if report["sample_case_number_duplicates"]:
        print("\nSample duplicate case-number groups:")
        for k, group in report["sample_case_number_duplicates"].items():
            print(f"- {k} ({len(group)} cases):")
            for s in group:
                print(f"   • {s['case_uid']} — {s['case_title']} — {s['court_name']} — {s['case_number']}")

    if args.out:
        outp = Path(args.out)
        outp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nWrote report to {outp}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
