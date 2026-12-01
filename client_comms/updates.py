"""The lawyer's view: what is about to go out, what went out, and stopping it.

`events.py` writes inside somebody else's transaction and knows nothing about
who is asking. This module is the authorized read and the authorized action —
the half the API calls.

## What a lawyer is allowed to see

A client update is about a matter, so the matter decides, exactly as it does
for every other thing in a matter. Reading the outbox needs `matter.view` plus
`section.view`; **approving** a message that requires confirmation needs the
`client.message` capability as well, because that is the act of sending a legal
communication rather than looking at one.

## Why `state` is reported and never inferred

Each delivery carries its own state and, where nothing was sent, a reason code.
The channel's own `reports` set says which states that channel can observe at
all — `email` can never say `delivered`, because there are no SMTP callbacks.
The API passes both through so the screen can say "sent to the provider"
instead of "delivered", which is the distinction the product specification
insists on and the one a lawyer must not have to guess at.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.authz import resources as res
from Backend.client_comms import catalog, channels, clients as clients_mod, events, policy
from Backend.db import db_cursor, fetch_all, fetch_one


class UpdateError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code          # invalid | not_found | conflict | not_installed | not_entitled
        self.message = message


def _require_installed() -> None:
    if not policy.installed():
        raise UpdateError("not_installed",
                          "Client communication is not set up on this deployment.")


def _org_id(p) -> int:
    """The workspace the caller is acting in.

    `Principal` has no `organization_id`; the context carries it, and it can be
    absent (an anonymous or support principal). A Personal workspace is a
    context like any other — a solo advocate has clients too — so this does not
    refuse one, unlike `authz/admin.py::_firm`, which is about firm
    administration.
    """
    context = getattr(p, "context", None)
    if context is None or getattr(context, "id", None) is None:
        raise UpdateError("invalid", "This is available inside a workspace.")
    return int(context.id)


def _matter_of(event_uid: str) -> tuple[dict[str, Any], Any]:
    """The event row and its matter resource, authorized, or a 404-shaped refusal."""
    row = fetch_one(
        """
        SELECT e.id, e.event_uid::text AS uid, e.organization_id, e.matter_id, e.event_type,
               e.payload, e.state, e.send_after, e.blocked_reason, e.classification,
               e.version, e.created_at, e.dispatched_at, e.cancel_reason,
               e.corrects_event_id, m.matter_uid::text AS matter_uid
          FROM notification_events e
          LEFT JOIN workspace_matters m ON m.id = e.matter_id
         WHERE e.event_uid = %s
        """,
        [event_uid])
    if not row or not row.get("matter_uid"):
        raise UpdateError("not_found", "That update is not recorded.")
    p = guard.principal()
    matter = guard.require("matter.view", res.matter(row["matter_uid"]), who=p)
    guard.require("section.view", res.section(matter, clients_mod.SECTION), who=p)
    return row, matter


def _deliveries_for(event_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not event_ids:
        return {}
    rows = fetch_all(
        """
        SELECT d.event_id, d.delivery_uid::text AS uid, d.channel, d.recipient_kind,
               d.state, d.suppression_reason, d.last_error_code, d.attempts,
               d.submitted_at, d.delivered_at, d.read_at, d.created_at,
               c.full_name AS client_name, u.full_name AS user_name
          FROM notification_deliveries d
          LEFT JOIN matter_clients c ON c.id = d.client_id
          LEFT JOIN app_users u ON u.id = d.recipient_user_id
         WHERE d.event_id = ANY(%s)
         ORDER BY d.channel, d.id
        """,
        [event_ids])
    reports = {c["channel"]: c["reports"] for c in channels.capabilities()}
    out: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        event_id = int(item.pop("event_id"))
        # What this channel can observe at all. Without it a screen cannot tell
        # "not delivered" from "delivery is not knowable here".
        item["channel_reports"] = reports.get(item["channel"], [])
        item["recipient"] = item.pop("client_name") if item["recipient_kind"] == "client" \
            else item.pop("user_name")
        item.pop("client_name", None)
        item.pop("user_name", None)
        if item.get("suppression_reason"):
            item["suppression_detail"] = policy.SUPPRESSION.get(item["suppression_reason"])
        out.setdefault(event_id, []).append(item)
    return out


def _present(row: dict[str, Any], deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    event_type = str(row["event_type"])
    known = catalog.known(event_type)
    return {
        "uid": row["uid"],
        "event_type": event_type,
        "category": catalog.get(event_type).category if known else None,
        "priority": catalog.get(event_type).priority if known else None,
        "needs_confirmation": catalog.needs_confirmation(event_type) if known else False,
        "matter_uid": row.get("matter_uid"),
        "state": row["state"],
        "blocked_reason": row.get("blocked_reason"),
        "blocked_detail": policy.SUPPRESSION.get(row.get("blocked_reason") or ""),
        "send_after": row.get("send_after"),
        "created_at": row.get("created_at"),
        "dispatched_at": row.get("dispatched_at"),
        "cancel_reason": row.get("cancel_reason"),
        "version": row.get("version"),
        "corrects": bool(row.get("corrects_event_id")),
        # The slots, which are the whole message content and already minimised.
        "slots": row.get("payload") or {},
        "deliveries": deliveries,
    }


def list_updates(*, matter_uid: str | None = None, state: str | None = None,
                 limit: int = 50, before: int | None = None) -> dict[str, Any]:
    """The outbox. Scoped to matters the caller may see.

    Without `matter_uid` this is practice-wide, and the scope comes from
    `guard.visible_matters` rather than from a filter the caller supplies — so
    a caller cannot widen it by asking.
    """
    _require_installed()
    p = guard.principal()
    where = ["e.organization_id = %s"]
    params: list[Any] = [_org_id(p)]

    if matter_uid:
        matter = guard.require("matter.view", res.matter(matter_uid), who=p)
        guard.require("section.view", res.section(matter, clients_mod.SECTION), who=p)
        where.append("e.matter_id = %s")
        params.append(matter.matter_id)
    else:
        visible = guard.visible_matters("view", p)
        if visible is not None:
            if not visible:
                return {"results": [], "next_before": None}
            where.append("e.matter_id = ANY(%s)")
            params.append(visible)

    if state:
        if state not in ("pending", "awaiting_approval", "dispatched", "cancelled",
                         "superseded", "blocked"):
            raise UpdateError("invalid", "That is not a state an update can be in.")
        where.append("e.state = %s")
        params.append(state)
    if before:
        where.append("e.id < %s")
        params.append(int(before))

    capped = max(1, min(int(limit), 100))
    rows = fetch_all(
        f"""
        SELECT e.id, e.event_uid::text AS uid, e.organization_id, e.matter_id, e.event_type,
               e.payload, e.state, e.send_after, e.blocked_reason, e.version,
               e.created_at, e.dispatched_at, e.cancel_reason, e.corrects_event_id,
               m.matter_uid::text AS matter_uid
          FROM notification_events e
          LEFT JOIN workspace_matters m ON m.id = e.matter_id
         WHERE {' AND '.join(where)}
         ORDER BY e.id DESC
         LIMIT %s
        """,
        [*params, capped + 1])
    more = len(rows) > capped
    rows = rows[:capped]
    deliveries = _deliveries_for([int(r["id"]) for r in rows])
    return {
        "results": [_present(r, deliveries.get(int(r["id"]), [])) for r in rows],
        "next_before": int(rows[-1]["id"]) if more and rows else None,
    }


def get_update(event_uid: str) -> dict[str, Any]:
    """One update, with every delivery and its real state."""
    _require_installed()
    row, _matter = _matter_of(event_uid)
    return _present(row, _deliveries_for([int(row["id"])]).get(int(row["id"]), []))


def cancel_update(event_uid: str, *, reason: str | None = None,
                  expected_version: int | None = None) -> dict[str, Any]:
    """Stop an update before it goes out.

    Needs `section.edit`, not the sending capability: stopping a message is
    always allowed to someone who may edit the matter, because the safe action
    must never be the harder one.
    """
    _require_installed()
    row, matter = _matter_of(event_uid)
    p = guard.principal()
    guard.require("section.edit", res.section(matter, clients_mod.SECTION), who=p)
    with db_cursor(commit=True) as cur:
        out = events.cancel(cur, event_uid=event_uid, actor=p, reason=reason,
                            expected_version=expected_version)
    if not out.get("cancelled"):
        # Say which it was. "Already dispatched" and "somebody else edited it"
        # are different things for the person holding the screen.
        raise UpdateError("conflict",
                          "This update has already started sending, so it can no longer be stopped."
                          if row["state"] == "dispatched" else
                          "This update changed while you were looking at it. Reload and try again.")
    return out


def approve_update(event_uid: str) -> dict[str, Any]:
    """Press send on an update that required confirmation.

    This one needs **`client.message`**, which is mapped to the `integrations`
    plan allowance — so a plan without it refuses here as an entitlement
    problem rather than a permission one, and the message can say so.
    """
    _require_installed()
    row, matter = _matter_of(event_uid)
    p = guard.principal()
    guard.require("section.edit", res.section(matter, clients_mod.SECTION), who=p)
    guard.require_capability("client.message", who=p)
    if row["state"] != "awaiting_approval":
        raise UpdateError("conflict", "This update is not waiting for confirmation.")
    with db_cursor(commit=True) as cur:
        out = events.approve(cur, event_uid=event_uid, actor=p)
    if not out.get("approved"):
        raise UpdateError("conflict", "This update is not waiting for confirmation.")
    return out


def config() -> dict[str, Any]:
    """Everything a screen needs to explain itself, from the server.

    Served rather than duplicated in the frontend because every item here is a
    *policy* answer, and a frontend copy would drift: the hold window is the
    firm's, the ceiling is the firm's, and which channels exist is the
    deployment's.
    """
    p = guard.principal()
    installed = policy.installed()
    try:
        org_id: int | None = _org_id(p)
    except UpdateError:
        # No workspace context (a support or anonymous principal). Report the
        # deployment's own facts and nothing of a workspace's.
        org_id = None
    pol = policy.org_policy(org_id) if org_id else {}
    return {
        "installed": installed,
        "enabled": pol.get(policy.POLICY_ENABLED) is True,
        "hold_minutes": policy.hold_minutes(org_id, policy=pol) if org_id else policy.DEFAULT_HOLD_MINUTES,
        "max_classification": pol.get(policy.POLICY_CEILING, "client_shareable"),
        "event_types": catalog.describe_all(),
        "channels": channels.capabilities(),
        "suppression_reasons": dict(policy.SUPPRESSION),
        # Whether consent can be recorded at all. It cannot while the privacy
        # notice is an unpublished stub, and the screen must say why rather
        # than offering a control that refuses.
        "consent_notice_version": _notice_version(),
        "messages_used_30d": policy.messages_used(org_id) if (installed and org_id) else 0,
    }


def _notice_version() -> str | None:
    from Backend.client_comms import consent

    return consent.notice_version()
