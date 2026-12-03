"""Typed slots to text. A closed set of templates, versioned.

## No template language

Substitution is `str.format_map` over a validated dict of slots, exactly as
`comms/templates.py` decided for announcements: *"a template is not a small
language."* There is no expression evaluation, no conditional syntax and no
user-supplied template body. A variant that needs a condition is a second
template with its own key.

## What these messages deliberately do not say

- **Nothing is described as court-confirmed.** The product records what a
  lawyer typed — `Backend/README.md`'s "Not built" section says so plainly:
  *"A hearing's outcome is what a lawyer types."* So a date is "listed" and
  the message says where it came from, never that a court has confirmed it.
- **No case facts, allegations, parties, documents or strategy.** The slots
  are a case reference, a date, a court and — for an adjournment — a short
  reason. That is the whole vocabulary, enforced by `catalog.validate_payload`.
- **No Madhav.ai branding or marketing.** Two independent reasons and they
  agree: a promotional line would push a WhatsApp template out of the
  `utility` category, and a vendor plug inside a lawyer's own message to their
  client risks reading as indirect advertising for the lawyer under Bar
  Council of India Rule 36. The firm's name is the only identity in the
  message.
- **No link to the workspace.** The client has no account. A deep link would
  be a dead end at best and an authorization surface at worst; the message
  tells them to contact their advocate instead.

## Subjects name as little as possible

`sharing/service.py` already set this rule, and its comment is the reason: *"a
subject line is the most exposed part of an email, and a draft's title is
usually its parties' names."* So a subject carries the case reference and the
kind of update, never the date, the court or a name.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from Backend.client_comms import catalog


@dataclass(frozen=True)
class Template:
    key: str
    version: int
    #: `{slot}` placeholders only. Every one must be a declared slot.
    subject: str
    body: str
    #: Slots that may be absent; the sentence they sit in is dropped whole.
    optional_lines: tuple[str, ...] = ()


#: A message is two or three short sentences. A client reads it on a phone.
TEMPLATES: dict[str, Template] = {
    "hearing_date_set": Template(
        key="hearing_date_set", version=1,
        subject="An update on your matter {case_ref}",
        body=("Your matter {case_ref} has been listed for {hearing_date}.\n"
              "{court_line}"
              "\nThis is the date recorded by your advocate's office. "
              "Please contact them if you need to discuss it."),
        optional_lines=("court_line",),
    ),
    "hearing_date_changed": Template(
        key="hearing_date_changed", version=1,
        subject="A date has changed on your matter {case_ref}",
        body=("The date for your matter {case_ref} has changed.\n"
              "{previous_line}"
              "It is now listed for {hearing_date}.\n"
              "{court_line}"
              "\nThis is the date recorded by your advocate's office. "
              "Please contact them if you need to discuss it."),
        optional_lines=("previous_line", "court_line"),
    ),
    "hearing_adjourned": Template(
        key="hearing_adjourned", version=1,
        subject="Your matter {case_ref} was adjourned",
        body=("Your matter {case_ref} did not proceed on {previous_date_plain} "
              "and has been adjourned.\n"
              "{reason_line}"
              "It is now listed for {hearing_date}.\n"
              "{court_line}"
              "\nThis is what your advocate's office has recorded. "
              "Please contact them if you need to discuss it."),
        optional_lines=("reason_line", "court_line", "previous_date_plain"),
    ),
    "hearing_cancelled": Template(
        key="hearing_cancelled", version=1,
        subject="A listing has been cancelled on your matter {case_ref}",
        body=("The hearing listed for {previous_date} in your matter {case_ref} "
              "has been cancelled.\n"
              "{court_line}"
              "\nYour advocate's office will tell you the next date once there is one. "
              "Please contact them before making any arrangements."),
        optional_lines=("court_line",),
    ),
    "hearing_reminder": Template(
        key="hearing_reminder", version=1,
        subject="A reminder about your matter {case_ref}",
        body=("A reminder that your matter {case_ref} is listed for {hearing_date}.\n"
              "{court_line}"
              "\nPlease contact your advocate's office if anything has changed."),
        optional_lines=("court_line",),
    ),
    "deadline_critical": Template(
        key="deadline_critical", version=1,
        subject="A date to be aware of on your matter {case_ref}",
        body=("There is a date on your matter {case_ref}: {what}, due {due_date}.\n"
              "\nYour advocate's office has recorded this. "
              "Please contact them to confirm what is needed from you."),
    ),
}


def _date(value: str | None) -> str | None:
    """A date a client can read, from the ISO value the product stores.

    Deliberately not localised yet. Every slot value reaching here is an ISO
    date or already-formatted text from the matter; a locale-aware formatter is
    the right next step and `preferred_language` is already stored for it, but
    inventing one now would mean guessing at formats nobody has approved.
    """
    if not value:
        return None
    text = str(value).strip()
    parts = text.split("-")
    if len(parts) == 3 and len(parts[0]) == 4:
        months = ("January", "February", "March", "April", "May", "June", "July",
                  "August", "September", "October", "November", "December")
        try:
            year, month, day = int(parts[0]), int(parts[1]), int(parts[2][:2])
            if 1 <= month <= 12:
                return f"{day} {months[month - 1]} {year}"
        except (TypeError, ValueError):
            return text
    return text


def _derived(slots: dict[str, Any]) -> dict[str, str]:
    """The sentence fragments the templates reference, built from the slots.

    A fragment for an absent optional slot becomes the empty string, so the
    sentence disappears instead of rendering "listed before None".
    """
    court = slots.get("court")
    previous = _date(slots.get("previous_date"))
    # The reason often arrives as a whole sentence, because `hearings.read_note`
    # hands back the sentence that mentioned the adjournment. Strip the trailing
    # stop before adding one, or a client reads "...did not sit..".
    reason = str(slots.get("adjournment_reason") or "").strip().rstrip(".;,")
    return {
        "court_line": f"It will be heard at {court}.\n" if court else "",
        "previous_line": f"It was previously listed for {previous}.\n" if previous else "",
        "reason_line": f"The reason recorded is: {reason}.\n" if reason else "",
        "previous_date_plain": previous or "its last date",
    }


def render(event_type: str, slots: dict[str, Any], *, channel: str = "email",
           firm_name: str | None = None) -> dict[str, Any]:
    """Subject and body for one channel.

    Raises `ValueError` if the slots do not satisfy the event's declared set —
    the same validation `emit` ran, repeated here because this is the last
    point before text leaves the deployment and a renderer that trusted its
    input would be the weakest link in the chain.
    """
    event = catalog.get(event_type)
    template = TEMPLATES.get(event.template_key)
    if template is None:
        raise ValueError(f"no template for {event_type!r}")

    clean = catalog.validate_payload(event_type, slots)
    values: dict[str, str] = {k: str(v) for k, v in clean.items()}
    # Dates read as dates, not as ISO strings.
    for key in ("hearing_date", "previous_date", "due_date"):
        if key in values:
            values[key] = _date(values[key]) or values[key]
    values.update(_derived(clean))

    # Any declared-but-absent slot renders empty rather than raising: the
    # catalog has already established that the required ones are present.
    missing = {s.key: "" for s in event.slots if s.key not in values}
    values.update(missing)

    subject = template.subject.format_map(values).strip()
    body = template.body.format_map(values)
    # Collapse the gaps left by dropped optional lines.
    body = "\n".join(line for line in body.splitlines() if line.strip() or True)
    while "\n\n\n" in body:
        body = body.replace("\n\n\n", "\n\n")
    body = body.strip()

    if firm_name:
        # The firm's identity, and nothing of Madhav.ai's. See the module note.
        # Plain ASCII and no separator glyph: the body is `set_content`'d as
        # plain text to an unknown mail client, and a decorative dash is one
        # more thing that can arrive as a replacement character.
        body = f"{body}\n\n{firm_name}"

    if channel in ("whatsapp", "sms"):
        # One block, no subject: a template message has no subject line, and a
        # body with blank lines renders badly in a chat bubble.
        return {"subject": None, "body": " ".join(body.split()),
                "template_key": template.key, "template_version": template.version}

    return {"subject": subject, "body": body,
            "template_key": template.key, "template_version": template.version}


def in_app_text(event_type: str, slots: dict[str, Any]) -> dict[str, str]:
    """The short form for the bell. Written for a lawyer, not a client.

    Separate from `render()` because the audiences differ: a firm member
    already knows which matter they are looking at and needs the change, not
    the courtesy.
    """
    clean = catalog.validate_payload(event_type, slots) if _validatable(event_type, slots) else dict(slots)
    date = _date(clean.get("hearing_date"))
    previous = _date(clean.get("previous_date"))
    ref = clean.get("case_ref") or "this matter"
    if event_type == "hearing.date_set":
        return {"title": "Hearing listed", "body": f"{ref} is listed for {date}."}
    if event_type == "hearing.date_changed":
        return {"title": "Hearing date changed",
                "body": f"{ref} moved from {previous} to {date}." if previous
                        else f"{ref} is now listed for {date}."}
    if event_type == "hearing.adjourned":
        return {"title": "Hearing adjourned", "body": f"{ref} was adjourned to {date}."}
    if event_type == "hearing.cancelled":
        return {"title": "Listing cancelled", "body": f"The listing for {ref} was cancelled."}
    if event_type == "hearing.reminder":
        return {"title": "Hearing coming up", "body": f"{ref} is listed for {date}."}
    if event_type == "deadline.critical":
        return {"title": "A date needs attention",
                "body": f"{clean.get('what') or 'A filing'} on {ref} is due {_date(clean.get('due_date'))}."}
    return {"title": "An update on a matter", "body": ""}


def _validatable(event_type: str, slots: dict[str, Any]) -> bool:
    try:
        catalog.validate_payload(event_type, slots)
        return True
    except ValueError:
        return False
