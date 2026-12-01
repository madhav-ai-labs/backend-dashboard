"""The email channel: a row in `outbound_messages`, sent later by the worker.

This adapter **queues and returns**. It does not open an SMTP connection, and
that is the point: the backend specification's hard rule is *"no external
provider call inside a critical business database transaction"*, and the
dispatcher calls this on a cursor that is mid-transaction.

So the division is:

    here                      write the row, inside the transaction
    messaging/outbox.py       claim it under a lease and talk to the server

which is the shape the repository already used for invitations and one-time
codes, now with the lease and the backoff it was missing.

## What this channel can report, honestly

`queued`, `sent` (the server accepted it) and `failed`. Not `delivered`, not
`bounced`, not `opened`. There are no provider callbacks over plain SMTP and
`outbound_messages.status` has no column for them — `comms/__init__.py` says
why that is deliberate: *"a column that could only hold a guess is worse than
no column: somebody eventually reads it as a number."*

**"Sent" therefore means a server accepted the message.** The UI has to say so
in those words, because a lawyer reading "sent" as "the client knows" is the
failure this whole design is trying to avoid.
"""
from __future__ import annotations

from typing import Any

from Backend.client_comms.channels.base import Adapter, Capabilities, Receipt
from Backend.messaging import outbox

#: `outbound_messages.kind`, which is free text with no CHECK — the extension
#: point the table was always going to need.
KIND = "client_update"


class EmailAdapter(Adapter):
    def capabilities(self) -> Capabilities:
        return Capabilities(
            channel="email",
            # Deliberately short. See the module note.
            reports=frozenset({"queued", "submitted", "failed"}),
            requires_approved_template=False,
            requires_consent=True,
        )

    def send(self, cur, delivery: dict[str, Any], message: dict[str, Any]) -> Receipt:
        recipient = message.get("recipient")
        if not recipient:
            return Receipt("permanent", "failed", error_code="no_recipient_address")
        subject = str(message.get("subject") or "An update on your matter")
        body = str(message.get("body") or "")
        if not body.strip():
            return Receipt("permanent", "failed", error_code="empty_body")

        # The delivery's own idempotency key, reused so the email row and the
        # delivery row cannot diverge: queueing twice writes one email.
        uid = outbox.queue(
            cur,
            recipient=str(recipient),
            kind=KIND,
            subject=subject,
            body=body,
            organization_id=int(delivery["organization_id"]),
            channel="email",
            idempotency_key=f"delivery:{delivery['idempotency_key']}",
        )
        if uid is None:
            # The key already existed: an earlier pass queued this message.
            # Not an error, and not a reason to queue a second one.
            return Receipt("ok", "queued", detail={"deduplicated": True})

        cur.execute("SELECT id FROM outbound_messages WHERE message_uid = %s", [uid])
        row = cur.fetchone()
        return Receipt("ok", "queued",
                       outbound_message_id=int(row["id"]) if row else None,
                       detail={"message_uid": uid})


ADAPTER = EmailAdapter()
