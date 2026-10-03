"""Contexts: creating them, listing them, switching between them.

Personal contexts are created for every user (registration, first login, or
lazily for a legacy user). Firms are created explicitly by a user, who becomes
their first owner; the firm starts with the default roles, profiles and policy
from the registry, which it can then change.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

from Backend.authz import entitlements, registry
from Backend.authz.principal import bump_versions, context_is_usable
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one
from Backend.orchestration import audit


class ContextError(ValueError):
    pass


def _slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "org"
    return f"{base}-{secrets.token_hex(3)}"


def create_personal_context(user_id: int, *, display_name: str | None = None, cur=None) -> int:
    """Create the user's Personal context and their owner membership. Idempotent."""
    def run(c) -> int:
        c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"personal:{user_id}"])
        c.execute("SELECT id FROM organizations WHERE org_type = 'individual' AND owner_user_id = %s", [user_id])
        row = c.fetchone()
        if row:
            return int(row["id"])
        # A legacy individual organization this user already solely owns (the
        # local dev org, or one created before contexts existed) becomes their
        # Personal context — adopted in place, nothing moved.
        c.execute(
            """
            SELECT o.id FROM organizations o
            WHERE o.org_type = 'individual' AND o.owner_user_id IS NULL
              AND EXISTS (SELECT 1 FROM organization_members m
                          WHERE m.organization_id = o.id AND m.user_id = %s AND m.role = 'owner')
              AND NOT EXISTS (SELECT 1 FROM organization_members m
                              WHERE m.organization_id = o.id AND m.user_id <> %s)
            ORDER BY o.id LIMIT 1
            """,
            [user_id, user_id],
        )
        row = c.fetchone()
        if row:
            c.execute("UPDATE organizations SET owner_user_id = %s WHERE id = %s", [user_id, row["id"]])
            audit.write(c, "CONTEXT_ADOPTED", organization_id=int(row["id"]), actor_id=user_id,
                        resource_type="organization", resource_id=int(row["id"]),
                        metadata={"org_type": "individual"})
            bump_versions(c, f"user:{user_id}")
            return int(row["id"])
        if display_name is None:
            c.execute("SELECT full_name, email FROM app_users WHERE id = %s", [user_id])
            u = c.fetchone() or {}
            label = u.get("full_name") or u.get("email") or "Personal"
        else:
            label = display_name
        c.execute(
            """
            INSERT INTO organizations (name, slug, org_type, plan_type, plan_code, status, metadata, owner_user_id)
            VALUES (%s, %s, 'individual', 'individual', 'free', 'active', %s, %s)
            RETURNING id
            """,
            [f"{label} (Personal)", _slug(f"personal-{user_id}"), as_jsonb({"kind": "personal"}), user_id],
        )
        org_id = int(c.fetchone()["id"])
        c.execute(
            """
            INSERT INTO organization_members (organization_id, user_id, role, permissions, status, seat_status)
            VALUES (%s, %s, 'owner', '{}'::jsonb, 'active', 'active')
            ON CONFLICT (organization_id, user_id) DO NOTHING
            """,
            [org_id, user_id],
        )
        # The entitlement is attached in this same transaction, so the context
        # is never visible without one.
        entitlements.apply(c, org_id, plan_code="free", source="default",
                           reason="personal context created", actor_id=user_id)
        audit.write(c, "CONTEXT_CREATED", organization_id=org_id, actor_id=user_id, resource_type="organization",
                    resource_id=org_id, metadata={"org_type": "individual", "plan_code": "free"})
        bump_versions(c, f"user:{user_id}")
        return org_id

    if cur is not None:
        return run(cur)
    with db_cursor(commit=True) as c:
        return run(c)


def seed_firm(cur, org_id: int, *, actor_id: int | None) -> dict[str, int]:
    """Default profiles, roles and policy for a firm. Returns role key -> id."""
    profile_ids: dict[str, int] = {}
    for p in registry.DEFAULT_PROFILES:
        rules = registry.validate_rules(p.rules)
        cur.execute(
            """
            INSERT INTO authz_profiles (organization_id, key, name, description, rules, is_system, created_by)
            VALUES (%s, %s, %s, %s, %s, TRUE, %s)
            ON CONFLICT (organization_id, key) DO UPDATE SET updated_at = NOW()
            RETURNING id, version, rules
            """,
            [org_id, p.key, p.name, p.description, as_jsonb(rules), actor_id],
        )
        row = cur.fetchone()
        profile_ids[p.key] = int(row["id"])
        cur.execute(
            """
            INSERT INTO authz_profile_versions (profile_id, organization_id, version, rules, changed_by, reason)
            VALUES (%s, %s, %s, %s, %s, 'default profile') ON CONFLICT DO NOTHING
            """,
            [row["id"], org_id, row["version"], as_jsonb(row["rules"]), actor_id],
        )
    role_ids: dict[str, int] = {}
    for key, name, profile_key in registry.DEFAULT_ROLES:
        cur.execute(
            """
            INSERT INTO authz_roles (organization_id, key, name, profile_id, is_system)
            VALUES (%s, %s, %s, %s, TRUE)
            ON CONFLICT (organization_id, key) DO UPDATE SET updated_at = NOW()
            RETURNING id
            """,
            [org_id, key, name, profile_ids[profile_key]],
        )
        role_ids[key] = int(cur.fetchone()["id"])
    cur.execute("SELECT 1 FROM org_policies WHERE organization_id = %s LIMIT 1", [org_id])
    if cur.fetchone() is None:
        cur.execute(
            """
            INSERT INTO org_policies (organization_id, version, status, settings, created_by, reason)
            VALUES (%s, 1, 'active', %s, %s, 'default policy')
            """,
            [org_id, as_jsonb(registry.DEFAULT_POLICY), actor_id],
        )
    return role_ids


def create_firm(user_id: int, name: str, *, plan_type: str = "firm",
                plan_code: str = "firm_trial", lifecycle_state: str = "active",
                cur=None) -> dict[str, Any]:
    """A user creates an organization and becomes its first owner.

    It starts on `firm_trial`: every feature, unlimited seats, no subscription.
    A new workspace has to be usable before anyone has paid for it, and seats
    are what a subscription or contract later sets.
    """
    name = (name or "").strip()
    if not 2 <= len(name) <= 120:
        raise ContextError("An organization name needs 2 to 120 characters.")
    if lifecycle_state not in ("active", "provisioning", "ready"):
        raise ContextError("An organization is created active, provisioning or ready.")

    def run(cur) -> dict[str, Any]:
        cur.execute(
            """
            INSERT INTO organizations (name, slug, org_type, plan_type, plan_code, status, lifecycle_state,
                                       metadata)
            VALUES (%s, %s, 'firm', %s, %s, 'active', %s, %s)
            RETURNING id, org_uid::text AS uid, name, org_type, plan_type, status, lifecycle_state
            """,
            [name, _slug(name), plan_type, plan_code, lifecycle_state,
             as_jsonb({"created_by_user_id": user_id})],
        )
        org = dict(cur.fetchone())
        role_ids = seed_firm(cur, int(org["id"]), actor_id=user_id)
        cur.execute(
            """
            INSERT INTO organization_members (organization_id, user_id, role, role_id, permissions, status,
                                              seat_status)
            VALUES (%s, %s, 'owner', %s, '{}'::jsonb, 'active', 'active')
            """,
            [org["id"], user_id, role_ids["owner"]],
        )
        entitlements.apply(cur, int(org["id"]), plan_code=plan_code, source="default",
                           reason="organization created", actor_id=user_id)
        audit.write(cur, "ORGANIZATION_CREATED", organization_id=int(org["id"]), actor_id=user_id,
                    resource_type="organization", resource_id=org["uid"],
                    metadata={"name": name, "plan_type": plan_type, "plan_code": plan_code})
        bump_versions(cur, f"org:{org['id']}", f"user:{user_id}")
        return org

    # Provisioning passes its own step transaction; everything else gets one.
    if cur is not None:
        return run(cur)
    with db_cursor(commit=True) as owned:
        return run(owned)


_platform_id: int | None = None


def platform_context_id() -> int:
    """The Madhav.ai platform context: the tenant background platform work
    (research prefetch, corpus healing) is recorded against. No members."""
    global _platform_id
    if _platform_id is not None:
        return _platform_id
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('platform-context'))")
        cur.execute("SELECT id FROM organizations WHERE org_type = 'platform'")
        row = cur.fetchone()
        if not row:
            cur.execute(
                """
                INSERT INTO organizations (name, slug, org_type, plan_type, status, metadata)
                VALUES ('Madhav.ai Platform', 'madhav-platform', 'platform', 'platform', 'active', %s)
                ON CONFLICT (slug) DO UPDATE SET org_type = 'platform'
                RETURNING id
                """,
                [as_jsonb({"kind": "platform"})],
            )
            row = cur.fetchone()
        _platform_id = int(row["id"])
    return _platform_id


def bootstrap_platform_staff(emails: list[str]) -> int:
    """Grant platform staff to the configured Madhav.ai team emails. Idempotent."""
    added = 0
    with db_cursor(commit=True) as cur:
        for email in emails:
            cur.execute("SELECT id FROM app_users WHERE lower(email) = lower(%s)", [email])
            row = cur.fetchone()
            if not row:
                continue
            cur.execute("INSERT INTO platform_staff (user_id, role) VALUES (%s, 'admin') "
                        "ON CONFLICT (user_id) DO NOTHING RETURNING user_id", [row["id"]])
            if cur.fetchone():
                added += 1
                bump_versions(cur, f"user:{row['id']}")
    return added


def list_contexts(user_id: int) -> list[dict[str, Any]]:
    rows = fetch_all(
        """
        SELECT o.id, o.org_uid::text AS uid, o.name, o.org_type, o.plan_type, o.status, o.owner_user_id,
               -- `context_is_usable` weighs the organization's own lifecycle, so
               -- it has to be selected here: without it a suspended or
               -- half-provisioned organization would still be offered in the
               -- context switcher.
               o.lifecycle_state, o.access_mode,
               m.status AS membership_status, m.seat_status, m.starts_at, m.ends_at,
               r.key AS role_key, r.name AS role_name
        FROM organization_members m
        JOIN organizations o ON o.id = m.organization_id
        LEFT JOIN authz_roles r ON r.id = m.role_id
        WHERE m.user_id = %s AND o.org_type IN ('individual', 'firm')
        ORDER BY (o.org_type = 'individual') DESC, o.name
        """,
        [user_id],
    )
    out = []
    for r in rows:
        if not context_is_usable(r, user_id):
            continue
        personal = r["org_type"] == "individual"
        out.append({
            "uid": r["uid"],
            "name": "Personal" if personal else r["name"],
            "type": "personal" if personal else "organization",
            "role": "owner" if personal else r.get("role_key"),
            "role_name": "Owner" if personal else r.get("role_name"),
            "access_mode": r.get("access_mode") or "full",
            "_id": int(r["id"]),
        })
    return out


def context_by_uid(uid: str) -> dict | None:
    try:
        return fetch_one(
            # lifecycle_state and access_mode travel with the row, because
            # `context_is_usable` weighs the first and the switch response
            # reports the second.
            "SELECT id, org_uid::text AS uid, name, org_type, plan_type, status, owner_user_id, "
            "lifecycle_state, access_mode FROM organizations WHERE org_uid::text = %s", [uid])
    except Exception:
        return None
