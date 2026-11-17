"""A service problem, from noticing it to being done with it.

    incidents.open(actor, title=…, severity="sev2", …)
    incidents.update(actor, uid, status="identified", …)
    incidents.note(actor, uid, "The breaker reopened at 14:12.")
    incidents.resolve(actor, uid, summary=…)

## No customer content, structurally

An incident names dependencies (`ollama`, `pgvector`), operations
(`search.research`) and organizations. It never names a matter, a document or a
draft, and it cannot: `operations/` is behind the `/platform` API, and
`scratchpad/authz_leakage_check.py` fails the build if any module there reads a
tenant table.

## The reference is derived, not stored

`INC-2026-0007` is computed from the id and the date when it is read. Storing it
would be a second source of truth for a label — and PostgreSQL would refuse it
in a generated column anyway, because `to_char` is stable rather than immutable:
the same wall `approval_requests` met over its payload hash.

## What the timeline is for

A review is written from `incident_events`, so it is append-only while the
incident exists. Every change goes in it — the severity moving, the status
moving, who took it on — because an incident review that only has the final
state cannot say how long anything took.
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

SEVERITIES = ("sev1", "sev2", "sev3", "sev4")
STATUSES = ("investigating", "identified", "monitoring", "resolved")

#: What each severity means, said once here so every surface says the same
#: thing. Shown to whoever is raising one, because a severity scale nobody
#: defines becomes a severity scale nobody agrees on.
SEVERITY_MEANING: dict[str, str] = {
    "sev1": "Customers cannot work. Everything else waits.",
    "sev2": "A significant part of the product is unusable, or data is at risk.",
    "sev3": "Something is degraded or failing for some people, with a way round it.",
    "sev4": "Worth looking at, and nobody is blocked.",
}

#: The severities that tell the staff at once rather than waiting to be read.
LOUD = ("sev1", "sev2")


def available() -> bool:
    return table_exists("incidents")


def reference(row: dict[str, Any]) -> str:
    """`INC-2026-0007`. Derived, so there is nothing to keep in step."""
    created = row.get("created_at")
    year = created.year if created is not None else 0
    return f"INC-{year}-{int(row['id']):04d}"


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
            "Incidents need schema/platform_operations.sql, which is not applied on this "
            "deployment.", status=501)


def _row(uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT id, incident_uid::text AS uid, title, severity, status, summary, affected, "
        "customer_impact, owner_user_id, started_at, detected_at, resolved_at, created_at "
        "FROM incidents WHERE incident_uid::text = %s", [uid])
    if row is None:
        raise OperationsError("not_found", "No such incident.", status=404)
    return row


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def open(actor: Principal, *, title: str, severity: str = "sev3", summary: str | None = None,  # noqa: A001
         affected: list[str] | None = None, customer_impact: bool = False,
         started_at: str | None = None, take_ownership: bool = True,
         reason: str = "") -> dict[str, Any]:
    """Raise an incident.

    Deliberately easy. During an outage the cost of a needless incident record
    is nothing and the cost of not raising one is the whole review, so there is
    no approval, no step-up and no required reason beyond the title.
    """
    _require_tables(actor, "platform.incidents.manage")
    title = (title or "").strip()
    if len(title) < 8:
        raise OperationsError("invalid", "Give the incident a title somebody else would recognise.")
    if severity not in SEVERITIES:
        raise OperationsError("invalid", f"Severity is one of {', '.join(SEVERITIES)}.")

    with sensitive.perform(actor, "platform.incidents.manage", action="incidents.open",
                           payload={"title": title, "severity": severity},
                           reason=reason or f"Raised {severity}: {title}"[:200],
                           impact="Records a service problem. Changes nothing about the service.",
                           target_type="incident", target_id=title[:60]) as cur:
        cur.execute(
            """
            INSERT INTO incidents (title, severity, status, summary, affected, customer_impact,
                                   owner_user_id, started_at, created_by)
            VALUES (%s, %s, 'investigating', %s, %s, %s, %s, %s::timestamptz, %s)
            RETURNING id, incident_uid::text AS uid, created_at
            """,
            [title, severity, summary, list(affected or []), customer_impact,
             actor.user_id if take_ownership else None, started_at, actor.user_id])
        row = cur.fetchone()
        _event(cur, int(row["id"]), "opened", actor.user_id,
               f"{severity}: {title}"[:500])
        authz_audit.change(cur, actor, "PLATFORM_INCIDENT_OPENED",
                           organization_id=_platform_org(), resource_type="incident",
                           resource_id=row["uid"], action="platform.incidents.manage",
                           new={"severity": severity, "title": title,
                                "customer_impact": customer_impact})
        if severity in LOUD:
            _tell_operators(cur, "incident_raised", row["uid"],
                            f"{severity}, {'customers affected' if customer_impact else 'no customer impact yet'}.")
    return {"uid": row["uid"], "reference": reference({**row, "id": row["id"]}),
            "severity": severity, "status": "investigating"}


def update(actor: Principal, uid: str, *, severity: str | None = None, status: str | None = None,
           summary: str | None = None, affected: list[str] | None = None,
           customer_impact: bool | None = None, owner: str | None = None,
           reason: str = "") -> dict[str, Any]:
    """Move an incident on. Every change lands in the timeline.

    `resolved` is not set here — `resolve()` is, because resolving needs a
    closing summary and setting a terminal status without one would leave the
    review with nothing to read.
    """
    _require_tables(actor, "platform.incidents.manage")
    incident = _row(uid)
    if incident["status"] == "resolved":
        raise OperationsError("conflict", "That incident is resolved. Raise a new one.", status=409)
    if severity is not None and severity not in SEVERITIES:
        raise OperationsError("invalid", f"Severity is one of {', '.join(SEVERITIES)}.")
    if status is not None and status not in ("investigating", "identified", "monitoring"):
        raise OperationsError(
            "invalid",
            "Status is investigating, identified or monitoring. Resolving is its own action, "
            "because it needs a summary.")

    owner_id: int | None = None
    if owner is not None:
        found = fetch_one("SELECT id FROM app_users WHERE user_uid::text = %s", [owner])
        if found is None:
            raise OperationsError("not_found", "No such account to own it.", status=404)
        owner_id = int(found["id"])

    with sensitive.perform(actor, "platform.incidents.manage", action="incidents.update",
                           payload={"incident_uid": uid},
                           reason=reason or "Updated during the incident.",
                           impact="Records what is now known. Changes nothing about the service.",
                           target_type="incident", target_id=uid) as cur:
        cur.execute(
            """
            UPDATE incidents
               SET severity = COALESCE(%s, severity),
                   status = COALESCE(%s, status),
                   summary = COALESCE(%s, summary),
                   affected = COALESCE(%s, affected),
                   customer_impact = COALESCE(%s, customer_impact),
                   owner_user_id = CASE WHEN %s::bigint IS NULL THEN owner_user_id ELSE %s END,
                   updated_at = NOW()
             WHERE incident_uid::text = %s AND status <> 'resolved'
            RETURNING id, severity, status, customer_impact
            """,
            [severity, status, summary, list(affected) if affected is not None else None,
             customer_impact, owner_id, owner_id, uid])
        row = cur.fetchone()
        if row is None:
            raise OperationsError("conflict", "That incident changed while this was being written.",
                                  status=409)
        for field, was, now in (("severity", incident["severity"], severity),
                                ("status", incident["status"], status)):
            if now is not None and now != was:
                _event(cur, int(row["id"]), f"{field}_changed", actor.user_id, f"{was} -> {now}")
        if owner_id is not None and owner_id != incident["owner_user_id"]:
            _event(cur, int(row["id"]), "owner_changed", actor.user_id, None)
        if summary is not None:
            _event(cur, int(row["id"]), "summary_updated", actor.user_id, summary[:500])
        authz_audit.change(cur, actor, "PLATFORM_INCIDENT_UPDATED",
                           organization_id=_platform_org(), resource_type="incident",
                           resource_id=uid, action="platform.incidents.manage", reason=reason,
                           previous={"severity": incident["severity"], "status": incident["status"]},
                           new={"severity": row["severity"], "status": row["status"]})
        # Escalation is worth interrupting somebody for; calming down is not.
        if severity is not None and SEVERITIES.index(severity) < SEVERITIES.index(
                incident["severity"]):
            _tell_operators(cur, "incident_escalated", uid,
                            f"{incident['severity']} to {severity}.")
    return detail(uid) or {}


def note(actor: Principal, uid: str, *, text: str) -> dict[str, Any]:
    """Add a line to the timeline. The thing that gets done most, so it is the
    cheapest thing to do: one capability check and one append."""
    _require_tables(actor, "platform.incidents.manage")
    incident = _row(uid)
    text = (text or "").strip()
    if len(text) < 3:
        raise OperationsError("invalid", "Write something.")
    with sensitive.perform(actor, "platform.incidents.manage", action="incidents.note",
                           payload={"incident_uid": uid}, reason="Note added to the timeline.",
                           impact="Adds a line to the incident timeline.",
                           target_type="incident", target_id=uid) as cur:
        _event(cur, int(incident["id"]), "note", actor.user_id, text[:2000])
    return {"uid": uid, "added": True}


def resolve(actor: Principal, uid: str, *, summary: str, reason: str = "") -> dict[str, Any]:
    """Close an incident, with the summary the review is written from."""
    _require_tables(actor, "platform.incidents.manage")
    incident = _row(uid)
    if incident["status"] == "resolved":
        raise OperationsError("conflict", "That incident is already resolved.", status=409)
    summary = (summary or "").strip()
    if len(summary) < 20:
        raise OperationsError(
            "invalid",
            "Say what happened, in at least 20 characters. This is what the review reads, and the "
            "people reading it were not here.")

    with sensitive.perform(actor, "platform.incidents.manage", action="incidents.resolve",
                           payload={"incident_uid": uid, "action": "resolve"},
                           reason=reason or summary[:200],
                           impact="Marks the incident over. Changes nothing about the service.",
                           target_type="incident", target_id=uid) as cur:
        cur.execute(
            "UPDATE incidents SET status = 'resolved', resolved_at = NOW(), summary = %s, "
            "updated_at = NOW() WHERE incident_uid::text = %s AND status <> 'resolved' "
            "RETURNING id, detected_at, resolved_at", [summary, uid])
        row = cur.fetchone()
        if row is None:
            raise OperationsError("conflict", "That incident is already resolved.", status=409)
        _event(cur, int(row["id"]), "resolved", actor.user_id, summary[:500])
        authz_audit.change(cur, actor, "PLATFORM_INCIDENT_RESOLVED",
                           organization_id=_platform_org(), resource_type="incident",
                           resource_id=uid, action="platform.incidents.manage", reason=reason,
                           previous={"status": incident["status"]}, new={"status": "resolved"})
    return detail(uid) or {}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, open_only: bool = False, severity: str | None = None,
            limit: int = 50) -> list[dict[str, Any]]:
    if not available():
        return []
    rows = fetch_all(
        """
        SELECT i.id, i.incident_uid::text AS uid, i.title, i.severity, i.status, i.affected,
               i.customer_impact, i.started_at, i.detected_at, i.resolved_at, i.created_at,
               u.email AS owner,
               (SELECT count(*) FROM support_cases c WHERE c.incident_id = i.id) AS cases
          FROM incidents i LEFT JOIN app_users u ON u.id = i.owner_user_id
         WHERE (NOT %s OR i.status <> 'resolved')
           AND (%s::text IS NULL OR i.severity = %s)
         ORDER BY (i.status <> 'resolved') DESC, i.severity, i.detected_at DESC
         LIMIT %s
        """,
        [open_only, severity, severity, max(1, min(limit, 200))])
    return [{**{k: v for k, v in row.items() if k != "id"},
             "reference": reference(row),
             "minutes_open": _minutes(row)} for row in rows]


def detail(uid: str) -> dict[str, Any] | None:
    if not available():
        return None
    row = fetch_one(
        """
        SELECT i.id, i.incident_uid::text AS uid, i.title, i.severity, i.status, i.summary,
               i.affected, i.customer_impact, i.started_at, i.detected_at, i.resolved_at,
               i.created_at, u.email AS owner, c.email AS raised_by
          FROM incidents i
          LEFT JOIN app_users u ON u.id = i.owner_user_id
          LEFT JOIN app_users c ON c.id = i.created_by
         WHERE i.incident_uid::text = %s
        """,
        [uid])
    if row is None:
        return None
    incident_id = row["id"]
    events = fetch_all(
        "SELECT e.event, e.detail, e.created_at, u.email AS actor FROM incident_events e "
        "LEFT JOIN app_users u ON u.id = e.actor_id WHERE e.incident_id = %s ORDER BY e.id",
        [incident_id])
    cases = fetch_all(
        "SELECT case_uid::text AS uid, subject, status, priority FROM support_cases "
        "WHERE incident_id = %s ORDER BY created_at", [incident_id]) \
        if table_exists("support_cases") else []
    return {**{k: v for k, v in row.items() if k != "id"},
            "reference": reference(row),
            "minutes_open": _minutes(row),
            "severity_meaning": SEVERITY_MEANING.get(row["severity"], ""),
            "timeline": events, "cases": cases}


def _minutes(row: dict[str, Any]) -> int | None:
    """How long it has been going, or how long it went on for.

    Computed from `started_at` when somebody worked out when it really began,
    and from `detected_at` otherwise — and which one was used is visible from
    the row, so a time-to-resolve figure is never quietly flattering.
    """
    from datetime import datetime, timezone

    began = row.get("started_at") or row.get("detected_at")
    if began is None:
        return None
    ended = row.get("resolved_at") or datetime.now(timezone.utc)
    return int((ended - began).total_seconds() // 60)


def _event(cur, incident_id: int, event: str, actor_id: int | None, detail_text: str | None) -> None:
    cur.execute(
        "INSERT INTO incident_events (incident_id, event, detail, actor_id) "
        "VALUES (%s, %s, NULLIF(%s, ''), %s)", [incident_id, event, detail_text or "", actor_id])


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None


def _tell_operators(cur, kind: str, uid: str, detail_text: str) -> None:
    try:
        from Backend.notifications import operator

        operator.notify_operator(cur, kind, severity="critical", detail=detail_text,
                                 entity_type="incident", entity_uid=uid)
    except Exception:  # noqa: BLE001 - never fail the incident over a notice
        log.debug("incident %s: operators not notified", uid)
