from __future__ import annotations

from threading import Lock
from typing import Dict

from Backend.config import get_settings
from Backend.db import execute, fetch_one, as_jsonb

_cached_ctx: Dict[str, int | str] | None = None
_cache_lock = Lock()


def reset_dev_context_cache() -> None:
    """Clear local dev context cache. Useful after a dev DB reset."""
    global _cached_ctx
    with _cache_lock:
        _cached_ctx = None


def _load_or_create_dev_context() -> Dict[str, int | str]:
    """Create/read numeric organization/user IDs for auth-disabled local testing.

    This intentionally avoids functools.lru_cache because the function performs
    DB writes. A tiny explicit module cache is clearer, resettable, and safer
    under reload/test workflows.
    """
    s = get_settings()

    org = fetch_one("SELECT id, org_uid::text, name FROM organizations WHERE slug = %s", [s.dev_org_slug])
    if not org:
        rows = execute(
            """
            INSERT INTO organizations(name, slug, org_type, plan_type, status, metadata)
            VALUES (%s, %s, 'individual', 'free', 'active', %s)
            ON CONFLICT (slug) DO UPDATE SET status='active'
            RETURNING id, org_uid::text, name
            """,
            [s.dev_org_name, s.dev_org_slug, as_jsonb({"source": "auth_disabled_dev"})],
            returning=True,
        )
        org = rows[0] if rows else None

    user = fetch_one("SELECT id, user_uid::text, email, full_name FROM app_users WHERE email = %s", [s.dev_user_email])
    if not user:
        rows = execute(
            """
            INSERT INTO app_users(email, full_name, auth_provider, auth_provider_uid, status, metadata)
            VALUES (%s, %s, 'local-dev', %s, 'active', %s)
            ON CONFLICT (email) DO UPDATE SET status='active', full_name=EXCLUDED.full_name
            RETURNING id, user_uid::text, email, full_name
            """,
            [s.dev_user_email, s.dev_user_name, s.dev_user_email, as_jsonb({"source": "auth_disabled_dev"})],
            returning=True,
        )
        user = rows[0] if rows else None

    if not org or not user:
        raise RuntimeError("Could not initialize auth-disabled dev organization/user context.")

    # The dev organization is the dev user's Personal context: one owner, no
    # one else. (Before authorization existed it was a shared catch-all.)
    execute(
        """
        UPDATE organizations SET owner_user_id = %s
        WHERE id = %s AND org_type = 'individual' AND owner_user_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM organizations p
                          WHERE p.org_type = 'individual' AND p.owner_user_id = %s)
        """,
        [user["id"], org["id"], user["id"]],
    )
    execute(
        """
        INSERT INTO organization_members(organization_id, user_id, role, permissions, status)
        VALUES (%s, %s, 'owner', %s, 'active')
        ON CONFLICT(organization_id, user_id) DO UPDATE SET status='active', role='owner'
        """,
        [org["id"], user["id"], as_jsonb({})],
    )
    # In a development deployment the dev user is the Madhav.ai team.
    if s.auth_disabled:
        execute(
            "INSERT INTO platform_staff (user_id, role) VALUES (%s, 'admin') ON CONFLICT (user_id) DO NOTHING",
            [user["id"]],
        )

    return {
        "organization_id": int(org["id"]),
        "organization_uid": str(org.get("org_uid", "")),
        "user_id": int(user["id"]),
        "user_uid": str(user.get("user_uid", "")),
        "user_email": s.dev_user_email,
    }


def get_dev_context() -> Dict[str, int | str]:
    global _cached_ctx
    if _cached_ctx is not None:
        return dict(_cached_ctx)
    with _cache_lock:
        if _cached_ctx is None:
            _cached_ctx = _load_or_create_dev_context()
        return dict(_cached_ctx)
