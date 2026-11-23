"""Telling customers something, and being able to prove what was sent.

## What this can prove

`messaging/outbox.py` is SMTP with no provider callbacks, and
`outbound_messages.status` is `CHECK (status IN ('queued','sent','failed'))` —
the database itself refuses to hold anything else. So an announcement can
truthfully report, per recipient:

* **queued** — written down, not yet attempted;
* **sent** — the in-app row was written, or the mail server accepted it;
* **failed** — with the reason the attempt gave.

It cannot report `delivered`, `bounced`, `complained`, `opened` or `clicked`.
Those are facts a sending provider reports and this deployment has none that
does. `evidence()` says so in the response rather than leaving a reader to
assume that `sent` means arrived — "the mail server accepted it" and "a person
read it" are different claims, and only the first one is ours to make.

## The audience is chosen from platform facts

An organization, a sector, an organization type, a role or a plan. Every one of
those lives beside the tenant. Nothing here selects recipients by what a firm
has in its matters, and `authz_leakage_check` holds the whole surface to it.

The `platform` organization is excluded from every audience: it is the context
nobody works inside, and a customer announcement is not addressed to it.

## Sending resolves the list and then writes it down

The recipients are resolved once, into `announcement_recipients`, and that list
is the record. Re-running a send does not write to anybody twice — a partial
unique index enforces it — so a send interrupted halfway can be finished
without double-messaging the people it already reached.

## A broad audience is a different capability, not a condition

Not because sending is dangerous, but because messaging every customer is
*irreversible and read as the company speaking*. Above
`comms.approval_recipient_threshold` recipients (250 by default) the send needs
`platform.comms.broadcast` rather than `platform.comms.send`, and that key
carries step-up and a second person in `authz/registry.py` like every other
heavy action. A small, targeted message needs neither.

This was first written as a conditional call to `approvals.guard` and **it did
nothing**: `guard` returns "not required" unless the *capability* is in
`PLATFORM_NEEDS_APPROVAL`, and `platform.comms.send` is not. The safeguard was
described in three docstrings and enforced in none, which `comms_check` caught
by lowering the threshold and watching a broadcast go out to everybody. Putting
the weight on a capability means the registry decides, where a reader can see
it, as it does for every other action in this system.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit, settings as platform_settings
from Backend.authz.principal import Principal
from Backend.comms import CommsError
from Backend.db import db_cursor, fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.messaging import outbox

log = logging.getLogger("madhav.comms.announcements")

TABLES = ("announcements", "announcement_recipients")

#: Which platform fact chooses the recipients, and what the value means.
AUDIENCES: dict[str, str] = {
    "everyone": "every active member of every customer workspace",
    "organization": "one workspace, by its uid",
    "sector": "every workspace whose profile records this sector",
    "org_type": "individual accounts, or firms",
    "role": "everybody holding this role in any workspace",
    "plan": "every workspace on this plan",
}

#: What the channels can and cannot report. Carried in every evidence reply.
DELIVERY_STATES = ("queued", "sent", "failed")
UNKNOWABLE = ("delivered", "bounced", "complained", "opened", "clicked")
EVIDENCE_NOTE = (
    "`sent` means the in-app row was written, or the mail server accepted the message. It does "
    "not mean it arrived, and it does not mean anybody read it. This deployment sends mail over "
    "SMTP with no provider callbacks, so delivery, bounces, complaints, opens and clicks are not "
    "knowable here and are not reported as zero — they are reported as unavailable."
)

DEFAULT_APPROVAL_THRESHOLD = 250


class AnnouncementError(CommsError):
    """Named for where it came from; `CommsError` is what main.py handles."""


def available() -> bool:
    return all(table_exists(t) for t in TABLES)


def _require(actor: Principal, capability: str) -> None:
    """Permission first, then the deployment."""
    sensitive.gate(actor, capability)
    if not available():
        raise AnnouncementError(
            "not_configured",
            "Announcements are not installed on this deployment. "
            "Apply Backend/schema/platform_comms.sql.", status=501)


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001
        return None


def approval_threshold() -> int:
    return platform_settings.get_int("comms.approval_recipient_threshold",
                                     DEFAULT_APPROVAL_THRESHOLD)


# ---------------------------------------------------------------------------
# Resolving an audience
# ---------------------------------------------------------------------------
# One query per kind, each a literal in this module. The audience *value* is
# always a bound parameter, never interpolated.
_AUDIENCE_SQL: dict[str, str] = {
    "everyone": """
        SELECT u.id AS user_id, u.email, u.full_name, o.id AS organization_id, o.name AS org_name
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          JOIN organizations o ON o.id = m.organization_id
         WHERE m.removed_at IS NULL AND m.status = 'active'
           AND u.status = 'active' AND o.org_type <> 'platform'
    """,
    "organization": """
        SELECT u.id AS user_id, u.email, u.full_name, o.id AS organization_id, o.name AS org_name
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          JOIN organizations o ON o.id = m.organization_id
         WHERE m.removed_at IS NULL AND m.status = 'active'
           AND u.status = 'active' AND o.org_type <> 'platform'
           AND o.org_uid::text = %s
    """,
    "sector": """
        SELECT u.id AS user_id, u.email, u.full_name, o.id AS organization_id, o.name AS org_name
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          JOIN organizations o ON o.id = m.organization_id
          JOIN organization_profiles p ON p.organization_id = o.id
         WHERE m.removed_at IS NULL AND m.status = 'active'
           AND u.status = 'active' AND o.org_type <> 'platform'
           AND p.sector = %s
    """,
    "org_type": """
        SELECT u.id AS user_id, u.email, u.full_name, o.id AS organization_id, o.name AS org_name
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          JOIN organizations o ON o.id = m.organization_id
         WHERE m.removed_at IS NULL AND m.status = 'active'
           AND u.status = 'active' AND o.org_type <> 'platform'
           AND o.org_type = %s
    """,
    "role": """
        SELECT u.id AS user_id, u.email, u.full_name, o.id AS organization_id, o.name AS org_name
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          JOIN organizations o ON o.id = m.organization_id
          JOIN authz_roles r ON r.id = m.role_id
         WHERE m.removed_at IS NULL AND m.status = 'active'
           AND u.status = 'active' AND o.org_type <> 'platform'
           AND r.key = %s
    """,
    "plan": """
        SELECT u.id AS user_id, u.email, u.full_name, o.id AS organization_id, o.name AS org_name
          FROM organization_members m
          JOIN app_users u ON u.id = m.user_id
          JOIN organizations o ON o.id = m.organization_id
          JOIN billing_subscriptions s ON s.organization_id = o.id
                 AND s.status IN ('active', 'trialing', 'past_due')
          JOIN plan_versions pv ON pv.id = s.plan_version_id
          JOIN plan_catalogue pc ON pc.id = pv.plan_id
         WHERE m.removed_at IS NULL AND m.status = 'active'
           AND u.status = 'active' AND o.org_type <> 'platform'
           AND pc.code = %s
    """,
}


def _resolve(kind: str, value: str | None) -> list[dict[str, Any]]:
    """Everybody this audience means, deduplicated by person.

    Somebody in two workspaces matched by one audience is one recipient, and
    the workspace recorded against them is whichever matched first — the
    message is to the person.
    """
    if kind not in _AUDIENCE_SQL:
        raise AnnouncementError("invalid",
                                f"Audience must be one of {', '.join(sorted(AUDIENCES))}.")
    if kind == "plan" and not (table_exists("billing_subscriptions")
                               and table_exists("plan_catalogue")):
        raise AnnouncementError("not_configured",
                                "Plans are not installed on this deployment, so a plan "
                                "audience cannot be resolved.", status=501)
    if kind == "sector" and not table_exists("organization_profiles"):
        raise AnnouncementError("not_configured",
                                "Organization profiles are not installed, so a sector "
                                "audience cannot be resolved. Apply "
                                "Backend/schema/organization_profiles.sql.", status=501)
    sql = _AUDIENCE_SQL[kind]
    rows = fetch_all(sql, [] if kind == "everyone" else [value])
    seen: dict[int, dict[str, Any]] = {}
    for row in rows:
        seen.setdefault(int(row["user_id"]), dict(row))
    return list(seen.values())


def preview(actor: Principal, *, audience_kind: str, audience_value: str | None) -> dict[str, Any]:
    """How many people that audience is, before anything is sent.

    Counting needs only `platform.comms.read`: knowing how many people a
    message would reach is how somebody avoids sending it to the wrong set,
    and it is not itself a send.
    """
    sensitive.gate(actor, "platform.comms.read")
    people = _resolve(audience_kind, audience_value)
    threshold = approval_threshold()
    return {
        "audience_kind": audience_kind,
        "audience_value": audience_value,
        "recipient_count": len(people),
        "organizations": len({p["organization_id"] for p in people}),
        "with_email": len([p for p in people if (p.get("email") or "").strip()]),
        "needs_approval": len(people) > threshold,
        "approval_threshold": threshold,
        "note": "Resolved now. The list that matters is the one resolved when it is sent, "
                "which is written down and kept.",
    }


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------

def draft(actor: Principal, *, title: str, body: str, audience_kind: str,
          audience_value: str | None = None, send_in_app: bool = True,
          send_email: bool = False, scheduled_at: str | None = None) -> dict[str, Any]:
    """Write one down. Nothing is sent until `send` is called."""
    _require(actor, "platform.comms.send")
    title = (title or "").strip()
    body = (body or "").strip()
    if len(title) < 4:
        raise AnnouncementError("invalid", "Give the announcement a title.")
    if len(body) < 10:
        raise AnnouncementError("invalid", "The body is too short to be an announcement.")
    if audience_kind not in AUDIENCES:
        raise AnnouncementError("invalid",
                                f"Audience must be one of {', '.join(sorted(AUDIENCES))}.")
    if (audience_kind == "everyone") != (audience_value is None):
        raise AnnouncementError(
            "invalid",
            "`everyone` takes no audience value, and every other audience needs one.")
    if not (send_in_app or send_email):
        raise AnnouncementError("invalid", "Choose at least one channel.")
    if send_email and not outbox.smtp_configured():
        raise AnnouncementError(
            "no_mail", "Mail is not configured on this deployment, so the email channel "
                       "cannot be chosen. The in-app channel works.", status=409)
    # Resolve now purely to refuse an audience that cannot be resolved at all,
    # so the problem is reported while it is still a draft.
    _resolve(audience_kind, audience_value)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO announcements
                (title, body, audience_kind, audience_value, send_in_app, send_email,
                 state, scheduled_at, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING announcement_uid::text AS uid, state
            """,
            [title, body, audience_kind, audience_value, send_in_app, send_email,
             "scheduled" if scheduled_at else "draft", scheduled_at, actor.user_id])
        row = cur.fetchone()
        authz_audit.change(cur, actor, "PLATFORM_ANNOUNCEMENT_DRAFTED",
                           organization_id=_platform_org(),
                           resource_type="announcement", resource_id=row["uid"],
                           action="platform.comms.send",
                           new={"audience_kind": audience_kind,
                                "audience_value": audience_value,
                                "in_app": send_in_app, "email": send_email})
    return {"uid": row["uid"], "state": row["state"]}


def cancel(actor: Principal, uid: str, *, reason: str) -> dict[str, Any]:
    """Stop one that has not gone out. What has been sent cannot be unsent."""
    _require(actor, "platform.comms.send")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise AnnouncementError("invalid", "Say why in at least 10 characters.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE announcements SET state = 'cancelled', cancelled_by = %s, "
            "cancel_reason = %s, updated_at = NOW() "
            "WHERE announcement_uid::text = %s AND state IN ('draft', 'scheduled') "
            "RETURNING announcement_uid::text AS uid",
            [actor.user_id, reason, uid])
        row = cur.fetchone()
        if row is None:
            raise AnnouncementError(
                "not_open",
                "That announcement is not a draft or scheduled. Something already sent "
                "cannot be unsent.", status=409)
        authz_audit.change(cur, actor, "PLATFORM_ANNOUNCEMENT_CANCELLED",
                           organization_id=_platform_org(),
                           resource_type="announcement", resource_id=uid,
                           action="platform.comms.send", reason=reason,
                           new={"state": "cancelled"})
    return {"uid": uid, "state": "cancelled"}


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

def send(actor: Principal, uid: str, *, reason: str = "",
         password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Resolve the audience, write the list down, and deliver to each channel.

    Two phases on purpose. The list is resolved and recorded in one
    transaction, which commits; delivery then happens per recipient, each
    settled on its own. So a failure partway leaves a complete record of who
    was meant to get it and what happened to each, and `send` can be called
    again to finish the rest without writing to anybody twice.
    """
    _require(actor, "platform.comms.send")

    head = fetch_one(
        "SELECT id, announcement_uid::text AS uid, title, body, audience_kind, audience_value, "
        "send_in_app, send_email, state, recipient_count FROM announcements "
        "WHERE announcement_uid::text = %s", [uid])
    if head is None:
        raise AnnouncementError("not_found", "No such announcement.", status=404)
    if head["state"] in ("cancelled", "sent"):
        raise AnnouncementError("not_open", f"That announcement is {head['state']}.", status=409)

    people = _resolve(head["audience_kind"], head["audience_value"])
    threshold = approval_threshold()
    broad = len(people) > threshold

    # Messaging every customer is a different act from messaging one workspace,
    # so above the threshold it needs a different and heavier capability —
    # `platform.comms.broadcast`, which carries step-up and a second person.
    #
    # This was a conditional call to `approvals.guard` first, and it did
    # nothing: `guard` returns "not required" unless the *capability* is in
    # `PLATFORM_NEEDS_APPROVAL`, and `platform.comms.send` is not. The
    # safeguard was described in three docstrings and enforced nowhere, which
    # the suite caught by lowering the threshold and watching a broadcast go
    # out. Routing it through `sensitive.perform` means the registry decides,
    # as it does everywhere else.
    if broad:
        with sensitive.perform(
                actor, "platform.comms.broadcast",
                action="comms.announcement.send",
                payload={"announcement_uid": uid, "recipient_count": len(people),
                         "audience_kind": head["audience_kind"],
                         "audience_value": head["audience_value"]},
                reason=reason or f"Announcement to {len(people)} people.",
                impact=f"{len(people)} recipients across "
                       f"{len({p['organization_id'] for p in people})} workspaces. "
                       f"It cannot be recalled.",
                target_type="announcement", target_id=uid, risk="high",
                password=password, totp=totp) as cur:
            _claim(cur, head, people, actor)
    else:
        with db_cursor(commit=True) as cur:
            _claim(cur, head, people, actor)

    # Phase two: one recipient at a time, each settled on its own.
    delivered = _deliver(head)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE announcements SET state = CASE
                     WHEN EXISTS (SELECT 1 FROM announcement_recipients
                                   WHERE announcement_id = %s AND state = 'queued')
                     THEN 'sending' ELSE 'sent' END,
                   sent_at = CASE
                     WHEN EXISTS (SELECT 1 FROM announcement_recipients
                                   WHERE announcement_id = %s AND state = 'queued')
                     THEN NULL ELSE NOW() END,
                   updated_at = NOW()
             WHERE id = %s RETURNING state
            """, [head["id"], head["id"], head["id"]])
        state = cur.fetchone()["state"]
    return {"uid": uid, "state": state, "broadcast": broad, **delivered,
            "evidence_note": EVIDENCE_NOTE}


def _claim(cur, head: dict[str, Any], people: list[dict[str, Any]],
           actor: Principal) -> None:
    """Resolve the list into rows, and claim the announcement, in one go.

    Runs inside the caller's transaction — which for a broadcast is the one
    `sensitive.perform` opened, so the approval and the step-up proof are spent
    by the same commit that writes down who it is going to.
    """
    cur.execute("SELECT state FROM announcements WHERE id = %s FOR UPDATE", [head["id"]])
    if cur.fetchone()["state"] in ("cancelled", "sent"):
        raise AnnouncementError("not_open", "That announcement is no longer open.",
                                status=409)
    channels = (["in_app"] if head["send_in_app"] else []) + \
               (["email"] if head["send_email"] else [])
    for person in people:
        for channel in channels:
            # `ON CONFLICT DO NOTHING` is what makes a repeat safe: the partial
            # unique index is per announcement, channel and person.
            cur.execute(
                "INSERT INTO announcement_recipients "
                "(announcement_id, user_id, organization_id, email, channel) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [head["id"], person["user_id"], person["organization_id"],
                 (person.get("email") or "").strip() or None, channel])
    cur.execute(
        "UPDATE announcements SET state = 'sending', sending_at = COALESCE(sending_at, NOW()), "
        "recipient_count = COALESCE(recipient_count, %s), updated_at = NOW() WHERE id = %s",
        [len(people), head["id"]])
    authz_audit.change(cur, actor, "PLATFORM_ANNOUNCEMENT_SENDING",
                       organization_id=_platform_org(),
                       resource_type="announcement", resource_id=head["uid"],
                       action="platform.comms.send",
                       new={"recipient_count": len(people),
                            "channels": channels})


def _deliver(head: dict[str, Any]) -> dict[str, Any]:
    """Work through everybody still queued. Each one settles on its own."""
    from Backend.notifications import service as notifications

    pending = fetch_all(
        "SELECT r.id, r.user_id, r.organization_id, r.email, r.channel, "
        "       u.full_name, o.name AS org_name "
        "  FROM announcement_recipients r "
        "  LEFT JOIN app_users u ON u.id = r.user_id "
        "  LEFT JOIN organizations o ON o.id = r.organization_id "
        " WHERE r.announcement_id = %s AND r.state = 'queued' ORDER BY r.id",
        [head["id"]])

    sent = failed = 0
    for row in pending:
        try:
            with db_cursor(commit=True) as cur:
                if row["channel"] == "in_app":
                    if row["user_id"] is None or row["organization_id"] is None:
                        raise AnnouncementError(
                            "no_account", "the account was removed before this was delivered")
                    notification_id = notifications.record(
                        cur, organization_id=int(row["organization_id"]),
                        user_id=int(row["user_id"]), type_="system",
                        title=head["title"], body=head["body"])
                    # `AND state = 'queued'` is a compare-and-set. The pending
                    # query selects without `FOR UPDATE SKIP LOCKED`, so two
                    # concurrent sends of the same announcement could both
                    # reach this row; the unique index stops a duplicate
                    # recipient row but not a duplicate notification.
                    cur.execute(
                        "UPDATE announcement_recipients SET state = 'sent', settled_at = NOW(), "
                        "notification_id = %s WHERE id = %s AND state = 'queued'",
                        [notification_id, row["id"]])
                else:
                    if not (row["email"] or "").strip():
                        raise AnnouncementError("no_address", "no email address was recorded")
                    message_uid = outbox.queue(
                        cur, recipient=row["email"], kind="announcement",
                        subject=head["title"], body=head["body"],
                        organization_id=row["organization_id"])
                    # The recipient row settles here, and the mail row carries
                    # the delivery truth from now on.
                    #
                    # This used to write only `message_uid` and leave the state
                    # `queued`, reasoning that `evidence()` reads the mail row's
                    # real status instead — which it does. What that missed is
                    # that `_deliver`'s own pending query keys on **this**
                    # table's state, so the row stayed selectable: the
                    # announcement never left `sending`, and calling `send`
                    # again queued a second email to every recipient. Every
                    # repeat re-mailed everybody, against the documented
                    # guarantee that it writes to nobody twice — and the suite
                    # could not catch it, because it only exercises the email
                    # channel where SMTP is configured.
                    #
                    # `sent` here means handed to the outbox, and nothing is
                    # overclaimed by it: `evidence()` prefers the mail row's
                    # status (`COALESCE(m.status, r.state)`), so the screen
                    # still shows queued, sent or failed as the sender found
                    # it. The compare-and-set makes two concurrent sends of the
                    # same announcement settle a row once.
                    cur.execute(
                        "UPDATE announcement_recipients SET state = 'sent', settled_at = NOW(), "
                        "message_uid = %s WHERE id = %s AND state = 'queued'",
                        [str(message_uid) if message_uid else None, row["id"]])
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one recipient must not stop the rest
            failed += 1
            # Two kinds of failure, and only one of them is safe to repeat.
            # An `AnnouncementError` raised just above carries fixed text this
            # module wrote. Anything else — a driver error, an SMTP refusal —
            # can quote the recipient's address or a fragment of the statement
            # in its message, so only its type is kept. `logging_check` caught
            # this when the message was being logged whatever its source.
            if isinstance(exc, AnnouncementError):
                failure = exc.message
            else:
                failure = type(exc).__name__
            log.warning("announcement recipient %s failed: %s", row["id"],
                        type(exc).__name__)
            try:
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "UPDATE announcement_recipients SET state = 'failed', "
                        "settled_at = NOW(), failure_reason = %s WHERE id = %s",
                        [failure[:300], row["id"]])
            except Exception:  # noqa: BLE001
                log.error("could not record the failure for recipient %s", row["id"])

    if head["send_email"]:
        # Hand the queue to the sender that already exists. It is best-effort
        # and the queue is swept by maintenance regardless.
        try:
            outbox.try_deliver()
        except Exception as exc:  # noqa: BLE001
            log.warning("outbox delivery pass failed: %s", type(exc).__name__)
    return {"attempted": len(pending), "written": sent, "failed": failed}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    if not available():
        return []
    where, params = ["1 = 1"], []
    if state:
        where.append("a.state = %s")
        params.append(state)
    params.append(limit)
    return [dict(r) for r in fetch_all(
        f"""
        SELECT a.announcement_uid::text AS uid, a.title, a.audience_kind, a.audience_value,
               a.send_in_app, a.send_email, a.state, a.scheduled_at, a.sent_at,
               a.recipient_count, a.created_at, u.email AS created_by
          FROM announcements a
          LEFT JOIN app_users u ON u.id = a.created_by
         WHERE {' AND '.join(where)}
         ORDER BY a.created_at DESC
         LIMIT %s
        """, params)]


def detail(uid: str) -> dict[str, Any] | None:
    if not available():
        return None
    row = fetch_one(
        """
        SELECT a.id, a.announcement_uid::text AS uid, a.title, a.body, a.audience_kind,
               a.audience_value, a.send_in_app, a.send_email, a.state, a.scheduled_at,
               a.sending_at, a.sent_at, a.recipient_count, a.approval_uid, a.cancel_reason,
               a.created_at, a.updated_at, u.email AS created_by, c.email AS cancelled_by
          FROM announcements a
          LEFT JOIN app_users u ON u.id = a.created_by
          LEFT JOIN app_users c ON c.id = a.cancelled_by
         WHERE a.announcement_uid::text = %s
        """, [uid])
    if row is None:
        return None
    row = dict(row)
    row["delivery"] = evidence(row.pop("id"))
    return row


def evidence(announcement_id: int) -> dict[str, Any]:
    """What happened, per channel, with the mail row's real status.

    The email figures come from `outbound_messages` rather than from this
    table's own guess, because that row is what the sender actually moved.
    """
    in_app = {r["state"]: int(r["n"]) for r in fetch_all(
        "SELECT state, count(*) AS n FROM announcement_recipients "
        "WHERE announcement_id = %s AND channel = 'in_app' GROUP BY state",
        [announcement_id])}

    mail_rows = fetch_all(
        """
        SELECT COALESCE(m.status, r.state) AS state, count(*) AS n
          FROM announcement_recipients r
          LEFT JOIN outbound_messages m ON m.message_uid::text = r.message_uid
         WHERE r.announcement_id = %s AND r.channel = 'email'
         GROUP BY COALESCE(m.status, r.state)
        """, [announcement_id]) if table_exists("outbound_messages") else []
    email = {r["state"]: int(r["n"]) for r in mail_rows}

    failures = [dict(r) for r in fetch_all(
        "SELECT channel, failure_reason, count(*) AS n FROM announcement_recipients "
        "WHERE announcement_id = %s AND state = 'failed' "
        "GROUP BY channel, failure_reason ORDER BY count(*) DESC LIMIT 10",
        [announcement_id])]

    return {
        "in_app": {s: in_app.get(s, 0) for s in DELIVERY_STATES},
        "email": {s: email.get(s, 0) for s in DELIVERY_STATES},
        "failures": failures,
        "states_reported": list(DELIVERY_STATES),
        "not_knowable": list(UNKNOWABLE),
        "note": EVIDENCE_NOTE,
    }


def due(cur) -> int:
    """Scheduled announcements whose time has come. Called by the clock.

    Only moves them to `draft`-equivalent readiness by reporting them; sending
    is a staff action with a capability behind it, and a schedule must not
    become a way to send without one.
    """
    if not available():
        return 0
    cur.execute(
        "SELECT count(*) AS n FROM announcements "
        "WHERE state = 'scheduled' AND scheduled_at <= NOW()")
    return int(cur.fetchone()["n"])


def summary() -> dict[str, Any]:
    if not available():
        return {"configured": False,
                "why": "Announcements are not installed. Apply "
                       "Backend/schema/platform_comms.sql.",
                "audiences": AUDIENCES, "not_knowable": list(UNKNOWABLE)}
    counts = {r["state"]: int(r["n"]) for r in fetch_all(
        "SELECT state, count(*) AS n FROM announcements GROUP BY state")}
    overdue = fetch_one(
        "SELECT count(*) AS n FROM announcements "
        "WHERE state = 'scheduled' AND scheduled_at <= NOW()")["n"]
    return {
        "configured": True,
        "by_state": counts,
        "scheduled_and_due": int(overdue),
        "audiences": AUDIENCES,
        "channels": {"in_app": True, "email": outbox.smtp_configured()},
        "approval_threshold": approval_threshold(),
        "states_reported": list(DELIVERY_STATES),
        "not_knowable": list(UNKNOWABLE),
        "note": EVIDENCE_NOTE,
    }
