"""The two commercial decisions that move value, and reading the rest.

    refunds.py   money out, requested by one person and approved by another
    grants.py    free access, bounded and reversible
    reads.py     subscriptions, payments, refunds and grants across every tenant
    router.py    the staff API, under the existing /platform prefix

## What is not here

The plan catalogue and its versions, subscriptions, payments, the provider event
log, enterprise contracts and the entitlement with its version history are all
in `billing/`, `authz/plans.py` and `authz/entitlements.py`, and all of them
work. `provisioning/router.py` already exposes the catalogue and the contracts
to staff, and `billing/router.py` already exposes reconciliation. None of that
is repeated here.

What was missing is the pair of actions that take value out or give it away.
Neither existed in any form: no table, no column, no provider call — only the
capability names, declared ahead of the implementation.

## Why a refund is the hardest-bound thing in the system

It is the only action that moves money outward, and the only one that cannot be
undone by reversing it. Four things hold it, and each is in the database rather
than only in Python:

* two people, never the same one twice;
* an amount that cannot exceed what the payment captured, less what has already
  been returned, counted under a lock in the same transaction;
* the facts that decide the money — which payment, how much, who asked — frozen
  after the request, so an approved refund cannot be edited into a larger one;
* one refund per record, by a unique idempotency key, so a retry of a call whose
  answer was lost asks for the same refund rather than a second one.
"""
