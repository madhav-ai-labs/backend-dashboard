"""Legal hold: preservation that outranks every retention rule.

    place(p, matter_uid=..., title=..., reason=...)  -> a hold
    release(p, hold_uid, reason=...)                 -> released
    list_holds(p)                                    -> the organization's holds
    blocks(resource)                                 -> is this item held?

What a hold does: it stops deletion and purging. What it deliberately does
**not** do: hide anything. It is absent from `scope_sql` entirely, so held work
stays listable, readable and exportable — a preservation obligation that made
evidence unreachable would be the opposite of preservation.

A hold survives everything: a reduced entitlement, an expired contract, a
terminated organization, and a platform operator's own purge. The only way past
one is to release it, which is itself audited.

Granularity is the matter, because that is how a legal obligation actually
arrives ("preserve everything on this case"). `legal_hold_items` carries
resource-level holds for the narrower case.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from Backend.authz import audit as authz_audit, clock, resources as res
from Backend.authz.guard import require_capability
from Backend.authz.principal import Principal, bump_versions
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.notifications.security import notify_security


class HoldError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _firm(p: Principal) -> int:
    if p.context is None:
        raise HoldError("invalid", "Sign in to manage legal holds.", status=403)
    return int(p.context.id)


def _governs(p: Principal) -> None:
    """`policy.manage` in a firm; the owner in a Personal workspace.

    A sole practitioner under a preservation order needs to be able to record
    one, and the engine grants a personal context no `policy.manage` — it
    authorizes that context by ownership instead.
    """
    if p.personal_owner:
        return
    require_capability("policy.manage", who=p)


def place(p: Principal, *, title: str, reason: str, matter_uid: str | None = None,
          resources: list[dict] | None = None, reference: str | None = None,
          until: datetime | None = None) -> dict[str, Any]:
    """Place a hold over a matter (or specific items inside one).

    `policy.manage` holds this: deciding that material must be preserved is a
    governance act, not a matter-level one.
    """
    org = _firm(p)
    _governs(p)
    title = (title or "").strip()
    if not 3 <= len(title) <= 200:
        raise HoldError("invalid", "A hold needs a title of 3 to 200 characters.", status=422)
    if len((reason or "").strip()) < 10:
        raise HoldError("invalid", "Record why this material must be preserved (10 characters or more).",
                        status=422)
    matter_id = None
    if matter_uid:
        matter = res.matter(matter_uid)
        if matter is None or matter.org_id != org:
            raise HoldError("not_found", "No such matter.", status=404)
        matter_id = matter.id
    items = _resolve_items(org, resources or [])
    if matter_id is None and not items:
        raise HoldError("invalid", "A hold needs a matter or at least one item.", status=422)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO legal_holds (organization_id, title, reason, matter_id, reference, until, placed_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id, hold_uid::text AS uid, placed_at
            """,
            [org, title, reason.strip(), matter_id, (reference or "").strip() or None, until, p.user_id],
        )
        hold = dict(cur.fetchone())
        for item in items:
            cur.execute(
                "INSERT INTO legal_hold_items (hold_id, resource_type, resource_id) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING", [hold["id"], item["type"], item["id"]])
        if matter_id is not None:
            # Mirrored onto the matter so every resolver carries the hold with
            # no extra query — the engine reads it on the hot path.
            cur.execute("UPDATE workspace_matters SET legal_hold_id = %s, legal_hold_until = %s WHERE id = %s",
                        [hold["id"], until, matter_id])
        notify_security(cur, "legal_hold_placed", organization_id=org, roles=("owner", "admin"),
                        actor_name=None, link="/settings/retention", entity_type="legal_hold",
                        entity_uid=hold["uid"])
        authz_audit.change(cur, p, "LEGAL_HOLD_PLACED", organization_id=org, resource_type="legal_hold",
                           resource_id=hold["uid"], action="policy.manage", reason=reason.strip(),
                           matter_id=matter_id,
                           new={"title": title, "matter_uid": matter_uid, "items": len(items),
                                "until": until.isoformat() if until else None})
        bump_versions(cur, f"org:{org}")
    return to_jsonable({"uid": hold["uid"], "title": title, "matter_uid": matter_uid,
                        "items": len(items), "until": until, "status": "active"})


def release(p: Principal, hold_uid: str, *, reason: str) -> dict[str, Any]:
    """Release a hold. Audited, because this is what makes deletion possible again."""
    org = _firm(p)
    _governs(p)
    if len((reason or "").strip()) < 10:
        raise HoldError("invalid", "Record why the hold is being released.", status=422)
    hold = _hold(org, hold_uid)
    if hold["status"] != "active":
        raise HoldError("conflict", "That hold is already released.", status=409)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE legal_holds SET status = 'released', released_by = %s, released_at = NOW(), "
            "release_reason = %s WHERE id = %s", [p.user_id, reason.strip(), hold["id"]])
        if hold.get("matter_id"):
            # Only clear the matter's mirror if no other active hold covers it.
            cur.execute(
                """
                UPDATE workspace_matters m
                   SET legal_hold_id = other.id, legal_hold_until = other.until
                  FROM (SELECT id, until FROM legal_holds
                         WHERE matter_id = %s AND status = 'active' AND id <> %s
                         ORDER BY id LIMIT 1) AS other
                 WHERE m.id = %s
                """,
                [hold["matter_id"], hold["id"], hold["matter_id"]])
            cur.execute(
                "UPDATE workspace_matters SET legal_hold_id = NULL, legal_hold_until = NULL "
                "WHERE id = %s AND NOT EXISTS (SELECT 1 FROM legal_holds WHERE matter_id = %s "
                "AND status = 'active' AND id <> %s)",
                [hold["matter_id"], hold["matter_id"], hold["id"]])
        notify_security(cur, "legal_hold_released", organization_id=org, roles=("owner", "admin"),
                        link="/settings/retention", entity_type="legal_hold", entity_uid=hold_uid)
        authz_audit.change(cur, p, "LEGAL_HOLD_RELEASED", organization_id=org, resource_type="legal_hold",
                           resource_id=hold_uid, action="policy.manage", reason=reason.strip(),
                           matter_id=hold.get("matter_id"), previous={"status": "active"},
                           new={"status": "released"})
        bump_versions(cur, f"org:{org}")
    return {"uid": hold_uid, "status": "released"}


def list_holds(p: Principal, *, include_released: bool = False) -> list[dict[str, Any]]:
    org = _firm(p)
    _governs(p)
    where = ["h.organization_id = %s"]
    params: list[Any] = [org]
    if not include_released:
        where.append("h.status = 'active'")
    rows = fetch_all(
        f"""
        SELECT h.hold_uid::text AS uid, h.title, h.reason, h.reference, h.status, h.until, h.placed_at,
               h.released_at, h.release_reason, m.matter_uid::text AS matter_uid, m.title AS matter_title,
               (SELECT count(*) FROM legal_hold_items i WHERE i.hold_id = h.id) AS items,
               (SELECT COALESCE(u.full_name, u.email) FROM app_users u WHERE u.id = h.placed_by) AS placed_by
        FROM legal_holds h LEFT JOIN workspace_matters m ON m.id = h.matter_id
        WHERE {' AND '.join(where)} ORDER BY h.placed_at DESC
        """,
        params,
    )
    return to_jsonable([dict(r) for r in rows])


def blocks(resource_type: str, resource_id: int, *, matter_id: int | None = None) -> dict[str, Any] | None:
    """The active hold covering this item, if any.

    Checked by the delete and purge paths. The engine already has the matter's
    hold on the resource's state; this is the authoritative read for the one
    operation that would destroy something.
    """
    now = clock.now()
    row = fetch_one(
        """
        SELECT h.id, h.hold_uid::text AS uid, h.title, h.until
        FROM legal_holds h
        WHERE h.status = 'active' AND (h.until IS NULL OR h.until > %s)
          AND (
                (%s IS NOT NULL AND h.matter_id = %s)
             OR EXISTS (SELECT 1 FROM legal_hold_items i WHERE i.hold_id = h.id
                         AND i.resource_type = %s AND i.resource_id = %s)
          )
        ORDER BY h.id LIMIT 1
        """,
        [now, matter_id, matter_id, resource_type, resource_id],
    )
    return dict(row) if row else None


def _hold(org: int, hold_uid: str) -> dict[str, Any]:
    try:
        row = fetch_one("SELECT id, hold_uid::text AS uid, status, matter_id FROM legal_holds "
                        "WHERE organization_id = %s AND hold_uid::text = %s", [org, hold_uid])
    except Exception:
        row = None
    if row is None:
        raise HoldError("not_found", "No such hold.", status=404)
    return dict(row)


def _resolve_items(org: int, items: list[dict]) -> list[dict[str, Any]]:
    out = []
    for item in items[:500]:
        rtype = (item.get("type") or "").strip()
        uid = (item.get("uid") or "").strip()
        target = res.by_type(rtype, uid) if rtype and uid else None
        if target is None or target.org_id != org or target.id is None:
            raise HoldError("not_found", "One of those items does not exist here.", status=404)
        out.append({"type": rtype, "id": int(target.id)})
    return out
