"""Reusable announcement text, versioned — and the text that is not editable.

## Two kinds of message, and only one of them belongs in a text box

**Transactional mail is composed in code.** An invitation, a verification
code, a security notice: the wording of those is part of a sign-in flow or a
security guarantee, and `notifications/security.py::KINDS` keeps it as fixed
strings for a stated reason — "the body text comes from `KINDS` below and
nothing else is interpolated into it". Putting that behind an editable
template would let somebody change what a security notice says, or break an
authentication flow, from an admin screen. `transactional()` shows it instead,
marked `editable: false`, so "what does the invitation email actually say" has
an answer that is not "read the source".

**Announcement text is written by staff**, and that is what this module
stores, with every version kept.

## A template is not a small language

Placeholders are the fixed list in `PLACEHOLDERS` and nothing else. A version
is refused at save time if it names anything outside it, and filling one is
name substitution — no expression is evaluated, no attribute is looked up, no
callable is reached. A template system that evaluates what it is given is
arbitrary code execution with friendlier syntax, and the list is short because
a short list is the enforcement.

The check also catches the ordinary mistake: a typo in `{organisation_name}`
would otherwise go out as literal braces to every recipient.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.comms import CommsError
from Backend.db import db_cursor, fetch_all, fetch_one, table_exists
from Backend.governance import sensitive

#: The only names a template may use, and where each comes from. Anything not
#: here is refused when a version is saved.
PLACEHOLDERS: dict[str, str] = {
    "recipient_name": "the person's own name, or 'there' when it is not known",
    "organization_name": "the name of the workspace the message is about",
}

#: Matches a placeholder. Deliberately narrow: a brace followed by anything
#: else is still found by `_unknown` and reported, rather than being silently
#: treated as text somebody meant.
_FIELD = re.compile(r"\{([^}]*)\}")

TABLES = ("message_templates", "message_template_versions")


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None


class TemplateError(CommsError):
    """Named for where it came from; `CommsError` is what main.py handles."""


def available() -> bool:
    return all(table_exists(t) for t in TABLES)


def _require(actor: Principal, capability: str) -> None:
    """Permission first, then the deployment. Never the other way round."""
    sensitive.gate(actor, capability)
    if not available():
        raise TemplateError("not_configured",
                            "Message templates are not installed on this deployment. "
                            "Apply Backend/schema/platform_comms.sql.", status=501)


def _unknown(*texts: str) -> list[str]:
    """Every placeholder in these texts that is not in the allow-list."""
    found: list[str] = []
    for text in texts:
        for name in _FIELD.findall(text or ""):
            if name not in PLACEHOLDERS and name not in found:
                found.append(name)
    return found


def _validated(subject: str, body: str) -> tuple[str, str]:
    subject = (subject or "").strip()
    body = (body or "").strip()
    if len(subject) < 3:
        raise TemplateError("invalid", "Give the message a subject.")
    if len(body) < 10:
        raise TemplateError("invalid", "The body is too short to be a message.")
    unknown = _unknown(subject, body)
    if unknown:
        raise TemplateError(
            "unknown_placeholder",
            f"These are not placeholders this system fills: {', '.join(unknown)}. "
            f"The ones it fills are: {', '.join(sorted(PLACEHOLDERS))}. "
            "Left in, they would go out as literal braces.")
    return subject, body


def render(subject: str, body: str, *, recipient_name: str | None = None,
           organization_name: str | None = None) -> tuple[str, str]:
    """Fill a template by name substitution.

    Nothing is evaluated. An unfilled placeholder is impossible, because the
    values are supplied for every name in `PLACEHOLDERS` and a version naming
    anything else was refused when it was saved.
    """
    values = {
        "recipient_name": (recipient_name or "").strip() or "there",
        "organization_name": (organization_name or "").strip() or "your workspace",
    }
    for name, value in values.items():
        subject = subject.replace("{" + name + "}", value)
        body = body.replace("{" + name + "}", value)
    return subject, body


# ---------------------------------------------------------------------------
# Staff-authored templates
# ---------------------------------------------------------------------------

def create(actor: Principal, *, key: str, name: str, subject: str, body: str,
           description: str | None = None) -> dict[str, Any]:
    """A new template, at version 1."""
    _require(actor, "platform.comms.send")
    key = (key or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,47}", key):
        raise TemplateError("invalid",
                            "A key is lower-case letters, digits and underscores, "
                            "3 to 48 characters, starting with a letter.")
    name = (name or "").strip()
    if len(name) < 3:
        raise TemplateError("invalid", "Give the template a name somebody else would recognise.")
    subject, body = _validated(subject, body)

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM message_templates WHERE key = %s", [key])
        if cur.fetchone():
            raise TemplateError("exists", f"A template with the key {key} already exists.",
                                status=409)
        cur.execute(
            "INSERT INTO message_templates (key, name, description, current_version, created_by) "
            "VALUES (%s, %s, %s, 1, %s) RETURNING id, template_uid::text AS uid",
            [key, name, (description or "").strip() or None, actor.user_id])
        row = cur.fetchone()
        cur.execute(
            "INSERT INTO message_template_versions "
            "(template_id, version, subject, body, reason, changed_by) "
            "VALUES (%s, 1, %s, %s, %s, %s)",
            [row["id"], subject, body, "First version.", actor.user_id])
        authz_audit.change(cur, actor, "PLATFORM_TEMPLATE_CREATED",
                           organization_id=_platform_org(),
                           resource_type="message_template", resource_id=row["uid"],
                           action="platform.comms.send", new={"key": key, "version": 1})
    return {"uid": row["uid"], "key": key, "version": 1}


def revise(actor: Principal, key: str, *, subject: str, body: str, reason: str) -> dict[str, Any]:
    """A new version. The previous one is kept, because it was sent to people."""
    _require(actor, "platform.comms.send")
    subject, body = _validated(subject, body)
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise TemplateError("invalid", "Say why in at least 10 characters.")

    with db_cursor(commit=True) as cur:
        # Lock the template so two revisions cannot claim the same number.
        cur.execute("SELECT id, current_version, state FROM message_templates "
                    "WHERE key = %s FOR UPDATE", [key])
        row = cur.fetchone()
        if row is None:
            raise TemplateError("not_found", "No such template.", status=404)
        if row["state"] != "active":
            raise TemplateError("retired", "That template is retired.", status=409)
        version = int(row["current_version"]) + 1
        cur.execute(
            "INSERT INTO message_template_versions "
            "(template_id, version, subject, body, reason, changed_by) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            [row["id"], version, subject, body, reason, actor.user_id])
        cur.execute("UPDATE message_templates SET current_version = %s, updated_at = NOW() "
                    "WHERE id = %s", [version, row["id"]])
        authz_audit.change(cur, actor, "PLATFORM_TEMPLATE_REVISED",
                           organization_id=_platform_org(),
                           resource_type="message_template", resource_id=key,
                           action="platform.comms.send", reason=reason,
                           previous={"version": version - 1}, new={"version": version})
    return {"key": key, "version": version}


def retire(actor: Principal, key: str, *, reason: str) -> dict[str, Any]:
    """Stop offering it. Nothing already sent is touched."""
    _require(actor, "platform.comms.send")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise TemplateError("invalid", "Say why in at least 10 characters.")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE message_templates SET state = 'retired', updated_at = NOW() "
                    "WHERE key = %s AND state = 'active' RETURNING key", [key])
        if cur.fetchone() is None:
            raise TemplateError("not_open", "No active template with that key.", status=409)
        authz_audit.change(cur, actor, "PLATFORM_TEMPLATE_RETIRED",
                           organization_id=_platform_org(),
                           resource_type="message_template", resource_id=key,
                           action="platform.comms.send", reason=reason,
                           previous={"state": "active"}, new={"state": "retired"})
    return {"key": key, "state": "retired"}


def listing(*, include_retired: bool = False) -> list[dict[str, Any]]:
    if not available():
        return []
    where = "" if include_retired else "WHERE t.state = 'active'"
    return [dict(r) for r in fetch_all(
        f"""
        SELECT t.template_uid::text AS uid, t.key, t.name, t.description, t.state,
               t.current_version, t.created_at, t.updated_at,
               v.subject, v.body
          FROM message_templates t
          LEFT JOIN message_template_versions v
                 ON v.template_id = t.id AND v.version = t.current_version
          {where}
         ORDER BY t.key
        """)]


def detail(key: str) -> dict[str, Any] | None:
    if not available():
        return None
    row = fetch_one(
        """
        SELECT t.id, t.template_uid::text AS uid, t.key, t.name, t.description, t.state,
               t.current_version, t.created_at, t.updated_at, v.subject, v.body
          FROM message_templates t
          LEFT JOIN message_template_versions v
                 ON v.template_id = t.id AND v.version = t.current_version
         WHERE t.key = %s
        """, [key])
    if row is None:
        return None
    row = dict(row)
    row["history"] = [dict(r) for r in fetch_all(
        "SELECT version, subject, body, reason, created_at FROM message_template_versions "
        "WHERE template_id = %s ORDER BY version DESC", [row.pop("id")])]
    row["placeholders"] = PLACEHOLDERS
    return row


# ---------------------------------------------------------------------------
# The text that is not editable
# ---------------------------------------------------------------------------

def transactional() -> dict[str, Any]:
    """Every fixed message this system sends, as the code holds it.

    Read-only on purpose, and the response says so rather than offering a
    control that is not there. See the module docstring.
    """
    from Backend.notifications import operator, security

    customer = [{"kind": kind, "audience": "a customer", "notification_type": spec[0],
                 "title": spec[1], "body": spec[2], "editable": False}
                for kind, spec in sorted(security.KINDS.items())]
    staff = [{"kind": kind, "audience": "Madhav.ai staff", "notification_type": "operator",
              "title": spec[0], "body": spec[1], "editable": False}
             for kind, spec in sorted(operator.KINDS.items())]
    return {
        "results": customer + staff,
        "editable": False,
        "note": "These are composed in code — `notifications/security.py::KINDS` and "
                "`notifications/operator.py::KINDS` — and shown here so the wording is "
                "answerable without reading the source. They are not editable: the body of a "
                "security notice is part of a security guarantee, and the wording of an "
                "invitation is part of a sign-in flow. Only announcement text is authored "
                "here.",
    }
