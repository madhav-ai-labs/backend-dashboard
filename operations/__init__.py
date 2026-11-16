"""Running the service: what is failing, what went wrong, and who asked.

    jobs.py       background work across every tenant, and retrying what died
    incidents.py  a service problem, from noticing it to being done with it
    cases.py      somebody asked for help, and what was done about it
    overview.py   the three stitched together with the dependency probes
    router.py     the staff API, under the existing /platform prefix

## Why a platform-wide job view had to be written

Every existing orchestration route is scoped to one organization —
`/jobs`, `/orchestration/dlq`, `/orchestration/metrics` all read
`tenant.organization_id`. That is exactly right for a customer looking at their
own work and useless to a staff engineer asking "what is failing", which is a
question about every tenant at once.

So this adds a query, not a table. The jobs, the dead letters, the queue depth,
the breakers and the dependency probes are all already there and all already
correct; what is new is reading them across tenants, and the rule about what
that may show.

## The rule: an operational view shows shapes, not work

`orch_jobs` carries the customer's work — `payload`, `result`, `error_detail`,
`case_uid`, `matter_id`, `tenant`, `version_snapshot`. A platform-wide view
names the operation, the status, the error *class*, the timings and the
organization, and none of those. It does not even name the person: across
tenants, who was working on what and when is a profile of a customer's staff,
and nothing operational needs it.

If an engineer genuinely needs the detail of one failure, that is a **support
grant** — scoped, expiring, approved by a second person, logged, and the
customer told. The job list is not a quieter way to the same place.

`scratchpad/authz_leakage_check.py` fails the build if any module behind the
`/platform` API reads a tenant table; `operations/` is one of those modules, and
reads `orch_jobs` by an explicit column list for exactly this reason.
"""
from __future__ import annotations


class OperationsError(Exception):
    """A refusal with a sentence the person reading it can act on."""

    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
