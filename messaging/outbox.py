"""Outbound messages: invitations, verification codes and client updates.

Every message is written to `outbound_messages` inside the transaction that
created it, then delivered by SMTP when a host is configured. With no SMTP
host (local development, the test suites) messages stay queued — nothing is
silently dropped and nothing pretends to have been sent. Bodies may contain
one-time codes, so they are never logged.

## Why this file grew

It used to select queued rows with `fetch_all` and settle them with `execute`,
on separate connections. Three things were wrong with that, and all three only
bite once something other than a request thread calls it:

- **Two drains sent the same message twice.** There was no claim: both callers
  selected the same ids and both sent. Harmless while the only callers were
  the seven inline `try_deliver()` calls after a commit, and a live double-send
  the moment a worker runs on a clock.
- **A connection-level failure lost the attempt.** If SMTP itself was
  unreachable the handler logged a type name and returned, leaving rows
  `queued` with `attempts` unincremented and nothing to stop the next caller
  retrying immediately, for ever.
- **Every failure was treated alike.** A refused recipient and a timed-out
  connection both burned one of five attempts. The first can never succeed and
  should stop; the second should wait and try again.

So delivery now **claims** rows under a lease and **classifies** what went
wrong. The claim is `FOR UPDATE SKIP LOCKED` plus a push of `available_at` into
the future, in one statement: two workers cannot take the same row, and a
worker that dies mid-send leaves rows that become due again by themselves when
the lease lapses. No status value was added for this on purpose — a lease in
`available_at` needs no new state, and `queued | sent | failed` stays the whole
vocabulary a reader has to understand.

**An outage must not destroy the queue.** A connection-level failure defers the
claimed rows without incrementing `attempts`, because it is not the message's
fault; only a per-message failure spends an attempt. That keeps the promise in
`retention_matrix.md` that unsent mail is kept until sent.

## Before the schema is applied

`available_at` and `idempotency_key` arrive with `schema/client_comms.sql`.
Until it is applied this module falls back to the original query, so pulling
this code without applying the SQL changes nothing. `claim_supported()` is what
decides, and it is cached per process.
"""
from __future__ import annotations

import logging
import random
import smtplib
from email.message import EmailMessage
from typing import Any

from Backend.config import get_settings
from Backend.db import column_exists, db_cursor, execute, fetch_all

log = logging.getLogger("madhav.messaging")

#: How many times one message is attempted before it is left `failed`.
MAX_ATTEMPTS = 5

#: How many rows the clock's sender takes per pass, unless
#: `messaging.delivery_batch` says otherwise.
DEFAULT_BATCH = 100

#: How long a claimed row stays invisible to other workers. Long enough for a
#: slow SMTP conversation, short enough that a crashed worker's rows come back
#: without an operator.
LEASE_SECONDS = 120

#: A connection-level failure is an outage, not a bad message. Defer and keep
#: the attempt budget intact.
OUTAGE_DEFER_SECONDS = 300

#: Per-message transient backoff, by attempts already spent. Jittered below.
_BACKOFF_SECONDS = (60, 300, 900, 3600, 10800)

#: Exceptions that will never succeed by being tried again: the recipient, the
#: sender or the message itself is the problem.
_PERMANENT = (
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPSenderRefused,
    smtplib.SMTPNotSupportedError,
)

#: A configuration problem. Retrying cannot fix it, but dead-lettering every
#: queued message because one password is wrong would be worse, so these defer
#: without spending the budget — the same treatment as an outage.
_CONFIG = (smtplib.SMTPAuthenticationError,)


def classify(exc: BaseException) -> str:
    """`permanent` | `config` | `transient`, as the retry rules below read it."""
    if isinstance(exc, _PERMANENT):
        return "permanent"
    if isinstance(exc, _CONFIG):
        return "config"
    if isinstance(exc, smtplib.SMTPResponseException):
        # 5xx is the server saying "never"; 4xx is "not now".
        return "permanent" if 500 <= int(exc.smtp_code or 0) < 600 else "transient"
    return "transient"


def backoff_seconds(attempts: int) -> int:
    """Bounded exponential backoff with jitter, so a fleet does not retry in lockstep."""
    base = _BACKOFF_SECONDS[min(attempts, len(_BACKOFF_SECONDS) - 1)]
    return max(30, int(base * random.uniform(0.5, 1.5)))


_claim_supported: bool | None = None


def claim_supported() -> bool:
    """Whether `schema/client_comms.sql` has been applied. Cached per process."""
    global _claim_supported
    if _claim_supported is None:
        _claim_supported = column_exists("outbound_messages", "available_at")
    return _claim_supported


def queue(cur, *, recipient: str, kind: str, subject: str, body: str,
          organization_id: int | None = None, channel: str = "email",
          idempotency_key: str | None = None) -> str | None:
    """Write one message to the outbox, in the caller's transaction.

    `idempotency_key` makes the write safe to repeat: a second queue of the same
    logical message is dropped rather than duplicated, and `None` is returned so
    the caller can tell. It needs `schema/client_comms.sql`; without it the key
    is ignored and the row is written as before.
    """
    if idempotency_key and claim_supported():
        cur.execute(
            """
            INSERT INTO outbound_messages
                   (organization_id, recipient, kind, subject, body, channel, idempotency_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING message_uid::text AS uid
            """,
            [organization_id, recipient, kind, subject, body, channel, idempotency_key],
        )
        row = cur.fetchone()
        return row["uid"] if row else None

    if claim_supported():
        cur.execute(
            """
            INSERT INTO outbound_messages
                   (organization_id, recipient, kind, subject, body, channel)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING message_uid::text AS uid
            """,
            [organization_id, recipient, kind, subject, body, channel],
        )
        return cur.fetchone()["uid"]

    cur.execute(
        """
        INSERT INTO outbound_messages (organization_id, recipient, kind, subject, body)
        VALUES (%s, %s, %s, %s, %s) RETURNING message_uid::text AS uid
        """,
        [organization_id, recipient, kind, subject, body],
    )
    return cur.fetchone()["uid"]


def smtp_configured() -> bool:
    return bool(get_settings().smtp_host)


def _claim(limit: int) -> list[dict[str, Any]]:
    """Take up to `limit` due email rows under a lease. Email only, by design.

    A WhatsApp row must never be picked up by the SMTP sender, so the channel is
    part of the predicate rather than something the loop below checks.
    """
    if not claim_supported():
        # Pre-migration: the original query, unchanged. No claim is possible, so
        # this is still only safe from one caller at a time — which is what the
        # seven inline `try_deliver()` sites have always been.
        return fetch_all(
            "SELECT id, recipient, subject, body, attempts FROM outbound_messages "
            "WHERE status = 'queued' AND attempts < %s ORDER BY id LIMIT %s",
            [MAX_ATTEMPTS, limit])

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            WITH due AS (
                SELECT id FROM outbound_messages
                 WHERE status = 'queued'
                   AND channel = 'email'
                   AND attempts < %s
                   AND available_at <= NOW()
                 ORDER BY available_at, id
                   FOR UPDATE SKIP LOCKED
                 LIMIT %s
            )
            UPDATE outbound_messages m
               SET available_at = NOW() + make_interval(secs => %s)
              FROM due
             WHERE m.id = due.id
            RETURNING m.id, m.recipient, m.subject, m.body, m.attempts
            """,
            [MAX_ATTEMPTS, limit, LEASE_SECONDS],
        )
        return list(cur.fetchall())


def _settle_sent(message_id: int) -> None:
    execute("UPDATE outbound_messages SET status = 'sent', sent_at = NOW(), "
            "attempts = attempts + 1 WHERE id = %s", [message_id])


def _settle_failure(row: dict[str, Any], exc: BaseException) -> None:
    """Spend an attempt, or defer without spending one, according to the cause."""
    kind = classify(exc)
    code = type(exc).__name__
    attempts = int(row.get("attempts") or 0)

    if not claim_supported():
        # Pre-migration behaviour, kept so this code is safe to deploy early.
        execute("UPDATE outbound_messages SET attempts = attempts + 1, last_error = %s, "
                "status = CASE WHEN attempts + 1 >= %s THEN 'failed' ELSE 'queued' END "
                "WHERE id = %s", [code, MAX_ATTEMPTS, row["id"]])
        return

    if kind == "permanent":
        # It cannot succeed. Stop now rather than after five identical refusals.
        execute("UPDATE outbound_messages SET status = 'failed', attempts = attempts + 1, "
                "last_error = %s WHERE id = %s", [code, row["id"]])
        return

    if kind == "config":
        # Not this message's fault. Defer, keep the budget, let the operator fix it.
        execute("UPDATE outbound_messages SET last_error = %s, "
                "available_at = NOW() + make_interval(secs => %s) WHERE id = %s",
                [code, OUTAGE_DEFER_SECONDS, row["id"]])
        return

    execute("UPDATE outbound_messages SET attempts = attempts + 1, last_error = %s, "
            "status = CASE WHEN attempts + 1 >= %s THEN 'failed' ELSE 'queued' END, "
            "available_at = NOW() + make_interval(secs => %s) WHERE id = %s",
            [code, MAX_ATTEMPTS, backoff_seconds(attempts), row["id"]])


def _defer_claimed(rows: list[dict[str, Any]], exc: BaseException) -> None:
    """SMTP itself was unreachable: give the whole claim back, budget intact.

    Deliberately does not increment `attempts`. An outage lasting longer than
    five worker passes would otherwise mark every queued message `failed`, which
    would turn a provider problem into lost mail.
    """
    if not rows or not claim_supported():
        return
    execute("UPDATE outbound_messages SET last_error = %s, "
            "available_at = NOW() + make_interval(secs => %s) WHERE id = ANY(%s)",
            [type(exc).__name__, OUTAGE_DEFER_SECONDS, [int(r["id"]) for r in rows]])


def deliver_pending(limit: int = 50) -> dict[str, Any]:
    """Send claimed messages. A no-op (reported) when SMTP is not configured."""
    if not smtp_configured():
        return {"sent": 0, "failed": 0, "configured": False}
    s = get_settings()
    sent = failed = 0
    rows = _claim(limit)
    if not rows:
        return {"sent": 0, "failed": 0, "configured": True}
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_username:
                smtp.login(s.smtp_username, s.smtp_password or "")
            for row in rows:
                msg = EmailMessage()
                msg["From"] = s.smtp_from
                msg["To"] = row["recipient"]
                msg["Subject"] = row["subject"]
                msg.set_content(row["body"])
                try:
                    smtp.send_message(msg)
                    _settle_sent(int(row["id"]))
                    sent += 1
                except Exception as exc:
                    _settle_failure(row, exc)
                    failed += 1
    except Exception as exc:
        # The connection, STARTTLS or login failed: nothing in `rows` was tried.
        log.warning("SMTP delivery unavailable: %s", type(exc).__name__)
        _defer_claimed(rows, exc)
    return {"sent": sent, "failed": failed, "configured": True}


def try_deliver() -> None:
    """Best-effort immediate delivery after a commit. Never raises."""
    try:
        deliver_pending(limit=10)
    except Exception:
        return


def deliver_outbound(limit: int | None = None) -> dict[str, Any]:
    """The clock's sender, for `orchestration/maintenance.py`.

    The seven inline `try_deliver()` calls stay — they are what makes an
    invitation feel instant — but they are no longer the only sender. Before
    this step existed, a message that failed its inline attempt waited for an
    unrelated flow to call `try_deliver()` again, so a quiet deployment left
    mail queued indefinitely.
    """
    from Backend.authz import settings as platform_settings

    batch = int(limit or platform_settings.get_int("messaging.delivery_batch", DEFAULT_BATCH))
    out = deliver_pending(limit=batch)
    if not out.get("configured"):
        # Not a failure: SMTP is deliberately unset on a laptop and in the suites.
        return {"skipped": "smtp_not_configured"}
    return out


def backlog() -> dict[str, Any]:
    """What is waiting on the email queue. **Nothing calls this.**

    It said "for `/admin/health/full` and the alert on queue depth" from the
    day it was written. There has never been an `/admin/health/full` route and
    there is no alert, so the sentence described an intention, not a caller —
    which is how it went years without anyone noticing the queue was not being
    drained at all.

    The real consumer is `operations/messaging.py`, and it deliberately does
    **not** call this: it reports three queues through one `_shape()`, and
    email is one of three symmetric cases. This returns only email's numbers,
    under different key names (`queued` / `oldest_queued_seconds` against that
    module's `waiting` / `oldest_waiting_seconds`), and has no `sent` count —
    so delegating to it would make email the odd one of the three and buy
    nothing. Kept, uncalled, rather than deleted in a hardening pass; deleting
    it is a reasonable change and nothing depends on it.
    """
    if not claim_supported():
        row = fetch_all(
            "SELECT count(*) FILTER (WHERE status = 'queued') AS queued, "
            "count(*) FILTER (WHERE status = 'failed') AS failed FROM outbound_messages")
        return {**(row[0] if row else {}), "configured": smtp_configured()}
    row = fetch_all(
        """
        SELECT count(*) FILTER (WHERE status = 'queued') AS queued,
               count(*) FILTER (WHERE status = 'queued' AND available_at <= NOW()) AS due,
               count(*) FILTER (WHERE status = 'failed') AS failed,
               EXTRACT(EPOCH FROM (NOW() - min(created_at) FILTER (WHERE status = 'queued')))::bigint
                   AS oldest_queued_seconds
          FROM outbound_messages
        """)
    return {**(row[0] if row else {}), "configured": smtp_configured()}
