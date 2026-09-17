"""The signed-in user: profile, preferences, avatar, export and closure.

Everything here is scoped to `get_current_context()`, so it serves the
authenticated user when there is one and the auth-disabled dev user otherwise.
That is deliberate: it means the whole account surface can be wired and
verified before sign-in is switched on at all.

The three columns `app_users` already has (`full_name`, `email`, `phone`) are
written in place; everything else lives in `user_profiles`, because
`app_users` is owned by the separate schema-v4 project and is not ours to
alter.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import UploadFile

from Backend.auth.context import get_current_context
from Backend.config import get_settings
from Backend.db import as_jsonb, execute, fetch_all, fetch_one, to_jsonable
from Backend.services.audit import audit_event

# Small on purpose. An avatar is displayed at 36px in the header and 96px in
# Settings; anything past this is bytes nobody will ever see.
MAX_AVATAR_BYTES = 4 * 1024 * 1024
ALLOWED_AVATAR_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class AccountError(Exception):
    """A caller-visible problem with an account operation."""


# -- Profile ----------------------------------------------------------------

# Written to `user_profiles`. `name`, `email` and `phone` are handled apart
# because they belong to columns that already exist on `app_users`.
PROFILE_FIELDS = ("designation", "bar_id", "firm", "bio", "monogram_color")


def _ensure_profile(user_id: int) -> None:
    execute(
        "INSERT INTO user_profiles(user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
        [user_id],
    )


def get_profile() -> Dict[str, Any]:
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT u.user_uid::text AS user_uid,
               u.full_name, u.email, u.phone, u.status,
               p.designation, p.bar_id, p.firm, p.bio, p.monogram_color,
               p.avatar_path, p.avatar_mime, p.updated_at,
               o.name AS organization_name,
               o.org_uid::text AS organization_uid
        FROM app_users u
        LEFT JOIN user_profiles p ON p.user_id = u.id
        LEFT JOIN organizations o ON o.id = %s
        WHERE u.id = %s
        """,
        [ctx["organization_id"], ctx["user_id"]],
    )
    if not row:
        raise AccountError("This account no longer exists.")

    # `avatar_path` is a server filesystem path and must never leave the
    # building; the client gets a URL it can put in an <img src>.
    has_avatar = bool(row.get("avatar_path") and Path(row["avatar_path"]).exists())
    row.pop("avatar_path", None)
    row["avatar_url"] = f"/account/avatar/{row['user_uid']}" if has_avatar else None
    return to_jsonable(row)


def update_profile(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Partial update. Only the keys actually supplied are touched, so a screen
    that edits one field cannot blank the rest."""
    ctx = get_current_context()
    user_id = int(ctx["user_id"])

    user_cols = {
        "full_name": patch.get("full_name"),
        "email": patch.get("email"),
        "phone": patch.get("phone"),
    }
    sets, params = [], []
    for col, value in user_cols.items():
        if col in patch:
            sets.append(f"{col} = %s")
            params.append(value)
    if sets:
        params.append(user_id)
        try:
            execute(
                f"UPDATE app_users SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s",
                params,
            )
        except Exception as exc:
            # The only realistic failure is the UNIQUE on email.
            if "app_users_email_key" in str(exc):
                raise AccountError("That email address is already in use.")
            raise

    profile_sets, profile_params = [], []
    for col in PROFILE_FIELDS:
        if col in patch:
            profile_sets.append(f"{col} = %s")
            profile_params.append(patch.get(col))
    if profile_sets:
        _ensure_profile(user_id)
        profile_params.append(user_id)
        execute(
            f"UPDATE user_profiles SET {', '.join(profile_sets)}, updated_at = NOW() WHERE user_id = %s",
            profile_params,
        )

    audit_event(
        "account.profile.update",
        "app_user",
        user_id,
        organization_id=int(ctx["organization_id"]),
        user_id=user_id,
        metadata={"fields": sorted(patch.keys())},
    )
    return get_profile()


# -- Preferences ------------------------------------------------------------

def get_preferences() -> Dict[str, Any]:
    ctx = get_current_context()
    row = fetch_one("SELECT payload FROM user_preferences WHERE user_id = %s", [ctx["user_id"]])
    # An empty object, not a default document: the frontend owns the defaults
    # (DEFAULT_PREFS) and merges them itself, so a preference added there does
    # not need a backend release.
    return {"preferences": (row or {}).get("payload") or {}}


def save_preferences(payload: Dict[str, Any]) -> Dict[str, Any]:
    ctx = get_current_context()
    execute(
        """
        INSERT INTO user_preferences(user_id, payload)
        VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()
        """,
        [ctx["user_id"], as_jsonb(payload or {})],
    )
    return {"preferences": payload or {}}


# -- Avatar -----------------------------------------------------------------

async def save_avatar(file: UploadFile) -> Dict[str, Any]:
    """Store the photo as a file.

    It used to be a base64 data URL in localStorage, which put a multi-megabyte
    string against a ~5 MB origin quota and failed silently the moment it did
    not fit. A file has none of those problems and follows the user to their
    other devices.
    """
    ctx = get_current_context()
    mime = (file.content_type or "").lower()
    if mime not in ALLOWED_AVATAR_MIME:
        raise AccountError("Choose a PNG, JPEG, WebP or GIF image.")

    content = await file.read()
    if len(content) > MAX_AVATAR_BYTES:
        raise AccountError("That image is too large. Please use one under 4 MB.")
    if not content:
        raise AccountError("That file is empty.")

    s = get_settings()
    dest_dir = s.storage_path / "avatars"
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Digest in the name so a replaced photo lands on a new URL and no cache
    # anywhere keeps showing the old face.
    digest = hashlib.sha256(content).hexdigest()[:16]
    path = dest_dir / f"{ctx['user_uid']}-{digest}{ALLOWED_AVATAR_MIME[mime]}"
    path.write_bytes(content)

    user_id = int(ctx["user_id"])
    previous = fetch_one("SELECT avatar_path FROM user_profiles WHERE user_id = %s", [user_id])
    _ensure_profile(user_id)
    execute(
        "UPDATE user_profiles SET avatar_path = %s, avatar_mime = %s, updated_at = NOW() WHERE user_id = %s",
        [str(path), mime, user_id],
    )
    _remove_file((previous or {}).get("avatar_path"), keep=str(path))
    return get_profile()


def delete_avatar() -> Dict[str, Any]:
    ctx = get_current_context()
    user_id = int(ctx["user_id"])
    previous = fetch_one("SELECT avatar_path FROM user_profiles WHERE user_id = %s", [user_id])
    execute(
        "UPDATE user_profiles SET avatar_path = NULL, avatar_mime = NULL, updated_at = NOW() WHERE user_id = %s",
        [user_id],
    )
    _remove_file((previous or {}).get("avatar_path"))
    return get_profile()


def _remove_file(path: Optional[str], keep: Optional[str] = None) -> None:
    """Best effort. A leftover file is untidy; a failed request is worse."""
    if not path or path == keep:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        pass


def avatar_file(user_uid: str) -> Dict[str, Any]:
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT p.avatar_path, p.avatar_mime
        FROM user_profiles p
        JOIN app_users u ON u.id = p.user_id
        JOIN organization_members m ON m.user_id = u.id
        WHERE u.user_uid = %s AND m.organization_id = %s
        """,
        [user_uid, ctx["organization_id"]],
    )
    if not row or not row.get("avatar_path") or not Path(row["avatar_path"]).exists():
        raise LookupError("No avatar for this user")
    return {"path": row["avatar_path"], "mime": row.get("avatar_mime") or "image/png"}


# -- Export and closure -----------------------------------------------------

def export_account() -> Dict[str, Any]:
    """This account's data, in one JSON document — as far as the caller may take it.

    In a Personal context that is everything in it: the owner owns all of it.
    In an organization, work belongs to the organization, not to whoever
    created it. The export then always carries the caller's own things
    (profile, preferences, practice worklist, research sessions they wrote),
    and organization content only with `export.create` — and even then only
    what the caller may `export` item by item. Every export is audited.
    """
    from Backend.authz import audit as authz_audit, guard
    from Backend.db import db_cursor

    p = guard.principal()
    org_id, user_id = p.org_id, p.user_id
    firm_export = p.personal_owner or guard.allowed_capability("export.create", p)

    matters: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []
    documents: List[Dict[str, Any]] = []
    if firm_export:
        visible = guard.visible_matters("export", who=p)
        matter_filter = "TRUE" if visible is None else "id = ANY(%s)"
        matters = fetch_all(
            f"""
            SELECT matter_uid::text, title, description, court_name, case_number,
                   client_name, status, classification, metadata, created_at, updated_at
            FROM workspace_matters WHERE organization_id = %s AND {matter_filter} ORDER BY created_at
            """,
            [org_id] + ([] if visible is None else [visible]),
        )
        ev_scope, ev_params = guard.scope("event", "export", "e", who=p)
        events = fetch_all(
            f"""
            SELECT e.event_uid::text, e.title, e.event_type, e.status, e.starts_at, e.ends_at,
                   e.all_day, e.location, e.assignees, e.notes
            FROM workspace_events e WHERE {ev_scope} ORDER BY e.starts_at
            """,
            ev_params,
        )
        # Metadata only. The files themselves are downloaded from the workspace;
        # inlining them would make this response unbounded.
        doc_scope, doc_params = guard.scope("document", "export", "d", who=p)
        documents = fetch_all(
            f"""
            SELECT d.document_uid::text, d.title, d.file_name, d.document_type, d.feature, d.classification,
                   d.mime_type, d.file_size_bytes, d.created_at
            FROM workspace_documents d
            WHERE {doc_scope}
            ORDER BY d.created_at
            """,
            doc_params,
        )
    else:
        # The caller's own calendar entries that belong to no matter.
        events = fetch_all(
            """
            SELECT event_uid::text, title, event_type, status, starts_at, ends_at,
                   all_day, location, assignees, notes
            FROM workspace_events
            WHERE organization_id = %s AND created_by_user_id = %s AND matter_id IS NULL
            ORDER BY starts_at
            """,
            [org_id, user_id],
        )
    practice = fetch_all(
        """
        SELECT section, item_id, done, pinned, payload, created_at, updated_at
        FROM workspace_practice_items WHERE organization_id = %s AND created_by_user_id = %s
        ORDER BY section, created_at
        """,
        [org_id, user_id],
    )
    ses_scope, ses_params = guard.scope("session", "view", "s", who=p)
    sessions = fetch_all(
        f"""
        SELECT s.session_uid::text, s.title, s.session_type, s.status, s.created_at, s.updated_at
        FROM workspace_sessions s WHERE {ses_scope} AND s.user_id = %s ORDER BY s.created_at
        """,
        [*ses_params, user_id],
    )
    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, p, "EXPORT_CREATED", organization_id=org_id, resource_type="account",
                           resource_id=p.user_uid, action="export.create",
                           new={"scope": "context" if firm_export else "own", "matters": len(matters),
                                "documents": len(documents), "events": len(events), "sessions": len(sessions),
                                "practice_items": len(practice)})

    return to_jsonable(
        {
            "exported_at": _now_iso(),
            "scope": ("personal" if p.personal_owner else ("organization" if firm_export else "own")),
            "profile": get_profile(),
            "preferences": get_preferences()["preferences"],
            "matters": matters,
            "practice_items": practice,
            "events": events,
            "documents": documents,
            "sessions": sessions,
        }
    )


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def close_account() -> Dict[str, Any]:
    """Soft delete: mark the user and revoke every session.

    Deliberately NOT a cascade. The organisation's matters, documents and drafts
    may be shared with colleagues, and one person closing their account is not a
    decision to destroy the firm's files. The row stays so audit history still
    resolves a name.
    """
    ctx = get_current_context()
    user_id = int(ctx["user_id"])
    execute("UPDATE app_users SET status = 'deleted', updated_at = NOW() WHERE id = %s", [user_id])
    execute(
        "UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL",
        [user_id],
    )
    audit_event(
        "account.close",
        "app_user",
        user_id,
        organization_id=int(ctx["organization_id"]),
        user_id=user_id,
        metadata={"soft_delete": True},
    )
    return {"closed": True, "user_uid": ctx.get("user_uid")}
