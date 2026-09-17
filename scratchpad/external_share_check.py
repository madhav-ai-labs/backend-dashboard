"""External sharing: one resource, one verified identity, one trial window.

    python Backend/scratchpad/external_share_check.py

Identity (verified / unverified / wrong recipient / repeated trial), scope and
cross-organization isolation, every verb, expiry (before / at / after /
shortened / extended / beyond the maximum), revocation, token and id
manipulation, leakage into internal routes, error uniformity and the audit
lifecycle — through the real HTTP stack. Platform share settings are restored
afterwards. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import re
from datetime import timedelta

from authz_fixture import Fixture, Suite
from authz_http import Api

from Backend.authz import clock, engine
from Backend.authz.principal import external_principal
from Backend.db import db_cursor, execute, fetch_all, fetch_one
from Backend.sharing import service as sharing

s = Suite("external sharing")
fx = Fixture()
api = Api()
original_settings = sharing.share_limits()


def st(r) -> int:
    return r.status_code


def code_for(email: str) -> str:
    rows = fx.outbox(email, "external_verification")
    return re.search(r"code is (\d{6})", rows[-1]["body"]).group(1)


def token_of(share: dict) -> str:
    return share["link"].rsplit("/", 1)[1]


def events(share_uid: str) -> list[str]:
    return [r["event_type"] for r in fetch_all(
        "SELECT event_type FROM audit_events WHERE metadata->>'share_uid' = %s ORDER BY id", [share_uid])]


def verified_client(share: dict, email: str):
    """A recipient's browser: open the link, get a code, confirm it."""
    client = api.anonymous()
    token = token_of(share)
    client.post("/external/verify/start", json={"token": token})
    r = client.post("/external/verify/confirm", json={"token": token, "code": code_for(email)})
    return client, r


try:
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    dave = fx.user("Dave")
    erin = fx.user("Erin")
    pat = fx.user("Pat")
    staff = fx.user("Staff")
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, dave, "partner")
    fx.platform_staff(staff, "admin")
    m1 = fx.matter(firm_a, alice, "Shared matter")
    fx.assign(firm_a, m1, bob, "drafter")
    fx.assign(firm_a, m1, dave, "co_counsel")
    fx.wall(firm_a, matter=m1, members=[dave])
    art = fx.artifact(firm_a, alice, matter=m1, classification="client_shareable",
                      content="<h2>Grounds</h2><p>The applicant is <strong>innocent</strong>.</p>")
    art_internal = fx.artifact(firm_a, alice, matter=m1)
    art_second = fx.artifact(firm_a, alice, matter=m1, classification="client_shareable")
    PDF = b"%PDF-1.4 shared file " + fx.run.encode()
    doc = fx.document(firm_a, alice, matter=m1, classification="client_shareable", file_bytes=PDF)
    art_personal = fx.artifact(pat.personal_id, pat, classification="client_shareable")
    r1, r2, r3 = fx.external_email("client"), fx.external_email("other"), fx.external_email("third")
    A, B, D, E = (api.as_user(alice, firm_a), api.as_user(bob, firm_a), api.as_user(dave, firm_a),
                  api.as_user(erin, firm_b))
    STAFF = api.as_user(staff)
    anon = api.anonymous()

    # ------------------------------------------------------------ creating
    s.section("creating a share")
    r = A.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": r1,
                                "verbs": ["view", "comment"], "message": "For your review"})
    share = r.json()
    s.check("the owner shares a draft: a link, the platform's default duration",
            st(r) == 201 and "/shared/" in share["link"] and share["verbs"] == ["comment", "view"])
    row = fetch_one("SELECT token_hash, expires_at, created_at, duration_days FROM resource_shares "
                    "WHERE share_uid::text = %s", [share["uid"]])
    s.check("only a hash of the token is stored", token_of(share) not in row["token_hash"]
            and len(token_of(share)) >= 40)
    s.check("…and it lasts 7 days", abs((row["expires_at"] - row["created_at"]) - timedelta(days=7))
            < timedelta(seconds=5))
    s.check("the recipient's invitation is queued to that address only",
            len(fx.outbox(r1, "external_share")) == 1 and token_of(share) in fx.outbox(r1)[0]["body"])
    s.check("an internal-classified draft cannot be shared",
            st(A.post("/shares", json={"resource_type": "artifact", "resource_uid": art_internal.uid,
                                       "email": r2})) == 422)
    s.check("a junior without the share verb cannot share (403: he can see it)",
            st(B.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": r2})) == 403)
    s.check("a walled partner cannot share it (404)",
            st(D.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": r2})) == 404)
    s.check("another firm cannot share it (404)",
            st(E.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": r2})) == 404)
    s.check("a member cannot be 'shared with' — assign them instead",
            st(A.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid,
                                       "email": bob.email})) == 422)
    s.check("only view / comment / download can be shared",
            st(A.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": r2,
                                       "verbs": ["view", "edit"]})) == 422)
    s.check("a share must include view",
            st(A.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": r2,
                                       "verbs": ["comment"]})) == 422)
    s.check("a matter or research session is never shareable",
            st(A.post("/shares", json={"resource_type": "session", "resource_uid": art.uid, "email": r2})) == 422)
    fx.policy(firm_a, external_sharing_enabled=False)
    s.check("with external sharing turned off, nobody shares",
            st(api.as_user(alice, firm_a).post("/shares", json={"resource_type": "artifact",
                                                                "resource_uid": art.uid, "email": r2})) == 403)
    fx.policy(firm_a, external_sharing_enabled=True)
    doc_share = A.post("/shares", json={"resource_type": "document", "resource_uid": doc.uid, "email": r1,
                                        "verbs": ["view", "download"]}).json()
    s.check("a document can be shared with download", doc_share.get("verbs") == ["download", "view"], doc_share)
    other_share = A.post("/shares", json={"resource_type": "artifact", "resource_uid": art_second.uid,
                                          "email": r2}).json()

    # ------------------------------------------------------------ opening and verifying
    s.section("opening a link and proving the address")
    token = token_of(share)
    opened = anon.post("/external/open", json={"token": token}).json()
    s.check("opening says only 'verify', with a masked address",
            opened["state"] == "verify" and r1 not in str(opened) and opened["email_hint"].endswith(r1.split("@")[1]))
    bogus = anon.post("/external/open", json={"token": token + "x"})
    s.check("a manipulated token is 404", st(bogus) == 404)
    s.check("the shared item is not reachable before verification",
            st(anon.get(f"/external/shares/{share['uid']}")) == 401)
    started = anon.post("/external/verify/start", json={"token": token})
    s.check("a code is sent — to the share's recipient, whoever asked",
            st(started) == 200 and len(fx.outbox(r1, "external_verification")) == 1
            and not fx.outbox(r2, "external_verification"))
    s.check("a wrong code is refused", st(anon.post("/external/verify/confirm",
                                                     json={"token": token, "code": "000000"})) == 400)
    s.check("…and audited", "EXTERNAL_VERIFICATION_FAILED" in events(share["uid"]))
    for _ in range(4):
        anon.post("/external/verify/confirm", json={"token": token, "code": "000001"})
    s.check("after five wrong attempts the code is dead, even the right one",
            st(anon.post("/external/verify/confirm", json={"token": token, "code": code_for(r1)})) == 400)
    s.check("no identity was verified by failures", fetch_one(
        "SELECT verified_at FROM external_identities WHERE email_normalized = %s", [r1])["verified_at"] is None)
    unverified = fetch_one("SELECT id FROM external_identities WHERE email_normalized = %s", [r1])["id"]
    s.check("an unverified identity is refused by the engine itself",
            engine.authorize(external_principal(unverified, None), "artifact.view",
                             __import__("Backend.authz.resources", fromlist=["x"]).artifact(art.uid)).reason
            == "IDENTITY_UNVERIFIED")
    R1, confirmed = verified_client(share, r1)
    s.check("the right code verifies and starts the trial", st(confirmed) == 200
            and confirmed.json()["share_uid"] == share["uid"])
    cookie = next(c for c in R1.cookies.jar if c.name == "madhav_external")
    s.check("the recipient's cookie is scoped to /external and httpOnly",
            cookie.path == "/external" and cookie.has_nonstandard_attr("HttpOnly"))
    ident = fetch_one("SELECT trial_started_at, trial_ends_at FROM external_identities WHERE email_normalized = %s",
                      [r1])
    s.check("one trial window, 7 days", abs((ident["trial_ends_at"] - ident["trial_started_at"]) - timedelta(days=7))
            < timedelta(seconds=5))
    s.check("opening again now says 'ready'", R1.post("/external/open", json={"token": token}).json()["state"] == "ready")

    # ------------------------------------------------------------ what the recipient gets
    s.section("what the recipient can do")
    view = R1.get(f"/external/shares/{share['uid']}")
    v = view.json()
    s.check("the shared draft, as Markdown (no markup)", st(view) == 200 and "**innocent**" in v["resource"]["content"]
            and "<" not in v["resource"]["content"], v["resource"]["content"][:80])
    s.check("exactly its verbs", v["verbs"] == ["view", "comment"])
    s.check("nothing about the workspace around it",
            not any(k in view.text for k in ("matter", "organization_id", m1.uid, firm_a.uid, "classification")))
    s.check("comments work", st(R1.post(f"/external/shares/{share['uid']}/comments", json={"body": "Looks right."}))
            == 201)
    s.check("the sharer sees the comment", any(c["body"] == "Looks right." for c in
                                                A.get(f"/shares/{share['uid']}/comments").json()["results"]))
    s.check("a recipient cannot download without the download verb",
            st(R1.get(f"/external/shares/{share['uid']}/file?download=true")) == 403)
    s.check("a draft has no inline file", st(R1.get(f"/external/shares/{share['uid']}/file")) == 404)
    f = R1.get(f"/external/shares/{doc_share['uid']}/file?download=true")
    s.check("the document shared with download downloads, byte for byte",
            st(f) == 200 and f.content == PDF and f.headers["content-disposition"].startswith("attachment"))
    s.check("…and inline", R1.get(f"/external/shares/{doc_share['uid']}/file").content == PDF)
    s.check("…and comment is not granted there",
            st(R1.post(f"/external/shares/{doc_share['uid']}/comments", json={"body": "x"})) == 403)
    s.check("another recipient's share is 404 for this identity",
            st(R1.get(f"/external/shares/{other_share['uid']}")) == 404)
    s.check("a guessed share id is 404", st(R1.get("/external/shares/00000000-0000-4000-8000-000000000000")) == 404)

    s.section("the recipient never reaches the workspace")
    ext_only = api.anonymous()
    ext_only.cookies.set("madhav_external", cookie.value)
    s.check("the external cookie opens no internal route", all(st(ext_only.get(p)) == 401 for p in (
        "/workspaces", f"/artifacts/{art.uid}", "/contexts", "/search/suggest?q=a", f"/documents/{doc.uid}",
        "/notifications", "/shares")))
    s.check("…nor can it extend anything", st(ext_only.post(f"/platform/shares/{share['uid']}/extend",
                                                             json={"days": 5, "reason": "please"})) == 401)
    s.check("a member's session opens no external share", st(A.get(f"/external/shares/{share['uid']}")) == 401)
    principal = external_principal(fetch_one("SELECT id FROM external_identities WHERE email_normalized = %s",
                                             [r1])["id"], None)
    from Backend.authz import resources as res

    s.check("the engine gives the recipient nothing but the shared item",
            not engine.authorize(principal, "matter.view", m1).allowed
            and not engine.authorize(principal, "artifact.view", res.artifact(art_internal.uid)).allowed
            and not engine.authorize(principal, "artifact.edit", res.artifact(art.uid)).allowed
            and engine.scope_sql(principal, "artifact", "view", "a")[0] == "FALSE")

    # ------------------------------------------------------------ wrong recipient / repeat trial
    s.section("wrong recipient and one trial per identity")
    R2 = api.anonymous()
    R2.post("/external/verify/start", json={"token": token})
    s.check("someone else holding the link gets no code (it goes to the recipient)",
            not fx.outbox(r2, "external_verification"))
    s.check("…and cannot confirm", st(R2.post("/external/verify/confirm", json={"token": token, "code": "123456"}))
            == 400)
    upper = r1.replace("client", "CLIENT")
    s.check("the same address in other letters is the same identity",
            fetch_one("SELECT count(*) AS n FROM external_identities WHERE email_normalized = %s", [r1])["n"] == 1
            and A.post("/shares", json={"resource_type": "artifact", "resource_uid": art_second.uid,
                                        "email": upper}).json().get("recipient_email") == r1)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE external_identities SET trial_ends_at = NOW() - INTERVAL '1 minute' "
                    "WHERE email_normalized = %s", [r1])
    s.check("when the trial is over the recipient's session ends", st(R1.get(f"/external/shares/{share['uid']}")) == 401)
    s.check("a new share to the same person is refused (no second trial)",
            st(A.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid, "email": upper})) == 409)
    s.check("…and that refusal is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = 'EXTERNAL_ELIGIBILITY_FAILED'",
        [firm_a.id])["n"] >= 1)
    s.check("the old link now answers like any dead link",
            anon.post("/external/open", json={"token": token}).content ==
            anon.post("/external/open", json={"token": "x" * 43}).content)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE external_identities SET trial_ends_at = trial_started_at + INTERVAL '7 days' "
                    "WHERE email_normalized = %s", [r1])

    # ------------------------------------------------------------ expiry
    s.section("expiry")
    R1, _ = verified_client(share, r1)
    s.check("before expiry: open", st(R1.get(f"/external/shares/{share['uid']}")) == 200)
    execute("UPDATE resource_shares SET expires_at = %s WHERE share_uid::text = %s", [clock.now(), share["uid"]])
    s.check("exactly at expiry: closed", st(R1.get(f"/external/shares/{share['uid']}")) == 404)
    execute("UPDATE resource_shares SET expires_at = NOW() - INTERVAL '1 hour' WHERE share_uid::text = %s",
            [share["uid"]])
    after = R1.get(f"/external/shares/{share['uid']}")
    s.check("after expiry: closed — with no cleanup job involved", st(after) == 404)
    s.check("…denied as expired in the audit stream", "EXTERNAL_DENIED_EXPIRED" in events(share["uid"]))
    s.check("an expired share looks exactly like a missing one",
            after.content == R1.get("/external/shares/00000000-0000-4000-8000-000000000000").content)
    execute("UPDATE resource_shares SET expires_at = NOW() + INTERVAL '5 days' WHERE share_uid::text = %s",
            [share["uid"]])

    s.section("shortening and extending")
    soon = (clock.now() + timedelta(hours=1)).isoformat()
    s.check("the sharer shortens a share", st(A.post(f"/shares/{share['uid']}/reduce", json={"expires_at": soon})) == 200)
    s.check("…which is audited with the before and after",
            fetch_one("SELECT previous_state, new_state FROM audit_events WHERE event_type = 'SHARE_DURATION_REDUCED' "
                      "AND metadata->>'share_uid' = %s", [share["uid"]])["previous_state"] is not None)
    later = (clock.now() + timedelta(days=20)).isoformat()
    s.check("the sharer can never lengthen one", st(A.post(f"/shares/{share['uid']}/reduce",
                                                           json={"expires_at": later})) == 422)
    s.check("…nor can a firm owner through the platform route",
            st(A.post(f"/platform/shares/{share['uid']}/extend", json={"days": 3, "reason": "client asked"})) == 403)
    s.check("a junior cannot shorten someone else's share (not his to manage)",
            st(B.post(f"/shares/{share['uid']}/reduce", json={"expires_at": soon})) == 404)
    s.check("another firm cannot touch it", st(E.post(f"/shares/{share['uid']}/revoke", json={})) == 404
            and st(E.get("/shares", params={"resource_type": "artifact", "resource_uid": art.uid})) == 404)
    ext = STAFF.post(f"/platform/shares/{share['uid']}/extend", json={"days": 3, "reason": "client travelling"})
    s.check("platform staff extends it", st(ext) == 200, ext.text[:200])
    row = fetch_one("SELECT created_at, expires_at FROM resource_shares WHERE share_uid::text = %s", [share["uid"]])
    s.check("…by the days asked", row["expires_at"] > clock.now() + timedelta(days=3))
    ext = STAFF.post(f"/platform/shares/{share['uid']}/extend", json={"days": 90, "reason": "a long matter"})
    row = fetch_one("SELECT s.created_at, s.expires_at, i.trial_started_at, i.trial_ends_at FROM resource_shares s "
                    "JOIN external_identities i ON i.id = s.external_identity_id WHERE s.share_uid::text = %s",
                    [share["uid"]])
    s.check("never beyond the platform maximum (30 days from creation)",
            st(ext) == 200 and row["expires_at"] <= row["created_at"] + timedelta(days=30, seconds=1))
    s.check("the trial window is capped the same way",
            row["trial_ends_at"] <= row["trial_started_at"] + timedelta(days=30, seconds=1))
    s.check("once at the maximum, a further extension is refused",
            st(STAFF.post(f"/platform/shares/{share['uid']}/extend", json={"days": 1, "reason": "more"})) == 409)
    s.check("extensions are audited in the firm and as a platform override",
            "SHARE_DURATION_EXTENDED" in events(share["uid"]) and "ADMIN_OVERRIDE" in events(share["uid"]))
    s.check("platform settings cannot exceed their hard limits",
            st(STAFF.patch("/platform/share-settings", json={"max_days": 400})) == 422
            and st(STAFF.patch("/platform/share-settings", json={"default_days": 45})) == 422)
    s.check("a firm owner cannot change them", st(A.patch("/platform/share-settings", json={"default_days": 3})) == 403)
    s.check("platform admin changes the default", st(STAFF.patch("/platform/share-settings",
                                                                 json={"default_days": 3, "reason": "check"})) == 200)
    third = A.post("/shares", json={"resource_type": "artifact", "resource_uid": art_second.uid, "email": r3}).json()
    row = fetch_one("SELECT created_at, expires_at FROM resource_shares WHERE share_uid::text = %s", [third["uid"]])
    s.check("…and new shares follow it", abs((row["expires_at"] - row["created_at"]) - timedelta(days=3))
            < timedelta(seconds=5))

    # ------------------------------------------------------------ revocation and later changes
    s.section("revocation, reclassification, policy")
    R1, _ = verified_client(share, r1)
    s.check("still open before revocation", st(R1.get(f"/external/shares/{share['uid']}")) == 200)
    s.check("the sharer revokes", A.post(f"/shares/{share['uid']}/revoke", json={"reason": "done"}).json()["status"]
            == "revoked")
    s.check("revocation is immediate (and beats the unexpired date)",
            st(R1.get(f"/external/shares/{share['uid']}")) == 404)
    s.check("…audited both ways", {"SHARE_REVOKED", "EXTERNAL_DENIED_REVOKED"} <= set(events(share["uid"])))
    s.check("the link is dead too", st(anon.post("/external/open", json={"token": token})) == 404)
    dead = STAFF.post(f"/platform/shares/{share['uid']}/extend", json={"days": 1, "reason": "cannot"})
    s.check("a revoked share cannot be extended", st(dead) == 409, (st(dead), dead.text[:120]))
    s.check("the recipient's other share still works", st(R1.get(f"/external/shares/{doc_share['uid']}")) == 200)
    A.patch(f"/documents/{doc.uid}", json={"classification": "internal"})
    s.check("reclassifying the document above the sharing ceiling closes it",
            st(R1.get(f"/external/shares/{doc_share['uid']}")) == 404)
    A.patch(f"/documents/{doc.uid}", json={"classification": "client_shareable"})
    s.check("…and lowering it again reopens it", st(R1.get(f"/external/shares/{doc_share['uid']}")) == 200)
    fx.policy(firm_a, external_sharing_enabled=False)
    s.check("turning external sharing off closes every live share",
            st(R1.get(f"/external/shares/{doc_share['uid']}")) == 404)
    fx.policy(firm_a, external_sharing_enabled=True)
    fx.wall(firm_a, resource=doc, members=[alice])
    s.check("a wall against the sharer does not close the recipient's access by itself (the share is the grant)",
            st(R1.get(f"/external/shares/{doc_share['uid']}")) == 200)
    s.check("…and share review stays with whoever holds share.manage (the owner, walled or not)",
            st(api.as_user(alice, firm_a).get("/shares")) == 200 and
            doc_share["uid"] in {x["uid"] for x in api.as_user(alice, firm_a).get("/shares").json()["results"]})
    R1.post("/external/logout")
    s.check("signing out ends the recipient's session", st(R1.get(f"/external/shares/{doc_share['uid']}")) == 401)

    # ------------------------------------------------------------ rate limit
    s.section("rate limit")
    R3 = api.anonymous()
    codes = [st(R3.post("/external/verify/start", json={"token": token_of(third)})) for _ in range(6)]
    s.check("at most five codes an hour per identity", codes[:5] == [200] * 5 and codes[5] == 429, codes)

    # ------------------------------------------------------------ Personal
    s.section("a Personal workspace shares the same way")
    PAT = api.as_user(pat)
    ps = PAT.post("/shares", json={"resource_type": "artifact", "resource_uid": art_personal.uid,
                                   "email": fx.external_email("friend")})
    s.check("the Personal owner shares", st(ps) == 201)
    friend = ps.json()["recipient_email"]
    RP, _ = verified_client(ps.json(), friend)
    got = RP.get(f"/external/shares/{ps.json()['uid']}").json()
    s.check("the recipient sees it came from a personal workspace, nothing more",
            got["from"] == "a personal workspace" and pat.personal_uid not in str(got))

    # ------------------------------------------------------------ audit lifecycle
    s.section("audit lifecycle")
    lifecycle = set(events(doc_share["uid"])) | set(events(share["uid"]))
    expected = {"SHARE_CREATED", "SHARE_INVITED", "EXTERNAL_VERIFICATION_STARTED", "EXTERNAL_VERIFICATION_FAILED",
                "EXTERNAL_VERIFIED", "EXTERNAL_TRIAL_STARTED", "EXTERNAL_ACCESS_GRANTED", "EXTERNAL_ELIGIBILITY_CHECKED",
                "EXTERNAL_VIEWED", "EXTERNAL_COMMENTED", "EXTERNAL_DOWNLOADED", "EXTERNAL_FILE_VIEWED",
                "EXTERNAL_DENIED_EXPIRED", "SHARE_DURATION_REDUCED", "SHARE_DURATION_EXTENDED", "ADMIN_OVERRIDE",
                "SHARE_REVOKED", "EXTERNAL_DENIED_REVOKED", "EXTERNAL_ACCESS_DENIED"}
    s.check("every step of the lifecycle is on record", expected <= lifecycle, sorted(expected - lifecycle))
    s.check("recipient events are attributed to the external identity, not a member",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE metadata->>'share_uid' = %s "
                      "AND event_type = 'EXTERNAL_VIEWED' AND actor_id IS NULL AND actor_type = 'external'",
                      [share["uid"]])["n"] >= 1)
    s.check("platform settings changes are on record", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = 'PLATFORM_SETTINGS_CHANGED' AND actor_id = %s",
        [staff.id])["n"] >= 1)
    from Backend.orchestration import audit as audit_stream

    s.check("the firm's audit chain still verifies", audit_stream.verify_chain(firm_a.id).get("ok") is True)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    with db_cursor(commit=True) as cur:
        for key, value in (("external_share.default_days", original_settings["default_days"]),
                           ("external_share.max_days", original_settings["max_days"]),
                           ("external_share.allowed_resource_types", original_settings["allowed_resource_types"])):
            from Backend.db import as_jsonb

            cur.execute("UPDATE platform_settings SET value = %s, updated_by = NULL WHERE key = %s",
                        [as_jsonb(value), key])

s.finish(fx)
