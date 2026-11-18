"""Write `Backend/authz/PERMISSIONS.md`: one row per platform capability.

    Backend/.venv/Scripts/python.exe Backend/scripts/permission_map.py          print it
    Backend/.venv/Scripts/python.exe Backend/scripts/permission_map.py --write  write the file

Every column is **derived**, which is the only way a table like this stays
true. A hand-maintained permission matrix is wrong within a month: somebody
adds a capability, or moves one behind a grant, and the document that was
supposed to be the record of it is the one thing nobody updates.

So:

* the key, its role and whether it needs a grant come from `authz/registry.py`;
* step-up and approval come from the two sets in the same file;
* **where it is enforced** is found by searching the source for
  `require_capability("<key>")` — so a capability with no enforcement site
  shows up as having none, which is exactly the thing worth seeing;
* **what covers it** is found by searching `scratchpad/` for the key.

The one hand-written column is the specifications' own name for the permission,
because that is a fact about a document and cannot be derived from the code.
`SPEC_NAMES` below holds it, and anything the specifications do not name is
left blank rather than invented.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND.parent))

from Backend.authz import registry as R  # noqa: E402

OUT = BACKEND / "authz" / "PERMISSIONS.md"

#: The specifications' logical permission names, mapped onto the canonical
#: `platform.*` keys. The specs describe intended capabilities and granularity,
#: not literal identifiers, so this is a translation and not a rename: every
#: identifier in the right-hand column is the repository's own.
SPEC_NAMES: dict[str, str] = {
    "platform.users.read": "user.directory.view",
    "platform.users.invite": "user.invite",
    "platform.users.update": "user.profile.edit",
    "platform.users.restrict": "user.restrict",
    "platform.users.suspend": "user.suspend",
    "platform.users.reactivate": "user.reactivate",
    "platform.users.revoke_sessions": "user.session.revoke",
    "platform.orgs.read": "organization.view",
    "platform.orgs.create": "organization.create",
    "platform.orgs.update": "organization.edit",
    "platform.orgs.manage_members": "organization.member.manage",
    "platform.orgs.manage_seats": "organization.seat.allocate",
    "platform.orgs.lifecycle": "organization.lifecycle.manage",
    "platform.orgs.transfer_ownership": "organization.ownership.transfer",
    "platform.staff.read": "admin.directory.view",
    "platform.staff.manage": "admin.role.assign",
    "platform.approvals.decide": "approval.decide",
    "platform.elevation.request": "privilege.elevate.request",
    "platform.registry.read": "capability.registry.view",
    "platform.registry.manage": "capability.registry.manage",
    "platform.flags.read": "feature.flag.view",
    "platform.flags.change": "feature.flag.change",
    "platform.settings.read": "configuration.history.view",
    "platform.settings.manage": "configuration.manage",
    "platform.billing.read": "billing.view",
    "platform.refund.request": "billing.refund.initiate",
    "platform.refund.approve": "billing.refund.approve",
    "platform.grants.manage": "billing.complimentary.grant",
    "platform.commercial.manage": "plan.catalogue.manage",
    "platform.incidents.read": "incident.view",
    "platform.incidents.manage": "incident.manage",
    "platform.jobs.read": "job.view",
    "platform.jobs.retry": "job.retry",
    "platform.cases.read": "support.case.view",
    "platform.cases.manage": "support.case.manage",
    "platform.ai.read": "ai.configuration.view",
    "platform.ai.change": "ai.routing.change",
    "platform.usage.read": "usage.metering.view",
    "platform.privacy.read": "privacy.request.view",
    "platform.privacy.manage": "privacy.request.work",
    "platform.privacy.decide": "privacy.request.fulfil",
    "platform.security.read": "security.event.view",
    "platform.security.restrict": "security.restrict",
    "platform.audit.read": "audit.view",
    "platform.audit.export": "audit.export",
    "platform.comms.read": "announcement.view",
    "platform.comms.send": "announcement.send",
    "platform.automation.read": "automation.view",
    "platform.automation.manage": "automation.manage",
    "platform.automation.run": "automation.run",
    "platform.integrations.read": "integration.view",
    "platform.integrations.manage": "integration.manage",
    "platform.backups.read": "continuity.view",
    "platform.continuity.record": "continuity.record",
    "platform.backups.verify": "continuity.restore.verify",
    "platform.support.request": "diagnostic.access.request",
    "platform.support.approve": "diagnostic.access.approve",
    "platform.admin.view": "diagnostics.view",
    "platform.provisioning.run": "provisioning.run",
    "platform.retention.manage": "retention.manage",
    "platform.corpus.review": "",      # not in the Command Center specifications
    "platform.share.extend": "",       # predates them
}


def descriptions() -> dict[str, str]:
    """What each key permits, read from the comment beside it in the registry.

    One source. A separate table of descriptions would be the second list that
    drifts, and this repository has been caught by that more than once.
    """
    text = (BACKEND / "authz" / "registry.py").read_text(encoding="utf-8")
    found: dict[str, str] = {}
    # `[^\S\n]` and not `\s`: `\s` matches a newline, so the optional comment
    # group happily reached across to a `#` on the *next* line and gave half
    # these keys the section heading underneath them as their description.
    pattern = re.compile(r'^[^\S\n]*"(platform\.[a-z_.]+)",[^\S\n]*(?:#[^\S\n]*(.+))?$',
                         re.MULTILINE)
    for match in pattern.finditer(text):
        key, note = match.group(1), (match.group(2) or "").strip()
        if note and key not in found:
            found[key] = note
    return found


#: The calls that ask the engine about a capability. Any of them is real
#: enforcement, and a key reached through any of them is not "unrouted".
#:
#: `_require` is the per-package helper that several services use to check the
#: permission *before* saying anything about the deployment — the refusal-order
#: rule. It gates through `sensitive.gate`, so it belongs here.
GATES = frozenset({
    "require_capability",   # a route gating itself
    "perform",              # the one door: capability, then approval, then step-up
    "gate",                 # the capability check alone, before a 501 names a file
    "_require",             # a package's own wrapper around `gate`
})


def _gate_calls(tree: ast.AST) -> list[tuple[str, int]]:
    """Every gate call in a module, as (capability, line).

    Parsed rather than grepped. Line-based needles missed two real shapes —
    a call broken across lines, and a package's `_require(actor, "key")`
    wrapper — and reported four enforced capabilities as having no enforcement
    site at all. Understating enforcement in the document that *is* the
    enforcement map is the exact mistake this file exists to prevent.
    """
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name not in GATES:
            continue
        for argument in node.args:
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                found.append((argument.value, node.lineno))
    return found


def _all_gate_calls() -> dict[str, list[str]]:
    """Capability -> where it is enforced, across the whole backend."""
    out: dict[str, list[str]] = {}
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND).as_posix()
        # `governance/sensitive.py` is the door itself, not a caller.
        if rel.startswith((".venv/", "scratchpad/", "scripts/")) \
                or rel == "governance/sensitive.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for capability, line in _gate_calls(tree):
            out.setdefault(capability, []).append(f"{rel}:{line}")
    return out


_SITES: dict[str, list[str]] | None = None


def sites(key: str) -> list[str]:
    """Every place the engine is asked about this capability."""
    global _SITES
    if _SITES is None:
        _SITES = _all_gate_calls()
    return sorted(_SITES.get(key, []))


def suites(key: str) -> list[str]:
    out: list[str] = []
    for path in sorted((BACKEND / "scratchpad").glob("*_check.py")):
        if key in path.read_text(encoding="utf-8", errors="replace"):
            out.append(path.stem)
    return out


def rows() -> list[dict[str, str]]:
    notes = descriptions()
    out = []
    for key in R.PLATFORM_CAPABILITIES:
        domain, _, action = key.partition(".")[2].partition(".")
        granted = key in R.PLATFORM_GRANTED_CAPABILITIES
        found = sites(key)
        covered = suites(key)
        out.append({
            "spec": SPEC_NAMES.get(key, ""),
            "key": key,
            "what": notes.get(key) or f"{action.replace('_', ' ')} — {domain}",
            "role": "admin" if key in R.PLATFORM_ADMIN_CAPABILITIES else "staff",
            "grant": "grant required" if granted else "role alone",
            "scope": "platform, or one organization" if granted else "platform",
            "stepup": "yes" if key in R.PLATFORM_STEP_UP else "—",
            # A capability with its own pair needs two people just as much; it
            # simply does not go through the generic engine to get them. Saying
            # "—" for a refund request would understate it badly.
            "approval": ("second person" if key in R.PLATFORM_NEEDS_APPROVAL
                         else "second person (own record)" if key in R.PLATFORM_OWN_PAIR
                         else "—"),
            "where": ", ".join(f"`{site}`" for site in found) or "**no route yet**",
            "tests": ", ".join(covered) or "—",
        })
    return out


HEADER = """# The platform permission map

Generated by `Backend/scripts/permission_map.py`. **Do not edit by hand** — every
column but the first is derived from `Backend/authz/registry.py` and from the source
itself, so this file is a report rather than a second place to maintain the truth.

## How to read it

* **Spec permission** — the name the Command Center specifications use. Those
  documents describe intended capabilities and their granularity, not literal
  identifiers, so this is a translation onto the repository's own vocabulary.
  Blank where the specifications do not name the capability at all.
* **Canonical key** — the identifier the engine knows. There is exactly one
  namespace, `platform.*`; there is no parallel `admin.*`.
* **Role** — the `platform_staff.role` the engine requires. Every key that
  changes something needs `admin`; the two staff-held exceptions
  (`platform.corpus.review`, `platform.share.extend`) predate the convention and
  keep their role so that no live access moved.
* **Grant** — whether a platform role is enough. The nine original capabilities
  carry on role alone, exactly as they did before the Command Center. Every
  capability added for it additionally needs a row in
  `platform_capability_grants` naming who granted it and why: adding keys to a
  role-derived vocabulary would otherwise have handed every existing admin
  dozens of new powers, granted by nobody.
* **Scope** — a grant may be platform-wide or bound to one organization.
* **Step-up** — the caller must have proved who they are again, moments ago
  (`security/stepup.py`): single use, bound to the capability, under fifteen
  minutes.
* **Approval** — a second, different person must agree before the action runs.
  `second person` means through `governance/approvals.py`, bound to the exact
  payload. `second person (own record)` means through a mechanism of its own
  that carries the domain facts a generic payload could not —
  `support_grants` for diagnostic access, `billing_refunds` for a refund — each
  enforcing the same no-self-decision rule in Python, in the UPDATE's WHERE
  clause and in a table CHECK.
* **Enforced at** — every place the source asks the engine about this key.
  `no route yet` is honest rather than embarrassing: the vocabulary is built
  ahead of the surfaces, and a key with no enforcement site grants nothing to
  anybody.
* **Covered by** — the suites under `Backend/scratchpad/` that name the key.

Frontend visibility is never the authorization mechanism. The nav is shaped by
`GET /authz/capabilities`, which reports what the engine already decided; every
route re-asks.
"""


def table(data: list[dict[str, str]]) -> str:
    out = ["| Spec permission | Canonical key | What it permits | Role | Grant | Scope | Step-up | "
           "Approval | Enforced at | Covered by |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for row in data:
        out.append("| {spec} | `{key}` | {what} | {role} | {grant} | {scope} | {stepup} | "
                   "{approval} | {where} | {tests} |".format(**row))
    return "\n".join(out)


def main() -> None:
    data = rows()
    granted = [r for r in data if r["grant"] == "grant required"]
    unrouted = [r for r in data if r["where"] == "**no route yet**"]
    body = "\n".join([
        HEADER,
        f"\n{len(data)} capabilities. {len(granted)} need an explicit grant; "
        f"{len(data) - len(granted)} carry on a platform role alone. "
        f"{len([r for r in data if r['stepup'] == 'yes'])} need step-up, "
        f"{len([r for r in data if r['approval'] != '—'])} need a second person. "
        f"{len(unrouted)} have no enforcement site yet.\n",
        table(data),
        "\n## Capabilities with no enforcement site\n",
        "The vocabulary is deliberately ahead of the surfaces. Each of these is "
        "declared, granular and refused by default; the route that will ask for it "
        "is not written.\n",
        "\n".join(f"* `{r['key']}`" for r in unrouted) or "None.",
        "",
    ])
    if "--write" in sys.argv:
        OUT.write_text(body, encoding="utf-8")
        print(f"wrote {OUT.relative_to(BACKEND.parent)} — {len(data)} capabilities")
    else:
        print(body)


if __name__ == "__main__":
    main()
