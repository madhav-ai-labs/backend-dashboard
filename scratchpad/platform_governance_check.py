"""Command Center governance: a bigger vocabulary must not be a wider one.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/platform_governance_check.py

The `platform.*` vocabulary grew from 9 capabilities to 57 to give the Command
Center something to authorize against. That growth is dangerous in a way that
is easy to miss, because `engine.authorize_capability` grants a platform
capability on **role alone**: `staff` holds every read, `admin` holds
everything. Adding keys therefore adds powers to accounts that already exist,
granted by nobody. Measured before the fix: a plain `admin` row held all 48 new
capabilities, including suspending an account and approving a refund.

What is proved here:

* **Every original capability keeps its name and its required role.** A rename
  or a promotion silently revokes a live staff member's access, so this is
  checked key by key against the nine as they stood.
* **A platform role alone carries none of the new capabilities.** Each needs a
  row in `platform_capability_grants` naming who gave it.
* With the table absent the grant set is empty, so those capabilities are
  **refused** — unavailable authorization state fails closed.
* A grant bound to one organization does not travel to another.
* The admin-role gate still applies *on top of* a grant.
* The database, not the application, refuses: nobody approves their own
  request, nobody grants themselves a capability, an elevation always expires
  and always grants something, and one person holds one live elevation.

The schema half runs inside a temporary PostgreSQL schema that is dropped at
the end, with `app_users` and `organizations` stubbed. It writes nothing to the
real tables.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from Backend.authz import engine, registry as R  # noqa: E402
from Backend.authz.principal import Principal  # noqa: E402
from Backend.db import db_cursor, execute, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.scratchpad.authz_fixture import Suite  # noqa: E402

#: The nine as they stood before the Command Center, and which of them needed
#: the `admin` role. Written out rather than imported: the point is to compare
#: today's registry against history, and importing today's values would make
#: the comparison vacuous.
ORIGINAL = (
    "platform.corpus.review", "platform.settings.manage", "platform.share.extend",
    "platform.admin.view", "platform.commercial.manage", "platform.provisioning.run",
    "platform.support.request", "platform.support.approve", "platform.retention.manage",
)
ORIGINAL_ADMIN = frozenset({
    "platform.settings.manage", "platform.commercial.manage", "platform.provisioning.run",
    "platform.support.approve", "platform.retention.manage",
})

BOX = "platform_governance_check"
SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "platform_governance.sql"


def staffer(role: str, grants: frozenset | None = None) -> Principal:
    """A platform principal with its grant cache pre-seeded, so the engine's
    decision is measured without reaching the database."""
    p = Principal(kind="user", user_id=1, platform_role=role)
    object.__setattr__(p, "_grants", grants if grants is not None else frozenset())
    return p


def refused(sql: str) -> str | None:
    """Run something that must fail. Returns the error, or None if it slipped
    through — which is the failure this function is looking for."""
    try:
        execute(f"SET search_path TO {BOX}")
        execute(sql)
        return None
    except Exception as exc:  # noqa: BLE001 - whatever the server said is the evidence
        return str(exc).split("\n")[0]


def main() -> None:
    s = Suite("platform_governance_check")
    new = [c for c in R.PLATFORM_CAPABILITIES if c not in ORIGINAL]

    # Two-factor is a separate gate with its own suite; switching it off here
    # keeps this measuring the grant question rather than the MFA question.
    original_mfa = engine.staff_mfa_missing
    engine.staff_mfa_missing = lambda p: False  # type: ignore[assignment]

    try:
        s.section("the vocabulary grew without anything being renamed")
        for cap in ORIGINAL:
            s.check(f"{cap} still exists", cap in R.PLATFORM_CAPABILITIES)
        for cap in ORIGINAL:
            was, now = cap in ORIGINAL_ADMIN, cap in R.PLATFORM_ADMIN_CAPABILITIES
            s.check(f"{cap} still needs {'admin' if was else 'staff'}", was == now,
                    f"was {'admin' if was else 'staff'}, now {'admin' if now else 'staff'}")
        s.check("the set grew", len(new) > 0, str(len(new)))
        s.check("no duplicates", len(set(R.PLATFORM_CAPABILITIES)) == len(R.PLATFORM_CAPABILITIES))
        s.check("every key reads platform.<domain>.<action>",
                all(c.startswith("platform.") and c.count(".") == 2 for c in R.PLATFORM_CAPABILITIES),
                str([c for c in R.PLATFORM_CAPABILITIES if c.count(".") != 2]))
        s.check("no catch-all capability exists",
                not any(c in R.PLATFORM_CAPABILITIES
                        for c in ("platform.admin.manage", "platform.all", "platform.manage.all")))
        s.check("step-up and approval sets name only real capabilities",
                not (set(R.PLATFORM_STEP_UP) | set(R.PLATFORM_NEEDS_APPROVAL))
                - set(R.PLATFORM_CAPABILITIES),
                str(sorted((set(R.PLATFORM_STEP_UP) | set(R.PLATFORM_NEEDS_APPROVAL))
                           - set(R.PLATFORM_CAPABILITIES))))
        s.check("the deciding half of a two-person pair is not itself gated on approval",
                not {"platform.support.approve", "platform.refund.approve"}
                & set(R.PLATFORM_NEEDS_APPROVAL))
        s.check("anything needing approval also needs the admin role",
                set(R.PLATFORM_NEEDS_APPROVAL) <= set(R.PLATFORM_ADMIN_CAPABILITIES),
                str(sorted(set(R.PLATFORM_NEEDS_APPROVAL) - set(R.PLATFORM_ADMIN_CAPABILITIES))))
        # The invariant with teeth is the third clause: no `platform.*` key may
        # leak into the tenant capability space. The two counts are a tripwire
        # for an accidental addition, so they move only with a deliberate one —
        # 16 became 19 when the notification programme added `client.message`,
        # `client.manage` and `integration.manage`. If you are updating this
        # number, check you meant to add a tenant capability.
        s.check("the other key spaces are untouched",
                len(R.CAPABILITIES) == 19 and len(R.ALLOWANCES) == 9
                and not any(c.startswith("platform.") for c in R.CAPABILITIES),
                f"{len(R.CAPABILITIES)} capabilities, {len(R.ALLOWANCES)} allowances")

        s.section("a platform role alone carries no Command Center capability")
        for role in ("staff", "admin"):
            held = [c for c in new if engine.authorize_capability(staffer(role), c).allowed]
            s.check(f"a plain '{role}' account holds none of the {len(new)} new capabilities",
                    not held, f"holds {len(held)}: {held[:5]}")
        s.check("and the refusal says a grant is what is missing",
                engine.authorize_capability(staffer("admin"),
                                            "platform.users.suspend").reason == "PLATFORM_GRANT_REQUIRED")
        s.check("every new capability is declared as needing a grant",
                set(new) == set(R.PLATFORM_GRANTED_CAPABILITIES),
                str(sorted(set(new) ^ set(R.PLATFORM_GRANTED_CAPABILITIES))))
        s.check("none of the nine originals needs one, so no live account loses access",
                not (set(ORIGINAL) & set(R.PLATFORM_GRANTED_CAPABILITIES)))

        s.section("a grant is specific, and scoped")
        one = staffer("admin", frozenset({("platform.users.suspend", None)}))
        s.check("the granted capability is allowed",
                engine.authorize_capability(one, "platform.users.suspend").allowed)
        s.check("a neighbouring capability is not",
                not engine.authorize_capability(one, "platform.users.restrict").allowed)
        s.check("a far more dangerous one is not",
                not engine.authorize_capability(one, "platform.staff.manage").allowed)
        scoped = staffer("admin", frozenset({("platform.users.suspend", 42)}))
        s.check("a grant bound to one organization works there",
                scoped.holds_platform("platform.users.suspend", 42))
        s.check("…and nowhere else", not scoped.holds_platform("platform.users.suspend", 99))
        s.check("…and not platform-wide", not scoped.holds_platform("platform.users.suspend", None))
        s.check("a platform-wide grant answers for any organization",
                staffer("admin", frozenset({("platform.users.suspend", None)}))
                .holds_platform("platform.users.suspend", 42))
        s.check("the admin-role gate still applies on top of a grant",
                not engine.authorize_capability(
                    staffer("staff", frozenset({("platform.users.suspend", None)})),
                    "platform.users.suspend").allowed)
        s.check("a customer account holds none of them",
                not any(engine.authorize_capability(Principal(kind="user", user_id=2), c).allowed
                        for c in new))
    finally:
        engine.staff_mfa_missing = original_mfa  # type: ignore[assignment]

    # -----------------------------------------------------------------------
    s.section("the schema applies, twice, and the database enforces the rules")
    # -----------------------------------------------------------------------
    init_pool()
    sql = SCHEMA.read_text(encoding="utf-8")
    execute(f"DROP SCHEMA IF EXISTS {BOX} CASCADE")
    execute(f"CREATE SCHEMA {BOX}")
    try:
        execute(f"SET search_path TO {BOX}")
        execute("CREATE TABLE app_users (id BIGSERIAL PRIMARY KEY)")
        execute("CREATE TABLE organizations (id BIGSERIAL PRIMARY KEY)")
        execute("INSERT INTO app_users DEFAULT VALUES")   # 1, the requester
        execute("INSERT INTO app_users DEFAULT VALUES")   # 2, a second person

        execute(f"SET search_path TO {BOX}")
        execute(sql)
        execute(f"SET search_path TO {BOX}")
        execute(sql)
        s.check("it applies twice without error — re-runnable, as the folder requires", True)

        present = {r["table_name"] for r in fetch_all(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", [BOX])}
        for want in ("platform_roles", "platform_role_capabilities", "platform_staff_roles",
                     "platform_capability_grants", "approval_requests", "approval_events",
                     "privilege_elevations", "step_up_events"):
            s.check(f"{want} exists", want in present)
        s.check("the eight role templates seeded once, not twice",
                fetch_one("SELECT count(*) AS n FROM platform_roles")["n"] == 8)

        s.section("nobody grants themselves a capability")
        err = refused("INSERT INTO platform_capability_grants "
                      "(user_id, capability, granted_by) VALUES (1, 'platform.users.suspend', 1)")
        s.check("a self-grant is refused", err is not None)
        s.check("…by the database, not by the caller",
                bool(err and "grant_no_self_grant" in err))
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO platform_capability_grants "
                "(user_id, capability, granted_by) VALUES (1, 'platform.users.suspend', 2)")
        s.check("someone else granting it works",
                fetch_one("SELECT count(*) AS n FROM platform_capability_grants")["n"] == 1)
        s.check("the same grant twice is refused",
                refused("INSERT INTO platform_capability_grants "
                        "(user_id, capability, granted_by) VALUES (1, 'platform.users.suspend', 2)")
                is not None)
        s.check("a borrowed capability must expire",
                refused("INSERT INTO platform_capability_grants "
                        "(user_id, capability, granted_by, source) "
                        "VALUES (1, 'platform.refund.approve', 2, 'elevation')") is not None,
                "an elevation with no expiry was accepted")
        s.check("a grant that claims to come from a role must name one",
                refused("INSERT INTO platform_capability_grants "
                        "(user_id, capability, granted_by, source) "
                        "VALUES (1, 'platform.audit.read', 2, 'role')") is not None,
                "a role grant with no role was accepted")

        s.section("nobody approves their own request")
        execute(f"SET search_path TO {BOX}")
        execute("""INSERT INTO approval_requests
                   (capability, action, payload, payload_hash, requested_by, reason, expires_at)
                   VALUES ('platform.refund.request', 'billing.refund', '{"amount": 500}'::jsonb,
                           'deadbeef', 1, 'duplicate charge', NOW() + INTERVAL '1 day')""")
        err = refused("UPDATE approval_requests SET status='approved', decided_by=1, decided_at=NOW()")
        s.check("the requester cannot decide their own", err is not None)
        s.check("…by the database", bool(err and "approval_no_self_decision" in err))
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE approval_requests SET status='approved', decided_by=2, decided_at=NOW()")
        row = fetch_one("SELECT status, decided_by FROM approval_requests")
        s.check("a different person can", row["status"] == "approved" and row["decided_by"] == 2)
        s.check("a decision cannot be half-written",
                refused("UPDATE approval_requests SET decided_at = NULL") is not None)

        s.section("an elevation is bounded")
        # `array_length(a, 1)` is NULL for an empty array, and a CHECK that
        # evaluates to NULL passes — the first version of this constraint did
        # accept an elevation granting nothing. `cardinality` returns 0.
        s.check("an elevation granting no capability is refused",
                refused("INSERT INTO privilege_elevations (user_id, capabilities, reason, expires_at) "
                        "VALUES (1, '{}', 'nothing', NOW() + INTERVAL '1 hour')") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO privilege_elevations (user_id, capabilities, reason, expires_at) "
                "VALUES (1, '{platform.users.suspend}', 'incident 42', NOW() + INTERVAL '1 hour')")
        s.check("a second live elevation for one person is refused",
                refused("INSERT INTO privilege_elevations (user_id, capabilities, reason, expires_at) "
                        "VALUES (1, '{platform.refund.approve}', 'again', NOW() + INTERVAL '1 h')")
                is not None)
        s.check("nobody approves their own elevation",
                refused("UPDATE privilege_elevations SET approved_by = 1 WHERE user_id = 1")
                is not None)

        s.section("an approval is bound to the exact action it approved")
        execute(f"SET search_path TO {BOX}")
        execute("DELETE FROM approval_requests")
        execute("""INSERT INTO approval_requests
                   (capability, action, payload, requested_by, reason, impact_summary, expires_at)
                   VALUES ('platform.refund.request', 'billing.refund',
                           '{"amount": 500, "currency": "INR"}'::jsonb, 1,
                           'duplicate charge on the October invoice',
                           'Refunds 500 INR to the customer.', NOW() + INTERVAL '1 day')""")
        stored = fetch_one("SELECT payload_hash FROM approval_requests")["payload_hash"]
        s.check("the hash is generated, not supplied", bool(stored) and len(stored) == 64, stored)

        # The executor recomputes the hash over what it is about to run. The
        # same payload must match; a changed one must not.
        same = fetch_one(
            """SELECT count(*) AS n FROM approval_requests
               WHERE payload_hash = encode(sha256(convert_to(
                   action || E'\\x1f' || ('{"amount": 500, "currency": "INR"}'::jsonb)::text,
                   'UTF8')), 'hex')""")["n"]
        s.check("the same payload matches", same == 1)
        other = fetch_one(
            """SELECT count(*) AS n FROM approval_requests
               WHERE payload_hash = encode(sha256(convert_to(
                   action || E'\\x1f' || ('{"amount": 5000, "currency": "INR"}'::jsonb)::text,
                   'UTF8')), 'hex')""")["n"]
        s.check("one digit more and it matches nothing", other == 0)
        reordered = fetch_one(
            """SELECT count(*) AS n FROM approval_requests
               WHERE payload_hash = encode(sha256(convert_to(
                   action || E'\\x1f' || ('{"currency": "INR", "amount": 500}'::jsonb)::text,
                   'UTF8')), 'hex')""")["n"]
        s.check("key order does not change the hash, so a reserialized payload still matches",
                reordered == 1)

        s.check("the payload cannot be edited at all",
                refused("UPDATE approval_requests SET payload = '{\"amount\": 1}'::jsonb")
                is not None)
        s.check("nor the action it approves",
                refused("UPDATE approval_requests SET action = 'billing.credit'") is not None)
        s.check("nor who asked",
                refused("UPDATE approval_requests SET requested_by = 2") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE approval_requests SET status='approved', decided_by=2, decided_at=NOW()")
        s.check("…but a decision still writes, which is what an approval's life consists of",
                fetch_one("SELECT status FROM approval_requests")["status"] == "approved")
        execute(f"SET search_path TO {BOX}")
        execute("UPDATE approval_requests SET status='executed', executed_at=NOW()")
        s.check("…and so does its execution", True)

        s.section("step-up is single use, and bound to one capability")
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO step_up_events (user_id, method, capability, expires_at) "
                "VALUES (1, 'password', 'platform.users.suspend', NOW() + INTERVAL '5 minutes')")
        # The spend has to actually commit, or the next one finds the proof
        # still unspent and the test proves nothing. `fetch_one` does not
        # commit — it is a read helper — which is exactly how the first version
        # of this section passed a check it should have failed.
        def spend(capability: str) -> bool:
            """The compare-and-set `stepup.consume` runs, committed."""
            with db_cursor(commit=True) as cur:
                cur.execute(f"SET search_path TO {BOX}")
                cur.execute(
                    """
                    UPDATE step_up_events SET consumed_at = NOW(), consumed_for = %s
                     WHERE id = (SELECT id FROM step_up_events
                                  WHERE user_id = 1 AND capability = %s
                                    AND consumed_at IS NULL AND expires_at > NOW()
                                  ORDER BY id DESC LIMIT 1 FOR UPDATE)
                    RETURNING id
                    """,
                    [capability, capability],
                )
                return cur.fetchone() is not None

        s.check("the proof is spent once", spend("platform.users.suspend"))
        s.check("and cannot be spent twice", not spend("platform.users.suspend"))
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO step_up_events (user_id, method, capability, expires_at) "
                "VALUES (1, 'password', 'platform.audit.export', NOW() + INTERVAL '5 minutes')")
        s.check("a proof taken for one capability cannot be spent on another",
                not spend("platform.users.suspend"))
        s.check("…while the one it was taken for still works",
                spend("platform.audit.export"))
        s.check("a window longer than fifteen minutes is refused",
                refused("INSERT INTO step_up_events (user_id, method, expires_at) "
                        "VALUES (1, 'password', NOW() + INTERVAL '2 hours')") is not None)

        s.section("step-up records only a method it knows")
        s.check("an unknown method is refused",
                refused("INSERT INTO step_up_events (user_id, method, expires_at) "
                        "VALUES (1, 'vibes', NOW() + INTERVAL '5 minutes')") is not None)

        s.section("an organization's profile does not touch the engine's own discriminator")
        execute(f"SET search_path TO {BOX}")
        execute("CREATE TABLE teams (id BIGSERIAL PRIMARY KEY)")
        execute("INSERT INTO organizations DEFAULT VALUES")   # 1
        execute("INSERT INTO organizations DEFAULT VALUES")   # 2
        profiles = (Path(__file__).resolve().parents[1] / "schema" / "organization_profiles.sql"
                    ).read_text(encoding="utf-8")
        execute(f"SET search_path TO {BOX}")
        execute(profiles)
        execute(f"SET search_path TO {BOX}")
        execute(profiles)
        s.check("organization_profiles.sql applies twice", True)
        s.check("a sector outside the four ecosystems is refused",
                refused("INSERT INTO organization_profiles (organization_id, sector) "
                        "VALUES (1, 'astrology')") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO organization_profiles (organization_id, sector, subtype) "
                "VALUES (1, 'ca', 'ca_firm')")
        s.check("a CA firm can be classified before the CA modules exist",
                fetch_one("SELECT sector FROM organization_profiles")["sector"] == "ca")
        s.check("a half-written domain verification is refused",
                refused("INSERT INTO organization_domains (organization_id, domain, verified_at) "
                        "VALUES (1, 'example.com', NOW())") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO organization_domains (organization_id, domain) VALUES (1, 'Example.com')")
        s.check("the same domain claimed twice by one organization is refused",
                refused("INSERT INTO organization_domains (organization_id, domain) "
                        "VALUES (1, 'example.com')") is not None)
        execute(f"SET search_path TO {BOX}")
        execute("INSERT INTO organization_domains (organization_id, domain) VALUES (2, 'example.com')")
        s.check("…but two organizations may both claim it, which is a question for a human",
                fetch_one("SELECT count(*) AS n FROM organization_domains "
                          "WHERE lower(domain) = 'example.com'")["n"] == 2)
    finally:
        execute("SET search_path TO public")
        execute(f"DROP SCHEMA IF EXISTS {BOX} CASCADE")

    # -----------------------------------------------------------------------
    # The route layer, which is what was missing until the audit found it.
    #
    # The database rules above are thorough and were never the gap: eight
    # capabilities raised approval requests that no route could answer, so the
    # separation of duties they enforce was a dead end rather than a workflow.
    # These checks measure what the route adds on top of the engine, because
    # the engine cannot see any of it: that an approver also holds the
    # capability being approved, that an unrecognised capability cannot be
    # decided at all, and that presence is proved where the action demands it.
    # -----------------------------------------------------------------------
    s.section("the second person's door checks more than the power to decide")

    from Backend.governance import router as door

    demanded: list[str] = []
    stepped_up: list[str] = []
    decided: list[str] = []
    held: set[str] = set()

    class Refused(Exception):
        pass

    def fake_require(capability, who=None):
        demanded.append(capability)
        if capability not in held:
            raise Refused(capability)

    original = (door.guard.require_capability, door.approvals.detail,
                door.approvals.decide, door.stepup.require, door._current)
    try:
        door.guard.require_capability = fake_require                      # type: ignore[assignment]
        door.stepup.require = lambda a, c, **kw: stepped_up.append(c)     # type: ignore[assignment]
        door.approvals.decide = (                                         # type: ignore[assignment]
            lambda a, uid, **kw: decided.append(uid) or {"uid": uid, "status": "approved"})
        door._current = lambda: staffer("admin")                          # type: ignore[assignment]

        def request_row(capability, requested_by=7):
            return {"uid": "u-1", "capability": capability, "requested_by": requested_by,
                    "action": "users.suspend", "payload": {}, "status": "requested"}

        # 1. An approver who cannot perform the action cannot approve it.
        door.approvals.detail = lambda uid: request_row("platform.users.suspend")
        held = {"platform.approvals.decide"}
        demanded.clear(); decided.clear()
        try:
            door.decide("u-1", door.Decision(approve=True, reason="Looks right to me."))
            reached = True
        except Refused:
            reached = False
        s.check("approving needs the reviewing capability and the action's own",
                not reached and demanded == ["platform.approvals.decide",
                                             "platform.users.suspend"],
                str(demanded))
        s.check("…and the decision never reached the engine", decided == [], str(decided))

        # 2. Holding both is what lets it through.
        held = {"platform.approvals.decide", "platform.users.suspend"}
        demanded.clear(); decided.clear(); stepped_up.clear()
        door.decide("u-1", door.Decision(approve=True, reason="Agreed, the account is abusive."))
        s.check("holding both decides it", decided == ["u-1"], str(decided))
        s.check("suspending asks the approver to prove they are present",
                stepped_up == ["platform.users.suspend"], str(stepped_up))

        # 3. A capability the registry does not know cannot be decided at all.
        #    Without this the second gate is meaningless, because a row naming
        #    nothing real would sail past a check for "a capability".
        door.approvals.detail = lambda uid: request_row("platform.made.up")
        held = {"platform.approvals.decide", "platform.made.up"}
        demanded.clear(); decided.clear()
        err = Suite.raises(door.decide, "u-1",
                           door.Decision(approve=True, reason="Trying an unknown capability."))
        s.check("a request naming an unknown capability is refused, not decided",
                getattr(err, "status_code", None) == 409, f"{type(err).__name__}: {err}")
        s.check("…and that refusal happened before the engine was called",
                decided == [], str(decided))

        # 4. An action that needs no step-up does not ask for one.
        door.approvals.detail = lambda uid: request_row("platform.orgs.lifecycle")
        held = {"platform.approvals.decide", "platform.orgs.lifecycle"}
        stepped_up.clear(); decided.clear()
        door.decide("u-1", door.Decision(approve=True, reason="The firm asked to be archived."))
        needs = "platform.orgs.lifecycle" in R.PLATFORM_STEP_UP
        s.check("step-up is asked for exactly when the capability demands it",
                bool(stepped_up) == needs, f"stepped_up={stepped_up}, in step-up set={needs}")

        # 5. Reading somebody else's request needs the power to act on it.
        door.approvals.detail = lambda uid: request_row("platform.users.suspend",
                                                        requested_by=999)
        held = {"platform.admin.view"}
        err = Suite.raises(door.one, "u-1")
        s.check("a request you did not raise and cannot decide is not readable",
                getattr(err, "status_code", None) == 403, f"{type(err).__name__}: {err}")

        # 6. …and your own always is, because following an action you started
        #    is not the same power as answering it.
        mine = staffer("staff")
        door._current = lambda: mine                                      # type: ignore[assignment]
        door.approvals.detail = lambda uid: request_row("platform.users.suspend",
                                                        requested_by=mine.user_id)
        row = door.one("u-1")
        s.check("your own request is readable without the power to decide it",
                row["uid"] == "u-1")
    finally:
        (door.guard.require_capability, door.approvals.detail, door.approvals.decide,
         door.stepup.require, door._current) = original

    s.finish()


if __name__ == "__main__":
    main()
