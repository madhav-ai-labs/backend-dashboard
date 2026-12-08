"""Deleting a matter reaches every copy — after a grace period, never under a hold.

    python Backend/scratchpad/deletion_graph_check.py

The register's deletion lifecycle, end to end, through the real routes:

* **Delete** hides the matter and everything in it at once, removes nothing,
  and can be undone. A second Delete finds the first.
* **Restore** brings back exactly what that delete scheduled.
* **Purge** happens only after the date, and then reaches every store: the
  file, the text, the chunks, earlier draft versions, comments, notifications,
  shared links, exports, the query log, and the records of the jobs that
  handled the content. A marker string planted in each of them is searched for
  afterwards and must be nowhere.
* **A legal hold** refuses a delete, suspends one already scheduled, keeps the
  whole matter intact while anything in it is held, and never deletes anything
  the moment it is released.
* **A purge that stops half way** says where, cannot be undone, and resumes.
* **Housekeeping** empties old job records and old query-log rows.

Risk register: EX-003, EX-011, DP-008, DP-009, DP-010, DP-020, CASE-007, DB-008, VECTOR-003, DOC-016,
DEL-001, DEL-004, DEL-008, DEL-009, DEL-010, HOLD-003, RET-008, RET-009, OBS-006, FILE-009. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import secrets
from pathlib import Path

from authz_fixture import Fixture, Suite
from authz_http import Api

from Backend.authz import entitlements
from Backend.authz.principal import clear_cache
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one
from Backend.orchestration import maintenance
from Backend.retention import deletion, holds, service
from Backend.retention.service import RetentionError

s = Suite("deletion graph")
fx = Fixture()
api = Api()
SECRET = f"PRIVILEGED-{fx.run}"


def principal(user, org):
    clear_cache()
    entitlements.clear_cache()
    return fx.principal(user, org)


def run(sql: str, params: list | None = None) -> list[dict]:
    with db_cursor(commit=True) as cur:
        cur.execute(sql, params or [])
        try:
            return [dict(r) for r in cur.fetchall()]
        except Exception:  # noqa: BLE001  (a statement with no result)
            return []


def make_due(matter) -> None:
    """Move the matter's date, and its contents', into the past."""
    run("UPDATE retention_states SET purge_after = NOW() - INTERVAL '1 minute' "
        "WHERE organization_id = %s AND state = 'marked_for_deletion' AND ("
        " (resource_type = 'matter' AND resource_id = %s)"
        " OR (resource_type = 'document' AND resource_id IN (SELECT id FROM workspace_documents WHERE matter_id = %s))"
        " OR (resource_type = 'artifact' AND resource_id IN (SELECT id FROM workspace_artifacts WHERE matter_id = %s))"
        " OR (resource_type = 'session' AND resource_id IN (SELECT id FROM workspace_sessions WHERE matter_id = %s))"
        " OR (resource_type = 'event' AND resource_id IN (SELECT id FROM workspace_events WHERE matter_id = %s)))",
        [matter.org_id, matter.id, matter.id, matter.id, matter.id, matter.id])


def state_of(resource_type: str, resource_id: int) -> str:
    return service.current_state(resource_type, resource_id)


def request_of(resource_type: str, resource_id: int) -> dict:
    return fetch_one("SELECT id, state, parent_id, error FROM deletion_requests WHERE resource_type = %s "
                     "AND resource_id = %s ORDER BY id DESC LIMIT 1", [resource_type, resource_id]) or {}


#: Every table a copy of a matter's content can sit in, and how to reach this
#: organization's rows in it.
STORES = {
    "workspace_matters": "organization_id = %s",
    "workspace_documents": "organization_id = %s",
    "workspace_document_chunks": "organization_id = %s",
    "workspace_artifacts": "organization_id = %s",
    "workspace_sessions": "organization_id = %s",
    "workspace_messages": "organization_id = %s",
    "workspace_events": "organization_id = %s",
    "resource_comments": "organization_id = %s",
    "notifications": "organization_id = %s",
    "orch_jobs": "organization_id = %s",
    "orch_requests": "organization_id = %s",
    "orch_workflows": "organization_id = %s",
    "orch_job_events": "job_id IN (SELECT id FROM orch_jobs WHERE organization_id = %s)",
    "search_learning_events": "organization_id = %s",
    "purge_tombstones": "organization_id = %s",
    "deletion_request_steps": "request_id IN (SELECT id FROM deletion_requests WHERE organization_id = %s)",
    # CaseSpace: what was recorded about the matter, and what was waiting for review.
    "matter_facts": "organization_id = %s",
    "matter_fact_resolutions": "organization_id = %s",
    "matter_proposals": "organization_id = %s",
    # ...and its people, its records with their earlier versions, and its links.
    "matter_entities": "organization_id = %s",
    "matter_records": "organization_id = %s",
    "matter_record_versions": "record_id IN (SELECT id FROM matter_records WHERE organization_id = %s)",
    "matter_links": "organization_id = %s",
    # ...and the research done in it: its questions, runs, saved items, collections and trail.
    "matter_research_questions": "organization_id = %s",
    "matter_research_question_versions":
        "question_id IN (SELECT id FROM matter_research_questions WHERE organization_id = %s)",
    "matter_research_runs": "organization_id = %s",
    "matter_research_items": "organization_id = %s",
    "matter_research_collections": "organization_id = %s",
    "matter_research_events": "organization_id = %s",
}


def where_is(marker: str, org_id: int) -> list[str]:
    found = []
    for table, where in STORES.items():
        hit = fetch_one(f"SELECT count(*) AS n FROM {table} t WHERE {where} AND row_to_json(t)::text LIKE %s",
                        [org_id, f"%{marker}%"])
        if hit["n"]:
            found.append(f"{table}×{hit['n']}")
    return found


def clone_job(source_id: int, *, payload: dict, status: str, result: dict | None, age_days: int = 0) -> int:
    """A finished job like `source_id`, carrying the given payload and result."""
    skip = {"id", "job_uid", "payload", "status", "result", "partial_output", "dedupe_key", "finished_at",
            "updated_at", "locked_by", "locked_until", "cancel_requested", "step_key", "depends_on"}
    cols = [r["column_name"] for r in fetch_all(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'orch_jobs' ORDER BY ordinal_position") if r["column_name"] not in skip]
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"INSERT INTO orch_jobs ({', '.join(cols)}, step_key, depends_on, payload, status, result, "
            f"partial_output, finished_at, updated_at) SELECT {', '.join(cols)}, %s, '{{}}', %s, %s, %s, %s, "
            f"NOW() - make_interval(days => %s), NOW() - make_interval(days => %s) "
            f"FROM orch_jobs WHERE id = %s RETURNING id, workflow_id",
            # One row per (workflow, step): a copy needs a step of its own.
            [f"copy-{secrets.token_hex(4)}", as_jsonb(payload), status,
             as_jsonb(result) if result is not None else None,
             f"partial {SECRET}" if result is not None else None, age_days, age_days, source_id])
        row = cur.fetchone()
        cur.execute("INSERT INTO orch_job_events (job_id, workflow_id, seq, event, data) VALUES (%s, %s, 1, 'token', %s)",
                    [row["id"], row["workflow_id"], as_jsonb({"text": f"streamed {SECRET}"})])
    return int(row["id"])


try:
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    firm = fx.firm("Chambers Deletion", owner=alice)
    fx.member(firm, bob, "junior_lawyer")
    A, B = api.as_user(alice, firm), api.as_user(bob, firm)

    # ------------------------------------------------------------ the matter
    matter = fx.matter(firm, alice, f"{SECRET} v State")
    fx.assign(firm, matter, bob, "drafter")
    run("UPDATE workspace_matters SET client_name = %s, description = %s, court_name = 'High Court', "
        "case_number = %s, metadata = %s WHERE id = %s",
        [f"Client {SECRET}", f"About {SECRET}", f"WP {SECRET}",
         as_jsonb({"notes": [{"text": f"note {SECRET}"}], "tasks": [{"title": f"task {SECRET}"}]}), matter.id])
    doc = fx.document(firm, alice, matter=matter, text=f"Order text {SECRET}", classification="client_shareable",
                      file_bytes=b"%PDF-1.4 " + SECRET.encode())
    run("UPDATE workspace_documents SET title = %s, file_name = %s, metadata = %s WHERE id = %s",
        [f"{SECRET} order", f"{SECRET}.pdf",
         as_jsonb({"document_intelligence": {"timeline_candidates": [f"on 3 March {SECRET}"]}}), doc.id])
    doc_file = Path(fetch_one("SELECT storage_path FROM workspace_documents WHERE id = %s", [doc.id])["storage_path"])
    art = fx.artifact(firm, alice, matter=matter, content=f"<p>Draft {SECRET}</p>")
    run("UPDATE workspace_artifacts SET title = %s, metadata = %s WHERE id = %s",
        [f"{SECRET} petition", as_jsonb({"versions": [{"content": f"<p>Earlier {SECRET}</p>"}],
                                          "evidence": [{"quote": f"evidence {SECRET}"}]}), art.id])
    session = fx.session(firm, alice, matter=matter)
    run("UPDATE workspace_sessions SET title = %s WHERE id = %s", [f"Research {SECRET}", session.id])
    run("UPDATE workspace_messages SET content = %s WHERE session_id = %s", [f"question {SECRET}", session.id])
    event = fx.event(firm, alice, matter=matter)
    run("UPDATE workspace_events SET title = %s, notes = %s, location = %s WHERE event_uid::text = %s",
        [f"Hearing {SECRET}", f"bring {SECRET}", f"Court 4 {SECRET}", event.uid])

    # What was recorded about the matter (CaseSpace): a value read from the
    # document with its passage, one a lawyer confirmed, a settled conflict's
    # explanation, and a proposal still waiting.
    for status in ("extracted", "user_confirmed"):
        run("INSERT INTO matter_facts (organization_id, matter_id, field_key, label, value_type, value_text, "
            "value_norm, status, origin, document_id, page_number, quote, method) "
            "VALUES (%s, %s, 'allegations', 'Allegations', 'text', %s, %s, %s, 'document', %s, 1, %s, 'model')",
            [firm.id, matter.id, f"alleged {SECRET} {status}", f"alleged {SECRET} {status}".lower(), status, doc.id,
             f"passage {SECRET}"])
    run("INSERT INTO matter_fact_resolutions (organization_id, matter_id, field_key, values_hash, resolution, "
        "explanation) VALUES (%s, %s, 'allegations', 'h', 'kept_all', %s)", [firm.id, matter.id, f"because {SECRET}"])
    run("INSERT INTO matter_proposals (organization_id, matter_id, kind, title, payload, origin, document_id, quote) "
        "VALUES (%s, %s, 'fact', %s, %s, 'document', %s, %s)",
        [firm.id, matter.id, f"Court: {SECRET}", as_jsonb({"field_key": "court", "value": f"court {SECRET}"}),
         doc.id, f"passage {SECRET}"])
    # Its people, its records (one read from the document, with an earlier
    # version, and a potential contradiction quoting it) and a link.
    run("INSERT INTO matter_entities (organization_id, matter_id, kind, name, normalized_name, roles, aliases, notes, "
        "status, origin, method, document_id, quote) VALUES (%s, %s, 'person', %s, %s, '{witness}', %s, %s, "
        "'suggested', 'document', 'model', %s, %s)",
        [firm.id, matter.id, f"Witness {SECRET}", f"witness {SECRET}".lower(), [f"W. {SECRET}"], f"notes {SECRET}",
         doc.id, f"named {SECRET}"])
    run("INSERT INTO matter_records (organization_id, matter_id, kind, title, body, state, data, status, origin, "
        "method, document_id, quote) VALUES (%s, %s, 'timeline_event', %s, %s, 'recorded', '{}'::jsonb, 'extracted', "
        "'document', 'model', %s, %s)",
        [firm.id, matter.id, f"Event {SECRET}", f"what happened {SECRET}", doc.id, f"passage {SECRET}"])
    run("INSERT INTO matter_record_versions (record_id, version, title, body, state, data) "
        "SELECT id, 0, %s, %s, 'recorded', '{}'::jsonb FROM matter_records WHERE matter_id = %s AND kind = 'timeline_event'",
        [f"Earlier {SECRET}", f"earlier text {SECRET}", matter.id])
    run("INSERT INTO matter_records (organization_id, matter_id, kind, title, state, data, status, origin, method) "
        "VALUES (%s, %s, 'contradiction', 'Two sources differ', 'potential', %s, 'suggested', 'system', 'rule')",
        [firm.id, matter.id, as_jsonb({"dimension": "date", "a": {"value": "1 March", "quote": f"side {SECRET}",
                                                                  "document_uid": doc.uid},
                                       "b": {"value": "2 March", "source_label": "A note"}})])
    run("INSERT INTO matter_links (organization_id, matter_id, from_type, from_uid, to_type, to_uid, relation, note) "
        "VALUES (%s, %s, 'document', %s, 'field', 'court', 'evidences', %s)",
        [firm.id, matter.id, doc.uid, f"because {SECRET}"])
    # The research done in the matter: a question with an adopted position and an earlier version, a
    # run holding a draft Madhav wrote, a private note, a collection and the trail.
    run("INSERT INTO matter_research_questions (organization_id, matter_id, question, normalized_question, "
        "conclusion, conclusion_status, notes) VALUES (%s, %s, %s, %s, %s, 'user_confirmed', %s)",
        [firm.id, matter.id, f"Whether {SECRET} is entitled to bail?", f"whether {SECRET} bail".lower(),
         f"position {SECRET}", f"notes {SECRET}"])
    run("INSERT INTO matter_research_question_versions (question_id, version, question, status, conclusion, "
        "conclusion_status) SELECT id, 0, %s, 'open', %s, 'provisional' FROM matter_research_questions "
        "WHERE matter_id = %s", [f"Earlier {SECRET}?", f"earlier position {SECRET}", matter.id])
    run("INSERT INTO matter_research_runs (organization_id, matter_id, kind, query, result) "
        "VALUES (%s, %s, 'position', %s, %s)",
        [firm.id, matter.id, f"query {SECRET}", as_jsonb({"answer": f"draft {SECRET}"})])
    run("INSERT INTO matter_research_items (organization_id, matter_id, kind, title, note, proposition, visibility) "
        "VALUES (%s, %s, 'note', %s, %s, %s, 'private')",
        [firm.id, matter.id, f"Note {SECRET}", f"thought {SECRET}", f"proposition {SECRET}"])
    run("INSERT INTO matter_research_collections (organization_id, matter_id, name) VALUES (%s, %s, %s)",
        [firm.id, matter.id, f"Collection {SECRET}"])
    run("INSERT INTO matter_research_events (organization_id, matter_id, event, detail) "
        "VALUES (%s, %s, 'searched', %s)", [firm.id, matter.id, as_jsonb({"note": f"trail {SECRET}"})])

    # Things written about it, and copies that left.
    run("INSERT INTO resource_comments (organization_id, resource_type, resource_id, author_user_id, body) "
        "VALUES (%s, 'artifact', %s, %s, %s)", [firm.id, art.id, bob.id, f"comment {SECRET}"])
    run("INSERT INTO notifications (organization_id, user_id, type, title, body, entity_type, entity_uid) "
        "VALUES (%s, %s, 'document', %s, %s, 'artifact', %s)",
        [firm.id, bob.id, f"Draft ready {SECRET}", "A draft is ready.", art.uid])
    share = A.post("/shares", json={"resource_type": "document", "resource_uid": doc.uid,
                                    "email": fx.external_email("client"), "verbs": ["view"]})
    s.check("fixture: the document is shared externally", share.status_code == 201, share.text[:160])
    run("INSERT INTO export_jobs (organization_id, requested_by, scope, format, status, expires_at) "
        "VALUES (%s, %s, 'context', 'json', 'ready', NOW() + INTERVAL '2 days')", [firm.id, alice.id])
    run("INSERT INTO search_learning_events (query_text, normalized_query, organization_id, user_id, metadata) "
        "VALUES (%s, %s, %s, %s, %s)", [f"bail {SECRET}", f"bail {SECRET}", firm.id, alice.id,
                                         as_jsonb({"matter_uid": matter.uid})])
    # Job records: a real ingest (queued — the workers are off) to copy from.
    up = A.post(f"/documents/upload?matter_uid={matter.uid}",
                files={"file": ("annexure.txt", f"Annexure {SECRET}".encode(), "text/plain")})
    s.check("fixture: an upload queues its ingest job", up.status_code == 200 and up.json().get("job_id"), up.text[:160])
    upload_uid = up.json()["document_uid"]
    source = fetch_one("SELECT id FROM orch_jobs WHERE organization_id = %s ORDER BY id LIMIT 1", [firm.id])["id"]
    done_job = clone_job(source, payload={"artifact_uid": art.uid, "facts": f"facts {SECRET}"}, status="succeeded",
                         result={"artifact": {"artifact_uid": art.uid}, "text": f"generated {SECRET}"})
    session_job = clone_job(source, payload={"session_uid": session.uid, "question": f"asked {SECRET}"},
                            status="succeeded", result={"answer": f"answered {SECRET}"})

    # What must survive everything below.
    other = fx.matter(firm, alice, "Unrelated matter")
    other_doc = fx.document(firm, alice, matter=other, text="Unrelated text that stays.")
    loose_doc = fx.document(firm, alice, text="A document in no matter.")
    separately = fx.document(firm, alice, matter=matter, text=f"Scheduled on its own {SECRET}")

    s.check("fixture: the marker is planted in every store", len(where_is(SECRET, firm.id)) >= 11,
            where_is(SECRET, firm.id))
    children = {"document": doc.id, "artifact": art.id, "session": session.id}
    event_id = fetch_one("SELECT id FROM workspace_events WHERE event_uid::text = %s", [event.uid])["id"]
    children["event"] = event_id

    # ---------------------------------------------------------------- delete
    s.section("delete: hidden at once, nothing removed")
    owner = principal(alice, firm)
    service.schedule(owner, "document", separately.uid, state="marked_for_deletion", reason="its own schedule")
    r = B.delete(f"/workspaces/{matter.uid}")
    s.check("a member without the delete verb is refused", r.status_code == 403, r.status_code)
    s.check("…and nothing is scheduled by the attempt", state_of("matter", matter.id) == "active")
    r = A.delete(f"/workspaces/{matter.uid}")
    body = r.json()
    s.check("the owner's delete is accepted", r.status_code == 200 and body.get("deleted") and body.get("scheduled"),
            r.text[:200])
    s.check("it says when the data will be removed", bool(body.get("purge_after")) and "restored" in body.get("note", ""))
    s.check("it counts what went with the matter",
            body["items"].get("document") == 2 and body["items"].get("artifact") == 1
            and body["items"].get("session") == 1 and body["items"].get("event") == 1, body["items"])
    s.check("the matter and everything in it is marked",
            state_of("matter", matter.id) == "marked_for_deletion"
            and all(state_of(t, i) == "marked_for_deletion" for t, i in children.items()))
    root = request_of("matter", matter.id)
    s.check("one request tracks it, with a child for each item", root["state"] == "queued" and fetch_one(
        "SELECT count(*) AS n FROM deletion_requests WHERE parent_id = %s AND state = 'queued'", [root["id"]])["n"] == 5)
    s.check("the item scheduled on its own is not adopted", request_of("document", separately.id)["parent_id"] is None)
    s.check("it is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = 'DATA_DELETION_REQUESTED' "
        "AND resource_id = %s", [firm.id, matter.uid])["n"] == 1)

    listed = A.get("/workspaces").json()["results"]
    s.check("it is gone from the matter list", matter.uid not in [m["matter_uid"] for m in listed])
    s.check("…and from the count", A.get("/workspaces?count_only=true").json()["count"] == 1)
    s.check("its documents are gone from the document list",
            {d["document_uid"] for d in A.get("/documents").json()["results"]} == {other_doc.uid, loose_doc.uid})
    s.check("…and the count", A.get("/documents?count_only=true").json()["count"] == 2)
    s.check("its drafts are gone from the draft list", A.get("/artifacts").json()["results"] == [])
    s.check("its sessions are gone from the session list", A.get("/sessions").json()["results"] == [])
    s.check("its events are gone from the calendar", A.get("/events").json()["results"] == [])
    s.check("it can still be opened by its address, to review before restoring",
            A.get(f"/workspaces/{matter.uid}").status_code == 200)
    s.check("…but not changed", A.patch(f"/workspaces/{matter.uid}", json={"title": "New"}).status_code in (403, 409))
    s.check("nothing has been removed", doc_file.is_file() and fetch_one(
        "SELECT extracted_text FROM workspace_documents WHERE id = %s", [doc.id])["extracted_text"] is not None
            and SECRET in fetch_one("SELECT content FROM workspace_artifacts WHERE id = %s", [art.id])["content"])
    again = A.delete(f"/workspaces/{matter.uid}")
    s.check("a second delete finds the first", again.status_code == 200 and again.json().get("deleted") is True
            and fetch_one("SELECT count(*) AS n FROM deletion_requests WHERE resource_type = 'matter' "
                          "AND resource_id = %s", [matter.id])["n"] == 1, again.text[:160])
    s.check("the sweep leaves it alone before its date", deletion.execute_due()["completed"] == 0
            and state_of("matter", matter.id) == "marked_for_deletion")

    scheduled = A.get("/org/retention/items").json()["results"]
    mine = next((i for i in scheduled if i["uid"] == matter.uid), None)
    s.check("the retention screen lists the matter once, with what it carries",
            mine is not None and mine["items_carried"] == 5 and mine["restorable"] is True
            and doc.uid not in [i["uid"] for i in scheduled], scheduled)
    s.check("…and the item scheduled on its own, apart", separately.uid in [i["uid"] for i in scheduled])
    s.check("a member who does not govern retention cannot read that list",
            B.get("/org/retention/items").status_code == 403)

    # --------------------------------------------------------------- restore
    s.section("restore: exactly what the delete scheduled")
    r = A.post(f"/org/retention/items/document/{doc.uid}", json={"state": "active"})
    s.check("an item cannot be pulled out of a matter that is still going",
            r.status_code == 409 and "matter" in r.json()["detail"]["message"], r.text[:200])
    r = A.post(f"/org/retention/items/matter/{matter.uid}", json={"state": "active", "reason": "deleted by mistake"})
    s.check("restoring the matter is accepted", r.status_code == 200 and r.json()["items_restored"] == 5, r.text[:200])
    s.check("the matter and its contents are active again", state_of("matter", matter.id) == "active"
            and all(state_of(t, i) == "active" for t, i in children.items()))
    s.check("the request is closed, with its children", request_of("matter", matter.id)["state"] == "cancelled"
            and fetch_one("SELECT count(*) AS n FROM deletion_requests WHERE parent_id = %s AND state <> 'cancelled'",
                          [root["id"]])["n"] == 0)
    s.check("it is back in the lists", matter.uid in [m["matter_uid"] for m in A.get("/workspaces").json()["results"]]
            and len(A.get("/artifacts").json()["results"]) == 1)
    s.check("the item scheduled on its own stays scheduled", state_of("document", separately.id) == "marked_for_deletion")

    # ------------------------------------------------------------ legal hold
    s.section("a legal hold")
    owner = principal(alice, firm)
    hold = holds.place(owner, title="Preservation notice", matter_uid=matter.uid,
                       reason="A court has asked for this matter to be preserved.")
    r = A.delete(f"/workspaces/{matter.uid}")
    s.check("a delete under a hold is refused, and says why", r.status_code == 409
            and r.json()["detail"]["code"] == "legal_hold", r.text[:200])
    s.check("nothing was scheduled", state_of("matter", matter.id) == "active"
            and matter.uid in [m["matter_uid"] for m in A.get("/workspaces").json()["results"]])
    s.check("the refusal is a recorded state, not a silent failure",
            request_of("matter", matter.id)["state"] == "legal_hold" and fetch_one(
                "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s "
                "AND event_type = 'DATA_DELETION_BLOCKED'", [firm.id])["n"] == 1)
    holds.release(principal(alice, firm), hold["uid"], reason="The preservation request was withdrawn.")
    deletion.execute_due()
    s.check("releasing the hold deletes nothing and schedules nothing", state_of("matter", matter.id) == "active"
            and request_of("matter", matter.id)["state"] == "legal_hold")

    r = A.delete(f"/workspaces/{matter.uid}")
    s.check("asked again after the release, the delete is accepted", r.status_code == 200
            and request_of("matter", matter.id)["state"] == "queued", r.text[:200])
    item_hold = holds.place(principal(alice, firm), title="Hold on one order",
                            resources=[{"type": "document", "uid": doc.uid}],
                            reason="This order is evidence in another proceeding.")
    make_due(matter)
    swept = deletion.execute_due()
    # `separately` has its own request and its own date, so the same pass removes it.
    s.check("a hold placed on one item afterwards stops the whole matter", swept["held"] == 1
            and state_of("matter", matter.id) == "marked_for_deletion", swept)
    s.check("…while the item scheduled on its own, now due, goes on its own", swept["completed"] == 1
            and state_of("document", separately.id) == "deleted", swept)
    s.check("…nothing in the matter was removed", SECRET in fetch_one(
        "SELECT content FROM workspace_artifacts WHERE id = %s", [art.id])["content"] and doc_file.is_file()
            and fetch_one("SELECT count(*) AS n FROM workspace_messages WHERE session_id = %s", [session.id])["n"] == 1)
    s.check("…and the held item says so", request_of("document", doc.id)["state"] == "legal_hold")
    s.check("the purge route refuses it too, naming the hold", isinstance(
        Suite.raises(service.purge, principal(alice, firm), "matter", matter.uid), RetentionError))
    holds.release(principal(alice, firm), item_hold["uid"], reason="The other proceeding has concluded.")
    swept = deletion.execute_due()
    s.check("when the hold lifts, nothing is removed that moment", swept["completed"] == 0 and doc_file.is_file()
            and SECRET in fetch_one("SELECT content FROM workspace_artifacts WHERE id = %s", [art.id])["content"])
    fresh = fetch_one("SELECT purge_after > NOW() + INTERVAL '1 day' AS later FROM retention_states "
                      "WHERE resource_type = 'document' AND resource_id = %s", [doc.id])
    s.check("…the held item gets a new grace period instead", request_of("document", doc.id)["state"] == "queued"
            and fresh["later"] is True)

    # ----------------------------------------------------- a purge that stops
    s.section("a purge that stops half way")
    make_due(matter)
    real = deletion._HANDLERS["search_removed"]
    calls = {"primary": 0}
    real_primary = deletion._HANDLERS["primary_data_removed"]

    def counted_primary(req):
        calls["primary"] += 1
        return real_primary(req)

    def broken(_req):
        raise RuntimeError(f"index offline {SECRET}")

    deletion._HANDLERS["primary_data_removed"] = counted_primary
    deletion._HANDLERS["search_removed"] = broken
    try:
        swept = deletion.execute_due()
    finally:
        deletion._HANDLERS["search_removed"] = real
    stopped = fetch_one("SELECT state, error, resource_type FROM deletion_requests WHERE organization_id = %s "
                        "AND state = 'failed' AND parent_id IS NOT NULL ORDER BY id LIMIT 1", [firm.id])
    s.check("the sweep reports the failure", swept["failed"] == 1 and swept["completed"] == 0, swept)
    s.check("the request says where it stopped", stopped is not None and stopped["error"] == "stopped at search_removed",
            stopped)
    s.check("…without the failure's own text", not fetch_one(
        "SELECT count(*) AS n FROM deletion_request_steps t WHERE request_id IN (SELECT id FROM deletion_requests "
        "WHERE organization_id = %s) AND row_to_json(t)::text LIKE %s", [firm.id, "%index offline%"])["n"])
    r = A.post(f"/org/retention/items/matter/{matter.uid}", json={"state": "active"})
    s.check("once removal has started there is no restore", r.status_code == 409
            and "already started" in r.json()["detail"]["message"], r.text[:200])
    primary_before = calls["primary"]
    swept = deletion.execute_due()
    deletion._HANDLERS["primary_data_removed"] = real_primary
    s.check("running it again finishes the job", swept["completed"] == 1 and swept["failed"] == 0, swept)
    s.check("…resuming after the stop that had succeeded, not repeating it",
            calls["primary"] == primary_before + (5 + 1) - 1, (primary_before, calls["primary"]))

    # ------------------------------------------------------------- the purge
    s.section("purge: every copy")
    s.check("the file is off the disk", not doc_file.exists())
    row = fetch_one("SELECT title, file_name, extracted_text, storage_path, metadata, is_deleted "
                    "FROM workspace_documents WHERE id = %s", [doc.id])
    s.check("the document's text, name and derived notes are gone", row["extracted_text"] is None
            and row["storage_path"] is None and row["file_name"] is None and row["metadata"] == {}
            and row["title"] == "Deleted document", row)
    s.check("its chunks are gone", fetch_one("SELECT count(*) AS n FROM workspace_document_chunks "
                                             "WHERE document_id = %s", [doc.id])["n"] == 0)
    row = fetch_one("SELECT title, content, metadata FROM workspace_artifacts WHERE id = %s", [art.id])
    s.check("the draft, its earlier versions and its evidence are gone", row["content"] == ""
            and row["metadata"] == {} and row["title"] == "Deleted draft", row)
    s.check("the session's messages are gone", fetch_one(
        "SELECT count(*) AS n FROM workspace_messages WHERE session_id = %s", [session.id])["n"] == 0)
    row = fetch_one("SELECT title, notes, location FROM workspace_events WHERE id = %s", [event_id])
    s.check("the event's detail is gone", row["notes"] is None and row["location"] is None
            and row["title"] == "Deleted event", row)
    row = fetch_one("SELECT title, client_name, description, court_name, case_number, metadata "
                    "FROM workspace_matters WHERE id = %s", [matter.id])
    s.check("the matter keeps no name, client or section", row["title"] == "Deleted matter"
            and row["client_name"] is None and row["description"] is None and row["case_number"] is None
            and row["metadata"] == {}, row)
    s.check("comments on it are gone", fetch_one(
        "SELECT count(*) AS n FROM resource_comments WHERE organization_id = %s", [firm.id])["n"] == 0)
    s.check("notifications that named it are gone", fetch_one(
        "SELECT count(*) AS n FROM notifications WHERE organization_id = %s AND entity_uid = %s",
        [firm.id, art.uid])["n"] == 0)
    s.check("the external link is revoked", fetch_one(
        "SELECT status, revoke_reason FROM resource_shares WHERE organization_id = %s AND resource_id = %s",
        [firm.id, doc.id])["status"] == "revoked")
    s.check("exports that could contain it have expired", fetch_one(
        "SELECT count(*) AS n FROM export_jobs WHERE organization_id = %s AND expires_at > NOW()", [firm.id])["n"] == 0)
    s.check("the query log no longer ties a search to it", fetch_one(
        "SELECT count(*) AS n FROM search_learning_events WHERE organization_id = %s", [firm.id])["n"] == 0)
    jobs = fetch_all("SELECT id, payload, result, partial_output FROM orch_jobs WHERE id = ANY(%s)",
                     [[done_job, session_job]])
    s.check("finished job records are emptied", all(j["payload"] == {"scrubbed": True} and j["result"] is None
                                                    and j["partial_output"] is None for j in jobs), jobs)
    s.check("…with the frames they streamed", fetch_one(
        "SELECT count(*) AS n FROM orch_job_events WHERE job_id = ANY(%s)", [[done_job, session_job]])["n"] == 0)
    s.check("the ingest job still waiting for that upload is cancelled", fetch_one(
        "SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s AND payload ->> 'document_uid' = %s "
        "AND status IN ('created', 'queued', 'running', 'retrying') AND NOT cancel_requested",
        [firm.id, upload_uid])["n"] == 0)
    s.check("nothing recorded about the matter is left: no value, no settled conflict, no proposal", fetch_one(
        "SELECT (SELECT count(*) FROM matter_facts WHERE matter_id = %s) + (SELECT count(*) FROM matter_proposals "
        "WHERE matter_id = %s) + (SELECT count(*) FROM matter_fact_resolutions WHERE matter_id = %s) AS n",
        [matter.id, matter.id, matter.id])["n"] == 0)
    s.check("nor a person, a record, an earlier version of one, or a link", fetch_one(
        "SELECT (SELECT count(*) FROM matter_entities WHERE matter_id = %s) + (SELECT count(*) FROM matter_records "
        "WHERE matter_id = %s) + (SELECT count(*) FROM matter_links WHERE matter_id = %s) "
        "+ (SELECT count(*) FROM matter_record_versions v WHERE NOT EXISTS (SELECT 1 FROM matter_records r "
        "WHERE r.id = v.record_id)) AS n", [matter.id, matter.id, matter.id])["n"] == 0)
    s.check("nor any of the research done in it: no question, run, saved item, collection or trail", fetch_one(
        "SELECT (SELECT count(*) FROM matter_research_questions WHERE matter_id = %s) + (SELECT count(*) FROM "
        "matter_research_runs WHERE matter_id = %s) + (SELECT count(*) FROM matter_research_items WHERE "
        "matter_id = %s) + (SELECT count(*) FROM matter_research_collections WHERE matter_id = %s) + (SELECT "
        "count(*) FROM matter_research_events WHERE matter_id = %s) AS n", [matter.id] * 5)["n"] == 0)
    s.check("the marker is in no store at all", where_is(SECRET, firm.id) == [], where_is(SECRET, firm.id))

    s.section("purge: what remains, and what was never touched")
    ids = {"matter": matter.id, **children}
    s.check("each row survives as a tombstone", all(state_of(t, i) == "deleted" for t, i in ids.items()))
    s.check("…with a record of what went", fetch_one(
        "SELECT count(*) AS n FROM purge_tombstones WHERE organization_id = %s", [firm.id])["n"] == 7)
    steps = [r["step"] for r in fetch_all(
        "SELECT step FROM deletion_request_steps WHERE request_id = %s AND status IN ('succeeded', 'skipped') "
        "ORDER BY id", [request_of("matter", matter.id)["id"]])]
    s.check("the matter's request records every stop", all(step in steps for step in deletion.STEPS), steps)
    s.check("…and is complete", request_of("matter", matter.id)["state"] == "completed" and fetch_one(
        "SELECT count(*) AS n FROM deletion_requests WHERE organization_id = %s AND state NOT IN "
        "('completed', 'cancelled')", [firm.id])["n"] == 0)
    s.check("the item scheduled on its own went with its matter", state_of("document", separately.id) == "deleted")
    s.check("completion and each purge are audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = 'DATA_DELETION_COMPLETED'",
        [firm.id])["n"] == 7 and fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = 'RESOURCE_PURGED'",
        [firm.id])["n"] == 7)
    s.check("the audit trail carries counts, not content", not fetch_one(
        "SELECT count(*) AS n FROM audit_events t WHERE organization_id = %s AND event_type IN "
        "('DATA_DELETION_COMPLETED', 'RESOURCE_PURGED', 'DATA_DELETION_REQUESTED') "
        "AND row_to_json(t)::text LIKE %s", [firm.id, f"%{SECRET}%"])["n"])
    s.check("the matter no longer opens", A.get(f"/workspaces/{matter.uid}").status_code == 404)
    s.check("…and cannot be restored", A.post(f"/org/retention/items/matter/{matter.uid}",
                                               json={"state": "active"}).status_code in (403, 404, 409))
    s.check("the unrelated matter is untouched", state_of("matter", other.id) == "active" and fetch_one(
        "SELECT extracted_text FROM workspace_documents WHERE id = %s", [other_doc.id])["extracted_text"]
            == "Unrelated text that stays.")
    s.check("…and the document in no matter", fetch_one(
        "SELECT extracted_text, is_deleted FROM workspace_documents WHERE id = %s", [loose_doc.id])["is_deleted"] is False)
    s.check("the lists show only what is left", [m["matter_uid"] for m in A.get("/workspaces").json()["results"]]
            == [other.uid] and A.get("/documents?count_only=true").json()["count"] == 2)

    # ---------------------------------------------------------- housekeeping
    s.section("housekeeping")
    old = clone_job(source, payload={"note": f"old {SECRET}"}, status="succeeded",
                    result={"text": f"old result {SECRET}"}, age_days=40)
    recent = clone_job(source, payload={"note": "recent"}, status="succeeded", result={"text": "recent"}, age_days=2)
    pruned = maintenance.prune_job_records(organization_id=firm.id)
    rows = {r["id"]: r for r in fetch_all("SELECT id, payload, result FROM orch_jobs WHERE id = ANY(%s)", [[old, recent]])}
    s.check("a job record past the window is emptied", pruned["job_records_emptied"] == 1
            and rows[old]["payload"] == {"scrubbed": True} and rows[old]["result"] is None, pruned)
    s.check("…a recent one is kept", rows[recent]["payload"] == {"note": "recent"})
    s.check("…and a second pass finds nothing to do",
            maintenance.prune_job_records(organization_id=firm.id)["job_records_emptied"] == 0)
    run("INSERT INTO search_learning_events (query_text, organization_id, user_id, created_at) VALUES "
        "(%s, %s, %s, NOW() - INTERVAL '200 days'), (%s, %s, %s, NOW() - INTERVAL '3 days')",
        ["old query", firm.id, alice.id, "recent query", firm.id, alice.id])
    pruned = maintenance.prune_search_events(organization_id=firm.id)
    left = [r["query_text"] for r in fetch_all(
        "SELECT query_text FROM search_learning_events WHERE organization_id = %s", [firm.id])]
    s.check("a query-log row past the window is deleted, a recent one kept",
            pruned["search_events_deleted"] == 1 and left == ["recent query"], (pruned, left))
    run("INSERT INTO outbound_messages (organization_id, recipient, kind, subject, body, status, created_at, sent_at) "
        "VALUES (%s, %s, 'invitation', 'old', %s, 'sent', NOW() - INTERVAL '45 days', NOW() - INTERVAL '45 days'), "
        "(%s, %s, 'invitation', 'recent', 'body', 'sent', NOW() - INTERVAL '2 days', NOW() - INTERVAL '2 days'), "
        "(%s, %s, 'invitation', 'owed', 'body', 'queued', NOW() - INTERVAL '45 days', NULL)",
        [firm.id, fx.external_email("old"), f"link {SECRET}", firm.id, fx.external_email("recent"),
         firm.id, fx.external_email("owed")])
    pruned = maintenance.prune_outbound_messages(organization_id=firm.id)
    left = sorted(r["subject"] for r in fetch_all(
        "SELECT subject FROM outbound_messages WHERE organization_id = %s AND subject IN ('old', 'recent', 'owed')",
        [firm.id]))
    s.check("delivered mail past the window is deleted; recent and unsent mail is kept",
            pruned["messages_deleted"] == 1 and left == ["owed", "recent"], (pruned, left))
    s.check("a window of zero switches a step off", maintenance.prune_job_records(0) == {"skipped": "disabled"}
            and maintenance.prune_search_events(0) == {"skipped": "disabled"}
            and maintenance.prune_outbound_messages(0) == {"skipped": "disabled"})

    ran = []
    real_steps = maintenance.STEPS
    maintenance.STEPS = (("first", lambda: ran.append("first") or {"ok": True}),
                         ("broken", lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
                         ("last", lambda: ran.append("last") or {"ok": True}))
    try:
        summary = maintenance.run_once()
        s.check("one failing step does not stop the pass", ran == ["first", "last"]
                and summary["broken"] == {"error": "RuntimeError"}, summary)
        with db_cursor(commit=True) as held:
            held.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [maintenance.LOCK_KEY])
            s.check("a second process skips while one is running", maintenance.run_once() == {"skipped": "locked"})
    finally:
        maintenance.STEPS = real_steps
    # Pinned as an exact list on purpose: the order carries meaning, and the
    # one that matters is `deletions` before `accounts` — an account's items
    # are removed by the walk above when they are due, and by the account's
    # own removal when they are not, so reversing those two would leave
    # orphans. Four steps joined the list with the Command Center —
    # `governance` (expiring approvals and step-up proofs), `registry` (the
    # product catalogue and feature-flag targets), `complimentary` (free access
    # running out) and `objectives` (one measurement per service objective, so
    # a trend exists). All four sit after the two that are ordered against each
    # other and touch neither.
    #
    # ⚠️ This is the **third** independent copy of the step list. The other two
    # are `orchestration/maintenance.py::STEPS` itself and
    # `automation/catalog.py`, whose `catalog.check()` asserts those two match
    # in order — so `automation_check.py` passing says nothing about this list.
    # Adding a step means editing all three, and only this suite catches the
    # third. Four more joined with the notification spine, and their order
    # carries meaning too: `client_events` (the gate turns a pending event into
    # delivery rows) must precede `client_deliveries` (which sends them), or a
    # pass would deliver rows the previous pass had not yet written; and
    # `outbound_delivery` (sends queued mail) must precede
    # `outbound_messages` (which prunes old mail), or a pass could prune a
    # message it had not yet tried to send.
    s.check("the scheduled pass has all eighteen steps, items before the accounts that own them",
            [name for name, _ in maintenance.STEPS]
            == ["deletions", "accounts", "unconfirmed_accounts", "login_throttle", "retention", "exports",
                "governance", "registry", "complimentary", "objectives", "privacy", "job_records",
                "search_events", "client_events", "client_deliveries", "webhook_delivery",
                "outbound_delivery", "outbound_messages"])
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    try:
        ids = [o.id for o in fx.orgs] + [u.personal_id for u in fx.users]
        run("DELETE FROM search_learning_events WHERE organization_id = ANY(%s)", [ids])
        run("DELETE FROM export_jobs WHERE organization_id = ANY(%s)", [ids])
    except Exception:  # noqa: BLE001
        pass

s.finish(fx)
