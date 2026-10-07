"""External sharing — the recipient's side.

    open(token)            is the link live? (says nothing about what it points at)
    start(token)           send a one-time code to the email the share was made for
    confirm(token, code)   verify; start the identity's one trial window; open an
                           external session (cookie scoped to /external)
    view / file / comments exactly one shared resource, through the engine

The person holding a link proves they control the email the share was created
for. A forwarded link is useless to anyone else: the code only ever goes to
that address. Every failure a stranger could observe has the same shape.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from Backend.authz import clock, audit as authz_audit, engine, resources as res
from Backend.authz.principal import Principal, external_principal
from Backend.config import get_settings
from Backend.db import db_cursor, fetch_one, to_jsonable
from Backend.messaging import outbox
# One allowlist for every place a stored file is shown in a browser.
from Backend.security.filetype import INLINE_TYPES
from Backend.sharing.service import share_comments, share_limits, token_hash

EXTERNAL_COOKIE = "madhav_external"
EXTERNAL_COOKIE_PATH = "/external"
CODE_TTL = timedelta(minutes=10)
CODE_MAX_ATTEMPTS = 5
CODES_PER_HOUR = 5
SESSION_MAX = timedelta(hours=12)


class ExternalError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


NOT_AVAILABLE = ("link_unavailable", "This link isn't available. It may have expired or been withdrawn.")


def _unavailable() -> ExternalError:
    return ExternalError(404, *NOT_AVAILABLE)


def _now() -> datetime:
    return clock.now()


def _code_hash(share_id: int, identity_id: int, code: str) -> str:
    return hashlib.sha256(f"{share_id}:{identity_id}:{code}".encode()).hexdigest()


def _mask(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}{'•' * max(2, min(len(local) - 1, 6))}@{domain}"


def _share_by_token(token: str) -> dict | None:
    if not token or len(token) > 200:
        return None
    return fetch_one(
        """
        SELECT s.id, s.share_uid::text AS uid, s.organization_id, s.resource_type, s.resource_id, s.recipient_email,
               s.external_identity_id, s.verbs, s.status, s.expires_at, i.trial_ends_at, i.status AS identity_status
        FROM resource_shares s JOIN external_identities i ON i.id = s.external_identity_id
        WHERE s.token_hash = %s
        """,
        [token_hash(token)],
    )


def _live(share: dict | None) -> bool:
    now = _now()
    return bool(share and share["status"] == "active" and share["expires_at"] > now
                and share["identity_status"] == "active"
                and (share["trial_ends_at"] is None or share["trial_ends_at"] > now))


def _audit(cur, share: dict, event: str, *, identity_id: int | None, reason: str | None = None,
           action: str | None = None, metadata: dict | None = None, resource_uid: str | None = None) -> None:
    principal = external_principal(identity_id, None) if identity_id else None
    meta = {"share_uid": share["uid"], **(metadata or {})}
    authz_audit.change(cur, principal, event, organization_id=int(share["organization_id"]),
                       resource_type=share["resource_type"], resource_id=resource_uid,
                       action=action, reason=reason, metadata=meta)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def session_principal(raw_token: str | None, *, user_agent: str | None = None) -> Principal | None:
    """The external principal behind an /external session cookie, or None."""
    if not raw_token or len(raw_token) > 200:
        return None
    row = fetch_one(
        """
        SELECT s.session_uid::text AS uid, s.external_identity_id, s.expires_at, s.revoked_at,
               i.status, i.trial_ends_at
        FROM external_sessions s JOIN external_identities i ON i.id = s.external_identity_id
        WHERE s.token_hash = %s
        """,
        [token_hash(raw_token)],
    )
    now = _now()
    if (not row or row["revoked_at"] is not None or row["expires_at"] <= now or row["status"] != "active"
            or row["trial_ends_at"] is None or row["trial_ends_at"] <= now):
        return None
    return external_principal(int(row["external_identity_id"]), row["uid"])


def end_session(raw_token: str | None) -> None:
    if raw_token:
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE external_sessions SET revoked_at = NOW() WHERE token_hash = %s AND revoked_at IS NULL",
                        [token_hash(raw_token)])


# ---------------------------------------------------------------------------
# Link → verification → session
# ---------------------------------------------------------------------------

def open_link(token: str, current: Principal | None) -> dict:
    share = _share_by_token(token)
    if not _live(share):
        raise _unavailable()
    if current is not None and current.identity_id == int(share["external_identity_id"]):
        return {"state": "ready", "share_uid": share["uid"]}
    return {"state": "verify", "email_hint": _mask(share["recipient_email"])}


def start(token: str) -> dict:
    share = _share_by_token(token)
    if not _live(share):
        raise _unavailable()
    identity_id = int(share["external_identity_id"])
    now = _now()
    code = f"{secrets.randbelow(10 ** 6):06d}"
    limited = False
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"external-code:{identity_id}"])
        cur.execute("SELECT count(*) AS n FROM external_verifications WHERE external_identity_id = %s "
                    "AND created_at > NOW() - INTERVAL '1 hour'", [identity_id])
        limited = int(cur.fetchone()["n"]) >= CODES_PER_HOUR
        if limited:
            # Recorded and committed; the refusal is raised after the commit.
            _audit(cur, share, "EXTERNAL_VERIFICATION_FAILED", identity_id=identity_id, reason="code rate limit")
    if limited:
        raise ExternalError(429, "too_many_codes", "Too many codes were requested. Try again in an hour.")
    with db_cursor(commit=True) as cur:
        # Only the newest code counts.
        cur.execute("UPDATE external_verifications SET consumed_at = NOW() WHERE external_identity_id = %s "
                    "AND share_id = %s AND consumed_at IS NULL", [identity_id, share["id"]])
        cur.execute("INSERT INTO external_verifications (external_identity_id, share_id, code_hash, expires_at) "
                    "VALUES (%s, %s, %s, %s)",
                    [identity_id, share["id"], _code_hash(share["id"], identity_id, code), now + CODE_TTL])
        outbox.queue(cur, organization_id=int(share["organization_id"]), recipient=share["recipient_email"],
                     kind="external_verification", subject=f"Your Madhav.ai code: {code}",
                     body=(f"Your one-time code is {code}.\n\nIt expires in {int(CODE_TTL.total_seconds() // 60)} "
                           f"minutes. If you didn't ask for it, you can ignore this email."))
        _audit(cur, share, "EXTERNAL_VERIFICATION_STARTED", identity_id=identity_id)
    outbox.try_deliver()
    return {"sent": True, "email_hint": _mask(share["recipient_email"]),
            "expires_in_seconds": int(CODE_TTL.total_seconds())}


def confirm(token: str, code: str, *, user_agent: str | None = None, ip: str | None = None) -> tuple[dict, str]:
    """Returns (body, raw session token)."""
    share = _share_by_token(token)
    if not _live(share):
        raise _unavailable()
    identity_id = int(share["external_identity_id"])
    code = (code or "").strip()
    now = _now()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, code_hash, attempts, expires_at FROM external_verifications "
                    "WHERE external_identity_id = %s AND share_id = %s AND consumed_at IS NULL "
                    "ORDER BY id DESC LIMIT 1 FOR UPDATE", [identity_id, share["id"]])
        pending = cur.fetchone()
        ok = bool(pending and pending["expires_at"] > now and pending["attempts"] < CODE_MAX_ATTEMPTS
                  and code.isdigit() and len(code) == 6
                  and hmac.compare_digest(pending["code_hash"], _code_hash(share["id"], identity_id, code)))
        if not ok:
            if pending:
                cur.execute("UPDATE external_verifications SET attempts = attempts + 1, "
                            "consumed_at = CASE WHEN attempts + 1 >= %s THEN NOW() ELSE NULL END WHERE id = %s",
                            [CODE_MAX_ATTEMPTS, pending["id"]])
            _audit(cur, share, "EXTERNAL_VERIFICATION_FAILED", identity_id=identity_id,
                   reason="no pending code" if not pending else "wrong or expired code")
    if not ok:
        # Committed above, so a failed attempt counts even though we raise.
        raise ExternalError(400, "code_invalid", "That code isn't right, or it has expired. Request a new one.")

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE external_verifications SET consumed_at = NOW() WHERE id = %s", [pending["id"]])
        cur.execute("SELECT id, verified_at, trial_started_at, trial_ends_at, status FROM external_identities "
                    "WHERE id = %s FOR UPDATE", [identity_id])
        identity = cur.fetchone()
        if identity["verified_at"] is None:
            cur.execute("UPDATE external_identities SET verified_at = NOW() WHERE id = %s", [identity_id])
        _audit(cur, share, "EXTERNAL_VERIFIED", identity_id=identity_id)
        trial_end = identity["trial_ends_at"]
        if identity["trial_started_at"] is None:
            days = share_limits()["default_days"]
            trial_end = now + timedelta(days=days)
            cur.execute("UPDATE external_identities SET trial_started_at = %s, trial_ends_at = %s WHERE id = %s",
                        [now, trial_end, identity_id])
            # A share made before the trial started never outlives it.
            cur.execute("UPDATE resource_shares SET expires_at = LEAST(expires_at, %s) "
                        "WHERE external_identity_id = %s AND status = 'active'", [trial_end, identity_id])
            _audit(cur, share, "EXTERNAL_TRIAL_STARTED", identity_id=identity_id,
                   metadata={"trial_ends_at": trial_end.isoformat(), "days": days})
        elif trial_end is None or trial_end <= now:
            _audit(cur, share, "EXTERNAL_ELIGIBILITY_FAILED", identity_id=identity_id, reason="trial ended")
        else:
            _audit(cur, share, "EXTERNAL_ELIGIBILITY_CHECKED", identity_id=identity_id)
        eligible = trial_end is not None and trial_end > now
        if not eligible:
            session_token = ""
        else:
            session_token = secrets.token_urlsafe(32)
            cur.execute("INSERT INTO external_sessions (external_identity_id, token_hash, expires_at, user_agent, "
                        "ip_address) VALUES (%s, %s, %s, %s, %s)",
                        [identity_id, token_hash(session_token), min(trial_end, now + SESSION_MAX),
                         (user_agent or "")[:300] or None, ip])
            _audit(cur, share, "EXTERNAL_ACCESS_GRANTED", identity_id=identity_id)
    if not eligible:
        raise ExternalError(403, "trial_ended", "Your trial access has ended. Create a Madhav.ai account "
                                                "to keep working with shared items.")
    return {"share_uid": share["uid"], "access_ends_at": to_jsonable(min(share["expires_at"], trial_end))}, session_token


# ---------------------------------------------------------------------------
# The shared resource
# ---------------------------------------------------------------------------

def _own_share(p: Principal, share_uid: str) -> tuple[dict, object]:
    """The share (this identity's own) and its resource, or a uniform refusal."""
    if p is None or p.kind != "external":
        raise _unavailable()
    try:
        share = fetch_one(
            """
            SELECT s.id, s.share_uid::text AS uid, s.organization_id, s.resource_type, s.resource_id, s.verbs,
                   s.status, s.expires_at, s.external_identity_id, s.message, s.created_at,
                   i.trial_ends_at, COALESCE(u.full_name, u.email) AS shared_by,
                   o.org_type, o.name AS organization_name
            FROM resource_shares s
            JOIN external_identities i ON i.id = s.external_identity_id
            JOIN organizations o ON o.id = s.organization_id
            LEFT JOIN app_users u ON u.id = s.created_by
            WHERE s.share_uid::text = %s AND s.external_identity_id = %s
            """,
            [share_uid, p.identity_id],
        )
    except Exception:
        share = None
    if not share:
        raise _unavailable()
    return share, res.comment_target(share["resource_type"], int(share["resource_id"]))


def _decide(p: Principal, share: dict, target, verb: str, *, audit_allow: str | None = None) -> None:
    action = f"{share['resource_type']}.{verb}"
    decision = engine.authorize(p, action, target)
    with db_cursor(commit=True) as cur:
        if not decision.allowed:
            event = {"SHARE_REVOKED": "EXTERNAL_DENIED_REVOKED", "SHARE_EXPIRED": "EXTERNAL_DENIED_EXPIRED",
                     "TRIAL_EXPIRED": "EXTERNAL_DENIED_EXPIRED"}.get(decision.reason, "EXTERNAL_ACCESS_DENIED")
            _audit(cur, share, event, identity_id=p.identity_id, action=action, reason=decision.reason,
                   resource_uid=target.uid if target else None)
        elif audit_allow:
            _audit(cur, share, audit_allow, identity_id=p.identity_id, action=action,
                   resource_uid=target.uid if target else None)
    if not decision.allowed:
        if verb == "view" or decision.reason not in ("ACTION_NOT_PERMITTED",):
            raise _unavailable()
        raise ExternalError(403, "not_permitted", "This share doesn't allow that.")


def view(p: Principal, share_uid: str) -> dict:
    share, target = _own_share(p, share_uid)
    _decide(p, share, target, "view", audit_allow="EXTERNAL_VIEWED")
    verbs = [v for v in ("view", "comment", "download")
             if v in share["verbs"] and engine.authorize(p, f"{share['resource_type']}.{v}", target).allowed]
    if share["resource_type"] == "artifact":
        from Backend.drafting.content import html_to_markdown

        row = fetch_one("SELECT title, content, artifact_type, updated_at FROM workspace_artifacts WHERE id = %s",
                        [target.id])
        # Stored as canonical HTML; the recipient gets Markdown, never markup.
        body = {"title": row["title"], "kind": "draft", "format": "markdown",
                "content": html_to_markdown(row["content"] or ""), "updated_at": to_jsonable(row["updated_at"])}
    else:
        row = fetch_one("SELECT title, file_name, mime_type, file_size_bytes, extracted_text, updated_at "
                        "FROM workspace_documents WHERE id = %s", [target.id])
        body = {"title": row["title"], "kind": "document", "format": "text", "content": row["extracted_text"] or "",
                "file_name": row["file_name"], "mime_type": row["mime_type"],
                "file_size_bytes": row["file_size_bytes"], "updated_at": to_jsonable(row["updated_at"]),
                "inline_file": (row["mime_type"] or "") in INLINE_TYPES}
    return {
        "share_uid": share["uid"],
        "shared_by": share["shared_by"],
        "from": "a personal workspace" if share["org_type"] == "individual" else share["organization_name"],
        "message": share["message"],
        "verbs": verbs,
        "access_ends_at": to_jsonable(min(share["expires_at"], share["trial_ends_at"])),
        "resource": body,
    }


def stored_file(p: Principal, share_uid: str, *, download: bool) -> dict:
    """What to stream: {path | content, media_type, filename, disposition}."""
    share, target = _own_share(p, share_uid)
    verb = "download" if download else "view"
    _decide(p, share, target, verb, audit_allow="EXTERNAL_DOWNLOADED" if download else "EXTERNAL_FILE_VIEWED")
    if share["resource_type"] == "artifact":
        if not download:
            raise ExternalError(404, *NOT_AVAILABLE)
        from Backend.drafting.content import html_to_markdown

        row = fetch_one("SELECT title, content FROM workspace_artifacts WHERE id = %s", [target.id])
        name = "".join(c for c in (row["title"] or "draft") if c.isalnum() or c in " -_").strip() or "draft"
        return {"content": (f"# {row['title']}\n\n" + html_to_markdown(row["content"] or "")).encode("utf-8"),
                "media_type": "text/markdown; charset=utf-8", "filename": f"{name[:80]}.md",
                "disposition": "attachment"}
    row = fetch_one("SELECT storage_path, mime_type, file_name FROM workspace_documents WHERE id = %s", [target.id])
    from Backend.documents.service import stored_file_path

    path = stored_file_path(row.get("storage_path"))
    mime = row.get("mime_type") or "application/octet-stream"
    if path is None:
        raise ExternalError(404, "file_unavailable", "The file is no longer available.")
    if not download and mime not in INLINE_TYPES:
        raise ExternalError(403, "not_permitted", "This file can't be previewed. Ask the sender for download access.")
    return {"path": path, "media_type": mime, "filename": row.get("file_name") or Path(path).name,
            "disposition": "attachment" if download else "inline"}


def comments(p: Principal, share_uid: str) -> list[dict]:
    share, target = _own_share(p, share_uid)
    _decide(p, share, target, "view")
    items = share_comments(int(share["id"]))
    for item in items:
        if item["author_kind"] == "external":
            item["author_name"] = "You"
    return items


def add_comment(p: Principal, share_uid: str, body: str) -> dict:
    share, target = _own_share(p, share_uid)
    _decide(p, share, target, "comment")
    body = (body or "").strip()
    if not 1 <= len(body) <= 5000:
        raise ExternalError(422, "invalid", "A comment needs 1 to 5000 characters.")
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO resource_comments (organization_id, resource_type, resource_id, author_identity_id, "
                    "share_id, body) VALUES (%s, %s, %s, %s, %s, %s) RETURNING comment_uid::text AS uid, created_at",
                    [share["organization_id"], share["resource_type"], share["resource_id"], p.identity_id,
                     share["id"], body])
        row = dict(cur.fetchone())
        _audit(cur, share, "EXTERNAL_COMMENTED", identity_id=p.identity_id,
               action=f"{share['resource_type']}.comment", resource_uid=target.uid)
    return to_jsonable({**row, "body": body, "author_kind": "external", "author_name": "You"})


def settings_cookie_secure() -> bool:
    return bool(get_settings().session_cookie_secure)
