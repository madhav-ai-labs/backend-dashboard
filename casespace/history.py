"""Case History: what happened in one matter, for the people working on it.

    listing(matter_uid, limit=..., before=...) -> a page, newest first

This is a reading of the audit stream (`audit_events`), not a second record of
it. Every change to a matter already writes an event there, in the same
transaction as the change, hash-chained so it cannot be edited afterwards. Case
History is those events for one matter, put in words.

It is deliberately a list of things the vocabulary below knows how to say. An
event it does not recognise is left out rather than shown raw: the stream also
holds refusals ("someone tried to open this and could not") and the record of
what was read for which AI task, and neither belongs in front of the matter's
team. So this never leaks a probe, and a new kind of event appears here only
when someone has written the sentence for it.

It says what changed, who changed it and when. It does not repeat the content:
a context change names its field, and the field's own history holds the values.

Global History (`/history`, a person's own searches and drafts across the
product) is a different thing, and stays where it is.
"""
from __future__ import annotations

from typing import Any, Callable

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.db import fetch_all, to_jsonable

Say = Callable[[dict], str]


def _field(meta: dict) -> str:
    return str(meta.get("label") or meta.get("field_key") or "A field")


def _read_summary(meta: dict) -> str:
    recorded, proposed = int(meta.get("recorded") or 0), int(meta.get("proposed") or 0)
    found = []
    if recorded:
        found.append(f"{recorded} {'detail' if recorded == 1 else 'details'} recorded")
    if proposed:
        found.append(f"{proposed} for review")
    text = "Madhav read a document" + (": " + ", ".join(found) if found else ": nothing new")
    return text + ("" if meta.get("complete", True) else " (part of it)")


#: (event_type, action) -> (kind, sentence). `None` for the action matches any.
#: `kind` groups rows for a filter: matter, context, review, access, documents,
#: drafts, hearings, research, tasks, people, deletion.
_VOCABULARY: dict[tuple[str, str | None], tuple[str, Say]] = {
    ("MATTER_CREATED", None): ("matter", lambda m: "CaseSpace created"),
    ("LEGACY", "workspace.update"): ("matter", lambda m: "Matter details updated"),
    ("MATTER_CONTEXT_CHANGED", "context.set"): ("context", lambda m: f"{_field(m)} set"),
    ("MATTER_CONTEXT_CHANGED", "context.accept"): ("context", lambda m: f"{_field(m)} updated from a reviewed proposal"),
    ("MATTER_CONTEXT_CHANGED", "context.add"): (
        "context", lambda m: f"{_field(m)}: a value recorded"
        + (" that differs from what was held" if m.get("outcome") == "conflicts" else "")),
    ("MATTER_CONTEXT_CHANGED", "context.confirm"): ("context", lambda m: f"{_field(m)} confirmed"),
    ("MATTER_CONTEXT_CHANGED", "context.reject"): ("context", lambda m: f"{_field(m)}: a value rejected"),
    ("MATTER_CONTEXT_CHANGED", "context.outdated"): ("context", lambda m: f"{_field(m)}: a value marked outdated"),
    ("MATTER_CONTEXT_CHANGED", "context.resolve.choose"): ("context", lambda m: f"{_field(m)}: conflict settled"),
    ("MATTER_CONTEXT_CHANGED", "context.resolve.keep_all"): (
        "context", lambda m: f"{_field(m)}: differing values kept side by side"),
    ("MATTER_CONTEXT_CHANGED", "context.resolve.dismiss"): ("context", lambda m: f"{_field(m)}: conflict dismissed"),
    ("MATTER_PROPOSAL_DECIDED", "proposal.accept"): (
        "review", lambda m: "A proposal accepted" + (" after correction" if m.get("edited") else "")),
    ("MATTER_PROPOSAL_DECIDED", "proposal.reject"): ("review", lambda m: "A proposal rejected"),
    ("DOCUMENT_UPLOADED", None): (
        "documents", lambda m: "Document uploaded" + (" as a new version" if m.get("replaces") else "")),
    ("DOCUMENT_UPDATED", None): ("documents", lambda m: "Document details updated"),
    ("DOCUMENT_READ", None): ("documents", lambda m: _read_summary(m)),
    ("RETENTION_SCHEDULED", "document.archive"): ("documents", lambda m: "Document archived"),
    ("RETENTION_RESTORED", "document.restore"): ("documents", lambda m: "Document restored"),
    ("DATA_DELETION_REQUESTED", "document.delete"): ("documents", lambda m: "Document deleted"),
    ("PERMISSION_CHANGED", "matter.processing"): ("access", lambda m: "Processing setting changed"),
    ("CASE_ASSIGNMENT_CHANGED", None): ("team", lambda m: "Team changed"),
    ("DATA_DELETION_REQUESTED", "matter.delete"): ("deletion", lambda m: "Deletion scheduled"),
    ("RETENTION_RESTORED", "matter.restore"): ("deletion", lambda m: "Restored"),
    ("MATTER_LINK_CHANGED", "link.create"): ("links", lambda m: "Two things linked"),
    ("MATTER_LINK_CHANGED", "link.remove"): ("links", lambda m: "A link removed"),
    ("MATTER_ENTITY_CHANGED", None): ("people", lambda m: _entity_summary(m)),
    # One entry for every kind of record; `_lookup` says which kind it is.
    ("MATTER_RECORD_CHANGED", None): ("records", lambda m: _record_summary(m)),
    # A draft of this matter. Editing its text is the draft's own version
    # history, not a row here for every autosave.
    ("MATTER_DRAFT_CHANGED", "draft.create"): (
        "drafts", lambda m: "Draft created" + (" from this matter's details" if m.get("context_used") else "")),
    ("MATTER_DRAFT_CHANGED", "draft.duplicate"): ("drafts", lambda m: "Draft copied"),
    ("DATA_DELETION_REQUESTED", "artifact.delete"): ("drafts", lambda m: "Draft deleted"),
    ("RETENTION_RESTORED", "artifact.restore"): ("drafts", lambda m: "Draft restored"),
    # Research in this matter: the steps that change what the matter holds.
    # The full trail is the research trail's (`casespace/research/access.py`).
    ("MATTER_RESEARCH", "research.created"): ("research", lambda m: "Research question added"),
    ("MATTER_RESEARCH", "research.searched"): ("research", lambda m: _research_run(m)),
    ("MATTER_RESEARCH", "research.result_saved"): ("research", lambda m: "Saved to research"),
    ("MATTER_RESEARCH", "research.conclusion_confirmed"): ("research", lambda m: "Research position adopted"),
    ("MATTER_RESEARCH", "research.transferred"): ("research", lambda m: "Research carried into the matter"),
    ("MATTER_RESEARCH", "research.exported"): ("research", lambda m: "Research exported"),
}

_RESEARCH_RUNS = {"position": "A draft research position written", "deep": "Deep research run",
                  "contrary": "Contrary authorities looked for", "similar": "Similar cases looked for",
                  "monitor": "Research checked for new developments", "web": "The web searched",
                  "provision": "A provision looked up", "judicial": "Judgments mentioning a judge looked up"}


def _research_run(meta: dict) -> str:
    return _RESEARCH_RUNS.get(str(meta.get("run_kind") or ""), "Research search run")

#: Where each kind of record's changes are filed.
_RECORD_KINDS = {"hearing": "hearings", "order": "orders", "timeline_event": "timeline", "issue": "issues",
                 "contradiction": "contradictions", "gap": "contradictions", "authority": "research",
                 "argument": "arguments", "evidence": "evidence"}
_RECORD_LABELS = {"hearing": "Hearing", "order": "Order", "timeline_event": "Timeline event", "issue": "Issue",
                  "contradiction": "Potential contradiction", "gap": "Possible gap", "authority": "Authority",
                  "argument": "Argument", "evidence": "Evidence"}
_RECORD_VERBS = {"create": "added", "update": "updated", "outcome": "outcome recorded", "confirm": "confirmed",
                 "reject": "rejected", "archive": "archived", "restore": "restored", "delete": "deleted",
                 "restore_version": "put back to an earlier version", "detect": "identified"}
_STATE_WORDS = {"dismissed": "dismissed", "confirmed": "confirmed by a lawyer", "incorporated": "used in an argument",
                "revisit": "marked to revisit", "resolved": "resolved", "dropped": "dropped", "addressed": "addressed",
                "relied_on": "relied on", "set_aside": "set aside", "settled": "settled", "cancelled": "cancelled",
                "researching": "under research"}

KINDS: tuple[str, ...] = ("matter", "context", "review", "documents", "hearings", "orders", "timeline", "issues",
                          "contradictions", "research", "arguments", "evidence", "people", "links", "drafts",
                          "access", "team", "deletion")


def _record_summary(meta: dict) -> str:
    label = _RECORD_LABELS.get(str(meta.get("kind")), "Record")
    verb = str(meta.get("_action") or "").rpartition(".")[2]
    if verb == "update" and meta.get("state") in _STATE_WORDS:
        return f"{label} {_STATE_WORDS[meta['state']]}"
    return f"{label} {_RECORD_VERBS.get(verb, 'changed')}"


def _entity_summary(meta: dict) -> str:
    verb = str(meta.get("_action") or "").rpartition(".")[2]
    return {"create": "Person or entity added", "update": "Person or entity updated",
            "confirm": "Person or entity confirmed", "reject": "A suggested person rejected",
            "archive": "Person or entity archived", "restore": "Person or entity restored",
            "merge": "Two entries merged as one person", "unmerge": "A merge undone"}.get(verb, "People updated")


def describe(event_type: str, action: str | None, kind: str, say: Say) -> None:
    """Teach Case History a new kind of event. Called by the module that writes it."""
    _VOCABULARY[(event_type, action)] = (kind, say)


def _lookup(row: dict) -> tuple[str, Say] | None:
    meta = row.get("metadata") or {}
    action = row.get("action") or meta.get("action")
    found = _VOCABULARY.get((row["event_type"], action)) or _VOCABULARY.get((row["event_type"], None))
    if found is not None and row["event_type"] == "MATTER_RECORD_CHANGED":
        return _RECORD_KINDS.get(str(meta.get("kind")), "records"), found[1]
    return found


def listing(matter_uid: str, *, limit: int = 50, before: int | None = None, kind: str | None = None,
            who: Principal | None = None) -> dict[str, Any]:
    """A page of the matter's history, newest first. `before` is the `cursor`
    of the last row of the previous page."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    limit = max(1, min(int(limit), 100))
    types = sorted({event_type for event_type, _ in _VOCABULARY})
    out: list[dict[str, Any]] = []
    cursor = before
    # Events the vocabulary cannot say are skipped, so a page is filled by
    # reading on until it is full or the stream ends.
    for _ in range(20):
        params: list[Any] = [matter.org_id, matter.id, str(matter.id), types]
        where = ("e.organization_id = %s AND (e.matter_id = %s OR (e.resource_type = 'workspace_matter' "
                 "AND e.resource_id = %s)) AND e.event_type = ANY(%s) AND COALESCE(e.decision, 'ALLOW') <> 'DENY'")
        if cursor is not None:
            where += " AND e.id < %s"
            params.append(int(cursor))
        rows = fetch_all(
            f"""
            SELECT e.id, e.event_uid::text AS event_uid, e.event_type, e.action, e.actor_type, e.metadata,
                   e.created_at, u.full_name AS actor, t.full_name AS target
            FROM audit_events e
            LEFT JOIN app_users u ON u.id = e.actor_id
            LEFT JOIN app_users t ON t.id = e.target_user_id
            WHERE {where}
            ORDER BY e.id DESC
            LIMIT %s
            """,
            [*params, limit * 2],
        )
        if not rows:
            cursor = None
            break
        for row in rows:
            cursor = int(row["id"])
            found = _lookup(row)
            if found is None or (kind and found[0] != kind):
                continue
            meta = {**(row.get("metadata") or {}), "_action": row.get("action")}
            out.append(to_jsonable({
                "cursor": int(row["id"]), "event_uid": row["event_uid"], "kind": found[0],
                "summary": found[1](meta), "at": row["created_at"],
                # A person, or Madhav acting on its own (a background step).
                "actor": row.get("actor") or ("Madhav" if row.get("actor_type") in ("service", "system") else None),
                "target": row.get("target"),
                "field_key": meta.get("field_key"),
                "record_uid": meta.get("record_uid"),
                "record_kind": meta.get("kind") if row["event_type"] == "MATTER_RECORD_CHANGED" else None,
                "artifact_uid": meta.get("artifact_uid"),
                "question_uid": meta.get("question_uid"),
                "origin": meta.get("origin"),
            }))
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    more = False
    if out and cursor is not None and len(out) >= limit:
        more = bool(fetch_all(
            "SELECT 1 FROM audit_events e WHERE e.organization_id = %s AND (e.matter_id = %s OR "
            "(e.resource_type = 'workspace_matter' AND e.resource_id = %s)) AND e.event_type = ANY(%s) "
            "AND e.id < %s LIMIT 1", [matter.org_id, matter.id, str(matter.id), types, out[-1]["cursor"]]))
    return {"results": out, "has_more": more, "next_before": out[-1]["cursor"] if more else None,
            "kinds": list(KINDS)}
