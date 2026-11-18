"""Trust and governance: obligations, security signals, and the audit record.

    privacy.py   a person asked what we hold, or to be forgotten
    security.py  what the audit stream already saw, looked at
    audit.py     the chain, verified — across tenants, without reading one
    evidence.py  a compliance bundle somebody outside can check
    router.py    the staff API, under the existing /platform prefix

## The rule this package is most tested against

`platform.audit.read` does **not** mean "read a customer's audit log". An
audit log records what a firm's people did and to which matters; that is their
work, and reaching it needs an approved support grant like everything else.

What this package reads is:

* the **platform's own** chain, which is the record of what staff did;
* the **verification** of any tenant's chain — which proves it has not been
  tampered with by recomputing hashes, without a single row leaving the
  database;
* **counts and classes** across tenants: how many denials, of what reason code,
  for which organization. Never the resource id, because a resource id names a
  matter.

## What is new here and what is reused

Almost all of the machinery is reused. A privacy request's steps *name* work
done by `exports/service.py` and `retention/deletion.py` rather than repeating
it. The security findings are computed from `audit_events`, which already
records every refusal with its reason code. The chain verification is
`orchestration/audit.py::verify_chain`, called per tenant.

What is new is the obligation — that somebody asked, on a date, with a clock
running — and the act of looking at signals the system was already recording
and nobody was reading.
"""
from __future__ import annotations


class TrustError(Exception):
    """A refusal with a sentence the person reading it can act on."""

    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
