"""Measure matter research against a lawyer-reviewed benchmark.

    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.research_benchmark            # run, print a report
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.research_benchmark --json     # the same, as JSON
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.research_benchmark --list     # the items, without searching

Reads `compliance/research_benchmark.json`. For each item it plans the question
exactly as a matter's research would (`casespace/research/planning.py`, with no
matter behind it), runs every route against the corpus, and compares what was
found with the citations a lawyer listed as the ones a correct search should
surface.

It reads the corpus and writes nothing: no run is kept and no matter is
involved.

**An item nobody has reviewed is not scored.** It is run, and what it found is
listed for a lawyer to review, but it contributes nothing to recall or
precision. A benchmark whose expected answers were written by the system under
test measures nothing; with no reviewed items the report says so and gives no
score at all.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

BENCHMARK = Path(__file__).resolve().parents[1] / "compliance" / "research_benchmark.json"
TOP_K = (5, 10, 20)


def _fold(citation: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(citation or "").casefold()).split())


def load(path: Path = BENCHMARK) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    for item in data["items"]:
        if item.get("reviewed") and not (item.get("reviewed_by") and item.get("reviewed_on")
                                         and item.get("expected_citations")):
            raise SystemExit(f"Item '{item['id']}' is marked reviewed and does not say by whom, when, or what is "
                             "expected. A reviewed item needs all three.")
    return data


def run_item(item: dict[str, Any]) -> dict[str, Any]:
    from Backend.casespace.research import planning
    from Backend.casespace.research import search as research_search

    started = time.monotonic()
    plan = planning.plan(item["question"], frame=None, options={"use_matter_context": False})
    ranked, incomplete = research_search._rank(plan)
    meta = research_search.case_meta([e["case_uid"] for e in ranked[:max(TOP_K)]])
    found = [{"rank": n + 1, "case_uid": e["case_uid"], "title": meta.get(e["case_uid"], {}).get("title"),
              "citation": meta.get(e["case_uid"], {}).get("citation"), "routes": e["routes"]}
             for n, e in enumerate(ranked[:max(TOP_K)]) if e["case_uid"] in meta]
    out: dict[str, Any] = {"id": item["id"], "question": item["question"], "reviewed": bool(item.get("reviewed")),
                           "results": len(ranked), "seconds": round(time.monotonic() - started, 2),
                           "incomplete": [i["part"] for i in incomplete],
                           "routes": [(r["route"], r.get("found")) for r in plan["routes"]], "top": found}
    if not item.get("reviewed"):
        out["score"] = None
        out["note"] = "Unreviewed: not scored. A lawyer must list the expected citations and sign the item."
        return out
    expected = {_fold(c) for c in item["expected_citations"]}
    out["score"] = {}
    for k in TOP_K:
        got = {_fold(f["citation"]) for f in found[:k] if f.get("citation")}
        hit = len(expected & got)
        out["score"][f"recall@{k}"] = round(hit / len(expected), 3)
        out["score"][f"precision@{k}"] = round(hit / max(1, min(k, len(found))), 3)
    out["missed"] = sorted(c for c in item["expected_citations"]
                           if _fold(c) not in {_fold(f["citation"]) for f in found if f.get("citation")})
    return out


def report(data: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in results if r["score"] is not None]
    summary: dict[str, Any] = {"items": len(results), "reviewed": len(scored),
                               "unreviewed": len(results) - len(scored)}
    if scored:
        for k in TOP_K:
            summary[f"mean_recall@{k}"] = round(sum(r["score"][f"recall@{k}"] for r in scored) / len(scored), 3)
    else:
        summary["score"] = None
        summary["note"] = ("No item has been reviewed by a lawyer, so there is no score. The searches ran; their "
                           "results are listed for review.")
    return {"benchmark_version": data.get("version"), "summary": summary, "items": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--list", action="store_true", help="list the items without searching")
    parser.add_argument("--only", help="run only the item with this id")
    args = parser.parse_args(argv)
    data = load()
    items = [i for i in data["items"] if not args.only or i["id"] == args.only]
    if args.list:
        for item in items:
            print(f"{item['id']:32s} {'reviewed' if item.get('reviewed') else 'UNREVIEWED':10s} {item['question']}")
        return 0
    out = report(data, [run_item(item) for item in items])
    if args.json:
        print(json.dumps(out, indent=1, default=str))
        return 0
    s = out["summary"]
    print(f"{s['items']} items: {s['reviewed']} reviewed, {s['unreviewed']} unreviewed")
    print(s.get("note") or "  ".join(f"{k}={v}" for k, v in s.items() if k.startswith("mean_")))
    for r in out["items"]:
        mark = "unreviewed" if r["score"] is None else "  ".join(f"{k}={v}" for k, v in r["score"].items())
        print(f"\n{r['id']}  ({r['results']} found in {r['seconds']}s)  {mark}")
        for f in r["top"][:5]:
            print(f"   {f['rank']:2d}. {str(f['title'])[:70]:70s} {f['citation'] or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
