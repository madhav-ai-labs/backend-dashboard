"""Hearings: what was expected, what happened, what the court directed, what is next.

    sync_calendar(cur, matter, record_uid)        keep the calendar entry in step
    ensure_scheduled(cur, matter, date, ...)      there is a hearing on the next date
    outcome_preview(matter_uid, record_uid, text) read a lawyer's note of what happened
    record_outcome(matter_uid, record_uid, ...)   save it, as reviewed
    prepare(matter_uid, record_uid)               what bears on an upcoming hearing
    order_from_document(cur, matter, passages)    an uploaded order becomes an order

A hearing is a record (`casespace/records.py`), not a calendar entry. The
calendar entry is its mirror: made, moved and removed with it, so the calendar
a lawyer already uses shows the hearing without anyone entering it twice.

**Recording what happened is the lawyer's act, in two steps.** They write what
happened in their own words. `outcome_preview` reads the note with fixed
patterns — the date the matter is next listed, what the court directed, what
was left for whom — and returns it laid out for review. It saves nothing. They
correct it and `record_outcome` saves exactly what they sent: the hearing's
outcome, the next date as the matter's next hearing, a scheduled hearing on
that date, and the tasks they kept. Nothing a pattern found reaches the matter
without passing through their hands.

**No recording of court.** Nothing here listens to or records a hearing. What
a hearing record holds is what a lawyer typed or a document said.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import facts, fields, links, records
from Backend.casespace.facts import Candidate, ContextError
from Backend.casespace.fields import FieldError
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.documents import classifier

_DATE = (r"(\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{1,2}-\d{1,2}|"
         r"\d{1,2}(?:st|nd|rd|th)?[\s,.-]+[A-Za-z]{3,9}\.?(?:[\s,.-]+\d{4})?|"
         r"[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?)")
#: "listed for 28 October", "adjourned to 3.11.2026", "next date 12 Nov 2026".
_NEXT = re.compile(r"(?i)\b(?:re-?listed|listed|list(?: the matter)?|posted|adjourned|fixed|renotified|"
                   r"next (?:date|hearing)(?: of hearing)?(?: is| on| fixed)?|to come up|put up|stands over)"
                   r"(?:\s+(?:the\s+matter|for\s+\w+(?:\s+\w+)?|again|now|is))*\s*(?:on|for|to|:|-)?\s*" + _DATE)
_DIRECTION = re.compile(r"(?i)\b(directed|shall|is to|are to|to file|granted\b.*\btime|ordered|undertook|"
                        r"to be filed|to place on record|to produce|to appear|liberty)\b")
_OBSERVATION = re.compile(r"(?i)\bcourt\s+(observed|noted|asked|remarked|enquired|inquired|indicated|expressed|heard)\b")
_OURS = re.compile(r"(?i)\b(we|us|our|petitioner|applicant|appellant|plaintiff|client)\b.*\b(directed|to file|"
                   r"shall|are to|is to|to produce|to place)\b|\b(directed|to file)\b.*\b(we|us|our)\b")
#: ⚠️ `adjourn\w*`, not `adjourn`. With a plain `adjourn` the trailing `\b` of
#: the group requires a word boundary straight after the stem, and there is
#: none in "adjourned" or "adjournment" — so this pattern matched only the bare
#: infinitive and **never returned `adjourned` for a note a lawyer would
#: actually write**. Every adjournment was read as "held", with no reason.
#: `weeks?|days?` for the same reason: "granted two weeks" is the common form.
_ADJOURNED = re.compile(r"(?i)\b(adjourn\w*|sought time|time (?:was )?granted|"
                        r"granted .* (?:weeks?|days?|time)|not taken up|"
                        r"passed over|could not be heard)\b")
_SENTENCE = re.compile(r"(?<=[.;!?])\s+|\n+")


def _iso(text: str | None, *, near: str | None = None) -> str | None:
    """A date as written in a hearing note. One without a year takes the year
    of the hearing it was written about (or the next, if that has passed)."""
    text = (text or "").strip(" .,")
    if not text:
        return None
    found = fields.parse_date(text)
    if found or not near:
        return found
    year = int(near[:4])
    for candidate in (year, year + 1):
        guess = fields.parse_date(f"{text} {candidate}")
        if guess and guess >= near:
            return guess
    return None


def read_note(text: str, *, hearing_date: str | None = None) -> dict[str, Any]:
    """What a lawyer's note of a hearing says, laid out. Patterns only; nothing
    is added that the note does not say."""
    note = " ".join(str(text or "").split())
    sentences = [s.strip() for s in _SENTENCE.split(text or "") if s.strip()]
    next_text, next_iso = None, None
    if m := _NEXT.search(note):
        next_text, next_iso = m.group(1).strip(" .,"), _iso(m.group(1), near=hearing_date)
    directions = [s for s in sentences if _DIRECTION.search(s)]
    tasks = [{"title": s.rstrip(".")[:200], "due": next_text} for s in directions if _OURS.search(s)]
    return {
        "outcome": note,
        "state": "adjourned" if _ADJOURNED.search(note) else "held",
        "directions": directions,
        "observations": " ".join(s for s in sentences if _OBSERVATION.search(s)) or None,
        "adjournment_reason": next((s for s in sentences if _ADJOURNED.search(s)), None),
        "next_date": next_text, "next_date_iso": next_iso,
        # A next date written without a year was read as the next such date
        # after the hearing. The lawyer should see that it was assumed.
        "assumed": ["the year of the next date"] if next_text and next_iso and not re.search(r"\d{4}", next_text)
        else [],
        "tasks": tasks,
    }


# ---------------------------------------------------------------------------
# The calendar mirror
# ---------------------------------------------------------------------------

def sync_calendar(cur, matter: Resource, record_uid: str, *, actor: Principal | None) -> None:
    """Make the calendar say what the hearing record says."""
    cur.execute("SELECT id, title, state, standing, occurred_on, data, event_uid::text AS event_uid "
                "FROM matter_records WHERE record_uid::text = %s AND matter_id = %s AND kind = 'hearing'",
                [str(record_uid), matter.id])
    row = cur.fetchone()
    if row is None:
        return
    row = dict(row)
    wanted = row["standing"] == "current" and row["occurred_on"] is not None and row["state"] != "cancelled"
    if not wanted:
        if row["event_uid"]:
            cur.execute("DELETE FROM workspace_events WHERE event_uid::text = %s AND matter_id = %s",
                        [row["event_uid"], matter.id])
            cur.execute("UPDATE matter_records SET event_uid = NULL WHERE id = %s", [row["id"]])
        return
    data = row.get("data") or {}
    clock = fields.parse_time(data.get("scheduled_time") or "") if data.get("scheduled_time") else None
    status = "completed" if row["state"] in ("held", "adjourned") else "scheduled"
    args = [row["title"][:300], status, row["occurred_on"], clock or "10:00", clock is None, data.get("court"),
            data.get("purpose"), as_jsonb({"record_uid": str(record_uid), "source": "casespace.hearing"})]
    if row["event_uid"]:
        cur.execute(
            "UPDATE workspace_events SET title = %s, status = %s, starts_at = (%s::date + %s::time), all_day = %s, "
            "location = %s, notes = %s, metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb, updated_at = NOW() "
            "WHERE event_uid::text = %s AND matter_id = %s RETURNING id", [*args, row["event_uid"], matter.id])
        if cur.fetchone() is not None:
            return
    cur.execute(
        "INSERT INTO workspace_events (organization_id, matter_id, created_by_user_id, title, event_type, status, "
        "starts_at, all_day, location, notes, assignees, metadata) "
        "VALUES (%s, %s, %s, %s, 'hearing', %s, (%s::date + %s::time), %s, %s, %s, '[]'::jsonb, %s) "
        "RETURNING event_uid::text AS event_uid",
        [matter.org_id, matter.id, actor.user_id if actor is not None else None, *args])
    cur.execute("UPDATE matter_records SET event_uid = %s WHERE id = %s", [cur.fetchone()["event_uid"], row["id"]])


def ensure_scheduled(cur, matter: Resource, date_text: str, *, actor: Principal | None, origin: str = "user",
                     status: str = "user_provided", source_label: str | None = None,
                     document_id: int | None = None, page_number: int | None = None, quote: str | None = None,
                     near: str | None = None) -> dict | None:
    """There is a hearing on this date. Made if there is none; left alone if
    there is. Returns the hearing's row, or None when the date cannot be read."""
    iso = _iso(date_text, near=near)
    if iso is None:
        return None
    cur.execute("SELECT id, record_uid::text AS record_uid, state FROM matter_records WHERE matter_id = %s "
                "AND kind = 'hearing' AND occurred_on = %s AND standing = 'current' ORDER BY id LIMIT 1",
                [matter.id, iso])
    row = cur.fetchone()
    if row is not None:
        return dict(row)
    # The key that stops a date being scheduled twice may be held by a hearing
    # that is no longer on this date, or was put aside. That must not stop a
    # real one. A hearing a lawyer *rejected* stays in the way of a second
    # reading of the same paper, and never of the lawyer's own statement.
    cur.execute("UPDATE matter_records SET dedupe_key = NULL WHERE matter_id = %s AND kind = 'hearing' "
                "AND dedupe_key = %s AND (occurred_on IS DISTINCT FROM %s::date "
                "OR standing IN ('archived', 'source_removed') OR (standing = 'rejected' AND NOT %s))",
                [matter.id, f"hearing:{iso}", iso, status == "extracted"])
    made = records.insert(cur, matter, "hearing", "Hearing", date=iso, state="scheduled", status=status,
                          origin=origin, method="user" if origin == "user" else "rule", source_label=source_label,
                          document_id=document_id, page_number=page_number, quote=quote, actor=actor,
                          dedupe_key=f"hearing:{iso}")
    if made is None:
        return None
    sync_calendar(cur, matter, made["record_uid"], actor=actor)
    return made


def _move_placeholder(cur, matter: Resource, iso: str, actor: Principal | None) -> bool:
    """The next date changed. A hearing that existed only because of the old
    next date — scheduled from it, never given a title, a purpose or an outcome
    — is that same hearing, now on the new date: it moves, rather than staying
    behind as a hearing nobody expects. One a lawyer has worked on is theirs
    and is left where it is. Returns True when a hearing now stands on `iso`.
    """
    cur.execute(
        """
        SELECT r.record_uid::text AS record_uid FROM matter_records r
        WHERE r.matter_id = %s AND r.kind = 'hearing' AND r.state = 'scheduled' AND r.standing = 'current'
              AND r.title = 'Hearing' AND r.occurred_on IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM jsonb_each(r.data) AS d(key, value)
                              WHERE d.value NOT IN ('[]'::jsonb, 'null'::jsonb))
              AND r.occurred_on <> %s::date AND r.dedupe_key = 'hearing:' || r.occurred_on::text
              AND EXISTS (SELECT 1 FROM matter_facts f WHERE f.matter_id = r.matter_id
                          AND f.field_key = 'next_hearing_date' AND f.standing <> 'current'
                          AND f.value_norm = r.occurred_on::text)
              AND NOT EXISTS (SELECT 1 FROM matter_facts f WHERE f.matter_id = r.matter_id
                              AND f.field_key = 'next_hearing_date' AND f.standing = 'current'
                              AND f.value_norm = r.occurred_on::text)
        ORDER BY r.id
        """, [matter.id, iso])
    stale = [r["record_uid"] for r in cur.fetchall()]
    if not stale:
        return False
    cur.execute("SELECT 1 FROM matter_records WHERE matter_id = %s AND kind = 'hearing' AND standing = 'current' "
                "AND occurred_on = %s::date LIMIT 1", [matter.id, iso])
    taken = cur.fetchone() is not None
    moved = False
    for uid in stale:
        row = records._locked(cur, matter, uid)
        if taken or moved:
            # A hearing is already on the new date: this one is not expected any more.
            cur.execute("UPDATE matter_records SET standing = 'archived', dedupe_key = NULL, updated_at = NOW() "
                        "WHERE id = %s", [row["id"]])
            records._audit(cur, actor, matter, records.KINDS["hearing"], "archive", uid,
                           {"reason": "next_date_changed"})
        else:
            records.apply_patch(cur, matter, row, {"date": iso}, actor=actor, note="The next date changed.")
            cur.execute("UPDATE matter_records SET dedupe_key = NULL WHERE matter_id = %s AND kind = 'hearing' "
                        "AND dedupe_key = %s AND id <> %s", [matter.id, f"hearing:{iso}", row["id"]])
            cur.execute("UPDATE matter_records SET dedupe_key = %s WHERE id = %s", [f"hearing:{iso}", row["id"]])
            moved = True
        sync_calendar(cur, matter, uid, actor=actor)
    return moved


def _after_next_hearing(cur, matter: Resource, row: dict, actor: Principal | None) -> None:
    """The matter's next hearing date was stated: there is a hearing on it."""
    iso = fields.parse_date(row.get("value_text") or "")
    if not iso:
        return
    if _move_placeholder(cur, matter, iso, actor):
        return
    # A date Madhav read from a paper schedules a hearing that says so; only a
    # date a lawyer stated schedules one that is theirs.
    cand = row.get("candidate")
    if row.get("status") in ("extracted", "suggested"):
        ensure_scheduled(cur, matter, iso, actor=None, status="extracted",
                         origin="order" if getattr(cand, "origin", None) == "order" else "document",
                         document_id=getattr(cand, "document_id", None),
                         page_number=getattr(cand, "page_number", None), quote=getattr(cand, "quote", None))
    else:
        ensure_scheduled(cur, matter, iso, actor=actor)


facts.after_apply("next_hearing_date", _after_next_hearing)


# ---------------------------------------------------------------------------
# Recording what happened
# ---------------------------------------------------------------------------

def _hearing(matter_uid: str, record_uid: str, verb: str, who: Principal | None):
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    spec = records.KINDS["hearing"]
    guard.require(f"section.{verb}", res.section(matter, spec.section), who=p, not_found=verb == "view")
    row = fetch_one("SELECT record_uid::text AS record_uid, kind, occurred_on, title, state, data, version "
                    "FROM matter_records WHERE record_uid::text = %s AND matter_id = %s AND kind = 'hearing'",
                    [str(record_uid), matter.id])
    if row is None:
        raise ContextError("not_found", "That hearing is not on this matter.", status=404)
    return matter, p, row


def outcome_preview(matter_uid: str, record_uid: str, text: str, *, who: Principal | None = None
                    ) -> dict[str, Any]:
    """Read a note of what happened and lay it out for review. Saves nothing."""
    _matter, _p, row = _hearing(matter_uid, record_uid, "view", who)
    if not str(text or "").strip():
        raise FieldError("Write what happened at the hearing.")
    near = row["occurred_on"].isoformat() if row.get("occurred_on") else None
    return {"record_uid": row["record_uid"], "saved": False, **read_note(text, hearing_date=near)}


def record_outcome(matter_uid: str, record_uid: str, *, outcome: str, state: str = "held",
                   directions: list[str] | None = None, observations: str | None = None,
                   adjournment_reason: str | None = None, next_date: str | None = None,
                   tasks: list[dict[str, Any]] | None = None, base_version: int | None = None,
                   who: Principal | None = None) -> dict[str, Any]:
    """Save what happened, as the lawyer reviewed it."""
    matter, p, seen = _hearing(matter_uid, record_uid, "edit", who)
    if state not in ("held", "adjourned"):
        raise FieldError("A hearing that has taken place is 'held' or 'adjourned'.")
    if not str(outcome or "").strip():
        raise FieldError("Write what happened at the hearing.")
    near = seen["occurred_on"].isoformat() if seen.get("occurred_on") else None
    next_iso = _iso(next_date, near=near) if next_date else None
    if next_date and next_iso is None:
        raise FieldError("The next date could not be read as a date.")
    if (matter.state or {}).get("retention_state", "active") != "active":
        raise ContextError("matter_not_active", "This matter is scheduled for deletion. Restore it to change it.")
    made_tasks: list[str] = []
    following: dict | None = None
    with db_cursor(commit=True) as cur:
        facts._lock(cur, matter)
        row = records._locked(cur, matter, record_uid)
        if base_version is not None and int(base_version) != int(row["version"]):
            raise ContextError("edit_conflict", "Someone else changed this hearing while you were writing. "
                                                "Reload it and record the outcome again.")
        records.apply_patch(cur, matter, row, {"state": state, "data": {
            "outcome": outcome.strip(), "directions": [d.strip() for d in (directions or []) if str(d).strip()],
            "observations": observations, "adjournment_reason": adjournment_reason, "next_date": next_date,
        }}, actor=p, action="outcome")
        sync_calendar(cur, matter, row["record_uid"], actor=p)
        source = {"source_type": "hearing", "source_uid": row["record_uid"],
                  "source_label": f"Hearing of {seen['occurred_on']:%d %B %Y}" if seen.get("occurred_on") else "Hearing"}
        if seen.get("occurred_on"):
            facts.apply_value(cur, matter, Candidate(field_key="last_hearing_date",
                                                     value=seen["occurred_on"].isoformat(), status="user_confirmed",
                                                     origin="hearing", **source), actor=p)
        if next_iso:
            # The lawyer is stating the next date. It becomes the matter's next
            # hearing; a date held before is kept in that field's history.
            # A date written without its year ("28 October") is kept as the
            # full date it was understood to be: a later order giving the same
            # day in full must agree with it, not conflict with its spelling.
            written = next_date.strip() if fields.parse_date(next_date.strip()) else next_iso
            facts.apply_value(cur, matter, Candidate(field_key="next_hearing_date", value=written,
                                                     status="user_confirmed", origin="hearing", **source), actor=p)
            following = ensure_scheduled(cur, matter, next_iso, actor=p)
            if following and following["record_uid"] != row["record_uid"]:
                links.add(cur, matter, "record", row["record_uid"], "record", following["record_uid"], "leads_to",
                          actor=p)
        if tasks:
            if not guard.check("section.edit", res.section(matter, "tasks"), who=p).allowed:
                raise ContextError("permission_denied", "You may record the outcome, and may not add tasks to "
                                                        "this matter. Remove the tasks and save again.", status=403)
            made_tasks = _add_tasks(cur, matter, row["record_uid"], tasks, due=next_iso, actor=p)
        # The client's side of this, in the same transaction. Emitted here
        # rather than from the `next_hearing_date` hook because only this path
        # knows the hearing did not proceed and why — and the hook stands down
        # for a date whose origin is `hearing` so the two cannot both speak.
        # Total and best-effort: recording the outcome must not fail because a
        # client notification could not be written.
        if next_iso:
            from Backend.client_comms import producers as client_producers

            client_producers.on_hearing_outcome(
                cur, matter, state=state, next_date=next_iso, previous_date=near,
                reason=adjournment_reason, actor=p)
    out = records.get(matter_uid, record_uid, who=p)
    out["next_hearing"] = following["record_uid"] if following else None
    out["tasks_created"] = made_tasks
    return out


def _add_tasks(cur, matter: Resource, hearing_uid: str, tasks: list[dict[str, Any]], *, due: str | None,
               actor: Principal) -> list[str]:
    """Add tasks to the matter's own list (`workspace_matters.metadata.tasks`),
    in the shape its screen already reads, and link each to the hearing."""
    import secrets

    cur.execute("SELECT COALESCE(metadata -> 'tasks', '[]'::jsonb) AS items FROM workspace_matters WHERE id = %s",
                [matter.id])
    items = list((cur.fetchone() or {}).get("items") or [])
    made = []
    for task in tasks[:20]:
        title = " ".join(str(task.get("title") or "").split())
        if not title:
            continue
        uid = f"t-{secrets.token_hex(6)}"
        when = _iso(task.get("due")) or due
        # The shape `lib/matter-worklist-data.ts` reads: `date` is the day it is due.
        items.insert(0, {"id": uid, "title": title[:300], "done": False, **({"date": when} if when else {}),
                         "note": "From a hearing's directions."})
        made.append(uid)
    if made:
        cur.execute("UPDATE workspace_matters SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{tasks}', "
                    "%s::jsonb), updated_at = NOW() WHERE id = %s", [as_jsonb(items), matter.id])
        for uid in made:
            links.add(cur, matter, "record", hearing_uid, "task", uid, "leads_to", actor=actor)
    return made


# ---------------------------------------------------------------------------
# Before a hearing
# ---------------------------------------------------------------------------

def prepare(matter_uid: str, record_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """What bears on a hearing: what it is for, what came of the last one, and
    what is still open. Each part is what the reader may see, or absent."""
    matter, p, row = _hearing(matter_uid, record_uid, "view", who)
    hearing = records.get(matter_uid, record_uid, who=p)
    earlier, docs = records.rows_for(matter, p, kinds=["hearing"], sort="date", order="desc")
    previous = next((r for r in earlier if r["occurred_on"] and row.get("occurred_on")
                     and r["occurred_on"] < row["occurred_on"]), None)
    open_rows, open_docs = records.rows_for(matter, p, kinds=["issue", "contradiction", "gap"])
    still_open = [r for r in open_rows if r["state"] in ("open", "researching", "potential", "revisit")]
    tasks = []
    if guard.check("section.view", res.section(matter, "tasks"), who=p).allowed:
        got = fetch_one("SELECT COALESCE(metadata -> 'tasks', '[]'::jsonb) AS items FROM workspace_matters "
                        "WHERE id = %s", [matter.id])
        tasks = [t for t in (got or {}).get("items") or [] if isinstance(t, dict) and not t.get("done")]
    linked = hearing.get("links", [])
    return to_jsonable({
        "hearing": hearing,
        "previous": records._view(previous, docs) if previous else None,
        "open": {
            "issues": [records._view(r, open_docs) for r in still_open if r["kind"] == "issue"],
            "contradictions": [records._view(r, open_docs) for r in still_open if r["kind"] == "contradiction"],
            "gaps": [records._view(r, open_docs) for r in still_open if r["kind"] == "gap"],
        },
        "tasks": tasks[:50],
        "documents": [x["other"] for x in linked if x["other"]["type"] == "document"],
        "drafts": [x["other"] for x in linked if x["other"]["type"] == "artifact"],
        "authorities": [x["other"] for x in linked if x["other"].get("kind") == "authority"],
        "arguments": [x["other"] for x in linked if x["other"].get("kind") == "argument"],
    })


# ---------------------------------------------------------------------------
# An uploaded order
# ---------------------------------------------------------------------------

#: Re-exported so the one list of order types lives beside the rules that
#: decide them. `classifier.reads_as_order` is the second half of the same
#: question and must not drift from this.
ORDER_TYPES = classifier.ORDER_TYPES
_ORDER_DATE = re.compile(r"(?i)\b(?:dated|date of (?:order|decision|judgment)|order dated|pronounced on|"
                         r"decided on|this the)\s*[:\-]?\s*" + _DATE)


def order_from_document(cur, matter: Resource, passages: list[dict[str, Any]]) -> dict[str, Any]:
    """An order that was uploaded becomes an order of the matter: the record,
    its date if the paper gives one, a link to the hearing of that date if
    there is one, and the next date it lists as a value to be weighed.

    Returns what was recorded and the candidates for the engine. Read by
    patterns; everything is marked as extracted, with its page.
    """
    # ⚠️ **The stored type alone used to decide this, and a misfiled order then
    # produced no record at all** -- silently, because an empty Court orders
    # section looks exactly like a matter with no orders in it. The type is a
    # guess by `documents/classifier.py`, and before 19 Dec 2026 that guess
    # tested `affidavit` and `petition` ahead of `court_order`. A paper whose
    # own first page is headed ORDER or J U D G M E N T is an order whatever it
    # was filed as, so it is read as one.
    if not passages:
        return {"order": None, "candidates": []}
    if (passages[0].get("document_type") not in ORDER_TYPES
            and not classifier.reads_as_order(passages[0].get("text") or "")):
        return {"order": None, "candidates": []}
    first = passages[0]
    date_text, page, quote = None, first.get("page"), None
    for passage in passages[:3]:
        if m := _ORDER_DATE.search(passage["text"]):
            if fields.parse_date(m.group(1)):
                date_text, page = m.group(1).strip(" .,"), passage.get("page")
                quote = " ".join(passage["text"][max(0, m.start() - 40):m.end() + 60].split())
                break
    made = records.insert(cur, matter, "order", first.get("title") or "Court order", date=date_text,
                          status="extracted", origin="order", method="rule", document_id=first.get("document_id"),
                          page_number=page, quote=quote, actor=None, dedupe_key=f"order:{first['document_uid']}")
    candidates: list[Candidate] = []
    iso = fields.parse_date(date_text) if date_text else None
    for passage in passages:
        if m := _NEXT.search(passage["text"]):
            when = _iso(m.group(1), near=iso)
            if when:
                # ⚠️ **A listing on or before the paper's own date is the hearing
                # that paper came out of, not the next one.** Measured 21
                # December 2026, the one document on this database stating a
                # listing is an order of 13 November 2024 reading "Listed on
                # 13.11.2024" — its own hearing. Read as a next date it would
                # schedule a hearing two years in the past and present it as the
                # matter's next confirmed one, which is the failure §11.4 of the
                # specification names. Where the paper carries no date of its
                # own, future and past cannot be established and the reading is
                # left as it was.
                past = iso is not None and when <= iso
                candidates.append(Candidate(
                    field_key="last_hearing_date" if past else "next_hearing_date",
                    value=m.group(1).strip(" .,"), status="extracted",
                    origin="order", method="rule", document_id=passage.get("document_id"),
                    page_number=passage.get("page"), chunk_index=passage.get("chunk_index"),
                    quote=" ".join(passage["text"][max(0, m.start() - 60):m.end() + 60].split())))
                break
    if made is None:
        return {"order": None, "candidates": candidates}
    links.add(cur, matter, "document", first["document_uid"], "record", made["record_uid"], "source_of",
              status="suggested", method="rule")
    if iso:
        cur.execute("SELECT record_uid::text AS record_uid FROM matter_records WHERE matter_id = %s "
                    "AND kind = 'hearing' AND occurred_on = %s AND standing = 'current' LIMIT 1", [matter.id, iso])
        hearing = cur.fetchone()
        if hearing is not None:
            links.add(cur, matter, "record", made["record_uid"], "record", hearing["record_uid"], "made_at",
                      status="suggested", method="rule")
    return {"order": made, "candidates": candidates}
