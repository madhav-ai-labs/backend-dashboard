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
) -> str:
    """Append one event inside the caller's transaction. Returns its hash."""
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
    digest = _digest(prev_hash, fields)
    cur.execute(
        """
        INSERT INTO audit_events (organization_id, actor_id, event_type, resource_type, resource_id,
                                  request_id, job_id, metadata, prev_hash, hash)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [organization_id, actor_id, str(event_type), resource_type, fields["resource_id"],
         request_id, job_id, as_jsonb(to_jsonable(metadata or {})), prev_hash, digest],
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
    sql = """
        SELECT id, organization_id, actor_id, event_type, resource_type, resource_id, request_id, job_id,
               metadata, prev_hash, hash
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
        if r["prev_hash"] != prev or _digest(prev, fields) != r["hash"]:
            return {"ok": False, "checked": len(rows), "first_bad_id": r["id"]}
        prev = r["hash"]
    return {"ok": True, "checked": len(rows), "first_bad_id": None}
