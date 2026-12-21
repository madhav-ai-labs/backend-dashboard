"""The people and bodies in a matter.

    listing(matter_uid, ...)                    who is in this matter
    get(matter_uid, entity_uid)                 one, with what they are linked to
    create / update / confirm / archive / restore
    merge(matter_uid, keep_uid, other_uid)      two rows that are one person
    unmerge(matter_uid, entity_uid)             the lawyer was wrong; undo it
    ensure(cur, matter, name, role, ...)        Madhav met a name in a document

One row per person or body, with every role they have in the matter and every
way their name is written. The same person must not become two rows because one
paper says "Rohan Kumar" and another "Sh. Rohan Kumar S/o Mahesh" — and two
people must not become one because they share a surname. So:

* **A name Madhav meets is matched only when it is the same name.** Honorifics,
  "S/o …", case and punctuation are set aside; after that it must match a name
  or an alias exactly. A match adds the role and the spelling to the existing
  row. Anything short of that is a new row, marked `suggested`.
* **Likely duplicates are pointed out, never merged.** `possible_duplicates`
  lists rows that share a surname or most of a name. Merging is a lawyer's
  act, it moves the links and roles to the row that is kept, and it can be
  undone.
* A row read from a document is shown only to someone who may read that
  document.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import audit as authz_audit, guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import scope as cs_scope
from Backend.casespace.facts import ContextError, STATUS_LABELS
from Backend.casespace.fields import FieldError
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

EVENT = "MATTER_ENTITY_CHANGED"
SECTION = "entities"
KINDS: tuple[str, ...] = ("person", "organization", "public_body", "place")
STATUSES: tuple[str, ...] = ("extracted", "suggested", "user_provided", "user_confirmed")
STANDINGS: tuple[str, ...] = ("current", "archived", "merged", "rejected")

#: The roles a person or body can have in a matter. A row may have several.
ROLES: tuple[str, ...] = (
    "client", "petitioner", "respondent", "accused", "complainant", "victim", "witness", "advocate",
    "opposing_counsel", "judge", "investigating_officer", "police_officer", "expert", "doctor", "organization",
    "company", "government_body", "police_station", "other",
)
#: Which matter field names a person in which role (`casespace/fields.py`).
FIELD_ROLES: dict[str, str] = {"petitioner": "petitioner", "respondent": "respondent", "accused": "accused",
                               "complainant": "complainant", "opposing_counsel": "opposing_counsel",
                               "opposing_party": "respondent", "judges": "judge", "client": "client"}

_HONORIFICS = re.compile(r"^(?:(?:shri|sh|smt|ms|mr|mrs|dr|km|kumari|hon'?ble|justice|adv|advocate|inspector|insp|"
                         r"si|asi|sho|one|the|m/s|col|capt|prof)\.?\s+)+", re.IGNORECASE)
_RELATION = re.compile(r"\s+(?:s/o|d/o|w/o|c/o|r/o|son of|daughter of|wife of|resident of|aged)\b.*$", re.IGNORECASE)
_COLS = ("e.id, e.entity_uid::text AS entity_uid, e.matter_id, e.kind, e.name, e.normalized_name, e.roles, e.aliases, "
         "e.contact, e.identifiers, e.notes, e.status, e.standing, e.merged_into_id, e.origin, e.method, "
         "e.document_id, e.page_number, e.quote, e.created_at, e.updated_at, cu.full_name AS created_by")
_FROM = "FROM matter_entities e LEFT JOIN app_users cu ON cu.id = e.created_by_user_id"


def normalise(name: str) -> str:
    """The comparable form of a name: honorifics, parentage and punctuation set aside."""
    text = " ".join(str(name or "").split())
    text = _RELATION.sub("", _HONORIFICS.sub("", text))
    return re.sub(r"[^a-z0-9 ]+", "", text.casefold()).strip()


def _similar(a: str, b: str) -> bool:
    """Likely the same, not certainly: a shared surname with a shared initial, or most words shared."""
    wa, wb = a.split(), b.split()
    if not wa or not wb or a == b:
        return False
    shared = set(wa) & set(wb)
    if len(shared) >= max(1, min(len(wa), len(wb)) - 0) and len(shared) >= 2:
        return True
    return wa[-1] == wb[-1] and wa[0][0] == wb[0][0] and len(wa[-1]) > 2


def _matter(matter_uid: str, verb: str, who: Principal | None = None) -> tuple[Resource, Principal]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require(f"section.{verb}", res.section(matter, SECTION), who=p, not_found=verb == "view")
    if verb != "view" and (matter.state or {}).get("retention_state", "active") != "active":
        raise ContextError("matter_not_active", "This matter is scheduled for deletion. Restore it to change it.")
    return matter, p


def _view(row: dict, docs: dict[int, dict]) -> dict[str, Any]:
    if row.get("document_id") is not None:
        doc = docs.get(int(row["document_id"]), {})
        source = {"kind": "document", "document_uid": doc.get("document_uid"), "title": doc.get("title"),
                  "page": row.get("page_number"), "quote": row.get("quote")}
    else:
        source = {"kind": "removed" if row["origin"] in ("document", "order") else row["origin"]}
    return to_jsonable({
        "entity_uid": row["entity_uid"], "kind": row["kind"], "name": row["name"],
        "roles": list(row.get("roles") or []), "aliases": list(row.get("aliases") or []),
        "contact": row.get("contact") or {}, "identifiers": row.get("identifiers") or {}, "notes": row.get("notes"),
        "status": row["status"], "status_label": STATUS_LABELS[row["status"]], "standing": row["standing"],
        "method": row["method"], "source": source, "created_at": row.get("created_at"),
        "created_by": row.get("created_by"), "updated_at": row.get("updated_at"),
    })


def _visible(rows: list[dict], matter: Resource, who: Principal) -> tuple[list[dict], dict[int, dict]]:
    ids = sorted({int(r["document_id"]) for r in rows if r.get("document_id") is not None})
    docs = cs_scope.visible_documents(matter, who, ids) if ids else {}
    return [r for r in rows if r.get("document_id") is None or int(r["document_id"]) in docs], docs


def _all(matter: Resource, who: Principal, standing: str = "current") -> tuple[list[dict], dict[int, dict]]:
    where, params = "e.matter_id = %s", [matter.id]
    if standing != "all":
        where += " AND e.standing = %s"
        params.append(standing)
    return _visible(fetch_all(f"SELECT {_COLS} {_FROM} WHERE {where} ORDER BY e.normalized_name, e.id", params),
                    matter, who)


def _duplicates(row: dict, rows: list[dict]) -> list[dict[str, Any]]:
    return [{"entity_uid": o["entity_uid"], "name": o["name"], "roles": list(o.get("roles") or [])}
            for o in rows if o["id"] != row["id"] and o["kind"] == row["kind"]
            and _similar(row["normalized_name"], o["normalized_name"])]


def listing(matter_uid: str, *, role: str | None = None, kind: str | None = None, q: str | None = None,
            standing: str = "current", limit: int = 100, offset: int = 0, who: Principal | None = None
            ) -> dict[str, Any]:
    matter, p = _matter(matter_uid, "view", who)
    rows, docs = _all(matter, p, standing)
    current = rows if standing == "current" else _all(matter, p)[0]
    if role:
        rows = [r for r in rows if role in (r.get("roles") or [])]
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    if q and q.strip():
        needle = normalise(q) or q.strip().casefold()
        rows = [r for r in rows if needle in r["normalized_name"]
                or any(needle in normalise(a) for a in (r.get("aliases") or []))]
    page = rows[offset:offset + limit]
    # Counted over every visible row, not the page, so the overview can say
    # how many people read from the papers are still unchecked without a
    # second query of its own.
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    out = []
    for r in page:
        view = _view(r, docs)
        view["possible_duplicates"] = _duplicates(r, current) if r["standing"] == "current" else []
        out.append(view)
    return {"results": out, "total": len(rows), "has_more": offset + len(page) < len(rows),
            "by_status": by_status,
            "may_edit": guard.check("section.edit", res.section(matter, SECTION), who=p).allowed}


def _load(matter: Resource, entity_uid: str, who: Principal) -> tuple[dict, dict[int, dict]]:
    row = fetch_one(f"SELECT {_COLS} {_FROM} WHERE e.entity_uid::text = %s AND e.matter_id = %s",
                    [str(entity_uid), matter.id])
    rows, docs = _visible([row] if row else [], matter, who)
    if not rows:
        raise ContextError("not_found", "That person is not on this matter.", status=404)
    return rows[0], docs


def get(matter_uid: str, entity_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    from Backend.casespace import links

    matter, p = _matter(matter_uid, "view", who)
    row, docs = _load(matter, entity_uid, p)
    view = _view(row, docs)
    view["possible_duplicates"] = _duplicates(row, _all(matter, p)[0]) if row["standing"] == "current" else []
    view["links"] = links.of(matter, p, "entity", row["entity_uid"])
    merged = fetch_all("SELECT entity_uid::text AS entity_uid, name FROM matter_entities WHERE merged_into_id = %s",
                       [row["id"]])
    view["merged_from"] = to_jsonable(merged)
    return view


def _check(kind: str | None, roles: list[str] | None) -> None:
    if kind is not None and kind not in KINDS:
        raise FieldError("Unknown kind of entity.")
    bad = [r for r in (roles or []) if r not in ROLES]
    if bad:
        raise FieldError(f"Unknown role '{bad[0]}'.")


def _audit(cur, p: Principal | None, matter: Resource, action: str, entity_uid: str, metadata: dict | None = None):
    authz_audit.change(cur, p, EVENT, organization_id=matter.org_id, resource_type="matter", resource_id=matter.uid,
                       action=f"entity.{action}", matter_id=matter.id, feature="matter",
                       metadata={"entity_uid": entity_uid, **(metadata or {})})


def ensure(cur, matter: Resource, name: str, role: str | None = None, *, kind: str = "person",
           status: str = "suggested", origin: str = "document", method: str = "model",
           document_id: int | None = None, page_number: int | None = None, quote: str | None = None,
           actor: Principal | None = None) -> tuple[dict | None, str]:
    """Madhav met a name. Add the role and the spelling to the row that is
    exactly this name, or make a new row marked as suggested.

    Returns (row, outcome): `matched`, `created`, or `skipped` (no usable name,
    or a lawyer rejected exactly this row before).
    """
    display = " ".join(str(name or "").split())
    norm = normalise(display)
    if len(norm) < 3 or (role is not None and role not in ROLES) or kind not in KINDS:
        return None, "skipped"
    cur.execute("SELECT id, entity_uid::text AS entity_uid, name, normalized_name, roles, aliases, standing, "
                "merged_into_id FROM matter_entities WHERE matter_id = %s", [matter.id])
    rows = [dict(r) for r in cur.fetchall()]
    same = [r for r in rows if r["normalized_name"] == norm or norm in {normalise(a) for a in (r["aliases"] or [])}]
    if any(r["standing"] == "rejected" for r in same):
        return None, "skipped"
    target = next((r for r in same if r["standing"] == "current"), None)
    if target is None and same:
        merged = next((r for r in same if r["standing"] == "merged" and r["merged_into_id"]), None)
        target = next((r for r in rows if merged and r["id"] == merged["merged_into_id"]), None)
    if target is not None:
        roles = list(dict.fromkeys([*(target["roles"] or []), *([role] if role else [])]))
        aliases = list(target["aliases"] or [])
        if display != target["name"] and display not in aliases:
            aliases.append(display)
        if roles != list(target["roles"] or []) or aliases != list(target["aliases"] or []):
            cur.execute("UPDATE matter_entities SET roles = %s, aliases = %s, updated_at = NOW() WHERE id = %s",
                        [roles, aliases, target["id"]])
        return target, "matched"
    cur.execute(
        "INSERT INTO matter_entities (organization_id, matter_id, kind, name, normalized_name, roles, status, origin, "
        "method, document_id, page_number, quote, created_by_user_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING id, entity_uid::text AS entity_uid, name",
        [matter.org_id, matter.id, kind, display[:300], norm, [role] if role else [], status, origin, method,
         document_id, page_number, (quote or None) and quote[:2000], actor.user_id if actor is not None else None])
    row = dict(cur.fetchone())
    _audit(cur, actor, matter, "create", row["entity_uid"], {"origin": origin, "status": status})
    return row, "created"


def create(matter_uid: str, name: str, *, kind: str = "person", roles: list[str] | None = None,
           aliases: list[str] | None = None, contact: dict | None = None, identifiers: dict | None = None,
           notes: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    matter, p = _matter(matter_uid, "edit", who)
    _check(kind, roles)
    display = " ".join(str(name or "").split())
    if len(normalise(display)) < 2:
        raise FieldError("A person or entity needs a name.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_entities (organization_id, matter_id, kind, name, normalized_name, roles, aliases, "
            "contact, identifiers, notes, status, origin, method, created_by_user_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'user_provided', 'user', 'user', %s) "
            "RETURNING entity_uid::text AS entity_uid",
            [matter.org_id, matter.id, kind, display[:300], normalise(display), list(dict.fromkeys(roles or [])),
             [" ".join(str(a).split())[:300] for a in (aliases or []) if str(a).strip()][:20],
             as_jsonb(contact or {}), as_jsonb(identifiers or {}), (notes or None) and notes[:8000], p.user_id])
        uid = cur.fetchone()["entity_uid"]
        _audit(cur, p, matter, "create", uid, {"origin": "user"})
    return get(matter_uid, uid, who=p)


def update(matter_uid: str, entity_uid: str, patch: dict[str, Any], *, who: Principal | None = None
           ) -> dict[str, Any]:
    matter, p = _matter(matter_uid, "edit", who)
    row, _docs = _load(matter, entity_uid, p)
    unknown = sorted(set(patch) - {"name", "kind", "roles", "aliases", "contact", "identifiers", "notes"})
    if unknown:
        raise FieldError(f"'{unknown[0]}' cannot be changed.")
    _check(patch.get("kind"), patch.get("roles"))
    sets, params = [], []
    if patch.get("name") is not None:
        display = " ".join(str(patch["name"]).split())
        if len(normalise(display)) < 2:
            raise FieldError("A person or entity needs a name.")
        sets += ["name = %s", "normalized_name = %s"]
        params += [display[:300], normalise(display)]
        if display != row["name"] and row["name"] not in (patch.get("aliases") or row.get("aliases") or []):
            # The old spelling is still how some paper writes it.
            patch = {**patch, "aliases": [*(patch.get("aliases") or row.get("aliases") or []), row["name"]]}
    for column in ("kind", "notes"):
        if column in patch and patch[column] is not None:
            sets.append(f"{column} = %s")
            params.append(patch[column])
    for column in ("roles", "aliases"):
        if patch.get(column) is not None:
            sets.append(f"{column} = %s")
            params.append(list(dict.fromkeys(" ".join(str(v).split())[:300] for v in patch[column] if str(v).strip())))
    for column in ("contact", "identifiers"):
        if patch.get(column) is not None:
            sets.append(f"{column} = %s")
            params.append(as_jsonb(patch[column]))
    if sets:
        with db_cursor(commit=True) as cur:
            cur.execute(f"UPDATE matter_entities SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s",
                        [*params, row["id"]])
            _audit(cur, p, matter, "update", row["entity_uid"], {"changed": sorted(patch)})
    return get(matter_uid, entity_uid, who=p)


def _set(matter_uid: str, entity_uid: str, action: str, sql: str, params: list, who: Principal | None):
    matter, p = _matter(matter_uid, "edit", who)
    row, _docs = _load(matter, entity_uid, p)
    with db_cursor(commit=True) as cur:
        cur.execute(f"UPDATE matter_entities SET {sql}, updated_at = NOW() WHERE id = %s", [*params, row["id"]])
        _audit(cur, p, matter, action, row["entity_uid"])
    return get(matter_uid, entity_uid, who=p)


def confirm(matter_uid: str, entity_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    return _set(matter_uid, entity_uid, "confirm", "status = 'user_confirmed', confirmed_by_user_id = %s",
                [p.user_id], who)


def reject(matter_uid: str, entity_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """This is not a person in the matter. The name is not suggested again."""
    return _set(matter_uid, entity_uid, "reject", "standing = 'rejected'", [], who)


def archive(matter_uid: str, entity_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    return _set(matter_uid, entity_uid, "archive", "standing = 'archived'", [], who)


def restore(matter_uid: str, entity_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    return _set(matter_uid, entity_uid, "restore", "standing = 'current', merged_into_id = NULL", [], who)


def merge(matter_uid: str, keep_uid: str, other_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """These two rows are one person. The second's roles, spellings and links
    move to the first; the second is kept, marked as merged, so it can be undone."""
    matter, p = _matter(matter_uid, "edit", who)
    keep, _d = _load(matter, keep_uid, p)
    other, _d = _load(matter, other_uid, p)
    if keep["id"] == other["id"]:
        raise FieldError("A row cannot be merged into itself.")
    if keep["standing"] != "current" or other["standing"] != "current":
        raise ContextError("not_current", "Only two current rows can be merged.")
    roles = list(dict.fromkeys([*(keep.get("roles") or []), *(other.get("roles") or [])]))
    aliases = list(dict.fromkeys([*(keep.get("aliases") or []), other["name"], *(other.get("aliases") or [])]))
    aliases = [a for a in aliases if a != keep["name"]]
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_entities SET roles = %s, aliases = %s, updated_at = NOW() WHERE id = %s",
                    [roles, aliases, keep["id"]])
        cur.execute("UPDATE matter_entities SET standing = 'merged', merged_into_id = %s, updated_at = NOW() "
                    "WHERE id = %s", [keep["id"], other["id"]])
        moved = 0
        for side in ("from", "to"):
            # A link the kept row already has is dropped rather than duplicated.
            cur.execute(
                f"UPDATE matter_links l SET {side}_uid = %s WHERE l.matter_id = %s AND l.{side}_type = 'entity' "
                f"AND l.{side}_uid = %s AND NOT EXISTS (SELECT 1 FROM matter_links x WHERE x.matter_id = l.matter_id "
                f"AND x.relation = l.relation AND x.{side}_type = 'entity' AND x.{side}_uid = %s "
                f"AND x.{'to' if side == 'from' else 'from'}_type = l.{'to' if side == 'from' else 'from'}_type "
                f"AND x.{'to' if side == 'from' else 'from'}_uid = l.{'to' if side == 'from' else 'from'}_uid) "
                f"RETURNING l.id", [keep["entity_uid"], matter.id, other["entity_uid"], keep["entity_uid"]])
            moved += len(cur.fetchall())
        _audit(cur, p, matter, "merge", keep["entity_uid"], {"merged": other["entity_uid"], "links_moved": moved})
    return get(matter_uid, keep_uid, who=p)


def unmerge(matter_uid: str, entity_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Undo a merge: the row is its own person again. Its name leaves the other
    row's spellings; links moved by the merge stay where they were moved to,
    and the answer says so."""
    matter, p = _matter(matter_uid, "edit", who)
    row = fetch_one(f"SELECT {_COLS} {_FROM} WHERE e.entity_uid::text = %s AND e.matter_id = %s",
                    [str(entity_uid), matter.id])
    if row is None or row["standing"] != "merged" or not row.get("merged_into_id"):
        raise ContextError("not_merged", "That row is not merged into another.")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_entities SET aliases = array_remove(aliases, %s), updated_at = NOW() WHERE id = %s",
                    [row["name"], row["merged_into_id"]])
        cur.execute("UPDATE matter_entities SET standing = 'current', merged_into_id = NULL, updated_at = NOW() "
                    "WHERE id = %s", [row["id"]])
        _audit(cur, p, matter, "unmerge", row["entity_uid"])
    out = get(matter_uid, entity_uid, who=p)
    out["note"] = "Links moved when the two were merged stay with the other row. Move back any that belong here."
    return out
