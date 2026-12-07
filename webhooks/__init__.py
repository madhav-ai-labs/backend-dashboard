"""Outbound signed webhooks: the seam a firm's own automation listens on.

One direction only. Madhav.ai signs a payload and POSTs it to an address the
firm registered; nothing here accepts an inbound call, and no credential is
issued that could make one. `product/catalog.py` explains why that asymmetry is
the design rather than an unfinished half: "A credential that can act on a
customer's workspace is an authentication surface of its own — scoping,
revocation, rate limiting and a verification path — and half of one would be
worse than none."

    secrets.py    derive a per-endpoint signing secret; nothing is stored
    guard.py      whether the server may request a tenant-supplied URL (SSRF)
    signing.py    the Madhav-Signature header, and a reference verifier
    payload.py    what is allowed into the body
    delivery.py   enqueue in the caller's transaction; the relay that sends
    endpoints.py  the authorized CRUD
    router.py     the API
"""
