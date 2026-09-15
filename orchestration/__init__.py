"""Madhav.ai Request & Workflow Orchestration — v3.

The layer between every feature and expensive execution. The one rule nothing
here may bend: **no feature bypasses the Request Manager.** A feature declares an
operation in `registry.py`; its HTTP handler builds a payload and calls
`request_manager.submit`; everything else — who may ask, when it runs, how much
concurrency it gets, what happens on failure, how the result gets back, and what
it was derived from — is decided here.

    contracts.py        the shared vocabulary (Stage 0)
    registry.py         one declaration per operation
    control_plane.py    plans, roles, quotas, config — the fast, consistent side
    request_manager.py  submit / attached execution / cancellation
    store.py            requests, workflows, jobs, tasks, events — Postgres
    outbox.py           the transactional outbox relay
    queues/             the pluggable queue backend (Postgres now, Redis-ready)
    workers.py          FAST / AI / HEAVY pools, watchdog, autoscaling
    quotas.py fairness.py priority.py admission.py resources.py locks.py cache.py
    health.py breakers.py degradation.py
    versions.py validation.py provenance.py audit.py cost.py
    workflow_engine.py  multi-job workflows
    recovery.py metrics.py router.py
    operations/         the executors — thin adapters over existing services
"""
