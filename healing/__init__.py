"""Research Mode Phase 2 — metadata self-healing.

Evidence-backed, policy-controlled, audited corrections to case metadata, run on
model capacity nobody else is using. The pieces, in the order a case moves
through them:

    fields.py       what may be healed, how values are normalised and classified
    detector.py     rules first; the model only for what the rules cannot settle
    policy.py       what a proposal is allowed to become
    corrections.py  proposals, reviews, reverts — and the immutable audit trail
    queue.py        the durable, priority-ordered job table
    worker.py       drains the queue when the model scheduler says it is idle
    router.py       the review API the /research/review screen talks to

The two rules nothing here is allowed to break: `legal_cases` is never written
(approved corrections reach readers through `v_resolved_cases`), and a model's
confidence alone never admits a correction.
"""
