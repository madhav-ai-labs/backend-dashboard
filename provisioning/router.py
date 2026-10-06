"""Platform provisioning endpoints — Madhav.ai staff only.

    GET  /platform/provisioning/runs                 recent runs
    POST /platform/provisioning/runs                 start (or resume) a run
    GET  /platform/provisioning/runs/{uid}           one run, step by step
    POST /platform/provisioning/runs/{uid}/resume    re-run what has not succeeded
    POST /platform/provisioning/plan                 what a run would do (writes nothing)

    GET/POST/PATCH /platform/contracts               the enterprise contract record
    GET/PATCH      /platform/plans                   the plan catalogue and its versions
    GET            /platform/enquiries               who asked about Enterprise

Every route is `platform.provisioning.run` or `platform.commercial.manage`,
which only a platform **admin** holds — an organization's own administrators
can never reach any of this, and the engine refuses it rather than the router.
The console and `Backend/scripts/provision.py` both come through here.
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.authz import guard, plans as plan_catalogue
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.provisioning import diagnostics, service
from Backend.provisioning.service import ProvisioningError
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform", tags=["Platform provisioning"])


def _current():
    return guard.principal()


class RunRequest(StrictModel):
    kind: Literal["enterprise_org", "self_serve_signup"]
    # The caller's stable key. The same key never provisions twice.
    idempotency_key: str = Field(min_length=3, max_length=200)
    input: dict[str, Any] = Field(default_factory=dict)
    dry_run: bool = False


@router.get("/provisioning/runs")
def list_runs(kind: str | None = Query(default=None, max_length=64),
              status: str | None = Query(default=None, max_length=32),
              limit: int = Query(50, ge=1, le=200)):
    return {"results": service.list_runs(_current(), kind=kind, status=status, limit=limit)}


@router.post("/provisioning/runs", status_code=201)
def start_run(payload: RunRequest):
    return service.start(_current(), kind=payload.kind, idempotency_key=payload.idempotency_key,
                         input_data=payload.input, dry_run=payload.dry_run)


@router.get("/provisioning/runs/{uid}")
def get_run(uid: str):
    return service.get(_current(), uid)


@router.post("/provisioning/runs/{uid}/resume")
def resume_run(uid: str):
    return service.resume(_current(), uid)


class PlanRequest(StrictModel):
    kind: Literal["enterprise_org", "self_serve_signup"]
    input: dict[str, Any] = Field(default_factory=dict)


@router.post("/provisioning/plan")
def plan_run(payload: PlanRequest):
    """What a run would do. Writes nothing, so it is safe to call on anything."""
    guard.require_capability("platform.provisioning.run")
    return service.plan(payload.kind, payload.input)


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------

class ContractCreate(StrictModel):
    organization_name: str = Field(min_length=2, max_length=200)
    contract_ref: str | None = Field(default=None, max_length=120)
    seat_limit: int | None = Field(default=None, ge=0, le=100000)
    storage_gb: int | None = Field(default=None, ge=0, le=1000000)
    enabled_features: list[str] | None = None
    enabled_allowances: list[str] | None = None
    limits: dict[str, Any] | None = None
    support_tier: str = Field(default="standard", max_length=40)
    billing_frequency: Literal["monthly", "quarterly", "annual", "one_time", "custom"] = "annual"
    amount_paise: int = Field(default=0, ge=0)
    currency: str = Field(default="INR", max_length=8)
    grace_days: int | None = Field(default=None, ge=0, le=365)
    start_date: str | None = None
    end_date: str | None = None
    custom_terms: str = Field(default="", max_length=20000)
    enquiry_uid: str | None = None


class ContractPatch(StrictModel):
    status: Literal["draft", "quoted", "contracted", "pending_payment", "active", "renewal_due",
                    "past_due", "grace_period", "suspended", "cancelled", "expired", "terminated"] | None = None
    seat_limit: int | None = Field(default=None, ge=0, le=100000)
    enabled_features: list[str] | None = None
    enabled_allowances: list[str] | None = None
    limits: dict[str, Any] | None = None
    end_date: str | None = None
    custom_terms: str | None = Field(default=None, max_length=20000)
    reason: str | None = Field(default=None, max_length=500)


@router.get("/contracts")
def list_contracts(status: str | None = Query(default=None, max_length=32),
                   limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.commercial.manage")
    where, params = ["true"], []
    if status:
        where.append("c.status = %s")
        params.append(status)
    rows = fetch_all(
        f"""
        SELECT c.contract_uid::text AS uid, c.contract_ref, c.organization_name, c.status, c.seat_limit,
               c.storage_gb, c.support_tier, c.billing_frequency, c.amount_paise, c.currency,
               c.start_date, c.end_date, c.created_at, c.updated_at,
               o.org_uid::text AS organization_uid, o.lifecycle_state, o.access_mode,
               (SELECT count(*) FROM organization_members m WHERE m.organization_id = c.organization_id
                  AND m.status IN ('active','suspended')) AS members
        FROM commercial_contracts c LEFT JOIN organizations o ON o.id = c.organization_id
        WHERE {' AND '.join(where)} ORDER BY c.created_at DESC LIMIT %s
        """,
        [*params, limit],
    )
    return {"results": to_jsonable([dict(r) for r in rows])}


@router.post("/contracts", status_code=201)
def create_contract(payload: ContractCreate):
    """Record a negotiated contract. Provisioning reads it; it grants nothing itself."""
    p = guard.require_capability("platform.commercial.manage") and guard.principal()
    from Backend.authz import registry

    features = payload.enabled_features if payload.enabled_features is not None else list(registry.FEATURES)
    allowances = (payload.enabled_allowances if payload.enabled_allowances is not None
                  else list(registry.ALLOWANCES))
    unknown = [f for f in features if f not in registry.FEATURES] + \
              [a for a in allowances if a not in registry.ALLOWANCES]
    if unknown:
        raise HTTPException(status_code=422, detail={"code": "invalid",
                                                    "message": f"Unknown features or allowances: {sorted(unknown)}"})
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO commercial_contracts (organization_name, contract_ref, status, seat_limit, storage_gb,
                                              enabled_features, enabled_allowances, limits, support_tier,
                                              billing_frequency, amount_paise, currency, grace_days,
                                              start_date, end_date, custom_terms, created_by)
            VALUES (%s, %s, 'draft', %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, contract_uid::text AS uid, status
            """,
            [payload.organization_name.strip(), payload.contract_ref, payload.seat_limit, payload.storage_gb,
             features, allowances, as_jsonb(payload.limits or {}), payload.support_tier,
             payload.billing_frequency, payload.amount_paise, payload.currency, payload.grace_days,
             payload.start_date, payload.end_date, payload.custom_terms, p.user_id],
        )
        row = dict(cur.fetchone())
        cur.execute("INSERT INTO contract_events (contract_id, event, new, actor_id) VALUES (%s, %s, %s::jsonb, %s)",
                    [row["id"], "CONTRACT_CREATED", as_jsonb({"status": "draft"}), p.user_id])
        if payload.enquiry_uid:
            cur.execute("UPDATE enterprise_enquiries SET contract_id = %s, status = 'quoted', updated_at = NOW() "
                        "WHERE enquiry_uid::text = %s", [row["id"], payload.enquiry_uid])
    return {"uid": row["uid"], "status": row["status"]}


@router.patch("/contracts/{uid}")
def update_contract(uid: str, payload: ContractPatch):
    """Change a contract's status or terms. Audited, and never silent: the
    organization's entitlement follows on the next provisioning run or
    reconciliation, not from here."""
    p = guard.require_capability("platform.commercial.manage") and guard.principal()
    current = fetch_one("SELECT id, status, seat_limit, organization_id FROM commercial_contracts "
                        "WHERE contract_uid::text = %s", [uid])
    if current is None:
        raise HTTPException(status_code=404, detail="Not found.")
    sets, params = [], []
    for field in ("status", "seat_limit", "end_date", "custom_terms"):
        value = getattr(payload, field)
        if value is not None:
            sets.append(f"{field} = %s")
            params.append(value)
    for field in ("enabled_features", "enabled_allowances"):
        value = getattr(payload, field)
        if value is not None:
            sets.append(f"{field} = %s")
            params.append(list(value))
    if payload.limits is not None:
        sets.append("limits = %s::jsonb")
        params.append(as_jsonb(payload.limits))
    if not sets:
        return {"changed": False}
    with db_cursor(commit=True) as cur:
        cur.execute(f"UPDATE commercial_contracts SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s",
                    [*params, current["id"]])
        cur.execute(
            "INSERT INTO contract_events (contract_id, event, previous, new, reason, actor_id) "
            "VALUES (%s, %s, %s::jsonb, %s::jsonb, %s, %s)",
            [current["id"], "CONTRACT_UPDATED", as_jsonb({"status": current["status"],
                                                          "seat_limit": current["seat_limit"]}),
             as_jsonb(payload.model_dump(exclude_none=True)), payload.reason, p.user_id])
    return {"changed": True, "uid": uid}


@router.get("/enquiries")
def list_enquiries(status: str | None = Query(default=None, max_length=24),
                   limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.commercial.manage")
    where, params = ["true"], []
    if status:
        where.append("status = %s")
        params.append(status)
    rows = fetch_all(
        f"SELECT enquiry_uid::text AS uid, organization_name, contact_name, email, phone, seats_estimate, "
        f"message, status, created_at FROM enterprise_enquiries WHERE {' AND '.join(where)} "
        f"ORDER BY created_at DESC LIMIT %s", [*params, limit])
    return {"results": to_jsonable([dict(r) for r in rows])}


# ---------------------------------------------------------------------------
# The plan catalogue
# ---------------------------------------------------------------------------

class PlanVersionCreate(StrictModel):
    """A new version of a plan. Prices and contents are data; changing them
    never moves a customer who is already subscribed to an earlier version."""
    amount_paise: int = Field(ge=0)
    currency: str = Field(default="INR", max_length=8)
    billing_period: Literal["none", "monthly", "annual", "one_time", "custom"] = "monthly"
    per_seat: bool = False
    min_seats: int = Field(default=1, ge=1, le=10000)
    features: list[str] = Field(default_factory=list)
    allowances: list[str] = Field(default_factory=list)
    limits: dict[str, Any] = Field(default_factory=dict)
    notes: str = Field(default="", max_length=2000)
    activate: bool = True
    provider_plan_id: str | None = Field(default=None, max_length=120)
    provider_mode: Literal["test", "live"] = "test"


@router.get("/plans")
def list_plans():
    guard.require_capability("platform.commercial.manage")
    rows = fetch_all(
        """
        SELECT c.plan_code, c.name, c.description, c.audience, c.status, c.self_serve, c.sort_order,
               v.id AS version_id, v.version, v.status AS version_status, v.amount_paise, v.currency,
               v.billing_period, v.per_seat, v.min_seats, v.document, v.notes,
               (SELECT count(*) FROM billing_subscriptions s WHERE s.plan_version_id = v.id) AS subscriptions,
               (SELECT json_agg(json_build_object('mode', r.mode, 'provider_plan_id', r.provider_plan_id))
                  FROM plan_provider_refs r WHERE r.plan_version_id = v.id) AS provider_refs
        FROM plan_catalogue c LEFT JOIN plan_versions v ON v.plan_id = c.id
        ORDER BY c.sort_order, c.plan_code, v.version DESC
        """
    )
    return {"results": to_jsonable([dict(r) for r in rows])}


@router.post("/plans/{plan_code}/versions", status_code=201)
def create_plan_version(plan_code: str, payload: PlanVersionCreate):
    """Publish a new version of a plan.

    The previous active version becomes `superseded` and **keeps its
    subscribers**: a price change applies to new subscriptions only, so editing
    the catalogue can never silently re-price a customer.
    """
    p = guard.require_capability("platform.commercial.manage") and guard.principal()
    plan_row = fetch_one("SELECT id FROM plan_catalogue WHERE plan_code = %s", [plan_code])
    if plan_row is None:
        raise HTTPException(status_code=404, detail="Not found.")
    try:
        document = plan_catalogue.validate_document({
            "features": payload.features, "allowances": payload.allowances, "limits": payload.limits,
            "per_seat": payload.per_seat, "min_seats": payload.min_seats, "placeholder_price": False})
    except plan_catalogue.PlanError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid", "message": str(exc)}) from None
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT COALESCE(MAX(version), 0) + 1 AS next FROM plan_versions WHERE plan_id = %s",
                    [plan_row["id"]])
        version = int(cur.fetchone()["next"])
        if payload.activate:
            cur.execute("UPDATE plan_versions SET status = 'superseded' WHERE plan_id = %s AND status = 'active'",
                        [plan_row["id"]])
        cur.execute(
            """
            INSERT INTO plan_versions (plan_id, version, status, amount_paise, currency, billing_period,
                                       per_seat, min_seats, document, notes, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
            RETURNING id
            """,
            [plan_row["id"], version, "active" if payload.activate else "draft", payload.amount_paise,
             payload.currency, payload.billing_period, payload.per_seat, payload.min_seats,
             as_jsonb(document), payload.notes, p.user_id],
        )
        version_id = int(cur.fetchone()["id"])
        if payload.provider_plan_id:
            cur.execute(
                "INSERT INTO plan_provider_refs (plan_version_id, provider, mode, provider_plan_id) "
                "VALUES (%s, 'razorpay', %s, %s) ON CONFLICT (plan_version_id, provider, mode) DO UPDATE "
                "SET provider_plan_id = EXCLUDED.provider_plan_id",
                [version_id, payload.provider_mode, payload.provider_plan_id])
        from Backend.authz import audit as authz_audit

        authz_audit.change(cur, p, "PLAN_VERSION_PUBLISHED", organization_id=None,
                           resource_type="plan", resource_id=plan_code, action="platform.commercial.manage",
                           new={"version": version, "amount_paise": payload.amount_paise,
                                "activated": payload.activate})
    return {"plan_code": plan_code, "version": version, "status": "active" if payload.activate else "draft"}


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

@router.get("/diagnostics/organizations")
def list_organization_states(query: str | None = Query(default=None, max_length=200),
                             lifecycle_state: str | None = Query(default=None, max_length=32),
                             limit: int = Query(50, ge=1, le=200)):
    """Which organizations exist, and what state each is in.

    The console's starting point: a name and the state axes in summary. No
    matter titles, no client names, nothing about anyone's work — that lives
    behind a support grant, where every read is logged against it.
    """
    guard.require_capability("platform.admin.view")
    return {"results": diagnostics.organization_states(query=query, lifecycle_state=lifecycle_state,
                                                       limit=limit)}


@router.get("/diagnostics/organizations/{org_uid}")
def organization_diagnostics(org_uid: str):
    """The seven state axes for one organization, composed.

    Deliberately **not** behind a support grant, because it reads no customer
    records: it is the operational state of an account platform staff are
    responsible for running. Everything that does touch their records — the
    member list, their audit chain, a per-user access review — stays behind
    `/platform/support`.
    """
    guard.require_capability("platform.admin.view")
    result = diagnostics.organization_diagnostics(org_uid)
    if result is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return result


def provisioning_error_handler(_request, exc: ProvisioningError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": exc.message}})
