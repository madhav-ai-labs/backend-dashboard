"""May this client be told this, on this channel, right now?

Five conditions, all of which must hold, **evaluated twice**: once when the
dispatcher turns an event into deliveries, and again immediately before the
message leaves. The second evaluation is not belt-and-braces. The hold window
exists so a lawyer can intervene, and consent can be withdrawn inside it; a
gate that only ran at dispatch would send a message the client had already
refused.

## Why classification and not ethical walls

`ethical_wall_members.subject_type` is `CHECK (subject_type IN ('user','team'))`.
The wall model has no vocabulary for a person outside the firm, so it cannot
answer "may this client be told?" — stretching it to try would be inventing a
meaning for a column that does not have one.

The matter's own classification against the organization's ceiling can answer
it, and that is already how `authz/external.py` decides what may be shared
outside the workspace. Note that `matter_facts`, `matter_records` and
`matter_entities` carry **no classification of their own** — they inherit the
matter's through `res.section()`. So the matter is the right thing to judge,
and a matter marked `privileged` sends nothing.

## The asymmetry this module exists to cover

An in-app notification satisfies control `AUTH-004` because it is checked
against the reader's own access when written and again when read. An outbound
client message has **no authorizable reader** — a client is not a principal and
has no capabilities. That check therefore has no analogue, and these five
conditions are what stands in its place.

Every refusal is a reason **code**, never prose about the matter. The codes are
in `SUPPRESSION`, they go in `notification_deliveries.suppression_reason`, and
the UI turns them into sentences.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from Backend.authz import registry
from Backend.authz import settings as platform_settings
from Backend.client_comms import catalog
from Backend.db import fetch_one

#: Why a message was not sent. A closed set, because the UI explains each one
#: and an unexplained code would reach a lawyer as "something went wrong".
SUPPRESSION = {
    "policy_disabled": "Client messaging is switched off for this workspace.",
    "event_disabled": "This kind of update is switched off for this workspace.",
    "classification": "This matter is classified above the level that may be sent to a client.",
    "no_consent": "This client has not agreed to be contacted on this channel.",
    "no_contact": "There is no verified address for this client on this channel.",
    "channel_not_configured": "This channel is not set up for this workspace yet.",
    "not_entitled": "This plan does not include client messaging.",
    "over_limit": "This workspace has used its client messages for the month.",
    "no_client": "No client has been recorded on this matter.",
    "awaiting_confirmation": "Waiting for a lawyer to confirm.",
    "event_cancelled": "Cancelled before it was sent.",
    "incomplete": "The update is missing something it needs before it can be sent.",
}

#: Policy keys this module reads. Defaults live in `registry.DEFAULT_POLICY` so
#: a workspace that has never opened the settings screen still has an answer.
POLICY_ENABLED = "client_messaging_enabled"
POLICY_CEILING = "client_message_max_classification"
POLICY_HOLD = "client_message_hold_minutes"
POLICY_EVENTS = "client_message_events"

#: The product specification's default, twice over, and the backend spec's: a
#: five-minute cancellation window. Firm-configurable; see `hold_minutes`.
DEFAULT_HOLD_MINUTES = 5

#: The plan allowance that covers outward communication. Already declared in
#: `registry.ALLOWANCES` as "external connections (lifecycle only in this
#: pass)" — this is what starts standing behind it.
ALLOWANCE = "integrations"

#: The plan limit key. Counted from `notification_deliveries`.
LIMIT_KEY = "client_messages_per_month"


@dataclass(frozen=True)
class Decision:
    """Whether to send, and on which channels."""
    allowed: bool
    #: Channels this recipient may be reached on, after consent and contact.
    channels: tuple[str, ...]
    #: Set when `allowed` is false. A key of `SUPPRESSION`.
    reason: str | None = None
    #: Per-channel refusals, when some channels are allowed and others are not.
    per_channel: dict[str, str] | None = None
    #: True when a lawyer must press send rather than the hold expiring into one.
    needs_confirmation: bool = False

    def explain(self) -> str | None:
        return SUPPRESSION.get(self.reason or "", None)


def org_policy(org_id: int) -> dict[str, Any]:
    """The workspace's active policy, merged onto the defaults."""
    row = fetch_one(
        "SELECT settings FROM org_policies WHERE organization_id = %s AND status = 'active'",
        [org_id])
    policy = dict(registry.DEFAULT_POLICY)
    if row:
        policy.update(row["settings"] or {})
    return policy


def hold_minutes(org_id: int, *, policy: dict[str, Any] | None = None) -> int:
    """The cancellation window, in minutes. Never negative; zero means send now."""
    policy = policy if policy is not None else org_policy(org_id)
    try:
        value = int(policy.get(POLICY_HOLD, DEFAULT_HOLD_MINUTES))
    except (TypeError, ValueError):
        value = DEFAULT_HOLD_MINUTES
    return max(0, min(value, 24 * 60))


def ceiling(org_id: int, event_type: str, *, policy: dict[str, Any] | None = None) -> str:
    """The strictest of the event's floor and the workspace's ceiling.

    A firm may be stricter than the catalog. It may not be looser: an event
    declared `client_shareable` is never sent about a `confidential` matter
    because a workspace raised its own ceiling.
    """
    policy = policy if policy is not None else org_policy(org_id)
    firm = str(policy.get(POLICY_CEILING) or "client_shareable")
    event_floor = catalog.get(event_type).max_classification
    return firm if registry.class_rank(firm) <= registry.class_rank(event_floor) else event_floor


def event_enabled(org_id: int, event_type: str, *, policy: dict[str, Any] | None = None) -> bool:
    """Whether the workspace has this event switched on.

    Absent from the policy means **on**, so adding an event type to the catalog
    does not silently disable it for every existing workspace. Switching one
    off is an explicit `false`.
    """
    policy = policy if policy is not None else org_policy(org_id)
    chosen = policy.get(POLICY_EVENTS)
    if not isinstance(chosen, dict):
        return True
    return chosen.get(event_type, True) is not False


def messages_used(org_id: int, *, days: int = 30) -> int:
    """Client messages this workspace has sent in the window, for the limit."""
    row = fetch_one(
        """
        SELECT count(*) AS n FROM notification_deliveries
         WHERE organization_id = %s
           AND recipient_kind = 'client'
           AND created_at > NOW() - make_interval(days => %s)
           AND state NOT IN ('suppressed', 'cancelled')
        """,
        [org_id, days])
    return int((row or {}).get("n") or 0)


def within_limit(org_id: int, plan_limit: int | None) -> bool:
    """`None` is unlimited, which is what every plan key means here."""
    if plan_limit is None:
        return True
    return messages_used(org_id) < int(plan_limit)


def consent_state(client_id: int, channel: str) -> str | None:
    """`granted`, `withdrawn`, or `None` when never asked."""
    row = fetch_one(
        "SELECT state FROM v_client_consent_current WHERE client_id = %s AND channel = %s",
        [client_id, channel])
    return (row or {}).get("state")


def contact_for(client: dict[str, Any], channel: str) -> str | None:
    """The address this channel would use, if the client has one."""
    if channel == "email":
        return client.get("email_normalized")
    if channel in ("whatsapp", "sms"):
        return client.get("phone_e164")
    return None


def evaluate(*, event_type: str, matter_classification: str | None, organization_id: int,
             client: dict[str, Any] | None, plan_allows: bool, plan_limit: int | None,
             policy: dict[str, Any] | None = None) -> Decision:
    """The five conditions, in the order that leaks least.

    Ordered so that a refusal says as little as possible about the matter: the
    workspace-wide answers come before anything specific to this client, and
    the classification answer comes before the consent answer. A caller that
    learns only "policy_disabled" has learned nothing about the matter.
    """
    policy = policy if policy is not None else org_policy(organization_id)
    event = catalog.get(event_type)

    # 1. The plan.
    if not plan_allows:
        return Decision(False, (), "not_entitled")
    if not within_limit(organization_id, plan_limit):
        return Decision(False, (), "over_limit")

    # 2. The workspace switched it on at all.
    if policy.get(POLICY_ENABLED) is not True:
        return Decision(False, (), "policy_disabled")
    if not event_enabled(organization_id, event_type, policy=policy):
        return Decision(False, (), "event_disabled")

    # 3. The matter is not above the ceiling. Unknown ranks above everything,
    #    which `registry.class_rank` guarantees, so an unclassified matter is
    #    refused rather than assumed safe.
    if not registry.at_most(matter_classification, ceiling(organization_id, event_type, policy=policy)):
        return Decision(False, (), "classification")

    # 4. There is a client, with somewhere to send to.
    if not client:
        return Decision(False, (), "no_client")
    if str(client.get("status") or "active") != "active":
        return Decision(False, (), "no_client")

    # 5. Consent, per channel. A channel with no consent is dropped, not fatal:
    #    a client who agreed to email and not WhatsApp still gets the email.
    eligible: list[str] = []
    refused: dict[str, str] = {}
    for channel in event.client_channels:
        if not contact_for(client, channel):
            refused[channel] = "no_contact"
            continue
        if channel in ("whatsapp", "sms") and not _channel_ready(organization_id, channel):
            refused[channel] = "channel_not_configured"
            continue
        if consent_state(int(client["id"]), channel) != "granted":
            refused[channel] = "no_consent"
            continue
        eligible.append(channel)

    if not eligible:
        # Report the most actionable of the refusals rather than the first.
        for preferred in ("no_consent", "no_contact", "channel_not_configured"):
            if preferred in refused.values():
                return Decision(False, (), preferred, refused)
        return Decision(False, (), "no_contact", refused)

    return Decision(True, tuple(eligible), None, refused or None,
                    needs_confirmation=event.dispatch == catalog.CONFIRM)


def _channel_ready(org_id: int, channel: str) -> bool:
    """Whether an external channel is actually configured for this workspace.

    WhatsApp is not configured for anybody yet: `schema/client_comms_whatsapp.sql`
    and its adapter are unwritten, so this returns False and every WhatsApp
    channel is refused `channel_not_configured`. That is the honest answer, and
    it is also the rule the founder set — **a firm without its own verified
    sender falls back to email and in-app, never to a shared Madhav.ai
    number.** When the adapter lands this reads `whatsapp_senders`.
    """
    if channel == "sms":
        return False
    if channel == "whatsapp":
        from Backend.db import table_exists

        if not table_exists("whatsapp_senders"):
            return False
        row = fetch_one(
            "SELECT 1 AS ok FROM whatsapp_senders WHERE organization_id = %s "
            "AND status = 'active' AND onboarding_state = 'ready' LIMIT 1", [org_id])
        return bool(row)
    return True


def installed() -> bool:
    """Whether `schema/client_comms.sql` has been applied."""
    from Backend.db import table_exists

    return table_exists("matter_clients") and table_exists("notification_events")


def reminder_offsets(org_id: int, event_type: str) -> tuple[int, ...]:
    """Reminder offsets in minutes, firm-configurable, else the catalog's."""
    configured = platform_settings.get("client_comms.reminder_offsets", None)
    if isinstance(configured, list) and configured:
        try:
            return tuple(sorted({int(m) for m in configured if int(m) > 0}, reverse=True))
        except (TypeError, ValueError):
            pass
    return catalog.get(event_type).reminder_offsets
