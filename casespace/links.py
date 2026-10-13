"""Links: what makes a matter connected rather than a set of lists.

    of(matter, who, type, uid)                    everything linked to one thing
    create(matter_uid, from, to, relation, ...)   a lawyer links two things
    remove(matter_uid, link_uid)
    graph(matter_uid, type, uid, depth=...)       the case map around one thing

A link joins any two things in one matter. A witness to a statement, the
statement to the document it is in, the document to a timeline event, the event
to a potential contradiction, the contradiction to an issue, the issue to an
authority and an argument, the argument to a draft: each step is a link, and
`graph` walks them.

Three rules:

* **Both ends are in this matter.** A document, a draft or a calendar entry of
  another matter cannot be linked here, and a uid that is not there is refused.
  The one thing from outside is a judgment in the public corpus (`case`).
* **A link shows only to someone who can see both ends.** A link to a document
  the reader may not open is not in their list and not on their map.
* **A link says who made it.** One Madhav suggested is `suggested` until a
  lawyer confirms it; one a lawyer made is theirs.

Deleting a thing removes the links to it (`drop_for`). The things at the other
end are untouched.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import audit as authz_audit, guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import fields, scope as cs_scope
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable

EVENT = "MATTER_LINK_CHANGED"
SECTION = "links"

#: What can be at either end of a link, and what it is called.
TYPES: dict[str, str] = {
    "record": "Record", "entity": "Person or entity", "document": "Document", "artifact": "Draft",
    "event": "Calendar entry", "session": "Research", "task": "Task", "note": "Note", "field": "Case detail",
    "case": "Judgment",
}

#: How two things are related. `related` when nothing more specific is meant.
RELATIONS: tuple[str, ...] = (
    "related", "supports", "opposes", "evidences", "mentions", "concerns", "arises_from", "cites", "relied_on_in",
    "used_in", "made_at", "leads_to", "contradicts", "explains", "source_of",
)
STATUSES: tuple[str, ...] = ("suggested", "user_provided", "user_confirmed")


def _metadata_item(matter: Resource, section: str, uid: str) -> dict | None:
    row = fetch_one("SELECT COALESCE(metadata -> %s, '[]'::jsonb) AS items FROM workspace_matters "
                    "WHERE id = %s AND organization_id = %s", [section, matter.id, matter.org_id])
    for item in (row or {}).get("items") or []:
        if isinstance(item, dict) and str(item.get("id")) == uid:
            return item
    return None


def describe(matter: Resource, who: Principal, type_: str, uid: str) -> dict[str, Any] | None:
    """One end of a link, as this person may see it: its kind and its title.
    None when it is not in this matter, does not exist, or is not theirs to see."""
    uid = str(uid or "")
    title: str | None = None
    label = TYPES.get(type_)
    extra: dict[str, Any] = {}
    if label is None or not uid:
        return None
    if type_ == "record":
        from Backend.casespace import records

        row = fetch_one("SELECT r.kind, r.title, r.state, r.standing, r.document_id, r.data FROM matter_records r "
                        "WHERE r.record_uid::text = %s AND r.matter_id = %s", [uid, matter.id])
        if row is None:
            return None
        kind = records.KINDS[row["kind"]]
        if not guard.check("section.view", res.section(matter, kind.section), who=who).allowed:
            return None
        if not records.visible([row], matter, who)[0]:
            return None
        title, label = row["title"], kind.label
        extra = {"kind": row["kind"], "state": row["state"], "standing": row["standing"]}
    elif type_ == "entity":
        row = fetch_one("SELECT name, roles, standing, document_id FROM matter_entities WHERE entity_uid::text = %s "
                        "AND matter_id = %s", [uid, matter.id])
        if row is None:
            return None
        if not guard.check("section.view", res.section(matter, "entities"), who=who).allowed:
            return None
        if row.get("document_id") is not None and not cs_scope.visible_documents(matter, who, [row["document_id"]]):
            return None
        title, extra = row["name"], {"roles": list(row.get("roles") or []), "standing": row["standing"]}
    elif type_ == "document":
        doc = cs_scope.visible_document(matter, who, uid)
        if doc is None:
            return None
        title, extra = doc.get("title"), {"document_type": doc.get("document_type")}
    elif type_ in ("artifact", "event", "session"):
        target = res.by_type(type_, uid)
        if target is None or target.matter_id != matter.id or not guard.check(f"{type_}.view", target, who=who).allowed:
            return None
        table = {"artifact": "workspace_artifacts", "event": "workspace_events", "session": "workspace_sessions"}[type_]
        row = fetch_one(f"SELECT title FROM {table} WHERE id = %s", [target.id])
        title = (row or {}).get("title")
    elif type_ in ("task", "note"):
        section = "tasks" if type_ == "task" else "notes"
        if not guard.check("section.view", res.section(matter, section), who=who).allowed:
            return None
        item = _metadata_item(matter, section, uid)
        if item is None:
            return None
        title = item.get("title") or (item.get("body") or "")[:80] or label
    elif type_ == "field":
        try:
            title = fields.get(uid).label
        except FieldError:
            return None
    elif type_ == "case":
        row = fetch_one("SELECT case_title, petitioner, respondent, primary_citation, court_name, judgment_year "
                        "FROM legal_cases WHERE case_uid = %s", [uid])
        if row is None:
            return None
        title = row.get("case_title") or " v. ".join(x for x in (row.get("petitioner"), row.get("respondent")) if x) \
            or row.get("primary_citation") or "Judgment"
        extra = {"citation": row.get("primary_citation"), "court": row.get("court_name"),
                 "year": row.get("judgment_year")}
    return {"type": type_, "uid": uid, "type_label": label, "title": title or label, **extra}


def _rows(matter: Resource, type_: str | None = None, uid: str | None = None) -> list[dict]:
    where, params = "l.matter_id = %s", [matter.id]
    if type_ is not None:
        where += " AND ((l.from_type = %s AND l.from_uid = %s) OR (l.to_type = %s AND l.to_uid = %s))"
        params += [type_, str(uid), type_, str(uid)]
    return fetch_all(
        f"SELECT l.id, l.link_uid::text AS link_uid, l.from_type, l.from_uid, l.to_type, l.to_uid, l.relation, "
        f"l.note, l.status, l.method, l.created_at, u.full_name AS created_by FROM matter_links l "
        f"LEFT JOIN app_users u ON u.id = l.created_by_user_id WHERE {where} ORDER BY l.id LIMIT 2000", params)


def of(matter: Resource, who: Principal, type_: str, uid: str) -> list[dict[str, Any]]:
    """Everything linked to one thing, in either direction, that the reader may see."""
    out = []
    for row in _rows(matter, type_, uid):
        outgoing = row["from_type"] == type_ and row["from_uid"] == str(uid)
        other = describe(matter, who, row["to_type"] if outgoing else row["from_type"],
                         row["to_uid"] if outgoing else row["from_uid"])
        if other is None:
            continue
        out.append(to_jsonable({"link_uid": row["link_uid"], "relation": row["relation"],
                                "direction": "to" if outgoing else "from", "note": row.get("note"),
                                "status": row["status"], "method": row["method"], "other": other,
                                "created_at": row.get("created_at"), "created_by": row.get("created_by")}))
    return out


def listing(matter_uid: str, type_: str, uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    this = describe(matter, p, type_, uid)
    if this is None:
        raise ContextError("not_found", "That is not on this matter.", status=404)
    return {"of": this, "links": of(matter, p, type_, uid),
            "may_edit": guard.check("section.edit", res.section(matter, SECTION), who=p).allowed}


def add(cur, matter: Resource, from_type: str, from_uid: str, to_type: str, to_uid: str, relation: str = "related",
        *, note: str | None = None, status: str = "user_provided", method: str = "user",
        actor: Principal | None = None) -> dict | None:
    """Record a link on the caller's cursor. None if it already exists."""
    if relation not in RELATIONS:
        raise FieldError(f"Unknown relation '{relation}'.")
    if (from_type, str(from_uid)) == (to_type, str(to_uid)):
        raise FieldError("A thing cannot be linked to itself.")
    cur.execute(
        "INSERT INTO matter_links (organization_id, matter_id, from_type, from_uid, to_type, to_uid, relation, note, "
        "status, method, created_by_user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (matter_id, from_type, from_uid, to_type, to_uid, relation) DO NOTHING "
        "RETURNING id, link_uid::text AS link_uid",
        [matter.org_id, matter.id, from_type, str(from_uid), to_type, str(to_uid), relation,
         (note or None) and note[:1000], status, method, actor.user_id if actor is not None else None])
    row = cur.fetchone()
    if row is None:
        return None
    authz_audit.change(cur, actor, EVENT, organization_id=matter.org_id, resource_type="matter",
                       resource_id=matter.uid, action="link.create", matter_id=matter.id, feature="matter",
                       metadata={"from": from_type, "to": to_type, "relation": relation, "method": method})
    return dict(row)


def create(matter_uid: str, from_type: str, from_uid: str, to_type: str, to_uid: str, relation: str = "related",
           *, note: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require("section.edit", res.section(matter, SECTION), who=p, not_found=False)
    if (matter.state or {}).get("retention_state", "active") != "active":
        raise ContextError("matter_not_active", "This matter is scheduled for deletion. Restore it to change it.")
    ends = [describe(matter, p, from_type, from_uid), describe(matter, p, to_type, to_uid)]
    if ends[0] is None or ends[1] is None:
        # Not there, in another matter, or not the caller's to see: one answer.
        raise FieldError("One of those is not in this matter.")
    with db_cursor(commit=True) as cur:
        row = add(cur, matter, from_type, from_uid, to_type, to_uid, relation, note=note, actor=p)
        if row is None:
            raise ContextError("duplicate", "Those two are already linked that way.")
    return {"link_uid": row["link_uid"], "relation": relation, "from": ends[0], "to": ends[1]}


def remove(matter_uid: str, link_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require("section.edit", res.section(matter, SECTION), who=p, not_found=False)
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM matter_links WHERE link_uid::text = %s AND matter_id = %s "
                    "RETURNING from_type, to_type, relation", [str(link_uid), matter.id])
        row = cur.fetchone()
        if row is None:
            raise ContextError("not_found", "That link is not on this matter.", status=404)
        authz_audit.change(cur, p, EVENT, organization_id=matter.org_id, resource_type="matter",
                           resource_id=matter.uid, action="link.remove", matter_id=matter.id, feature="matter",
                           metadata={"from": row["from_type"], "to": row["to_type"], "relation": row["relation"]})
    return {"removed": True, "link_uid": str(link_uid)}


def drop_for(cur, matter_id: int, type_: str, uid: str) -> int:
    """Remove every link to a thing that is going. Returns how many."""
    cur.execute("DELETE FROM matter_links WHERE matter_id = %s AND ((from_type = %s AND from_uid = %s) "
                "OR (to_type = %s AND to_uid = %s)) RETURNING id", [matter_id, type_, str(uid), type_, str(uid)])
    return len(cur.fetchall())


def graph(matter_uid: str, type_: str, uid: str, *, depth: int = 2, limit: int = 120,
          who: Principal | None = None) -> dict[str, Any]:
    """The case map around one thing: what it is linked to, and what those are
    linked to, as far as `depth`. Only what the reader may see is on it."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    start = describe(matter, p, type_, uid)
    if start is None:
        raise ContextError("not_found", "That is not on this matter.", status=404)
    depth = max(1, min(int(depth), 4))
    everything = _rows(matter)
    nodes: dict[tuple[str, str], dict] = {(type_, str(uid)): {**start, "depth": 0}}
    hidden: set[tuple[str, str]] = set()
    edges: list[dict[str, Any]] = []
    frontier = [(type_, str(uid))]
    for level in range(1, depth + 1):
        nxt: list[tuple[str, str]] = []
        for row in everything:
            a, b = (row["from_type"], row["from_uid"]), (row["to_type"], row["to_uid"])
            for here, there in ((a, b), (b, a)):
                if here not in frontier or there in hidden:
                    continue
                if there not in nodes:
                    if len(nodes) >= limit:
                        continue
                    seen = describe(matter, p, there[0], there[1])
                    if seen is None:
                        hidden.add(there)
                        continue
                    nodes[there] = {**seen, "depth": level}
                    nxt.append(there)
                edge = {"link_uid": row["link_uid"], "from": {"type": a[0], "uid": a[1]},
                        "to": {"type": b[0], "uid": b[1]}, "relation": row["relation"], "status": row["status"]}
                if edge not in edges and a in nodes and b in nodes:
                    edges.append(edge)
        frontier = nxt
        if not frontier:
            break
    return {"around": start, "nodes": list(nodes.values()), "edges": edges,
            "truncated": len(nodes) >= limit, "depth": depth}
