"""Self-serve billing.

Razorpay is the payment provider; Madhav.ai remains the source of truth for its
own authorization and entitlement decisions. Nothing in this package writes an
entitlement: it calls `authz/entitlements.apply()`, which re-derives the
document and the access mode. One function, one direction — and
`scratchpad/migration_check.py` fails the suite if that ever stops being true.
"""
