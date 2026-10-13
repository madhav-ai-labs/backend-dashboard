"""Saved research: what a lawyer chose to keep, and what they set aside.

    save(matter_uid, kind, ...)       an authority, a passage, a search, a report, a comparison, a note
    update / reject / restore / archive / delete / share
    listing(matter_uid, ...)
    collections: create / listing / get / rename / add / remove / duplicate / archive / delete

Saving is a lawyer's act, and what is saved keeps where it came from: the run
that found it, how it matched, and what was verified about it at the time.

* **An authority is checked when it is saved** (`verify`). The judgment must be
  in the corpus; its name, court, date and citation are read from there, never
  from the caller; a passage, if one is given, must be in the paragraph it
  claims. What could not be verified is said, with the specification's
  sentence: "Verification incomplete — review original source before relying
  on this authority." Treatment is `not_checked` until it is checked.
* **The same authority saved twice is one saved authority.** The second save
  returns the first.
* **Setting an authority aside is kept too**, with the reason. A senior lawyer
  can see what was considered and not relied on.
* **A note is its author's** until they share it with the matter's team.
* **A collection holds references to saved items.** Removing a collection, or
  an item from it, deletes nothing else.
"""
from __future__ import annotations

from typing import Any

from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

KINDS: tuple[str, ...] = ("authority", "passage", "search", "report", "comparison", "note")
STANCES: tuple[str, ...] = ("supporting", "opposing", "neutral", "unassessed")
STATES: tuple[str, ...] = ("saved", "rejected", "archived")
VISIBILITIES: tuple[str, ...] = ("private", "matter")
INCOMPLETE = "Verification incomplete — review original source before relying on this authority."

_COLS = ("i.id, i.item_uid::text AS item_uid, i.kind, i.title, i.case_uid, i.citation, i.court, i.decision_year, "
         "i.paragraph_number, i.page_number, i.passage, i.proposition, i.note, i.stance, i.tags, i.state, "
         "i.rejection_reason, i.provenance, i.verification, i.data, i.visibility, i.created_by_user_id, "
         "i.question_id, "
         "i.created_at, i.updated_at, u.full_name AS created_by, q.question_uid::text AS question_uid, "
         "r.run_uid::text AS run_uid")
_FROM = ("FROM matter_research_items i LEFT JOIN app_users u ON u.id = i.created_by_user_id "
         "LEFT JOIN matter_research_questions q ON q.id = i.question_id "
         "LEFT JOIN matter_research_runs r ON r.id = i.run_id")


def _tags(tags: Any) -> list[str]:
    out = list(dict.fromkeys(" ".join(str(t).split())[:40].casefold() for t in (tags or []) if str(t).strip()))
    if len(out) > 20:
        raise FieldError("At most 20 tags.")
    return out


def _view(row: dict, who: Principal) -> dict[str, Any]:
    return {
        "item_uid": row["item_uid"], "kind": row["kind"], "title": row["title"], "case_uid": row.get("case_uid"),
        "citation": row.get("citation"), "court": row.get("court"), "year": row.get("decision_year"),
        "paragraph_number": row.get("paragraph_number"), "page_number": row.get("page_number"),
        "passage": row.get("passage"), "proposition": row.get("proposition"), "note": row.get("note"),
        "stance": row["stance"], "tags": list(row.get("tags") or []), "state": row["state"],
        "rejection_reason": row.get("rejection_reason"), "provenance": row.get("provenance") or {},
        "verification": row.get("verification") or {}, "data": row.get("data") or {},
        "visibility": row["visibility"], "mine": row.get("created_by_user_id") == who.user_id,
        "question_uid": row.get("question_uid"), "run_uid": row.get("run_uid"),
        "source_class": "primary" if row.get("case_uid") else None,
        "created_at": row.get("created_at"), "updated_at": row.get("updated_at"), "created_by": row.get("created_by"),
    }


def _visible(who: Principal) -> tuple[str, list[Any]]:
    return "(i.visibility = 'matter' OR i.created_by_user_id = %s)", [who.user_id]


def _load(matter: Resource, item_uid: str, who: Principal) -> dict:
    clause, params = _visible(who)
    row = fetch_one(f"SELECT {_COLS} {_FROM} WHERE i.item_uid::text = %s AND i.matter_id = %s AND {clause}",
                    [str(item_uid), matter.id, *params])
    if row is None:
        raise ContextError("not_found", "That is not in this matter's research.", status=404)
    return dict(row)


def _ids(matter: Resource, question_uid: str | None, run_uid: str | None) -> tuple[int | None, int | None]:
    question_id = run_id = None
    if question_uid:
        row = fetch_one("SELECT id FROM matter_research_questions WHERE question_uid::text = %s AND matter_id = %s",
                        [str(question_uid), matter.id])
        if row is None:
            raise ContextError("not_found", "That research question is not in this matter.", status=404)
        question_id = int(row["id"])
    if run_uid:
        row = fetch_one("SELECT id, question_id FROM matter_research_runs WHERE run_uid::text = %s AND matter_id = %s",
                        [str(run_uid), matter.id])
        if row is None:
            raise ContextError("not_found", "That research run is not in this matter.", status=404)
        run_id = int(row["id"])
        question_id = question_id or row.get("question_id")
    return question_id, run_id


# ---------------------------------------------------------------------------
# Verifying an authority against the corpus
# ---------------------------------------------------------------------------

def _squash(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


def verify(case_uid: str, *, paragraph_number: int | None = None, passage: str | None = None) -> dict[str, Any]:
    """What can be confirmed about an authority from the corpus itself.

    Returns the judgment's identity as the corpus records it and, part by
    part, what was verified. Nothing here is taken from the caller: a title or
    a citation typed into a request is not evidence that the judgment says so.
    """
    from Backend.casespace.research.search import case_meta, treatment_summary

    meta = case_meta([case_uid]).get(case_uid)
    if meta is None:
        raise FieldError("That judgment is not in the corpus on this deployment, so it cannot be saved as a "
                         "verified authority. Save it as a note, with where you found it.")
    parts: dict[str, str] = {"identity": "verified", "court": "verified" if meta.get("court") else "not_recorded",
                             "date": "verified" if meta.get("decision_date") or meta.get("year") else "not_recorded",
                             "citation": "verified" if meta.get("citation") else "not_recorded"}
    found = None
    if passage and paragraph_number is not None:
        row = fetch_one("SELECT para_text, page_number FROM legal_paragraphs WHERE case_uid = %s "
                        "AND paragraph_number = %s ORDER BY id LIMIT 1", [case_uid, int(paragraph_number)])
        if row is None:
            parts["passage"] = "paragraph_not_found"
        else:
            # A snippet may be shortened at either end; its middle must be the paragraph's own words.
            core = _squash(passage).strip("… .")
            middle = core[len(core) // 6: len(core) - len(core) // 6] if len(core) > 60 else core
            parts["passage"] = "verified" if middle and middle in _squash(row["para_text"]) else "not_found_in_paragraph"
            found = row
    elif passage:
        parts["passage"] = "not_checked"
    treated = treatment_summary([case_uid]).get(case_uid)
    parts["treatment"] = "checked" if treated else "not_checked"
    # Not available on this deployment, and said so rather than left to be assumed.
    parts["procedural_status"] = "not_recorded"
    parts["statutory_change"] = "not_available"
    complete = all(parts[k] == "verified" for k in ("identity", "court", "date", "citation")) \
        and parts.get("passage", "verified") == "verified" and parts["treatment"] == "checked"
    return {"meta": meta, "page_number": (found or {}).get("page_number"),
            "verification": {"parts": parts, "complete": complete, "message": None if complete else INCOMPLETE,
                             "treatment": to_jsonable(treated), "checked_against": "corpus"}}


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def save(matter_uid: str, kind: str, *, title: str | None = None, case_uid: str | None = None,
         paragraph_number: int | None = None, passage: str | None = None, proposition: str | None = None,
         note: str | None = None, stance: str = "unassessed", tags: list[str] | None = None,
         question_uid: str | None = None, run_uid: str | None = None, data: dict[str, Any] | None = None,
         visibility: str | None = None, provenance: dict[str, Any] | None = None, who: Principal | None = None
         ) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    if kind not in KINDS:
        raise FieldError(f"Unknown kind '{kind}'.")
    if stance not in STANCES:
        raise FieldError(f"Unknown stance '{stance}'.")
    visibility = visibility or ("private" if kind == "note" else "matter")
    if visibility not in VISIBILITIES:
        raise FieldError("Unknown visibility.")
    question_id, run_id = _ids(matter, question_uid, run_uid)
    meta: dict[str, Any] = {}
    verification: dict[str, Any] = {}
    page = None
    if kind in ("authority", "passage"):
        if not case_uid:
            raise FieldError("Name the judgment.")
        if kind == "passage" and not (passage or "").strip():
            raise FieldError("A saved passage needs the passage.")
        checked = verify(case_uid, paragraph_number=paragraph_number, passage=passage)
        meta, verification, page = checked["meta"], checked["verification"], checked["page_number"]
        if verification["parts"].get("passage") in ("not_found_in_paragraph", "paragraph_not_found"):
            raise FieldError("That passage is not in the paragraph it names, so it was not saved as a quotation. "
                             "Open the judgment and save the passage from it.")
        clause, params = _visible(p)
        same = fetch_one(
            f"SELECT i.item_uid::text AS item_uid FROM matter_research_items i WHERE i.matter_id = %s AND i.kind = %s "
            f"AND i.case_uid = %s AND i.state <> 'archived' AND i.question_id IS NOT DISTINCT FROM %s "
            f"AND i.paragraph_number IS NOT DISTINCT FROM %s AND {clause} ORDER BY i.id LIMIT 1",
            [matter.id, kind, case_uid, question_id, paragraph_number if kind == "passage" else None, *params]) \
            if kind == "authority" or paragraph_number is not None else None
        if same is not None:
            return {**get(matter_uid, same["item_uid"], who=p), "duplicate": True}
    name = " ".join(str(title or meta.get("title") or "").split())
    if not name:
        raise FieldError("Give it a title.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_items (organization_id, matter_id, question_id, run_id, kind, title, "
            "case_uid, citation, court, decision_year, paragraph_number, page_number, passage, proposition, note, "
            "stance, tags, provenance, verification, data, visibility, created_by_user_id, updated_by_user_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING id, item_uid::text AS item_uid",
            [matter.org_id, matter.id, question_id, run_id, kind, name[:500], case_uid, meta.get("citation"),
             meta.get("court"), meta.get("year"), paragraph_number, page, (passage or None) and passage[:6000],
             (proposition or None) and proposition[:4000], (note or None) and note[:20000], stance, _tags(tags),
             as_jsonb({"saved_from": "run" if run_id else "direct", **(provenance or {})}), as_jsonb(verification),
             as_jsonb(data or {}), visibility, p.user_id, p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "result_saved", question_id=question_id, run_id=run_id, item_id=made["id"],
                      case_uid=case_uid, detail={"kind": kind, "stance": stance,
                                                 "verified": bool(verification.get("complete"))})
    return {**get(matter_uid, made["item_uid"], who=p), "duplicate": False}


def get(matter_uid: str, item_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    row = _load(matter, item_uid, p)
    view = _view(row, p)
    view["collections"] = fetch_all(
        "SELECT c.collection_uid::text AS collection_uid, c.name FROM matter_research_collection_items ci "
        "JOIN matter_research_collections c ON c.id = ci.collection_id WHERE ci.item_id = %s ORDER BY c.name",
        [row["id"]])
    return to_jsonable(view)


def listing(matter_uid: str, *, kind: str | None = None, stance: str | None = None, state: str = "saved",
            tag: str | None = None, question_uid: str | None = None, collection_uid: str | None = None,
            q: str | None = None, limit: int = 50, offset: int = 0, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    clause, params = _visible(p)
    where, params = f"i.matter_id = %s AND {clause}", [matter.id, *params]
    for name, value, allowed in (("kind", kind, KINDS), ("stance", stance, STANCES)):
        if value:
            if value not in allowed:
                raise FieldError(f"Unknown {name} '{value}'.")
            where += f" AND i.{name} = %s"
            params.append(value)
    if state != "all":
        if state not in STATES:
            raise FieldError(f"Unknown state '{state}'.")
        where += " AND i.state = %s"
        params.append(state)
    if tag:
        where += " AND %s = ANY(i.tags)"
        params.append(" ".join(tag.split()).casefold())
    if question_uid:
        where += " AND q.question_uid::text = %s"
        params.append(str(question_uid))
    if collection_uid:
        where += (" AND EXISTS (SELECT 1 FROM matter_research_collection_items ci JOIN matter_research_collections c "
                  "ON c.id = ci.collection_id WHERE ci.item_id = i.id AND c.collection_uid::text = %s)")
        params.append(str(collection_uid))
    if q and q.strip():
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += (" AND (i.title ILIKE %s OR i.note ILIKE %s OR i.proposition ILIKE %s OR i.passage ILIKE %s "
                  "OR i.citation ILIKE %s)")
        params.extend([like] * 5)
    limit, offset = max(1, min(int(limit), 100)), max(0, int(offset))
    total = fetch_one(f"SELECT count(*) AS n {_FROM} WHERE {where}", params)["n"]
    rows = fetch_all(f"SELECT {_COLS} {_FROM} WHERE {where} ORDER BY i.updated_at DESC, i.id DESC LIMIT %s OFFSET %s",
                     [*params, limit, offset])
    tags = fetch_all("SELECT t AS tag, count(*) AS n FROM matter_research_items i, unnest(i.tags) AS t "
                     f"WHERE i.matter_id = %s AND i.state = 'saved' AND {clause} GROUP BY 1 ORDER BY n DESC, 1 LIMIT 60",
                     [matter.id, p.user_id])
    return to_jsonable({"results": [_view(r, p) for r in rows], "total": int(total),
                        "has_more": offset + len(rows) < int(total),
                        "tags": [{"tag": t["tag"], "count": int(t["n"])} for t in tags],
                        "may_edit": access.may_edit(matter, p)})


def _mine_or_shared(row: dict, who: Principal) -> None:
    """Anyone who may edit the matter's research may change what is shared
    with it. A private note is changed only by its author."""
    if row["visibility"] == "private" and row.get("created_by_user_id") != who.user_id:
        raise ContextError("not_found", "That is not in this matter's research.", status=404)


def update(matter_uid: str, item_uid: str, patch: dict[str, Any], *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    row = _load(matter, item_uid, p)
    _mine_or_shared(row, p)
    unknown = sorted(set(patch) - {"title", "note", "proposition", "stance", "tags", "question_uid"})
    if unknown:
        raise FieldError(f"'{unknown[0]}' cannot be changed.")
    sets, params = [], []
    if patch.get("title") is not None:
        title = " ".join(str(patch["title"]).split())
        if not title:
            raise FieldError("Give it a title.")
        sets.append("title = %s")
        params.append(title[:500])
    for column, cap in (("note", 20000), ("proposition", 4000)):
        if column in patch:
            sets.append(f"{column} = %s")
            params.append((patch[column] or None) and str(patch[column])[:cap])
    if patch.get("stance") is not None:
        if patch["stance"] not in STANCES:
            raise FieldError(f"Unknown stance '{patch['stance']}'.")
        sets.append("stance = %s")
        params.append(patch["stance"])
    if "tags" in patch:
        sets.append("tags = %s")
        params.append(_tags(patch["tags"]))
    if "question_uid" in patch:
        question_id, _run = _ids(matter, patch["question_uid"], None)
        sets.append("question_id = %s")
        params.append(question_id)
    if sets:
        with db_cursor(commit=True) as cur:
            cur.execute(f"UPDATE matter_research_items SET {', '.join(sets)}, updated_by_user_id = %s, "
                        f"updated_at = NOW() WHERE id = %s", [*params, p.user_id, row["id"]])
            access.record(cur, matter, p, "edited", question_id=row.get("question_id"), item_id=row["id"],
                          case_uid=row.get("case_uid"), detail={"what": "saved item", "changed": sorted(patch)})
    return get(matter_uid, item_uid, who=p)


def _set_state(matter_uid: str, item_uid: str, state: str, event: str, who: Principal | None,
               reason: str | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    row = _load(matter, item_uid, p)
    _mine_or_shared(row, p)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_research_items SET state = %s, rejection_reason = %s, updated_by_user_id = %s, "
                    "updated_at = NOW() WHERE id = %s",
                    [state, (reason or None) and reason[:1000] if state == "rejected" else None, p.user_id, row["id"]])
        access.record(cur, matter, p, event, question_id=row.get("question_id"), item_id=row["id"],
                      case_uid=row.get("case_uid"),
                      detail={"kind": row["kind"], **({"reason_given": bool(reason)} if state == "rejected" else {})})
    return get(matter_uid, item_uid, who=p)


def reject(matter_uid: str, item_uid: str, *, reason: str | None = None, who: Principal | None = None):
    """Set an authority aside: considered, and not to be relied on. Kept, with why."""
    return _set_state(matter_uid, item_uid, "rejected", "result_rejected", who, reason)


def restore(matter_uid: str, item_uid: str, *, who: Principal | None = None):
    return _set_state(matter_uid, item_uid, "saved", "restored", who)


def archive(matter_uid: str, item_uid: str, *, who: Principal | None = None):
    return _set_state(matter_uid, item_uid, "archived", "archived", who)


def share(matter_uid: str, item_uid: str, *, shared: bool = True, who: Principal | None = None) -> dict[str, Any]:
    """Share a private note with the matter's team, or take it back. Only its author can."""
    matter, p = access.writer(matter_uid, who)
    row = _load(matter, item_uid, p)
    if row.get("created_by_user_id") != p.user_id:
        raise ContextError("permission_denied", "Only the person who wrote it can change who sees it.", status=403)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_research_items SET visibility = %s, updated_at = NOW() WHERE id = %s",
                    ["matter" if shared else "private", row["id"]])
        if shared:
            access.record(cur, matter, p, "shared", item_id=row["id"], detail={"kind": row["kind"]})
    return get(matter_uid, item_uid, who=p)


def reject_result(matter_uid: str, case_uid: str, *, reason: str | None = None, question_uid: str | None = None,
                  run_uid: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    """Set a search result aside without having saved it first."""
    saved = save(matter_uid, "authority", case_uid=case_uid, question_uid=question_uid, run_uid=run_uid, who=who)
    return reject(matter_uid, saved["item_uid"], reason=reason, who=who)


def delete(matter_uid: str, item_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Remove a saved item. The judgment it pointed to is untouched."""
    matter, p = access.writer(matter_uid, who)
    row = _load(matter, item_uid, p)
    _mine_or_shared(row, p)
    with db_cursor(commit=True) as cur:
        access.record(cur, matter, p, "deleted", question_id=row.get("question_id"), case_uid=row.get("case_uid"),
                      detail={"what": "saved item", "kind": row["kind"]})
        cur.execute("DELETE FROM matter_research_items WHERE id = %s", [row["id"]])
    return {"deleted": True, "item_uid": row["item_uid"]}


# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------

def _collection(matter: Resource, collection_uid: str) -> dict:
    row = fetch_one("SELECT c.id, c.collection_uid::text AS collection_uid, c.name, c.description, c.state, "
                    "c.created_at, c.updated_at, u.full_name AS created_by FROM matter_research_collections c "
                    "LEFT JOIN app_users u ON u.id = c.created_by_user_id WHERE c.collection_uid::text = %s "
                    "AND c.matter_id = %s", [str(collection_uid), matter.id])
    if row is None:
        raise ContextError("not_found", "That collection is not in this matter.", status=404)
    return dict(row)


def _name(name: str) -> str:
    text = " ".join(str(name or "").split())
    if not text:
        raise FieldError("Give the collection a name.")
    return text[:200]


def collections(matter_uid: str, *, state: str = "active", who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    where, params = "c.matter_id = %s", [matter.id]
    if state != "all":
        where += " AND c.state = %s"
        params.append(state)
    rows = fetch_all(
        f"SELECT c.collection_uid::text AS collection_uid, c.name, c.description, c.state, c.created_at, "
        f"c.updated_at, u.full_name AS created_by, (SELECT count(*) FROM matter_research_collection_items ci "
        f"JOIN matter_research_items i ON i.id = ci.item_id WHERE ci.collection_id = c.id "
        f"AND (i.visibility = 'matter' OR i.created_by_user_id = %s)) AS items "
        f"FROM matter_research_collections c LEFT JOIN app_users u ON u.id = c.created_by_user_id "
        f"WHERE {where} ORDER BY c.updated_at DESC", [p.user_id, *params])
    return to_jsonable({"results": rows, "may_edit": access.may_edit(matter, p)})


def collection(matter_uid: str, collection_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    row = _collection(matter, collection_uid)
    inside = listing(matter_uid, collection_uid=collection_uid, state="all", limit=100, who=p)
    return to_jsonable({**{k: v for k, v in row.items() if k != "id"}, "items": inside["results"],
                        "total": inside["total"], "may_edit": access.may_edit(matter, p)})


def create_collection(matter_uid: str, name: str, *, description: str | None = None,
                      item_uids: list[str] | None = None, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO matter_research_collections (organization_id, matter_id, name, description, "
                    "created_by_user_id) VALUES (%s, %s, %s, %s, %s) RETURNING id, collection_uid::text AS uid",
                    [matter.org_id, matter.id, _name(name), (description or None) and description[:2000], p.user_id])
        made = dict(cur.fetchone())
    if item_uids:
        add_to_collection(matter_uid, made["uid"], item_uids, who=p)
    return collection(matter_uid, made["uid"], who=p)


def update_collection(matter_uid: str, collection_uid: str, *, name: str | None = None,
                      description: str | None = None, state: str | None = None, who: Principal | None = None
                      ) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    row = _collection(matter, collection_uid)
    if state is not None and state not in ("active", "archived"):
        raise FieldError("A collection is active or archived.")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_research_collections SET name = %s, description = %s, state = %s, "
                    "updated_at = NOW() WHERE id = %s",
                    [_name(name) if name is not None else row["name"],
                     description[:2000] if description is not None else row.get("description"),
                     state or row["state"], row["id"]])
    return collection(matter_uid, collection_uid, who=p)


def add_to_collection(matter_uid: str, collection_uid: str, item_uids: list[str], *, who: Principal | None = None
                      ) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    row = _collection(matter, collection_uid)
    ids = [_load(matter, uid, p)["id"] for uid in dict.fromkeys(item_uids or [])]
    with db_cursor(commit=True) as cur:
        for n, item_id in enumerate(ids):
            cur.execute("INSERT INTO matter_research_collection_items (collection_id, item_id, position, "
                        "added_by_user_id) VALUES (%s, %s, (SELECT COALESCE(max(position), 0) + 1 + %s FROM "
                        "matter_research_collection_items WHERE collection_id = %s), %s) ON CONFLICT DO NOTHING",
                        [row["id"], item_id, n, row["id"], p.user_id])
        cur.execute("UPDATE matter_research_collections SET updated_at = NOW() WHERE id = %s", [row["id"]])
    return collection(matter_uid, collection_uid, who=p)


def remove_from_collection(matter_uid: str, collection_uid: str, item_uid: str, *, who: Principal | None = None
                           ) -> dict[str, Any]:
    """Take an item out of a collection. It stays saved."""
    matter, p = access.writer(matter_uid, who)
    row = _collection(matter, collection_uid)
    item = _load(matter, item_uid, p)
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM matter_research_collection_items WHERE collection_id = %s AND item_id = %s",
                    [row["id"], item["id"]])
    return collection(matter_uid, collection_uid, who=p)


def duplicate_collection(matter_uid: str, collection_uid: str, *, name: str | None = None,
                         who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    row = _collection(matter, collection_uid)
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO matter_research_collections (organization_id, matter_id, name, description, "
                    "created_by_user_id) VALUES (%s, %s, %s, %s, %s) RETURNING id, collection_uid::text AS uid",
                    [matter.org_id, matter.id, _name(name or f"{row['name']} (copy)"), row.get("description"),
                     p.user_id])
        made = dict(cur.fetchone())
        cur.execute("INSERT INTO matter_research_collection_items (collection_id, item_id, position, added_by_user_id) "
                    "SELECT %s, ci.item_id, ci.position, %s FROM matter_research_collection_items ci "
                    "JOIN matter_research_items i ON i.id = ci.item_id WHERE ci.collection_id = %s "
                    "AND (i.visibility = 'matter' OR i.created_by_user_id = %s)",
                    [made["id"], p.user_id, row["id"], p.user_id])
    return collection(matter_uid, made["uid"], who=p)


def delete_collection(matter_uid: str, collection_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Remove a collection. What was in it stays saved, and the judgments were never its."""
    matter, p = access.writer(matter_uid, who)
    row = _collection(matter, collection_uid)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT count(*) AS n FROM matter_research_collection_items WHERE collection_id = %s", [row["id"]])
        kept = int(cur.fetchone()["n"])
        cur.execute("DELETE FROM matter_research_collections WHERE id = %s", [row["id"]])
    return {"deleted": True, "collection_uid": row["collection_uid"], "items_kept": kept}
