"""What the clock runs, described — declared in code, like the steps themselves.

`orchestration/maintenance.py::STEPS` is the only clock in this system and the
authoritative list. This module says, for each step, what it does and what it
would mean for it to stop running. Nothing here can add a step: an automation
is Python, reviewed like any other code.

`check()` compares this file against `STEPS` in both directions, and the suite
fails if they drift — so a step added to the clock without a description here
is caught, rather than appearing on a screen as a name with no explanation.
"""
from __future__ import annotations

from typing import Any, NamedTuple


class Step(NamedTuple):
    name: str
    #: What it does, in a sentence somebody on call can act on.
    what: str
    #: What goes wrong if it stops. This is the reason the record matters.
    if_it_stops: str
    #: Whether a pass can change customer-visible state. A read-only step is
    #: safe to run by hand; a writing one is why running by hand needs
    #: approval and step-up.
    writes: bool


STEPS: tuple[Step, ...] = (
    Step("deletions",
         "Carries out deletion requests whose grace period has run out.",
         "Data somebody asked to have deleted stays. The request still says pending, so this "
         "is visible rather than silent — but the obligation is not met.",
         True),
    Step("accounts",
         "Removes accounts that were closed and whose grace period has run out.",
         "A closed account keeps its content past the window the person was promised.",
         True),
    Step("unconfirmed_accounts",
         "Clears sign-ups that never confirmed their address.",
         "Unconfirmed rows accumulate. Nothing is exposed; the table grows and an address "
         "stays claimed.",
         True),
    Step("login_throttle",
         "Clears expired sign-in lockouts and failure counts.",
         "Somebody stays locked out after their lockout should have ended. Expiry is read in "
         "the WHERE clause, so access is not actually extended — the row is just stale.",
         True),
    Step("retention",
         "Applies each workspace's retention window to the things it covers.",
         "Content lives past the retention period a firm configured, which is the kind of "
         "promise a firm repeats to its own clients.",
         True),
    Step("exports",
         "Removes export files that have passed their expiry.",
         "Export archives of customer work stay on disk after their download window. This is "
         "the step whose failure leaves the most sensitive residue.",
         True),
    Step("governance",
         "Marks expired approvals and privilege elevations as expired.",
         "Nothing is granted for longer: every expiring thing is read with `expires_at > NOW()`. "
         "Only the displayed status goes stale.",
         True),
    Step("registry",
         "Recomputes each capability's state from the evidence in the code.",
         "The product registry keeps reporting a state that the code no longer supports.",
         True),
    Step("complimentary",
         "Ends complimentary plan grants that have reached their expiry.",
         "A workspace keeps an entitlement it was given temporarily. This one does extend "
         "access, because the entitlement is materialised rather than read through a clause.",
         True),
    Step("objectives",
         "Measures each service objective against real data and records the measurement.",
         "Objectives have no history, so they report 'not enough data' rather than a wrong "
         "number — honest, but nobody can see whether the service is meeting them.",
         True),
    Step("privacy",
         "Looks at privacy requests against their response deadline.",
         "A data-subject request can pass its deadline with nothing drawing attention to it.",
         False),
    Step("job_records",
         "Empties payloads and results from job records older than the window.",
         "Job payloads — which can contain what somebody asked the system to do — are kept "
         "past the retention window.",
         True),
    Step("search_events",
         "Removes search events older than the window.",
         "A record of what people searched for is kept past its window.",
         True),
    Step("client_events",
         "Turns client-update events whose cancellation window has expired into delivery rows, "
         "one per recipient per channel, after re-checking plan, policy, classification and consent.",
         "A lawyer records a new hearing date and the client is never told. Nothing is lost — the "
         "events stay pending and go out when this runs again — but the product has quietly "
         "stopped keeping the promise the lawyer saw on screen.",
         True),
    Step("client_deliveries",
         "Hands each delivery row to its channel: an in-app row is written, an email is queued. "
         "The consent check runs again here, so a withdrawal inside the hold stops the message.",
         "Delivery rows accumulate in 'scheduled' and no client hears anything. The Client screen "
         "shows them as still waiting, so it is visible rather than silent.",
         True),
    Step("webhook_delivery",
         "POSTs each queued webhook to the firm's own endpoint, signed with that endpoint's "
         "secret, under a lease and with backoff. Never follows a redirect, and re-checks that "
         "the address is still public immediately before connecting.",
         "A firm's own automation stops hearing about events. Nothing is lost -- deliveries wait "
         "in 'pending' and go out when the step runs again -- and no client is affected, because "
         "a webhook is a copy of something the client was told through their own channel.",
         True),
    Step("outbound_delivery",
         "Sends what is queued in the outbox over SMTP, under a lease, with backoff.",
         "**Every outbound email stops** — invitations, one-time codes, share notices, security "
         "notices and client updates. Mail is not lost (nothing deletes queued rows) but nobody "
         "receives anything, and a person waiting on a sign-in code cannot get in.",
         True),
    Step("outbound_messages",
         "Removes sent and failed mail older than the window.",
         "Message bodies, including ones addressed to people who have since left, are kept.",
         True),
)

BY_NAME: dict[str, Step] = {s.name: s for s in STEPS}


def check() -> dict[str, list[str]]:
    """Drift between this description and the clock, in both directions."""
    from Backend.orchestration import maintenance

    actual = [name for name, _ in maintenance.STEPS]
    return {
        "undescribed": [n for n in actual if n not in BY_NAME],
        "described_but_gone": [s.name for s in STEPS if s.name not in actual],
        "out_of_order": [] if actual == [s.name for s in STEPS] else actual,
    }


def as_dicts() -> list[dict[str, Any]]:
    return [{"name": s.name, "what": s.what, "if_it_stops": s.if_it_stops, "writes": s.writes}
            for s in STEPS]
