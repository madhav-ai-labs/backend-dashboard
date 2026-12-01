"""The client as a contactable record, with a validated address.

`matter_entities` already holds the people in a matter, with a `client` role and
a `contact JSONB` column — and that column is read by two pass-through call
sites with no key ever read out of it. There is no normalisation, no
validation, no verification and no consent. A legal communication is not
something to address from a free-text blob nobody parses, so this table holds a
client the product can actually reach, and points back at the entity row by
`entity_id` when the lawyer has recorded one.

Normalisation happens **here, once**, because consent is looked up by the same
value a message is sent to. If the two ever disagreed, a withdrawn consent
would stop one spelling of an address and not another.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import guard
from Backend.authz import resources as res
from Backend.authz.audit import change as audit_change
from Backend.client_comms.policy import installed
from Backend.db import db_cursor, fetch_all, fetch_one
from Backend.sharing.service import normalize_email

#: The section a client record belongs to for authorization. `matter` rather
#: than a new feature: a client is part of what the matter records, and
#: inventing a feature would mean every existing role profile silently lacks it.
SECTION = "entities"

MATTER_CLIENT_CHANGED = "MATTER_CLIENT_CHANGED"

#: E.164: a leading +, a country code that cannot start with 0, up to 15 digits
#: in total. Deliberately strict — a number that is merely plausible is how a
#: client update reaches a stranger.
_E164 = re.compile(r"^\+[1-9]\d{7,14}$")


class ClientError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code          # invalid | not_found | conflict | not_installed
        self.message = message


def _require_installed() -> None:
    if not installed():
        raise ClientError("not_installed",
                          "Client communication is not set up on this deployment.")


def normalize_phone(raw: str | None) -> str | None:
    """E.164, or `ClientError`. Spaces, dashes and brackets are forgiven.

    An Indian ten-digit number typed without a country code is accepted and
    assumed `+91`, because that is what a lawyer in this product will type and
    silently failing on it would be worse than the assumption. Anything else
    must arrive fully qualified.
    """
    if raw is None:
        return None
    text = re.sub(r"[\s\-()]", "", str(raw).strip())
    if not text:
        return None
    if re.fullmatch(r"\d{10}", text):
        text = f"+91{text}"
    elif text.startswith("00"):
        text = f"+{text[2:]}"
    elif not text.startswith("+"):
        raise ClientError("invalid",
                          "Enter the phone number with its country code, like +91 98765 43210.")
    if not _E164.match(text):
        raise ClientError("invalid", "That phone number does not look complete.")
    return text


def _matter(matter_uid: str, verb: str = "view"):
    """The matter, and the right to act on its people, or a 404-shaped refusal."""
    p = guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require(f"section.{verb}", res.section(matter, SECTION), who=p)
    return p, matter


def _writable(matter) -> None:
    state = (matter.state or {}) if hasattr(matter, "state") else {}
    if str(state.get("retention_state") or "active") != "active":
        raise ClientError("conflict", "This matter is not active.")


def list_for_matter(matter_uid: str) -> list[dict[str, Any]]:
    """Every client on the matter, with their consent state per channel."""
    _require_installed()
    _p, matter = _matter(matter_uid)
    rows = fetch_all(
        """
        SELECT c.id, c.client_uid::text AS uid, c.full_name, c.email_normalized,
               c.phone_e164, c.preferred_language, c.status, c.created_at,
               c.entity_id, e.entity_uid::text AS entity_uid
          FROM matter_clients c
          LEFT JOIN matter_entities e ON e.id = c.entity_id
         WHERE c.matter_id = %s
         ORDER BY c.created_at
        """,
        [matter.matter_id])
    if not rows:
        return []
    consents = fetch_all(
        "SELECT client_id, channel, state, notice_version, created_at "
        "FROM v_client_consent_current WHERE client_id = ANY(%s)",
        [[int(r["id"]) for r in rows]])
    by_client: dict[int, dict[str, Any]] = {}
    for row in consents:
        by_client.setdefault(int(row["client_id"]), {})[row["channel"]] = {
            "state": row["state"],
            "notice_version": row["notice_version"],
            "recorded_at": row["created_at"],
        }
    out = []
    for row in rows:
        item = dict(row)
        item.pop("id", None)
        item["consent"] = by_client.get(int(row["id"]), {})
        out.append(item)
    return out


def get(client_uid: str) -> dict[str, Any] | None:
    """One client by uid, scoped to a matter the caller may see."""
    _require_installed()
    row = fetch_one(
        """
        SELECT c.id, c.client_uid::text AS uid, c.organization_id, c.matter_id,
               c.full_name, c.email_normalized, c.phone_e164, c.preferred_language,
               c.status, m.matter_uid::text AS matter_uid
          FROM matter_clients c
          JOIN workspace_matters m ON m.id = c.matter_id
         WHERE c.client_uid = %s
        """,
        [client_uid])
    if not row:
        return None
    # Authorize through the matter rather than the row: one place decides.
    _matter(row["matter_uid"])
    return row


def create(matter_uid: str, *, full_name: str, email: str | None = None,
           phone: str | None = None, language: str = "en",
           entity_uid: str | None = None) -> dict[str, Any]:
    """Record a client the product can reach. Needs `section.edit` on the matter."""
    _require_installed()
    p, matter = _matter(matter_uid, "edit")
    _writable(matter)

    name = (full_name or "").strip()
    if not name:
        raise ClientError("invalid", "A client needs a name.")
    if len(name) > 200:
        raise ClientError("invalid", "That name is too long.")

    address = normalize_email(email) if email else None
    number = normalize_phone(phone)
    if not address and not number:
        raise ClientError("invalid",
                          "Record an email address or a phone number, so there is a way to reach them.")

    entity_id = None
    if entity_uid:
        row = fetch_one("SELECT id FROM matter_entities WHERE entity_uid = %s AND matter_id = %s",
                        [entity_uid, matter.matter_id])
        if not row:
            raise ClientError("not_found", "That person is not recorded on this matter.")
        entity_id = int(row["id"])

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO matter_clients
                   (organization_id, matter_id, entity_id, full_name, email_normalized,
                    phone_e164, preferred_language, created_by_user_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING client_uid::text AS uid, full_name, email_normalized, phone_e164,
                      preferred_language, status, created_at
            """,
            [matter.org_id, matter.matter_id, entity_id, name, address, number,
             (language or "en")[:16], p.user_id])
        created = dict(cur.fetchone())
        audit_change(cur, p, MATTER_CLIENT_CHANGED, organization_id=matter.org_id,
                     resource_type="matter", resource_id=matter_uid, action="client.create",
                     matter_id=matter.matter_id, feature="matter",
                     # The name and address are in the row, not the audit line.
                     metadata={"client_uid": created["uid"],
                               "channels": [c for c, v in (("email", address), ("whatsapp", number)) if v]})
    created["consent"] = {}
    return created


def update(client_uid: str, *, full_name: str | None = None, email: str | None = None,
           phone: str | None = None, language: str | None = None) -> dict[str, Any]:
    """Correct a client's details.

    ⚠️ Changing an address does **not** carry the old address's consent across.
    `consent.py` keys consent to the client and the channel, and a changed
    address is a different recipient — the caller is told to ask again.
    """
    _require_installed()
    current = get(client_uid)
    if not current:
        raise ClientError("not_found", "That client is not recorded.")
    p, matter = _matter(current["matter_uid"], "edit")
    _writable(matter)

    sets: list[str] = []
    params: list[Any] = []
    changed: list[str] = []
    if full_name is not None:
        name = full_name.strip()
        if not name:
            raise ClientError("invalid", "A client needs a name.")
        sets.append("full_name = %s")
        params.append(name[:200])
        changed.append("full_name")
    if email is not None:
        sets.append("email_normalized = %s")
        params.append(normalize_email(email) if email else None)
        changed.append("email")
    if phone is not None:
        sets.append("phone_e164 = %s")
        params.append(normalize_phone(phone))
        changed.append("phone")
    if language is not None:
        sets.append("preferred_language = %s")
        params.append((language or "en")[:16])
        changed.append("language")
    if not sets:
        return {"changed": False}

    with db_cursor(commit=True) as cur:
        cur.execute(
            f"UPDATE matter_clients SET {', '.join(sets)}, updated_at = NOW() "
            f"WHERE client_uid = %s RETURNING email_normalized, phone_e164",
            [*params, client_uid])
        row = cur.fetchone()
        if not row:
            raise ClientError("not_found", "That client is not recorded.")
        if not row["email_normalized"] and not row["phone_e164"]:
            # The CHECK would refuse this anyway; saying so is kinder.
            raise ClientError("invalid",
                              "A client needs an email address or a phone number.")
        # An address that changed invalidates the consent recorded against it.
        for field, channels in (("email", ("email",)), ("phone", ("whatsapp", "sms"))):
            if field in changed:
                for channel in channels:
                    cur.execute(
                        """
                        INSERT INTO client_consents
                               (organization_id, client_id, channel, state, method, recorded_by_user_id)
                        SELECT organization_id, id, %s, 'withdrawn', 'address_changed', %s
                          FROM matter_clients WHERE client_uid = %s
                           AND EXISTS (SELECT 1 FROM v_client_consent_current v
                                        WHERE v.client_id = matter_clients.id
                                          AND v.channel = %s AND v.state = 'granted')
                        """,
                        [channel, p.user_id, client_uid, channel])
        audit_change(cur, p, MATTER_CLIENT_CHANGED, organization_id=matter.org_id,
                     resource_type="matter", resource_id=current["matter_uid"],
                     action="client.update", matter_id=matter.matter_id, feature="matter",
                     metadata={"client_uid": client_uid, "fields": sorted(changed)})
    return {"changed": True, "fields": sorted(changed)}


def archive(client_uid: str) -> dict[str, Any]:
    """Stop telling this client anything. Keeps the record and the history."""
    _require_installed()
    current = get(client_uid)
    if not current:
        raise ClientError("not_found", "That client is not recorded.")
    p, matter = _matter(current["matter_uid"], "edit")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_clients SET status = 'archived', updated_at = NOW() "
                    "WHERE client_uid = %s", [client_uid])
        audit_change(cur, p, MATTER_CLIENT_CHANGED, organization_id=matter.org_id,
                     resource_type="matter", resource_id=current["matter_uid"],
                     action="client.archive", matter_id=matter.matter_id, feature="matter",
                     metadata={"client_uid": client_uid})
    return {"archived": True}


def for_matter_id(matter_id: int) -> dict[str, Any] | None:
    """The matter's active client, for the orchestrator. No authorization here.

    Called from a worker that has no principal. The authorization that matters
    already happened: the event was emitted inside a request the lawyer was
    allowed to make, and `policy.evaluate` re-checks the workspace's own rules
    before anything is sent.

    One client per matter is what this returns. A matter with two recorded
    clients is a real thing, and fanning out to both is a product decision
    nobody has taken — so the oldest active one is told and the rest are not,
    rather than guessing.
    """
    return fetch_one(
        """
        SELECT id, client_uid::text AS uid, organization_id, matter_id, full_name,
               email_normalized, phone_e164, preferred_language, status
          FROM matter_clients
         WHERE matter_id = %s AND status = 'active'
         ORDER BY created_at, id
         LIMIT 1
        """,
        [matter_id])
