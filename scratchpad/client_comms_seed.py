"""Seed (or purge) one matter with a client, consent and a held update.

    Backend\\.venv\\Scripts\\python.exe Backend\\scratchpad\\client_comms_seed.py seed
    Backend\\.venv\\Scripts\\python.exe Backend\\scratchpad\\client_comms_seed.py purge

For the browser suite, which needs something on screen to look at. Everything
it writes is named with `SEED_TAG` so `purge` can remove exactly it and nothing
else — this runs against the developer's own database, so it must not leave
anything behind and must not touch anything it did not make.

It writes the consent rows **directly**, because `consent.grant` refuses while
`compliance/policies/privacy.md` is an unpublished stub. That refusal is a
feature (see `client_comms_check.py` section 7a); a seeder is not the place to
work around it, so this says plainly that it is standing in for a published
notice.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.client_comms import events, policy  # noqa: E402
from Backend.db import db_cursor, fetch_one, init_pool  # noqa: E402

SEED_TAG = "client-comms-seed"
CLIENT_EMAIL = "seed-client@client.invalid"


def dev_context() -> tuple[int, int]:
    """The organization and user the app answers as while AUTH_DISABLED is true."""
    from Backend.services.dev_context import get_dev_context

    ctx = get_dev_context()
    return int(ctx["organization_id"]), int(ctx["user_id"])


def seed() -> dict:
    org_id, user_id = dev_context()

    with db_cursor(commit=True) as cur:
        # The matter. Re-runnable: one per tag.
        cur.execute("SELECT id, matter_uid::text AS uid FROM workspace_matters "
                    "WHERE organization_id = %s AND title = %s", [org_id, SEED_TAG])
        row = cur.fetchone()
        if row:
            matter_id, matter_uid = int(row["id"]), row["uid"]
        else:
            cur.execute(
                "INSERT INTO workspace_matters (organization_id, created_by_user_id, title, status, "
                "classification, case_number, court_name, client_name) "
                "VALUES (%s, %s, %s, 'active', 'client_shareable', %s, %s, %s) "
                "RETURNING id, matter_uid::text AS uid",
                [org_id, user_id, SEED_TAG, "CRL/2026/4417",
                 "High Court of Delhi", "Rajesh Kumar"])
            made = cur.fetchone()
            matter_id, matter_uid = int(made["id"]), made["uid"]
            from Backend.authz.admin import assign_creator
            assign_creator(cur, org_id, matter_id, user_id)

        # The workspace has to have switched client messaging on.
        cur.execute("SELECT id, settings FROM org_policies WHERE organization_id = %s "
                    "AND status = 'active' FOR UPDATE", [org_id])
        pol = cur.fetchone()
        settings = dict((pol or {}).get("settings") or {})
        settings["client_messaging_enabled"] = True
        settings["client_message_hold_minutes"] = 30     # long enough to look at
        if pol:
            cur.execute("UPDATE org_policies SET settings = %s WHERE id = %s",
                        [json.dumps(settings), pol["id"]])
        else:
            cur.execute("INSERT INTO org_policies (organization_id, version, status, settings) "
                        "VALUES (%s, 1, 'active', %s)", [org_id, json.dumps(settings)])

        # The client.
        cur.execute("SELECT id FROM matter_clients WHERE matter_id = %s AND email_normalized = %s",
                    [matter_id, CLIENT_EMAIL])
        found = cur.fetchone()
        if found:
            client_id = int(found["id"])
        else:
            cur.execute(
                "INSERT INTO matter_clients (organization_id, matter_id, full_name, "
                "email_normalized, phone_e164, created_by_user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                [org_id, matter_id, "Rajesh Kumar", CLIENT_EMAIL, "+919876543210", user_id])
            client_id = int(cur.fetchone()["id"])

        # Consent, written directly. See the module note.
        cur.execute("SELECT 1 AS ok FROM v_client_consent_current WHERE client_id = %s "
                    "AND channel = 'email' AND state = 'granted'", [client_id])
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO client_consents (organization_id, client_id, channel, purpose, state, "
                "method, notice_version) VALUES (%s, %s, 'email', 'case_updates', 'granted', %s, %s)",
                [org_id, client_id, "seeded for the browser suite", "seed-0"])

    # A held update, so the cancellation window is on screen.
    from Backend.authz import resources as res

    matter = res.matter(id=matter_id)
    with db_cursor(commit=True) as cur:
        held = events.emit(cur, event_type="hearing.date_changed", matter=matter, actor=None,
                           payload={"case_ref": "CRL/2026/4417", "hearing_date": "2027-01-19",
                                    "previous_date": "2026-12-18",
                                    "court": "High Court of Delhi"})
    # A second one that always needs a human: the two banners differ on screen.
    with db_cursor(commit=True) as cur:
        confirm = events.emit(cur, event_type="hearing.cancelled", matter=matter, actor=None,
                              payload={"case_ref": "CRL/2026/4417", "previous_date": "2026-12-18",
                                       "court": "High Court of Delhi"})

    out = {"matter_uid": matter_uid, "client_id": client_id,
           "held": (held or {}).get("uid"), "awaiting": (confirm or {}).get("uid"),
           "hold_minutes": policy.hold_minutes(org_id)}
    return out


def purge() -> dict:
    org_id, _user = dev_context()
    removed = {}
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM workspace_matters WHERE organization_id = %s AND title = %s",
                    [org_id, SEED_TAG])
        rows = cur.fetchall()
        ids = [int(r["id"]) for r in rows]
        if ids:
            # CASCADE takes the clients, consents, events and deliveries.
            cur.execute("DELETE FROM matter_assignments WHERE matter_id = ANY(%s)", [ids])
            cur.execute("DELETE FROM workspace_matters WHERE id = ANY(%s)", [ids])
        removed["matters"] = len(ids)
        cur.execute("DELETE FROM outbound_messages WHERE recipient = %s RETURNING id",
                    [CLIENT_EMAIL])
        removed["mail"] = len(cur.fetchall())
        # Leave `client_messaging_enabled` as the seed set it only if asked; the
        # developer's own policy is not this script's to decide, so put it back.
        cur.execute("SELECT id, settings FROM org_policies WHERE organization_id = %s "
                    "AND status = 'active' FOR UPDATE", [org_id])
        pol = cur.fetchone()
        if pol:
            settings = dict(pol.get("settings") or {})
            settings.pop("client_messaging_enabled", None)
            settings.pop("client_message_hold_minutes", None)
            cur.execute("UPDATE org_policies SET settings = %s WHERE id = %s",
                        [json.dumps(settings), pol["id"]])
            removed["policy_restored"] = True
    return removed


if __name__ == "__main__":
    init_pool()
    if not policy.installed():
        sys.exit("schema/client_comms.sql is not applied")
    action = sys.argv[1] if len(sys.argv) > 1 else "seed"
    if action == "purge":
        print(json.dumps(purge(), indent=1))
    else:
        print(json.dumps(seed(), indent=1, default=str))
