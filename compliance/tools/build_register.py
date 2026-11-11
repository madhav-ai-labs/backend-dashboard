"""Build the control register from the risk register and this folder's rules.

    python Backend/compliance/tools/build_register.py           # write controls.json and CONTROL_REGISTER.md
    python Backend/compliance/tools/build_register.py --check   # exit 1 if they are out of date or inconsistent

The risk register (`Madhav_AI_India_Software_Legal_Regulatory_Penalty_Risk_Register.md`,
in the workspace root) lists what could go wrong. Section 56 of it says each
item must be classified against what the product actually does. This turns
that instruction into a file that cannot quietly fall behind:

* **every control id in the register gets exactly one entry** — a section
  default from `rules.json`, replaced field by field by `overrides.json`;
* each entry says how it is classified, what state it is in, where the control
  is in the code, which check suite proves it, who owns it, and one sentence of
  what is and is not done;
* the generator refuses to write if an id has no rule, if an override names an
  id the register does not have, if a state or classification is not one of the
  allowed words, or if a section that needs a per-control answer is missing one.

`Backend/scratchpad/compliance_check.py` then checks the other half: that every
file an entry points at exists.

If the register file is not in the workspace root, the rows are rebuilt from the
extraction `controls.json` keeps of it, so the tool still runs and the register
can still be regenerated. That build is **not** a verified one: it is only as
accurate as the last run that saw the file, and a change to the register since
then cannot have been noticed. The generated document says so in its header,
and `compliance_check.py` passes only while it does.

Two vocabularies, both fixed:

    classification   APPLIES NOW | CONDITIONAL | NOT CURRENTLY APPLICABLE |
                     DRAFT-WATCH | CONTRACTUAL | BEST-PRACTICE
                     (the register's own six, section 56)
    state            implemented | partial | gap | not_in_repo | not_applicable

The classification is an engineering working assumption about whether the
product does the thing a control is about. It is not legal advice and does not
decide what the law requires; that is counsel's, and the register says so too.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
WORKSPACE = HERE.parents[1]
REGISTER = WORKSPACE / "Madhav_AI_India_Software_Legal_Regulatory_Penalty_Risk_Register.md"

CLASSIFICATIONS = ("APPLIES NOW", "CONDITIONAL", "NOT CURRENTLY APPLICABLE", "DRAFT-WATCH", "CONTRACTUAL",
                   "BEST-PRACTICE")
STATES = ("implemented", "partial", "gap", "not_in_repo", "not_applicable")
STATE_LABEL = {"implemented": "Implemented", "partial": "Partial", "gap": "Gap", "not_in_repo": "Not in these repos",
               "not_applicable": "Not applicable"}
#: A section default that only says "look at the override" must be overridden for every id.
PLACEHOLDER = "See the override for this row."

_HEADING = re.compile(r"^###\s+([A-Z]{1,8}-\d{2,4})\b(?:\s+[—–-]\s+(.*))?$")
_TABLE_ROW = re.compile(r"^\|\s*(EX-\d{3})\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|")


def parse_register(text: str) -> list[dict]:
    """Every control in the register: id, section, and what it says."""
    lines = text.splitlines()
    controls: list[dict] = []
    section = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("## ") or line.startswith("# "):
            section = line.lstrip("# ").strip()
        row = _TABLE_ROW.match(line)
        if row:
            controls.append({"id": row.group(1), "section": section, "title": row.group(2).strip(),
                             "text": f"{row.group(3).strip()} ({row.group(4).strip()})"})
        heading = _HEADING.match(line)
        if heading:
            body: list[str] = []
            cursor = index + 1
            while cursor < len(lines) and not lines[cursor].startswith("#") and not lines[cursor].startswith("---"):
                if lines[cursor].strip():
                    body.append(lines[cursor].strip())
                cursor += 1
            controls.append({"id": heading.group(1), "section": section, "title": (heading.group(2) or "").strip(),
                             "text": " ".join(body)})
            index = cursor
            continue
        index += 1
    return controls


def cached_extraction() -> tuple[list[dict], str] | None:
    """The register's rows as the last run that saw the file extracted them.

    Only the four fields `parse_register` produces are taken. The
    classification, state, owner, control and suite still come from
    `rules.json` and `overrides.json`, and every check in `merge` still runs, so
    this is a rebuild from a cached *source*, not a copy of a previous output.
    """
    path = HERE / "controls.json"
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    digest = document.get("register_sha256") or ""
    rows = [{"id": c["id"], "section": c["section"], "title": c["title"], "text": c["text"]}
            for c in document.get("controls") or [] if c.get("id")]
    return (rows, digest) if rows and digest else None


def merge(controls: list[dict], rules: dict, overrides: dict) -> tuple[list[dict], list[str]]:
    problems: list[str] = []
    known = {c["id"] for c in controls}
    duplicated = sorted({c["id"] for c in controls if sum(1 for o in controls if o["id"] == c["id"]) > 1})
    if duplicated:
        problems.append(f"ids that appear twice in the register: {duplicated}")
    for stray in sorted(set(overrides) - known):
        problems.append(f"override for {stray}, which the register does not have")
    out: list[dict] = []
    for control in controls:
        prefix = control["id"].split("-")[0]
        rule = rules.get(prefix)
        if rule is None:
            problems.append(f"{control['id']}: no rule for section prefix {prefix}")
            continue
        entry = {**rule, **overrides.get(control["id"], {})}
        if entry.get("note") == PLACEHOLDER:
            problems.append(f"{control['id']}: its section needs a per-control entry and it has none")
        if entry.get("classification") not in CLASSIFICATIONS:
            problems.append(f"{control['id']}: classification {entry.get('classification')!r} is not one of the six")
        if entry.get("state") not in STATES:
            problems.append(f"{control['id']}: state {entry.get('state')!r} is not one of {STATES}")
        if entry.get("state") == "implemented" and not entry.get("control"):
            problems.append(f"{control['id']}: implemented, but points at no control")
        if entry.get("state") in ("gap", "not_in_repo") and not entry.get("owner"):
            problems.append(f"{control['id']}: {entry.get('state')}, with no owner (use 'unassigned')")
        out.append({
            "id": control["id"], "section": control["section"], "title": control["title"], "text": control["text"],
            "classification": entry.get("classification"), "state": entry.get("state"),
            "owner": entry.get("owner") or "engineering", "control": list(entry.get("control") or []),
            "suite": list(entry.get("suite") or []), "note": entry.get("note") or "",
        })
    return out, problems


def _short(text: str, limit: int = 110) -> str:
    text = re.sub(r"\*\*Solution:\*\*.*$", "", text).strip()
    text = text.replace("|", "/")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _files(paths: list[str]) -> str:
    return "<br>".join(f"`{p.split('/', 1)[1] if '/' in p else p}`" for p in paths) or "—"


def render(entries: list[dict], digest: str, from_cache: bool = False) -> str:
    total = len(entries)
    by_state = {s: sum(1 for e in entries if e["state"] == s) for s in STATES}
    by_class = {c: sum(1 for e in entries if e["classification"] == c) for c in CLASSIFICATIONS}
    out = [
        "# Control register",
        "",
        "Generated by `compliance/tools/build_register.py` from the risk register, `rules.json` and",
        "`overrides.json`. Do not edit this file: change the rules or the overrides and run the tool.",
        "",
        f"Source: `Madhav_AI_India_Software_Legal_Regulatory_Penalty_Risk_Register.md`, SHA-256 `{digest[:16]}…`,",
        f"{total} controls.",
        "",
    ]
    if from_cache:
        out += [
            "> **The register file was not present when this was generated.** The rows below were rebuilt from",
            "> the extraction `controls.json` keeps of that SHA-256, so they are as accurate as the last run",
            "> that read the file, and a change to the register since then cannot have been noticed. This is",
            "> therefore not a verified build. Restore the file to the workspace root and run the tool again",
            "> to make it one.",
            "",
        ]
    out += [
        "**What this is.** One line for every control in the risk register: whether the product does the",
        "thing it is about, what state the control is in, where it lives in the code, and which check suite",
        "proves it. **What it is not:** legal advice. The classification is an engineering reading of what",
        "the product does today; whether and from when a law applies is counsel's to decide.",
        "",
        "## Summary",
        "",
        "| State | Controls | Meaning |",
        "|---|---|---|",
        f"| Implemented | {by_state['implemented']} | The control exists in the code, at the place named. |",
        f"| Partial | {by_state['partial']} | Part of it exists; the note says what does not. |",
        f"| Gap | {by_state['gap']} | It applies to the product as built, and nothing does it. |",
        f"| Not in these repos | {by_state['not_in_repo']} | It applies, but lives in infrastructure, a contract, "
        "a policy or another project. |",
        f"| Not applicable | {by_state['not_applicable']} | The feature it governs does not exist. The note says "
        "when it would. |",
        "",
        "| Classification (risk register, section 56) | Controls |",
        "|---|---|",
    ]
    out += [f"| {name} | {count} |" for name, count in by_class.items()]

    open_items = [e for e in entries if e["state"] == "gap"]
    out += ["", "## Gaps", "",
            "Controls that apply to the product as it is built today and that nothing implements.", "",
            "| ID | What it asks | Note | Owner |", "|---|---|---|---|"]
    out += [f"| {e['id']} | {_short(e['title'] or e['text'], 70)} | {e['note']} | {e['owner']} |" for e in open_items]

    unowned = [e for e in entries if e["owner"] == "unassigned" and e["state"] == "partial"]
    out += ["", "## Partly done, with nobody named for the rest", "",
            "| ID | What it asks | Note |", "|---|---|---|"]
    out += [f"| {e['id']} | {_short(e['title'] or e['text'], 70)} | {e['note']} |" for e in unowned]

    section = None
    for entry in entries:
        if entry["section"] != section:
            section = entry["section"]
            out += ["", f"## {section}", "",
                    "| ID | What it asks | Classification | State | Where | Checked by | Note |",
                    "|---|---|---|---|---|---|---|"]
        asks = _short((entry["title"] + ". " if entry["title"] else "") + entry["text"])
        out.append(f"| {entry['id']} | {asks} | {entry['classification']} | {STATE_LABEL[entry['state']]} | "
                   f"{_files(entry['control'])} | {_files(entry['suite'])} | {entry['note']} |")
    return "\n".join(out) + "\n"


def build(register_path: Path | None) -> tuple[dict[Path, str], list[str], bool]:
    """The generated files, the problems found, and whether the register file was read."""
    from_cache = register_path is None or not register_path.exists()
    if from_cache:
        cached = cached_extraction()
        if cached is None:
            return {}, [f"the register is not at {register_path} and controls.json holds no extraction "
                        f"to rebuild from"], True
        controls, digest = cached
    else:
        text = register_path.read_text(encoding="utf-8")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        controls = parse_register(text)
    rules = json.loads((HERE / "rules.json").read_text(encoding="utf-8"))["rules"]
    overrides = json.loads((HERE / "overrides.json").read_text(encoding="utf-8"))["overrides"]
    entries, problems = merge(controls, rules, overrides)
    document = {"_about": "Generated by tools/build_register.py. Do not edit.", "register_sha256": digest,
                "classifications": list(CLASSIFICATIONS), "states": list(STATES), "controls": entries}
    return {HERE / "controls.json": json.dumps(document, indent=1, ensure_ascii=False) + "\n",
            HERE / "CONTROL_REGISTER.md": render(entries, digest, from_cache)}, problems, from_cache


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if the outputs are stale or inconsistent")
    parser.add_argument("--register", type=Path, default=REGISTER, help="path to the risk register")
    args = parser.parse_args()
    if not args.register.exists():
        print(f"The risk register is not at {args.register}; rebuilding from the extraction in "
              f"controls.json. This is not a verified build - see the note the document now carries.")
    outputs, problems, from_cache = build(args.register)
    for problem in problems:
        print("  problem:", problem)
    if problems:
        print(f"{len(problems)} problem(s); nothing written.")
        return 1
    stale = [p.name for p, text in outputs.items() if not p.exists() or p.read_text(encoding="utf-8") != text]
    if args.check:
        print("up to date" if not stale else "out of date: " + ", ".join(stale))
        return 1 if stale else 0
    for path, text in outputs.items():
        path.write_text(text, encoding="utf-8", newline="\n")
    print("written: " + (", ".join(stale) if stale else "nothing changed"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
