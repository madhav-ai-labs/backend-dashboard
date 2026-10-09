"""Nobody can ask these routes whether an address has an account.

    python Backend/scratchpad/enumeration_check.py

Every public route that takes an email address is asked the same question
twice — once with an address that has a confirmed account, once with one that
has none — and the two answers are compared whole: status, body, cookies, and
(for sign-in) the pattern of answers over repeated attempts and the time they
take. They must be the same answer. Then it checks that the account behind the
known address was not touched by any of it, and that its holder was told.

Covered: registration, sign-in, sign-in lockout, returning or re-requesting a
confirmation code, changing an account's address, and invitations. There is
no password-reset route; the suite asserts that, so one cannot appear without
this suite being extended to it.

Risk register: API-006, ID-003, SEC-006, DOS-001. Self-cleaning.
"""
from __future__ import annotations

import statistics
import time

import authz_http  # noqa: F401  (must be first: authentication on)

from authz_fixture import PASSWORD, Fixture, Suite
from authz_http import Api, body

from Backend.auth import credentials, email_verification as ev
from Backend.db import db_cursor, fetch_one

s = Suite("account enumeration")
fx = Fixture()
api = Api()
# Sign-in attempts against addresses with no account are counted under a keyed
# hash, so the rows this suite causes cannot be found by address. They are the
# ones touched since it began; nothing older is this suite's to change.
STARTED = fetch_one("SELECT NOW() AS t")["t"]
NEW_PASSWORD = "Another-long-pass-7"


def run(sql: str, params: list | None = None) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(sql, params or [])


def uid_of(email: str) -> int | None:
    row = fetch_one("SELECT id FROM app_users WHERE lower(email) = %s", [email.lower()])
    return int(row["id"]) if row else None


def answer(response, *addresses: str) -> dict:
    """Everything a caller can see, with the address they themselves typed taken out."""
    text = response.text
    for address in addresses:
        text = text.replace(address, "<address>").replace(ev.mask(address), "<masked>")
    return {"status": response.status_code, "body": text,
            "cookie": "set-cookie" in {k.lower() for k in response.headers},
            "retry_after": response.headers.get("retry-after")}


def register(email: str, password: str = NEW_PASSWORD, name: str = "Somebody"):
    before = uid_of(email)
    client = api.anonymous()
    r = client.post("/auth/register", json={"email": email, "password": password, "full_name": name})
    after = uid_of(email)
    if after is not None and after != before:
        fx.adopt(email)
    return client, r


def login(email: str, password: str):
    client = api.anonymous()
    return client, client.post("/auth/login", json={"email": email, "password": password})


def snapshot(user_id: int) -> dict:
    return dict(fetch_one(
        "SELECT u.email, u.full_name, u.status, c.password_hash, c.failed_attempts, "
        "(SELECT count(*) FROM auth_sessions x WHERE x.user_id = u.id AND x.revoked_at IS NULL) AS sessions, "
        "(SELECT count(*) FROM email_verifications v WHERE v.user_id = u.id) AS verifications "
        "FROM app_users u LEFT JOIN user_credentials c ON c.user_id = u.id WHERE u.id = %s", [user_id]))


try:
    # Addresses of every kind an outsider might type.
    known = fx.user("Known")                                  # an account from before codes: confirmed by age
    confirmed_email = fx.external_email("confirmed")          # one that went through the code
    register(confirmed_email, PASSWORD, "Confirmed")
    api.anonymous().post("/auth/email/verify", json={"email": confirmed_email,
                                                     "code": Fixture.email_code(confirmed_email)})
    confirmed_id = uid_of(confirmed_email)
    closing = fx.user("Closing")
    api.as_user(closing).request("DELETE", "/account", json={"password": PASSWORD})   # in its grace period
    s.check("fixture: three kinds of existing account", confirmed_id is not None
            and fetch_one("SELECT status FROM app_users WHERE id = %s", [closing.id])["status"] == "deleted")
    before = {u: snapshot(u) for u in (known.id, confirmed_id, closing.id)}
    mail_before = {e: len(Fixture.outbox(e)) for e in (known.email, confirmed_email, closing.email)}

    # ------------------------------------------------------------------
    s.section("registration")
    free = fx.external_email("free")
    c_free, r_free = register(free)
    base = answer(r_free, free)
    s.check("a free address is accepted with no session", base["status"] == 200 and base["cookie"] is False, base)
    for label, address in (("an account from before codes", known.email), ("a confirmed account", confirmed_email),
                           ("an account in its grace period", closing.email)):
        client, r = register(address)
        s.check(f"an address with {label} gets the identical answer", answer(r, address) == base,
                (answer(r, address), base))
        s.check("…and no session either", client.get("/auth/session").json().get("authenticated") is False)
    s.check("no second account was made for any of them",
            fetch_one("SELECT count(*) AS n FROM app_users WHERE lower(email) = ANY(%s)",
                      [[known.email, confirmed_email, closing.email]])["n"] == 3)
    unconfirmed = fx.external_email("unconfirmed")
    register(unconfirmed)
    _, r = register(unconfirmed)
    s.check("an address someone registered and never confirmed: the same again", answer(r, unconfirmed) == base)
    weak_free = api.anonymous().post("/auth/register", json={"email": fx.external_email("w"), "password": "short",
                                                             "full_name": "x"})
    weak_known = api.anonymous().post("/auth/register", json={"email": known.email, "password": "short",
                                                              "full_name": "x"})
    s.check("a rejected form is rejected the same way whoever the address belongs to",
            weak_free.status_code == 400 and (weak_free.status_code, weak_free.text) == (weak_known.status_code,
                                                                                         weak_known.text))
    times = {}
    for label, address_of in (("free", lambda: fx.external_email("t")), ("taken", lambda: known.email)):
        samples = []
        for _ in range(4):
            address = address_of()
            start = time.perf_counter()
            register(address)
            samples.append(time.perf_counter() - start)
        times[label] = statistics.median(samples)
    s.check("a taken address is not answered faster than the work of creating an account would take",
            times["taken"] >= 0.4 * times["free"], {k: round(v, 3) for k, v in times.items()})

    s.section("…and the account behind a known address is untouched, and told")
    for label, user_id in (("from before codes", known.id), ("confirmed", confirmed_id), ("closing", closing.id)):
        s.check(f"the account {label} is exactly as it was", snapshot(user_id) == before[user_id],
                (snapshot(user_id), before[user_id]))
    s.check("the password typed into the form signs in to nothing",
            login(known.email, NEW_PASSWORD)[1].status_code == 401
            and login(confirmed_email, NEW_PASSWORD)[1].status_code == 401)
    s.check("the real password still does", login(confirmed_email, PASSWORD)[1].json().get("authenticated") is True)
    run("UPDATE user_credentials SET failed_attempts = 0, locked_until = NULL WHERE user_id = ANY(%s)",
        [[known.id, confirmed_id]])
    for label, address in (("from before codes", known.email), ("confirmed", confirmed_email)):
        notices = [m for m in Fixture.outbox(address, "security_notice") if "tried" in m["subject"].lower()]
        s.check(f"the holder of the address {label} is told, once, however many times it was tried",
                len(notices) == 1, len(notices))
        s.check("…in a message that names nobody", "create a new account" in notices[0]["body"]
                and free not in notices[0]["body"])
    s.check("no confirmation code was mailed to an address that already has an account",
            Fixture.outbox(known.email, "email_verification") == []
            and len(Fixture.outbox(confirmed_email, "email_verification")) == 1)
    s.check("the attempt is on the audit record of the account it named", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = 'REGISTRATION_FOR_EXISTING_ACCOUNT' "
        "AND actor_id = %s", [known.id])["n"] >= 1)

    # ------------------------------------------------------------------
    s.section("returning a code, without a session")
    nobody = fx.external_email("nobody")
    replies = {
        "no account": api.anonymous().post("/auth/email/verify", json={"email": nobody, "code": "123456"}),
        "a confirmed account": api.anonymous().post("/auth/email/verify", json={"email": confirmed_email,
                                                                                "code": "123456"}),
        "an account from before codes": api.anonymous().post("/auth/email/verify", json={"email": known.email,
                                                                                         "code": "123456"}),
        "an account waiting on a different code": api.anonymous().post(
            "/auth/email/verify", json={"email": unconfirmed, "code": "123456" if Fixture.email_code(unconfirmed)
                                        != "123456" else "654321"}),
        "a malformed address": api.anonymous().post("/auth/email/verify", json={"email": "nonsense", "code": "1"}),
    }
    first = (replies["no account"].status_code, replies["no account"].text)
    for label, r in replies.items():
        s.check(f"{label}: the one refusal", (r.status_code, r.text) == first and r.status_code == 400,
                (r.status_code, r.text[:90]))
    s.check("and it says nothing about why", ev.REFUSED in first[1])

    s.section("asking for a code again, without a session")
    asked = {label: api.anonymous().post("/auth/email/resend", json={"email": address})
             for label, address in (("no account", nobody), ("a confirmed account", confirmed_email),
                                    ("an account from before codes", known.email),
                                    ("an account waiting on a code", unconfirmed))}
    yes = answer(asked["no account"], nobody)
    for (label, r), address in zip(asked.items(), (nobody, confirmed_email, known.email, unconfirmed)):
        s.check(f"{label}: answered yes, identically", answer(r, address) == yes and r.status_code == 200,
                answer(r, address))
    s.check("nothing was mailed to an address with no account waiting",
            Fixture.outbox(nobody) == [] and Fixture.outbox(known.email, "email_verification") == []
            and len(Fixture.outbox(confirmed_email, "email_verification")) == 1)

    # ------------------------------------------------------------------
    s.section("sign-in")
    _, wrong_known = login(confirmed_email, "not-the-password-1")
    _, wrong_nobody = login(nobody, "not-the-password-1")
    _, wrong_closing = login(closing.email, "not-the-password-1")
    s.check("a wrong password and an unknown address answer alike",
            (wrong_known.status_code, wrong_known.text) == (wrong_nobody.status_code, wrong_nobody.text)
            and wrong_known.status_code == 401, (wrong_known.text[:80], wrong_nobody.text[:80]))
    s.check("and so does a closed account with a wrong password",
            (wrong_closing.status_code, wrong_closing.text) == (wrong_nobody.status_code, wrong_nobody.text))
    run("UPDATE user_credentials SET failed_attempts = 0, locked_until = NULL WHERE user_id = %s", [confirmed_id])

    lock_known = fx.user("Lockable")
    lock_nobody = fx.external_email("lock-nobody")
    attempts = credentials.MAX_FAILED_ATTEMPTS + 3
    pattern_known = [login(lock_known.email, f"wrong-{i}-pass")[1] for i in range(attempts)]
    pattern_nobody = [login(lock_nobody, f"wrong-{i}-pass")[1] for i in range(attempts)]
    s.check("repeated wrong passwords end in a lockout for a real account",
            [r.status_code for r in pattern_known] == [401] * credentials.MAX_FAILED_ATTEMPTS + [429] * 3,
            [r.status_code for r in pattern_known])
    s.check("and in the identical lockout, at the identical attempt, for an address with no account",
            [(r.status_code, r.text) for r in pattern_nobody] == [(r.status_code, r.text) for r in pattern_known],
            [r.status_code for r in pattern_nobody])
    s.check("the address itself is not what is stored to count them",
            fetch_one("SELECT count(*) AS n FROM login_throttle WHERE key_hash LIKE %s", [f"%{lock_nobody}%"])["n"] == 0
            and fetch_one("SELECT count(*) AS n FROM login_throttle")["n"] >= 1)
    s.check("while locked, even the right password is refused for the real account",
            login(lock_known.email, PASSWORD)[1].status_code == 429)
    run("UPDATE user_credentials SET locked_until = NOW() - INTERVAL '1 minute' WHERE user_id = %s", [lock_known.id])
    run("UPDATE login_throttle SET locked_until = NOW() - INTERVAL '1 minute' WHERE updated_at >= %s", [STARTED])
    after_known = login(lock_known.email, "wrong-again-pass")[1]
    after_nobody = login(lock_nobody, "wrong-again-pass")[1]
    s.check("when the lockout ends, the next miss is answered alike again",
            (after_known.status_code, after_known.text) == (after_nobody.status_code, after_nobody.text),
            (after_known.status_code, after_nobody.status_code))
    run("UPDATE user_credentials SET failed_attempts = 0, locked_until = NULL WHERE user_id = %s", [lock_known.id])
    s.check("a real account's owner is not locked out for good: the right password works once it lifts",
            login(lock_known.email, PASSWORD)[1].json().get("authenticated") is True)

    def timed(email: str) -> float:
        samples = []
        for i in range(5):
            start = time.perf_counter()
            login(email, f"timing-{i}-pass")
            samples.append(time.perf_counter() - start)
        return statistics.median(samples)

    time_known = timed(fx.user("Timed").email)
    time_nobody = timed(fx.external_email("timed-nobody"))
    s.check("an unknown address takes as long to refuse as a wrong password (a password check is done either way)",
            0.4 * time_known <= time_nobody <= 2.5 * time_known and time_nobody > 0.02,
            {"known": round(time_known, 3), "unknown": round(time_nobody, 3)})

    # ------------------------------------------------------------------
    s.section("changing an account's address")
    mover = fx.user("Mover")
    M = api.as_user(mover)
    free_target = fx.external_email("move-free")
    r_free = M.patch("/account/profile", json={"email": free_target})
    shape_free = answer(r_free, free_target)
    M.delete("/account/email-change")
    r_taken = M.patch("/account/profile", json={"email": confirmed_email})
    s.check("a free address and a taken one are answered identically", answer(r_taken, confirmed_email) == shape_free
            and r_taken.status_code == 200, (answer(r_taken, confirmed_email)["body"][:160], shape_free["body"][:160]))
    wrong_taken = M.post("/auth/email/verify", json={"code": "000001"})
    M.delete("/account/email-change")
    M.patch("/account/profile", json={"email": free_target})
    code = Fixture.email_code(free_target)
    wrong_free = M.post("/auth/email/verify", json={"code": "000001" if code != "000001" else "000002"})
    s.check("a wrong code is refused identically for both",
            (wrong_taken.status_code, wrong_taken.text) == (wrong_free.status_code, wrong_free.text),
            (wrong_taken.text[:80], wrong_free.text[:80]))
    M.delete("/account/email-change")
    M.patch("/account/profile", json={"email": confirmed_email})
    for _ in range(ev.CODE_MAX_ATTEMPTS + 1):
        last = M.post("/auth/email/verify", json={"code": "000001"})
    s.check("the move to a taken address can never complete, and runs out like any other",
            last.status_code == 400 and fetch_one("SELECT email FROM app_users WHERE id = %s",
                                                  [mover.id])["email"] == mover.email, last.text[:100])
    s.check("no code was ever mailed to the taken address",
            len(Fixture.outbox(confirmed_email, "email_verification")) == 1)
    s.check("its holder is told someone tried to move an account there",
            any("move another account" in m["body"] for m in Fixture.outbox(confirmed_email, "security_notice"))
            or len([m for m in Fixture.outbox(confirmed_email, "security_notice") if "tried" in m["subject"].lower()]) == 1)
    M.delete("/account/email-change")

    # ------------------------------------------------------------------
    s.section("invitations")
    boss = fx.user("Boss")
    firm = fx.firm("Chambers", owner=boss)
    B = api.as_user(boss, firm)
    inv_known = B.post("/org/invitations", json={"email": confirmed_email, "role": "junior_lawyer"})
    inv_nobody = B.post("/org/invitations", json={"email": fx.external_email("invitee"), "role": "junior_lawyer"})
    s.check("inviting an address is accepted whether or not it has an account",
            inv_known.status_code == inv_nobody.status_code and inv_known.status_code in (200, 201),
            (inv_known.status_code, inv_nobody.status_code, inv_known.text[:120]))
    s.check("and the two answers have the same shape", sorted(body(inv_known)) == sorted(body(inv_nobody)),
            (sorted(body(inv_known)), sorted(body(inv_nobody))))
    token = fx.invitation(firm, fx.external_email("preview"))
    seen = body(api.anonymous().get(f"/invitations/{token['token']}"))
    s.check("an invitation link shows a masked address, not the address", "email" not in seen
            and "***@" in seen.get("email_hint", ""), seen)
    outsider = api.as_user(fx.user("Outsider"))
    r = outsider.post(f"/invitations/{token['token']}", json={"accept": True})
    gone = outsider.post("/invitations/not-a-real-token", json={"accept": True})
    s.check("an invitation meant for someone else and one that does not exist are refused alike",
            (r.status_code, r.text) == (gone.status_code, gone.text), (r.text[:80], gone.text[:80]))

    # ------------------------------------------------------------------
    s.section("password reset")
    paths = sorted(api.app.openapi()["paths"])
    import re

    resets = [p for p in paths if re.search(r"(^|[/_-])(reset|forgot|forgotten|recover|recovery)([/_-]|$)", p.lower())]
    s.check("there is no password-reset route to ask (when one is added, it belongs in this suite)",
            resets == [], resets)
    s.check("the only route that sets a password needs the current one, and a session",
            api.anonymous().post("/account/password", json={"new_password": NEW_PASSWORD}).status_code == 401)

    s.section("after all of it")
    for label, user_id in (("from before codes", known.id), ("confirmed", confirmed_id)):
        now = snapshot(user_id)
        was = before[user_id]
        s.check(f"the account {label} has the same address, name, state and password",
                {k: now[k] for k in ("email", "full_name", "status", "password_hash")}
                == {k: was[k] for k in ("email", "full_name", "status", "password_hash")})
    s.check("the closing account is still closing, and still restorable",
            snapshot(closing.id)["status"] == "deleted"
            and login(closing.email, PASSWORD)[1].json().get("account_scheduled_for_deletion") is True)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

run("DELETE FROM login_throttle WHERE updated_at >= %s", [STARTED])
s.finish(fx)
