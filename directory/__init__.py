"""The staff view of people and organizations.

    people.py   accounts: the directory, and the actions staff may take on one
    orgs.py     organizations: the directory, their profile, seats and lifecycle
    router.py   the staff API, under the existing /platform prefix

## What is new here, and what is not

Almost nothing is new. Seat arithmetic is `authz/seats.py`, invitations are
`authz/admin.py::create_invitation`, an organization's lifecycle is
`authz/lifecycle.py`, entitlements are `authz/entitlements.py`, sessions are
`auth/sessions.py`, the customer is told by `notifications/security.py`, and the
audit trail is the same hash-chained stream everything else writes to. This
package is the staff-facing *front door* to those, and it reimplements none of
them: a second seat count or a second invitation path would be a second set of
rules to keep in step.

What is genuinely new is the **account-level** half. An organization's own
administrators can suspend a membership; nobody could suspend an *account*, end
every one of its sessions, or correct a name, and those are the things support
is asked to do.

## What this package cannot read

A customer's work. Not a matter, not a document, not a draft, not a student's
submission, and **not even a count of them**: `provisioning/diagnostics.py`
answers states-and-counts under an approved support grant, which is logged and
tells the customer — this directory has no grant and so has no business with
either. It reads accounts, memberships, roles, seats, lifecycle and plan, and
that is the whole of it.

`scratchpad/authz_leakage_check.py` enforces that by reading the source: no
module behind the `/platform` API may name a `workspace_*` table or import the
package that reads a matter's contents.
"""
from __future__ import annotations


class DirectoryError(Exception):
    """A refusal with a sentence the person reading it can act on."""

    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


#: What a customer is told did this. Never the individual staff member's name: a
#: notification is the least protected surface in the system and it reaches a
#: phone, so it names the organization that acted, not a person inside it. Who
#: it actually was is in the audit stream, which is where accountability belongs.
ACTED = "Madhav.ai support"
