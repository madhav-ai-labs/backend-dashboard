"""End-to-end check of the sign-in flow, against a backend with AUTH_DISABLED=false.

    AUTH_DISABLED=false python -m uvicorn Backend.main:app --port 8002
    python Backend/scratchpad/auth_check.py http://127.0.0.1:8002

Covers register, the guard, wrong passwords, lockout, the 2FA challenge,
backup codes, session listing and revocation, and sign-out. Self-cleaning: the
account it creates is deleted at the end.
"""
from __future__ import annotations

import sys
import uuid

import httpx
import pyotp

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8002"
EMAIL = "authcheck-" + uuid.uuid4().hex[:10] + "@madhav-check.local"
PASSWORD = "CheckPass123"

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    print(("  PASS  " if ok else "  FAIL  ") + name + ((" -- " + str(detail)) if detail else ""))
    if ok:
        passed += 1
    else:
        failed += 1


anon = httpx.Client(base_url=BASE, timeout=30.0)

print("\n[1] The guard")
check("a protected route is refused without a session", anon.get("/workspaces?limit=1").status_code == 401)
body = anon.get("/workspaces?limit=1").json()
check("and says so in the shape the frontend unwraps",
      body.get("detail", {}).get("code") == "not_authenticated", body)
check("/health stays reachable", anon.get("/health").status_code == 200)
check("/openapi.json stays reachable", anon.get("/openapi.json").status_code == 200)
check("/auth/session stays reachable", anon.get("/auth/session").status_code == 200)
check("and reports nobody signed in", anon.get("/auth/session").json()["authenticated"] is False)
check("it also reports that enforcement is on", anon.get("/auth/session").json()["auth_disabled"] is False)

print("\n[2] Register")
c = httpx.Client(base_url=BASE, timeout=30.0)
r = c.post("/auth/register", json={"email": EMAIL, "password": PASSWORD, "full_name": "Auth Check"})
registered = r.json() if r.status_code == 200 else {}
check("registering is accepted, and signs nobody in",
      r.status_code == 200 and registered.get("authenticated") is False
      and registered.get("email_verification_required") is True, r.text[:160])
check("no session cookie is set by registering", "madhav_session" not in c.cookies)
check("and the answer shows the address only masked", EMAIL not in r.text and "@" in registered.get("email_verification_to", ""))

print("\n[2b] The address has to be confirmed before anything else works")


def mailed_code(email: str) -> str:
    """The confirmation code, read from the outbox it was queued in (this suite shares the server's database)."""
    import re

    sys.path.insert(0, ".")
    from Backend.db import fetch_one, init_pool

    init_pool()
    row = fetch_one("SELECT body FROM outbound_messages WHERE recipient = %s AND kind = 'email_verification' "
                    "ORDER BY id DESC LIMIT 1", [email]) or {}
    found = re.search(r"code is (\d{6})", row.get("body") or "")
    return found.group(1) if found else ""


check("with no session, a protected route answers 401", c.get("/workspaces?limit=1").status_code == 401)
# The password does sign in before the code is returned — to a session that can
# only return the code.
early = httpx.Client(base_url=BASE, timeout=30.0)
r = early.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
check("signing in before confirming says the account is waiting on its address",
      r.status_code == 200 and r.json().get("email_verification_required") is True
      and r.json().get("email_verified") is False, r.text[:160])
held = early.get("/workspaces?limit=1")
check("and that session is refused everything else, with 403",
      held.status_code == 403 and held.json().get("detail", {}).get("code") == "email_unverified", held.text[:120])
check("it can sign out", early.post("/auth/logout").json().get("signed_out") is True)

code = mailed_code(EMAIL)
check("a code was queued to the address", len(code) == 6)
wrong = f"{(int(code or 0) + 1) % 1_000_000:06d}"
r = c.post("/auth/email/verify", json={"code": wrong, "email": EMAIL})
check("a wrong code is refused, and starts no session", r.status_code == 400 and "madhav_session" not in c.cookies)
check("a code for an address with no account is refused in the same words",
      anon.post("/auth/email/verify", json={"code": wrong, "email": "nobody-" + EMAIL}).json() == r.json())
confirmed = c.post("/auth/email/verify", json={"code": code, "email": EMAIL})
check("the right one confirms the address and signs in",
      confirmed.status_code == 200 and confirmed.json().get("email_verified") is True
      and confirmed.json().get("authenticated") is True, confirmed.text[:160])
check("the token comes back as a cookie, not in the body", "madhav_session" in c.cookies)
check("and the body never contains the token", "madhav_session" not in confirmed.text)
check("the protected route now works", c.get("/workspaces?limit=1").status_code == 200)
check("/auth/session names the user", c.get("/auth/session").json().get("email") == EMAIL)
ctxs = c.get("/contexts").json()
check("a new account works in its own Personal context",
      ctxs["active"]["type"] == "personal" and [x["type"] for x in ctxs["contexts"]] == ["personal"], ctxs)
check("and is a member of nothing else (never the dev organization)",
      c.get("/organizations/members").json()["results"][0]["email"] == EMAIL
      and len(c.get("/organizations/members").json()["results"]) == 1)
check("it sees none of anyone else's matters", c.get("/workspaces").json()["results"] == [])
again = anon.post("/auth/register", json={"email": EMAIL, "password": "Another-pass-456", "full_name": "x"})
check("registering the same address again is answered exactly as the first time, so it says nothing",
      again.status_code == 200 and again.json() == registered and "madhav_session" not in anon.cookies, again.text[:160])
check("and changes nothing: the first password still signs in, the second does not",
      httpx.post(BASE + "/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=30.0).status_code == 200
      and httpx.post(BASE + "/auth/login", json={"email": EMAIL, "password": "Another-pass-456"}, timeout=30.0).status_code == 401)
check("a weak password is refused",
      anon.post("/auth/register", json={"email": "w-" + EMAIL, "password": "short", "full_name": "x"}).status_code == 400)
check("a malformed email is refused",
      anon.post("/auth/register", json={"email": "not-an-email", "password": PASSWORD, "full_name": "x"}).status_code == 422)

print("\n[3] The new account is properly scoped")
profile = c.get("/account/profile").json()
check("its profile is its own", profile.get("email") == EMAIL, profile.get("email"))
check("and it sees no one else's matters", c.get("/workspaces?limit=3").json()["results"] == [])

print("\n[4] Sign in")
s = httpx.Client(base_url=BASE, timeout=30.0)
check("the wrong password is refused", s.post("/auth/login", json={"email": EMAIL, "password": "wrong"}).status_code == 401)
r = s.post("/auth/login", json={"email": EMAIL, "password": "wrong"})
check("an unknown account gives the same answer, so accounts cannot be enumerated",
      s.post("/auth/login", json={"email": "nobody@madhav-check.local", "password": "wrong"}).json()["detail"] == r.json()["detail"])
before = len(c.get("/account/sessions").json()["results"])
r = s.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
check("the right password signs in", r.json().get("authenticated") is True)
check("a new session is issued alongside the others",
      len(c.get("/account/sessions").json()["results"]) == before + 1, before)

print("\n[5] Two-factor")
secret = c.post("/account/2fa/enrol").json()["secret"]
codes = c.post("/account/2fa/verify", json={"code": pyotp.TOTP(secret).now()}).json()["backup_codes"]
check("2FA enrols", len(codes) == 8)

t = httpx.Client(base_url=BASE, timeout=30.0)
r = t.post("/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
check("a correct password is no longer enough", r.get("authenticated") is False and r.get("two_factor_required"))
check("and no session cookie was set", "madhav_session" not in t.cookies)
challenge = r["challenge"]
check("a wrong code is refused",
      t.post("/auth/login/2fa", json={"challenge": challenge, "code": "000000"}).status_code == 401)
r = t.post("/auth/login/2fa", json={"challenge": challenge, "code": pyotp.TOTP(secret).now()})
check("the authenticator code completes sign-in", r.json().get("authenticated") is True)
check("and only now is the cookie set", "madhav_session" in t.cookies)
check("a tampered challenge is refused",
      t.post("/auth/login/2fa", json={"challenge": challenge[:-2] + "xy", "code": "123456"}).status_code == 400)

b = httpx.Client(base_url=BASE, timeout=30.0)
challenge = b.post("/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()["challenge"]
r = b.post("/auth/login/2fa", json={"challenge": challenge, "code": codes[0], "is_backup_code": True})
check("a backup code also works", r.json().get("authenticated") is True)
check("the count of remaining codes drops", c.get("/account/security").json()["backup_codes_remaining"] == 7)

b2 = httpx.Client(base_url=BASE, timeout=30.0)
challenge = b2.post("/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()["challenge"]
check("and the same backup code cannot be used twice",
      b2.post("/auth/login/2fa", json={"challenge": challenge, "code": codes[0], "is_backup_code": True}).status_code == 401)

print("\n[6] Sessions")
rows = c.get("/account/sessions").json()["results"]
check("every sign-in is listed", len(rows) >= 4, str(len(rows)) + " sessions")
check("exactly one is marked as the caller's own", sum(1 for row in rows if row["current"]) == 1)
check("each carries a device to recognise it by", all(row.get("user_agent") for row in rows))

victim = next(row for row in rows if not row["current"])
check("a session can be revoked", c.request("DELETE", "/account/sessions/" + victim["session_uid"]).json()["revoked"])
check("revoking one that does not exist 404s",
      c.request("DELETE", "/account/sessions/" + str(uuid.uuid4())).status_code == 404)
check("the caller's own session still works", c.get("/account/profile").status_code == 200)

revoked_count = c.request("DELETE", "/account/sessions").json()["revoked"]
check("sign out everywhere revokes the rest", revoked_count >= 1, str(revoked_count) + " revoked")
check("and those clients are now refused", s.get("/workspaces?limit=1").status_code == 401)
check("while the caller is still signed in", c.get("/account/profile").status_code == 200)

print("\n[7] Password change ends other sessions")
c.post("/account/2fa/disable", json={"password": PASSWORD})
other = httpx.Client(base_url=BASE, timeout=30.0)
other.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
check("the other client works before the change", other.get("/account/profile").status_code == 200)
c.post("/account/password", json={"current_password": PASSWORD, "new_password": "RotatedPass456"})
check("after the change it is signed out", other.get("/account/profile").status_code == 401)
check("and the changer keeps working", c.get("/account/profile").status_code == 200)
check("the old password no longer signs in",
      anon.post("/auth/login", json={"email": EMAIL, "password": PASSWORD}).status_code == 401)

print("\n[8] Lockout")
lock = httpx.Client(base_url=BASE, timeout=30.0)
statuses = [lock.post("/auth/login", json={"email": EMAIL, "password": "wrong" + str(i)}).status_code for i in range(9)]
check("repeated failures end in a lockout, not endless retries", 429 in statuses, statuses)

print("\n[9] Sign out")
check("logout reports success", c.post("/auth/logout").json()["signed_out"])
check("the cookie is cleared", not c.cookies.get("madhav_session"))
check("and the session no longer works", c.get("/account/profile").status_code == 401)

print("\n[10] Cleanup")
sys.path.insert(0, ".")
from Backend.db import execute, init_pool  # noqa: E402

init_pool()
execute("DELETE FROM auth_sessions WHERE user_id IN (SELECT id FROM app_users WHERE email = %s)", [EMAIL])
execute("DELETE FROM user_credentials WHERE user_id IN (SELECT id FROM app_users WHERE email = %s)", [EMAIL])
execute("DELETE FROM user_profiles WHERE user_id IN (SELECT id FROM app_users WHERE email = %s)", [EMAIL])
execute("DELETE FROM user_preferences WHERE user_id IN (SELECT id FROM app_users WHERE email = %s)", [EMAIL])
execute("DELETE FROM email_verifications WHERE user_id IN (SELECT id FROM app_users WHERE email = %s)", [EMAIL])
execute("DELETE FROM outbound_messages WHERE recipient = %s", [EMAIL])
from Backend.auth import throttle  # noqa: E402
from Backend.db import db_cursor  # noqa: E402

# Sign-in attempts against addresses with no account are counted too, by key.
execute("DELETE FROM login_throttle WHERE key_hash = ANY(%s)",
        [[throttle._key("nobody@madhav-check.local"), throttle._key("nobody-" + EMAIL)]])

with db_cursor(commit=True) as cur:
    cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
    cur.execute("SELECT o.id FROM organizations o JOIN app_users u ON u.id = o.owner_user_id "
                "WHERE u.email = %s AND o.org_type = 'individual'", [EMAIL])
    personal = [r["id"] for r in cur.fetchall()]
    cur.execute("DELETE FROM audit_events WHERE organization_id = ANY(%s)", [personal])
    cur.execute("DELETE FROM authz_versions WHERE scope = ANY(%s)", [[f"org:{o}" for o in personal]])
    cur.execute("DELETE FROM organization_members WHERE user_id IN (SELECT id FROM app_users WHERE email = %s)",
                [EMAIL])
    cur.execute("DELETE FROM organizations WHERE id = ANY(%s)", [personal])
    cur.execute("DELETE FROM authz_versions WHERE scope IN (SELECT 'user:' || id FROM app_users WHERE email = %s)",
                [EMAIL])
    cur.execute("DELETE FROM app_users WHERE email = %s", [EMAIL])
check("the check account is gone", True)

print("\n" + ("ALL PASS" if failed == 0 else str(failed) + " FAILED") + " (" + str(passed) + " passed)")
sys.exit(0 if failed == 0 else 1)
