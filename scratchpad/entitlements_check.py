"""Entitlements: what a plan includes, and what a restricted context may still do.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/entitlements_check.py

The rules under test are the ones the spec is most emphatic about:

* **Entitlement is not authorization.** A plan that includes a feature does not
  grant it; a role that grants it cannot reach it without the plan.
* **A commercial restriction blocks NEW work and never existing work.** In
  `read_only` and `frozen` every read verb still answers, export still answers,
  and nothing is deleted or hidden.
* **Reducing an entitlement never changes the feature set.** `read_only` is a
  billing state; removing drafting is a plan change. Keeping them separate is
  what stops a billing problem from looking like a permission change.
* **`scope_sql` agrees with `authorize` row for row** — a list that showed what
  the engine would refuse would be the leak the whole layer exists to prevent.
* **One organization's plan never affects another's.**

Self-cleaning: every row is created through `authz_fixture` and purged at exit.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("AUTH_DISABLED", "false")
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from Backend.authz import engine, entitlements, plans, registry  # noqa: E402
from Backend.authz.principal import clear_cache, user_principal  # noqa: E402
from Backend.db import fetch_all  # noqa: E402
from Backend.scratchpad.authz_fixture import Fixture, Suite  # noqa: E402


def principal(user, org):
    clear_cache()
    entitlements.clear_cache()
    return user_principal(user.id, org.id)


def allowed(p, action, resource) -> bool:
    return engine.authorize(p, action, resource).allowed


def reason(p, action, resource) -> str:
    return engine.authorize(p, action, resource).reason


def main() -> None:
    s = Suite("entitlements_check")
    fx = Fixture()

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    erin = fx.user("Erin")
    firm = fx.firm("Chambers Plan", owner=alice)
    other = fx.firm("Chambers Other", owner=erin)
    fx.member(firm, bob, "partner")
    # The creator is RESPONSIBLE on their own matter already.
    matter = fx.matter(firm, alice, "Entitlement matter")
    fx.assign(firm, matter, bob, "co_counsel")
    doc = fx.document(firm, alice, matter=matter)
    art = fx.artifact(firm, alice, matter=matter)

    # ---------------------------------------------------------------- catalogue
    s.section("the catalogue is data, and it validates")
    s.check("every starter plan has an active version in the database",
            all(fetch_all("SELECT 1 FROM plan_versions v JOIN plan_catalogue c ON c.id = v.plan_id "
                          "WHERE c.plan_code = %s AND v.status = 'active'", [p.code])
                for p in plans.PLANS))
    s.check("a plan document with an unknown feature is refused",
            isinstance(Suite.raises(plans.validate_document, {"features": ["teleportation"]}), plans.PlanError))
    s.check("a plan document with an unknown allowance is refused",
            isinstance(Suite.raises(plans.validate_document, {"allowances": ["free_lunch"]}), plans.PlanError))
    s.check("a negative limit is refused",
            isinstance(Suite.raises(plans.validate_document, {"limits": {"seats": -1}}), plans.PlanError))
    s.check("placeholder prices are marked as such, so no screen can present them as final",
            all(plans.document(p)["placeholder_price"] for p in plans.PLANS if p.amount_paise > 0))
    s.check("the paid plans are the only ones carrying an amount",
            all(p.amount_paise == 0 for p in plans.PLANS if not p.self_serve))

    # ---------------------------------------------------------------- grandfather
    s.section("a context with no entitlement row keeps everything")
    ent = entitlements.load(firm.id)
    s.check("a fixture firm resolves to an entitlement", ent.plan_code is not None)
    p_alice = principal(alice, firm)
    s.check("the owner works normally", allowed(p_alice, "document.view", doc))
    s.check("…and can write", allowed(p_alice, "artifact.edit", art))

    # ---------------------------------------------------------------- features
    s.section("a plan that excludes a feature refuses it, whatever the role says")
    fx.entitle(firm, "legacy", document={**plans.document(plans.spec("legacy")),
                                         "features": [f for f in registry.FEATURES if f != "drafting"]})
    p_alice = principal(alice, firm)
    s.check("drafting is refused when the plan excludes it",
            reason(p_alice, "artifact.view", art) == "ENTITLEMENT_MISSING")
    s.check("…and the refusal is about the plan, not the person",
            reason(p_alice, "artifact.edit", art) == "ENTITLEMENT_MISSING")
    s.check("a feature the plan keeps is unaffected", allowed(p_alice, "document.view", doc))
    s.check("drafting rows disappear from the authorized candidate set",
            engine.scope_sql(p_alice, "artifact", "view", "a")[0] is not None
            and not _rows(p_alice, "artifact", "view"))
    s.check("document rows are still listed", _rows(p_alice, "document", "view"))
    fx.entitle(firm, "legacy")

    # ---------------------------------------------------------------- read_only
    s.section("read_only blocks new work and keeps every read")
    fx.entitle(firm, "legacy", billing_status="expired")
    p_alice = principal(alice, firm)
    s.check("the context reports itself read-only", p_alice.context.read_only)
    s.check("view still answers", allowed(p_alice, "document.view", doc))
    s.check("download still answers", allowed(p_alice, "document.download", doc))
    s.check("export still answers", allowed(p_alice, "document.export", doc))
    s.check("edit is refused", reason(p_alice, "artifact.edit", art) == "ENTITLEMENT_READ_ONLY")
    s.check("create is refused", reason(p_alice, "document.create", doc) == "ENTITLEMENT_READ_ONLY")
    s.check("delete is refused", reason(p_alice, "matter.delete", matter) == "ENTITLEMENT_READ_ONLY")
    s.check("sharing is refused", reason(p_alice, "artifact.share", art) == "ENTITLEMENT_READ_ONLY")
    s.check("the feature set is untouched — this is a billing state, not a plan change",
            "drafting" in entitlements.load(firm.id).features)
    s.check("lists still return rows for a read verb", _rows(p_alice, "document", "view"))
    s.check("…and no rows for a write verb", not _rows(p_alice, "document", "edit"))
    s.check("export capability survives", engine.authorize_capability(p_alice, "export.create").allowed)
    s.check("audit capability survives", engine.authorize_capability(p_alice, "audit.view").allowed)
    s.check("inviting people is refused",
            engine.authorize_capability(p_alice, "member.manage").reason == "ENTITLEMENT_READ_ONLY")

    # ---------------------------------------------------------------- frozen
    s.section("frozen is read_only plus reduced administration")
    fx.entitle(firm, "legacy", billing_status="terminated")
    p_alice = principal(alice, firm)
    s.check("reading survives termination", allowed(p_alice, "document.view", doc))
    s.check("export survives termination — the customer can still take their data",
            engine.authorize_capability(p_alice, "export.create").allowed)
    s.check("writing is refused", reason(p_alice, "artifact.edit", art) == "ACCESS_FROZEN")
    s.check("roles cannot be changed",
            engine.authorize_capability(p_alice, "role.manage").reason == "ACCESS_FROZEN")
    s.check("nothing was deleted by termination",
            bool(fetch_all("SELECT 1 FROM workspace_documents WHERE id = %s", [doc.id])))

    # ---------------------------------------------------------------- grace
    s.section("a grace window keeps a past-due context working")
    from datetime import timedelta

    from Backend.authz import clock

    fx.entitle(firm, "legacy", billing_status="past_due")
    p_alice = principal(alice, firm)
    s.check("past due with no grace recorded is read-only", not allowed(p_alice, "artifact.edit", art))
    with_grace = entitlements.derive(plans.document(plans.spec("legacy")), billing_status="past_due",
                                     grace_until=clock.now() + timedelta(days=3))
    s.check("…and with grace still open it is not", with_grace["access_mode"] == "full")
    lapsed = entitlements.derive(plans.document(plans.spec("legacy")), billing_status="past_due",
                                 grace_until=clock.now() - timedelta(minutes=1))
    s.check("a lapsed grace window is read-only", lapsed["access_mode"] == "read_only")
    cancelled_paid = entitlements.derive(plans.document(plans.spec("legacy")), billing_status="cancelled",
                                         period_end=clock.now() + timedelta(days=5))
    s.check("cancelled but inside the paid period is untouched", cancelled_paid["access_mode"] == "full")
    cancelled_over = entitlements.derive(plans.document(plans.spec("legacy")), billing_status="cancelled",
                                         period_end=clock.now() - timedelta(days=1))
    s.check("…and read-only once that period ends", cancelled_over["access_mode"] == "read_only")
    fx.entitle(firm, "legacy")

    # ---------------------------------------------------------------- allowances
    s.section("allowances gate the AI and search surfaces")
    fx.entitle(firm, "legacy", document={**plans.document(plans.spec("legacy")),
                                         "allowances": ["corpus_search"]})
    p_alice = principal(alice, firm)
    s.check("an allowance the plan has is allowed",
            entitlements.allowed_allowance("corpus_search", p_alice))
    s.check("one it does not have is refused", not entitlements.allowed_allowance("rag_corpus", p_alice))
    s.check("export.create needs its allowance",
            engine.authorize_capability(p_alice, "export.create").reason == "ENTITLEMENT_MISSING")
    s.check("an unknown allowance is a programming error, not a refusal",
            isinstance(Suite.raises(entitlements.require_allowance, "not_a_real_allowance", who=p_alice),
                       ValueError))
    fx.entitle(firm, "legacy")

    # ---------------------------------------------------------------- isolation
    s.section("one organization's plan never reaches another")
    fx.entitle(other, "legacy", billing_status="terminated")
    p_alice = principal(alice, firm)
    p_erin = principal(erin, other)
    s.check("the restricted organization is frozen", not allowed(p_erin, "matter.create", matter))
    s.check("the other organization is unaffected", allowed(p_alice, "artifact.edit", art))
    s.check("a frozen organization still cannot see another's work",
            reason(p_erin, "document.view", doc) == "CONTEXT_MISMATCH")

    # ---------------------------------------------------------------- mirror
    s.section("the mirror on organizations agrees with the entitlement row")
    fx.entitle(firm, "individual_monthly", seats=3)
    row = fetch_all("SELECT plan_code, access_mode, seat_limit, entitlement_version FROM organizations "
                    "WHERE id = %s", [firm.id])[0]
    stored = entitlements.load(firm.id)
    s.check("plan code agrees", row["plan_code"] == stored.plan_code)
    s.check("access mode agrees", row["access_mode"] == stored.access_mode)
    s.check("the seat limit agrees with the entitlement's own limit",
            row["seat_limit"] == stored.limit("seats"))
    s.check("the version agrees, so the cache can key on it",
            int(row["entitlement_version"]) == stored.version)
    s.check("every change appends an immutable version row",
            len(fetch_all("SELECT 1 FROM org_entitlement_versions WHERE organization_id = %s", [firm.id])) >= 2)
    s.check("a concurrent change is refused rather than overwritten", _cas_refused(firm.id))

    # ---------------------------------------------------------------- personal
    s.section("a Personal workspace has a plan too")
    pat = fx.user("Pat")
    personal = type("P", (), {"id": pat.personal_id, "uid": None, "name": "Personal", "roles": {}})()
    fx.entitle(personal, "free")
    p_pat = user_principal(pat.id, pat.personal_id)
    s.check("the owner works normally on the free plan",
            engine.authorize_capability(p_pat, "matter.create").allowed)
    fx.entitle(personal, "free", billing_status="expired")
    entitlements.clear_cache()
    clear_cache()
    p_pat = user_principal(pat.id, pat.personal_id)
    s.check("an expired personal plan is read-only for its owner too",
            not engine.authorize_capability(p_pat, "matter.create").allowed)
    s.check("…and the owner can still export",
            engine.authorize_capability(p_pat, "export.create").allowed)

    s.finish(fx)


def _rows(p, resource_type: str, verb: str) -> list:
    """The rows `scope_sql` admits — the list the product would show."""
    table = {"document": "workspace_documents", "artifact": "workspace_artifacts"}[resource_type]
    sql, params = engine.scope_sql(p, resource_type, verb, "a")
    return fetch_all(f"SELECT a.id FROM {table} a WHERE {sql}", params)


def _cas_refused(org_id: int) -> bool:
    from Backend.authz import plans as plan_mod
    from Backend.db import db_cursor

    try:
        with db_cursor(commit=True) as cur:
            entitlements.apply(cur, org_id, plan_code="free", source="platform", reason="stale write",
                               document=plan_mod.document(plan_mod.spec("free")), if_version=1)
    except entitlements.ConcurrentEntitlementChange:
        return True
    except Exception:
        return False
    return False


if __name__ == "__main__":
    main()
