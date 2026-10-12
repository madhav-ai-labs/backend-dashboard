"""The context layer: what a matter says, and how each thing is known.

    context(matter_uid)                      the whole view, field by field
    set_value(matter_uid, key, value, ...)   the lawyer states the value
    add_value(matter_uid, key, value, ...)   another source's value, beside the others
    confirm / reject / mark_outdated(fact)   review one value
    resolve(matter_uid, key, action, ...)    settle a field whose sources disagree
    history(matter_uid, key)                 every value the field has had

A field has values, and a value is a claim from a source: "arrest date, 14 March
2026, read from the FIR, page 2". Several sources may say the same thing, which
is corroboration. When they say different things about a field that can only
have one value, that is a conflict, and it stays one — shown, with both sources
— until a lawyer settles it. Nothing here picks a winner.

Three things are never done:

* A value is never edited in place. Stating a new value writes a new row and
  marks the others outdated, so a field's history is its rows.
* A source is never dropped to make a field tidy. A conflict is closed by a
  lawyer choosing, keeping both with a reason, or dismissing it with one.
* A value read from a document is never shown to someone who may not read that
  document. A fact inherits the reach of its source (`scope.visible_documents`).

The five things the matter row already holds (title, court, case number,
client, description) are fields too. Their value lives on the row, where every
existing screen reads it, and each change to it — from here or from
`PATCH /workspaces/{uid}` — is recorded here as a row, so they have a source
and a history like everything else (`sync_columns`).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field as dc_field
from typing import Any, Iterable

from Backend.authz import audit as authz_audit, guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import fields, scope as cs_scope
from Backend.casespace.fields import Field, FieldError
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable

STATUSES: tuple[str, ...] = ("extracted", "suggested", "user_provided", "user_confirmed")
STANDINGS: tuple[str, ...] = ("current", "outdated", "rejected", "source_removed")
ORIGINS: tuple[str, ...] = ("document", "order", "hearing", "note", "draft", "research", "user", "import")

#: Which value speaks for a field when several current ones agree or are kept
#: side by side: what a lawyer confirmed, then what one typed, then what was read.
_RANK = {"user_confirmed": 3, "user_provided": 2, "extracted": 1, "suggested": 0}
#: How each status is named to a reader (CaseSpace specification, section 43).
STATUS_LABELS = {"user_confirmed": "User-confirmed", "user_provided": "User-provided",
                 "extracted": "Extracted", "suggested": "Suggested"}

SECTION = "facts"
EVENT = "MATTER_CONTEXT_CHANGED"

_COLS = ("f.id, f.fact_uid::text AS fact_uid, f.matter_id, f.field_key, f.label, f.value_type, f.value_text, "
         "f.value_norm, f.status, f.standing, f.origin, f.document_id, f.page_number, f.chunk_index, f.quote, "
         "f.source_type, f.source_uid, f.source_label, f.method, f.model_name, f.explanation, f.supersedes_id, "
         "f.created_by_user_id, f.confirmed_by_user_id, f.confirmed_at, f.standing_changed_at, f.created_at, "
         "cu.full_name AS created_by, fu.full_name AS confirmed_by")
_FROM = ("FROM matter_facts f LEFT JOIN app_users cu ON cu.id = f.created_by_user_id "
         "LEFT JOIN app_users fu ON fu.id = f.confirmed_by_user_id")


class ContextError(Exception):
    """Something that cannot be done to the context as it stands. Answers 409."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class Candidate:
    """A value about to be recorded, with where it came from."""

    field_key: str
    value: Any
    status: str = "user_provided"
    origin: str = "user"
    method: str = "user"
    label: str | None = None
    value_type: str | None = None
    document_id: int | None = None
    page_number: int | None = None
    chunk_index: int | None = None
    quote: str | None = None
    source_type: str | None = None
    source_uid: str | None = None
    source_label: str | None = None
    model_name: str | None = None
    job_id: int | None = None
    explanation: str | None = None
    extra: dict[str, Any] = dc_field(default_factory=dict)

    def checked(self) -> "Candidate":
        if self.status not in STATUSES:
            raise FieldError(f"Unknown status '{self.status}'.")
        if self.origin not in ORIGINS:
            raise FieldError(f"Unknown origin '{self.origin}'.")
        if self.method not in ("user", "rule", "model"):
            raise FieldError(f"Unknown method '{self.method}'.")
        return self


_installed = False


def available() -> bool:
    """Whether this deployment has the CaseSpace tables (`schema/casespace.sql`).
    Asked by the matter routes, which must keep working without them. The
    whole file or nothing: its first table and its last are both checked, so a
    deployment that applied an earlier version of the file is told CaseSpace is
    not set up, rather than failing halfway through reading a document."""
    global _installed
    if not _installed:
        from Backend.db import table_exists

        _installed = table_exists("matter_facts") and table_exists("matter_links")
    return _installed


def values_hash(norms: Iterable[str]) -> str:
    return hashlib.sha256("\x1f".join(sorted(set(norms))).encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------

def _matter(matter_uid: str, verb: str, who: Principal | None = None) -> tuple[Resource, Principal]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require(f"section.{verb}", res.section(matter, SECTION), who=p)
    return matter, p


def _writable(matter: Resource) -> None:
    if (matter.state or {}).get("retention_state", "active") != "active":
        raise ContextError("matter_not_active", "This matter is scheduled for deletion. Restore it to change it.")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _visible(rows: list[dict], matter: Resource, who: Principal) -> tuple[list[dict], dict[int, dict]]:
    """Drop the rows read from a document this person may not read."""
    ids = sorted({int(r["document_id"]) for r in rows if r.get("document_id") is not None})
    docs = cs_scope.visible_documents(matter, who, ids) if ids else {}
    return [r for r in rows if r.get("document_id") is None or int(r["document_id"]) in docs], docs


def _source(row: dict, docs: dict[int, dict]) -> dict[str, Any]:
    if row.get("document_id") is not None:
        doc = docs.get(int(row["document_id"]), {})
        return {"kind": "document", "document_uid": doc.get("document_uid"), "title": doc.get("title"),
                "document_type": doc.get("document_type"), "page": row.get("page_number"),
                "quote": row.get("quote")}
    if row.get("source_type"):
        return {"kind": row["source_type"], "uid": row.get("source_uid"), "label": row.get("source_label"),
                "quote": row.get("quote")}
    if row["standing"] == "source_removed" or row["origin"] in ("document", "order"):
        # Read from a document that has since been deleted (`casespace/retention.py`).
        return {"kind": "removed", "label": row.get("source_label")}
    if row.get("source_label"):
        return {"kind": row["origin"], "label": row.get("source_label")}
    return {"kind": row["origin"]}


def _value_view(row: dict, docs: dict[int, dict]) -> dict[str, Any]:
    source = _source(row, docs)
    return to_jsonable({
        "fact_uid": row.get("fact_uid"),
        "value": row["value_text"],
        "parsed": fields.parsed(row["value_type"], row["value_norm"]),
        "normalised": row["value_norm"] if fields.parsed(row["value_type"], row["value_norm"])
        and row["value_type"] != "text" else None,
        "status": row["status"], "status_label": STATUS_LABELS[row["status"]],
        "standing": row["standing"], "origin": row["origin"], "method": row["method"],
        "source": source,
        # A value with a document, a hearing or an order behind it. One typed
        # from memory is not source-backed, however sure the lawyer is.
        "source_backed": source["kind"] in ("document", "order", "hearing"),
        "explanation": row.get("explanation"),
        "created_at": row.get("created_at"), "created_by": row.get("created_by"),
        "confirmed_at": row.get("confirmed_at"), "confirmed_by": row.get("confirmed_by"),
    })


def _when(row: dict) -> tuple[float, int]:
    at = row.get("created_at")
    return (at.timestamp() if at is not None else 0.0, row.get("id") or 0)


def _best(rows: list[dict]) -> dict:
    return max(rows, key=lambda r: (_RANK[r["status"]], *_when(r)))


def _matter_columns(matter: Resource) -> dict[str, Any]:
    row = fetch_one(f"SELECT {', '.join(sorted(set(fields.COLUMNS.values())))}, created_at, created_by_user_id "
                    "FROM workspace_matters WHERE id = %s AND organization_id = %s", [matter.id, matter.org_id])
    return dict(row) if row else {}


def _column_row(f: Field, value: str, matter_row: dict) -> dict:
    """The matter row's own value, as a value of the field it holds."""
    text, norm = fields.normalise(f.type, value)
    return {"id": 0, "fact_uid": None, "field_key": f.key, "label": f.label, "value_type": f.type,
            "value_text": text, "value_norm": norm, "status": "user_provided", "standing": "current",
            "origin": "user", "method": "user", "document_id": None, "page_number": None, "quote": None,
            "source_type": None, "source_uid": None, "source_label": "Entered on the matter",
            "explanation": None, "created_at": matter_row.get("created_at"), "created_by": None,
            "confirmed_at": None, "confirmed_by": None}


def _resolutions(matter_id: int) -> dict[tuple[str, str], dict]:
    rows = fetch_all(
        "SELECT r.field_key, r.values_hash, r.resolution, r.explanation, r.resolved_at, u.full_name AS resolved_by "
        "FROM matter_fact_resolutions r LEFT JOIN app_users u ON u.id = r.resolved_by_user_id "
        "WHERE r.matter_id = %s", [matter_id])
    return {(r["field_key"], r["values_hash"]): r for r in rows}


def _field_view(f: Field, rows: list[dict], docs: dict[int, dict], resolutions: dict, history: int) -> dict:
    distinct = {r["value_norm"] for r in rows}
    conflict = None
    state = "known" if rows else "unknown"
    if not f.many and len(distinct) > 1:
        settled = resolutions.get((f.key, values_hash(distinct)))
        if settled is None:
            state = "conflicting"
            conflict = {"open": True, "values": len(distinct)}
        else:
            conflict = to_jsonable({"open": False, "resolution": settled["resolution"],
                                    "explanation": settled.get("explanation"),
                                    "resolved_at": settled.get("resolved_at"),
                                    "resolved_by": settled.get("resolved_by")})
    by_value: dict[str, list[dict]] = {}
    for r in rows:
        by_value.setdefault(r["value_norm"], []).append(r)
    spoken = sorted((_best(group) for group in by_value.values()),
                    key=lambda r: (_RANK[r["status"]], *_when(r)), reverse=True)
    # The value the matter gives for this field. None while its sources
    # disagree: nothing downstream may quietly use one of them.
    value = None
    if state != "conflicting" and spoken:
        value = [_value_view(r, docs) for r in spoken] if f.many else _value_view(spoken[0], docs)
    ordered = sorted(rows, key=_when, reverse=True)
    return {
        "key": f.key, "label": f.label, "group": f.group, "type": f.type, "many": f.many,
        "on_matter_record": f.column is not None, "affects": list(f.affects),
        "state": state, "value": value,
        "values": [_value_view(r, docs) for r in ordered],
        # How many sources say each distinct value: corroboration, at a glance.
        "agreement": [{"value": _best(g)["value_text"], "sources": len(g)} for g in by_value.values()],
        "conflict": conflict, "history": history,
        "updated_at": to_jsonable(ordered[0]["created_at"]) if ordered else None,
        "updated_by": ordered[0].get("created_by") if ordered else None,
    }


def _current(matter: Resource, who: Principal, keys: list[str] | None = None) -> tuple[dict[str, list[dict]], dict]:
    """Current rows by field, as this person may see them, with the matter
    row's own values folded in."""
    params: list[Any] = [matter.id]
    where = "f.matter_id = %s AND f.standing = 'current'"
    if keys is not None:
        where += " AND f.field_key = ANY(%s)"
        params.append(keys)
    rows, docs = _visible(fetch_all(f"SELECT {_COLS} {_FROM} WHERE {where} ORDER BY f.id", params), matter, who)
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["field_key"], []).append(r)
    matter_row = _matter_columns(matter)
    for key, column in fields.COLUMNS.items():
        if keys is not None and key not in keys:
            continue
        raw = matter_row.get(column)
        if raw in (None, ""):
            continue
        f = fields.REGISTRY[key]
        try:
            virtual = _column_row(f, raw, matter_row)
        except FieldError:
            continue
        # Shown as its own source only when no recorded row already says it.
        if not any(r["value_norm"] == virtual["value_norm"] for r in grouped.get(key, [])):
            grouped.setdefault(key, []).append(virtual)
    return grouped, docs


def _field_for(key: str, rows: list[dict]) -> Field:
    if key in fields.REGISTRY:
        return fields.REGISTRY[key]
    sample = rows[0] if rows else {}
    return fields.get(key, label=sample.get("label"), value_type=sample.get("value_type"))


def context(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Everything recorded about the matter, grouped as a screen shows it."""
    matter, p = _matter(matter_uid, "view", who)
    grouped, docs = _current(matter, p)
    resolutions = _resolutions(int(matter.id))
    past = {r["field_key"]: int(r["n"]) for r in fetch_all(
        "SELECT field_key, count(*) AS n FROM matter_facts WHERE matter_id = %s AND standing <> 'current' "
        "GROUP BY field_key", [matter.id])}
    views = {key: _field_view(_field_for(key, rows), rows, docs, resolutions, past.get(key, 0))
             for key, rows in grouped.items()}
    groups = []
    for group, label in fields.GROUPS:
        known = [f.key for f in fields.REGISTRY.values() if f.group == group]
        keys = [k for k in known if k in views] if group != "custom" else sorted(
            k for k in views if k.startswith(fields.CUSTOM_PREFIX))
        if keys:
            groups.append({"group": group, "label": label, "fields": [views[k] for k in keys]})
    conflicts = [v["key"] for v in views.values() if v["state"] == "conflicting"]
    unconfirmed = sum(1 for v in views.values() for x in v["values"]
                      if x["status"] in ("extracted", "suggested"))
    return {
        "matter_uid": matter.uid,
        "groups": groups,
        "counts": {"fields": len(views), "conflicting": len(conflicts), "unconfirmed": unconfirmed},
        "conflicting": conflicts,
        # Registry fields with nothing recorded: what is simply not known yet.
        "unknown": [f.key for f in fields.REGISTRY.values() if f.key not in views],
        "may_edit": guard.check("section.edit", res.section(matter, SECTION), who=p).allowed,
    }


def field_view(matter_uid: str, field_key: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = _matter(matter_uid, "view", who)
    return _one(matter, p, field_key)


def _one(matter: Resource, p: Principal, field_key: str) -> dict[str, Any]:
    grouped, docs = _current(matter, p, [field_key])
    rows = grouped.get(field_key, [])
    past = fetch_one("SELECT count(*) AS n FROM matter_facts WHERE matter_id = %s AND field_key = %s "
                     "AND standing <> 'current'", [matter.id, field_key])
    return _field_view(_field_for(field_key, rows), rows, docs, _resolutions(int(matter.id)),
                       int((past or {}).get("n") or 0))


def history(matter_uid: str, field_key: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Every value the field has had, newest first, and how conflicts were settled."""
    matter, p = _matter(matter_uid, "view", who)
    rows, docs = _visible(fetch_all(
        f"SELECT {_COLS} {_FROM} WHERE f.matter_id = %s AND f.field_key = %s ORDER BY f.id DESC",
        [matter.id, field_key]), matter, p)
    f = _field_for(field_key, rows)
    settled = fetch_all(
        "SELECT r.resolution, r.explanation, r.resolved_at, u.full_name AS resolved_by "
        "FROM matter_fact_resolutions r LEFT JOIN app_users u ON u.id = r.resolved_by_user_id "
        "WHERE r.matter_id = %s AND r.field_key = %s ORDER BY r.id DESC", [matter.id, field_key])
    return {"key": f.key, "label": f.label, "values": [_value_view(r, docs) for r in rows],
            "resolutions": to_jsonable(settled)}


def read_by_rule(matter_id: int, document_id: int) -> set[str]:
    """The fields a fixed pattern already read from this document. The model's
    reading of the same document leaves those to the rule."""
    return {r["field_key"] for r in fetch_all(
        "SELECT DISTINCT field_key FROM matter_facts WHERE matter_id = %s AND document_id = %s AND method = 'rule'",
        [matter_id, document_id])}


def for_task(scope) -> tuple[list[dict[str, Any]], list[str]]:
    """What a context pack may be given: (the settled values, the fields left
    out because their sources disagree). Read as the scope's own person."""
    grouped, docs = _current(scope.matter, scope.principal)
    resolutions = _resolutions(scope.matter_id)
    out, conflicting = [], []
    for key, rows in grouped.items():
        view = _field_view(_field_for(key, rows), rows, docs, resolutions, 0)
        if view["state"] == "conflicting":
            conflicting.append(key)
            continue
        for value in (view["value"] if isinstance(view["value"], list) else [view["value"]]):
            source = value["source"]
            where = (f"{source.get('title') or 'document'}" + (f", page {source['page']}" if source.get("page") else "")
                     if source["kind"] == "document" else source.get("label"))
            out.append({"field_key": key, "name": view["label"], "value": value["value"],
                        "status": value["status_label"], "source": where, "fact_uid": value["fact_uid"]})
    return out, conflicting


# ---------------------------------------------------------------------------
# Writing — everything below runs on the caller's cursor, in one transaction
# ---------------------------------------------------------------------------

def _lock(cur, matter: Resource) -> None:
    """Serialise changes to one matter's context, so two people settling the
    same field cannot both believe they went first."""
    cur.execute("SELECT id FROM workspace_matters WHERE id = %s AND organization_id = %s FOR UPDATE",
                [matter.id, matter.org_id])
    if cur.fetchone() is None:
        raise ContextError("not_found", "That matter no longer exists.", status=404)


def _current_rows(cur, matter_id: int, field_key: str) -> list[dict]:
    cur.execute("SELECT id, fact_uid::text AS fact_uid, value_text, value_norm, status, standing, origin, "
                "document_id, page_number, source_type, source_uid, created_at FROM matter_facts "
                "WHERE matter_id = %s AND field_key = %s AND standing = 'current' ORDER BY id",
                [matter_id, field_key])
    return [dict(r) for r in cur.fetchall()]


def _insert(cur, matter: Resource, f: Field, cand: Candidate, text: str, norm: str, *, actor_id: int | None,
            supersedes: int | None = None, standing: str = "current") -> dict:
    confirmed = cand.status == "user_confirmed"
    cur.execute(
        """
        INSERT INTO matter_facts (organization_id, matter_id, field_key, label, value_type, value_text, value_norm,
                                  status, standing, origin, document_id, page_number, chunk_index, quote,
                                  source_type, source_uid, source_label, method, model_name, job_id, explanation,
                                  supersedes_id, created_by_user_id, confirmed_by_user_id, confirmed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                CASE WHEN %s THEN NOW() END)
        RETURNING id, fact_uid::text AS fact_uid, value_text, value_norm, status, standing
        """,
        [matter.org_id, matter.id, f.key, f.label, f.type, text, norm, cand.status, standing, cand.origin,
         cand.document_id, cand.page_number, cand.chunk_index, (cand.quote or None) and cand.quote[:2000],
         cand.source_type, cand.source_uid, (cand.source_label or None) and cand.source_label[:300],
         cand.method, cand.model_name, cand.job_id, (cand.explanation or None) and cand.explanation[:2000],
         supersedes, actor_id, actor_id if confirmed else None, confirmed],
    )
    return dict(cur.fetchone())


def _retire(cur, ids: list[int], standing: str, *, actor_id: int | None, explanation: str | None = None) -> None:
    if not ids:
        return
    cur.execute(
        "UPDATE matter_facts SET standing = %s, standing_changed_by = %s, standing_changed_at = NOW(), "
        "explanation = COALESCE(%s, explanation) WHERE id = ANY(%s)",
        [standing, actor_id, (explanation or None) and explanation[:2000], ids])


def _write_column(cur, matter: Resource, f: Field, value: str | None) -> None:
    if f.column is None:
        return
    cur.execute(f"UPDATE workspace_matters SET {f.column} = %s, updated_at = NOW() "
                "WHERE id = %s AND organization_id = %s", [value, matter.id, matter.org_id])


def _audit(cur, p: Principal | None, matter: Resource, action: str, f: Field, *, previous: Any = None,
           new: Any = None, metadata: dict | None = None) -> None:
    """Which field changed, and which rows — never the values, which live (and
    are removed) with the rows themselves."""
    authz_audit.change(cur, p, EVENT, organization_id=matter.org_id, resource_type="matter",
                       resource_id=matter.uid, action=action, matter_id=matter.id, feature="matter",
                       previous=previous, new=new,
                       metadata={"field_key": f.key, "label": f.label, **(metadata or {})})


#: What else must be true once a field's value has been stated: field key ->
#: functions run on the same cursor. How a stated next-hearing date becomes a
#: hearing on that date (`casespace/hearings.py`) without this module knowing
#: what a hearing is.
_AFTER_APPLY: dict[str, list] = {}


def after_apply(field_key: str, fn) -> None:
    """Run `fn(cur, matter, row, actor)` whenever `field_key` is given a value:
    stated by a lawyer, or given by a source when the field had none. `row` is
    the value's row, with the `candidate` it came from."""
    hooks = _AFTER_APPLY.setdefault(field_key, [])
    if fn not in hooks:
        hooks.append(fn)


def apply_value(cur, matter: Resource, cand: Candidate, *, actor: Principal | None, action: str = "context.set"
                ) -> dict:
    """State the value of a field: this is what the matter says now.

    A value that is already recorded is confirmed rather than repeated. Every
    other current value that differs is marked outdated — and, for a field that
    holds several values at once, left alone: stating one more accused does not
    retire the others. Returns the row that now speaks for the field.
    """
    cand = cand.checked()
    f = fields.get(cand.field_key, label=cand.label, value_type=cand.value_type)
    text, norm = fields.normalise(f.type, cand.value)
    actor_id = actor.user_id if actor is not None else None
    existing = _current_rows(cur, int(matter.id), f.key)
    same = [r for r in existing if r["value_norm"] == norm]
    others = [] if f.many else [r for r in existing if r["value_norm"] != norm]
    had_conflict = not f.many and len({r["value_norm"] for r in existing}) > 1

    confirmed_same = next((r for r in same if r["status"] == "user_confirmed"), None)
    if confirmed_same is not None and cand.status != "user_confirmed":
        row = confirmed_same
    elif same and cand.status == "user_confirmed" and cand.origin == "user" and cand.document_id is None:
        # The lawyer agrees with what a source already says: confirm that row,
        # so the value keeps its source.
        row = _best(same)
        cur.execute("UPDATE matter_facts SET status = 'user_confirmed', confirmed_by_user_id = %s, "
                    "confirmed_at = NOW(), explanation = COALESCE(%s, explanation) WHERE id = %s "
                    "RETURNING id, fact_uid::text AS fact_uid, value_text, value_norm, status, standing",
                    [actor_id, (cand.explanation or None) and cand.explanation[:2000], row["id"]])
        row = dict(cur.fetchone())
    else:
        previous = _best(existing) if existing else None
        row = _insert(cur, matter, f, cand, text, norm, actor_id=actor_id,
                      supersedes=previous["id"] if previous and previous["value_norm"] != norm else None)
    _retire(cur, [r["id"] for r in others], "outdated", actor_id=actor_id)
    _write_column(cur, matter, f, text)
    if had_conflict or others:
        norms = {r["value_norm"] for r in existing} | {norm}
        cur.execute(
            "INSERT INTO matter_fact_resolutions (organization_id, matter_id, field_key, values_hash, resolution, "
            "chosen_fact_id, explanation, resolved_by_user_id) VALUES (%s, %s, %s, %s, 'chose', %s, %s, %s) "
            "ON CONFLICT (matter_id, field_key, values_hash) DO UPDATE SET resolution = 'chose', "
            "chosen_fact_id = EXCLUDED.chosen_fact_id, explanation = EXCLUDED.explanation, "
            "resolved_by_user_id = EXCLUDED.resolved_by_user_id, resolved_at = NOW()",
            [matter.org_id, matter.id, f.key, values_hash(norms), row["id"], cand.explanation, actor_id])
    _audit(cur, actor, matter, action, f,
           previous={"fact_uids": [r["fact_uid"] for r in others]} if others else None,
           new={"fact_uid": row["fact_uid"], "status": row["status"]},
           metadata={"origin": cand.origin, "replaced": len(others), "settled_conflict": had_conflict})
    for hook in _AFTER_APPLY.get(f.key, ()):
        hook(cur, matter, {**row, "candidate": cand}, actor)
    return row


def record_claim(cur, matter: Resource, cand: Candidate, *, actor: Principal | None,
                 standing: str = "current") -> tuple[dict | None, str]:
    """Record what a source says, beside whatever is already there.

    Returns (row, outcome): `duplicate` (this source already says this; nothing
    written), `new`, `corroborates` (another source for a value already held)
    or `conflicts` (a different value for a field that has one).
    """
    cand = cand.checked()
    f = fields.get(cand.field_key, label=cand.label, value_type=cand.value_type)
    text, norm = fields.normalise(f.type, cand.value)
    cur.execute("SELECT id, value_norm, standing, document_id, page_number, source_type, source_uid, origin "
                "FROM matter_facts WHERE matter_id = %s AND field_key = %s", [matter.id, f.key])
    every = [dict(r) for r in cur.fetchall()]
    for r in every:
        same_source = (r["document_id"] == cand.document_id and r["source_type"] == cand.source_type
                       and r["source_uid"] == cand.source_uid and r["origin"] == cand.origin
                       and (cand.document_id is None or r["page_number"] == cand.page_number))
        if r["value_norm"] == norm and same_source:
            return None, "duplicate"
    existing = [r for r in every if r["standing"] == "current"]
    if not existing:
        outcome = "new"
    elif any(r["value_norm"] == norm for r in existing):
        outcome = "corroborates"
    else:
        outcome = "adds" if f.many else "conflicts"
    row = _insert(cur, matter, f, cand, text, norm, actor_id=actor.user_id if actor is not None else None,
                  standing=standing)
    if standing == "current":
        _audit(cur, actor, matter, "context.add", f, new={"fact_uid": row["fact_uid"], "status": row["status"]},
               metadata={"origin": cand.origin, "outcome": outcome})
        if outcome == "new":
            # The only value the field has: the matter says this now, on this
            # source's word. One that disagrees with another decides nothing.
            for hook in _AFTER_APPLY.get(f.key, ()):
                hook(cur, matter, {**row, "candidate": cand}, actor)
    return row, outcome


# ---------------------------------------------------------------------------
# Writing — the lawyer's own actions
# ---------------------------------------------------------------------------

def _user_candidate(field_key: str, value: Any, *, status: str, label: str | None, value_type: str | None,
                    explanation: str | None, source: dict | None, matter: Resource, who: Principal) -> Candidate:
    cand = Candidate(field_key=field_key, value=value, status=status, origin="user", method="user", label=label,
                     value_type=value_type, explanation=explanation)
    source = source or {}
    if source.get("document_uid"):
        # "As recorded in this document": the lawyer names the source. It must
        # be one of this matter's documents, and one they may read.
        doc = cs_scope.visible_document(matter, who, str(source["document_uid"]))
        if doc is None:
            raise FieldError("That document is not in this matter.")
        cand.origin = "order" if doc.get("document_type") in ("court_order", "judgment") else "document"
        cand.document_id = int(doc["id"])
        cand.page_number = int(source["page"]) if source.get("page") else None
        cand.quote = (source.get("quote") or None)
    elif source.get("label"):
        cand.origin = "note"
        cand.source_label = str(source["label"])
    return cand


def set_value(matter_uid: str, field_key: str, value: Any, *, explanation: str | None = None,
              source: dict | None = None, label: str | None = None, value_type: str | None = None,
              who: Principal | None = None) -> dict[str, Any]:
    """The lawyer states the value. It becomes what the matter says; values
    that differ are marked outdated and stay in the field's history."""
    matter, p = _matter(matter_uid, "edit", who)
    _writable(matter)
    cand = _user_candidate(field_key, value, status="user_confirmed", label=label, value_type=value_type,
                           explanation=explanation, source=source, matter=matter, who=p)
    with db_cursor(commit=True) as cur:
        _lock(cur, matter)
        apply_value(cur, matter, cand, actor=p)
    return _one(matter, p, fields.get(field_key, label=label, value_type=value_type).key)


def add_value(matter_uid: str, field_key: str, value: Any, *, explanation: str | None = None,
              source: dict | None = None, label: str | None = None, value_type: str | None = None,
              who: Principal | None = None) -> dict[str, Any]:
    """Another source's value, recorded beside the others. If it differs from
    what the field holds, the field is now conflicting, and says so."""
    matter, p = _matter(matter_uid, "edit", who)
    _writable(matter)
    cand = _user_candidate(field_key, value, status="user_provided", label=label, value_type=value_type,
                           explanation=explanation, source=source, matter=matter, who=p)
    with db_cursor(commit=True) as cur:
        _lock(cur, matter)
        row, outcome = record_claim(cur, matter, cand, actor=p)
        if row is None:
            raise ContextError("duplicate", "That value is already recorded from that source.")
    view = _one(matter, p, cand.field_key)
    view["outcome"] = outcome
    return view


def _fact(cur, matter: Resource, fact_uid: str) -> dict:
    cur.execute("SELECT id, fact_uid::text AS fact_uid, field_key, label, value_type, value_text, value_norm, "
                "status, standing, document_id FROM matter_facts WHERE fact_uid::text = %s AND matter_id = %s",
                [str(fact_uid), matter.id])
    row = cur.fetchone()
    if row is None:
        raise ContextError("not_found", "That value is not recorded on this matter.", status=404)
    return dict(row)


def _review(matter_uid: str, fact_uid: str, who: Principal | None):
    matter, p = _matter(matter_uid, "edit", who)
    _writable(matter)
    return matter, p


def confirm(matter_uid: str, fact_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """The lawyer has checked this value against its source and it is right.
    Says nothing about other values of the field: a conflict stays open."""
    matter, p = _review(matter_uid, fact_uid, who)
    with db_cursor(commit=True) as cur:
        _lock(cur, matter)
        row = _fact(cur, matter, fact_uid)
        if row["standing"] != "current":
            raise ContextError("not_current", "Only a current value can be confirmed.")
        if row["document_id"] is not None and cs_scope.visible_document(matter, p, id=int(row["document_id"])) is None:
            raise ContextError("not_found", "That value is not recorded on this matter.", status=404)
        f = fields.get(row["field_key"], label=row["label"], value_type=row["value_type"])
        if row["status"] != "user_confirmed":
            cur.execute("UPDATE matter_facts SET status = 'user_confirmed', confirmed_by_user_id = %s, "
                        "confirmed_at = NOW() WHERE id = %s", [p.user_id, row["id"]])
            _audit(cur, p, matter, "context.confirm", f, previous={"status": row["status"]},
                   new={"fact_uid": row["fact_uid"], "status": "user_confirmed"})
    return _one(matter, p, row["field_key"])


def _set_standing(matter_uid: str, fact_uid: str, standing: str, action: str, explanation: str | None,
                  who: Principal | None) -> dict[str, Any]:
    matter, p = _review(matter_uid, fact_uid, who)
    with db_cursor(commit=True) as cur:
        _lock(cur, matter)
        row = _fact(cur, matter, fact_uid)
        if row["standing"] != "current":
            raise ContextError("not_current", "That value is no longer current.")
        f = fields.get(row["field_key"], label=row["label"], value_type=row["value_type"])
        if f.column is not None:
            # The matter row would still say it. Removing it means changing it.
            remaining = [r for r in _current_rows(cur, int(matter.id), f.key) if r["id"] != row["id"]]
            cur.execute(f"SELECT {f.column} AS v FROM workspace_matters WHERE id = %s", [matter.id])
            held = (cur.fetchone() or {}).get("v")
            if held not in (None, "") and fields.normalise(f.type, held)[1] == row["value_norm"] \
                    and not any(r["value_norm"] == row["value_norm"] for r in remaining):
                raise ContextError("on_matter_record",
                                   f"This is the {f.label.lower()} the matter itself carries. "
                                   "Change it to something else rather than removing it.")
        _retire(cur, [row["id"]], standing, actor_id=p.user_id, explanation=explanation)
        _audit(cur, p, matter, action, f, previous={"fact_uid": row["fact_uid"], "standing": "current"},
               new={"standing": standing})
    return _one(matter, p, row["field_key"])


def reject(matter_uid: str, fact_uid: str, *, explanation: str | None = None,
           who: Principal | None = None) -> dict[str, Any]:
    """This value is wrong. It leaves the context and stays in the history, so
    the same reading is not offered again."""
    return _set_standing(matter_uid, fact_uid, "rejected", "context.reject", explanation, who)


def mark_outdated(matter_uid: str, fact_uid: str, *, explanation: str | None = None,
                  who: Principal | None = None) -> dict[str, Any]:
    """This value was right once and is not now."""
    return _set_standing(matter_uid, fact_uid, "outdated", "context.outdated", explanation, who)


RESOLUTIONS = {"choose": "chose", "keep_all": "kept_all", "dismiss": "dismissed"}


def resolve(matter_uid: str, field_key: str, action: str, *, fact_uid: str | None = None,
            explanation: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    """Settle a field whose sources disagree.

    `choose`: one value stands; the others are marked outdated. `keep_all`: each
    is true of its own source, and they stay side by side. `dismiss`: there is
    an explanation and it is not a conflict — which needs the explanation.
    """
    if action not in RESOLUTIONS:
        raise FieldError("A conflict is settled by 'choose', 'keep_all' or 'dismiss'.")
    matter, p = _matter(matter_uid, "edit", who)
    _writable(matter)
    explanation = (explanation or "").strip() or None
    if action == "dismiss" and not explanation:
        raise FieldError("Say why this is not a conflict. The explanation is kept with the field.")
    with db_cursor(commit=True) as cur:
        _lock(cur, matter)
        grouped, _docs = _current(matter, p, [field_key])
        rows = grouped.get(field_key, [])
        f = _field_for(field_key, rows)
        norms = {r["value_norm"] for r in rows}
        if f.many or len(norms) < 2:
            raise ContextError("no_conflict", "This field has no conflict to settle.")
        if action == "choose":
            chosen = next((r for r in rows if r.get("fact_uid") and r["fact_uid"] == str(fact_uid or "")), None)
            if chosen is None and fact_uid is None:
                raise FieldError("Say which value stands.")
            if chosen is None:
                raise ContextError("not_found", "That value is not one of this field's current values.", status=404)
            cur.execute("UPDATE matter_facts SET status = 'user_confirmed', confirmed_by_user_id = %s, "
                        "confirmed_at = NOW() WHERE id = %s", [p.user_id, chosen["id"]])
            losers = [r["id"] for r in rows if r.get("id") and r["value_norm"] != chosen["value_norm"]]
            _retire(cur, losers, "outdated", actor_id=p.user_id)
            _write_column(cur, matter, f, chosen["value_text"])
            chosen_id = chosen["id"]
        else:
            chosen_id = None
        cur.execute(
            "INSERT INTO matter_fact_resolutions (organization_id, matter_id, field_key, values_hash, resolution, "
            "chosen_fact_id, explanation, resolved_by_user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (matter_id, field_key, values_hash) DO UPDATE SET resolution = EXCLUDED.resolution, "
            "chosen_fact_id = EXCLUDED.chosen_fact_id, explanation = EXCLUDED.explanation, "
            "resolved_by_user_id = EXCLUDED.resolved_by_user_id, resolved_at = NOW()",
            [matter.org_id, matter.id, f.key, values_hash(norms), RESOLUTIONS[action], chosen_id, explanation,
             p.user_id])
        _audit(cur, p, matter, f"context.resolve.{action}", f,
               new={"resolution": RESOLUTIONS[action], "fact_uid": str(fact_uid) if fact_uid else None},
               metadata={"values": len(norms)})
    return _one(matter, p, field_key)


# ---------------------------------------------------------------------------
# The matter row's own fields
# ---------------------------------------------------------------------------

def sync_columns(cur, matter_id: int, organization_id: int, changed: dict[str, Any], *,
                 actor_id: int | None, created: bool = False) -> None:
    """Record a change to the matter row's own columns as values of their fields.

    Called by `workspaces/service.py`, on its cursor, whenever a matter is
    created or one of those columns is set — so a title or a court typed in the
    old form has a source and a history like a fact typed here. A value typed by
    a lawyer outranks one read from a document; differing current values are
    marked outdated, exactly as `set_value` would.
    """
    by_column = {column: key for key, column in fields.COLUMNS.items()}
    for column, value in changed.items():
        key = by_column.get(column)
        if key is None or value is None:
            continue
        f = fields.REGISTRY[key]
        cur.execute("SELECT id, value_norm FROM matter_facts WHERE matter_id = %s AND field_key = %s "
                    "AND standing = 'current'", [matter_id, key])
        existing = [dict(r) for r in cur.fetchall()]
        if not str(value).strip():
            _retire(cur, [r["id"] for r in existing], "outdated", actor_id=actor_id)
            continue
        text, norm = fields.normalise(f.type, value)
        if not any(r["value_norm"] == norm for r in existing):
            cur.execute(
                "INSERT INTO matter_facts (organization_id, matter_id, field_key, label, value_type, value_text, "
                "value_norm, status, standing, origin, method, source_label, created_by_user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'user_provided', 'current', 'user', 'user', %s, %s)",
                [organization_id, matter_id, key, f.label, f.type, text, norm,
                 "Entered when the matter was created" if created else "Entered on the matter", actor_id])
        _retire(cur, [r["id"] for r in existing if r["value_norm"] != norm], "outdated", actor_id=actor_id)
