"""
The Private Workspace's own Tasks and Notes.

Matter tasks and notes live as arrays inside `workspace_matters.metadata`, which
made "a task" and "a task belonging to a case" the same thing: the WORKSPACE
screens could only ever be a view over case data, and you could not write down a
practice-level reminder without first inventing a matter to hang it on.

These items belong to the practice instead. They live in
`workspace_practice_items` (see `schema/workspace_practice_items.sql`) and carry
no matter at all, so deleting a matter cannot touch them.

They are their author's own: inside an organization, one member's practice
reminders are nobody else's business, so every read and write is filtered by
the author as well as the context.

Two things are deliberately shared with the matter store rather than reimplemented:

* `validate_item` — one validator for both, so a practice task and a matter task
  cannot drift into different shapes.
* `delete_mirrored_event` — deleting an item must take its calendar reminder with
  it, wherever the item was stored.

What is NOT shared is the merge. `worklist.py` does a `FOR UPDATE` +
`jsonb_agg` rebuild of the whole array because its items live inside one jsonb
blob and two concurrent edits would otherwise clobber each other. A real table
needs none of that: `INSERT ... ON CONFLICT DO UPDATE` touches one row and is
atomic by construction.
"""

from __future__ import annotations

from typing import Any

from Backend.db import as_jsonb, execute, fetch_all, fetch_one
from Backend.auth.context import get_current_context
from Backend.workspaces.worklist import (  # noqa: F401  (re-exported for the router)
    WorklistError,
    delete_mirrored_event,
    validate_item,
)

SECTIONS = ("tasks", "notes")


def _check_section(section: str) -> str:
    if section not in SECTIONS:
        raise WorklistError(f"Unsupported section: {section}. Expected one of: {', '.join(SECTIONS)}")
    return section


def _order_by(section: str) -> str:
    """
    Ordering is a property of the section, and belongs here rather than in the
    client.

    Tasks order by `created_at`, NOT `updated_at`: a task that reordered itself
    the moment you ticked its checkbox would be maddening. Notes order the way
    the Keep-style board reads -- pinned first, then most recently touched.
    """
    if section == "notes":
        return "pinned DESC, updated_at DESC, id DESC"
    return "created_at DESC, id DESC"


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    """
    The stored item, with the lifted columns folded back in.

    `payload` is the frontend's object verbatim; `done`/`pinned`/`event_uid` are
    columns only because we filter, order and count on them. The database row is
    authoritative for those three, so they win over anything stale in the blob.
    """
    item = row.get("payload")
    if not isinstance(item, dict):
        item = {}
    merged = {**item, "id": row["item_id"]}
    if row["section"] == "tasks":
        merged["done"] = bool(row["done"])
    else:
        merged["pinned"] = bool(row["pinned"])
    if row.get("event_uid"):
        merged["eventUid"] = row["event_uid"]
    else:
        merged.pop("eventUid", None)
    return merged


def list_items(section: str) -> list[dict[str, Any]]:
    """Every practice item in one section, in the order its screen renders."""
    _check_section(section)
    ctx = get_current_context()
    rows = fetch_all(
        f"""
        SELECT section, item_id, done, pinned, event_uid::text AS event_uid, payload
        FROM workspace_practice_items
        WHERE organization_id = %s AND created_by_user_id = %s AND section = %s
        ORDER BY {_order_by(section)}
        """,
        [ctx["organization_id"], ctx["user_id"], section],
    )
    return [_payload(row) for row in rows]


def find_item(section: str, item_id: str) -> dict[str, Any] | None:
    """One item by id -- used to read its `eventUid` before deleting it."""
    _check_section(section)
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT section, item_id, done, pinned, event_uid::text AS event_uid, payload
        FROM workspace_practice_items
        WHERE organization_id = %s AND created_by_user_id = %s AND section = %s AND item_id = %s
        """,
        [ctx["organization_id"], ctx["user_id"], section, item_id],
    )
    return _payload(row) if row else None


def upsert_item(section: str, item_id: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Insert or replace one item, atomically, and return the resulting list.

    Returning the whole list matches the matter item routes, so the frontend seam
    handles both stores identically.
    """
    _check_section(section)
    ctx = get_current_context()
    stored = {**item, "id": item_id}
    execute(
        """
        INSERT INTO workspace_practice_items
            (organization_id, created_by_user_id, section, item_id, done, pinned, event_uid, payload)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (organization_id, section, item_id) DO UPDATE
        SET done       = EXCLUDED.done,
            pinned     = EXCLUDED.pinned,
            event_uid  = EXCLUDED.event_uid,
            payload    = EXCLUDED.payload,
            updated_at = NOW()
        -- Never another member's item, even on an id collision.
        WHERE workspace_practice_items.created_by_user_id = EXCLUDED.created_by_user_id
        """,
        [
            ctx["organization_id"],
            ctx["user_id"],
            section,
            item_id,
            bool(stored.get("done")),
            bool(stored.get("pinned")),
            stored.get("eventUid") or None,
            as_jsonb(stored),
        ],
    )
    return list_items(section)


def delete_item(section: str, item_id: str) -> list[dict[str, Any]]:
    """Remove one item and return the resulting list."""
    _check_section(section)
    ctx = get_current_context()
    execute(
        """
        DELETE FROM workspace_practice_items
        WHERE organization_id = %s AND created_by_user_id = %s AND section = %s AND item_id = %s
        """,
        [ctx["organization_id"], ctx["user_id"], section, item_id],
    )
    return list_items(section)


def count_items(section: str, *, status: str = "all") -> int:
    """
    An exact count, without transferring any rows.

    This is what the WORKSPACE nav badges read. `status` applies to tasks only --
    a note is never done.
    """
    _check_section(section)
    ctx = get_current_context()
    sql = """
        SELECT COUNT(*) AS count
        FROM workspace_practice_items
        WHERE organization_id = %s AND created_by_user_id = %s AND section = %s
    """
    params: list[Any] = [ctx["organization_id"], ctx["user_id"], section]
    if section == "tasks" and status in ("open", "done"):
        sql += " AND done = %s"
        params.append(status == "done")
    row = fetch_one(sql, params)
    return int(row["count"]) if row else 0
