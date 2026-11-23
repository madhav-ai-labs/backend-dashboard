"""In-app notifications: the feed, its unread count, and the producers.

`notify()` is called from the points that already write -- an event is created,
a document finishes uploading, a matter is added. Like `services.audit`, it is
best-effort: a notification failing is not a reason for an upload to fail.

It swallows everything except `NotAuthenticated`, which means the caller has no
identity at all. Suppressing that turns an out-of-request producer into a silent
no-op -- reporting success and writing nothing -- which is worse than failing.

A notification names a resource, so reading one is an access decision like any
other: the feed shows only notifications about things the reader can open
*now* (access revoked since → the notification disappears), and one about a
resource classified above the organization's preview ceiling says only that
something changed, never what.

IMPORTANT: `type` is an enum key and nothing more. The label, icon and colour
belong to the frontend (`NOTIFICATION_TYPES`), and so do the "2h ago" string
and the Today/Yesterday/Earlier grouping, both derived from `created_at`.
Storing any of that here is how five previous display bugs happened -- a mapper
collapsed frontend variety into one hardcoded value and quietly stripped the
design.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from Backend.auth.context import NotAuthenticated, get_current_context
from Backend.db import db_cursor, execute, fetch_all, fetch_one, to_jsonable

log = logging.getLogger("madhav.notifications")

# Must match the CHECK constraint in schema/notifications.sql and the keys of
# NOTIFICATION_TYPES in the frontend. scratchpad/contract-check.mjs guards the
# other direction.
TYPES = ("hearing", "deadline", "case-update", "mention", "document", "system", "security", "billing")

_SELECT = """
    notification_uid::text AS notification_uid,
    type, title, body, href, entity_type, entity_uid,
    -- This viewer's read state, not the row's: a broadcast is read per person.
    CASE WHEN user_id IS NULL
         THEN (SELECT r.read_at FROM notification_reads r
               WHERE r.notification_id = notifications.id AND r.user_id = %s)
         ELSE read_at END AS read_at,
    created_at
"""


# -- Producing --------------------------------------------------------------

def notify(
    type_: str,
    title: str,
    *,
    body: str = "",
    href: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_uid: Optional[str] = None,
    organization_id: Optional[int] = None,
    user_id: Optional[int] = None,
    dedupe: bool = True,
) -> None:
    """Record something worth telling the user about.

    Best-effort by design: a notification failing is not a reason for an
    upload to fail. The one exception is NotAuthenticated, which means the
    caller has no identity at all -- that is a programming error, not a
    transient failure, and swallowing it turns an out-of-request producer
    into a silent no-op that reports success and writes nothing.
    """
    try:
        if type_ not in TYPES:
            log.warning("Ignoring notification with unknown type %r", type_)
            return
        if organization_id is None or user_id is None:
            ctx = get_current_context()
            organization_id = organization_id if organization_id is not None else int(ctx["organization_id"])
            user_id = user_id if user_id is not None else int(ctx["user_id"])

        # A matter edited five times should not ring the bell five times.
        if entity_type and entity_uid and not _deliverable(organization_id, user_id, entity_type, entity_uid):
            # Delivery re-checks access: nobody is told about what they cannot open.
            return
        if dedupe and entity_type and entity_uid:
            existing = fetch_one(
                """
                SELECT id FROM notifications
                WHERE organization_id = %s AND user_id = %s AND entity_type = %s AND entity_uid = %s AND type = %s
                """,
                [organization_id, user_id, entity_type, entity_uid, type_],
            )
            if existing:
                return

        execute(
            """
            INSERT INTO notifications(organization_id, user_id, type, title, body, href, entity_type, entity_uid)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [organization_id, user_id, type_, title, body or "", href, entity_type, entity_uid],
        )
    except NotAuthenticated:
        # Never swallowed. A script or job that reaches here has no identity,
        # and reporting success while writing nothing is the worst outcome.
        raise
    except Exception as exc:
        # Same rule as services/audit.py -- this must never break a product flow.
        log.debug("notify() suppressed: %s", exc)


def record(cur, *, organization_id: int, user_id: int, type_: str, title: str,
           body: str = "", href: Optional[str] = None) -> int:
    """Write a notification in the caller's transaction and return its id.

    `notify()` above is best-effort by design, and that is right for a product
    flow: an upload must not fail because the bell did not ring. It is wrong
    for a staff action whose whole purpose is the record -- an announcement
    that reports "sent" has to mean a row exists, and `notify()` returns None
    whether it wrote one or swallowed an error.

    So this is the same INSERT with the failure surfaced instead of logged, in
    the caller's cursor so it commits with whatever is recording the delivery.
    No dedupe and no deliverability check: an announcement names no entity, so
    both are no-ops in `notify()` too, and skipping them keeps this honest
    rather than quietly dropping a recipient.
    """
    if type_ not in TYPES:
        raise ValueError(f"unknown notification type {type_!r}")
    cur.execute(
        """
        INSERT INTO notifications (organization_id, user_id, type, title, body, href)
        VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
        """,
        [organization_id, user_id, type_, title, body or "", href],
    )
    return int(cur.fetchone()["id"])


# -- Access -----------------------------------------------------------------

_ENTITY_TYPES = {
    "workspace_event": "event",
    "workspace_document": "document",
    "workspace_matter": "matter",
    "workspace_artifact": "artifact",
    "workspace_session": "session",
}
GENERIC_TITLE = "An item was updated"


def _resource(entity_type: str | None, entity_uid: str | None):
    from Backend.authz import resources as res

    rtype = _ENTITY_TYPES.get(entity_type or "")
    if rtype is None or not entity_uid:
        return None, None
    return rtype, res.by_type(rtype, entity_uid)


def _deliverable(organization_id: int, user_id: int, entity_type: str, entity_uid: str) -> bool:
    from Backend.authz import engine
    from Backend.authz.principal import user_principal

    rtype, target = _resource(entity_type, entity_uid)
    if rtype is None:
        return True
    return engine.authorize(user_principal(user_id, organization_id), f"{rtype}.view", target).allowed


def _visible(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rows the caller may still see, previews reduced where policy says so."""
    from Backend.authz import engine, guard, registry

    p = guard.principal()
    ceiling = "highly_restricted" if p.personal_owner else (
        (p.snapshot.policy if p.snapshot else {}).get("notification_preview_max_classification", "internal"))
    out = []
    for row in rows:
        rtype, target = _resource(row.get("entity_type"), row.get("entity_uid"))
        if rtype is not None:
            if not engine.authorize(p, f"{rtype}.view", target).allowed:
                continue
            classification = max(target.classification, target.matter_classification or "client_shareable",
                                 key=registry.class_rank)
            if not registry.at_most(classification, ceiling):
                row = {**row, "title": GENERIC_TITLE, "body": "Open it to see the details.", "redacted": True}
        out.append(row)
    return out


# -- Reading ----------------------------------------------------------------

#: Has this viewer read the row? A personally addressed row carries its own
#: `read_at`; a broadcast's read state is per viewer, in `notification_reads`.
_READ_SQL = ("(CASE WHEN user_id IS NULL THEN EXISTS (SELECT 1 FROM notification_reads r "
             "WHERE r.notification_id = notifications.id AND r.user_id = %s) "
             "ELSE read_at IS NOT NULL END)")


def _filters(status: str) -> tuple[str, List[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    ctx = get_current_context()
    where = "organization_id = %s AND (user_id = %s OR user_id IS NULL)"
    params: List[Any] = [ctx["organization_id"], ctx["user_id"]]
    if status == "unread":
        where += f" AND NOT {_READ_SQL}"
        params.append(ctx["user_id"])
    elif status == "read":
        where += f" AND {_READ_SQL}"
        params.append(ctx["user_id"])
    return where, params


def list_items(status: str = "all", limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    where, params = _filters(status)
    viewer = get_current_context()["user_id"]      # the `%s` inside _SELECT, bound first
    # Filtered after reading, so page through the candidates until the page is full.
    out: List[Dict[str, Any]] = []
    skipped = 0
    cursor = 0
    batch = max(limit * 2, 50)
    while len(out) < limit:
        rows = fetch_all(
            f"SELECT {_SELECT} FROM notifications WHERE {where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
            [viewer] + params + [batch, cursor],
        )
        if not rows:
            break
        for row in _visible([dict(r) for r in rows]):
            if skipped < offset:
                skipped += 1
                continue
            out.append(row)
            if len(out) >= limit:
                break
        cursor += batch
    return to_jsonable(out)


#: The most candidate rows a count will authorize before it stops and says so.
#:
#: `_visible` is a Python-side authorization filter, so an exact count has to
#: ask the engine about every candidate. This bounds that work. It is a ceiling
#: on rows *scanned*, not on the answer.
_COUNT_SCAN_CEILING = 5000


def count_items(status: str = "all") -> tuple[int, bool]:
    """How many notifications the caller can see, and whether that is exact.

    Returns `(count, exact)`.

    This used to read `LIMIT 1000` and return the visible rows among those,
    which broke the invariant `_filters` is named for — its docstring calls it
    "the WHERE shared by the list and the count, so the two cannot disagree",
    and the WHERE was shared while the ceiling was not. Past 1000 rows in an
    organization the two disagreed silently and in the direction that
    under-reports: measured here at **74 against the 98 the feed listed**.

    So the count now walks the same candidates the feed does, in the same order,
    counting what `_visible` keeps — and where it stops early it says `exact =
    False` rather than passing a floor off as a total. That is the same contract
    as search's `total_is_floor`, for the same reason: a number that is quietly
    too small is worse than a number that admits its own limit.
    """
    where, params = _filters(status)
    count = 0
    scanned = 0
    batch = 500
    while scanned < _COUNT_SCAN_CEILING:
        rows = fetch_all(
            f"SELECT entity_type, entity_uid FROM notifications WHERE {where} "
            f"ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
            params + [batch, scanned])
        if not rows:
            return count, True
        count += len(_visible([dict(r) for r in rows]))
        scanned += len(rows)
        if len(rows) < batch:
            return count, True
    return count, False


def _mark(where: str, params: List[Any]) -> int:
    """Mark the matching rows read for this viewer only.

    A row addressed to the caller gets its own `read_at`; a broadcast gets a
    `notification_reads` row, so marking it read never changes what anyone else
    in the organization sees. `uids` are matched inside the caller's own
    organization, so an id from another tenant selects nothing.
    """
    ctx = get_current_context()
    org, user = ctx["organization_id"], ctx["user_id"]
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"UPDATE notifications SET read_at = NOW() WHERE organization_id = %s AND user_id = %s "
            f"AND read_at IS NULL AND {where} RETURNING id",
            [org, user, *params],
        )
        mine = len(cur.fetchall())
        cur.execute(
            f"""
            INSERT INTO notification_reads (notification_id, user_id)
            SELECT n.id, %s FROM notifications n
            WHERE n.organization_id = %s AND n.user_id IS NULL AND {where.replace('notification_uid', 'n.notification_uid')}
            ON CONFLICT (notification_id, user_id) DO NOTHING
            RETURNING notification_id
            """,
            [user, org, *params],
        )
        shared = len(cur.fetchall())
    return mine + shared


def mark_read(uids: List[str]) -> int:
    if not uids:
        return 0
    return _mark("notification_uid::text = ANY(%s)", [list(uids)])


def mark_all_read() -> int:
    return _mark("TRUE", [])
