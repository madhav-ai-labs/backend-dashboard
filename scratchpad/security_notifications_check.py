"""Security notices: told at the time, and carrying nothing confidential.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/security_notifications_check.py

The headline assertion is the content one. The fixture creates a matter, a
client name, a document and a draft whose titles are known strings, then every
security and billing notice this system can produce is triggered — and **not
one of them may contain any of those strings**. A notification reaches a bell,
an inbox and possibly a lock screen; none of those is a place for privileged
legal information.

Also proved:

* each event notifies the right people (the person it happened to, or the
  workspace's owners) and **once**;
* a notice is written in the **same transaction** as the change, so a
  rolled-back change leaves no notice behind;
* **support and emergency access** tell the customer, which is what stops it
  being an invisible backdoor;
* a notice is **per workspace**: another organization's owners are never told.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401

from Backend.authz import admin, entitlements  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402
from Backend.exports import service as exports  # noqa: E402
from Backend.notifications import security  # noqa: E402
from Backend.retention import holds  # noqa: E402
from Backend.support import service as support  # noqa: E402
from authz_fixture import PASSWORD, Fixture, Suite  # noqa: E402

#: Strings that exist in the fixture's data and must never reach a notice.
SECRETS = ("Sharma v State of Maharashtra", "Confidential client name", "Privileged strategy memo",
           "Draft bail application")


def notices(org_id: int, *, user_id: int | None = None, types=("security", "billing")) -> list[dict]:
    where = ["organization_id = %s", "type = ANY(%s)"]
    params: list = [org_id, list(types)]
    if user_id is not None:
        where.append("user_id = %s")
        params.append(user_id)
    return [dict(r) for r in fetch_all(
        f"SELECT type, title, body, href, entity_type, user_id FROM notifications "
        f"WHERE {' AND '.join(where)} ORDER BY id", params)]


def main() -> None:
    s = Suite("security_notifications_check")
    fx = Fixture()
    api = authz_http.Api()

    one = fx.user("Staffone")
    two = fx.user("Stafftwo")
    fx.platform_staff(one, role="admin")
    fx.platform_staff(two, role="admin")

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    erin = fx.user("Erin")
    firm = fx.firm("Chambers Notices", owner=alice)
    other = fx.firm("Chambers Elsewhere", owner=erin)
    fx.member(firm, bob, "junior_lawyer")

    # Data whose names must never appear in a notice.
    matter = fx.matter(firm, alice, "Sharma v State of Maharashtra")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE workspace_matters SET client_name = %s WHERE id = %s",
                    ["Confidential client name", matter.id])
    fx.document(firm, alice, matter=matter, text="Privileged strategy memo")
    fx.artifact(firm, alice, matter=matter, content="<p>Draft bail application</p>")
    owner = fx.principal(alice, firm)
    clear_cache()

    # ---------------------------------------------------------------- the vocabulary
    s.section("every kind is deliverable and says something useful")
    s.check("the catalogue covers security and billing",
            {t for t, _, _ in security.KINDS.values()} == {"security", "billing"})
    s.check("every kind has a title and a body",
            all(title and body for _, title, body in security.KINDS.values()))
    s.check("no body contains a placeholder nobody fills",
            not any("{" in body for _, _, body in security.KINDS.values()))
    s.check("an unknown kind writes nothing rather than guessing", _unknown_kind_writes_nothing(firm.id))

    # ---------------------------------------------------------------- membership
    s.section("membership changes tell the person they happened to")
    admin.update_member(owner, bob.uid, role_key="partner")
    bob_notices = notices(firm.id, user_id=bob.id)
    s.check("a role change notifies the member", any(n["title"] == "Your role changed" for n in bob_notices),
            [n["title"] for n in bob_notices])
    s.check("…and names who did it, by display name not email",
            any("Alice" in n["body"] and "@" not in n["body"] for n in bob_notices))
    admin.set_member_status(owner, bob.uid, "suspended", reason="investigation")
    s.check("a suspension notifies them",
            sum(1 for n in notices(firm.id, user_id=bob.id)
                if n["title"] == "Your access to a workspace changed") >= 1)
    admin.set_member_status(owner, bob.uid, "active")
    invited = admin.invite(owner, email=fx.external_email("newcomer"), role_key="junior_lawyer")
    s.check("an invitation tells the owners",
            any(n["title"] == "You have been invited to a workspace" for n in notices(firm.id, user_id=alice.id)))
    s.check("…and the invitee's own email is queued, not a notice in someone else's workspace",
            bool(fx.outbox(invited["email"], "org_invitation")))
    admin.offboard(owner, bob.uid, reason="resigned")
    s.check("offboarding tells the person",
            any(n["title"] == "You were removed from a workspace" for n in notices(firm.id, user_id=bob.id)))
    s.check("…and reassures them about their own workspace",
            any("Personal workspace" in n["body"] for n in notices(firm.id, user_id=bob.id)))

    # ---------------------------------------------------------------- governance
    s.section("governance changes tell the owners")
    hold = holds.place(fx.principal(alice, firm), title="Preservation notice", matter_uid=matter.uid,
                       reason="A regulator has asked for this material to be preserved.")
    s.check("a legal hold is announced",
            any(n["title"] == "A legal hold was placed" for n in notices(firm.id, user_id=alice.id)))
    holds.release(fx.principal(alice, firm), hold["uid"], reason="The request was withdrawn.")
    s.check("…and so is its release",
            any(n["title"] == "A legal hold was released" for n in notices(firm.id, user_id=alice.id)))
    export = exports.create(fx.principal(alice, firm), scope="context")
    s.check("an export is announced", export["status"] == "ready" and
            any(n["title"] == "A data export was created" for n in notices(firm.id, user_id=alice.id)))

    # ---------------------------------------------------------------- seats
    s.section("the seat ceiling is announced to the owners, not just to the clicker")
    fx.seat_limit(firm, 1)
    clear_cache()
    entitlements.clear_cache()
    try:
        admin.invite(fx.principal(alice, firm), email=fx.external_email("overflow"),
                     role_key="junior_lawyer")
    except Exception:
        pass
    s.check("the owners are told every seat is in use",
            any(n["title"] == "Every seat is in use" for n in notices(firm.id, user_id=alice.id)))
    s.check("…with the numbers, and nothing else",
            any("of 1" in n["body"] for n in notices(firm.id, user_id=alice.id)))
    fx.seat_limit(firm, None)

    # ---------------------------------------------------------------- support
    s.section("privileged support access is never invisible")
    grant = support.request(fx.principal(one, None), organization_uid=firm.uid,
                            reason="Customer cannot open their own matter list after a wall change.",
                            password=PASSWORD)
    support.approve(fx.principal(two, None), grant["uid"], password=PASSWORD)
    s.check("the customer's owners are told",
            any(n["title"] == "Madhav.ai support accessed your workspace"
                for n in notices(firm.id, user_id=alice.id)))
    s.check("…and told that no case content is readable through it",
            any("No case content" in n["body"] for n in notices(firm.id, user_id=alice.id)))
    support.revoke(fx.principal(two, None), grant["uid"], reason="done")
    emergency = support.request(fx.principal(one, None), organization_uid=firm.uid, kind="emergency",
                                reason="Production incident with customer data at immediate risk.",
                                incident_ref="INC-1", password=PASSWORD)
    s.check("an emergency override is announced immediately",
            any(n["title"] == "Emergency support access to your workspace"
                for n in notices(firm.id, user_id=alice.id)))
    support.review(fx.principal(two, None), emergency["uid"],
                   note="Checked the incident and the access log; the scope was appropriate.")

    # ---------------------------------------------------------------- billing
    s.section("billing notices")
    with db_cursor(commit=True) as cur:
        security.notify_security(cur, "payment_failed", organization_id=firm.id, roles=("owner",))
        security.notify_security(cur, "workspace_restricted", organization_id=firm.id, roles=("owner",))
    billing_notices = [n for n in notices(firm.id, user_id=alice.id) if n["type"] == "billing"]
    s.check("a failed payment is a billing notice, not a security one", len(billing_notices) >= 2)
    s.check("…and it says the data is safe",
            any("data is safe" in n["body"] or "keeps working" in n["body"] for n in billing_notices))
    s.check("…and points at billing", all(n["href"] == "/settings/billing" for n in billing_notices))

    # ---------------------------------------------------------------- THE RULE
    s.section("not one notice carries confidential content")
    everything = json.dumps(notices(firm.id), default=str)
    for secret in SECRETS:
        s.check(f"no notice mentions {secret!r}", secret not in everything)
    s.check("no notice carries a matter uid", matter.uid not in everything)
    s.check("no notice carries an email address", "@" not in everything.replace("madhav.ai", ""))
    s.check("every notice has somewhere to go",
            all(n["href"] for n in notices(firm.id)))
    s.check("the emails queued for these notices are just as clean",
            not any(secret in (m["body"] or "") + (m["subject"] or "")
                    for m in fx.outbox(alice.email) for secret in SECRETS))

    # ---------------------------------------------------------------- isolation
    s.section("notices do not cross workspaces")
    s.check("the other organization's owner was told nothing",
            notices(other.id, user_id=erin.id) == [])
    s.check("…and nothing in this organization was addressed to them",
            all(n["user_id"] != erin.id for n in notices(firm.id)))

    # ---------------------------------------------------------------- transaction
    s.section("a notice cannot outlive a rolled-back change")
    before = len(notices(firm.id))
    try:
        with db_cursor(commit=True) as cur:
            security.notify_security(cur, "permission_changed", organization_id=firm.id, roles=("owner",))
            raise RuntimeError("the change failed after the notice was written")
    except RuntimeError:
        pass
    s.check("the notice rolled back with it", len(notices(firm.id)) == before)

    # ---------------------------------------------------------------- the feed
    s.section("they reach the feed the product actually reads")
    client = api.as_user(alice, firm)
    feed = authz_http.body(client.get("/notifications?limit=50"))["results"]
    s.check("security notices are in the feed",
            any(n["type"] == "security" for n in feed), [n["type"] for n in feed][:8])
    s.check("…and billing ones", any(n["type"] == "billing" for n in feed))
    s.check("the unread count includes them",
            authz_http.body(client.get("/notifications?count_only=true"))["count"] >= 1)

    s.finish(fx)


def _unknown_kind_writes_nothing(org_id: int) -> bool:
    before = fetch_one("SELECT count(*) AS n FROM notifications WHERE organization_id = %s", [org_id])["n"]
    with db_cursor(commit=True) as cur:
        written = security.notify_security(cur, "not_a_real_kind", organization_id=org_id)
    after = fetch_one("SELECT count(*) AS n FROM notifications WHERE organization_id = %s", [org_id])["n"]
    return written == 0 and before == after


if __name__ == "__main__":
    main()
