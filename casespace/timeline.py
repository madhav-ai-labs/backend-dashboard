"""The timeline: one chronology of the matter, from everything that has a date.

    view(matter_uid, ...) -> entries in order, each saying what it is and how it is known

A matter's chronology is not one list someone maintains. It is the events a
lawyer or a document recorded, the hearings, the orders, the dated details of
the context (the FIR, the arrest), the deadlines on the calendar and the tasks
with a due date, put in order. So nothing is entered twice, and a date
corrected in one place is corrected here.

Each entry keeps what it came from: `type` says which kind of thing it is, and
`status_label` and `source` say how it is known. An event Madhav read from a
document is `Extracted` or `Suggested` until a lawyer confirms it, edits it or
rejects it (`casespace/records.py`). A dated detail whose sources disagree is
shown once for each value, marked `conflicting`: the timeline does not pick.

`undated` are the events nobody has been able to date yet.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import facts, fields, records
from Backend.db import fetch_all, fetch_one, to_jsonable

#: Dated details of the context that are events in the matter's chronology.
DATE_FIELDS: tuple[str, ...] = ("incident_date", "fir_date", "arrest_date", "custody_since", "filing_date",
                                "registration_date")
ENTRY_TYPES: tuple[str, ...] = ("event", "hearing", "order", "detail", "deadline", "task")


def view(matter_uid: str, *, start: str | None = None, end: str | None = None, types: list[str] | None = None,
         who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    wanted = set(types or ENTRY_TYPES)
    entries: list[dict[str, Any]] = []

    kinds = [k for k, t in (("timeline_event", "event"), ("hearing", "hearing"), ("order", "order")) if t in wanted]
    if kinds:
        rows, docs = records.rows_for(matter, p, kinds=kinds, sort="date", order="asc")
        for row in rows:
            v = records._view(row, docs)
            entries.append({
                "type": {"timeline_event": "event"}.get(row["kind"], row["kind"]), "record_uid": v["record_uid"],
                "title": v["title"], "description": v["body"] or (v["data"].get("outcome") if row["kind"] == "hearing"
                                                                  else None),
                "date": v["date"], "date_iso": v["date_iso"], "time": v["data"].get("time")
                or v["data"].get("scheduled_time"), "state": v["state"], "status": v["status"],
                "status_label": v["status_label"], "source": v["source"], "source_backed": v["source_backed"],
                "conflicting": False,
            })

    if "detail" in wanted and guard.check("section.view", res.section(matter, facts.SECTION), who=p).allowed:
        grouped, docs = facts._current(matter, p, list(DATE_FIELDS))
        resolutions = facts._resolutions(int(matter.id))
        for key, rows in grouped.items():
            field_view = facts._field_view(fields.REGISTRY[key], rows, docs, resolutions, 0)
            seen: set[str] = set()
            for value in field_view["values"]:
                if not value["parsed"] or value["normalised"] in seen:
                    continue
                seen.add(value["normalised"])
                entries.append({
                    "type": "detail", "field_key": key, "fact_uid": value["fact_uid"], "title": field_view["label"],
                    "description": None, "date": value["value"], "date_iso": value["normalised"], "time": None,
                    "state": None, "status": value["status"], "status_label": value["status_label"],
                    "source": value["source"], "source_backed": value["source_backed"],
                    "conflicting": field_view["state"] == "conflicting",
                })

    if "deadline" in wanted:
        probe = res.in_matter(matter, "event", feature="calendar")
        if guard.check("event.view", probe, who=p).allowed:
            from Backend.retention.service import listed

            where, params = guard.scope("event", "view", "e", who=p)
            for row in fetch_all(
                    f"SELECT e.event_uid::text AS event_uid, e.title, e.event_type, e.status, e.starts_at, e.all_day "
                    f"FROM workspace_events e WHERE {where} AND e.matter_id = %s AND {listed('e')} "
                    f"AND e.event_type <> 'hearing' ORDER BY e.starts_at LIMIT 500", [*params, matter.id]):
                when = row["starts_at"]
                entries.append({
                    "type": "deadline", "event_uid": row["event_uid"], "title": row["title"], "description": None,
                    "date": when.date().isoformat() if when else None,
                    "date_iso": when.date().isoformat() if when else None,
                    "time": None if row["all_day"] or not when else when.strftime("%H:%M"),
                    "state": row["status"], "status": "user_provided", "status_label": "User-provided",
                    "source": {"kind": "calendar", "label": str(row["event_type"] or "").replace("_", " ")},
                    "source_backed": False, "conflicting": False,
                })

    if "task" in wanted and guard.check("section.view", res.section(matter, "tasks"), who=p).allowed:
        got = fetch_one("SELECT COALESCE(metadata -> 'tasks', '[]'::jsonb) AS items FROM workspace_matters "
                        "WHERE id = %s", [matter.id])
        for item in (got or {}).get("items") or []:
            if isinstance(item, dict) and item.get("date"):
                entries.append({
                    "type": "task", "task_id": str(item.get("id")), "title": str(item.get("title") or "Task"),
                    "description": item.get("note"), "date": item["date"], "date_iso": fields.parse_date(item["date"]),
                    "time": item.get("time"), "state": "done" if item.get("done") else "open",
                    "status": "user_provided", "status_label": "User-provided", "source": {"kind": "task"},
                    "source_backed": False, "conflicting": False,
                })

    dated = [e for e in entries if e.get("date_iso")]
    if start:
        dated = [e for e in dated if e["date_iso"] >= (fields.parse_date(start) or start)]
    if end:
        dated = [e for e in dated if e["date_iso"] <= (fields.parse_date(end) or end)]
    dated.sort(key=lambda e: (e["date_iso"], e.get("time") or "", ENTRY_TYPES.index(e["type"])))
    undated = [e for e in entries if not e.get("date_iso")]
    potential = 0
    if guard.check("section.view", res.section(matter, "contradictions"), who=p).allowed:
        # Counted from what this person could open, like every other count here.
        found, _docs = records.rows_for(matter, p, kinds=["contradiction"])
        potential = sum(1 for r in found if r["state"] in ("potential", "revisit")
                        and (r.get("data") or {}).get("dimension") in ("date", "time", "sequence"))
        potential += len({e["field_key"] for e in dated if e["type"] == "detail" and e["conflicting"]})
    return to_jsonable({
        "matter_uid": matter.uid, "entries": dated, "undated": undated,
        "counts": {"dated": len(dated), "undated": len(undated),
                   "unconfirmed": sum(1 for e in dated + undated if e["status"] in ("extracted", "suggested")),
                   "potential_contradictions": potential},
        "may_edit": guard.check("section.edit", res.section(matter, "timeline"), who=p).allowed,
    })
