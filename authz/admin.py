"""Organization administration: members, invitations, roles, profiles, teams,
matter assignments, grants, ethical walls, policies, offboarding.

Every function takes the acting principal, checks its capability first, makes
the change and its audit record in one transaction, and bumps the
authorization version so the change is effective on the next request.

Privilege escalation is refused structurally: nobody can hand out a role or
profile carrying capabilities they do not hold themselves, nobody changes
their own role, and the last owner cannot be removed or demoted.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from Backend.authz import (clock, audit as authz_audit, engine, entitlements, lifecycle,
                          registry, resources as res, seats)
from Backend.authz.guard import AccessDenied, require, require_capability
from Backend.authz.principal import Principal, bump_versions, user_principal
from Backend.authz.resources import Resource
from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.messaging import outbox
from Backend.notifications.security import notify_security


class AdminError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code          # invalid | conflict | not_found
        self.message = message


def _display(p: Principal | None) -> str | None:
    """A person's display name for a notice — never their email address."""
    if p is None or p.user_id is None:
        return None
    row = fetch_one("SELECT COALESCE(full_name, 'Someone') AS name FROM app_users WHERE id = %s", [p.user_id])
    return (row or {}).get("name")


def _seat_guard(fn, *args, **kwargs):
    """Run a seat check, reporting a full organization as a conflict.

    `seats.SeatLimitReached` carries the numbers; this turns it into the same
    shape every other administrative refusal has, so the API answers 409 with a
    message that names the limit instead of a 500.
    """
    try:
        return fn(*args, **kwargs)
    except seats.SeatLimitReached as exc:
        raise AdminError("conflict", str(exc)) from None


def _firm(p: Principal) -> int:
    if p.context is None or p.context.personal:
        raise AdminError("invalid", "This is available inside an organization.")
    return p.context.id


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return clock.now()


def _caps(p: Principal) -> set[str]:
    return {c for c in registry.CAPABILITIES if engine.authorize_capability(p, c).allowed}


def _guard_escalation(p: Principal, rules: dict) -> None:
    missing = set(rules.get("capabilities", [])) - _caps(p)
    if missing:
        raise AccessDenied(engine.Decision(False, "role.manage", "PRIVILEGE_ESCALATION"), not_found=False)


def _user_by_uid(org_id: int, user_uid: str, *, member: bool = True) -> dict:
    row = fetch_one(
        """
        SELECT u.id, u.user_uid::text AS user_uid, u.email, u.full_name, m.id AS membership_id,
               m.membership_uid::text AS membership_uid, m.status, m.seat_status, m.role_id, r.key AS role_key
        FROM app_users u
        LEFT JOIN organization_members m ON m.user_id = u.id AND m.organization_id = %s
        LEFT JOIN authz_roles r ON r.id = m.role_id
        WHERE u.user_uid::text = %s
        """,
        [org_id, user_uid],
    )
    if not row or (member and row.get("membership_id") is None):
        raise AdminError("not_found", "No such member.")
    return row


def role_by_key(org_id: int, key: str) -> dict:
    """One of the organization's roles, by its key. For callers outside this
    module (the provisioning service) that need a role to invite against."""
    return _role(org_id, key=key)


def _role(org_id: int, *, key: str | None = None, uid: str | None = None) -> dict:
    if uid:
        row = fetch_one("SELECT r.*, r.role_uid::text AS uid, p.rules FROM authz_roles r "
                        "JOIN authz_profiles p ON p.id = r.profile_id "
                        "WHERE r.organization_id = %s AND r.role_uid::text = %s AND r.archived_at IS NULL",
                        [org_id, uid])
    else:
        row = fetch_one("SELECT r.*, r.role_uid::text AS uid, p.rules FROM authz_roles r "
                        "JOIN authz_profiles p ON p.id = r.profile_id "
                        "WHERE r.organization_id = %s AND r.key = %s AND r.archived_at IS NULL",
                        [org_id, key])
    if not row:
        raise AdminError("not_found", "No such role.")
    row["rules"] = registry.validate_rules(row["rules"])
    return row


def _active_owner_count(cur, org_id: int) -> int:
    cur.execute(
        """
        SELECT count(*) AS n FROM organization_members m JOIN authz_roles r ON r.id = m.role_id
        WHERE m.organization_id = %s AND m.status = 'active' AND r.key = 'owner'
        """,
        [org_id],
    )
    return int(cur.fetchone()["n"])


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------

def list_members(p: Principal) -> list[dict]:
    org = p.context.id if p.context else None
    if org is None:
        return []
    if p.personal_owner:
        rows = fetch_all(
            "SELECT u.user_uid::text AS user_uid, u.full_name, u.email FROM app_users u WHERE u.id = %s",
            [p.user_id])
        return [dict(r, role="owner", role_name="Owner", status="active", title=None, teams=[]) for r in rows]
    require_capability("member.view", who=p)
    if not p.snapshot.policy.get("member_directory_visible", True) and not engine.authorize_capability(
            p, "member.manage").allowed:
        require_capability("member.manage", who=p)
    rows = fetch_all(
        """
        SELECT u.user_uid::text AS user_uid, u.full_name, u.email, m.membership_uid::text AS membership_uid,
               m.status, m.seat_status, m.title, m.created_at AS joined_at, m.ends_at,
               r.key AS role, r.name AS role_name, r.role_uid::text AS role_uid,
               COALESCE((SELECT array_agg(t.name ORDER BY t.name) FROM team_members tm
                         JOIN teams t ON t.id = tm.team_id AND t.archived_at IS NULL
                         WHERE tm.user_id = u.id AND tm.organization_id = m.organization_id), '{}') AS teams
        FROM organization_members m
        JOIN app_users u ON u.id = m.user_id
        LEFT JOIN authz_roles r ON r.id = m.role_id
        WHERE m.organization_id = %s AND m.status IN ('active', 'suspended', 'invited')
        ORDER BY u.full_name NULLS LAST, u.email
        """,
        [org],
    )
    manage = engine.authorize_capability(p, "member.manage").allowed
    out = []
    for r in rows:
        item = to_jsonable(dict(r))
        if not manage:
            # The directory shows people, not their employment administration.
            for k in ("seat_status", "ends_at", "membership_uid"):
                item.pop(k, None)
        out.append(item)
    return out


def invite(p: Principal, *, email: str, role_key: str, team_uids: list[str] | None = None,
           title: str | None = None) -> dict:
    """Invite someone into this organization. Needs `member.manage`."""
    org = _firm(p)
    require_capability("member.manage", who=p)
    role = _role(org, key=role_key)
    _guard_escalation(p, role["rules"])
    return create_invitation(org, email=email, role=role, team_uids=team_uids, title=title, actor=p,
                             organization_name=p.context.name)


def create_invitation(org: int, *, email: str, role: dict, team_uids: list[str] | None = None,
                      title: str | None = None, actor: Principal | None = None,
                      organization_name: str | None = None) -> dict:
    """Write one invitation: seat, token, email and audit.

    The single implementation, with two authorization front doors — `invite()`
    above for an administrator with `member.manage`, and the provisioning
    service for platform staff setting up a contracted organization. Neither
    reimplements the rules: the seat reservation, the token hashing, the outbox
    message and the audit event all happen exactly once, here.
    """
    email = (email or "").strip().lower()
    if "@" not in email or len(email) > 254:
        raise AdminError("invalid", "Enter a valid email address.")
    existing = fetch_one(
        "SELECT m.status FROM organization_members m JOIN app_users u ON u.id = m.user_id "
        "WHERE m.organization_id = %s AND lower(u.email) = %s", [org, email])
    if existing and existing["status"] in ("active", "suspended"):
        raise AdminError("conflict", "That person is already a member.")
    if organization_name is None:
        row = fetch_one("SELECT name FROM organizations WHERE id = %s", [org])
        organization_name = (row or {}).get("name") or "your organization"
    team_ids = _team_ids(org, team_uids or [])
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(days=get_settings().invitation_ttl_days)
    link = f"{get_settings().app_base_url.rstrip('/')}/invite/{token}"
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE org_invitations SET status = 'revoked', responded_at = NOW() "
                    "WHERE organization_id = %s AND lower(email) = %s AND status = 'pending'", [org, email])
        # A pending invitation holds a seat: reserved here, under the seat lock,
        # so two administrators cannot both invite into the last one.
        _seat_guard(seats.reserve, cur, org, what="invite someone")
        cur.execute(
            """
            INSERT INTO org_invitations (organization_id, email, token_hash, role_id, team_ids, title,
                                         expires_at, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING invitation_uid::text AS uid, expires_at
            """,
            [org, email, _hash(token), role["id"], team_ids, title, expires,
             actor.user_id if actor else None],
        )
        inv = dict(cur.fetchone())
        outbox.queue(cur, organization_id=org, recipient=email, kind="org_invitation",
                     subject=f"You're invited to {organization_name} on Madhav.ai",
                     body=(f"You have been invited to join {organization_name} on Madhav.ai as "
                           f"{role['name']}.\n\nAccept the invitation: {link}\n\n"
                           f"This link expires on {expires:%d %b %Y}."))
        # The invitee is told by email through the outbox above; the
        # organization's owners are told that somebody was invited.
        notify_security(cur, "org_invitation", organization_id=org, roles=("owner",),
                        actor_name=_display(actor), entity_type="invitation", entity_uid=inv["uid"],
                        email=False)
        authz_audit.change(cur, actor, "MEMBER_INVITED", organization_id=org, resource_type="invitation",
                           resource_id=inv["uid"], action="member.invite",
                           new={"email": email, "role": role["key"], "teams": team_ids})
    outbox.try_deliver()
    return {"uid": inv["uid"], "email": email, "role": role["key"], "expires_at": to_jsonable(inv["expires_at"]),
            # Shown to the inviting admin so an invitation works without email delivery.
            "link": link}


def list_invitations(p: Principal) -> list[dict]:
    org = _firm(p)
    require_capability("member.manage", who=p)
    rows = fetch_all(
        """
        SELECT i.invitation_uid::text AS uid, i.email, i.status, i.expires_at, i.created_at,
               r.key AS role, r.name AS role_name, u.full_name AS invited_by
        FROM org_invitations i JOIN authz_roles r ON r.id = i.role_id
        LEFT JOIN app_users u ON u.id = i.created_by
        WHERE i.organization_id = %s AND i.status = 'pending' ORDER BY i.created_at DESC
        """,
        [org],
    )
    now = _now()
    return [to_jsonable(dict(r, status="expired" if r["expires_at"] <= now else r["status"])) for r in rows]


def revoke_invitation(p: Principal, uid: str) -> None:
    org = _firm(p)
    require_capability("member.manage", who=p)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE org_invitations SET status = 'revoked', responded_at = NOW(), responded_by = %s "
                    "WHERE organization_id = %s AND invitation_uid::text = %s AND status = 'pending' "
                    "RETURNING email", [p.user_id, org, uid])
        row = cur.fetchone()
        if not row:
            raise AdminError("not_found", "No such pending invitation.")
        authz_audit.change(cur, p, "INVITATION_REVOKED", organization_id=org, resource_type="invitation",
                           resource_id=uid, action="member.invite", previous={"email": row["email"]})


def invitation_preview(token: str) -> dict:
    """What an invitation link shows before it is accepted: the organization's
    name and the role — nothing about its matters or members."""
    row = fetch_one(
        """
        SELECT i.status, i.expires_at, i.email, o.name, r.name AS role_name
        FROM org_invitations i JOIN organizations o ON o.id = i.organization_id
        JOIN authz_roles r ON r.id = i.role_id
        WHERE i.token_hash = %s
        """,
        [_hash(token)],
    )
    if not row or row["status"] != "pending" or row["expires_at"] <= _now():
        raise AdminError("not_found", "This invitation is not valid any more.")
    local, _, domain = row["email"].partition("@")
    return {"organization": row["name"], "role": row["role_name"],
            "email_hint": f"{local[:1]}***@{domain}", "expires_at": to_jsonable(row["expires_at"])}


def respond_to_invitation(p: Principal, token: str, *, accept: bool) -> dict:
    """The signed-in user accepts or declines. Their email must be the invited one."""
    if p.kind != "user":
        raise AdminError("invalid", "Sign in to respond to an invitation.")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM org_invitations WHERE token_hash = %s FOR UPDATE", [_hash(token)])
        inv = cur.fetchone()
        if not inv or inv["status"] != "pending" or inv["expires_at"] <= _now():
            raise AdminError("not_found", "This invitation is not valid any more.")
        if (p.email or "").lower() != inv["email"].lower():
            # Not for this account. Do not say whose it is.
            raise AdminError("not_found", "This invitation is not valid any more.")
        org = int(inv["organization_id"])
        cur.execute("SELECT org_uid::text AS uid, name FROM organizations WHERE id = %s AND org_type = 'firm' "
                    "AND status = 'active'", [org])
        org_row = cur.fetchone()
        if not org_row:
            raise AdminError("not_found", "This invitation is not valid any more.")
        if not accept:
            cur.execute("UPDATE org_invitations SET status = 'rejected', responded_by = %s, responded_at = NOW() "
                        "WHERE id = %s", [p.user_id, inv["id"]])
            authz_audit.change(cur, p, "INVITATION_REJECTED", organization_id=org, resource_type="invitation",
                               resource_id=str(inv["invitation_uid"]), action="member.invite")
            return {"accepted": False}
        _seat_guard(seats.convert, cur, org, invitation_id=int(inv["id"]))
        cur.execute(
            """
            INSERT INTO organization_members (organization_id, user_id, role, role_id, permissions, status,
                                              seat_status, title, invited_by_user_id)
            VALUES (%s, %s, 'member', %s, '{}'::jsonb, 'active', 'active', %s, %s)
            ON CONFLICT (organization_id, user_id) DO UPDATE
                SET status = 'active', seat_status = 'active', role_id = EXCLUDED.role_id,
                    title = EXCLUDED.title, removed_at = NULL, removed_by = NULL, ends_at = NULL,
                    starts_at = NULL
            """,
            [org, p.user_id, inv["role_id"], inv.get("title"), inv["created_by"]],
        )
        for team_id in inv.get("team_ids") or []:
            cur.execute("INSERT INTO team_members (team_id, user_id, organization_id, added_by) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        [team_id, p.user_id, org, inv["created_by"]])
        cur.execute("UPDATE org_invitations SET status = 'accepted', responded_by = %s, responded_at = NOW() "
                    "WHERE id = %s", [p.user_id, inv["id"]])
        # The invitation was mailed to this address, and only the account
        # registered under it may accept: the same proof a confirmation code is.
        from Backend.auth import email_verification

        email_verification.mark_verified(cur, p.user_id, inv["email"], via="invitation", organization_id=org)
        authz_audit.change(cur, p, "ORGANIZATION_MEMBER_ADDED", organization_id=org, resource_type="membership",
                           resource_id=p.user_uid, action="member.invite", target_user_id=p.user_id,
                           new={"role_id": inv["role_id"]})
        bump_versions(cur, f"org:{org}", f"user:{p.user_id}")
        return {"accepted": True, "context": {"uid": org_row["uid"], "name": org_row["name"],
                                              "type": "organization"}}


def update_member(p: Principal, user_uid: str, *, role_key: str | None = None, title: str | None = None,
                  seat_status: str | None = None, ends_at: datetime | None | str = "keep") -> dict:
    org = _firm(p)
    require_capability("member.manage", who=p)
    target = _user_by_uid(org, user_uid)
    if int(target["id"]) == p.user_id and role_key is not None:
        raise AdminError("invalid", "You cannot change your own role.")
    with db_cursor(commit=True) as cur:
        previous = {"role": target.get("role_key")}
        sets, params = [], []
        if role_key is not None:
            role = _role(org, key=role_key)
            _guard_escalation(p, role["rules"])
            if target.get("role_key") == "owner" and role_key != "owner" and _active_owner_count(cur, org) <= 1:
                raise AdminError("conflict", "An organization needs at least one owner.")
            if role_key == "owner" and "org.manage" not in _caps(p):
                raise AccessDenied(engine.Decision(False, "member.manage", "PRIVILEGE_ESCALATION"), not_found=False)
            sets.append("role_id = %s")
            params.append(role["id"])
            sets.append("role = %s")
            params.append("owner" if role_key == "owner" else ("admin" if role_key == "admin" else "member"))
        if title is not None:
            sets.append("title = %s")
            params.append(title.strip()[:120] or None)
        if seat_status is not None:
            if seat_status not in ("active", "inactive"):
                raise AdminError("invalid", "Seat status must be active or inactive.")
            if seat_status == "active" and (target.get("seat_status") or "active") == "inactive":
                # Giving a seat back needs one to be free.
                _seat_guard(seats.check, cur, org, what="give this person a seat back")
            sets.append("seat_status = %s")
            params.append(seat_status)
        if ends_at != "keep":
            sets.append("ends_at = %s")
            params.append(ends_at)
        if not sets:
            return {"changed": False}
        cur.execute(f"UPDATE organization_members SET {', '.join(sets)}, updated_at = NOW() "
                    f"WHERE organization_id = %s AND user_id = %s", [*params, org, target["id"]])
        notify_security(cur, "role_changed" if role_key else "membership_changed", organization_id=org,
                        user_ids=[int(target["id"])], actor_name=_display(p))
        authz_audit.change(cur, p, "ROLE_CHANGED" if role_key else "MEMBER_UPDATED", organization_id=org,
                           resource_type="membership", resource_id=user_uid, action="member.manage",
                           target_user_id=int(target["id"]), previous=previous,
                           new={"role": role_key, "title": title, "seat_status": seat_status})
        bump_versions(cur, f"org:{org}", f"user:{target['id']}")
    return {"changed": True}


def set_member_status(p: Principal, user_uid: str, status: str, *, reason: str | None = None) -> dict:
    """Suspend or reactivate. Suspension denies everything in this organization
    from the next request, and ends the member's sessions opened here."""
    org = _firm(p)
    require_capability("member.manage", who=p)
    if status not in ("active", "suspended"):
        raise AdminError("invalid", "Status must be active or suspended.")
    target = _user_by_uid(org, user_uid)
    if int(target["id"]) == p.user_id:
        raise AdminError("invalid", "You cannot change your own membership status.")
    with db_cursor(commit=True) as cur:
        if status == "suspended" and target.get("role_key") == "owner" and _active_owner_count(cur, org) <= 1:
            raise AdminError("conflict", "An organization needs at least one owner.")
        if status == "active" and (target.get("seat_status") or "active") == "inactive":
            # Suspension keeps the seat, so this only bites where the seat was
            # explicitly released — bringing someone back needs a free one.
            _seat_guard(seats.check, cur, org, what="bring this person back")
            cur.execute("UPDATE organization_members SET seat_status = 'active' "
                        "WHERE organization_id = %s AND user_id = %s", [org, target["id"]])
        cur.execute("UPDATE organization_members SET status = %s, updated_at = NOW() "
                    "WHERE organization_id = %s AND user_id = %s AND status IN ('active', 'suspended')",
                    [status, org, target["id"]])
        if status == "suspended":
            cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND organization_id = %s "
                        "AND revoked_at IS NULL", [target["id"], org])
        notify_security(cur, "membership_changed", organization_id=org, user_ids=[int(target["id"])],
                        actor_name=_display(p), detail=status)
        authz_audit.change(cur, p, "MEMBER_SUSPENDED" if status == "suspended" else "MEMBER_REACTIVATED",
                           organization_id=org, resource_type="membership", resource_id=user_uid,
                           action="member.manage", target_user_id=int(target["id"]),
                           previous={"status": target["status"]}, new={"status": status}, reason=reason)
        bump_versions(cur, f"org:{org}", f"user:{target['id']}")
    return {"status": status}


def offboard(p: Principal, user_uid: str, *, successor_uid: str | None = None,
             revoke_shares: bool = False, reason: str | None = None) -> dict:
    """End a member's participation. One transaction:

    membership departed · sessions opened in this organization revoked ·
    assignments ended (handed to the successor when named) · their grants
    revoked · team memberships removed · their external shares listed (and
    revoked if asked) · versions bumped · audited.

    Organization-owned work stays exactly where it is; the member's Personal
    context is untouched.
    """
    org = _firm(p)
    require_capability("member.offboard", who=p)
    target = _user_by_uid(org, user_uid)
    uid = int(target["id"])
    if uid == p.user_id:
        raise AdminError("invalid", "You cannot offboard yourself.")
    successor = None
    if successor_uid:
        successor = _user_by_uid(org, successor_uid)
        if successor["status"] != "active" or int(successor["id"]) == uid:
            raise AdminError("invalid", "The successor must be another active member.")
    report: dict[str, Any] = {"reassigned": [], "unassigned_matters": [], "grants_revoked": 0,
                              "sessions_revoked": 0, "shares": [], "shares_revoked": 0}
    with db_cursor(commit=True) as cur:
        if target.get("role_key") == "owner" and _active_owner_count(cur, org) <= 1:
            raise AdminError("conflict", "An organization needs at least one owner.")
        # Departing frees the seat. Suspension deliberately does not — that is
        # reversible and usually temporary — but offboarding is the end.
        cur.execute("UPDATE organization_members SET status = 'departed', seat_status = 'inactive', "
                    "removed_at = NOW(), removed_by = %s, updated_at = NOW() "
                    "WHERE organization_id = %s AND user_id = %s", [p.user_id, org, uid])
        cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND organization_id = %s "
                    "AND revoked_at IS NULL RETURNING id", [uid, org])
        report["sessions_revoked"] = len(cur.fetchall())
        cur.execute(
            "SELECT a.id, a.matter_id, a.assignment_role, a.scope, m.matter_uid::text AS matter_uid "
            "FROM matter_assignments a JOIN workspace_matters m ON m.id = a.matter_id "
            "WHERE a.organization_id = %s AND a.subject_type = 'user' AND a.subject_id = %s "
            "AND a.status IN ('proposed', 'active', 'suspended')", [org, uid])
        for a in cur.fetchall():
            cur.execute("UPDATE matter_assignments SET status = %s, ended_at = NOW(), ended_by = %s WHERE id = %s",
                        ["reassigned" if successor else "completed", p.user_id, a["id"]])
            if successor:
                cur.execute(
                    """
                    INSERT INTO matter_assignments (organization_id, matter_id, subject_type, subject_id,
                                                    assignment_role, scope, created_by, reason)
                    VALUES (%s, %s, 'user', %s, %s, %s, %s, 'offboarding handover')
                    ON CONFLICT DO NOTHING
                    """,
                    [org, a["matter_id"], successor["id"], a["assignment_role"],
                     as_jsonb(a["scope"]) if a.get("scope") else None, p.user_id])
                report["reassigned"].append(a["matter_uid"])
            elif a["assignment_role"] == "responsible":
                report["unassigned_matters"].append(a["matter_uid"])
        cur.execute("UPDATE authz_grants SET revoked_at = NOW(), revoked_by = %s WHERE organization_id = %s "
                    "AND subject_type = 'user' AND subject_id = %s AND revoked_at IS NULL RETURNING id",
                    [p.user_id, org, uid])
        report["grants_revoked"] = len(cur.fetchall())
        cur.execute("DELETE FROM team_members WHERE organization_id = %s AND user_id = %s", [org, uid])
        cur.execute("SELECT share_uid::text AS uid, recipient_email, resource_type, expires_at FROM resource_shares "
                    "WHERE organization_id = %s AND created_by = %s AND status = 'active'", [org, uid])
        shares = [to_jsonable(dict(r)) for r in cur.fetchall()]
        report["shares"] = shares
        if revoke_shares and shares:
            cur.execute("UPDATE resource_shares SET status = 'revoked', revoked_at = NOW(), revoked_by = %s, "
                        "revoke_reason = 'offboarding' WHERE organization_id = %s AND created_by = %s "
                        "AND status = 'active'", [p.user_id, org, uid])
            report["shares_revoked"] = len(shares)
        notify_security(cur, "removed_from_org", organization_id=org, user_ids=[uid],
                        actor_name=_display(p))
        authz_audit.change(cur, p, "MEMBER_OFFBOARDED", organization_id=org, resource_type="membership",
                           resource_id=user_uid, action="member.offboard", target_user_id=uid,
                           previous={"status": target["status"], "role": target.get("role_key")},
                           new={"status": "departed", "successor": successor_uid,
                                "reassigned": len(report["reassigned"]),
                                "grants_revoked": report["grants_revoked"],
                                "shares_revoked": report["shares_revoked"]},
                           reason=reason)
        bump_versions(cur, f"org:{org}", f"user:{uid}")
    return report


# ---------------------------------------------------------------------------
# Roles and profiles
# ---------------------------------------------------------------------------

def list_roles(p: Principal) -> list[dict]:
    org = _firm(p)
    if not (engine.authorize_capability(p, "role.manage").allowed
            or engine.authorize_capability(p, "member.manage").allowed):
        require_capability("role.manage", who=p)
    rows = fetch_all(
        """
        SELECT r.role_uid::text AS uid, r.key, r.name, r.description, r.is_system,
               p.profile_uid::text AS profile_uid, p.key AS profile_key, p.name AS profile_name,
               p.rules, p.version,
               (SELECT count(*) FROM organization_members m WHERE m.role_id = r.id AND m.status = 'active') AS members
        FROM authz_roles r JOIN authz_profiles p ON p.id = r.profile_id
        WHERE r.organization_id = %s AND r.archived_at IS NULL
        ORDER BY r.is_system DESC, r.id
        """,
        [org],
    )
    return [to_jsonable(dict(r)) for r in rows]


def update_profile(p: Principal, profile_uid: str, rules: dict, *, reason: str | None = None) -> dict:
    org = _firm(p)
    require_capability("role.manage", who=p)
    try:
        clean = registry.validate_rules(rules)
    except ValueError as exc:
        raise AdminError("invalid", str(exc)) from None
    _guard_escalation(p, clean)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, key, rules, version FROM authz_profiles WHERE organization_id = %s "
                    "AND profile_uid::text = %s AND archived_at IS NULL FOR UPDATE", [org, profile_uid])
        row = cur.fetchone()
        if not row:
            raise AdminError("not_found", "No such profile.")
        if row["key"] == "owner" and "org.manage" not in clean["capabilities"]:
            raise AdminError("conflict", "The owner profile must keep organization management.")
        version = int(row["version"]) + 1
        cur.execute("UPDATE authz_profiles SET rules = %s, version = %s, updated_at = NOW() WHERE id = %s",
                    [as_jsonb(clean), version, row["id"]])
        cur.execute("INSERT INTO authz_profile_versions (profile_id, organization_id, version, rules, changed_by, "
                    "reason) VALUES (%s, %s, %s, %s, %s, %s)",
                    [row["id"], org, version, as_jsonb(clean), p.user_id, reason])
        authz_audit.change(cur, p, "PERMISSION_CHANGED", organization_id=org, resource_type="profile",
                           resource_id=profile_uid, action="role.manage", previous=row["rules"], new=clean,
                           reason=reason)
        bump_versions(cur, f"org:{org}")
    return {"version": version}


def create_role(p: Principal, *, name: str, based_on: str, description: str | None = None) -> dict:
    """A custom role: a new profile cloned from an existing role's profile."""
    org = _firm(p)
    require_capability("role.manage", who=p)
    name = (name or "").strip()
    if not 2 <= len(name) <= 60:
        raise AdminError("invalid", "A role name needs 2 to 60 characters.")
    source = _role(org, key=based_on)
    _guard_escalation(p, source["rules"])
    key = "custom_" + secrets.token_hex(4)
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO authz_profiles (organization_id, key, name, description, rules, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, profile_uid::text AS uid",
                    [org, key, name, description, as_jsonb(source["rules"]), p.user_id])
        prof = dict(cur.fetchone())
        cur.execute("INSERT INTO authz_profile_versions (profile_id, organization_id, version, rules, changed_by, "
                    "reason) VALUES (%s, %s, 1, %s, %s, %s)",
                    [prof["id"], org, as_jsonb(source["rules"]), p.user_id, f"cloned from {based_on}"])
        cur.execute("INSERT INTO authz_roles (organization_id, key, name, description, profile_id) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING role_uid::text AS uid",
                    [org, key, name, description, prof["id"]])
        role_uid = cur.fetchone()["uid"]
        authz_audit.change(cur, p, "ROLE_CREATED", organization_id=org, resource_type="role", resource_id=role_uid,
                           action="role.manage", new={"name": name, "based_on": based_on})
        bump_versions(cur, f"org:{org}")
    return {"uid": role_uid, "key": key, "profile_uid": prof["uid"]}


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------

def _team_ids(org: int, team_uids: list[str]) -> list[int]:
    if not team_uids:
        return []
    rows = fetch_all("SELECT id FROM teams WHERE organization_id = %s AND team_uid::text = ANY(%s) "
                     "AND archived_at IS NULL", [org, list(team_uids)])
    if len(rows) != len(set(team_uids)):
        raise AdminError("not_found", "No such team.")
    return [int(r["id"]) for r in rows]


def list_teams(p: Principal) -> list[dict]:
    org = _firm(p)
    require_capability("member.view", who=p)
    rows = fetch_all(
        """
        SELECT t.team_uid::text AS uid, t.name, t.description, t.kind,
               COALESCE(json_agg(json_build_object('user_uid', u.user_uid::text, 'name', u.full_name,
                                                   'email', u.email) ORDER BY u.full_name)
                        FILTER (WHERE u.id IS NOT NULL), '[]') AS members
        FROM teams t
        LEFT JOIN team_members tm ON tm.team_id = t.id
        LEFT JOIN app_users u ON u.id = tm.user_id
        WHERE t.organization_id = %s AND t.archived_at IS NULL
        GROUP BY t.id ORDER BY t.name
        """,
        [org],
    )
    return [to_jsonable(dict(r)) for r in rows]


def create_team(p: Principal, *, name: str, description: str | None = None, kind: str = "team") -> dict:
    org = _firm(p)
    require_capability("team.manage", who=p)
    name = (name or "").strip()
    if not 2 <= len(name) <= 80:
        raise AdminError("invalid", "A team name needs 2 to 80 characters.")
    if kind not in ("team", "practice_group"):
        raise AdminError("invalid", "Unknown team kind.")
    with db_cursor(commit=True) as cur:
        try:
            cur.execute("INSERT INTO teams (organization_id, name, description, kind, created_by) "
                        "VALUES (%s, %s, %s, %s, %s) RETURNING team_uid::text AS uid",
                        [org, name, description, kind, p.user_id])
        except Exception as exc:
            if "uq_teams_name" in str(exc):
                raise AdminError("conflict", "A team with that name already exists.") from None
            raise
        uid = cur.fetchone()["uid"]
        authz_audit.change(cur, p, "TEAM_CREATED", organization_id=org, resource_type="team", resource_id=uid,
                           action="team.manage", new={"name": name, "kind": kind})
    return {"uid": uid, "name": name}


def set_team_member(p: Principal, team_uid: str, user_uid: str, *, member: bool) -> None:
    org = _firm(p)
    require_capability("team.manage", who=p)
    team_id = _team_ids(org, [team_uid])[0]
    target = _user_by_uid(org, user_uid)
    if member and target["status"] != "active":
        raise AdminError("invalid", "Only active members can join a team.")
    with db_cursor(commit=True) as cur:
        if member:
            cur.execute("INSERT INTO team_members (team_id, user_id, organization_id, added_by) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING", [team_id, target["id"], org, p.user_id])
        else:
            cur.execute("DELETE FROM team_members WHERE team_id = %s AND user_id = %s", [team_id, target["id"]])
        authz_audit.change(cur, p, "TEAM_MEMBER_ADDED" if member else "TEAM_MEMBER_REMOVED", organization_id=org,
                           resource_type="team", resource_id=team_uid, action="team.manage",
                           target_user_id=int(target["id"]))
        bump_versions(cur, f"org:{org}", f"user:{target['id']}")


def archive_team(p: Principal, team_uid: str) -> None:
    org = _firm(p)
    require_capability("team.manage", who=p)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE teams SET archived_at = NOW() WHERE organization_id = %s AND team_uid::text = %s "
                    "AND archived_at IS NULL RETURNING id", [org, team_uid])
        if not cur.fetchone():
            raise AdminError("not_found", "No such team.")
        authz_audit.change(cur, p, "TEAM_ARCHIVED", organization_id=org, resource_type="team",
                           resource_id=team_uid, action="team.manage")
        bump_versions(cur, f"org:{org}")


# ---------------------------------------------------------------------------
# Matter assignments (participants)
# ---------------------------------------------------------------------------

def _subject(org: int, subject_type: str, subject_uid: str) -> int:
    if subject_type == "user":
        target = _user_by_uid(org, subject_uid)
        if target["status"] != "active":
            raise AdminError("invalid", "Only active members can be assigned.")
        return int(target["id"])
    if subject_type == "team":
        return _team_ids(org, [subject_uid])[0]
    raise AdminError("invalid", "Assign a member or a team.")


def _staffing(p: Principal, matter_uid: str) -> Resource:
    """Staffing a matter is administration: whoever may view the matter and
    assign on it, or whoever manages members, may see and change who works on
    it. Neither reveals the matter's content.

    An ethical wall holds here too. Capabilities carry no wall check by design
    (they grant administration, not content), so without this an administrator
    walled out of a matter could still put people on it and learn that it
    exists — which is exactly what the wall is for. The matter register
    excludes walled matters for the same reason.
    """
    matter = res.matter(matter_uid)
    if matter is not None and p.context is not None and matter.org_id == p.context.id             and not p.personal_owner and engine.authorize_capability(p, "member.manage").allowed             and not _walled_from(p, matter):
        return matter
    return require("matter.assign", matter, who=p)


def _walled_from(p: Principal, matter: Resource) -> bool:
    """Is this administrator on the wrong side of a wall around this matter?"""
    snap = p.snapshot
    if snap is None or matter.matter_id is None:
        return False
    return matter.matter_id in snap.walled_matters


def matter_register(p: Principal, *, q: str | None = None, limit: int = 100) -> list[dict]:
    """The organization's matter register for administrators (staffing, walls,
    access review): identifiers only, never content, and only matters at or
    below the administrator's own clearance."""
    org = _firm(p)
    if not any(engine.authorize_capability(p, c).allowed
               for c in ("member.manage", "wall.manage", "access.review", "grant.manage")):
        require_capability("access.review", who=p)
    clearance = p.snapshot.rules.get("clearance", "internal")
    allowed = [c for c in registry.CLASSIFICATIONS if registry.at_most(c, clearance)]
    where, params = ["organization_id = %s", "classification = ANY(%s)"], [org, allowed]
    # An ethical wall holds against administration too: an administrator walled
    # out of a matter does not see it in the register they staff from. `assign`
    # refuses the same matter below; without this it was refused only after it
    # had already been listed.
    where.append("NOT EXISTS (SELECT 1 FROM ethical_walls w JOIN ethical_wall_members m ON m.wall_id = w.id "
                 "WHERE w.organization_id = workspace_matters.organization_id AND w.status = 'active' "
                 "AND w.scope_type = 'matter' AND w.matter_id = workspace_matters.id "
                 "AND ((m.subject_type = 'user' AND m.subject_id = %s) "
                 "     OR (m.subject_type = 'team' AND m.subject_id = ANY(%s))))")
    params += [p.user_id, sorted(p.snapshot.team_ids)]
    if q:
        where.append("(title ILIKE %s OR case_number ILIKE %s)")
        params += [f"%{q}%", f"%{q}%"]
    rows = fetch_all(
        f"SELECT matter_uid::text AS uid, title, case_number, status, classification, created_at "
        f"FROM workspace_matters WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT %s",
        [*params, min(max(limit, 1), 500)])
    return [to_jsonable(dict(r)) for r in rows]


def list_participants(p: Principal, matter_uid: str) -> list[dict]:
    matter = res.matter(matter_uid)
    if not engine.authorize(p, "matter.view", matter).allowed:
        matter = _staffing(p, matter_uid)
    rows = fetch_all(
        """
        SELECT a.assignment_uid::text AS uid, a.subject_type, a.assignment_role AS role, a.status,
               a.starts_at, a.ends_at, a.scope,
               u.user_uid::text AS user_uid, u.full_name AS user_name, u.email AS user_email,
               t.team_uid::text AS team_uid, t.name AS team_name
        FROM matter_assignments a
        LEFT JOIN app_users u ON a.subject_type = 'user' AND u.id = a.subject_id
        LEFT JOIN teams t ON a.subject_type = 'team' AND t.id = a.subject_id
        WHERE a.organization_id = %s AND a.matter_id = %s AND a.status IN ('proposed', 'active', 'suspended')
        ORDER BY (a.assignment_role = 'responsible') DESC, a.created_at
        """,
        [matter.org_id, matter.id],
    )
    return [to_jsonable(dict(r)) for r in rows]


def assign(p: Principal, matter_uid: str, *, subject_type: str, subject_uid: str, role: str,
           features: list[str] | None = None, ends_at: datetime | None = None, reason: str | None = None) -> dict:
    matter = _staffing(p, matter_uid)
    if p.personal_owner:
        raise AdminError("invalid", "A personal workspace has no other participants.")
    org = matter.org_id
    if role not in registry.ASSIGNMENT_ROLES:
        raise AdminError("invalid", "Unknown assignment role.")
    if features:
        bad = [f for f in features if f not in registry.FEATURES]
        if bad:
            raise AdminError("invalid", f"Unknown features: {bad}")
    subject_id = _subject(org, subject_type, subject_uid)
    if subject_type == "user":
        walled = fetch_one(
            "SELECT 1 AS x FROM ethical_walls w JOIN ethical_wall_members m ON m.wall_id = w.id "
            "WHERE w.organization_id = %s AND w.status = 'active' AND w.scope_type = 'matter' "
            "AND w.matter_id = %s AND m.subject_type = 'user' AND m.subject_id = %s", [org, matter.id, subject_id])
        if walled:
            # An assignment cannot put someone on the wrong side of a wall.
            raise AdminError("conflict", "That person cannot be assigned to this matter.")
    with db_cursor(commit=True) as cur:
        try:
            cur.execute(
                """
                INSERT INTO matter_assignments (organization_id, matter_id, subject_type, subject_id,
                                                assignment_role, scope, ends_at, created_by, reason)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING assignment_uid::text AS uid
                """,
                [org, matter.id, subject_type, subject_id, role,
                 as_jsonb({"features": sorted(set(features))}) if features else None, ends_at, p.user_id, reason],
            )
        except Exception as exc:
            if "uq_matter_assignments_active" in str(exc):
                raise AdminError("conflict", "Already assigned to this matter.") from None
            raise
        uid = cur.fetchone()["uid"]
        authz_audit.change(cur, p, "CASE_ASSIGNMENT_CHANGED", organization_id=org, resource_type="matter",
                           resource_id=matter.uid, matter_id=matter.id, action="matter.assign",
                           target_user_id=subject_id if subject_type == "user" else None,
                           new={"assignment": uid, "subject_type": subject_type, "role": role,
                                "features": features, "ends_at": ends_at}, reason=reason)
        bump_versions(cur, f"org:{org}")
    return {"uid": uid}


def end_assignment(p: Principal, matter_uid: str, assignment_uid: str) -> None:
    matter = _staffing(p, matter_uid)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_assignments SET status = 'completed', ended_at = NOW(), ended_by = %s "
                    "WHERE organization_id = %s AND matter_id = %s AND assignment_uid::text = %s "
                    "AND status IN ('proposed', 'active', 'suspended') RETURNING subject_type, subject_id",
                    [p.user_id, matter.org_id, matter.id, assignment_uid])
        row = cur.fetchone()
        if not row:
            raise AdminError("not_found", "No such assignment.")
        authz_audit.change(cur, p, "CASE_ASSIGNMENT_CHANGED", organization_id=matter.org_id, resource_type="matter",
                           resource_id=matter.uid, matter_id=matter.id, action="matter.assign",
                           target_user_id=row["subject_id"] if row["subject_type"] == "user" else None,
                           previous={"assignment": assignment_uid}, new={"status": "completed"})
        bump_versions(cur, f"org:{matter.org_id}")


def assign_creator(cur, org_id: int, matter_id: int, user_id: int) -> None:
    """The person who creates a firm matter becomes responsible for it.
    (Ownership stays with the organization.)"""
    cur.execute("SELECT org_type FROM organizations WHERE id = %s", [org_id])
    row = cur.fetchone()
    if not row or row["org_type"] != "firm":
        return
    cur.execute(
        """
        INSERT INTO matter_assignments (organization_id, matter_id, subject_type, subject_id, assignment_role,
                                        created_by, reason)
        VALUES (%s, %s, 'user', %s, 'responsible', %s, 'matter creator')
        ON CONFLICT DO NOTHING
        """,
        [org_id, matter_id, user_id, user_id],
    )
    bump_versions(cur, f"org:{org_id}")


# ---------------------------------------------------------------------------
# Grants and denies
# ---------------------------------------------------------------------------

def list_grants(p: Principal) -> list[dict]:
    org = _firm(p)
    require_capability("grant.manage", who=p)
    rows = fetch_all(
        """
        SELECT g.grant_uid::text AS uid, g.subject_type, g.scope_type, g.feature, g.resource_type, g.verbs,
               g.effect, g.clearance, g.starts_at, g.expires_at, g.reason, g.created_at,
               u.user_uid::text AS user_uid, u.full_name AS user_name, t.name AS team_name, r.name AS role_name,
               m.matter_uid::text AS matter_uid, m.title AS matter_title,
               COALESCE(d.document_uid::text, a.artifact_uid::text) AS resource_uid,
               COALESCE(d.title, a.title) AS resource_title
        FROM authz_grants g
        LEFT JOIN app_users u ON g.subject_type = 'user' AND u.id = g.subject_id
        LEFT JOIN teams t ON g.subject_type = 'team' AND t.id = g.subject_id
        LEFT JOIN authz_roles r ON g.subject_type = 'role' AND r.id = g.subject_id
        LEFT JOIN workspace_matters m ON m.id = g.matter_id
        LEFT JOIN workspace_documents d ON g.resource_type = 'document' AND d.id = g.resource_id
        LEFT JOIN workspace_artifacts a ON g.resource_type = 'artifact' AND a.id = g.resource_id
        WHERE g.organization_id = %s AND g.revoked_at IS NULL AND g.source <> 'share'
          AND (g.expires_at IS NULL OR g.expires_at > NOW())
        ORDER BY g.created_at DESC
        """,
        [org],
    )
    return [to_jsonable(dict(r)) for r in rows]


def create_grant(p: Principal, *, subject_type: str, subject_uid: str, effect: str, verbs: list[str],
                 scope_type: str, matter_uid: str | None = None, feature: str | None = None,
                 resource_type: str | None = None, resource_uid: str | None = None,
                 clearance: str | None = None, expires_at: datetime | None = None,
                 reason: str | None = None) -> dict:
    org = _firm(p)
    require_capability("grant.manage", who=p)
    if effect not in ("allow", "deny"):
        raise AdminError("invalid", "Effect must be allow or deny.")
    verbs = sorted(set(verbs or []))
    if not verbs or any(v != "*" and v not in registry.VERBS for v in verbs):
        raise AdminError("invalid", "Name the actions this covers.")
    if clearance is not None and clearance not in registry.CLASSIFICATIONS:
        raise AdminError("invalid", "Unknown classification.")
    if feature is not None and feature not in registry.FEATURES:
        raise AdminError("invalid", "Unknown feature.")
    if expires_at is not None and expires_at <= _now():
        raise AdminError("invalid", "The expiry must be in the future.")
    if subject_type == "role":
        subject_id = int(_role(org, uid=subject_uid)["id"])
    else:
        subject_id = _subject(org, subject_type, subject_uid)
    matter_id = resource_id = None
    if scope_type in ("matter", "feature") and matter_uid:
        matter = res.matter(matter_uid)
        if matter is None or matter.org_id != org:
            raise AdminError("not_found", "No such matter.")
        matter_id = matter.id
    if scope_type == "matter" and matter_id is None:
        raise AdminError("invalid", "A matter grant needs a matter.")
    if scope_type == "feature" and feature is None:
        raise AdminError("invalid", "A feature grant needs a feature.")
    if scope_type == "resource":
        if resource_type not in ("document", "artifact", "session", "event") or not resource_uid:
            raise AdminError("invalid", "A resource grant needs a resource.")
        target = res.by_type(resource_type, resource_uid)
        if target is None or target.org_id != org:
            raise AdminError("not_found", "No such resource.")
        resource_id = target.id
        feature = None
    if scope_type not in ("organization", "matter", "feature", "resource"):
        raise AdminError("invalid", "Unknown scope.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO authz_grants (organization_id, subject_type, subject_id, scope_type, matter_id, feature,
                                      resource_type, resource_id, verbs, effect, clearance, expires_at, reason,
                                      created_by, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING grant_uid::text AS uid
            """,
            [org, subject_type, subject_id, scope_type, matter_id, feature,
             resource_type if scope_type == "resource" else None, resource_id, verbs, effect, clearance,
             expires_at, reason, p.user_id, "override" if matter_id else "direct"],
        )
        uid = cur.fetchone()["uid"]
        authz_audit.change(cur, p, "PERMISSION_CHANGED", organization_id=org, resource_type="grant", resource_id=uid,
                           action="grant.manage", matter_id=matter_id, feature=feature,
                           target_user_id=subject_id if subject_type == "user" else None,
                           new={"effect": effect, "verbs": verbs, "scope": scope_type, "clearance": clearance,
                                "expires_at": expires_at}, reason=reason)
        bump_versions(cur, f"org:{org}")
    return {"uid": uid, "warnings": _grant_warnings(org, subject_type, subject_id, effect, scope_type)}


def _grant_warnings(org: int, subject_type: str, subject_id: int, effect: str, scope_type: str) -> list[str]:
    """Surface unusual exceptions (an allow that punches through a broader deny)."""
    if effect != "allow" or scope_type != "resource":
        return []
    opposite = fetch_one(
        "SELECT 1 AS x FROM authz_grants WHERE organization_id = %s AND subject_type = %s AND subject_id = %s "
        "AND effect = 'deny' AND scope_type IN ('organization', 'matter', 'feature') AND revoked_at IS NULL",
        [org, subject_type, subject_id])
    if opposite:
        return ["This allow sits inside a broader deny for the same person. The deny still wins wherever it applies."]
    return []


def revoke_grant(p: Principal, grant_uid: str, *, reason: str | None = None) -> None:
    org = _firm(p)
    require_capability("grant.manage", who=p)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE authz_grants SET revoked_at = NOW(), revoked_by = %s WHERE organization_id = %s "
                    "AND grant_uid::text = %s AND revoked_at IS NULL AND source <> 'share' "
                    "RETURNING effect, verbs, subject_type, subject_id", [p.user_id, org, grant_uid])
        row = cur.fetchone()
        if not row:
            raise AdminError("not_found", "No such grant.")
        authz_audit.change(cur, p, "PERMISSION_CHANGED", organization_id=org, resource_type="grant",
                           resource_id=grant_uid, action="grant.manage",
                           target_user_id=row["subject_id"] if row["subject_type"] == "user" else None,
                           previous={"effect": row["effect"], "verbs": row["verbs"]}, new={"revoked": True},
                           reason=reason)
        bump_versions(cur, f"org:{org}")


# ---------------------------------------------------------------------------
# Ethical walls
# ---------------------------------------------------------------------------

def list_walls(p: Principal) -> list[dict]:
    org = _firm(p)
    require_capability("wall.manage", who=p)
    rows = fetch_all(
        """
        SELECT w.wall_uid::text AS uid, w.title, w.reason, w.scope_type, w.status, w.created_at,
               m.matter_uid::text AS matter_uid, m.title AS matter_title,
               COALESCE(json_agg(json_build_object(
                   'subject_type', wm.subject_type,
                   'uid', COALESCE(u.user_uid::text, t.team_uid::text),
                   'name', COALESCE(u.full_name, u.email, t.name))) FILTER (WHERE wm.wall_id IS NOT NULL), '[]')
                   AS members
        FROM ethical_walls w
        LEFT JOIN workspace_matters m ON m.id = w.matter_id
        LEFT JOIN ethical_wall_members wm ON wm.wall_id = w.id
        LEFT JOIN app_users u ON wm.subject_type = 'user' AND u.id = wm.subject_id
        LEFT JOIN teams t ON wm.subject_type = 'team' AND t.id = wm.subject_id
        WHERE w.organization_id = %s AND w.status = 'active'
        GROUP BY w.id, m.id ORDER BY w.created_at DESC
        """,
        [org],
    )
    return [to_jsonable(dict(r)) for r in rows]


def create_wall(p: Principal, *, title: str, matter_uid: str, members: list[dict],
                reason: str | None = None) -> dict:
    org = _firm(p)
    require_capability("wall.manage", who=p)
    title = (title or "").strip()
    if not 2 <= len(title) <= 120:
        raise AdminError("invalid", "A wall needs a title.")
    matter = res.matter(matter_uid)
    if matter is None or matter.org_id != org:
        raise AdminError("not_found", "No such matter.")
    subjects = [(m["subject_type"], _subject(org, m["subject_type"], m["uid"])) for m in members or []]
    if not subjects:
        raise AdminError("invalid", "Name who the wall keeps out.")
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO ethical_walls (organization_id, scope_type, matter_id, title, reason, created_by) "
                    "VALUES (%s, 'matter', %s, %s, %s, %s) RETURNING id, wall_uid::text AS uid",
                    [org, matter.id, title, reason, p.user_id])
        wall = dict(cur.fetchone())
        for subject_type, subject_id in subjects:
            cur.execute("INSERT INTO ethical_wall_members (wall_id, organization_id, subject_type, subject_id) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        [wall["id"], org, subject_type, subject_id])
        notify_security(cur, "permission_changed", organization_id=org, roles=("owner",),
                        actor_name=_display(p), email=False)
        authz_audit.change(cur, p, "ETHICAL_WALL_CREATED", organization_id=org, resource_type="wall",
                           resource_id=wall["uid"], matter_id=matter.id, action="wall.manage",
                           new={"title": title, "members": len(subjects)}, reason=reason)
        bump_versions(cur, f"org:{org}", *[f"user:{sid}" for st, sid in subjects if st == "user"])
    return {"uid": wall["uid"]}


def remove_wall(p: Principal, wall_uid: str, *, reason: str | None = None) -> None:
    org = _firm(p)
    require_capability("wall.manage", who=p)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE ethical_walls SET status = 'removed', removed_at = NOW(), removed_by = %s "
                    "WHERE organization_id = %s AND wall_uid::text = %s AND status = 'active' RETURNING id",
                    [p.user_id, org, wall_uid])
        if not cur.fetchone():
            raise AdminError("not_found", "No such wall.")
        authz_audit.change(cur, p, "ETHICAL_WALL_REMOVED", organization_id=org, resource_type="wall",
                           resource_id=wall_uid, action="wall.manage", reason=reason)
        bump_versions(cur, f"org:{org}")


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

_POLICY_TYPES = {
    "export_enabled": bool, "external_sharing_enabled": bool, "self_approval_allowed": bool,
    "external_ai_allowed": bool, "member_directory_visible": bool, "study_material_reviewable": bool,
    "external_share_max_classification": str, "notification_preview_max_classification": str,
    # Client communication (client_comms/policy.py reads these).
    "client_messaging_enabled": bool, "client_message_max_classification": str,
    "client_message_hold_minutes": int, "client_message_events": dict,
    # Outbound webhooks (webhooks/endpoints.py reads this one).
    "webhook_max_classification": str,
}

#: Policy values with a range, checked below. A hold longer than a day is not a
#: cancellation window, it is a draft nobody will come back to.
_POLICY_RANGES = {"client_message_hold_minutes": (0, 1440)}


def get_policy(p: Principal) -> dict:
    org = _firm(p)
    if not engine.authorize_capability(p, "policy.manage").allowed:
        require_capability("member.view", who=p)
    row = fetch_one("SELECT version, settings, effective_at FROM org_policies WHERE organization_id = %s "
                    "AND status = 'active'", [org])
    settings = dict(registry.DEFAULT_POLICY)
    settings.update((row or {}).get("settings") or {})
    return {"version": (row or {}).get("version"), "settings": settings,
            "effective_at": to_jsonable((row or {}).get("effective_at"))}


def update_policy(p: Principal, changes: dict, *, reason: str | None = None) -> dict:
    org = _firm(p)
    require_capability("policy.manage", who=p)
    for key, value in changes.items():
        kind = _POLICY_TYPES.get(key)
        if kind is None or not isinstance(value, kind):
            raise AdminError("invalid", f"Unknown or invalid policy setting: {key}")
        if key.endswith("_classification") and value not in registry.CLASSIFICATIONS:
            raise AdminError("invalid", "Unknown classification.")
        if key in _POLICY_RANGES:
            # `isinstance(True, int)` is True in Python, so a bool reaches here
            # for an int setting; the range check is also what refuses it.
            low, high = _POLICY_RANGES[key]
            if isinstance(value, bool) or not low <= int(value) <= high:
                raise AdminError("invalid", f"{key} must be between {low} and {high}.")
        if key == "client_message_events" and not all(
                isinstance(k, str) and isinstance(v, bool) for k, v in value.items()):
            raise AdminError("invalid", "client_message_events maps an event type to true or false.")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, version, settings FROM org_policies WHERE organization_id = %s AND status = 'active' "
                    "FOR UPDATE", [org])
        current = cur.fetchone()
        base = dict(registry.DEFAULT_POLICY)
        base.update((current or {}).get("settings") or {})
        new_settings = {**base, **changes}
        version = (int(current["version"]) if current else 0) + 1
        if current:
            cur.execute("UPDATE org_policies SET status = 'superseded' WHERE id = %s", [current["id"]])
        cur.execute("INSERT INTO org_policies (organization_id, version, status, settings, created_by, reason) "
                    "VALUES (%s, %s, 'active', %s, %s, %s)",
                    [org, version, as_jsonb(new_settings), p.user_id, reason])
        notify_security(cur, "permission_changed", organization_id=org, roles=("owner",),
                        actor_name=_display(p), email=False)
        authz_audit.change(cur, p, "POLICY_CHANGED", organization_id=org, resource_type="policy",
                           resource_id=str(version), action="policy.manage", previous=base, new=new_settings,
                           reason=reason, policy_version=version)
        bump_versions(cur, f"org:{org}")
    return {"version": version, "settings": new_settings}


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def list_audit(p: Principal, *, limit: int = 100, before_id: int | None = None, action: str | None = None,
               actor_uid: str | None = None, decision: str | None = None) -> dict:
    org = p.context.id if p.context else None
    require_capability("audit.view", who=p)
    where, params = ["e.organization_id = %s"], [org]
    if before_id:
        where.append("e.id < %s")
        params.append(before_id)
    if action:
        where.append("(e.action = %s OR e.event_type = %s)")
        params += [action, action]
    if decision in ("ALLOW", "DENY"):
        where.append("e.decision = %s")
        params.append(decision)
    if actor_uid:
        where.append("u.user_uid::text = %s")
        params.append(actor_uid)
    rows = fetch_all(
        f"""
        SELECT e.id, e.event_uid::text AS uid, e.created_at, e.event_type, e.action, e.decision, e.reason_code,
               e.permission_source, e.actor_type, e.resource_type, e.resource_id, e.matter_id, e.feature,
               e.previous_state, e.new_state, e.metadata,
               u.user_uid::text AS actor_uid, COALESCE(u.full_name, u.email) AS actor_name,
               tu.user_uid::text AS target_uid, COALESCE(tu.full_name, tu.email) AS target_name
        FROM audit_events e
        LEFT JOIN app_users u ON u.id = e.actor_id
        LEFT JOIN app_users tu ON tu.id = e.target_user_id
        WHERE {' AND '.join(where)}
        ORDER BY e.id DESC LIMIT %s
        """,
        [*params, min(max(limit, 1), 200)],
    )
    items = [to_jsonable(dict(r)) for r in rows]
    return {"results": items, "next_before": items[-1]["id"] if len(items) == min(max(limit, 1), 200) else None}


# ---------------------------------------------------------------------------
# Access review
# ---------------------------------------------------------------------------

_REVIEW_VERBS = ("view", "edit", "comment", "review", "approve", "finalize", "share", "download", "export", "delete")


def who_can_access(p: Principal, resource_type: str, resource_uid: str) -> dict:
    require_capability("access.review", who=p)
    target = res.by_type(resource_type, resource_uid)
    if target is None or p.context is None or target.org_id != p.context.id:
        raise AdminError("not_found", "Not found.")
    if target.type == "document" and engine.withheld(p, target):
        # Somebody else's study file. Reviewing access does not make its
        # existence, or whose it is, this person's to learn.
        raise AdminError("not_found", "Not found.")
    people = fetch_all(
        "SELECT u.id, u.user_uid::text AS user_uid, COALESCE(u.full_name, u.email) AS name, r.name AS role_name "
        "FROM organization_members m JOIN app_users u ON u.id = m.user_id "
        "LEFT JOIN authz_roles r ON r.id = m.role_id "
        "WHERE m.organization_id = %s AND m.status = 'active'", [target.org_id])
    action_type = target.type
    result = []
    for person in people:
        who = user_principal(int(person["id"]), target.org_id)
        # One decision per verb for this person, through the batch helper so
        # the review and the engine cannot answer differently.
        decisions = engine.authorize_many(who, [(f"{action_type}.{v}", target) for v in _REVIEW_VERBS])
        verbs = {verb: d.source for verb, d in zip(_REVIEW_VERBS, decisions) if d.allowed}
        if verbs:
            result.append({"user_uid": person["user_uid"], "name": person["name"], "role": person["role_name"],
                           "verbs": sorted(verbs), "sources": sorted(set(verbs.values()))})
    shares = fetch_all(
        "SELECT recipient_email, verbs, expires_at, status FROM resource_shares WHERE organization_id = %s "
        "AND resource_type = %s AND resource_id = %s AND status = 'active' AND expires_at > NOW()",
        [target.org_id, target.type, target.id]) if target.type in ("artifact", "document") else []
    return {"resource": {"type": target.type, "uid": target.uid, "classification": target.classification},
            "people": result, "external_shares": [to_jsonable(dict(s)) for s in shares]}


def what_can_user_access(p: Principal, user_uid: str) -> dict:
    org = _firm(p)
    require_capability("access.review", who=p)
    target = _user_by_uid(org, user_uid)
    who = user_principal(int(target["id"]), org)
    snap = who.snapshot
    matters = []
    from Backend.authz.router import feature_verbs  # local: avoids a module cycle

    for mid in engine.visible_matter_ids(who) or []:
        m = res.matter(id=mid)
        row = fetch_one("SELECT title, case_number FROM workspace_matters WHERE id = %s", [mid]) or {}
        sources = sorted({a.role for a in snap.assignments if a.matter_id == mid})
        matters.append({"uid": m.uid, "title": row.get("title"), "case_number": row.get("case_number"),
                        "features": feature_verbs(who, m), "via": sources or [snap.rules.get("matter_scope")]})
    resource_grants = [
        {"resource_type": g.resource_type, "verbs": sorted(g.verbs), "effect": g.effect,
         "expires_at": to_jsonable(g.expires_at)}
        for g in snap.grants if g.scope_type == "resource"
    ]
    return {
        "user": {"uid": target["user_uid"], "name": target.get("full_name") or target["email"],
                 "role": target.get("role_key"), "status": target["status"]},
        "membership_active": bool(snap.membership and snap.membership.get("status") == "active"),
        "matter_scope": snap.rules.get("matter_scope"),
        "clearance": snap.rules.get("clearance"),
        "capabilities": sorted(snap.rules.get("capabilities", [])),
        "matters": matters,
        "resource_grants": resource_grants,
        "walled_matters": len(snap.walled_matters),
    }


_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def _explain_steps(trace: list[str]) -> list[str]:
    """The decision's steps with every identifier removed.

    The raw trace names the grant, assignment and resource uids it weighed.
    An access reviewer needs to know *why* a decision came out as it did, not
    the identifiers of records they may not be able to open.
    """
    return [_UUID_RE.sub("…", step) for step in trace[1:]]


def explain(p: Principal, user_uid: str, action: str, resource_type: str, resource_uid: str) -> dict:
    org = _firm(p)
    require_capability("access.review", who=p)
    target = _user_by_uid(org, user_uid)
    resource = res.by_type(resource_type, resource_uid)
    if resource is None or resource.org_id != org:
        raise AdminError("not_found", "Not found.")
    # An ethical wall holds against administration: a reviewer walled out of
    # this matter cannot interrogate it, and gets the same answer as for an
    # item that does not exist.
    snap = p.snapshot
    if snap is not None and not p.personal_owner:
        if resource.matter_id is not None and resource.matter_id in snap.walled_matters:
            raise AdminError("not_found", "Not found.")
        if resource.id is not None and (resource.type, resource.id) in snap.walled_resources:
            raise AdminError("not_found", "Not found.")
    who = user_principal(int(target["id"]), org)
    try:
        decision = engine.authorize(who, action, resource)
    except ValueError:
        raise AdminError("invalid", "Unknown action.") from None
    answer = decision.as_dict()
    answer["steps"] = _explain_steps(answer.pop("trace", []))
    return answer


# ---------------------------------------------------------------------------
# Seats, entitlement and the organization's own lifecycle
# ---------------------------------------------------------------------------

def seat_summary(p: Principal) -> dict:
    """Purchased, used, pending and available seats.

    `member.view` sees the numbers — a member can reasonably know whether their
    firm has room — and nothing beyond them.
    """
    org = _firm(p)
    require_capability("member.view", who=p)
    return seats.summary(org)


def set_seat_limit(p: Principal, limit: int | None, *, reason: str | None = None) -> dict:
    """Change how many seats this organization may fill.

    Reducing it below the number of people already here is allowed and removes
    nobody: it stops new seats being filled, and the answer says how far over
    the organization now is. The limit can never exceed what the plan or
    contract includes — buying more seats is what raises that.
    """
    org = _firm(p)
    require_capability("org.manage", who=p)
    if limit is not None and (not isinstance(limit, int) or limit < 0):
        raise AdminError("invalid", "A seat limit is a whole number, or empty for unlimited.")
    entitled = entitlements.of(p.context).limit("seats")
    if limit is None and entitled is not None:
        raise AdminError("invalid", "This plan includes a fixed number of seats.")
    if limit is not None and entitled is not None and limit > entitled:
        raise AdminError("conflict", f"This plan includes {entitled} seats. Buying more seats raises the limit.")
    with db_cursor(commit=True) as cur:
        previous = seats.summary(org)
        result = seats.set_limit(cur, org, limit)
        authz_audit.change(cur, p, "SEAT_LIMIT_CHANGED", organization_id=org, resource_type="organization",
                           action="org.manage", reason=reason,
                           previous={"seat_limit": previous["purchased"]}, new={"seat_limit": limit})
        bump_versions(cur, f"org:{org}")
    return result


def entitlement(p: Principal) -> dict:
    """What this context's plan includes, and how its seats stand.

    Read-only, and safe for any member: it describes the workspace's own
    commercial terms and never anyone's data.
    """
    if not p.personal_owner:
        _firm(p)
        require_capability("member.view", who=p)
    ent = entitlements.of(p.context)
    return {**ent.as_dict(),
            "seats": None if p.context.personal else seats.summary(p.context.id),
            "lifecycle_state": p.context.lifecycle_state}


def change_lifecycle(p: Principal, target: str, *, reason: str | None = None) -> dict:
    """Suspend, archive or reactivate this organization.

    `terminated` is deliberately not reachable from here: ending a commercial
    relationship is a platform action with a contract behind it, and from
    inside the organization the reversible states are the useful ones.
    """
    org = _firm(p)
    require_capability("org.manage", who=p)
    if target not in ("active", "suspended", "archived"):
        raise AdminError("invalid", "An organization can be made active, suspended or archived.")
    try:
        with db_cursor(commit=True) as cur:
            return lifecycle.transition(cur, org, target, actor=p, reason=reason or "")
    except lifecycle.LifecycleError as exc:
        raise AdminError("conflict", str(exc)) from None


def transfer_ownership(p: Principal, successor_uid: str, *, keep_role: bool = True,
                       reason: str | None = None) -> dict:
    """Hand ownership of this organization to another active member.

    The successor becomes an owner; whoever transfers keeps their membership as
    an admin by default, so they are not left unable to work. Nothing about the
    organization's matters, documents or audit history changes — ownership is
    who administers the organization, not who owns the work, which the
    organization itself always has.
    """
    org = _firm(p)
    require_capability("ownership.transfer", who=p)
    successor = _user_by_uid(org, successor_uid)
    if successor.get("status") != "active":
        raise AdminError("invalid", "The successor must be an active member.")
    if int(successor["id"]) == p.user_id:
        raise AdminError("invalid", "You already own this organization.")
    owner_role = _role(org, key="owner")
    admin_role = _role(org, key="admin")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"ownership:org:{org}"])
        cur.execute(
            "UPDATE organization_members SET role_id = %s, role = 'owner', updated_at = NOW() "
            "WHERE organization_id = %s AND user_id = %s", [owner_role["id"], org, successor["id"]])
        if keep_role:
            cur.execute(
                "UPDATE organization_members SET role_id = %s, role = 'admin', updated_at = NOW() "
                "WHERE organization_id = %s AND user_id = %s AND role_id = %s",
                [admin_role["id"], org, p.user_id, owner_role["id"]])
        authz_audit.change(cur, p, "OWNERSHIP_TRANSFERRED", organization_id=org, resource_type="organization",
                           action="ownership.transfer", target_user_id=int(successor["id"]), reason=reason,
                           previous={"owner": p.user_uid}, new={"owner": successor["user_uid"]})
        bump_versions(cur, f"org:{org}", f"user:{p.user_id}", f"user:{successor['id']}")
    return {"owner_uid": successor["user_uid"], "previous_owner_uid": p.user_uid,
            "previous_owner_role": "admin" if keep_role else successor.get("role_key")}


def resend_invitation(p: Principal, uid: str) -> dict:
    """Queue the invitation email again and return a fresh link.

    The token is rotated, so a forwarded or leaked earlier link stops working.
    The seat the invitation already holds is the same seat, so resending never
    consumes another.
    """
    org = _firm(p)
    require_capability("member.manage", who=p)
    row = fetch_one(
        "SELECT i.id, i.email, i.expires_at, r.name AS role_name FROM org_invitations i "
        "JOIN authz_roles r ON r.id = i.role_id "
        "WHERE i.organization_id = %s AND i.invitation_uid::text = %s AND i.status = 'pending'", [org, uid])
    if not row:
        raise AdminError("not_found", "No such pending invitation.")
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(days=get_settings().invitation_ttl_days)
    link = f"{get_settings().app_base_url.rstrip('/')}/invite/{token}"
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE org_invitations SET token_hash = %s, expires_at = %s WHERE id = %s",
                    [_hash(token), expires, row["id"]])
        outbox.queue(cur, organization_id=org, recipient=row["email"], kind="org_invitation",
                     subject=f"Your invitation to {p.context.name} on Madhav.ai",
                     body=(f"You have been invited to join {p.context.name} on Madhav.ai as "
                           f"{row['role_name']}.\n\nAccept the invitation: {link}\n\n"
                           f"This link expires on {expires:%d %b %Y}. Any earlier link no longer works."))
        authz_audit.change(cur, p, "INVITATION_RESENT", organization_id=org, resource_type="invitation",
                           resource_id=uid, action="member.invite", new={"email": row["email"]})
    outbox.try_deliver()
    return {"uid": uid, "email": row["email"], "expires_at": to_jsonable(expires), "link": link}


def diagnose(p: Principal, user_uid: str) -> dict:
    """Why one person can or cannot work in this organization.

    The composed picture an administrator needs when someone says "I can't open
    this": account state, membership, seat, role, teams, the plan's features and
    the access mode. Deliberately **not** a list of what they can open — that is
    `what_can_user_access`, which is filtered by what the reviewer may see
    themselves. Nothing here names a matter, a document or a client.
    """
    org = _firm(p)
    require_capability("access.review", who=p)
    target = _user_by_uid(org, user_uid)
    who = user_principal(int(target["id"]), org)
    ent = entitlements.of(p.context)
    snap = who.snapshot
    blockers: list[str] = []
    if target.get("status") != "active":
        blockers.append(f"their membership is {target.get('status')}")
    if (target.get("seat_status") or "active") != "active":
        blockers.append("their seat is inactive")
    if snap is not None and snap.role_key is None:
        blockers.append("they have no role")
    if p.context.lifecycle_state not in ("active", "ready"):
        blockers.append(f"the organization is {p.context.lifecycle_state}")
    if ent.access_mode != "full":
        blockers.append(f"the workspace is {ent.access_mode.replace('_', ' ')}")
    return {
        "user_uid": target["user_uid"],
        "name": target.get("full_name") or target.get("email"),
        "membership_status": target.get("status"),
        "seat_status": target.get("seat_status") or "active",
        "role": target.get("role_key"),
        "teams": sorted(t["name"] for t in fetch_all(
            "SELECT t.name FROM team_members tm JOIN teams t ON t.id = tm.team_id "
            "WHERE tm.organization_id = %s AND tm.user_id = %s AND t.archived_at IS NULL",
            [org, target["id"]])),
        "matter_scope": (snap.rules.get("matter_scope") if snap else None),
        "clearance": (snap.rules.get("clearance") if snap else None),
        "assignments": len(snap.assignments) if snap else 0,
        "walled_matters": len(snap.walled_matters) if snap else 0,
        "capabilities": sorted(_caps(who)),
        "organization": {"lifecycle_state": p.context.lifecycle_state, "access_mode": ent.access_mode,
                         "plan_code": ent.plan_code, "features": sorted(ent.features)},
        "blockers": blockers,
    }
