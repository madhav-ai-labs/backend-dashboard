"""The in-app channel: a row in `notifications`, for the firm's own people.

This is the one channel that never reaches a client, needs no consent and
cannot fail usefully — it is a database write in the same transaction. It is
also the channel that makes the product honest when every external one is
unavailable: a firm with no SMTP host and no WhatsApp number still sees that
the date changed, which is the "reliability" principle in the product
specification — *"a notification remains visible in the product even if an
external provider is unavailable."*

It writes through `notifications.service.record`, not `notify()`. Two reasons:

- `record(cur, …)` writes on the caller's cursor and **raises** on failure,
  which is what we want when the write is the deliverable. `notify()` is
  best-effort by design and swallows everything.
- `notify()` defaults `user_id` to the current actor and reads
  `get_current_context()` when it is omitted, raising `NotAuthenticated`
  outside a request. The dispatcher is a worker with no request context.

⚠️ It also avoids `notify()`'s dedupe, which is `(org, user, entity_type,
entity_uid, type)` **for all time**. That is right for "a matter was edited
five times, ring once" and wrong here: the second time a hearing date changes
is news, and dedupe would have silently dropped it.
"""
from __future__ import annotations

from typing import Any

from Backend.client_comms import catalog
from Backend.client_comms.channels.base import Adapter, Capabilities, Receipt
from Backend.notifications import service as notifications


class InAppAdapter(Adapter):
    def capabilities(self) -> Capabilities:
        return Capabilities(
            channel="in_app",
            # A row either exists or it does not. `read` is real: the feed
            # records when the person opened it.
            reports=frozenset({"submitted", "delivered", "read"}),
            requires_consent=False,
        )

    def send(self, cur, delivery: dict[str, Any], message: dict[str, Any]) -> Receipt:
        event_type = str(delivery["event_type"])
        event = catalog.get(event_type)
        user_id = delivery.get("recipient_user_id")
        if not user_id:
            return Receipt("permanent", "failed", error_code="no_recipient_user")
        try:
            notifications.record(
                cur,
                organization_id=int(delivery["organization_id"]),
                user_id=int(user_id),
                type_=event.notification_type,
                title=str(message.get("title") or "An update on a matter"),
                body=str(message.get("body") or ""),
                href=message.get("href"),
            )
        except Exception as exc:          # pragma: no cover - a failed insert is a bug
            return Receipt("permanent", "failed", error_code=type(exc).__name__)
        # In-app is delivered the moment it is written: the row *is* the
        # delivery. `read` arrives later, from the feed.
        return Receipt("ok", "delivered")


ADAPTER = InAppAdapter()
