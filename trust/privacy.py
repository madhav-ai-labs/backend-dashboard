"""A person asked what we hold about them, or to be forgotten.

    privacy.log(actor, kind="erasure", subject_email=…)      the clock starts
    privacy.verify_identity(actor, uid, how="email")          who is asking
    privacy.step(actor, uid, step="exported", evidence_uid=…)  what was done
    privacy.close(actor, uid, status="fulfilled", note=…)

## The work already exists; the obligation did not

`exports/service.py` builds a scoped export of everything the asker can reach.
`account/service.py::export_account` does it for one account.
`retention/deletion.py` removes a thing from every store with one recorded step
per store and tombstones what it cannot reach. `account/deletion.py` closes an
account. All four are tested, and none of them is reimplemented here.

What was missing is the record that somebody *asked*, on a date, with a clock
running, and what was done about it. A request handled perfectly and recorded
nowhere cannot be shown to have been handled at all — which, for an obligation,
is most of the point.

So a step here usually **names work done elsewhere**: `evidence_kind` and
`evidence_uid` point at the export job or the deletion request that did it. The
evidence stays where it is maintained.

## The deadline is a setting, and says so

`due_at` comes from `privacy.response_days`. This repository does not state how
long the law allows: the risk register that would say is not on disk, and a
statutory period invented in code is exactly the confident wrongness a
compliance surface must not have. The deadline is computed once when the
request is logged, so changing the setting later does not silently move the
clock on a request already running.

## Identity is its own column and its own status

A request to erase somebody else's data is the obvious attack. `received` means
logged; `identity_unverified` means we do not yet know who asked. Erasure
cannot be closed as fulfilled from an unverified request, which is checked here
rather than left to whoever is working through the queue.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit, settings as platform_settings
from Backend.authz.principal import Principal
from Backend.db import fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.trust import TrustError

log = logging.getLogger(__name__)

KINDS = ("access", "erasure", "rectification", "portability", "restriction", "objection")
STATUSES = ("received", "identity_unverified", "in_progress", "awaiting_subject",
            "fulfilled", "refused", "withdrawn")
CLOSED = ("fulfilled", "refused", "withdrawn")

DEFAULT_RESPONSE_DAYS = 30
MAX_RESPONSE_DAYS = 180

#: What each kind asks for, and which part of this system answers it. Written
#: here so the Command Center offers the same list the code can actually do,
#: and so a reader can go and look at the thing that does the work.
ANSWERED_BY: dict[str, str] = {
    "access": "exports/service.py builds a scoped export of everything the asker can reach; "
              "account/service.py::export_account does it for one account.",
    "erasure": "retention/deletion.py removes an item from every store with one recorded step "
               "per store; account/deletion.py closes an account.",
    "rectification": "The profile and matter-context surfaces the person or their firm already "
                     "use. Nothing here edits a customer's records on their behalf.",
    "portability": "exports/service.py, in JSON or as a ZIP.",
    "restriction": "directory/people.py restricts a membership, or suspends an account. "
                   "Restriction of processing beyond that is not something this product can do.",
    "objection": "Nothing automatic. An objection is a decision for a person, and what follows "
                 "from it is usually erasure or restriction, logged as its own request.",
}


def available() -> bool:
    return table_exists("privacy_requests")


def _require_tables(actor=None, capability: str | None = None) -> None:
    """Refuse on permission before saying anything about the deployment."""
    if actor is not None and capability:
        sensitive.gate(actor, capability)
    if not available():
        raise TrustError(
            "not_configured",
            "Privacy requests need schema/platform_privacy.sql, which is not applied on this "
            "deployment.", status=501)


def response_days() -> int:
    """The configured response window. A policy, not a statutory claim."""
    days = platform_settings.get_int("privacy.response_days", DEFAULT_RESPONSE_DAYS)
    return max(1, min(int(days), MAX_RESPONSE_DAYS))


def _row(uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT id, request_uid::text AS uid, kind, status, subject_user_id, subject_email, "
        "organization_id, received_at, due_at, closed_at, identity_verified_at "
        "FROM privacy_requests WHERE request_uid::text = %s", [uid])
    if row is None:
        raise TrustError("not_found", "No such privacy request.", status=404)
    return row


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def log(actor: Principal, *, kind: str, subject_email: str | None = None,  # noqa: A001
        subject_user_uid: str | None = None, organization_uid: str | None = None,
        notes: str | None = None, identity_verified_how: str | None = None) -> dict[str, Any]:
    """Record that somebody asked. The clock starts here."""
    _require_tables(actor, "platform.privacy.manage")
    if kind not in KINDS:
        raise TrustError("invalid", f"Kind is one of {', '.join(KINDS)}.")
    subject_email = (subject_email or "").strip().lower() or None
    subject_id = None
    if subject_user_uid:
        found = fetch_one("SELECT id, email FROM app_users WHERE user_uid::text = %s",
                          [subject_user_uid])
        if found is None:
            raise TrustError("not_found", "No such account.", status=404)
        subject_id = int(found["id"])
        # Snapshot the address, always — and this is not a convenience.
        #
        # `subject_user_id` carries ON DELETE SET NULL, and
        # `privacy_has_a_subject` requires one of the two columns to be set. A
        # request logged against an account with no address recorded therefore
        # makes that account **impossible to erase**: nulling the id leaves the
        # CHECK unsatisfiable and the delete is refused. The record of an
        # erasure request would be the thing preventing the erasure, which is
        # the worst failure this table could have.
        #
        # Taking the address here means the row survives the account, exactly
        # as `announcement_recipients.email` does, and keeps saying who asked.
        subject_email = subject_email or (found["email"] or "").strip().lower() or None
    if subject_id is None and not subject_email:
        raise TrustError(
            "invalid",
            "A privacy request is about somebody: name the account, or the address it came from. "
            "Somebody asking to be forgotten may have no account left to ask from.")
    org_id = None
    if organization_uid:
        found = fetch_one("SELECT id FROM organizations WHERE org_uid::text = %s",
                          [organization_uid])
        if found is None:
            raise TrustError("not_found", "No such organization.", status=404)
        org_id = int(found["id"])
    if identity_verified_how is not None and identity_verified_how not in (
            "signed_in", "email", "manual"):
        raise TrustError("invalid", "Identity is verified by signed_in, email or manual.")

    days = response_days()
    with sensitive.perform(actor, "platform.privacy.manage", action="privacy.log",
                           payload={"kind": kind, "subject": subject_email or subject_user_uid or ""},
                           reason=f"Privacy request logged: {kind}",
                           impact="Starts the response clock and records the obligation. Reads "
                                  "nobody's data.",
                           organization_id=org_id, target_type="privacy_request",
                           target_id=(subject_email or subject_user_uid or "")[:60]) as cur:
        cur.execute(
            """
            INSERT INTO privacy_requests (kind, subject_user_id, subject_email, organization_id,
                                          status, due_at, identity_verified_at,
                                          identity_verified_how, logged_by, notes)
            VALUES (%s, %s, %s, %s, %s, NOW() + make_interval(days => %s),
                    CASE WHEN %s::text IS NULL THEN NULL ELSE NOW() END, %s, %s, %s)
            RETURNING id, request_uid::text AS uid, due_at
            """,
            [kind, subject_id, subject_email, org_id,
             "received" if identity_verified_how else "identity_unverified", days,
             identity_verified_how, identity_verified_how, actor.user_id, notes])
        row = cur.fetchone()
        _step(cur, int(row["id"]), "logged", actor.user_id,
              f"{kind}; response window {days} days (configured)")
        authz_audit.change(cur, actor, "PLATFORM_PRIVACY_REQUEST_LOGGED",
                           organization_id=org_id or _platform_org(),
                           resource_type="privacy_request", resource_id=row["uid"],
                           action="platform.privacy.manage", target_user_id=subject_id,
                           new={"kind": kind, "due_at": str(row["due_at"]),
                                "response_days": days})
    return {"uid": row["uid"], "kind": kind, "due_at": row["due_at"],
            "response_days": days,
            "response_days_note": "A configured policy, not a statutory period. This repository "
                                  "does not state how long the law allows.",
            "answered_by": ANSWERED_BY[kind]}


def verify_identity(actor: Principal, uid: str, *, how: str, detail: str | None = None) -> dict[str, Any]:
    """Record that the asker was shown to be who they said.

    `how` is kept because a later reader has to judge how much it is worth: a
    signed-in session is evidence, somebody confirming out of band is a
    person's word.
    """
    _require_tables(actor, "platform.privacy.manage")
    if how not in ("signed_in", "email", "manual"):
        raise TrustError("invalid", "Identity is verified by signed_in, email or manual.")
    request = _row(uid)
    if request["identity_verified_at"] is not None:
        raise TrustError("conflict", "That request's identity is already verified.", status=409)

    with sensitive.perform(actor, "platform.privacy.manage", action="privacy.verify_identity",
                           payload={"request_uid": uid, "how": how},
                           reason="Identity verified for a privacy request.",
                           impact="Records who asked. Reads nobody's data.",
                           organization_id=request["organization_id"],
                           target_type="privacy_request", target_id=uid) as cur:
        cur.execute(
            "UPDATE privacy_requests SET identity_verified_at = NOW(), identity_verified_how = %s, "
            "status = CASE WHEN status = 'identity_unverified' THEN 'received' ELSE status END, "
            "updated_at = NOW() WHERE request_uid::text = %s RETURNING id, status",
            [how, uid])
        row = cur.fetchone()
        _step(cur, int(row["id"]), "identity_verified", actor.user_id, detail or how)
        authz_audit.change(cur, actor, "PLATFORM_PRIVACY_IDENTITY_VERIFIED",
                           organization_id=request["organization_id"] or _platform_org(),
                           resource_type="privacy_request", resource_id=uid,
                           action="platform.privacy.manage", new={"how": how})
    return detail_of(uid) or {}


def step(actor: Principal, uid: str, *, name: str, state: str = "done",
         detail: str | None = None, evidence_kind: str | None = None,
         evidence_uid: str | None = None) -> dict[str, Any]:
    """Record one thing done about the request.

    The step usually names work another part of the system did — an export job,
    a deletion request — rather than doing it. `evidence_kind` and
    `evidence_uid` point at it; the evidence stays where it is maintained.
    """
    _require_tables(actor, "platform.privacy.manage")
    request = _row(uid)
    if request["status"] in CLOSED:
        raise TrustError("conflict", f"That request is {request['status']}.", status=409)
    name = (name or "").strip()
    if len(name) < 3:
        raise TrustError("invalid", "Name the step.")
    if state not in ("done", "not_applicable", "blocked", "failed"):
        raise TrustError("invalid", "State is done, not_applicable, blocked or failed.")
    if state in ("blocked", "failed") and len((detail or "").strip()) < 10:
        raise TrustError(
            "invalid",
            "Say what stopped it, in at least 10 characters. A blocked step with no reason is the "
            "one a later reader most needs and least often finds.")
    if (evidence_kind is None) != (evidence_uid is None):
        raise TrustError("invalid", "Evidence is a kind and a uid, or neither.")

    with sensitive.perform(actor, "platform.privacy.manage", action="privacy.step",
                           payload={"request_uid": uid, "step": name, "state": state},
                           reason=f"Privacy step: {name}",
                           impact="Records what was done. Does none of it.",
                           organization_id=request["organization_id"],
                           target_type="privacy_request", target_id=uid) as cur:
        cur.execute(
            "UPDATE privacy_requests SET status = CASE WHEN status IN ('received', "
            "'identity_unverified') THEN 'in_progress' ELSE status END, updated_at = NOW() "
            "WHERE request_uid::text = %s", [uid])
        _step(cur, int(request["id"]), name, actor.user_id, detail, state=state,
              evidence_kind=evidence_kind, evidence_uid=evidence_uid)
        authz_audit.change(cur, actor, "PLATFORM_PRIVACY_STEP_RECORDED",
                           organization_id=request["organization_id"] or _platform_org(),
                           resource_type="privacy_request", resource_id=uid,
                           action="platform.privacy.manage",
                           new={"step": name, "state": state, "evidence": evidence_uid})
    return detail_of(uid) or {}


def close(actor: Principal, uid: str, *, status: str, note: str,
          password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Finish with a request.

    `platform.privacy.decide`, which is a different capability from the one
    that logs and works a request — and the only one here that needs step-up
    and a second person. Everything before this is a record; this is the
    irreversible half. Fulfilling an erasure cannot be taken back, and refusing
    one is a decision somebody may have to defend.
    """
    _require_tables(actor, "platform.privacy.decide")
    if status not in CLOSED:
        raise TrustError("invalid", f"A request closes as one of {', '.join(CLOSED)}.")
    request = _row(uid)
    if request["status"] in CLOSED:
        raise TrustError("conflict", f"That request is already {request['status']}.", status=409)
    note = (note or "").strip()
    if status == "refused" and len(note) < 20:
        raise TrustError(
            "invalid",
            "Say on what ground it is refused, in at least 20 characters. A refusal with no "
            "stated ground is the one answer nobody can defend later.")
    if status == "fulfilled" and request["identity_verified_at"] is None:
        raise TrustError(
            "conflict",
            "That request's identity has not been verified. Fulfilling an unverified request is "
            "how somebody else's data gets handed over or erased.", status=409)

    with sensitive.perform(actor, "platform.privacy.decide", action="privacy.close",
                           # The note is bound too. It is the stated ground for
                           # a refusal — the one answer nobody can defend later
                           # without it — and leaving it out of the payload
                           # meant an approver agreed to "refuse this request"
                           # and the requester could then file any reason at
                           # all against that approval.
                           payload={"request_uid": uid, "status": status, "note": note},
                           reason=note or f"Privacy request {status}.",
                           impact=("Fulfils the request. What was done is already done; this "
                                   "records that it is finished." if status == "fulfilled"
                                   else f"Closes the request as {status}."),
                           organization_id=request["organization_id"],
                           target_type="privacy_request", target_id=uid, risk="high",
                           password=password, totp=totp) as cur:
        cur.execute(
            "UPDATE privacy_requests SET status = %s, outcome_note = NULLIF(%s, ''), "
            "closed_at = NOW(), updated_at = NOW() "
            "WHERE request_uid::text = %s AND status NOT IN ('fulfilled', 'refused', 'withdrawn') "
            "RETURNING id", [status, note, uid])
        row = cur.fetchone()
        if row is None:
            raise TrustError("conflict", "That request was closed by somebody else first.",
                             status=409)
        _step(cur, int(row["id"]), status, actor.user_id, note)
        authz_audit.change(cur, actor, "PLATFORM_PRIVACY_REQUEST_CLOSED",
                           organization_id=request["organization_id"] or _platform_org(),
                           resource_type="privacy_request", resource_id=uid,
                           action="platform.privacy.decide", reason=note,
                           previous={"status": request["status"]}, new={"status": status})
    return detail_of(uid) or {}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, open_only: bool = False, kind: str | None = None,
            overdue_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    if not available():
        return []
    rows = fetch_all(
        """
        SELECT p.request_uid::text AS uid, p.kind, p.status, p.subject_email, p.received_at,
               p.due_at, p.closed_at, p.identity_verified_at, p.identity_verified_how,
               p.due_at < NOW() AND p.closed_at IS NULL AS overdue,
               o.name AS organization, o.org_uid::text AS organization_uid,
               u.email AS subject_account, l.email AS logged_by,
               (SELECT count(*) FROM privacy_request_steps s WHERE s.request_id = p.id) AS steps
          FROM privacy_requests p
          LEFT JOIN organizations o ON o.id = p.organization_id
          LEFT JOIN app_users u ON u.id = p.subject_user_id
          LEFT JOIN app_users l ON l.id = p.logged_by
         WHERE (NOT %s OR p.status NOT IN ('fulfilled', 'refused', 'withdrawn'))
           AND (%s::text IS NULL OR p.kind = %s)
           AND (NOT %s OR (p.due_at < NOW() AND p.closed_at IS NULL))
         ORDER BY (p.closed_at IS NULL) DESC, p.due_at
         LIMIT %s
        """,
        [open_only, kind, kind, overdue_only, max(1, min(limit, 200))])
    return [dict(r) for r in rows]


def detail_of(uid: str) -> dict[str, Any] | None:
    if not available():
        return None
    row = fetch_one(
        """
        SELECT p.id, p.request_uid::text AS uid, p.kind, p.status, p.subject_email,
               p.organization_id, p.received_at, p.due_at, p.closed_at, p.outcome_note,
               p.identity_verified_at, p.identity_verified_how, p.notes,
               p.due_at < NOW() AND p.closed_at IS NULL AS overdue,
               o.name AS organization, o.org_uid::text AS organization_uid,
               u.email AS subject_account, l.email AS logged_by
          FROM privacy_requests p
          LEFT JOIN organizations o ON o.id = p.organization_id
          LEFT JOIN app_users u ON u.id = p.subject_user_id
          LEFT JOIN app_users l ON l.id = p.logged_by
         WHERE p.request_uid::text = %s
        """,
        [uid])
    if row is None:
        return None
    steps = fetch_all(
        "SELECT s.step, s.state, s.detail, s.evidence_kind, s.evidence_uid, s.created_at, "
        "u.email AS actor FROM privacy_request_steps s LEFT JOIN app_users u ON u.id = s.actor_id "
        "WHERE s.request_id = %s ORDER BY s.id", [row["id"]])
    return {**{k: v for k, v in row.items() if k != "id"},
            "steps": steps,
            "answered_by": ANSWERED_BY.get(row["kind"], ""),
            "response_days_note": "The deadline came from the privacy.response_days setting at "
                                  "the time this was logged. It is a configured policy, not a "
                                  "statutory period."}


def summary() -> dict[str, Any]:
    """The obligation picture: what is open, and what is late."""
    if not available():
        return {"configured": False, "open": 0, "overdue": 0, "kinds": ANSWERED_BY,
                "response_days": response_days()}
    counts = fetch_one(
        """
        SELECT count(*) FILTER (WHERE status NOT IN ('fulfilled', 'refused', 'withdrawn'))
                   AS open,
               count(*) FILTER (WHERE closed_at IS NULL AND due_at < NOW()) AS overdue,
               count(*) FILTER (WHERE status = 'identity_unverified') AS identity_unverified,
               count(*) AS total
          FROM privacy_requests
        """) or {}
    soon = fetch_all(
        "SELECT request_uid::text AS uid, kind, due_at FROM privacy_requests "
        "WHERE closed_at IS NULL AND due_at < NOW() + INTERVAL '7 days' ORDER BY due_at LIMIT 20")
    return {
        "configured": True,
        **{k: int(v or 0) for k, v in counts.items()},
        "due_within_seven_days": [dict(r) for r in soon],
        "response_days": response_days(),
        "response_days_note": "A configured policy. This repository does not state how long the "
                              "law allows, and nothing here should be read as saying so.",
        "kinds": ANSWERED_BY,
    }


def due_soon(cur) -> int:
    """Tell the staff about requests approaching their deadline. Housekeeping.

    Nothing depends on this running: `summary()` and the listing compute
    lateness from `due_at` on every read, so a request is overdue whether or
    not anybody was told.
    """
    if not available():
        return 0
    cur.execute(
        "SELECT count(*) AS n FROM privacy_requests WHERE closed_at IS NULL "
        "AND due_at < NOW() + INTERVAL '3 days'")
    count = int(cur.fetchone()["n"])
    if count:
        try:
            from Backend.notifications import operator

            operator.notify_operator(cur, "privacy_due", severity="warning",
                                     detail=f"{count} within three days of the deadline.")
        except Exception:  # noqa: BLE001 - never fail the pass over a notice
            log.debug("privacy deadlines: operators not notified")
    return count


def _step(cur, request_id: int, name: str, actor_id: int | None, detail: str | None, *,
          state: str = "done", evidence_kind: str | None = None,
          evidence_uid: str | None = None) -> None:
    cur.execute(
        "INSERT INTO privacy_request_steps (request_id, step, state, detail, evidence_kind, "
        "evidence_uid, actor_id) VALUES (%s, %s, %s, NULLIF(%s, ''), %s, %s, %s)",
        [request_id, name, state, (detail or "")[:2000], evidence_kind, evidence_uid, actor_id])


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None
