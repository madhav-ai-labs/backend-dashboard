"""§33 — the immutable audit stream.

Two guarantees, one from the database and one from arithmetic:

* **Append-only.** A trigger refuses UPDATE and DELETE on `audit_events`.
* **Tamper-evident.** Each row stores the sha256 of the previous row for the same
  tenant, over a canonical serialisation of its own fields. Editing or removing
  a row — even by someone who can disable the trigger — breaks every hash after
  it, and `verify_chain` says exactly where.

`write` takes the caller's cursor, so an audit event commits (or rolls back) in
the same transaction as the job or outbox write that caused it: an event can
never describe something that did not happen, or be missing for something that
did.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from Backend.db import as_jsonb, db_cursor, fetch_all, to_jsonable
from Backend.orchestration.contracts import AuditEventType

GENESIS = "genesis"

#: Structured authorization fields (schema/authorization.sql).
EXTRA_FIELDS: tuple[str, ...] = (
    "actor_type", "matter_id", "feature", "action", "decision", "reason_code", "permission_source",
    "target_user_id", "previous_state", "new_state", "session_uid", "policy_version", "correlation_id",
)
_JSON_FIELDS = frozenset({"previous_state", "new_state"})


def _canonical(fields: dict[str, Any]) -> str:
    return json.dumps(to_jsonable(fields), sort_keys=True, separators=(",", ":"), default=str)


def _digest(prev_hash: str, fields: dict[str, Any]) -> str:
    return hashlib.sha256(f"{prev_hash}\x1f{_canonical(fields)}".encode("utf-8")).hexdigest()


def write(
    cur,
    event_type: AuditEventType | str,
    *,
    organization_id: int | None,
    actor_id: int | None = None,
    resource_type: str | None = None,
    resource_id: str | int | None = None,
    request_id: int | None = None,
    job_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    **extra: Any,
) -> str:
    """Append one event inside the caller's transaction. Returns its hash.

    `extra` carries the structured authorization fields (`EXTRA_FIELDS`): the
    actor type, matter, feature, action, decision, reason code, permission
    source, target user, previous and new state, session, policy version and
    correlation id. Each is hashed only when set, so rows written before these
    fields existed still verify.
    """
    tenant = organization_id if organization_id is not None else 0
    # Serialise writers per tenant so two concurrent events cannot both chain
    # onto the same predecessor. Released when the caller's transaction ends.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"audit:{tenant}"])
    cur.execute(
        "SELECT hash FROM audit_events WHERE COALESCE(organization_id, 0) = %s ORDER BY id DESC LIMIT 1",
        [tenant],
    )
    row = cur.fetchone()
    prev_hash = (row["hash"] if isinstance(row, dict) else row[0]) if row else GENESIS
    fields = {
        "organization_id": organization_id,
        "actor_id": actor_id,
        "event_type": str(event_type),
        "resource_type": resource_type,
        "resource_id": None if resource_id is None else str(resource_id),
        "request_id": request_id,
        "job_id": job_id,
        "metadata": metadata or {},
    }
    unknown = set(extra) - set(EXTRA_FIELDS)
    if unknown:
        raise ValueError(f"unknown audit fields: {sorted(unknown)}")
    if extra.get("correlation_id") is None:
        # Writers that have no principal to hand (a legacy `audit_event`, a
        # refusal recorded outside a transaction) still belong to a request.
        from Backend.security.request_context import get_request_id

        extra["correlation_id"] = get_request_id()
    set_extra = {k: v for k, v in extra.items() if v is not None}
    fields.update(set_extra)
    digest = _digest(prev_hash, fields)
    columns = ["organization_id", "actor_id", "event_type", "resource_type", "resource_id", "request_id",
               "job_id", "metadata", "prev_hash", "hash"] + list(set_extra)
    values = [organization_id, actor_id, str(event_type), resource_type, fields["resource_id"], request_id,
              job_id, as_jsonb(to_jsonable(metadata or {})), prev_hash, digest]
    for key, value in set_extra.items():
        values.append(as_jsonb(to_jsonable(value)) if key in _JSON_FIELDS else value)
    cur.execute(
        f"INSERT INTO audit_events ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})",
        values,
    )
    return digest


def record(event_type: AuditEventType | str, **kw: Any) -> str | None:
    """Append an event in its own transaction. Never raises into a product flow."""
    try:
        with db_cursor(commit=True) as cur:
            return write(cur, event_type, **kw)
    except Exception:
        return None


def verify_chain(organization_id: int | None, *, cur=None) -> dict[str, Any]:
    """Recompute a tenant's chain. `ok` False names the first row that does not verify.

    `cur` verifies inside a caller's transaction (what the trust check uses to
    prove a tampered row is caught without ever committing the tampering).
    """
    tenant = organization_id if organization_id is not None else 0
    sql = f"""
        SELECT id, organization_id, actor_id, event_type, resource_type, resource_id, request_id, job_id,
               metadata, prev_hash, hash, {', '.join(EXTRA_FIELDS)}
        FROM audit_events WHERE COALESCE(organization_id, 0) = %s ORDER BY id
    """
    if cur is not None:
        cur.execute(sql, [tenant])
        rows = [dict(r) for r in cur.fetchall()]
    else:
        rows = fetch_all(sql, [tenant])
    prev = GENESIS
    for r in rows:
        fields = {k: r[k] for k in ("organization_id", "actor_id", "event_type", "resource_type", "resource_id",
                                    "request_id", "job_id", "metadata")}
        fields.update({k: r[k] for k in EXTRA_FIELDS if r.get(k) is not None})
        if r["prev_hash"] != prev or _digest(prev, fields) != r["hash"]:
            return {"ok": False, "checked": len(rows), "first_bad_id": r["id"]}
        prev = r["hash"]
    return {"ok": True, "checked": len(rows), "first_bad_id": None}
