"""Deletion as a tracked request that reaches every copy.

    request(p, type, uid, reason=...)   -> schedule: hide now, purge after the grace period
    cancel(type, id, actor=..., cur=)   -> restore: undo exactly what one request scheduled
    execute(request_id, ...)            -> purge: walk every store, recording each stop
    execute_due(limit=...)              -> purge whatever has passed its date
    listing(p, state=...)               -> what is scheduled, for the person who governs it

A piece of work is not one row. A draft is its content, the earlier versions
kept for undo, the evidence gathered to write it, the comments on it, the links
that share it, the notifications that name it and the job records that still
hold the text it was generated from. Removing the content and calling that
"deleted" leaves the rest readable, which is the failure this module exists to
prevent.

So a deletion walks a fixed list of stores, in a fixed order, and writes down
what it found at each. `deletion_requests.state` is the last stop completed;
`deletion_request_steps` is the record. A request that stopped half way says
where, and running it again resumes from there — every stop is safe to repeat.

Four rules:

**A legal hold is a state, never a silent failure.** Asking to delete something
that is held is refused and recorded (`legal_hold`), and the item is left
exactly as it was. A hold placed *after* a deletion was scheduled suspends it:
the request waits in `legal_hold`, and when the hold is released it goes back
to `queued` with a fresh grace period, so nothing is removed the moment a hold
lifts.

**Deleting a matter deletes what is in it.** Its documents, drafts, sessions
and events are scheduled with it as child requests, so restoring the matter
restores precisely those and nothing that was scheduled separately. A matter is
purged whole or not at all: while anything in it is held, or not yet due,
nothing in it is removed.

**Nothing is removed before its date.** `request` only marks and hides. The
grace period (`retention.grace_days`) is what makes a mistaken delete
recoverable, and `execute` refuses to run early unless a platform operator
says so explicitly.

**Once removal has started there is no restore.** `started()` is what the
restore path asks first.
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any, Callable

from Backend.authz import audit as authz_audit, clock, engine, guard, resources as res
from Backend.authz.guard import AccessDenied
from Backend.authz.principal import Principal, bump_versions
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.retention import holds, service as retention

log = logging.getLogger("madhav.retention.deletion")

#: The stops, in order. Each is also the state a request is in once it is done.
STEPS: tuple[str, ...] = (
    "primary_data_removed", "derived_data_removed", "search_removed", "vector_removed",
    "cache_invalidated", "pending_jobs_cancelled", "external_processors_handled",
)
#: States in which nothing has been removed yet, so the request can still be closed.
_RESTORABLE = ("requested", "authorized", "queued", "legal_hold")

#: What a matter carries with it. The tables are `retention.TABLES`: one map
#: of what has a retention state, read here rather than written out again.
CHILDREN: tuple[str, ...] = ("document", "artifact", "session", "event")

#: The job-payload key that names each kind of item.
_PAYLOAD_KEYS = {"matter": "matter_uid", "document": "document_uid", "artifact": "artifact_uid",
                 "session": "session_uid"}

_NOTE = ("It is hidden now and can be restored until the date shown. After that it is removed, "
         "with everything derived from it.")


class DeletionError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_COLUMNS = ("id, request_uid::text AS uid, organization_id, resource_type, resource_id, resource_uid, "
            "parent_id, state, reason, requested_by, purge_after, error, created_at, updated_at, completed_at")


def open_request(resource_type: str, resource_id: int) -> dict[str, Any] | None:
    row = fetch_one(
        f"SELECT {_COLUMNS} FROM deletion_requests WHERE resource_type = %s AND resource_id = %s "
        "AND state NOT IN ('completed', 'cancelled') ORDER BY id DESC LIMIT 1",
        [resource_type, resource_id])
    return dict(row) if row else None


def _request(request_id: int) -> dict[str, Any] | None:
    row = fetch_one(f"SELECT {_COLUMNS} FROM deletion_requests WHERE id = %s", [request_id])
    return dict(row) if row else None


def _children(request_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in fetch_all(
        f"SELECT {_COLUMNS} FROM deletion_requests WHERE parent_id = %s ORDER BY id", [request_id])]


def _done_steps(request_id: int) -> set[str]:
    return {r["step"] for r in fetch_all(
        "SELECT step FROM deletion_request_steps WHERE request_id = %s AND status IN ('succeeded', 'skipped') "
        "AND step = ANY(%s)", [request_id, list(STEPS)])}


def started(resource_type: str, resource_id: int) -> bool:
    """Whether anything has already been removed under this item's open request."""
    req = open_request(resource_type, resource_id)
    if req is None:
        return False
    if req["state"] not in _RESTORABLE or _done_steps(int(req["id"])):
        return True
    return any(child["state"] not in (*_RESTORABLE, "cancelled") for child in _children(int(req["id"])))


def _due(req: dict[str, Any]):
    """When this request may run.

    The retention schedule is the date a person reads and the one the
    retention screen changes, so it is the one that counts; the request's own
    copy is what it was when the request was made.
    """
    row = fetch_one("SELECT purge_after FROM retention_states WHERE resource_type = %s AND resource_id = %s "
                    "AND state = 'marked_for_deletion'", [req["resource_type"], int(req["resource_id"])])
    return (row or {}).get("purge_after") or req.get("purge_after")


def _matter_of(resource_type: str, resource_id: int) -> int | None:
    if resource_type == "matter":
        return resource_id
    row = fetch_one(f"SELECT matter_id FROM {retention.TABLES[resource_type][0]} WHERE id = %s", [resource_id])
    return (row or {}).get("matter_id")


# ---------------------------------------------------------------------------
# Requesting — schedule and hide
# ---------------------------------------------------------------------------

def _insert(cur, *, org: int, resource_type: str, resource_id: int, resource_uid: str, state: str,
            reason: str, actor: Principal | None, purge_after, parent_id: int | None = None) -> dict[str, Any]:
    cur.execute(
        """
        INSERT INTO deletion_requests (organization_id, resource_type, resource_id, resource_uid, parent_id,
                                       state, reason, requested_by, purge_after)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (resource_type, resource_id) WHERE state NOT IN ('completed', 'cancelled')
        DO UPDATE SET state = EXCLUDED.state, reason = EXCLUDED.reason, purge_after = EXCLUDED.purge_after,
                      parent_id = COALESCE(EXCLUDED.parent_id, deletion_requests.parent_id),
                      requested_by = COALESCE(EXCLUDED.requested_by, deletion_requests.requested_by),
                      error = NULL, updated_at = NOW()
        RETURNING id, request_uid::text AS uid, state
        """,
        [org, resource_type, resource_id, resource_uid, parent_id, state, reason or "",
         actor.user_id if actor else None, purge_after])
    return dict(cur.fetchone())


def _matter_children(matter_id: int) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for resource_type in CHILDREN:
        table, uid_col = retention.TABLES[resource_type]
        extra = " AND is_deleted = false" if resource_type == "document" else ""
        rows = fetch_all(
            f"SELECT id, {uid_col}::text AS uid FROM {table} WHERE matter_id = %s "
            f"AND retention_state <> 'deleted'{extra} ORDER BY id", [matter_id])
        found.extend((resource_type, int(r["id"]), r["uid"]) for r in rows)
    return found


def request(p: Principal, resource_type: str, resource_uid: str, *, reason: str = "") -> dict[str, Any]:
    """Delete one item (and, for a matter, everything in it).

    The item is marked and disappears from lists at once. Its content is
    untouched until the grace period ends, and restoring it brings it back.
    """
    if resource_type not in retention.TABLES:
        raise DeletionError("invalid", "That kind of item cannot be deleted this way.", status=422)
    target = res.by_type(resource_type, resource_uid)
    try:
        target = guard.require(f"{resource_type}.delete", target, who=p)
    except AccessDenied as denied:
        code = getattr(denied.decision, "reason", None)
        # Both reasons are only ever reached by someone who could otherwise
        # delete it: the engine weighs an item's state after every permission
        # check. So answering them tells the caller nothing they may not know.
        if target is None or code not in ("LEGAL_HOLD", "RETENTION_SCHEDULED"):
            raise
        if code == "RETENTION_SCHEDULED":
            return _already_scheduled(resource_type, int(target.id), resource_uid)
        with db_cursor(commit=True) as cur:
            row = _insert(cur, org=int(target.org_id), resource_type=resource_type,
                          resource_id=int(target.id), resource_uid=resource_uid, state="legal_hold",
                          reason=reason, actor=p, purge_after=None)
            authz_audit.change(cur, p, "DATA_DELETION_BLOCKED", organization_id=int(target.org_id),
                               resource_type=resource_type, resource_id=resource_uid,
                               action=f"{resource_type}.delete", reason=reason or None,
                               matter_id=target.matter_id, new={"state": "legal_hold", "request": row["uid"]})
        raise DeletionError("legal_hold", "This is under a legal hold and must be preserved. "
                                          "Nothing was scheduled for deletion.", status=409) from None
    return schedule_authorized(p, target, resource_type, resource_uid, reason=reason,
                               action=f"{resource_type}.delete",
                               previous=retention.current_state(resource_type, int(target.id)))


def _already_scheduled(resource_type: str, resource_id: int, resource_uid: str) -> dict[str, Any]:
    """A second Delete finds the first, and changes nothing."""
    existing = open_request(resource_type, resource_id) or {}
    row = fetch_one("SELECT purge_after FROM retention_states WHERE resource_type = %s AND resource_id = %s",
                    [resource_type, resource_id]) or {}
    return to_jsonable({
        "scheduled": True, "already": True, "request_uid": existing.get("uid"),
        "resource_type": resource_type, "uid": resource_uid, "state": existing.get("state") or "queued",
        "purge_after": existing.get("purge_after") or row.get("purge_after"), "items": {}, "held": 0,
        "note": _NOTE,
    })


def schedule_authorized(p: Principal, target, resource_type: str, resource_uid: str, *, reason: str,
                        action: str, previous: str) -> dict[str, Any]:
    """The schedule itself, for a caller already authorized.

    Two doors lead here: Delete (`request`, the `delete` verb) and the
    retention screen's "mark for deletion" (`retention.schedule`, the `archive`
    verb). Both produce the same tracked request, so what "scheduled for
    deletion" means does not depend on which was used.
    """
    org, resource_id = int(target.org_id), int(target.id)
    purge_after = clock.now() + timedelta(days=retention.grace_days(org))
    children = _matter_children(resource_id) if resource_type == "matter" else []

    counts: dict[str, int] = {}
    held = 0
    with db_cursor(commit=True) as cur:
        root = _insert(cur, org=org, resource_type=resource_type, resource_id=resource_id,
                       resource_uid=resource_uid, state="queued", reason=reason, actor=p,
                       purge_after=purge_after)
        retention._write_state(cur, org, resource_type, resource_id, "marked_for_deletion", reason=reason,
                               purge_after=purge_after, actor=p)
        for child_type, child_id, child_uid in children:
            if holds.blocks(child_type, child_id, matter_id=None) is not None:
                # Held on its own account: it stays, visibly, and the matter's
                # deletion waits for it rather than leaving it without a home.
                _insert(cur, org=org, resource_type=child_type, resource_id=child_id, resource_uid=child_uid,
                        state="legal_hold", reason=reason, actor=p, purge_after=None, parent_id=root["id"])
                held += 1
                continue
            if retention.current_state(child_type, child_id) == "marked_for_deletion":
                continue        # scheduled separately already; not this request's to restore
            _insert(cur, org=org, resource_type=child_type, resource_id=child_id, resource_uid=child_uid,
                    state="queued", reason=reason, actor=p, purge_after=purge_after, parent_id=root["id"])
            retention._write_state(cur, org, child_type, child_id, "marked_for_deletion", reason=reason,
                                   purge_after=purge_after, actor=p)
            counts[child_type] = counts.get(child_type, 0) + 1
        authz_audit.change(cur, p, "DATA_DELETION_REQUESTED", organization_id=org, resource_type=resource_type,
                           resource_id=resource_uid, action=action, reason=reason or None,
                           matter_id=target.matter_id,
                           previous={"retention_state": previous},
                           new={"retention_state": "marked_for_deletion", "state": "queued",
                                "purge_after": purge_after.isoformat(), "items": counts, "held": held,
                                "request": root["uid"]})
        bump_versions(cur, f"org:{org}")
    return to_jsonable({
        "scheduled": True, "request_uid": root["uid"], "resource_type": resource_type, "uid": resource_uid,
        "state": "queued", "purge_after": purge_after, "items": counts, "held": held, "note": _NOTE,
    })


def cancel(resource_type: str, resource_id: int, *, actor: Principal | None, cur) -> dict[str, int]:
    """Restore: close the open request and bring back what it scheduled.

    Runs inside the caller's transaction (`retention.schedule` restoring the
    item itself, after asking `started()`). Only children this request marked
    are restored — one that was scheduled on its own stays scheduled.
    """
    cur.execute(
        "UPDATE deletion_requests SET state = 'cancelled', updated_at = NOW(), completed_at = NOW() "
        "WHERE resource_type = %s AND resource_id = %s AND state = ANY(%s) RETURNING id, organization_id",
        [resource_type, resource_id, list(_RESTORABLE)])
    row = cur.fetchone()
    if not row:
        return {"restored": 0}
    restored = 0
    cur.execute("SELECT id, resource_type, resource_id, state FROM deletion_requests WHERE parent_id = %s",
                [row["id"]])
    for child in [dict(r) for r in cur.fetchall()]:
        if child["state"] not in _RESTORABLE:
            continue
        if child["state"] != "legal_hold" or retention.current_state(
                child["resource_type"], int(child["resource_id"])) == "marked_for_deletion":
            retention._write_state(cur, int(row["organization_id"]), child["resource_type"],
                                   int(child["resource_id"]), "active", reason="restored with its matter",
                                   purge_after=None, actor=actor)
            restored += 1
        cur.execute("UPDATE deletion_requests SET state = 'cancelled', updated_at = NOW(), "
                    "completed_at = NOW() WHERE id = %s", [child["id"]])
    return {"restored": restored}


# ---------------------------------------------------------------------------
# The stops
# ---------------------------------------------------------------------------

def _primary(req: dict[str, Any]) -> dict[str, Any]:
    return retention._remove_payload(req["resource_type"], int(req["resource_id"]), int(req["organization_id"]))


def _derived(req: dict[str, Any]) -> dict[str, Any]:
    """Everything that was computed from the item or written about it."""
    rtype, rid, org = req["resource_type"], int(req["resource_id"]), int(req["organization_id"])
    out: dict[str, Any] = {}
    if rtype == "document":
        # The documents module owns that table, so it is what empties it.
        from Backend.documents.service import purge_derived

        out.update(purge_derived(rid))
        # What was read from it and recorded on its matter: the quoted passages
        # go, and a value nobody confirmed goes with them.
        from Backend.casespace.retention import purge_document

        out["casespace"] = purge_document(rid, req.get("resource_uid"))
        # A file a person attached to a study question: the passages quoted
        # from it in the answers that were kept go with it.
        if req.get("resource_uid"):
            from Backend.sessions.service import forget_document

            out["study_passages"] = forget_document(str(req["resource_uid"]), org)
    elif rtype == "matter":
        # Everything recorded about the matter. Its row stays as a tombstone,
        # so nothing cascades; this is what removes it.
        from Backend.casespace.retention import purge_matter

        out["casespace"] = purge_matter(rid)
    elif rtype == "artifact" and req.get("resource_uid"):
        # What a lawyer said while drafting it and the matter was offered:
        # undecided offers go with the draft; decided ones lose the sentence.
        from Backend.casespace.draft_context import purge_artifact

        out["casespace"] = purge_artifact(str(req["resource_uid"]))

    if rtype == "artifact":
        # The Word file the draft was imported from, if it was. The foreign key
        # cascades from `workspace_artifacts`, but the artifact's row is kept
        # below as a tombstone — so nothing cascades, and without this the
        # client's `.docx` would outlive the draft it became.
        from Backend.format_profiles.service import purge_sources

        out.update(purge_sources(artifact_id=rid))
    with db_cursor(commit=True) as cur:
        if rtype == "artifact":
            # Earlier versions kept for undo, and the evidence it was written from.
            cur.execute("UPDATE workspace_artifacts SET metadata = '{}'::jsonb WHERE id = %s", [rid])
            out["versions_and_evidence"] = True
        elif rtype == "session":
            cur.execute("UPDATE workspace_sessions SET metadata = '{}'::jsonb WHERE id = %s", [rid])
            # What the person said about a study answer in it. The session's row
            # stays as a tombstone, so nothing cascades; this is what removes it.
            cur.execute("SELECT to_regclass('public.study_feedback') IS NOT NULL AS present")
            if cur.fetchone()["present"]:
                cur.execute("DELETE FROM study_feedback WHERE session_id = %s RETURNING id", [rid])
                out["study_feedback"] = len(cur.fetchall())
        elif rtype == "event":
            cur.execute("UPDATE workspace_events SET metadata = '{}'::jsonb WHERE id = %s", [rid])
        cur.execute("DELETE FROM resource_comments WHERE organization_id = %s AND resource_type = %s "
                    "AND resource_id = %s RETURNING id", [org, rtype, rid])
        out["comments"] = len(cur.fetchall())
        cur.execute("DELETE FROM notifications WHERE organization_id = %s AND entity_uid = %s RETURNING id",
                    [org, req["resource_uid"]])
        out["notifications"] = len(cur.fetchall())
    return out


def _search(req: dict[str, Any]) -> dict[str, Any]:
    """Private work is in no search index. What search does keep is the query
    log, which records the matter or session a query was made from."""
    key = {"matter": "matter_uid", "session": "session_uid"}.get(req["resource_type"])
    if key is None:
        return {"skipped": "this kind of item is not referenced by search records"}
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM search_learning_events WHERE organization_id = %s AND metadata ->> %s = %s "
                    "RETURNING id", [int(req["organization_id"]), key, req["resource_uid"]])
        return {"search_events": len(cur.fetchall())}


def _vector(req: dict[str, Any]) -> dict[str, Any]:
    """Chunks are what an embedding would be computed from, so none may remain."""
    if req["resource_type"] != "document":
        return {"skipped": "only documents are chunked"}
    from Backend.documents.service import purge_chunks

    return purge_chunks(int(req["resource_id"]))


def _cache(req: dict[str, Any]) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        bump_versions(cur, f"org:{int(req['organization_id'])}")
    return {"versions_bumped": True}


def _jobs(req: dict[str, Any]) -> dict[str, Any]:
    """Stop work in flight, and empty the records of work that finished.

    A job row keeps what it was asked (`payload`), what it produced (`result`,
    `partial_output`) and the frames it streamed. For a draft that is the
    client's facts going in and the draft coming out.
    """
    key = _PAYLOAD_KEYS.get(req["resource_type"])
    if key is None:
        return {"skipped": "no job refers to this kind of item"}
    org, uid = int(req["organization_id"]), req["resource_uid"]
    clauses, params = ["payload ->> %s = %s"], [key, uid]
    if req["resource_type"] == "artifact":
        clauses.append("result -> 'artifact' ->> 'artifact_uid' = %s")
        params.append(uid)
    if req["resource_type"] == "matter":
        clauses.append("matter_id = %s")
        params.append(int(req["resource_id"]))
    rows = fetch_all(
        f"SELECT id, request_id, workflow_id, status FROM orch_jobs WHERE organization_id = %s "
        f"AND ({' OR '.join(clauses)})", [org, *params])
    # Counted here, before the records are emptied: afterwards nothing ties a
    # transfer back to this item. The last stop reports it.
    transfers = 0
    if rows:
        found = fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s "
                          "AND event_type = 'EXTERNAL_LLM_TRANSFER' AND job_id = ANY(%s)",
                          [org, [int(r["id"]) for r in rows]])
        transfers = int((found or {}).get("n") or 0)
    active = [r for r in rows if r["status"] in ("created", "queued", "running", "retrying")]
    cancelled = 0
    if active:
        from Backend.orchestration import runtime, store

        for job in active:
            if store.request_cancel(int(job["id"]), "the item it was working on was deleted") is not None:
                cancelled += 1
                try:
                    runtime.cancel_in_process(int(job["id"]), "the item it was working on was deleted")
                except Exception:       # not running in this process: the heartbeat delivers it
                    pass
    finished = [r for r in rows if r not in active]
    if finished:
        scrub_job_records([int(r["id"]) for r in finished])
    return {"jobs_cancelled": cancelled, "job_records_emptied": len(finished),
            "external_model_transfers": transfers}


def scrub_job_records(job_ids: list[int]) -> int:
    """Empty finished jobs of everything they carried, keeping the row.

    What was asked, what came back, and the frames streamed on the way. The
    row stays for counting and for provenance, which holds no content. Also the
    retention sweep's tool for old job records (`orchestration/maintenance`).
    """
    if not job_ids:
        return 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE orch_jobs SET payload = jsonb_build_object('scrubbed', true), result = NULL, "
            "partial_output = NULL, error_detail = NULL, updated_at = NOW() "
            "WHERE id = ANY(%s) AND status NOT IN ('created', 'queued', 'running', 'retrying') "
            "RETURNING id, request_id, workflow_id", [job_ids])
        done = [dict(r) for r in cur.fetchall()]
        ids = [int(r["id"]) for r in done]
        if ids:
            cur.execute("DELETE FROM orch_job_events WHERE job_id = ANY(%s)", [ids])
            requests = sorted({int(r["request_id"]) for r in done if r.get("request_id")})
            if requests:
                cur.execute("UPDATE orch_requests SET response = NULL WHERE id = ANY(%s)", [requests])
            workflows = sorted({int(r["workflow_id"]) for r in done if r.get("workflow_id")})
            if workflows:
                # Only a workflow with nothing still running: its result is the
                # same text its last job produced.
                cur.execute(
                    "UPDATE orch_workflows w SET result = NULL, error_detail = NULL WHERE w.id = ANY(%s) "
                    "AND NOT EXISTS (SELECT 1 FROM orch_jobs j WHERE j.workflow_id = w.id "
                    "AND j.status IN ('created', 'queued', 'running', 'retrying'))", [workflows])
    return len(ids)


def _external(req: dict[str, Any]) -> dict[str, Any]:
    """Copies that left the workspace: shared links, export files, a provider."""
    rtype, rid, org = req["resource_type"], int(req["resource_id"]), int(req["organization_id"])
    out: dict[str, Any] = {}
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE resource_shares SET status = 'revoked', revoked_at = NOW(), revoke_reason = %s "
            "WHERE organization_id = %s AND resource_type = %s AND resource_id = %s AND status = 'active' "
            "RETURNING id", ["the shared item was deleted", org, rtype, rid])
        out["shares_revoked"] = len(cur.fetchall())
        # An export is a point-in-time copy of the workspace. Any that is still
        # downloadable may contain this item, so they all expire now; the
        # export sweep removes the files.
        cur.execute("UPDATE export_jobs SET expires_at = NOW() WHERE organization_id = %s "
                    "AND status = 'ready' AND (expires_at IS NULL OR expires_at > NOW()) RETURNING id", [org])
        out["exports_expired"] = len(cur.fetchall())
    counted = fetch_one("SELECT detail FROM deletion_request_steps WHERE request_id = %s AND step = %s",
                        [int(req["id"]), "pending_jobs_cancelled"])
    transfers = int(((counted or {}).get("detail") or {}).get("external_model_transfers") or 0)
    out["external_model_transfers"] = transfers
    # A provider cannot be made to forget from here. If anything was sent, the
    # request says so, and asking the provider is a person's job.
    out["provider_follow_up_needed"] = transfers > 0
    return out


_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "primary_data_removed": _primary,
    "derived_data_removed": _derived,
    "search_removed": _search,
    "vector_removed": _vector,
    "cache_invalidated": _cache,
    "pending_jobs_cancelled": _jobs,
    "external_processors_handled": _external,
}


# ---------------------------------------------------------------------------
# Executing — the purge
# ---------------------------------------------------------------------------

def _set_state(request_id: int, state: str, *, error: str | None = None, done: bool = False) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE deletion_requests SET state = %s, error = %s, updated_at = NOW(), "
            "completed_at = CASE WHEN %s THEN NOW() ELSE completed_at END WHERE id = %s",
            [state, error, done, request_id])


def _record(request_id: int, step: str, status: str, detail: dict[str, Any]) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO deletion_request_steps (request_id, step, status, detail)
            VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (request_id, step) DO UPDATE
                SET status = EXCLUDED.status, detail = EXCLUDED.detail, finished_at = NOW()
            """,
            [request_id, step, status, json.dumps(to_jsonable(detail))])


def ensure_request(resource_type: str, resource_id: int, resource_uid: str, org: int, *,
                   reason: str, actor: Principal | None, purge_after) -> dict[str, Any]:
    """The request an explicit purge runs under, created if the item was
    scheduled before requests existed."""
    existing = open_request(resource_type, resource_id)
    if existing is not None:
        return existing
    with db_cursor(commit=True) as cur:
        row = _insert(cur, org=org, resource_type=resource_type, resource_id=resource_id,
                      resource_uid=resource_uid, state="queued", reason=reason, actor=actor,
                      purge_after=purge_after)
    return _request(int(row["id"])) or row


def _hold_placed(req: dict[str, Any], matter_id: int | None) -> None:
    """A hold found at purge time: the request waits, and says why."""
    _set_state(int(req["id"]), "legal_hold")
    _record(int(req["id"]), "legal_hold", "skipped", {"held": True})
    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, None, "DATA_DELETION_BLOCKED", organization_id=int(req["organization_id"]),
                           resource_type=req["resource_type"], resource_id=req["resource_uid"],
                           action=f"{req['resource_type']}.delete", matter_id=matter_id,
                           new={"state": "legal_hold", "request": req["uid"]})


def _after_hold(req: dict[str, Any], matter_id: int | None) -> None:
    """A request waiting on a hold: still held, or released and rescheduled.

    A request refused when it was made (no date, no parent) scheduled nothing,
    so there is nothing to resume: someone asks again. One that *was* scheduled
    goes back to `queued` with a new grace period.
    """
    rtype, rid, org = req["resource_type"], int(req["resource_id"]), int(req["organization_id"])
    if holds.blocks(rtype, rid, matter_id=matter_id) is not None:
        return
    if req.get("purge_after") is None and req.get("parent_id") is None:
        return
    fresh = clock.now() + timedelta(days=retention.grace_days(org))
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE deletion_requests SET state = 'queued', purge_after = %s, error = NULL, "
                    "updated_at = NOW() WHERE id = %s AND state = 'legal_hold'", [fresh, int(req["id"])])
        retention._write_state(cur, org, rtype, rid, "marked_for_deletion", reason="legal hold released",
                               purge_after=fresh, actor=None)
        authz_audit.change(cur, None, "DATA_DELETION_REQUESTED", organization_id=org, resource_type=rtype,
                           resource_id=req["resource_uid"], action=f"{rtype}.delete", matter_id=matter_id,
                           new={"state": "queued", "purge_after": fresh.isoformat(), "request": req["uid"],
                                "resumed_after_hold": True})
        bump_versions(cur, f"org:{org}")


def _adopt_children(req: dict[str, Any]) -> None:
    """Everything still in the matter goes with it, however it got there.

    A matter marked before requests existed has no children on record, and an
    item scheduled on its own before its matter keeps its own request. Neither
    may be left behind, attached to a matter that is about to be a tombstone.
    """
    org, rid = int(req["organization_id"]), int(req["resource_id"])
    for child_type, child_id, child_uid in _matter_children(rid):
        existing = open_request(child_type, child_id)
        if existing is not None and existing.get("parent_id") == req["id"]:
            continue
        with db_cursor(commit=True) as cur:
            if existing is not None:
                cur.execute("UPDATE deletion_requests SET parent_id = %s, updated_at = NOW() WHERE id = %s",
                            [int(req["id"]), int(existing["id"])])
                continue
            held = holds.blocks(child_type, child_id, matter_id=None) is not None
            _insert(cur, org=org, resource_type=child_type, resource_id=child_id, resource_uid=child_uid,
                    state="legal_hold" if held else "queued", reason="deleted with its matter", actor=None,
                    purge_after=None if held else req.get("purge_after"), parent_id=int(req["id"]))
            if not held and retention.current_state(child_type, child_id) != "marked_for_deletion":
                retention._write_state(cur, org, child_type, child_id, "marked_for_deletion",
                                       reason="deleted with its matter", purge_after=req.get("purge_after"),
                                       actor=None)


def _children_ready(req: dict[str, Any], *, force_after: bool) -> bool:
    """Whether every item in the matter can be removed now. Removes nothing."""
    request_id, rid = int(req["id"]), int(req["resource_id"])
    _adopt_children(req)
    held = pending = 0
    now = clock.now()
    for child in _children(request_id):
        if child["state"] in ("completed", "cancelled"):
            continue
        if child["state"] == "legal_hold":
            _after_hold(child, rid)
            refreshed = _request(int(child["id"])) or child
            if refreshed["state"] == "legal_hold":
                held += 1
            else:
                pending += 1        # released: it has a new date of its own
            continue
        if holds.blocks(child["resource_type"], int(child["resource_id"]), matter_id=None) is not None:
            _hold_placed(child, rid)
            held += 1
            continue
        due = _due(child)
        if due is not None and due > now and not force_after:
            pending += 1
    if held or pending:
        _record(request_id, "children", "skipped", {"held": held, "not_yet_due": pending})
        return False
    return True


def execute(request_id: int, *, actor: Principal | None = None, reason: str = "",
            force_after: bool = False) -> dict[str, Any]:
    """Purge one request: every stop, in order, each recorded.

    Returns the request with its steps. Raises nothing for a hold or an early
    date — those are states the caller reads — so a sweep over many requests
    cannot be stopped by one of them.
    """
    req = _request(request_id)
    if req is None:
        raise DeletionError("not_found", "Not found.", status=404)
    if req["state"] in ("completed", "cancelled"):
        return describe(request_id)

    rtype, rid, org = req["resource_type"], int(req["resource_id"]), int(req["organization_id"])
    matter_id = _matter_of(rtype, rid)
    if req["state"] == "legal_hold":
        _after_hold(req, matter_id)
        return describe(request_id)
    if retention.current_state(rtype, rid) != "marked_for_deletion" and not _done_steps(request_id):
        # Restored some other way since it was scheduled. Nothing to purge.
        _set_state(request_id, "cancelled", done=True)
        return describe(request_id)

    due = _due(req)
    if due is not None and due > clock.now() and not force_after:
        return describe(request_id)
    if holds.blocks(rtype, rid, matter_id=matter_id) is not None:
        _hold_placed(req, matter_id)
        return describe(request_id)

    if rtype == "matter":
        # Whole or not at all: nothing in the matter is touched while anything
        # in it is held or still inside its own grace period.
        if not _children_ready(req, force_after=force_after):
            return describe(request_id)
        for child in _children(request_id):
            if child["state"] in ("completed", "cancelled"):
                continue
            if execute(int(child["id"]), actor=actor, reason=reason, force_after=True)["state"] != "completed":
                _record(request_id, "children", "failed", {"stopped_at": child["uid"]})
                _set_state(request_id, "failed", error="an item in the matter could not be removed")
                return describe(request_id)
        _record(request_id, "children", "succeeded", {"items": len(_children(request_id))})

    done = _done_steps(request_id)
    for step in STEPS:
        if step in done:
            continue
        try:
            detail = _HANDLERS[step](req)
        except Exception as exc:
            log.error("deletion request %s stopped at %s: %s: %s", req["uid"], step, type(exc).__name__, exc,
                      exc_info=exc)
            _record(request_id, step, "failed", {"error": type(exc).__name__})
            _set_state(request_id, "failed", error=f"stopped at {step}")
            return describe(request_id)
        _record(request_id, step, "skipped" if "skipped" in detail else "succeeded", detail)
        _set_state(request_id, step)

    row = fetch_one("SELECT detail FROM deletion_request_steps WHERE request_id = %s AND step = %s",
                    [request_id, "primary_data_removed"])
    removed = dict((row or {}).get("detail") or {})
    with db_cursor(commit=True) as cur:
        retention._finalise_purge(cur, org, rtype, rid, req["resource_uid"], removed,
                                  reason=reason or req.get("reason") or "", actor=actor,
                                  matter_id=None if rtype == "matter" else matter_id)
        cur.execute("UPDATE deletion_requests SET state = 'completed', error = NULL, updated_at = NOW(), "
                    "completed_at = NOW() WHERE id = %s", [request_id])
        authz_audit.change(cur, actor, "DATA_DELETION_COMPLETED", organization_id=org, resource_type=rtype,
                           resource_id=req["resource_uid"], action=f"{rtype}.delete",
                           matter_id=None if rtype == "matter" else matter_id,
                           new={"request": req["uid"], "steps": list(STEPS)})
    log.info("deletion request %s completed for %s in organization %s", req["uid"], rtype, org)
    return describe(request_id)


def execute_due(*, limit: int = 100) -> dict[str, Any]:
    """Purge every request whose date has passed. Roots only: a matter brings
    its own children. A request waiting on a hold is looked at too, which is
    how a released hold is noticed."""
    rows = fetch_all(
        """
        SELECT d.id FROM deletion_requests d
        JOIN retention_states r ON r.resource_type = d.resource_type AND r.resource_id = d.resource_id
        WHERE d.parent_id IS NULL AND d.state NOT IN ('completed', 'cancelled')
          AND r.state = 'marked_for_deletion' AND r.purge_after IS NOT NULL AND r.purge_after <= NOW()
        ORDER BY r.purge_after LIMIT %s
        """,
        [min(max(limit, 1), 500)])
    summary = {"examined": len(rows), "completed": 0, "held": 0, "waiting": 0, "failed": 0}
    for row in rows:
        try:
            outcome = execute(int(row["id"]), reason="retention schedule")
            state = outcome["state"]
            if state not in ("completed", "legal_hold", "failed") and outcome["items"]["held"]:
                state = "legal_hold"
        except Exception as exc:        # one bad request must not stop the sweep
            log.error("deletion sweep: request %s raised %s", row["id"], type(exc).__name__, exc_info=exc)
            state = "failed"
        key = {"completed": "completed", "legal_hold": "held", "failed": "failed"}.get(state, "waiting")
        summary[key] += 1
    return summary


# ---------------------------------------------------------------------------
# Describing
# ---------------------------------------------------------------------------

def describe(request_id: int) -> dict[str, Any]:
    req = _request(request_id) or {}
    steps = fetch_all(
        "SELECT step, status, detail, finished_at FROM deletion_request_steps WHERE request_id = %s ORDER BY id",
        [request_id])
    children = _children(request_id)
    return to_jsonable({
        "request_uid": req.get("uid"), "resource_type": req.get("resource_type"), "uid": req.get("resource_uid"),
        "state": req.get("state"), "purge_after": req.get("purge_after"), "error": req.get("error"),
        "completed_at": req.get("completed_at"),
        "steps": [dict(s) for s in steps],
        "items": {"total": len(children),
                  "completed": sum(1 for c in children if c["state"] == "completed"),
                  "held": sum(1 for c in children if c["state"] == "legal_hold")},
    })


def listing(p: Principal, *, state: str = "marked_for_deletion", limit: int = 200) -> list[dict[str, Any]]:
    """What is scheduled in this workspace, for whoever governs its retention.

    Items that travel with a matter are folded into the matter's row: restoring
    the matter is how they come back, and listing all of them would bury it.
    """
    org = retention._firm(p)
    retention._governs(p)
    if state not in retention.STATES:
        raise DeletionError("invalid", f"Unknown retention state '{state}'.", status=422)
    rows = fetch_all(
        """
        SELECT r.resource_type, r.resource_id, r.state, r.reason, r.purge_after, r.updated_at,
               d.request_uid::text AS request_uid, d.state AS request_state, d.parent_id, d.id AS request_id
        FROM retention_states r
        LEFT JOIN deletion_requests d ON d.resource_type = r.resource_type AND d.resource_id = r.resource_id
                                      AND d.state NOT IN ('completed', 'cancelled')
        WHERE r.organization_id = %s AND r.state = %s
        ORDER BY r.updated_at DESC LIMIT %s
        """,
        [org, state, min(max(limit, 1), 500)])
    out: list[dict[str, Any]] = []
    for row in rows:
        if row.get("parent_id") is not None:
            continue
        table, uid_col = retention.TABLES[row["resource_type"]]
        ref = fetch_one(f"SELECT {uid_col}::text AS uid, title FROM {table} WHERE id = %s", [row["resource_id"]])
        if ref is None:
            continue
        if row["resource_type"] == "document" and engine.withheld(
                p, res.document(id=int(row["resource_id"]), include_deleted=True)):
            # Somebody else's study file. Governing retention does not make its
            # name, or the fact that it was attached, this person's to see.
            continue
        carried = held = 0
        if row.get("request_id") is not None:
            counts = fetch_one(
                "SELECT count(*) FILTER (WHERE state = 'queued') AS carried, "
                "count(*) FILTER (WHERE state = 'legal_hold') AS held "
                "FROM deletion_requests WHERE parent_id = %s", [row["request_id"]]) or {}
            carried, held = int(counts.get("carried") or 0), int(counts.get("held") or 0)
        out.append({"resource_type": row["resource_type"], "uid": ref["uid"], "title": ref.get("title"),
                    "state": row["state"], "reason": row.get("reason") or "", "purge_after": row.get("purge_after"),
                    "scheduled_at": row.get("updated_at"), "request_uid": row.get("request_uid"),
                    "request_state": row.get("request_state"), "items_carried": carried, "items_held": held,
                    "restorable": row["state"] != "marked_for_deletion"
                                  or not started(row["resource_type"], int(row["resource_id"]))})
    return to_jsonable(out)
