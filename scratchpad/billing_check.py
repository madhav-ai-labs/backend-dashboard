"""Billing: a payment becomes access exactly once, and only when the provider says so.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/billing_check.py

Runs against the **local fake provider**, so no Razorpay account and no network
are needed — but the webhook it delivers goes to the real endpoint, so what is
tested is production code: the signature check, the event-id store, the
ordering guard, the amount check, the identity guard and the entitlement
handoff.

The adversarial cases are the point:

* a **forged client callback** grants nothing
* a **replayed** webhook applies once
* an **out-of-order** webhook changes nothing
* a **wrong amount** is refused and audited, with the entitlement untouched
* an event naming **another organization** is refused
* a **bad signature** is a bare 400, and no event is recorded as verified
* a **missing webhook secret** is a 503, never an acceptance
* an event for an **unknown subscription** never creates one
* **test and live are separate records**, so one can never satisfy the other
* another organization's subscription, and a member without `org.manage`,
  cannot read or change billing
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401  (must come first: it sets AUTH_DISABLED=false)

import json  # noqa: E402
from datetime import timedelta  # noqa: E402

from Backend.authz import clock, entitlements  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.billing import fake_provider, provider as provider_mod, reconcile, service, signatures, webhooks  # noqa: E402
from Backend.billing.service import BillingError  # noqa: E402
from Backend.config import get_settings  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402

SECRET = provider_mod.FAKE_WEBHOOK_SECRET


#: Set once the fixture exists: every event id carries the run, so a second
#: run of this suite never sees its own history as a duplicate delivery.
RUN = ""


def event_id(label: str) -> str:
    return f"evt_fx_{RUN}_{label}"


def deliver(client, payload: dict, *, event_id: str, signature: str | None = None, secret: str = SECRET):
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = signature if signature is not None else signatures.sign(secret, body)
    return client.post("/billing/webhooks/razorpay", content=body,
                       headers={"x-razorpay-signature": sig, "x-razorpay-event-id": event_id,
                                "content-type": "application/json"})


def access(org_id: int) -> str:
    entitlements.clear_cache()
    return entitlements.load(org_id).access_mode


def status_of(uid: str) -> str | None:
    row = fetch_one("SELECT status FROM billing_subscriptions WHERE subscription_uid::text = %s", [uid])
    return row["status"] if row else None


def main() -> None:
    s = Suite("billing_check")
    fx = Fixture()
    api = authz_http.Api()
    anon = api.anonymous()

    fake_provider.reset()
    global RUN
    RUN = fx.run
    pat = fx.user("Pat")
    quinn = fx.user("Quinn")
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    firm = fx.firm("Chambers Billing", owner=alice)
    fx.member(firm, bob, "junior_lawyer")
    fx.plan("individual_monthly")

    pat_client = api.as_user(pat)            # Personal context
    personal_org = pat.personal_id

    # ---------------------------------------------------------------- plans
    s.section("plans are server-controlled")
    s.check("an anonymous caller gets no plans and no prices", anon.get("/billing/plans").status_code == 401)
    plans_body = authz_http.body(pat_client.get("/billing/plans"))
    codes = [p["plan_code"] for p in plans_body["results"]]
    s.check("a Personal workspace is offered individual plans", "individual_monthly" in codes, codes)
    s.check("…and not firm plans (they are arranged, and this is a Personal workspace)",
            not any(c.startswith("firm_") for c in codes))
    s.check("no provider identifier is ever returned",
            "provider_plan_id" not in json.dumps(plans_body))
    s.check("the placeholder price is labelled as such",
            all(p["placeholder_price"] for p in plans_body["results"] if p["amount_paise"] > 0))

    # ---------------------------------------------------------------- start
    s.section("starting a subscription")
    s.check("a plan that is not self-serve is refused",
            pat_client.post("/billing/subscriptions", json={"plan_code": "enterprise"}).status_code == 422)
    s.check("an unknown plan is refused",
            pat_client.post("/billing/subscriptions", json={"plan_code": "nope"}).status_code == 422)
    started = pat_client.post("/billing/subscriptions", json={"plan_code": "individual_monthly"})
    sub = authz_http.body(started)
    s.check("a subscription is created", started.status_code == 201 and sub["status"] == "pending_payment", sub)
    s.check("the paid plan has not been granted yet — a draft subscription grants nothing",
            entitlements.load(personal_org).plan_code != "individual_monthly",
            entitlements.load(personal_org).plan_code)
    s.check("a second subscription is refused while one is live",
            pat_client.post("/billing/subscriptions", json={"plan_code": "individual_annual"}).status_code == 409)

    checkout = authz_http.body(pat_client.get(f"/billing/checkout/{sub['uid']}"))
    s.check("checkout returns the publishable key id", bool(checkout.get("key_id")))
    s.check("…and never a secret",
            get_settings().razorpay_key_secret in (None, "")
            or get_settings().razorpay_key_secret not in json.dumps(checkout))
    s.check("the amount is computed from the catalogue, not from the client",
            checkout["amount_paise"] == fetch_one(
                "SELECT amount_paise FROM plan_versions WHERE id = (SELECT plan_version_id FROM "
                "billing_subscriptions WHERE subscription_uid::text = %s)", [sub["uid"]])["amount_paise"])

    # ---------------------------------------------------------------- forged callback
    s.section("the browser's success callback grants nothing")
    forged = authz_http.body(pat_client.post(f"/billing/subscriptions/{sub['uid']}/verify", json={
        "razorpay_payment_id": "pay_forged", "razorpay_subscription_id": sub["provider_subscription_id"],
        "razorpay_signature": "0" * 64}))
    s.check("a forged signature is reported as unverified", forged["signature_verified"] is False)
    s.check("…and the state is still awaiting the provider", forged["awaiting_confirmation"] is True)
    s.check("…and the paid plan was still not granted",
            entitlements.load(personal_org).plan_code != "individual_monthly")

    # ---------------------------------------------------------------- webhook refusals
    s.section("the webhook authenticates with its signature")
    payload = fake_provider.event_payload("subscription.activated", sub["provider_subscription_id"])
    bad = deliver(anon, payload, event_id=event_id("bad_sig"), signature="deadbeef")
    s.check("a bad signature is a bare 400", bad.status_code == 400, bad.status_code)
    s.check("…saying nothing useful", authz_http.body(bad) == {"status": "bad_signature"})
    s.check("…and no event was recorded",
            fetch_one("SELECT count(*) AS n FROM billing_events WHERE provider_event_id = %s",
                      [event_id("bad_sig")])["n"] == 0)
    s.check("a signature from the wrong secret is refused",
            deliver(anon, payload, event_id=event_id("wrong_secret"), secret="not-the-secret").status_code == 400)

    original_secret = get_settings().razorpay_webhook_secret
    try:
        get_settings().razorpay_webhook_secret = ""
        import Backend.billing.provider as pm

        real_secret_fn = pm.webhook_secret
        pm.webhook_secret = lambda: None
        webhooks.provider_mod.webhook_secret = lambda: None
        missing = deliver(anon, payload, event_id=event_id("no_secret"))
        s.check("with no signing secret configured the webhook refuses outright, never accepts",
                missing.status_code == 503, missing.status_code)
    finally:
        pm.webhook_secret = real_secret_fn
        webhooks.provider_mod.webhook_secret = real_secret_fn
        get_settings().razorpay_webhook_secret = original_secret

    # ---------------------------------------------------------------- the real thing
    s.section("a signed payment activates exactly once")
    paid = fake_provider.pay(sub["provider_subscription_id"], amount_paise=checkout["amount_paise"])
    charged = fake_provider.event_payload("subscription.charged", sub["provider_subscription_id"],
                                          amount_paise=checkout["amount_paise"], payment_id=paid["payment_id"])
    first = deliver(anon, charged, event_id=event_id("charged_1"))
    s.check("the webhook applies it", authz_http.body(first)["status"] == "applied", authz_http.body(first))
    s.check("the subscription is active", status_of(sub["uid"]) == "active")
    s.check("access is now full", access(personal_org) == "full")
    s.check("the payment is recorded",
            fetch_one("SELECT count(*) AS n FROM billing_payments WHERE provider_payment_id = %s",
                      [paid["payment_id"]])["n"] == 1)
    s.check("the entitlement names the plan the customer bought",
            entitlements.load(personal_org).plan_code == "individual_monthly")

    s.section("a replayed webhook does nothing")
    replay = deliver(anon, charged, event_id=event_id("charged_1"))
    s.check("the duplicate is ignored", authz_http.body(replay)["status"] == "ignored_duplicate")
    s.check("…and answered 200, so the provider stops retrying", replay.status_code == 200)
    s.check("only one event row exists",
            fetch_one("SELECT count(*) AS n FROM billing_events WHERE provider_event_id = %s",
                      [event_id("charged_1")])["n"] == 1)
    s.check("only one payment was recorded",
            fetch_one("SELECT count(*) AS n FROM billing_payments WHERE provider_payment_id = %s",
                      [paid["payment_id"]])["n"] == 1)
    s.check("the entitlement was written once per change, not once per delivery",
            fetch_one("SELECT count(*) AS n FROM org_entitlement_versions WHERE organization_id = %s",
                      [personal_org])["n"] <= 4)

    # ---------------------------------------------------------------- amount
    s.section("the amount must be the plan's own price")
    half = fake_provider.event_payload("subscription.charged", sub["provider_subscription_id"],
                                       amount_paise=int(checkout["amount_paise"] / 2),
                                       payment_id="pay_half_price")
    cheap = deliver(anon, half, event_id=event_id("half_price"))
    s.check("a short payment is refused", authz_http.body(cheap)["status"] == "amount_mismatch")
    s.check("…and recorded as refused",
            fetch_one("SELECT outcome FROM billing_events WHERE provider_event_id = %s",
                      [event_id("half_price")])["outcome"] == "amount_mismatch")
    s.check("…and audited",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE event_type = %s AND organization_id = %s",
                      ["BILLING_AMOUNT_MISMATCH", personal_org])["n"] >= 1)
    s.check("…and no payment row was written for it",
            fetch_one("SELECT count(*) AS n FROM billing_payments WHERE provider_payment_id = %s",
                      ["pay_half_price"])["n"] == 0)

    # ---------------------------------------------------------------- identity
    s.section("an event cannot activate someone else's workspace")
    wrong_org = fake_provider.event_payload("subscription.charged", sub["provider_subscription_id"],
                                            amount_paise=checkout["amount_paise"],
                                            payment_id="pay_wrong_org",
                                            notes={"organization_uid": firm.uid})
    mismatch = deliver(anon, wrong_org, event_id=event_id("wrong_org"))
    s.check("the event is refused", authz_http.body(mismatch)["status"] == "identity_mismatch")
    s.check("…and the named organization was not touched", access(firm.id) != "full"
            or entitlements.load(firm.id).source != "self_serve")
    s.check("…and it is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = %s", ["BILLING_IDENTITY_MISMATCH"])["n"] >= 1)

    # ---------------------------------------------------------------- unknown
    s.section("a webhook never creates a subscription")
    orphan = fake_provider.event_payload("subscription.charged", "sub_test_does_not_exist", amount_paise=1000)
    unknown = deliver(anon, orphan, event_id=event_id("orphan"))
    s.check("an event for an unknown subscription is ignored",
            authz_http.body(unknown)["status"] == "ignored_unknown")
    s.check("…and nothing was created",
            fetch_one("SELECT count(*) AS n FROM billing_subscriptions WHERE provider_subscription_id = %s",
                      ["sub_test_does_not_exist"])["n"] == 0)
    weird = deliver(anon, {"event": "subscription.teleported",
                           "payload": {"subscription": {"entity": {"id": sub["provider_subscription_id"]}}}},
                    event_id=event_id("unknown_type"))
    s.check("an unknown event type is stored and ignored, not acted on",
            authz_http.body(weird)["status"] == "ignored_unknown"
            and fetch_one("SELECT count(*) AS n FROM billing_events WHERE provider_event_id = %s",
                          [event_id("unknown_type")])["n"] == 1)

    # ---------------------------------------------------------------- ordering
    s.section("an out-of-order webhook changes nothing")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE billing_subscriptions SET provider_event_at = NOW() WHERE subscription_uid::text = %s",
                    [sub["uid"]])
    stale = dict(fake_provider.event_payload("subscription.cancelled", sub["provider_subscription_id"]),
                 created_at=int((clock.now() - timedelta(days=2)).timestamp()))
    late = deliver(anon, stale, event_id=event_id("stale_cancel"))
    s.check("the older event is ignored", authz_http.body(late)["status"] == "ignored_stale")
    s.check("the subscription is still active", status_of(sub["uid"]) == "active")
    s.check("access is still full", access(personal_org) == "full")

    # ---------------------------------------------------------------- failure path
    s.section("a failed payment restricts new work, never existing work")
    failed = fake_provider.event_payload("payment.failed", sub["provider_subscription_id"])
    failed["created_at"] = int(clock.now().timestamp())
    deliver(anon, failed, event_id=event_id("failed_1"))
    s.check("the subscription is past due", status_of(sub["uid"]) == "past_due", status_of(sub["uid"]))
    s.check("a grace window was opened",
            fetch_one("SELECT grace_until FROM billing_subscriptions WHERE subscription_uid::text = %s",
                      [sub["uid"]])["grace_until"] is not None)
    s.check("the customer keeps working during grace", access(personal_org) == "full")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE billing_subscriptions SET grace_until = NOW() - INTERVAL '1 minute' "
                    "WHERE subscription_uid::text = %s", [sub["uid"]])
        moved = service.expire_grace(cur)
    s.check("once grace runs out the subscription moves on", moved >= 1 and status_of(sub["uid"]) == "grace_period")
    s.check("…and the workspace becomes read-only", access(personal_org) == "read_only")
    s.check("…with the data still there",
            fetch_one("SELECT count(*) AS n FROM organizations WHERE id = %s", [personal_org])["n"] == 1)

    # ---------------------------------------------------------------- recovery
    s.section("paying again restores it, with no re-creation")
    fake_provider.pay(sub["provider_subscription_id"], amount_paise=checkout["amount_paise"])
    again = fake_provider.event_payload("subscription.charged", sub["provider_subscription_id"],
                                        amount_paise=checkout["amount_paise"], payment_id="pay_recovered")
    again["created_at"] = int(clock.now().timestamp())
    deliver(anon, again, event_id=event_id("recovered"))
    s.check("the subscription is active again", status_of(sub["uid"]) == "active")
    s.check("access is restored", access(personal_org) == "full")
    s.check("the organization was never recreated",
            fetch_one("SELECT count(*) AS n FROM organizations WHERE id = %s", [personal_org])["n"] == 1)

    # ---------------------------------------------------------------- cancel
    s.section("cancelling keeps the paid period")
    cancelled = authz_http.body(pat_client.post(f"/billing/subscriptions/{sub['uid']}/cancel",
                                                json={"at_period_end": True}))
    s.check("the subscription is cancelled", cancelled["status"] == "cancelled")
    s.check("access continues to the end of the paid period", access(personal_org) == "full")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE billing_subscriptions SET current_period_end = NOW() - INTERVAL '1 day' "
                    "WHERE subscription_uid::text = %s", [sub["uid"]])
        closed = service.close_cancelled(cur)
    s.check("once that period ends it expires", closed >= 1 and status_of(sub["uid"]) == "expired")
    s.check("…and the workspace is read-only, not deleted", access(personal_org) == "read_only")

    # ---------------------------------------------------------------- reconciliation
    s.section("reconciliation repairs a disagreement")
    quinn_client = api.as_user(quinn)
    q_sub = authz_http.body(quinn_client.post("/billing/subscriptions", json={"plan_code": "individual_monthly"}))
    amount = authz_http.body(quinn_client.get(f"/billing/checkout/{q_sub['uid']}"))["amount_paise"]
    fake_provider.pay(q_sub["provider_subscription_id"], amount_paise=amount)
    s.check("the provider says paid while we still say pending",
            status_of(q_sub["uid"]) == "pending_payment")
    result = reconcile.run()
    s.check("reconciliation notices the drift", any(d["subscription_uid"] == q_sub["uid"] for d in result["drift"]),
            result["drift"])
    s.check("…and applies it through the same path the webhook uses", status_of(q_sub["uid"]) == "active")
    s.check("…so the entitlement follows", access(quinn.personal_id) == "full")
    s.check("no event was left unprocessed", result["unprocessed_events"] == [])

    # ---------------------------------------------------------------- isolation
    s.section("billing is per workspace")
    s.check("another workspace's subscription is not found",
            quinn_client.get(f"/billing/checkout/{sub['uid']}").status_code == 404)
    s.check("…and cannot be cancelled",
            quinn_client.post(f"/billing/subscriptions/{sub['uid']}/cancel", json={}).status_code == 404)
    bob_client = api.as_user(bob, firm)
    s.check("a member without org.manage cannot read the firm's billing",
            bob_client.get("/billing/state").status_code == 403)
    s.check("…nor start a subscription for it",
            bob_client.post("/billing/subscriptions", json={"plan_code": "individual_monthly"}).status_code == 403)
    alice_client = api.as_user(alice, firm)
    s.check("the firm's owner can read its billing", alice_client.get("/billing/state").status_code == 200)
    s.check("a firm cannot buy an individual plan",
            alice_client.post("/billing/subscriptions", json={"plan_code": "individual_monthly"}).status_code == 422)
    s.check("firm self-serve is off until the platform turns it on",
            not service.firm_self_serve_enabled())

    # ---------------------------------------------------------------- modes
    s.section("test and live records can never be confused")
    live_payload = fake_provider.event_payload("subscription.charged", sub["provider_subscription_id"],
                                               amount_paise=checkout["amount_paise"])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE billing_subscriptions SET mode = 'live' WHERE subscription_uid::text = %s",
                    [sub["uid"]])
    live_payload["created_at"] = int(clock.now().timestamp())
    crossed = deliver(anon, live_payload, event_id=event_id("mode_crossed"))
    s.check("a test-mode webhook cannot touch a live-mode subscription",
            authz_http.body(crossed)["status"] == "ignored_unknown")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE billing_subscriptions SET mode = 'test' WHERE subscription_uid::text = %s",
                    [sub["uid"]])

    # ---------------------------------------------------------------- provider failure
    s.section("a provider outage never grants or loses anything")
    fake_provider.fail_next("timeout")
    refused = Suite.raises(service.start_subscription, fx.principal(fx.user("Rhea")), plan_code="individual_monthly")
    s.check("starting a subscription during an outage fails cleanly",
            isinstance(refused, (BillingError, Exception)), type(refused).__name__)
    fake_provider.reset()

    s.finish(fx)


if __name__ == "__main__":
    main()
