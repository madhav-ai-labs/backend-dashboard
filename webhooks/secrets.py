"""Per-endpoint signing secrets, derived rather than stored.

A signing secret must be recoverable in plaintext — you cannot HMAC with a
hash of it. The usual answers are a column (one database dump leaks every
tenant's secret) or encryption at rest (a key manager, and a `cryptography`
dependency this deployment does not have). Neither is needed:

    secret = HKDF-SHA256(ikm=WEBHOOK_SIGNING_KEY,
                         salt=endpoint_uid,
                         info=b"madhav.webhook.v<version>")

The database stores a uuid and an integer. There is no secret at rest to leak,
and `webhook_endpoints` can be dumped into a support ticket without thinking
about it.

**Rotation** is `secret_version + 1`. The previous secret stops being derivable
the moment the row changes, which is what rotation should mean — not "the old
one also keeps working".

⚠️ **One operational consequence, and it is not a small one.** Rotating
`WEBHOOK_SIGNING_KEY` rotates every endpoint in the deployment at once, and
silently: deliveries keep being sent, every receiver that verifies starts
rejecting them, and nothing in the product can tell that apart from a tenant
misconfiguring their own verifier. Treat that key as permanent unless it is
believed exposed, and if it is rotated, tell every tenant first. This is
written in `README.md` under "Known characteristics" for that reason.

No key configured is a refusal, never a pass — the same rule
`billing/signatures.py` states: an endpoint that signs with a default secret is
an endpoint anyone can forge.
"""
from __future__ import annotations

import hashlib
import hmac

from Backend.config import get_settings

#: What a secret looks like to the firm pasting it into their automation. The
#: `whsec_` prefix is the convention integrators already recognise, and it
#: makes a leaked secret greppable in a log aggregator after the fact.
PREFIX = "whsec_"

#: 32 bytes: one SHA-256 block, so HKDF-Expand is a single iteration.
LENGTH = 32

_INFO = b"madhav.webhook."


class NoSigningKey(Exception):
    """The deployment has no WEBHOOK_SIGNING_KEY, so nothing can be signed."""


def configured() -> bool:
    """Whether this deployment can sign at all. Checked before offering the feature."""
    key = (get_settings().webhook_signing_key or "").strip()
    return len(key) >= 32


def _hkdf(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """HKDF-SHA256 (RFC 5869). Extract then expand."""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def derive(endpoint_uid: str, secret_version: int) -> str:
    """The endpoint's current signing secret. Recomputed every time; never stored.

    Raises `NoSigningKey` when the deployment has no key, because signing with
    a fallback would produce a signature that proves nothing.
    """
    key = (get_settings().webhook_signing_key or "").strip()
    if len(key) < 32:
        raise NoSigningKey(
            "No WEBHOOK_SIGNING_KEY is configured (it must be at least 32 characters), "
            "so webhook signatures cannot be produced."
        )
    material = _hkdf(
        ikm=key.encode("utf-8"),
        salt=str(endpoint_uid).encode("utf-8"),
        info=_INFO + f"v{int(secret_version)}".encode("ascii"),
        length=LENGTH,
    )
    return PREFIX + material.hex()
