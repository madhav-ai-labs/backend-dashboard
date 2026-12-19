"""Measure Madhav's reading of a document against a careful reader's.

    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.extraction_benchmark           # rules only, no model
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.extraction_benchmark --model   # and the model pass
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.extraction_benchmark --json    # the same, as JSON
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.extraction_benchmark --list    # the papers, reading nothing

Reads `compliance/extraction_benchmark.json`: papers with known contents, and
what a reader would record from each. For every paper it builds the passages a
document would produce and runs the real readers over them —
`extraction.rule_candidates` for the rule pass, `extraction.read_passages` for
the model pass — then compares what came back with the labels.

**It writes nothing and touches no matter.** There is no database, no job, no
`engine.submit`: the readers hand back candidates and this compares them. That
is the same shape `research_benchmark.py` uses, and for the same reason — the
thing being measured must not be able to change the thing measuring it.

Two halves, and the difference between them is the point of the whole script.

**The rule pass is deterministic.** Exact patterns, no model, the same answer
every run. So its figures are a regression test: a drop is a change in the
code, never weather. It runs with nothing installed and no Ollama.

**The model pass is not.** A local model gives a different subset each run, so
its figures are *reported* against a floor rather than asserted. This is what
`casespace_journey_check` got wrong: it put model yield inside equality
assertions, so it failed a different subset each run and no failure could be
read as a regression — and it passed with Ollama *down*, because the canned
path is deterministic. A suite greener on a worse environment is not reporting
on the product.

⛔ **No figure from here may reach a lawyer's screen.** "Nothing in the overview
is a score" and "relevance is an ordering, never a score" are standing
invariants of this product. This is an instrument for whoever is building the
extractor, and the screens go on saying `rule`, `model` and `User-confirmed` in
words, as they already do.

⚠️ **What it does not measure**: whether a value is legally right, and whether
real court papers read as cleanly as these synthetic ones. `reviewed` on each
paper says whether a lawyer has confirmed the labels are what they would have
recorded; nothing here is weighted by it, because the labels are statements
about what a paper *says*, which is checkable by reading the paper printed
beside them — unlike `research_benchmark.json`'s expected citations, which need
a lawyer and where 0 of 10 items are reviewed, so that benchmark scores nothing
at all today.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from Backend.casespace import entities, extraction, fields
from Backend.casespace.context import ContextPack

BENCHMARK = Path(__file__).resolve().parents[1] / "compliance" / "extraction_benchmark.json"

#: The matter id every pack here carries. **0 on purpose, and asserted before
#: the matter-content marker is cleared** — see `report`'s `generate`. Change
#: this to a real matter's id and the model pass stops rather than running.
PACK_MATTER_ID = 0

#: Spellings that name the same Act. Declared here rather than imported from
#: `extraction._ACT_NAMES` on purpose: comparing the extractor's output against
#: the extractor's own table would hide a wrong entry in that table.
SAME_ACT = (
    ("ipc", "i.p.c", "i.p.c.", "indian penal code"),
    ("crpc", "cr.p.c", "cr.p.c.", "cr.pc", "code of criminal procedure"),
    ("bns", "bharatiya nyaya sanhita"),
    ("bnss", "bharatiya nagarik suraksha sanhita"),
    ("bsa", "bharatiya sakshya adhiniyam"),
    ("ni act", "n.i. act", "negotiable instruments act"),
)
_SECTION = re.compile(r"section\s+(\d{1,4}[a-z]{0,2}(?:\(\d+\))?)\s*(?:of\s+(?:the\s+)?)?(.*)$", re.I)
_WS = re.compile(r"\s+")


def load(path: Path = BENCHMARK) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _fold(value: Any) -> str:
    return _WS.sub(" ", re.sub(r"[^a-z0-9()/. ]+", " ", str(value or "").casefold())).strip()


def _act_key(name: str) -> str:
    folded = _fold(name).rstrip(".")
    for group in SAME_ACT:
        if folded in group:
            return group[0]
    return folded


def same_value(key: str, want: str, got: str) -> bool:
    """Do these two mean the same thing for this field?

    Three kinds of sameness, because three kinds of value: a provision is a
    section number plus an Act however either is spelled; a date is a date
    whatever its format; everything else is its words, folded.
    """
    if key == "provisions":
        a, b = _SECTION.match(str(want).strip()), _SECTION.match(str(got).strip())
        if a and b:
            return a[1].casefold() == b[1].casefold() and _act_key(a[2]) == _act_key(b[2])
    # `fields.get` raises on an unknown key, and `people` compares by role
    # rather than by field, so read the registry directly and tolerate a miss.
    kind = getattr(fields.REGISTRY.get(key), "type", None)
    if kind == "date":
        one, two = fields.parse_date(str(want)), fields.parse_date(str(got))
        if one and two:
            return one == two
    if kind == "time":
        one, two = fields.parse_time(str(want)), fields.parse_time(str(got))
        if one and two:
            return one == two
    w, g = _fold(want), _fold(got)
    # A summary ("framing of charge") is right if the reader's words are in it:
    # the extractor keeps the passage's sentence, which is longer by design.
    return bool(w) and (w == g or w in g)


def passages_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The passages this paper would produce. One passage: these are short, and
    the rule reader only looks for a court in the first, which is the real
    behaviour being measured."""
    return [{
        "label": "D1",
        "document_uid": doc["id"],
        "document_id": 1,
        "title": doc["title"],
        "document_type": doc.get("document_type"),
        "page": 1,
        "chunk_index": 0,
        "text": doc["text"],
    }]


def pack_of(doc: dict[str, Any]) -> ContextPack:
    """A context pack with no matter behind it."""
    return ContextPack(
        matter_id=0, matter_uid="extraction-benchmark", task="extract", local_only=True,
        classification="internal", matter={}, passages=passages_of(doc),
    )


def _score(expected: list[dict], found: list[tuple[str, str]]) -> dict[str, Any]:
    """Compare one paper's labels for one reader with what that reader returned."""
    hits, misses = [], []
    taken: set[int] = set()
    for want in expected:
        key, value = want["key"], want["value"]
        at = next((i for i, (k, v) in enumerate(found)
                   if i not in taken and k == key and same_value(key, value, v)), None)
        if at is None:
            misses.append({"key": key, "value": value})
        else:
            taken.add(at)
            hits.append({"key": key, "value": value, "read_as": found[at][1]})
    extra = [{"key": k, "value": v} for i, (k, v) in enumerate(found) if i not in taken]
    return {"hits": hits, "misses": misses, "extra": extra}


def _violations(doc: dict[str, Any], found: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """Values this paper says must not be read. A `must_not` with no value
    forbids the field itself; one with a value forbids that reading of it."""
    out = []
    for rule in doc.get("must_not") or []:
        for key, value in found:
            if key != rule["key"]:
                continue
            if "value" not in rule or same_value(key, rule["value"], value):
                out.append({"key": key, "read": value, "why": rule.get("why", "")})
    return out


def run_rules(doc: dict[str, Any]) -> list[tuple[str, str]]:
    return [(c.field_key, str(c.value)) for c in extraction.rule_candidates(passages_of(doc))]


def run_model(doc: dict[str, Any], generate, *, covered: frozenset[str] = frozenset()) -> dict[str, Any]:
    """⚠️ `covered` is not optional in spirit. The real pipeline passes
    `facts.read_by_rule(...)` here (`casespace/reading.py:163`), which is what
    leaves a field the rule already read to the rule — "so two spellings of one
    court do not become a conflict". Run without it and the model's own
    `HIGH COURT OF DELHI AT NEW DELHI` comes back beside the rule's
    `High Court of Delhi`, and the benchmark reports a duplicate the product
    would never have recorded. The first run of this script did exactly that."""
    got = extraction.read_passages(pack_of(doc), generate, model_name="benchmark", covered=covered)
    # ⚠️ **A person reaches the matter by two paths, and counting only one
    # reports a miss the product would not have.** `reading._people_from`
    # turns a detail that names a party into a person — "the accused, the
    # complainant" — through `entities.FIELD_ROLES`. So a model that answered
    # `FIELD complainant | VALUE Suresh Mehta` instead of a `PERSON` line still
    # puts Suresh Mehta in the matter as a complainant. Scoring the PERSON
    # lines alone reported 0 of 2 on two papers whose people were all read.
    # `FIELD_ROLES` is imported rather than copied: this is about which path
    # records a person, not about the ground truth being checked.
    people = [(p["name"], p["role"]) for p in got["people"]]
    people += [(str(c.value), entities.FIELD_ROLES[c.field_key])
               for c in got["candidates"] if c.field_key in entities.FIELD_ROLES]
    return {
        "fields": [(c.field_key, str(c.value)) for c in got["candidates"]],
        "people": people,
        "events": [(e["date"], e.get("what", "")) for e in got["events"]],
        "dropped": got["dropped"],
    }


def _rate(hits: int, total: int) -> str:
    return "—" if not total else f"{hits}/{total} ({100.0 * hits / total:.0f}%)"


def report(data: dict[str, Any], *, with_model: bool) -> dict[str, Any]:
    generate = None
    if with_model:
        from Backend.llm import governance
        from Backend.llm.adapter import generate_background_completion

        def generate(prompt: str) -> str:  # noqa: F811
            """Ask the local model, and clear the out-of-job matter marker first.

            ⚠️ **Why that is allowed here and nowhere casual.**
            `ContextPack.render()` marks the thread as carrying a matter's
            content, and outside a job `adapter._routes` then refuses with "A
            matter's content is sent to a model only inside a job." That guard
            is right: it stops a script rendering a real matter into a prompt
            that nothing authorized and nothing would record.

            **These packs hold no matter's content.** `matter_id` is 0 and the
            passages are the synthetic papers in this file, so there is no
            tenant data to leak and no job that should have existed. The
            assertion below is what keeps that true: hand this a pack with a
            real matter id and it stops rather than clearing the marker.

            `governance.clear_matter_marker()` is the sanctioned way to do it —
            `casespace_context_check` and three other suites already use it.
            """
            if PACK_MATTER_ID != 0:
                raise SystemExit("This benchmark runs on synthetic papers only; it will not clear a real "
                                 "matter's content marker.")
            governance.clear_matter_marker()
            # Highest priority: a benchmark that yielded mid-generation would
            # report the model as having found nothing.
            return generate_background_completion(prompt, style=extraction.STYLE, priority=0, max_tokens=700)

    out: dict[str, Any] = {"papers": [], "rule": {"hits": 0, "total": 0}, "model": {"hits": 0, "total": 0},
                           "violations": [], "reviewed": 0, "papers_total": len(data["documents"])}
    for doc in data["documents"]:
        want_rule = [f for f in doc["expect"]["fields"] if f.get("reader") == "rule"]
        want_model = [f for f in doc["expect"]["fields"] if f.get("reader") == "model"]
        rules = run_rules(doc)
        entry: dict[str, Any] = {"id": doc["id"], "title": doc["title"],
                                 "reviewed": bool(doc.get("reviewed")),
                                 "rule": _score(want_rule, rules)}
        out["rule"]["hits"] += len(entry["rule"]["hits"])
        out["rule"]["total"] += len(want_rule)
        found = list(rules)
        if doc.get("reviewed"):
            out["reviewed"] += 1

        if with_model:
            got = run_model(doc, generate, covered=frozenset(k for k, _ in rules))
            entry["model"] = _score(want_model, got["fields"])
            entry["people"] = _score(
                [{"key": p["role"], "value": p["name"]} for p in doc["expect"]["people"]],
                [(role, name) for name, role in got["people"]])
            entry["dropped"] = got["dropped"]
            out["model"]["hits"] += len(entry["model"]["hits"])
            out["model"]["total"] += len(want_model)
            found += got["fields"]
        elif want_model:
            entry["model"] = {"skipped": len(want_model)}

        bad = _violations(doc, found)
        if bad:
            entry["violations"] = bad
            out["violations"].extend({"paper": doc["id"], **b} for b in bad)
        out["papers"].append(entry)
    return out


def _print(data: dict[str, Any], result: dict[str, Any], *, with_model: bool) -> None:
    print("Reading a document: what a reader would record, and what Madhav read\n")
    for paper in result["papers"]:
        print(f"  {paper['title']}")
        r = paper["rule"]
        print(f"    by rule    {_rate(len(r['hits']), len(r['hits']) + len(r['misses']))}")
        for miss in r["misses"]:
            print(f"        MISSED  {miss['key']} = {miss['value']!r}")
        for extra in r["extra"]:
            print(f"        extra   {extra['key']} = {extra['value']!r}")
        m = paper.get("model")
        if m and "skipped" in m:
            n = m["skipped"]
            print(f"    by model   not run ({n} label{'' if n == 1 else 's'}) — pass --model")
        elif m:
            print(f"    by model   {_rate(len(m['hits']), len(m['hits']) + len(m['misses']))}")
            for miss in m["misses"]:
                print(f"        MISSED  {miss['key']} = {miss['value']!r}")
            for extra in m["extra"]:
                print(f"        extra   {extra['key']} = {extra['value']!r}")
            p = paper.get("people") or {}
            if p:
                print(f"    people     {_rate(len(p['hits']), len(p['hits']) + len(p['misses']))}")
                for miss in p["misses"]:
                    print(f"        MISSED  {miss['value']!r} as {miss['key']}")
                # Printed because a name read in the WRONG role and a name not
                # read at all are different failures with the same miss line,
                # and only this tells them apart.
                for extra in p["extra"]:
                    print(f"        read    {extra['value']!r} as {extra['key']}")
            # Why the reader refused a line. This is the most useful thing in
            # the report: `not_stated` means the value was not in the passage,
            # `no_cue` that its sentence did not name the field, `quote_absent`
            # that the model invented its evidence.
            reasons: dict[str, int] = {}
            for drop in paper.get("dropped") or []:
                mark = f"{drop.get('field')}:{drop.get('reason')}"
                reasons[mark] = reasons.get(mark, 0) + 1
            if reasons:
                print(f"    refused    {', '.join(f'{k} x{v}' if v > 1 else k for k, v in sorted(reasons.items()))}")
        for bad in paper.get("violations") or []:
            print(f"    ⛔ READ WHAT IT MUST NOT: {bad['key']} = {bad['read']!r}")
            print(f"       {bad['why']}")
        print()

    print("Totals")
    print(f"  by rule    {_rate(result['rule']['hits'], result['rule']['total'])}   "
          f"deterministic — a drop here is a code change")
    if with_model:
        print(f"  by model   {_rate(result['model']['hits'], result['model']['total'])}   "
              f"a local model gives a different subset each run; read this as a floor, not a score")
    else:
        print("  by model   not run — pass --model with Ollama up")
    bad = len(result["violations"])
    print(f"  must-not   {bad} violation{'' if bad == 1 else 's'}")
    print(f"  reviewed   {result['reviewed']} of {result['papers_total']} papers carry a lawyer's sign-off")
    if not result["reviewed"]:
        print("             The labels are a reading of synthetic papers, not a lawyer's review of real ones.")
        print("             So this measures the extractor against a careful reader, which is what it claims.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Measure extraction against labelled papers. Writes nothing.")
    ap.add_argument("--model", action="store_true", help="also run the model pass (needs Ollama)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--list", action="store_true", help="list the papers and their labels, reading nothing")
    args = ap.parse_args(argv)

    data = load()
    if args.list:
        for doc in data["documents"]:
            labels = doc["expect"]["fields"]
            print(f"  {doc['id']:22} {len(labels):2} field label(s), "
                  f"{len(doc['expect']['people'])} people, {len(doc['expect']['events'])} event(s), "
                  f"{len(doc.get('must_not') or [])} must-not")
        return 0

    result = report(data, with_model=args.model)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print(data, result, with_model=args.model)
    # A must-not violation is a failure whatever the rates say: it is the
    # extractor recording something the paper does not state.
    return 1 if result["violations"] else 0


if __name__ == "__main__":
    sys.exit(main())
