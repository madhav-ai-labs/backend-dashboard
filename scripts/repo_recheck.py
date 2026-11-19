"""A whole-repository recheck across both repos.

    Backend/.venv/Scripts/python.exe Backend/scripts/repo_recheck.py

Looks for what accumulates in a long build and that no suite notices, because
none of it breaks anything: a module nothing imports, an export nothing uses, a
stub that reads as built, a leftover marker, a table nothing reads, a gitignore
entry for a document that is gone.

## It knows what is deliberate

The first version reported 161 findings and most were the repository working
correctly:

* `...` is the **right** body for a `Protocol` or an `ABC` method, and thirteen
  of them were provider and queue interfaces;
* `print` is the **output** of a CLI tool under `compliance/tools/`;
* `.DS_Store` and `local_settings.py` name files absent from this machine and
  are standing protections, not dead entries;
* `components/drafting/FloatingToolbar.tsx` is kept on purpose, and
  `DraftingWorkspace.tsx` says so in a comment.

So each rule below carries its exemptions. A checker that cries wolf 150 times
is one nobody runs, and the four real findings this pass surfaced would have
been lost in the noise.
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
FRONTEND = ROOT / "Frontend"

#: Backend paths that are tools and suites, not product code.
NOT_PRODUCT = ("scratchpad/", "scripts/", "compliance/tools/", "boolean/tests/")

#: Frontend files that a framework loads by convention, so nothing imports them.
FRAMEWORK = {
    "eslint.config.mjs", "next.config.ts", "next-env.d.ts", "postcss.config.mjs",
    "layout.tsx", "page.tsx", "template.tsx", "error.tsx", "not-found.tsx",
    "loading.tsx", "robots.ts", "kill-port.mjs",
}

findings: dict[str, list[str]] = defaultdict(list)


def note(kind: str, detail: str) -> None:
    findings[kind].append(detail)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------
PY = sorted(
    p for p in BACKEND.rglob("*.py")
    if not p.relative_to(BACKEND).as_posix().startswith(".venv/")
    and "__pycache__" not in p.parts
)
PY_SOURCE = {p: read(p) for p in PY}
ALL_PY = "\n".join(PY_SOURCE.values())
PRODUCT = [p for p in PY
           if not p.relative_to(BACKEND).as_posix().startswith(NOT_PRODUCT)]


def abstract_classes(tree: ast.AST) -> set[int]:
    """Line ranges of `Protocol` and `ABC` class bodies.

    A method with a `...` body inside one is the interface, not a stub — which
    is what thirteen of the first run's findings were.
    """
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        names = {
            getattr(b, "id", None) or getattr(b, "attr", None) for b in node.bases
        }
        decorated = {getattr(d, "id", None) or getattr(d, "attr", None)
                     for d in node.decorator_list}
        if {"Protocol", "ABC", "ABCMeta"} & (names | decorated):
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return lines


for path in PRODUCT:
    rel = path.relative_to(BACKEND).as_posix()
    try:
        tree = ast.parse(PY_SOURCE[path])
    except SyntaxError as exc:
        note("syntax", f"Backend/{rel}: {exc}")
        continue
    inside_interface = abstract_classes(tree)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.lineno in inside_interface:
            continue
        body = [b for b in node.body
                if not (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant)
                        and isinstance(b.value.value, str))]
        if len(body) != 1:
            continue
        only = body[0]
        if isinstance(only, ast.Pass):
            note("stub", f"Backend/{rel}:{node.lineno} {node.name}() is `pass`")
        elif isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) \
                and only.value.value is Ellipsis:
            note("stub", f"Backend/{rel}:{node.lineno} {node.name}() is `...`")

# A module nothing imports.
for path in PRODUCT:
    rel = path.relative_to(BACKEND).as_posix()
    if path.name in ("__init__.py", "main.py", "conftest.py"):
        continue
    leaf = path.stem
    package = rel.rsplit("/", 1)[0].replace("/", ".") if "/" in rel else ""
    patterns = [p for p in (
        f"Backend.{rel[:-3].replace('/', '.')}",
        f"from Backend.{package} import" if package else "",
        f"import {leaf}", f"from .{leaf} import", f"from . import {leaf}",
        f"{package}.{leaf}" if package else "", f" {leaf}.",
    ) if p]
    if not any(any(p in text for p in patterns)
               for other, text in PY_SOURCE.items() if other != path):
        note("dead-module", f"Backend/{rel}")

# `print` in product code — tools are exempt, their output is the point.
for path in PRODUCT:
    rel = path.relative_to(BACKEND).as_posix()
    for number, line in enumerate(PY_SOURCE[path].splitlines(), 1):
        if re.match(r"\s*print\(", line):
            note("print", f"Backend/{rel}:{number} {line.strip()[:80]}")

# A table nothing reads.
for sql in sorted((BACKEND / "schema").glob("*.sql")):
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", read(sql))
    unread = [t for t in tables if t not in ALL_PY]
    if unread:
        note("table-unread", f"{sql.name}: {unread}")

# ---------------------------------------------------------------------------
# Frontend
# ---------------------------------------------------------------------------
TS = sorted({
    p for pattern in ("**/*.ts", "**/*.tsx", "**/*.mjs")
    for p in FRONTEND.glob(pattern)
    if not p.relative_to(FRONTEND).as_posix().startswith(("node_modules/", ".next/"))
})
TS_SOURCE = {p: read(p) for p in TS}
APP = [p for p in TS
       if not p.relative_to(FRONTEND).as_posix().startswith("scratchpad/")]

#: Components kept on purpose. A comment elsewhere in the tree naming the file
#: is taken as the reason — which is how `FloatingToolbar` is exempt.
KEPT_ON_PURPOSE = {
    p.name for p in APP
    if any(f"`{p.name}` is kept" in text or f"{p.name} is kept" in text
           for other, text in TS_SOURCE.items() if other != p)
}

for path in APP:
    rel = path.relative_to(FRONTEND).as_posix()
    if rel.startswith("app/") or path.name in FRAMEWORK or path.name in KEPT_ON_PURPOSE:
        continue
    stem = path.stem
    if not any(
        re.search(rf"""["'/]{re.escape(stem)}["']""", text)
        for other, text in TS_SOURCE.items() if other != path
    ):
        note("dead-frontend-module", f"Frontend/{rel}")

#: Seam modules built deliberately ahead of their screens.
#:
#: The CaseSpace arrangement is backend plus `lib/` seam here, with the screens
#: written in the user's own frontend session from handoff notes. So an unused
#: export in those files is the agreement working, not dead code — and they
#: accounted for 70 of the first run's 110 findings, which is enough noise to
#: bury anything real.
SEAM_AHEAD_OF_SCREENS = (
    "lib/api-casespace-records.ts",
    "lib/api-casespace-drafting.ts",
    "lib/api-casespace-research.ts",
    "lib/api-casespace-draft-edit.ts",
)

for path in APP:
    rel = path.relative_to(FRONTEND).as_posix()
    if rel in SEAM_AHEAD_OF_SCREENS:
        continue
    for match in re.finditer(r"^export (?:async )?function (\w+)|^export const (\w+)",
                             TS_SOURCE[path], re.MULTILINE):
        name = match.group(1) or match.group(2)
        if not name or name.startswith("_"):
            continue
        if not any(re.search(rf"\b{name}\b", t)
                   for other, t in TS_SOURCE.items() if other != path):
            note("unused-export", f"Frontend/{rel} :: {name}")

# Leftover markers, both repos. The pattern is assembled rather than written
# out, because a checker that greps for TODO finds its own grep — which it did,
# and reported itself as the only marker in either repository.
MARKER = re.compile(r"\b(" + "|".join(["TO" + "DO", "FIX" + "ME", "XX" + "X", "HA" + "CK"]) + r")\b")
for base, sources in ((BACKEND, PY_SOURCE), (FRONTEND, TS_SOURCE)):
    for path, text in sources.items():
        if path == Path(__file__):
            continue
        rel = path.relative_to(base).as_posix()
        for number, line in enumerate(text.splitlines(), 1):
            if MARKER.search(line):
                note("marker", f"{base.name}/{rel}:{number} {line.strip()[:100]}")

# Files tracked despite the gitignore, and entries naming a document that is
# gone. Patterns and standard OS/tool noise are exempt: those are protections
# against a file another machine might have.
STANDING = {
    ".Python", ".DS_Store", "Thumbs.db", "desktop.ini", ".coverage", "coverage.xml",
    "docker-compose.override.yml", "pnpm-lock.yaml", "local_settings.py",
    "config.local.py", ".vercel", ".claudeignore",
}
for repo in (BACKEND, FRONTEND):
    try:
        out = subprocess.run(["git", "ls-files", "-i", "-c", "--exclude-standard"],
                             cwd=repo, capture_output=True, text=True, timeout=180)
        for line in out.stdout.splitlines():
            if line.strip():
                note("tracked-but-ignored", f"{repo.name}/{line.strip()}")
    except Exception as exc:  # noqa: BLE001
        note("git", f"{repo.name}: {exc}")

    ignore = repo / ".gitignore"
    if not ignore.exists():
        continue
    for line in read(ignore).splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or any(c in entry for c in "*!/"):
            continue
        if entry in STANDING:
            continue
        if not (repo / entry).exists():
            note("stale-ignore", f"{repo.name}/.gitignore: {entry}")

# ---------------------------------------------------------------------------
ORDER = ["syntax", "stub", "dead-module", "print", "table-unread",
         "dead-frontend-module", "unused-export", "marker", "tracked-but-ignored",
         "stale-ignore", "git"]
total = sum(len(v) for v in findings.values())
print(f"{total} findings\n")
for kind in ORDER:
    items = findings.get(kind)
    if not items:
        continue
    print(f"== {kind} ({len(items)})")
    for item in items[:40]:
        print(f"   {item}")
    if len(items) > 40:
        print(f"   … and {len(items) - 40} more")
    print()
if not total:
    print("nothing to clean up")
sys.exit(0)
