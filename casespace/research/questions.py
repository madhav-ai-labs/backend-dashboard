"""Research questions: what a matter is trying to find out, and where each stands.

    create / listing / get / update / set_status / versions / restore_version / delete
    set_conclusion(...)    a research position: provisional, or adopted by a lawyer
    mark_checked(...)      a lawyer records what they checked themselves, elsewhere

A question is a persistent thing with a workspace: the searches made for it,
what was saved and set aside, its notes, its position, what is still open, and
how complete and how fresh the research behind it is.

Three rules:

* **A position is the lawyer's, or it is provisional.** Madhav may draft one
  (`position.py`), and a lawyer may type one. It is `provisional` until a
  lawyer adopts it; adopted, it is recorded as that lawyer's note, with their
  name and the time. There is no state in which a position is "Madhav's
  conclusion".
* **"Sufficient for now", not "answered".** The statuses are a lawyer's
  judgement of where the research stands. Nothing sets `resolved` or
  `sufficient_for_now` but a lawyer.
* **Completeness is a list of what was looked at, not a score.** Each check
  is done, not done, or not possible on this deployment, and says which. A
  lawyer can record that they checked something elsewhere (a High Court
  database, the bare Act); that is kept as theirs.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, coverage
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

STATUSES: tuple[str, ...] = ("open", "researching", "review_needed", "sufficient_for_now", "resolved", "archived")
PRIORITIES: tuple[str, ...] = ("low", "normal", "high")
CONCLUSION_STATUSES: tuple[str, ...] = ("none", "provisional", "user_confirmed")
#: Research older than this is said to be possibly stale.
STALE_DAYS = 90

#: What a piece of research can have looked at (Research specification §33).
#: `source` names the coverage source it depends on, when it depends on one
#: this deployment may not hold; `run` names the kind of run that does it.
CHECKS: tuple[dict[str, Any], ...] = (
    {"key": "supreme_court", "label": "Supreme Court authorities searched", "run": "search"},
    {"key": "contrary", "label": "Contrary authorities looked for", "run": "contrary"},
    {"key": "treatment", "label": "Treatment of the saved authorities checked", "run": "treatment"},
    {"key": "similar", "label": "Similar factual cases looked for", "run": "similar"},
    {"key": "recent", "label": "Recent judgments checked", "run": "search"},
    {"key": "high_court", "label": "The relevant High Court checked", "source": "high_court_judgments"},
    {"key": "statute", "label": "The statute's current text checked", "source": "statute_text"},
    {"key": "amendments", "label": "Amendments checked", "source": "amendment_history"},
    {"key": "web", "label": "Current-awareness sources checked", "source": "web"},
)
CHECK_KEYS = tuple(c["key"] for c in CHECKS)

_COLS = ("q.id, q.question_uid::text AS question_uid, q.question, q.status, q.priority, q.origin, q.source_type, "
         "q.source_uid, q.source_label, q.conclusion, q.conclusion_status, q.conclusion_at, q.unresolved, q.notes, "
         "q.checked, q.version, q.created_at, q.updated_at, q.last_researched_at, cu.full_name AS created_by, "
         "uu.full_name AS updated_by, ku.full_name AS conclusion_by")
_FROM = ("FROM matter_research_questions q LEFT JOIN app_users cu ON cu.id = q.created_by_user_id "
         "LEFT JOIN app_users uu ON uu.id = q.updated_by_user_id LEFT JOIN app_users ku ON ku.id = q.conclusion_by_user_id")


def normalise(question: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", " ".join(str(question or "").casefold().split())).strip()


def _clean(question: str) -> str:
    text = " ".join(str(question or "").split())
    if len(text) < 5:
        raise FieldError("Write the research question.")
    if len(text) > 1000:
        raise FieldError("A research question is at most 1,000 characters.")
    return text


def _points(items: Any) -> list[str]:
    out = [" ".join(str(x).split())[:500] for x in (items or []) if str(x).strip()]
    if len(out) > 30:
        raise FieldError("At most 30 unresolved points.")
    return out


def _view(row: dict) -> dict[str, Any]:
    return {
        "question_uid": row["question_uid"], "question": row["question"], "status": row["status"],
        "priority": row["priority"], "origin": row["origin"],
        "source": {"type": row["source_type"], "uid": row["source_uid"], "label": row["source_label"]}
        if row.get("source_type") else None,
        "conclusion": row.get("conclusion"), "conclusion_status": row["conclusion_status"],
        "conclusion_by": row.get("conclusion_by"), "conclusion_at": row.get("conclusion_at"),
        "unresolved": list(row.get("unresolved") or []), "notes": row.get("notes"),
        "version": row["version"], "created_at": row.get("created_at"), "created_by": row.get("created_by"),
        "updated_at": row.get("updated_at"), "updated_by": row.get("updated_by"),
        "last_researched_at": row.get("last_researched_at"),
    }


def _load(matter: Resource, question_uid: str) -> dict:
    row = fetch_one(f"SELECT {_COLS} {_FROM} WHERE q.question_uid::text = %s AND q.matter_id = %s",
                    [str(question_uid), matter.id])
    if row is None:
        raise ContextError("not_found", "That research question is not in this matter.", status=404)
    return dict(row)


def _locked(cur, matter: Resource, question_uid: str) -> dict:
    cur.execute("SELECT id, question_uid::text AS question_uid, question, status, priority, conclusion, "
                "conclusion_status, unresolved, notes, version FROM matter_research_questions "
                "WHERE question_uid::text = %s AND matter_id = %s FOR UPDATE", [str(question_uid), matter.id])
    row = cur.fetchone()
    if row is None:
        raise ContextError("not_found", "That research question is not in this matter.", status=404)
    return dict(row)


def _keep(cur, row: dict, who: Principal, note: str | None) -> None:
    cur.execute(
        "INSERT INTO matter_research_question_versions (question_id, version, question, status, conclusion, "
        "conclusion_status, unresolved, notes, changed_by_user_id, change_note) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (question_id, version) DO NOTHING",
        [row["id"], row["version"], row["question"], row["status"], row.get("conclusion"), row["conclusion_status"],
         as_jsonb(row.get("unresolved") or []), row.get("notes"), who.user_id, (note or None) and note[:500]])


# ---------------------------------------------------------------------------
# Completeness and freshness
# ---------------------------------------------------------------------------

def completeness(question_id: int, checked: dict[str, Any]) -> dict[str, Any]:
    """What this question's research has looked at. Not a score."""
    runs = fetch_all("SELECT kind, plan, created_at FROM matter_research_runs WHERE question_id = %s "
                     "AND status IN ('complete', 'partial') ORDER BY id", [question_id])
    kinds: dict[str, Any] = {}
    recent_at = None
    for r in runs:
        kinds[r["kind"]] = r["created_at"]
        dims = (r.get("plan") or {}).get("dimensions") or {}
        if r["kind"] == "search" and (dims.get("recency") or ((r.get("plan") or {}).get("filters") or {})
                                      .get("year_from", 0) >= datetime.now().year - 3):
            recent_at = r["created_at"]
    out = []
    for check in CHECKS:
        key = check["key"]
        mine = (checked or {}).get(key)
        reason = coverage.not_searched_reason(check["source"]) if check.get("source") else None
        done_at = recent_at if key == "recent" else kinds.get(check.get("run")) if check.get("run") else None
        if done_at is not None:
            state = "done"
        elif mine:
            state = "checked_by_lawyer"
        elif reason:
            state = "not_available"
        else:
            state = "not_done"
        out.append({"key": key, "label": check["label"], "state": state, "at": done_at or (mine or {}).get("at"),
                    "by": (mine or {}).get("by"), "note": (mine or {}).get("note"),
                    "reason": reason if state == "not_available" else None})
    done = sum(1 for c in out if c["state"] in ("done", "checked_by_lawyer"))
    cannot = sum(1 for c in out if c["state"] == "not_available")
    left = sum(1 for c in out if c["state"] == "not_done")
    parts = [f"{done} of {len(out)} checks done."]
    if left:
        parts.append(f"{left} not yet done.")
    if cannot:
        parts.append(f"{cannot} cannot be done on this deployment and {'needs' if cannot == 1 else 'need'} "
                     "checking elsewhere.")
    return {"checks": out, "done": done, "not_done": left, "not_available": cannot,
            # A sentence about coverage. Deliberately not a percentage, and not a statement about the law.
            "summary": "Research coverage: " + " ".join(parts)}


def freshness(row: dict, question_id: int) -> dict[str, Any]:
    last = row.get("last_researched_at")
    treated = fetch_one("SELECT max(created_at) AS at FROM matter_research_runs WHERE question_id = %s "
                        "AND kind = 'treatment'", [question_id])
    days = (datetime.now(timezone.utc) - last).days if last else None
    stale = days is not None and days > STALE_DAYS and row["status"] != "archived"
    return {"last_searched": last, "last_treatment_check": (treated or {}).get("at"),
            "last_statute_check": None, "last_recent_check": None, "days_since_search": days, "stale": stale,
            "message": "Research may be stale. Review recent developments." if stale else None}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(matter_uid: str, *, status: str | None = None, q: str | None = None, limit: int = 50, offset: int = 0,
            who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    where, params = "q.matter_id = %s", [matter.id]
    if status == "active":
        where += " AND q.status <> 'archived'"
    elif status:
        if status not in STATUSES:
            raise FieldError(f"A research question is never '{status}'.")
        where += " AND q.status = %s"
        params.append(status)
    if q and q.strip():
        where += " AND q.normalized_question LIKE %s"
        params.append("%" + normalise(q).replace("%", "") + "%")
    rows = fetch_all(
        f"SELECT {_COLS}, (SELECT count(*) FROM matter_research_items i WHERE i.question_id = q.id AND i.kind = "
        f"'authority' AND i.state = 'saved') AS authorities, (SELECT count(*) FROM matter_research_runs r "
        f"WHERE r.question_id = q.id) AS runs {_FROM} WHERE {where} ORDER BY (q.status = 'archived'), "
        f"CASE q.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, q.updated_at DESC", params)
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    limit, offset = max(1, min(int(limit), 100)), max(0, int(offset))
    out = []
    for r in rows[offset:offset + limit]:
        view = _view(r)
        view.update(authorities=int(r["authorities"]), runs=int(r["runs"]),
                    stale=freshness(r, int(r["id"]))["stale"])
        out.append(view)
    return to_jsonable({"results": out, "total": len(rows), "has_more": offset + limit < len(rows),
                        "by_status": by_status, "statuses": list(STATUSES), "may_edit": access.may_edit(matter, p)})


def get(matter_uid: str, question_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """A question's workspace: itself, its searches, what was saved for it,
    how complete and how fresh the research is."""
    from Backend.casespace.research import items

    matter, p = access.reader(matter_uid, who)
    row = _load(matter, question_uid)
    view = _view(row)
    view["completeness"] = completeness(int(row["id"]), row.get("checked") or {})
    view["freshness"] = freshness(row, int(row["id"]))
    view["runs"] = fetch_all(
        "SELECT r.run_uid::text AS run_uid, r.kind, r.query, r.status, r.created_at, "
        "jsonb_array_length(r.result_ids) AS results, r.plan ->> 'strategy' AS strategy, u.full_name AS created_by "
        "FROM matter_research_runs r LEFT JOIN app_users u ON u.id = r.created_by_user_id "
        "WHERE r.question_id = %s ORDER BY r.id DESC LIMIT 30", [row["id"]])
    saved = items.listing(matter_uid, question_uid=question_uid, state="all", limit=100, who=p)["results"]
    view["authorities"] = {
        stance: [i for i in saved if i["kind"] == "authority" and i["state"] == "saved" and i["stance"] == stance]
        for stance in ("supporting", "opposing", "neutral", "unassessed")}
    view["set_aside"] = [i for i in saved if i["state"] == "rejected"]
    view["saved"] = [i for i in saved if i["kind"] != "authority" and i["state"] == "saved"]
    view["may_edit"] = access.may_edit(matter, p)
    return to_jsonable(view)


def versions(matter_uid: str, question_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, _p = access.reader(matter_uid, who)
    row = _load(matter, question_uid)
    past = fetch_all(
        "SELECT v.version, v.question, v.status, v.conclusion, v.conclusion_status, v.unresolved, v.notes, "
        "v.changed_at, v.change_note, u.full_name AS changed_by FROM matter_research_question_versions v "
        "LEFT JOIN app_users u ON u.id = v.changed_by_user_id WHERE v.question_id = %s ORDER BY v.version DESC",
        [row["id"]])
    current = {"version": row["version"], "question": row["question"], "status": row["status"],
               "conclusion": row.get("conclusion"), "conclusion_status": row["conclusion_status"],
               "unresolved": row.get("unresolved") or [], "notes": row.get("notes"),
               "changed_at": row.get("updated_at"), "changed_by": row.get("updated_by"), "change_note": None,
               "current": True}
    return to_jsonable({"question_uid": row["question_uid"],
                        "versions": [current] + [{**v, "current": False} for v in past]})


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def create(matter_uid: str, question: str, *, priority: str = "normal", notes: str | None = None,
           origin: str = "user", source: dict[str, Any] | None = None, who: Principal | None = None
           ) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    text = _clean(question)
    if priority not in PRIORITIES:
        raise FieldError("Unknown priority.")
    if origin not in ("user", "suggested"):
        raise FieldError("Unknown origin.")
    norm = normalise(text)
    same = fetch_one("SELECT question_uid::text AS question_uid FROM matter_research_questions WHERE matter_id = %s "
                     "AND normalized_question = %s AND status <> 'archived'", [matter.id, norm])
    if same is not None:
        # The same question asked twice is one question.
        return {**get(matter_uid, same["question_uid"], who=p), "duplicate": True}
    source = source or {}
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_questions (organization_id, matter_id, question, normalized_question, "
            "priority, origin, source_type, source_uid, source_label, notes, created_by_user_id, updated_by_user_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, question_uid::text AS question_uid",
            [matter.org_id, matter.id, text, norm, priority, origin, source.get("type"), source.get("uid"),
             (source.get("label") or None) and str(source["label"])[:300], (notes or None) and notes[:20000],
             p.user_id, p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "created", question_id=made["id"],
                      detail={"origin": origin, "from": source.get("type")})
    return {**get(matter_uid, made["question_uid"], who=p), "duplicate": False}


def update(matter_uid: str, question_uid: str, patch: dict[str, Any], *, base_version: int | None = None,
           note: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    """Change the question, its priority, notes or unresolved points. Status
    and the position have their own calls, because each means something."""
    matter, p = access.writer(matter_uid, who)
    unknown = sorted(set(patch) - {"question", "priority", "notes", "unresolved"})
    if unknown:
        raise FieldError(f"'{unknown[0]}' cannot be changed here.")
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, question_uid)
        if base_version is not None and int(base_version) != int(row["version"]):
            raise ContextError("edit_conflict", "Someone else changed this question while you were editing. "
                                                "Reload it and make your change again.")
        text = _clean(patch["question"]) if patch.get("question") is not None else row["question"]
        priority = patch.get("priority") or row["priority"]
        if priority not in PRIORITIES:
            raise FieldError("Unknown priority.")
        notes = patch["notes"] if "notes" in patch else row.get("notes")
        unresolved = _points(patch["unresolved"]) if "unresolved" in patch else row.get("unresolved") or []
        _keep(cur, row, p, note)
        cur.execute(
            "UPDATE matter_research_questions SET question = %s, normalized_question = %s, priority = %s, notes = %s, "
            "unresolved = %s, version = version + 1, updated_by_user_id = %s, updated_at = NOW() WHERE id = %s",
            [text, normalise(text), priority, (notes or None) and str(notes)[:20000], as_jsonb(unresolved),
             p.user_id, row["id"]])
        access.record(cur, matter, p, "edited", question_id=row["id"], detail={"changed": sorted(patch)})
    return get(matter_uid, question_uid, who=p)


def set_status(matter_uid: str, question_uid: str, status: str, *, who: Principal | None = None) -> dict[str, Any]:
    """A lawyer says where the research stands."""
    matter, p = access.writer(matter_uid, who)
    if status not in STATUSES:
        raise FieldError(f"A research question is never '{status}'.")
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, question_uid)
        if row["status"] != status:
            _keep(cur, row, p, None)
            cur.execute("UPDATE matter_research_questions SET status = %s, version = version + 1, "
                        "updated_by_user_id = %s, updated_at = NOW() WHERE id = %s", [status, p.user_id, row["id"]])
            event = "archived" if status == "archived" else "restored" if row["status"] == "archived" \
                else "status_changed"
            access.record(cur, matter, p, event, question_id=row["id"], detail={"from": row["status"], "to": status})
    return get(matter_uid, question_uid, who=p)


def set_conclusion(matter_uid: str, question_uid: str, text: str | None, *, adopt: bool = False,
                   unresolved: list[str] | None = None, who: Principal | None = None) -> dict[str, Any]:
    """Write, change or clear the research position.

    Without `adopt` it is provisional: a working position anyone on the matter
    can see is not settled. With `adopt` the lawyer making the call is adopting
    it as their own note; their name and the time are recorded. Changing an
    adopted position without adopting again returns it to provisional.
    """
    matter, p = access.writer(matter_uid, who)
    body = (text or "").strip() or None
    if body and len(body) > 20000:
        raise FieldError("A research position is at most 20,000 characters.")
    if adopt and not body:
        raise FieldError("There is no position to adopt. Write one first.")
    status = "none" if not body else "user_confirmed" if adopt else "provisional"
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, question_uid)
        _keep(cur, row, p, None)
        points = _points(unresolved) if unresolved is not None else row.get("unresolved") or []
        cur.execute(
            "UPDATE matter_research_questions SET conclusion = %s, conclusion_status = %s, unresolved = %s, "
            "conclusion_by_user_id = CASE WHEN %s THEN %s ELSE NULL END, "
            "conclusion_at = CASE WHEN %s THEN NOW() ELSE NULL END, version = version + 1, "
            "updated_by_user_id = %s, updated_at = NOW() WHERE id = %s",
            [body, status, as_jsonb(points), adopt, p.user_id, adopt, p.user_id, row["id"]])
        access.record(cur, matter, p, "conclusion_confirmed" if adopt else "conclusion_edited",
                      question_id=row["id"], detail={"status": status})
    return get(matter_uid, question_uid, who=p)


def mark_checked(matter_uid: str, question_uid: str, key: str, *, done: bool = True, note: str | None = None,
                 who: Principal | None = None) -> dict[str, Any]:
    """A lawyer records that they checked something themselves (the High
    Court's own decisions, the bare Act), or takes that back."""
    matter, p = access.writer(matter_uid, who)
    if key not in CHECK_KEYS:
        raise FieldError("Unknown check.")
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, question_uid)
        cur.execute("SELECT checked FROM matter_research_questions WHERE id = %s", [row["id"]])
        checked = dict(cur.fetchone()["checked"] or {})
        if done:
            cur.execute("SELECT full_name FROM app_users WHERE id = %s", [p.user_id])
            name = (cur.fetchone() or {}).get("full_name")
            checked[key] = {"by": name, "by_user_id": p.user_id,
                            "at": datetime.now(timezone.utc).isoformat(), "note": (note or None) and note[:500]}
        else:
            checked.pop(key, None)
        cur.execute("UPDATE matter_research_questions SET checked = %s, updated_at = NOW() WHERE id = %s",
                    [as_jsonb(checked), row["id"]])
        access.record(cur, matter, p, "source_verified", question_id=row["id"],
                      detail={"check": key, "done": bool(done), "by": "lawyer"})
    return get(matter_uid, question_uid, who=p)


def restore_version(matter_uid: str, question_uid: str, version: int, *, who: Principal | None = None
                    ) -> dict[str, Any]:
    """Put a question back to an earlier version. That is a new version. An
    adopted position that is restored comes back as provisional: adopting is
    something a lawyer does now, not something a restore can do for them."""
    matter, p = access.writer(matter_uid, who)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, question_uid)
        cur.execute("SELECT question, status, conclusion, conclusion_status, unresolved, notes "
                    "FROM matter_research_question_versions WHERE question_id = %s AND version = %s",
                    [row["id"], int(version)])
        old = cur.fetchone()
        if old is None:
            raise ContextError("not_found", "There is no such version.", status=404)
        old = dict(old)
        _keep(cur, row, p, f"Restored version {int(version)}")
        cur.execute(
            "UPDATE matter_research_questions SET question = %s, normalized_question = %s, status = %s, "
            "conclusion = %s, conclusion_status = %s, conclusion_by_user_id = NULL, conclusion_at = NULL, "
            "unresolved = %s, notes = %s, version = version + 1, updated_by_user_id = %s, updated_at = NOW() "
            "WHERE id = %s",
            [old["question"], normalise(old["question"]), old["status"], old.get("conclusion"),
             "provisional" if old.get("conclusion") else "none", as_jsonb(old.get("unresolved") or []),
             old.get("notes"), p.user_id, row["id"]])
        access.record(cur, matter, p, "edited", question_id=row["id"], detail={"restored_version": int(version)})
    return get(matter_uid, question_uid, who=p)


def delete(matter_uid: str, question_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Remove a question. Its searches and what was saved for it stay in the
    matter's research, no longer attached to a question."""
    matter, p = access.writer(matter_uid, who)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, question_uid)
        cur.execute("SELECT (SELECT count(*) FROM matter_research_runs WHERE question_id = %s) AS runs, "
                    "(SELECT count(*) FROM matter_research_items WHERE question_id = %s) AS items",
                    [row["id"], row["id"]])
        kept = dict(cur.fetchone())
        access.record(cur, matter, p, "deleted", detail={"what": "question", "runs_kept": int(kept["runs"]),
                                                         "items_kept": int(kept["items"])})
        cur.execute("DELETE FROM matter_research_questions WHERE id = %s", [row["id"]])
    return {"deleted": True, "question_uid": row["question_uid"], "runs_kept": int(kept["runs"]),
            "items_kept": int(kept["items"])}
