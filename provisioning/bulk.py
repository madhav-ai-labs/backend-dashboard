"""Bulk administration, through the same rules as one at a time.

    run(p, kind="invitations", items=[...], idempotency_key=...) -> a run with per-item results

Rule 13 of the spec — "bulk/admin operations must use the same authorization
model" — is made mechanical here rather than promised: each item calls **the
same function** the single-item path calls (`admin.invite`, `admin.assign`,
`retention.schedule`), as the same principal, so the capability check, the
privilege-escalation guard, the ethical wall, the seat reservation and the
audit event are identical. There is no bulk code path that could diverge,
because there is no bulk code path.

What bulk adds is bookkeeping: a run, a row per item, and a per-item result, so
one bad item never rolls back the rest and the caller is told exactly which
ones failed and why. The run is an ordinary `provisioning_runs` row, so the
console shows bulk work beside everything else.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from Backend.authz import audit as authz_audit, entitlements, settings as platform_settings
from Backend.authz.guard import AccessDenied, require_capability
from Backend.authz.principal import Principal
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

log = logging.getLogger("madhav.bulk")

#: How many items one call may carry. A platform setting, so it can be raised
#: for a migration without a release.
DEFAULT_MAX_ITEMS = 200


class BulkError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _max_items() -> int:
    return platform_settings.get_int("bulk.max_items", DEFAULT_MAX_ITEMS)


# ---------------------------------------------------------------------------
# What each kind does to one item — the single-item function, nothing else
# ---------------------------------------------------------------------------

def _invite(p: Principal, item: dict[str, Any]) -> dict[str, Any]:
    from Backend.authz import admin

    return admin.invite(p, email=item.get("email") or "", role_key=item.get("role") or "junior_lawyer",
                        team_uids=item.get("teams"), title=item.get("title"))


def _assign(p: Principal, item: dict[str, Any]) -> dict[str, Any]:
    from Backend.authz import admin

    return admin.assign(p, item.get("matter_uid") or "",
                        subject_type=item.get("subject_type") or "user",
                        subject_uid=item.get("subject_uid") or "",
                        role=item.get("role") or "drafter",
                        features=item.get("features"))


def _archive(p: Principal, item: dict[str, Any]) -> dict[str, Any]:
    from Backend.retention import service as retention

    return retention.schedule(p, item.get("type") or "matter", item.get("uid") or "",
                              state=item.get("state") or "archived", reason=item.get("reason") or "")


#: kind -> (what it does to one item, the capability the caller needs up front
#: or None, the key that identifies an item in the results).
#:
#: `assignments` has no up-front capability on purpose: staffing authority is
#: per matter (`admin.assign` weighs `member.manage` OR the profile's own
#: `assign` verb on that matter, and refuses a walled one), so a batch-level
#: capability check would either be wrong or redundant. The per-item call is
#: the authority, and the allowance below still gates doing it in bulk.
KINDS: dict[str, tuple[Callable[[Principal, dict], dict], str | None, str]] = {
    "invitations": (_invite, "member.manage", "email"),
    "assignments": (_assign, None, "subject_uid"),
    "archive": (_archive, "policy.manage", "uid"),
}


def run(p: Principal, *, kind: str, items: list[dict[str, Any]], idempotency_key: str,
        stop_on_error: bool = False) -> dict[str, Any]:
    """Apply one administrative operation to many items.

    Idempotent through the same unique key provisioning uses: the same call
    twice returns the first run rather than doing it all again. Within a run,
    an item that already succeeded is never repeated.
    """
    if p.context is None:
        raise BulkError("invalid", "Sign in to do that.", status=403)
    spec = KINDS.get(kind)
    if spec is None:
        raise BulkError("invalid", f"Unknown bulk operation '{kind}'.", status=422)
    apply_one, capability, key_field = spec

    org = int(p.context.id)
    # Two gates, exactly as for one item: the capability the operation needs
    # (where it has one that is not per resource), and — because doing it in
    # bulk is itself a feature — the plan's allowance.
    if capability is not None:
        require_capability(capability, who=p)
    entitlements.require_allowance("bulk_admin", who=p)
    if not items:
        raise BulkError("invalid", "There is nothing to do.", status=422)
    if len(items) > _max_items():
        raise BulkError("invalid", f"At most {_max_items()} items at a time.", status=422)
    key = (idempotency_key or "").strip()
    if not 3 <= len(key) <= 200:
        raise BulkError("invalid", "An idempotency key of 3 to 200 characters is required.", status=422)

    run_kind = f"bulk_{kind}"
    existing = fetch_one("SELECT id, run_uid::text AS uid FROM provisioning_runs "
                         "WHERE kind = %s AND idempotency_key = %s AND dry_run = false", [run_kind, key])
    if existing is None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO provisioning_runs (kind, idempotency_key, status, dry_run, organization_id,
                                               requested_by, input)
                VALUES (%s, %s, 'running', false, %s, %s, %s)
                ON CONFLICT (kind, idempotency_key) WHERE dry_run = false DO NOTHING
                RETURNING id, run_uid::text AS uid
                """,
                [run_kind, key, org, p.user_id, as_jsonb({"kind": kind, "count": len(items)})],
            )
            row = cur.fetchone()
            if row is None:
                existing = fetch_one("SELECT id, run_uid::text AS uid FROM provisioning_runs "
                                     "WHERE kind = %s AND idempotency_key = %s AND dry_run = false",
                                     [run_kind, key])
            else:
                existing = dict(row)
                for position, item in enumerate(items):
                    cur.execute(
                        """
                        INSERT INTO provisioning_items (run_id, item_key, position, status, input)
                        VALUES (%s, %s, %s, 'pending', %s)
                        ON CONFLICT (run_id, item_key) DO NOTHING
                        """,
                        [existing["id"], str(item.get(key_field) or f"item-{position}"), position,
                         as_jsonb(item)],
                    )
    run_id = int(existing["id"])
    run_uid = existing["uid"]

    done = {r["item_key"] for r in fetch_all(
        "SELECT item_key FROM provisioning_items WHERE run_id = %s AND status = 'succeeded'", [run_id])}
    succeeded, failed = len(done), 0
    for position, item in enumerate(items):
        item_key = str(item.get(key_field) or f"item-{position}")
        if item_key in done:
            continue
        try:
            result = apply_one(p, item)
            _record(run_id, item_key, "succeeded", result=result)
            succeeded += 1
        except AccessDenied as exc:
            # The engine's own refusal, per item: the walled matter, the
            # escalation attempt, the thing this person cannot touch.
            _record(run_id, item_key, "failed", code=exc.decision.reason, error=exc.public_detail)
            failed += 1
        except Exception as exc:                            # noqa: BLE001 - reported per item
            code = getattr(exc, "code", None) or type(exc).__name__
            _record(run_id, item_key, "failed", code=str(code), error=str(exc))
            failed += 1
        if failed and stop_on_error:
            break

    status = "succeeded" if failed == 0 else ("partial" if succeeded else "failed")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE provisioning_runs SET status = %s, result = %s, finished_at = NOW() WHERE id = %s",
                    [status, as_jsonb({"succeeded": succeeded, "failed": failed}), run_id])
        authz_audit.change(cur, p, "BULK_OPERATION", organization_id=org, resource_type="bulk_run",
                           resource_id=run_uid, action=capability or f"bulk.{kind}",
                           new={"kind": kind, "succeeded": succeeded, "failed": failed})
    return detail(p, run_uid)


def _record(run_id: int, item_key: str, status: str, *, result: dict | None = None,
            code: str | None = None, error: str | None = None) -> None:
    """One item's outcome, in its own transaction.

    Its own, so a failing item cannot roll back the record of the ones that
    worked — which is the whole reason bulk work has per-item results.
    """
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE provisioning_items
               SET status = %s, result = %s, error_code = %s, error = %s
             WHERE run_id = %s AND item_key = %s
            """,
            [status, as_jsonb(to_jsonable(result or {})), code, (error or None) and error[:1000],
             run_id, item_key],
        )


def detail(p: Principal, run_uid: str) -> dict[str, Any]:
    """One run and every item's outcome. Scoped to the caller's own workspace."""
    if p.context is None:
        raise BulkError("not_found", "Not found.", status=404)
    try:
        run = fetch_one(
            "SELECT id, run_uid::text AS uid, kind, status, input, result, created_at, finished_at "
            "FROM provisioning_runs WHERE run_uid::text = %s AND organization_id = %s",
            [run_uid, p.context.id])
    except Exception:
        run = None
    if run is None:
        raise BulkError("not_found", "Not found.", status=404)
    items = fetch_all(
        "SELECT item_key, position, status, error_code, error, result FROM provisioning_items "
        "WHERE run_id = %s ORDER BY position", [run["id"]])
    run = dict(run)
    run.pop("id", None)
    return to_jsonable({**run, "items": [dict(r) for r in items]})


def listing(p: Principal, *, limit: int = 25) -> list[dict[str, Any]]:
    if p.context is None:
        raise BulkError("not_found", "Not found.", status=404)
    rows = fetch_all(
        "SELECT run_uid::text AS uid, kind, status, result, created_at, finished_at "
        "FROM provisioning_runs WHERE organization_id = %s AND kind LIKE 'bulk_%%' "
        "ORDER BY created_at DESC LIMIT %s", [p.context.id, min(max(limit, 1), 100)])
    return to_jsonable([dict(r) for r in rows])
