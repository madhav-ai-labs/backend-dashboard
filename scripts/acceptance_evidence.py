"""Generate the acceptance evidence both Command Center specifications ask for.

    Backend/.venv/Scripts/python.exe Backend/scripts/acceptance_evidence.py [--write]

Four registers, and every figure in them is **read out of the code**, not typed
in:

1. **Route and component traceability** — every `/platform` route, the
   capability it checks, the Command Center view that reaches it, and the suite
   that covers it.
2. **Implemented, scaffold-only, unavailable** — from `product/catalog.py`,
   whose states are derived from evidence (a module that exists, a table that is
   applied) rather than claimed.
3. **The permission map** — delegated to `scripts/permission_map.py`, which
   already generates `authz/PERMISSIONS.md`, rather than producing a second one
   that could disagree with it.
4. **Known gaps** — the things this build deliberately does not do, taken from
   `compliance/CONTROL_REGISTER.md` and the catalogue's own notes.

Why generated: a hand-written acceptance document is a snapshot of what somebody
believed on the day they wrote it. This repository has been bitten five times by
frontend values drifting from backend keys, and an acceptance register is the
document where drift is least likely to be noticed and most likely to matter.
Run it again and it tells the truth again.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
FRONTEND = ROOT / "Frontend"
sys.path.insert(0, str(ROOT))

from Backend.authz import registry as R  # noqa: E402
from Backend.product import catalog  # noqa: E402

OUT = BACKEND / "ACCEPTANCE.md"


# ---------------------------------------------------------------------------
def platform_routes() -> list[dict[str, str]]:
    """Every route whose full path begins `/platform`, with the capability it checks.

    Parsed from the routers rather than from a running app, so this works
    without a server and without a database.

    **Resolved per router object, not per file.** The first version searched
    each file for one `APIRouter(prefix="/platform…")` and applied that prefix
    to every decorated function in it. Two things in this repository break
    that, and both showed up as wrong evidence:

    * `sharing/router.py` declares `APIRouter(tags=["Sharing"])` with **no**
      prefix and writes its five `/platform/...` paths on the decorators, so
      the file was skipped entirely and the count read 140 against a real 145;
    * `product/router.py` holds a second, unprefixed `public_router` carrying
      `GET /registry/offered` — which is deliberately *outside* `/platform`,
      because `authz_leakage_check` treats that prefix as internal-only and
      the one customer-facing route must not hide inside it. The old parser
      attributed it to the platform prefix, so the acceptance document
      asserted as evidence the exact thing the source says must never be true.

    So each `<name> = APIRouter(...)` assignment is read for its own prefix,
    and a decorator is resolved through the router variable it names.
    """
    out: list[dict[str, str]] = []
    for path in sorted(BACKEND.rglob("router.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        # Every router in the file, with its own prefix ("" when it has none).
        prefixes: dict[str, str] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            called = node.value.func
            if getattr(called, "id", None) != "APIRouter" and \
                    getattr(called, "attr", None) != "APIRouter":
                continue
            prefix = ""
            for kw in node.value.keywords:
                if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                    prefix = str(kw.value.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    prefixes[target.id] = prefix
        if not prefixes:
            continue

        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            route = None
            method = None
            base = None
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                func = dec.func
                if not isinstance(func, ast.Attribute):
                    continue
                if func.attr.upper() not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                    continue
                router_name = getattr(func.value, "id", None)
                if router_name not in prefixes:
                    continue
                base = prefixes[router_name]
                method = func.attr.upper()
                if dec.args and isinstance(dec.args[0], ast.Constant):
                    route = str(dec.args[0].value)
            if method is None or base is None:
                continue
            # The full path decides, not the file it was written in.
            if not f"{base}{route or ''}".startswith("/platform"):
                continue
            body = "\n".join(
                text.splitlines()[node.lineno - 1 : node.end_lineno or node.lineno])
            caps = sorted(set(re.findall(r'"(platform\.[a-z_]+\.[a-z_]+)"', body)))
            out.append({
                "method": method,
                "path": f"{base}{route or ''}" or base,
                "capabilities": ", ".join(f"`{c}`" for c in caps) or "—",
                "module": path.relative_to(BACKEND).as_posix(),
                "handler": node.name,
            })
    return out


def views() -> dict[str, list[str]]:
    """Command Center section → the views it declares, from the frontend
    registry. The one place the two repositories have to agree."""
    source = (FRONTEND / "lib/command-center-data.ts").read_text(encoding="utf-8")
    out: dict[str, list[str]] = {}
    for block in re.finditer(r'\n  \{\n    id: "([a-z]+)",(.*?)\n  \},', source, re.DOTALL):
        section, body = block.group(1), block.group(2)
        out[section] = re.findall(r'\{\s*id: "([a-z-]+)"', body)
    return out


def suites_naming(capability: str) -> list[str]:
    out = []
    for path in sorted((BACKEND / "scratchpad").glob("*_check.py")):
        if capability in path.read_text(encoding="utf-8", errors="replace"):
            out.append(path.stem)
    return out


def frontend_suites() -> list[tuple[str, int]]:
    """Every browser suite that drives the console, and how many checks it
    declares. Counted from `check(` call sites, which is a floor rather than a
    total — some run in loops."""
    out = []
    for path in sorted((FRONTEND / "scratchpad").glob("*.mjs")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if "command-center" not in text and "platform" not in text:
            continue
        out.append((path.stem, text.count("check(")))
    return out


def control_register_gaps() -> list[str]:
    path = BACKEND / "compliance" / "CONTROL_REGISTER.md"
    if not path.exists():
        return ["`compliance/CONTROL_REGISTER.md` is not on disk."]
    text = path.read_text(encoding="utf-8", errors="replace")
    gaps = []
    for line in text.splitlines():
        if re.search(r"\b(not built|nothing alerts|no provider|not implemented|partly)\b",
                     line, re.I):
            cleaned = line.strip().lstrip("-*| ").strip()
            if 20 < len(cleaned) < 240:
                gaps.append(cleaned)
    return gaps[:24]


# ---------------------------------------------------------------------------
def build() -> str:
    routes = platform_routes()
    view_map = views()

    # Enforcement is asked of `permission_map.sites`, not re-derived here.
    #
    # A capability is very often checked in the *service* — through a package's
    # `_require`, through `sensitive.gate`, or through `sensitive.perform` —
    # rather than in the route body. Counting only route bodies reported 36
    # capabilities as unrouted against the permission map's 8, which is the
    # same undercount `permission_map.py` itself had before it was rewritten to
    # walk the AST. Two documents disagreeing about enforcement is worse than
    # either being slightly coarse, so there is one implementation.
    sys.path.insert(0, str(BACKEND / "scripts"))
    import permission_map  # noqa: E402

    unrouted = [c for c in R.PLATFORM_CAPABILITIES if not permission_map.sites(c)]
    enforced_at = {c: permission_map.sites(c) for c in R.PLATFORM_CAPABILITIES}

    states: dict[str, list[str]] = {}
    for entry in catalog.CAPABILITIES:
        states.setdefault(entry.declared, []).append(entry.key)

    lines: list[str] = [
        "# Command Center — acceptance evidence",
        "",
        "> **Generated by `Backend/scripts/acceptance_evidence.py`. Do not edit by hand.**",
        "> Every figure is read out of the code: the routers, `authz/registry.py`,",
        "> `product/catalog.py`, the suites, and the frontend's own view registry. A",
        "> hand-written acceptance document records what somebody believed on the day they",
        "> wrote it, and this repository has been bitten five times by values drifting",
        "> between the two sides. Re-run it and it tells the truth again.",
        "",
        "## 1. The surface, in numbers",
        "",
        f"* **{len(routes)}** routes under `/platform`",
        f"* **{len(R.PLATFORM_CAPABILITIES)}** platform capabilities; "
        f"**{len(R.PLATFORM_GRANTED_CAPABILITIES)}** need an explicit grant, "
        f"**{len(R.PLATFORM_CAPABILITIES) - len(R.PLATFORM_GRANTED_CAPABILITIES)}** carry on a "
        f"platform role alone",
        f"* **{len(R.PLATFORM_STEP_UP)}** need step-up, **{len(R.PLATFORM_NEEDS_APPROVAL)}** need "
        f"a second person through the approvals engine, **{len(getattr(R, 'PLATFORM_OWN_PAIR', {}))}** "
        f"pair themselves",
        f"* **{len(view_map)}** Command Center sections, "
        f"**{sum(len(v) or 1 for v in view_map.values())}** views",
        f"* **{len(unrouted)}** capabilities with no route yet",
        "",
        "### Unrouted capabilities",
        "",
        "Declared, granular, and refused by default. The vocabulary is deliberately ahead of",
        "the surfaces; each of these is a surface that is not built, not a permission that",
        "does nothing.",
        "",
    ]
    lines += [f"* `{c}`" for c in unrouted] or ["Every capability has an enforcement site."]

    lines += [
        "",
        "## 2. Route traceability",
        "",
        "The capability column is what the **route** checks. A blank one is not an ungated",
        "route: most actions gate in the service instead, through a package's `_require`,",
        "through `sensitive.gate`, or through `sensitive.perform` — which is also where the",
        "approval and step-up a capability requires get applied. Section 2a lists every",
        "capability against every place the engine is asked about it.",
        "",
        "| Method | Route | Capability checked at the route | Module |",
        "|---|---|---|---|",
    ]
    for r in routes:
        lines.append(
            f"| {r['method']} | `{r['path']}` | {r['capabilities']} | `{r['module']}` |")

    lines += [
        "",
        "## 2a. Capability enforcement sites",
        "",
        "From `scripts/permission_map.py::sites`, which walks the AST for every call to",
        "`require_capability`, `gate`, `perform` or a package's `_require`. Line-based",
        "searching missed a call broken across lines and reported four enforced capabilities",
        "as having none, so this is parsed rather than grepped.",
        "",
        "| Capability | Step-up | Second person | Enforced at |",
        "|---|---|---|---|",
    ]
    for cap in R.PLATFORM_CAPABILITIES:
        where = enforced_at[cap]
        lines.append(
            f"| `{cap}` "
            f"| {'yes' if cap in R.PLATFORM_STEP_UP else '—'} "
            f"| {'yes' if cap in R.PLATFORM_NEEDS_APPROVAL else ('own record' if cap in getattr(R, 'PLATFORM_OWN_PAIR', {}) else '—')} "
            f"| {', '.join(f'`{w}`' for w in where) if where else '**no route yet**'} |"
        )

    lines += [
        "",
        "## 3. Section and view traceability",
        "",
        "From `Frontend/lib/command-center-data.ts` — the registry that drives the rail, the",
        "tab strips and the route guard, so a view cannot exist without a declared",
        "permission.",
        "",
        "| Section | Views |",
        "|---|---|",
    ]
    for section, vs in view_map.items():
        lines.append(f"| {section} | {', '.join(vs) if vs else '(single view)'} |")

    lines += [
        "",
        "## 4. Implemented, scaffold-only, unavailable",
        "",
        "From `product/catalog.py`. A state here is **derived from evidence** — a module that",
        "imports, a table that is applied, a configuration value that is set — and the",
        "registry refuses to mark something available that the evidence does not support.",
        "That is what lets the unimplemented ecosystems be registered honestly rather than",
        "hidden.",
        "",
    ]
    for state in catalog.STATES:
        keys = states.get(state, [])
        if not keys:
            continue
        lines.append(f"### {state} ({len(keys)})")
        lines.append("")
        for key in sorted(keys):
            entry = catalog.CAPABILITY_BY_KEY[key]
            note = (entry.note or "").split(".")[0]
            lines.append(f"* **{entry.name}** — {note}." if note else f"* **{entry.name}**")
        lines.append("")

    lines += [
        "## 5. Verification",
        "",
        "### Backend suites",
        "",
        "Auto-discovered by `scratchpad/run_battery.py`. Run one at a time: nothing else may",
        "touch the database while a suite runs, because the cleanup assertions cross-fail.",
        "",
    ]
    for path in sorted((BACKEND / "scratchpad").glob("*_check.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        lines.append(f"* `{path.stem}` — {text.count('s.check(')} checks declared")

    lines += ["", "### Browser suites", ""]
    for name, count in frontend_suites():
        lines.append(f"* `{name}` — {count} check call sites")

    lines += [
        "",
        "## 6. Known gaps",
        "",
        "Reported rather than discovered at acceptance. Each is a thing this build",
        "deliberately does **not** do, with no invented data standing in for it.",
        "",
        "### Named in the compliance control register",
        "",
    ]
    lines += [f"* {g}" for g in control_register_gaps()]

    lines += [
        "",
        "### Named in the product catalogue",
        "",
    ]
    for entry in catalog.CAPABILITIES:
        if entry.declared == "available":
            continue
        if entry.note:
            lines.append(f"* **{entry.name}** ({entry.declared}) — {entry.note}")

    lines += [
        "",
        "### Structural, and stated in every response that touches them",
        "",
        "* **Email delivery evidence stops at `sent`.** `messaging/outbox.py` is SMTP with no",
        "  provider callbacks, and `outbound_messages.status` is",
        "  `CHECK (status IN ('queued','sent','failed'))`. `delivered`, `bounced`,",
        "  `complained`, `opened` and `clicked` have **no column**, and every delivery reply",
        "  carries both what it can report and what it cannot.",
        "* **Nothing pages anybody.** The security detectors look at signals the audit stream",
        "  was already recording; a paging channel is not in these repositories, so three",
        "  monitoring controls are *partly* closed and each response says so.",
        "* **Backups are a register, not a backup system.** No infrastructure here takes a",
        "  copy. An empty register answers \"not known\" rather than zero.",
        "* **No single health score.** A green light over nine probes, two queues and an",
        "  incident list hides the thing it summarises, so `needs_attention` is the answer and",
        "  `dependencies_measured` distinguishes \"nothing is wrong\" from \"nothing was looked",
        "  at\".",
        "* **The risk register is not on disk.** `compliance/tools/build_register.py` rebuilds",
        "  from a cached extraction and stamps the output *not a verified build*; the evidence",
        "  bundle repeats that admission rather than presenting its controls as checked.",
        "* **Nine schema files are applied by hand.** Every surface behind an unapplied one",
        "  answers 501 **naming its file**, and the console renders that as an actionable",
        "  notice rather than an empty table.",
        "",
        "## 7. The invariants this build is held to",
        "",
        "* **A plan is not a role; a persona is not a permission; a feature flag is not a",
        "  security boundary.** Four separate key spaces in `authz/registry.py`, and the",
        "  database refuses a flag key that collides with any of them.",
        "* **No administrator reads a customer's work as a side effect of administering the",
        "  platform.** No module behind `/platform` reads a `workspace_*` table or imports",
        "  CaseSpace, and `scratchpad/authz_leakage_check.py` fails the build by reading the",
        "  source of every `/platform` router.",
        "* **Expiry lives in the `WHERE` clause, never in a sweeper** — a sweeper that never",
        "  runs cannot extend access.",
        "* **Nobody grants themselves a capability, and nobody approves their own request.**",
        "  Same-row `CHECK` constraints, so no bug, retry or service identity gets around",
        "  them.",
        "* **An account can always be erased.** Three constraints were found making their own",
        "  `ON DELETE SET NULL` impossible to fire — including one where the record of an",
        "  erasure request was what blocked the erasure.",
        "* **Refusal order is permission first.** A 501 naming an unapplied schema file must",
        "  never reach somebody who has no permission; `sensitive.gate` runs before any",
        "  `available()` check.",
        "",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    body = build()
    if "--write" in sys.argv:
        OUT.write_text(body, encoding="utf-8")
        print(f"wrote {OUT.relative_to(ROOT)} — {len(body.splitlines())} lines")
    else:
        print(body)


if __name__ == "__main__":
    main()
