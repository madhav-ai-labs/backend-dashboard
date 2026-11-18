"""Communications: telling customers something, and proving what was sent.

    announcements.py  draft, resolve an audience, deliver, and the evidence
    templates.py      staff-authored text, versioned — and the text that is not
    router.py         the staff API, under the existing /platform prefix

## The honesty constraint this package is built around

`messaging/outbox.py` is SMTP with no provider callbacks, and
`outbound_messages.status` is `CHECK (status IN ('queued','sent','failed'))` —
the database already refuses to hold anything else. So this package can prove
a message was queued, that the server accepted it, or that sending failed and
why.

It cannot prove `delivered`, `bounced`, `complained`, `opened` or `clicked`.
There is no column for any of them, because a column that could only hold a
guess is worse than no column: somebody eventually reads it as a number. Every
reply that reports delivery lists what it can report and what it cannot, and
the unavailable ones are reported as unavailable rather than as zero.

## What is reused

Both channels already existed. `in_app` writes a `notifications` row through
`notifications/service.py::record` — the same INSERT as `notify()` with the
failure surfaced instead of swallowed, because a staff action whose purpose is
the record cannot use a best-effort write. `email` queues an
`outbound_messages` row through `messaging/outbox.py` and reads that row's real
status back rather than assuming its own.

## What is new

The audience — chosen from platform facts only, never from what a firm has in
its matters — and the per-recipient record of what happened.
"""
from __future__ import annotations


class CommsError(Exception):
    """A refusal with a sentence the person reading it can act on."""

    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
