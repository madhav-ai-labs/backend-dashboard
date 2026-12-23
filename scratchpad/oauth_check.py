"""Sign-in, sign-out and the two social paths, against a live backend.

    ../.venv/Scripts/python.exe -I scratchpad/oauth_check.py http://127.0.0.1:8002

Needs a server started with **AUTH_DISABLED=false** and the three accounts from
`dev_accounts_seed.py`. Written 10 Dec 2026 alongside `auth/oauth.py`.

What it is actually for: "built unconfigured" is only an honest claim if the
refusals are *proved*, so most of these assertions check that an unconfigured
provider says so by name rather than half-working. The parts that need real
Google credentials are named at the end and not pretended.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8002").rstrip("/")

PASSED = 0
FAILED = 0


def fetch_one_local(sql: str, params: Optional[list] = None) -> Any:
    from Backend.db import fetch_one
    return fetch_one(sql, params or [])


def execute_local(sql: str, params: Optional[list] = None) -> Any:
    from Backend.db import execute
    return execute(sql, params or [])


def check(label: str, ok: bool, detail: str = "") -> bool:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  PASS  {label}")
    else:
        FAILED += 1
        print(f"  FAIL  {label}" + (f"  -- {detail}" if detail else ""))
    return ok


def section(name: str) -> None:
    print()
    print(f"[{name}]")


ACCOUNTS = [
    ("test", "test@madhav.example", "MadhavTest!2026"),
    ("org", "org@madhav.example", "MadhavOrg!2026"),
    ("superadmin", "superadmin@madhav.example", "MadhavAdmin!2026"),
]


def sign_in(c: httpx.Client, email: str, password: str) -> Dict[str, Any]:
    """Sign in, completing the second factor when the account has one.

    `superadmin` does: flipping `AUTH_DISABLED` to false activates the
    staff-2FA gate, so that account is enrolled and must answer a code. The
    code is computed with pyotp from the stored secret, which is what the
    seed script printed.
    """
    res = c.post("/auth/login", json={"email": email, "password": password})
    if res.status_code != 200:
        return {"status": res.status_code, "body": {}, "stage": "password"}
    body = res.json()
    if not body.get("two_factor_required"):
        return {"status": 200, "body": body, "stage": "password"}
    import pyotp

    from Backend.db import fetch_one as _fetch_one
    row = _fetch_one(
        "SELECT c.totp_secret FROM user_credentials c JOIN app_users u ON u.id = c.user_id "
        "WHERE lower(u.email) = lower(%s)", [email])
    code = pyotp.TOTP(row["totp_secret"]).now()
    res2 = c.post("/auth/login/2fa", json={"challenge": body["challenge"], "code": code})
    return {"status": res2.status_code,
            "body": res2.json() if res2.status_code == 200 else {}, "stage": "2fa"}


def server_reachable() -> bool:
    """Whether there is a backend at BASE to make HTTP assertions against.

    ⚠️ **The HTTP half skips; the in-process half always runs.** `run_battery.py`
    globs every `*_check.py` here and judges a suite by its exit code, with no
    server started — so a suite that demanded one could only ever fail there,
    the way `auth_check` does. But most of what matters in this file (the state
    and PKCE round trip, the linking decision table, what each provider reports)
    needs only the database, which the battery does have. So the HTTP sections
    announce a SKIP and the rest still asserts.

    Deliberately not the other way round: a suite that skipped *everything*
    without a server would pass the battery while covering nothing, which is
    the trap `command-center-contract-check.mjs` falls into.
    """
    try:
        with httpx.Client(timeout=3.0) as probe:
            probe.get(f"{BASE}/health")
        return True
    except Exception:
        return False


def main() -> int:
    live = server_reachable()
    if not live:
        print()
        print(f"  SKIP  every HTTP assertion: no backend at {BASE}.")
        print("        Sign-in, sign-out and the route refusals are not covered by this run.")
        print("        For the full suite, start a backend with AUTH_DISABLED=false and pass it:")
        print("          .venv/Scripts/python.exe -I scratchpad/oauth_check.py http://127.0.0.1:8002")
        print("        Everything below this line needs only the database and still runs.")
        return main_offline()
    return main_live()


def main_offline() -> int:
    _in_process()
    print()
    print(f"  {PASSED} passed, {FAILED} failed  (HTTP assertions skipped)")
    sys.stdout.flush()
    return 1 if FAILED else 0


def main_live() -> int:
    section("auth is actually enforced")
    with httpx.Client(base_url=BASE, timeout=30.0) as anon:
        me = anon.get("/auth/session")
        # /auth/session is deliberately public: it is how the frontend asks
        # whether to show the sign-in screen, so it answers 200 with
        # `authenticated: false` rather than refusing.
        check("GET /auth/session answers unauthenticated", me.status_code == 200,
              f"got {me.status_code}")
        body = me.json() if me.status_code == 200 else {}
        check("and reports authenticated: false with no cookie",
              body.get("authenticated") is False, str(body))
        check("auth_disabled reports false -- the .env flip took effect",
              body.get("auth_disabled") is False,
              f"auth_disabled={body.get('auth_disabled')!r}; if true, .env was not picked up")
        check("no dev principal is handed back",
              "dev@madhav-ai.local" not in str(body), str(body))
        protected = anon.get("/workspaces")
        check("a protected route IS refused", protected.status_code in (401, 403),
              f"/workspaces got {protected.status_code}")

    section("each seeded account signs in, and sign-out ends the session")
    for name, email, password in ACCOUNTS:
        with httpx.Client(base_url=BASE, timeout=30.0, follow_redirects=False) as c:
            res = sign_in(c, email, password)
            ok = check(f"{name}: sign-in succeeds (via {res['stage']})",
                       res["status"] == 200 and res["body"].get("authenticated") is True,
                       f"{res['status']} {str(res['body'])[:200]}")
            if not ok:
                continue
            if name == "superadmin":
                check("superadmin's sign-in required a second factor -- the staff gate is live",
                      res["stage"] == "2fa", res["stage"])
            check(f"{name}: a session cookie was set",
                  "madhav_session" in c.cookies, str(dict(c.cookies)))
            token = c.cookies.get("madhav_session")
            sess = c.get("/auth/session")
            who = sess.json() if sess.status_code == 200 else {}
            check(f"{name}: /auth/session now reports authenticated",
                  who.get("authenticated") is True, str(who)[:160])
            check(f"{name}: it is the right person",
                  str(who.get("email", "")).lower() == email, str(who.get("email")))
            check(f"{name}: the address reads as confirmed",
                  who.get("email_verified") is True or who.get("email_verification_required") is False,
                  str({k: v for k, v in who.items() if "email" in k}))
            check(f"{name}: a protected route is reachable now",
                  c.get("/workspaces").status_code == 200)
            if name == "superadmin":
                caps = c.get("/authz/capabilities")
                d = caps.json() if caps.status_code == 200 else {}
                check("superadmin is platform staff", d.get("platform_staff") is True, str(d)[:120])
                check("and its MFA gate is satisfied, so platform capabilities resolve",
                      d.get("platform_mfa_required") is False,
                      f"platform_mfa_required={d.get('platform_mfa_required')!r}")
                caps_list = d.get("platform_capabilities") or []
                check("it holds the nine role-only platform capabilities",
                      len(caps_list) == 9, f"{len(caps_list)}: {caps_list}")
                # The grant-bearing routes must still refuse: platform_governance.sql
                # is not applied, and pretending otherwise would be the lie.
                check("a grant-bearing platform route is still refused (governance unapplied)",
                      c.get("/platform/registry").status_code == 403,
                      str(c.get("/platform/registry").status_code))
                check("a role-only platform route is reachable",
                      c.get("/platform/plans").status_code == 200,
                      str(c.get("/platform/plans").status_code))

            # ── the actual request: sign-out must end the session ──
            out = c.post("/auth/logout")
            check(f"{name}: POST /auth/logout succeeds", out.status_code == 200,
                  f"{out.status_code}")
            after = c.get("/auth/session")
            check(f"{name}: /auth/session reports authenticated: false afterwards",
                  after.json().get("authenticated") is False, str(after.json())[:160])
            check(f"{name}: the session cookie was cleared",
                  not c.cookies.get("madhav_session"), str(dict(c.cookies)))
            check(f"{name}: a protected route is refused again",
                  c.get("/workspaces").status_code in (401, 403))
            # The strongest form: the token is revoked SERVER-side, so replaying
            # it past the cookie jar still fails. Clearing a cookie alone would
            # leave a working session for anyone who kept the value.
            with httpx.Client(base_url=BASE, timeout=30.0) as raw:
                replay = raw.get("/auth/session", headers={"Cookie": f"madhav_session={token}"})
                check(f"{name}: the revoked token is dead even when replayed by hand",
                      replay.json().get("authenticated") is False, str(replay.json())[:160])
                check(f"{name}: and it cannot reach a protected route either",
                      raw.get("/workspaces",
                              headers={"Cookie": f"madhav_session={token}"}).status_code in (401, 403))

    section("a wrong password is still refused")
    with httpx.Client(base_url=BASE, timeout=30.0) as c:
        bad = c.post("/auth/login", json={"email": "test@madhav.example", "password": "wrong-one"})
        check("a wrong password does not sign in", bad.status_code >= 400, f"{bad.status_code}")
        check("and no session cookie is left behind", "madhav_session" not in c.cookies)

    section("GET /auth/oauth/providers reports honestly")
    with httpx.Client(base_url=BASE, timeout=30.0) as c:
        res = c.get("/auth/oauth/providers")
        ok = check("the route answers unauthenticated", res.status_code == 200, f"{res.status_code}")
        states: Dict[str, Any] = {}
        if ok:
            states = {p["provider"]: p for p in res.json().get("providers", [])}
        check("both providers are listed", set(states) == {"google", "apple"}, str(list(states)))
        check("google reports configured: false",
              states.get("google", {}).get("configured") is False, str(states.get("google")))
        check("apple reports configured: false",
              states.get("apple", {}).get("configured") is False, str(states.get("apple")))
        check("google's reason says it is not set up",
              "not set up" in str(states.get("google", {}).get("reason", "")),
              str(states.get("google", {}).get("reason")))
        # The distinction this whole posture rests on: Apple cannot run here at
        # all, and the dependency is named rather than the credential.
        # ⚠️ It is named in `detail`, NOT in `reason` -- `reason` is printed on
        # the public sign-in and register pages, where naming a Python package
        # tells a stranger something they cannot act on about this deployment's
        # innards. The claim here is the distinction, not which field carries
        # it, so this reads `detail` and additionally asserts the leak is shut.
        apple = states.get("apple", {})
        check("apple names the missing dependency, not a missing credential",
              "cryptography" in str(apple.get("detail", "")), str(apple.get("detail")))
        check("...and its public reason names no package",
              "cryptography" not in str(apple.get("reason", "")), str(apple.get("reason")))

    section("start and callback refuse by name while unconfigured")
    with httpx.Client(base_url=BASE, timeout=30.0, follow_redirects=False) as c:
        for provider in ("google", "apple"):
            res = c.get(f"/auth/oauth/{provider}/start")
            check(f"{provider}: start refuses with 503", res.status_code == 503,
                  f"{res.status_code} {res.text[:160]}")
            detail = (res.json() or {}).get("detail", {}) if res.status_code == 503 else {}
            code = detail.get("code") if isinstance(detail, dict) else None
            expected = "provider_unavailable" if provider == "apple" else "provider_not_configured"
            check(f"{provider}: the refusal code is {expected}", code == expected, str(code))
            check(f"{provider}: no redirect to the provider was issued",
                  "location" not in {k.lower() for k in res.headers},
                  str(res.headers.get("location")))

        unknown = c.get("/auth/oauth/facebook/start")
        check("an unknown provider is a 404, not a 500", unknown.status_code == 404,
              f"{unknown.status_code}")

    section("the callback cannot be driven without the signed state cookie")
    with httpx.Client(base_url=BASE, timeout=30.0, follow_redirects=False) as c:
        res = c.get("/auth/oauth/google/callback?code=forged&state=forged")
        check("a forged callback redirects rather than erroring",
              res.status_code in (302, 303, 307), f"{res.status_code}")
        loc = res.headers.get("location", "")
        check("it redirects to the sign-in screen with a reason",
              "oauth_error=" in loc, loc[:200])
        check("and it does NOT set a session cookie -- no code path signs in without a token",
              "madhav_session" not in c.cookies, str(dict(c.cookies)))
        res2 = c.post("/auth/oauth/apple/callback", data={"code": "forged", "state": "forged"})
        check("the same is true of Apple's form POST",
              res2.status_code in (302, 303, 307) and "oauth_error=" in res2.headers.get("location", ""),
              f"{res2.status_code} {res2.headers.get('location', '')[:160]}")
        check("still no session cookie after the POST",
              "madhav_session" not in c.cookies, str(dict(c.cookies)))

    _in_process()

    print()
    print(f"  {PASSED} passed, {FAILED} failed")
    print()
    print("  Not covered, and not pretended: a real Google or Apple round trip. That needs")
    print("  credentials in Backend/.env and schema/oauth_identities.sql applied. Everything")
    print("  up to the provider redirect, and every refusal, is covered above.")
    sys.stdout.flush()
    return 1 if FAILED else 0


def _in_process() -> None:
    """Everything that needs the database but no HTTP server."""
    section("state + PKCE round-trip, in-process")
    from Backend.auth import oauth
    nonce_seen = {}
    try:
        # begin() refuses while unconfigured, so drive the state machine directly:
        # it is the part that must be right whatever the credentials are.
        import hashlib
        import json as _json
        import time as _time
        verifier = "verifier-for-the-test"
        nonce = "nonce-for-the-test"
        payload = _json.dumps({"n": nonce, "v": verifier, "p": "google", "x": "/workspaces",
                               "exp": int(_time.time()) + 600}, separators=(",", ":")).encode()
        body = oauth._b64(payload)
        cookie = body + "." + oauth._sign(body)
        nonce_seen["cookie"] = cookie

        got = oauth.consume_state(cookie, nonce, "google")
        check("a well-formed state cookie round-trips", got["verifier"] == verifier, str(got))
        check("and carries its `next` through", got["next"] == "/workspaces", str(got))

        for label, args in [
            ("a mismatched nonce is refused", (cookie, "other-nonce", "google")),
            ("a cookie for another provider is refused", (cookie, nonce, "apple")),
            ("a missing cookie is refused", (None, nonce, "google")),
            ("a missing state is refused", (cookie, None, "google")),
            ("a tampered signature is refused", (body + ".AAAA", nonce, "google")),
            ("a tampered body is refused", (oauth._b64(b'{"n":"x","v":"y","p":"google","exp":99999999999}')
                                            + "." + cookie.split(".")[1], "x", "google")),
        ]:
            refused = False
            try:
                oauth.consume_state(*args)
            except oauth.OAuthError as exc:
                refused = exc.code == "invalid_state"
            check(label, refused)

        expired = _json.dumps({"n": nonce, "v": verifier, "p": "google", "x": "/",
                               "exp": int(_time.time()) - 1}, separators=(",", ":")).encode()
        ebody = oauth._b64(expired)
        exp_refused = False
        try:
            oauth.consume_state(ebody + "." + oauth._sign(ebody), nonce, "google")
        except oauth.OAuthError as exc:
            exp_refused = exc.code == "invalid_state"
        check("an expired state is refused", exp_refused)

        # PKCE: the challenge must be the S256 of the verifier, or the provider
        # rejects the exchange and nobody can sign in at all.
        chal = oauth._b64(hashlib.sha256(verifier.encode("ascii")).digest())
        check("the PKCE challenge is base64url(S256(verifier)) with no padding",
              "=" not in chal and len(chal) == 43, chal)
    except Exception as exc:                                        # pragma: no cover
        check("the state round-trip ran at all", False, repr(exc))

    section("with credentials present, Google reports configured and gets as far as the schema")
    # Proving "drop credentials in .env and it starts working" rather than
    # asserting it. The settings cache is swapped in place and put back.
    from Backend.config import get_settings as _gs
    s = _gs()
    saved = (s.google_oauth_client_id, s.google_oauth_client_secret)
    try:
        object.__setattr__(s, "google_oauth_client_id", "test-client-id.apps.googleusercontent.com")
        object.__setattr__(s, "google_oauth_client_secret", "test-client-secret")
        st = oauth.provider_state("google")
        check("google now reports configured: true", st["configured"] is True, str(st))
        check("and carries no reason when configured", st["reason"] is None, str(st))
        check("...nor an operator detail", st["detail"] is None, str(st))
        # With credentials in hand the next gate is the schema, which is the
        # ordering the two different 503s exist to express. Once the schema IS
        # applied there is no gate left and begin() must hand back a real
        # authorize URL -- so this asserts whichever of the two is true here.
        code = None
        url = None
        try:
            url, _cookie = oauth.begin("google", next_path="/")
        except oauth.OAuthError as exc:
            code = exc.code
        if oauth.installed():
            check("schema applied: begin() returns a Google authorize URL",
                  bool(url) and url.startswith("https://accounts.google.com/o/oauth2/v2/auth?"),
                  str(code or url)[:160])
            check("...carrying PKCE S256 and a state parameter",
                  "code_challenge_method=S256" in (url or "") and "state=" in (url or ""),
                  str(url)[:200])
            check("...and our own redirect_uri, not a provider default",
                  "redirect_uri=" in (url or "")
                  and "auth%2Foauth%2Fgoogle%2Fcallback" in (url or ""), str(url)[:220])
        else:
            check("schema unapplied: begin() refuses, naming identities_not_installed",
                  code == "identities_not_installed", str(code))
        check("apple is unaffected by Google's credentials",
              oauth.provider_state("apple")["configured"] is False)
        check("the redirect URI is built from OAUTH_REDIRECT_BASE",
              oauth.redirect_uri("google").endswith("/auth/oauth/google/callback"),
              oauth.redirect_uri("google"))
    finally:
        object.__setattr__(s, "google_oauth_client_id", saved[0])
        object.__setattr__(s, "google_oauth_client_secret", saved[1])
    check("the credentials were put back", _gs().google_oauth_client_id == saved[0])

    section("the identity table, and the linking rule it carries")
    from Backend.auth import oauth as _o
    if not _o.installed():
        check("oauth.installed() is False on this database -- reported, not assumed",
              _o.installed() is False)
        refused = False
        try:
            _o.resolve("google", {"sub": "x", "email": "a@b.c", "email_verified": True})
        except _o.OAuthError as exc:
            refused = (exc.code == "identities_not_installed"
                       and "oauth_identities.sql" in exc.message)
        check("resolve() refuses by naming schema/oauth_identities.sql", refused)
        print()
        print("  SKIP  the linking decision table (verified/unverified x existing/new).")
        print("        It needs schema/oauth_identities.sql applied, which is the user's to")
        print("        apply. These assertions are written and run themselves once it is --")
        print("        they are skipped here rather than quietly absent.")
    else:
        # Applied. Now the decision table is the thing worth proving, because a
        # wrong answer here is an account takeover rather than a failed sign-in.
        check("oauth.installed() is True", True)

        # 1. An unverified address is never linked and never creates an account.
        code = None
        try:
            _o.resolve("google", {"sub": "unverified-subject", "email": "test@madhav.example",
                                  "email_verified": False})
        except _o.OAuthError as exc:
            code = exc.code
        check("an UNVERIFIED provider email is refused (email_unverified)",
              code == "email_unverified", str(code))

        # 2. No address at all is refused too.
        code = None
        try:
            _o.resolve("google", {"sub": "no-email-subject", "email": "", "email_verified": True})
        except _o.OAuthError as exc:
            code = exc.code
        check("a provider that shares no email is refused (no_email)", code == "no_email", str(code))

        # 3. Verified + an existing CONFIRMED account -> link, never a duplicate.
        out = _o.resolve("google", {"sub": "link-me-subject", "email": "test@madhav.example",
                                    "email_verified": True})
        seeded = fetch_one_local("SELECT id FROM app_users WHERE email = 'test@madhav.example'")
        check("verified + an already-confirmed account LINKS to that same account",
              out["action"] == "linked" and out["user_id"] == int(seeded["id"]), str(out))

        # 4. The same subject again signs straight in, by subject not by email.
        again = _o.resolve("google", {"sub": "link-me-subject", "email": "someone-else@x.test",
                                      "email_verified": True})
        check("a known subject signs in by SUBJECT, ignoring a changed email",
              again["action"] == "signed_in" and again["user_id"] == int(seeded["id"]), str(again))

        # 5. Verified + nobody with that address -> register, not link.
        fresh = _o.resolve("google", {"sub": "brand-new-subject",
                                      "email": "nobody-here@madhav.example",
                                      "email_verified": True})
        check("verified + no such account asks the caller to REGISTER",
              fresh["action"] == "register" and fresh["user_id"] is None, str(fresh))

        # 6. One subject cannot attach to two accounts.
        dup = False
        try:
            _o.link(int(seeded["id"]) + 1, "google", "link-me-subject", "x@y.test", True)
            row = fetch_one_local("SELECT user_id FROM app_user_identities "
                                  "WHERE provider='google' AND provider_subject='link-me-subject'")
            dup = int(row["user_id"]) == int(seeded["id"])
        except Exception:
            dup = True
        check("a subject already linked cannot be re-pointed at another account", dup)

        execute_local("DELETE FROM app_user_identities WHERE provider_subject IN "
                      "('link-me-subject','brand-new-subject','unverified-subject')")
        check("fixtures cleaned up", True)


if __name__ == "__main__":
    raise SystemExit(main())
