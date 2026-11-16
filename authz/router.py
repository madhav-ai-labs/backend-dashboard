"""Contexts and capabilities.

    GET  /contexts                 the contexts this user may work in, and the active one
    POST /contexts/switch          move into another context (validated, audited)
    GET  /authz/capabilities       what the caller may do here — for shaping the UI only;
                                   every action is still checked on the server
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from Backend.auth.context import get_current_context
from Backend.authz import audit as authz_audit, contexts, engine, registry, resources as res
from Backend.authz.guard import AccessDenied, principal as current, require
from Backend.authz.principal import CONTEXT_COOKIE, Principal, context_is_usable
from Backend.authz.resources import Resource
from Backend.config import get_settings
from Backend.db import db_cursor
from Backend.security.models import StrictModel

router = APIRouter(tags=["Authorization"])

#: feature -> the resource type a probe in that feature uses
_FEATURE_TYPES = {
    "matter": "matter", "documents": "document", "evidence": "document", "strategy": "document",
    "drafting": "artifact", "research": "session", "calendar": "event",
    "tasks": "section", "notes": "section", "timeline": "section",
}


def context_payload(p: Principal) -> dict:
    ctx = p.context
    if ctx is None:
        return {}
    role_key = "owner" if p.personal_owner else (p.snapshot.role_key if p.snapshot else None)
    role_name = "Owner" if p.personal_owner else ((p.snapshot.membership or {}).get("role_name") if p.snapshot else None)
    # `access_mode` and `lifecycle_state` travel with the active context so the
    # interface can say "this workspace is read-only, and your data is safe"
    # without a second request on every page. They shape what is shown; the
    # engine is still what refuses.
    return {"uid": ctx.uid, "name": "Personal" if ctx.personal else ctx.name,
            "type": "personal" if ctx.personal else "organization", "role": role_key, "role_name": role_name,
            "access_mode": ctx.access_mode or "full", "lifecycle_state": ctx.lifecycle_state or "active"}


def set_context_cookie(response: Response, uid: str) -> None:
    s = get_settings()
    response.set_cookie(CONTEXT_COOKIE, uid, httponly=True, secure=s.session_cookie_secure,
                        samesite=s.session_cookie_samesite, max_age=s.session_ttl_days * 24 * 3600, path="/")


@router.get("/contexts")
def list_contexts():
    p = current()
    items = contexts.list_contexts(p.user_id)
    active_uid = p.context.uid if p.context else None
    return {
        "active": context_payload(p),
        "contexts": [{k: v for k, v in c.items() if not k.startswith("_")} | {"active": c["uid"] == active_uid}
                     for c in items],
        "platform_staff": p.platform_staff,
        # Staff without two-factor: the console says so instead of every panel
        # answering "not permitted" with no reason.
        "platform_mfa_required": p.platform_staff and engine.staff_mfa_missing(p),
    }


class SwitchRequest(StrictModel):
    uid: str


def switch_to(request_ctx: dict, p: Principal, target_uid: str, response: Response) -> dict:
    row = contexts.context_by_uid(target_uid)
    if not row or not context_is_usable(row, p.user_id):
        # The same answer for "no such organization" and "not yours".
        raise HTTPException(status_code=404, detail="Not found.")
    set_context_cookie(response, row["uid"])
    session_uid = request_ctx.get("session_uid")
    with db_cursor(commit=True) as cur:
        if session_uid:
            # The session's default context follows the user's choice.
            cur.execute("UPDATE auth_sessions SET organization_id = %s WHERE session_uid::text = %s AND user_id = %s",
                        [row["id"], session_uid, p.user_id])
        authz_audit.change(cur, p, "CONTEXT_SWITCHED", organization_id=int(row["id"]),
                           resource_type="organization", resource_id=row["uid"], action="context.switch",
                           previous={"context": p.context.uid if p.context else None}, new={"context": row["uid"]})
    return {"uid": row["uid"], "name": "Personal" if row["org_type"] == "individual" else row["name"],
            "type": "personal" if row["org_type"] == "individual" else "organization"}


@router.post("/contexts/switch")
def switch_context(payload: SwitchRequest, response: Response):
    ctx = get_current_context()
    return {"active": switch_to(ctx, current(), payload.uid, response)}


def _probe(p: Principal, feature: str, matter: Resource | None) -> Resource:
    rtype = _FEATURE_TYPES[feature]
    org = p.context.id
    if rtype == "matter" and matter is not None:
        return matter
    return Resource(type=rtype, id=None, uid=None, org_id=org, matter_id=matter.id if matter else None,
                    feature=feature, classification="client_shareable",
                    matter_classification=matter.classification if matter else None,
                    created_by=p.user_id, state=dict(matter.state) if matter else {})


def feature_verbs(p: Principal, matter: Resource | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for feature in registry.FEATURES:
        if feature == "matter" and matter is None:
            continue
        probe = _probe(p, feature, matter)
        rtype = _FEATURE_TYPES[feature]
        verbs = [v for v in registry.VERBS if engine.authorize(p, f"{rtype}.{v}", probe).allowed]
        if verbs:
            out[feature] = verbs
    return out


@router.get("/authz/my-work")
def my_work():
    """What the caller works on in this context, and why: their matters with
    the assignment that gives them each one, and single items opened to them by
    a grant. For a Personal context: every matter, as its owner."""
    from Backend.db import fetch_all, to_jsonable

    p = current()
    if p.context is None:
        return {"matters": [], "items": []}
    visible = engine.visible_matter_ids(p)
    where, params = ("TRUE", []) if visible is None else ("m.id = ANY(%s)", [visible])
    rows = fetch_all(
        f"""
        SELECT m.id, m.matter_uid::text AS uid, m.title, m.case_number, m.court_name, m.status, m.classification,
               m.updated_at
        FROM workspace_matters m
        WHERE m.organization_id = %s AND {where}
        ORDER BY m.updated_at DESC NULLS LAST
        LIMIT 200
        """,
        [p.org_id, *params],
    )
    snap = p.snapshot
    matters = []
    for r in rows:
        if p.personal_owner:
            via = [{"kind": "ownership", "label": "Personal"}]
        else:
            via = [{"kind": "assignment", "label": a.role, "team": a.subject_type == "team"}
                   for a in snap.assignments if a.matter_id == r["id"]]
            via += [{"kind": "grant", "label": "access granted"} for g in snap.grants
                    if g.effect == "allow" and g.matter_id == r["id"] and g.scope_type != "resource"]
            if not via and snap.rules.get("matter_scope") == "all":
                via = [{"kind": "profile", "label": "all matters"}]
        matters.append({**{k: v for k, v in r.items() if k != "id"}, "via": via})
    items = []
    if snap is not None:
        for g in snap.grants:
            if g.effect != "allow" or g.scope_type != "resource" or g.resource_type not in ("document", "artifact"):
                continue
            target = res.by_type_id(g.resource_type, g.resource_id)
            if target is None or not engine.authorize(p, f"{g.resource_type}.view", target).allowed:
                continue
            items.append({"type": g.resource_type, "uid": target.uid,
                          "title": res.title_of(g.resource_type, g.resource_id), "verbs": sorted(g.verbs),
                          "expires_at": g.expires_at})
    return to_jsonable({"context": context_payload(p), "matters": matters, "items": items})


@router.get("/authz/capabilities")
def capabilities(matter_uid: str | None = Query(default=None),
                 resource_type: str | None = Query(default=None),
                 resource_uid: str | None = Query(default=None)):
    p = current()
    snap = p.snapshot
    body: dict = {
        "context": context_payload(p),
        "platform_staff": p.platform_staff,
        "platform_mfa_required": p.platform_staff and engine.staff_mfa_missing(p),
        "capabilities": [c for c in registry.CAPABILITIES if engine.authorize_capability(p, c).allowed],
        # The same question asked of the staff vocabulary. Without this the
        # Command Center knows only *that* someone is staff, not what they may
        # do, so it cannot hide a control it would be refused — and a nav item
        # that 403s on click is worse than one that was never drawn. This is
        # presentation only: every route still authorizes on the server.
        "platform_capabilities": (
            [c for c in registry.PLATFORM_CAPABILITIES if engine.authorize_capability(p, c).allowed]
            if p.platform_staff else []
        ),
        # Capability → its domain, so a permission editor can group its rows
        # from the server's own vocabulary rather than a second copy that
        # drifts. The menu's own sections are declared on the frontend.
        "platform_domains": registry.PLATFORM_CAPABILITY_DOMAINS if p.platform_staff else {},
        "work_scope": "personal" if p.personal_owner else ((snap.rules.get("matter_scope") if snap else None) or "none"),
        "features": feature_verbs(p, None),
    }
    if matter_uid:
        matter = res.matter(matter_uid)
        try:
            require("matter.view", matter, who=p)
        except AccessDenied:
            raise HTTPException(status_code=404, detail="Not found.")
        body["matter"] = {"uid": matter.uid, "features": feature_verbs(p, matter),
                          "classification": matter.classification}
    if resource_type and resource_uid:
        if resource_type not in ("document", "artifact", "session", "event", "matter"):
            raise HTTPException(status_code=422, detail="Unknown resource type.")
        target = res.by_type(resource_type, resource_uid)
        verbs = sorted(engine.effective_verbs(p, target))
        if "view" not in verbs:
            raise HTTPException(status_code=404, detail="Not found.")
        body["resource"] = {"type": resource_type, "uid": resource_uid, "verbs": verbs,
                            "classification": target.classification}
    return body
