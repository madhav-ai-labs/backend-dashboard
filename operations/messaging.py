"""Messaging health, across every tenant — Madhav.ai staff only.

Three queues carry everything this product sends, and until this module existed
**none of them was visible anywhere**:

| queue | table | drained by |
|---|---|---|
| email | `outbound_messages` | `outbound_delivery` (maintenance) |
| client updates | `notification_deliveries` | `client_deliveries` (maintenance) |
| webhooks | `webhook_deliveries` | `webhook_delivery` (maintenance) |

`messaging/outbox.py::backlog()` has said *"for `/admin/health/full` and the
alert on queue depth"* since it was written. There is no `/admin/health/full`
and there is no alert: the function had — and still has — **zero callers**,
which is how the email queue went the whole life of the feature without anyone
noticing nothing on the clock was draining it.

This module is what finally looks at the queues, but it deliberately does not
call `backlog()`: it reports three queues through one `_shape()`, and that
function answers for email alone, under different key names and with no `sent`
count. Delegating to it would make email the odd one of the three. So the two
overlap on email's depth and age by design, and `backlog()`'s own docstring now
says it is uncalled rather than naming a route that never existed.

## Age is the signal, not depth

The failure that actually happened here is the one to design against: nothing
on the clock sent mail at all, for the whole life of the feature. A depth
threshold cannot catch that — a queue 400 deep is a busy hour or a dead relay,
and the number is identical. **The age of the oldest thing still waiting**
tells them apart: a working relay keeps it in seconds, and a stopped one lets
it climb without bound. So `stalled` is derived from age, and depth is reported
beside it as context rather than as the alarm.

`STALL_SECONDS` is 15 minutes, which is comfortably longer than the slowest
maintenance interval and short enough to notice within one working hour.

## What is not a failure, and must not be counted as one

Three states look like failures, are reported separately, and are excluded from
every failure count here. Collapsing any of them would make a system that is
working correctly look broken, which is the fastest way to teach an operator to
ignore this page:

* **`suppressed`** (client updates) — the five-condition gate refused: no
  consent, classification too high, policy off. The gate did its job.
* **`refused`** (webhooks) — the SSRF guard refused the address, or no signing
  key is configured. The configuration is wrong; the receiver did nothing, and
  it is not retried.
* **`cancelled`** — a lawyer stopped it inside the hold window. That is the
  feature.

## Content never reaches this view

Same rule as `operations/jobs.py`, and it matters more here because these
tables hold the actual message. Excluded deliberately, every one:
`outbound_messages.recipient`, `.subject`, `.body` and `.last_error` (a
provider's own prose, which quotes the address); `notification_deliveries
.rendered_slots` (the hearing date and the matter reference);
`webhook_deliveries.payload`; and every client and matter identifier.

What is left is the shape: which queue, which tenant, which state, how many
attempts, and which error **class**. That answers every operational question
and does not let a staff engineer read a firm's client's business.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import audit as authz_audit
from Backend.db import column_exists, fetch_all, fetch_one, table_exists
from Backend.operations import OperationsError
from Backend.authz.principal import Principal

#: How long something may sit unsent before this calls the queue stalled.
#: Longer than the slowest maintenance interval, short enough to catch within
#: an hour. See the module docstring: this is the alarm, not the depth.
STALL_SECONDS = 15 * 60

#: Queue name -> the table behind it. The name is the vocabulary the ops screen
#: and `retry()` both use; nothing else may invent one.
QUEUES = ("email", "client_updates", "webhooks")


def _installed() -> dict[str, bool]:
    """Which queues this deployment actually has.

    Two of the three arrive with hand-applied schema files, so a deployment
    without them is ordinary and not an error. Reporting `installed: false`
    is the honest answer; reporting zero rows would say the queue is empty,
    which is a different claim.
    """
    return {
        # Always present — it is in the base schema. `available_at` is the
        # claim/backoff column that `client_comms.sql` adds, and without it
        # the queue has no notion of "due".
        "email": True,
        "email_claim": column_exists("outbound_messages", "available_at"),
        "client_updates": table_exists("notification_deliveries"),
        "webhooks": table_exists("webhook_deliveries"),
    }


def _email_queue(*, claim: bool) -> dict[str, Any]:
    age = ("EXTRACT(EPOCH FROM (NOW() - min(created_at) "
           "FILTER (WHERE status = 'queued')))::bigint")
    due = ("count(*) FILTER (WHERE status = 'queued' AND available_at <= NOW())"
           if claim else "NULL::bigint")
    row = fetch_one(
        f"""
        SELECT count(*) FILTER (WHERE status = 'queued')  AS waiting,
               {due}                                      AS due,
               count(*) FILTER (WHERE status = 'failed')  AS failed,
               count(*) FILTER (WHERE status = 'sent')    AS sent,
               {age}                                      AS oldest_waiting_seconds
          FROM outbound_messages
        """) or {}
    return _shape("email", row, installed=True, retriable="failed")


def _client_queue() -> dict[str, Any]:
    row = fetch_one(
        """
        SELECT count(*) FILTER (WHERE state IN ('scheduled', 'queued'))        AS waiting,
               count(*) FILTER (WHERE state IN ('scheduled', 'queued')
                                 AND available_at <= NOW())                    AS due,
               count(*) FILTER (WHERE state = 'failed')                        AS failed,
               count(*) FILTER (WHERE state IN ('submitted', 'delivered', 'read')) AS sent,
               -- Reported, never counted as failures. See the module docstring.
               count(*) FILTER (WHERE state = 'suppressed')                    AS suppressed,
               count(*) FILTER (WHERE state = 'cancelled')                     AS cancelled,
               EXTRACT(EPOCH FROM (NOW() - min(created_at)
                   FILTER (WHERE state IN ('scheduled', 'queued'))))::bigint
                                                                               AS oldest_waiting_seconds
          FROM notification_deliveries
        """) or {}
    return _shape("client_updates", row, installed=True, retriable="failed")


def _webhook_queue() -> dict[str, Any]:
    row = fetch_one(
        """
        SELECT count(*) FILTER (WHERE state = 'pending')                   AS waiting,
               count(*) FILTER (WHERE state = 'pending'
                                 AND available_at <= NOW())                AS due,
               count(*) FILTER (WHERE state = 'failed')                    AS failed,
               count(*) FILTER (WHERE state = 'sent')                      AS sent,
               count(*) FILTER (WHERE state = 'dead')                      AS dead,
               -- A guard refusal: the address was wrong, not the receiver.
               count(*) FILTER (WHERE state = 'refused')                   AS refused,
               EXTRACT(EPOCH FROM (NOW() - min(created_at)
                   FILTER (WHERE state = 'pending')))::bigint              AS oldest_waiting_seconds
          FROM webhook_deliveries
        """) or {}
    return _shape("webhooks", row, installed=True, retriable="dead")


def _shape(name: str, row: dict[str, Any], *, installed: bool,
           retriable: str) -> dict[str, Any]:
    """One queue's line, with `stalled` derived rather than stored."""
    oldest = row.get("oldest_waiting_seconds")
    oldest = int(oldest) if oldest is not None else None
    out = {
        "queue": name,
        "installed": installed,
        "waiting": int(row.get("waiting") or 0),
        "due": None if row.get("due") is None else int(row["due"]),
        "failed": int(row.get("failed") or 0),
        "sent": int(row.get("sent") or 0),
        "oldest_waiting_seconds": oldest,
        # The alarm. Age, not depth -- see the module docstring.
        "stalled": oldest is not None and oldest > STALL_SECONDS,
        "retriable_state": retriable,
    }
    for extra in ("dead", "refused", "suppressed", "cancelled"):
        if extra in row and row[extra] is not None:
            out[extra] = int(row[extra])
    return out


def _providers() -> list[dict[str, Any]]:
    """Whether each channel can actually send, and whether it is degraded.

    "Configured" and "healthy" are different questions and both are answered:
    an unset `SMTP_HOST` is a deployment that was never going to send mail,
    which is not a degradation and must not be alerted on as one.
    """
    from Backend.messaging import outbox

    out: list[dict[str, Any]] = [{
        "provider": "smtp",
        "channel": "email",
        "configured": outbox.smtp_configured(),
        # Plain SMTP reports acceptance and nothing else; there is no callback
        # to measure health from. Saying "healthy" would be inventing a fact.
        "health": "not_measurable",
        "detail": "Plain SMTP reports that a server accepted a message, and nothing after that.",
    }]

    if table_exists("webhook_endpoints"):
        from Backend.webhooks import secrets as webhook_secrets

        rows = fetch_all(
            "SELECT status, count(*) AS n FROM webhook_endpoints GROUP BY status")
        by_status = {r["status"]: int(r["n"]) for r in rows}
        disabled = by_status.get("disabled", 0)
        out.append({
            "provider": "webhooks",
            "channel": "webhook",
            # No signing key is a refusal, not a fallback: every delivery
            # settles `refused` and the firm's receiver never hears anything.
            "configured": webhook_secrets.configured(),
            "health": "degraded" if disabled else "ok",
            "endpoints": by_status,
            "detail": (f"{disabled} endpoint(s) switched off after repeated failures."
                       if disabled else "No endpoint has been switched off."),
        })

    # WhatsApp is declared so the view does not imply it quietly works.
    out.append({
        "provider": "whatsapp",
        "channel": "whatsapp",
        "configured": False,
        "health": "not_configured",
        "detail": "No firm has onboarded a WhatsApp Business sender. Nothing falls back to a "
                  "shared number; a firm without one is told by email and in-app.",
    })
    return out


def health() -> dict[str, Any]:
    """Every queue, every provider, and what needs attention — in one read.

    `needs_attention` is the only thing most readers will look at, and it is
    deliberately a list of sentences rather than a score. A single green light
    over three queues and three providers hides the thing it summarises, which
    is the same reasoning `operations/overview.py` gives for refusing one.
    """
    have = _installed()
    queues: list[dict[str, Any]] = [_email_queue(claim=have["email_claim"])]
    queues.append(_client_queue() if have["client_updates"]
                  else {"queue": "client_updates", "installed": False,
                        "detail": "schema/client_comms.sql is not applied."})
    queues.append(_webhook_queue() if have["webhooks"]
                  else {"queue": "webhooks", "installed": False,
                        "detail": "schema/webhooks.sql is not applied."})

    attention: list[str] = []
    for q in queues:
        if not q.get("installed"):
            continue
        if q.get("stalled"):
            mins = (q["oldest_waiting_seconds"] or 0) // 60
            attention.append(
                f"The {q['queue']} queue has something waiting {mins} minutes. "
                f"Check that its maintenance step is running.")
        if q.get("failed"):
            attention.append(f"{q['failed']} {q['queue']} message(s) failed.")
        if q.get("dead"):
            attention.append(f"{q['dead']} webhook delivery(ies) gave up.")

    providers = _providers()
    for p in providers:
        if p["health"] == "degraded":
            attention.append(f"The {p['provider']} provider is degraded: {p['detail']}")

    if not have["email_claim"]:
        attention.append(
            "outbound_messages has no available_at column, so the mail queue has no "
            "claim step and no backoff. Apply schema/client_comms.sql.")

    return {
        "queues": queues,
        "providers": providers,
        "needs_attention": attention,
        "stall_threshold_seconds": STALL_SECONDS,
    }


def failing(*, window_minutes: int = 60) -> dict[str, Any]:
    """What is going wrong, grouped by error class and by tenant.

    The two groupings lead different ways, exactly as they do for jobs: one
    error class everywhere is a provider or a deployment, and every class for
    one tenant is that tenant's own configuration — a wrong endpoint, a
    withdrawn consent, an address that bounces.
    """
    window = max(5, min(int(window_minutes), 60 * 24 * 7))
    out: dict[str, Any] = {"window_minutes": window, "by_error": [], "by_tenant": []}

    if table_exists("notification_deliveries"):
        out["by_error"] += [
            {"queue": "client_updates", **r} for r in fetch_all(
                """
                SELECT COALESCE(a.error_code, 'none') AS error_code, count(*) AS n
                  FROM delivery_attempts a
                 WHERE a.result <> 'sent'
                   AND a.finished_at > NOW() - make_interval(mins => %s)
                 GROUP BY 1 ORDER BY n DESC LIMIT 25
                """, [window])]
        out["by_tenant"] += [
            {"queue": "client_updates", **r} for r in fetch_all(
                """
                SELECT o.name AS organization, o.org_uid::text AS organization_uid,
                       count(*) AS n
                  FROM notification_deliveries d
                  JOIN organizations o ON o.id = d.organization_id
                 WHERE d.state = 'failed'
                   AND EXISTS (SELECT 1 FROM delivery_attempts a
                                WHERE a.delivery_id = d.id
                                  AND a.finished_at > NOW() - make_interval(mins => %s))
                 GROUP BY 1, 2 ORDER BY n DESC LIMIT 20
                """, [window])]

    if table_exists("webhook_deliveries"):
        out["by_error"] += [
            {"queue": "webhooks", **r} for r in fetch_all(
                """
                SELECT COALESCE(a.error_code, 'none') AS error_code, count(*) AS n
                  FROM webhook_attempts a
                 WHERE a.outcome <> 'sent'
                   AND a.attempted_at > NOW() - make_interval(mins => %s)
                 GROUP BY 1 ORDER BY n DESC LIMIT 25
                """, [window])]
        out["by_tenant"] += [
            {"queue": "webhooks", **r} for r in fetch_all(
                """
                SELECT o.name AS organization, o.org_uid::text AS organization_uid,
                       count(*) AS n
                  FROM webhook_deliveries d
                  JOIN organizations o ON o.id = d.organization_id
                 WHERE d.state IN ('failed', 'dead')
                   AND EXISTS (SELECT 1 FROM webhook_attempts a
                                WHERE a.delivery_id = d.id
                                  AND a.attempted_at > NOW() - make_interval(mins => %s))
                 GROUP BY 1, 2 ORDER BY n DESC LIMIT 20
                """, [window])]

    return out


def dead_letters(*, limit: int = 100) -> list[dict[str, Any]]:
    """What gave up, across every queue and every tenant.

    Error class only — no recipient, no subject, no body, no slots, no matter.
    A staff engineer can see that a firm's webhook has been failing on
    `connect_timeout` for a day without learning a single thing about the case
    it was about.
    """
    cap = max(1, min(int(limit), 500))
    rows: list[dict[str, Any]] = []

    if table_exists("notification_deliveries"):
        rows += [{"queue": "client_updates", **r} for r in fetch_all(
            """
            SELECT d.delivery_uid::text AS uid, d.channel, d.state, d.attempts,
                   d.last_error_code AS error_code,
                   -- When it last actually failed, not when it was queued.
                   COALESCE((SELECT max(a.finished_at) FROM delivery_attempts a
                              WHERE a.delivery_id = d.id), d.created_at) AS last_attempt_at,
                   o.name AS organization, o.org_uid::text AS organization_uid
              FROM notification_deliveries d
              JOIN organizations o ON o.id = d.organization_id
             WHERE d.state = 'failed'
             ORDER BY last_attempt_at DESC NULLS LAST LIMIT %s
            """, [cap])]

    if table_exists("webhook_deliveries"):
        rows += [{"queue": "webhooks", **r} for r in fetch_all(
            """
            SELECT d.delivery_uid::text AS uid, 'webhook' AS channel, d.state, d.attempts,
                   (SELECT a.error_code FROM webhook_attempts a
                     WHERE a.delivery_id = d.id ORDER BY a.id DESC LIMIT 1) AS error_code,
                   COALESCE((SELECT max(a.attempted_at) FROM webhook_attempts a
                              WHERE a.delivery_id = d.id), d.created_at) AS last_attempt_at,
                   o.name AS organization, o.org_uid::text AS organization_uid
              FROM webhook_deliveries d
              JOIN organizations o ON o.id = d.organization_id
             -- `refused` is deliberately absent: it is terminal, it is not
             -- retriable, and the fix is the endpoint's address, not this row.
             WHERE d.state = 'dead'
             ORDER BY last_attempt_at DESC NULLS LAST LIMIT %s
            """, [cap])]

    rows += [{"queue": "email", **r} for r in fetch_all(
        """
        SELECT m.message_uid::text AS uid, m.channel, m.status AS state, m.attempts,
               -- `last_error` is the provider's own prose and routinely quotes
               -- the address. Only whether there was one reaches this view.
               CASE WHEN m.last_error IS NULL THEN NULL ELSE 'delivery_failed' END AS error_code,
               -- outbound_messages records no attempt times at all, so the
               -- best available answer is when it was queued. Named for what
               -- it is rather than aliased into agreement with the others.
               m.created_at AS last_attempt_at,
               o.name AS organization, o.org_uid::text AS organization_uid
          FROM outbound_messages m
          LEFT JOIN organizations o ON o.id = m.organization_id
         WHERE m.status = 'failed'
         ORDER BY m.created_at DESC LIMIT %s
        """, [cap])]

    rows.sort(key=lambda r: (r.get("last_attempt_at") is None, r.get("last_attempt_at")),
              reverse=True)
    return rows[:cap]


#: queue -> (table, uid column, the state it must be in, the state it goes to).
#: `refused` and `suppressed` are absent on purpose: neither is a delivery that
#: failed, and putting one back would send a message the gate refused.
_RETRY = {
    "email": ("outbound_messages", "message_uid", "status", "failed", "queued"),
    "client_updates": ("notification_deliveries", "delivery_uid", "state", "failed", "queued"),
    "webhooks": ("webhook_deliveries", "delivery_uid", "state", "dead", "pending"),
}


def retry(actor: Principal, queue: str, uid: str, *, reason: str) -> dict[str, Any]:
    """Put one delivery that gave up back on its queue.

    Deliberately one at a time and with a reason, like every other sensitive
    platform action. A "retry everything" button over a queue that failed for a
    real reason — a withdrawn consent, an endpoint that is now somebody else's
    address — would send every one of those again.
    """
    from Backend.governance import sensitive

    sensitive.gate(actor, "platform.jobs.retry")

    if queue not in _RETRY:
        raise OperationsError("unknown_queue",
                              f"No such queue. One of: {', '.join(sorted(_RETRY))}.")
    table, uid_col, state_col, from_state, to_state = _RETRY[queue]
    if not table_exists(table):
        raise OperationsError("not_installed",
                              f"The {queue} queue is not installed on this deployment.",
                              status=503)

    row = fetch_one(
        f"SELECT d.id, d.{state_col} AS state, d.organization_id, o.name AS organization "
        f"  FROM {table} d LEFT JOIN organizations o ON o.id = d.organization_id "
        f" WHERE d.{uid_col}::text = %s", [uid])
    if row is None:
        raise OperationsError("not_found", "No such delivery.", status=404)
    if row["state"] != from_state:
        raise OperationsError(
            "conflict",
            f"That delivery is {row['state']}. Only one in '{from_state}' can be put back.",
            status=409)

    org_id = int(row["organization_id"]) if row["organization_id"] is not None else None
    with sensitive.perform(actor, "platform.jobs.retry", action="messaging.retry",
                           payload={"queue": queue, "uid": uid},
                           reason=reason,
                           impact=f"Sends one {queue} message again"
                                  + (f" for {row['organization']}." if row["organization"]
                                     else "."),
                           organization_id=org_id, target_type="delivery",
                           target_id=uid) as cur:
        # Reset the attempt counter with the state: leaving it would send the
        # row straight back to the ceiling on its first failure, so the retry
        # would look like it did nothing.
        extra = ", available_at = NOW()" if _has_available_at(table) else ""
        cur.execute(
            f"UPDATE {table} SET {state_col} = %s, attempts = 0{extra} WHERE id = %s",
            [to_state, row["id"]])
        authz_audit.change(cur, actor, "PLATFORM_DELIVERY_RETRIED", organization_id=org_id,
                           resource_type="delivery", resource_id=uid,
                           action="platform.messaging.retry", reason=reason,
                           previous={"queue": queue, "state": from_state},
                           new={"state": to_state})
    return {"queue": queue, "uid": uid, "state": to_state,
            "organization": row["organization"]}


def _has_available_at(table: str) -> bool:
    return column_exists(table, "available_at")
