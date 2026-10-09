"""Deleting an account removes the person — and says exactly what it will do first.

    python Backend/scratchpad/account_deletion_check.py

Closing an account used to set one flag. This suite plants a marker in every
place a person's own data can sit, deletes the account, and then looks for the
marker everywhere: it must be gone from the Personal workspace, the profile,
the sign-in records and every record that named them — and the firm's own
work, which is not theirs to destroy, must be exactly as it was.

It also covers the edges: what refuses a deletion and why, that the account is
closed at once but nothing is removed before its date, that signing in during
the grace period restores exactly what was scheduled, that a removal
interrupted half way resumes, and that a legal hold makes it wait.

Risk register: DP-008, DP-009, DP-020, POLICY-005, EX-003, EX-011, ID-003, ID-005, ID-012, ID-015.
Self-cleaning.
"""
from __future__ import annotations

import io
import secrets
import uuid
from pathlib import Path

import authz_http  # noqa: F401  (must be first: authentication on)

import pyotp
from authz_fixture import PASSWORD, Fixture, Org, Suite
from authz_http import Api, body

from Backend.account import deletion as account_deletion
from Backend.auth import challenge
from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one
from Backend.orchestration import audit as audit_stream, maintenance
from Backend.retention import holds

s = Suite("account deletion")
fx = Fixture()
api = Api()
SECRET = f"zx{secrets.token_hex(5)}"          # what is the person's own
FIRM_SECRET = f"fm{secrets.token_hex(5)}"     # what is the firm's


def run(sql: str, params: list | None = None) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(sql, params or [])


def count(sql: str, params: list | None = None) -> int:
    return int(fetch_one(sql, params or [])["n"])


def tiny_png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 23, 75)).save(buf, format="PNG")
    return buf.getvalue()


def _scoped_tables(column: str) -> list[str]:
    return [r["t"] for r in fetch_all(
        "SELECT c.relname AS t FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = %s AND NOT a.attisdropped "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition ORDER BY 1", [column])]


ORG_TABLES = _scoped_tables("organization_id")
USER_TABLES = [t for t in _scoped_tables("user_id") if t not in ORG_TABLES]
#: Records that are kept on purpose and must not hold content in the first place.
AUDIT = {"audit_events", "audit_logs"}


def where_is(marker: str, *, org_id: int, user_id: int) -> list[str]:
    """Every table in which a row of this workspace, or of this person, contains the marker."""
    found: list[str] = []
    for table, column, value in ([(t, "organization_id", org_id) for t in ORG_TABLES]
                                 + [(t, "user_id", user_id) for t in USER_TABLES]
                                 + [("app_users", "id", user_id), ("organizations", "id", org_id)]):
        hit = fetch_one(f"SELECT count(*) AS n FROM {table} t WHERE t.{column} = %s "
                        "AND row_to_json(t)::text ILIKE %s", [value, f"%{marker}%"])
        if hit["n"]:
            found.append(f"{table}x{hit['n']}")
    return sorted(set(found))


def sign_in(email: str, password: str = PASSWORD):
    client = api.anonymous()
    return client, client.post("/auth/login", json={"email": email, "password": password})


def code_of(r) -> str | None:
    payload = body(r)
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def deletion_row(user_id: int) -> dict:
    return fetch_one("SELECT * FROM account_deletions WHERE user_id = %s ORDER BY id DESC LIMIT 1", [user_id]) or {}


def make_due(user_id: int) -> None:
    run("UPDATE account_deletions SET purge_after = NOW() - INTERVAL '1 minute' WHERE user_id = %s "
        "AND state IN ('scheduled', 'failed')", [user_id])


def plant(user, firm) -> dict:
    """Everything a person can have, each piece carrying the marker."""
    org = user.personal_id
    P = api.as_user(user)
    made: dict = {"client": P}
    matter = fx.matter(org, user, f"{SECRET} v State")
    run("UPDATE workspace_matters SET client_name = %s, description = %s, metadata = %s WHERE id = %s",
        [f"Client {SECRET}", f"About {SECRET}", as_jsonb({"notes": [{"text": f"note {SECRET}"}]}), matter.id])
    doc = fx.document(org, user, matter=matter, text=f"Order text {SECRET}", classification="client_shareable",
                      file_bytes=b"%PDF-1.4 " + SECRET.encode())
    run("UPDATE workspace_documents SET title = %s, file_name = %s WHERE id = %s",
        [f"{SECRET} order", f"{SECRET}.pdf", doc.id])
    made["doc_file"] = Path(fetch_one("SELECT storage_path FROM workspace_documents WHERE id = %s",
                                      [doc.id])["storage_path"])
    art = fx.artifact(org, user, matter=matter, content=f"<p>Draft {SECRET}</p>")
    run("UPDATE workspace_artifacts SET title = %s, metadata = %s WHERE id = %s",
        [f"{SECRET} petition", as_jsonb({"versions": [{"content": f"<p>Earlier {SECRET}</p>"}]}), art.id])
    session = fx.session(org, user, matter=matter)
    run("UPDATE workspace_messages SET content = %s WHERE session_id = %s", [f"question {SECRET}", session.id])
    event = fx.event(org, user, matter=matter)
    run("UPDATE workspace_events SET title = %s WHERE event_uid::text = %s", [f"Hearing {SECRET}", event.uid])
    # In no matter at all.
    loose_doc = fx.document(org, user, text=f"Loose text {SECRET}")
    loose_art = fx.artifact(org, user, content=f"<p>Loose draft {SECRET}</p>")
    second = fx.matter(org, user, f"Second {SECRET}")
    # Kept beside matters.
    run("INSERT INTO workspace_practice_items (organization_id, created_by_user_id, section, item_id, payload) "
        "VALUES (%s, %s, 'tasks', %s, %s)", [org, user.id, f"t-{SECRET}", as_jsonb({"title": f"task {SECRET}"})])
    run("INSERT INTO case_annotations (organization_id, user_id, case_uid, engine, client_id, payload) "
        "VALUES (%s, %s, %s, 'text', %s, %s)",
        [org, user.id, str(uuid.uuid4()), f"c-{SECRET}", as_jsonb({"note": f"margin {SECRET}"})])
    run("INSERT INTO notifications (organization_id, user_id, type, title, body) VALUES (%s, %s, 'system', %s, %s)",
        [org, user.id, f"Reminder {SECRET}", "Something is due."])
    run("INSERT INTO search_learning_events (query_text, normalized_query, organization_id, user_id, metadata) "
        "VALUES (%s, %s, %s, %s, '{}'::jsonb)", [f"bail {SECRET}", f"bail {SECRET}", org, user.id])
    run("INSERT INTO research_load_events (kind, case_uid, organization_id, user_id, outcome, reason, detail) "
        "VALUES ('open', %s, %s, %s, 'ok', %s, '{}'::jsonb)", [str(uuid.uuid4()), org, user.id, f"why {SECRET}"])
    export_dir = get_settings().storage_path / "exports" / str(org)
    export_dir.mkdir(parents=True, exist_ok=True)
    made["export_file"] = export_dir / f"fixture-{SECRET}.json"
    made["export_file"].write_text(f'{{"matter": "{SECRET}"}}', encoding="utf-8")
    run("INSERT INTO export_jobs (organization_id, requested_by, scope, format, status, file_path, expires_at) "
        "VALUES (%s, %s, 'context', 'json', 'ready', %s, NOW() + INTERVAL '2 days')",
        [org, user.id, str(made["export_file"])])
    run("INSERT INTO policy_acceptances (user_id, policy_key, version) VALUES (%s, 'terms', %s)",
        [user.id, f"fixture-{fx.run}"])
    # Through the product, so the copies it makes exist too.
    share = P.post("/shares", json={"resource_type": "document", "resource_uid": doc.uid,
                                    "email": fx.external_email("client"), "verbs": ["view"]})
    s.check("fixture: a document is shared with someone outside", share.status_code == 201, share.text[:160])
    up = P.post(f"/documents/upload?matter_uid={matter.uid}",
                files={"file": ("annexure.txt", f"Annexure {SECRET}".encode(), "text/plain")})
    s.check("fixture: an upload queues its job", up.status_code == 200, up.text[:160])
    # Its text is extracted in the background. Wait for that to settle, so the
    # "before" picture is not taken while a row is still being written.
    import time

    for _ in range(100):
        state = fetch_one("SELECT extraction_status FROM workspace_documents WHERE document_uid::text = %s",
                          [up.json()["document_uid"]])["extraction_status"]
        if state not in ("pending", "queued", "processing", "running"):
            break
        time.sleep(0.2)
    made["upload_status"] = state
    r = P.patch("/account/profile", json={"bio": f"Bio {SECRET}", "designation": f"Advocate {SECRET}",
                                          "phone": "+91 98765 43210"})
    s.check("fixture: the profile is filled in", r.status_code == 200, r.text[:160])
    r = P.put("/account/preferences", json={"preferences": {"signature": f"Regards {SECRET}"}})
    s.check("fixture: preferences are saved", r.status_code == 200, r.text[:160])
    r = P.post("/account/avatar", files={"file": ("me.png", tiny_png(), "image/png")})
    s.check("fixture: a photo is uploaded", r.status_code == 200, r.text[:160])
    made["avatar_file"] = Path(fetch_one("SELECT avatar_path FROM user_profiles WHERE user_id = %s",
                                         [user.id])["avatar_path"])
    made.update(matter=matter, doc=doc, art=art, session=session, event=event, loose_doc=loose_doc,
                loose_art=loose_art, second=second)
    # The firm's side: their work there is the firm's.
    fx.member(firm, user, "junior_lawyer")
    firm_matter = fx.matter(firm, user, f"{FIRM_SECRET} v Union")
    firm_doc = fx.document(firm, user, matter=firm_matter, text=f"Firm filing {FIRM_SECRET}")
    made["team"] = fx.team(firm, "Litigation", [user])
    fx.grant(firm, user, verbs=["view"], scope_type="resource", resource=firm_doc)
    made.update(firm_matter=firm_matter, firm_doc=firm_doc)
    return made


try:
    boss = fx.user("Boss")
    firm = fx.firm("Chambers", owner=boss)
    asha = fx.user("Asha")
    stuff = plant(asha, firm)
    P = stuff["client"]
    org = asha.personal_id

    # ------------------------------------------------------------------
    s.section("before anything: what would happen")
    before = where_is(SECRET, org_id=org, user_id=asha.id)
    s.check("fixture: the marker is in many stores", len(before) >= 14, before)
    r = P.get("/account/deletion")
    pre = body(r)
    s.check("the preview answers", r.status_code == 200 and pre.get("available") is True, pre)
    s.check("it counts what is in the Personal workspace",
            pre["personal"] == {"matters": 2, "documents": 3, "drafts": 2, "sessions": 1, "events": 1},
            pre.get("personal"))
    s.check("it names the workspace the person would leave", [o["name"] for o in pre["organizations"]] == [firm.name],
            pre.get("organizations"))
    s.check("and how many matters there would be left with nobody responsible",
            pre["organizations"][0].get("matters_to_reassign") == 1, pre.get("organizations"))
    s.check("it says a password will be asked for, and how long there is to change one's mind",
            pre.get("password_required") is True and pre.get("grace_days") == 30, pre)
    s.check("reading the preview changed nothing", where_is(SECRET, org_id=org, user_id=asha.id) == before)

    # ------------------------------------------------------------------
    s.section("what refuses a deletion, and says what to do first")
    B = api.as_user(boss)
    pre_boss = body(B.get("/account/deletion"))
    s.check("the only owner of a firm is told so", pre_boss.get("available") is False
            and [b["code"] for b in pre_boss["blockers"]] == ["owns_organization"]
            and firm.name in pre_boss["blockers"][0]["message"], pre_boss.get("blockers"))
    r = B.request("DELETE", "/account", json={"password": PASSWORD})
    s.check("and the delete is refused with the same reason", r.status_code == 409 and code_of(r) == "owns_organization"
            and body(r)["detail"]["blockers"], r.text[:200])
    s.check("nothing happened to the account",
            fetch_one("SELECT status FROM app_users WHERE id = %s", [boss.id])["status"] == "active"
            and B.get("/workspaces").status_code == 200 and not deletion_row(boss.id))

    payer = fx.user("Payer")
    fx.subscription(Org(payer.personal_id, payer.personal_uid, "Personal"))
    Y = api.as_user(payer)
    r = Y.request("DELETE", "/account", json={"password": PASSWORD})
    s.check("a running subscription refuses it", r.status_code == 409 and code_of(r) == "subscription_active",
            r.text[:200])
    run("UPDATE billing_subscriptions SET cancel_at_period_end = true WHERE organization_id = %s", [payer.personal_id])
    s.check("once it is cancelled, nothing stands in the way",
            body(Y.get("/account/deletion")).get("available") is True)

    holder = fx.user("Holder")
    held_matter = fx.matter(holder.personal_id, holder, "Preserved matter")
    hold = holds.place(Fixture.principal(holder), title="Preservation notice", matter_uid=held_matter.uid,
                       reason="A notice was received; this matter must be kept.")
    H = api.as_user(holder)
    r = H.request("DELETE", "/account", json={"password": PASSWORD})
    s.check("a legal hold in the workspace refuses it", r.status_code == 409 and code_of(r) == "legal_hold",
            r.text[:200])
    s.check("and the held matter is exactly as it was",
            fetch_one("SELECT retention_state FROM workspace_matters WHERE id = %s",
                      [held_matter.id])["retention_state"] == "active")
    holds.release(Fixture.principal(holder), hold["uid"], reason="The notice was withdrawn in writing.")

    staff = fx.user("Staff")
    fx.platform_staff(staff)
    r = api.as_user(staff).request("DELETE", "/account", json={"password": PASSWORD})
    s.check("platform staff are refused", r.status_code == 409 and code_of(r) == "platform_staff", r.text[:200])

    settings = get_settings()
    settings.auth_disabled = True
    try:
        off = account_deletion.blockers(asha.id)
    finally:
        settings.auth_disabled = False
    s.check("with sign-in switched off there is no account to delete",
            [b["code"] for b in off] == ["sign_in_required"], off)

    r = P.request("DELETE", "/account", json={"password": "not-the-password"})
    s.check("a wrong password is refused", r.status_code == 403 and code_of(r) == "password_incorrect", r.text[:160])
    r = P.request("DELETE", "/account")
    s.check("and so is none at all", r.status_code == 403 and code_of(r) == "password_incorrect", r.text[:160])
    r = P.request("DELETE", "/account", json={"password": PASSWORD, "purge_now": True})
    s.check("an unknown field is refused", r.status_code == 422 and "purge_now" in r.text, r.text[:160])
    s.check("after all those refusals the account is untouched",
            fetch_one("SELECT status FROM app_users WHERE id = %s", [asha.id])["status"] == "active"
            and where_is(SECRET, org_id=org, user_id=asha.id) == before and not deletion_row(asha.id))

    # ------------------------------------------------------------------
    s.section("something deleted on purpose beforehand")
    r = P.delete(f"/workspaces/{stuff['second'].uid}")
    s.check("a matter is deleted the ordinary way first", r.status_code == 200 and body(r).get("scheduled") is True)

    s.section("deleting the account")
    P2 = api.as_user(asha)                              # another device
    r = P.request("DELETE", "/account", json={"password": PASSWORD, "reason": "leaving practice"})
    out = body(r)
    s.check("it is accepted", r.status_code == 200 and out.get("scheduled") is True, r.text[:200])
    s.check("with the date it will be removed, about thirty days on", bool(out.get("purge_after"))
            and 29 <= (deletion_row(asha.id)["purge_after"] - deletion_row(asha.id)["created_at"]).days <= 30,
            out.get("purge_after"))
    s.check("and what went with it", out["items"].get("matter") == 1 and out["items"].get("document", 0) >= 3
            and out["items"].get("artifact") == 2, out.get("items"))
    s.check("the reply says the account can still be restored", "restore" in (out.get("note") or "").lower())
    s.check("the session that asked is ended", P.get("/auth/session").json().get("authenticated") is False
            and P.get("/workspaces").status_code == 401)
    s.check("and every other session", P2.get("/workspaces").status_code == 401)
    s.check("the account is closed", fetch_one("SELECT status FROM app_users WHERE id = %s", [asha.id])["status"] == "deleted")
    states = {t: [r["retention_state"] for r in fetch_all(
        f"SELECT retention_state FROM {t} WHERE organization_id = %s", [org])]
        for t in ("workspace_matters", "workspace_documents", "workspace_artifacts", "workspace_sessions",
                  "workspace_events")}
    s.check("everything in the Personal workspace is hidden at once",
            all(state == "marked_for_deletion" for rows in states.values() for state in rows), states)
    s.check("but NOTHING has been removed yet", where_is(SECRET, org_id=org, user_id=asha.id) == before
            and stuff["doc_file"].exists() and stuff["avatar_file"].exists() and stuff["export_file"].exists())
    s.check("sign-in details are still there, so it can be restored",
            count("SELECT count(*) AS n FROM user_credentials WHERE user_id = %s", [asha.id]) == 1)
    s.check("the firm still lists the member",
            fetch_one("SELECT status FROM organization_members WHERE organization_id = %s AND user_id = %s",
                      [firm.id, asha.id])["status"] == "active")
    row = deletion_row(asha.id)
    s.check("the request is on record", row["state"] == "scheduled" and len(row["requests"]) >= 3, row.get("requests"))
    s.check("it is audited", count("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s "
                                   "AND event_type = 'ACCOUNT_DELETION_REQUESTED'", [org]) == 1)
    mail = Fixture.outbox(asha.email, "security_notice")
    s.check("the person is written to, with the date and how to undo it",
            len(mail) == 1 and "scheduled for deletion" in mail[0]["subject"] and "restore" in mail[0]["body"].lower(),
            [m["subject"] for m in mail])
    s.check("asking again finds the same request", account_deletion.request(
        asha.id, password=PASSWORD).get("already") is True
        and count("SELECT count(*) AS n FROM account_deletions WHERE user_id = %s", [asha.id]) == 1)
    swept = account_deletion.execute(int(row["id"]))
    s.check("housekeeping does nothing before the date", swept["state"] == "scheduled" and swept["steps"] == []
            and where_is(SECRET, org_id=org, user_id=asha.id) == before, swept)

    # ------------------------------------------------------------------
    s.section("signing in during the grace period")
    c, r = sign_in(asha.email, "wrong-password-entirely")
    s.check("a wrong password learns nothing", r.status_code == 401 and "restore" not in r.text.lower(), r.text[:120])
    c, r = sign_in(asha.email)
    offer = body(r)
    s.check("the right password is not signed in", r.status_code == 200 and offer.get("authenticated") is False, offer)
    s.check("it is told the account is scheduled for deletion, and until when",
            offer.get("account_scheduled_for_deletion") is True and bool(offer.get("purge_after")), offer)
    s.check("no session was issued", c.get("/workspaces").status_code == 401)
    s.check("a made-up token restores nothing",
            api.anonymous().post("/auth/restore", json={"restore_token": "abc.def"}).status_code == 400)
    two_factor = challenge.issue(asha.id, org)             # what a password-only step would hold
    s.check("a second-factor challenge is not accepted as a restore token",
            api.anonymous().post("/auth/restore", json={"restore_token": two_factor}).status_code == 400)
    s.check("…and a restore token is not accepted as a second-factor challenge",
            challenge.verify(offer["restore_token"]) is None
            and challenge.verify(offer["restore_token"], purpose=challenge.RESTORE_ACCOUNT) is not None)

    s.section("restoring")
    R = api.anonymous()
    r = R.post("/auth/restore", json={"restore_token": offer["restore_token"]})
    back = body(r)
    s.check("the token restores the account and signs in", r.status_code == 200 and back.get("authenticated") is True
            and back.get("restored") is True, back)
    s.check("the account is open again", fetch_one("SELECT status FROM app_users WHERE id = %s", [asha.id])["status"] == "active")
    listed = body(R.get("/workspaces?limit=100"))
    titles = [m["title"] for m in (listed.get("results") if isinstance(listed, dict) else listed)]
    s.check("its matter is back", any(SECRET in t and "Second" not in t for t in titles), titles)
    s.check("the matter deleted on purpose beforehand is NOT brought back",
            not any("Second" in t for t in titles)
            and fetch_one("SELECT retention_state FROM workspace_matters WHERE id = %s",
                          [stuff["second"].id])["retention_state"] == "marked_for_deletion", titles)
    s.check("its documents and drafts are readable",
            R.get(f"/documents/{stuff['doc'].uid}").status_code == 200
            and R.get(f"/artifacts/{stuff['loose_art'].uid}").status_code == 200)
    s.check("everything is where it was", where_is(SECRET, org_id=org, user_id=asha.id) == before)
    s.check("the request is closed", deletion_row(asha.id)["state"] == "cancelled")
    s.check("the restore is audited", count("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s "
                                            "AND event_type = 'ACCOUNT_DELETION_CANCELLED'", [org]) == 1)
    s.check("the token cannot be used a second time",
            api.anonymous().post("/auth/restore", json={"restore_token": offer["restore_token"]}).status_code == 409)
    s.check("an ordinary sign-in works again", sign_in(asha.email)[1].json().get("authenticated") is True)

    # ------------------------------------------------------------------
    s.section("a second factor still stands in front of the restore")
    tara = fx.user("Tara")
    secret = pyotp.random_base32()
    run("UPDATE user_credentials SET totp_enabled = true, totp_secret = %s, totp_confirmed_at = NOW() "
        "WHERE user_id = %s", [secret, tara.id])
    r = api.as_user(tara).request("DELETE", "/account", json={"password": PASSWORD})
    s.check("an account with two-factor is scheduled like any other", r.status_code == 200)
    c, r = sign_in(tara.email)
    step = body(r)
    s.check("the password alone gets the second-factor question, not the restore",
            step.get("two_factor_required") is True and "restore_token" not in step, step)
    s.check("that challenge does not restore", api.anonymous().post(
        "/auth/restore", json={"restore_token": step["challenge"]}).status_code == 400)
    r = c.post("/auth/login/2fa", json={"challenge": step["challenge"], "code": pyotp.TOTP(secret).now()})
    offer2 = body(r)
    s.check("after the code, the restore is offered", offer2.get("account_scheduled_for_deletion") is True
            and bool(offer2.get("restore_token")) and offer2.get("authenticated") is False, offer2)
    s.check("still without a session", c.get("/workspaces").status_code == 401)

    # ------------------------------------------------------------------
    s.section("when the date passes")
    Q = api.as_user(asha)
    r = Q.request("DELETE", "/account", json={"password": PASSWORD})
    s.check("the account is deleted again", r.status_code == 200, r.text[:160])
    firm_before = where_is(FIRM_SECRET, org_id=firm.id, user_id=boss.id)
    inv = fx.invitation(firm, asha.email)                  # still addressed to them, somewhere
    make_due(asha.id)

    s.section("…a removal interrupted half way says where, and resumes")
    real = account_deletion._HANDLERS["exports"]

    def boom(_row, _user):
        raise RuntimeError("boom")

    account_deletion._HANDLERS["exports"] = boom
    try:
        swept = maintenance._due_accounts()
    finally:
        account_deletion._HANDLERS["exports"] = real
    row = deletion_row(asha.id)
    steps = {r["step"]: r["status"] for r in fetch_all(
        "SELECT step, status FROM account_deletion_steps WHERE deletion_id = %s", [row["id"]])}
    s.check("it is reported as failed, not as done", swept["failed"] >= 1 and row["state"] == "failed"
            and row["error"] == "stopped at exports", (swept, row.get("error")))
    s.check("the stops before it are recorded", steps.get("personal_content") == "succeeded"
            and steps.get("work_records") in ("succeeded", "skipped") and steps.get("exports") == "failed", steps)
    s.check("the record of the failure holds a type, not a message",
            "boom" not in str(fetch_all("SELECT detail FROM account_deletion_steps WHERE deletion_id = %s",
                                        [row["id"]])))
    s.check("the identity has not been touched yet",
            fetch_one("SELECT email FROM app_users WHERE id = %s", [asha.id])["email"] == asha.email)
    s.check("once removal has started there is no restore",
            account_deletion.restorable(asha.id) is None
            and isinstance(Suite.raises(account_deletion.restore, asha.id), account_deletion.AccountDeletionError))
    c, r = sign_in(asha.email)
    s.check("and sign-in no longer offers one", r.status_code == 401, r.text[:120])
    swept = maintenance._due_accounts()
    row = deletion_row(asha.id)
    s.check("the next pass finishes it", row["state"] == "completed" and swept["completed"] >= 1, (swept, row["state"]))

    # ------------------------------------------------------------------
    s.section("what is gone")
    left = where_is(SECRET, org_id=org, user_id=asha.id)
    s.check("the marker is in no store but the audit record", [x for x in left if x.split("x")[0] not in AUDIT] == [],
            left)
    s.check("and the audit record never held it", [x for x in left if x.split("x")[0] in AUDIT] == [], left)
    user = fetch_one("SELECT email, full_name, phone, status, auth_provider_uid, metadata FROM app_users WHERE id = %s",
                     [asha.id])
    s.check("the account row is emptied: a placeholder nobody can sign in with",
            user["email"] == f"deleted-{asha.uid}@deleted.invalid" and user["full_name"] == "Deleted user"
            and user["phone"] is None and user["status"] == "deleted" and user["auth_provider_uid"] == user["email"],
            user)
    for table in ("user_credentials", "auth_sessions", "user_profiles", "user_preferences", "email_verifications"):
        s.check(f"{table} has nothing of theirs",
                count(f"SELECT count(*) AS n FROM {table} WHERE user_id = %s", [asha.id]) == 0)
    s.check("the photo is off the disk", not stuff["avatar_file"].exists())
    s.check("the uploaded file is off the disk", not stuff["doc_file"].exists())
    s.check("the export is off the disk", not stuff["export_file"].exists())
    s.check("the workspace's upload folder is gone",
            not (get_settings().storage_path / "uploads" / str(org)).exists())
    for label, sql in (
        ("tasks and notes", "SELECT count(*) AS n FROM workspace_practice_items WHERE organization_id = %s"),
        ("annotations", "SELECT count(*) AS n FROM case_annotations WHERE organization_id = %s"),
        ("notifications", "SELECT count(*) AS n FROM notifications WHERE organization_id = %s"),
        ("exports", "SELECT count(*) AS n FROM export_jobs WHERE organization_id = %s"),
        ("shared links", "SELECT count(*) AS n FROM resource_shares WHERE organization_id = %s"),
        ("search history", "SELECT count(*) AS n FROM search_learning_events WHERE organization_id = %s"),
        ("research history", "SELECT count(*) AS n FROM research_load_events WHERE organization_id = %s"),
        ("extracted text", "SELECT count(*) AS n FROM workspace_document_chunks WHERE organization_id = %s"),
        ("messages", "SELECT count(*) AS n FROM workspace_messages WHERE organization_id = %s"),
    ):
        s.check(f"no {label} remain", count(sql, [org]) == 0)
    s.check("no mail to them is left in the outbox",
            count("SELECT count(*) AS n FROM outbound_messages WHERE lower(recipient) = %s", [asha.email]) == 0)
    s.check("every matter, document and draft is a tombstone",
            {r["retention_state"] for t in ("workspace_matters", "workspace_documents", "workspace_artifacts")
             for r in fetch_all(f"SELECT retention_state FROM {t} WHERE organization_id = %s", [org])} == {"deleted"})
    s.check("including the matter that had been deleted on its own",
            fetch_one("SELECT retention_state, title FROM workspace_matters WHERE id = %s",
                      [stuff["second"].id])["title"] == "Deleted matter")
    ws = fetch_one("SELECT name, slug, lifecycle_state, retention_state FROM organizations WHERE id = %s", [org])
    s.check("the Personal workspace is unnamed and closed for good",
            ws["name"] == "Deleted workspace" and ws["lifecycle_state"] == "terminated"
            and ws["retention_state"] == "deleted", ws)
    s.check("an invitation addressed to them is removed",
            count("SELECT count(*) AS n FROM org_invitations WHERE id = %s", [inv["id"]]) == 0)

    s.section("what is kept, and why that is not the person's data")
    s.check("the record that a notice version was accepted",
            count("SELECT count(*) AS n FROM policy_acceptances WHERE user_id = %s", [asha.id]) == 1)
    s.check("the audit stream, which still verifies", audit_stream.verify_chain(org).get("ok") is True)
    s.check("with the completion recorded", count(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s "
        "AND event_type = 'ACCOUNT_DELETION_COMPLETED'", [org]) == 1)
    steps = fetch_all("SELECT step, status, detail FROM account_deletion_steps WHERE deletion_id = %s ORDER BY id",
                      [row["id"]])
    s.check("every stop is on record", {r["step"] for r in steps} == {"started", *account_deletion.STEPS}
            and all(r["status"] in ("succeeded", "skipped") for r in steps), [(r["step"], r["status"]) for r in steps])
    s.check("the record holds counts, never content", SECRET not in str(steps))

    s.section("the firm's work is the firm's")
    s.check("their matter and filing there are untouched",
            where_is(FIRM_SECRET, org_id=firm.id, user_id=boss.id) == firm_before and len(firm_before) >= 2,
            firm_before)
    told = fetch_all("SELECT title, body FROM notifications WHERE organization_id = %s AND user_id = %s "
                     "AND title = 'A member deleted their account'", [firm.id, boss.id])
    s.check("the firm's owner is told, with how many matters need someone",
            len(told) == 1 and "1 to reassign" in told[0]["body"], told)
    s.check("…without the notice naming the matter", FIRM_SECRET not in str(told))
    BF = api.as_user(boss, firm)
    s.check("nobody is assigned to that matter now, so nobody opens it uninvited",
            BF.get(f"/workspaces/{stuff['firm_matter'].uid}").status_code == 404)
    fx.assign(firm, stuff["firm_matter"], boss, "responsible")
    opened = BF.get(f"/workspaces/{stuff['firm_matter'].uid}")
    s.check("once the firm assigns someone, the matter opens with its content intact",
            opened.status_code == 200 and FIRM_SECRET in opened.json().get("title", ""), opened.text[:160])
    s.check("and so does the document filed in it",
            BF.get(f"/documents/{stuff['firm_doc'].uid}").status_code == 200)
    member = fetch_one("SELECT status, seat_status FROM organization_members WHERE organization_id = %s "
                       "AND user_id = %s", [firm.id, asha.id])
    s.check("the membership has ended and the seat is free", member == {"status": "departed", "seat_status": "inactive"},
            member)
    s.check("their assignments are ended", count(
        "SELECT count(*) AS n FROM matter_assignments WHERE organization_id = %s AND subject_type = 'user' "
        "AND subject_id = %s AND status IN ('proposed', 'active', 'suspended')", [firm.id, asha.id]) == 0)
    s.check("their grants are revoked", count(
        "SELECT count(*) AS n FROM authz_grants WHERE organization_id = %s AND subject_type = 'user' "
        "AND subject_id = %s AND revoked_at IS NULL", [firm.id, asha.id]) == 0)
    s.check("they are off the team", count(
        "SELECT count(*) AS n FROM team_members WHERE organization_id = %s AND user_id = %s", [firm.id, asha.id]) == 0)
    s.check("the firm's chain records the departure", count(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = 'MEMBER_OFFBOARDED' "
        "AND target_user_id = %s", [firm.id, asha.id]) == 1)
    s.check("and still verifies", audit_stream.verify_chain(firm.id).get("ok") is True)

    s.section("afterwards")
    c, r = sign_in(asha.email)
    s.check("the old address and password sign in to nothing, and are offered nothing",
            r.status_code == 401 and "restore" not in r.text.lower(), r.text[:120])
    s.check("running the removal again changes nothing",
            account_deletion.execute(int(row["id"]), force=True)["state"] == "completed")
    settings.email_verification_required = False
    try:
        N = api.anonymous()
        r = N.post("/auth/register", json={"email": asha.email, "password": "A-new-pass-12345", "full_name": "New Holder"})
    finally:
        settings.email_verification_required = True
    fresh = fx.adopt(asha.email) if r.status_code == 200 else None
    s.check("the address can be registered again", r.status_code == 200, r.text[:160])
    s.check("by a brand-new account", fresh is not None and fresh.id != asha.id and fresh.personal_id != org)
    settings.email_verification_required = False
    try:
        mine = body(N.get("/workspaces?limit=100"))
        ctxs = body(N.get("/contexts"))
    finally:
        settings.email_verification_required = True
    s.check("with an empty workspace of its own",
            (mine.get("results") if isinstance(mine, dict) else mine) == [], mine)
    s.check("and no way into the firm the earlier holder belonged to", firm.uid not in str(ctxs), str(ctxs)[:200])

    # ------------------------------------------------------------------
    s.section("a legal hold placed after the request makes it wait")
    wait = fx.user("Wendy")
    w_matter = fx.matter(wait.personal_id, wait, f"Held later {SECRET}")
    free_matter = fx.matter(wait.personal_id, wait, f"Not held {SECRET}")
    r = api.as_user(wait).request("DELETE", "/account", json={"password": PASSWORD})
    s.check("the account is scheduled", r.status_code == 200)
    run("UPDATE app_users SET status = 'active' WHERE id = %s", [wait.id])      # only so the fixture can act as them
    late = holds.place(Fixture.principal(wait), title="Late notice", matter_uid=w_matter.uid,
                       reason="A notice arrived after the account was closed.")
    run("UPDATE app_users SET status = 'deleted' WHERE id = %s", [wait.id])
    make_due(wait.id)
    maintenance._due_accounts()
    row = deletion_row(wait.id)
    s.check("the removal waits, and says why", row["state"] == "scheduled" and "legal hold" in (row["waiting_on"] or ""),
            (row["state"], row["waiting_on"]))
    s.check("the held matter is intact",
            SECRET in fetch_one("SELECT title FROM workspace_matters WHERE id = %s", [w_matter.id])["title"])
    s.check("the identity is intact, because the walk stopped at the workspace",
            fetch_one("SELECT email FROM app_users WHERE id = %s", [wait.id])["email"] == wait.email)
    s.check("there is no restore now: part of the workspace is gone", account_deletion.restorable(wait.id) is None)
    run("UPDATE app_users SET status = 'active' WHERE id = %s", [wait.id])
    holds.release(Fixture.principal(wait), late["uid"], reason="The notice was withdrawn in writing.")
    run("UPDATE app_users SET status = 'deleted' WHERE id = %s", [wait.id])
    maintenance._due_accounts()
    row = deletion_row(wait.id)
    s.check("once the hold is released the removal completes", row["state"] == "completed" and row["waiting_on"] is None,
            (row["state"], row["waiting_on"], row["error"]))
    s.check("and the matter is gone with the rest",
            where_is(SECRET, org_id=wait.personal_id, user_id=wait.id) == [])

    # ------------------------------------------------------------------
    s.section("an account closed before closing meant deleting")
    legacy = fx.user("Legacy")
    l_matter = fx.matter(legacy.personal_id, legacy, f"Left behind {SECRET}")
    fx.document(legacy.personal_id, legacy, matter=l_matter, text=f"Still here {SECRET}")
    run("UPDATE app_users SET status = 'deleted' WHERE id = %s", [legacy.id])       # what the old code did
    s.check("it was told it was deleted, and its work is all still there",
            len(where_is(SECRET, org_id=legacy.personal_id, user_id=legacy.id)) >= 2)
    s.check("it cannot sign in, and is offered no restore", sign_in(legacy.email)[1].status_code == 401)
    done = account_deletion.erase_now(legacy.id, reason="closed before deletion was implemented")
    s.check("it can be erased properly", done["state"] == "completed", done.get("state"))
    s.check("and then nothing of it is left", where_is(SECRET, org_id=legacy.personal_id, user_id=legacy.id) == []
            and fetch_one("SELECT full_name FROM app_users WHERE id = %s", [legacy.id])["full_name"] == "Deleted user")
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
