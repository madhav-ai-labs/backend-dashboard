from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.auth.context import get_current_context
from Backend.sessions.memory_bridge import send_message_to_memory

# A research session belongs to its context. Inside a matter it follows the
# matter's research access; outside one it is its author's own history.


def create_session(title: str, session_type: str = "research", matter_uid: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = get_current_context()
    matter = guard.create_in("session", matter_uid, feature="research")
    rows = execute(
        """
        INSERT INTO workspace_sessions(organization_id, matter_id, user_id, title, session_type, status, metadata)
        VALUES (%s, %s, %s, %s, %s, 'active', %s)
        RETURNING id, session_uid::text, organization_id, matter_id, user_id, title, session_type, status, classification, metadata, created_at, updated_at
        """,
        [ctx["organization_id"], matter.id if matter else None, ctx["user_id"], title, session_type,
         as_jsonb(metadata or {})],
        returning=True,
    )
    return to_jsonable(rows[0])


def create_session_with_messages(title: str, session_type: str, metadata: dict[str, Any] | None,
                                 messages: list[dict[str, Any]]) -> dict[str, Any]:
    """A session and what was said in it, written together or not at all.

    For a caller that records a finished exchange (Study Mode: a question and
    its answer). Made in two steps, the session is visible for a moment with
    nothing in it, and a process that dies in between leaves it that way.
    Always outside a matter, in the caller's own context.
    """
    from Backend.db import db_cursor

    ctx = get_current_context()
    guard.create_in("session", None, feature="research")
    org, user = int(ctx["organization_id"]), int(ctx["user_id"])
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO workspace_sessions(organization_id, matter_id, user_id, title, session_type, status, metadata)
            VALUES (%s, NULL, %s, %s, %s, 'active', %s)
            RETURNING id, session_uid::text, organization_id, matter_id, user_id, title, session_type, status,
                      classification, metadata, created_at, updated_at
            """,
            [org, user, title, session_type, as_jsonb(metadata or {})],
        )
        session = dict(cur.fetchone())
        for message in messages:
            cur.execute(
                "INSERT INTO workspace_messages(session_id, organization_id, user_id, role, content, evidence, metadata) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [session["id"], org, user, message["role"], message.get("content") or "",
                 as_jsonb(message.get("evidence") or []), as_jsonb(message.get("metadata") or {})],
            )
    return to_jsonable(session)


#: What a session may be. `session_type` used to be free text: a typo made a row
#: no screen would ever list under its own heading, and nothing said so.
#: `case_analysis` and `draft` are older spellings of `case` and `drafting`
#: that rows already carry; `study` is written by Study Mode itself.
SESSION_TYPES: tuple[str, ...] = ("research", "case", "case_analysis", "drafting", "draft", "database", "boolean",
                                  "study", "chat")

#: What a session is *about*, in the order that identifies it best: the judgment,
#: the draft, the query — and failing all three, its title. Two records of the
#: same kind about the same subject are the same piece of work.
_SUBJECT_KEYS = ("case_uid", "artifact_uid", "query")
_SUBJECT_SQL = ("lower(regexp_replace(btrim(COALESCE(NULLIF(s.metadata->>'case_uid', ''), "
                "NULLIF(s.metadata->>'artifact_uid', ''), NULLIF(s.metadata->>'query', ''), s.title)), "
                "'\\s+', ' ', 'g'))")


def _subject(title: str, metadata: dict[str, Any]) -> str:
    for key in _SUBJECT_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split()).lower()
    return " ".join((title or "").split()).lower()


def record_session(title: str, session_type: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Note a piece of work in the caller's own history, once.

    `create_session` only ever inserts, so a client that wanted "one entry per
    piece of work" had to read before it wrote, and could not move an existing
    entry's time at all. This is the idempotent form: the first record of a
    subject makes the entry, and every later one brings that same entry back to
    the top (`updated_at`) with its latest title. Sending it twice — a double
    click, a second tab, a retried request — is the same as sending it once.

    Always outside a matter: this is the person's own history, and a session
    inside a matter is readable by the matter's team. An entry that was deleted
    is not brought back by repeating the work; a new one is made.
    """
    from Backend.db import db_cursor
    from Backend.retention.service import listed

    ctx = get_current_context()
    guard.create_in("session", None, feature="research")
    metadata = dict(metadata or {})
    org, user = int(ctx["organization_id"]), int(ctx["user_id"])
    subject = _subject(title, metadata)
    columns = ("id, session_uid::text, organization_id, matter_id, user_id, title, session_type, status, "
               "classification, metadata, created_at, updated_at")
    with db_cursor(commit=True) as cur:
        # workspace_sessions is not this service's table to add a unique index
        # to, so two records of the same subject are kept apart by a lock that
        # lasts as long as this transaction.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    [f"session-record:{org}:{user}:{session_type}:{subject}"])
        cur.execute(
            f"""
            SELECT s.id FROM workspace_sessions s
            WHERE s.organization_id = %s AND s.user_id = %s AND s.matter_id IS NULL AND s.session_type = %s
              AND {listed('s')} AND {_SUBJECT_SQL} = %s
            ORDER BY s.updated_at DESC NULLS LAST, s.id DESC LIMIT 1
            """,
            [org, user, session_type, subject],
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                f"UPDATE workspace_sessions SET title = %s, metadata = COALESCE(metadata, '{{}}'::jsonb) || %s, "
                f"updated_at = NOW() WHERE id = %s RETURNING {columns}",
                [title, as_jsonb(metadata), existing["id"]],
            )
        else:
            cur.execute(
                f"INSERT INTO workspace_sessions(organization_id, matter_id, user_id, title, session_type, status, metadata) "
                f"VALUES (%s, NULL, %s, %s, %s, 'active', %s) RETURNING {columns}",
                [org, user, title, session_type, as_jsonb(metadata)],
            )
        row = cur.fetchone()
    return {**to_jsonable(dict(row)), "recorded": "updated" if existing else "created"}


def delete_session(session_uid: str) -> dict[str, Any]:
    """Remove a session from history: hidden at once, purged when its grace period ends.

    Through the same deletion walk as a matter or a draft, because it is the
    same promise — restorable until the date, then gone with its messages and
    whatever it recorded (`retention/service.py`) — and the same refusals: an
    item under a legal hold is preserved and says so (409).
    """
    from Backend.retention import deletion

    return deletion.request(guard.current_principal(), "session", session_uid, reason="removed from history")


def _without_removed_drafts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the link to a draft that is no longer there.

    A drafting session points at its draft (`metadata.artifact_uid`), and
    outlives it: the draft can be deleted and purged while the history entry
    stays. A client following the uid would open nothing. So a draft that has
    been deleted is not named: the uid goes, and `artifact_removed` says why
    the entry has nothing to open.
    """
    from Backend.retention.service import listed

    wanted = {str((r.get("metadata") or {}).get("artifact_uid")) for r in rows
              if isinstance(r.get("metadata"), dict) and r["metadata"].get("artifact_uid")}
    if not wanted:
        return rows
    ctx = get_current_context()
    live = {r["uid"] for r in fetch_all(
        f"SELECT a.artifact_uid::text AS uid FROM workspace_artifacts a "
        f"WHERE a.organization_id = %s AND a.artifact_uid::text = ANY(%s) AND {listed('a')}",
        [ctx["organization_id"], sorted(wanted)])}
    for row in rows:
        meta = row.get("metadata")
        if isinstance(meta, dict) and meta.get("artifact_uid") and str(meta["artifact_uid"]) not in live:
            row["metadata"] = {**{k: v for k, v in meta.items() if k != "artifact_uid"}, "artifact_removed": True}
    return rows


def _session_filters(matter_uid: str | None, session_type: str | None = None) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    from Backend.retention.service import listed

    scope_sql, params = guard.scope("session", "view", "s")
    where = f"{scope_sql} AND {listed('s')}"
    if matter_uid:
        where += " AND m.matter_uid::text = %s"
        params = [*params, matter_uid]
    if session_type:
        # The column is `session_type`, not "mode": a caller filtering on a name
        # the API does not have got every session back and looked like it had
        # filtered, because an unknown query parameter is dropped in silence.
        where += " AND s.session_type = %s"
        params = [*params, session_type]
    return where, list(params)


def count_sessions(matter_uid: str | None = None, session_type: str | None = None) -> int:
    """An exact count for a nav badge -- no rows, no limit."""
    where, params = _session_filters(matter_uid, session_type)
    row = fetch_one(
        f"""
        SELECT COUNT(*) AS count
        FROM workspace_sessions s
        LEFT JOIN workspace_matters m ON m.id = s.matter_id
        WHERE {where}
        """,
        params,
    )
    return int(row["count"]) if row else 0


def list_sessions(matter_uid: str | None = None, limit: int = 50, offset: int = 0,
                  session_type: str | None = None) -> list[dict[str, Any]]:
    where, params = _session_filters(matter_uid, session_type)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT s.id, s.session_uid::text, s.title, s.session_type, s.status, s.classification, s.metadata,
               s.created_at, s.updated_at, m.matter_uid::text, m.title AS matter_title
        FROM workspace_sessions s
        LEFT JOIN workspace_matters m ON m.id = s.matter_id
        WHERE {where}
        ORDER BY s.updated_at DESC NULLS LAST, s.created_at DESC, s.id DESC
        LIMIT %s OFFSET %s
        """,
        params,
    )
    return _without_removed_drafts(rows_to_jsonable(rows))


def get_session(session_uid: str, verb: str = "view") -> dict[str, Any] | None:
    """The session, if the caller may `verb` it (otherwise AccessDenied → 404)."""
    guard.session_or_404(session_uid, verb)
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT s.id, s.session_uid::text, s.organization_id, s.matter_id, s.user_id, s.title, s.session_type,
               s.status, s.classification, s.metadata, s.created_at, s.updated_at,
               m.matter_uid::text, m.title AS matter_title
        FROM workspace_sessions s
        LEFT JOIN workspace_matters m ON m.id = s.matter_id
        WHERE s.session_uid::text = %s AND s.organization_id = %s
        """,
        [session_uid, ctx["organization_id"]],
    )
    return _without_removed_drafts([to_jsonable(row)])[0] if row else None


def add_message(session_uid: str, role: str, content: str, evidence: list[dict[str, Any]] | None = None, metadata: dict[str, Any] | None = None, *, send_to_memory_now: bool = False) -> dict[str, Any] | None:
    ctx = get_current_context()
    session = get_session(session_uid, "edit")
    if not session:
        return None
    rows = execute(
        """
        INSERT INTO workspace_messages(session_id, organization_id, user_id, role, content, evidence, metadata)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id, session_id, organization_id, user_id, role, content, evidence, metadata, created_at
        """,
        [session["id"], ctx["organization_id"], ctx["user_id"], role, content, as_jsonb(evidence or []), as_jsonb(metadata or {})],
        returning=True,
    )
    execute("UPDATE workspace_sessions SET updated_at = NOW() WHERE id = %s", [session["id"]])
    msg = to_jsonable(rows[0])
    if send_to_memory_now:
        msg["memory_bridge"] = send_message_to_memory(session_uid, role, content, metadata)
    else:
        msg["memory_bridge"] = {"queued": True, "stored": None}
    return msg


def get_messages(session_uid: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    session = get_session(session_uid)
    if not session:
        return []
    rows = fetch_all(
        """
        SELECT id, role, content, evidence, metadata, created_at
        FROM workspace_messages
        WHERE session_id = %s AND organization_id = %s
        ORDER BY created_at ASC, id ASC
        LIMIT %s OFFSET %s
        """,
        [session["id"], session["organization_id"], limit, offset],
    )
    return rows_to_jsonable(rows)


def forget_document(document_uid: str, organization_id: int) -> int:
    """Remove what was quoted from a document out of the answers that kept it.

    A study answer keeps the passages it rested on, so that it can be reopened
    with them. When one of those passages came from a file the person attached,
    and that file is purged, its words must not live on in the conversation.
    The passage stays as a numbered source with nothing in it, marked removed,
    so the answer's references still resolve and a reader is told why it is
    empty. Called by the deletion walk (`retention/deletion.py`), which runs
    with no signed-in person: the organization is the purged document's own.
    """
    import json

    rows = fetch_all("SELECT id, evidence FROM workspace_messages WHERE organization_id = %s AND evidence @> %s::jsonb",
                     [organization_id, json.dumps([{"document_uid": str(document_uid)}])])
    removed = 0
    for row in rows:
        kept = []
        for item in row.get("evidence") or []:
            if isinstance(item, dict) and item.get("document_uid") == str(document_uid) and not item.get("removed"):
                item = {**item, "text": "", "removed": True}
                removed += 1
            kept.append(item)
        execute("UPDATE workspace_messages SET evidence = %s WHERE id = %s", [as_jsonb(kept), row["id"]])
    return removed


def branch_session(session_uid: str, title: str | None = None) -> dict[str, Any] | None:
    original = get_session(session_uid)
    if not original:
        return None
    meta = original.get("metadata") or {}
    meta = {**meta, "branched_from": session_uid}
    # A branch is a new session where the original lives; creating it there is
    # authorized in its own right.
    return create_session(title or f"Branch of {original['title']}", original.get("session_type") or "research", original.get("matter_uid"), meta)
