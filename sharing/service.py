"""External sharing — the owner's side and the platform's controls.

A share gives one verified email identity access to one resource (a draft or a
document) with an explicit set of verbs, until the earliest of: the share's
expiry, the identity's one trial window, revocation. Nothing else about the
workspace is shared.

Who may do what:

    create          `<type>.share` on the resource (which also applies the
                    organization's sharing policy), plus every verb being shared
    list / revoke   the share's creator, anyone with `<type>.share` on the
    / reduce        resource, or `share.manage` in the context
    extend          Madhav.ai platform staff only, never past the platform maximum
    settings        Madhav.ai platform admins only

External access is never cached: every external request reads the share and
the identity afresh, so a revocation or a reduction is effective at once.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from Backend.authz import (clock, audit as authz_audit, engine, registry, resources as res,
                          settings as platform_settings)
from Backend.authz.contexts import platform_context_id
from Backend.authz.external import EXTERNAL_VERBS, _policy, platform_setting
from Backend.authz.guard import AccessDenied, require, require_capability
from Backend.authz.principal import Principal
from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.messaging import outbox

#: No platform setting may put a share or a trial beyond this.
PLATFORM_HARD_MAX_DAYS = 90
SHAREABLE_TYPES = ("artifact", "document")


class ShareError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code          # invalid | conflict | not_found | ineligible
        self.message = message


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email: str | None) -> str:
    value = (email or "").strip().lower()
    if "@" not in value or len(value) > 254 or " " in value:
        raise ShareError("invalid", "Enter a valid email address.")
    return value


def _now() -> datetime:
    return clock.now()


def share_limits() -> dict[str, Any]:
    max_days = int(platform_setting("external_share.max_days", 30))
    max_days = max(1, min(max_days, PLATFORM_HARD_MAX_DAYS))
    default_days = int(platform_setting("external_share.default_days", 7))
    default_days = max(1, min(default_days, max_days))
    types = [t for t in platform_setting("external_share.allowed_resource_types", list(SHAREABLE_TYPES))
             if t in SHAREABLE_TYPES]
    return {"default_days": default_days, "max_days": max_days, "allowed_resource_types": types,
            "hard_max_days": PLATFORM_HARD_MAX_DAYS}


def _resource_title(resource_type: str, resource_id: int) -> str | None:
    return res.title_of(resource_type, resource_id)


def _identity(cur, email: str) -> dict:
    cur.execute(
        """
        INSERT INTO external_identities (email_normalized) VALUES (%s)
        ON CONFLICT (email_normalized) DO UPDATE SET email_normalized = EXCLUDED.email_normalized
        RETURNING id, identity_uid::text AS uid, verified_at, trial_started_at, trial_ends_at, status
        """,
        [email],
    )
    return dict(cur.fetchone())


def _is_member(org_id: int, email: str) -> bool:
    return fetch_one(
        "SELECT 1 AS x FROM organization_members m JOIN app_users u ON u.id = m.user_id "
        "WHERE m.organization_id = %s AND lower(u.email) = %s AND m.status IN ('active', 'suspended', 'invited')",
        [org_id, email]) is not None


# ---------------------------------------------------------------------------
# Owner side
# ---------------------------------------------------------------------------

def create_share(p: Principal, *, resource_type: str, resource_uid: str, email: str,
                 verbs: list[str], message: str | None = None) -> dict:
    if resource_type not in SHAREABLE_TYPES:
        raise ShareError("invalid", "Only drafts and documents can be shared externally.")
    target = res.by_type(resource_type, resource_uid)
    # The resource must be one this person may share (policy included).
    require(f"{resource_type}.share", target, who=p)
    limits = share_limits()
    if resource_type not in limits["allowed_resource_types"]:
        raise ShareError("invalid", "This kind of item cannot be shared externally right now.")
    verbs = sorted(set(verbs or ["view"]))
    if "view" not in verbs or not set(verbs) <= EXTERNAL_VERBS:
        raise ShareError("invalid", "A share gives view access, and optionally comment and download.")
    for verb in verbs:
        # Nobody shares more than they hold themselves.
        if not engine.authorize(p, f"{resource_type}.{verb}", target).allowed:
            raise AccessDenied(engine.Decision(False, f"{resource_type}.{verb}", "ACTION_NOT_PERMITTED", resource=target),
                               not_found=False)
    policy = _policy(target.org_id)
    if not policy.get("external_sharing_enabled", True):
        raise ShareError("invalid", "External sharing is turned off for this workspace.")
    # The plan's count of links that are live right now. An expired or revoked
    # link has stopped being a way in, so it no longer takes a place.
    from Backend.authz import entitlements

    live = fetch_one("SELECT count(*) AS n FROM resource_shares WHERE organization_id = %s "
                     "AND status = 'active' AND expires_at > NOW()", [target.org_id])["n"]
    entitlements.require_within(
        "external_shares", int(live), who=p,
        message="This plan includes {limit} active shared links and all are in use. Revoke one, or change "
                "the plan, to share again.")
    ceiling = policy.get("external_share_max_classification", "client_shareable")
    if not registry.at_most(target.classification, ceiling):
        raise ShareError("classification",
                         f"Only items classified up to “{ceiling.replace('_', ' ')}” can be shared externally.")
    recipient = normalize_email(email)
    if p.email and recipient == p.email.lower():
        raise ShareError("invalid", "You can't share an item with yourself.")
    if _is_member(target.org_id, recipient):
        raise ShareError("invalid", "That person is a member of this workspace. Assign them instead of sharing.")
    message = (message or "").strip()[:1000] or None
    now = _now()
    token = secrets.token_urlsafe(32)
    link = f"{get_settings().app_base_url.rstrip('/')}/shared/{token}"
    title = _resource_title(resource_type, target.id) or "a document"
    sharer = p.email or "A Madhav.ai user"
    existing = fetch_one("SELECT status, trial_ends_at FROM external_identities WHERE email_normalized = %s",
                         [recipient])
    if existing and (existing["status"] != "active"
                     or (existing["trial_ends_at"] is not None and existing["trial_ends_at"] <= now)):
        with db_cursor(commit=True) as cur:
            authz_audit.change(cur, p, "EXTERNAL_ELIGIBILITY_FAILED", organization_id=target.org_id,
                               resource_type=resource_type, resource_id=target.uid, action=f"{resource_type}.share",
                               matter_id=target.matter_id, reason="trial window already used")
        raise ShareError("ineligible", "This person's trial access has ended. They need a Madhav.ai account "
                                       "to receive more shared items.")
    with db_cursor(commit=True) as cur:
        identity = _identity(cur, recipient)
        expires = now + timedelta(days=limits["default_days"])
        if identity["trial_ends_at"] is not None:
            # A share never outlives the recipient's one trial window.
            expires = min(expires, identity["trial_ends_at"])
        cur.execute(
            """
            INSERT INTO resource_shares (organization_id, resource_type, resource_id, recipient_email,
                                         external_identity_id, verbs, token_hash, expires_at, duration_days,
                                         policy_version, message, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, share_uid::text AS uid, expires_at
            """,
            [target.org_id, resource_type, target.id, recipient, identity["id"], verbs, token_hash(token), expires,
             round((expires - now).total_seconds() / 86400, 2),
             p.snapshot.policy_version if p.snapshot else None, message, p.user_id],
        )
        share = dict(cur.fetchone())
        outbox.queue(cur, organization_id=target.org_id, recipient=recipient, kind="external_share",
                     # No title here: a subject line is the most exposed part of an
                     # email, and a draft's title is usually its parties' names.
                     subject=f"{sharer} shared something with you on Madhav.ai",
                     body=(f"{sharer} shared “{title}” with you on Madhav.ai.\n\n"
                           + (f"Their message: {message}\n\n" if message else "")
                           + f"Open it: {link}\n\nYou'll confirm your email address with a one-time code. "
                             f"Access ends on {expires:%d %b %Y}."))
        common = dict(organization_id=target.org_id, resource_type=resource_type, resource_id=target.uid,
                      matter_id=target.matter_id, feature=target.feature, action=f"{resource_type}.share")
        authz_audit.change(cur, p, "SHARE_CREATED", **common,
                           new={"share": share["uid"], "verbs": verbs, "expires_at": expires,
                                "recipient_identity": identity["uid"]},
                           metadata={"share_uid": share["uid"]})
        authz_audit.change(cur, p, "SHARE_INVITED", **common, metadata={"share_uid": share["uid"]})
    outbox.try_deliver()
    return {"uid": share["uid"], "recipient_email": recipient, "verbs": verbs,
            "expires_at": to_jsonable(share["expires_at"]), "status": "active",
            # Shown once, to the person who created it, so the link works without email delivery.
            "link": link}


def _share_row(share_uid: str) -> dict | None:
    try:
        return fetch_one(
            """
            SELECT s.*, s.share_uid::text AS uid, i.identity_uid::text AS identity_uid, i.trial_started_at,
                   i.trial_ends_at, i.verified_at
            FROM resource_shares s JOIN external_identities i ON i.id = s.external_identity_id
            WHERE s.share_uid::text = %s
            """,
            [share_uid],
        )
    except Exception:
        return None


def _manageable(p: Principal, share: dict | None) -> tuple[dict, Any]:
    """The share, if this principal may manage it; otherwise a uniform not-found."""
    denied = AccessDenied(engine.Decision(False, "share.manage", "RESOURCE_NOT_FOUND"))
    if not share or p.kind != "user" or p.context is None or int(share["organization_id"]) != p.context.id:
        raise denied
    target = res.comment_target(share["resource_type"], int(share["resource_id"]))
    if engine.authorize_capability(p, "share.manage").allowed:
        return share, target
    if target is not None and engine.authorize(p, f"{share['resource_type']}.share", target).allowed:
        return share, target
    if share.get("created_by") == p.user_id and (p.personal_owner or (
            p.snapshot and (p.snapshot.membership or {}).get("status") == "active")):
        return share, target
    raise denied


def _effective_expiry(share: dict) -> datetime:
    ends = share["expires_at"]
    if share.get("trial_ends_at") is not None:
        ends = min(ends, share["trial_ends_at"])
    return ends


def _public(share: dict, *, with_resource: bool = False) -> dict:
    now = _now()
    effective = _effective_expiry(share)
    status = share["status"]
    if status == "active" and effective <= now:
        status = "expired"
    out = {
        "uid": share["uid"], "resource_type": share["resource_type"], "recipient_email": share["recipient_email"],
        "verbs": list(share["verbs"]), "status": status, "created_at": to_jsonable(share["created_at"]),
        "expires_at": to_jsonable(share["expires_at"]), "access_ends_at": to_jsonable(effective),
        "verified": share.get("verified_at") is not None, "revoked_at": to_jsonable(share.get("revoked_at")),
        "created_by_name": share.get("created_by_name"),
    }
    if with_resource:
        target = res.comment_target(share["resource_type"], int(share["resource_id"]))
        out["resource_uid"] = target.uid if target else None
        out["resource_title"] = share.get("resource_title")
    return out


_LIST_SQL = """
    SELECT s.*, s.share_uid::text AS uid, i.trial_started_at, i.trial_ends_at, i.verified_at,
           COALESCE(u.full_name, u.email) AS created_by_name,
           COALESCE(a.title, d.title) AS resource_title
    FROM resource_shares s
    JOIN external_identities i ON i.id = s.external_identity_id
    LEFT JOIN app_users u ON u.id = s.created_by
    LEFT JOIN workspace_artifacts a ON s.resource_type = 'artifact' AND a.id = s.resource_id
    LEFT JOIN workspace_documents d ON s.resource_type = 'document' AND d.id = s.resource_id
"""


def list_for_resource(p: Principal, resource_type: str, resource_uid: str) -> list[dict]:
    if resource_type not in SHAREABLE_TYPES:
        raise ShareError("invalid", "Unknown resource type.")
    target = res.by_type(resource_type, resource_uid)
    if not (target is not None and p.context is not None and target.org_id == p.context.id
            and engine.authorize_capability(p, "share.manage").allowed):
        require(f"{resource_type}.share", target, who=p)
    rows = fetch_all(_LIST_SQL + " WHERE s.organization_id = %s AND s.resource_type = %s AND s.resource_id = %s "
                     "ORDER BY s.created_at DESC", [target.org_id, resource_type, target.id])
    return [_public(r) for r in rows]


def list_for_context(p: Principal, *, include_inactive: bool = False) -> list[dict]:
    """Every share in the context, for review (`share.manage`)."""
    require_capability("share.manage", who=p)
    where = "s.organization_id = %s"
    if not include_inactive:
        where += " AND s.status = 'active' AND s.expires_at > NOW()"
    rows = fetch_all(_LIST_SQL + f" WHERE {where} ORDER BY s.created_at DESC LIMIT 500", [p.context.id])
    return [_public(r, with_resource=True) for r in rows]


def revoke(p: Principal, share_uid: str, *, reason: str | None = None) -> dict:
    share, target = _manageable(p, _share_row(share_uid))
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE resource_shares SET status = 'revoked', revoked_at = NOW(), revoked_by = %s, "
                    "revoke_reason = %s WHERE id = %s AND status = 'active' RETURNING id",
                    [p.user_id, (reason or "")[:500] or None, share["id"]])
        changed = cur.fetchone() is not None
        if changed:
            # Any live external session stays valid for the identity's other
            # shares; this share is refused from the next request on.
            authz_audit.change(cur, p, "SHARE_REVOKED", organization_id=int(share["organization_id"]),
                               resource_type=share["resource_type"], resource_id=target.uid if target else None,
                               matter_id=target.matter_id if target else None, action="share.revoke",
                               previous={"status": "active"}, new={"status": "revoked"}, reason=reason,
                               metadata={"share_uid": share_uid})
    return {"uid": share_uid, "status": "revoked", "changed": changed}


def reduce(p: Principal, share_uid: str, *, expires_at: datetime, reason: str | None = None) -> dict:
    """Bring a share's end forward. It can never be moved later here."""
    share, target = _manageable(p, _share_row(share_uid))
    if share["status"] != "active":
        raise ShareError("conflict", "This share is no longer active.")
    now = _now()
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at >= share["expires_at"]:
        raise ShareError("invalid", "The new end must be earlier than the current one. "
                                    "Only Madhav.ai can extend a share.")
    expires_at = max(expires_at, now)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE resource_shares SET expires_at = %s, duration_days = %s WHERE id = %s AND status = 'active'",
                    [expires_at, round((expires_at - share["created_at"]).total_seconds() / 86400, 2), share["id"]])
        authz_audit.change(cur, p, "SHARE_DURATION_REDUCED", organization_id=int(share["organization_id"]),
                           resource_type=share["resource_type"], resource_id=target.uid if target else None,
                           matter_id=target.matter_id if target else None, action="share.reduce",
                           previous={"expires_at": share["expires_at"]}, new={"expires_at": expires_at},
                           reason=reason, metadata={"share_uid": share_uid})
    return {"uid": share_uid, "expires_at": to_jsonable(expires_at)}


# ---------------------------------------------------------------------------
# Comments from the owner's side (replies to a share's thread)
# ---------------------------------------------------------------------------

def share_comments(share_id: int) -> list[dict]:
    rows = fetch_all(
        """
        SELECT c.comment_uid::text AS uid, c.body, c.created_at,
               CASE WHEN c.author_identity_id IS NOT NULL THEN 'external' ELSE 'member' END AS author_kind,
               CASE WHEN c.author_identity_id IS NOT NULL THEN i.email_normalized
                    ELSE COALESCE(u.full_name, u.email) END AS author_name
        FROM resource_comments c
        LEFT JOIN app_users u ON u.id = c.author_user_id
        LEFT JOIN external_identities i ON i.id = c.author_identity_id
        WHERE c.share_id = %s AND c.deleted_at IS NULL
        ORDER BY c.created_at
        """,
        [share_id],
    )
    return [to_jsonable(dict(r)) for r in rows]


def list_comments(p: Principal, share_uid: str) -> list[dict]:
    share = _share_row(share_uid)
    target = res.comment_target(share["resource_type"], int(share["resource_id"])) if share else None
    require(f"{share['resource_type'] if share else 'artifact'}.view", target, who=p)
    return share_comments(int(share["id"]))


def add_comment(p: Principal, share_uid: str, body: str) -> dict:
    share = _share_row(share_uid)
    target = res.comment_target(share["resource_type"], int(share["resource_id"])) if share else None
    require(f"{share['resource_type'] if share else 'artifact'}.comment", target, who=p)
    body = (body or "").strip()
    if not 1 <= len(body) <= 5000:
        raise ShareError("invalid", "A comment needs 1 to 5000 characters.")
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO resource_comments (organization_id, resource_type, resource_id, author_user_id, "
                    "share_id, body) VALUES (%s, %s, %s, %s, %s, %s) RETURNING comment_uid::text AS uid, created_at",
                    [share["organization_id"], share["resource_type"], share["resource_id"], p.user_id, share["id"],
                     body])
        row = dict(cur.fetchone())
        authz_audit.change(cur, p, "SHARE_COMMENT_ADDED", organization_id=int(share["organization_id"]),
                           resource_type=share["resource_type"], resource_id=target.uid,
                           matter_id=target.matter_id, action=f"{share['resource_type']}.comment",
                           metadata={"share_uid": share_uid})
    return to_jsonable(row)


# ---------------------------------------------------------------------------
# Platform (Madhav.ai team)
# ---------------------------------------------------------------------------

def _platform_audit(cur, p: Principal, event: str, **kw) -> None:
    authz_audit.change(cur, p, event, organization_id=platform_context_id(), **kw)


def extend(p: Principal, share_uid: str, *, days: float, reason: str) -> dict:
    """Extend a share — and, with it, the recipient's trial window — never
    beyond the platform maximum measured from when each began."""
    require_capability("platform.share.extend", who=p)
    if not reason or not reason.strip():
        raise ShareError("invalid", "Say why this share is being extended.")
    if not 0 < days <= PLATFORM_HARD_MAX_DAYS:
        raise ShareError("invalid", "Choose a positive number of days.")
    share = _share_row(share_uid)
    if not share:
        raise ShareError("not_found", "No such share.")
    if share["status"] != "active":
        raise ShareError("conflict", "A revoked share cannot be extended.")
    limits = share_limits()
    cap = timedelta(days=limits["max_days"])
    now = _now()
    new_share_end = min(max(share["expires_at"], now) + timedelta(days=days), share["created_at"] + cap)
    new_trial_end = share.get("trial_ends_at")
    if share.get("trial_started_at") is not None:
        new_trial_end = min(max(share["trial_ends_at"], now) + timedelta(days=days), share["trial_started_at"] + cap)
    if new_share_end <= share["expires_at"] and (new_trial_end is None or new_trial_end <= share["trial_ends_at"]):
        raise ShareError("conflict", f"This share is already at the {limits['max_days']}-day maximum.")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE resource_shares SET expires_at = GREATEST(expires_at, %s), duration_days = %s "
                    "WHERE id = %s", [new_share_end,
                                      round((max(new_share_end, share["expires_at"]) - share["created_at"])
                                            .total_seconds() / 86400, 2), share["id"]])
        if new_trial_end is not None and new_trial_end > share["trial_ends_at"]:
            cur.execute("UPDATE external_identities SET trial_ends_at = %s WHERE id = %s",
                        [new_trial_end, share["external_identity_id"]])
        change = dict(previous={"expires_at": share["expires_at"], "trial_ends_at": share.get("trial_ends_at")},
                      new={"expires_at": max(new_share_end, share["expires_at"]), "trial_ends_at": new_trial_end},
                      reason=reason, metadata={"share_uid": share_uid, "admin_override": True, "days": days})
        target = res.comment_target(share["resource_type"], int(share["resource_id"]))
        authz_audit.change(cur, p, "SHARE_DURATION_EXTENDED", organization_id=int(share["organization_id"]),
                           resource_type=share["resource_type"], resource_id=target.uid if target else None,
                           action="platform.share.extend", **change)
        _platform_audit(cur, p, "ADMIN_OVERRIDE", resource_type="share", resource_id=share_uid,
                        action="platform.share.extend", **change)
    return {"uid": share_uid, "expires_at": to_jsonable(max(new_share_end, share["expires_at"])),
            "trial_ends_at": to_jsonable(new_trial_end)}


def platform_find(p: Principal, *, email: str) -> dict:
    """Staff lookup of an identity's trial and shares — no resource content."""
    require_capability("platform.share.extend", who=p)
    recipient = normalize_email(email)
    identity = fetch_one("SELECT identity_uid::text AS uid, email_normalized AS email, verified_at, "
                         "trial_started_at, trial_ends_at, status FROM external_identities "
                         "WHERE email_normalized = %s", [recipient])
    if not identity:
        return {"identity": None, "shares": []}
    rows = fetch_all(
        """
        SELECT s.*, s.share_uid::text AS uid, i.trial_started_at, i.trial_ends_at, i.verified_at,
               o.name AS organization_name, o.org_type
        FROM resource_shares s JOIN external_identities i ON i.id = s.external_identity_id
        JOIN organizations o ON o.id = s.organization_id
        WHERE i.email_normalized = %s ORDER BY s.created_at DESC LIMIT 200
        """,
        [recipient],
    )
    shares = []
    for r in rows:
        item = _public(r)
        item["organization"] = "Personal workspace" if r["org_type"] == "individual" else r["organization_name"]
        shares.append(item)
    return {"identity": to_jsonable(identity), "shares": shares}


def adjust_trial(p: Principal, *, email: str, ends_at: datetime, reason: str) -> dict:
    """Move an identity's trial end, within [start, start + maximum]."""
    require_capability("platform.share.extend", who=p)
    if not reason or not reason.strip():
        raise ShareError("invalid", "Say why the trial is being changed.")
    recipient = normalize_email(email)
    if ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    limits = share_limits()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, trial_started_at, trial_ends_at FROM external_identities WHERE email_normalized = %s "
                    "FOR UPDATE", [recipient])
        identity = cur.fetchone()
        if not identity or identity["trial_started_at"] is None:
            raise ShareError("not_found", "This person has not started a trial.")
        start = identity["trial_started_at"]
        bounded = min(max(ends_at, start), start + timedelta(days=limits["max_days"]))
        cur.execute("UPDATE external_identities SET trial_ends_at = %s WHERE id = %s", [bounded, identity["id"]])
        event = "TRIAL_EXTENDED" if bounded > identity["trial_ends_at"] else "TRIAL_REDUCED"
        _platform_audit(cur, p, event, resource_type="external_identity", resource_id=str(identity["id"]),
                        action="platform.share.extend", previous={"trial_ends_at": identity["trial_ends_at"]},
                        new={"trial_ends_at": bounded}, reason=reason, metadata={"admin_override": True})
    return {"email": recipient, "trial_ends_at": to_jsonable(bounded),
            "capped": bounded != ends_at}


def get_platform_settings(p: Principal) -> dict:
    require_capability("platform.share.extend", who=p)
    return share_limits()


def update_platform_settings(p: Principal, *, default_days: int | None = None, max_days: int | None = None,
                             allowed_resource_types: list[str] | None = None, reason: str | None = None) -> dict:
    require_capability("platform.settings.manage", who=p)
    current = share_limits()
    new_max = current["max_days"] if max_days is None else int(max_days)
    new_default = current["default_days"] if default_days is None else int(default_days)
    if not 1 <= new_max <= PLATFORM_HARD_MAX_DAYS:
        raise ShareError("invalid", f"The maximum must be between 1 and {PLATFORM_HARD_MAX_DAYS} days.")
    if not 1 <= new_default <= new_max:
        raise ShareError("invalid", "The default must be between 1 day and the maximum.")
    types = current["allowed_resource_types"] if allowed_resource_types is None else list(allowed_resource_types)
    if not set(types) <= set(SHAREABLE_TYPES):
        raise ShareError("invalid", "Only drafts and documents can be shareable.")
    values = {"external_share.default_days": new_default, "external_share.max_days": new_max,
              "external_share.allowed_resource_types": sorted(set(types))}
    with db_cursor(commit=True) as cur:
        # This writer predates `authz/settings.py` and still writes the table
        # directly. The history of a settings change is kept by a trigger, not
        # by the accessor, so these writes are recorded either way — but a
        # trigger cannot know why, so the reason is left where it can read one.
        platform_settings.note_reason(cur, reason)
        for key, value in values.items():
            cur.execute("INSERT INTO platform_settings (key, value, updated_by, updated_at) VALUES (%s, %s, %s, NOW()) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by, "
                        "updated_at = NOW()", [key, as_jsonb(value), p.user_id])
        _platform_audit(cur, p, "PLATFORM_SETTINGS_CHANGED", resource_type="platform_settings",
                        resource_id="external_share", action="platform.settings.manage",
                        previous={k: current[k] for k in ("default_days", "max_days", "allowed_resource_types")},
                        new=values, reason=reason)
    return share_limits()
