"""Consent to be contacted: per client, per channel, append-only.

Nothing in this product recorded consent before. `policy_acceptances` is the
nearest thing and answers a different question — which version of which notice
an *account holder* accepted. A lawyer's client is not an account holder and
has no account to accept anything with.

## Append-only, and why that is not pedantry

A withdrawal is a new row, never an update. The reason is evidentiary: when a
client later asks why they were messaged on the 14th, the answer has to be
"because on the 2nd you agreed, and here is the row, with the notice version
you were shown" — and that answer must survive the withdrawal that came after.
An `UPDATE` would destroy exactly the record that justifies the send.

`v_client_consent_current` is the newest row per (client, channel); the gate
reads the view, auditors read the table.

## ⚠️ Consent against no notice is not consent

`compliance/policies/privacy.md` is a nine-line stub with `published: false`
and no body — *"the text is counsel's to write."* `retention_matrix.md` records
the consequence: since no notice is published, *"nothing has been promised
yet."*

So `grant()` **refuses** while no privacy notice is published. That is not
defensive coding; a consent record pointing at a blank file would be worse than
no consent record, because it would look like compliance. The machinery it
waits on is already built and tested: `policies/service.py` publishes only a
file with a version and a body, and changing published text requires changing
the version.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.authz import resources as res
from Backend.authz.audit import change as audit_change
from Backend.client_comms import clients as clients_mod
from Backend.client_comms.policy import installed
from Backend.db import db_cursor, fetch_all, fetch_one
from Backend.policies import service as policies

CHANNELS: tuple[str, ...] = ("email", "whatsapp", "sms")
PURPOSE = "case_updates"

#: Which published notice governs being contacted about a matter.
NOTICE_KEY = "privacy"

CLIENT_CONSENT_CHANGED = "CLIENT_CONSENT_CHANGED"


class ConsentError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code          # invalid | not_found | no_notice | not_installed
        self.message = message


def notice_version() -> str | None:
    """The published privacy notice's version, or `None` while it is a stub."""
    for policy in policies.published():
        if policy.get("key") == NOTICE_KEY:
            return str(policy.get("version") or "") or None
    return None


def state(client_id: int, channel: str) -> str | None:
    """`granted`, `withdrawn`, or `None` when never asked."""
    row = fetch_one(
        "SELECT state FROM v_client_consent_current WHERE client_id = %s AND channel = %s",
        [client_id, channel])
    return (row or {}).get("state")


def current(client_id: int) -> dict[str, dict[str, Any]]:
    """Every channel's current state for one client."""
    rows = fetch_all(
        "SELECT channel, state, purpose, notice_version, created_at "
        "FROM v_client_consent_current WHERE client_id = %s", [client_id])
    return {r["channel"]: {"state": r["state"], "purpose": r["purpose"],
                           "notice_version": r["notice_version"],
                           "recorded_at": r["created_at"]} for r in rows}


def history(client_uid: str) -> list[dict[str, Any]]:
    """Every consent row for a client, newest first. The evidentiary view."""
    if not installed():
        raise ConsentError("not_installed", "Client communication is not set up on this deployment.")
    client = clients_mod.get(client_uid)
    if not client:
        raise ConsentError("not_found", "That client is not recorded.")
    return fetch_all(
        """
        SELECT c.channel, c.state, c.purpose, c.method, c.notice_version,
               c.evidence_ref, c.created_at, u.full_name AS recorded_by
          FROM client_consents c
          LEFT JOIN app_users u ON u.id = c.recorded_by_user_id
         WHERE c.client_id = %s
         ORDER BY c.id DESC
        """,
        [int(client["id"])])


def _authorize(client_uid: str, verb: str = "edit"):
    """The matter decides, as it does for every other client record."""
    client = clients_mod.get(client_uid)
    if not client:
        raise ConsentError("not_found", "That client is not recorded.")
    p = guard.principal()
    matter = guard.require("matter.view", res.matter(client["matter_uid"]), who=p)
    guard.require(f"section.{verb}", res.section(matter, clients_mod.SECTION), who=p)
    return p, matter, client


def grant(client_uid: str, *, channels: list[str], method: str,
          evidence_ref: str | None = None) -> dict[str, Any]:
    """Record that this client agreed to be contacted on these channels.

    `method` is how it was obtained, in the lawyer's own words — "signed
    engagement letter", "confirmed on the phone, 2 Dec". It is required,
    because a consent record that cannot say how it was obtained is not
    evidence of anything.
    """
    if not installed():
        raise ConsentError("not_installed", "Client communication is not set up on this deployment.")
    version = notice_version()
    if not version:
        raise ConsentError(
            "no_notice",
            "No privacy notice is published yet, so consent cannot be recorded against one. "
            "Publish the notice first.")

    picked = sorted({c for c in (channels or []) if c in CHANNELS})
    if not picked:
        raise ConsentError("invalid", f"Choose at least one of: {', '.join(CHANNELS)}.")
    how = (method or "").strip()
    if not how:
        raise ConsentError("invalid", "Record how this consent was obtained.")

    p, matter, client = _authorize(client_uid)

    # A channel with no address cannot be consented to: the consent would be
    # for a recipient that does not exist.
    missing = [c for c in picked
               if (c == "email" and not client.get("email_normalized"))
               or (c in ("whatsapp", "sms") and not client.get("phone_e164"))]
    if missing:
        raise ConsentError("invalid",
                           f"Record an address for {', '.join(missing)} before consenting to it.")

    with db_cursor(commit=True) as cur:
        for channel in picked:
            cur.execute(
                """
                INSERT INTO client_consents
                       (organization_id, client_id, channel, purpose, state, method,
                        notice_version, evidence_ref, recorded_by_user_id)
                VALUES (%s, %s, %s, %s, 'granted', %s, %s, %s, %s)
                """,
                [client["organization_id"], client["id"], channel, PURPOSE, how[:200],
                 version, (evidence_ref or None), p.user_id])
        audit_change(cur, p, CLIENT_CONSENT_CHANGED, organization_id=matter.org_id,
                     resource_type="matter", resource_id=client["matter_uid"],
                     action="client.consent.grant", matter_id=matter.matter_id, feature="matter",
                     metadata={"client_uid": client_uid, "channels": picked,
                               "notice_version": version})
    return {"granted": picked, "notice_version": version}


def withdraw(client_uid: str, *, channels: list[str], reason: str | None = None) -> dict[str, Any]:
    """Record that this client no longer agrees. Takes effect immediately.

    A message already inside its cancellation window stops: `policy.evaluate`
    is re-run at send, not only at dispatch, exactly so that this works.
    """
    if not installed():
        raise ConsentError("not_installed", "Client communication is not set up on this deployment.")
    picked = sorted({c for c in (channels or []) if c in CHANNELS})
    if not picked:
        raise ConsentError("invalid", f"Choose at least one of: {', '.join(CHANNELS)}.")

    p, matter, client = _authorize(client_uid)
    with db_cursor(commit=True) as cur:
        for channel in picked:
            cur.execute(
                """
                INSERT INTO client_consents
                       (organization_id, client_id, channel, purpose, state, method,
                        recorded_by_user_id)
                VALUES (%s, %s, %s, %s, 'withdrawn', %s, %s)
                """,
                [client["organization_id"], client["id"], channel, PURPOSE,
                 (reason or "withdrawn")[:200], p.user_id])
        # Anything still held for this client on this channel stops now rather
        # than when its hold expires.
        cur.execute(
            """
            UPDATE notification_deliveries
               SET state = 'suppressed', suppression_reason = 'no_consent'
             WHERE client_id = %s AND channel = ANY(%s)
               AND state IN ('scheduled', 'queued')
            """,
            [client["id"], picked])
        stopped = cur.rowcount
        audit_change(cur, p, CLIENT_CONSENT_CHANGED, organization_id=matter.org_id,
                     resource_type="matter", resource_id=client["matter_uid"],
                     action="client.consent.withdraw", matter_id=matter.matter_id,
                     feature="matter",
                     metadata={"client_uid": client_uid, "channels": picked,
                               "stopped_pending": int(stopped or 0)})
    return {"withdrawn": picked, "stopped_pending": int(stopped or 0)}
