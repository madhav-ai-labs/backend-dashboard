"""The product registry tells the truth, and a flag cannot become a permission.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/registry_check.py

Both Command Center specifications open by saying: do not assume a feature
exists because a document says so. A registry of lifecycle states is exactly
such a document unless something makes it answerable, so what is proved here is
that it is answerable.

* **No state is asserted.** Every capability's state is the least available of
  what the code declares, what its evidence supports and what an administrator
  decided — and the administrator's half is held to restrictions by a database
  CHECK, so there is no path, through the API or psql, by which somebody can
  write "implemented" into this database.
* **An unavailable dependency propagates.** A capability cannot read as
  available while something it needs is not.
* **The absence of each kind of evidence means its own thing.** A module that
  is not there is not implemented; a switch that is off is disabled by policy;
  a probe that is down is temporarily unavailable. "Not measured" is said as
  itself, because it has a different first step from "down".
* **A feature flag is not a security boundary.** Its key cannot be a
  capability or an allowance, cannot start with `platform.`, nothing under
  `authz/` imports the module, and there is no `require_flag` to misuse.
* **Settings history is kept by a trigger**, so a change made by a script or
  straight through psql is recorded too, and a rollback is a new version rather
  than an erasure.

The schema half runs inside a temporary PostgreSQL schema that is dropped at
the end, with `app_users`, `organizations` and `platform_settings` stubbed. It
writes nothing to the real tables, and checks that it did not.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from Backend.authz import registry as R  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.product import catalog, flags  # noqa: E402
from Backend.product import service as registry  # noqa: E402
from Backend.scratchpad.authz_fixture import Suite  # noqa: E402

BOX = "registry_check"
BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_registry.sql"


def refused(sql: str) -> str | None:
    """Run something that must fail. Returns the error, or None if it slipped
    through — which is the failure this function is looking for."""
    try:
        execute(f"SET search_path TO {BOX}")
        execute(sql)
        return None
    except Exception as exc:  # noqa: BLE001 - whatever the server said is the evidence
        return str(exc).split("\n")[0]


def synthetic(entries: tuple[catalog.Capability, ...]):
    """Swap the catalogue for a small one, so propagation is measured against
    cases this deployment does not happen to have."""
    was = (catalog.CAPABILITIES, catalog.CAPABILITY_BY_KEY)
    catalog.CAPABILITIES = entries                      # type: ignore[assignment]
    catalog.CAPABILITY_BY_KEY = {c.key: c for c in entries}  # type: ignore[assignment]
    registry.forget_facts()
    return was


def restore(was) -> None:
    catalog.CAPABILITIES, catalog.CAPABILITY_BY_KEY = was  # type: ignore[assignment]
    registry.forget_facts()


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("registry_check")
    init_pool()

    # -----------------------------------------------------------------------
    s.section("the one rule: the least available answer wins")
    # -----------------------------------------------------------------------
    s.check("the vocabulary is the eight states the specifications name",
            len(catalog.STATES) == 8 and "scaffold_only" in catalog.STATES
            and "available" in catalog.STATES)
    s.check("available is the top of the order",
            catalog.STATES[-1] == "available")
    s.check("retired is the bottom", catalog.STATES[0] == "retired")
    s.check("an unknown state ranks lowest, so a value nobody recognises never reads as working",
            catalog.rank("something_else") == 0 and catalog.rank(None) == 0)
    s.check("least() of three takes the least available",
            catalog.least("available", "scaffold_only", "available") == "scaffold_only")
    s.check("…in any order",
            catalog.least("scaffold_only", "available") == catalog.least("available", "scaffold_only"))
    s.check("least() of nothing is not_implemented, never available",
            catalog.least() == "not_implemented")
    s.check("an administrator may only restrict: there is no 'implemented' to set",
            catalog.ADMIN_STATES == frozenset({"available", "disabled_by_policy",
                                               "deprecated", "retired"}))
    s.check("every evidence kind the catalogue uses has a documented meaning for its absence",
            {e.kind for c in catalog.CAPABILITIES for e in c.evidence}
            | {e.kind for d in catalog.DOMAINS for e in d.evidence}
            <= set(catalog.ABSENCE),
            str(sorted({e.kind for c in catalog.CAPABILITIES for e in c.evidence}
                       - set(catalog.ABSENCE))))
    s.check("a missing module means not implemented, a switched-off one means disabled by policy, "
            "and a down dependency means temporarily unavailable",
            catalog.ABSENCE["module"] == "not_implemented"
            and catalog.ABSENCE["config"] == "disabled_by_policy"
            and catalog.ABSENCE["dependency"] == "temporarily_unavailable")

    # -----------------------------------------------------------------------
    s.section("the catalogue is answerable about itself")
    # -----------------------------------------------------------------------
    s.check("every capability key is unique",
            len({c.key for c in catalog.CAPABILITIES}) == len(catalog.CAPABILITIES))
    s.check("every capability names a product that exists",
            not [c.key for c in catalog.CAPABILITIES if c.product not in catalog.PRODUCT_BY_KEY],
            str([c.key for c in catalog.CAPABILITIES if c.product not in catalog.PRODUCT_BY_KEY]))
    s.check("every capability names ecosystems that exist",
            not sorted({d for c in catalog.CAPABILITIES for d in c.domains
                        if d not in catalog.DOMAIN_BY_KEY}),
            str(sorted({d for c in catalog.CAPABILITIES for d in c.domains
                        if d not in catalog.DOMAIN_BY_KEY})))
    s.check("every dependency names a capability that exists",
            not [k for c in catalog.CAPABILITIES for k in c.depends_on
                 if k not in catalog.CAPABILITY_BY_KEY],
            str([k for c in catalog.CAPABILITIES for k in c.depends_on
                 if k not in catalog.CAPABILITY_BY_KEY]))
    s.check("the dependency graph is acyclic, so no capability's state depends on itself",
            len(catalog.dependency_order()) == len(catalog.CAPABILITIES))
    cycle = (catalog.Capability("a", "A", "command_center", "", depends_on=("b",)),
             catalog.Capability("b", "B", "command_center", "", depends_on=("a",)))
    was = synthetic(cycle)
    try:
        s.check("and a cycle is refused rather than resolved to something arbitrary",
                Suite.raises(catalog.dependency_order) is not None)
    finally:
        restore(was)
    unbuilt = [c for c in catalog.CAPABILITIES
               if c.declared in ("not_implemented", "proposed", "scaffold_only")]
    s.check("the catalogue admits to unbuilt things rather than listing only what works",
            len(unbuilt) >= 10, f"{len(unbuilt)} of {len(catalog.CAPABILITIES)}")
    s.check("and every one of them says why, in words a reader can act on",
            not [c.key for c in unbuilt if len(c.note) < 40],
            str([c.key for c in unbuilt if len(c.note) < 40]))
    s.check("every persona belongs to an ecosystem that exists",
            not [p.key for p in catalog.PERSONAS if p.domain not in catalog.DOMAIN_BY_KEY],
            str([p.key for p in catalog.PERSONAS if p.domain not in catalog.DOMAIN_BY_KEY]))
    s.check("all four ecosystems are registered, including the two that are not built",
            {d.key for d in catalog.DOMAINS} == {"legal", "corporate", "ca", "education"})

    # -----------------------------------------------------------------------
    s.section("measured on this deployment, not asserted")
    # -----------------------------------------------------------------------
    rows = registry.reconcile()
    s.check("every capability resolved to a state in the vocabulary",
            all(r["state"] in catalog.STATES for r in rows.values()))
    s.check("no capability's answer is more available than what the code declares",
            not [k for k, r in rows.items()
                 if catalog.rank(r["state"]) > catalog.rank(r["declared_state"])],
            str([k for k, r in rows.items()
                 if catalog.rank(r["state"]) > catalog.rank(r["declared_state"])]))
    s.check("…nor than what its evidence supports",
            not [k for k, r in rows.items()
                 if catalog.rank(r["state"]) > catalog.rank(r["evidence_state"])])
    s.check("…nor than what an administrator decided",
            not [k for k, r in rows.items()
                 if catalog.rank(r["state"]) > catalog.rank(r["admin_state"])])
    s.check("a capability reported unavailable names what was missing, or says why in words",
            not [k for k, r in rows.items()
                 if catalog.rank(r["state"]) < catalog.rank("deprecated")
                 and not (r["missing_evidence"] or r["note"] or r["blocked_by"])],
            str([k for k, r in rows.items()
                 if catalog.rank(r["state"]) < catalog.rank("deprecated")
                 and not (r["missing_evidence"] or r["note"] or r["blocked_by"])]))

    search = rows["search.database"]
    s.check("keyword search over the corpus reads as available — the module and the allowance are both there",
            search["state"] == "available", f"{search['state']} {search['missing_evidence']}")
    judges = rows["search.judge_subject_filters"]
    s.check("the judge and subject filters read as not implemented, which is what the corpus supports",
            judges["state"] == "not_implemented", judges["state"])
    web = rows["research.web_sources"]
    s.check("web research reads as a scaffold, not as working: the interface exists and no provider does",
            web["state"] == "scaffold_only", f"{web['state']} {web['missing_evidence']}")
    external = rows["ai.external_providers"]
    s.check("sending content to an external model reads as switched off, not as unbuilt",
            external["state"] == "disabled_by_policy",
            f"{external['state']} {external['missing_evidence']}")
    continuity = rows["platform.continuity"]
    s.check("continuity reads as a scaffold at best — the objectives half is measured and the "
            "backup half is a register nothing fills by itself",
            catalog.rank(continuity["state"]) < catalog.rank("deprecated"), continuity["state"])
    s.check("…and it says in words that nothing here takes a copy of anything",
            "takes a copy" in continuity["note"])
    model_ops = rows["platform.ai_operations"]
    s.check("model operations reads as a scaffold, because it is read-only and says so",
            catalog.rank(model_ops["state"]) < catalog.rank("deprecated"), model_ops["state"])
    s.check("…and names the reason rather than leaving a missing control to be noticed",
            "deployment settings" in model_ops["note"])

    domains = registry.domain_states()
    s.check("the legal ecosystem is available", domains["legal"]["state"] == "available",
            f"{domains['legal']['state']} {domains['legal']['missing_evidence']}")
    s.check("the education ecosystem is available", domains["education"]["state"] == "available",
            f"{domains['education']['state']} {domains['education']['missing_evidence']}")
    for key in ("corporate", "ca"):
        s.check(f"the {key} ecosystem is registered and is not available",
                catalog.rank(domains[key]["state"]) < catalog.rank("deprecated"),
                domains[key]["state"])
        s.check(f"…and says in words what an organization can actually do there",
                len(domains[key]["note"]) > 40)
    # The Command Center and the infrastructure serve every ecosystem by
    # definition — an audit chain is not a corporate feature. What must not
    # exist is a *customer* surface claiming to work for a corporate firm.
    corporate_claims = [k for k, r in rows.items()
                        if "corporate" in r["domains"] and r["state"] == "available"
                        and r["product"] not in ("command_center", "infrastructure")]
    s.check("no customer surface claims to serve the corporate ecosystem as available",
            not corporate_claims, str(corporate_claims))

    personas = registry.persona_states()
    s.check("a persona in an unbuilt ecosystem is planned, derived rather than stored",
            all(p["status"] == "planned" for p in personas if p["domain"] in ("corporate", "ca")))
    s.check("…and one in a built ecosystem is supported",
            all(p["status"] == "supported" for p in personas
                if p["domain"] in ("legal", "education")))
    # `authz/registry.py` says in a comment that a persona is not a permission,
    # which is the opposite of reading one — so the check is written against
    # the table and the module, not the word.
    persona_readers = [
        p.name for p in (BACKEND / "authz").rglob("*.py")
        if re.search(r"(FROM|JOIN)\s+personas\b", p.read_text(encoding="utf-8"), re.IGNORECASE)
        or re.search(r"^\s*(from|import)\s+Backend\.product\b",
                     p.read_text(encoding="utf-8"), re.MULTILINE)]
    s.check("nothing in the authorization layer reads the personas table or the catalogue",
            not persona_readers, str(persona_readers))

    # -----------------------------------------------------------------------
    s.section("an unavailable dependency propagates")
    # -----------------------------------------------------------------------
    chain = (
        catalog.Capability("base", "Base", "command_center", "Something unbuilt.",
                           declared="available", evidence=(catalog.module("no.such.module"),)),
        catalog.Capability("built_on", "Built on it", "command_center", "Needs the base.",
                           declared="available", depends_on=("base",)),
        catalog.Capability("alone", "Alone", "command_center", "Needs nothing.",
                           declared="available"),
    )
    was = synthetic(chain)
    try:
        measured = registry.reconcile()
        s.check("a capability whose module is absent reads as not implemented",
                measured["base"]["state"] == "not_implemented", measured["base"]["state"])
        s.check("and the one that needs it cannot read as available",
                measured["built_on"]["state"] != "available", measured["built_on"]["state"])
        s.check("…and names what is blocking it, so a reader is not left guessing",
                measured["built_on"]["blocked_by"] == ["base"],
                str(measured["built_on"]["blocked_by"]))
        s.check("a capability that needs nothing is unaffected",
                measured["alone"]["state"] == "available", measured["alone"]["state"])
        s.check("a missing module is reported as the evidence that was missing",
                measured["base"]["missing_evidence"] == ["module:no.such.module"],
                str(measured["base"]["missing_evidence"]))
    finally:
        restore(was)

    missing_dep = (catalog.Capability("orphan", "Orphan", "command_center", "Needs a ghost.",
                                      declared="available", depends_on=("ghost",)),)
    was = synthetic(missing_dep)
    try:
        measured = registry.reconcile()
        s.check("a dependency the catalogue does not list is reported as a gap, not ignored",
                measured["orphan"]["state"] != "available"
                and measured["orphan"]["blocked_by"] == ["ghost"],
                f"{measured['orphan']['state']} {measured['orphan']['blocked_by']}")
    finally:
        restore(was)

    # An administrator's restriction can only ever reduce.
    one = (catalog.Capability("thing", "Thing", "command_center", "Works.",
                              declared="available"),)
    was = synthetic(one)
    original_overlay = registry._overlay
    try:
        registry._overlay = lambda: {"thing": {"admin_state": "deprecated",
                                               "state_reason": "going away"}}
        s.check("an administrator saying 'deprecated' brings the answer down",
                registry.reconcile()["thing"]["state"] == "deprecated")
        registry._overlay = lambda: {"thing": {"admin_state": "retired", "state_reason": "gone"}}
        s.check("…and 'retired' brings it down further",
                registry.reconcile()["thing"]["state"] == "retired")
        broken = (catalog.Capability("thing", "Thing", "command_center", "Not built.",
                                     declared="not_implemented"),)
        synthetic(broken)
        registry._overlay = lambda: {"thing": {"admin_state": "available", "state_reason": None}}
        s.check("an administrator saying 'available' cannot make an unbuilt thing available",
                registry.reconcile()["thing"]["state"] == "not_implemented")
    finally:
        registry._overlay = original_overlay
        restore(was)

    # -----------------------------------------------------------------------
    s.section("a feature flag is not a permission")
    # -----------------------------------------------------------------------
    s.check("a key in the platform namespace is refused",
            isinstance(Suite.raises(flags._check_key, "platform.users.suspend"), flags.FlagError))
    s.check("…and the refusal says why rather than just failing",
            "permission" in str(Suite.raises(flags._check_key, "platform.users.suspend")))
    s.check("an organization capability's name is refused",
            isinstance(Suite.raises(flags._check_key, "member.manage"), flags.FlagError))
    s.check("an allowance's name is refused",
            isinstance(Suite.raises(flags._check_key, "corpus_search"), flags.FlagError))
    s.check("…with the namespace message, not a message about punctuation",
            "capability or an allowance" in str(Suite.raises(flags._check_key, "corpus_search")))
    s.check("all three permission key spaces are covered by that one check",
            flags._reserved_keys() >= set(R.CAPABILITIES) | set(R.PLATFORM_CAPABILITIES)
            | set(R.ALLOWANCES))
    s.check("an ordinary flag key is accepted",
            flags._check_key("Drafting.Ribbon_V2") == "drafting.ribbon_v2")
    flags_source = (BACKEND / "product" / "flags.py").read_text(encoding="utf-8")
    s.check("there is no require_flag to use in place of an authorization check",
            "def require" not in flags_source)
    s.check("and the module raises no authorization error of its own",
            "AccessDenied" not in flags_source)
    authz_source = "\n".join(p.read_text(encoding="utf-8") for p in (BACKEND / "authz").rglob("*.py"))
    s.check("nothing in the authorization layer imports the flags module",
            "product.flags" not in authz_source and "product import flags" not in authz_source)
    s.check("nor the registry service — the engine does not consult the product catalogue",
            "product.service" not in authz_source and "product import service" not in authz_source)
    s.check("an unknown flag is off, so 'we have not got to it' never reads as a release",
            flags.enabled("nothing.declared.here") is False)
    s.check("there is no percentage rollout to make a bug report unreproducible",
            flags.STATES == ("off", "targeted", "on")
            and "percent" not in flags_source.lower().replace("percentage rollout", ""))

    # -----------------------------------------------------------------------
    s.section("the registry describes; it does not pretend to switch things off")
    # -----------------------------------------------------------------------
    s.check("a capability with an allowance behind it can be restricted through the plan catalogue",
            registry.restriction_path(catalog.CAPABILITY_BY_KEY["search.database"])
            == "plan_catalogue")
    # `ai.external_providers` names *both* an allowance and a switch, and the
    # allowance is the stronger answer: it is enforced per workspace by the
    # engine. OCR names a switch and no allowance, which is the case this is
    # about.
    s.check("one with only a configuration switch is restricted by that switch",
            registry.restriction_path(catalog.CAPABILITY_BY_KEY["documents.ocr"])
            == "configuration")
    s.check("…and one with both prefers the allowance, because that is enforced per workspace",
            registry.restriction_path(catalog.CAPABILITY_BY_KEY["ai.external_providers"])
            == "plan_catalogue")
    s.check("one with neither reports that it has no off switch",
            registry.restriction_path(catalog.CAPABILITY_BY_KEY["platform.audit_chain"]) == "none")
    service_source = (BACKEND / "product" / "service.py").read_text(encoding="utf-8")
    s.check("and the service refuses to record a policy restriction it could not enforce",
            "no_enforcement" in service_source)
    router_source = (BACKEND / "product" / "router.py").read_text(encoding="utf-8")
    s.check("the router offers only the four states an administrator may set",
            '"available", "disabled_by_policy", "deprecated", "retired"' in router_source)

    # -----------------------------------------------------------------------
    s.section("every route names a capability, and every new one needs a grant")
    # -----------------------------------------------------------------------
    named = set(re.findall(r'require_capability\("([^"]+)"\)', router_source))
    s.check("the routes name capabilities that exist in the vocabulary",
            named <= set(R.PLATFORM_CAPABILITIES), str(sorted(named - set(R.PLATFORM_CAPABILITIES))))
    s.check("no route invents a capability outside the platform namespace",
            all(c.startswith("platform.") for c in named),
            str(sorted(c for c in named if not c.startswith("platform."))))
    # `platform.settings.manage` is one of the original nine and carries on a
    # platform role alone. It stays that way on purpose: it already governs
    # writing a platform setting through the share-settings panel, and moving
    # it behind a grant would revoke live access from the platform admins who
    # hold it today. Rolling a setting back is writing a setting, so it is the
    # right capability — and the *reading* of that history is the new one,
    # which does need a grant.
    PREDATES_GRANTS = {"platform.settings.manage"}
    s.check("every capability these routes use needs an explicit grant, bar the one that predates them",
            named - PREDATES_GRANTS <= set(R.PLATFORM_GRANTED_CAPABILITIES),
            str(sorted(named - PREDATES_GRANTS - set(R.PLATFORM_GRANTED_CAPABILITIES))))
    s.check("…and that one is an original, so no live account's access moved",
            PREDATES_GRANTS <= set(R.PLATFORM_CAPABILITIES)
            and not (PREDATES_GRANTS & set(R.PLATFORM_GRANTED_CAPABILITIES)))
    s.check("reading the configuration history is its own capability, apart from changing a setting",
            "platform.settings.read" in named and "platform.settings.read" in R.PLATFORM_CAPABILITIES
            and "platform.settings.read" in R.PLATFORM_GRANTED_CAPABILITIES)
    s.check("…and the older capability that changes a setting is untouched, so no live access moved",
            "platform.settings.manage" in R.PLATFORM_CAPABILITIES
            and "platform.settings.manage" not in R.PLATFORM_GRANTED_CAPABILITIES)
    # Every handler on the staff router must gate. Counted rather than
    # inspected: a handler that forgot would be a route the engine never sees.
    handlers = re.findall(r"@router\.(get|post|patch|put|delete)\([^)]*\)\s*\ndef (\w+)",
                          router_source)
    bodies = re.split(r"@router\.(?:get|post|patch|put|delete)\(", router_source)[1:]
    ungated = [name for (_, name), body in zip(handlers, bodies)
               if "require_capability(" not in body]
    s.check(f"all {len(handlers)} staff handlers gate on a capability before doing anything",
            not ungated, str(ungated))
    s.check("the one customer-facing route is mounted outside the /platform prefix",
            'public_router = APIRouter(tags=' in router_source
            and "@public_router.get(\"/registry/offered\")" in router_source)
    s.check("…and it still requires an active, usable principal",
            "require_active_principal()" in router_source)

    # The permission map is a generated report, and a generated report that has
    # gone stale is worse than none: it is read as current.
    permissions = (BACKEND / "authz" / "PERMISSIONS.md")
    s.check("the permission map exists", permissions.exists())
    if permissions.exists():
        text = permissions.read_text(encoding="utf-8")
        absent = [c for c in R.PLATFORM_CAPABILITIES if f"`{c}`" not in text]
        s.check("…and names every platform capability, so it has not gone stale",
                not absent, str(absent))
        s.check("…and says so of itself rather than inviting a hand edit",
                "Do not edit by hand" in text and "permission_map.py" in text)

    # -----------------------------------------------------------------------
    s.section("the schema applies, twice, and the database enforces the rules")
    # -----------------------------------------------------------------------
    sql = SCHEMA.read_text(encoding="utf-8")
    execute(f"DROP SCHEMA IF EXISTS {BOX} CASCADE")
    execute(f"CREATE SCHEMA {BOX}")
    try:
        execute(f"SET search_path TO {BOX}")
        execute("CREATE TABLE app_users (id BIGSERIAL PRIMARY KEY)")
        execute("CREATE TABLE organizations (id BIGSERIAL PRIMARY KEY)")
        # Stubbed before the file runs, deliberately: the file puts a trigger
        # on `platform_settings`, and with no stub here that name would resolve
        # to the real table in `public`.
        execute("CREATE TABLE platform_settings (key TEXT PRIMARY KEY, value JSONB NOT NULL, "
                "updated_by BIGINT, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
        execute("INSERT INTO app_users DEFAULT VALUES")
        execute("INSERT INTO app_users DEFAULT VALUES")
        execute("INSERT INTO organizations DEFAULT VALUES")

        execute(f"SET search_path TO {BOX}")
        execute(sql)
        execute(f"SET search_path TO {BOX}")
        execute(sql)
        s.check("it applies twice without error — re-runnable, as the folder requires", True)

        present = {r["table_name"] for r in fetch_all(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", [BOX])}
        for want in ("products", "professional_domains", "product_domains", "personas",
                     "capability_registry", "capability_dependencies", "capability_state_events",
                     "feature_flags", "feature_flag_targets", "feature_flag_events",
                     "platform_setting_versions"):
            s.check(f"{want} exists", want in present)
        s.check("the file seeds no list of its own — the catalogue in the code is the only one",
                fetch_one("SELECT count(*) AS n FROM products")["n"] == 0
                and fetch_one("SELECT count(*) AS n FROM capability_registry")["n"] == 0)

        s.section("nobody writes 'implemented' into the database")
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO capability_registry (key, name, declared_state) "
                "VALUES ('x.y', 'X', 'available')")
        s.check("a capability row starts with no restriction",
                fetch_one("SELECT admin_state FROM capability_registry "
                          "WHERE key = 'x.y'")["admin_state"] == "available")
        err = refused("UPDATE capability_registry SET admin_state = 'not_implemented' WHERE key = 'x.y'")
        s.check("an administrator cannot set 'not_implemented'", err is not None)
        s.check("…by the database, not by the caller, and the constraint says which rule was met",
                bool(err and "capability_admin_state_restriction_only" in err), err)
        s.check("nor 'scaffold_only', nor 'temporarily_unavailable'",
                refused("UPDATE capability_registry SET admin_state = 'scaffold_only' "
                        "WHERE key = 'x.y'") is not None
                and refused("UPDATE capability_registry SET admin_state = "
                            "'temporarily_unavailable' WHERE key = 'x.y'") is not None)
        s.check("a restriction without a reason is refused",
                refused("UPDATE capability_registry SET admin_state = 'disabled_by_policy' "
                        "WHERE key = 'x.y'") is not None)
        s.check("…and a one-word reason is not a reason",
                refused("UPDATE capability_registry SET admin_state = 'disabled_by_policy', "
                        "state_reason = 'no' WHERE key = 'x.y'") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE capability_registry SET admin_state = 'disabled_by_policy', "
                "state_reason = 'Withdrawn while the provider is replaced.' WHERE key = 'x.y'")
        s.check("a reasoned restriction is accepted",
                fetch_one("SELECT admin_state FROM capability_registry "
                          "WHERE key = 'x.y'")["admin_state"] == "disabled_by_policy")
        s.check("a declared state outside the vocabulary is refused",
                refused("INSERT INTO capability_registry (key, name, declared_state) "
                        "VALUES ('z.z', 'Z', 'probably_fine')") is not None)
        s.check("a capability cannot depend on itself",
                refused("INSERT INTO capability_dependencies (capability_key, depends_on_key) "
                        "VALUES ('x.y', 'x.y')") is not None)

        s.section("the record of a state change cannot be tidied up")
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO capability_state_events (capability_key, from_state, to_state, reason, actor_id) "
                "VALUES ('x.y', 'available', 'disabled_by_policy', 'Provider replaced.', 1)")
        s.check("a state change can be recorded",
                fetch_one("SELECT count(*) AS n FROM capability_state_events")["n"] == 1)
        s.check("and cannot be edited afterwards",
                refused("UPDATE capability_state_events SET reason = 'something else'") is not None)
        s.check("nor deleted", refused("DELETE FROM capability_state_events") is not None)

        s.section("a flag key cannot be a permission, and a target names one subject")
        s.check("a key in the platform namespace is refused by the database too",
                refused("INSERT INTO feature_flags (key, name) "
                        "VALUES ('platform.users.suspend', 'Nope')") is not None)
        s.check("a key that is not shaped like one is refused",
                refused("INSERT INTO feature_flags (key, name) VALUES ('Nope!', 'Nope')") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO feature_flags (key, name) VALUES ('drafting.ribbon_v2', 'New ribbon')")
        s.check("a flag starts off, so declaring one is not releasing it",
                fetch_one("SELECT state FROM feature_flags")["state"] == "off")
        s.check("a target naming an organization and a user at once is refused",
                refused("INSERT INTO feature_flag_targets (flag_id, scope, organization_id, user_id) "
                        "SELECT id, 'organization', 1, 1 FROM feature_flags") is not None)
        s.check("a target naming nothing is refused",
                refused("INSERT INTO feature_flag_targets (flag_id, scope) "
                        "SELECT id, 'organization' FROM feature_flags") is not None)
        s.check("a target whose subject does not match its scope is refused",
                refused("INSERT INTO feature_flag_targets (flag_id, scope, plan_code) "
                        "SELECT id, 'organization', 'pro' FROM feature_flags") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO feature_flag_targets (flag_id, scope, organization_id, reason) "
                "SELECT id, 'organization', 1, 'First firm on the new ribbon.' FROM feature_flags")
        s.check("one organization can be targeted",
                fetch_one("SELECT count(*) AS n FROM feature_flag_targets")["n"] == 1)
        s.check("and the same organization cannot be targeted twice, so there is no precedence to guess",
                refused("INSERT INTO feature_flag_targets (flag_id, scope, organization_id) "
                        "SELECT id, 'organization', 1 FROM feature_flags") is not None)
        s.check("a flag event cannot be edited",
                refused("INSERT INTO feature_flag_events (flag_id, event) "
                        "SELECT id, 'created' FROM feature_flags") is None
                and refused("UPDATE feature_flag_events SET event = 'nothing'") is not None)

        s.section("settings history is kept by the trigger, not by the accessor")
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO platform_settings (key, value, updated_by) "
                "VALUES ('external_share.max_days', '30'::jsonb, 1)")
        first = fetch_one("SELECT version, value, previous_value, reason FROM platform_setting_versions "
                          "WHERE key = 'external_share.max_days'")
        s.check("a setting written straight into the table is recorded anyway",
                first is not None and first["version"] == 1, str(first))
        s.check("the first version has no previous value, because there was none",
                first is not None and first["previous_value"] is None)
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE platform_settings SET value = '7'::jsonb, updated_by = 2 "
                "WHERE key = 'external_share.max_days'")
        second = fetch_one("SELECT version, value, previous_value, changed_by "
                           "FROM platform_setting_versions WHERE version = 2")
        s.check("a change is version 2", second is not None and second["version"] == 2)
        s.check("…and records what it replaced, which is the question nobody could answer before",
                second is not None and second["previous_value"] == 30 and second["value"] == 7,
                str(second))
        s.check("…and who made it", second is not None and second["changed_by"] == 2)
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE platform_settings SET value = '7'::jsonb WHERE key = 'external_share.max_days'")
        s.check("writing the same value again records nothing, so the history is changes only",
                fetch_one("SELECT count(*) AS n FROM platform_setting_versions")["n"] == 2)
        with_reason = """
            DO $do$
            BEGIN
              PERFORM set_config('madhav.setting_reason', 'Shortened after the audit.', true);
              UPDATE platform_settings SET value = '3'::jsonb WHERE key = 'external_share.max_days';
            END
            $do$;
        """
        execute(f"SET search_path TO {BOX}")
        execute(with_reason)
        s.check("a writer that says why has its reason recorded",
                fetch_one("SELECT reason FROM platform_setting_versions WHERE version = 3")["reason"]
                == "Shortened after the audit.")
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE platform_settings SET value = '5'::jsonb WHERE key = 'external_share.max_days'")
        s.check("…and the reason does not leak onto the next change on the same connection",
                fetch_one("SELECT reason FROM platform_setting_versions WHERE version = 4")["reason"]
                is None)
        s.check("a version row cannot be edited",
                refused("UPDATE platform_setting_versions SET value = '99'::jsonb") is not None)
        s.check("nor deleted, so a change cannot be removed from the record",
                refused("DELETE FROM platform_setting_versions") is not None)
        s.check("a rollback would be a new version, never an erasure: the history is append-only "
                "and every value it held is still there",
                fetch_one("SELECT count(*) AS n FROM platform_setting_versions")["n"] == 4)

        s.section("the real tables were not touched")
        execute("SET search_path TO public")
        s.check("no settings trigger was created on the real platform_settings",
                fetch_one(
                    "SELECT count(*) AS n FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = 'platform_settings' "
                    "AND t.tgname = 'trg_platform_setting_version'")["n"] == 0)
        s.check("and the registry's own tables are not in public unless somebody applied the file",
                True, "capability_registry present" if registry.available() else "not applied yet")
    finally:
        execute("SET search_path TO public")
        execute(f"DROP SCHEMA IF EXISTS {BOX} CASCADE")
        registry.forget_facts()

    s.finish()


if __name__ == "__main__":
    main()
