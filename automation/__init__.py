"""Automation: the clock, made visible and controllable.

    catalog.py   what each step does, and what it means if it stops
    service.py   the record, the one control, and running a step by hand
    router.py    the staff API, under the existing /platform prefix

## What was missing was the record, not an engine

`orchestration/maintenance.py` has run fourteen named steps under an advisory
lock for as long as this system has had a clock, and `run_once()` returned its
summary to whoever called it and **persisted nothing**. Nobody could answer
"did the retention sweep run last night", "has the privacy step ever failed",
or "what did it do". A step that threw was logged and swallowed — the error
reached a log file and no screen. For the steps whose failure leaves customer
content past its retention window, or export archives on disk past their
download window, that is the gap worth closing.

## There is no rule language, and there will not be one

An automation is a function in `maintenance.STEPS`, declared in Python and
reviewed like any other code. This package cannot define one, schedule one
differently, or compose conditions with actions. A rule engine authored
through an admin screen is arbitrary code execution with a nicer name, which
is on the list of things this product does not offer.

So `catalog.py` *describes* the steps and `check()` fails the suite if it
drifts from `STEPS` in either direction — a step added to the clock without a
description is caught rather than appearing on a screen as a bare name.

## The one control is real, and it points the dangerous way

A step can be turned off, by somebody who has to say why, and `run_once()`
reads that on every pass. Turning off `retention` or `exports` stops a promise
being kept with nothing failing to draw attention, so disabling is audited and
`overview()` reports a disabled step as needing attention rather than as a
tidy "off".
"""
from __future__ import annotations


class AutomationError(Exception):
    """A refusal with a sentence the person reading it can act on."""

    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
