"""Trust and governance — Madhav.ai staff only.

    GET    /platform/trust/privacy                      the obligation picture
    GET    /platform/trust/privacy/requests              what is open and what is late
    POST   /platform/trust/privacy/requests              log one; the clock starts
    GET    /platform/trust/privacy/requests/{uid}
    POST   /platform/trust/privacy/requests/{uid}/identity   who is asking
    POST   /platform/trust/privacy/requests/{uid}/steps      what was done
    POST   /platform/trust/privacy/requests/{uid}/close      fulfilled, refused, withdrawn

    GET    /platform/trust/security                     the detectors, run now
    GET    /platform/trust/security/lockouts             who cannot sign in
    POST   /platform/trust/security/lockouts/{uid}/clear  and letting one back in

    GET    /platform/trust/audit/integrity              every chain, recomputed
    GET    /platform/trust/audit/platform                what staff did
    GET    /platform/trust/audit/activity                that the stream is alive
    GET    /platform/trust/audit/accounts/{uid}          staff actions on one account

    GET    /platform/trust/evidence/stores              every place data is kept
    GET    /platform/trust/evidence/processors           every outside service
    POST   /platform/trust/evidence                      the bundle, audited

## There is no route that reads a customer's audit log

`platform.audit.read` means the platform's own chain, the verification of
anybody's chain, and the staff actions the Command Center itself wrote. A
firm's audit log records what its people did and to which matters; that is
their work, and reaching it needs an approved support grant like everything
else.

## The security routes detect; they do not alert

Three monitoring controls in `compliance/CONTROL_REGISTER.md` say "the event is
audited; nothing alerts on it". Something looks at them now. Nothing pages
anybody, because a paging channel is not in this repository — so those controls
move from untouched to partly done, and every response carries that sentence.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from Backend.authz import guard
from Backend.security.models import StrictModel
from Backend.trust import audit, evidence, privacy, security

router = APIRouter(prefix="/platform/trust", tags=["Platform trust"])


def _current():
    return guard.principal()


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------

@router.get("/privacy")
def privacy_summary():
    """What is open, what is late, and what the response window is set to.

    `response_days` is a **configured policy**. This repository does not state
    how long the law allows, and the response says so rather than letting a
    number read as a statutory period.
    """
    guard.require_capability("platform.privacy.read")
    return privacy.summary()


@router.get("/privacy/requests")
def list_privacy_requests(open_only: bool = Query(default=False),
                          overdue_only: bool = Query(default=False),
                          kind: str | None = Query(default=None, max_length=20),
                          limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.privacy.read")
    return {"results": privacy.listing(open_only=open_only, overdue_only=overdue_only,
                                       kind=kind, limit=limit),
            "configured": privacy.available(),
            "kinds": privacy.ANSWERED_BY}


class PrivacyRequest(StrictModel):
    kind: Literal["access", "erasure", "rectification", "portability", "restriction", "objection"]
    #: An account, an address, or both. Somebody asking to be forgotten may
    #: have no account left to ask from.
    subject_user_uid: str | None = Field(default=None, max_length=64)
    subject_email: str | None = Field(default=None, max_length=254)
    organization_uid: str | None = Field(default=None, max_length=64)
    #: How the asker was shown to be who they said, if that is already known.
    #: Left unset, the request is logged as `identity_unverified` — because a
    #: request to erase somebody else's data is the obvious attack.
    identity_verified_how: Literal["signed_in", "email", "manual"] | None = None
    notes: str | None = Field(default=None, max_length=4000)


@router.post("/privacy/requests", status_code=201)
def log_privacy_request(payload: PrivacyRequest):
    """Record that somebody asked. The clock starts here."""
    return privacy.log(_current(), kind=payload.kind, subject_email=payload.subject_email,
                       subject_user_uid=payload.subject_user_uid,
                       organization_uid=payload.organization_uid, notes=payload.notes,
                       identity_verified_how=payload.identity_verified_how)


@router.get("/privacy/requests/{uid}")
def privacy_request_detail(uid: str):
    guard.require_capability("platform.privacy.read")
    found = privacy.detail_of(uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such privacy request."})
    return found


class IdentityCheck(StrictModel):
    how: Literal["signed_in", "email", "manual"]
    detail: str | None = Field(default=None, max_length=500)


@router.post("/privacy/requests/{uid}/identity")
def verify_privacy_identity(uid: str, payload: IdentityCheck):
    """Record that the asker was shown to be who they said.

    `how` is kept because a later reader has to judge what it is worth: a
    signed-in session is evidence; somebody confirming out of band is a
    person's word.
    """
    return privacy.verify_identity(_current(), uid, how=payload.how, detail=payload.detail)


class PrivacyStep(StrictModel):
    name: str = Field(min_length=3, max_length=120)
    state: Literal["done", "not_applicable", "blocked", "failed"] = "done"
    detail: str | None = Field(default=None, max_length=2000)
    #: What proves it: an export job's uid, a deletion request's uid. Named
    #: rather than copied, so the evidence stays where it is maintained.
    evidence_kind: str | None = Field(default=None, max_length=40)
    evidence_uid: str | None = Field(default=None, max_length=64)


@router.post("/privacy/requests/{uid}/steps", status_code=201)
def add_privacy_step(uid: str, payload: PrivacyStep):
    """Record one thing done about the request. This does none of the work —
    the export and the deletion machinery already exist and are named here."""
    return privacy.step(_current(), uid, name=payload.name, state=payload.state,
                        detail=payload.detail, evidence_kind=payload.evidence_kind,
                        evidence_uid=payload.evidence_uid)


class PrivacyClose(StrictModel):
    status: Literal["fulfilled", "refused", "withdrawn"]
    note: str = Field(default="", max_length=4000)
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/privacy/requests/{uid}/close")
def close_privacy_request(uid: str, payload: PrivacyClose):
    """Finish with a request. Needs step-up and a second person: fulfilling an
    erasure is irreversible, and refusing one is a decision somebody may have to
    defend."""
    return privacy.close(_current(), uid, status=payload.status, note=payload.note,
                         password=payload.password, totp=payload.totp)


# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------

@router.get("/security")
def security_findings(hours: int = Query(24, ge=1, le=720)):
    """The detectors, run over the window.

    Computed from the audit stream on every read, so always current and with no
    second table to drift. A finding worth acting on becomes an incident or a
    support case — both of which already hold state.
    """
    guard.require_capability("platform.security.read")
    return security.findings(hours=hours)


@router.get("/security/lockouts")
def security_lockouts():
    """Who cannot sign in.

    Accounts are listed; throttled addresses are counted and not listed,
    because the throttle stores a hash of the address precisely so that who was
    trying cannot be read back.
    """
    guard.require_capability("platform.security.read")
    return security.lockouts()


class ClearLockout(StrictModel):
    reason: str = Field(min_length=10, max_length=1000)
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/security/lockouts/{user_uid}/clear")
def clear_lockout(user_uid: str, payload: ClearLockout):
    """Let somebody locked out by failed attempts try again.

    The only security action here, and it only lifts. Imposing a restriction is
    `platform.users.suspend` or `platform.users.restrict`, which already exist —
    there is deliberately no second way to stop somebody signing in. A
    suspension is untouched by this.
    """
    return security.clear_lockout(_current(), user_uid, reason=payload.reason,
                                  password=payload.password, totp=payload.totp)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

@router.get("/audit/integrity")
def audit_integrity(limit: int = Query(200, ge=1, le=1000)):
    """Every tenant's chain, recomputed.

    The strongest statement a platform can make about a customer's audit log,
    and it reads none of it: the answer is whether the chain holds, how many
    rows were checked, and the first row that did not.
    """
    guard.require_capability("platform.audit.read")
    return audit.integrity(limit=limit)


@router.get("/audit/platform")
def platform_audit(event_type: str | None = Query(default=None, max_length=80),
                   limit: int = Query(100, ge=1, le=200),
                   before_id: int | None = Query(default=None, ge=1)):
    """The platform's own chain: what staff did.

    The Madhav.ai context has no members, so everything in it is an internal
    event by construction rather than by a filter somebody could get wrong.
    """
    guard.require_capability("platform.audit.read")
    return audit.platform_events(event_type=event_type, limit=limit, before_id=before_id)


@router.get("/audit/activity")
def audit_activity(days: int = Query(7, ge=1, le=90)):
    """That the stream is alive. An audit log that quietly stopped being
    written is a failure nothing else notices."""
    guard.require_capability("platform.audit.read")
    return audit.activity(days=days)


@router.get("/audit/accounts/{user_uid}")
def audit_about_account(user_uid: str, limit: int = Query(50, ge=1, le=200)):
    """What staff did to one account.

    Only the event types the Command Center writes. What the person did in
    their own workspace is their firm's audit log, and reaching it needs an
    approved support grant.
    """
    guard.require_capability("platform.audit.read")
    return {"results": audit.about_account(user_uid, limit=limit)}


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------

@router.get("/evidence/stores")
def evidence_stores():
    """Every place this product keeps data, what it is for, how long it is kept
    and how it is removed. `compliance_check` fails the build if a table in
    `schema/` is missing from it."""
    guard.require_capability("platform.audit.read")
    return {"results": evidence.stores()}


@router.get("/evidence/processors")
def evidence_processors():
    """Every outside service this deployment can be configured to use."""
    guard.require_capability("platform.audit.read")
    return {"results": evidence.processors()}


class EvidenceExport(StrictModel):
    reason: str = Field(min_length=10, max_length=1000)
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/evidence")
def evidence_bundle(payload: EvidenceExport):
    """Assemble the compliance evidence. Audited as it is produced.

    Everything in it is about the system — which controls are implemented,
    where every store is, which outside services can be reached, whether every
    audit chain verifies. There is no matter, document, draft or person's name
    in it, and `contains_customer_data` says so.

    It also reports its own weaknesses: if the control register was built from
    a cached extraction because the risk register is not on disk, the bundle
    says that rather than presenting the counts as checked.
    """
    return evidence.bundle(_current(), reason=payload.reason, password=payload.password,
                           totp=payload.totp)
