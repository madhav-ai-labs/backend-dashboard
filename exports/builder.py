"""What an export contains, decided once.

    build(principal, scope=..., matter_uids=...) -> (document, counts)

Lifted out of `account/service.py:export_account`, which was already
permission-correct, so that the synchronous account export and the durable
workspace export cannot drift apart. Every item is filtered through the engine's
own `export` verb — `guard.scope(...)` and `guard.visible_matters("export")` —
so an export is exactly what the caller could have opened one page at a time,
and never more.

Two deliberate limits:

* **Documents are metadata, not bytes.** Inlining files would make an export
  unbounded, and the files are downloadable individually (through the same
  authorization). A `zip` export writes the metadata as CSV alongside the JSON.
* **The audit trail is not included** unless the organization's policy says so
  (`export_audit_enabled`, default off). An audit record naming who looked at
  what is itself sensitive, and handing it over should be a decision.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.authz.principal import Principal
from Backend.db import fetch_all, table_exists, to_jsonable


def build(p: Principal, *, scope: str = "context", matter_uids: list[str] | None = None) -> tuple[dict, dict]:
    """The export document, and the counts that describe it."""
    org_id, user_id = p.org_id, p.user_id
    may_export_context = p.personal_owner or guard.allowed_capability("export.create", p)
    if scope == "context" and not may_export_context:
        # Not an error: the caller gets their own things, and the scope says so.
        scope = "own"

    matters: list[dict] = []
    events: list[dict] = []
    documents: list[dict] = []
    artifacts: list[dict] = []

    if scope in ("context", "matters"):
        visible = guard.visible_matters("export", who=p)
        chosen = _chosen_matters(org_id, matter_uids, visible) if scope == "matters" else visible
        matter_filter = "TRUE" if chosen is None else "id = ANY(%s)"
        matters = fetch_all(
            f"""
            SELECT matter_uid::text, title, description, court_name, case_number, client_name, status,
                   classification, retention_state, metadata, created_at, updated_at
            FROM workspace_matters WHERE organization_id = %s AND {matter_filter} ORDER BY created_at
            """,
            [org_id] + ([] if chosen is None else [chosen]),
        )
        ev_scope, ev_params = guard.scope("event", "export", "e", who=p)
        events = fetch_all(
            f"""
            SELECT e.event_uid::text, e.title, e.event_type, e.status, e.starts_at, e.ends_at,
                   e.all_day, e.location, e.assignees, e.notes
            FROM workspace_events e WHERE {ev_scope} ORDER BY e.starts_at
            """,
            ev_params,
        )
        doc_scope, doc_params = guard.scope("document", "export", "d", who=p)
        documents = fetch_all(
            f"""
            SELECT d.document_uid::text, d.title, d.file_name, d.document_type, d.feature, d.classification,
                   d.mime_type, d.file_size_bytes, d.retention_state, d.created_at
            FROM workspace_documents d WHERE {doc_scope} ORDER BY d.created_at
            """,
            doc_params,
        )
        art_scope, art_params = guard.scope("artifact", "export", "a", who=p)
        artifacts = fetch_all(
            f"""
            SELECT a.artifact_uid::text, a.title, a.artifact_type, a.workflow_state, a.classification,
                   a.content, a.created_at, a.updated_at
            FROM workspace_artifacts a WHERE {art_scope} ORDER BY a.created_at
            """,
            art_params,
        )
        if scope == "matters" and chosen is not None:
            documents = [d for d in documents if True]      # already scoped by the engine
    else:
        events = fetch_all(
            """
            SELECT event_uid::text, title, event_type, status, starts_at, ends_at, all_day, location,
                   assignees, notes
            FROM workspace_events
            WHERE organization_id = %s AND created_by_user_id = %s AND matter_id IS NULL
            ORDER BY starts_at
            """,
            [org_id, user_id],
        )

    practice = fetch_all(
        """
        SELECT section, item_id, done, pinned, payload, created_at, updated_at
        FROM workspace_practice_items WHERE organization_id = %s AND created_by_user_id = %s
        ORDER BY section, created_at
        """,
        [org_id, user_id],
    )
    ses_scope, ses_params = guard.scope("session", "view", "s", who=p)
    sessions = fetch_all(
        f"""
        SELECT s.session_uid::text, s.title, s.session_type, s.status, s.created_at, s.updated_at
        FROM workspace_sessions s WHERE {ses_scope} AND s.user_id = %s ORDER BY s.created_at
        """,
        [*ses_params, user_id],
    )

    context = _recorded_context(p, matters)
    recorded = _recorded_work(p, matters)
    research = _recorded_research(p, matters)
    # What this person said about study answers, in this workspace. Theirs alone.
    feedback = fetch_all(
        "SELECT f.feedback_uid::text, s.session_uid::text, f.turn, f.category, f.note, f.created_at "
        "FROM study_feedback f JOIN workspace_sessions s ON s.id = f.session_id "
        "WHERE f.organization_id = %s AND f.user_id = %s ORDER BY f.created_at", [org_id, user_id]
    ) if table_exists("study_feedback") else []

    counts = {"matters": len(matters), "documents": len(documents), "drafts": len(artifacts),
              "events": len(events), "sessions": len(sessions), "practice_items": len(practice),
              "context_fields": sum(len(m["fields"]) for m in context),
              "records": sum(len(m["records"]) for m in recorded),
              "people": sum(len(m["people"]) for m in recorded),
              "research_questions": sum(len(m["questions"]) for m in research),
              "research_saved": sum(len(m["saved"]) for m in research)}
    document = {
        "scope": scope,
        "organization": {"uid": p.context.uid if p.context else None,
                         "name": p.context.name if p.context else None,
                         "type": p.context.org_type if p.context else None},
        "matters": matters,
        "matter_context": context,
        "matter_records": recorded,
        "matter_research": research,
        "documents": documents,
        "drafts": artifacts,
        "events": events,
        "sessions": sessions,
        "study_feedback": feedback,
        "practice_items": practice,
        "notes": {
            "matter_context": "What is recorded about each matter: every current value of every field, how it "
                              "is known and where it came from. The quoted passages are not included; they are "
                              "text of the documents.",
            "matter_records": "Each matter's hearings, orders, events, issues, potential contradictions, gaps, "
                              "authorities, arguments and evidence items, its people, and the links between "
                              "them, as far as the person exporting may see them. Quoted passages are left out.",
            "matter_research": "Each matter's research questions with their positions, and what was saved or "
                               "set aside, with the passages a lawyer chose to keep (text of public judgments). "
                               "Search runs and the research trail are not included.",
            "study_feedback": "What you said about Study Mode answers: which answer, the kind of feedback and "
                              "your note. The answers themselves are in the study conversations.",
            "documents": "Metadata only. The files themselves download individually from the workspace.",
            "audit": "Audit records are not included unless this organization's policy enables it.",
        },
    }
    return to_jsonable(document), counts


def _recorded_context(p: Principal, matters: list[dict]) -> list[dict]:
    """What CaseSpace has recorded about each exported matter.

    Read through the same function the screen uses (`casespace/facts.context`),
    as the person exporting, so a value read from a document they may not open
    is not in their export either. A deployment without the CaseSpace tables
    exports as it always did.
    """
    from Backend.authz.guard import AccessDenied
    from Backend.casespace import facts

    if not matters or not facts.available():
        return []
    out = []
    for matter in matters:
        try:
            view = facts.context(matter["matter_uid"], who=p)
        except AccessDenied:
            continue
        rows = []
        for group in view["groups"]:
            for f in group["fields"]:
                rows.append({
                    "field": f["key"], "label": f["label"], "group": group["label"], "state": f["state"],
                    "conflict": f["conflict"],
                    "values": [{"value": v["value"], "status": v["status"], "source_kind": v["source"]["kind"],
                                "source_title": v["source"].get("title") or v["source"].get("label"),
                                "source_document_uid": v["source"].get("document_uid"),
                                "page": v["source"].get("page"), "recorded_at": v["created_at"],
                                "recorded_by": v["created_by"], "confirmed_at": v["confirmed_at"],
                                "confirmed_by": v["confirmed_by"], "explanation": v["explanation"]}
                               for v in f["values"]],
                })
        if rows:
            out.append({"matter_uid": matter["matter_uid"], "fields": rows})
    return out


def _recorded_work(p: Principal, matters: list[dict]) -> list[dict]:
    """Each exported matter's records, people and links.

    Read through the functions the screens use, as the person exporting: a kind
    they may not read, or a record read from a document they may not open, is
    not in their export. The quoted passages are text of the documents and are
    left out, as they are from `matter_context`.
    """
    from Backend.authz import resources as res
    from Backend.authz.guard import AccessDenied
    from Backend.casespace import entities, facts, links, records

    if not matters or not facts.available() or not table_exists("matter_records"):
        return []
    out = []
    for item in matters:
        try:
            matter = guard.require("matter.view", res.matter(item["matter_uid"]), who=p)
            rows, docs = records.rows_for(matter, p, standing="all", sort="created", order="asc")
        except AccessDenied:
            continue
        kept = []
        for row in rows:
            v = records._view(row, docs)
            data = {k: ({x: y for x, y in side.items() if x != "quote"} if k in ("a", "b") and isinstance(side, dict)
                        else side) for k, side in v["data"].items()}
            kept.append({
                "record_uid": v["record_uid"], "kind": v["kind"], "title": v["title"], "text": v["body"],
                "state": v["state"], "date": v["date"], "details": data, "status": v["status"],
                "standing": v["standing"], "source_kind": v["source"]["kind"],
                "source_title": v["source"].get("title") or v["source"].get("label"),
                "source_document_uid": v["source"].get("document_uid"), "page": v["source"].get("page"),
                "version": v["version"], "created_at": v["created_at"], "created_by": v["created_by"],
                "confirmed_at": v["confirmed_at"], "confirmed_by": v["confirmed_by"],
                "links": [{"relation": x["relation"], "direction": x["direction"], "type": x["other"]["type"],
                           "uid": x["other"]["uid"], "title": x["other"]["title"]}
                          for x in links.of(matter, p, "record", v["record_uid"])],
            })
        people = []
        try:
            for person in entities.listing(item["matter_uid"], standing="all", limit=200, who=p)["results"]:
                people.append({k: person[k] for k in ("entity_uid", "kind", "name", "roles", "aliases", "contact",
                                                      "identifiers", "notes", "status", "standing", "created_at")})
        except AccessDenied:
            pass
        if kept or people:
            out.append({"matter_uid": item["matter_uid"], "records": kept, "people": people})
    return out


def _recorded_research(p: Principal, matters: list[dict]) -> list[dict]:
    """Each exported matter's research: its questions with their positions,
    and what was saved or set aside. Read as the person exporting, through the
    functions the screens use, so a matter whose research they may not read is
    not in their export, and nobody's private note but their own is."""
    from Backend.authz.guard import AccessDenied
    from Backend.casespace import facts

    if not matters or not facts.available() or not table_exists("matter_research_questions"):
        return []
    from Backend.casespace.research import items, questions

    out = []
    for item in matters:
        try:
            asked = questions.listing(item["matter_uid"], status=None, limit=100, who=p)["results"]
            saved = items.listing(item["matter_uid"], state="all", limit=100, who=p)["results"]
        except AccessDenied:
            continue
        if not asked and not saved:
            continue
        out.append({
            "matter_uid": item["matter_uid"],
            "questions": [{k: q.get(k) for k in ("question_uid", "question", "status", "priority", "conclusion",
                                                 "conclusion_status", "conclusion_by", "conclusion_at", "unresolved",
                                                 "notes", "created_at", "created_by", "last_researched_at")}
                          for q in asked],
            "saved": [{k: s.get(k) for k in ("item_uid", "kind", "title", "case_uid", "citation", "court", "year",
                                             "paragraph_number", "passage", "proposition", "note", "stance", "tags",
                                             "state", "rejection_reason", "visibility", "question_uid", "created_at",
                                             "created_by")} for s in saved],
        })
    return out


def _chosen_matters(org_id: int, matter_uids: list[str] | None, visible: list[int] | None) -> list[int] | None:
    """The named matters, narrowed to the ones the caller may export.

    A uid the caller cannot export is simply absent — the export never reveals
    that it exists by refusing differently.
    """
    if not matter_uids:
        return visible
    rows = fetch_all(
        "SELECT id FROM workspace_matters WHERE organization_id = %s AND matter_uid::text = ANY(%s)",
        [org_id, list(matter_uids)])
    ids = [int(r["id"]) for r in rows]
    if visible is None:
        return ids
    allowed = set(visible)
    return [i for i in ids if i in allowed]
