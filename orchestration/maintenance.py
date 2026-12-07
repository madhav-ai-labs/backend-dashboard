"""The housekeeping that makes a retention promise true.

    run_once()   -> one pass, under a lock; safe to call from any process

A retention window that nothing enforces is a sentence in a policy. Before
this, `retention.sweep()` and `exports.sweep()` existed and were called by
nothing, finished jobs kept the text they were given and the text they produced
for ever, and the search query log only grew.

One pass does nine things, each on its own so that one failing does not stop
the rest (the ninth, not numbered below: counters of failed sign-ins against
addresses that have no account are dropped a day after they went quiet):

1. **Due deletion requests** (`retention/deletion.execute_due`) — a matter
   deleted thirty days ago is actually removed, from every store.
2. **Due account deletions** (`account/deletion.execute_due`) — an account
   closed thirty days ago is removed: its Personal workspace, its sign-in
   details, its profile and the records naming it.
3. **Unconfirmed accounts** — an account registered more than
   `auth.unverified_account_days` ago (7) that never returned its code is
   removed, so the address is free for whoever really holds it.
4. **The retention sweep** — items marked before deletion requests existed.
5. **Expired exports** — the file leaves the disk when its link expires.
6. **Old job records** — a job that finished more than
   `retention.job_records_days` ago (30) is emptied of its payload, result and
   stream frames. The row stays: counts and provenance do not need the text.
7. **Old search events** — query-log rows tied to a workspace and older than
   `retention.search_events_days` (180) are deleted.
8. **Delivered mail** — outbox rows that were sent more than
   `retention.outbound_messages_days` ago (30) are deleted. Unsent ones stay.

The windows are platform settings, read each pass, and `0` switches that step
off. Nothing here marks anything for deletion: it only carries out what was
already scheduled or already expired.

An advisory lock makes the pass single-flight across processes, so a second API
instance skips rather than racing the first.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from Backend.authz import settings as platform_settings
from Backend.db import db_cursor, fetch_all

log = logging.getLogger("madhav.orchestration.maintenance")

LOCK_KEY = "madhav:maintenance"
DEFAULT_JOB_RECORD_DAYS = 30
DEFAULT_SEARCH_EVENT_DAYS = 180
DEFAULT_OUTBOUND_MESSAGE_DAYS = 30
BATCH = 500


def _due_deletions() -> dict[str, Any]:
    from Backend.retention import deletion

    return deletion.execute_due(limit=100)


def _due_accounts() -> dict[str, Any]:
    """Accounts whose grace period has ended: removed, store by store."""
    from Backend.account import deletion

    return deletion.execute_due(limit=50)


def _unconfirmed_accounts() -> dict[str, Any]:
    """Accounts registered and never confirmed: removed, so the address is free again."""
    from Backend.account import deletion
    from Backend.auth import email_verification

    days = platform_settings.get_int("auth.unverified_account_days", email_verification.DEFAULT_UNVERIFIED_DAYS)
    removed = failed = 0
    for user_id in email_verification.stale_unverified(days):
        try:
            done = deletion.erase_now(user_id, reason="registration was never confirmed")["state"] == "completed"
        except Exception as exc:  # noqa: BLE001  (one account must not stop the pass)
            log.error("removing unconfirmed account %s failed: %s", user_id, type(exc).__name__)
            done = False
        removed += int(done)
        failed += int(not done)
    return {"window_days": days, "accounts_removed": removed, "failed": failed}


def _login_throttle() -> dict[str, Any]:
    """Counters for sign-in attempts against addresses with no account, a day after they went quiet."""
    from Backend.auth import throttle

    return throttle.prune(days=1)


def _retention_sweep() -> dict[str, Any]:
    from Backend.retention import service

    swept = service.sweep(limit=100)
    return {"examined": swept["examined"], "purged": len(swept["purged"]), "held": len(swept["held"]),
            "failed": len(swept["failed"])}


def _expired_exports() -> dict[str, Any]:
    from Backend.exports import service

    return service.sweep()


def _governance_expiry() -> dict[str, Any]:
    """Tidy approvals and step-up proofs that have run out of time.

    Housekeeping, not enforcement, and the difference matters. Every lookup in
    `governance/approvals.py` and `security/stepup.py` carries its own
    `expires_at > NOW()`, so an expired approval is already inert and an
    expired proof already unspendable. This pass only makes the operational
    inbox tell the truth and keeps the tables from growing without end.

    If it never runs, nothing becomes permitted that should not be — which is
    the property `support/service.py::live_grant` documents and the reason the
    expiry is in the WHERE clause rather than here.
    """
    from Backend.db import db_cursor
    from Backend.governance import approvals
    from Backend.security import stepup

    if not (approvals.available() or stepup.available()):
        return {"skipped": "not_installed"}
    with db_cursor(commit=True) as cur:
        expired = approvals.expire_due(cur)
        pruned = stepup.prune(cur)
    return {"approvals_expired": expired, "step_ups_pruned": pruned}


def prune_job_records(days: int | None = None, *, organization_id: int | None = None) -> dict[str, Any]:
    """Empty finished jobs older than the window. Returns how many.

    `organization_id` narrows the pass to one workspace (an operator acting on
    a request, or a check suite); the scheduled pass covers all of them.
    """
    from Backend.retention import deletion

    window = platform_settings.get_int("retention.job_records_days", DEFAULT_JOB_RECORD_DAYS) if days is None else days
    if window <= 0:
        return {"skipped": "disabled"}
    rows = fetch_all(
        """
        SELECT id FROM orch_jobs
        WHERE status NOT IN ('created', 'queued', 'running', 'retrying', 'committing')
          AND COALESCE(finished_at, updated_at) < NOW() - make_interval(days => %s)
          AND NOT (payload ? 'scrubbed')
          AND (%s::bigint IS NULL OR organization_id = %s)
        ORDER BY id LIMIT %s
        """,
        [window, organization_id, organization_id, BATCH])
    return {"window_days": window, "job_records_emptied": deletion.scrub_job_records([int(r["id"]) for r in rows])}


def prune_search_events(days: int | None = None, *, organization_id: int | None = None) -> dict[str, Any]:
    """Delete query-log rows older than the window. Only rows tied to a
    workspace: those are the ones that record what somebody searched for."""
    window = (platform_settings.get_int("retention.search_events_days", DEFAULT_SEARCH_EVENT_DAYS)
              if days is None else days)
    if window <= 0:
        return {"skipped": "disabled"}
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            DELETE FROM search_learning_events WHERE id IN (
                SELECT id FROM search_learning_events
                WHERE organization_id IS NOT NULL AND created_at < NOW() - make_interval(days => %s)
                  AND (%s::bigint IS NULL OR organization_id = %s)
                ORDER BY id LIMIT %s)
            RETURNING id
            """,
            [window, organization_id, organization_id, BATCH])
        return {"window_days": window, "search_events_deleted": len(cur.fetchall())}


def prune_outbound_messages(days: int | None = None, *, organization_id: int | None = None) -> dict[str, Any]:
    """Delete delivered mail older than the window.

    The outbox keeps each message's body so it can be delivered and retried.
    Once sent, that body is an invitation link or a one-time code that has long
    expired — and the address it went to. Unsent messages are kept: they are
    still owed.
    """
    window = (platform_settings.get_int("retention.outbound_messages_days", DEFAULT_OUTBOUND_MESSAGE_DAYS)
              if days is None else days)
    if window <= 0:
        return {"skipped": "disabled"}
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            DELETE FROM outbound_messages WHERE id IN (
                SELECT id FROM outbound_messages
                WHERE status = 'sent' AND created_at < NOW() - make_interval(days => %s)
                  AND (%s::bigint IS NULL OR organization_id = %s)
                ORDER BY id LIMIT %s)
            RETURNING id
            """,
            [window, organization_id, organization_id, BATCH])
        return {"window_days": window, "messages_deleted": len(cur.fetchall())}


def _registry_converge() -> dict[str, Any]:
    """Make the registry tables match the product catalogue, and tidy expired
    feature-flag targets.

    Housekeeping, like `governance` above. A sync changes no decision — an
    administrator's `admin_state`, its reason and its history are never
    overwritten by a code deployment — and reconciliation reads the catalogue
    and the deployment live, so a registry that has never synced still reports
    the truth. It simply has no rows for a decision to hang on.

    A flag target's expiry is in the WHERE clause of every read, so an expired
    target is already inert before this runs.
    """
    from Backend.db import db_cursor
    from Backend.product import flags
    from Backend.product import service as registry

    out = dict(registry.converge())
    if flags.available():
        with db_cursor(commit=True) as cur:
            out["flag_targets_pruned"] = flags.prune(cur)
    return out


def _complimentary_lapse() -> dict[str, Any]:
    """End complimentary grants whose date has passed, and put the plans back.

    **The one step in the Command Center that has to run for a rule to take
    effect**, and it is worth knowing why. An entitlement is materialised — the
    engine reads `org_entitlements` on every request — so when free access ends
    something must write the previous plan back. The alternative, looking a
    grant up on the authorization path, would put a commercial table between
    every request and its answer.

    So this one fails open commercially: a grant that has lapsed but has not
    been swept leaves a customer with access they are no longer entitled to,
    which costs money and nothing else. `commercial/grants.py::overdue` reports
    exactly that state, so it is visible rather than silent. Running it twice is
    harmless and running it late is the only cost: each grant is claimed by a
    compare-and-set, and the restore is a compare-and-set on the entitlement
    version — so a customer who bought a plan during their free month is not
    downgraded.
    """
    from Backend.commercial import grants
    from Backend.db import db_cursor

    if not grants.available():
        return {"skipped": "not_installed"}
    with db_cursor(commit=True) as cur:
        return grants.lapse_due(cur)


def _objective_measurements() -> dict[str, Any]:
    """Record one measurement per service objective, so a trend exists.

    Measuring on read is always current and can never answer "did we meet it
    last month", which is the question an objective is written for. Each
    measurement is an append; nothing is recomputed and nothing is overwritten,
    so a missed pass is a gap in the trend and never a wrong figure.

    Housekeeping: if it never runs, every objective still reads correctly when
    looked at — it simply has no history behind it.
    """
    from Backend.db import db_cursor
    from Backend.operations import continuity

    if not continuity.available():
        return {"skipped": "not_installed"}
    with db_cursor(commit=True) as cur:
        return continuity.measure_all(cur)


def _privacy_deadlines() -> dict[str, Any]:
    """Tell the staff about privacy requests approaching their deadline.

    Housekeeping only. Lateness is computed from `due_at` on every read, so a
    request is overdue whether or not anybody was told — this pass only makes
    the operational inbox say so.
    """
    from Backend.db import db_cursor
    from Backend.trust import privacy

    if not privacy.available():
        return {"skipped": "not_installed"}
    with db_cursor(commit=True) as cur:
        return {"due_within_three_days": privacy.due_soon(cur)}


def _client_events() -> dict[str, Any]:
    """Events whose cancellation window has expired become delivery rows."""
    from Backend.client_comms import orchestrator

    return orchestrator.dispatch_due()


def _client_deliveries() -> dict[str, Any]:
    """Delivery rows reach a channel. Email is queued here, not sent here."""
    from Backend.client_comms import orchestrator

    return orchestrator.deliver_due()


def _webhook_delivery() -> dict[str, Any]:
    """POST what is queued for a firm's own automation, signed.

    After the client's own channels, deliberately: if the two ever contend for
    the same pass, the client hears first. A deployment with no
    WEBHOOK_SIGNING_KEY settles every delivery as `refused` rather than sending
    unsigned, which is visible in the endpoint's history.
    """
    from Backend.webhooks import delivery

    return delivery.deliver_due()


def _outbound_delivery() -> dict[str, Any]:
    """Send what is queued in `outbound_messages`.

    **The clock had no sender before this.** Delivery happened only through the
    seven inline `outbox.try_deliver()` calls on request threads, so a message
    that failed its inline attempt waited for an unrelated flow to try again —
    and a quiet deployment left mail queued indefinitely. The pruner below has
    been deleting sent mail on this clock all along; nothing was sending it.
    """
    from Backend.messaging import outbox

    return outbox.deliver_outbound()


STEPS: tuple[tuple[str, Callable[[], dict[str, Any]]], ...] = (
    ("deletions", _due_deletions),
    # After the items: an account's own content is removed by the walk above
    # when it is due, and by the account's removal when it is not.
    ("accounts", _due_accounts),
    ("unconfirmed_accounts", _unconfirmed_accounts),
    ("login_throttle", _login_throttle),
    ("retention", _retention_sweep),
    ("exports", _expired_exports),
    ("governance", _governance_expiry),
    ("registry", _registry_converge),
    ("complimentary", _complimentary_lapse),
    ("objectives", _objective_measurements),
    ("privacy", _privacy_deadlines),
    ("job_records", prune_job_records),
    ("search_events", prune_search_events),
    # In this order on purpose: within one pass a due event becomes a delivery,
    # the delivery queues an email, and the email is sent. The pruner stays
    # last so it never deletes something queued moments earlier.
    ("client_events", _client_events),
    ("client_deliveries", _client_deliveries),
    ("webhook_delivery", _webhook_delivery),
    ("outbound_delivery", _outbound_delivery),
    ("outbound_messages", prune_outbound_messages),
)


def run_once() -> dict[str, Any]:
    """One pass. Returns what each step did, or `{"skipped": "locked"}`.

    Each step's outcome is also written to `automation_runs`, so "did the
    retention sweep run last night" has an answer. That recording is
    best-effort and happens after the work: the steps have already committed
    by then, and losing the record of a pass is strictly better than undoing
    it. Before this existed the summary went to whoever called `run_once` and
    nowhere else, and a step that threw reached a log file and no screen.

    A step somebody has disabled is skipped and recorded as `disabled`, which
    is what makes that control real rather than a stored preference.
    """
    import time
    import uuid

    from Backend.automation import service as automation

    with db_cursor(commit=True) as lock:
        # Transaction-scoped, so it is released however this block ends —
        # including a crash, which a session lock on a pooled connection would
        # outlive.
        lock.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS held", [LOCK_KEY])
        if not lock.fetchone()["held"]:
            return {"skipped": "locked"}

        disabled = automation.disabled_steps()
        pass_uid = str(uuid.uuid4())
        summary: dict[str, Any] = {}
        recorded: list[dict[str, Any]] = []

        for name, step in STEPS:
            if name in disabled:
                summary[name] = {"skipped": "disabled"}
                recorded.append({"step": name, "outcome": "disabled", "summary": None,
                                 "duration_ms": 0})
                continue
            started = time.monotonic()
            try:
                summary[name] = step()
                outcome, error_type = "ok", None
            except Exception as exc:
                log.error("maintenance step %s failed: %s: %s", name, type(exc).__name__, exc, exc_info=exc)
                summary[name] = {"error": type(exc).__name__}
                outcome, error_type = "error", type(exc).__name__
            recorded.append({"step": name, "outcome": outcome,
                             "summary": summary[name] if outcome == "ok" else None,
                             "error_type": error_type,
                             "duration_ms": int((time.monotonic() - started) * 1000)})

        automation.record_pass(pass_uid, recorded)
        return summary
