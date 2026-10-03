"""Madhav.ai support access: scoped, time-limited, two-person, audited.

Staff have no standing access to customer data. `service.py` is the lifecycle;
`router.py` is the staff-only surface. The engine refuses every resource action
for a support principal, so none of this can read a matter, a document or a
draft — what it reaches is diagnostics and, for break-glass, the administration
needed to un-break a locked-out customer.
"""
