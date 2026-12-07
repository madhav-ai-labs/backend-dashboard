"""What is allowed into the body of an outbound webhook.

The receiver is the firm's own automation, not a third party — but the payload
still leaves the workspace, over the public internet, to a server Madhav.ai
does not operate and cannot audit. So the body carries the **same closed slots
as the client's own message and nothing else**.

That is a deliberate and slightly severe choice. It would be easy to send "the
whole event" and let the firm's automation pick what it wants, and every
webhook product does. The reason not to is that this product's confidentiality
boundary is the slot set (`client_comms/catalog.py`): a lawyer's note about a
hearing is work product, the hearing's date is not, and the thing that keeps
them apart is that a note has nowhere to go. Widening the webhook body to "the
event" would put the note back on the wire and move the boundary into whatever
the firm's n8n happens to do with it.

So: the slots, the matter's reference, the ids needed to deduplicate. No
document text, no notes, no draft content, no recipient address — the firm
knows its own client's email, and a payload that repeats it turns every
webhook receiver into a second copy of the contact book.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from Backend.client_comms import catalog

#: Bumped when the shape changes incompatibly, so a firm's parser can branch.
VERSION = "1"


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        at = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return at.astimezone(timezone.utc).isoformat()
    return str(value) if value else None


def build(*, event_type: str, event_uid: str | None, delivery_uid: str,
          matter_uid: str | None, matter_reference: str | None,
          slots: dict[str, Any], occurred_at: Any, created_at: Any) -> dict[str, Any]:
    """The body, with every undeclared key dropped.

    `catalog.validate_payload` is what drops them, and it is the same call the
    client's message goes through — one implementation, so the webhook cannot
    come to carry a slot the message would have refused.
    """
    try:
        data = catalog.validate_payload(event_type, dict(slots or {}))
    except Exception:
        # A payload that will not validate is not guessed at. The delivery is
        # still recorded, with empty data, so the refusal is visible rather
        # than being an event that silently never arrives.
        data = {}
    return {
        "id": str(delivery_uid),
        "type": event_type,
        "api_version": VERSION,
        "created_at": _iso(created_at),
        "occurred_at": _iso(occurred_at),
        "event_id": str(event_uid) if event_uid else None,
        "matter": {"uid": matter_uid, "reference": matter_reference},
        "data": data,
    }


def ping(delivery_uid: str) -> dict[str, Any]:
    """The body of a test delivery, so a firm can verify before anything real flows."""
    now = datetime.now(timezone.utc)
    return {
        "id": str(delivery_uid),
        "type": "webhook.test",
        "api_version": VERSION,
        "created_at": _iso(now),
        "occurred_at": _iso(now),
        "event_id": None,
        "matter": {"uid": None, "reference": None},
        "data": {"message": "This is a test from Madhav.ai. No client was told anything."},
    }
