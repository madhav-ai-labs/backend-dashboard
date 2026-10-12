"""What deletion does to a matter's recorded context.

Called by the deletion walk (`retention/deletion.py`) at its "derived data"
stop, after the item itself has been emptied. The knowledge of what these
tables hold, and what in them is a copy of something else, belongs here.

**A matter that is purged** takes everything recorded about it: every value,
every settled conflict, every proposal, every person, record, version and
link. The matter row survives as a tombstone, so nothing cascades; this is
what removes them.

**A document that is purged** takes its words. A value, a record or a person
read from it loses the quoted passage and the link. What happens to the thing
itself depends on who stands behind it:

* nobody but the document (`extracted`, `suggested`): its only basis is gone,
  so it leaves the matter and is kept in history as `source_removed`, without
  the passage;
* a lawyer (`user_confirmed`): it is their statement now. It stays, marked as
  having lost its source, so a draft built on it can still be traced to the
  person who confirmed it.

A potential contradiction that quoted the document keeps that it was raised
and loses the quoted side. Proposals read from the document that nobody has
decided are removed; decided ones keep their decision and lose the passage.
Links to the document are removed.
"""
from __future__ import annotations

from typing import Any

from Backend.db import as_jsonb, db_cursor, fetch_one, table_exists

_REMOVED = "The document this was read from has been deleted."
#: Emptied for a purged matter, children first.
_MATTER_TABLES = ("matter_links", "matter_proposals", "matter_fact_resolutions", "matter_facts", "matter_records",
                  "matter_entities",
                  # Research done in the matter (`schema/casespace_research.sql`): the trail, the
                  # collections (their membership rows go with them), what was saved, the runs and
                  # the questions (their versions go with them). `authority_treatments` is about
                  # public judgments, belongs to no matter, and is not touched.
                  "matter_research_events", "matter_research_collections", "matter_research_items",
                  "matter_research_runs", "matter_research_questions")


def purge_matter(matter_id: int) -> dict[str, Any]:
    if not table_exists("matter_facts"):
        return {"skipped": "CaseSpace tables are not installed"}
    out: dict[str, Any] = {}
    with db_cursor(commit=True) as cur:
        for table in _MATTER_TABLES:
            if not table_exists(table):
                continue
            cur.execute(f"DELETE FROM {table} WHERE matter_id = %s RETURNING id", [matter_id])
            out[table] = len(cur.fetchall())
    return out


def document_dependents(document_id: int) -> dict[str, int]:
    """What in a matter's recorded context rests on one document: counts, for
    the preview shown before it is deleted (`documents/service.dependents`)."""
    out = {"values_confirmed": 0, "values_unconfirmed": 0, "proposals_pending": 0}
    if not table_exists("matter_facts"):
        return out
    row = fetch_one(
        "SELECT count(*) FILTER (WHERE status = 'user_confirmed' AND standing = 'current') AS confirmed, "
        "count(*) FILTER (WHERE status <> 'user_confirmed' AND standing = 'current') AS unconfirmed "
        "FROM matter_facts WHERE document_id = %s", [document_id]) or {}
    pending = fetch_one("SELECT count(*) AS n FROM matter_proposals WHERE document_id = %s AND status = 'pending'",
                        [document_id]) or {}
    out = {"values_confirmed": int(row.get("confirmed") or 0), "values_unconfirmed": int(row.get("unconfirmed") or 0),
           "proposals_pending": int(pending.get("n") or 0)}
    if table_exists("matter_records"):
        records = fetch_one("SELECT count(*) AS n FROM matter_records WHERE document_id = %s AND standing = 'current'",
                            [document_id]) or {}
        out["records"] = int(records.get("n") or 0)
    return out


def purge_document(document_id: int, document_uid: str | None = None) -> dict[str, Any]:
    if not table_exists("matter_facts"):
        return {"skipped": "CaseSpace tables are not installed"}
    out: dict[str, Any] = {}
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE matter_facts SET standing = 'source_removed', standing_changed_at = NOW(), quote = NULL, "
            "document_id = NULL, page_number = NULL, chunk_index = NULL, source_label = %s "
            "WHERE document_id = %s AND status IN ('extracted', 'suggested') AND standing = 'current' "
            "RETURNING id", [_REMOVED, document_id])
        out["values_withdrawn"] = len(cur.fetchall())
        cur.execute(
            "UPDATE matter_facts SET quote = NULL, document_id = NULL, page_number = NULL, chunk_index = NULL, "
            "source_label = %s WHERE document_id = %s RETURNING id", [_REMOVED, document_id])
        out["values_unlinked"] = len(cur.fetchall())
        cur.execute("DELETE FROM matter_proposals WHERE document_id = %s AND status = 'pending' RETURNING id",
                    [document_id])
        out["proposals_removed"] = len(cur.fetchall())
        cur.execute("UPDATE matter_proposals SET quote = NULL, document_id = NULL, page_number = NULL, "
                    "source_label = %s WHERE document_id = %s RETURNING id", [_REMOVED, document_id])
        out["proposals_unlinked"] = len(cur.fetchall())
        if not table_exists("matter_records"):
            return out
        cur.execute(
            "UPDATE matter_records SET standing = 'source_removed', quote = NULL, document_id = NULL, "
            "page_number = NULL, source_label = %s, updated_at = NOW() "
            "WHERE document_id = %s AND status IN ('extracted', 'suggested') AND standing = 'current' "
            "RETURNING id, event_uid::text AS event_uid", [_REMOVED, document_id])
        withdrawn = cur.fetchall()
        out["records_withdrawn"] = len(withdrawn)
        # A hearing nobody but the document stood behind leaves the calendar too.
        mirrored = [r["event_uid"] for r in withdrawn if r["event_uid"]]
        if mirrored:
            cur.execute("DELETE FROM workspace_events WHERE event_uid::text = ANY(%s) "
                        "AND metadata ->> 'source' = 'casespace.hearing'", [mirrored])
            cur.execute("UPDATE matter_records SET event_uid = NULL WHERE id = ANY(%s)", [[r["id"] for r in withdrawn]])
        cur.execute("UPDATE matter_records SET quote = NULL, document_id = NULL, page_number = NULL, "
                    "source_label = %s, updated_at = NOW() WHERE document_id = %s RETURNING id",
                    [_REMOVED, document_id])
        out["records_unlinked"] = len(cur.fetchall())
        cur.execute(
            "UPDATE matter_entities SET quote = NULL, document_id = NULL, page_number = NULL, updated_at = NOW(), "
            "standing = CASE WHEN status IN ('extracted', 'suggested') AND standing = 'current' THEN 'rejected' "
            "ELSE standing END WHERE document_id = %s RETURNING id", [document_id])
        out["people_unlinked"] = len(cur.fetchall())
        if document_uid:
            # A potential contradiction that quoted it: the quoted side goes.
            sides = 0
            for side in ("a", "b"):
                cur.execute(
                    "UPDATE matter_records SET data = jsonb_set(data, %s, %s::jsonb), updated_at = NOW() "
                    "WHERE kind = 'contradiction' AND data -> %s ->> 'document_uid' = %s RETURNING id",
                    ["{" + side + "}", as_jsonb({"source_label": _REMOVED}), side, document_uid])
                sides += len(cur.fetchall())
            out["contradiction_sides_removed"] = sides
            cur.execute("DELETE FROM matter_links WHERE (from_type = 'document' AND from_uid = %s) "
                        "OR (to_type = 'document' AND to_uid = %s) RETURNING id", [document_uid, document_uid])
            out["links_removed"] = len(cur.fetchall())
    return out
