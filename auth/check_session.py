"""Give a check suite a session, when the backend is enforcing one.

The Python suites predate authentication and call the API anonymously. With
AUTH_DISABLED=false every one of their assertions 401s, which would leave the
flip unverifiable exactly when verification matters most.

`ensure_session()` is a no-op while the backend reports `auth_disabled`, so a
suite that calls it keeps working unchanged in local development. It takes any
httpx-style client -- a plain `httpx.Client` or a FastAPI `TestClient` -- since
both keep a cookie jar of their own.

Credentials come from CHECK_EMAIL / CHECK_PASSWORD. There is deliberately no
default password: inventing one would either fail confusingly or silently match
something real.

This lives under `auth/` rather than in one of the suite directories only
because neither `scripts/` nor `scratchpad/` is a package, and both suites need
it. It is test tooling and nothing in the app imports it.
"""
from __future__ import annotations

import os

EMAIL = os.environ.get("CHECK_EMAIL", "dev@madhav-ai.local")
PASSWORD = os.environ.get("CHECK_PASSWORD", "")


def ensure_session(client) -> bool:
    """Sign `client` in if the backend requires it. Returns True if it did."""
    try:
        state = client.get("/auth/session").json()
    except Exception:
        # Unreachable, or an older backend without the route. Let the suite's
        # own assertions report that -- it is not this helper's job.
        return False

    if state.get("auth_disabled", True):
        return False

    if not PASSWORD:
        raise SystemExit(
            "This backend is enforcing authentication but CHECK_PASSWORD is not set."
            + os.linesep
            + "  Set a password first:  python Backend/scripts/set_user_password.py"
            + os.linesep
            + "  Then run:              CHECK_PASSWORD=... python <suite>"
        )

    res = client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
    body = res.json() if res.headers.get("content-type", "").startswith("application/json") else {}

    if body.get("two_factor_required"):
        raise SystemExit(
            f"{EMAIL} has two-factor enabled, which the check suites cannot complete."
            + os.linesep
            + "  Use a separate account for checks, or turn 2FA off on this one."
        )
    if res.status_code != 200 or not body.get("authenticated"):
        raise SystemExit(f"Could not sign in as {EMAIL}: {res.status_code} {body}")
    return True
