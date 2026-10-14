"""Deleting an account so that it is actually gone.

    preview(user_id)                   -> what would be removed, what would stay, what stands in the way
    request(user_id, password=...)     -> schedule: closed now, restorable until the date
    restore(user_id)                   -> undo it, exactly
    execute(deletion_id)               -> the removal itself, store by store
    execute_due()                      -> run whatever has passed its date (housekeeping)
    erase_now(user_id, reason=...)     -> removal with no waiting, for an account nobody ever confirmed

Closing an account used to set `status = 'deleted'` and revoke its sessions.
The screen said "permanently removes"; the person's matters, documents, drafts,
profile, photo, password hash, sign-in history and every record naming them
were all still there. This module is what the screen describes.

**What belongs to the person, and what does not.** A person's *Personal
workspace* is theirs alone, so everything in it goes: matters, documents,
drafts, sessions, calendar, tasks, notes, annotations, exports, shared links,
the records of the work done there. Work inside a *firm* belongs to the firm —
one member leaving is not a decision to destroy the firm's files — so it
stays, and the membership ends. What stays is listed, not hidden: it is in
`preview` and on the screen before anyone confirms.

**Scheduled, then removed.** Asking closes the account at once (no session
survives, and it cannot be signed in to) and hides its workspace. Nothing is
removed until the grace period ends; until then, signing in offers to restore
it, and restoring undoes exactly what the request did. After the date,
housekeeping runs `execute`, which walks a fixed list of stores and records
what it found at each (`account_deletion_steps`). A run that stops half way
says where and resumes from there; every stop is safe to repeat.

**What is deliberately kept.** The account row itself, emptied: its address is
replaced by a placeholder nobody can sign in with, its name by "Deleted user".
It stays because other records point at it — a firm's matter was created by
someone — and because the audit stream, which cannot be edited by design, has
to keep resolving to *something*. Payment records and the audit stream are
kept; neither holds the person's work. The record of which notices they
accepted is kept, against a row that no longer says who it was.

**What stops it.** Things that would leave something broken or someone
without their data: being the only owner of a firm, a paid subscription that
has not been cancelled, a legal hold on anything in the workspace, being
platform staff. Each is a refusal that says what to do first. A legal hold
placed after the request makes the removal wait, and say so.
"""
from __future__ import annotations

import json
import logging
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from Backend.authz import audit as authz_audit, clock
from Backend.authz.principal import bump_versions, personal_context_id, user_principal
from Backend.config import get_settings
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.messaging import outbox
from Backend.retention import deletion, holds, service as retention

log = logging.getLogger("madhav.account.deletion")

#: The stops, in order. Each is recorded once it is done.
STEPS: tuple[str, ...] = (
    "personal_content", "personal_records", "work_records", "exports", "memberships", "messages",
    "identity", "workspace", "cache",
)

#: Subscription states in which the workspace is still being paid for.
_LIVE_SUBSCRIPTION = ("pending_payment", "active", "renewal_due", "past_due", "grace_period")

DELETED_NAME = "Deleted user"
DELETED_WORKSPACE = "Deleted workspace"


class AccountDeletionError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 409, blockers: list[dict] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.blockers = blockers or []


class _Wait(Exception):
    """A stop that cannot finish yet, and why. Not a failure."""


def tombstone_email(user_uid: str) -> str:
    # `.invalid` is reserved and can never receive mail or be registered.
    return f"deleted-{user_uid}@deleted.invalid"


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_COLUMNS = ("id, deletion_uid::text AS uid, user_id, organization_id, state, reason, purge_after, requests, "
            "waiting_on, error, created_at, updated_at, completed_at")


def open_deletion(user_id: int) -> dict[str, Any] | None:
    row = fetch_one(f"SELECT {_COLUMNS} FROM account_deletions WHERE user_id = %s "
                    "AND state IN ('scheduled', 'failed') ORDER BY id DESC LIMIT 1", [user_id])
    return dict(row) if row else None


def _row(deletion_id: int) -> dict[str, Any] | None:
    row = fetch_one(f"SELECT {_COLUMNS} FROM account_deletions WHERE id = %s", [deletion_id])
    return dict(row) if row else None


def _done(deletion_id: int) -> set[str]:
    return {r["step"] for r in fetch_all(
        "SELECT step FROM account_deletion_steps WHERE deletion_id = %s AND status IN ('succeeded', 'skipped')",
        [deletion_id])}


def started(deletion_id: int) -> bool:
    """Whether anything has been removed under this request. After that there is no restore."""
    return bool(_done(deletion_id))


def restorable(user_id: int) -> dict[str, Any] | None:
    """The scheduled deletion a sign-in may still undo."""
    row = open_deletion(user_id)
    if row is None or row["state"] != "scheduled" or started(int(row["id"])):
        return None
    return row


def describe(deletion_id: int) -> dict[str, Any]:
    row = _row(deletion_id) or {}
    steps = fetch_all("SELECT step, status, detail, finished_at FROM account_deletion_steps "
                      "WHERE deletion_id = %s ORDER BY id", [deletion_id])
    return to_jsonable({
        "deletion_uid": row.get("uid"), "state": row.get("state"), "purge_after": row.get("purge_after"),
        "waiting_on": row.get("waiting_on"), "error": row.get("error"), "completed_at": row.get("completed_at"),
        "steps": [dict(s) for s in steps],
    })


def _user(user_id: int) -> dict[str, Any]:
    row = fetch_one("SELECT id, user_uid::text AS user_uid, email, full_name, status FROM app_users WHERE id = %s",
                    [user_id])
    if row is None:
        raise AccountDeletionError("not_found", "This account no longer exists.", status=404)
    return dict(row)


def _items(org: int, resource_type: str, *, loose_only: bool = False, every: bool = False) -> list[dict[str, Any]]:
    """Items of one kind in a workspace. `every` includes what is already scheduled."""
    table, uid_col = retention.TABLES[resource_type]
    clauses = ["organization_id = %s"]
    clauses.append("retention_state <> 'deleted'" if every else retention.listed())
    if resource_type == "document":
        clauses.append("is_deleted = false")
    if loose_only and resource_type != "matter":
        clauses.append("matter_id IS NULL")
    return [dict(r) for r in fetch_all(
        f"SELECT id, {uid_col}::text AS uid FROM {table} WHERE {' AND '.join(clauses)} ORDER BY id", [org])]


# ---------------------------------------------------------------------------
# What stands in the way, and what would happen
# ---------------------------------------------------------------------------

def blockers(user_id: int) -> list[dict[str, Any]]:
    """Reasons this account cannot be deleted yet, each with what to do first."""
    found: list[dict[str, Any]] = []
    if get_settings().auth_disabled:
        # With sign-in off, "the account" is the built-in development identity
        # and its workspace is whatever the machine has been used for.
        return [{"code": "sign_in_required",
                 "message": "Account deletion is available when sign-in is switched on."}]
    if fetch_one("SELECT 1 AS x FROM platform_staff WHERE user_id = %s", [user_id]):
        found.append({"code": "platform_staff",
                      "message": "This account has platform access. It has to be removed from platform "
                                 "staff before it can be deleted."})
    owned = fetch_all(
        """
        SELECT o.name FROM organization_members m
        JOIN organizations o ON o.id = m.organization_id
        JOIN authz_roles r ON r.id = m.role_id
        WHERE m.user_id = %s AND m.status = 'active' AND r.key = 'owner' AND o.org_type = 'firm'
          AND COALESCE(o.lifecycle_state, 'active') <> 'terminated'
          AND (SELECT count(*) FROM organization_members m2 JOIN authz_roles r2 ON r2.id = m2.role_id
               WHERE m2.organization_id = o.id AND m2.status = 'active' AND r2.key = 'owner') <= 1
        ORDER BY o.name
        """, [user_id])
    for row in owned:
        found.append({"code": "owns_organization", "organization": row["name"],
                      "message": f"You are the only owner of {row['name']}. Transfer ownership to someone else "
                                 "first, so the workspace is not left without one."})
    org = personal_context_id(user_id)
    if org is not None:
        paid = fetch_one(
            "SELECT 1 AS x FROM billing_subscriptions WHERE organization_id = %s AND status = ANY(%s) "
            "AND cancel_at_period_end = false AND ended_at IS NULL", [org, list(_LIVE_SUBSCRIPTION)])
        if paid:
            found.append({"code": "subscription_active",
                          "message": "Your Personal workspace has a subscription that is still running. "
                                     "Cancel it first, so you are not charged for a workspace that is gone."})
        held = fetch_one("SELECT count(*) AS n FROM legal_holds WHERE organization_id = %s AND status = 'active' "
                         "AND (until IS NULL OR until > NOW())", [org])
        if held and int(held["n"]):
            found.append({"code": "legal_hold",
                          "message": "Something in your Personal workspace is under a legal hold and has to be "
                                     "preserved. The hold has to be released before the account can be deleted."})
    return found


def preview(user_id: int) -> dict[str, Any]:
    """What deleting this account would do. Changes nothing."""
    user = _user(user_id)
    org = personal_context_id(user_id)
    counts = {t: len(_items(org, t)) for t in retention.TABLES} if org is not None else {}
    firms = fetch_all(
        """
        SELECT o.name, COALESCE(r.name, m.role) AS role,
               -- Matters there that only open for whoever is assigned, and
               -- that this person is the responsible one for.
               (SELECT count(DISTINCT a.matter_id) FROM matter_assignments a
                 WHERE a.organization_id = o.id AND a.subject_type = 'user' AND a.subject_id = m.user_id
                   AND a.assignment_role = 'responsible' AND a.status = 'active') AS matters_to_reassign
        FROM organization_members m
        JOIN organizations o ON o.id = m.organization_id
        LEFT JOIN authz_roles r ON r.id = m.role_id
        WHERE m.user_id = %s AND o.org_type = 'firm' AND m.status IN ('invited', 'active', 'suspended')
        ORDER BY o.name
        """, [user_id])
    stops = blockers(user_id)
    pending = open_deletion(user_id)
    has_password = bool((fetch_one("SELECT password_hash FROM user_credentials WHERE user_id = %s", [user_id])
                         or {}).get("password_hash"))
    return to_jsonable({
        "available": not stops,
        "blockers": stops,
        "password_required": has_password and not get_settings().auth_disabled,
        "grace_days": retention.grace_days(org) if org is not None else retention.DEFAULT_GRACE_DAYS,
        "email": user["email"],
        "personal": {"matters": counts.get("matter", 0), "documents": counts.get("document", 0),
                     "drafts": counts.get("artifact", 0), "sessions": counts.get("session", 0),
                     "events": counts.get("event", 0)},
        "organizations": [dict(f) for f in firms],
        "scheduled": ({"purge_after": pending["purge_after"], "state": pending["state"]} if pending else None),
    })


# ---------------------------------------------------------------------------
# Requesting — close now, remove later
# ---------------------------------------------------------------------------

def _schedule_personal(user_id: int, org: int, reason: str) -> tuple[list[str], dict[str, int]]:
    """Schedule everything in the Personal workspace. Returns the requests made and what they cover.

    Through the same door Delete uses (`deletion.request`), as the person, so
    each item is authorized, audited and hidden exactly as if they had deleted
    it themselves. An item already scheduled is left as it is: restoring the
    account must not bring back something deleted on purpose beforehand.
    """
    p = user_principal(user_id, org)
    made: list[str] = []
    counts: dict[str, int] = {}
    try:
        for resource_type in ("matter", *deletion.CHILDREN):
            for item in _items(org, resource_type, loose_only=True):
                outcome = deletion.request(p, resource_type, item["uid"], reason=reason)
                if outcome.get("already"):
                    continue
                made.append(str(outcome["request_uid"]))
                counts[resource_type] = counts.get(resource_type, 0) + 1
                for child_type, n in (outcome.get("items") or {}).items():
                    counts[child_type] = counts.get(child_type, 0) + int(n)
    except Exception:
        _unschedule(user_id, org, made, reason="account deletion did not go ahead")
        raise
    return made, counts


def _unschedule(user_id: int, org: int, request_uids: list[str], *, reason: str) -> int:
    """Restore the items these requests scheduled, and only those."""
    if not request_uids:
        return 0
    p = user_principal(user_id, org)
    restored = 0
    rows = fetch_all("SELECT resource_type, resource_uid, state FROM deletion_requests "
                     "WHERE request_uid::text = ANY(%s) ORDER BY id", [request_uids])
    for row in rows:
        if row["state"] in ("completed", "cancelled"):
            continue
        try:
            retention.schedule(p, row["resource_type"], row["resource_uid"], state="active", reason=reason)
            restored += 1
        except Exception as exc:  # noqa: BLE001  (one item must not stop the rest coming back)
            log.warning("could not restore %s during account restore: %s", row["resource_type"],
                        type(exc).__name__)
    return restored


def _open(cur, *, user_id: int, org: int | None, reason: str, purge_after, requests: list[str]) -> dict[str, Any]:
    cur.execute(
        "INSERT INTO account_deletions (user_id, organization_id, reason, purge_after, requests) "
        "VALUES (%s, %s, %s, %s, %s::jsonb) RETURNING id, deletion_uid::text AS uid",
        [user_id, org, reason or "", purge_after, json.dumps(requests)])
    return dict(cur.fetchone())


def _close_account(cur, user_id: int) -> int:
    cur.execute("UPDATE app_users SET status = 'deleted', updated_at = NOW() WHERE id = %s", [user_id])
    cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL "
                "RETURNING id", [user_id])
    return len(cur.fetchall())


def request(user_id: int, *, password: str | None = None, reason: str = "") -> dict[str, Any]:
    """Schedule the account for deletion. It is closed at once and removed after the grace period."""
    from Backend.auth import credentials

    user = _user(user_id)
    stops = blockers(user_id)
    if stops:
        raise AccountDeletionError(stops[0]["code"], stops[0]["message"], blockers=stops)
    row = credentials.get_credentials(user_id)
    if row and row.get("password_hash"):
        # Asked again here: a session left open on a shared machine should not
        # be enough to destroy an account.
        if not password or not credentials.verify_password(password, row["password_hash"]):
            raise AccountDeletionError("password_incorrect", "That password is not right.", status=403)
    existing = open_deletion(user_id)
    if existing is not None:
        return {"scheduled": True, "already": True, **describe(int(existing["id"]))}

    org = personal_context_id(user_id)
    purge_after = clock.now() + timedelta(days=retention.grace_days(org) if org is not None
                                          else retention.DEFAULT_GRACE_DAYS)
    actor = user_principal(user_id, org) if org is not None else None
    made, counts = _schedule_personal(user_id, org, reason or "account deleted") if org is not None else ([], {})
    try:
        with db_cursor(commit=True) as cur:
            opened = _open(cur, user_id=user_id, org=org, reason=reason, purge_after=purge_after, requests=made)
            sessions = _close_account(cur, user_id)
            authz_audit.change(cur, actor, "ACCOUNT_DELETION_REQUESTED", organization_id=org,
                               resource_type="account", resource_id=user["user_uid"], action="account.delete",
                               target_user_id=user_id, reason=reason or None,
                               new={"purge_after": purge_after.isoformat(), "items": counts,
                                    "sessions_revoked": sessions, "request": opened["uid"]})
            outbox.queue(
                cur, organization_id=org, recipient=user["email"], kind="security_notice",
                subject="Your Madhav.ai account is scheduled for deletion",
                body=(f"Your Madhav.ai account was closed and is scheduled to be deleted after "
                      f"{purge_after:%d %B %Y}.\n\nTo keep it, sign in before then and choose to restore it. "
                      "After that date it is removed and cannot be brought back.\n\nIf you did not ask for "
                      "this, sign in now to restore the account, then change your password."))
            bump_versions(cur, f"user:{user_id}", *([f"org:{org}"] if org is not None else []))
    except Exception:
        # The account was not closed, so its workspace must not stay hidden.
        if org is not None:
            _unschedule(user_id, org, made, reason="account deletion did not go ahead")
        raise
    outbox.try_deliver()
    log.info("account deletion scheduled for user %s", user["user_uid"])
    return to_jsonable({"scheduled": True, "deletion_uid": opened["uid"], "purge_after": purge_after,
                        "items": counts, "sessions_revoked": sessions,
                        "note": "The account is closed now. Sign in before the date shown to restore it. "
                                "After that it is removed, with everything in your Personal workspace."})


def restore(user_id: int) -> dict[str, Any]:
    """Undo a scheduled deletion: the account, and exactly the items it scheduled."""
    row = open_deletion(user_id)
    if row is None or row["state"] != "scheduled":
        raise AccountDeletionError("not_scheduled", "This account is not scheduled for deletion.")
    if started(int(row["id"])):
        raise AccountDeletionError("started", "Removal has already started. It can no longer be restored.")
    user = _user(user_id)
    org = row.get("organization_id")
    with db_cursor(commit=True) as cur:
        # Active first: the items are restored as the person, and the engine
        # refuses everything to a closed account.
        cur.execute("UPDATE app_users SET status = 'active', updated_at = NOW() WHERE id = %s", [user_id])
        bump_versions(cur, f"user:{user_id}", *([f"org:{org}"] if org is not None else []))
    restored = _unschedule(user_id, int(org), list(row.get("requests") or []),
                           reason="account restored") if org is not None else 0
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE account_deletions SET state = 'cancelled', updated_at = NOW(), completed_at = NOW() "
                    "WHERE id = %s", [row["id"]])
        authz_audit.change(cur, user_principal(user_id, int(org)) if org is not None else None,
                           "ACCOUNT_DELETION_CANCELLED", organization_id=org, resource_type="account",
                           resource_id=user["user_uid"], action="account.restore", target_user_id=user_id,
                           new={"items_restored": restored, "request": row["uid"]})
        if org is not None:
            bump_versions(cur, f"org:{org}")
    log.info("account deletion cancelled for user %s", user["user_uid"])
    return {"restored": True, "items_restored": restored}


# ---------------------------------------------------------------------------
# The stops
# ---------------------------------------------------------------------------

def _personal_content(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Every matter, document, draft, session and calendar entry in the Personal workspace.

    Removed by the deletion walk (`retention/deletion.py`), which is what
    reaches the copies: extracted text, chunks, earlier versions, comments,
    shared links, notifications and the job records that still hold the text.
    """
    org = row.get("organization_id")
    if org is None:
        return {"skipped": "no Personal workspace"}
    org = int(org)
    now = clock.now()
    # Anything not yet scheduled: an account closed before this existed, or an
    # item that was restored on its own since.
    forced = 0
    for resource_type in ("matter", *deletion.CHILDREN):
        for item in _items(org, resource_type, loose_only=True, every=True):
            if deletion.open_request(resource_type, int(item["id"])) is not None:
                continue
            if holds.blocks(resource_type, int(item["id"]),
                            matter_id=int(item["id"]) if resource_type == "matter" else None) is not None:
                continue            # left visible and intact; the removal waits for it, below
            with db_cursor(commit=True) as cur:
                retention._write_state(cur, org, resource_type, int(item["id"]), "marked_for_deletion",
                                       reason="account deleted", purge_after=now, actor=None)
            deletion.ensure_request(resource_type, int(item["id"]), item["uid"], org,
                                    reason="account deleted", actor=None, purge_after=now)
            forced += 1
    removed: dict[str, int] = {}
    # Twice: a request that was waiting on a hold which has since been released
    # goes back to "queued" on the first visit, and is removed on the second.
    for _round in range(2):
        roots = fetch_all("SELECT id, resource_type FROM deletion_requests WHERE organization_id = %s "
                          "AND parent_id IS NULL AND state NOT IN ('completed', 'cancelled') ORDER BY id", [org])
        for root in roots:
            outcome = deletion.execute(int(root["id"]), reason="account deleted", force_after=True)
            if outcome["state"] == "completed":
                removed[root["resource_type"]] = removed.get(root["resource_type"], 0) + 1
    left = fetch_all("SELECT state, count(*) AS n FROM deletion_requests WHERE organization_id = %s "
                     "AND state NOT IN ('completed', 'cancelled') GROUP BY state", [org])
    waiting = {r["state"]: int(r["n"]) for r in left}
    remaining = sum(len(_items(org, t, every=True)) for t in retention.TABLES)
    if waiting or remaining:
        held = fetch_one("SELECT count(*) AS n FROM legal_holds WHERE organization_id = %s AND status = 'active' "
                         "AND (until IS NULL OR until > %s)", [org, now])
        if waiting.get("legal_hold") or int((held or {}).get("n") or 0):
            raise _Wait("A legal hold covers something in the Personal workspace. Nothing more is removed "
                        "until it is released.")
        raise RuntimeError(f"{remaining} item(s) in the workspace could not be removed")
    return {"removed": removed, "scheduled_here": forced}


def _personal_records(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """What the person kept that is not attached to a matter."""
    org, uid = row.get("organization_id"), int(row["user_id"])
    out: dict[str, Any] = {}
    with db_cursor(commit=True) as cur:
        for name, sql, params in (
            ("practice_items", "DELETE FROM workspace_practice_items WHERE organization_id = %s", [org]),
            ("annotations", "DELETE FROM case_annotations WHERE organization_id = %s", [org]),
            ("notifications", "DELETE FROM notifications WHERE organization_id = %s OR user_id = %s", [org, uid]),
            ("notification_reads", "DELETE FROM notification_reads WHERE user_id = %s", [uid]),
            ("research_events", "DELETE FROM research_load_events WHERE organization_id = %s OR user_id = %s",
             [org, uid]),
            ("search_events", "DELETE FROM search_learning_events WHERE organization_id = %s OR user_id = %s",
             [org, uid]),
        ):
            cur.execute(sql + " RETURNING 1", params)
            out[name] = len(cur.fetchall())
    out.update(_private_history(uid, org))
    return out


def _private_history(uid: int, personal_org: int | None) -> dict[str, int]:
    """The person's own history kept inside other workspaces.

    A session outside any matter is private to whoever made it, whichever
    workspace it was made in: the searches someone ran and the judgments they
    opened while working in a firm are readable by them alone. Those are not
    the firm's work, and once the account is gone nobody could see them or
    remove them. They go through the same deletion walk as everything else, so
    a session a firm has placed under a legal hold is left exactly as it is.
    (A session *inside* a matter belongs to that matter and stays with it.)

    The same holds for a file the person attached to a Study Mode question: it
    is theirs alone (`authz/resources.py`), in whichever workspace they attached
    it, so it goes with them and by the same walk. A document they uploaded to
    the firm in any other way is the firm's, and stays.
    """
    sessions = fetch_all(
        "SELECT id, session_uid::text AS uid, organization_id FROM workspace_sessions "
        "WHERE user_id = %s AND matter_id IS NULL AND organization_id IS DISTINCT FROM %s "
        "AND retention_state <> 'deleted' ORDER BY id", [uid, personal_org])
    from Backend.documents.service import study_files_of

    files = study_files_of(uid, except_organization=personal_org)
    history, history_held = _remove_private("session", sessions)
    study_files, study_files_held = _remove_private("document", files)
    return {"history_elsewhere": history, "history_held": history_held,
            "study_files_elsewhere": study_files, "study_files_held": study_files_held}


def _remove_private(resource_type: str, rows: list[dict[str, Any]]) -> tuple[int, int]:
    """Purge, now, each private item of one kind. Returns (removed, left under a legal hold)."""
    now = clock.now()
    removed = held = 0
    for item in rows:
        rid, org = int(item["id"]), int(item["organization_id"])
        if holds.blocks(resource_type, rid, matter_id=None) is not None:
            held += 1
            continue
        if deletion.open_request(resource_type, rid) is None:
            with db_cursor(commit=True) as cur:
                retention._write_state(cur, org, resource_type, rid, "marked_for_deletion",
                                       reason="account deleted", purge_after=now, actor=None)
            deletion.ensure_request(resource_type, rid, item["uid"], org, reason="account deleted", actor=None,
                                    purge_after=now)
        request = fetch_one("SELECT id FROM deletion_requests WHERE resource_type = %s AND resource_id = %s "
                            "AND state NOT IN ('completed', 'cancelled') ORDER BY id DESC LIMIT 1",
                            [resource_type, rid])
        if request and deletion.execute(int(request["id"]), reason="account deleted",
                                        force_after=True)["state"] == "completed":
            removed += 1
    return removed, held


def _work_records(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """What each finished job was asked and what it produced."""
    if row.get("organization_id") is None:
        return {"skipped": "no Personal workspace"}
    from Backend.orchestration import maintenance

    return maintenance.prune_job_records(0, organization_id=int(row["organization_id"]))


def _exports(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    org = row.get("organization_id")
    if org is None:
        return {"skipped": "no Personal workspace"}
    files = 0
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM export_jobs WHERE organization_id = %s RETURNING file_path", [org])
        rows = cur.fetchall()
    for r in rows:
        if r.get("file_path"):
            try:
                Path(r["file_path"]).unlink(missing_ok=True)
                files += 1
            except OSError:
                pass
    shutil.rmtree(get_settings().storage_path / "exports" / str(org), ignore_errors=True)
    return {"exports": len(rows), "files": files}


def _memberships(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Leave every firm. The firm's work stays the firm's."""
    uid = int(row["user_id"])
    firms = fetch_all(
        "SELECT m.organization_id FROM organization_members m JOIN organizations o ON o.id = m.organization_id "
        "WHERE m.user_id = %s AND o.org_type = 'firm' AND m.status <> 'departed'", [uid])
    out = {"organizations_left": 0, "assignments_ended": 0, "grants_revoked": 0, "invitations": 0}
    with db_cursor(commit=True) as cur:
        for firm in firms:
            org = int(firm["organization_id"])
            cur.execute("UPDATE organization_members SET status = 'departed', seat_status = 'inactive', "
                        "removed_at = NOW(), updated_at = NOW() WHERE organization_id = %s AND user_id = %s",
                        [org, uid])
            cur.execute("UPDATE matter_assignments SET status = 'completed', ended_at = NOW() "
                        "WHERE organization_id = %s AND subject_type = 'user' AND subject_id = %s "
                        "AND status IN ('proposed', 'active', 'suspended') RETURNING matter_id, assignment_role",
                        [org, uid])
            ended = [dict(r) for r in cur.fetchall()]
            out["assignments_ended"] += len(ended)
            # A firm's matter is opened by whoever is assigned to it. One they
            # were responsible for now has nobody, until an administrator names
            # someone: the firm is told how many, so none is quietly orphaned.
            orphaned = len({r["matter_id"] for r in ended if r["assignment_role"] == "responsible"})
            out["matters_to_reassign"] = out.get("matters_to_reassign", 0) + orphaned
            from Backend.notifications.security import notify_security

            notify_security(cur, "member_account_deleted", organization_id=org, link="/settings/access",
                            detail=f"{orphaned} to reassign" if orphaned else None)
            cur.execute("UPDATE authz_grants SET revoked_at = NOW() WHERE organization_id = %s "
                        "AND subject_type = 'user' AND subject_id = %s AND revoked_at IS NULL RETURNING id",
                        [org, uid])
            out["grants_revoked"] += len(cur.fetchall())
            cur.execute("DELETE FROM team_members WHERE organization_id = %s AND user_id = %s", [org, uid])
            authz_audit.change(cur, None, "MEMBER_OFFBOARDED", organization_id=org, resource_type="membership",
                               resource_id=user["user_uid"], action="member.offboard", target_user_id=uid,
                               new={"status": "departed"}, reason="account deleted")
            bump_versions(cur, f"org:{org}")
            out["organizations_left"] += 1
        # Invitations still addressed to them, in any workspace.
        cur.execute("DELETE FROM org_invitations WHERE lower(email) = lower(%s) RETURNING id", [user["email"]])
        out["invitations"] = len(cur.fetchall())
    return out


def _messages(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Mail queued or sent to them, and the links their workspace shared."""
    org = row.get("organization_id")
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM outbound_messages WHERE lower(recipient) = lower(%s) OR organization_id = %s "
                    "RETURNING id", [user["email"], org])
        mail = len(cur.fetchall())
        cur.execute("DELETE FROM resource_shares WHERE organization_id = %s RETURNING id", [org])
        shares = len(cur.fetchall())
    return {"messages": mail, "shared_links": shares}


def _identity(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Who they were: how they signed in, what they called themselves, their photo."""
    uid = int(row["user_id"])
    org = row.get("organization_id")
    out: dict[str, Any] = {}
    avatar = (fetch_one("SELECT avatar_path FROM user_profiles WHERE user_id = %s", [uid]) or {}).get("avatar_path")
    with db_cursor(commit=True) as cur:
        for name, table in (("credentials", "user_credentials"), ("sessions", "auth_sessions"),
                            ("profile", "user_profiles"), ("preferences", "user_preferences"),
                            ("email_verifications", "email_verifications")):
            cur.execute(f"DELETE FROM {table} WHERE user_id = %s RETURNING 1", [uid])
            out[name] = len(cur.fetchall())
        cur.execute("UPDATE billing_customers SET email = NULL WHERE organization_id = %s AND email IS NOT NULL "
                    "RETURNING id", [org])
        out["billing_contact_cleared"] = len(cur.fetchall())
        placeholder = tombstone_email(user["user_uid"])
        cur.execute(
            "UPDATE app_users SET email = %s, full_name = %s, phone = NULL, auth_provider_uid = %s, "
            "status = 'deleted', metadata = jsonb_build_object('erased', true), updated_at = NOW() WHERE id = %s",
            [placeholder, DELETED_NAME, placeholder, uid])
        cur.execute("SELECT count(*) AS n FROM policy_acceptances WHERE user_id = %s", [uid])
        out["kept"] = {"notice_acceptances": int(cur.fetchone()["n"]),
                       "why": "the record that a notice version was accepted, now against an unnamed account"}
    if avatar:
        try:
            Path(avatar).unlink(missing_ok=True)
            out["photo"] = 1
        except OSError:
            out["photo"] = 0
    out["address_released"] = True
    return out


def _workspace(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """The Personal workspace itself: unnamed, closed for good, its files gone."""
    org = row.get("organization_id")
    if org is None:
        return {"skipped": "no Personal workspace"}
    org = int(org)
    from Backend.authz import lifecycle

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE organizations SET name = %s, slug = 'deleted-' || org_uid::text, "
                    "metadata = '{}'::jsonb, retention_state = 'deleted', retention_purge_after = NULL, "
                    "updated_at = NOW() WHERE id = %s", [DELETED_WORKSPACE, org])
        try:
            lifecycle.transition(cur, org, "terminated", reason="account deleted")
        except lifecycle.LifecycleError:
            pass                    # already at the end of its lifecycle
    shutil.rmtree(get_settings().storage_path / "uploads" / str(org), ignore_errors=True)
    return {"workspace_closed": True}


def _cache(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    scopes = [f"user:{int(row['user_id'])}"]
    if row.get("organization_id") is not None:
        scopes.append(f"org:{int(row['organization_id'])}")
    with db_cursor(commit=True) as cur:
        bump_versions(cur, *scopes)
    return {"versions_bumped": True}


_HANDLERS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "personal_content": _personal_content, "personal_records": _personal_records,
    "work_records": _work_records, "exports": _exports, "memberships": _memberships, "messages": _messages,
    "identity": _identity, "workspace": _workspace, "cache": _cache,
}


def _record(deletion_id: int, step: str, status: str, detail: dict[str, Any]) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO account_deletion_steps (deletion_id, step, status, detail) VALUES (%s, %s, %s, %s::jsonb) "
            "ON CONFLICT (deletion_id, step) DO UPDATE SET status = EXCLUDED.status, detail = EXCLUDED.detail, "
            "finished_at = NOW()", [deletion_id, step, status, json.dumps(to_jsonable(detail), default=str)])


def _set(deletion_id: int, *, state: str | None = None, waiting_on: str | None = None,
         error: str | None = None, done: bool = False) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE account_deletions SET state = COALESCE(%s, state), waiting_on = %s, error = %s, "
            "updated_at = NOW(), completed_at = CASE WHEN %s THEN NOW() ELSE completed_at END WHERE id = %s",
            [state, waiting_on, error, done, deletion_id])


def execute(deletion_id: int, *, force: bool = False) -> dict[str, Any]:
    """Remove the account: every stop, in order, each recorded.

    Raises nothing for an early date or a legal hold — those are states the
    caller reads — so a sweep over many accounts cannot be stopped by one.
    """
    row = _row(deletion_id)
    if row is None:
        raise AccountDeletionError("not_found", "Not found.", status=404)
    if row["state"] not in ("scheduled", "failed"):
        return describe(deletion_id)
    if row["purge_after"] > clock.now() and not force:
        return describe(deletion_id)
    user = _user(int(row["user_id"]))
    done = _done(deletion_id)
    if "started" not in done:
        # Written before the first stop: from here something may be gone, so
        # this is what `started()` reads, and what closes the door on restore.
        _record(deletion_id, "started", "succeeded", {})
    for step in STEPS:
        if step in done:
            continue
        try:
            detail = _HANDLERS[step](row, user)
        except _Wait as wait:
            _set(deletion_id, state="scheduled", waiting_on=str(wait))
            return describe(deletion_id)
        except Exception as exc:
            log.error("account deletion %s stopped at %s: %s: %s", row["uid"], step, type(exc).__name__, exc,
                      exc_info=exc)
            _record(deletion_id, step, "failed", {"error": type(exc).__name__})
            _set(deletion_id, state="failed", error=f"stopped at {step}")
            return describe(deletion_id)
        _record(deletion_id, step, "skipped" if "skipped" in detail else "succeeded", detail)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE account_deletions SET state = 'completed', waiting_on = NULL, error = NULL, "
                    "updated_at = NOW(), completed_at = NOW() WHERE id = %s", [deletion_id])
        authz_audit.change(cur, None, "ACCOUNT_DELETION_COMPLETED", organization_id=row.get("organization_id"),
                           resource_type="account", resource_id=user["user_uid"], action="account.delete",
                           target_user_id=int(row["user_id"]),
                           new={"request": row["uid"], "steps": list(STEPS)})
    log.info("account deletion %s completed", row["uid"])
    return describe(deletion_id)


def execute_due(*, limit: int = 50) -> dict[str, Any]:
    """Housekeeping: remove every account whose date has passed."""
    rows = fetch_all("SELECT id FROM account_deletions WHERE state IN ('scheduled', 'failed') "
                     "AND purge_after <= %s ORDER BY purge_after, id LIMIT %s", [clock.now(), limit])
    completed = waiting = failed = 0
    for r in rows:
        try:
            outcome = execute(int(r["id"]))
        except Exception as exc:  # noqa: BLE001  (one account must not stop the sweep)
            log.error("account deletion %s failed: %s", r["id"], type(exc).__name__)
            failed += 1
            continue
        if outcome["state"] == "completed":
            completed += 1
        elif outcome["state"] == "failed":
            failed += 1
        else:
            waiting += 1
    return {"examined": len(rows), "completed": completed, "waiting": waiting, "failed": failed}


def erase_now(user_id: int, *, reason: str) -> dict[str, Any]:
    """Remove an account with no grace period.

    For an account that has no claim to one: an address registered and never
    confirmed, or an account closed before closing meant deleting. Not offered
    to a person about their own live account — that is `request`.
    """
    user = _user(user_id)
    existing = open_deletion(user_id)
    if existing is None:
        org = personal_context_id(user_id)
        made: list[str] = []
        if org is not None and user["status"] == "active":
            try:
                made, _counts = _schedule_personal(user_id, org, reason)
            except Exception as exc:  # noqa: BLE001  (the walk below schedules whatever this could not)
                log.debug("pre-scheduling skipped: %s", type(exc).__name__)
        with db_cursor(commit=True) as cur:
            opened = _open(cur, user_id=user_id, org=org, reason=reason, purge_after=clock.now(), requests=made)
            _close_account(cur, user_id)
            authz_audit.change(cur, None, "ACCOUNT_DELETION_REQUESTED", organization_id=org,
                               resource_type="account", resource_id=user["user_uid"], action="account.delete",
                               target_user_id=user_id, reason=reason, new={"immediate": True,
                                                                           "request": opened["uid"]})
            bump_versions(cur, f"user:{user_id}", *([f"org:{org}"] if org is not None else []))
        deletion_id = int(opened["id"])
    else:
        deletion_id = int(existing["id"])
    return execute(deletion_id, force=True)
