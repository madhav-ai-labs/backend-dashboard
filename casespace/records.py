"""The things in a matter: hearings, orders, events, issues, contradictions,
gaps, authorities, arguments, evidence.

    listing(matter_uid, kind=..., state=..., q=...)   a page of one kind
    get(matter_uid, record_uid)                        one, with its links
    create(matter_uid, kind, title, ...)               a lawyer adds one
    update(matter_uid, record_uid, patch, base_version=...)
    confirm / reject / archive / restore / delete
    versions(...) / restore_version(...)

One store for nine kinds, because they share what matters: each has a source,
a way of being known (read from a document, suggested, typed, confirmed), a
history, and links to the others (`casespace/links.py`). What they do not share
is in `data`, checked against the kind's own model, and in `state`, the kind's
own vocabulary: a hearing is scheduled, held or adjourned; a contradiction is
potential until a lawyer confirms or dismisses it.

Rules that hold for every kind:

* **How it is known is never lost.** Something Madhav read is `extracted` or
  `suggested` and says so until a lawyer confirms it; confirming does not turn
  a potential contradiction into an established one — that is its `state`, and
  a lawyer's own act.
* **Nothing is overwritten.** Each change keeps what the record said before
  (`matter_record_versions`); restoring an earlier version is itself a new
  version.
* **Two people editing cannot lose each other's work.** A change names the
  version it was made from, and one made from a stale version is refused.
* **A record read from a document is shown only to someone who may read that
  document**, like a fact.
* **Deleting says what it takes with it.** Links to the record go; the things
  it was linked to stay.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from Backend.authz import audit as authz_audit, guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import fields, scope as cs_scope
from Backend.casespace.facts import ContextError, STATUS_LABELS
from Backend.casespace.fields import FieldError
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

EVENT = "MATTER_RECORD_CHANGED"
STATUSES: tuple[str, ...] = ("extracted", "suggested", "user_provided", "user_confirmed")
STANDINGS: tuple[str, ...] = ("current", "archived", "rejected", "source_removed")


class _Data(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HearingData(_Data):
    scheduled_time: Optional[str] = Field(None, max_length=60)
    court: Optional[str] = Field(None, max_length=300)
    bench: Optional[str] = Field(None, max_length=300)
    hearing_type: Optional[str] = Field(None, max_length=120)
    purpose: Optional[str] = Field(None, max_length=1000)
    expected: list[str] = Field(default_factory=list, max_length=30)
    outcome: Optional[str] = Field(None, max_length=4000)
    observations: Optional[str] = Field(None, max_length=4000)
    directions: list[str] = Field(default_factory=list, max_length=30)
    adjournment_reason: Optional[str] = Field(None, max_length=1000)
    next_date: Optional[str] = Field(None, max_length=60)
    notes: Optional[str] = Field(None, max_length=8000)


class OrderData(_Data):
    court: Optional[str] = Field(None, max_length=300)
    case_number: Optional[str] = Field(None, max_length=200)
    bench: Optional[str] = Field(None, max_length=300)
    order_type: Optional[str] = Field(None, max_length=120)
    directions: list[str] = Field(default_factory=list, max_length=40)
    findings: list[str] = Field(default_factory=list, max_length=40)
    observations: Optional[str] = Field(None, max_length=4000)
    next_date: Optional[str] = Field(None, max_length=60)


class TimelineData(_Data):
    time: Optional[str] = Field(None, max_length=60)
    event_type: Optional[str] = Field(None, max_length=60)


class IssueData(_Data):
    issue_type: Optional[str] = Field(None, pattern="^(legal|factual|procedural)$")
    notes: Optional[str] = Field(None, max_length=8000)


class Side(_Data):
    """One of the two things that disagree: what it says and where."""

    value: Optional[str] = Field(None, max_length=600)
    quote: Optional[str] = Field(None, max_length=2000)
    document_uid: Optional[str] = None
    document_title: Optional[str] = Field(None, max_length=300)
    page: Optional[int] = None
    source_label: Optional[str] = Field(None, max_length=300)
    record_uid: Optional[str] = None
    fact_uid: Optional[str] = None


class ContradictionData(_Data):
    dimension: Optional[str] = Field(None, pattern="^(date|time|location|identity|sequence|quantity|relationship|"
                                                   "procedural_status|medical|statement|evidence|charge|order|other)$")
    a: Optional[Side] = None
    b: Optional[Side] = None
    #: Why the two are thought to be about the same thing.
    why_same: Optional[str] = Field(None, max_length=2000)
    #: A way both could be true, if one was seen.
    possible_explanation: Optional[str] = Field(None, max_length=2000)
    #: The lawyer's own account of it.
    explanation: Optional[str] = Field(None, max_length=4000)
    field_key: Optional[str] = Field(None, max_length=120)


class GapData(_Data):
    gap_type: Optional[str] = Field(None, pattern="^(evidence|research|timeline|argument|other)$")
    #: What in the matter suggests something is missing.
    basis: Optional[str] = Field(None, max_length=2000)
    key: Optional[str] = Field(None, max_length=200)


class AuthorityData(_Data):
    #: The judgment in the corpus, when it is one (`/research/<case_uid>` opens it).
    case_uid: Optional[str] = Field(None, max_length=80)
    citation: Optional[str] = Field(None, max_length=300)
    neutral_citation: Optional[str] = Field(None, max_length=300)
    court: Optional[str] = Field(None, max_length=300)
    decision_date: Optional[str] = Field(None, max_length=60)
    paragraphs: list[str] = Field(default_factory=list, max_length=60)
    proposition: Optional[str] = Field(None, max_length=4000)
    stance: Optional[str] = Field(None, pattern="^(supporting|opposing|neutral)$")
    source: Optional[str] = Field(None, max_length=300)
    passage: Optional[str] = Field(None, max_length=4000)


class ArgumentData(_Data):
    counterargument: Optional[str] = Field(None, max_length=8000)
    rebuttal: Optional[str] = Field(None, max_length=8000)
    weakness: Optional[str] = Field(None, max_length=4000)
    open_question: Optional[str] = Field(None, max_length=4000)
    provisions: list[str] = Field(default_factory=list, max_length=40)


class EvidenceData(_Data):
    evidence_type: Optional[str] = Field(None, max_length=120)
    exhibit_ref: Optional[str] = Field(None, max_length=120)
    custody: Optional[str] = Field(None, max_length=1000)


@dataclass(frozen=True)
class Kind:
    name: str
    label: str
    plural: str
    #: The matter section whose permissions govern it (`authz/registry.py`).
    section: str
    states: tuple[str, ...]
    default_state: str
    model: type[_Data]


KINDS: dict[str, Kind] = {k.name: k for k in (
    Kind("hearing", "Hearing", "Hearings", "hearings", ("scheduled", "held", "adjourned", "cancelled"),
         "scheduled", HearingData),
    Kind("order", "Order", "Court orders", "orders", ("recorded",), "recorded", OrderData),
    Kind("timeline_event", "Timeline event", "Timeline", "timeline", ("recorded",), "recorded", TimelineData),
    Kind("issue", "Issue", "Issues", "issues", ("open", "researching", "resolved", "dropped"), "open", IssueData),
    Kind("contradiction", "Potential contradiction", "Contradictions", "contradictions",
         ("potential", "confirmed", "dismissed", "incorporated", "revisit"), "potential", ContradictionData),
    Kind("gap", "Gap", "Gaps", "gaps", ("open", "addressed", "dismissed"), "open", GapData),
    Kind("authority", "Authority", "Authorities", "authorities", ("to_review", "relied_on", "set_aside"),
         "to_review", AuthorityData),
    Kind("argument", "Argument", "Final arguments", "arguments", ("draft", "settled"), "draft", ArgumentData),
    Kind("evidence", "Evidence", "Evidence", "evidence", ("recorded",), "recorded", EvidenceData),
)}

_COLS = ("r.id, r.record_uid::text AS record_uid, r.matter_id, r.kind, r.title, r.body, r.state, r.date_text, "
         "r.occurred_on, r.data, r.status, r.standing, r.origin, r.method, r.model_name, r.document_id, "
         "r.page_number, r.quote, r.source_type, r.source_uid, r.source_label, r.event_uid::text AS event_uid, "
         "r.version, r.created_at, r.updated_at, r.confirmed_at, cu.full_name AS created_by, "
         "uu.full_name AS updated_by, fu.full_name AS confirmed_by")
_FROM = ("FROM matter_records r LEFT JOIN app_users cu ON cu.id = r.created_by_user_id "
         "LEFT JOIN app_users uu ON uu.id = r.updated_by_user_id "
         "LEFT JOIN app_users fu ON fu.id = r.confirmed_by_user_id")
SORTS = {"date": "r.occurred_on", "updated": "r.updated_at", "created": "r.created_at", "title": "lower(r.title)"}


def kind_of(name: str) -> Kind:
    try:
        return KINDS[name]
    except KeyError:
        raise FieldError(f"Unknown kind '{name}'.") from None


def check_data(kind: Kind, data: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return kind.model(**(data or {})).model_dump(exclude_none=True)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        raise FieldError(f"{kind.label}: '{where}' is not valid ({first.get('msg')}).") from None


def _date(text: str | None) -> tuple[str | None, str | None]:
    text = " ".join(str(text or "").split()) or None
    return text, (fields.parse_date(text) if text else None)


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------

def _matter(matter_uid: str, kind: Kind | None, verb: str, who: Principal | None = None
            ) -> tuple[Resource, Principal]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    if kind is not None:
        guard.require(f"section.{verb}", res.section(matter, kind.section), who=p, not_found=verb == "view")
    return matter, p


def readable_kinds(matter: Resource, who: Principal) -> list[Kind]:
    return [k for k in KINDS.values()
            if guard.check("section.view", res.section(matter, k.section), who=who).allowed]


def _writable(matter: Resource) -> None:
    if (matter.state or {}).get("retention_state", "active") != "active":
        raise ContextError("matter_not_active", "This matter is scheduled for deletion. Restore it to change it.")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _view(row: dict, docs: dict[int, dict]) -> dict[str, Any]:
    kind = KINDS[row["kind"]]
    if row.get("document_id") is not None:
        doc = docs.get(int(row["document_id"]), {})
        source = {"kind": "document", "document_uid": doc.get("document_uid"), "title": doc.get("title"),
                  "document_type": doc.get("document_type"), "page": row.get("page_number"),
                  "quote": row.get("quote")}
    elif row.get("source_type"):
        source = {"kind": row["source_type"], "uid": row.get("source_uid"), "label": row.get("source_label"),
                  "quote": row.get("quote")}
    elif row["standing"] == "source_removed" or row["origin"] in ("document", "order"):
        source = {"kind": "removed", "label": row.get("source_label")}
    else:
        source = {"kind": row["origin"], "label": row.get("source_label")}
    return to_jsonable({
        "record_uid": row["record_uid"], "kind": row["kind"], "kind_label": kind.label,
        "title": row["title"], "body": row.get("body"), "state": row["state"],
        "date": row.get("date_text"), "date_iso": row.get("occurred_on"), "data": row.get("data") or {},
        "status": row["status"], "status_label": STATUS_LABELS[row["status"]], "standing": row["standing"],
        "method": row["method"], "source": source,
        "source_backed": source["kind"] in ("document", "order", "hearing"),
        "event_uid": row.get("event_uid"), "version": row["version"],
        "created_at": row.get("created_at"), "created_by": row.get("created_by"),
        "updated_at": row.get("updated_at"), "updated_by": row.get("updated_by"),
        "confirmed_at": row.get("confirmed_at"), "confirmed_by": row.get("confirmed_by"),
    })


def quoted_documents(row: dict) -> set[str]:
    """The documents a record quotes besides its own source: the two sides of
    a potential contradiction each quote one."""
    if row.get("kind") != "contradiction":
        return set()
    data = row.get("data") or {}
    return {str(side["document_uid"]) for side in (data.get("a"), data.get("b"))
            if isinstance(side, dict) and side.get("document_uid")}


def visible(rows: list[dict], matter: Resource, who: Principal) -> tuple[list[dict], dict[int, dict]]:
    """The rows this person may see. A record inherits the reach of every
    document it quotes: its own source, and both sides of a contradiction."""
    ids = sorted({int(r["document_id"]) for r in rows if r.get("document_id") is not None})
    docs = cs_scope.visible_documents(matter, who, ids) if ids else {}
    quoted = set().union(*(quoted_documents(r) for r in rows)) if rows else set()
    readable = {uid for uid in quoted if cs_scope.visible_document(matter, who, uid) is not None}
    return [r for r in rows if (r.get("document_id") is None or int(r["document_id"]) in docs)
            and quoted_documents(r) <= readable], docs


def rows_for(matter: Resource, who: Principal, *, kinds: list[str] | None = None, state: str | None = None,
             standing: str = "current", q: str | None = None, sort: str = "date", order: str = "desc"
             ) -> tuple[list[dict], dict[int, dict]]:
    """The matter's records of the kinds this person may read, filtered."""
    allowed = [k.name for k in readable_kinds(matter, who)]
    wanted = [k for k in (kinds or allowed) if k in allowed]
    if not wanted:
        return [], {}
    where, params = "r.matter_id = %s AND r.kind = ANY(%s)", [matter.id, wanted]
    if standing != "all":
        if standing not in STANDINGS:
            raise FieldError("Unknown standing.")
        where += " AND r.standing = %s"
        params.append(standing)
    if state:
        where += " AND r.state = %s"
        params.append(state)
    if q and q.strip():
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += " AND (r.title ILIKE %s OR r.body ILIKE %s)"
        params.extend([like, like])
    if sort not in SORTS or order not in ("asc", "desc"):
        raise FieldError("Unknown sort.")
    rows = fetch_all(f"SELECT {_COLS} {_FROM} WHERE {where} ORDER BY {SORTS[sort]} {order.upper()} NULLS LAST, "
                     f"r.id DESC LIMIT 5000", params)
    return visible(rows, matter, who)


def listing(matter_uid: str, *, kind: str | None = None, state: str | None = None, standing: str = "current",
            q: str | None = None, sort: str = "date", order: str = "desc", limit: int = 50, offset: int = 0,
            who: Principal | None = None) -> dict[str, Any]:
    spec = kind_of(kind) if kind else None
    matter, p = _matter(matter_uid, spec, "view", who)
    if spec is not None and state and state not in spec.states:
        raise FieldError(f"A {spec.label.lower()} is never '{state}'.")
    rows, docs = rows_for(matter, p, kinds=[kind] if kind else None, state=state, standing=standing, q=q,
                          sort=sort, order=order)
    page = rows[offset:offset + limit]
    by_state: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for r in rows:
        by_state[r["state"]] = by_state.get(r["state"], 0) + 1
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    # `by_kind` is what a nav badge needs: every kind this reader may see,
    # counted in the one read that already walked the rows. Without it a screen
    # wanting the count of six sections asks six times, or — as the matter
    # sub-nav did until the record sections had screens — counts the legacy
    # `workspace_matters.metadata` arrays instead and disagrees with them.
    # Filtered by `state` or `q` when those are given, like `total`.
    #
    # `reading` is the one thing a record section needs that its own rows cannot
    # tell it: whether an empty list means nothing was read or a paper was read
    # and held none of this kind. ⚠️ **It is attached here rather than fetched
    # per section on purpose.** Nine sections asking for the document list
    # separately is nine requests against a pool of ten, which is the failure
    # that already presents as "Could not reach the Madhav API". One bounded
    # aggregate on a request the screen was making anyway costs no connection.
    #
    # `by_status` is counted in the same walk and for the same reason: the
    # overview needs to know how much of what reading recorded is still
    # unchecked, and a second query would both cost a connection (the pool
    # is 10) and have to re-derive this reader's visibility.
    return {"results": [_view(r, docs) for r in page], "total": len(rows),
            "has_more": offset + len(page) < len(rows), "by_state": by_state, "by_kind": by_kind,
            "by_status": by_status, "reading": reading_state(matter, p),
            "may_edit": bool(spec) and guard.check("section.edit", res.section(matter, spec.section), who=p).allowed}


def reading_state(matter: Resource, who: Principal | None) -> dict[str, Any]:
    """How far reading has got on this matter's papers, as counts and nothing else.

    A section whose list is empty needs to tell two different facts apart: that
    nothing has been read yet, and that papers were read and held none of its
    kind. A lawyer retries or inspects the first and writes the entry by hand in
    the second, so one sentence for both is wrong whichever way it is worded.

    ⚠️ **Counts only — no title, no uid, no document type.** This travels on
    every record listing, and a record section is not a place that may name a
    document the reader cannot open.
    """
    if not guard.check("document.view", res.in_matter(matter, "document", feature="documents"), who=who).allowed:
        # Not a refusal to report: a reader who cannot see the documents is told
        # nothing about them, and the section falls back to its plain wording.
        return {"known": False}
    from Backend.casespace import scope as cs_scope
    from Backend.documents.service import processing_view

    # Through the scope, which is the one door a matter's documents reach code
    # by (`authz_leakage_check`). The guard above is the permission check.
    rows = cs_scope.document_states(matter)

    states: dict[str, int] = {}
    for row in rows:
        state = processing_view(dict(row))["state"]
        states[state] = states.get(state, 0) + 1
    return {"known": True, "documents": len(rows), "by_state": states,
            "read": states.get("read", 0),
            "working": states.get("processing", 0) + states.get("reading", 0) + states.get("queued", 0),
            # `partly_read` is its own answer and is not "read": the paper has
            # more in it, so a kind absent from the matter may still be in the
            # part nobody has reached.
            "incomplete": states.get("partly_read", 0) + states.get("partial", 0),
            "unreadable": states.get("failed", 0) + states.get("no_text", 0),
            # ⚠️ **`indexed` is stored and searchable and NOT read**, and leaving
            # it out of this count is what made the state invisible: measured on
            # the dev matter 21 December 2026, all six documents are `indexed`
            # and none is read, working, incomplete or unreadable — so a section
            # asking "why am I empty?" got no answer from any of the four and
            # fell back to the sentence that cannot tell the two cases apart.
            # This is the "uploaded but not yet read" state the specification's
            # §14.2 names, and on this deployment it is the common one.
            "unread": states.get("indexed", 0) + states.get("stored", 0)}


def _load(matter: Resource, record_uid: str, who: Principal) -> tuple[dict, dict[int, dict]]:
    row = fetch_one(f"SELECT {_COLS} {_FROM} WHERE r.record_uid::text = %s AND r.matter_id = %s",
                    [str(record_uid), matter.id])
    if row is None or not guard.check("section.view", res.section(matter, KINDS[row["kind"]].section),
                                      who=who).allowed:
        raise ContextError("not_found", "That is not on this matter.", status=404)
    rows, docs = visible([row], matter, who)
    if not rows:
        raise ContextError("not_found", "That is not on this matter.", status=404)
    return rows[0], docs


def get(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    from Backend.casespace import links

    matter, p = _matter(matter_uid, None, "view", who)
    row, docs = _load(matter, record_uid, p)
    view = _view(row, docs)
    view["links"] = links.of(matter, p, "record", row["record_uid"])
    view["versions"] = int(row["version"])
    view["may_edit"] = guard.check("section.edit", res.section(matter, KINDS[row["kind"]].section), who=p).allowed
    return view


# ---------------------------------------------------------------------------
# Writing (on the caller's cursor)
# ---------------------------------------------------------------------------

def _audit(cur, p: Principal | None, matter: Resource, kind: Kind, action: str, record_uid: str,
           metadata: dict | None = None) -> None:
    authz_audit.change(cur, p, EVENT, organization_id=matter.org_id, resource_type="matter", resource_id=matter.uid,
                       action=f"{kind.name}.{action}", matter_id=matter.id,
                       feature=res.section(matter, kind.section).feature,
                       metadata={"kind": kind.name, "record_uid": record_uid, **(metadata or {})})


def insert(cur, matter: Resource, kind_name: str, title: str, *, body: str | None = None, state: str | None = None,
           date: str | None = None, data: dict[str, Any] | None = None, status: str = "user_provided",
           origin: str = "user", method: str = "user", model_name: str | None = None, job_id: int | None = None,
           document_id: int | None = None, page_number: int | None = None, quote: str | None = None,
           source_type: str | None = None, source_uid: str | None = None, source_label: str | None = None,
           dedupe_key: str | None = None, actor: Principal | None = None, action: str = "create") -> dict | None:
    """Record one thing. Returns None when `dedupe_key` says it is already recorded."""
    kind = kind_of(kind_name)
    title = " ".join(str(title or "").split())
    if not title:
        raise FieldError(f"A {kind.label.lower()} needs a title.")
    state = state or kind.default_state
    if state not in kind.states:
        raise FieldError(f"A {kind.label.lower()} is never '{state}'.")
    if status not in STATUSES:
        raise FieldError("Unknown status.")
    date_text, iso = _date(date)
    actor_id = actor.user_id if actor is not None else None
    cur.execute(
        """
        INSERT INTO matter_records (organization_id, matter_id, kind, title, body, state, date_text, occurred_on, data,
                                    dedupe_key, status, origin, method, model_name, job_id, document_id, page_number,
                                    quote, source_type, source_uid, source_label, created_by_user_id,
                                    updated_by_user_id, confirmed_by_user_id, confirmed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                CASE WHEN %s THEN NOW() END)
        ON CONFLICT (matter_id, kind, dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
        RETURNING id, record_uid::text AS record_uid, kind, title, state, version
        """,
        [matter.org_id, matter.id, kind.name, title[:500], (body or None) and str(body)[:20000], state, date_text, iso,
         as_jsonb(check_data(kind, data)), dedupe_key, status, origin, method, model_name, job_id, document_id,
         page_number, (quote or None) and quote[:2000], source_type, source_uid,
         (source_label or None) and source_label[:300], actor_id, actor_id,
         actor_id if status == "user_confirmed" else None, status == "user_confirmed"],
    )
    row = cur.fetchone()
    if row is None:
        return None
    row = dict(row)
    _audit(cur, actor, matter, kind, action, row["record_uid"], {"origin": origin, "status": status})
    return row


def _locked(cur, matter: Resource, record_uid: str) -> dict:
    cur.execute("SELECT id, record_uid::text AS record_uid, kind, title, body, state, date_text, occurred_on, data, "
                "status, standing, version, document_id, event_uid::text AS event_uid FROM matter_records "
                "WHERE record_uid::text = %s AND matter_id = %s FOR UPDATE", [str(record_uid), matter.id])
    row = cur.fetchone()
    if row is None:
        raise ContextError("not_found", "That is not on this matter.", status=404)
    return dict(row)


def _keep_version(cur, row: dict, actor_id: int | None, note: str | None) -> None:
    cur.execute(
        "INSERT INTO matter_record_versions (record_id, version, title, body, state, date_text, occurred_on, data, "
        "changed_by_user_id, change_note) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (record_id, version) DO NOTHING",
        [row["id"], row["version"], row["title"], row.get("body"), row["state"], row.get("date_text"),
         row.get("occurred_on"), as_jsonb(row.get("data") or {}), actor_id, (note or None) and note[:500]])


def apply_patch(cur, matter: Resource, row: dict, patch: dict[str, Any], *, actor: Principal | None,
                action: str = "update", note: str | None = None) -> dict:
    """Change a record that is already locked. What it said before is kept."""
    kind = KINDS[row["kind"]]
    unknown = sorted(set(patch) - {"title", "body", "state", "date", "data"})
    if unknown:
        raise FieldError(f"'{unknown[0]}' cannot be changed.")
    title = " ".join(str(patch["title"]).split()) if patch.get("title") is not None else row["title"]
    if not title:
        raise FieldError(f"A {kind.label.lower()} needs a title.")
    state = patch.get("state") or row["state"]
    if state not in kind.states:
        raise FieldError(f"A {kind.label.lower()} is never '{state}'.")
    date_text, iso = _date(patch["date"]) if "date" in patch else (row.get("date_text"), row.get("occurred_on"))
    # `data` is merged key by key, so a caller changing the outcome of a
    # hearing does not have to resend its directions. A key sent as null is removed.
    data = dict(row.get("data") or {})
    for key, value in (patch.get("data") or {}).items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    data = check_data(kind, data)
    body = patch["body"] if "body" in patch else row.get("body")
    actor_id = actor.user_id if actor is not None else None
    _keep_version(cur, row, actor_id, note)
    cur.execute(
        "UPDATE matter_records SET title = %s, body = %s, state = %s, date_text = %s, occurred_on = %s, data = %s, "
        "version = version + 1, updated_by_user_id = %s, updated_at = NOW() WHERE id = %s "
        "RETURNING id, record_uid::text AS record_uid, kind, title, state, version",
        [title[:500], (body or None) and str(body)[:20000], state, date_text, iso, as_jsonb(data), actor_id,
         row["id"]])
    out = dict(cur.fetchone())
    changed = sorted(k for k in ("title", "body", "state", "date") if k in patch) + sorted(
        f"data.{k}" for k in (patch.get("data") or {}))
    _audit(cur, actor, matter, kind, action, out["record_uid"],
           {"changed": changed, "state": state if "state" in patch else None, "from_version": row["version"]})
    return out


# ---------------------------------------------------------------------------
# Writing — a lawyer's own actions
# ---------------------------------------------------------------------------

def _source_args(matter: Resource, who: Principal, source: dict | None) -> dict[str, Any]:
    source = source or {}
    if source.get("document_uid"):
        doc = cs_scope.visible_document(matter, who, str(source["document_uid"]))
        if doc is None:
            raise FieldError("That document is not in this matter.")
        return {"origin": "order" if doc.get("document_type") in ("court_order", "judgment") else "document",
                "document_id": int(doc["id"]), "page_number": int(source["page"]) if source.get("page") else None,
                "quote": source.get("quote")}
    if source.get("label"):
        return {"origin": "note", "source_label": str(source["label"])}
    return {}


def create(matter_uid: str, kind: str, title: str, *, body: str | None = None, state: str | None = None,
           date: str | None = None, data: dict[str, Any] | None = None, source: dict | None = None,
           who: Principal | None = None) -> dict[str, Any]:
    spec = kind_of(kind)
    matter, p = _matter(matter_uid, spec, "edit", who)
    _writable(matter)
    from Backend.casespace import facts

    with db_cursor(commit=True) as cur:
        facts._lock(cur, matter)
        row = insert(cur, matter, kind, title, body=body, state=state, date=date, data=data,
                     status="user_provided", actor=p, **_source_args(matter, p, source))
        if spec.name == "hearing":
            from Backend.casespace import hearings

            hearings.sync_calendar(cur, matter, row["record_uid"], actor=p)
    return get(matter_uid, row["record_uid"], who=p)


def update(matter_uid: str, record_uid: str, patch: dict[str, Any], *, base_version: int | None = None,
           note: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    matter, p = _matter(matter_uid, None, "view", who)
    seen, _docs = _load(matter, record_uid, p)
    spec = KINDS[seen["kind"]]
    guard.require("section.edit", res.section(matter, spec.section), who=p, not_found=False)
    _writable(matter)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, record_uid)
        if base_version is not None and int(base_version) != int(row["version"]):
            raise ContextError("edit_conflict", "Someone else changed this while you were editing. "
                                                "Reload it and make your change again.")
        if row["standing"] != "current":
            raise ContextError("not_current", "This has been put aside. Restore it to change it.")
        apply_patch(cur, matter, row, patch, actor=p, note=note)
        if spec.name == "hearing":
            from Backend.casespace import hearings

            hearings.sync_calendar(cur, matter, row["record_uid"], actor=p)
    return get(matter_uid, record_uid, who=p)


def _review(matter_uid: str, record_uid: str, who: Principal | None):
    matter, p = _matter(matter_uid, None, "view", who)
    seen, _docs = _load(matter, record_uid, p)
    spec = KINDS[seen["kind"]]
    guard.require("section.edit", res.section(matter, spec.section), who=p, not_found=False)
    _writable(matter)
    return matter, p, spec


def confirm(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """A lawyer has checked this against its source. It says how the record is
    known, not what state it is in: a confirmed reading of a potential
    contradiction is still a potential contradiction."""
    matter, p, spec = _review(matter_uid, record_uid, who)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, record_uid)
        if row["status"] != "user_confirmed":
            cur.execute("UPDATE matter_records SET status = 'user_confirmed', confirmed_by_user_id = %s, "
                        "confirmed_at = NOW(), updated_at = NOW() WHERE id = %s", [p.user_id, row["id"]])
            _audit(cur, p, matter, spec, "confirm", row["record_uid"])
    return get(matter_uid, record_uid, who=p)


def _stand(matter_uid: str, record_uid: str, standing: str, action: str, who: Principal | None) -> dict[str, Any]:
    matter, p, spec = _review(matter_uid, record_uid, who)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, record_uid)
        if row["standing"] != standing:
            cur.execute("UPDATE matter_records SET standing = %s, updated_by_user_id = %s, updated_at = NOW() "
                        "WHERE id = %s", [standing, p.user_id, row["id"]])
            _audit(cur, p, matter, spec, action, row["record_uid"])
            if spec.name == "hearing":
                from Backend.casespace import hearings

                hearings.sync_calendar(cur, matter, row["record_uid"], actor=p)
    return get(matter_uid, record_uid, who=p)


def reject(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """This was read wrongly. It leaves the lists; reading the same document
    again does not bring it back."""
    return _stand(matter_uid, record_uid, "rejected", "reject", who)


def archive(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    return _stand(matter_uid, record_uid, "archived", "archive", who)


def restore(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    return _stand(matter_uid, record_uid, "current", "restore", who)


def dependents(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """What is linked to this, for the person about to delete it."""
    from Backend.casespace import links

    matter, p = _matter(matter_uid, None, "view", who)
    row, _docs = _load(matter, record_uid, p)
    spec = KINDS[row["kind"]]
    linked = links.of(matter, p, "record", row["record_uid"])
    names = sorted({item["other"]["type_label"] for item in linked})
    message = f"Deleting this {spec.label.lower()} removes it from the matter."
    if linked:
        message += (f" Its {len(linked)} {'link' if len(linked) == 1 else 'links'} "
                    f"({', '.join(names).lower()}) will be removed; what it was linked to stays.")
    if row.get("event_uid"):
        message += " Its calendar entry will be removed too."
    return {"record_uid": row["record_uid"], "links": len(linked), "calendar_entry": bool(row.get("event_uid")),
            "may_delete": guard.check("section.delete", res.section(matter, spec.section), who=p).allowed
            or guard.check("section.edit", res.section(matter, spec.section), who=p).allowed,
            "message": message}


def delete(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Remove a record. The links to it go with it; what it was linked to does
    not. A hearing's calendar entry goes; the order made at it stays."""
    matter, p, spec = _review(matter_uid, record_uid, who)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, record_uid)
        cur.execute("DELETE FROM matter_links WHERE matter_id = %s AND ((from_type = 'record' AND from_uid = %s) "
                    "OR (to_type = 'record' AND to_uid = %s)) RETURNING id",
                    [matter.id, row["record_uid"], row["record_uid"]])
        removed = len(cur.fetchall())
        if row.get("event_uid"):
            cur.execute("DELETE FROM workspace_events WHERE event_uid::text = %s AND organization_id = %s "
                        "AND matter_id = %s", [row["event_uid"], matter.org_id, matter.id])
        cur.execute("DELETE FROM matter_records WHERE id = %s", [row["id"]])
        _audit(cur, p, matter, spec, "delete", row["record_uid"], {"links_removed": removed})
    return {"deleted": True, "record_uid": row["record_uid"], "links_removed": removed}


def versions(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = _matter(matter_uid, None, "view", who)
    row, _docs = _load(matter, record_uid, p)
    past = fetch_all(
        "SELECT v.version, v.title, v.body, v.state, v.date_text, v.data, v.changed_at, v.change_note, "
        "u.full_name AS changed_by FROM matter_record_versions v LEFT JOIN app_users u ON u.id = v.changed_by_user_id "
        "WHERE v.record_id = %s ORDER BY v.version DESC", [row["id"]])
    current = {"version": row["version"], "title": row["title"], "body": row.get("body"), "state": row["state"],
               "date_text": row.get("date_text"), "data": row.get("data") or {}, "changed_at": row.get("updated_at"),
               "changed_by": row.get("updated_by"), "change_note": None, "current": True}
    return {"record_uid": row["record_uid"],
            "versions": to_jsonable([current] + [{**v, "current": False} for v in past])}


def restore_version(matter_uid: str, record_uid: str, version: int, *, who: Principal | None = None
                    ) -> dict[str, Any]:
    """Put a record back to what it said at an earlier version. That is a new
    version: nothing in between is lost."""
    matter, p, spec = _review(matter_uid, record_uid, who)
    with db_cursor(commit=True) as cur:
        row = _locked(cur, matter, record_uid)
        cur.execute("SELECT title, body, state, date_text, data FROM matter_record_versions "
                    "WHERE record_id = %s AND version = %s", [row["id"], int(version)])
        old = cur.fetchone()
        if old is None:
            raise ContextError("not_found", "There is no such version.", status=404)
        old = dict(old)
        # Replace `data` whole: what was added since is not part of that version.
        row_for_patch = {**row, "data": {}}
        _keep_version(cur, row, p.user_id, None)
        apply_patch(cur, matter, {**row_for_patch, "version": row["version"]},
                    {"title": old["title"], "body": old.get("body"), "state": old["state"],
                     "date": old.get("date_text"), "data": old.get("data") or {}},
                    actor=p, action="restore_version", note=f"Restored version {int(version)}")
        if spec.name == "hearing":
            from Backend.casespace import hearings

            hearings.sync_calendar(cur, matter, row["record_uid"], actor=p)
    return get(matter_uid, record_uid, who=p)
