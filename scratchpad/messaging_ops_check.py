"""The messaging ops surface: does it see the right things, and only those?

`operations/messaging.py` is the first view of the three queues that carry
everything this product sends. Two things have to be true of it and neither is
obvious from reading the code:

1. **It sees a stalled queue.** The failure it exists for is a relay that
   stopped entirely, which looks exactly like a busy hour if you measure
   depth. So `stalled` is derived from the age of the oldest waiting row, and
   section [2] drives that derivation with a fresh row and an old one -- the
   control matters as much as the case, because without it the assertion
   proves only that the field exists.

2. **It sees nothing it should not.** These tables hold the actual message:
   the client's address, the hearing date, the matter reference, the webhook
   body. So the suite plants a recognisable string in **every** such column
   and then looks for it in everything the three staff functions return. Same
   method `operations_check.py` uses on `orch_jobs`, applied to the tables
   that carry a lawyer's client's business.

Also proved: a suppressed delivery and a refused webhook are **not** counted
as failures and are **not** retriable (the gate and the guard did their jobs --
putting one back would send a message the product deliberately refused); retry
resets the attempt counter, so a retried row does not land back at the ceiling
on its first failure; a wrong-state retry is a 409 rather than a silent no-op;
and a queue whose schema is unapplied reports `installed: false` rather than
zero rows, which is a different claim.

## Two things this suite learned the hard way

**Every count here is a delta, never an absolute.** `health()` is deliberately
a view *across* tenants -- that is what makes it an operations view -- so on a
shared database its numbers include everybody else's. This dev database holds
51 queued emails whose oldest is 61 days old, so an assertion like
`stalled is False` can never pass and an assertion like `failed == 1` is
measuring the neighbours. Baseline first, then the delta.

**Inserts go through `execute`, not `fetch_one`.** `fetch_one` opens its cursor
without `commit=True`, so an `INSERT ... RETURNING` through it returns a real
id from a transaction that is then rolled back: the row appears to exist, the
suite reports it was recorded, and every later assertion silently measures a
table that never changed.

Self-cleaning: every row it writes is removed in `finally`, including on a
failure part-way through.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(BACKEND.parent))

from authz_fixture import Fixture, Suite  # noqa: E402

from Backend.db import (as_jsonb, execute, fetch_one, init_pool,  # noqa: E402
                        table_exists)
from Backend.operations import OperationsError, messaging  # noqa: E402

#: Planted in every column of the three queues that could carry somebody's
#: work. If any of these reaches a staff surface, the content rule is broken.
SECRETS = {
    "recipient": "SECRETADDRESS@ops-check.invalid",
    "subject": "SECRETSUBJECT",
    "body": "SECRETBODY",
    "last_error": "SECRETPROVIDERPROSE",
    "slots": "SECRETHEARINGDATE",
    "payload": "SECRETWEBHOOKBODY",
}

MARK = "messaging-ops-check"


def staff(fx: Fixture, user, *capabilities: str):
    p = fx.principal(user, user.personal_id)
    object.__setattr__(p, "_grants", frozenset((c, None) for c in capabilities))
    return p


def one(sql: str, params) -> dict:
    """An INSERT that actually commits. See the module docstring."""
    rows = execute(sql, params)
    return rows[0]


def queue_of(name: str) -> dict:
    return next(q for q in messaging.health()["queues"] if q["queue"] == name)


def main() -> int:
    init_pool()
    s = Suite("messaging-ops-check")
    fx = Fixture()
    made: list[tuple[str, int]] = []

    try:
        owner = fx.user("ops-owner")
        org = fx.firm("Ops Firm", owner=owner)
        engineer = fx.user("ops-engineer")
        fx.platform_staff(engineer, "admin")
        actor = staff(fx, engineer, "platform.jobs.read", "platform.jobs.retry",
                      "platform.incidents.read")

        have_client = table_exists("notification_deliveries")
        have_webhooks = table_exists("webhook_deliveries")
        base = {q["queue"]: q for q in messaging.health()["queues"]}

        # ------------------------------------------------------------------
        s.section("[1] A failed email, with the customer's words in every column")
        row = one(
            """
            INSERT INTO outbound_messages
                (organization_id, recipient, kind, subject, body, status, attempts, last_error)
            VALUES (%s, %s, %s, %s, %s, 'failed', 3, %s)
            RETURNING id, message_uid::text AS uid
            """,
            [org.id, SECRETS["recipient"], MARK, SECRETS["subject"],
             SECRETS["body"], SECRETS["last_error"]])
        made.append(("outbound_messages", int(row["id"])))
        email_uid = row["uid"]

        q = queue_of("email")
        s.check("the email queue is reported", q["installed"] is True)
        s.check("…and the failure is counted — as a delta, not an absolute",
                q["failed"] - base["email"]["failed"] == 1,
                f"{base['email']['failed']} -> {q['failed']}")
        s.check("…and reaches needs_attention in words",
                any("email" in a and "failed" in a
                    for a in messaging.health()["needs_attention"]))

        # ------------------------------------------------------------------
        s.section("[2] Age is the alarm, not depth")
        # The derivation itself, driven both ways. Doing this against the live
        # table is impossible here: this database is *already* stalled (51
        # queued, oldest 61 days), which is itself the finding this view
        # exists to surface.
        fresh = messaging._shape("email", {"waiting": 400, "oldest_waiting_seconds": 30},
                                 installed=True, retriable="failed")
        old = messaging._shape("email", {"waiting": 2,
                                         "oldest_waiting_seconds": messaging.STALL_SECONDS + 1},
                               installed=True, retriable="failed")
        s.check("a deep but fresh queue is NOT stalled — the control",
                fresh["stalled"] is False, f"400 waiting, 30s old")
        s.check("a nearly empty but old one IS", old["stalled"] is True,
                f"2 waiting, {messaging.STALL_SECONDS + 1}s old")
        s.check("…so depth is context and age is the alarm",
                fresh["waiting"] > old["waiting"] and not fresh["stalled"] and old["stalled"])
        empty = messaging._shape("email", {}, installed=True, retriable="failed")
        s.check("an empty queue has no age and is not stalled",
                empty["oldest_waiting_seconds"] is None and empty["stalled"] is False)

        # And the live queue agrees with its own measured age.
        live = queue_of("email")
        s.check("the live queue's flag follows its own oldest age",
                live["stalled"] == ((live["oldest_waiting_seconds"] or 0)
                                    > messaging.STALL_SECONDS),
                f"{live['oldest_waiting_seconds']}s stalled={live['stalled']}")

        # ------------------------------------------------------------------
        s.section("[3] A client delivery that was suppressed is not a failure")
        client_uid = None
        if have_client:
            ev = one(
                """
                INSERT INTO notification_events
                    (organization_id, event_type, payload, classification, occurred_at, state)
                VALUES (%s, 'hearing.date_changed', %s, 'client_shareable', NOW(), 'dispatched')
                RETURNING id
                """, [org.id, as_jsonb({"slot": SECRETS["slots"]})])
            made.append(("notification_events", int(ev["id"])))
            sup = one(
                """
                INSERT INTO notification_deliveries
                    (organization_id, event_id, channel, recipient_kind,
                     recipient_user_id, state, suppression_reason, rendered_slots,
                     idempotency_key)
                VALUES (%s, %s, 'email', 'user', %s, 'suppressed', 'no_consent', %s, %s)
                RETURNING id, delivery_uid::text AS uid
                """, [org.id, ev["id"], owner.id, as_jsonb({"when": SECRETS["slots"]}),
                      f"{MARK}-suppressed-{ev['id']}"])
            made.append(("notification_deliveries", int(sup["id"])))
            fail = one(
                """
                INSERT INTO notification_deliveries
                    (organization_id, event_id, channel, recipient_kind,
                     recipient_user_id, state, last_error_code, attempts, rendered_slots,
                     idempotency_key)
                VALUES (%s, %s, 'email', 'user', %s, 'failed', 'smtp_refused', 5, %s, %s)
                RETURNING id, delivery_uid::text AS uid
                """, [org.id, ev["id"], owner.id, as_jsonb({"when": SECRETS["slots"]}),
                      f"{MARK}-failed-{ev['id']}"])
            made.append(("notification_deliveries", int(fail["id"])))
            client_uid = fail["uid"]
            # The attempt row the orchestrator writes on every try. Without it
            # the delivery carries an error code that nothing ever recorded
            # happening, which is not a state the product can produce.
            att = one(
                """
                INSERT INTO delivery_attempts
                    (organization_id, delivery_id, attempt_number, provider, result,
                     error_code, started_at, finished_at)
                VALUES (%s, %s, 5, 'smtp', 'failed', 'smtp_refused',
                        NOW() - make_interval(secs => 2), NOW())
                RETURNING id
                """, [org.id, fail["id"]])
            made.append(("delivery_attempts", int(att["id"])))

            cq = queue_of("client_updates")
            s.check("a suppressed delivery is counted separately",
                    cq.get("suppressed", 0) - base["client_updates"].get("suppressed", 0) == 1,
                    cq.get("suppressed"))
            s.check("…and is NOT counted as a failure",
                    cq["failed"] - base["client_updates"]["failed"] == 1,
                    f"{base['client_updates']['failed']} -> {cq['failed']} (the one real failure)")
            dl = messaging.dead_letters(limit=500)
            s.check("…and is not in the dead letters",
                    not any(r["uid"] == sup["uid"] for r in dl))
            s.check("the genuinely failed one is", any(r["uid"] == client_uid for r in dl))
        else:
            s.check("client_updates reports not installed rather than zero",
                    queue_of("client_updates")["installed"] is False)

        # ------------------------------------------------------------------
        s.section("[4] A refused webhook is the configuration, not a failure")
        dead_uid = refused_uid = None
        if have_webhooks:
            ep = one(
                """
                INSERT INTO webhook_endpoints (organization_id, url, event_types, status)
                VALUES (%s, 'https://93.184.216.34/ops-check', ARRAY['webhook.test'], 'active')
                RETURNING id
                """, [org.id])
            made.append(("webhook_endpoints", int(ep["id"])))
            for state, key in (("dead", "d"), ("refused", "r")):
                wd = one(
                    """
                    INSERT INTO webhook_deliveries
                        (organization_id, endpoint_id, event_type, payload,
                         idempotency_key, state, attempts)
                    VALUES (%s, %s, 'webhook.test', %s, %s, %s, 6)
                    RETURNING id, delivery_uid::text AS uid
                    """,
                    [org.id, ep["id"], as_jsonb({"note": SECRETS["payload"]}),
                     f"{MARK}-{key}", state])
                made.append(("webhook_deliveries", int(wd["id"])))
                if state == "dead":
                    dead_uid = wd["uid"]
                else:
                    refused_uid = wd["uid"]

            wq = queue_of("webhooks")
            s.check("a refused delivery is counted separately",
                    wq.get("refused", 0) - base["webhooks"].get("refused", 0) == 1,
                    wq.get("refused"))
            s.check("…and is NOT counted as a failure",
                    wq["failed"] - base["webhooks"]["failed"] == 0, wq["failed"])
            s.check("…while the one that gave up is counted as dead",
                    wq.get("dead", 0) - base["webhooks"].get("dead", 0) == 1,
                    wq.get("dead"))
            dl = messaging.dead_letters(limit=500)
            s.check("…and a refusal is not offered as something to put back",
                    not any(r["uid"] == refused_uid for r in dl))
            s.check("one that gave up is", any(r["uid"] == dead_uid for r in dl))
        else:
            s.check("webhooks reports not installed rather than zero",
                    queue_of("webhooks")["installed"] is False)

        # ------------------------------------------------------------------
        s.section("[5] Nothing anybody wrote reaches a staff surface")
        seen = " ".join([
            repr(messaging.health()),
            repr(messaging.failing(window_minutes=10080)),
            repr(messaging.dead_letters(limit=500)),
        ])
        for name, needle in SECRETS.items():
            s.check(f"…not the {name}", needle not in seen,
                    "LEAKED" if needle in seen else "")
        s.check("…and not the recipient's domain either",
                "ops-check.invalid" not in seen)

        # ------------------------------------------------------------------
        s.section("[6] Providers report configured and healthy as two questions")
        providers = {p["provider"]: p for p in messaging.health()["providers"]}
        s.check("smtp is listed", "smtp" in providers)
        s.check("…and does not claim a health it cannot measure",
                providers["smtp"]["health"] == "not_measurable",
                providers["smtp"]["health"])
        s.check("whatsapp is named as not configured rather than omitted",
                providers.get("whatsapp", {}).get("configured") is False)
        s.check("…and says nothing falls back to a shared number",
                "shared number" in providers.get("whatsapp", {}).get("detail", ""))
        if have_webhooks:
            s.check("webhooks reports endpoint health", "webhooks" in providers)

        # ------------------------------------------------------------------
        s.section("[7] Retry: one at a time, with a reason, and only from the right state")
        err = Suite.raises(messaging.retry, actor, "nonsense", email_uid, reason="a" * 12)
        s.check("an unknown queue is refused",
                isinstance(err, OperationsError) and err.code == "unknown_queue", err)

        queued = one(
            "INSERT INTO outbound_messages (organization_id, recipient, kind, subject, body)"
            " VALUES (%s, %s, %s, 'subj', 'body') RETURNING id, message_uid::text AS uid",
            [org.id, "queued@ops-check.invalid", MARK])
        made.append(("outbound_messages", int(queued["id"])))
        err = Suite.raises(messaging.retry, actor, "email", queued["uid"],
                           reason="putting it back for the suite")
        s.check("a queued message cannot be 'put back' — it never left",
                isinstance(err, OperationsError) and err.status == 409, err)

        if have_webhooks and refused_uid:
            err = Suite.raises(messaging.retry, actor, "webhooks", refused_uid,
                               reason="putting it back for the suite")
            s.check("a refused webhook cannot be retried — fix the endpoint, not the row",
                    isinstance(err, OperationsError) and err.status == 409, err)

        out = messaging.retry(actor, "email", email_uid, reason="putting it back for the suite")
        s.check("a failed email can be put back", out["state"] == "queued", out)
        back = fetch_one("SELECT status, attempts FROM outbound_messages "
                         "WHERE message_uid::text = %s", [email_uid])
        s.check("…and its attempt counter is reset", int(back["attempts"]) == 0,
                back["attempts"])
        s.check("…so it is not one failure from the ceiling again",
                back["status"] == "queued")
        audited = fetch_one(
            "SELECT count(*) AS n FROM audit_events WHERE event_type = %s "
            "AND resource_id = %s", ["PLATFORM_DELIVERY_RETRIED", email_uid])
        s.check("…and the staff decision is on the audit chain",
                int(audited["n"]) == 1, audited["n"])

        if have_webhooks and dead_uid:
            out = messaging.retry(actor, "webhooks", dead_uid, reason="putting it back now")
            s.check("a dead webhook delivery goes back to pending",
                    out["state"] == "pending", out)
            wrow = fetch_one("SELECT state, attempts, available_at <= NOW() AS due "
                             "FROM webhook_deliveries WHERE delivery_uid::text = %s",
                             [dead_uid])
            s.check("…due immediately, with attempts reset",
                    int(wrow["attempts"]) == 0 and wrow["due"] is True, dict(wrow))

        # ------------------------------------------------------------------
        s.section("[8] Failures are grouped two ways, as the jobs view is")
        f = messaging.failing(window_minutes=10080)
        s.check("by error class", isinstance(f["by_error"], list))
        s.check("…and by tenant", isinstance(f["by_tenant"], list))
        s.check("the window is echoed back", f["window_minutes"] == 10080)
        if have_client:
            s.check("a real failure's error class is grouped",
                    any(r.get("error_code") == "smtp_refused" for r in f["by_error"]),
                    [r.get("error_code") for r in f["by_error"]][:5])

    except Exception as exc:  # noqa: BLE001
        # `s.finish()` in the `finally` below exits the process, which would
        # otherwise swallow this entirely and print a pass over a suite that
        # stopped half way. It did exactly that once.
        import traceback
        traceback.print_exc()
        s.check("the suite ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        for table, row_id in reversed(made):
            try:
                execute(f"DELETE FROM {table} WHERE id = %s", [row_id])
            except Exception:  # noqa: BLE001 - best effort; the fixture purge follows
                pass
        try:
            execute("DELETE FROM outbound_messages WHERE kind = %s", [MARK])
        except Exception:  # noqa: BLE001
            pass
        s.finish(fx)
    return 1 if s.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
