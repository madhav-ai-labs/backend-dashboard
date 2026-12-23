"""Client communication: the gate, the slot closure, and the retry rules.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/client_comms_check.py

Sections [1]-[5] need **no database and no schema**, which is deliberate: they
are the assertions that matter most and they must be runnable before anything
is deployed. What they prove:

* a slot the catalog does not declare **cannot reach a template** — the single
  assertion this whole design rests on;
* a required slot missing is refused rather than rendered with a gap;
* an optional slot absent drops its sentence instead of printing `None`;
* an event that must be confirmed by a lawyer is never `auto`;
* the templates claim nothing — no court confirmation, no delivery, and none
  of the words `contract-check.mjs` forbids;
* idempotency keys are deterministic and payload-sensitive;
* SMTP failures are classified, and backoff grows and is jittered.

Sections [6]+ need `schema/client_comms.sql` applied. **They are reported as
BLOCKED, not skipped, and the summary says so** — a suite that quietly runs
nothing is how "an assertion that passed because the thing it looked for no
longer existed" happens, and this repository has been bitten by exactly that.

It uses its own reporter rather than `authz_fixture.Suite` so that it can run
with no database at all. The output format is the same, so `run_battery.py`
reads it like any other suite.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.client_comms import catalog, events, policy, render  # noqa: E402
from Backend.messaging import outbox  # noqa: E402


class Report:
    def __init__(self, name: str) -> None:
        self.name = name
        self.passed = 0
        self.failed = 0
        self.blocked = 0
        self.failures: list[str] = []
        print(f"== {name} ==")

    def section(self, title: str) -> None:
        print(f"\n{title}")

    def check(self, name: str, ok: bool, detail: object = "") -> bool:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail not in ("", None) else ""))
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append(name)
        return bool(ok)

    def block(self, name: str, why: str) -> None:
        print(f"  BLOCKED  {name} -- {why}")
        self.blocked += 1

    def finish(self) -> None:
        # ⚠️ `os._exit` does not flush. `run_battery.py` runs every suite with
        # `capture_output=True`, so stdout is a pipe and Python block-buffers
        # it — and whatever is still in that buffer is discarded. Without the
        # flush this suite printed 51 of its 115 lines under the battery and
        # exited 0 with no tally: the tenant boundary, the gate, idempotency,
        # the dead-letter and the two concurrency sections all ran and were
        # thrown away, and on a failure the `N FAILED` line naming the broken
        # assertion went with them. `authz_fixture.py:811` and
        # `orchestration_fixture.py:126` both flush here for this reason; this
        # reporter copied the `os._exit` and not the flush.
        print()
        if self.blocked:
            print(f"{self.blocked} assertion group(s) NOT RUN -- apply Backend/schema/client_comms.sql "
                  f"to run them. They are not passing; they have not been tried.")
        if self.failed:
            print(f"{self.failed} FAILED ({self.passed} passed): {', '.join(self.failures)}")
            sys.stdout.flush()
            os._exit(1)
        print(f"{self.passed} passed" + (f", {self.blocked} blocked" if self.blocked else ""))
        sys.stdout.flush()
        os._exit(0)


def Suite_raises(fn):
    """The exception `fn` raised, or `None`. Mirrors `authz_fixture.Suite.raises`."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    return None


#: Words `Frontend/scratchpad/contract-check.mjs` fails the build on. A client
#: message is user-visible text and must clear the same bar.
FORBIDDEN = (
    "good law", "guaranteed", "100% accurate", "court-ready", "ready to file",
    "legally valid", "error-free", "always accurate", "never wrong", "court-approved",
    "government-approved", "bar council approved", "verified by a lawyer",
    "replaces a lawyer", "fully secure", "end-to-end encrypted", "bank-grade",
    "dpdp compliant", "gdpr compliant", "fully compliant", "unhackable",
)

#: A client message must not state that a court has confirmed anything. The
#: product records what a lawyer typed; `README.md` says so in as many words.
OVERCLAIMS = ("court has confirmed", "confirmed by the court", "officially",
              "court confirmed", "guaranteed to")


def main() -> None:
    r = Report("client_comms_check")

    # -----------------------------------------------------------------
    r.section("[1] A slot the catalog does not declare cannot reach a template")
    leak = {
        "case_ref": "CRL/2024/118",
        "hearing_date": "2026-12-18",
        "court": "High Court of Delhi",
        # Everything below is work product. None of it is a declared slot.
        "lawyer_note": "client is anxious; do not mention the bail application",
        "strategy": "seek adjournment if the complainant appears",
        "client_phone": "+919876543210",
        "document_text": "IN THE HIGH COURT OF DELHI ... (full pleading)",
    }
    kept = catalog.validate_payload("hearing.date_set", leak)
    r.check("undeclared keys are dropped at validation",
            set(kept) == {"case_ref", "hearing_date", "court"}, sorted(kept))

    body = render.render("hearing.date_set", leak, channel="email")["body"]
    secrets = ("anxious", "bail application", "adjournment if", "9876543210", "HIGH COURT OF DELHI ...")
    r.check("and none of them appears in the rendered body",
            not any(s.lower() in body.lower() for s in secrets),
            "clean" if not any(s.lower() in body.lower() for s in secrets) else body)

    subject = render.render("hearing.date_set", leak, channel="email")["subject"]
    r.check("the subject names the case reference and nothing else",
            "CRL/2024/118" in subject and "18 December" not in subject
            and "High Court" not in subject, subject)

    # -----------------------------------------------------------------
    r.section("[2] Incomplete and partial payloads")
    missing = Report.__dict__ and None
    try:
        catalog.validate_payload("hearing.date_set", {"case_ref": "X"})
        missing = "not refused"
    except ValueError as exc:
        missing = str(exc)
    r.check("a missing required slot is refused", "missing required slot" in str(missing), missing)

    partial = render.render("hearing.date_set",
                            {"case_ref": "WP/55/2026", "hearing_date": "2027-01-09"})["body"]
    r.check("an absent optional slot drops its sentence rather than printing None",
            "None" not in partial and "heard at" not in partial, partial.replace("\n", " ")[:80])

    changed = render.render("hearing.date_changed",
                            {"case_ref": "WP/55/2026", "hearing_date": "2027-01-09",
                             "previous_date": "2026-12-02"})["body"]
    r.check("a changed date says what it moved from, so it is not read as a new listing",
            "2 December 2026" in changed and "9 January 2027" in changed)

    # -----------------------------------------------------------------
    r.section("[3] The catalog's own rules")
    r.check("every event has a template",
            all(e.template_key in render.TEMPLATES for e in catalog.REGISTRY.values()),
            sorted({e.template_key for e in catalog.REGISTRY.values()}
                   - set(render.TEMPLATES)) or "all present")

    must_confirm = {"hearing.cancelled", "deadline.critical"}
    r.check("a cancellation and a critical deadline require a lawyer to confirm",
            all(catalog.needs_confirmation(k) for k in must_confirm),
            {k: catalog.get(k).dispatch for k in sorted(must_confirm)})

    r.check("a new or corrected date goes automatically after the hold",
            catalog.get("hearing.date_set").dispatch == catalog.AUTO
            and catalog.get("hearing.date_changed").dispatch == catalog.AUTO)

    r.check("no event may be sent about a matter above client_shareable",
            all(e.max_classification == "client_shareable" for e in catalog.REGISTRY.values()))

    r.check("research, drafts and strategy are not event types -- they are work product",
            not any(word in key for key in catalog.REGISTRY
                    for word in ("research", "draft", "strategy", "document")),
            sorted(catalog.REGISTRY))

    # -----------------------------------------------------------------
    r.section("[4] The templates claim nothing they cannot prove")
    every_body = []
    samples = {
        "hearing.date_set": {"case_ref": "A/1", "hearing_date": "2026-12-18", "court": "A Court"},
        "hearing.date_changed": {"case_ref": "A/1", "hearing_date": "2026-12-18",
                                 "previous_date": "2026-12-02", "court": "A Court"},
        "hearing.adjourned": {"case_ref": "A/1", "hearing_date": "2026-12-18",
                              "previous_date": "2026-12-02", "adjournment_reason": "the bench did not sit"},
        "hearing.cancelled": {"case_ref": "A/1", "previous_date": "2026-12-02"},
        "hearing.reminder": {"case_ref": "A/1", "hearing_date": "2026-12-18"},
        "deadline.critical": {"case_ref": "A/1", "due_date": "2026-12-20", "what": "written statement"},
    }
    r.check("every event type has a sample here, so none escapes this section",
            set(samples) == set(catalog.REGISTRY),
            sorted(set(catalog.REGISTRY) - set(samples)) or "all covered")
    for key, slots in samples.items():
        out = render.render(key, slots, channel="email", firm_name="A Firm")
        every_body.append(f"{out['subject']}\n{out['body']}")
    blob = "\n\n".join(every_body).lower()

    hit = [w for w in FORBIDDEN if w in blob]
    r.check("no forbidden claim appears in any template", not hit, hit or "none")
    over = [w for w in OVERCLAIMS if w in blob]
    r.check("nothing is described as court-confirmed", not over, over or "none")
    r.check("no template links into the workspace -- the client has no account",
            "http" not in blob and "/workspace" not in blob)
    r.check("no template mentions Madhav.ai -- the firm is the only identity",
            "madhav" not in blob)
    r.check("every body tells the client to contact their advocate",
            all("advocate" in b.lower() for b in every_body))

    whats = render.render("hearing.adjourned", samples["hearing.adjourned"], channel="whatsapp")
    r.check("a WhatsApp body is one block with no subject",
            whats["subject"] is None and "\n" not in whats["body"])

    # -----------------------------------------------------------------
    r.section("[5] Idempotency, and the retry rules")
    k1 = events.idempotency_key(event_type="hearing.date_set", matter_id=7,
                                payload={"hearing_date": "2026-12-18"})
    k2 = events.idempotency_key(event_type="hearing.date_set", matter_id=7,
                                payload={"hearing_date": "2026-12-18"})
    k3 = events.idempotency_key(event_type="hearing.date_set", matter_id=7,
                                payload={"hearing_date": "2026-12-19"})
    k4 = events.idempotency_key(event_type="hearing.date_set", matter_id=8,
                                payload={"hearing_date": "2026-12-18"})
    r.check("the same change yields the same key", k1 == k2)
    r.check("a different date yields a different key", k1 != k3)
    r.check("the same date on another matter yields a different key", k1 != k4)

    import smtplib
    cases = {
        "permanent": [smtplib.SMTPRecipientsRefused({}), smtplib.SMTPSenderRefused(550, b"no", "a@b"),
                      smtplib.SMTPResponseException(550, "mailbox gone")],
        "transient": [smtplib.SMTPServerDisconnected("bye"), TimeoutError("slow"),
                      smtplib.SMTPResponseException(451, "try later"), OSError("network")],
        "config": [smtplib.SMTPAuthenticationError(535, b"bad password")],
    }
    for expected, excs in cases.items():
        got = {outbox.classify(e) for e in excs}
        r.check(f"{expected} failures are classified {expected}", got == {expected}, sorted(got))

    delays = [outbox.backoff_seconds(n) for n in range(5)]
    r.check("backoff grows with attempts",
            all(delays[i] <= delays[i + 1] * 3 for i in range(len(delays) - 1))
            and delays[0] < delays[-1], delays)
    jitter = {outbox.backoff_seconds(2) for _ in range(40)}
    r.check("backoff is jittered, so a fleet does not retry in lockstep", len(jitter) > 5,
            f"{len(jitter)} distinct values")
    r.check("backoff never drops below 30s", min(outbox.backoff_seconds(n) for n in range(5)) >= 30)

    r.section("[5b] The gate's pure arithmetic")
    r.check("the hold defaults to five minutes, as the product specification says twice",
            policy.DEFAULT_HOLD_MINUTES == 5, policy.DEFAULT_HOLD_MINUTES)
    r.check("every suppression reason has a sentence the UI can show",
            all(isinstance(v, str) and v for v in policy.SUPPRESSION.values()),
            len(policy.SUPPRESSION))
    r.check("client messaging is off by default -- a firm opts in",
            __import__("Backend.authz.registry", fromlist=["x"])
            .DEFAULT_POLICY["client_messaging_enabled"] is False)
    r.check("the default ceiling is the lowest classification tier",
            __import__("Backend.authz.registry", fromlist=["x"])
            .DEFAULT_POLICY["client_message_max_classification"] == "client_shareable")
    r.check("sending is gated on a plan allowance, recording consent is not",
            __import__("Backend.authz.registry", fromlist=["x"])
            .CAPABILITY_ALLOWANCES.get("client.message") == "integrations"
            and "client.manage" not in __import__("Backend.authz.registry", fromlist=["x"])
            .CAPABILITY_ALLOWANCES)

    r.section("[5c] WhatsApp is honestly unavailable, and never substituted")
    from Backend.client_comms import channels
    r.check("there is no WhatsApp adapter yet", channels.for_channel("whatsapp") is None)
    caps = {c["channel"]: c for c in channels.capabilities()}
    r.check("and it is reported as unconfigured rather than omitted",
            caps["whatsapp"]["configured"] is False and caps["sms"]["configured"] is False)
    r.check("email reports only what SMTP can prove -- never 'delivered'",
            "delivered" not in caps["email"]["reports"] and "read" not in caps["email"]["reports"],
            caps["email"]["reports"])
    r.check("in-app can report read, because the feed records it",
            "read" in caps["in_app"]["reports"], caps["in_app"]["reports"])

    # -----------------------------------------------------------------
    if not policy.installed():
        r.section("[6] Everything below needs the schema")
        for name in (
            "a second workspace sees nothing -- not the client, not the count",
            "the gate's five conditions, each independently",
            "one delivery per recipient per channel under two dispatcher passes",
            "an event cancelled inside the hold produces no delivery",
            "consent withdrawn mid-hold stops the send at the second gate",
            "a failing adapter retries with growing available_at, then dead-letters",
            "two concurrent outbox drains never claim the same message",
            "an SMTP connection failure defers without spending the attempt budget",
        ):
            r.block(name, "schema/client_comms.sql not applied")
        r.finish()

    database_sections(r)
    r.finish()


# ===================================================================
# Everything below needs `schema/client_comms.sql` applied.
#
# Imported lazily and inside this function so sections [1]-[5] keep their
# property of running with no database at all.
# ===================================================================

def database_sections(r: Report) -> None:
    from contextlib import contextmanager

    from Backend.auth.context import reset_context, set_context
    from Backend.authz.guard import AccessDenied
    from Backend.authz.principal import clear_cache
    from Backend.client_comms import (catalog, channels, clients, consent, events,
                                      orchestrator)
    from Backend.client_comms.channels.base import Receipt
    from Backend.db import db_cursor, fetch_all, fetch_one
    from Backend.messaging import outbox as mailer
    from authz_fixture import Fixture

    @contextmanager
    def acting_as(user, org):
        """Set the identity the service layer reads, the way a request would."""
        token = set_context({"user_id": user.id, "organization_id": org.id})
        clear_cache()
        try:
            yield
        finally:
            reset_context(token)
            clear_cache()

    fx = Fixture()
    try:
        # ---- the two firms ----------------------------------------
        owner_a = fx.user("Ownera")
        owner_b = fx.user("Ownerb")
        firm_a = fx.firm("Firm A", owner=owner_a)
        firm_b = fx.firm("Firm B", owner=owner_b)
        fx.entitle(firm_a, "free")
        fx.entitle(firm_b, "free")
        matter_a = fx.matter(firm_a, owner_a, "Client comms A", classification="client_shareable")
        matter_b = fx.matter(firm_b, owner_b, "Client comms B", classification="client_shareable")
        fx.policy(firm_a, client_messaging_enabled=True)

        with acting_as(owner_a, firm_a):
            client_a = clients.create(matter_a.uid, full_name="Rajesh Kumar",
                                      email="rajesh@client.invalid", phone="9876543210")
        with acting_as(owner_b, firm_b):
            clients.create(matter_b.uid, full_name="Other Client", email="other@client.invalid")

        # -----------------------------------------------------------
        r.section("[6] A second workspace sees nothing")
        with acting_as(owner_b, firm_b):
            denied = Report.__dict__ and None
            try:
                clients.get(client_a["uid"])
                denied = "returned it"
            except AccessDenied:
                denied = "AccessDenied"
            except Exception as exc:
                denied = type(exc).__name__
            r.check("firm B cannot read firm A's client", denied == "AccessDenied", denied)

            mine = clients.list_for_matter(matter_b.uid)
            r.check("and its own list holds only its own client",
                    [c["full_name"] for c in mine] == ["Other Client"],
                    [c["full_name"] for c in mine])

            try:
                clients.list_for_matter(matter_a.uid)
                leaked = True
            except Exception:
                leaked = False
            r.check("and it cannot list firm A's matter at all", not leaked)

        r.check("the database refuses a cross-tenant row even if code asked",
                _cross_tenant_refused(matter_a, firm_b, db_cursor))

        # -----------------------------------------------------------
        r.section("[7a] Consent cannot be recorded against an unpublished notice")
        client_row = clients.for_matter_id(matter_a.matter_id)
        published = consent.notice_version()
        with acting_as(owner_a, firm_a):
            refusal = Suite_raises(lambda: consent.grant(
                client_a["uid"], channels=["email"], method="fixture"))
        if published:
            r.check("a notice is published here, so consent records normally",
                    refusal is None and consent.state(int(client_row["id"]), "email") == "granted",
                    published)
        else:
            r.check("grant refuses with no_notice while privacy.md is an unpublished stub",
                    refusal is not None and getattr(refusal, "code", None) == "no_notice",
                    getattr(refusal, "code", refusal))

        # From here the gate is exercised with consent written **directly**.
        #
        # Publishing a privacy notice is counsel's act, not a suite's: the file
        # ships deliberately empty and inventing legal text to make a test pass
        # would be the worst possible reason to write it. So the refusal above
        # is asserted as the feature it is, and the rows below stand in for what
        # a published notice would have allowed — which keeps every downstream
        # condition genuinely tested rather than blocked behind a blank file.
        def force_consent(channel: str, state: str) -> None:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO client_consents (organization_id, client_id, channel, purpose, "
                    "state, method, notice_version) VALUES (%s, %s, %s, 'case_updates', %s, %s, %s)",
                    [firm_a.id, client_row["id"], channel, state, "suite", "suite-0"])

        force_consent("email", "granted")
        granted = consent.state(int(client_row["id"]), "email") == "granted"
        r.check("consent now reads as granted for email", granted,
                consent.state(int(client_row["id"]), "email"))

        r.section("[7b] The gate's conditions, each independently")

        def decide(**over):
            args = dict(event_type="hearing.date_set", matter_classification="client_shareable",
                        organization_id=firm_a.id, client=client_row,
                        plan_allows=True, plan_limit=None)
            args.update(over)
            return policy.evaluate(**args)

        if granted:
            base = decide()
            r.check("with everything in place it allows email", base.allowed and "email" in base.channels,
                    f"{base.allowed} {base.channels} {base.reason}")
        else:
            r.check("with everything in place it allows email", False,
                    "skipped: no published notice, so consent could not be granted")

        r.check("1. no plan allowance -> not_entitled", decide(plan_allows=False).reason == "not_entitled")
        r.check("2. over the monthly limit -> over_limit", decide(plan_limit=0).reason == "over_limit")
        r.check("3. a privileged matter -> classification",
                decide(matter_classification="privileged").reason == "classification",
                decide(matter_classification="privileged").reason)
        r.check("   an unclassified matter is refused too, not assumed safe",
                decide(matter_classification=None).reason == "classification")
        r.check("4. no client recorded -> no_client", decide(client=None).reason == "no_client")

        fx.policy(firm_a, client_messaging_enabled=False)
        r.check("5. policy switched off -> policy_disabled", decide().reason == "policy_disabled")
        fx.policy(firm_a, client_messaging_enabled=True)
        fx.policy(firm_a, client_message_events={"hearing.date_set": False})
        r.check("   a disabled event type -> event_disabled", decide().reason == "event_disabled")
        fx.policy(firm_a, client_message_events={})

        if granted:
            with acting_as(owner_a, firm_a):
                consent.withdraw(client_a["uid"], channels=["email"])
            r.check("6. consent withdrawn -> no_consent", decide().reason == "no_consent",
                    decide().reason)
            force_consent("email", "granted")
            r.check("   and consenting again restores it", decide().allowed)

        r.check("WhatsApp is refused channel_not_configured, never substituted",
                (decide().per_channel or {}).get("whatsapp") == "channel_not_configured",
                (decide().per_channel or {}).get("whatsapp"))

        # -----------------------------------------------------------
        r.section("[8] Idempotency: two dispatcher passes, one message")
        with db_cursor(commit=True) as cur:
            first = events.emit(cur, event_type="hearing.date_set", matter=matter_a,
                                actor=fx.principal(owner_a, firm_a),
                                payload={"case_ref": "FX/1", "hearing_date": "2027-01-09"},
                                send_now=True)
        r.check("the event was written", bool(first), first)
        with db_cursor(commit=True) as cur:
            again = events.emit(cur, event_type="hearing.date_set", matter=matter_a,
                                actor=fx.principal(owner_a, firm_a),
                                payload={"case_ref": "FX/1", "hearing_date": "2027-01-09"},
                                send_now=True)
        r.check("emitting the identical change again writes nothing", again is None, again)

        orchestrator.dispatch_due()
        orchestrator.dispatch_due()
        rows = fetch_all(
            "SELECT channel, recipient_kind, state, suppression_reason FROM notification_deliveries "
            "WHERE event_id = %s ORDER BY channel", [first["id"]])
        pairs = [(x["channel"], x["recipient_kind"]) for x in rows]
        r.check("two dispatcher passes made one delivery per recipient per channel",
                len(pairs) == len(set(pairs)), pairs)
        r.check("the client's email delivery exists and was not suppressed",
                any(x["channel"] == "email" and x["recipient_kind"] == "client"
                    and x["suppression_reason"] is None for x in rows),
                [(x["channel"], x["state"], x["suppression_reason"]) for x in rows])
        r.check("the lawyer got an in-app delivery too",
                any(x["channel"] == "in_app" for x in rows))
        r.check("and the event is marked dispatched once",
                (fetch_one("SELECT state FROM notification_events WHERE id = %s",
                           [first["id"]]) or {}).get("state") == "dispatched")

        # -----------------------------------------------------------
        r.section("[9] Cancelling inside the hold")
        with db_cursor(commit=True) as cur:
            held = events.emit(cur, event_type="hearing.date_set", matter=matter_a,
                               actor=fx.principal(owner_a, firm_a),
                               payload={"case_ref": "FX/2", "hearing_date": "2027-02-11"})
        r.check("it is held, not sent", held and held["state"] == "pending", held and held["state"])
        with db_cursor(commit=True) as cur:
            out = events.cancel(cur, event_uid=held["uid"], actor=fx.principal(owner_a, firm_a),
                                reason="typo")
        r.check("cancel succeeds while it is held", out.get("cancelled") is True, out)
        orchestrator.dispatch_due()
        made = fetch_one("SELECT count(*) AS n FROM notification_deliveries WHERE event_id = %s",
                         [held["id"]])
        r.check("and the dispatcher makes no delivery for it", int(made["n"]) == 0, made["n"])
        with db_cursor(commit=True) as cur:
            twice = events.cancel(cur, event_uid=held["uid"], actor=None)
        r.check("cancelling an already-cancelled event reports it rather than lying",
                twice.get("cancelled") is False, twice)

        # -----------------------------------------------------------
        # The founder's scenario in its unhappy form: the date was a typo.
        # Before 9 Dec 2026 both events dispatched and the client was told a
        # date that was never real, then told it had moved. `events.supersede`
        # existed for this and had no callers.
        r.section("[9c] A correction inside the hold retracts the wrong date")
        with db_cursor(commit=True) as cur:
            typo = events.emit(cur, event_type="hearing.date_set", matter=matter_a,
                               actor=fx.principal(owner_a, firm_a),
                               payload={"case_ref": "FX/9c", "hearing_date": "2027-04-18"})
        r.check("the mistyped date is held", typo and typo["state"] == "pending",
                typo and typo["state"])
        with db_cursor(commit=True) as cur:
            fixed = events.emit(cur, event_type="hearing.date_changed", matter=matter_a,
                                actor=fx.principal(owner_a, firm_a),
                                payload={"case_ref": "FX/9c", "hearing_date": "2027-04-19",
                                         "previous_date": "2027-04-18"})
        r.check("the correction retracts the one it replaces",
                fixed and fixed.get("superseded") == [typo["id"]],
                fixed and fixed.get("superseded"))
        states = {int(row["id"]): row["state"] for row in fetch_all(
            "SELECT id, state FROM notification_events WHERE id = ANY(%s)",
            [[typo["id"], fixed["id"]]])}
        r.check("the wrong date is superseded and the right one still holds",
                states.get(typo["id"]) == "superseded"
                and states.get(fixed["id"]) == "pending", states)
        r.check("and the correction records which event it corrects",
                fixed.get("corrects_event_id") == typo["id"], fixed.get("corrects_event_id"))
        orchestrator.dispatch_due()
        r.check("the dispatcher makes no delivery for the retracted event",
                int(fetch_one("SELECT count(*) AS n FROM notification_deliveries "
                              "WHERE event_id = %s", [typo["id"]])["n"]) == 0)
        r.check("and the correction is still held, so the hold delays it, not the sweep",
                fetch_one("SELECT state FROM notification_events WHERE id = %s",
                          [fixed["id"]])["state"] == "pending")

        # A message already sent stays sent. The client was told; rewriting
        # that record would make the history a lie, so the sweep is confined to
        # states that have not gone out.
        with db_cursor(commit=True) as cur:
            sent = events.emit(cur, event_type="hearing.date_changed", matter=matter_a,
                               actor=fx.principal(owner_a, firm_a),
                               payload={"case_ref": "FX/9c", "hearing_date": "2027-04-22",
                                        "previous_date": "2027-04-19"}, send_now=True)
        r.check("sending now retracts the correction that was still held",
                sent and sent.get("superseded") == [fixed["id"]],
                sent and sent.get("superseded"))
        orchestrator.dispatch_due()
        r.check("...and it dispatches, with a delivery of its own",
                fetch_one("SELECT state FROM notification_events WHERE id = %s",
                          [sent["id"]])["state"] == "dispatched"
                and int(fetch_one("SELECT count(*) AS n FROM notification_deliveries "
                                  "WHERE event_id = %s", [sent["id"]])["n"]) >= 1)
        with db_cursor(commit=True) as cur:
            later = events.emit(cur, event_type="hearing.date_changed", matter=matter_a,
                                actor=fx.principal(owner_a, firm_a),
                                payload={"case_ref": "FX/9c", "hearing_date": "2027-04-25",
                                         "previous_date": "2027-04-22"})
        r.check("a later correction does not retract an already-dispatched message",
                later and later.get("superseded") == []
                and fetch_one("SELECT state FROM notification_events WHERE id = %s",
                              [sent["id"]])["state"] == "dispatched",
                later and later.get("superseded"))

        # Re-saving the same thing is not a new statement, so it must not
        # retract anything -- `emit` returns None on the ON CONFLICT path.
        with db_cursor(commit=True) as cur:
            again = events.emit(cur, event_type="hearing.date_changed", matter=matter_a,
                                actor=fx.principal(owner_a, firm_a),
                                payload={"case_ref": "FX/9c", "hearing_date": "2027-04-25",
                                         "previous_date": "2027-04-22"})
        r.check("re-emitting an identical event is idempotent and retracts nothing",
                again is None and fetch_one(
                    "SELECT state FROM notification_events WHERE id = %s",
                    [later["id"]])["state"] == "pending", again)

        # A reminder is about a date the client already has. If it shared the
        # hearing_date subject, a routine reminder would silently retract a
        # pending change to that very date.
        with db_cursor(commit=True) as cur:
            remind = events.emit(cur, event_type="hearing.reminder", matter=matter_a,
                                 actor=fx.principal(owner_a, firm_a),
                                 payload={"case_ref": "FX/9c", "hearing_date": "2027-04-25"})
        r.check("a reminder does not retract a pending date change",
                remind and remind.get("superseded") == []
                and fetch_one("SELECT state FROM notification_events WHERE id = %s",
                              [later["id"]])["state"] == "pending",
                remind and remind.get("superseded"))
        r.check("and a date change does not retract a pending reminder",
                remind["state"] == "pending"
                and catalog.types_for_subject(catalog.SUBJECT_HEARING_REMINDER)
                == ("hearing.reminder",))

        # ⚠️ The hazard the first version of this sweep walked straight into: a
        # `confirm` event waits on a lawyer and may never be sent at all, so if
        # it retracted a held message and was then never confirmed, the client
        # would be told *nothing*. Caught by `client-comms-check.mjs` against
        # the real seed, which is why this pair of assertions exists.
        with db_cursor(commit=True) as cur:
            standing = events.emit(cur, event_type="hearing.date_changed", matter=matter_a,
                                   actor=fx.principal(owner_a, firm_a),
                                   payload={"case_ref": "FX/9d", "hearing_date": "2027-06-01",
                                            "previous_date": "2027-04-30"})
        with db_cursor(commit=True) as cur:
            pending_confirm = events.emit(
                cur, event_type="hearing.cancelled", matter=matter_a,
                actor=fx.principal(owner_a, firm_a),
                payload={"case_ref": "FX/9d", "previous_date": "2027-06-01"})
        r.check("a cancellation awaiting a lawyer retracts nothing by merely existing",
                pending_confirm and pending_confirm["state"] == "awaiting_approval"
                and pending_confirm.get("superseded") == []
                and fetch_one("SELECT state FROM notification_events WHERE id = %s",
                              [standing["id"]])["state"] == "pending",
                pending_confirm and pending_confirm.get("superseded"))
        with db_cursor(commit=True) as cur:
            approved = events.approve(cur, event_uid=pending_confirm["uid"],
                                      actor=fx.principal(owner_a, firm_a))
        r.check("...and retracts it the moment the lawyer confirms it goes",
                approved.get("approved") is True
                and approved.get("superseded") == [standing["id"]]
                and fetch_one("SELECT state FROM notification_events WHERE id = %s",
                              [standing["id"]])["state"] == "superseded",
                approved)

        # Scoped to the matter: firm A's other matters, and firm B's, are not
        # touched by a correction here.
        with db_cursor(commit=True) as cur:
            other = events.emit(cur, event_type="hearing.date_set", matter=matter_b,
                                actor=fx.principal(owner_b, firm_b),
                                payload={"case_ref": "FXB/9c", "hearing_date": "2027-05-05"})
        with db_cursor(commit=True) as cur:
            events.emit(cur, event_type="hearing.date_changed", matter=matter_a,
                        actor=fx.principal(owner_a, firm_a),
                        payload={"case_ref": "FX/9c", "hearing_date": "2027-04-30",
                                 "previous_date": "2027-04-25"})
        r.check("a correction on one matter leaves another workspace's event held",
                other and fetch_one("SELECT state FROM notification_events WHERE id = %s",
                                    [other["id"]])["state"] == "pending")

        # -----------------------------------------------------------
        r.section("[10] Consent withdrawn mid-hold stops the send")
        with db_cursor(commit=True) as cur:
            mid = events.emit(cur, event_type="hearing.date_set", matter=matter_a,
                              actor=fx.principal(owner_a, firm_a),
                              payload={"case_ref": "FX/3", "hearing_date": "2027-03-03"},
                              send_now=True)
        orchestrator.dispatch_due()
        before_state = fetch_one(
            "SELECT state FROM notification_deliveries WHERE event_id = %s AND channel = 'email' "
            "AND recipient_kind = 'client'", [mid["id"]])
        r.check("the email delivery is scheduled", bool(before_state), before_state)

        with acting_as(owner_a, firm_a):
            stopped = consent.withdraw(client_a["uid"], channels=["email"], reason="client asked")
        r.check("withdrawing stops the waiting delivery immediately",
                stopped["stopped_pending"] >= 1, stopped)
        after_state = fetch_one(
            "SELECT state, suppression_reason FROM notification_deliveries WHERE event_id = %s "
            "AND channel = 'email' AND recipient_kind = 'client'", [mid["id"]])
        r.check("...and records why, as a code", after_state
                and after_state["state"] == "suppressed"
                and after_state["suppression_reason"] == "no_consent", after_state)

        # The second gate: a delivery that somehow survived must still refuse.
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE notification_deliveries SET state = 'scheduled', "
                        "suppression_reason = NULL, available_at = NOW() WHERE event_id = %s "
                        "AND channel = 'email' AND recipient_kind = 'client'", [mid["id"]])
        orchestrator.deliver_due()
        resettled = fetch_one(
            "SELECT state, suppression_reason FROM notification_deliveries WHERE event_id = %s "
            "AND channel = 'email' AND recipient_kind = 'client'", [mid["id"]])
        r.check("the gate at send refuses it again, so no mail is queued",
                resettled and resettled["state"] == "suppressed"
                and resettled["suppression_reason"] == "no_consent", resettled)
        queued = fetch_one(
            "SELECT count(*) AS n FROM outbound_messages WHERE kind = 'client_update' "
            "AND recipient = %s", ["rajesh@client.invalid"])
        r.check("no client_update mail exists for that address at all", int(queued["n"]) == 0,
                queued["n"])

        force_consent("email", "granted")

        # -----------------------------------------------------------
        r.section("[11] A failing channel: backoff, then dead-letter")
        with db_cursor(commit=True) as cur:
            fail_event = events.emit(cur, event_type="hearing.date_set", matter=matter_a,
                                     actor=fx.principal(owner_a, firm_a),
                                     payload={"case_ref": "FX/4", "hearing_date": "2027-04-04"},
                                     send_now=True)
        orchestrator.dispatch_due()
        target = fetch_one(
            "SELECT id FROM notification_deliveries WHERE event_id = %s AND channel = 'email' "
            "AND recipient_kind = 'client'", [fail_event["id"]])
        r.check("there is a delivery to fail", bool(target), target)

        real = channels.ADAPTERS["email"]

        class Flaky:
            def capabilities(self):
                return real.capabilities()

            def send(self, cur, delivery, message):
                return Receipt("transient", "queued", error_code="PretendTimeout")

        channels.ADAPTERS["email"] = Flaky()
        try:
            seen = []
            # One more round than the attempt ceiling, so the dead-letter is reached.
            for _ in range(orchestrator.MAX_ATTEMPTS + 1):
                with db_cursor(commit=True) as cur:
                    cur.execute("UPDATE notification_deliveries SET available_at = NOW() "
                                "WHERE id = %s AND state IN ('scheduled','queued')", [target["id"]])
                orchestrator.deliver_due()
                row = fetch_one("SELECT attempts, state, last_error_code FROM "
                                "notification_deliveries WHERE id = %s", [target["id"]])
                seen.append((row["attempts"], row["state"]))
                if row["state"] == "failed":
                    break
            r.check("each transient failure spends one attempt",
                    [a for a, _ in seen] == sorted({a for a, _ in seen}), seen)
            r.check("the error is recorded as a code, not a sentence",
                    (row.get("last_error_code") or "") == "PretendTimeout", row.get("last_error_code"))
            r.check("and at the ceiling it dead-letters rather than retrying for ever",
                    row["state"] == "failed" and int(row["attempts"]) >= orchestrator.MAX_ATTEMPTS,
                    (row["attempts"], row["state"]))
        finally:
            channels.ADAPTERS["email"] = real

        # -----------------------------------------------------------
        r.section("[12] The mailer: two drains never claim the same message")
        marker = f"concurrency-{fx.run}@client.invalid"
        with db_cursor(commit=True) as cur:
            for n in range(8):
                mailer.queue(cur, recipient=marker, kind="client_update",
                             subject=f"Fixture {n}", body="Fixture body.",
                             organization_id=firm_a.id,
                             idempotency_key=f"fx-conc-{fx.run}-{n}")
        total = fetch_one("SELECT count(*) AS n FROM outbound_messages WHERE recipient = %s",
                          [marker])
        r.check("eight messages are queued", int(total["n"]) == 8, total["n"])

        with db_cursor(commit=True) as cur:
            repeat = mailer.queue(cur, recipient=marker, kind="client_update", subject="Fixture 0",
                                  body="Fixture body.", organization_id=firm_a.id,
                                  idempotency_key=f"fx-conc-{fx.run}-0")
        r.check("queueing the same idempotency key again writes nothing", repeat is None,
                repeat or "None")

        import threading
        claims: list[list[int]] = []
        lock = threading.Lock()

        def drain():
            got = mailer._claim(4)
            with lock:
                claims.append([int(x["id"]) for x in got])

        threads = [threading.Thread(target=drain) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        flat = [i for batch in claims for i in batch]
        r.check("two concurrent drains claimed disjoint sets",
                len(flat) == len(set(flat)), claims)
        r.check("...and between them they claimed something", len(flat) > 0, len(flat))

        r.section("[12b] An SMTP outage defers without spending the attempt budget")
        rows_before = fetch_all(
            "SELECT id, attempts, available_at FROM outbound_messages WHERE recipient = %s "
            "ORDER BY id", [marker])
        mailer._defer_claimed([dict(x) for x in rows_before], TimeoutError("smtp unreachable"))
        rows_after = fetch_all(
            "SELECT id, attempts, available_at, last_error, status FROM outbound_messages "
            "WHERE recipient = %s ORDER BY id", [marker])
        r.check("attempts are unchanged -- an outage is not the message's fault",
                [x["attempts"] for x in rows_before] == [x["attempts"] for x in rows_after],
                [x["attempts"] for x in rows_after])
        r.check("every row was deferred into the future",
                all(a["available_at"] < b["available_at"]
                    for a, b in zip(rows_before, rows_after)),
                "deferred")
        r.check("none was marked failed, so the queue survives the outage",
                all(x["status"] == "queued" for x in rows_after),
                sorted({x["status"] for x in rows_after}))
        r.check("the cause is recorded as a type name only",
                all((x["last_error"] or "") == "TimeoutError" for x in rows_after),
                sorted({x["last_error"] for x in rows_after}))
        # -----------------------------------------------------------
        # Appended at the END, never mid-file: a section inserted higher up
        # consumes the scripted answers the later ones expect.
        r.section("[13] Dispatched with nobody to tell: the premise the Client screen reads")
        # ⚠️ **The frontend derives "Sent" from the delivery rows, not from the
        # event state**, because `_claim_events` marks every due event
        # `dispatched` before `dispatch_one` looks for a recipient. On a matter
        # with no client that produced a green "Sent" chip over an event that
        # reached nobody, which a lawyer would keep as proof the client knew the
        # date. `lib/client-comms-data.ts::updateStateMeta` tells the cases apart
        # by one fact: **no client recorded means no client delivery row at
        # all**, which `dispatch_one` does deliberately rather than writing a
        # suppressed row addressed to nobody. That is a premise of the screen
        # now, so it is asserted here rather than left to a comment.
        matter_c = fx.matter(firm_a, owner_a, "Client comms C", classification="client_shareable")
        with db_cursor(commit=True) as cur:
            silent = events.emit(cur, event_type="hearing.date_set", matter=matter_c,
                                 actor=fx.principal(owner_a, firm_a),
                                 payload={"case_ref": "FX/3", "hearing_date": "2027-03-04"},
                                 send_now=True)
        r.check("an event is written even with no client on the matter", bool(silent), silent)
        r.check("...and the matter really has no client",
                clients.for_matter_id(matter_c.matter_id) is None)

        orchestrator.dispatch_due()
        c_rows = fetch_all(
            "SELECT recipient_kind, state, suppression_reason FROM notification_deliveries "
            "WHERE event_id = %s", [silent["id"]])
        r.check("the event is still marked dispatched -- it was picked up, not delivered",
                (fetch_one("SELECT state FROM notification_events WHERE id = %s",
                           [silent["id"]]) or {}).get("state") == "dispatched")
        r.check("NO client delivery row exists, which is what the screen reads",
                not any(x["recipient_kind"] == "client" for x in c_rows),
                [(x["recipient_kind"], x["state"], x["suppression_reason"]) for x in c_rows])
        r.check("...and the firm's own people were told regardless",
                any(x["recipient_kind"] == "user" for x in c_rows),
                [x["recipient_kind"] for x in c_rows])
    finally:
        _purge(fx)
        fx.cleanup()


def _cross_tenant_refused(matter, other_firm, db_cursor) -> bool:
    """The `trg_same_org` trigger refuses a client pointing at another org's matter."""
    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO matter_clients (organization_id, matter_id, full_name, email_normalized) "
                "VALUES (%s, %s, %s, %s)",
                [other_firm.id, matter.matter_id, "Cross tenant", "x@client.invalid"])
        return False
    except Exception as exc:
        return "cross-tenant reference" in str(exc)


def _purge(fx) -> None:
    """Remove what this suite made that the fixture's own cleanup does not know about."""
    from Backend.db import db_cursor

    try:
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM outbound_messages WHERE recipient LIKE %s", [f"%{fx.run}%"])
            cur.execute("DELETE FROM outbound_messages WHERE recipient = %s",
                        ["rajesh@client.invalid"])
            cur.execute("DELETE FROM outbound_messages WHERE recipient = %s",
                        ["other@client.invalid"])
    except Exception:
        return


if __name__ == "__main__":
    main()
