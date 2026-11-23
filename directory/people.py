"""Accounts, as the Madhav.ai staff see them — and the four things they may do.

    people.search(query=…)                      the directory
    people.detail(user_uid)                     one account and its memberships
    people.suspend(actor, uid, reason=…, …)      the account cannot sign in
    people.restrict(actor, uid, org_uid, …)      one membership, time-bound

## Every action here is already enforced somewhere

None of this invents an enforcement point, which is why it works rather than
merely recording an intention:

* **Suspending an account** writes `app_users.status`, and
  `authz/engine.py::_principal_block` already refuses every request whose
  account status is anything but `active` (`IDENTITY_INACTIVE`). The next
  request after the write is refused, including one already holding a session
  cookie.
* **Restricting a membership** writes `organization_members.status` (and
  optionally `ends_at`), which the same function already refuses
  (`MEMBERSHIP_INACTIVE`). It does **not** lift itself when `ends_at` passes:
  `_membership_valid` tests `status != 'active'` before it looks at any date,
  so `until` records the intended end and `release` is what acts on it.
* **Revoking sessions** is `auth/sessions.py::revoke_all`, the same call the
  account's own owner makes from Settings.
* **Inviting** is `authz/admin.py::create_invitation`: one implementation, so
  the seat reservation, the hashed token, the email and the audit event happen
  exactly once and in one place. The invitee sets their own password; nothing
  here can set or read one.

## The status column belongs to another project

`app_users` is part of the corpus schema, which this repository reads and
writes but never migrates. So suspension stores a word in the existing `status`
column and **adds nothing** — no column, no CHECK, no metadata key that another
project might also want.

The consequence is that `status` is shared with account closure, which uses
`deleted`. Every write here is therefore a compare-and-set on the status it
expects: suspending requires `active`, reactivating requires `suspended`. A
closed account cannot be suspended into a state that would lose the fact that
it was closed, and a reactivation cannot resurrect one.

## Suspending a sole owner is allowed, and reported

A person may be the only active owner of several organizations. Refusing to
suspend them would make a compromised sole-owner account the one account that
cannot be stopped, so the action goes through — and the response and the audit
record name every organization left with no active owner. The consequence is
stated rather than prevented, because the alternative is worse.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import admin as org_admin, audit as authz_audit
from Backend.authz.principal import Principal, bump_versions
from Backend.db import fetch_all, fetch_one
from Backend.directory import ACTED, DirectoryError
from Backend.governance import sensitive
from Backend.notifications.security import notify_security

log = logging.getLogger(__name__)

#: Event types this module writes. `detail()` reads them back, which is how a
#: screen can say "suspended on the 14th by X, because Y" without a second
#: table to keep in step with the audit trail — and the audit trail is
#: hash-chained and append-only, which no second table would be.
STAFF_EVENTS: tuple[str, ...] = (
    "PLATFORM_ACCOUNT_SUSPENDED", "PLATFORM_ACCOUNT_REACTIVATED",
    "PLATFORM_ACCOUNT_SESSIONS_REVOKED", "PLATFORM_ACCOUNT_PROFILE_CORRECTED",
    "PLATFORM_MEMBERSHIP_RESTRICTED", "PLATFORM_MEMBERSHIP_RELEASED",
    "PLATFORM_MEMBER_INVITED", "PLATFORM_MEMBER_ROLE_CHANGED",
)


def _account(user_uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT id, user_uid::text AS uid, email, full_name, phone, status, created_at, updated_at "
        "FROM app_users WHERE user_uid::text = %s", [user_uid])
    if row is None:
        raise DirectoryError("not_found", "No such account.", status=404)
    return row


def _org(org_uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT id, org_uid::text AS uid, name, org_type, lifecycle_state FROM organizations "
        "WHERE org_uid::text = %s", [org_uid])
    if row is None:
        raise DirectoryError("not_found", "No such organization.", status=404)
    return row




# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def search(*, query: str | None = None, status: str | None = None,
           organization_uid: str | None = None, staff_only: bool = False,
           limit: int = 50, after_id: int | None = None) -> dict[str, Any]:
    """The account directory, paged by id.

    Keyset pagination rather than OFFSET: a directory somebody is working
    through while accounts are being created would skip and repeat rows under
    OFFSET, and the id is already the index.
    """
    limit = max(1, min(int(limit), 200))
    org_id = _org(organization_uid)["id"] if organization_uid else None
    like = f"%{(query or '').strip().lower()}%" if (query or "").strip() else None
    rows = fetch_all(
        """
        SELECT u.id, u.user_uid::text AS uid, u.email, u.full_name, u.status, u.created_at,
               (SELECT count(*) FROM organization_members m
                 WHERE m.user_id = u.id AND m.status = 'active') AS memberships,
               (SELECT max(s.last_seen_at) FROM auth_sessions s WHERE s.user_id = u.id) AS last_seen_at,
               (SELECT ps.role FROM platform_staff ps WHERE ps.user_id = u.id) AS platform_role
          FROM app_users u
         WHERE (%s::text IS NULL OR lower(u.email) LIKE %s OR lower(coalesce(u.full_name, '')) LIKE %s)
           AND (%s::text IS NULL OR u.status = %s)
           AND (%s::bigint IS NULL OR EXISTS (
                 SELECT 1 FROM organization_members m
                  WHERE m.user_id = u.id AND m.organization_id = %s))
           AND (NOT %s OR EXISTS (SELECT 1 FROM platform_staff ps WHERE ps.user_id = u.id))
           AND (%s::bigint IS NULL OR u.id > %s)
         ORDER BY u.id
         LIMIT %s
        """,
        [like, like, like, status, status, org_id, org_id, staff_only, after_id, after_id, limit + 1],
    )
    more = len(rows) > limit
    rows = rows[:limit]
    # The internal id is the pagination cursor and nothing else, so it is
    # returned once, beside the page, rather than on every row.
    return {
        "results": [{key: value for key, value in row.items() if key != "id"} for row in rows],
        "has_more": more,
        "next_after_id": int(rows[-1]["id"]) if rows and more else None,
    }


def detail(user_uid: str) -> dict[str, Any]:
    """One account: its state, where it is a member, and what staff have done to it.

    No matter, document, draft or submission appears here, nor a count of any
    of them. What a person's workspace contains is not operational metadata
    about their account, and reaching it needs an approved support grant that
    tells the customer.
    """
    account = _account(user_uid)
    memberships = fetch_all(
        """
        SELECT o.org_uid::text AS organization_uid, o.name AS organization, o.org_type,
               o.lifecycle_state, m.role, r.name AS role_name, r.key AS role_key,
               m.status, m.seat_status, m.title, m.starts_at, m.ends_at, m.created_at
          FROM organization_members m
          JOIN organizations o ON o.id = m.organization_id
          LEFT JOIN authz_roles r ON r.id = m.role_id
         WHERE m.user_id = %s AND m.removed_at IS NULL
         ORDER BY o.name
        """,
        [account["id"]])
    sessions = fetch_one(
        "SELECT count(*) AS live, max(last_seen_at) AS last_seen_at FROM auth_sessions "
        "WHERE user_id = %s AND revoked_at IS NULL AND expires_at > NOW()", [account["id"]])
    staff = fetch_one("SELECT role, created_at FROM platform_staff WHERE user_id = %s", [account["id"]])
    verified = fetch_one(
        "SELECT max(verified_at) AS verified_at FROM email_verifications "
        "WHERE user_id = %s AND verified_at IS NOT NULL", [account["id"]])
    return {
        "uid": account["uid"],
        "email": account["email"],
        "full_name": account["full_name"],
        "phone": account["phone"],
        "status": account["status"],
        "created_at": account["created_at"],
        "email_verified_at": (verified or {}).get("verified_at"),
        "live_sessions": int((sessions or {}).get("live") or 0),
        "last_seen_at": (sessions or {}).get("last_seen_at"),
        "platform_staff": bool(staff),
        "platform_role": (staff or {}).get("role"),
        "memberships": memberships,
        "staff_actions": staff_actions(user_uid),
    }


def staff_actions(user_uid: str, *, limit: int = 25) -> list[dict[str, Any]]:
    """What staff have done to this account, read from the audit stream.

    Only the event types this module writes, so this is the record of *staff*
    actions and not a window onto a customer's own audit log — reading that is
    `platform.audit.read`, which is a different capability with a different
    gate.
    """
    account = fetch_one("SELECT id FROM app_users WHERE user_uid::text = %s", [user_uid])
    if account is None:
        return []
    return fetch_all(
        """
        SELECT e.event_type, e.created_at, e.metadata, u.email AS actor
          FROM audit_events e
          LEFT JOIN app_users u ON u.id = e.actor_id
         WHERE e.target_user_id = %s AND e.event_type = ANY(%s)
         ORDER BY e.id DESC
         LIMIT %s
        """,
        [account["id"], list(STAFF_EVENTS), max(1, min(limit, 100))])


def owner_orphans(cur, user_id: int) -> list[str]:
    """Organizations this person is the only active owner of.

    Read before a suspension so its consequence can be named. A firm with no
    active owner is administratively frozen: nobody can invite, change a role
    or lift the suspension from inside it.

    **Personal workspaces are excluded.** Everybody is the only owner of their
    own, so including them would name one on every single suspension — and a
    warning that fires every time tells a reader nothing. A Personal workspace
    with no other owner is not a workspace in trouble, it is the definition of
    one.

    Takes the caller's cursor rather than opening its own. A second connection
    inside a transaction that already holds locks is how a deadlock gets built,
    and the answer here has to be the one the suspension is about to act on.
    """
    cur.execute(
        """
        SELECT o.name
          FROM organization_members m
          JOIN organizations o ON o.id = m.organization_id
          LEFT JOIN authz_roles r ON r.id = m.role_id
         WHERE m.user_id = %s AND m.status = 'active' AND m.removed_at IS NULL
           AND o.org_type <> 'individual'
           AND (r.key = 'owner' OR m.role = 'owner')
           AND NOT EXISTS (
                 SELECT 1 FROM organization_members m2
                  LEFT JOIN authz_roles r2 ON r2.id = m2.role_id
                  WHERE m2.organization_id = m.organization_id AND m2.user_id <> m.user_id
                    AND m2.status = 'active' AND m2.removed_at IS NULL
                    AND (r2.key = 'owner' OR m2.role = 'owner'))
         ORDER BY o.name
        """,
        [user_id])
    return [row["name"] for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Account actions
# ---------------------------------------------------------------------------

def suspend(actor: Principal, user_uid: str, *, reason: str,
            password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Stop an account signing in, from the next request.

    Needs step-up and a second person's approval, both declared in
    `authz/registry.py` and applied by `governance/sensitive.py`.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.users.suspend")
    account = _account(user_uid)
    if account["status"] == "suspended":
        raise DirectoryError("conflict", "That account is already suspended.", status=409)
    if account["status"] != "active":
        raise DirectoryError(
            "conflict",
            f"That account is {account['status']}, not active. Suspension applies to an account "
            "somebody can still sign in to.", status=409)
    if int(account["id"]) == actor.user_id:
        raise DirectoryError("invalid", "You cannot suspend your own account.")

    payload = {"user_uid": account["uid"], "action": "suspend"}
    orphaned: list[str] = []
    with sensitive.perform(actor, "platform.users.suspend", action="users.suspend",
                           payload=payload, reason=reason,
                           impact="The account cannot sign in until it is reactivated. Its work is "
                                  "unchanged and nothing is deleted.",
                           target_type="account", target_id=account["uid"], risk="high",
                           password=password, totp=totp) as cur:
        orphaned = owner_orphans(cur, int(account["id"]))
        # Compare-and-set on the status this started from. `status` is shared
        # with account closure, so a blind write could lose the fact that an
        # account was closed.
        cur.execute("UPDATE app_users SET status = 'suspended', updated_at = NOW() "
                    "WHERE id = %s AND status = 'active' RETURNING id", [account["id"]])
        if cur.fetchone() is None:
            raise DirectoryError("conflict", "That account changed while this was being decided. "
                                             "Read it again.", status=409)
        cur.execute("UPDATE auth_sessions SET revoked_at = NOW() "
                    "WHERE user_id = %s AND revoked_at IS NULL", [account["id"]])
        revoked = cur.rowcount or 0
        _notify_account(cur, "account_suspended", account)
        authz_audit.change(cur, actor, "PLATFORM_ACCOUNT_SUSPENDED", organization_id=_platform_org(),
                           resource_type="account", resource_id=account["uid"],
                           action="platform.users.suspend", target_user_id=int(account["id"]),
                           previous={"status": "active"}, new={"status": "suspended"}, reason=reason,
                           metadata={"sessions_revoked": revoked,
                                     "organizations_left_without_an_active_owner": orphaned})
        bump_versions(cur, f"user:{account['id']}")
    return {"uid": account["uid"], "status": "suspended",
            "organizations_left_without_an_active_owner": orphaned}


def reactivate(actor: Principal, user_uid: str, *, reason: str) -> dict[str, Any]:
    """Let a suspended account sign in again.

    Only ever `suspended` -> `active`. A closed account is restored by its own
    owner through the account-closure grace period, not from here: this must
    not become a second, quieter way to undo a deletion.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.users.reactivate")
    account = _account(user_uid)
    if account["status"] == "active":
        raise DirectoryError("conflict", "That account is already active.", status=409)
    if account["status"] != "suspended":
        raise DirectoryError(
            "conflict",
            f"That account is {account['status']}. Only a suspended account is reactivated here; a "
            "closed one is restored through its own grace period.", status=409)

    with sensitive.perform(actor, "platform.users.reactivate", action="users.reactivate",
                           payload={"user_uid": account["uid"], "action": "reactivate"},
                           reason=reason, impact="The account can sign in again.",
                           target_type="account", target_id=account["uid"]) as cur:
        cur.execute("UPDATE app_users SET status = 'active', updated_at = NOW() "
                    "WHERE id = %s AND status = 'suspended' RETURNING id", [account["id"]])
        if cur.fetchone() is None:
            raise DirectoryError("conflict", "That account changed while this was being decided. "
                                             "Read it again.", status=409)
        _notify_account(cur, "account_reactivated", account)
        authz_audit.change(cur, actor, "PLATFORM_ACCOUNT_REACTIVATED", organization_id=_platform_org(),
                           resource_type="account", resource_id=account["uid"],
                           action="platform.users.reactivate", target_user_id=int(account["id"]),
                           previous={"status": "suspended"}, new={"status": "active"}, reason=reason)
        bump_versions(cur, f"user:{account['id']}")
    return {"uid": account["uid"], "status": "active"}


def revoke_sessions(actor: Principal, user_uid: str, *, reason: str,
                    password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """End every signed-in device for this account.

    The account itself is untouched: the person can sign in again immediately.
    This is what to do about a device, not about a person.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.users.revoke_sessions")
    account = _account(user_uid)
    with sensitive.perform(actor, "platform.users.revoke_sessions", action="users.revoke_sessions",
                           payload={"user_uid": account["uid"], "action": "revoke_sessions"},
                           reason=reason,
                           impact="Every signed-in device is signed out. The account can sign in again.",
                           target_type="account", target_id=account["uid"],
                           password=password, totp=totp) as cur:
        cur.execute("UPDATE auth_sessions SET revoked_at = NOW() "
                    "WHERE user_id = %s AND revoked_at IS NULL", [account["id"]])
        revoked = cur.rowcount or 0
        _notify_account(cur, "sessions_revoked", account)
        authz_audit.change(cur, actor, "PLATFORM_ACCOUNT_SESSIONS_REVOKED",
                           organization_id=_platform_org(), resource_type="account",
                           resource_id=account["uid"], action="platform.users.revoke_sessions",
                           target_user_id=int(account["id"]), reason=reason,
                           metadata={"sessions_revoked": revoked})
    return {"uid": account["uid"], "sessions_revoked": revoked}


#: The profile fields staff may correct. Deliberately not the email address:
#: that is the identity somebody signs in with, and changing one goes through
#: `account/service.py`'s verified change flow, which proves the new address
#: belongs to the person. A support engineer correcting a typo in a name is
#: ordinary; silently moving an account to another address is not.
CORRECTABLE = ("full_name", "phone")


def update_profile(actor: Principal, user_uid: str, *, changes: dict[str, Any],
                   reason: str) -> dict[str, Any]:
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.users.update")
    account = _account(user_uid)
    patch = {k: (str(v).strip() or None) if v is not None else None
             for k, v in changes.items() if k in CORRECTABLE}
    if not patch:
        raise DirectoryError("invalid", f"Only {' and '.join(CORRECTABLE)} can be corrected here.")
    if "full_name" in patch and patch["full_name"] is not None and len(patch["full_name"]) > 200:
        raise DirectoryError("invalid", "That name is too long.")
    if "phone" in patch and patch["phone"] is not None and len(patch["phone"]) > 40:
        raise DirectoryError("invalid", "That phone number is too long.")

    with sensitive.perform(actor, "platform.users.update", action="users.update",
                           payload={"user_uid": account["uid"], "changes": dict(sorted(patch.items()))},
                           reason=reason, impact="Corrects profile metadata. No access changes.",
                           target_type="account", target_id=account["uid"]) as cur:
        sets = ", ".join(f"{field} = %s" for field in patch)
        cur.execute(f"UPDATE app_users SET {sets}, updated_at = NOW() WHERE id = %s",
                    [*patch.values(), account["id"]])
        authz_audit.change(cur, actor, "PLATFORM_ACCOUNT_PROFILE_CORRECTED",
                           organization_id=_platform_org(), resource_type="account",
                           resource_id=account["uid"], action="platform.users.update",
                           target_user_id=int(account["id"]), reason=reason,
                           previous={k: account.get(k) for k in patch},
                           new=dict(sorted(patch.items())))
    return {"uid": account["uid"], "corrected": sorted(patch)}


# ---------------------------------------------------------------------------
# Membership actions — one organization at a time
# ---------------------------------------------------------------------------

def restrict(actor: Principal, user_uid: str, organization_uid: str, *, reason: str,
             until: str | None = None, password: str | None = None,
             totp: str | None = None) -> dict[str, Any]:
    """Suspend one membership, optionally until a date.

    Narrower than suspending the account: the person keeps their own Personal
    workspace and every other organization they belong to. This is the right
    answer to a problem inside one firm.

    **The seat is kept.** Suspension does not release it, exactly as the
    organization's own administrators' suspension does not — a restriction that
    freed a seat would let the firm fill it and then be unable to bring the
    person back. Releasing a seat is a separate decision, and the firm's.

    `until` records the date it is *meant* to end, and **it does not end
    itself.**

    This said the opposite, and the opposite is not true: `restrict` sets
    `status = 'suspended'` as well as `ends_at`, and `_membership_valid`
    (`authz/principal.py`) tests `status != 'active'` before it looks at any
    date. So when `until` passes, the membership is still suspended — and now
    also reads as ended — and only `release` restores it. Somebody told "until
    Friday" stayed locked out.

    Nothing was wrong about `ends_at` being read without a sweeper; what was
    wrong was concluding that a *suspended* membership would come back. Until a
    clock step releases expired restrictions, `until` is the intended date and
    `release` is what acts on it.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.users.restrict")
    account = _account(user_uid)
    org = _org(organization_uid)
    membership = fetch_one(
        "SELECT id, status, seat_status, ends_at FROM organization_members "
        "WHERE organization_id = %s AND user_id = %s AND removed_at IS NULL",
        [org["id"], account["id"]])
    if membership is None:
        raise DirectoryError("not_found", "That person is not a member of that organization.",
                             status=404)
    if membership["status"] == "suspended":
        raise DirectoryError("conflict", "That membership is already suspended.", status=409)
    if membership["status"] != "active":
        raise DirectoryError("conflict", f"That membership is {membership['status']}.", status=409)

    payload = {"user_uid": account["uid"], "organization_uid": org["uid"],
               "action": "restrict", "until": until or ""}
    with sensitive.perform(actor, "platform.users.restrict", action="users.restrict",
                           payload=payload, reason=reason,
                           impact=f"The person cannot work in {org['name']}. Their other workspaces, "
                                  "their own Personal workspace and the firm's seat are unaffected.",
                           organization_id=int(org["id"]), target_type="membership",
                           target_id=f"{org['uid']}/{account['uid']}", risk="high",
                           password=password, totp=totp) as cur:
        cur.execute(
            "UPDATE organization_members SET status = 'suspended', ends_at = COALESCE(%s::timestamptz, ends_at), "
            "updated_at = NOW() WHERE id = %s AND status = 'active' RETURNING id",
            [until, membership["id"]])
        if cur.fetchone() is None:
            raise DirectoryError("conflict", "That membership changed while this was being decided.",
                                 status=409)
        cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s "
                    "AND organization_id = %s AND revoked_at IS NULL", [account["id"], org["id"]])
        # The person, and the organization's owners: a restriction one of them
        # did not make is exactly what they should hear about.
        notify_security(cur, "membership_changed", organization_id=int(org["id"]),
                        user_ids=[int(account["id"])], actor_name=ACTED, detail="suspended")
        notify_security(cur, "permission_changed", organization_id=int(org["id"]), roles=("owner",),
                        actor_name=ACTED, email=False)
        authz_audit.change(cur, actor, "PLATFORM_MEMBERSHIP_RESTRICTED",
                           organization_id=int(org["id"]), resource_type="membership",
                           resource_id=account["uid"], action="platform.users.restrict",
                           target_user_id=int(account["id"]), reason=reason,
                           previous={"status": "active"},
                           new={"status": "suspended", "ends_at": until})
        bump_versions(cur, f"org:{org['id']}", f"user:{account['id']}")
    return {"uid": account["uid"], "organization_uid": org["uid"], "status": "suspended",
            "until": until, "seat_kept": True}


def release(actor: Principal, user_uid: str, organization_uid: str, *,
            reason: str) -> dict[str, Any]:
    """Lift a membership restriction.

    Gated on `platform.users.reactivate`, like lifting an account suspension:
    giving access back is a different power from taking it away, and the person
    who may do one need not be the person who may do the other.

    A seat that was explicitly released is not reclaimed silently — the seat
    check runs, and the call is refused when the firm has none free, which is
    the same rule the organization's own administrators meet.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.users.reactivate")
    account = _account(user_uid)
    org = _org(organization_uid)
    membership = fetch_one(
        "SELECT id, status, seat_status FROM organization_members "
        "WHERE organization_id = %s AND user_id = %s AND removed_at IS NULL",
        [org["id"], account["id"]])
    if membership is None:
        raise DirectoryError("not_found", "That person is not a member of that organization.",
                             status=404)
    if membership["status"] != "suspended":
        raise DirectoryError("conflict", f"That membership is {membership['status']}, not suspended.",
                             status=409)

    with sensitive.perform(actor, "platform.users.reactivate", action="users.release_membership",
                           payload={"user_uid": account["uid"], "organization_uid": org["uid"],
                                    "action": "release"},
                           reason=reason, impact=f"The person can work in {org['name']} again.",
                           organization_id=int(org["id"]), target_type="membership",
                           target_id=f"{org['uid']}/{account['uid']}") as cur:
        if (membership.get("seat_status") or "active") != "active":
            from Backend.authz import seats

            seats.check(cur, int(org["id"]), what="bring this person back")
            cur.execute("UPDATE organization_members SET seat_status = 'active' WHERE id = %s",
                        [membership["id"]])
        cur.execute(
            "UPDATE organization_members SET status = 'active', ends_at = NULL, updated_at = NOW() "
            "WHERE id = %s AND status = 'suspended' RETURNING id", [membership["id"]])
        if cur.fetchone() is None:
            raise DirectoryError("conflict", "That membership changed while this was being decided.",
                                 status=409)
        notify_security(cur, "membership_changed", organization_id=int(org["id"]),
                        user_ids=[int(account["id"])], actor_name=ACTED, detail="active")
        authz_audit.change(cur, actor, "PLATFORM_MEMBERSHIP_RELEASED",
                           organization_id=int(org["id"]), resource_type="membership",
                           resource_id=account["uid"], action="platform.users.reactivate",
                           target_user_id=int(account["id"]), reason=reason,
                           previous={"status": "suspended"}, new={"status": "active"})
        bump_versions(cur, f"org:{org['id']}", f"user:{account['id']}")
    return {"uid": account["uid"], "organization_uid": org["uid"], "status": "active"}


def invite(actor: Principal, organization_uid: str, *, email: str, role_key: str,
           title: str | None = None, reason: str) -> dict[str, Any]:
    """Invite somebody into an organization, on the organization's behalf.

    Straight through `authz/admin.py::create_invitation`, which is the one
    implementation: it reserves the seat under the seat lock, stores only a
    hash of the token, queues the email and writes the audit event. The invitee
    sets their own password when they accept — nothing here can set or see one.

    Staff do this when a firm's own administrators cannot: during setup, or
    when the last owner has lost access.

    **An invitation cannot carry the owner role.** This runs under
    `platform.users.invite`, which has neither step-up nor a second person,
    so inviting an owner would be a one-request route to ownership of a
    customer firm — past the two-person gate on
    `platform.orgs.transfer_ownership`. The same guard is on
    `orgs.set_member_role` for the same reason.
    """
    sensitive.gate(actor, "platform.users.invite")
    if role_key == "owner":
        raise DirectoryError(
            "use_transfer_ownership",
            "An invitation cannot make somebody an owner. Invite them with another role, then "
            "use Transfer ownership, which needs step-up and a second person.",
            status=409)
    org = _org(organization_uid)
    role = org_admin.role_by_key(int(org["id"]), role_key)
    payload = {"organization_uid": org["uid"], "email": (email or "").strip().lower(),
               "role": role_key}
    with sensitive.perform(actor, "platform.users.invite", action="users.invite",
                           payload=payload, reason=reason,
                           impact=f"Sends an invitation to join {org['name']} and holds a seat "
                                  "until it is accepted or revoked.",
                           organization_id=int(org["id"]), target_type="organization",
                           target_id=org["uid"]):
        # Nothing is written here. This block exists to clear the gates — the
        # capability, and whatever step-up or approval the registry says this
        # capability needs — before the invitation is created.
        pass
    # `create_invitation` opens its own transaction, reserves the seat under the
    # seat lock, queues the email and writes the audit event naming this actor.
    # It is called after the gates and outside them on purpose: a staff audit
    # row written inside the block above would record an invitation that the
    # seat limit then refused to create.
    created = dict(org_admin.create_invitation(
        int(org["id"]), email=email, role=role, title=title, actor=actor,
        organization_name=org["name"]))
    # The acceptance link carries the live token, and a member of staff has no
    # business holding it: the invitation email already does. Leaving it in
    # this response handed whoever sent the invitation a token they could
    # accept themselves for an address they control — a way into a customer
    # firm with a role attached. The organization's own administrators still
    # see it on their side, where the person inviting is a member.
    created.pop("link", None)
    return {"organization_uid": org["uid"], **created,
            "link_note": "The acceptance link was emailed to the invitee and is deliberately "
                         "not returned here."}


def _platform_org() -> int | None:
    """The tenant an account-level event belongs to.

    An account is not inside any customer's organization, so a suspension is
    recorded in the Madhav.ai platform context — the one nobody works in. A
    membership restriction is different: that belongs in the customer's own
    audit chain, so they can see what was done to their workspace, and those
    calls pass the organization.
    """
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None


def _notify_account(cur, kind: str, account: dict[str, Any]) -> None:
    """Tell the person. Their own Personal workspace is where a notice reaches
    them, since an account-level action belongs to no firm."""
    org = fetch_one(
        "SELECT id FROM organizations WHERE org_type = 'individual' AND owner_user_id = %s",
        [account["id"]])
    if org is None:
        return
    notify_security(cur, kind, organization_id=int(org["id"]), user_ids=[int(account["id"])],
                    actor_name=ACTED)
