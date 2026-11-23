"""People and organizations — Madhav.ai staff only.

    GET    /platform/people                                   the account directory
    GET    /platform/people/{uid}                              one account
    PATCH  /platform/people/{uid}                              correct a name or phone
    POST   /platform/people/{uid}/suspend                      stop it signing in
    POST   /platform/people/{uid}/reactivate                    let it sign in again
    POST   /platform/people/{uid}/revoke-sessions               sign out every device
    POST   /platform/people/{uid}/memberships/{org}/restrict     suspend one membership
    POST   /platform/people/{uid}/memberships/{org}/release      lift that restriction

    GET    /platform/organizations                             the workspace directory
    GET    /platform/organizations/{uid}                        one workspace
    PATCH  /platform/organizations/{uid}                        name and classification
    PUT    /platform/organizations/{uid}/seats                  the seat ceiling
    PATCH  /platform/organizations/{uid}/members/{user}         somebody's role
    POST   /platform/organizations/{uid}/invitations            invite somebody in
    POST   /platform/organizations/{uid}/transfer-ownership      who administers it
    POST   /platform/organizations/{uid}/lifecycle              active, suspended, archived
    POST   /platform/organizations/{uid}/domains                claim an email domain
    POST   /platform/organizations/{uid}/domains/verify         record that it was proved

    GET    /platform/directory/requirements                    what each action will ask for

## Every action states a reason, and the reason has a floor

Not a formality. These actions are read later by somebody who was not in the
room — an approver, an auditor, the customer's own owners — and "suspended" with
no stated reason is indistinguishable from a mistake. The floor is twenty
characters, the same as an approval request's, because that is roughly where a
sentence begins.

## Why the credentials are in the body

A sensitive action takes `password` or `totp` in its request body, and the
handler never sees them again: `governance/sensitive.py` hands them to
`security/stepup.py`, which verifies and records a single-use proof. They are
not stored, not logged and not part of the approval payload — an approval is
bound to the decided facts of an action, and a credential is not one of them.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query
from pydantic import Field

from Backend.authz import guard
from Backend.directory import orgs, people
from Backend.governance import sensitive
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform", tags=["Platform directory"])

#: Long enough to be a sentence. Short enough that nobody pads it.
REASON = Field(min_length=20, max_length=1000)


def _current():
    return guard.principal()


class Reasoned(StrictModel):
    reason: str = REASON


class Confirmed(Reasoned):
    """A reason, and the credential that proves who is asking.

    Both optional-looking and neither optional in effect: when the capability
    needs step-up and no proof is sent, the action answers 403
    `step_up_required` and the screen asks for a password.
    """
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


# ---------------------------------------------------------------------------
# What an action will ask for
# ---------------------------------------------------------------------------

@router.get("/directory/requirements")
def requirements():
    """Which actions need a password, and which need a second person.

    Read by a screen so it can ask for both in the same breath as the reason,
    instead of refusing a filled-in form and asking again.
    """
    guard.require_capability("platform.users.read")
    return {"actions": {name: sensitive.requirements(capability)
                        for name, capability in _ACTIONS.items()}}


_ACTIONS: dict[str, str] = {
    "suspend_account": "platform.users.suspend",
    "reactivate_account": "platform.users.reactivate",
    "revoke_sessions": "platform.users.revoke_sessions",
    "correct_profile": "platform.users.update",
    "restrict_membership": "platform.users.restrict",
    "invite": "platform.users.invite",
    "update_organization": "platform.orgs.update",
    "manage_seats": "platform.orgs.manage_seats",
    "manage_members": "platform.orgs.manage_members",
    "transfer_ownership": "platform.orgs.transfer_ownership",
    "organization_lifecycle": "platform.orgs.lifecycle",
}


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

@router.get("/people")
def list_people(query: str | None = Query(default=None, max_length=200),
                status: str | None = Query(default=None, max_length=32),
                organization: str | None = Query(default=None, max_length=64),
                staff_only: bool = Query(default=False),
                limit: int = Query(50, ge=1, le=200),
                after_id: int | None = Query(default=None, ge=1)):
    guard.require_capability("platform.users.read")
    return people.search(query=query, status=status, organization_uid=organization,
                         staff_only=staff_only, limit=limit, after_id=after_id)


@router.get("/people/{user_uid}")
def get_person(user_uid: str):
    guard.require_capability("platform.users.read")
    return people.detail(user_uid)


class ProfileCorrection(StrictModel):
    # Deliberately not the email address. That is the identity somebody signs
    # in with, and changing one goes through the verified change flow in
    # `account/service.py`, which proves the new address belongs to the person.
    full_name: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    reason: str = REASON


@router.patch("/people/{user_uid}")
def correct_person(user_uid: str, payload: ProfileCorrection):
    changes = {k: v for k, v in payload.model_dump(exclude={"reason"}).items() if v is not None}
    return people.update_profile(_current(), user_uid, changes=changes, reason=payload.reason)


@router.post("/people/{user_uid}/suspend")
def suspend_person(user_uid: str, payload: Confirmed):
    """Stop an account signing in. Needs step-up and a second person's approval.

    The response names every organization left with no active owner. The action
    is not refused for it: an account that cannot be stopped because its owner
    is the only administrator is a worse problem than a frozen workspace.
    """
    return people.suspend(_current(), user_uid, reason=payload.reason,
                          password=payload.password, totp=payload.totp)


@router.post("/people/{user_uid}/reactivate")
def reactivate_person(user_uid: str, payload: Reasoned):
    return people.reactivate(_current(), user_uid, reason=payload.reason)


@router.post("/people/{user_uid}/revoke-sessions")
def revoke_person_sessions(user_uid: str, payload: Confirmed):
    return people.revoke_sessions(_current(), user_uid, reason=payload.reason,
                                  password=payload.password, totp=payload.totp)


class Restriction(Confirmed):
    #: The date the restriction is *meant* to end. Written to
    #: `organization_members.ends_at`.
    #:
    #: It does **not** end itself: `restrict` also sets `status = 'suspended'`,
    #: and `_membership_valid` tests the status before any date, so only
    #: `release` restores the membership. See `people.restrict`.
    until: str | None = Field(default=None, max_length=40)


@router.post("/people/{user_uid}/memberships/{organization_uid}/restrict")
def restrict_membership(user_uid: str, organization_uid: str, payload: Restriction):
    """Suspend one membership. The person keeps every other workspace and their
    own Personal one, and the firm keeps the seat."""
    return people.restrict(_current(), user_uid, organization_uid, reason=payload.reason,
                           until=payload.until, password=payload.password, totp=payload.totp)


@router.post("/people/{user_uid}/memberships/{organization_uid}/release")
def release_membership(user_uid: str, organization_uid: str, payload: Reasoned):
    return people.release(_current(), user_uid, organization_uid, reason=payload.reason)


# ---------------------------------------------------------------------------
# Organizations
# ---------------------------------------------------------------------------

@router.get("/organizations")
def list_organizations(query: str | None = Query(default=None, max_length=200),
                       sector: str | None = Query(default=None, max_length=32),
                       lifecycle_state: str | None = Query(default=None, max_length=32),
                       org_type: str | None = Query(default=None, max_length=32),
                       limit: int = Query(50, ge=1, le=200),
                       after_id: int | None = Query(default=None, ge=1)):
    guard.require_capability("platform.orgs.read")
    return orgs.search(query=query, sector=sector, lifecycle_state=lifecycle_state,
                       org_type=org_type, limit=limit, after_id=after_id)


@router.get("/organizations/{org_uid}")
def get_organization(org_uid: str):
    guard.require_capability("platform.orgs.read")
    return orgs.detail(org_uid)


class OrganizationUpdate(StrictModel):
    name: str | None = Field(default=None, max_length=120)
    sector: Literal["legal", "corporate", "ca", "education", "other"] | None = None
    subtype: str | None = Field(default=None, max_length=60)
    legal_name: str | None = Field(default=None, max_length=200)
    registration_ref: str | None = Field(default=None, max_length=120)
    state_code: str | None = Field(default=None, max_length=10)
    country_code: str | None = Field(default=None, max_length=2)
    notes: str | None = Field(default=None, max_length=2000)
    reason: str = REASON


@router.patch("/organizations/{org_uid}")
def update_organization(org_uid: str, payload: OrganizationUpdate):
    """Correct a name, and record what kind of organization this is.

    The sector goes to `organization_profiles`, beside `organizations.org_type`
    and never into it: a law firm and a CA firm are both structurally a `firm`,
    and that column is read by a database trigger and by the engine.
    """
    body = payload.model_dump(exclude={"reason", "name"})
    profile = {k: v for k, v in body.items() if v is not None}
    return orgs.update(_current(), org_uid, name=payload.name, profile=profile,
                       reason=payload.reason)


class SeatLimit(Reasoned):
    #: None is unlimited. Lowering it below the people already there evicts
    #: nobody — it stops new seats being filled, and the overage comes back in
    #: the response so a screen can say so.
    limit: int | None = Field(default=None, ge=0, le=100000)


@router.put("/organizations/{org_uid}/seats")
def set_organization_seats(org_uid: str, payload: SeatLimit):
    return orgs.set_seats(_current(), org_uid, limit=payload.limit, reason=payload.reason)


class MemberRole(Reasoned):
    role_key: str = Field(min_length=1, max_length=60)


@router.patch("/organizations/{org_uid}/members/{user_uid}")
def set_member_role(org_uid: str, user_uid: str, payload: MemberRole):
    return orgs.set_member_role(_current(), org_uid, user_uid, role_key=payload.role_key,
                                reason=payload.reason)


class Invitation(Reasoned):
    email: str = Field(min_length=3, max_length=254)
    role_key: str = Field(min_length=1, max_length=60)
    title: str | None = Field(default=None, max_length=120)


@router.post("/organizations/{org_uid}/invitations", status_code=201)
def invite_member(org_uid: str, payload: Invitation):
    """Invite somebody into an organization, on its behalf.

    Through `authz/admin.py::create_invitation` — the one implementation, so the
    seat is reserved under the seat lock, only a hash of the token is stored,
    and the invitee sets their own password. Nothing here can set or read one.
    """
    return people.invite(_current(), org_uid, email=payload.email, role_key=payload.role_key,
                         title=payload.title, reason=payload.reason)


class OwnershipTransfer(Confirmed):
    successor_uid: str = Field(min_length=8, max_length=64)
    #: Whether whoever held ownership stays on as an administrator. True by
    #: default, so a transfer does not leave somebody unable to work.
    keep_role: bool = True


@router.post("/organizations/{org_uid}/transfer-ownership")
def transfer_organization(org_uid: str, payload: OwnershipTransfer):
    return orgs.transfer_ownership(_current(), org_uid, successor_uid=payload.successor_uid,
                                   keep_role=payload.keep_role, reason=payload.reason,
                                   password=payload.password, totp=payload.totp)


class LifecycleChange(Confirmed):
    target: Literal["provisioning", "provisioning_failed", "ready", "active", "suspended",
                     "archived", "terminated"]


@router.post("/organizations/{org_uid}/lifecycle")
def set_organization_lifecycle(org_uid: str, payload: LifecycleChange):
    """Move a workspace through its lifecycle. Nothing here deletes anything.

    `authz/lifecycle.py` holds the allowed transitions and refuses the rest, so
    the response to an impossible move names where it *can* go from here.
    """
    return orgs.set_lifecycle(_current(), org_uid, target=payload.target, reason=payload.reason,
                              password=payload.password, totp=payload.totp)


class DomainClaim(Reasoned):
    domain: str = Field(min_length=3, max_length=253)


@router.post("/organizations/{org_uid}/domains", status_code=201)
def claim_domain(org_uid: str, payload: DomainClaim):
    """Record that an organization claims an email domain.

    It grants nothing and joins nobody: no code in this repository adds a person
    to an organization because their address matches. The response names any
    other organization claiming the same domain, which is a question for a
    person rather than a constraint violation.
    """
    return orgs.claim_domain(_current(), org_uid, domain=payload.domain, reason=payload.reason)


class DomainVerification(DomainClaim):
    method: Literal["dns", "email", "manual"]


@router.post("/organizations/{org_uid}/domains/verify")
def verify_domain(org_uid: str, payload: DomainVerification):
    """Record that a claim was proved, and how. Nothing here performs the check."""
    return orgs.verify_domain(_current(), org_uid, domain=payload.domain, method=payload.method,
                              reason=payload.reason)
