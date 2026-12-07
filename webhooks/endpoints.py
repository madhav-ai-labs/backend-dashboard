"""Managing where a firm's automation listens. The authorized half.

`delivery.py` writes and sends and knows nothing about who is asking. This is
the part the API calls: it decides whether this principal may administer the
organization's integrations, and it is where the two rules that are easy to get
wrong live.

## The secret is shown exactly once, and is never readable again

Command Center specification §18: *"Show an API secret only once at creation…
Never retrieve or display an existing secret."* That is free here — there is no
stored secret to retrieve (`secrets.py` derives it), so "never display an
existing secret" is not a discipline anyone has to keep. A firm that loses
theirs rotates, which is the right answer anyway.

## Why this does not call `authz/admin.py::_firm`

`_firm` refuses a Personal workspace, and is the reason a solo advocate cannot
switch client messaging on today — a gap recorded for the founder rather than
quietly fixed. This module reads the context directly instead, exactly as
`client_comms/updates.py` does, and lets the capability engine decide. A solo
advocate with `integration.manage` can therefore configure a webhook even
though they cannot yet change their own policy, which is inconsistent — and the
inconsistency is an argument for fixing `_firm`, not for copying it into a
second place.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz import guard
from Backend.authz.guard import require_capability
from Backend.client_comms import catalog
from Backend.db import db_cursor, fetch_all, fetch_one
from Backend.webhooks import delivery, guard as ssrf, secrets

log = logging.getLogger("madhav.webhooks")

EVENT = "INTEGRATION_CHANGED"

#: A firm may not subscribe to a name the catalog does not define, plus the
#: test type, which carries nothing.
def known_types() -> tuple[str, ...]:
    return tuple(sorted(catalog.REGISTRY)) + ("webhook.test",)


class WebhookError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code          # invalid | not_found | conflict | not_installed | not_configured
        self.message = message


def _require_installed() -> None:
    if not delivery.installed():
        raise WebhookError("not_installed",
                           "Outbound webhooks are not set up on this deployment.")


def _org_id(p) -> int:
    context = getattr(p, "context", None)
    if context is None or getattr(context, "id", None) is None:
        raise WebhookError("invalid", "This is available inside a workspace.")
    return int(context.id)


def _row(org_id: int, uid: str) -> dict[str, Any]:
    row = fetch_one(
        """
        SELECT id, endpoint_uid::text AS uid, organization_id, url, description, event_types,
               status, disabled_reason, secret_version, secret_rotated_at,
               consecutive_failures, last_success_at, last_failure_at, last_error_code,
               created_at, updated_at, version
          FROM webhook_endpoints
         WHERE endpoint_uid = %s AND organization_id = %s
        """,
        [uid, org_id])
    if not row:
        # Scoped by organization in the query, so another tenant's endpoint is
        # not found rather than forbidden -- the same answer as one that does
        # not exist, which is what stops the API confirming it exists.
        raise WebhookError("not_found", "That endpoint is not recorded.")
    return row


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "uid": row["uid"],
        "url": row["url"],
        "description": row["description"],
        "eventTypes": list(row["event_types"] or []),
        "status": row["status"],
        "disabledReason": row["disabled_reason"],
        "secretVersion": row["secret_version"],
        "secretRotatedAt": row["secret_rotated_at"],
        "consecutiveFailures": row["consecutive_failures"],
        "lastSuccessAt": row["last_success_at"],
        "lastFailureAt": row["last_failure_at"],
        "lastErrorCode": row["last_error_code"],
        "createdAt": row["created_at"],
        "version": row["version"],
    }


def _clean_types(values: Any) -> list[str]:
    if not isinstance(values, list):
        raise WebhookError("invalid", "Choose which events this endpoint should receive.")
    known = set(known_types())
    chosen = sorted({str(v).strip() for v in values if str(v).strip()})
    unknown = [v for v in chosen if v not in known]
    if unknown:
        raise WebhookError("invalid", f"Not an event this product sends: {unknown[0]}.")
    if not chosen:
        raise WebhookError("invalid",
                           "Choose at least one event. An endpoint with none receives nothing.")
    return chosen


def config(p=None) -> dict[str, Any]:
    """What the settings screen needs before it renders anything."""
    p = p or guard.principal()
    installed = delivery.installed()
    return {
        "installed": installed,
        # A deployment with no signing key cannot sign, so the screen says so
        # instead of letting a firm configure an endpoint that will only ever
        # produce `refused` deliveries.
        "signingConfigured": secrets.configured(),
        "allowed": guard.allowed_capability("integration.manage", p),
        "eventTypes": [
            {"eventType": e["event_type"], "describe": e["describe"], "category": e["category"]}
            for e in catalog.describe_all()
        ] + [{"eventType": "webhook.test", "describe": "A test delivery you send yourself.",
              "category": "diagnostic"}],
        "signature": {
            "header": "Madhav-Signature",
            "toleranceSeconds": 300,
            "algorithm": "HMAC-SHA256 over the raw request body, prefixed with the timestamp.",
        },
    }


def list_endpoints(p=None) -> dict[str, Any]:
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    rows = fetch_all(
        """
        SELECT id, endpoint_uid::text AS uid, organization_id, url, description, event_types,
               status, disabled_reason, secret_version, secret_rotated_at,
               consecutive_failures, last_success_at, last_failure_at, last_error_code,
               created_at, updated_at, version
          FROM webhook_endpoints
         WHERE organization_id = %s
         ORDER BY created_at DESC
        """,
        [org_id])
    return {"results": [_public(r) for r in rows], "backlog": delivery.backlog()}


def create(url: str, *, description: str = "", event_types: Any = None, p=None) -> dict[str, Any]:
    """Register an endpoint. Returns the row **and the secret, once**."""
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    if not secrets.configured():
        raise WebhookError("not_configured",
                           "This deployment has no webhook signing key, so deliveries could not "
                           "be signed. Nothing has been saved.")
    chosen = _clean_types(event_types)
    try:
        target = ssrf.resolve(url)
    except ssrf.Refused as exc:
        raise WebhookError("invalid", str(exc)) from None

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT 1 FROM webhook_endpoints WHERE organization_id = %s AND url = %s",
                    [org_id, target.url])
        if cur.fetchone():
            raise WebhookError("conflict", "That address is already registered.")
        cur.execute(
            """
            INSERT INTO webhook_endpoints
                   (organization_id, url, description, event_types, created_by_user_id)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING endpoint_uid::text AS uid, secret_version
            """,
            [org_id, target.url, str(description or "")[:200], chosen, getattr(p, "user_id", None)])
        row = cur.fetchone()
        # Before anything can leave for this address: that it was registered,
        # by whom, and for which events. The URL is recorded; the secret is
        # not, because there is nothing to record.
        authz_audit.change(cur, p, EVENT, organization_id=org_id, resource_type="webhook_endpoint",
                           resource_id=row["uid"], action="webhook.create",
                           metadata={"url": target.url, "event_types": chosen})
    secret = secrets.derive(row["uid"], row["secret_version"])
    return {
        "endpoint": _public(_row(org_id, row["uid"])),
        # Shown once. There is no route that returns this again.
        "secret": secret,
        "secretNotice": "Copy this now. It is not stored and cannot be shown again — "
                        "if it is lost, rotate the endpoint for a new one.",
    }


def update(uid: str, changes: dict[str, Any], *, expected_version: int | None = None,
           p=None) -> dict[str, Any]:
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    row = _row(org_id, uid)
    if expected_version is not None and int(expected_version) != int(row["version"]):
        raise WebhookError("conflict", "Someone else changed this endpoint. Reload and try again.")

    sets: list[str] = []
    args: list[Any] = []
    recorded: dict[str, Any] = {}

    if "url" in changes:
        try:
            target = ssrf.resolve(changes["url"])
        except ssrf.Refused as exc:
            raise WebhookError("invalid", str(exc)) from None
        sets.append("url = %s")
        args.append(target.url)
        recorded["url"] = target.url
    if "description" in changes:
        sets.append("description = %s")
        args.append(str(changes["description"] or "")[:200])
    if "eventTypes" in changes:
        chosen = _clean_types(changes["eventTypes"])
        sets.append("event_types = %s")
        args.append(chosen)
        recorded["event_types"] = chosen
    if "status" in changes:
        status = str(changes["status"])
        if status not in ("active", "paused"):
            # 'disabled' is the server's to set, not the firm's: re-enabling is
            # what `status: active` is for, and it clears the reason with it.
            raise WebhookError("invalid", "An endpoint can be set active or paused.")
        sets.append("status = %s")
        args.append(status)
        sets.append("disabled_reason = NULL")
        sets.append("consecutive_failures = 0")
        recorded["status"] = status

    if not sets:
        return _public(row)
    sets.append("updated_at = NOW()")
    sets.append("version = version + 1")
    with db_cursor(commit=True) as cur:
        cur.execute(f"UPDATE webhook_endpoints SET {', '.join(sets)} WHERE id = %s",
                    [*args, row["id"]])
        authz_audit.change(cur, p, EVENT, organization_id=org_id, resource_type="webhook_endpoint",
                           resource_id=uid, action="webhook.update", new=recorded)
    return _public(_row(org_id, uid))


def rotate(uid: str, *, p=None) -> dict[str, Any]:
    """A new secret. The previous one stops verifying immediately."""
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    row = _row(org_id, uid)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE webhook_endpoints
               SET secret_version = secret_version + 1, secret_rotated_at = NOW(),
                   updated_at = NOW(), version = version + 1
             WHERE id = %s
            RETURNING secret_version
            """,
            [row["id"]])
        version = cur.fetchone()["secret_version"]
        authz_audit.change(cur, p, EVENT, organization_id=org_id, resource_type="webhook_endpoint",
                           resource_id=uid, action="webhook.rotate",
                           metadata={"secret_version": version})
    return {
        "endpoint": _public(_row(org_id, uid)),
        "secret": secrets.derive(uid, version),
        "secretNotice": "The previous secret stopped working the moment this was created. "
                        "Update your receiver before the next delivery.",
    }


def remove(uid: str, *, p=None) -> dict[str, Any]:
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    row = _row(org_id, uid)
    with db_cursor(commit=True) as cur:
        # The delivery history goes with it (ON DELETE CASCADE). That is the
        # right answer for a record of what was sent to an address the firm has
        # removed: the audit trail of *the decision* stays in `audit_events`.
        cur.execute("DELETE FROM webhook_endpoints WHERE id = %s", [row["id"]])
        authz_audit.change(cur, p, EVENT, organization_id=org_id, resource_type="webhook_endpoint",
                           resource_id=uid, action="webhook.delete",
                           metadata={"url": row["url"]})
    return {"removed": True}


def send_test(uid: str, *, p=None) -> dict[str, Any]:
    """Queue a test delivery. It goes out on the next relay pass."""
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    row = _row(org_id, uid)
    if row["status"] != "active":
        raise WebhookError("invalid", "Set the endpoint active before testing it.")
    with db_cursor(commit=True) as cur:
        delivery_uid = delivery.enqueue_ping(cur, org_id=org_id, endpoint_id=row["id"],
                                             endpoint_uid=row["uid"])
    return {"deliveryUid": delivery_uid,
            "note": "Queued. It is sent within a minute; the history below will show the result."}


def deliveries(uid: str, *, limit: int = 30, p=None) -> dict[str, Any]:
    """Recent deliveries to this endpoint, with each one's attempts."""
    p = p or guard.principal()
    _require_installed()
    require_capability("integration.manage", who=p)
    org_id = _org_id(p)
    row = _row(org_id, uid)
    rows = fetch_all(
        """
        SELECT d.delivery_uid::text AS uid, d.event_type, d.state, d.attempts,
               d.last_error_code, d.response_status, d.duration_ms,
               d.created_at, d.sent_at, d.available_at
          FROM webhook_deliveries d
         WHERE d.endpoint_id = %s
         ORDER BY d.created_at DESC
         LIMIT %s
        """,
        [row["id"], max(1, min(int(limit), 100))])
    return {
        "results": [
            {
                "uid": r["uid"], "eventType": r["event_type"], "state": r["state"],
                "attempts": r["attempts"], "errorCode": r["last_error_code"],
                "responseStatus": r["response_status"], "durationMs": r["duration_ms"],
                "createdAt": r["created_at"], "sentAt": r["sent_at"],
                "nextAttemptAt": r["available_at"] if r["state"] == "pending" else None,
            }
            for r in rows
        ],
    }
