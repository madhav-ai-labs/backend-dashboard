"""An account is the address that confirmed it — not the address somebody typed.

    python Backend/scratchpad/email_verification_check.py

Registering used to prove nothing about who held the address. This suite
covers what replaced that: a code mailed to the address; registration that
signs nobody in until the code comes back; an account that signed in early
being able to do nothing but confirm; a change of address that does not take
effect until the new one is confirmed; and an address that nobody confirmed
not being held for ever.

The codes are read from the outbox, where a real deployment would mail them
from. Time is moved by editing the suite's own rows. What an outsider can
learn from these routes is `enumeration_check.py`'s subject.

Risk register: ID-001, ID-002, ID-003, ID-005, ID-010, ID-011. Self-cleaning.
"""
from __future__ import annotations

import re

import authz_http  # noqa: F401  (must be first: authentication on)

from authz_fixture import DOMAIN, Fixture, Suite
from authz_http import Api, body

from Backend.auth import email_verification as ev
from Backend.config import get_settings
from Backend.db import db_cursor, fetch_all, fetch_one

s = Suite("email verification")
fx = Fixture()
api = Api()
PASSWORD = "Long-enough-pass-1"


def run(sql: str, params: list | None = None) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(sql, params or [])


def uid_of(email: str) -> int | None:
    row = fetch_one("SELECT id FROM app_users WHERE lower(email) = %s", [email.lower()])
    return int(row["id"]) if row else None


def register(email: str, name: str = "New Person", password: str = PASSWORD):
    """Register through the API. Adopts the account for cleanup when one was made."""
    before = uid_of(email)
    client = api.anonymous()
    r = client.post("/auth/register", json={"email": email, "password": password, "full_name": name})
    after = uid_of(email)
    if r.status_code == 200 and after is not None and after != before:
        fx.adopt(email)
    return client, r


def sign_in(email: str, password: str = PASSWORD):
    client = api.anonymous()
    return client, client.post("/auth/login", json={"email": email, "password": password})


def confirm_fresh(email: str):
    """What a new account does: return the code with the address, with no session."""
    client = api.anonymous()
    return client, client.post("/auth/email/verify", json={"email": email, "code": Fixture.email_code(email)})


def pending(user_id: int, purpose: str = "registration") -> dict:
    return fetch_one("SELECT * FROM email_verifications WHERE user_id = %s AND purpose = %s AND verified_at IS NULL",
                     [user_id, purpose]) or {}


def events(user_id: int) -> list[str]:
    return [r["event_type"] for r in fetch_all(
        "SELECT event_type FROM audit_events WHERE target_user_id = %s OR actor_id = %s ORDER BY id",
        [user_id, user_id])]


def code_of(r) -> str | None:
    detail = body(r).get("detail") if isinstance(body(r), dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


try:
    # ------------------------------------------------------------------
    s.section("registering sends a code, and signs nobody in")
    a_email = fx.external_email("asha")
    R, r = register(a_email, "Asha")
    reg = body(r)
    a_id = uid_of(a_email)
    s.check("registration is accepted", r.status_code == 200 and reg.get("registered") is True, reg)
    s.check("it hands out no session", reg.get("authenticated") is False and not R.cookies
            and "set-cookie" not in {k.lower() for k in r.headers}
            and R.get("/auth/session").json().get("authenticated") is False, (reg, dict(R.cookies)))
    s.check("it says a code is on its way", reg.get("email_verification_required") is True)
    s.check("and where to, without repeating the whole address",
            bool(reg.get("email_verification_to")) and reg["email_verification_to"] != a_email
            and reg["email_verification_to"].endswith("@" + DOMAIN), reg.get("email_verification_to"))
    s.check("the reply carries nothing that identifies an account", set(reg) == {
        "registered", "authenticated", "email_verification_required", "email_verification_to"}, sorted(reg))
    mail = Fixture.outbox(a_email, "email_verification")
    code = Fixture.email_code(a_email)
    s.check("one message was queued to the address", len(mail) == 1, len(mail))
    s.check("carrying a six-digit code", bool(code) and len(code) == 6)
    s.check("the code is in the body, not the subject", code not in mail[0]["subject"])
    row = pending(a_id)
    s.check("the code is stored as a keyed hash, not as itself",
            bool(re.fullmatch(r"[0-9a-f]{64}", row.get("code_hash") or "")) and code not in str(row))
    s.check("the code expires", row["expires_at"] is not None)
    s.check("sending the code is audited", "EMAIL_VERIFICATION_SENT" in events(a_id), events(a_id))

    s.section("signing in before confirming: held at the door")
    A, r = sign_in(a_email)
    s.check("the password does sign in", r.status_code == 200 and body(r).get("authenticated") is True, r.text[:120])
    s.check("and is told the account is waiting on its address",
            body(r).get("email_verification_required") is True and body(r).get("email_verified") is False)
    s.check("the session endpoint says the same", body(A.get("/auth/session")).get("email_verification_required") is True)
    for method, path, payload in (("get", "/workspaces", None), ("post", "/workspaces", {"title": "Mine"}),
                                  ("get", "/account/profile", None), ("get", "/documents", None),
                                  ("get", "/artifacts", None), ("get", "/contexts", None),
                                  ("post", "/search/normal", {"query": "bail"}),
                                  ("get", "/account/export", None), ("get", "/notifications", None),
                                  ("delete", "/account", None), ("get", "/account/deletion", None)):
        r = getattr(A, method)(path, **({"json": payload} if payload is not None else {}))
        s.check(f"{method.upper()} {path} is refused", r.status_code == 403 and code_of(r) == "email_unverified",
                (r.status_code, r.text[:100]))
    s.check("no matter was created by the refused request",
            fetch_one("SELECT count(*) AS n FROM workspace_matters WHERE created_by_user_id = %s", [a_id])["n"] == 0)
    s.check("the notices stay readable", A.get("/policies").status_code == 200)
    s.check("and the session endpoint", A.get("/auth/session").status_code == 200)

    s.section("a wrong code")
    wrong = "000000" if code != "000000" else "111111"
    r = A.post("/auth/email/verify", json={"code": wrong})
    s.check("is refused", r.status_code == 400 and code_of(r) == "code_incorrect", r.text[:120])
    s.check("and counted", pending(a_id)["attempts"] == 1)
    r = A.post("/auth/email/verify", json={"code": "abcdef"})
    s.check("something that is not a code is refused the same way", r.status_code == 400, r.text[:120])
    s.check("an unknown field is refused", A.post("/auth/email/verify", json={"code": code, "user_id": 1}).status_code == 422)
    s.check("the account is still waiting", A.get("/workspaces").status_code == 403)
    for _ in range(2):
        A.post("/auth/email/verify", json={"code": wrong})
    r = A.post("/auth/email/verify", json={"code": wrong})
    s.check("the fifth wrong guess kills the code", r.status_code == 400 and code_of(r) == "code_expired", r.text[:120])
    s.check("…which is removed, not merely marked", pending(a_id)["code_hash"] is None)
    r = A.post("/auth/email/verify", json={"code": code})
    s.check("so even the right code no longer works", r.status_code == 400 and code_of(r) == "code_expired", r.text[:120])

    s.section("asking for another")
    r = A.post("/auth/email/resend")
    s.check("too soon is refused, with how long to wait", r.status_code == 429 and code_of(r) == "too_soon"
            and int(r.headers.get("retry-after", "0")) > 0, (r.status_code, r.text[:120]))
    run("UPDATE email_verifications SET last_sent_at = NOW() - INTERVAL '2 minutes' WHERE user_id = %s", [a_id])
    r = A.post("/auth/email/resend")
    s.check("after a minute a new code is sent", r.status_code == 200 and body(r).get("sent") is True, r.text[:160])
    s.check("the reply does not contain the address or the code",
            a_email not in r.text and (Fixture.email_code(a_email) or "x") not in r.text)
    second = Fixture.email_code(a_email)
    s.check("it is a second message", len(Fixture.outbox(a_email, "email_verification")) == 2)
    s.check("and the count of wrong guesses starts again", pending(a_id)["attempts"] == 0)
    run("UPDATE email_verifications SET sends = %s, window_start = NOW(), last_sent_at = NOW() - INTERVAL '2 minutes' "
        "WHERE user_id = %s", [ev.SENDS_PER_HOUR, a_id])
    r = A.post("/auth/email/resend")
    s.check("too many in an hour is refused", r.status_code == 429 and code_of(r) == "too_many", r.text[:120])
    run("UPDATE email_verifications SET expires_at = NOW() - INTERVAL '1 minute' WHERE user_id = %s", [a_id])
    r = A.post("/auth/email/verify", json={"code": second})
    s.check("an expired code is refused", r.status_code == 400 and code_of(r) == "code_expired", r.text[:120])
    run("UPDATE email_verifications SET expires_at = NOW() + INTERVAL '10 minutes' WHERE user_id = %s", [a_id])

    s.section("the right code, from a session that signed in early")
    r = A.post("/auth/email/verify", json={"code": f" {second[:3]} {second[3:]} "})
    done = body(r)
    s.check("is accepted, spaces and all", r.status_code == 200 and done.get("verified") is True, done)
    s.check("the account is no longer waiting", done.get("email_verification_required") is False
            and done.get("email_verified") is True, done)
    s.check("and can work", A.get("/workspaces").status_code == 200 and A.get("/account/profile").status_code == 200)
    kept = fetch_one("SELECT verified_at, verified_via, code_hash FROM email_verifications WHERE user_id = %s", [a_id])
    s.check("the confirmation is recorded, with how", kept["verified_at"] is not None and kept["verified_via"] == "code")
    s.check("and the used code is gone", kept["code_hash"] is None)
    s.check("it is audited", "EMAIL_VERIFIED" in events(a_id), events(a_id))
    r = A.post("/auth/email/verify", json={"code": second})
    s.check("the same code cannot be used twice", r.status_code == 409 and code_of(r) == "nothing_pending", r.text[:120])
    s.check("the profile says the address is confirmed", body(A.get("/account/profile")).get("email_verified") is True)

    # ------------------------------------------------------------------
    s.section("the usual way: the code comes back with the address, and that is the sign-in")
    b_email = fx.external_email("bilal")
    _, r = register(b_email, "Bilal")
    b_id = uid_of(b_email)
    b_code = Fixture.email_code(b_email)
    X = api.anonymous()
    r = X.post("/auth/email/verify", json={"email": b_email, "code": "000000" if b_code != "000000" else "111111"})
    s.check("a wrong code is refused", r.status_code == 400 and code_of(r) == "code_incorrect"
            and body(r)["detail"]["message"] == ev.REFUSED, r.text[:140])
    s.check("and counted against the code", pending(b_id)["attempts"] == 1)
    s.check("no session came of it", X.get("/auth/session").json().get("authenticated") is False)
    r = X.post("/auth/email/verify", json={"code": b_code})
    s.check("a code with no address and no session is refused", r.status_code == 400, r.text[:120])
    r = X.post("/auth/email/verify", json={"email": b_email.upper(), "code": b_code})
    first = body(r)
    s.check("the right code confirms the address", r.status_code == 200 and first.get("verified") is True, first)
    s.check("and signs in, in the same step", first.get("authenticated") is True and first.get("email") == b_email
            and first.get("email_verification_required") is False, first)
    s.check("with a real session", X.get("/workspaces").status_code == 200
            and body(X.get("/account/profile")).get("email") == b_email)
    s.check("the code cannot be used again", api.anonymous().post(
        "/auth/email/verify", json={"email": b_email, "code": b_code}).status_code == 400)
    s.check("it is audited as a confirmation and a sign-in",
            "EMAIL_VERIFIED" in events(b_id) and "AUTH_LOGIN" in events(b_id), events(b_id))
    c0_email = fx.external_email("guess")
    register(c0_email, "Guess")
    for _ in range(5):
        api.anonymous().post("/auth/email/verify", json={"email": c0_email, "code": "999999"})
    r = api.anonymous().post("/auth/email/verify", json={"email": c0_email, "code": Fixture.email_code(c0_email)})
    s.check("five wrong guesses kill a code here too, and the refusal still reads the same",
            r.status_code == 400 and body(r)["detail"]["message"] == ev.REFUSED, r.text[:140])

    s.section("asking for another, without a session")
    before = len(Fixture.outbox(c0_email, "email_verification"))
    r = api.anonymous().post("/auth/email/resend", json={"email": c0_email})
    s.check("is answered yes", r.status_code == 200 and body(r).get("sent") is True, r.text[:140])
    s.check("but too soon sends nothing", len(Fixture.outbox(c0_email, "email_verification")) == before)
    run("UPDATE email_verifications SET last_sent_at = NOW() - INTERVAL '2 minutes' WHERE user_id = %s",
        [uid_of(c0_email)])
    api.anonymous().post("/auth/email/resend", json={"email": c0_email})
    s.check("after a minute it does send", len(Fixture.outbox(c0_email, "email_verification")) == before + 1)
    r = api.anonymous().post("/auth/email/verify", json={"email": c0_email, "code": Fixture.email_code(c0_email)})
    s.check("and the new code works", r.status_code == 200 and body(r).get("authenticated") is True, r.text[:120])
    s.check("an address is needed", api.anonymous().post("/auth/email/resend").status_code == 422
            and api.anonymous().post("/auth/email/resend", json={"email": "nonsense"}).status_code == 422)

    # ------------------------------------------------------------------
    s.section("where the door is switched off")
    settings = get_settings()
    w_email = fx.external_email("waiting")
    register(w_email, "Waiting")
    W, _ = sign_in(w_email)
    s.check("a signed-in, unconfirmed account is held", W.get("/workspaces").status_code == 403)
    settings.email_verification_required = False
    try:
        s.check("with the door off it can work", W.get("/workspaces").status_code == 200)
        state = body(W.get("/auth/session"))
        s.check("and is still reported as unconfirmed, honestly", state.get("email_verified") is False
                and state.get("email_verification_required") is False, state)
        o_email = fx.external_email("open")
        O2, r = register(o_email, "Open")
        s.check("registration then signs in at once, as it used to", r.status_code == 200
                and body(r).get("authenticated") is True and O2.get("/workspaces").status_code == 200, r.text[:140])
        open_id = uid_of(o_email)
        r = api.anonymous().post("/auth/register", json={"email": o_email, "password": PASSWORD, "full_name": "X"})
        s.check("and a taken address is refused outright (this mode cannot hide it)", r.status_code == 409, r.text[:120])
        s.check("an account in use is never taken over for being unconfirmed", uid_of(o_email) == open_id
                and O2.get("/workspaces").status_code == 200)
        made = O2.post("/workspaces", json={"title": "Work done while the door was off"})
        s.check("it does real work", made.status_code in (200, 201), made.text[:120])
        run("UPDATE app_users SET created_at = NOW() - INTERVAL '30 days' WHERE id = %s", [open_id])
        s.check("and is never swept as stale, however old", ev.stale_unverified(1) == [] or open_id not in ev.stale_unverified(1))
    finally:
        settings.email_verification_required = True
    s.check("with the door back on it is held until it confirms — but it holds work, so it is not removed",
            O2.get("/workspaces").status_code == 403 and open_id not in ev.stale_unverified(1)
            and ev.unverified_holder(o_email) is None)
    _, r = register(o_email, "Would-be Taker", password="Taker-pass-123")
    s.check("and registering its address again leaves it exactly as it was", uid_of(o_email) == open_id
            and sign_in(o_email, "Taker-pass-123")[1].status_code == 401
            and fetch_one("SELECT count(*) AS n FROM workspace_matters WHERE created_by_user_id = %s",
                          [open_id])["n"] == 1, r.text[:120])
    s.check("back on, the unconfirmed account is held again", W.get("/workspaces").status_code == 403)

    s.section("an account from before codes existed")
    old = fx.user("Old Timer")
    O = api.as_user(old)
    state = body(O.get("/auth/session"))
    s.check("is not locked out", O.get("/workspaces").status_code == 200)
    s.check("and is reported as never confirmed", state.get("email_verified") is False
            and state.get("email_verification_required") is False, state)
    s.check("its password still signs in", sign_in(old.email, "Fixture-pass-2024")[1].json().get("authenticated") is True)

    # ------------------------------------------------------------------
    s.section("changing the address")
    A2, r = sign_in(a_email)                               # a second device
    s.check("a second session exists", A2.get("/workspaces").status_code == 200)
    new_email = fx.external_email("asha-new")
    r = A.patch("/account/profile", json={"email": "not-an-address"})
    s.check("a malformed address is refused", r.status_code == 400, r.text[:120])
    r = A.patch("/account/profile", json={"email": new_email.upper()})
    prof = body(r)
    s.check("asking for a new address is accepted", r.status_code == 200, r.text[:160])
    s.check("but the account keeps the address it has", prof.get("email") == a_email, prof.get("email"))
    s.check("and shows the new one as waiting", prof.get("pending_email") == new_email, prof.get("pending_email"))
    s.check("the code went to the NEW address", len(Fixture.outbox(new_email, "email_verification")) == 1)
    s.check("…and not to the old one", len(Fixture.outbox(a_email, "email_verification")) == 2)
    s.check("the account is not held at the door for this", A.get("/workspaces").status_code == 200)
    s.check("sign-in still uses the old address", sign_in(a_email)[1].status_code == 200
            and sign_in(new_email)[1].status_code == 401)
    r = A.patch("/account/profile", json={"email": a_email, "bio": "Saved from the profile screen"})
    s.check("saving the profile again, current address and all, leaves the pending change alone",
            r.status_code == 200 and body(r).get("pending_email") == new_email
            and len(Fixture.outbox(new_email, "email_verification")) == 1, body(r).get("pending_email"))
    r = A.delete("/account/email-change")
    s.check("it is withdrawn only when asked", r.status_code == 200 and body(r) == {"withdrawn": True}
            and body(A.get("/account/profile")).get("pending_email") is None, r.text[:100])
    s.check("withdrawing when nothing is waiting says so", body(A.delete("/account/email-change")) == {"withdrawn": False})
    A.patch("/account/profile", json={"email": new_email})
    change_code = Fixture.email_code(new_email)
    r = A.post("/auth/email/verify", json={"code": change_code})
    changed = body(r)
    s.check("the code from the new address makes the change", r.status_code == 200
            and changed.get("purpose") == "change" and changed.get("email") == new_email, changed)
    row = fetch_one("SELECT email, auth_provider, auth_provider_uid FROM app_users WHERE id = %s", [a_id])
    s.check("the account now has the new address", row["email"] == new_email, row["email"])
    s.check("and nothing still claims the old one", row["auth_provider_uid"] != a_email, row["auth_provider_uid"])
    s.check("the session that made the change survives", A.get("/workspaces").status_code == 200)
    s.check("every other session is ended", A2.get("/workspaces").status_code == 401)
    notice = Fixture.outbox(a_email, "security_notice")
    s.check("the OLD address is told", len(notice) == 1 and "changed" in notice[0]["subject"].lower(), notice)
    s.check("without being told the new address", new_email not in notice[0]["body"])
    s.check("it is audited", "EMAIL_CHANGED" in events(a_id), events(a_id))
    s.check("sign-in now uses the new address", sign_in(new_email)[1].status_code == 200
            and sign_in(a_email)[1].status_code == 401)
    s.check("the new address is the confirmed one", body(A.get("/auth/session")).get("email_verified") is True)
    _, r = register(a_email, "Someone Else")
    s.check("the old address is free for whoever holds it now", r.status_code == 200 and uid_of(a_email) not in (None, a_id),
            r.text[:160])

    s.section("asking to move to an address somebody else holds")
    r = A.patch("/account/profile", json={"email": old.email})
    taken = body(r)
    s.check("is answered exactly like a free one", r.status_code == 200 and taken.get("pending_email") == old.email
            and taken.get("email") == new_email, (r.status_code, taken.get("pending_email")))
    s.check("no code is sent to that address", Fixture.outbox(old.email, "email_verification") == [])
    told = Fixture.outbox(old.email, "security_notice")
    s.check("its holder is told someone tried, and that nothing changed",
            len(told) == 1 and "tried" in told[0]["subject"].lower() and "untouched" in told[0]["body"], told)
    s.check("…without being told who", new_email not in told[0]["body"] and a_email not in told[0]["body"])
    r = A.post("/auth/email/verify", json={"code": "123456"})
    s.check("a code offered for it is refused like any wrong code", r.status_code == 400
            and code_of(r) == "code_incorrect", r.text[:120])
    A.patch("/account/profile", json={"email": old.email})
    s.check("asking again does not write to the holder again within the hour",
            len(Fixture.outbox(old.email, "security_notice")) == 1)
    s.check("the holder's account is untouched",
            fetch_one("SELECT email, status FROM app_users WHERE id = %s", [old.id]) == {"email": old.email,
                                                                                        "status": "active"})
    A.delete("/account/email-change")

    # ------------------------------------------------------------------
    s.section("an address nobody confirmed is not held for ever")
    v_email = fx.external_email("victim")
    register(v_email, "Not The Owner", password="Squatter-pass-9")
    squat_id = uid_of(v_email)
    squat_uid = fetch_one("SELECT user_uid::text AS u FROM app_users WHERE id = %s", [squat_id])["u"]
    squat, r = sign_in(v_email, "Squatter-pass-9")
    s.check("someone registers an address that is not theirs, and signs in (held at the door)",
            r.status_code == 200 and squat.get("/workspaces").status_code == 403)
    _, r = register(v_email, "The Owner")
    owner_id = uid_of(v_email)
    s.check("the real owner can still register it", r.status_code == 200 and owner_id not in (None, squat_id),
            r.text[:160])
    s.check("the first account's session is dead", squat.get("/auth/session").json().get("authenticated") is False)
    gone = fetch_one("SELECT email, full_name, status FROM app_users WHERE id = %s", [squat_id])
    s.check("the first account was erased, not left lying around",
            gone["status"] == "deleted" and gone["email"] == f"deleted-{squat_uid}@deleted.invalid"
            and gone["full_name"] == "Deleted user", gone)
    s.check("with nothing to sign in with",
            fetch_one("SELECT count(*) AS n FROM user_credentials WHERE user_id = %s", [squat_id])["n"] == 0
            and sign_in(v_email, "Squatter-pass-9")[1].status_code == 401)
    owner, r = confirm_fresh(v_email)
    s.check("the owner gets their own code, and it signs them in", r.status_code == 200
            and owner.get("/workspaces").status_code == 200, r.text[:140])
    _, r = register(v_email, "Third Party", password="Third-party-pass-7")
    s.check("registering a CONFIRMED address changes nothing", uid_of(v_email) == owner_id
            and sign_in(v_email, "Third-party-pass-7")[1].status_code == 401
            and sign_in(v_email)[1].json().get("authenticated") is True)
    s.check("and its holder is told someone tried", len(Fixture.outbox(v_email, "security_notice")) == 1)
    api.anonymous().post("/auth/register", json={"email": old.email, "password": PASSWORD, "full_name": "X"})
    s.check("nor does registering one that belongs to an account from before codes",
            fetch_one("SELECT status, full_name FROM app_users WHERE id = %s", [old.id])["status"] == "active"
            and sign_in(old.email, "Fixture-pass-2024")[1].json().get("authenticated") is True)

    s.section("…and an account that never confirms is removed")
    from Backend.orchestration import maintenance

    c_email = fx.external_email("carol")
    register(c_email, "Carol")
    c_id = uid_of(c_email)
    C, _ = sign_in(c_email)
    s.check("a fresh unconfirmed account is left alone", c_id not in ev.stale_unverified(ev.DEFAULT_UNVERIFIED_DAYS))
    run("UPDATE app_users SET created_at = NOW() - INTERVAL '6 days 23 hours' WHERE id = %s", [c_id])
    s.check("and still is a day short of a week", c_id not in ev.stale_unverified(ev.DEFAULT_UNVERIFIED_DAYS))
    run("UPDATE app_users SET created_at = NOW() - INTERVAL '7 days 1 hour' WHERE id = %s", [c_id])
    s.check("after seven days it is due", c_id in ev.stale_unverified(ev.DEFAULT_UNVERIFIED_DAYS))
    s.check("a confirmed account never is", a_id not in ev.stale_unverified(1) and owner_id not in ev.stale_unverified(1))
    s.check("nor one from before codes", old.id not in ev.stale_unverified(1))
    swept = maintenance._unconfirmed_accounts()
    s.check("housekeeping removes it", swept["accounts_removed"] >= 1 and swept["failed"] == 0, swept)
    s.check("its address is released", uid_of(c_email) is None)
    s.check("its session is dead", C.get("/auth/session").json().get("authenticated") is False)
    s.check("and nothing of it is left to sign in with",
            fetch_one("SELECT count(*) AS n FROM user_credentials WHERE user_id = %s", [c_id])["n"] == 0
            and fetch_one("SELECT count(*) AS n FROM email_verifications WHERE user_id = %s", [c_id])["n"] == 0)
    s.check("confirmed accounts are all still there",
            fetch_one("SELECT count(*) AS n FROM app_users WHERE id = ANY(%s) AND status = 'active'",
                      [[a_id, b_id, owner_id, old.id]])["n"] == 4)
    s.check("running it again finds nothing more of this suite's", c_id not in ev.stale_unverified(1))
    s.check("with 0 the removal is off", ev.stale_unverified(0) == [])
    s.check("it is one of the scheduled housekeeping steps",
            "unconfirmed_accounts" in [name for name, _ in maintenance.STEPS])

    # ------------------------------------------------------------------
    s.section("an invitation proves the address too")
    boss = fx.user("Boss")
    firm = fx.firm("Chambers", owner=boss)
    d_email = fx.external_email("dev")
    register(d_email, "Dev")
    d_id = uid_of(d_email)
    D, _ = sign_in(d_email)
    s.check("an invited person registers, signs in, and is waiting", D.get("/workspaces").status_code == 403)
    other = fx.invitation(firm, fx.external_email("someone-else"))
    r = D.post(f"/invitations/{other['token']}", json={"accept": True})
    s.check("an invitation for another address does nothing for them", r.status_code in (400, 404)
            and D.get("/workspaces").status_code == 403, (r.status_code, r.text[:100]))
    inv = fx.invitation(firm, d_email)
    s.check("the invitation can be read while waiting", D.get(f"/invitations/{inv['token']}").status_code == 200)
    r = D.post(f"/invitations/{inv['token']}", json={"accept": True})
    s.check("accepting the one mailed to their address works", r.status_code == 200 and body(r).get("accepted") is True,
            r.text[:200])
    via = fetch_one("SELECT verified_via FROM email_verifications WHERE user_id = %s AND verified_at IS NOT NULL",
                    [d_id])
    s.check("and confirms the address, recorded as such", (via or {}).get("verified_via") == "invitation", via)
    s.check("the account is no longer waiting", body(D.get("/auth/session")).get("email_verification_required") is False)

    # ------------------------------------------------------------------
    s.section("the code is never written anywhere it could be read back")
    source = (authz_http._BACKEND_DIR / "auth" / "email_verification.py").read_text(encoding="utf-8")
    logged = [line.strip() for line in source.splitlines() if re.search(r"\blog\.\w+\(", line) and "code" in line
              and "type(exc)" not in line]
    s.check("no log line mentions it", logged == [], logged)
    leaked = fetch_all("SELECT event_type FROM audit_events WHERE (target_user_id = ANY(%s) OR actor_id = ANY(%s)) "
                       "AND metadata::text ~ %s", [[a_id, b_id, d_id], [a_id, b_id, d_id], r"\m\d{6}\M"])
    s.check("no audit record carries one", leaked == [], leaked)
    s.check("an error reply never echoes the address", new_email not in A.post(
        "/auth/email/verify", json={"code": "999999"}).text)
    s.check("mail is not needed for any of this to be enforced: with no mail server the code simply waits",
            not get_settings().smtp_host and all(m["status"] == "queued" for m in Fixture.outbox(b_email)))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
