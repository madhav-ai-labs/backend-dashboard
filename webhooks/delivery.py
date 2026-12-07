"""Enqueueing a webhook, and the relay that sends it.

Same shape as `messaging/outbox.py`, for the same reasons: a lease-based claim
so two relays cannot send one delivery twice, bounded exponential backoff with
jitter so a fleet does not retry in lockstep, and a terminal state at the
attempt ceiling rather than retrying for ever.

## Enqueue is in the caller's transaction; sending is not

`enqueue()` takes a cursor and writes rows. If the orchestrator's transaction
rolls back, so does the webhook — there is no delivery for an event that did
not happen. The actual HTTP request is made later by the relay, outside any
transaction, because holding a database transaction open across a network call
to a server someone else operates is how connection pools die.

## What is recorded, and what is never recorded

Every attempt gets a row: outcome, error *class*, response status, duration,
and which secret version signed it. Never the response body — a remote server
can return anything, including the payload it was just sent, and a log is not
a place to put a client's hearing date a second time.
"""
from __future__ import annotations

import json
import logging
import random
from typing import Any

from Backend.db import db_cursor, fetch_all, fetch_one, table_exists
from Backend.webhooks import guard, payload as payload_mod, secrets, signing

log = logging.getLogger("madhav.webhooks")

MAX_ATTEMPTS = 6
DEFAULT_BATCH = 50
LEASE_SECONDS = 120

#: Growing, bounded, jittered. The last step is ~2 hours, so a receiver that is
#: down for an afternoon still gets the delivery when it comes back.
_BACKOFF_SECONDS = (60, 300, 900, 3600, 7200)

#: Consecutive failures before the server stops trying an endpoint entirely.
#: An endpoint that has failed this many times in a row is misconfigured, not
#: unlucky, and continuing is a slow denial-of-service against a stranger.
DISABLE_AFTER = 20


def installed() -> bool:
    """Whether `schema/webhooks.sql` has been applied."""
    return table_exists("webhook_endpoints") and table_exists("webhook_deliveries")


def backoff_seconds(attempts: int) -> int:
    base = _BACKOFF_SECONDS[min(attempts, len(_BACKOFF_SECONDS) - 1)]
    return max(30, int(base * random.uniform(0.5, 1.5)))


def classify(exc: BaseException) -> str:
    """An error class, never a message. Messages carry remote content."""
    import httpx

    if isinstance(exc, guard.Refused):
        return exc.code
    if isinstance(exc, secrets.NoSigningKey):
        return "no_signing_key"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect_failed"
    if isinstance(exc, httpx.TooManyRedirects):
        return "redirected"
    if isinstance(exc, httpx.HTTPError):
        return "http_error"
    return type(exc).__name__


# ---------------------------------------------------------------------------
# Enqueue
# ---------------------------------------------------------------------------

def subscribers(cur, org_id: int, event_type: str) -> list[dict[str, Any]]:
    """Active endpoints in this organization that asked for this event type."""
    cur.execute(
        """
        SELECT id, endpoint_uid::text AS uid, url, secret_version
          FROM webhook_endpoints
         WHERE organization_id = %s AND status = 'active' AND %s = ANY(event_types)
         ORDER BY id
        """,
        [org_id, event_type])
    return [dict(r) for r in cur.fetchall()]


def enqueue(cur, *, org_id: int, event_type: str, event_id: int | None, event_uid: str | None,
            matter_uid: str | None, matter_reference: str | None, slots: dict[str, Any],
            occurred_at: Any, created_at: Any) -> int:
    """Queue this event for every subscribed endpoint. Returns how many were queued.

    Called from the orchestrator **after** the five-condition gate has allowed
    the client message, never instead of it. A webhook is a copy of something
    the firm was already entitled to send, not a second route around the gate.
    """
    if not installed():
        return 0
    queued = 0
    for endpoint in subscribers(cur, org_id, event_type):
        body = payload_mod.build(
            event_type=event_type, event_uid=event_uid, delivery_uid="pending",
            matter_uid=matter_uid, matter_reference=matter_reference,
            slots=slots, occurred_at=occurred_at, created_at=created_at)
        key = f"{endpoint['uid']}:{event_uid or 'none'}:{event_type}"
        cur.execute(
            """
            INSERT INTO webhook_deliveries
                   (organization_id, endpoint_id, event_id, event_type, payload, idempotency_key)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, delivery_uid::text AS uid
            """,
            [org_id, endpoint["id"], event_id, event_type, json.dumps(body), key])
        row = cur.fetchone()
        if not row:
            continue          # Already queued. The relay ran twice; it sends once.
        # The body names its own delivery id, which is only known after the
        # insert. Rewriting it here keeps the id a receiver deduplicates on
        # identical to the one in the header and in the ops view.
        body["id"] = row["uid"]
        cur.execute("UPDATE webhook_deliveries SET payload = %s::jsonb WHERE id = %s",
                    [json.dumps(body), row["id"]])
        queued += 1
    return queued


def enqueue_ping(cur, *, org_id: int, endpoint_id: int, endpoint_uid: str) -> str:
    """A test delivery, so a firm can prove their receiver works before anything real flows."""
    import uuid

    key = f"{endpoint_uid}:ping:{uuid.uuid4()}"
    cur.execute(
        """
        INSERT INTO webhook_deliveries
               (organization_id, endpoint_id, event_type, payload, idempotency_key)
        VALUES (%s, %s, 'webhook.test', '{}'::jsonb, %s)
        RETURNING id, delivery_uid::text AS uid
        """,
        [org_id, endpoint_id, key])
    row = cur.fetchone()
    cur.execute("UPDATE webhook_deliveries SET payload = %s::jsonb WHERE id = %s",
                [json.dumps(payload_mod.ping(row["uid"])), row["id"]])
    return row["uid"]


# ---------------------------------------------------------------------------
# The relay
# ---------------------------------------------------------------------------

def _claim(limit: int) -> list[dict[str, Any]]:
    """Take a lease on due deliveries by pushing `available_at` forward.

    `FOR UPDATE SKIP LOCKED` keeps two relays off the same row inside the
    transaction; moving `available_at` keeps them off it afterwards, while the
    HTTP request is in flight and no row is locked.
    """
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            WITH due AS (
                SELECT d.id
                  FROM webhook_deliveries d
                 WHERE d.state = 'pending' AND d.available_at <= NOW()
                 ORDER BY d.available_at, d.id
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
            )
            UPDATE webhook_deliveries d
               SET available_at = NOW() + make_interval(secs => %s)
              FROM due
             WHERE d.id = due.id
            RETURNING d.id, d.delivery_uid::text AS uid, d.organization_id, d.endpoint_id,
                      d.event_type, d.payload, d.attempts
            """,
            [max(1, int(limit)), LEASE_SECONDS])
        rows = [dict(r) for r in cur.fetchall()]
    return rows


def _endpoint(endpoint_id: int) -> dict[str, Any] | None:
    return fetch_one(
        """
        SELECT id, endpoint_uid::text AS uid, organization_id, url, status, secret_version,
               consecutive_failures
          FROM webhook_endpoints WHERE id = %s
        """,
        [endpoint_id])


def _record_attempt(cur, row: dict[str, Any], *, outcome: str, error_code: str | None,
                    status: int | None, duration_ms: int | None, secret_version: int | None) -> None:
    cur.execute(
        """
        INSERT INTO webhook_attempts
               (organization_id, delivery_id, attempt_no, outcome, error_code,
                response_status, duration_ms, secret_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [row["organization_id"], row["id"], int(row["attempts"]) + 1, outcome,
         error_code, status, duration_ms, secret_version])


def _settle_sent(row: dict[str, Any], *, status: int, duration_ms: int, secret_version: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE webhook_deliveries
               SET state = 'sent', attempts = attempts + 1, sent_at = NOW(),
                   response_status = %s, duration_ms = %s, last_error_code = NULL
             WHERE id = %s
            """,
            [status, duration_ms, row["id"]])
        _record_attempt(cur, row, outcome="sent", error_code=None, status=status,
                        duration_ms=duration_ms, secret_version=secret_version)
        cur.execute(
            """
            UPDATE webhook_endpoints
               SET consecutive_failures = 0, last_success_at = NOW(), last_error_code = NULL
             WHERE id = %s
            """,
            [row["endpoint_id"]])


def _settle_failure(row: dict[str, Any], *, code: str, status: int | None, duration_ms: int | None,
                    secret_version: int | None, terminal: bool) -> None:
    """Back off, or give up. `refused` is terminal and is not a failure of the endpoint.

    A guard refusal or a missing signing key says the configuration is wrong,
    not that the receiver is down — retrying cannot help, and counting it
    against the endpoint's health would disable it for something it did not do.
    """
    attempts = int(row["attempts"]) + 1
    state = "refused" if terminal else ("dead" if attempts >= MAX_ATTEMPTS else "pending")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE webhook_deliveries
               SET state = %s, attempts = %s, last_error_code = %s,
                   response_status = %s, duration_ms = %s,
                   available_at = CASE WHEN %s = 'pending'
                                       THEN NOW() + make_interval(secs => %s)
                                       ELSE available_at END
             WHERE id = %s
            """,
            [state, attempts, code, status, duration_ms, state,
             backoff_seconds(attempts), row["id"]])
        _record_attempt(cur, row, outcome="refused" if terminal else "failed", error_code=code,
                        status=status, duration_ms=duration_ms, secret_version=secret_version)
        if terminal:
            return
        cur.execute(
            """
            UPDATE webhook_endpoints
               SET consecutive_failures = consecutive_failures + 1,
                   last_failure_at = NOW(), last_error_code = %s,
                   status = CASE WHEN consecutive_failures + 1 >= %s THEN 'disabled' ELSE status END,
                   disabled_reason = CASE WHEN consecutive_failures + 1 >= %s
                                          THEN 'Switched off after ' || (consecutive_failures + 1)
                                               || ' deliveries in a row did not arrive.'
                                          ELSE disabled_reason END
             WHERE id = %s
            """,
            [code, DISABLE_AFTER, DISABLE_AFTER, row["endpoint_id"]])


def _send(endpoint: dict[str, Any], row: dict[str, Any]) -> tuple[int, int]:
    """Make the request. Returns (status, duration_ms). Raises on anything else."""
    import time

    import httpx

    from Backend.config import get_settings

    # Checked again, now, against this moment's DNS. A name that was public an
    # hour ago is not necessarily public now, and `pinned()` then makes the
    # connection go to the address that was just checked.
    target = guard.resolve(endpoint["url"])
    secret = secrets.derive(endpoint["uid"], endpoint["secret_version"])

    body = json.dumps(row["payload"], separators=(",", ":"), sort_keys=True).encode("utf-8")
    header, _ = signing.sign(secret, body)
    url, host = guard.pinned(target)

    started = time.monotonic()
    with httpx.Client(timeout=get_settings().webhook_timeout_s, follow_redirects=False) as client:
        response = client.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "Host": host,
                "User-Agent": "Madhav.ai-Webhooks/1.0",
                signing.HEADER: header,
                "Madhav-Delivery-Id": row["uid"],
                "Madhav-Event-Type": row["event_type"],
                "Madhav-Delivery-Attempt": str(int(row["attempts"]) + 1),
                "Madhav-Secret-Version": str(endpoint["secret_version"]),
            },
            # TLS is verified against the real hostname even though the
            # connection is to a pinned address.
            extensions={"sni_hostname": host},
        )
    duration_ms = int((time.monotonic() - started) * 1000)
    # A redirect is not followed and not treated as success: following one
    # would walk straight past every check `guard` just made.
    if response.status_code >= 300:
        raise httpx.HTTPStatusError(f"status {response.status_code}",
                                    request=response.request, response=response)
    return response.status_code, duration_ms


def deliver_due(limit: int | None = None) -> dict[str, Any]:
    """Send every due webhook. The maintenance step, and safe to call concurrently."""
    if not installed():
        return {"skipped": "not_installed"}
    rows = _claim(limit or DEFAULT_BATCH)
    sent = failed = refused = 0
    for row in rows:
        endpoint = _endpoint(row["endpoint_id"])
        if endpoint is None or endpoint["status"] != "active":
            _settle_failure(row, code="endpoint_inactive", status=None, duration_ms=None,
                            secret_version=None, terminal=True)
            refused += 1
            continue
        try:
            status, duration_ms = _send(endpoint, row)
        except Exception as exc:  # noqa: BLE001 - the class is kept, the message is not
            import httpx

            # `error_code`, not `code`: `scratchpad/logging_check.py` treats a
            # name from its sensitive set as text a person typed wherever it
            # reaches a logger, and `code` is in that set because elsewhere it
            # means a one-time code. This one is a fixed error class, and
            # saying so in the name is better than an allowlist entry, which
            # would be a standing exemption for the whole file.
            error_code = classify(exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            terminal = isinstance(exc, (guard.Refused, secrets.NoSigningKey))
            if isinstance(exc, httpx.HTTPStatusError) and status is not None:
                error_code = f"http_{status}"
                # 4xx other than 408/429 means the receiver understood and
                # refused. Retrying a rejected body 6 times changes nothing.
                terminal = 400 <= status < 500 and status not in (408, 429)
            _settle_failure(row, code=error_code, status=status, duration_ms=None,
                            secret_version=endpoint["secret_version"], terminal=terminal)
            log.warning("webhook delivery %s failed: %s", row["uid"], error_code)
            refused += 1 if terminal else 0
            failed += 0 if terminal else 1
            continue
        _settle_sent(row, status=status, duration_ms=duration_ms,
                     secret_version=endpoint["secret_version"])
        sent += 1
    return {"claimed": len(rows), "sent": sent, "failed": failed, "refused": refused}


def backlog() -> dict[str, Any]:
    """What is waiting and what gave up — for the ops view and for alerting."""
    if not installed():
        return {"installed": False}
    rows = fetch_all(
        "SELECT state, count(*) AS n FROM webhook_deliveries GROUP BY state")
    counts = {r["state"]: int(r["n"]) for r in rows}
    oldest = fetch_one(
        "SELECT min(created_at) AS at FROM webhook_deliveries WHERE state = 'pending'")
    return {
        "installed": True,
        "pending": counts.get("pending", 0),
        "sent": counts.get("sent", 0),
        "dead": counts.get("dead", 0),
        "refused": counts.get("refused", 0),
        "oldest_pending": (oldest or {}).get("at"),
    }
