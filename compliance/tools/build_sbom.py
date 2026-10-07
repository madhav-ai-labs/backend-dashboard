"""Write the software bill of materials for both repositories.

    python Backend/compliance/tools/build_sbom.py          # write the files
    python Backend/compliance/tools/build_sbom.py --check  # exit 1 if they are out of date

Three outputs, all generated — never edited by hand:

    Backend/requirements.lock                  exact versions of every Python package installed
    Backend/compliance/sbom/backend.cdx.json   CycloneDX 1.5: name, version, licence, purl
    Backend/compliance/sbom/frontend.cdx.json  the same, from Frontend/package-lock.json
    Backend/compliance/sbom/LICENCES.md        packages by licence, with the ones to look at first

**Python** is read from the interpreter this is run with, so run it with the
project's own (`Backend/.venv/Scripts/python.exe`): the result is what is
actually installed and tested, including transitive packages, which
`requirements.txt` (minimum versions of direct dependencies) does not say.

**JavaScript** is read from the lock file, so it needs no network and no
`node_modules`: the lock already names every package, its version and its
integrity hash.

A licence is reported as the package declares it. That is an inventory, not a
legal review: the `LICENCES.md` list of copyleft and unknown licences is where
a review starts, not what one concludes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from importlib import metadata
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
WORKSPACE = BACKEND.parent
OUT = BACKEND / "compliance" / "sbom"
LOCK = BACKEND / "requirements.lock"

#: Licence families that carry conditions worth a person's attention before
#: shipping. Matching is on the declared text, so it over-reports on purpose.
REVIEW_FIRST = re.compile(r"(?i)\b(?:A?GPL|LGPL|SSPL|EUPL|MPL|CDDL|EPL|CC-BY-(?:NC|SA)|Commons Clause|proprietary)\b")
UNKNOWN = "UNKNOWN"


def _python_licence(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    expression = (meta.get("License-Expression") or "").strip()
    if expression:
        return expression
    classifiers = [c.split("::")[-1].strip() for c in (meta.get_all("Classifier") or [])
                   if c.startswith("License ::") and not c.rstrip().endswith("OSI Approved")]
    if classifiers:
        return " OR ".join(sorted(set(classifiers)))
    declared = (meta.get("License") or "").strip()
    # Some packages put the whole licence text in this field.
    return declared.splitlines()[0][:80] if declared and len(declared) < 200 else (UNKNOWN if not declared else
                                                                                   declared.splitlines()[0][:80])


def python_components() -> list[dict]:
    seen: dict[str, dict] = {}
    for dist in metadata.distributions():
        name = (dist.metadata.get("Name") or "").strip()
        if not name:
            continue
        key = re.sub(r"[-_.]+", "-", name).lower()
        seen[key] = {"type": "library", "name": name, "version": dist.version,
                     "purl": f"pkg:pypi/{key}@{dist.version}",
                     "licenses": [{"license": {"name": _python_licence(dist)}}]}
    return [seen[k] for k in sorted(seen)]


def _javascript_licence(path: str, info: dict) -> str:
    """The lock file's licence, or the installed package's own if the lock has none.

    npm does not always copy `license` into the lock. Where `node_modules` is
    present the package's own manifest says; where it is not, the answer is
    UNKNOWN rather than a guess.
    """
    declared = info.get("license")
    if not declared:
        manifest = WORKSPACE / "Frontend" / path / "package.json"
        try:
            declared = json.loads(manifest.read_text(encoding="utf-8")).get("license")
        except (OSError, ValueError):
            declared = None
    if isinstance(declared, dict):
        declared = declared.get("type")
    return str(declared) if declared else UNKNOWN


def javascript_components() -> list[dict]:
    lock = json.loads((WORKSPACE / "Frontend" / "package-lock.json").read_text(encoding="utf-8"))
    seen: dict[str, dict] = {}
    for path, info in (lock.get("packages") or {}).items():
        if not path or "node_modules/" not in path or info.get("link"):
            continue
        name = info.get("name") or path.rsplit("node_modules/", 1)[1]
        version = info.get("version")
        if not version:
            continue
        component = {"type": "library", "name": name, "version": version,
                     "purl": f"pkg:npm/{name.replace('@', '%40', 1) if name.startswith('@') else name}@{version}",
                     "licenses": [{"license": {"name": _javascript_licence(path, info)}}],
                     "scope": "optional" if info.get("dev") else "required"}
        if info.get("integrity"):
            algorithm, _, digest = info["integrity"].partition("-")
            component["hashes"] = [{"alg": algorithm.upper().replace("SHA", "SHA-"), "content": digest}]
        seen[f"{name}@{version}"] = component
    return [seen[k] for k in sorted(seen)]


def bom(name: str, components: list[dict]) -> str:
    # No timestamp and no random serial: the same inputs give the same file,
    # so a diff of this file is a diff of the dependencies and nothing else.
    document = {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
                "metadata": {"component": {"type": "application", "name": name}},
                "components": components}
    return json.dumps(document, indent=1, ensure_ascii=False) + "\n"


def lock_text(components: list[dict]) -> str:
    lines = ["# Generated by compliance/tools/build_sbom.py from the project's virtual environment.",
             "# Exact versions of everything installed, direct and transitive. Do not edit by hand.",
             "# Install with:  pip install -r requirements.lock"]
    lines += [f"{c['name']}=={c['version']}" for c in components]
    return "\n".join(lines) + "\n"


def licences_text(backend: list[dict], frontend: list[dict]) -> str:
    def name(component: dict) -> str:
        return component["licenses"][0]["license"]["name"]

    out = ["# Dependency licences", "",
           "Generated by `compliance/tools/build_sbom.py`. An inventory of what each package declares, not a",
           "legal review. The first section is where a review should start.", ""]
    for title, components in (("Backend (Python)", backend), ("Frontend (JavaScript)", frontend)):
        flagged = sorted((c for c in components if REVIEW_FIRST.search(name(c)) or name(c) == UNKNOWN),
                         key=lambda c: c["name"].lower())
        out += [f"## {title}", "", f"{len(components)} packages.", "", "### To look at first", ""]
        if flagged:
            out += ["| Package | Version | Declared licence |", "|---|---|---|"]
            out += [f"| {c['name']} | {c['version']} | {name(c)} |" for c in flagged]
        else:
            out.append("None: every package declares a permissive licence.")
        counts: dict[str, int] = {}
        for component in components:
            counts[name(component)] = counts.get(name(component), 0) + 1
        out += ["", "### By licence", "", "| Declared licence | Packages |", "|---|---|"]
        out += [f"| {licence} | {count} |" for licence, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        out.append("")
    return "\n".join(out)


def outputs() -> dict[Path, str]:
    backend, frontend = python_components(), javascript_components()
    return {
        LOCK: lock_text(backend),
        OUT / "backend.cdx.json": bom("madhav-ai-backend", backend),
        OUT / "frontend.cdx.json": bom("madhav-ai-frontend", frontend),
        OUT / "LICENCES.md": licences_text(backend, frontend),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if the files on disk are out of date")
    args = parser.parse_args()
    stale = []
    for path, text in outputs().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        stale.append(path.relative_to(WORKSPACE).as_posix())
        if not args.check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    if args.check:
        print("up to date" if not stale else "out of date: " + ", ".join(stale))
        return 1 if stale else 0
    print("written: " + (", ".join(stale) if stale else "nothing changed"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
