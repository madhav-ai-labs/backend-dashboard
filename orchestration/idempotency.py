"""§16 — idempotency keys.

A client sends `Idempotency-Key` with an expensive request. Scoped to
(organisation, operation), recorded on the request row before any work starts:

    first seen                 → proceed, and remember the key
    same key, same payload,
      still running            → the existing request and job (no second run)
      finished                 → the existing request, whose job holds the result
    same key, different payload → 409 conflict — never a silent overwrite
    key older than its TTL     → forgotten; treated as new

The fingerprint is a hash of the canonical payload, so key order and whitespace
in the JSON do not make an identical request look different.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from Backend.orchestration.contracts import OrchestrationError, TenantContext

MAX_KEY_LENGTH = 200


def fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def scope(tenant: TenantContext, operation: str) -> str:
    return f"org:{tenant.organization_id}:{operation}"


@dataclass(frozen=True)
class Replay:
    request: dict[str, Any]


def check(cur, tenant: TenantContext, operation: str, key: str | None, print_: str) -> Replay | None:
    """Inside the submit transaction. Returns a Replay, raises conflict, or None for new work."""
    if not key:
        return None
    key = key.strip()
    if not key or len(key) > MAX_KEY_LENGTH:
        raise OrchestrationError("invalid_input", "Idempotency-Key must be 1–200 characters.")
    # Serialise concurrent first uses of the same key: two tabs double-clicking
    # must not both create work.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"idem:{scope(tenant, operation)}:{key}"])
    cur.execute(
        """
        SELECT id, request_uid, workflow_id, request_fingerprint, status, response, expires_at,
               expires_at < NOW() AS expired
        FROM orch_requests WHERE idempotency_scope = %s AND idempotency_key = %s
        """,
        [scope(tenant, operation), key],
    )
    row = cur.fetchone()
    if not row:
        return None
    row = dict(row)
    if row["expired"]:
        # Release the key so the new request can take it.
        cur.execute("UPDATE orch_requests SET idempotency_key = NULL, updated_at = NOW() WHERE id = %s", [row["id"]])
        return None
    if row["request_fingerprint"] != print_:
        raise OrchestrationError(
            "conflict",
            "This Idempotency-Key was already used for a different request. Use a new key for a new request.",
        )
    return Replay(row)
