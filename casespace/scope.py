"""The scope: one matter, one person, one task.

    scope = open_scope(matter_uid, "extract")          # a request
    scope = for_job(ctx.tenant, ctx.payload, "extract") # a job, when it runs

Opening a scope is the authorization. The person must be able to view the
matter and every feature the task's profile requires; a matter they cannot
reach answers exactly as one that does not exist. A job opens its scope again
when it starts, as whoever asked for it, so access taken away while the job
waited stops it there.

Everything read through a scope is filtered three times over: by the matter
(there is no way to name a second one), by the organization, and by the same
`guard.scope` the document list uses — so a document the person may not read
(a higher classification, an ethical wall, a deny) is not in a prompt either.

**This is the only module outside `documents/` that reads a document's text or
its chunks.** `authz_leakage_check.py` fails if another does.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import tasks
from Backend.casespace.tasks import TaskProfile
from Backend.db import fetch_all, fetch_one, rows_to_jsonable, to_jsonable


class ScopeError(Exception):
    """The matter can be seen, and this cannot be done with it now."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class MatterScope:
    matter: Resource
    principal: Principal
    profile: TaskProfile

    @property
    def matter_id(self) -> int:
        return int(self.matter.id)

    @property
    def matter_uid(self) -> str:
        return str(self.matter.uid)

    @property
    def org_id(self) -> int:
        return int(self.matter.org_id)

    @property
    def task(self) -> str:
        return self.profile.name

    # -- reads -----------------------------------------------------------------

    def matter_record(self) -> dict[str, Any]:
        """The fields of the matter record this task may name."""
        fields = [f for f in self.profile.matter_fields if f in tasks.MATTER_FIELDS]
        if not fields:
            return {}
        row = fetch_one(f"SELECT {', '.join(fields)} FROM workspace_matters WHERE id = %s AND organization_id = %s",
                        [self.matter_id, self.org_id])
        return {k: v for k, v in (to_jsonable(row) if row else {}).items() if v not in (None, "")}

    def _document_where(self, alias: str = "d") -> tuple[str, list[Any]]:
        from Backend.retention.service import listed

        where, params = guard.scope("document", "view", alias, who=self.principal)
        where = (f"{where} AND {alias}.matter_id = %s AND {alias}.organization_id = %s "
                 f"AND {alias}.is_deleted = false AND {listed(alias)} AND {alias}.feature = ANY(%s)")
        return where, [*params, self.matter_id, self.org_id, list(self.profile.document_features)]

    def documents(self, *, uids: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """The matter's documents this person may read and this task may use.

        `uids` narrows the list; it cannot widen it. A uid from another matter,
        or one the person may not read, is simply not among the rows.
        """
        if not self.profile.passages:
            return []
        where, params = self._document_where()
        if uids is not None:
            where += " AND d.document_uid::text = ANY(%s)"
            params.append([str(u) for u in uids])
        rows = fetch_all(
            f"""
            SELECT d.id, d.document_uid::text AS document_uid, d.title, d.document_type, d.feature,
                   d.classification, d.extraction_status, d.created_at
            FROM workspace_documents d
            WHERE {where}
            ORDER BY d.created_at, d.id
            """,
            params,
        )
        return rows_to_jsonable(rows)

    def passages(self, *, document_uids: Sequence[str] | None = None, limit: int | None = None,
                 offset: int = 0, picks: Sequence[tuple[str, int]] | None = None) -> list[dict[str, Any]]:
        """Text of the matter's documents, in reading order, with where it is from.

        `picks` names particular passages, as (document uid, passage number),
        and they come back in the order named: how a task is given the
        passages a search found rather than the first ones in the file. Like
        `document_uids`, it narrows and cannot widen: a pick in another matter,
        or in a document this person may not read, is simply not returned.
        """
        if not self.profile.passages or (picks is not None and not picks):
            return []
        where, params = self._document_where()
        if document_uids is not None:
            where += " AND d.document_uid::text = ANY(%s)"
            params.append([str(u) for u in document_uids])
        if picks is not None:
            where += " AND (d.document_uid::text || ':' || c.chunk_index::text) = ANY(%s)"
            params.append([f"{uid}:{int(index)}" for uid, index in picks])
        params.extend([self.org_id, int(limit or self.profile.max_passages), max(0, int(offset))])
        rows = fetch_all(
            f"""
            SELECT c.id AS chunk_id, c.chunk_index, c.page_number, c.chunk_text AS text,
                   d.id AS document_id, d.document_uid::text AS document_uid, d.title, d.document_type,
                   d.classification
            FROM workspace_document_chunks c
            JOIN workspace_documents d ON d.id = c.document_id
            WHERE {where} AND c.organization_id = %s
            ORDER BY d.created_at, d.id, c.chunk_index
            LIMIT %s OFFSET %s
            """,
            params,
        )
        rows = rows_to_jsonable(rows)
        if picks is not None:
            order = {(str(uid), int(index)): n for n, (uid, index) in enumerate(picks)}
            rows.sort(key=lambda r: order.get((r["document_uid"], int(r["chunk_index"])), len(order)))
        return rows


def document_names(matter: Resource) -> str:
    """The names and types of every document in a matter, folded into one
    string. For asking "is there a document of this kind here at all" (a gap);
    never shown to anyone, and no text of any document."""
    row = fetch_one(
        "SELECT string_agg(coalesce(title, '') || ' ' || coalesce(file_name, '') || ' ' || "
        "coalesce(document_type, ''), ' ') AS names FROM workspace_documents "
        "WHERE matter_id = %s AND organization_id = %s AND is_deleted = false "
        "AND retention_state NOT IN ('marked_for_deletion', 'deleted')", [matter.id, matter.org_id])
    return str((row or {}).get("names") or "").casefold()


def document_index(matter: Resource, ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """For Madhav's own bookkeeping, not for a reader: id -> uid, title and
    type of these documents of the matter. Used when a finding is recorded and
    must name the two papers it compares. Who may then *see* the finding is
    decided against the reader (`visible_documents`), never here. No text."""
    wanted = sorted({int(i) for i in ids if i is not None})
    if not wanted:
        return {}
    rows = fetch_all(
        "SELECT id, document_uid::text AS document_uid, title, document_type FROM workspace_documents "
        "WHERE matter_id = %s AND organization_id = %s AND is_deleted = false AND id = ANY(%s)",
        [matter.id, matter.org_id, wanted])
    return {int(r["id"]): dict(r) for r in rows}


def document_text(matter: Resource, document_id: int) -> str:
    """The whole extracted text of one of the matter's documents.

    ⚠️ **This exists because the stored passages have no line breaks.** Measured
    21 December 2026, every chunk on this database holds zero newlines — the
    chunker normalises whitespace — so a paper whose text carries 92 to 137 line
    breaks has none in its passages. A reader that works line by line (a heading
    and the list under it, `extraction.listed_under`) can therefore see nothing
    in a pack and must read the document's own text.

    ⛔ **The caller must already have authorized this document.** It is scoped to
    the matter and the organization, and that is all this does: it is the door
    the leakage check allows, not a permission check. `reading.scan` proves the
    document readable with `scope.documents(uids=[…])` before it gets here.
    """
    row = fetch_one("SELECT extracted_text FROM workspace_documents WHERE id = %s AND matter_id = %s "
                    "AND organization_id = %s AND is_deleted = false",
                    [int(document_id), matter.id, matter.org_id])
    return str((row or {}).get("extracted_text") or "")


def document_states(matter: Resource) -> list[dict[str, Any]]:
    """Just enough of each of the matter's documents to say how far reading got.

    Three columns, no title, no uid and no text: the caller turns these into
    counts so a section whose list is empty can tell "nothing has been read yet"
    from "the papers were read and held none of this kind". Those are different
    facts and a lawyer acts differently on each.
    """
    return [dict(r) for r in fetch_all(
        "SELECT extraction_status, mime_type, metadata FROM workspace_documents "
        "WHERE matter_id = %s AND organization_id = %s AND is_deleted = false "
        "AND retention_state <> 'archived'", [matter.id, matter.org_id])]


def _snippet(text: str, needle: str, width: int = 220) -> str:
    """The stretch of a passage around the first word of the query found in it."""
    flat = " ".join(str(text or "").split())
    low = flat.casefold()
    at = min((low.find(w) for w in needle.casefold().split() if len(w) > 2 and low.find(w) >= 0), default=0)
    start = max(0, at - width // 3)
    return ("…" if start else "") + flat[start:start + width] + ("…" if start + width < len(flat) else "")


def search_passages(scope: MatterScope, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """The matter's passages that contain the words asked for, best first.

    Matched and ranked on the stored, indexed vector column. Only documents the
    scope's person may read are searched.
    """
    where, params = scope._document_where()
    rows = fetch_all(
        f"""
        WITH q AS (SELECT websearch_to_tsquery('english', immutable_unaccent(%s)) AS tsq)
        SELECT c.chunk_index, c.page_number, c.chunk_text AS text, d.document_uid::text AS document_uid, d.title,
               d.document_type, ts_rank_cd(c.workspace_chunk_search_vector, q.tsq) AS score
        FROM workspace_document_chunks c
        JOIN workspace_documents d ON d.id = c.document_id
        CROSS JOIN q
        WHERE {where} AND c.organization_id = %s AND c.workspace_chunk_search_vector @@ q.tsq
        ORDER BY score DESC, d.created_at, c.chunk_index
        LIMIT %s
        """,
        [query, *params, scope.org_id, int(limit)],
    )
    return [{**r, "snippet": _snippet(r["text"], query)} for r in rows_to_jsonable(rows)]


def semantic_passages(scope: MatterScope, vector: Sequence[float], *, limit: int = 10, floor: float = 0.30
                      ) -> list[dict[str, Any]]:
    """The matter's passages closest in meaning to a query vector.

    `floor` is where a short question and a paragraph of a case paper that
    answers it land with the local model (measured: 0.31–0.39 for a match,
    under 0.25 for an unrelated paper). Below it nothing is returned: a lead
    that weak is noise.

    The vectors were computed on this machine and are compared on this machine.
    A matter is hundreds or thousands of passages, not millions: they are read
    through the scope and compared here, with no index and no second store.
    """
    where, params = scope._document_where()
    rows = fetch_all(
        f"""
        SELECT c.chunk_index, c.page_number, c.chunk_text AS text, c.embedding_json AS embedding,
               d.document_uid::text AS document_uid, d.title, d.document_type
        FROM workspace_document_chunks c
        JOIN workspace_documents d ON d.id = c.document_id
        WHERE {where} AND c.organization_id = %s AND c.embedding_json IS NOT NULL
        LIMIT 20000
        """,
        [*params, scope.org_id],
    )
    want = [float(x) for x in vector]
    norm = sum(x * x for x in want) ** 0.5 or 1.0
    scored = []
    for row in rows:
        have = row.get("embedding")
        if not isinstance(have, list) or len(have) != len(want):
            continue
        size = sum(float(x) * float(x) for x in have) ** 0.5 or 1.0
        score = sum(a * float(b) for a, b in zip(want, have)) / (norm * size)
        if score >= floor:
            scored.append((score, row))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    for score, row in scored[:int(limit)]:
        flat = " ".join(str(row["text"] or "").split())
        out.append({"chunk_index": row["chunk_index"], "page_number": row["page_number"],
                    "document_uid": row["document_uid"], "title": row["title"],
                    "document_type": row["document_type"], "score": round(float(score), 3),
                    "snippet": flat[:220] + ("…" if len(flat) > 220 else "")})
    return out


def visible_documents(matter: Resource, who: Principal, ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Which of these documents `who` may read, in this matter: id -> its uid,
    title and type. No text.

    What a fact or a proposal read from a document is checked against before it
    is shown: a value inherits the reach of its source. A document that is
    deleted, scheduled for deletion, in another matter, above the person's
    clearance or behind a wall is simply absent from the answer.
    """
    wanted = sorted({int(i) for i in ids})
    if not wanted:
        return {}
    from Backend.retention.service import listed

    where, params = guard.scope("document", "view", "d", who=who)
    rows = fetch_all(
        f"""
        SELECT d.id, d.document_uid::text AS document_uid, d.title, d.document_type
        FROM workspace_documents d
        WHERE {where} AND d.matter_id = %s AND d.organization_id = %s AND d.is_deleted = false
              AND {listed('d')} AND d.id = ANY(%s)
        """,
        [*params, matter.id, matter.org_id, wanted],
    )
    return {int(r["id"]): dict(r) for r in rows}


def visible_document(matter: Resource, who: Principal, uid: str | None = None, *,
                     id: int | None = None) -> dict[str, Any] | None:
    """One document of this matter, by uid or id, if `who` may read it."""
    if id is None:
        row = fetch_one("SELECT id FROM workspace_documents WHERE document_uid::text = %s AND matter_id = %s "
                        "AND organization_id = %s", [str(uid or ""), matter.id, matter.org_id])
        if row is None:
            return None
        id = int(row["id"])
    return visible_documents(matter, who, [id]).get(int(id))


def _open(matter: Resource | None, profile: TaskProfile, who: Principal) -> MatterScope:
    matter = guard.require("matter.view", matter, who=who)
    for resource_type, feature in profile.requires:
        guard.require(f"{resource_type}.view", res.in_matter(matter, resource_type, feature=feature), who=who)
    if (matter.state or {}).get("retention_state", "active") != "active":
        # Scheduled for deletion: it can still be reviewed and restored, and
        # nothing new is made from it meanwhile.
        raise ScopeError("matter_not_active", "This matter is scheduled for deletion. Restore it to work on it.")
    return MatterScope(matter=matter, principal=who, profile=profile)


def open_scope(matter_uid: str, task: str, *, who: Principal | None = None) -> MatterScope:
    """Authorize `task` on a matter for the current person (or `who`).

    Raises `AccessDenied` (a 404 to the caller) when the matter or any feature
    the task needs is out of reach, and `ValueError` for a task that is not one.
    """
    profile = tasks.get(task)
    return _open(res.matter(matter_uid), profile, who or guard.principal())


def for_job(tenant, payload: dict[str, Any], task: str) -> MatterScope:
    """The scope for a job, opened as the person the job is for.

    Resolved again from the database at execution: the tenant context says who
    asked, and `principal_for` re-validates that they may still act here. The
    platform acting for itself gets a service principal, which no matter
    admits — a matter's content is read for a person, not for the platform.
    """
    from Backend.orchestration import control_plane

    profile = tasks.get(task)
    who = control_plane.principal_for(tenant)
    return _open(res.matter(str((payload or {}).get("matter_uid") or "")), profile, who)
