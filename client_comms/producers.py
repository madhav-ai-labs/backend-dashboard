"""Where business workflows emit events. One module, so the list is findable.

`notifications/producers.py` made the same choice for the in-app feed, and the
reason holds: a producer scattered into the module that happens to write the
row is a producer nobody can enumerate, and "what does this product tell a
client?" has to be answerable by reading one file.

## The hook this hangs off

`casespace/facts.py` already has a per-field post-write registry:

    facts.after_apply(field_key, fn)   # fn(cur, matter, row, actor)

called from both `apply_value` (a lawyer states a value) and `record_claim` (a
source supplies one for a field that had none), **on the caller's cursor**.
`casespace/hearings.py:239` already uses it to turn a stated date into a
scheduled hearing. So the emission point is not new machinery — it is the hook
that exists, used for a second purpose, inside the same transaction as the
business change.

## Set, changed, or adjourned

Three different sentences a client needs, and the difference is not in the hook
arguments — it is in whether the field had a value before. So the producer
looks for the value this one retired. `facts.apply_value` does not overwrite:
it inserts and marks the previous rows `outdated`, which is exactly the record
needed to say "moved from X to Y".

An adjournment is emitted from `hearings.record_outcome` instead, because only
that path knows the hearing did not proceed and why.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.casespace import facts, fields
from Backend.client_comms import events, policy
from Backend.db import fetch_one

log = logging.getLogger("madhav.client_comms")

FIELD = "next_hearing_date"


def _matter_reference(matter_id: int) -> dict[str, Any]:
    """The case reference and court, as the matter records them.

    `case_number` is what a client recognises; the matter title is usually the
    parties' names, which is exactly what must not go in a subject line.
    """
    row = fetch_one(
        "SELECT case_number, court_name FROM workspace_matters WHERE id = %s",
        [matter_id]) or {}
    return {
        "case_ref": (row.get("case_number") or "").strip() or None,
        "court": (row.get("court_name") or "").strip() or None,
    }


def _previous_value(cur, matter_id: int, field_key: str) -> str | None:
    """The value this write retired, if there was one.

    Read on the caller's cursor so it sees the retirement `apply_value` just
    performed in this same transaction.
    """
    cur.execute(
        """
        SELECT value_norm, value_text
          FROM matter_facts
         WHERE matter_id = %s AND field_key = %s AND standing = 'outdated'
         ORDER BY standing_changed_at DESC NULLS LAST, id DESC
         LIMIT 1
        """,
        [matter_id, field_key])
    row = cur.fetchone()
    if not row:
        return None
    return (row.get("value_norm") or row.get("value_text") or "").strip() or None


def on_next_hearing_date(cur, matter, row: dict, actor) -> None:
    """The matter's next hearing date was stated. The client may need to know.

    Deliberately total: any failure here is logged and swallowed. A client
    notification failing is not a reason for recording the hearing date to
    fail — the same rule `notifications/service.notify()` follows, and the same
    one `services/audit.py` follows for audit. The date is the deliverable; the
    message is a consequence of it.
    """
    try:
        if not policy.installed():
            return
        iso = fields.parse_date(row.get("value_text") or "")
        if not iso:
            return

        # A date Madhav read out of a document is a suggestion, not something to
        # tell a client. Only a date a person stated goes out.
        if row.get("status") in ("extracted", "suggested"):
            return

        # ⚠️ The adjournment path writes this same field.
        # `hearings.record_outcome` calls `facts.apply_value` with
        # `origin="hearing"`, which would reach this hook and emit
        # `hearing.date_changed` — while `record_outcome` separately emits
        # `hearing.adjourned`, which carries the reason. That is two messages
        # about one thing, and the worse of the two would arrive first.
        #
        # So the hook stands down for a date that came from a hearing's own
        # outcome and lets that path speak. Any other origin — a lawyer editing
        # the field directly, or accepting a proposal — is this hook's.
        if getattr(row.get("candidate"), "origin", None) == "hearing":
            return

        matter_id = getattr(matter, "matter_id", None)
        if not matter_id:
            return

        previous = _previous_value(cur, int(matter_id), FIELD)
        reference = _matter_reference(int(matter_id))
        if not reference["case_ref"]:
            # Without a case reference a client cannot tell which matter this
            # is about. `emit` records it as `blocked` so the lawyer sees why.
            pass

        payload = {**reference, "hearing_date": iso}
        if previous and previous != iso:
            payload["previous_date"] = previous
            event_type = "hearing.date_changed"
        else:
            event_type = "hearing.date_set"

        events.emit(cur, event_type=event_type, matter=matter, actor=actor, payload=payload)
    except Exception as exc:
        log.warning("client_comms: producer failed on %s: %s", FIELD, type(exc).__name__)


def on_hearing_outcome(cur, matter, *, state: str, next_date: str | None,
                       previous_date: str | None, reason: str | None, actor) -> None:
    """A hearing took place and a next date was given.

    Called from `casespace/hearings.py::record_outcome`, which is the only path
    that knows whether the hearing was **adjourned** or **held**, and the
    reason — the part a client most wants and the only one the field hook
    cannot see.

    - `adjourned` -> `hearing.adjourned`, which says it did not proceed and why.
    - `held`      -> `hearing.date_set`, the ordinary next listing. A hearing
      that was heard and listed again is not an adjournment, and telling a
      client it was would be wrong.

    The `next_hearing_date` hook stands down for a date whose candidate origin
    is `hearing`, so exactly one of the two speaks.
    """
    try:
        if not policy.installed() or not next_date:
            return
        matter_id = getattr(matter, "matter_id", None)
        if not matter_id:
            return
        payload = {**_matter_reference(int(matter_id)), "hearing_date": next_date}
        if state == "adjourned":
            if previous_date:
                payload["previous_date"] = previous_date
            if reason:
                payload["adjournment_reason"] = reason
            event_type = "hearing.adjourned"
        else:
            event_type = "hearing.date_set"
        events.emit(cur, event_type=event_type, matter=matter, actor=actor, payload=payload)
    except Exception as exc:
        log.warning("client_comms: producer failed on hearing outcome: %s", type(exc).__name__)


def on_hearing_cancelled(cur, matter, *, previous_date: str | None, actor) -> None:
    """A listing was cancelled.

    Emitted in `awaiting_approval`, never `pending` — `catalog.HEARING_CANCELLED`
    declares `CONFIRM`, so the hold cannot expire into a send. A client who
    stops attending because of an automated message has been harmed by it.
    """
    try:
        if not policy.installed() or not previous_date:
            return
        matter_id = getattr(matter, "matter_id", None)
        if not matter_id:
            return
        events.emit(cur, event_type="hearing.cancelled", matter=matter, actor=actor,
                    payload={**_matter_reference(int(matter_id)),
                             "previous_date": previous_date})
    except Exception as exc:
        log.warning("client_comms: producer failed on cancellation: %s", type(exc).__name__)


def register() -> None:
    """Attach to the business workflows. Idempotent — `after_apply` dedupes."""
    facts.after_apply(FIELD, on_next_hearing_date)


register()
