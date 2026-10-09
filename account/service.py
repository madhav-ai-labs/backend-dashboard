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
from Backend.security import filetype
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
    # Whether the address is confirmed, and a new one still waiting on its code.
    from Backend.auth import email_verification

    state = email_verification.status(int(ctx["user_id"]))
    row["email_verified"] = state["email_verified"]
    row["pending_email"] = state["pending_email"]
    return to_jsonable(row)


def _change_email(user_id: int, organization_id: int, requested: Any) -> Optional[str]:
    """Decide what a profile save does with its `email`. Returns the address to
    write now, or None when nothing is written.

    Where accounts confirm their address, a new one is not written here: a code
    goes to it and the account keeps the address it has until the code comes
    back (`auth/email_verification.py`). Otherwise a typo would lock a person
    out, and a borrowed session could move an account to another mailbox.
    """
    from Backend.auth import email_verification

    try:
        new = email_verification.normalize(requested)
    except email_verification.VerificationError as exc:
        raise AccountError(exc.message)
    current = (fetch_one("SELECT lower(email) AS email FROM app_users WHERE id = %s", [user_id]) or {}).get("email")
    if new == current:
        # Not a change. A profile screen saves every field it shows, so this is
        # the common case, and it must leave a change that is waiting on its
        # code alone; that is withdrawn explicitly (DELETE /account/email-change).
        return None
    taken = email_verification.address_taken(new, except_user=user_id)
    if not email_verification.enforced():
        # Written at once, so a taken address cannot be accepted and cannot be
        # answered any other way. Only where confirmation is switched off.
        if taken:
            raise AccountError("That email address is already in use.")
        return new
    # An address somebody else holds is answered exactly like a free one: a
    # change is recorded as waiting on its code. No code is sent, so it can
    # never complete, and the address's holder is told someone tried. Saying
    # "already in use" here would let any signed-in person ask, one address at
    # a time, who has an account.
    email_verification.start(user_id, new, purpose="change", organization_id=organization_id, deliver=not taken)
    if taken:
        email_verification.notify_holder(new, attempt="change")
    return None


def update_profile(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Partial update. Only the keys actually supplied are touched, so a screen
    that edits one field cannot blank the rest."""
    ctx = get_current_context()
    user_id = int(ctx["user_id"])

    user_cols = {
        "full_name": patch.get("full_name"),
        "phone": patch.get("phone"),
    }
    sets, params = [], []
    for col, value in user_cols.items():
        if col in patch:
            sets.append(f"{col} = %s")
            params.append(value)
    if "email" in patch:
        direct = _change_email(user_id, int(ctx["organization_id"]), patch.get("email"))
        if direct is not None:
            sets.append("email = %s")
            params.append(direct)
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
    content = await file.read(MAX_AVATAR_BYTES + 1)
    if len(content) > MAX_AVATAR_BYTES:
        raise AccountError("That image is too large. Please use one under 4 MB.")
    if not content:
        raise AccountError("That file is empty.")
    # Judged by its bytes: the declared type is whatever the sender chose.
    try:
        detected = filetype.sniff(content, file.filename)
    except filetype.BlockedFile:
        raise AccountError("Choose a PNG, JPEG, WebP or GIF image.") from None
    if detected.mime not in ALLOWED_AVATAR_MIME:
        raise AccountError("Choose a PNG, JPEG, WebP or GIF image.")
    content = _clean_image(content)
    mime = "image/png"

    s = get_settings()
    dest_dir = s.storage_path / "avatars"
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Digest in the name so a replaced photo lands on a new URL and no cache
    # anywhere keeps showing the old face.
    digest = hashlib.sha256(content).hexdigest()[:16]
    path = dest_dir / f"{ctx['user_uid']}-{digest}.png"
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


def _clean_image(content: bytes) -> bytes:
    """Re-encode the photo, keeping the pixels and nothing else.

    A phone photo carries where and when it was taken, and on what device. An
    avatar is shown to every colleague, so it is decoded and written out again
    as a plain PNG: no EXIF, no embedded profile, no trailing bytes after the
    image. The size cap is on pixels as well as bytes, because a few kilobytes
    can declare an image that takes gigabytes to decode.
    """
    import io

    from PIL import Image

    Image.MAX_IMAGE_PIXELS = 40_000_000
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            frame = image.convert("RGBA" if image.mode in ("RGBA", "LA", "P") else "RGB")
            frame.thumbnail((1024, 1024))
            out = io.BytesIO()
            frame.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        raise AccountError("That image could not be read. Please try another.") from None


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
    created it, so this carries the caller's own things always and organization
    content only with `export.create` — and even then only what they may
    `export` item by item.

    The *contents* are decided by `exports/builder.py`, which the durable
    workspace exports also use. One definition of "what may this person take
    with them", so the two cannot drift apart. Every export is audited.
    """
    from Backend.authz import audit as authz_audit, guard
    from Backend.db import db_cursor
    from Backend.exports import builder

    p = guard.principal()
    document, counts = builder.build(p, scope="context")
    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, p, "EXPORT_CREATED", organization_id=p.org_id, resource_type="account",
                           resource_id=p.user_uid, action="export.create",
                           new={"scope": document["scope"], **counts})
    # The builder's internal vocabulary is `own | context | matters`; this
    # endpoint's published vocabulary is `personal | organization | own`, and
    # changing it would break every caller that reads it.
    scope = "personal" if p.personal_owner else ("organization" if document["scope"] == "context" else "own")
    return to_jsonable({
        "exported_at": _now_iso(),
        "scope": scope,
        "profile": get_profile(),
        "preferences": get_preferences()["preferences"],
        "matters": document["matters"],
        "practice_items": document["practice_items"],
        "events": document["events"],
        "documents": document["documents"],
        "sessions": document["sessions"],
    })


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def deletion_preview() -> Dict[str, Any]:
    """What deleting this account would remove, keep and wait on. Changes nothing."""
    from Backend.account import deletion

    return deletion.preview(int(get_current_context()["user_id"]))


def close_account(*, password: Optional[str] = None, reason: str = "") -> Dict[str, Any]:
    """Delete the account: closed now, removed after the grace period.

    This used to set one flag and call that deletion. It is now a tracked
    request that removes the person's Personal workspace, their sign-in
    details, their profile and the records naming them (`account/deletion.py`).
    A firm's work stays the firm's: the membership ends, the files do not go.
    """
    from Backend.account import deletion

    ctx = get_current_context()
    outcome = deletion.request(int(ctx["user_id"]), password=password, reason=reason)
    return {"closed": True, "user_uid": ctx.get("user_uid"), **outcome}
