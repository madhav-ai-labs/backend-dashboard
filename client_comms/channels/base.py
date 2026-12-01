"""One interface per channel, so the orchestrator knows nothing about SMTP.

Each adapter answers two questions: what it can report, and what happened. The
first matters as much as the second. Email over plain SMTP can report that a
server accepted a message and nothing further — there are no provider
callbacks — while WhatsApp reports `sent`, `delivered` and `read`. A UI that
treats both the same starts lying about one of them, which is the mistake
`comms/announcements.py` was built to avoid:

    "delivered, bounced, complained, opened and clicked are not knowable from
     this deployment, and the backend reports them as unavailable rather than
     as zero… the moment a mapper defaults one of them to 0 the screen starts
     lying."

So `Capabilities.reports` is part of the interface, and the API passes it
through to the client rather than inferring it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class Capabilities:
    """What this channel can truthfully say about a message."""
    channel: str
    #: States this channel can actually observe. Anything outside this set is
    #: reported as unavailable, never as false or zero.
    reports: frozenset[str]
    #: Whether a body has to be a pre-approved template (WhatsApp does).
    requires_approved_template: bool = False
    #: Whether reaching a recipient needs recorded consent (every external one).
    requires_consent: bool = True


@dataclass(frozen=True)
class Receipt:
    """What one attempt achieved."""
    #: ok | transient | permanent | policy | config
    result: str
    #: The state to move the delivery to.
    state: str
    error_code: str | None = None
    provider_message_id: str | None = None
    #: Set when the adapter wrote a row elsewhere that owns the real send.
    outbound_message_id: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.result == "ok"


class Adapter(Protocol):
    """Every channel implements exactly this."""

    def capabilities(self) -> Capabilities:
        ...

    def send(self, cur, delivery: dict[str, Any], message: dict[str, Any]) -> Receipt:
        """Submit one message **on the caller's cursor**.

        An adapter that talks to a provider must not do so inside the business
        transaction — the backend specification is explicit, and so is the
        house pattern. The email adapter therefore only *queues*, and the
        actual SMTP conversation happens later in `messaging/outbox.py`'s
        worker. An adapter that genuinely has to make an HTTP call does it
        after its own commit and records the attempt first, the way
        `casespace/research/web/service.py` does.
        """
        ...
