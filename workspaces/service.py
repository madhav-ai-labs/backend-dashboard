from __future__ import annotations

from typing import Any

from Backend.authz import engine, guard, registry, resources as res
from Backend.db import db_cursor, execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.notifications import producers
from Backend.services.audit import audit_event
from Backend.auth.context import get_current_context


def _visible_filter(column: str = "id", verb: str = "view") -> tuple[str, list[Any]]:
    """The matters the caller may `verb` and that belong in a list, as a WHERE
    fragment on `column`. A matter scheduled for deletion is in no list."""
    from Backend.retention.service import listed

    ids = guard.visible_matters(verb)
    if ids is None:
        return listed(), []
    return f"{column} = ANY(%s) AND {listed()}", [ids]


def create_workspace(title: str, description: str | None = None, court_name: str | None = None,
                     case_number: str | None = None, client_name: str | None = None,
                     metadata: dict[str, Any] | None = None, classification: str | None = None) -> dict[str, Any]:
    """Create a matter in the current context.

    In an organization the matter belongs to the organization, and its creator
    becomes responsible for it (an assignment, not ownership) in the same
    transaction. In a Personal context it belongs to its owner.
    """
    from Backend.authz.admin import assign_creator

    from Backend.authz import entitlements
    from Backend.retention.service import listed

    p = guard.principal()
    guard.require_capability("matter.create", who=p)
    # The plan's count of matters. Counted as the lists count them: one that is
    # deleted, or scheduled to be, no longer takes a place.
    in_use = fetch_one(f"SELECT count(*) AS n FROM workspace_matters WHERE organization_id = %s AND {listed()}",
                       [p.org_id])["n"]
    entitlements.require_within(
        "casespaces", int(in_use), who=p,
        message="This plan includes {limit} matters and {used} are in use. Delete one, or change the plan, "
                "to add another.")
    classification = classification or "internal"
    if classification not in registry.CLASSIFICATIONS:
        raise ValueError("Unknown classification.")
    if not p.personal_owner and not registry.at_most(classification, p.snapshot.rules.get("clearance")):
        # Nobody files a matter above their own clearance: they could not open it.
        raise ValueError("You can't classify a matter above your own clearance.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO workspace_matters(organization_id, created_by_user_id, title, description, court_name,
                                          case_number, client_name, metadata, classification)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, matter_uid::text, organization_id, created_by_user_id, title, description, court_name,
                      case_number, client_name, status, classification, metadata, created_at, updated_at
            """,
            [p.org_id, p.user_id, title, description, court_name, case_number, client_name,
             as_jsonb(metadata or {}), classification],
        )
        matter = dict(cur.fetchone())
        assign_creator(cur, p.org_id, int(matter["id"]), p.user_id)
        _record_columns(cur, int(matter["id"]), int(p.org_id),
                        {"title": title, "description": description, "court_name": court_name,
                         "case_number": case_number, "client_name": client_name},
                        actor_id=p.user_id, created=True)
    audit_event("workspace.create", "workspace_matter", matter["id"], organization_id=p.org_id, user_id=p.user_id,
                metadata={"matter_uid": matter["matter_uid"]})
    created = to_jsonable(matter)
    producers.matter_created(created)
    return created


#: The matter's own columns that are also fields of its recorded context.
_CONTEXT_COLUMNS = ("title", "description", "court_name", "case_number", "client_name")


def _record_columns(cur, matter_id: int, organization_id: int, changed: dict[str, Any], *,
                    actor_id: int | None, created: bool = False) -> None:
    """A title or a court typed here is a fact about the matter like any other:
    it gets a source and a history (`casespace/facts.sync_columns`), in the same
    transaction as the change. A deployment without the CaseSpace tables skips
    this and works as it always did."""
    from Backend.casespace import facts

    if facts.available():
        facts.sync_columns(cur, matter_id, organization_id,
                           {k: v for k, v in changed.items() if k in _CONTEXT_COLUMNS},
                           actor_id=actor_id, created=created)


#: What `include=` may ask `list_workspaces` to add. Opt-in, because the matter
#: list is also what the nav badge and every picker reads, and none of them
#: should pay for a projection one screen wants.
LIST_INCLUDES = ("document_count",)


def list_workspaces(status: str | None = None, limit: int = 50, offset: int = 0,
                    include: tuple[str, ...] | list[str] = ()) -> list[dict[str, Any]]:
    """The matters the caller may open in this context — never "all, then hide"."""
    ctx = get_current_context()
    visible, visible_params = _visible_filter()
    params: list[Any] = [ctx["organization_id"], *visible_params]
    where = f"organization_id = %s AND {visible}"
    if status:
        where += " AND status = %s"
        params.append(status)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT id, matter_uid::text, title, description, court_name, case_number, client_name, status,
               classification, metadata, created_at, updated_at
        FROM workspace_matters
        WHERE {where}
        ORDER BY updated_at DESC NULLS LAST, created_at DESC
        LIMIT %s OFFSET %s
        """,
        params,
    )
    p = guard.principal()
    matters = res.matters_by_id([int(r["id"]) for r in rows])
    out = []
    for row in rows_to_jsonable(rows):
        # The list carries metadata sections too; only the readable ones.
        m = matters.get(int(row["id"]))
        meta = row.get("metadata") or {}
        row["metadata"] = {k: v for k, v in meta.items()
                           if m is not None and engine.authorize(p, "section.view", res.section(m, k)).allowed}
        out.append(row)
    if "document_count" in include and out:
        # One grouped query for the whole page, not one per matter. Imported
        # here because `documents.service` pulls the parser and the chunker in
        # with it, and the matter list must not carry that at import time.
        from Backend.documents.service import count_documents_by_matter

        counts = count_documents_by_matter([r["matter_uid"] for r in out])
        for row in out:
            row["document_count"] = counts.get(row["matter_uid"], 0)
    return out


def count_workspaces(status: str | None = None) -> int:
    """
    How many matters the caller can open in this context -- exactly.

    The same WHERE as `list_workspaces` with no LIMIT and no row transfer.
    """
    ctx = get_current_context()
    visible, visible_params = _visible_filter()
    params: list[Any] = [ctx["organization_id"], *visible_params]
    where = f"organization_id = %s AND {visible}"
    if status:
        where += " AND status = %s"
        params.append(status)
    row = fetch_one(f"SELECT COUNT(*) AS count FROM workspace_matters WHERE {where}", params)
    return int(row["count"]) if row else 0


def get_workspace(matter_uid: str) -> dict[str, Any] | None:
    """The matter row. Callers authorize first (the router does, per action)."""
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT id, matter_uid::text, organization_id, created_by_user_id, title, description, court_name,
               case_number, client_name, status, classification, metadata, created_at, updated_at
        FROM workspace_matters
        WHERE matter_uid::text = %s AND organization_id = %s
        """,
        [matter_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def readable_workspace(matter_uid: str) -> dict[str, Any] | None:
    """The matter as the caller may see it: metadata sections they cannot read are empty."""
    ws = get_workspace(matter_uid)
    if not ws:
        return None
    p = guard.principal()
    matter = res.matter(matter_uid)
    meta = ws.get("metadata") or {}
    ws["metadata"] = {k: v for k, v in meta.items()
                      if engine.authorize(p, "section.view", res.section(matter, k)).allowed}
    return ws


def update_workspace_fields(
    matter_uid: str,
    *,
    title: str | None = None,
    description: str | None = None,
    court_name: str | None = None,
    case_number: str | None = None,
    client_name: str | None = None,
    status: str | None = None,
    classification: str | None = None,
) -> dict[str, Any] | None:
    """Update a matter's own columns. Only the fields supplied are touched."""
    ctx = get_current_context()
    sets: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("title", title),
        ("description", description),
        ("court_name", court_name),
        ("case_number", case_number),
        ("client_name", client_name),
        ("status", status),
        ("classification", classification),
    ):
        if value is not None:
            sets.append(f"{column} = %s")
            params.append(value)
    if not sets:
        return get_workspace(matter_uid)

    params.extend([matter_uid, ctx["organization_id"]])
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"""
            UPDATE workspace_matters
            SET {", ".join(sets)}, updated_at = NOW()
            WHERE matter_uid::text = %s AND organization_id = %s
            RETURNING id, matter_uid::text, title, description, court_name, case_number, client_name, status,
                      classification, metadata, created_at, updated_at
            """,
            params,
        )
        row = cur.fetchone()
        if row:
            _record_columns(cur, int(row["id"]), int(ctx["organization_id"]),
                            {"title": title, "description": description, "court_name": court_name,
                             "case_number": case_number, "client_name": client_name},
                            actor_id=int(ctx["user_id"]) if ctx.get("user_id") is not None else None)
        if row and classification is not None:
            # Who can open the matter may have changed.
            from Backend.authz.principal import bump_versions

            bump_versions(cur, f"org:{ctx['organization_id']}")
    if not row:
        return None
    audit_event(
        "workspace.update",
        "workspace_matter",
        row["id"],
        organization_id=int(ctx["organization_id"]),
        user_id=int(ctx["user_id"]),
        metadata={"matter_uid": matter_uid, "fields": [s.split(" =")[0] for s in sets]},
    )
    return to_jsonable(row)


def delete_workspace(matter_uid: str, *, reason: str = "") -> dict[str, Any]:
    """Schedule a matter, and everything in it, for deletion.

    It used to remove the matter row and leave its documents, drafts and
    sessions behind, detached and still readable — "deleted" on the screen and
    intact in the database. Now it is a tracked request (`retention/deletion`):
    the matter and its contents are hidden at once, can be restored until the
    grace period ends, and are then removed from every store a copy lives in.
    A legal hold refuses it. Authorized there, with the `delete` verb.
    """
    from Backend.retention import deletion

    return deletion.request(guard.principal(), "matter", matter_uid, reason=reason)


def update_workspace_metadata(matter_uid: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    ctx = get_current_context()
    rows = execute(
        """
        UPDATE workspace_matters
        SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb,
            updated_at = NOW()
        WHERE matter_uid::text = %s AND organization_id = %s
        RETURNING id, matter_uid::text, title, description, court_name, case_number, client_name, status,
                  classification, metadata, created_at, updated_at
        """,
        [as_jsonb(patch), matter_uid, ctx["organization_id"]],
        returning=True,
    )
    return to_jsonable(rows[0]) if rows else None


def _readable_sections(p, matter, names) -> set[str]:
    return {n for n in names if engine.authorize(p, "section.view", res.section(matter, n)).allowed}


def get_workspace_sections(matter_uid: str, *, principal=None, matter=None) -> dict[str, Any]:
    """The matter's metadata sections. Sections the caller cannot read come back empty."""
    ws = get_workspace(matter_uid)
    if not ws:
        return {}
    p = principal or guard.principal()
    matter = matter or res.matter(matter_uid)
    metadata = ws.get("metadata") or {}
    names = ("tasks", "filings", "notes", "timeline", "issues", "evidence_map", "contradictions", "hearing_prep",
             "verification_report", "saved_cases", "saved_paragraphs")
    readable = _readable_sections(p, matter, names)

    def value(name: str, empty: Any) -> Any:
        return metadata.get(name, empty) if name in readable else empty

    return {
        # `tasks` and `filings` were missing here, so the frontend had to fetch
        # the whole matter alongside this endpoint just to read them.
        "tasks": value("tasks", []),
        "filings": value("filings", []),
        "notes": value("notes", []),
        "timeline": value("timeline", []),
        "issues": value("issues", []),
        "evidence_map": value("evidence_map", []),
        "contradictions": value("contradictions", []),
        "hearing_prep": value("hearing_prep", []),
        "verification_report": value("verification_report", {}),
        "saved_cases": value("saved_cases", []),
        "saved_paragraphs": value("saved_paragraphs", []),
    }


def add_section_item(matter_uid: str, section: str, item: dict[str, Any]) -> dict[str, Any] | None:
    ws = get_workspace(matter_uid)
    if not ws:
        return None
    metadata = ws.get("metadata") or {}
    current = metadata.get(section)
    if not isinstance(current, list):
        current = []
    current.append(item)
    # Only the section being added to is written back.
    return update_workspace_metadata(matter_uid, {section: current})


def _probe(p, matter, feature: str):
    """A place in the matter where `feature` work would live."""
    rtype = {"calendar": "event", "drafting": "artifact", "documents": "document",
             "evidence": "document", "strategy": "document", "research": "session"}.get(feature)
    if rtype is None:
        return "section", res.section(matter, feature)
    return rtype, res.in_matter(matter, rtype, feature=feature)


def get_workspace_detail(matter_uid: str) -> dict[str, Any] | None:
    """
    Everything the Matter Cabin needs, in one round trip — as far as the caller
    may see it. Each panel is filled only when the caller can read that feature.

    Deliberately returns RAW domain data — arrays, counts, timestamps — and not
    the shape the Cabin renders. Chips, badges, labels and colours are the
    frontend's vocabulary; `lib/api-mappers` assembles the view model from this.
    """
    ws = get_workspace(matter_uid)
    if not ws:
        return None

    from Backend.retention.service import listed

    p = guard.principal()
    matter = res.matter(matter_uid)
    guard.require("matter.view", matter, who=p)
    org = p.org_id
    metadata = ws.get("metadata") or {}
    matter_id = ws["id"]

    def can(feature: str, verb: str = "view") -> bool:
        rtype, probe = _probe(p, matter, feature)
        return engine.authorize(p, f"{rtype}.{verb}", probe).allowed

    upcoming: list = []
    past: list = []
    if can("calendar"):
        ev_scope, ev_params = guard.scope("event", "view", "e", who=p)
        # Next upcoming and most recent past event, for the status cards.
        upcoming = fetch_all(
            f"""
            SELECT e.event_uid::text, e.title, e.event_type, e.status, e.starts_at, e.ends_at, e.all_day, e.location
            FROM workspace_events e
            WHERE e.matter_id = %s AND e.starts_at >= NOW() AND {ev_scope} AND {listed('e')}
            ORDER BY e.starts_at ASC
            LIMIT 5
            """,
            [matter_id, *ev_params],
        )
        past = fetch_all(
            f"""
            SELECT e.event_uid::text, e.title, e.event_type, e.status, e.starts_at
            FROM workspace_events e
            WHERE e.matter_id = %s AND e.starts_at < NOW() AND {ev_scope} AND {listed('e')}
            ORDER BY e.starts_at DESC
            LIMIT 5
            """,
            [matter_id, *ev_params],
        )

    art_scope, art_params = guard.scope("artifact", "view", "a", who=p)
    artifacts = fetch_all(
        f"""
        SELECT a.artifact_uid::text, a.title, a.artifact_type, a.status, a.workflow_state, a.classification,
               a.updated_at
        FROM workspace_artifacts a
        WHERE a.matter_id = %s AND {art_scope} AND {listed('a')}
        ORDER BY a.updated_at DESC NULLS LAST
        LIMIT 20
        """,
        [matter_id, *art_params],
    )

    doc_scope, doc_params = guard.scope("document", "view", "d", who=p)
    documents = fetch_one(
        f"""
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE d.document_type IN ('court_order', 'judgment')) AS orders
        FROM workspace_documents d
        WHERE d.matter_id = %s AND {doc_scope} AND {listed('d')}
        """,
        [matter_id, *doc_params],
    ) or {"total": 0, "orders": 0}

    # The people working on this matter: its participants, not the whole firm.
    if p.personal_owner:
        team = fetch_all("SELECT user_uid::text, full_name, email, 'owner' AS role FROM app_users WHERE id = %s",
                         [p.user_id])
    else:
        team = fetch_all(
            """
            SELECT DISTINCT ON (u.id) u.user_uid::text, u.full_name, u.email, a.assignment_role AS role
            FROM matter_assignments a
            LEFT JOIN team_members tm ON a.subject_type = 'team' AND tm.team_id = a.subject_id
            JOIN app_users u ON u.id = CASE WHEN a.subject_type = 'user' THEN a.subject_id ELSE tm.user_id END
            JOIN organization_members om ON om.user_id = u.id AND om.organization_id = a.organization_id
                                        AND om.status = 'active'
            WHERE a.organization_id = %s AND a.matter_id = %s AND a.status = 'active'
              -- A walled participant is not on the team, whatever the assignment says.
              AND NOT EXISTS (
                  SELECT 1 FROM ethical_walls w JOIN ethical_wall_members wm ON wm.wall_id = w.id
                  LEFT JOIN team_members wt ON wm.subject_type = 'team' AND wt.team_id = wm.subject_id
                  WHERE w.organization_id = a.organization_id AND w.status = 'active'
                    AND w.scope_type = 'matter' AND w.matter_id = a.matter_id
                    AND u.id = CASE WHEN wm.subject_type = 'user' THEN wm.subject_id ELSE wt.user_id END)
            ORDER BY u.id, (a.assignment_role = 'responsible') DESC
            LIMIT 50
            """,
            [org, matter_id],
        )

    # The AI brief lives in the existing enrichment table. It stays empty until
    # the LLM phase; the panel renders its own empty state meanwhile.
    brief = None
    if can("strategy"):
        try:
            brief = fetch_one(
                """
                SELECT content, status, model_name, updated_at
                FROM llm_case_enrichments
                WHERE case_uid = %s AND enrichment_type = 'matter_brief'
                ORDER BY updated_at DESC NULLS LAST
                LIMIT 1
                """,
                [matter_uid],
            )
        except Exception:
            brief = None

    from Backend.authz.router import feature_verbs

    readable = _readable_sections(p, matter, set(metadata) | {"tasks", "filings", "key_facts", "tags",
                                                              "shared_with"})
    visible_ws = dict(ws)
    visible_ws["metadata"] = {k: v for k, v in metadata.items() if k in readable}
    return {
        "matter": to_jsonable(visible_ws),
        "sections": get_workspace_sections(matter_uid, principal=p, matter=matter),
        # Free-form metadata arrays the Cabin panels read directly.
        "tasks": metadata.get("tasks", []) if "tasks" in readable else [],
        "filings": metadata.get("filings", []) if "filings" in readable else [],
        "key_facts": metadata.get("key_facts", []) if "key_facts" in readable else [],
        "tags": metadata.get("tags", []) if "tags" in readable else [],
        "shared_with": metadata.get("shared_with", []) if "shared_with" in readable else [],
        "events": {
            "upcoming": rows_to_jsonable(upcoming),
            "past": rows_to_jsonable(past),
        },
        "artifacts": rows_to_jsonable(artifacts),
        "documents": to_jsonable(documents),
        "team": rows_to_jsonable(team),
        "brief": to_jsonable(brief) if brief else None,
        # What the caller may do here, for shaping the Cabin. Every action is
        # still authorized on the server when it is taken.
        "access": {
            "features": feature_verbs(p, matter),
            "matter_verbs": sorted(engine.effective_verbs(p, matter)),
            "owner": ({"type": "personal", "name": "Personal"} if p.context.personal
                      else {"type": "organization", "name": p.context.name}),
            "classification": matter.classification,
            "viewer_uid": p.user_uid,
        },
    }


def list_practice_items(
    section: str,
    *,
    status: str = "all",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """
    One metadata array flattened across the matters the caller may read,
    newest matter first.

    Tasks and notes live inside each matter's `metadata`, but the practice-level
    screens (`/workspace/tasks`, `/workspace/notes`) and the Dashboard show them
    across the whole practice. Only matters where the caller can read this
    section contribute — the roll-up never widens access.

    Each item carries its owning matter, which is not decoration -- the screens
    write edits back through the per-item endpoints, and those are addressed by
    `matter_uid`.

    `status` applies only to sections whose items have a `done` flag (tasks).
    """
    ctx = get_current_context()
    p = guard.principal()
    visible, visible_params = _visible_filter()
    rows = fetch_all(
        f"""
        SELECT id, matter_uid::text, title AS matter_title,
               COALESCE(metadata -> %s, '[]'::jsonb) AS items
        FROM workspace_matters
        WHERE organization_id = %s AND {visible}
        ORDER BY updated_at DESC NULLS LAST
        """,
        [section, ctx["organization_id"], *visible_params],
    )
    matters = res.matters_by_id([int(r["id"]) for r in rows])
    rows = [r for r in rows
            if engine.authorize(p, "section.view", res.section(matters[int(r["id"])], section)).allowed]

    out: list[dict[str, Any]] = []
    for row in rows_to_jsonable(rows):
        items = row.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            done = item.get("done") is True
            if status == "open" and done:
                continue
            if status == "done" and not done:
                continue
            out.append(
                {
                    **item,
                    "matter_uid": row.get("matter_uid"),
                    "matter_title": row.get("matter_title"),
                }
            )
            if len(out) >= limit:
                return out
    return out


def list_practice_tasks(status: str = "open", limit: int = 100) -> list[dict[str, Any]]:
    """Outstanding tasks across every readable matter. See `list_practice_items`."""
    return list_practice_items("tasks", status=status, limit=limit)
