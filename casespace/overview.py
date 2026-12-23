"""The matter at a glance: what a lawyer needs before they ask anything.

    overview(matter_uid) -> next and last hearing, what needs attention, what is recent

The Overview is the command centre of a matter and works without talking to
anything. This is the part of it that comes from what the matter records: the
next hearing and the last, how many details have sources that disagree, how
many potential contradictions and gaps are unreviewed, what is waiting in the
review queue, which documents could not be fully read, what is overdue.

`attention` is that as sentences, most pressing first. Each is a count of
things that are really there, with where to go. Nothing is scored, and nothing
says how the case is going: readiness is the lawyer's judgment.

Every part is filled only as far as the reader may see it. A count is of what
they could open.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import contradictions, entities, facts, history, proposals, records
from Backend.db import fetch_one, to_jsonable

#: A hearing this close is said to be approaching.
SOON_DAYS = 7


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def overview(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    today = date.today()
    attention: list[dict[str, Any]] = []

    def can(section: str) -> bool:
        return guard.check("section.view", res.section(matter, section), who=p).allowed

    # -- hearings ---------------------------------------------------------------
    next_hearing = last_hearing = None
    if can("hearings"):
        rows, docs = records.rows_for(matter, p, kinds=["hearing"], sort="date", order="asc")
        dated = [r for r in rows if r["occurred_on"]]
        upcoming = [r for r in dated if r["occurred_on"] >= today and r["state"] == "scheduled"]
        past = [r for r in dated if r["occurred_on"] < today or r["state"] in ("held", "adjourned")]
        next_hearing = records._view(upcoming[0], docs) if upcoming else None
        last_hearing = records._view(past[-1], docs) if past else None
        if upcoming:
            days = (upcoming[0]["occurred_on"] - today).days
            if days <= SOON_DAYS:
                attention.append({"kind": "hearing", "weight": 100 - days, "count": 1,
                                  "text": "The next hearing is today." if days == 0 else
                                  f"The next hearing is in {_plural(days, 'day', 'days')}.",
                                  "record_uid": next_hearing["record_uid"]})
        unrecorded = [r for r in dated if r["occurred_on"] < today and r["state"] == "scheduled"]
        if unrecorded:
            attention.append({"kind": "hearing", "weight": 80, "count": len(unrecorded),
                              "text": f"{_plural(len(unrecorded), 'hearing has', 'hearings have')} gone by with "
                                      "nothing recorded of what happened."})

    # -- context ----------------------------------------------------------------
    context = None
    if can(facts.SECTION):
        got = facts.context(matter_uid, who=p)
        context = got["counts"]
        if got["counts"]["conflicting"]:
            n = got["counts"]["conflicting"]
            attention.append({"kind": "context", "weight": 90, "count": n,
                              "text": ("The papers disagree about one detail of this matter." if n == 1
                                       else f"The papers disagree about {n} details of this matter.")})
        if got["counts"]["unconfirmed"]:
            n = got["counts"]["unconfirmed"]
            attention.append({"kind": "context", "weight": 30, "count": n,
                              "text": ("One detail taken from the papers is still unconfirmed." if n == 1
                                       else f"{n} details taken from the papers are still unconfirmed.")})

    # -- review queue -------------------------------------------------------------
    pending = proposals.listing(matter_uid, status="pending", limit=1, who=p)["pending"]
    if pending["total"]:
        attention.append({"kind": "review", "weight": 70, "count": pending["total"],
                          "text": f"{_plural(pending['total'], 'suggestion is', 'suggestions are')} waiting for you."})

    # -- what reading recorded, waiting to be checked ------------------------------
    # ⚠️ **These two are the only things an upload fills that nothing told the
    # lawyer about.** Everything else reading produces either arrives as a
    # proposal (counted above) or is a fact in a section. A person and a record
    # read from a paper are written straight into the matter as `suggested` --
    # already listed, already carrying "This is right" / reject -- so a reader
    # who never opens People or Evidence never learns there is anything to
    # check. Measured 19 Dec 2026, one matter here held **31 suggested people**
    # in exactly that state, which is why they were all still unconfirmed.
    #
    # ⚠️ Both are counted, never confirmed or rejected here: this says a number
    # and points at the screen that can act.
    if can("people"):
        people_status = entities.listing(matter_uid, limit=1, who=p).get("by_status") or {}
        waiting = people_status.get("suggested", 0) + people_status.get("extracted", 0)
        if waiting:
            attention.append({"kind": "people", "weight": 45, "count": waiting,
                              "text": ("One name taken from the papers has not been checked." if waiting == 1
                                       else f"{waiting} names taken from the papers have not been checked.")})
    record_status = records.listing(matter_uid, limit=1, who=p).get("by_status") or {}
    pending_records = record_status.get("suggested", 0) + record_status.get("extracted", 0)
    if pending_records:
        attention.append({"kind": "records", "weight": 35, "count": pending_records,
                          "text": ("One entry taken from the papers is waiting to be checked." if pending_records == 1
                                   else f"{pending_records} entries taken from the papers are waiting to be checked.")})

    # -- contradictions and gaps -------------------------------------------------
    review = None
    if can("contradictions"):
        review = contradictions.view(matter_uid, who=p)["counts"]
        if review["potential"]:
            attention.append({"kind": "contradictions", "weight": 60, "count": review["potential"],
                              "text": f"{_plural(review['potential'], 'potential contradiction', 'potential contradictions')}"
                                      " to look at."})
        if review["gaps_open"]:
            attention.append({"kind": "gaps", "weight": 40, "count": review["gaps_open"],
                              "text": f"{_plural(review['gaps_open'], 'possible gap', 'possible gaps')} in the papers."})

    # -- documents ----------------------------------------------------------------
    documents = None
    if guard.check("document.view", res.in_matter(matter, "document", feature="documents"), who=p).allowed:
        from Backend.documents import service as document_service

        page = document_service.list_page(matter.uid, 100, 0, archived="exclude")
        states: dict[str, int] = {}
        for doc in page["results"]:
            states[doc["processing"]["state"]] = states.get(doc["processing"]["state"], 0) + 1
        documents = {"total": page["total"], "by_state": states,
                     "recent": [{"document_uid": d["document_uid"], "title": d["title"],
                                 "document_type": d["document_type"], "state": d["processing"]["state"],
                                 "created_at": d["created_at"]} for d in page["results"][:5]]}
        unread = states.get("partial", 0) + states.get("no_text", 0) + states.get("failed", 0)
        if unread:
            attention.append({"kind": "documents", "weight": 50, "count": unread,
                              "text": f"{_plural(unread, 'document', 'documents')} could not be read right through."})

    # -- tasks --------------------------------------------------------------------
    tasks = None
    if can("tasks"):
        got = fetch_one("SELECT COALESCE(metadata -> 'tasks', '[]'::jsonb) AS items FROM workspace_matters "
                        "WHERE id = %s", [matter.id])
        open_tasks = [t for t in (got or {}).get("items") or [] if isinstance(t, dict) and not t.get("done")]
        overdue = [t for t in open_tasks if t.get("date") and str(t["date"])[:10] < today.isoformat()]
        tasks = {"open": len(open_tasks), "overdue": len(overdue),
                 "due_soon": sum(1 for t in open_tasks if t.get("date") and today.isoformat() <= str(t["date"])[:10]
                                 <= (today + timedelta(days=SOON_DAYS)).isoformat())}
        if overdue:
            attention.append({"kind": "tasks", "weight": 75, "count": len(overdue),
                              "text": f"{_plural(len(overdue), 'task is', 'tasks are')} overdue."})

    recent_orders: list[dict[str, Any]] = []
    if can("orders"):
        rows, docs = records.rows_for(matter, p, kinds=["order"], sort="date", order="desc")
        recent_orders = [records._view(r, docs) for r in rows[:5]]
    open_issues: list[dict[str, Any]] = []
    if can("issues"):
        rows, docs = records.rows_for(matter, p, kinds=["issue"], sort="updated", order="desc")
        open_issues = [records._view(r, docs) for r in rows if r["state"] in ("open", "researching")][:8]

    attention.sort(key=lambda a: a["weight"], reverse=True)
    return to_jsonable({
        "matter_uid": matter.uid,
        "next_hearing": next_hearing, "last_hearing": last_hearing,
        "attention": [{k: v for k, v in a.items() if k != "weight"} for a in attention],
        "context": context, "review_queue": pending, "contradictions": review,
        "documents": documents, "tasks": tasks,
        "recent_orders": recent_orders, "open_issues": open_issues,
        "recent_activity": history.listing(matter_uid, limit=8, who=p)["results"],
    })
