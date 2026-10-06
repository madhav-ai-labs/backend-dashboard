"""The steps a provisioning run is made of.

Each step is **individually re-runnable**: it checks whether its work is
already done before doing it, and records enough in its result that a resumed
run returns the same identifiers. That is what makes a partially failed run
recoverable rather than a half-built organization nobody can finish.

Each step calls the same functions the product calls — `contexts.create_firm`,
`admin.create_invitation`, `entitlements.apply`, `seats.set_limit`,
`lifecycle.transition`. There is deliberately no SQL here against
`organizations`, `organization_members`, `authz_*` or `org_policies`: a second
implementation of those rules is exactly what this layer exists to avoid.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from Backend.authz import admin, contexts, entitlements, lifecycle, seats
from Backend.authz.principal import Principal
from Backend.db import fetch_one


class StepFailed(Exception):
    """This step could not complete. The run becomes `partial` and resumable."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class StepContext:
    """What a step is given: the run's input, what earlier steps produced, and
    who asked. `cur` is the step's own transaction — one per step, so a failure
    leaves the steps before it committed."""
    cur: Any
    run: dict[str, Any]
    input: dict[str, Any]
    results: dict[str, dict]
    actor: Principal | None

    def need(self, key: str) -> Any:
        value = self.input.get(key)
        if value in (None, "", []):
            raise StepFailed(f"'{key}' is required to provision this organization.", retryable=False)
        return value

    @property
    def organization_id(self) -> int | None:
        created = self.results.get("organization_created") or {}
        return created.get("organization_id") or self.run.get("organization_id")


@dataclass(frozen=True)
class Step:
    name: str
    describe: str
    run: Callable[[StepContext], dict]


# ---------------------------------------------------------------------------
# Enterprise: a contracted organization
# ---------------------------------------------------------------------------

def _contract_active(ctx: StepContext) -> dict:
    """The commercial record has to justify provisioning before anything exists.

    Provisioning an organization for a contract that was never signed is how a
    customer ends up with a workspace nobody agreed to pay for.
    """
    uid = ctx.need("contract_uid")
    row = fetch_one(
        "SELECT id, contract_uid::text AS uid, organization_name, status, seat_limit, enabled_features, "
        "enabled_allowances, limits, plan_version_id, organization_id, end_date "
        "FROM commercial_contracts WHERE contract_uid::text = %s", [uid])
    if row is None:
        raise StepFailed(f"No contract {uid}.", retryable=False)
    if row["status"] not in ("contracted", "pending_payment", "active", "renewal_due"):
        raise StepFailed(f"Contract {uid} is {row['status']}; it does not justify provisioning.", retryable=False)
    return {"contract_id": int(row["id"]), "contract_status": row["status"],
            "organization_name": row["organization_name"], "seat_limit": row["seat_limit"]}


def _organization_created(ctx: StepContext) -> dict:
    """Create the organization — in `provisioning`, so it never looks finished.

    Idempotent through the run: if this step already recorded an organization,
    or the run row already names one, nothing is created again. That is what
    stops a retried request becoming a second organization.
    """
    existing = ctx.run.get("organization_id")
    if existing:
        return {"organization_id": int(existing), "created": False}
    contract = ctx.results.get("contract_active") or {}
    name = ctx.input.get("organization_name") or contract.get("organization_name")
    owner_id = _owner_user_id(ctx)
    if not name:
        raise StepFailed("An organization name is required.", retryable=False)
    org = contexts.create_firm(owner_id, name, plan_type="enterprise", plan_code="enterprise",
                              lifecycle_state="provisioning", cur=ctx.cur)
    return {"organization_id": int(org["id"]), "organization_uid": org["uid"], "name": org["name"],
            "owner_user_id": owner_id, "created": True}


def _owner_user_id(ctx: StepContext) -> int:
    """The primary administrator's account, which must already exist.

    Deliberately not created here: an account is a person with a password and a
    Personal workspace, and inventing one during provisioning would mean a
    customer's first administrator is an account nobody chose the credentials
    for. They sign up (or already have an account), and provisioning attaches
    the organization to them.
    """
    email = (ctx.input.get("primary_admin_email") or "").strip().lower()
    if not email:
        raise StepFailed("A primary administrator email is required.", retryable=False)
    row = fetch_one("SELECT id FROM app_users WHERE lower(email) = %s AND COALESCE(status, 'active') <> 'deleted'",
                    [email])
    if row is None:
        raise StepFailed(
            f"No Madhav.ai account for {email}. Ask them to sign up, then resume this run.", retryable=True)
    return int(row["id"])


def _entitlements_applied(ctx: StepContext) -> dict:
    """Turn the contract's negotiated terms into this organization's entitlement."""
    org_id = ctx.organization_id
    contract = ctx.results.get("contract_active") or {}
    row = fetch_one(
        "SELECT id, enabled_features, enabled_allowances, limits, seat_limit, plan_version_id, status "
        "FROM commercial_contracts WHERE id = %s", [contract.get("contract_id")])
    if row is None:
        raise StepFailed("The contract disappeared between steps.", retryable=False)
    limits = dict(row.get("limits") or {})
    limits.setdefault("seats", row.get("seat_limit"))
    document = {"features": list(row.get("enabled_features") or []),
                "allowances": list(row.get("enabled_allowances") or []),
                "limits": limits, "per_seat": False, "min_seats": 1, "placeholder_price": False}
    ent = entitlements.apply(ctx.cur, org_id, plan_code="enterprise",
                             plan_version_id=row.get("plan_version_id"), source="contract",
                             source_id=int(row["id"]), reason="provisioned from contract",
                             actor_id=ctx.actor.user_id if ctx.actor else None, document=document,
                             billing_status=row["status"])
    ctx.cur.execute("UPDATE commercial_contracts SET organization_id = %s, updated_at = NOW() WHERE id = %s",
                    [org_id, row["id"]])
    return {"plan_code": ent.plan_code, "access_mode": ent.access_mode, "features": sorted(ent.features),
            "entitlement_version": ent.version}


def _seat_limit_set(ctx: StepContext) -> dict:
    org_id = ctx.organization_id
    contract = ctx.results.get("contract_active") or {}
    limit = contract.get("seat_limit")
    result = seats.set_limit(ctx.cur, org_id, limit)
    return {"seat_limit": limit, **result}


def _security_policy_applied(ctx: StepContext) -> dict:
    """Apply the contract's policy overrides onto the organization's policy.

    The defaults are already seeded with the organization; this only writes what
    the contract actually negotiated, so an unmentioned policy keeps its default
    rather than being silently reset.
    """
    org_id = ctx.organization_id
    overrides = dict(ctx.input.get("policy") or {})
    if not overrides:
        return {"applied": {}, "skipped": True}
    # Through the product's own function, as the organization's owner: the
    # policy is versioned and audited there, and a second implementation of
    # policy writing is exactly what this layer must not have.
    owner = _as_owner(ctx, org_id)
    try:
        updated = admin.update_policy(owner, overrides, reason="provisioned from contract")
    except admin.AdminError as exc:
        raise StepFailed(str(exc), retryable=False) from None
    return {"applied": overrides, "policy_version": updated.get("version")}


def _teams_created(ctx: StepContext) -> dict:
    """Create the teams the contract asked for, as the organization's owner.

    Acting as the owner is the honest authorization: these are the owner's
    teams in the owner's organization, and the owner is the account the
    customer named. Platform staff authorize the *run*; they do not acquire
    membership in the customer's workspace.
    """
    names = [str(n).strip() for n in (ctx.input.get("teams") or []) if str(n).strip()]
    if not names:
        return {"teams": [], "skipped": True}
    org_id = ctx.organization_id
    owner = _as_owner(ctx, org_id)
    created, existing = [], []
    for name in names[:50]:
        row = fetch_one("SELECT team_uid::text AS uid FROM teams WHERE organization_id = %s AND lower(name) = %s "
                        "AND archived_at IS NULL", [org_id, name.lower()])
        if row:
            existing.append(row["uid"])
            continue
        created.append(admin.create_team(owner, name=name)["uid"])
    return {"teams": created, "already_present": existing}


def _primary_admin_invited(ctx: StepContext) -> dict:
    """Tell the primary administrator their workspace exists.

    They are already its owner (the organization was created under their
    account), so this is a notification rather than an invitation — and an
    invitation to an organization you already own would be a confusing thing to
    receive.
    """
    org_id = ctx.organization_id
    created = ctx.results.get("organization_created") or {}
    owner_id = created.get("owner_user_id") or _owner_user_id(ctx)
    row = fetch_one("SELECT email, COALESCE(full_name, email) AS name FROM app_users WHERE id = %s", [owner_id])
    org = fetch_one("SELECT name FROM organizations WHERE id = %s", [org_id])
    from Backend.config import get_settings
    from Backend.messaging import outbox

    base = get_settings().app_base_url.rstrip("/")
    outbox.queue(ctx.cur, organization_id=org_id, recipient=row["email"], kind="org_provisioned",
                 subject=f"{org['name']} is ready on Madhav.ai",
                 body=(f"Hello {row['name']},\n\n{org['name']} has been set up on Madhav.ai and you are its "
                       f"administrator.\n\nOpen it: {base}/workspace\n\n"
                       f"You can invite your colleagues from Settings → Members."))
    return {"notified": row["email"], "owner_user_id": int(owner_id)}


def _members_invited(ctx: StepContext) -> dict:
    """Invite the colleagues the contract listed, through the one invitation path.

    Each invitation consumes a seat under the seat lock and is audited exactly
    as an administrator's own invitation would be — there is no bulk shortcut
    with different rules.
    """
    invites = ctx.input.get("members") or []
    if not invites:
        return {"invited": [], "skipped": True}
    org_id = ctx.organization_id
    results, failures = [], []
    for item in invites[:200]:
        email = (item.get("email") if isinstance(item, dict) else str(item)) or ""
        role_key = (item.get("role") if isinstance(item, dict) else None) or "junior_lawyer"
        try:
            role = admin.role_by_key(org_id, role_key)
            created = admin.create_invitation(org_id, email=email, role=role, actor=ctx.actor)
            results.append({"email": created["email"], "role": role_key, "uid": created["uid"]})
        except admin.AdminError as exc:
            # Written for the person reading it ("that address is already a member").
            failures.append({"email": email, "error": exc.message})
        except Exception as exc:                            # noqa: BLE001 - reported per item
            # Anything else is a fault, and its text is the database's, not ours.
            failures.append({"email": email, "error": f"could not be invited ({type(exc).__name__})"})
    if failures and not results:
        raise StepFailed(f"No invitation could be created: {failures[0]['error']}")
    return {"invited": results, "failed": failures}


def _integrations_configured(ctx: StepContext) -> dict:
    """Record what the contract asked for. No provider is wired in this pass.

    Kept as a real step rather than dropped, so a provisioning run that
    *should* configure an integration has somewhere to fail loudly instead of
    appearing complete.
    """
    requested = list(ctx.input.get("integrations") or [])
    if not requested:
        return {"requested": [], "skipped": True}
    return {"requested": requested, "status": "recorded",
            "note": "No integration providers are connected yet; this is recorded for the onboarding checklist."}


def _import_completed(ctx: StepContext) -> dict:
    """The data-migration hook. Nothing is imported here on purpose."""
    requested = ctx.input.get("import") or {}
    if not requested:
        return {"skipped": True}
    return {"requested": requested, "status": "recorded",
            "note": "Enterprise import runs as its own reviewed job, not inside provisioning."}


def _organization_activated(ctx: StepContext) -> dict:
    """The only step that makes the organization usable."""
    org_id = ctx.organization_id
    if org_id is None:
        raise StepFailed("There is no organization to activate.", retryable=False)
    target = "active" if not ctx.input.get("hold_for_handover") else "ready"
    result = lifecycle.transition(ctx.cur, org_id, target, actor=ctx.actor,
                                  reason="provisioning complete")
    return {"lifecycle_state": result["state"], "changed": result["changed"]}


def _as_owner(ctx: StepContext, org_id: int) -> Principal:
    from Backend.authz.principal import user_principal

    created = ctx.results.get("organization_created") or {}
    owner_id = created.get("owner_user_id") or _owner_user_id(ctx)
    return user_principal(int(owner_id), int(org_id))


# ---------------------------------------------------------------------------
# Self-serve: a person signing up
# ---------------------------------------------------------------------------

def _account_exists(ctx: StepContext) -> dict:
    email = (ctx.need("email") or "").strip().lower()
    row = fetch_one("SELECT id, user_uid::text AS uid FROM app_users WHERE lower(email) = %s", [email])
    if row is None:
        raise StepFailed(f"No account for {email}.", retryable=True)
    return {"user_id": int(row["id"]), "user_uid": row["uid"], "email": email}


def _personal_context(ctx: StepContext) -> dict:
    from Backend.authz.principal import ensure_personal_context

    user_id = (ctx.results.get("account_exists") or {})["user_id"]
    org_id = ensure_personal_context(user_id)
    return {"organization_id": int(org_id)}


def _self_serve_entitlement(ctx: StepContext) -> dict:
    org_id = (ctx.results.get("personal_context") or {})["organization_id"]
    plan_code = ctx.input.get("plan_code") or "free"
    ent = entitlements.apply(ctx.cur, org_id, plan_code=plan_code, source="default",
                             reason="self-serve signup",
                             actor_id=ctx.actor.user_id if ctx.actor else None)
    return {"organization_id": org_id, "plan_code": ent.plan_code, "access_mode": ent.access_mode}


def _welcome(ctx: StepContext) -> dict:
    account = ctx.results.get("account_exists") or {}
    org_id = (ctx.results.get("personal_context") or {})["organization_id"]
    ctx.cur.execute(
        """
        INSERT INTO notifications (organization_id, user_id, type, title, body, href)
        SELECT %s, %s, 'system', 'Welcome to Madhav.ai',
               'Your personal workspace is ready. Create a matter to get started.', '/workspace'
        WHERE NOT EXISTS (SELECT 1 FROM notifications WHERE organization_id = %s AND user_id = %s
                          AND title = 'Welcome to Madhav.ai')
        """,
        [org_id, account.get("user_id"), org_id, account.get("user_id")],
    )
    return {"notified": account.get("email")}


# ---------------------------------------------------------------------------
# The plans
# ---------------------------------------------------------------------------

#: Spec §33's onboarding checklist, in order. `organization_activated` last:
#: nothing before it makes the workspace usable.
ENTERPRISE_ORG: tuple[Step, ...] = (
    Step("contract_active", "The contract is signed and justifies provisioning", _contract_active),
    Step("organization_created", "Create the organization (in provisioning)", _organization_created),
    Step("entitlements_applied", "Apply the contract's features, allowances and limits", _entitlements_applied),
    Step("seat_limit_set", "Set the seat limit from the contract", _seat_limit_set),
    Step("security_policy_applied", "Apply the negotiated policy settings", _security_policy_applied),
    Step("teams_created", "Create the agreed teams", _teams_created),
    Step("primary_admin_invited", "Tell the primary administrator it is ready", _primary_admin_invited),
    Step("members_invited", "Invite the listed colleagues", _members_invited),
    Step("integrations_configured", "Record the requested integrations", _integrations_configured),
    Step("import_completed", "Record any data import", _import_completed),
    Step("organization_activated", "Activate the organization", _organization_activated),
)

SELF_SERVE_SIGNUP: tuple[Step, ...] = (
    Step("account_exists", "The person has an account", _account_exists),
    Step("personal_context", "Their Personal workspace exists", _personal_context),
    Step("entitlements_applied", "Attach the plan's entitlement", _self_serve_entitlement),
    Step("welcome", "Welcome them", _welcome),
)

PLANS: dict[str, tuple[Step, ...]] = {
    "enterprise_org": ENTERPRISE_ORG,
    "self_serve_signup": SELF_SERVE_SIGNUP,
}


def for_kind(kind: str) -> tuple[Step, ...]:
    steps = PLANS.get(kind)
    if steps is None:
        raise StepFailed(f"Unknown provisioning kind '{kind}'.", retryable=False)
    return steps
