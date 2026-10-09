"""What every request passes: ids, headers, the origin check, the anonymous
limit, and what a failure is allowed to say.

    python Backend/scratchpad/web_hardening_check.py

Risk register: FE-004, FE-007, FE-009, API-001, API-007, AUTH-007, WEB-007, WEB-011, DOS-001, DOS-010,
DBX-009, ID-005, CERT-003, section 25 (authentication events). Self-cleaning.
"""
from __future__ import annotations

import os

# This suite is the one that tests the anonymous limit, so it sets its own
# value (every other suite runs with it off). One trusted proxy lets each
# section speak from its own address and keep its own bucket.
os.environ["ANONYMOUS_RATE_PER_MINUTE"] = "6"
os.environ["TRUSTED_PROXY_HOPS"] = "1"

import authz_http  # noqa: E402,F401  (authentication on)

from authz_fixture import PASSWORD, Fixture, Suite  # noqa: E402
from authz_http import Api  # noqa: E402

from Backend.config import get_settings  # noqa: E402
from Backend.db import fetch_all, fetch_one  # noqa: E402

s = Suite("web and API hardening")
fx = Fixture()
api = Api()
BACKEND = __import__("pathlib").Path(__file__).resolve().parents[1]

SECRET = "relation \"app_users\" does not exist at C:\\srv\\madhav\\db.py password=hunter2"


def _boom():
    raise RuntimeError(SECRET)


# Registered before the first request, so it is part of the app the middleware
# stack is built around. It stands in for any route with a bug in it.
api.app.add_api_route("/health/__boom", _boom, methods=["GET"])


def speaking_from(address: str) -> dict[str, str]:
    return {"X-Forwarded-For": address}


def events(user_id: int, event_type: str) -> list[dict]:
    return fetch_all("SELECT event_type, correlation_id, metadata FROM audit_events "
                     "WHERE actor_id = %s AND event_type = %s ORDER BY id", [user_id, event_type])


try:
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    anon = api.anonymous()
    origin = get_settings().cors_origins[0]

    s.section("every response carries the same headers and an id")
    r = anon.get("/health")
    h = r.headers
    s.check("a request id is returned", bool(h.get("x-request-id")) and len(h["x-request-id"]) >= 8)
    s.check("content sniffing is off", h.get("x-content-type-options") == "nosniff")
    s.check("the response may not be framed", h.get("x-frame-options") == "DENY")
    s.check("no referrer leaves with a link", h.get("referrer-policy") == "no-referrer")
    s.check("an API response is never cached", h.get("cache-control") == "no-store")
    s.check("an API response is never a page", "default-src 'none'" in (h.get("content-security-policy") or "")
            and "frame-ancestors 'none'" in (h.get("content-security-policy") or ""))
    s.check("device features are switched off", "camera=()" in (h.get("permissions-policy") or ""))
    r = anon.head("/health")
    s.check("a method a route does not declare is refused, with no body", r.status_code == 405 and not r.content,
            r.status_code)
    r401 = anon.get("/workspaces")
    s.check("a refusal carries them too", r401.status_code == 401 and r401.headers.get("x-request-id")
            and r401.headers.get("x-content-type-options") == "nosniff", r401.status_code)
    s.check("two requests never share an id", anon.get("/health").headers["x-request-id"]
            != anon.get("/health").headers["x-request-id"])
    r = anon.get("/health", headers={"X-Request-ID": "trace-abc12345"})
    s.check("a well-formed inbound id is kept", r.headers["x-request-id"] == "trace-abc12345")
    r = anon.get("/health", headers={"X-Request-ID": "bad id\twith <script>"})
    s.check("a malformed one is replaced, not echoed", r.headers["x-request-id"] != "bad id\twith <script>"
            and "<" not in r.headers["x-request-id"])

    s.section("a failure tells the client a reference and nothing else")
    r = anon.get("/health/__boom")
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    detail = body.get("detail") or {}
    s.check("an unhandled error answers 500 with a body", r.status_code == 500 and isinstance(detail, dict), r.text[:120])
    s.check("…that names no table, path or secret", "app_users" not in r.text and "hunter2" not in r.text
            and "db.py" not in r.text and "RuntimeError" not in r.text, r.text[:160])
    s.check("…and carries the request's reference", detail.get("reference") == r.headers.get("x-request-id")
            and detail.get("code") == "internal", detail)
    from Backend.orchestration.contracts import classify_exception

    classified = classify_exception(RuntimeError(SECRET))
    s.check("a job failure is classified without the exception's text",
            "hunter2" not in str(classified) and "app_users" not in str(classified)
            and "hunter2" not in str(getattr(classified, "message", "")), str(classified)[:120])
    from Backend.security.errors import report, safe_message
    import logging

    told = report(logging.getLogger("madhav.check"), RuntimeError(SECRET), "check")
    s.check("report() returns only the public shape", set(told) <= {"code", "message", "reference"}
            and "hunter2" not in str(told))
    s.check("safe_message() never repeats the exception",
            "hunter2" not in safe_message(RuntimeError(SECRET), "The model could not answer."))

    s.section("a state-changing request must come from the app")
    A = api.as_user(alice)
    r = A.post("/auth/logout", headers={"Origin": "https://evil.example", **speaking_from("10.1.0.1")})
    s.check("a foreign origin is refused", r.status_code == 403
            and (r.json().get("detail") or {}).get("code") == "origin_not_allowed", r.text[:160])
    s.check("…and the session it rode in on still works", A.get("/auth/session").json().get("authenticated") is True)
    r = A.post("/auth/logout", headers={"Origin": "null", **speaking_from("10.1.0.1")})
    s.check("a sandboxed page (Origin: null) is refused", r.status_code == 403, r.status_code)
    r = A.get("/workspaces", headers={"Origin": "https://evil.example"})
    s.check("a read is not an origin question", r.status_code == 200, r.status_code)
    r = anon.post("/billing/webhooks/razorpay", content=b"{}", headers={"Origin": "https://evil.example"})
    s.check("a signed webhook is exempt (and judged by its signature)",
            (r.json().get("detail") if isinstance(r.json(), dict) else None) is None
            or not (isinstance(r.json().get("detail"), dict)
                    and r.json()["detail"].get("code") == "origin_not_allowed"), r.status_code)
    B = api.as_user(bob)
    r = B.post("/auth/logout", headers={"Origin": origin, **speaking_from("10.1.0.2")})
    s.check("the app's own origin is accepted", r.status_code == 200, r.text[:160])
    C = api.as_user(bob)
    r = C.post("/auth/logout", headers=speaking_from("10.1.0.3"))
    s.check("no Origin at all (a script, a server component) is accepted", r.status_code == 200, r.status_code)
    from Backend.security.middleware import origin_allowed

    s.check("origin matching ignores a trailing slash only", origin_allowed(origin + "/")
            and not origin_allowed(origin + ".evil.example") and not origin_allowed("https://evil.example"))

    s.section("routes without a session are limited per address")
    # An invitation link nobody issued: reachable without a session, answered
    # 404, and it writes nothing — so the loop leaves no audit rows behind.
    limit = int(get_settings().anonymous_rate_per_minute)
    link = f"/invitations/no-such-invitation-{fx.run}"
    codes = [anon.get(link, headers=speaking_from("10.2.0.1")).status_code for _ in range(limit + 2)]
    s.check("requests inside the limit are answered", 429 not in codes[:limit], codes)
    s.check("…and past it the address is told to wait", codes[limit:] == [429, 429], codes)
    r = anon.post("/auth/login", json={"email": alice.email, "password": "x"}, headers=speaking_from("10.2.0.1"))
    s.check("the limit covers sign-in from that address too, and says when to retry",
            r.status_code == 429 and int(r.headers.get("retry-after", "0")) >= 1
            and (r.json().get("detail") or {}).get("code") == "too_many_requests", r.text[:160])
    s.check("…before the attempt is weighed at all", not events(alice.id, "AUTH_LOGIN_FAILED"))
    r = anon.get(link, headers=speaking_from("10.2.0.2"))
    s.check("another address is unaffected", r.status_code != 429, r.status_code)
    r = anon.get(link, headers={"X-Forwarded-For": "203.0.113.9, 10.2.0.1"})
    s.check("a forged left-hand entry does not buy a new bucket", r.status_code == 429, r.status_code)
    s.check("signed-in reads are not on this limit",
            all(api.as_user(alice).get("/workspaces", headers=speaking_from("10.2.0.1")).status_code == 200
                for _ in range(3)))
    from Backend.security.request_context import client_address

    scope = {"headers": [(b"x-forwarded-for", b"203.0.113.9, 198.51.100.7")], "client": ("192.0.2.1", 1)}
    s.check("with no trusted proxy the header is ignored", client_address(scope, 0) == "192.0.2.1")
    s.check("with one, the entry the proxy wrote is used", client_address(scope, 1) == "198.51.100.7")
    s.check("with two, the one before it", client_address(scope, 2) == "203.0.113.9")

    s.section("sign-in is one identity however it is typed, and leaves a typed trace")
    r = anon.post("/auth/login", json={"email": alice.email.upper(), "password": "wrong-password"},
                  headers=speaking_from("10.3.0.1"))
    failed_id = r.headers.get("x-request-id")
    s.check("a wrong password is refused", r.status_code == 401, r.status_code)
    rows = events(alice.id, "AUTH_LOGIN_FAILED")
    s.check("…and recorded as a failed sign-in", len(rows) == 1 and rows[0]["metadata"].get("stage") == "password",
            rows)
    s.check("…joined to the request by its id", bool(rows) and rows[0]["correlation_id"] == failed_id,
            (rows[0]["correlation_id"] if rows else None, failed_id))
    s.check("…without the password", "wrong-password" not in str(rows))
    signer = api.anonymous()
    r = signer.post("/auth/login", json={"email": "  " + alice.email.upper() + " ", "password": PASSWORD},
                    headers=speaking_from("10.3.0.1"))
    s.check("an address in another case signs in to the same account", r.status_code == 200
            and r.json().get("user_uid") == alice.uid, r.text[:160])
    s.check("a sign-in is a typed event", len(events(alice.id, "AUTH_LOGIN")) == 1)
    r = signer.post("/auth/logout", headers=speaking_from("10.3.0.1"))
    s.check("a sign-out is a typed event", r.status_code == 200 and len(events(alice.id, "AUTH_LOGOUT")) >= 1)
    s.check("nothing about sign-in is recorded as LEGACY any more", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND event_type = 'LEGACY' "
        "AND metadata->>'action' LIKE 'auth.%%'", [alice.id])["n"] == 0)

    s.section("a deployment cannot start without sign-in by accident")
    from types import SimpleNamespace

    from Backend.security import startup

    def configured(**changes):
        base = dict(environment="production", auth_disabled=False, session_cookie_secure=True,
                    cors_origins=["https://app.example"], anonymous_rate_per_minute=30, platform_require_2fa=True,
                    email_verification_required=True, smtp_host="smtp.example")
        return SimpleNamespace(**{**base, **changes})

    s.check("locally, sign-in may be off (this is how the product runs on a laptop)",
            startup.check(configured(environment="local", auth_disabled=True, session_cookie_secure=False)) == [])
    refused = Suite.raises(startup.check, configured(auth_disabled=True))
    s.check("anywhere else, sign-in off is a startup error", isinstance(refused, startup.UnsafeConfiguration)
            and "AUTH_DISABLED" in str(refused), repr(refused))
    s.check("…for any environment name that is not a local one", all(
        isinstance(Suite.raises(startup.check, configured(environment=name, auth_disabled=True)),
                   startup.UnsafeConfiguration) for name in ("staging", "prod", "Production", "uat", "live")))
    s.check("…while every local name is treated as local, whatever its case", all(
        startup.check(configured(environment=name, auth_disabled=True)) == []
        for name in ("local", "Development", "dev", "TEST")))
    s.check("a sound production configuration starts with no warnings", startup.check(configured()) == [])
    warned = startup.check(configured(session_cookie_secure=False, cors_origins=["*"], anonymous_rate_per_minute=0,
                                      platform_require_2fa=False))
    s.check("weakened controls are each named at startup", len(warned) == 4
            and any("SESSION_COOKIE_SECURE" in w for w in warned) and any("PLATFORM_REQUIRE_2FA" in w for w in warned),
            warned)
    unconfirmed = startup.check(configured(email_verification_required=False))
    s.check("accounts usable without a confirmed address is named too",
            len(unconfirmed) == 1 and "EMAIL_VERIFICATION_REQUIRED" in unconfirmed[0], unconfirmed)
    no_mail = startup.check(configured(smtp_host=None))
    s.check("and so is requiring a code with no way to send one",
            len(no_mail) == 1 and "SMTP_HOST" in no_mail[0], no_mail)
    s.check("the application calls the guard before it builds a route",
            "security_startup.enforce(settings)" in (BACKEND / "main.py").read_text(encoding="utf-8"))

    s.section("changing how an account is protected is audited and told to its owner")
    P = api.as_user(bob)
    r = P.post("/account/password", json={"current_password": PASSWORD, "new_password": "Another-pass-2025"})
    s.check("a password change succeeds", r.status_code == 200, r.text[:160])
    s.check("…as a typed event", len(events(bob.id, "PASSWORD_CHANGED")) == 1)
    notice = fetch_all("SELECT type, title, body FROM notifications WHERE user_id = %s "
                       "AND title = 'Your password was changed'", [bob.id])
    s.check("…and the owner is told", len(notice) == 1 and notice[0]["type"] == "security", notice)
    s.check("…in fixed words, carrying no password", "Another-pass-2025" not in str(notice))
    r = P.post("/account/password", json={"current_password": "not-it", "new_password": "Third-pass-2026"})
    s.check("a wrong current password changes nothing", r.status_code == 400
            and len(events(bob.id, "PASSWORD_CHANGED")) == 1)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
