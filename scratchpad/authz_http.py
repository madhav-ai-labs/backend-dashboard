"""The real application, in-process, with authentication ON.

    import authz_http                      # FIRST — sets AUTH_DISABLED=false
    from authz_fixture import Fixture
    api = authz_http.Api()
    bob_client = api.as_user(bob, firm)    # a real session cookie + context cookie
    r = bob_client.get("/workspaces")

FastAPI's TestClient runs the full middleware stack (session resolution,
context validation, rate limiting) and every router, without a server and
without starting orchestration workers (the lifespan is not entered).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["AUTH_DISABLED"] = "false"
os.environ.setdefault("INTERACTIVE_RATE_PER_MINUTE", "100000")
# Every suite signs in from one address; the anonymous limit is for the suite
# that tests it (web_hardening_check sets its own value before importing this).
os.environ.setdefault("ANONYMOUS_RATE_PER_MINUTE", "0")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import logging  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

logging.getLogger("httpx").setLevel(logging.WARNING)

from Backend.auth.sessions import SESSION_COOKIE  # noqa: E402
from Backend.authz.principal import CONTEXT_COOKIE  # noqa: E402
from Backend.config import get_settings  # noqa: E402

assert get_settings().auth_disabled is False, "authz_http must be imported before anything reads settings"


class Api:
    def __init__(self) -> None:
        from Backend.main import app

        self.app = app

    def anonymous(self) -> TestClient:
        return TestClient(self.app, raise_server_exceptions=False)

    def as_user(self, user, org=None, *, context_uid: str | None = None) -> TestClient:
        """A client signed in as `user`, asking for `org`'s context (a hint the
        server validates; None = the user's Personal context)."""
        from authz_fixture import Fixture

        client = TestClient(self.app, raise_server_exceptions=False)
        client.cookies.set(SESSION_COOKIE, Fixture.login(user, org))
        uid = context_uid if context_uid is not None else (org.uid if org is not None else user.personal_uid)
        client.cookies.set(CONTEXT_COOKIE, uid)
        return client


def body(response):
    try:
        return response.json()
    except Exception:
        return response.text
