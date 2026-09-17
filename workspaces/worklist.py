"""
Per-item operations on a matter's free-form metadata arrays.

Tasks and Notes live as arrays on `workspace_matters.metadata` — there is no
table for them, by design. The obvious way to edit one is read-modify-write of
the whole array, but that loses data: `update_workspace_metadata` replaces the
key wholesale, so two concurrent edits (two fast checkbox toggles, or a second
browser tab) silently drop one of them. In a task list that is the worst kind of
bug — a checkbox that forgets its own state.

Everything here therefore does the merge **inside a single SQL statement**, with
`SELECT ... FOR UPDATE` on the matter row, so concurrent edits serialise instead
of clobbering. The caller sends one item, never the whole array.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from Backend.db import as_jsonb, execute, fetch_one
from Backend.auth.context import get_current_context

# Sections whose items are validated. Anything else keeps the older free-form
# behaviour, so existing callers (`saved_cases`, `timeline`, …) are unaffected.
VALIDATED_SECTIONS = {"tasks", "notes"}

# Mirrors NOTE_COLORS in lib/matter-worklist-data.ts. The colour is presentation,
# but it is a closed set, and storing an unknown one would render as `default`
# with no indication anything went wrong.
NOTE_COLORS = {"default", "amber", "green", "blue", "violet", "pink", "cyan", "gray"}


class WorklistError(ValueError):
    """A malformed item. Surfaces as a 400 rather than corrupting the array."""


def _require_str(item: dict[str, Any], key: str, *, label: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise WorklistError(f"{label} requires a non-empty '{key}'")
    return value.strip()


def validate_item(section: str, item: Any) -> dict[str, Any]:
    """
    Check an item's shape before it goes into the array.

    Deliberately permissive about extra keys — the frontend owns the full shape
    and will add fields — but strict about the ones the UI cannot render without.
    """
    if not isinstance(item, dict):
        raise WorklistError("item must be an object")

    if section not in VALIDATED_SECTIONS:
        if not isinstance(item.get("id"), str) or not item["id"].strip():
            raise WorklistError("item requires a non-empty 'id'")
        return item

    _require_str(item, "id", label="item")

    if section == "tasks":
        _require_str(item, "title", label="a task")
        done = item.get("done", False)
        if not isinstance(done, bool):
            raise WorklistError("task 'done' must be a boolean")
        item = {**item, "done": done}

    if section == "notes":
        body = item.get("body")
        title = item.get("title")
        # A note may be title-only or body-only, but not empty — an empty card
        # is indistinguishable from a rendering failure.
        if not (isinstance(body, str) and body.strip()) and not (
            isinstance(title, str) and title.strip()
        ):
            raise WorklistError("a note requires a 'body' or a 'title'")
        color = item.get("color", "default")
        if color not in NOTE_COLORS:
            raise WorklistError(f"note 'color' must be one of: {', '.join(sorted(NOTE_COLORS))}")
        # Stamp the sort key the UI orders by, so the client never has to.
        item = {
            **item,
            "color": color,
            "updatedAt": item.get("updatedAt") or datetime.now(timezone.utc).isoformat(),
        }

    return item


def get_items(matter_uid: str, section: str) -> list[dict[str, Any]] | None:
    """The current array, or None when the matter does not exist."""
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT COALESCE(metadata -> %s, '[]'::jsonb) AS items
        FROM workspace_matters
        WHERE matter_uid::text = %s AND organization_id = %s
        """,
        [section, matter_uid, ctx["organization_id"]],
    )
    if not row:
        return None
    items = row["items"]
    return items if isinstance(items, list) else []


def find_item(matter_uid: str, section: str, item_id: str) -> dict[str, Any] | None:
    """One item by id — used to read its `eventUid` before deleting it."""
    items = get_items(matter_uid, section) or []
    for item in items:
        if isinstance(item, dict) and str(item.get("id")) == item_id:
            return item
    return None


def upsert_item(
    matter_uid: str, section: str, item_id: str, item: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """
    Insert or replace one item, atomically.

    An existing item is edited in place so ordering is preserved; a new one is
    prepended, matching the UI, which puts the newest task/note first.
    """
    ctx = get_current_context()
    payload = as_jsonb({**item, "id": item_id})
    rows = execute(
        """
        WITH cur AS (
            SELECT id, COALESCE(metadata -> %(key)s, '[]'::jsonb) AS arr
            FROM workspace_matters
            WHERE matter_uid::text = %(uid)s AND organization_id = %(org)s
            FOR UPDATE
        ), merged AS (
            SELECT
                cur.id,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM jsonb_array_elements(cur.arr) e
                        WHERE e ->> 'id' = %(item_id)s
                    )
                    THEN (
                        SELECT jsonb_agg(
                            CASE WHEN e ->> 'id' = %(item_id)s THEN %(item)s::jsonb ELSE e END
                            ORDER BY ord
                        )
                        FROM jsonb_array_elements(cur.arr) WITH ORDINALITY AS t(e, ord)
                    )
                    ELSE jsonb_build_array(%(item)s::jsonb) || cur.arr
                END AS next
            FROM cur
        )
        UPDATE workspace_matters m
        SET metadata = jsonb_set(COALESCE(m.metadata, '{}'::jsonb), ARRAY[%(key)s], merged.next),
            updated_at = NOW()
        FROM merged
        WHERE m.id = merged.id
        RETURNING m.metadata -> %(key)s AS items
        """,
        {
            "key": section,
            "uid": matter_uid,
            "org": ctx["organization_id"],
            "item_id": item_id,
            "item": payload,
        },
        returning=True,
    )
    if not rows:
        return None
    items = rows[0]["items"]
    return items if isinstance(items, list) else []


def delete_item(matter_uid: str, section: str, item_id: str) -> list[dict[str, Any]] | None:
    """Remove one item, atomically. Returns the resulting array."""
    ctx = get_current_context()
    rows = execute(
        """
        WITH cur AS (
            SELECT id, COALESCE(metadata -> %(key)s, '[]'::jsonb) AS arr
            FROM workspace_matters
            WHERE matter_uid::text = %(uid)s AND organization_id = %(org)s
            FOR UPDATE
        ), merged AS (
            SELECT
                cur.id,
                COALESCE(
                    (
                        SELECT jsonb_agg(e ORDER BY ord)
                        FROM jsonb_array_elements(cur.arr) WITH ORDINALITY AS t(e, ord)
                        WHERE e ->> 'id' IS DISTINCT FROM %(item_id)s
                    ),
                    '[]'::jsonb
                ) AS next
            FROM cur
        )
        UPDATE workspace_matters m
        SET metadata = jsonb_set(COALESCE(m.metadata, '{}'::jsonb), ARRAY[%(key)s], merged.next),
            updated_at = NOW()
        FROM merged
        WHERE m.id = merged.id
        RETURNING m.metadata -> %(key)s AS items
        """,
        {
            "key": section,
            "uid": matter_uid,
            "org": ctx["organization_id"],
            "item_id": item_id,
        },
        returning=True,
    )
    if not rows:
        return None
    items = rows[0]["items"]
    return items if isinstance(items, list) else []


def replace_items(
    matter_uid: str, section: str, items: list[Any]
) -> list[dict[str, Any]] | None:
    """
    Replace the whole array.

    Still needed for genuine bulk operations — reordering, "Clear completed" —
    where the client really does mean "this is the new list". Single-item edits
    should use `upsert_item` / `delete_item`, which do not race.
    """
    ctx = get_current_context()
    validated = [validate_item(section, item) for item in items]
    rows = execute(
        """
        UPDATE workspace_matters
        SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), ARRAY[%s], %s::jsonb),
            updated_at = NOW()
        WHERE matter_uid::text = %s AND organization_id = %s
        RETURNING metadata -> %s AS items
        """,
        [section, as_jsonb(validated), matter_uid, ctx["organization_id"], section],
        returning=True,
    )
    if not rows:
        return None
    result = rows[0]["items"]
    return result if isinstance(result, list) else []


def delete_mirrored_event(event_uid: str | None, *, matter_uid: str | None = None) -> None:
    """
    Remove the calendar event a task/note mirrored into.

    Called server-side on item delete so a stray reminder cannot outlive its
    task. The client also tries this, but its attempt is best-effort and a failed
    request would otherwise orphan the event permanently.

    The uid comes from the stored item, so it is bounded to where that item
    lives: a matter item's event must belong to the same matter, a practice
    item's event must be the caller's own matterless event. An item cannot be
    used to delete somebody else's calendar entry.
    """
    if not event_uid:
        return
    ctx = get_current_context()
    if matter_uid:
        execute(
            """
            DELETE FROM workspace_events e USING workspace_matters m
            WHERE e.event_uid::text = %s AND e.organization_id = %s
              AND m.id = e.matter_id AND m.matter_uid::text = %s AND m.organization_id = %s
            """,
            [event_uid, ctx["organization_id"], matter_uid, ctx["organization_id"]],
        )
    else:
        execute(
            "DELETE FROM workspace_events WHERE event_uid::text = %s AND organization_id = %s "
            "AND matter_id IS NULL AND created_by_user_id = %s",
            [event_uid, ctx["organization_id"], ctx["user_id"]],
        )
