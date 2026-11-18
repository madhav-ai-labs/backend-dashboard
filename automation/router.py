"""Automation — Madhav.ai staff only. The clock, made visible.

    GET    /platform/automation                      every step, when it last ran, what is wrong
    GET    /platform/automation/runs                  the history, filterable
    GET    /platform/automation/passes                one line per tick: did the clock run
    POST   /platform/automation/steps/{step}/enabled  turn one off, or back on
    POST   /platform/automation/steps/{step}/run      run one now

## What was missing was the record, not an engine

`orchestration/maintenance.py` has run fourteen named steps under an advisory
lock for as long as this system has had a clock, and `run_once()` persisted
nothing. The summary went to whoever called it; a step that threw was logged
and swallowed. So nobody could answer "did the retention sweep run last
night", and for the steps whose failure leaves customer content past its
retention window, that is the gap worth closing.

## There is no rule language here

An automation is a function in `maintenance.STEPS`, declared in Python and
reviewed like any other code. No route here defines a step, changes a
schedule, or composes a condition with an action. A rule engine authored
through an admin screen is arbitrary code execution with a nicer name.

## Running a step by hand needs two people

`platform.automation.run` carries step-up and approval, both set before this
router existed. Running `deletions` or `exports` early destroys things on
purpose, and at the moment somebody asks, the capability cannot tell a
destructive step from a read-only one — so every step is treated as the
destructive case.
"""
from __future__ import annotations

from fastapi import APIRouter, Query
from pydantic import Field

from Backend.authz import guard
from Backend.automation import catalog, service
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform/automation", tags=["Platform automation"])


def _current():
    return guard.principal()


@router.get("")
def overview():
    """Every step, its last run, and anything needing attention.

    A step with no recorded run at all is `never`, not healthy: these tables
    may have been applied after the clock last ticked, and "no news" must not
    read as "fine".
    """
    guard.require_capability("platform.automation.read")
    return service.overview()


@router.get("/runs")
def runs(step: str | None = Query(default=None, max_length=60),
         outcome: str | None = Query(default=None, pattern="^(ok|error|disabled)$"),
         limit: int = Query(100, ge=1, le=500)):
    guard.require_capability("platform.automation.read")
    return {"results": service.runs(step=step, outcome=outcome, limit=limit),
            "configured": service.available(),
            "steps": list(catalog.BY_NAME)}


@router.get("/passes")
def passes(limit: int = Query(20, ge=1, le=100)):
    """One line per maintenance tick. The "is the clock running" view."""
    guard.require_capability("platform.automation.read")
    return {"results": service.passes(limit=limit), "configured": service.available()}


class Enablement(StrictModel):
    enabled: bool
    #: Required when turning a step off. A sweep that is off for a forgotten
    #: reason is how a retention obligation quietly stops being met.
    reason: str | None = Field(default=None, max_length=1000)


@router.post("/steps/{step}/enabled")
def set_enabled(step: str, payload: Enablement):
    return service.set_enabled(_current(), step, enabled=payload.enabled,
                               reason=payload.reason or "")


class RunNow(StrictModel):
    reason: str = Field(min_length=20, max_length=1000)
    impact: str | None = Field(default=None, max_length=1000)
    password: str | None = Field(default=None, max_length=200)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/steps/{step}/run")
def run_now(step: str, payload: RunNow):
    """Run one step immediately. Step-up and a second person."""
    return service.run_now(_current(), step, reason=payload.reason,
                           impact=payload.impact or "", password=payload.password,
                           totp=payload.totp)
