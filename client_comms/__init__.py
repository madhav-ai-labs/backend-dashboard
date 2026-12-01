"""Client communication: telling a lawyer's client what changed on their matter.

    catalog.py       the event registry — what may be sent, and in what words
    policy.py        the five-condition gate, evaluated at dispatch and at send
    clients.py       the client as a validated, contactable record
    consent.py       append-only consent, per client per channel
    events.py        emit() — one event, in the caller's transaction
    render.py        typed slots to text, per channel, per language
    orchestrator.py  events to deliveries; deliveries to a provider
    channels/        one adapter per channel, behind one interface
    producers.py     where business workflows emit from
    router.py        the API

## Why this is a package of its own and not part of `comms/`

`comms/` is Madhav.ai talking to its customers — announcements and transactional
notices, mounted under `/platform`, staff-authored. Its audience is *"chosen
from platform facts only"*, and that is not a style choice:
`schema/platform_comms.sql` and `scratchpad/authz_leakage_check.py` both
**enforce** that nothing under `/platform` may select recipients from what a
firm has in its matters.

This package is a firm talking to its own client about one matter. The audience
comes from exactly the place `comms/` is forbidden to look. Same mechanics,
opposite authorization model — so they are siblings, like `sharing/` and
`documents/`, rather than one package with two meanings.

## What it reuses rather than rebuilds

- `messaging/outbox.py` for email, extended with a lease and a backoff.
- `notifications/service.py::record` for the in-app row.
- `orchestration/maintenance.py` for the clock; no new scheduler.
- `authz/` for every authorization decision, and `registry.CLASSIFICATIONS`
  for the confidentiality gate.
- `authz/audit.py::change` for the audit trail.
- `billing/signatures.py` for HMAC, when the WhatsApp webhook lands.

## What it must never do

Route a firm's case message through a shared Madhav.ai sender. A firm without
its own verified WhatsApp number falls back to email and in-app, and the
absence is reported rather than papered over — `policy._channel_ready`.

Send free text. Every body is a closed template with typed slots
(`catalog.Slot`), which is what makes "may this be sent?" an answerable
question about data rather than a judgement about prose.
"""
