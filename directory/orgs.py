"""Organizations, as the Madhav.ai staff see them.

    orgs.search()                            the directory
    orgs.detail(org_uid)                     one workspace: profile, seats, plan, members
    orgs.update(actor, uid, …)               name, and what kind of organization it is
    orgs.set_seats(actor, uid, limit, …)     the ceiling, transactionally
    orgs.transfer_ownership(actor, …)        who administers it
    orgs.set_lifecycle(actor, uid, …)        active, suspended, archived, terminated

## Creating one is not here, and that is deliberate

There is already an implementation: a provisioning run
(`platform.provisioning.run`), which is idempotent, resumable, step-by-step and
invites the owner. A second creation path would be a second set of guarantees —
one of them weaker — and the declared `platform.orgs.create` capability
therefore has no route. `authz/PERMISSIONS.md` reports that as having no
enforcement site, which is the honest way for a capability to wait.

## Lifecycle is not retention, and neither deletes anything

`suspended` stops work in the workspace while leaving the owner able to read
the audit trail, export and lift it. `archived` and `terminated` keep every
read verb, so the work stays readable while it is wound down. None of them
removes anything: deletion is `retention/`, on its own schedule, with its own
capability. `authz/lifecycle.py` holds the allowed transitions and refuses the
rest before any write.

## What the profile is, and why it is beside the organization

`organization_profiles` records the professional sector. It is **not**
`organizations.org_type`, which is `individual | firm | platform` and is read by
a database trigger and by the engine — a law firm and a CA firm are both
structurally a `firm`, and widening that column would put a value through code
asking "is this a firm?" and get the wrong answer. Stage 1 built the table; this
is what finally writes it.

The profile is feature-detected: on a deployment that has not applied
`schema/organization_profiles.sql` the directory still works and simply reports
no profile, rather than failing.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import (admin as org_admin, audit as authz_audit, entitlements, lifecycle,
                           seats)
from Backend.authz.principal import Principal, bump_versions
from Backend.db import fetch_all, fetch_one, table_exists
from Backend.directory import ACTED, DirectoryError
from Backend.governance import sensitive
from Backend.notifications.security import notify_security

log = logging.getLogger(__name__)

#: The sectors `organization_profiles.sector` accepts. Mirrored from the CHECK
#: constraint so a bad value is refused with a sentence rather than a database
#: error, and kept in step by `scratchpad/directory_check.py`, which reads the
#: schema file.
SECTORS: tuple[str, ...] = ("legal", "corporate", "ca", "education", "other")

#: Subtypes offered per sector. The Command Center offers a known set and
#: stores what it offered; the column is free text under a sector because the
#: list differs per profession and will grow.
SUBTYPES: dict[str, tuple[str, ...]] = {
    "legal": ("law_firm", "chambers", "sole_practitioner", "in_house"),
    "corporate": ("in_house", "compliance"),
    "ca": ("ca_firm", "sole_practitioner"),
    "education": ("university", "college", "coaching"),
    "other": (),
}

PROFILE_FIELDS = ("sector", "subtype", "legal_name", "registration_ref", "state_code",
                  "country_code", "notes")


def _org(org_uid: str) -> dict[str, Any]:
    row = fetch_one(
        """
        SELECT id, org_uid::text AS uid, name, org_type, status, lifecycle_state, lifecycle_reason,
               lifecycle_changed_at, access_mode, plan_code, plan_type, seat_limit,
               retention_state, created_at, owner_user_id
          FROM organizations WHERE org_uid::text = %s
        """,
        [org_uid])
    if row is None:
        raise DirectoryError("not_found", "No such organization.", status=404)
    return row


def profiles_available() -> bool:
    return table_exists("organization_profiles")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def search(*, query: str | None = None, sector: str | None = None,
           lifecycle_state: str | None = None, org_type: str | None = None,
           limit: int = 50, after_id: int | None = None) -> dict[str, Any]:
    """The organization directory, paged by id.

    The platform's own context is excluded: it has no members, nobody works in
    it, and listing it among customers invites somebody to try to administer it.
    """
    limit = max(1, min(int(limit), 200))
    like = f"%{(query or '').strip().lower()}%" if (query or "").strip() else None
    profile_join = ("LEFT JOIN organization_profiles p ON p.organization_id = o.id"
                    if profiles_available() else "")
    profile_cols = ("p.sector, p.subtype, p.legal_name" if profiles_available()
                    else "NULL::text AS sector, NULL::text AS subtype, NULL::text AS legal_name")
    sector_filter = ("AND (%s::text IS NULL OR p.sector = %s)" if profiles_available()
                     else "AND (%s::text IS NULL OR %s::text IS NULL)")
    rows = fetch_all(
        f"""
        SELECT o.id, o.org_uid::text AS uid, o.name, o.org_type, o.lifecycle_state, o.access_mode,
               o.plan_code, o.seat_limit, o.retention_state, o.created_at, {profile_cols},
               (SELECT count(*) FROM organization_members m
                 WHERE m.organization_id = o.id AND m.status = 'active'
                   AND m.removed_at IS NULL) AS members
          FROM organizations o
          {profile_join}
         WHERE o.org_type <> 'platform'
           AND (%s::text IS NULL OR lower(o.name) LIKE %s)
           AND (%s::text IS NULL OR o.lifecycle_state = %s)
           AND (%s::text IS NULL OR o.org_type = %s)
           {sector_filter}
           AND (%s::bigint IS NULL OR o.id > %s)
         ORDER BY o.id
         LIMIT %s
        """,
        [like, like, lifecycle_state, lifecycle_state, org_type, org_type, sector, sector,
         after_id, after_id, limit + 1],
    )
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "results": [{key: value for key, value in row.items() if key != "id"} for row in rows],
        "has_more": more,
        "next_after_id": int(rows[-1]["id"]) if rows and more else None,
        "profiles_configured": profiles_available(),
    }


def detail(org_uid: str) -> dict[str, Any]:
    """One organization: who administers it, what it is entitled to, how many
    seats it holds — and nothing it contains.

    No matter, document, draft or submission, and no count of any of them. A
    staff engineer who needs those asks for a support grant, which is scoped,
    expiring, approved by a second person and tells the customer.
    """
    org = _org(org_uid)
    org_id = int(org["id"])
    members = fetch_all(
        """
        SELECT u.user_uid::text AS user_uid, u.email, u.full_name, u.status AS account_status,
               m.role, r.key AS role_key, r.name AS role_name, m.status, m.seat_status, m.title,
               m.starts_at, m.ends_at, m.created_at
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          LEFT JOIN authz_roles r ON r.id = m.role_id
         WHERE m.organization_id = %s AND m.removed_at IS NULL
         ORDER BY (r.key = 'owner') DESC, u.email
        """,
        [org_id])
    invitations = fetch_all(
        """
        SELECT invitation_uid::text AS uid, email, status, expires_at, created_at
          FROM org_invitations
         WHERE organization_id = %s AND status = 'pending'
         ORDER BY created_at DESC
        """,
        [org_id])
    profile = None
    domains: list[dict[str, Any]] = []
    departments: list[dict[str, Any]] = []
    if profiles_available():
        profile = fetch_one(
            "SELECT sector, subtype, legal_name, registration_ref, state_code, country_code, notes, "
            "updated_at FROM organization_profiles WHERE organization_id = %s", [org_id])
        domains = fetch_all(
            "SELECT id, domain, verified_at, verified_method, created_at FROM organization_domains "
            "WHERE organization_id = %s ORDER BY lower(domain)", [org_id])
        if table_exists("organization_departments"):
            departments = fetch_all(
                "SELECT department_uid::text AS uid, name, kind, status FROM organization_departments "
                "WHERE organization_id = %s AND status = 'active' ORDER BY lower(name)", [org_id])
    try:
        entitlement = entitlements.load(org_id).as_dict()
    except Exception:  # noqa: BLE001 - a directory must not fail on a missing plan row
        entitlement = None
    return {
        "uid": org["uid"],
        "name": org["name"],
        "org_type": org["org_type"],
        "lifecycle_state": org["lifecycle_state"],
        "lifecycle_reason": org["lifecycle_reason"],
        "lifecycle_changed_at": org["lifecycle_changed_at"],
        "access_mode": org["access_mode"],
        "retention_state": org["retention_state"],
        "created_at": org["created_at"],
        "profile": profile,
        "profiles_configured": profiles_available(),
        "seats": seats.summary(org_id),
        "entitlement": entitlement,
        "members": members,
        "pending_invitations": invitations,
        "domains": domains,
        "departments": departments,
        "lifecycle_options": sorted(lifecycle.TRANSITIONS.get(org["lifecycle_state"] or "active",
                                                              frozenset())),
    }


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def update(actor: Principal, org_uid: str, *, name: str | None = None,
           profile: dict[str, Any] | None = None, reason: str) -> dict[str, Any]:
    """Correct an organization's name, and record what kind of organization it is."""
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.orgs.update")
    org = _org(org_uid)
    patch = {k: v for k, v in (profile or {}).items() if k in PROFILE_FIELDS}
    if name is not None:
        name = name.strip()
        if not 2 <= len(name) <= 120:
            raise DirectoryError("invalid", "An organization name needs 2 to 120 characters.")
    if patch.get("sector") and patch["sector"] not in SECTORS:
        raise DirectoryError("invalid", f"Sector must be one of {', '.join(SECTORS)}.")
    if patch.get("subtype"):
        allowed = SUBTYPES.get(patch.get("sector") or (
            fetch_one("SELECT sector FROM organization_profiles WHERE organization_id = %s",
                      [org["id"]]) or {}).get("sector") or "", ())
        if allowed and patch["subtype"] not in allowed:
            raise DirectoryError("invalid",
                                 f"Subtype for that sector is one of {', '.join(allowed)}.")
    if patch and not profiles_available():
        raise DirectoryError(
            "not_configured",
            "Organization profiles need schema/organization_profiles.sql, which is not applied on "
            "this deployment.", status=501)
    if name is None and not patch:
        raise DirectoryError("invalid", "Nothing to change.")

    payload = {"organization_uid": org["uid"], "name": name or "",
               "profile": {k: ("" if patch[k] is None else str(patch[k])) for k in sorted(patch)}}
    with sensitive.perform(actor, "platform.orgs.update", action="orgs.update", payload=payload,
                           reason=reason,
                           impact="Changes the organization's name or how it is classified. No "
                                  "access, seat or plan changes.",
                           organization_id=int(org["id"]), target_type="organization",
                           target_id=org["uid"]) as cur:
        if name is not None:
            cur.execute("UPDATE organizations SET name = %s, updated_at = NOW() WHERE id = %s",
                        [name, org["id"]])
        if patch:
            columns = ["organization_id", *sorted(patch), "updated_by", "updated_at"]
            values = [org["id"], *[patch[k] for k in sorted(patch)], actor.user_id]
            placeholders = ", ".join(["%s"] * (len(columns) - 1) + ["NOW()"])
            updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in sorted(patch))
            cur.execute(
                f"INSERT INTO organization_profiles ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT (organization_id) DO UPDATE SET {updates}, "
                "updated_by = EXCLUDED.updated_by, updated_at = NOW()",
                values)
        authz_audit.change(cur, actor, "PLATFORM_ORGANIZATION_UPDATED",
                           organization_id=int(org["id"]), resource_type="organization",
                           resource_id=org["uid"], action="platform.orgs.update", reason=reason,
                           previous={"name": org["name"]},
                           new={"name": name, "profile": payload["profile"]})
        bump_versions(cur, f"org:{org['id']}")
    return detail(org_uid)


def set_seats(actor: Principal, org_uid: str, *, limit: int | None, reason: str) -> dict[str, Any]:
    """Set the seat ceiling.

    Straight through `authz/seats.py::set_limit`, which takes the advisory lock
    in this transaction and counts under it. Lowering the limit below the people
    already there is allowed and **evicts nobody** — it stops new seats being
    filled, and the overage is reported so a screen can say so.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.orgs.manage_seats")
    org = _org(org_uid)
    if limit is not None and not 0 <= int(limit) <= 100000:
        raise DirectoryError("invalid", "A seat limit is between 0 and 100000, or unlimited.")
    before = seats.summary(int(org["id"]))
    with sensitive.perform(actor, "platform.orgs.manage_seats", action="orgs.manage_seats",
                           payload={"organization_uid": org["uid"],
                                    "limit": "unlimited" if limit is None else str(int(limit))},
                           reason=reason,
                           impact="Changes how many people can be added. Nobody is removed and no "
                                  "existing work is affected.",
                           organization_id=int(org["id"]), target_type="organization",
                           target_id=org["uid"]) as cur:
        result = seats.set_limit(cur, int(org["id"]), None if limit is None else int(limit))
        authz_audit.change(cur, actor, "PLATFORM_SEAT_LIMIT_CHANGED",
                           organization_id=int(org["id"]), resource_type="organization",
                           resource_id=org["uid"], action="platform.orgs.manage_seats",
                           reason=reason, previous={"purchased": before["purchased"]},
                           new={"purchased": result["purchased"], "over_by": result["over_by"]})
        bump_versions(cur, f"org:{org['id']}")
    return {"organization_uid": org["uid"], **seats.summary(int(org["id"])),
            "over_by": result["over_by"]}


def set_member_role(actor: Principal, org_uid: str, user_uid: str, *, role_key: str,
                    reason: str) -> dict[str, Any]:
    """Change what somebody's role is in an organization.

    Refuses to take the last active owner's role away: an organization with no
    owner cannot administer itself, and nothing inside it could put that right.

    **And refuses to make somebody an owner at all.** This runs under
    `platform.orgs.manage_members`, which carries neither step-up nor a second
    person, while `platform.orgs.transfer_ownership` carries both. Without the
    guard below, one administrator could hand themselves — or anyone — ownership
    of a customer firm with a single request, and the two-person gate on
    transferring ownership would be decoration. Granting ownership is the same
    act whichever route reaches it, so it goes through the heavier one.
    """
    sensitive.gate(actor, "platform.orgs.manage_members")
    if role_key == "owner":
        raise DirectoryError(
            "use_transfer_ownership",
            "Making somebody an owner goes through Transfer ownership, which needs step-up and "
            "a second person. Changing any other role does not.",
            status=409)
    org = _org(org_uid)
    org_id = int(org["id"])
    role = org_admin.role_by_key(org_id, role_key)
    member = fetch_one(
        "SELECT m.id, m.user_id, m.status, r.key AS role_key FROM organization_members m "
        "LEFT JOIN authz_roles r ON r.id = m.role_id "
        "JOIN app_users u ON u.id = m.user_id "
        "WHERE m.organization_id = %s AND u.user_uid::text = %s AND m.removed_at IS NULL",
        [org_id, user_uid])
    if member is None:
        raise DirectoryError("not_found", "That person is not a member of that organization.",
                             status=404)
    if member["role_key"] == role_key:
        raise DirectoryError("conflict", "That is already their role.", status=409)

    with sensitive.perform(actor, "platform.orgs.manage_members", action="orgs.manage_members",
                           payload={"organization_uid": org["uid"], "user_uid": user_uid,
                                    "role": role_key},
                           reason=reason,
                           impact=f"Changes what this person can do in {org['name']}.",
                           organization_id=org_id, target_type="membership",
                           target_id=f"{org['uid']}/{user_uid}") as cur:
        if member["role_key"] == "owner":
            # The same lock `transfer_ownership` takes, for the same reason.
            # Counting owners without it means two concurrent demotions of a
            # firm's two owners each read 2 under READ COMMITTED, both pass the
            # check, and both commit — leaving a workspace with no owner, which
            # nothing inside it can put right. Transaction-scoped.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        [f"ownership:org:{org_id}"])
            cur.execute(
                """
                SELECT count(*) AS n FROM organization_members m
                 LEFT JOIN authz_roles r ON r.id = m.role_id
                 WHERE m.organization_id = %s AND m.status = 'active' AND m.removed_at IS NULL
                   AND (r.key = 'owner' OR m.role = 'owner')
                """,
                [org_id])
            if int(cur.fetchone()["n"]) <= 1:
                raise DirectoryError(
                    "conflict",
                    "An organization needs at least one owner. Make somebody else an owner first, "
                    "or transfer ownership.", status=409)
        cur.execute(
            "UPDATE organization_members SET role_id = %s, role = %s, updated_at = NOW() WHERE id = %s",
            [role["id"], role_key, member["id"]])
        notify_security(cur, "role_changed", organization_id=org_id,
                        user_ids=[int(member["user_id"])], actor_name=ACTED)
        notify_security(cur, "permission_changed", organization_id=org_id, roles=("owner",),
                        actor_name=ACTED, email=False)
        authz_audit.change(cur, actor, "PLATFORM_MEMBER_ROLE_CHANGED", organization_id=org_id,
                           resource_type="membership", resource_id=user_uid,
                           action="platform.orgs.manage_members",
                           target_user_id=int(member["user_id"]), reason=reason,
                           previous={"role": member["role_key"]}, new={"role": role_key})
        bump_versions(cur, f"org:{org_id}", f"user:{member['user_id']}")
    return {"organization_uid": org["uid"], "user_uid": user_uid, "role": role_key}


def transfer_ownership(actor: Principal, org_uid: str, *, successor_uid: str, reason: str,
                       keep_role: bool = True, password: str | None = None,
                       totp: str | None = None) -> dict[str, Any]:
    """Hand administration of an organization to another active member.

    Mirrors `authz/admin.py::transfer_ownership` exactly, including that it
    changes the owner *role* and not `organizations.owner_user_id` — that
    column is read only for an `individual` context, where it is the one person
    whose Personal workspace it is.

    Which is why a Personal workspace cannot be transferred at all: it is not a
    workspace with an administrator, it is somebody's own.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.orgs.transfer_ownership")
    org = _org(org_uid)
    org_id = int(org["id"])
    if org["org_type"] == "individual":
        raise DirectoryError(
            "invalid",
            "A Personal workspace belongs to one person and cannot be transferred. Their own account "
            "is the only thing that reaches it.")
    successor = fetch_one(
        "SELECT m.id, m.user_id, m.status, r.key AS role_key FROM organization_members m "
        "LEFT JOIN authz_roles r ON r.id = m.role_id JOIN app_users u ON u.id = m.user_id "
        "WHERE m.organization_id = %s AND u.user_uid::text = %s AND m.removed_at IS NULL",
        [org_id, successor_uid])
    if successor is None:
        raise DirectoryError("not_found", "That person is not a member of that organization.",
                             status=404)
    if successor["status"] != "active":
        raise DirectoryError("invalid", "The new owner must be an active member.")
    if successor["role_key"] == "owner":
        raise DirectoryError("conflict", "They are already an owner.", status=409)
    owner_role = org_admin.role_by_key(org_id, "owner")
    admin_role = org_admin.role_by_key(org_id, "admin")

    with sensitive.perform(actor, "platform.orgs.transfer_ownership",
                           action="orgs.transfer_ownership",
                           payload={"organization_uid": org["uid"], "successor_uid": successor_uid,
                                    "keep_role": "yes" if keep_role else "no"},
                           reason=reason,
                           impact=f"{org['name']} will be administered by somebody else. Its matters, "
                                  "documents and audit history are unchanged.",
                           organization_id=org_id, target_type="organization",
                           target_id=org["uid"], risk="high",
                           password=password, totp=totp) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"ownership:org:{org_id}"])
        # Read through the caller's cursor, under the ownership lock taken
        # above: a second connection here would read outside the lock and
        # could miss an owner being added at the same moment.
        cur.execute(
            "SELECT m.user_id, u.user_uid::text AS uid FROM organization_members m "
            "LEFT JOIN authz_roles r ON r.id = m.role_id JOIN app_users u ON u.id = m.user_id "
            "WHERE m.organization_id = %s AND m.status = 'active' AND m.removed_at IS NULL "
            "AND (r.key = 'owner' OR m.role = 'owner')", [org_id])
        previous = [dict(row) for row in cur.fetchall()]
        cur.execute(
            "UPDATE organization_members SET role_id = %s, role = 'owner', updated_at = NOW() "
            "WHERE id = %s", [owner_role["id"], successor["id"]])
        demoted = []
        if keep_role:
            for row in previous:
                cur.execute(
                    "UPDATE organization_members SET role_id = %s, role = 'admin', updated_at = NOW() "
                    "WHERE organization_id = %s AND user_id = %s",
                    [admin_role["id"], org_id, row["user_id"]])
                demoted.append(row["uid"])
        notify_security(cur, "ownership_transferred", organization_id=org_id, roles=("owner",),
                        actor_name=ACTED)
        authz_audit.change(cur, actor, "PLATFORM_OWNERSHIP_TRANSFERRED", organization_id=org_id,
                           resource_type="organization", resource_id=org["uid"],
                           action="platform.orgs.transfer_ownership",
                           target_user_id=int(successor["user_id"]), reason=reason,
                           previous={"owners": [row["uid"] for row in previous]},
                           new={"owner": successor_uid, "previous_owners_kept_as": (
                               "admin" if keep_role else "unchanged")})
        bump_versions(cur, f"org:{org_id}", f"user:{successor['user_id']}",
                      *[f"user:{row['user_id']}" for row in previous])
    return {"organization_uid": org["uid"], "owner_uid": successor_uid,
            "previous_owners": [row["uid"] for row in previous], "demoted_to_admin": demoted}


def set_lifecycle(actor: Principal, org_uid: str, *, target: str, reason: str,
                  password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Move an organization through its lifecycle.

    `authz/lifecycle.py` owns the allowed transitions and refuses the rest
    before any write, so this cannot invent a path between states. Nothing here
    deletes anything, and sessions are deliberately not revoked: a suspended
    organization already refuses every request, and revoking would also throw
    the person out of their own Personal workspace.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.orgs.lifecycle")
    org = _org(org_uid)
    org_id = int(org["id"])
    if org["org_type"] == "individual":
        raise DirectoryError(
            "invalid",
            "A Personal workspace follows its owner's account, not a lifecycle of its own. Suspend "
            "the account instead.")
    if target not in lifecycle.STATES:
        raise DirectoryError("invalid", f"State must be one of {', '.join(lifecycle.STATES)}.")
    current = org["lifecycle_state"] or "active"
    if target not in lifecycle.TRANSITIONS.get(current, frozenset()) and target != current:
        raise DirectoryError(
            "conflict",
            f"An organization cannot go from {current} to {target}. From here it can go to "
            f"{', '.join(sorted(lifecycle.TRANSITIONS.get(current, frozenset()))) or 'nowhere'}.",
            status=409)

    with sensitive.perform(actor, "platform.orgs.lifecycle", action="orgs.lifecycle",
                           payload={"organization_uid": org["uid"], "target": target},
                           reason=reason,
                           impact=_LIFECYCLE_IMPACT.get(target, f"Moves the workspace to {target}."),
                           organization_id=org_id, target_type="organization",
                           target_id=org["uid"], risk="high",
                           password=password, totp=totp) as cur:
        result = lifecycle.transition(cur, org_id, target, actor=actor, reason=reason)
        if result["changed"] and target in ("suspended", "archived", "terminated"):
            notify_security(cur, "subscription_suspended" if target == "suspended"
                            else "workspace_restricted", organization_id=org_id, roles=("owner",),
                            actor_name=ACTED)
        authz_audit.change(cur, actor, "PLATFORM_ORGANIZATION_LIFECYCLE_SET",
                           organization_id=org_id, resource_type="organization",
                           resource_id=org["uid"], action="platform.orgs.lifecycle", reason=reason,
                           previous={"lifecycle_state": current}, new={"lifecycle_state": target})
    return {"organization_uid": org["uid"], **result}


_LIFECYCLE_IMPACT: dict[str, str] = {
    "suspended": "Nobody can work in the workspace. Its owner can still read the audit trail, "
                 "export and ask for the suspension to be lifted. Nothing is deleted.",
    "archived": "The workspace becomes read-only. Everything stays readable and exportable.",
    "terminated": "The workspace is wound down and keeps only its read verbs. This cannot be "
                  "reversed, and it still deletes nothing — deletion is a retention decision.",
    "active": "The workspace works normally again.",
    "ready": "The workspace is marked ready for its owner to start using.",
}


# ---------------------------------------------------------------------------
# Claimed domains
# ---------------------------------------------------------------------------

def claim_domain(actor: Principal, org_uid: str, *, domain: str, reason: str) -> dict[str, Any]:
    """Record that an organization claims an email domain.

    Claiming is not verifying, and nothing in this repository joins a person to
    an organization by their email domain — this records the claim and shows
    whether it was ever proved. Two organizations may both claim one domain:
    which of them is right is a question for a person, not a constraint
    violation at insert time.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.orgs.update")
    org = _org(org_uid)
    if not profiles_available():
        raise DirectoryError("not_configured",
                             "Organization profiles need schema/organization_profiles.sql.",
                             status=501)
    cleaned = (domain or "").strip().lower().lstrip("@")
    if "." not in cleaned or len(cleaned) > 253 or " " in cleaned:
        raise DirectoryError("invalid", "Enter a domain such as 'example.com'.")
    with sensitive.perform(actor, "platform.orgs.update", action="orgs.claim_domain",
                           payload={"organization_uid": org["uid"], "domain": cleaned},
                           reason=reason,
                           impact="Records a claim. It grants nothing and joins nobody to the "
                                  "workspace.",
                           organization_id=int(org["id"]), target_type="organization",
                           target_id=org["uid"]) as cur:
        cur.execute(
            "INSERT INTO organization_domains (organization_id, domain, added_by) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
            [org["id"], cleaned, actor.user_id])
        row = cur.fetchone()
        if row is None:
            raise DirectoryError("conflict", "That organization already claims that domain.",
                                 status=409)
        authz_audit.change(cur, actor, "PLATFORM_ORGANIZATION_DOMAIN_CLAIMED",
                           organization_id=int(org["id"]), resource_type="organization",
                           resource_id=org["uid"], action="platform.orgs.update", reason=reason,
                           new={"domain": cleaned})
    also = fetch_all(
        "SELECT o.name FROM organization_domains d JOIN organizations o ON o.id = d.organization_id "
        "WHERE lower(d.domain) = %s AND d.organization_id <> %s", [cleaned, org["id"]])
    return {"organization_uid": org["uid"], "domain": cleaned, "verified": False,
            "also_claimed_by": [r["name"] for r in also]}


def verify_domain(actor: Principal, org_uid: str, *, domain: str, method: str,
                  reason: str) -> dict[str, Any]:
    """Record that a claimed domain was proved, and how.

    `method` is kept because a later reader has to judge how much the
    verification is worth: a DNS record is evidence, somebody confirming it out
    of band is a person's word. Nothing here performs the check — this records
    that it was performed.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.orgs.update")
    org = _org(org_uid)
    if not profiles_available():
        raise DirectoryError("not_configured",
                             "Organization profiles need schema/organization_profiles.sql.",
                             status=501)
    if method not in ("dns", "email", "manual"):
        raise DirectoryError("invalid", "Method is dns, email or manual.")
    cleaned = (domain or "").strip().lower().lstrip("@")
    with sensitive.perform(actor, "platform.orgs.update", action="orgs.verify_domain",
                           payload={"organization_uid": org["uid"], "domain": cleaned,
                                    "method": method},
                           reason=reason,
                           impact="Records that a domain claim was proved. It still grants nothing.",
                           organization_id=int(org["id"]), target_type="organization",
                           target_id=org["uid"]) as cur:
        cur.execute(
            "UPDATE organization_domains SET verified_at = NOW(), verified_by = %s, "
            "verified_method = %s WHERE organization_id = %s AND lower(domain) = %s "
            "AND verified_at IS NULL RETURNING id",
            [actor.user_id, method, org["id"], cleaned])
        if cur.fetchone() is None:
            raise DirectoryError(
                "conflict",
                "That domain is not claimed by this organization, or was already verified.",
                status=409)
        authz_audit.change(cur, actor, "PLATFORM_ORGANIZATION_DOMAIN_VERIFIED",
                           organization_id=int(org["id"]), resource_type="organization",
                           resource_id=org["uid"], action="platform.orgs.update", reason=reason,
                           new={"domain": cleaned, "method": method})
    return {"organization_uid": org["uid"], "domain": cleaned, "verified": True, "method": method}
