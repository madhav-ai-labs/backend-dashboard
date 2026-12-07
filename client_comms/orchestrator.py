"""Events to deliveries, and deliveries to a channel.

Two steps on the clock, deliberately separate:

    dispatch_due()   events whose hold has expired -> delivery rows
    deliver_due()    delivery rows -> an adapter

Separating them is what makes the hold window real. An event sits in `pending`
until `send_after` passes, and only then does anything addressed to a client
come into existence — so cancelling inside the window has nothing to chase.

## One transaction per event

A batch that shared a transaction would let one malformed event roll back the
others, and a long batch would hold locks across several sends. Each event gets
its own transaction and its own try/except, the way
`comms/announcements.py::_deliver` settles one recipient at a time: *"each
settling independently."*

## The gate runs twice

`policy.evaluate` is called here, when deliveries are created, **and** again in
`deliver_due` immediately before the adapter is called. Not belt-and-braces:
the hold exists so a human can intervene, and consent can be withdrawn inside
it. A gate that only ran at dispatch would send a message the client had
already refused.

## Claiming

`FOR UPDATE SKIP LOCKED`, then a state change in the same statement. Two
workers cannot take the same event or the same delivery. This is the pattern
`orchestration/outbox.py` already uses for jobs; nothing new was invented for
it.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from Backend.authz import entitlements
from Backend.client_comms import catalog, channels, clients as clients_mod, policy, render
from Backend.db import db_cursor, fetch_all, fetch_one

log = logging.getLogger("madhav.client_comms")

#: How many events and deliveries one pass takes. Bounded so a backlog drains
#: over several passes instead of holding a connection for minutes.
EVENT_BATCH = 50
DELIVERY_BATCH = 100

#: Attempts before a delivery is left `failed`.
MAX_ATTEMPTS = 5

_BACKOFF_SECONDS = (60, 300, 900, 3600, 10800)


def delivery_key(*, event_uid: str, channel: str, recipient: str) -> str:
    """(event, channel, recipient) collapsed to one value.

    The unique index on it is what stops two dispatcher passes creating two
    deliveries of the same logical message — the same guarantee
    `announcement_recipients_once_idx` gives announcements.
    """
    raw = f"{event_uid}|{channel}|{recipient}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


# ---------------------------------------------------------------------------
# Step one: events -> deliveries
# ---------------------------------------------------------------------------

def _claim_events(limit: int) -> list[dict[str, Any]]:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            WITH due AS (
                SELECT id FROM notification_events
                 WHERE state = 'pending' AND send_after <= NOW()
                 ORDER BY send_after, id
                   FOR UPDATE SKIP LOCKED
                 LIMIT %s
            )
            UPDATE notification_events e
               SET state = 'dispatched', dispatched_at = NOW(), version = version + 1
              FROM due
             WHERE e.id = due.id
            RETURNING e.id, e.event_uid::text AS event_uid, e.organization_id, e.matter_id,
                      e.event_type, e.payload, e.classification, e.actor_user_id,
                      -- When the thing actually happened, as against when it
                      -- was dispatched. A webhook receiver orders on this.
                      e.occurred_at
            """,
            [limit],
        )
        return [dict(r) for r in cur.fetchall()]


def _internal_recipients(matter_id: int) -> list[int]:
    """The firm's own people who should see this in the bell.

    The matter's assignees. Not every member of the firm: a notification is
    checked against the reader's access when written and again when read
    (`notifications/service.py`), so a broadcast would simply be filtered —
    but it would also be noise for everyone it did reach.
    """
    rows = fetch_all(
        """
        SELECT DISTINCT subject_id AS user_id
          FROM matter_assignments
         WHERE matter_id = %s AND subject_type = 'user'
        """,
        [matter_id])
    return [int(r["user_id"]) for r in rows if r.get("user_id")]


def _plan_for(org_id: int) -> tuple[bool, int | None]:
    """(allowance held, monthly limit) for this workspace.

    Read through `entitlements.load` rather than off `organizations.plan_code`,
    because the entitlement row is what accounts for billing status and a
    restricted context. A workspace whose subscription lapsed should stop
    messaging clients, and only the entitlement knows that.
    """
    try:
        ent = entitlements.load(org_id)
    except Exception:
        # No entitlement resolvable: refuse rather than assume unlimited.
        return False, 0
    return ent.has_allowance(policy.ALLOWANCE), ent.limit(policy.LIMIT_KEY)


def _insert_delivery(cur, *, event: dict[str, Any], channel: str, kind: str,
                     user_id: int | None, client_id: int | None, recipient: str,
                     rendered: dict[str, Any], state: str,
                     suppression: str | None) -> int | None:
    cur.execute(
        """
        INSERT INTO notification_deliveries
               (organization_id, event_id, channel, recipient_kind, recipient_user_id,
                client_id, template_key, template_version, rendered_slots, state,
                suppression_reason, idempotency_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id
        """,
        [event["organization_id"], event["id"], channel, kind, user_id, client_id,
         rendered.get("template_key"), rendered.get("template_version"),
         json.dumps(rendered.get("slots") or {}, default=str), state, suppression,
         delivery_key(event_uid=event["event_uid"], channel=channel, recipient=recipient)],
    )
    row = cur.fetchone()
    return int(row["id"]) if row else None


def dispatch_one(event: dict[str, Any]) -> dict[str, Any]:
    """Turn one claimed event into delivery rows. Its own transaction."""
    event_type = str(event["event_type"])
    if not catalog.known(event_type):
        log.warning("client_comms: unknown event type %s", event_type)
        return {"event": event["event_uid"], "skipped": "unknown_event_type"}

    payload = event.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)

    org_id = int(event["organization_id"])
    matter_id = event.get("matter_id")
    made = {"in_app": 0, "client": 0, "suppressed": 0}

    client = clients_mod.for_matter_id(int(matter_id)) if matter_id else None
    plan_allows, plan_limit = _plan_for(org_id)
    decision = policy.evaluate(
        event_type=event_type,
        matter_classification=event.get("classification"),
        organization_id=org_id,
        client=client,
        plan_allows=plan_allows,
        plan_limit=plan_limit,
    )

    with db_cursor(commit=True) as cur:
        # The firm's own automation, if it asked for this event type. Queued
        # before anything else and on every path out of this function,
        # including the suppressed ones, because a webhook is **not** a client
        # message: it goes to the firm's own receiver, so the client's consent
        # and the client's classification ceiling are not what govern it. Its
        # own ceiling is `webhook_max_classification`, checked inside.
        made["webhooks"] = _enqueue_webhooks(cur, event, org_id, event_type, payload)

        # The firm's own people hear about it regardless of the client gate:
        # an in-app row is not an external communication, and a lawyer must see
        # that the date moved even when the client cannot be told. The text is
        # rendered at delivery rather than here, so it stays one code path.
        for user_id in _internal_recipients(int(matter_id)) if matter_id else []:
            created = _insert_delivery(
                cur, event=event, channel="in_app", kind="user", user_id=user_id,
                client_id=None, recipient=f"user:{user_id}",
                rendered={"template_key": None, "template_version": None, "slots": payload},
                state="scheduled", suppression=None)
            if created:
                made["in_app"] += 1

        if not client:
            # No client recorded on the matter. The firm's own people have
            # already been told; there is nobody else to tell, and that is not
            # a failure. The Client screen says so from the absence of a
            # contact rather than from a suppressed row addressed to nobody.
            return {"event": event["event_uid"], **made,
                    "suppressed_reason": "no_client"}

        if not decision.allowed:
            for channel in catalog.get(event_type).client_channels:
                reason = (decision.per_channel or {}).get(channel) or decision.reason
                if _insert_delivery(cur, event=event, channel=channel, kind="client",
                                    user_id=None, client_id=int(client["id"]),
                                    recipient=str(policy.contact_for(client, channel) or channel),
                                    rendered={"slots": {}}, state="suppressed",
                                    suppression=reason):
                    made["suppressed"] += 1
            return {"event": event["event_uid"], **made,
                    "suppressed_reason": decision.reason}

        firm = _firm_name(org_id)
        for channel in decision.channels:
            try:
                message = render.render(event_type, payload, channel=channel, firm_name=firm)
            except ValueError as exc:
                log.warning("client_comms: render refused %s on %s: %s",
                            event_type, channel, type(exc).__name__)
                made["suppressed"] += 1
                _insert_delivery(cur, event=event, channel=channel, kind="client",
                                 user_id=None, client_id=int(client["id"]),
                                 recipient=str(policy.contact_for(client, channel)),
                                 rendered={"slots": {}}, state="suppressed",
                                 suppression="incomplete")
                continue
            created = _insert_delivery(
                cur, event=event, channel=channel, kind="client", user_id=None,
                client_id=int(client["id"]),
                recipient=str(policy.contact_for(client, channel)),
                rendered={"template_key": message["template_key"],
                          "template_version": message["template_version"],
                          "slots": payload},
                state="scheduled", suppression=None)
            if created:
                made["client"] += 1

        # Channels the client is not reachable on are recorded, not hidden.
        for channel, reason in (decision.per_channel or {}).items():
            if channel in decision.channels:
                continue
            if _insert_delivery(cur, event=event, channel=channel, kind="client",
                                user_id=None, client_id=int(client["id"]),
                                recipient=str(policy.contact_for(client, channel) or channel),
                                rendered={"slots": {}}, state="suppressed",
                                suppression=reason):
                made["suppressed"] += 1

    return {"event": event["event_uid"], **made}


def dispatch_due(limit: int = EVENT_BATCH) -> dict[str, Any]:
    """The clock's first step. Safe to call concurrently."""
    if not policy.installed():
        return {"skipped": "client_comms_not_installed"}
    events = _claim_events(limit)
    if not events:
        return {"events": 0}
    results = []
    for event in events:
        try:
            results.append(dispatch_one(event))
        except Exception as exc:          # one bad event must not stop the batch
            log.warning("client_comms: dispatch failed for %s: %s",
                        event.get("event_uid"), type(exc).__name__)
            results.append({"event": event.get("event_uid"), "error": type(exc).__name__})
    return {"events": len(events),
            "in_app": sum(int(r.get("in_app") or 0) for r in results),
            "client": sum(int(r.get("client") or 0) for r in results),
            "suppressed": sum(int(r.get("suppressed") or 0) for r in results),
            "errors": sum(1 for r in results if r.get("error"))}


# ---------------------------------------------------------------------------
# Step two: deliveries -> a channel
# ---------------------------------------------------------------------------

def _claim_deliveries(limit: int) -> list[dict[str, Any]]:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            WITH due AS (
                SELECT d.id FROM notification_deliveries d
                 WHERE d.state IN ('scheduled', 'queued')
                   AND d.available_at <= NOW()
                   AND d.attempts < %s
                 ORDER BY d.available_at, d.id
                   FOR UPDATE SKIP LOCKED
                 LIMIT %s
            )
            UPDATE notification_deliveries d
               SET state = 'processing',
                   available_at = NOW() + make_interval(secs => 120)
              FROM due
             WHERE d.id = due.id
            RETURNING d.id, d.organization_id, d.event_id, d.channel, d.recipient_kind,
                      d.recipient_user_id, d.client_id, d.attempts, d.idempotency_key,
                      d.rendered_slots, d.template_key, d.template_version
            """,
            [MAX_ATTEMPTS, limit],
        )
        rows = [dict(r) for r in cur.fetchall()]
    if not rows:
        return []
    events = fetch_all(
        "SELECT id, event_uid::text AS event_uid, event_type, payload, classification, matter_id "
        "FROM notification_events WHERE id = ANY(%s)",
        [[int(r["event_id"]) for r in rows]])
    by_id = {int(e["id"]): e for e in events}
    for row in rows:
        event = by_id.get(int(row["event_id"])) or {}
        row["event_type"] = event.get("event_type")
        row["event_payload"] = event.get("payload") or {}
        row["classification"] = event.get("classification")
        row["matter_id"] = event.get("matter_id")
    return rows


def _settle(delivery_id: int, receipt, attempts: int) -> None:
    if receipt.ok:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE notification_deliveries
                   SET state = %s, attempts = attempts + 1, submitted_at = NOW(),
                       provider_message_id = COALESCE(%s, provider_message_id),
                       outbound_message_id = COALESCE(%s, outbound_message_id),
                       last_error_code = NULL
                 WHERE id = %s
                """,
                [receipt.state, receipt.provider_message_id, receipt.outbound_message_id,
                 delivery_id])
        return

    if receipt.result == "policy":
        # A rule stopped it, so the reason belongs in `suppression_reason` —
        # the column the Client screen reads and turns into a sentence. Writing
        # it to `last_error_code` instead (which is what this did) left the
        # lawyer a suppressed message with no reason beside it.
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE notification_deliveries SET state = 'suppressed', "
                "attempts = attempts + 1, suppression_reason = %s WHERE id = %s",
                [receipt.error_code, delivery_id])
        return

    if receipt.result == "permanent":
        # Not a rule: the recipient, the address or the message is wrong. That
        # is an error code, not a suppression reason.
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE notification_deliveries SET state = 'failed', attempts = attempts + 1, "
                "last_error_code = %s WHERE id = %s",
                [receipt.error_code, delivery_id])
        return

    delay = _BACKOFF_SECONDS[min(attempts, len(_BACKOFF_SECONDS) - 1)]
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE notification_deliveries
               SET attempts = attempts + 1, last_error_code = %s,
                   state = CASE WHEN attempts + 1 >= %s THEN 'failed' ELSE 'queued' END,
                   available_at = NOW() + make_interval(secs => %s)
             WHERE id = %s
            """,
            [receipt.error_code, MAX_ATTEMPTS, delay, delivery_id])


def _record_attempt(delivery: dict[str, Any], receipt) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO delivery_attempts
                   (organization_id, delivery_id, attempt_number, provider, result,
                    error_code, provider_message_id, finished_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (delivery_id, attempt_number) DO NOTHING
            """,
            [delivery["organization_id"], delivery["id"], int(delivery["attempts"]) + 1,
             delivery["channel"], receipt.result, receipt.error_code,
             receipt.provider_message_id])


def deliver_one(delivery: dict[str, Any]) -> str:
    """Send one delivery, re-checking the gate first. Returns the result."""
    channel = str(delivery["channel"])
    adapter = channels.for_channel(channel)
    if adapter is None:
        _settle(int(delivery["id"]), _policy_receipt("channel_not_configured"), 0)
        return "channel_not_configured"

    event_type = delivery.get("event_type")
    if not event_type or not catalog.known(str(event_type)):
        _settle(int(delivery["id"]), _permanent_receipt("unknown_event_type"), 0)
        return "unknown_event_type"

    payload = delivery.get("event_payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)

    message: dict[str, Any]
    if delivery["recipient_kind"] == "client":
        # ⚠️ The second gate. Consent can have been withdrawn inside the hold.
        client = _client_row(int(delivery["client_id"]))
        plan_allows, plan_limit = _plan_for(int(delivery["organization_id"]))
        decision = policy.evaluate(
            event_type=str(event_type),
            matter_classification=delivery.get("classification"),
            organization_id=int(delivery["organization_id"]),
            client=client, plan_allows=plan_allows, plan_limit=plan_limit)
        if not decision.allowed or channel not in decision.channels:
            reason = (decision.per_channel or {}).get(channel) or decision.reason or "no_consent"
            _settle(int(delivery["id"]), _policy_receipt(reason), 0)
            return f"suppressed:{reason}"
        rendered = render.render(str(event_type), payload, channel=channel,
                                firm_name=_firm_name(int(delivery["organization_id"])))
        message = {**rendered, "recipient": policy.contact_for(client, channel)}
    else:
        short = render.in_app_text(str(event_type), payload)
        matter_uid = _matter_uid(delivery.get("matter_id"))
        message = {**short,
                   "href": f"/workspace/cases/{matter_uid}" if matter_uid else None}

    with db_cursor(commit=True) as cur:
        try:
            receipt = adapter.send(cur, delivery, message)
        except Exception as exc:          # pragma: no cover - adapter bug
            receipt = _transient_receipt(type(exc).__name__)
    _record_attempt(delivery, receipt)
    _settle(int(delivery["id"]), receipt, int(delivery["attempts"]))
    return receipt.result


def deliver_due(limit: int = DELIVERY_BATCH) -> dict[str, Any]:
    """The clock's second step."""
    if not policy.installed():
        return {"skipped": "client_comms_not_installed"}
    rows = _claim_deliveries(limit)
    if not rows:
        return {"deliveries": 0}
    results: list[str] = []
    for row in rows:
        try:
            results.append(deliver_one(row))
        except Exception as exc:
            log.warning("client_comms: delivery %s failed: %s", row.get("id"), type(exc).__name__)
            results.append("error")
    return {"deliveries": len(rows),
            "ok": sum(1 for r in results if r == "ok"),
            "suppressed": sum(1 for r in results if r.startswith("suppressed")),
            "errors": sum(1 for r in results if r in ("error", "unknown_event_type"))}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _policy_receipt(code: str):
    from Backend.client_comms.channels.base import Receipt
    return Receipt("policy", "suppressed", error_code=code)


def _permanent_receipt(code: str):
    from Backend.client_comms.channels.base import Receipt
    return Receipt("permanent", "failed", error_code=code)


def _transient_receipt(code: str):
    from Backend.client_comms.channels.base import Receipt
    return Receipt("transient", "queued", error_code=code)


def _client_row(client_id: int) -> dict[str, Any] | None:
    return fetch_one(
        "SELECT id, client_uid::text AS uid, organization_id, matter_id, full_name, "
        "email_normalized, phone_e164, preferred_language, status "
        "FROM matter_clients WHERE id = %s", [client_id])


def _matter_uid(matter_id: int | None) -> str | None:
    if not matter_id:
        return None
    row = fetch_one("SELECT matter_uid::text AS uid FROM workspace_matters WHERE id = %s",
                    [matter_id])
    return (row or {}).get("uid")


def _enqueue_webhooks(cur, event: dict[str, Any], org_id: int, event_type: str,
                      payload: dict[str, Any]) -> int:
    """Queue this event for the firm's own subscribed endpoints. Never raises.

    A webhook failing to queue must not stop a client being told — the client
    message is the product and the webhook is a convenience, so this degrades
    rather than propagating. The schema being unapplied is the ordinary case on
    a deployment that has not turned webhooks on, and is not logged as a fault.
    """
    try:
        from Backend.authz import registry
        from Backend.webhooks import delivery as webhook_delivery

        if not webhook_delivery.installed():
            return 0
        ceiling = policy.org_policy(org_id).get(
            "webhook_max_classification", registry.DEFAULT_POLICY["webhook_max_classification"])
        if not registry.at_most(event.get("classification"), ceiling):
            return 0
        matter = fetch_one(
            "SELECT matter_uid::text AS uid, case_number FROM workspace_matters WHERE id = %s",
            [event["matter_id"]]) if event.get("matter_id") else None
        return webhook_delivery.enqueue(
            cur, org_id=org_id, event_type=event_type,
            event_id=int(event["id"]), event_uid=event.get("event_uid"),
            matter_uid=(matter or {}).get("uid"),
            matter_reference=(matter or {}).get("case_number"),
            slots=payload, occurred_at=event.get("occurred_at"),
            created_at=datetime.now(timezone.utc))
    except Exception as exc:  # noqa: BLE001 - a webhook must never block a client message
        log.warning("client_comms: webhook enqueue failed for %s: %s",
                    event.get("event_uid"), type(exc).__name__)
        return 0


def _firm_name(org_id: int) -> str | None:
    """The firm's own name, which is the only identity a client message carries."""
    row = fetch_one("SELECT name FROM organizations WHERE id = %s", [org_id])
    name = (row or {}).get("name")
    return str(name) if name else None
