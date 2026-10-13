"""Who may do research in a matter, and the trail of what they did.

    reader(matter_uid)   -> (matter, principal): may read this matter's research
    writer(matter_uid)   -> (matter, principal): may run and save research in it
    record(cur, ...)     -> one row of the research trail

Research in a matter is governed by the matter's `research` section
(`authz/registry.py`): the same permission that governs the authorities a
lawyer saves. Reading needs `view`; running a search, saving, concluding need
`edit`, because each of them writes to the matter. A matter the person cannot
see answers as one that does not exist.

The trail (`matter_research_events`) is how a research position can be traced
back: what was asked, searched, opened, saved, set aside, checked, concluded.
It is appended to in the same transaction as the thing it records.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace.facts import ContextError
from Backend.db import as_jsonb, fetch_all, to_jsonable

SECTION = "research"

EVENTS: tuple[str, ...] = (
    "created", "edited", "searched", "result_opened", "result_saved", "result_rejected", "source_verified",
    "treatment_checked", "compared", "conclusion_edited", "conclusion_confirmed", "status_changed", "transferred",
    "exported", "shared", "archived", "restored", "deleted",
)

#: How each event reads in the trail.
_SENTENCES = {
    "created": "Research question added", "edited": "Research question edited", "searched": "Searched",
    "result_opened": "Opened an authority", "result_saved": "Saved to research",
    "result_rejected": "Set aside", "source_verified": "Checked against the source",
    "treatment_checked": "Checked how later judgments treat an authority", "compared": "Compared with this matter",
    "conclusion_edited": "Research position edited", "conclusion_confirmed": "Research position adopted",
    "status_changed": "Status changed", "transferred": "Carried into the matter", "exported": "Exported",
    "shared": "Shared with the matter's team", "archived": "Archived", "restored": "Restored", "deleted": "Deleted",
}


def reader(matter_uid: str, who: Principal | None = None) -> tuple[Resource, Principal]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require("section.view", res.section(matter, SECTION), who=p)
    return matter, p


def writer(matter_uid: str, who: Principal | None = None) -> tuple[Resource, Principal]:
    matter, p = reader(matter_uid, who)
    guard.require("section.edit", res.section(matter, SECTION), who=p, not_found=False)
    if (matter.state or {}).get("retention_state", "active") != "active":
        raise ContextError("matter_not_active", "This matter is scheduled for deletion. Restore it to work on it.")
    return matter, p


def may_edit(matter: Resource, who: Principal) -> bool:
    return guard.check("section.edit", res.section(matter, SECTION), who=who).allowed


def record(cur, matter: Resource, who: Principal | None, event: str, *, question_id: int | None = None,
           run_id: int | None = None, item_id: int | None = None, case_uid: str | None = None,
           detail: dict[str, Any] | None = None) -> None:
    """Append one row to the matter's research trail, on the caller's cursor."""
    if event not in EVENTS:
        raise ValueError(f"Unknown research event '{event}'.")
    cur.execute(
        "INSERT INTO matter_research_events (organization_id, matter_id, question_id, run_id, item_id, event, "
        "case_uid, detail, actor_user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [matter.org_id, matter.id, question_id, run_id, item_id, event, case_uid, as_jsonb(detail or {}),
         who.user_id if who is not None else None])
    if event in IN_CASE_HISTORY:
        _to_case_history(cur, matter, who, event, question_id, detail or {})


#: The steps that change what the matter holds or that send work to a model.
#: These are also written to the matter's audit stream, so Case History tells
#: them and the hash chain covers them. Opening, editing and checking stay in
#: the trail only: a row for each would bury the rest.
IN_CASE_HISTORY: frozenset[str] = frozenset({"created", "searched", "result_saved", "conclusion_confirmed",
                                             "transferred", "exported"})
AUDIT_EVENT = "MATTER_RESEARCH"


def _to_case_history(cur, matter: Resource, who: Principal | None, event: str, question_id: int | None,
                     detail: dict[str, Any]) -> None:
    from Backend.authz import audit as authz_audit

    # Counts and kinds only. No question text, no citation, no passage.
    meta: dict[str, Any] = {k: detail[k] for k in ("results", "incomplete", "to", "as", "status", "sources",
                                                   "authorities", "prompts") if isinstance(detail.get(k), (int, str))}
    if event == "searched":
        meta["run_kind"] = str(detail.get("kind") or "search")
    elif isinstance(detail.get("kind"), str):
        meta["item_kind"] = detail["kind"]
    if question_id is not None:
        cur.execute("SELECT question_uid::text AS uid FROM matter_research_questions WHERE id = %s", [question_id])
        row = cur.fetchone()
        if row:
            meta["question_uid"] = row["uid"] if isinstance(row, dict) else row[0]
    authz_audit.change(cur, who, AUDIT_EVENT, organization_id=matter.org_id, resource_type="matter",
                       resource_id=matter.uid, action=f"research.{event}", matter_id=matter.id, feature=SECTION,
                       metadata=meta)


def trail(matter_uid: str, *, question_uid: str | None = None, limit: int = 50, before: int | None = None,
          who: Principal | None = None) -> dict[str, Any]:
    """The research trail of a matter, or of one question in it, newest first."""
    matter, _p = reader(matter_uid, who)
    limit = max(1, min(int(limit), 200))
    where, params = "e.matter_id = %s", [matter.id]
    if question_uid:
        where += " AND q.question_uid::text = %s"
        params.append(str(question_uid))
    if before:
        where += " AND e.id < %s"
        params.append(int(before))
    rows = fetch_all(
        f"SELECT e.id, e.event, e.case_uid, e.detail, e.created_at, u.full_name AS actor, "
        f"q.question_uid::text AS question_uid, r.run_uid::text AS run_uid, i.item_uid::text AS item_uid "
        f"FROM matter_research_events e LEFT JOIN app_users u ON u.id = e.actor_user_id "
        f"LEFT JOIN matter_research_questions q ON q.id = e.question_id "
        f"LEFT JOIN matter_research_runs r ON r.id = e.run_id "
        f"LEFT JOIN matter_research_items i ON i.id = e.item_id WHERE {where} ORDER BY e.id DESC LIMIT %s",
        [*params, limit + 1])
    page = rows[:limit]
    return to_jsonable({
        "results": [{"cursor": int(r["id"]), "event": r["event"], "summary": _SENTENCES[r["event"]],
                     "at": r["created_at"], "actor": r.get("actor") or "Madhav", "case_uid": r.get("case_uid"),
                     "question_uid": r.get("question_uid"), "run_uid": r.get("run_uid"),
                     "item_uid": r.get("item_uid"), "detail": r.get("detail") or {}} for r in page],
        "has_more": len(rows) > limit, "next_before": int(page[-1]["id"]) if len(rows) > limit else None,
        "events": list(EVENTS),
    })
