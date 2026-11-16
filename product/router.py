"""The product registry's staff API — Madhav.ai staff only.

    GET    /platform/registry                          what works and what does not
    GET    /platform/registry/capabilities             one row per thing the product can do
    GET    /platform/registry/capabilities/{key}       one, with its history
    PATCH  /platform/registry/capabilities/{key}       record a decision about one
    GET    /platform/registry/domains                  the four professional ecosystems
    GET    /platform/registry/personas                 who the surfaces were built for
    GET    /platform/registry/products                 the surfaces themselves
    POST   /platform/registry/sync                     project the catalogue into the tables

    GET    /platform/flags                             feature flags
    POST   /platform/flags                             declare one (it starts off)
    GET    /platform/flags/{key}                       one, with targets and history
    PATCH  /platform/flags/{key}                       off / targeted / on
    PUT    /platform/flags/{key}/targets               put one subject in or out
    DELETE /platform/flags/{key}/targets               remove a subject's target

    GET    /platform/settings/history                  what a setting used to be
    POST   /platform/settings/rollback                 put one back to an earlier value

Every route is a `platform.*` capability, so the engine refuses it before the
handler runs — and because the registry's capabilities are in
`PLATFORM_GRANTED_CAPABILITIES`, a platform role is not enough on its own:
somebody has to have granted it.

**Nothing here reads a customer's work.** The registry is about the product,
not about anybody's matters, documents, drafts or students. The only customer
data any route touches is an organization's name and a person's email address
on a flag's target list, which is what a rollout list is. The static scan in
`scratchpad/authz_leakage_check.py` fails the build if that changes.
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from Backend.authz import guard, settings as platform_settings
from Backend.db import db_cursor
from Backend.product import catalog, flags, service
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform", tags=["Platform registry"])


def _current():
    return guard.principal()


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

@router.get("/registry")
def registry_summary():
    """What this deployment actually has.

    The honest answer to "is Corporate built", computed rather than asserted:
    each capability's state is the least available of what the code declares,
    what its evidence supports and what an administrator has decided.
    """
    guard.require_capability("platform.registry.read")
    return service.summary()


@router.get("/registry/capabilities")
def capabilities(product: str | None = Query(default=None, max_length=64),
                 domain: str | None = Query(default=None, max_length=32),
                 state: str | None = Query(default=None, max_length=32),
                 unavailable_only: bool = Query(default=False)):
    guard.require_capability("platform.registry.read")
    if state is not None and state not in catalog.STATES:
        raise HTTPException(status_code=422, detail={
            "code": "invalid",
            "message": f"State must be one of {', '.join(catalog.STATES)}."})
    return {"results": service.listing(product=product, domain=domain, state=state,
                                       unavailable_only=unavailable_only)}


@router.get("/registry/capabilities/{key}")
def capability(key: str):
    guard.require_capability("platform.registry.read")
    found = service.detail(key)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such capability."})
    return found


class CapabilityDecision(StrictModel):
    # Deliberately not the full state vocabulary. There is no way to declare
    # something implemented through this API, because that is a fact about the
    # code and the code is read for it.
    admin_state: Literal["available", "disabled_by_policy", "deprecated", "retired"]
    reason: str = Field(default="", max_length=1000)


@router.patch("/registry/capabilities/{key}")
def decide_capability(key: str, payload: CapabilityDecision):
    """Record a decision about one capability.

    `disabled_by_policy` is refused where nothing would enforce it — see
    `product/service.py`. The response says what *does* carry the restriction,
    so an administrator is never left believing they switched something off
    when they only wrote a row.
    """
    guard.require_capability("platform.registry.manage")
    return service.set_state(_current(), key, admin_state=payload.admin_state,
                             reason=payload.reason)


@router.get("/registry/domains")
def domains():
    guard.require_capability("platform.registry.read")
    return {"results": sorted(service.domain_states().values(), key=lambda d: d["order"])}


@router.get("/registry/personas")
def personas():
    guard.require_capability("platform.registry.read")
    return {"results": service.persona_states()}


@router.get("/registry/products")
def products():
    guard.require_capability("platform.registry.read")
    return {"results": service.product_states()}


@router.post("/registry/sync")
def sync_registry():
    """Project the catalogue into the tables. Idempotent, and a decision is
    never overwritten by it. Also runs as a maintenance step, so pressing this
    only brings forward what would have happened anyway."""
    guard.require_capability("platform.registry.manage")
    return service.sync(actor_id=_current().user_id)


# ---------------------------------------------------------------------------
# Feature flags
# ---------------------------------------------------------------------------

@router.get("/flags")
def list_flags(kind: str | None = Query(default=None, max_length=32),
               state: str | None = Query(default=None, max_length=16)):
    guard.require_capability("platform.flags.read")
    return {"results": flags.listing(kind=kind, state=state),
            "configured": flags.available()}


class FlagCreate(StrictModel):
    key: str = Field(min_length=3, max_length=120)
    name: str = Field(min_length=3, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    kind: Literal["rollout", "operational", "kill_switch"] = "rollout"
    capability_key: str | None = Field(default=None, max_length=120)


@router.post("/flags", status_code=201)
def create_flag(payload: FlagCreate):
    """Declare a flag. It starts `off`.

    Creating and enabling are two decisions, and a reviewer reading what
    changed should see two.
    """
    guard.require_capability("platform.flags.change")
    return flags.create(_current(), key=payload.key, name=payload.name,
                        description=payload.description, kind=payload.kind,
                        capability_key=payload.capability_key)


@router.get("/flags/{key}")
def flag_detail(key: str):
    guard.require_capability("platform.flags.read")
    found = flags.detail(key)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such flag."})
    return found


class FlagState(StrictModel):
    state: Literal["off", "targeted", "on"]
    reason: str = Field(min_length=10, max_length=1000)


@router.patch("/flags/{key}")
def change_flag(key: str, payload: FlagState):
    guard.require_capability("platform.flags.change")
    return flags.set_state(_current(), key, state=payload.state, reason=payload.reason)


class FlagTarget(StrictModel):
    scope: Literal["organization", "user", "plan"]
    # An organization or user id, or a plan code. One field rather than three,
    # because exactly one is ever meaningful and three would let a caller send
    # a combination the database then has to refuse.
    subject: int | str
    enabled: bool = True
    reason: str = Field(min_length=10, max_length=1000)
    ttl_hours: int | None = Field(default=None, ge=1, le=24 * 90)


@router.put("/flags/{key}/targets")
def set_flag_target(key: str, payload: FlagTarget):
    """Put one organization, person or plan in or out of a flag.

    `enabled: false` is an exclusion, and an exclusion wins — so a flag can be
    on for everybody with one firm held back, which is what is actually wanted
    during an incident or at a customer's request.
    """
    guard.require_capability("platform.flags.change")
    return flags.target(_current(), key, scope=payload.scope, subject=payload.subject,
                        enabled_for=payload.enabled, reason=payload.reason,
                        ttl_hours=payload.ttl_hours)


@router.delete("/flags/{key}/targets")
def remove_flag_target(key: str,
                       scope: Literal["organization", "user", "plan"] = Query(...),
                       subject: str = Query(..., max_length=120)):
    guard.require_capability("platform.flags.change")
    return flags.untarget(_current(), key, scope=scope, subject=subject)


# ---------------------------------------------------------------------------
# Configuration history
# ---------------------------------------------------------------------------

@router.get("/settings/history")
def settings_history(key: str | None = Query(default=None, max_length=200),
                     limit: int = Query(100, ge=1, le=500)):
    """What a platform setting used to be, and who changed it.

    Written by a trigger rather than by the accessor, so a change made by a
    script or straight through psql is recorded too. `versioned: false` means
    this deployment has not applied `schema/platform_registry.sql` — which is
    not the same as nothing having changed, and is said rather than implied.

    Gated on `platform.settings.read`, not on the older
    `platform.settings.manage`: a configuration history names retention
    windows, grace periods and who shortened them, and the newer capability
    needs an explicit grant rather than carrying on a platform role alone.
    """
    guard.require_capability("platform.settings.read")
    return {"versioned": platform_settings.versioned(),
            "results": platform_settings.history(key, limit=limit)}


class SettingRollback(StrictModel):
    key: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=1)
    reason: str = Field(min_length=10, max_length=1000)


@router.post("/settings/rollback")
def rollback_setting(payload: SettingRollback):
    """Put a setting back to an earlier recorded value.

    The rollback is itself a new version. Nothing is erased: "it was changed and
    changed back" is the fact somebody will need later.
    """
    guard.require_capability("platform.settings.manage")
    if not platform_settings.versioned():
        raise HTTPException(status_code=501, detail={
            "code": "not_configured",
            "message": "Settings history is not installed on this deployment."})
    with db_cursor(commit=True) as cur:
        done = platform_settings.rollback(cur, payload.key, payload.version,
                                          updated_by=_current().user_id, reason=payload.reason)
    if done is None:
        raise HTTPException(status_code=404, detail={
            "code": "not_found", "message": "No such setting version."})
    return done


# ---------------------------------------------------------------------------
# What a client may ask about itself
# ---------------------------------------------------------------------------

#: Deliberately **not** under `/platform`. That prefix is the staff API, and
#: `scratchpad/authz_leakage_check.py` treats everything mounted under it as
#: internal-only. One signed-in-customer route hiding inside it would weaken a
#: rule that is worth more than the tidiness of a single prefix.
public_router = APIRouter(tags=["Product registry"])


@public_router.get("/registry/offered")
def offered() -> dict[str, Any]:
    """Which surfaces are offered to the caller's own workspace.

    Signed in, any context. Nothing here is privileged: a flag's resolved value
    and a capability's state for the caller's own context. It carries no reason,
    no evidence and no target list — knowing a surface is off is not the same as
    knowing who else it is off for.

    This is **not** an authorization answer. It shapes what is offered; whether
    the caller may use it is the engine's answer on the route itself.
    """
    p = guard.require_active_principal()
    states = {key: row["state"] for key, row in service.reconcile().items()}
    return {
        "capabilities": states,
        "flags": flags.evaluate(organization_id=p.org_id, user_id=p.user_id),
    }
