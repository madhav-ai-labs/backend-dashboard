"""Somebody asked for help, and what was done about it.

    cases.open(actor, subject=…, organization_uid=…, priority="high")
    cases.update(actor, uid, status="waiting_on_customer", incident=…)
    cases.note(actor, uid, "Reproduced on the staging corpus.")
    cases.resolve(actor, uid, summary=…)

## A case is not a way into a workspace

This is the design decision in the file. If helping somebody needs looking at
their own records, that is a **support grant**: scoped to one organization and
optionally one matter, time-limited, approved by a second person, every read
logged and the customer told. `support_grant_uid` links the case to that grant,
so the case records that such access was needed and when — without being the
access.

`subject` and the notes are staff-authored operational text. Nothing in this
repository copies a matter title, a document name or a client into them, and
`operations/` cannot read a tenant table at all. A person can of course type
whatever they like into a free-text field, and that is worth saying plainly
rather than implying the column is somehow safe: the guarantee is that the
system never puts customer content there, not that a human cannot.

## Several cases, one problem

`incident_id` links a case to the incident it turned out to be about, so
"fourteen people reported this" is a query rather than a memory. Resolving the
incident does not resolve the cases and closing the incident does not erase
them — the link is `ON DELETE SET NULL`, because the case is the customer's
report and the incident is our explanation of it.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.db import fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.operations import OperationsError

log = logging.getLogger(__name__)

STATUSES = ("open", "waiting_on_customer", "waiting_on_us", "resolved", "closed")
PRIORITIES = ("low", "normal", "high", "urgent")
ENDED = ("resolved", "closed")


def available() -> bool:
    return table_exists("support_cases")


def reference(row: dict[str, Any]) -> str:
    created = row.get("created_at")
    year = created.year if created is not None else 0
    return f"CASE-{year}-{int(row['id']):05d}"


def _require_tables(actor=None, capability: str | None = None) -> None:
    """Refuse on permission before saying anything about the deployment.

    The capability goes first deliberately: a 501 naming an unapplied schema
    file is information about this deployment, and somebody with no permission
    to act should not be told it. `sensitive.perform` applies the same order
    internally; this keeps it when a handler has to answer before reaching it.
    """
    if actor is not None and capability:
        sensitive.gate(actor, capability)
    if not available():
        raise OperationsError(
            "not_configured",
            "Support cases need schema/platform_operations.sql, which is not applied on this "
            "deployment.", status=501)


def _row(uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT id, case_uid::text AS uid, organization_id, subject, status, priority, "
        "owner_user_id, incident_id, created_at FROM support_cases WHERE case_uid::text = %s",
        [uid])
    if row is None:
        raise OperationsError("not_found", "No such case.", status=404)
    return row


def _org(organization_uid: str | None) -> dict[str, Any] | None:
    if not organization_uid:
        return None
    row = fetch_one("SELECT id, name FROM organizations WHERE org_uid::text = %s",
                    [organization_uid])
    if row is None:
        raise OperationsError("not_found", "No such organization.", status=404)
    return row


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def open(actor: Principal, *, subject: str, organization_uid: str | None = None,  # noqa: A001
         reporter_email: str | None = None, priority: str = "normal",
         note_text: str | None = None, take_ownership: bool = True) -> dict[str, Any]:
    """Record that somebody asked for help."""
    _require_tables(actor, "platform.cases.manage")
    subject = (subject or "").strip()
    if len(subject) < 8:
        raise OperationsError("invalid", "Give the case a subject somebody else would recognise.")
    if priority not in PRIORITIES:
        raise OperationsError("invalid", f"Priority is one of {', '.join(PRIORITIES)}.")
    org = _org(organization_uid)
    reporter_email = (reporter_email or "").strip().lower() or None
    if org is None and not reporter_email:
        raise OperationsError(
            "invalid",
            "A case is about somebody: name the organization, or the address it came from.")

    with sensitive.perform(actor, "platform.cases.manage", action="cases.open",
                           payload={"subject": subject[:120],
                                    "organization_uid": organization_uid or ""},
                           reason=f"Case opened: {subject}"[:200],
                           impact="Records a request for help. Grants no access to anything.",
                           organization_id=int(org["id"]) if org else None,
                           target_type="support_case", target_id=subject[:60]) as cur:
        cur.execute(
            """
            INSERT INTO support_cases (organization_id, reporter_email, subject, priority,
                                       owner_user_id, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, case_uid::text AS uid, created_at
            """,
            [org["id"] if org else None, reporter_email, subject, priority,
             actor.user_id if take_ownership else None, actor.user_id])
        row = cur.fetchone()
        _note(cur, int(row["id"]), "opened", actor.user_id, note_text or subject)
        authz_audit.change(cur, actor, "PLATFORM_CASE_OPENED",
                           organization_id=int(org["id"]) if org else _platform_org(),
                           resource_type="support_case", resource_id=row["uid"],
                           action="platform.cases.manage",
                           new={"priority": priority, "organization": (org or {}).get("name")})
    return {"uid": row["uid"], "reference": reference({**row, "id": row["id"]}),
            "status": "open", "priority": priority}


def update(actor: Principal, uid: str, *, status: str | None = None, priority: str | None = None,
           owner: str | None = None, incident: str | None = None,
           support_grant_uid: str | None = None) -> dict[str, Any]:
    """Move a case on, or tie it to the incident it turned out to be about."""
    _require_tables(actor, "platform.cases.manage")
    case = _row(uid)
    if case["status"] in ENDED and status not in (None, "open"):
        raise OperationsError("conflict", f"That case is {case['status']}. Reopen it first.",
                              status=409)
    if status is not None and status not in ("open", "waiting_on_customer", "waiting_on_us"):
        raise OperationsError(
            "invalid",
            "Status is open, waiting_on_customer or waiting_on_us. Resolving is its own action, "
            "because it needs a summary.")
    if priority is not None and priority not in PRIORITIES:
        raise OperationsError("invalid", f"Priority is one of {', '.join(PRIORITIES)}.")

    owner_id = None
    if owner is not None:
        found = fetch_one("SELECT id FROM app_users WHERE user_uid::text = %s", [owner])
        if found is None:
            raise OperationsError("not_found", "No such account to own it.", status=404)
        owner_id = int(found["id"])
    incident_id = None
    if incident is not None:
        found = fetch_one("SELECT id FROM incidents WHERE incident_uid::text = %s", [incident])
        if found is None:
            raise OperationsError("not_found", "No such incident.", status=404)
        incident_id = int(found["id"])

    with sensitive.perform(actor, "platform.cases.manage", action="cases.update",
                           payload={"case_uid": uid}, reason="Case updated.",
                           impact="Records where the case stands. Grants no access to anything.",
                           organization_id=case["organization_id"],
                           target_type="support_case", target_id=uid) as cur:
        cur.execute(
            """
            UPDATE support_cases
               SET status = COALESCE(%s, status),
                   priority = COALESCE(%s, priority),
                   owner_user_id = CASE WHEN %s::bigint IS NULL THEN owner_user_id ELSE %s END,
                   incident_id = CASE WHEN %s::bigint IS NULL THEN incident_id ELSE %s END,
                   support_grant_uid = COALESCE(%s::uuid, support_grant_uid),
                   resolved_at = CASE WHEN %s = 'open' THEN NULL ELSE resolved_at END,
                   updated_at = NOW()
             WHERE case_uid::text = %s
            RETURNING id, status, priority
            """,
            [status, priority, owner_id, owner_id, incident_id, incident_id,
             support_grant_uid, status, uid])
        row = cur.fetchone()
        for field, was, now in (("status", case["status"], status),
                                ("priority", case["priority"], priority)):
            if now is not None and now != was:
                _note(cur, int(row["id"]), f"{field}_changed", actor.user_id, f"{was} -> {now}")
        if incident_id is not None and incident_id != case["incident_id"]:
            _note(cur, int(row["id"]), "linked_to_incident", actor.user_id, incident)
        if support_grant_uid:
            # Recorded as its own line: that somebody needed to look inside the
            # workspace is a fact a later reader should not have to infer.
            _note(cur, int(row["id"]), "support_access_used", actor.user_id, support_grant_uid)
        if owner_id is not None and owner_id != case["owner_user_id"]:
            _note(cur, int(row["id"]), "owner_changed", actor.user_id, None)
        authz_audit.change(cur, actor, "PLATFORM_CASE_UPDATED",
                           organization_id=case["organization_id"] or _platform_org(),
                           resource_type="support_case", resource_id=uid,
                           action="platform.cases.manage",
                           previous={"status": case["status"], "priority": case["priority"]},
                           new={"status": row["status"], "priority": row["priority"]})
    return detail(uid) or {}


def note(actor: Principal, uid: str, *, text: str) -> dict[str, Any]:
    _require_tables(actor, "platform.cases.manage")
    case = _row(uid)
    text = (text or "").strip()
    if len(text) < 3:
        raise OperationsError("invalid", "Write something.")
    with sensitive.perform(actor, "platform.cases.manage", action="cases.note",
                           payload={"case_uid": uid}, reason="Note added to the case.",
                           impact="Adds a note to the case. Grants no access to anything.",
                           organization_id=case["organization_id"],
                           target_type="support_case", target_id=uid) as cur:
        _note(cur, int(case["id"]), "note", actor.user_id, text[:4000])
    return {"uid": uid, "added": True}


def resolve(actor: Principal, uid: str, *, summary: str, close: bool = False) -> dict[str, Any]:
    """Finish with a case. `close` is for one that needs no answer — a
    duplicate, or somebody who stopped replying — so the two are told apart in
    the record rather than both reading as solved."""
    _require_tables(actor, "platform.cases.manage")
    case = _row(uid)
    if case["status"] in ENDED:
        raise OperationsError("conflict", f"That case is already {case['status']}.", status=409)
    summary = (summary or "").strip()
    if len(summary) < 10:
        raise OperationsError("invalid", "Say how it ended, in at least 10 characters.")
    target = "closed" if close else "resolved"

    with sensitive.perform(actor, "platform.cases.manage", action="cases.resolve",
                           payload={"case_uid": uid, "status": target},
                           reason=summary[:200],
                           impact="Marks the case finished. Grants no access to anything.",
                           organization_id=case["organization_id"],
                           target_type="support_case", target_id=uid) as cur:
        cur.execute(
            "UPDATE support_cases SET status = %s, resolved_at = NOW(), updated_at = NOW() "
            "WHERE case_uid::text = %s AND status NOT IN ('resolved', 'closed') RETURNING id",
            [target, uid])
        row = cur.fetchone()
        if row is None:
            raise OperationsError("conflict", "That case was finished by somebody else first.",
                                  status=409)
        _note(cur, int(row["id"]), target, actor.user_id, summary[:2000])
        authz_audit.change(cur, actor, "PLATFORM_CASE_RESOLVED",
                           organization_id=case["organization_id"] or _platform_org(),
                           resource_type="support_case", resource_id=uid,
                           action="platform.cases.manage", reason=summary,
                           previous={"status": case["status"]}, new={"status": target})
    return detail(uid) or {}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, open_only: bool = False, priority: str | None = None,
            organization_uid: str | None = None, incident: str | None = None,
            limit: int = 50) -> list[dict[str, Any]]:
    if not available():
        return []
    rows = fetch_all(
        """
        SELECT c.id, c.case_uid::text AS uid, c.subject, c.status, c.priority, c.created_at,
               c.resolved_at, c.support_grant_uid::text AS support_grant_uid,
               o.name AS organization, o.org_uid::text AS organization_uid,
               u.email AS owner, i.incident_uid::text AS incident_uid, i.title AS incident
          FROM support_cases c
          LEFT JOIN organizations o ON o.id = c.organization_id
          LEFT JOIN app_users u ON u.id = c.owner_user_id
          LEFT JOIN incidents i ON i.id = c.incident_id
         WHERE (NOT %s OR c.status NOT IN ('resolved', 'closed'))
           AND (%s::text IS NULL OR c.priority = %s)
           AND (%s::text IS NULL OR o.org_uid::text = %s)
           AND (%s::text IS NULL OR i.incident_uid::text = %s)
         ORDER BY (c.status NOT IN ('resolved', 'closed')) DESC,
                  CASE c.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1
                                  WHEN 'normal' THEN 2 ELSE 3 END,
                  c.created_at
         LIMIT %s
        """,
        [open_only, priority, priority, organization_uid, organization_uid, incident, incident,
         max(1, min(limit, 200))])
    return [{**{k: v for k, v in row.items() if k != "id"}, "reference": reference(row)}
            for row in rows]


def detail(uid: str) -> dict[str, Any] | None:
    if not available():
        return None
    row = fetch_one(
        """
        SELECT c.id, c.case_uid::text AS uid, c.subject, c.status, c.priority, c.created_at,
               c.resolved_at, c.reporter_email, c.support_grant_uid::text AS support_grant_uid,
               o.name AS organization, o.org_uid::text AS organization_uid,
               u.email AS owner, cb.email AS opened_by,
               i.incident_uid::text AS incident_uid, i.title AS incident
          FROM support_cases c
          LEFT JOIN organizations o ON o.id = c.organization_id
          LEFT JOIN app_users u ON u.id = c.owner_user_id
          LEFT JOIN app_users cb ON cb.id = c.created_by
          LEFT JOIN incidents i ON i.id = c.incident_id
         WHERE c.case_uid::text = %s
        """,
        [uid])
    if row is None:
        return None
    notes = fetch_all(
        "SELECT n.event, n.note, n.created_at, u.email AS actor FROM support_case_notes n "
        "LEFT JOIN app_users u ON u.id = n.actor_id WHERE n.case_id = %s ORDER BY n.id",
        [row["id"]])
    return {**{k: v for k, v in row.items() if k != "id"},
            "reference": reference(row), "notes": notes}


def _note(cur, case_id: int, event: str, actor_id: int | None, text: str | None) -> None:
    cur.execute(
        "INSERT INTO support_case_notes (case_id, event, note, actor_id) "
        "VALUES (%s, %s, %s, %s)", [case_id, event, (text or event)[:4000], actor_id])


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None
