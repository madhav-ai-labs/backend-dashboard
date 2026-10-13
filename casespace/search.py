"""Search within one matter.

    search(matter_uid, q, types=..., semantic=...) -> exact matches, and matches by meaning, kept apart

Everything a matter holds can be found from one box: its documents' text, the
details recorded about it, its people, hearings, orders, events, issues,
contradictions, authorities and arguments, its drafts, its tasks and notes, its
research. Nothing outside the matter is searched, and nothing is sent to a
model: this runs in the database and in this process.

Two lists come back and are never mixed:

* `exact` — the words asked for are there. A lawyer can rely on that.
* `semantic` — a passage of a document is close in meaning to what was asked,
  by the embedding computed on this machine. It may not contain the words at
  all. It is a lead, labelled as one, with how close it is.

Each result says what kind of thing it is and carries what a screen needs to
open it. What the reader may not see is not found: every list goes through the
same checks its own screen does.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import entities, facts, records, scope as cs_scope
from Backend.casespace.fields import FieldError
from Backend.config import get_settings
from Backend.db import fetch_all, fetch_one

TYPES: tuple[str, ...] = ("document", "detail", "person", "record", "draft", "task", "note", "research")


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _clip(text: str | None, q: str, width: int = 200) -> str | None:
    if not text:
        return None
    return cs_scope._snippet(text, q, width)


def search(matter_uid: str, q: str, *, types: list[str] | None = None, semantic: bool = True, limit: int = 20,
           who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    q = " ".join(str(q or "").split())
    if len(q) < 2:
        raise FieldError("Search for at least two characters.")
    bad = [t for t in (types or []) if t not in TYPES]
    if bad:
        raise FieldError(f"Unknown type '{bad[0]}'.")
    wanted = set(types or TYPES)
    limit = max(1, min(int(limit), 50))
    like, low = _like(q), q.casefold()
    exact: list[dict[str, Any]] = []
    by_meaning: list[dict[str, Any]] = []
    searched: list[str] = []
    not_searched: list[dict[str, str]] = []

    def can(section: str) -> bool:
        return guard.check("section.view", res.section(matter, section), who=p).allowed

    if "document" in wanted:
        try:
            scope = cs_scope.open_scope(matter_uid, "search", who=p)
        except guard.AccessDenied:
            scope = None
            not_searched.append({"type": "document", "reason": "You do not have access to this matter's documents."})
        if scope is not None:
            searched.append("document")
            for hit in cs_scope.search_passages(scope, q, limit=limit):
                exact.append({"type": "document", "uid": hit["document_uid"], "title": hit["title"],
                              "document_type": hit["document_type"], "page": hit["page_number"],
                              "chunk_index": hit["chunk_index"], "snippet": hit["snippet"], "match": "exact"})
            if semantic:
                vector = None
                if not get_settings().enable_embeddings:
                    not_searched.append({"type": "meaning",
                                         "reason": "Search by meaning is switched off on this deployment."})
                else:
                    from Backend.retrieval.embedder import embed_query

                    vector = embed_query(q)
                    if vector is None:
                        not_searched.append({"type": "meaning", "reason": "The model that compares meaning is not "
                                                                          "available on this deployment right now."})
                if vector is not None:
                    searched.append("meaning")
                    found = {(e["uid"], e["chunk_index"]) for e in exact if e["type"] == "document"}
                    for hit in cs_scope.semantic_passages(scope, vector, limit=limit):
                        if (hit["document_uid"], hit["chunk_index"]) in found:
                            continue                # it is already there for the better reason
                        by_meaning.append({"type": "document", "uid": hit["document_uid"], "title": hit["title"],
                                           "document_type": hit["document_type"], "page": hit["page_number"],
                                           "chunk_index": hit["chunk_index"], "snippet": hit["snippet"],
                                           "match": "semantic", "closeness": hit["score"]})

    if "detail" in wanted and can(facts.SECTION):
        searched.append("detail")
        grouped, docs = facts._current(matter, p)
        resolutions = facts._resolutions(int(matter.id))
        for key, rows in grouped.items():
            view = facts._field_view(facts._field_for(key, rows), rows, docs, resolutions, 0)
            for value in view["values"]:
                if low in value["value"].casefold() or low in view["label"].casefold():
                    exact.append({"type": "detail", "uid": key, "title": view["label"], "snippet": value["value"],
                                  "status_label": value["status_label"], "match": "exact"})
                    break

    if "person" in wanted and can(entities.SECTION):
        searched.append("person")
        for row in entities.listing(matter_uid, q=q, limit=limit, who=p)["results"]:
            exact.append({"type": "person", "uid": row["entity_uid"], "title": row["name"],
                          "snippet": ", ".join(r.replace("_", " ") for r in row["roles"]) or None, "match": "exact"})

    if "record" in wanted:
        rows, docs = records.rows_for(matter, p, q=q, sort="updated", order="desc")
        if records.readable_kinds(matter, p):
            searched.append("record")
        for row in rows[:limit]:
            v = records._view(row, docs)
            exact.append({"type": "record", "uid": v["record_uid"], "kind": v["kind"], "kind_label": v["kind_label"],
                          "title": v["title"], "snippet": _clip(v["body"], q), "date": v["date"],
                          "state": v["state"], "match": "exact"})

    if "draft" in wanted:
        probe = res.in_matter(matter, "artifact", feature="drafting")
        if guard.check("artifact.view", probe, who=p).allowed:
            from Backend.retention.service import listed

            searched.append("draft")
            where, params = guard.scope("artifact", "view", "a", who=p)
            for row in fetch_all(
                    f"SELECT a.artifact_uid::text AS uid, a.title, a.artifact_type, a.updated_at FROM "
                    f"workspace_artifacts a WHERE {where} AND a.matter_id = %s AND {listed('a')} "
                    f"AND (a.title ILIKE %s OR a.content ILIKE %s) ORDER BY a.updated_at DESC LIMIT %s",
                    [*params, matter.id, like, like, limit]):
                exact.append({"type": "draft", "uid": row["uid"], "title": row["title"],
                              "snippet": str(row.get("artifact_type") or "").replace("_", " ") or None,
                              "match": "exact"})

    for kind, section in (("task", "tasks"), ("note", "notes")):
        if kind in wanted and can(section):
            searched.append(kind)
            got = fetch_one("SELECT COALESCE(metadata -> %s, '[]'::jsonb) AS items FROM workspace_matters "
                            "WHERE id = %s", [section, matter.id])
            for item in (got or {}).get("items") or []:
                if not isinstance(item, dict):
                    continue
                text = " ".join(str(item.get(k) or "") for k in ("title", "body", "note"))
                if low in text.casefold():
                    exact.append({"type": kind, "uid": str(item.get("id")),
                                  "title": item.get("title") or (item.get("body") or "")[:80] or kind.capitalize(),
                                  "snippet": _clip(item.get("body") or item.get("note"), q), "match": "exact"})

    if "research" in wanted:
        probe = res.in_matter(matter, "session", feature="research")
        if guard.check("session.view", probe, who=p).allowed:
            from Backend.retention.service import listed

            searched.append("research")
            where, params = guard.scope("session", "view", "s", who=p)
            for row in fetch_all(
                    f"SELECT s.session_uid::text AS uid, s.title, s.session_type FROM workspace_sessions s "
                    f"WHERE {where} AND s.matter_id = %s AND {listed('s')} AND s.title ILIKE %s "
                    f"ORDER BY s.updated_at DESC LIMIT %s", [*params, matter.id, like, limit]):
                exact.append({"type": "research", "uid": row["uid"], "title": row["title"],
                              "snippet": row.get("session_type"), "match": "exact"})

    by_type: dict[str, int] = {}
    for hit in exact:
        by_type[hit["type"]] = by_type.get(hit["type"], 0) + 1
    return {"matter_uid": matter.uid, "query": q, "exact": exact, "semantic": by_meaning,
            "counts": {"exact": len(exact), "semantic": len(by_meaning), "by_type": by_type},
            # What was looked through, and what was not and why: a search that
            # found nothing must be able to say where it did not look.
            "searched": searched, "not_searched": not_searched}
