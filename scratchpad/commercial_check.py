"""Money out needs two people, and free access always ends.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/commercial_check.py

A refund is the only action in this system that moves money outward and the
only one that cannot be undone by reversing it. So it is the one tested
hardest, end to end against the real provider interface:

* one person asks, a **different** person agrees — refused in Python, in the
  UPDATE's WHERE clause and by a table CHECK, all three measured here;
* a refund cannot exceed what the payment captured less what has already been
  returned, counted under an advisory lock;
* the facts that decide the money are frozen after the request, so an approved
  refund cannot be edited into a larger one;
* the same refund sent twice reaches the provider once, by its idempotency key;
* a provider that does not answer leaves the refund `processing` — never
  guessed into success or failure, because the money may have moved.

And complimentary access:

* always bounded, one live grant per workspace, and the previous plan written
  down at the time;
* when it ends the previous plan comes back — **unless** the entitlement has
  changed since, in which case it is left alone. A customer who bought a paid
  plan during a free month must not be silently downgraded, and that is the case
  this suite spends the most effort on.

## About the tables

`schema/platform_commercial.sql` is the user's to apply. If it is already
applied this suite uses the real tables and leaves them alone. If it is not,
the suite applies it, runs, and **drops both tables and their functions again**
— so the money paths are genuinely exercised either way. The file creates two
new tables and attaches triggers to nothing else, so there is nothing of anybody
else's for it to touch.

Self-cleaning.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from authz_fixture import PASSWORD, Fixture, Suite  # noqa: E402

from Backend.authz import entitlements, registry as R  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.billing import fake_provider  # noqa: E402
from Backend.billing.provider import ProviderError  # noqa: E402
from Backend.commercial import grants, reads, refunds  # noqa: E402
from Backend.commercial.grants import GrantError  # noqa: E402
from Backend.commercial.refunds import RefundError  # noqa: E402
from Backend.db import db_cursor, execute, fetch_all, fetch_one, init_pool, table_exists  # noqa: E402
from Backend.notifications.operator import KINDS as OPERATOR_KINDS  # noqa: E402
from Backend.notifications.security import KINDS  # noqa: E402
from Backend.security.stepup import StepUpRequired  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_commercial.sql"
TABLES = ("billing_refunds", "billing_refund_events", "complimentary_grants")


def staff(fx: Fixture, user, *capabilities: str):
    """A platform admin holding exactly the named capabilities."""
    p = fx.principal(user, user.personal_id)
    object.__setattr__(p, "_grants", frozenset((c, None) for c in capabilities))
    return p


def refused(sql: str, params=None) -> str | None:
    """Run something that must fail. Returns the error, or None if it slipped
    through — which is the failure this function is looking for."""
    try:
        execute(sql, params or [])
        return None
    except Exception as exc:  # noqa: BLE001 - whatever the server said is the evidence
        return str(exc).split("\n")[0]


def payment_for(fx: Fixture, org, *, amount_paise: int, sub: dict | None = None) -> dict:
    """A captured payment, in the provider and in our own record.

    Through `fake_provider.pay`, so the payment the refund will be made against
    is one the provider actually holds — the refund path is then the real one
    end to end, with no stub in the middle.

    `sub` reuses an existing subscription. An organization may have only one
    live subscription (`billing_subscriptions_live_idx`), and several payments
    against one subscription is what a renewal actually looks like.
    """
    sub = sub or fx.subscription(org, code="firm_monthly", status="active")
    paid = fake_provider.pay(sub["provider_subscription_id"], amount_paise=amount_paise)
    row = execute(
        """
        INSERT INTO billing_payments (subscription_id, organization_id, provider, mode,
                                      provider_payment_id, amount_paise, currency, status, paid_at)
        VALUES ((SELECT id FROM billing_subscriptions WHERE subscription_uid::text = %s),
                %s, 'razorpay', 'test', %s, %s, 'INR', 'captured', NOW())
        RETURNING id, provider_payment_id
        """,
        [sub["uid"], org.id, paid["payment_id"], amount_paise], returning=True)[0]
    return {**dict(row), "subscription": sub}


def age_grant(uid: str) -> None:
    """Move a grant's expiry into the past.

    `expires_at` is frozen by `fn_complimentary_grants_frozen`, deliberately: a
    grant is not extended or shortened, it is revoked and granted again, so
    there are two records and two decisions. Time cannot be moved in a test, so
    the row is aged with that trigger momentarily disabled — and the trigger's
    own rule is checked on its own, below, with it enabled.
    """
    execute("ALTER TABLE complimentary_grants DISABLE TRIGGER trg_complimentary_grants_frozen")
    try:
        # Both dates move, because `grant_bounded` requires the expiry to be
        # after the grant — so the row reads as what it is pretending to be: a
        # grant made a month ago that ran out an hour ago.
        execute("UPDATE complimentary_grants SET granted_at = NOW() - INTERVAL '31 days', "
                "expires_at = NOW() - INTERVAL '1 hour' WHERE grant_uid::text = %s", [uid])
    finally:
        execute("ALTER TABLE complimentary_grants ENABLE TRIGGER trg_complimentary_grants_frozen")


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("commercial")
    fx = Fixture()
    init_pool()
    fake_provider.reset()
    applied_here = False

    try:
        # -------------------------------------------------------------------
        s.section("static: no float, no rupees, and no way round the pair")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "commercial" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("refunds", "grants", "reads", "router")}
        joined = "\n".join(sources.values())
        s.check("no amount is ever a float",
                not re.search(r"\bfloat\(", joined) and "Decimal" not in joined)
        s.check("no amount is ever divided into rupees",
                not re.search(r"/\s*100\b", joined) and "amount_rupees" not in joined)
        s.check("every amount field is named for what it holds",
                joined.count("amount_paise") > 5)
        actors = []
        for name in ("refunds", "grants"):
            for match in re.finditer(r"^def ([a-z_]+)\(actor", sources[name], re.MULTILINE):
                body = sources[name][match.start():]
                cut = body.find("\ndef ", 1)
                body = body[:cut if cut > 0 else len(body)]
                if "sensitive.perform(" not in body and match.group(1) != "cancel":
                    actors.append(f"{name}.{match.group(1)}")
        s.check("every action that takes an actor goes through sensitive.perform",
                not actors, str(actors))
        s.check("withdrawing your own request is the one exception, and it is gated on the "
                "requester being the actor, not on a capability alone",
                "requested_by = %s" in sources["refunds"])
        TENANT = re.compile(r"\bworkspace_(documents|document_chunks|artifacts|sessions|messages|"
                            r"matters|events|practice_items)\b")
        s.check("the commercial record reads no workspace table and imports no matter module",
                not TENANT.search(joined) and "Backend.casespace" not in joined)

        s.section("the registry says what a refund needs")
        s.check("asking for a refund is its own capability",
                "platform.refund.request" in R.PLATFORM_CAPABILITIES)
        s.check("deciding one is a different capability",
                "platform.refund.approve" in R.PLATFORM_CAPABILITIES)
        s.check("both need a grant, not just a platform role",
                {"platform.refund.request", "platform.refund.approve"}
                <= set(R.PLATFORM_GRANTED_CAPABILITIES))
        s.check("deciding needs step-up, so an approver proves who they are",
                "platform.refund.approve" in R.PLATFORM_STEP_UP)
        s.check("asking does not go through the generic approval engine, because the refund record "
                "is itself the pair",
                "platform.refund.request" not in R.PLATFORM_NEEDS_APPROVAL)
        s.check("…and that is written down rather than left to be inferred",
                "platform.refund.request" in R.PLATFORM_OWN_PAIR
                and "platform.support.request" in R.PLATFORM_OWN_PAIR)
        s.check("granting free access is its own capability, apart from the price list",
                "platform.grants.manage" in R.PLATFORM_CAPABILITIES
                and "platform.grants.manage" in R.PLATFORM_STEP_UP
                and "platform.grants.manage" in R.PLATFORM_GRANTED_CAPABILITIES)
        s.check("the customer is told when money comes back",
                "refund_issued" in KINDS and KINDS["refund_issued"][0] == "billing")
        s.check("and the staff are told there is one to decide",
                "refund_requested" in OPERATOR_KINDS)

        # -------------------------------------------------------------------
        s.section("the provider returns money, and refuses to do it twice")
        # -------------------------------------------------------------------
        # The fake provider is this deployment's configured provider. It holds
        # the captured amount and what has been returned, so these are the real
        # provider rules, not a stub that always says yes.
        paid = fake_provider.pay("sub_probe_1", amount_paise=10_000)
        provider = fake_provider.FakeProvider()
        first = provider.refund_payment(paid["payment_id"], amount_paise=4_000,
                                        idempotency_key="key-a", notes={})
        s.check("a partial refund goes through", first.status == "processed"
                and first.amount_paise == 4_000)
        again = provider.refund_payment(paid["payment_id"], amount_paise=4_000,
                                        idempotency_key="key-a", notes={})
        s.check("the same idempotency key returns the same refund, not a second one",
                again.id == first.id)
        err = Suite.raises(provider.refund_payment, paid["payment_id"], amount_paise=7_000,
                           idempotency_key="key-b", notes={})
        s.check("more than is left on the payment is refused by the provider",
                isinstance(err, ProviderError), f"{type(err).__name__}: {err}")
        provider.refund_payment(paid["payment_id"], amount_paise=6_000,
                                idempotency_key="key-c", notes={})
        s.check("returning the whole payment marks it refunded at the provider",
                provider.fetch_payment(paid["payment_id"]).status == "refunded")

        # -------------------------------------------------------------------
        s.section("without the schema, a refund is refused rather than attempted")
        # -------------------------------------------------------------------
        boss = fx.user("Boss")
        asker = fx.user("Asker")
        approver = fx.user("Approver")
        fx.platform_staff(asker, "admin")
        fx.platform_staff(approver, "admin")
        firm = fx.firm("Commercial Firm", owner=boss)
        payment = payment_for(fx, firm, amount_paise=100_000)

        requester = staff(fx, asker, "platform.refund.request")
        decider = staff(fx, approver, "platform.refund.approve")
        granter = staff(fx, asker, "platform.grants.manage")
        reader = staff(fx, asker, "platform.billing.read")

        if not table_exists("billing_refunds"):
            err = Suite.raises(refunds.request, requester,
                               provider_payment_id=payment["provider_payment_id"],
                               amount_paise=1_000,
                               reason="The firm was charged twice for the same month.")
            s.check("a refund with nowhere to record it is refused, not sent",
                    isinstance(err, RefundError) and err.status == 501, str(err))
            s.check("…and the refusal says why that is the safe answer",
                    "money gone" in str(err))
            err = Suite.raises(grants.grant, granter, firm.uid, plan_code="firm_annual", days=30,
                               reason="Goodwill while we sort out their migration.",
                               password=PASSWORD)
            s.check("so is a complimentary grant",
                    isinstance(err, GrantError) and err.status == 501, str(err))
            execute(SCHEMA.read_text(encoding="utf-8"))
            applied_here = True
            s.check("the schema applies", table_exists("billing_refunds"))
            execute(SCHEMA.read_text(encoding="utf-8"))
            s.check("…twice, as the folder requires", table_exists("complimentary_grants"))
        else:
            s.check("the schema is already applied on this deployment, so the real tables are used",
                    True)

        # -------------------------------------------------------------------
        s.section("the database refuses what Python should never ask")
        # -------------------------------------------------------------------
        base = ("INSERT INTO billing_refunds (payment_id, organization_id, amount_paise, provider, "
                "mode, reason, requested_by, idempotency_key) VALUES (%s, %s, %s, 'razorpay', "
                "'test', %s, %s, %s)")
        s.check("a refund of nothing is refused",
                refused(base, [payment["id"], firm.id, 0, "A reason long enough to be a sentence.",
                               asker.id, "k1"]) is not None)
        s.check("a refund with no real reason is refused",
                refused(base, [payment["id"], firm.id, 100, "too short", asker.id, "k2"])
                is not None)
        s.check("a refund approved by whoever asked for it is refused by the database",
                refused("INSERT INTO billing_refunds (payment_id, organization_id, amount_paise, "
                        "provider, mode, reason, requested_by, idempotency_key, status, decided_by, "
                        "decided_at) VALUES (%s, %s, 100, 'razorpay', 'test', %s, %s, 'k3', "
                        "'approved', %s, NOW())",
                        [payment["id"], firm.id, "A reason long enough to be a sentence.",
                         asker.id, asker.id]) is not None)
        s.check("an approved refund with nobody named as the approver is refused",
                refused("INSERT INTO billing_refunds (payment_id, organization_id, amount_paise, "
                        "provider, mode, reason, requested_by, idempotency_key, status) "
                        "VALUES (%s, %s, 100, 'razorpay', 'test', %s, %s, 'k4', 'approved')",
                        [payment["id"], firm.id, "A reason long enough to be a sentence.",
                         asker.id]) is not None)

        # -------------------------------------------------------------------
        s.section("asking, and the pair that has to agree")
        # -------------------------------------------------------------------
        left = refunds.remaining(payment["provider_payment_id"])
        s.check("the whole payment is refundable to begin with",
                left["remaining_paise"] == 100_000 and left["refundable"] is True)
        asked = refunds.request(requester, provider_payment_id=payment["provider_payment_id"],
                                amount_paise=30_000,
                                reason="The firm was charged twice for the same month.")
        s.check("a refund can be asked for", asked["status"] == "requested")
        s.check("…and it is visibly test-mode, because the payment was",
                asked["mode"] == "test")
        s.check("the amount is held against the payment at once, so two people cannot both be "
                "approved for all of it",
                refunds.remaining(payment["provider_payment_id"])["remaining_paise"] == 70_000)
        s.check("the staff are told there is one to decide",
                bool(fetch_one("SELECT 1 AS found FROM notifications WHERE entity_uid = %s "
                               "AND entity_type = 'refund'", [asked["uid"]])))

        err = Suite.raises(refunds.decide, staff(fx, asker, "platform.refund.approve"),
                          asked["uid"], approve=True,
                          reason="Approving the double charge refund myself.", password=PASSWORD)
        s.check("whoever asked cannot approve it",
                isinstance(err, RefundError) and err.code == "self_decision", str(err))
        s.check("…and the refusal says why rather than just refusing",
                "point of the pair" in str(err))
        s.check("the refund is still waiting",
                refunds.detail(asked["uid"])["status"] == "requested")

        err = Suite.raises(refunds.decide, decider, asked["uid"], approve=True,
                           reason="Confirmed the duplicate charge in the provider dashboard.")
        s.check("approving without proving who you are is refused",
                isinstance(err, StepUpRequired), f"{type(err).__name__}: {err}")

        done = refunds.decide(decider, asked["uid"], approve=True,
                              reason="Confirmed the duplicate charge in the provider dashboard.",
                              password=PASSWORD)
        s.check("a different person approves it and the money goes back",
                done["status"] == "refunded", str(done))
        s.check("…with the provider's own refund id recorded",
                bool(done.get("provider_refund_id")))
        detail = refunds.detail(asked["uid"])
        s.check("the record names both people, and they are not the same person",
                detail["requested_by"] == asker.email and detail["decided_by"] == approver.email)
        s.check("every step is kept, in order",
                [e["event"] for e in detail["events"]][:4]
                == ["requested", "approved", "sent", "refunded"],
                str([e["event"] for e in detail["events"]]))
        s.check("the customer is told the money is on its way back",
                bool(fetch_one("SELECT 1 AS found FROM notifications WHERE organization_id = %s "
                               "AND title = %s", [firm.id, KINDS["refund_issued"][1]])))

        s.section("what cannot be refunded twice, or edited afterwards")
        s.check("sending it again does nothing",
                refunds.execute(asked["uid"])["sent"] is False)
        s.check("the amount cannot be edited after the request",
                refused("UPDATE billing_refunds SET amount_paise = 90000 WHERE refund_uid::text = %s",
                        [asked["uid"]]) is not None)
        s.check("…nor which payment it is against",
                refused("UPDATE billing_refunds SET payment_id = 0 WHERE refund_uid::text = %s",
                        [asked["uid"]]) is not None)
        s.check("a step in the record cannot be rewritten",
                refused("UPDATE billing_refund_events SET event = 'nothing'") is not None)
        s.check("nor removed while the refund it describes still exists",
                refused("DELETE FROM billing_refund_events") is not None)
        # The exception that has to exist. A trigger refusing every DELETE
        # would make its own parent undeletable, because `ON DELETE CASCADE` is
        # a delete against the child — and an organization with a refund
        # against it could then never be erased. Measured rather than assumed,
        # because it rests on the order PostgreSQL runs a cascade in.
        gone = payment_for(fx, firm, amount_paise=1_000, sub=payment["subscription"])
        doomed = refunds.request(requester, provider_payment_id=gone["provider_payment_id"],
                                 amount_paise=1_000,
                                 reason="A refund that will be erased with its organization.")
        s.check("…but a refund can be deleted, and takes its record with it, so the deletion "
                "graph is not blocked by an append-only child",
                refused("DELETE FROM billing_refunds WHERE refund_uid::text = %s",
                        [doomed["uid"]]) is None)
        s.check("…and its steps went with it",
                int(fetch_one("SELECT count(*) AS n FROM billing_refund_events e "
                              "LEFT JOIN billing_refunds r ON r.id = e.refund_id "
                              "WHERE r.id IS NULL")["n"]) == 0)

        s.section("the rest of the payment, and not a paise more")
        err = Suite.raises(refunds.request, requester,
                           provider_payment_id=payment["provider_payment_id"],
                           amount_paise=80_000,
                           reason="Trying to return more than is left on this payment.")
        s.check("more than is left is refused",
                isinstance(err, RefundError) and err.code == "too_large", str(err))
        s.check("…and the refusal says how much is left", "70000" in str(err))
        rest = refunds.request(requester, provider_payment_id=payment["provider_payment_id"],
                              amount_paise=70_000,
                              reason="Returning the remainder of the duplicated month.")
        refunds.decide(decider, rest["uid"], approve=True,
                       reason="Agreed with the firm that the whole month goes back.",
                       password=PASSWORD)
        s.check("the remainder goes back", refunds.detail(rest["uid"])["status"] == "refunded")
        s.check("nothing is left to return",
                refunds.remaining(payment["provider_payment_id"])["remaining_paise"] == 0)
        s.check("and the payment itself now reads refunded",
                fetch_one("SELECT status FROM billing_payments WHERE id = %s",
                          [payment["id"]])["status"] == "refunded")

        s.section("refusing one, and withdrawing your own")
        second = payment_for(fx, firm, amount_paise=50_000, sub=payment["subscription"])
        rejected = refunds.request(requester, provider_payment_id=second["provider_payment_id"],
                                   amount_paise=5_000,
                                   reason="The firm asked about this charge but it looks correct.")
        refunds.decide(decider, rejected["uid"], approve=False,
                       reason="The charge is right; the firm had read the wrong invoice.",
                       password=PASSWORD)
        s.check("a refused refund moves nothing",
                refunds.detail(rejected["uid"])["status"] == "rejected")
        s.check("…and releases the amount it was holding",
                refunds.remaining(second["provider_payment_id"])["remaining_paise"] == 50_000)
        mine = refunds.request(requester, provider_payment_id=second["provider_payment_id"],
                               amount_paise=5_000,
                               reason="Asked on the wrong payment, withdrawing this one.")
        # Two different people must be refused here, for two different reasons,
        # and only the second proves the ownership rule. Someone who approves
        # refunds does not hold `platform.refund.request` at all, so they are
        # refused on permission before ownership is ever considered — which is
        # the right order, and is why this used to pass while testing less than
        # it looked like it did.
        err = Suite.raises(refunds.cancel, decider, mine["uid"],
                           reason="Trying to withdraw somebody else's request.")
        s.check("an approver cannot withdraw a request — they cannot raise one either",
                isinstance(err, AccessDenied), f"{type(err).__name__}: {err}")
        # A peer who *can* raise refunds still cannot withdraw this one, and
        # that refusal comes from the row's own `requested_by`.
        peer = staff(fx, approver, "platform.refund.request")
        err = Suite.raises(refunds.cancel, peer, mine["uid"],
                           reason="Trying to withdraw somebody else's request.")
        s.check("somebody else cannot withdraw your request — that would be a decision",
                isinstance(err, RefundError), f"{type(err).__name__}: {err}")
        refunds.cancel(requester, mine["uid"], reason="Asked on the wrong payment.")
        s.check("you can withdraw your own",
                refunds.detail(mine["uid"])["status"] == "cancelled")

        s.section("a provider that does not answer leaves it unresolved, not guessed")
        third = payment_for(fx, firm, amount_paise=20_000, sub=payment["subscription"])
        unresolved = refunds.request(requester, provider_payment_id=third["provider_payment_id"],
                                     amount_paise=20_000,
                                     reason="Refunding the whole charge after the outage.")
        fake_provider.fail_next("timeout")
        out = refunds.decide(decider, unresolved["uid"], approve=True,
                             reason="Agreed to refund the outage month in full.",
                             password=PASSWORD)
        s.check("a timeout leaves the refund processing, not failed",
                out["status"] == "processing", str(out))
        s.check("…and says so, because the money may have moved",
                "did not answer" in (out.get("error") or ""))
        err = Suite.raises(refunds.execute, unresolved["uid"])
        s.check("a second attempt is refused until a person has checked",
                isinstance(err, RefundError) and err.code == "in_flight", str(err))
        s.check("…and says to check with the provider first",
                "money may have moved" in str(err))

        # -------------------------------------------------------------------
        s.section("complimentary access is bounded, and puts the plan back")
        # -------------------------------------------------------------------
        before = entitlements.load(firm.id)
        given = grants.grant(granter, firm.uid, plan_code="firm_annual", days=30,
                             reason="Goodwill while we sort out their data migration.",
                             password=PASSWORD)
        s.check("the grant records what to put back",
                given["previous_plan_code"] == before.plan_code, str(given))
        after = entitlements.load(firm.id)
        s.check("and the entitlement actually changed, through the one writer",
                after.plan_code == "firm_annual" and after.version == before.version + 1)
        s.check("…with the reason in the immutable history",
                "complimentary" in (fetch_one(
                    "SELECT reason FROM org_entitlement_versions WHERE organization_id = %s "
                    "ORDER BY version DESC LIMIT 1", [firm.id]) or {}).get("reason", ""))
        err = Suite.raises(grants.grant, granter, firm.uid, plan_code="firm_monthly", days=10,
                           reason="A second overlapping grant, which should be refused.",
                           password=PASSWORD)
        s.check("a second live grant is refused",
                isinstance(err, GrantError) and err.status == 409, str(err))
        s.check("…and says why two would be wrong", "what to restore" in str(err))
        err = Suite.raises(grants.grant, granter, firm.uid, plan_code="not_a_plan", days=10,
                           reason="A plan code that is not in the catalogue at all.",
                           password=PASSWORD)
        s.check("a plan outside the catalogue is refused", isinstance(err, GrantError))
        s.check("a grant without a credential is refused",
                isinstance(Suite.raises(grants.grant, granter, firm.uid, plan_code="free", days=5,
                                        reason="Checking that step-up is required here."),
                           (StepUpRequired, GrantError)))

        s.section("…and when it runs out")
        s.check("a grant's dates cannot be edited after it is made — it is revoked and granted "
                "again, so there are two decisions on the record",
                refused("UPDATE complimentary_grants SET expires_at = NOW() + INTERVAL '90 days' "
                        "WHERE grant_uid::text = %s", [given["uid"]]) is not None)
        s.check("nor the plan it hands out",
                refused("UPDATE complimentary_grants SET plan_code = 'enterprise' "
                        "WHERE grant_uid::text = %s", [given["uid"]]) is not None)
        age_grant(given["uid"])
        s.check("an expired grant is reported as overdue while the plan is still the free one",
                given["uid"] in [g["uid"] for g in grants.overdue()])
        s.check("…and is no longer reported as in force",
                not [g for g in grants.listing(live_only=True) if g["uid"] == given["uid"]
                     and g["in_force"]])
        with db_cursor(commit=True) as cur:
            counts = grants.lapse_due(cur)
        s.check("the pass ends it", int(counts.get("lapsed") or 0) >= 1, str(counts))
        s.check("and the previous plan is back",
                entitlements.load(firm.id).plan_code == before.plan_code)
        s.check("the record says it was restored",
                (grants.listing(organization_uid=firm.uid)[0]["outcome"]) == "restored")
        with db_cursor(commit=True) as cur:
            s.check("running the pass again does nothing",
                    int(grants.lapse_due(cur).get("lapsed") or 0) == 0)

        s.section("a customer who starts paying during a free month is not downgraded")
        # The case that matters most. A grant hands out a plan, the customer
        # then buys something, and the grant runs out. The restore must not
        # roll them back to what they were on before the grant.
        other = fx.user("Other")
        paying = fx.firm("Paying Firm", owner=other)
        started = entitlements.load(paying.id)
        second_grant = grants.grant(granter, paying.uid, plan_code="firm_annual", days=30,
                                    reason="Extended trial while they evaluate the firm plan.",
                                    password=PASSWORD)
        with db_cursor(commit=True) as cur:
            entitlements.apply(cur, paying.id, plan_code="firm_monthly", source="self_serve",
                               reason="the customer bought a plan during the free month")
        s.check("the customer is on the plan they bought",
                entitlements.load(paying.id).plan_code == "firm_monthly")
        age_grant(second_grant["uid"])
        with db_cursor(commit=True) as cur:
            grants.lapse_due(cur)
        s.check("when the grant runs out they keep what they bought",
                entitlements.load(paying.id).plan_code == "firm_monthly",
                entitlements.load(paying.id).plan_code)
        s.check("…and the grant records that it was superseded rather than claiming to have "
                "restored anything",
                [g["outcome"] for g in grants.listing(organization_uid=paying.uid)] == ["superseded"])
        s.check("which is not the plan they were on before the grant",
                started.plan_code != "firm_monthly", started.plan_code)

        s.section("revoking early")
        third_firm = fx.firm("Revoked Firm", owner=fx.user("Third"))
        was = entitlements.load(third_firm.id).plan_code
        revocable = grants.grant(granter, third_firm.uid, plan_code="firm_annual", days=60,
                                 reason="Pilot access agreed with their managing partner.",
                                 password=PASSWORD)
        out = grants.revoke(granter, revocable["uid"],
                            reason="The pilot ended early at the firm's own request.",
                            password=PASSWORD)
        s.check("revoking restores the previous plan", out["outcome"] == "restored", str(out))
        s.check("…and the entitlement agrees",
                entitlements.load(third_firm.id).plan_code == was)
        s.check("revoking it twice is refused",
                isinstance(Suite.raises(grants.revoke, granter, revocable["uid"],
                                        reason="Checking that a second revoke is refused.",
                                        password=PASSWORD), GrantError))
        s.check("a grant longer than a year is refused",
                isinstance(Suite.raises(grants.grant, granter, third_firm.uid,
                                        plan_code="firm_annual", days=400,
                                        reason="Checking that an unbounded grant is refused.",
                                        password=PASSWORD), GrantError))

        # -------------------------------------------------------------------
        s.section("the commercial record reads true")
        # -------------------------------------------------------------------
        over = reads.overview()
        s.check("the provider is named, with its mode",
                over["provider"]["mode"] == "test"
                and over["provider"]["real_provider_enabled"] is False)
        s.check("refunds are counted", (over["refunds"]["returned_paise"] or 0) >= 100_000,
                str(over["refunds"]))
        s.check("an unresolved refund is surfaced rather than buried",
                int(over["refunds"]["unresolved"] or 0) >= 1)
        s.check("the provider event queue is reported — it should always be empty",
                "unprocessed_provider_events" in over)
        record = reads.organization(firm.uid)
        s.check("a workspace's record shows its payments and what came back",
                any(int(p["refunded_paise"]) > 0 for p in record["payments"]))
        s.check("…its entitlement history", len(record["entitlement_history"]) >= 2)
        s.check("…its seats", record["seats"]["used"] >= 1)
        CONTENT = ("matters", "documents", "drafts", "matter_count")
        s.check("…and nothing about the work it holds",
                not [k for k in CONTENT if k in record],
                str([k for k in CONTENT if k in record]))
        s.check("a subscription row names the plan through its version, which is what was agreed",
                all("plan_code" in r for r in reads.subscriptions()["results"]))
    finally:
        # Our own rows first: billing_refunds references billing_payments with
        # ON DELETE RESTRICT, so the fixture's own cleanup cannot remove a
        # payment that has a refund against it.
        try:
            if table_exists("billing_refunds"):
                execute("DELETE FROM billing_refunds WHERE organization_id = ANY(%s)",
                        [[o.id for o in fx.orgs]])
            if table_exists("complimentary_grants"):
                execute("DELETE FROM complimentary_grants WHERE organization_id = ANY(%s)",
                        [[o.id for o in fx.orgs]])
        except Exception as exc:  # noqa: BLE001
            print(f"  (cleanup note: {type(exc).__name__}: {exc})")
        if applied_here:
            # Put the database back as it was found. The file creates these
            # tables and attaches triggers to nothing else, so there is nothing
            # of anybody else's to restore.
            for table in TABLES:
                execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            for function in ("fn_billing_refunds_frozen", "fn_billing_refund_events_immutable",
                             "fn_complimentary_grants_frozen"):
                execute(f"DROP FUNCTION IF EXISTS {function}() CASCADE")
            print("  (the schema was applied by this suite and has been removed again)")
        fake_provider.reset()

    s.finish(fx)


if __name__ == "__main__":
    main()
