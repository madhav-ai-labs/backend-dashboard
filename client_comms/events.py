"""emit(): one business event, recorded once, in the caller's transaction.

## Why a purpose-built event and not the audit log

`audit_events` is append-only, hash-chained per tenant, and already has a
vocabulary layer that turns rows into sentences (`casespace/history.py`). It is
the obvious place to hang a notifier off, and it is the wrong one:

- **It has no observers.** `orchestration/audit.write` ends at the `INSERT`.
  There is no trigger, queue or callback, and adding a side effect to a
  hash-chained stream is not something to do for convenience.
- **It deliberately holds no values.** `facts._audit`'s own docstring: *"Which
  field changed, and which rows — never the values, which live (and are
  removed) with the rows themselves."* A notifier reading it would have to
  re-read `matter_facts` by uid and re-authorize to learn the date.

So the producer writes a second row, in the same transaction as the business
change, with the typed slots it already has in hand. Both records exist for
different readers and neither is derived from the other.

## The transaction boundary

`emit` takes a cursor and writes on it. The event and the business change
commit together or not at all — the transactional-outbox discipline the
backend specification asks for, and the one `orchestration/outbox.py` already
follows for jobs. **No provider is called here**, and nothing in this module
opens a connection of its own.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from Backend.authz import registry
from Backend.client_comms import catalog, policy

#: What an event has to have before it may be sent at all. A slot the catalog
#: marks required and the producer could not supply means the update is
#: incomplete, and an incomplete legal communication is blocked rather than
#: sent with a gap in it.
BLOCKED_INCOMPLETE = "incomplete"


def idempotency_key(*, event_type: str, matter_id: int | None, payload: dict[str, Any]) -> str:
    """Deterministic, so the same logical change emits one event.

    Built from the event type, the matter and the **slot values** — not from a
    timestamp. Saving the same date twice is the same event; moving the date and
    moving it back is two, because the payload differs.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(f"{event_type}|{matter_id}|{canonical}".encode("utf-8")).hexdigest()
    return f"{event_type}:{digest[:32]}"


def emit(cur, *, event_type: str, matter, actor=None, payload: dict[str, Any],
         corrects_event_id: int | None = None, send_now: bool = False) -> dict[str, Any] | None:
    """Record that something a client may need to know has happened.

    Returns the event row, or `None` when an identical event already exists —
    which is the idempotent case and not an error. Returns a row in state
    `blocked` when the payload is incomplete, so the lawyer can see *why*
    nothing will be sent rather than wondering whether it worked.

    The returned row carries two extra keys the table does not hold:
    `superseded`, the ids of still-held events this one retracted (see
    `supersede_earlier`), and `corrects_event_id`, set to the newest of them
    when the caller did not name one itself.

    Raises `ValueError` only for a programming mistake: an unknown event type.
    """
    event = catalog.get(event_type)
    org_id = matter.org_id
    matter_id = getattr(matter, "matter_id", None)

    blocked_reason: str | None = None
    try:
        slots = catalog.validate_payload(event_type, payload)
    except ValueError:
        # Keep the event, record why. A silently dropped update is worse: the
        # lawyer believes the client was told.
        slots = {k: v for k, v in (payload or {}).items() if isinstance(v, (str, int, float))}
        blocked_reason = BLOCKED_INCOMPLETE

    classification = _classification_of(matter)
    hold = 0 if send_now else policy.hold_minutes(org_id)

    if blocked_reason:
        state = "blocked"
    elif event.dispatch == catalog.CONFIRM:
        # The hold must never expire into a send for these. A human presses it.
        state = "awaiting_approval"
    else:
        state = "pending"

    key = idempotency_key(event_type=event_type, matter_id=matter_id, payload=slots)

    cur.execute(
        """
        INSERT INTO notification_events
               (organization_id, matter_id, event_type, schema_version, actor_user_id,
                payload, classification, send_after, state, blocked_reason,
                corrects_event_id, idempotency_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s,
                NOW() + make_interval(mins => %s), %s, %s, %s, %s)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id, event_uid::text AS uid, event_type, state, send_after,
                  blocked_reason, classification, version
        """,
        [org_id, matter_id, event_type, 1, getattr(actor, "user_id", None),
         json.dumps(slots, default=str), classification, hold, state, blocked_reason,
         corrects_event_id, key],
    )
    row = cur.fetchone()
    if not row:
        # `ON CONFLICT DO NOTHING` fired: this exact event already exists, so
        # nothing new has been said. Superseding here would let saving the same
        # date twice retract a legitimately pending update.
        return None

    out = dict(row)
    # Now that a genuinely new statement is on record, retract the earlier ones
    # it makes untrue. Done after the insert so the sweep can exclude this row
    # by id, and in the caller's transaction so the retraction and the new
    # event commit together — a dispatcher can never see one without the other.
    #
    # ⚠️ Only a `pending` event retracts anything, and the reason is the whole
    # safety of this: an `awaiting_approval` event **may never be sent at all**
    # (`hearing.cancelled` is `CONFIRM` and waits on a lawyer). If it retracted
    # the held message it supersedes and the lawyer then never confirmed it, the
    # client would be told *nothing* — strictly worse than the two messages this
    # sweep exists to prevent. `blocked` is excluded for the same reason: it is
    # not going anywhere either. The retraction for a confirm-event happens in
    # `approve()`, at the moment it actually becomes a message.
    out["superseded"] = []
    if out["state"] != "pending":
        return out

    retracted = supersede_earlier(cur, org_id=org_id, matter_id=matter_id,
                                  subject=event.subject, newer_id=int(out["id"]))
    if retracted and corrects_event_id is None:
        cur.execute("UPDATE notification_events SET corrects_event_id = %s WHERE id = %s",
                    [retracted[0], int(out["id"])])
        out["corrects_event_id"] = retracted[0]
    out["superseded"] = retracted
    return out


def _classification_of(matter) -> str:
    """The matter's classification, snapshotted at the moment it happened.

    Snapshotted rather than read at dispatch for two reasons. A matter
    reclassified *down* after the event must not retroactively authorise a
    message about something that was privileged when it happened. And a matter
    reclassified *up* must stop the message — which it does, because the gate
    compares this snapshot against the ceiling and an unknown value ranks above
    everything (`registry.class_rank`).
    """
    value = getattr(matter, "classification", None)
    if value in registry.CLASSIFICATIONS:
        return str(value)
    # Two different cases, and only one of them fails closed. Said plainly
    # because this comment previously claimed both did:
    #
    #  - An **unknown** tier (a non-empty string nobody recognises) ranks above
    #    everything via `registry.class_rank`, so every ceiling refuses it and
    #    nothing is sent. That is the right default for a value we cannot read.
    #  - A **missing** one becomes `internal`, which is **not** refused
    #    everywhere: it clears `webhook_max_classification` (default
    #    `internal`), so the firm's own endpoint still receives the event. The
    #    client's own message is still suppressed, because the client ceiling
    #    is `client_shareable`, one tier below.
    #
    # `internal` is deliberate and not local to this function: `authz/
    # resources.py` defaults the dataclass field to `"internal"` and coalesces
    # `row.get("classification") or "internal"` in five places, so a matter
    # with no stated classification is `internal` to the whole authorization
    # layer. Ranking it above every ceiling here instead would make this one
    # function disagree with the engine and silently stop webhooks that are
    # working as designed. If an unstated matter should reach no external
    # system at all, that is a policy decision — lower
    # `webhook_max_classification` to `client_shareable` — not a change here.
    return str(value) if value else "internal"


def cancel(cur, *, event_uid: str, actor=None, reason: str | None = None,
           expected_version: int | None = None) -> dict[str, Any]:
    """Stop an event before it is dispatched.

    Optimistic: the update is conditional on the state still being holdable and,
    when given, on the version the caller last saw. A dispatcher that has
    already claimed the row wins, and the caller is told `already_dispatched`
    rather than being allowed to believe it cancelled something.
    """
    params: list[Any] = [getattr(actor, "user_id", None), (reason or None), event_uid]
    version_clause = ""
    if expected_version is not None:
        version_clause = " AND version = %s"
        params.append(int(expected_version))

    cur.execute(
        f"""
        UPDATE notification_events
           SET state = 'cancelled', cancelled_at = NOW(), cancelled_by_user_id = %s,
               cancel_reason = %s, version = version + 1
         WHERE event_uid = %s
           AND state IN ('pending', 'awaiting_approval', 'blocked')
           {version_clause}
        RETURNING id, state, version
        """,
        params,
    )
    row = cur.fetchone()
    if not row:
        return {"cancelled": False, "reason": "already_dispatched"}
    cur.execute(
        """
        UPDATE notification_deliveries
           SET state = 'cancelled', suppression_reason = 'event_cancelled'
         WHERE event_id = %s AND state IN ('scheduled', 'queued')
        """,
        [row["id"]],
    )
    return {"cancelled": True, "version": int(row["version"])}


def approve(cur, *, event_uid: str, actor=None) -> dict[str, Any]:
    """A lawyer presses send on an event that required confirmation.

    Moves it to `pending` with `send_after` now: the hold existed to give a
    human time, and a human has just acted.
    """
    cur.execute(
        """
        UPDATE notification_events
           SET state = 'pending', send_after = NOW(), approved_at = NOW(),
               approved_by_user_id = %s, version = version + 1
         WHERE event_uid = %s AND state = 'awaiting_approval'
        RETURNING id, version, organization_id, matter_id, event_type
        """,
        [getattr(actor, "user_id", None), event_uid],
    )
    row = cur.fetchone()
    if not row:
        return {"approved": False, "reason": "not_awaiting_approval"}

    # Only now is this a message. `emit` deliberately retracts nothing for an
    # event awaiting a decision, because one that is never confirmed would have
    # silenced a held message for no reason — so the sweep belongs here, where a
    # human has just decided it goes. A cancellation the lawyer confirms must
    # retract the listing the client has not been told about yet.
    retracted = supersede_earlier(
        cur, org_id=int(row["organization_id"]),
        matter_id=int(row["matter_id"]) if row["matter_id"] is not None else None,
        subject=catalog.get(str(row["event_type"])).subject, newer_id=int(row["id"]))
    return {"approved": True, "version": int(row["version"]), "superseded": retracted}


def supersede_earlier(cur, *, org_id: int, matter_id: int | None, subject: str,
                      newer_id: int) -> list[int]:
    """Retract still-held events that a newer one has made untrue.

    The case this exists for: a lawyer types the wrong hearing date, the event
    goes into its hold, and the lawyer corrects it a minute later. Without this
    sweep both events dispatch — the client is told a date that was never real
    and then told it moved — which is precisely what the hold window is for.
    Two statements about one fact, and only the newest is true.

    Scoped by **subject**, not event type, so a cancellation retracts a listing
    the client has not been told about yet (`catalog.SUBJECT_HEARING_DATE`
    groups the four hearing-date events; a reminder is its own subject and does
    not take part).

    Only touches rows that have not gone out. **A message already sent stays
    sent**: the client was told the first date, and rewriting that record would
    make the history a lie — the correction is a new message, not an edit to
    the old one. `corrects_event_id` on the newer event is what links them.

    Returns the ids it retracted, newest first, so the caller can record which
    event the new one corrects.
    """
    types = catalog.types_for_subject(subject)
    if not types or matter_id is None:
        # Without a matter there is nothing to scope the sweep to, and a
        # workspace-wide retraction is not a thing this should ever do.
        return []
    cur.execute(
        """
        UPDATE notification_events
           SET state = 'superseded', version = version + 1
         WHERE organization_id = %s
           AND matter_id = %s
           AND event_type = ANY(%s)
           AND id <> %s
           AND state IN ('pending', 'awaiting_approval', 'blocked')
        RETURNING id
        """,
        [org_id, matter_id, list(types), newer_id],
    )
    # Sorted here rather than in the statement: `UPDATE ... RETURNING` has no
    # ORDER BY, so the row order is unspecified and "newest first" has to be
    # made true rather than assumed.
    return sorted((int(r["id"]) for r in cur.fetchall()), reverse=True)
