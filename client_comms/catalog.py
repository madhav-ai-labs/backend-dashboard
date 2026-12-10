"""The event registry: what may be sent, to whom, in what words.

One module, because the alternative is channel and wording decisions scattered
through `casespace/`. A producer names an event type and hands over typed
slots; everything about how that becomes a message is decided here.

## Slots are a closed set, and that is the whole confidentiality design

A message body is never free text. Each event type declares exactly which
slots it takes, and `render.py` refuses a slot that is not declared. Two
independent forces require this and they agree:

- **WhatsApp requires it.** A business-initiated message outside the 24-hour
  customer-service window must use a template Meta has approved, and the
  `utility` category it would be approved under requires no promotional intent
  and specificity to the recipient.
- **Confidentiality requires it.** A closed slot set can be audited; free text
  cannot. "Listed for {date} before {court}" is safe to send. A lawyer's note
  about the same hearing is not, and with a closed set there is no way to put
  one there by accident.

So a slot is not a formatting convenience. It is the boundary between what a
client may be told and what is work product.

## Risk decides whether a human presses send

From the product specification, and it is not negotiable downward: a hearing
being **cancelled** and a **critical filing deadline** require a lawyer to
confirm. A new date and a corrected date go automatically after the hold. An
event that cannot be fully validated is blocked rather than guessed at.

## Deliberately not here

Research findings, AI-read documents, internal drafts, strategy and proposals.
They are work product, not client business, and an event type for them would
be the first thing somebody wired up by mistake.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Channels an event may use. `in_app` always reaches the firm's own people;
#: the rest reach a client and are gated by consent.
CHANNELS: tuple[str, ...] = ("in_app", "email", "whatsapp", "sms")

#: How a message gets sent.
#:   auto      dispatch after the hold, if every check passes
#:   confirm   a lawyer must press send; the hold never expires into a send
AUTO = "auto"
CONFIRM = "confirm"

#: Slot types `render.py` knows how to format and validate.
SLOT_TYPES: tuple[str, ...] = ("date", "text", "case_ref", "court", "reason")

#: The fact an event states. Two events with the same subject on the same
#: matter are two statements about one thing, and only the newest is true, so
#: emitting the second supersedes a first that has not gone out yet
#: (`events.supersede_earlier`).
#:
#: `hearing_date` deliberately includes a **cancellation**: telling a client
#: "listed for the 18th" and then "the listing is cancelled" is the same
#: two-message problem as a corrected date. `hearing_reminder` is deliberately
#: *separate* — a reminder is about a date the client already has, and putting
#: it in the group above would let a routine reminder silently retract a
#: pending change to that date.
SUBJECT_HEARING_DATE = "hearing_date"
SUBJECT_HEARING_REMINDER = "hearing_reminder"
SUBJECT_DEADLINE = "deadline"
SUBJECTS: tuple[str, ...] = (SUBJECT_HEARING_DATE, SUBJECT_HEARING_REMINDER, SUBJECT_DEADLINE)


@dataclass(frozen=True)
class Slot:
    """One value a template may interpolate."""
    key: str
    type: str
    required: bool = True
    #: Longest rendered form. A slot is a sentence fragment, never a paragraph:
    #: the cap is what stops "reason" becoming a free-text channel.
    max_chars: int = 120


@dataclass(frozen=True)
class EventType:
    key: str
    #: What the in-app notification calls it. `notifications.service.TYPES`
    #: only admits a closed set, and `hearing` and `case-update` already cover
    #: everything here — no new notification type is needed.
    notification_type: str
    category: str
    priority: str
    #: Who hears about it by default. Clients only where it is their business.
    client_channels: tuple[str, ...]
    #: auto after the hold, or a lawyer confirms.
    dispatch: str
    template_key: str
    template_version: int
    slots: tuple[Slot, ...]
    #: Which fact this event states. A member of `SUBJECTS`. Required, so that
    #: a new event type cannot quietly opt out of the supersede guard — adding
    #: one without a subject fails at import.
    subject: str
    #: The highest matter classification this may ever be sent about, as a
    #: floor under the organization's own ceiling. A firm may be stricter than
    #: this; it may not be looser.
    max_classification: str = "client_shareable"
    #: One line for the firm's settings screen.
    describe: str = ""
    #: Reminder offsets in minutes before the subject, when the event schedules
    #: reminders rather than firing once.
    reminder_offsets: tuple[int, ...] = field(default_factory=tuple)


_CASE_REF = Slot("case_ref", "case_ref", max_chars=80)
_COURT = Slot("court", "court", required=False, max_chars=120)
_DATE = Slot("hearing_date", "date")

REGISTRY: dict[str, EventType] = {}


def _register(event: EventType) -> EventType:
    if event.key in REGISTRY:
        raise ValueError(f"duplicate event type {event.key!r}")
    for slot in event.slots:
        if slot.type not in SLOT_TYPES:
            raise ValueError(f"{event.key}: unknown slot type {slot.type!r}")
    if event.dispatch not in (AUTO, CONFIRM):
        raise ValueError(f"{event.key}: dispatch must be auto or confirm")
    for channel in event.client_channels:
        if channel not in CHANNELS:
            raise ValueError(f"{event.key}: unknown channel {channel!r}")
    if event.subject not in SUBJECTS:
        raise ValueError(f"{event.key}: unknown subject {event.subject!r}")
    REGISTRY[event.key] = event
    return event


# ---------------------------------------------------------------------------
# Hearings — the two events that ship first
# ---------------------------------------------------------------------------

HEARING_DATE_SET = _register(EventType(
    key="hearing.date_set",
    notification_type="hearing",
    category="hearings",
    priority="high",
    client_channels=("email", "whatsapp"),
    dispatch=AUTO,
    template_key="hearing_date_set",
    template_version=1,
    subject=SUBJECT_HEARING_DATE,
    slots=(_CASE_REF, _DATE, _COURT),
    describe="The matter has been listed for a date.",
    reminder_offsets=(24 * 60, 3 * 24 * 60),
))

HEARING_DATE_CHANGED = _register(EventType(
    key="hearing.date_changed",
    notification_type="hearing",
    category="hearings",
    priority="high",
    client_channels=("email", "whatsapp"),
    dispatch=AUTO,
    template_key="hearing_date_changed",
    template_version=1,
    subject=SUBJECT_HEARING_DATE,
    # `previous_date` is what makes this readable: "moved from X to Y" is the
    # sentence a client needs, and without the old date it reads as a new
    # listing they have already been told about.
    slots=(_CASE_REF, _DATE, Slot("previous_date", "date", required=False), _COURT),
    describe="A date the client was already told has moved.",
    reminder_offsets=(24 * 60, 3 * 24 * 60),
))

HEARING_ADJOURNED = _register(EventType(
    key="hearing.adjourned",
    notification_type="hearing",
    category="hearings",
    priority="high",
    client_channels=("email", "whatsapp"),
    dispatch=AUTO,
    template_key="hearing_adjourned",
    template_version=1,
    subject=SUBJECT_HEARING_DATE,
    slots=(_CASE_REF, _DATE, Slot("previous_date", "date", required=False),
           Slot("adjournment_reason", "reason", required=False, max_chars=140), _COURT),
    describe="The hearing did not proceed and a new date was given.",
    reminder_offsets=(24 * 60, 3 * 24 * 60),
))

HEARING_CANCELLED = _register(EventType(
    key="hearing.cancelled",
    notification_type="hearing",
    category="hearings",
    priority="critical",
    client_channels=("email", "whatsapp"),
    # A client who stops attending because of an automated message has been
    # harmed by it. A person presses send on this one.
    dispatch=CONFIRM,
    template_key="hearing_cancelled",
    template_version=1,
    subject=SUBJECT_HEARING_DATE,
    slots=(_CASE_REF, Slot("previous_date", "date"), _COURT),
    describe="A listing has been cancelled. Always needs confirmation.",
))

HEARING_REMINDER = _register(EventType(
    key="hearing.reminder",
    notification_type="hearing",
    category="hearings",
    priority="normal",
    client_channels=("email", "whatsapp"),
    dispatch=AUTO,
    template_key="hearing_reminder",
    template_version=1,
    subject=SUBJECT_HEARING_REMINDER,
    slots=(_CASE_REF, _DATE, _COURT),
    describe="A reminder before a date the client already knows about.",
))

# ---------------------------------------------------------------------------
# Deadlines — the client-facing half only
# ---------------------------------------------------------------------------

DEADLINE_CRITICAL = _register(EventType(
    key="deadline.critical",
    notification_type="deadline",
    category="deadlines",
    priority="critical",
    client_channels=("email",),
    # A limitation date is the one thing in this product where being wrong is
    # unrecoverable. A lawyer confirms, always.
    dispatch=CONFIRM,
    template_key="deadline_critical",
    template_version=1,
    subject=SUBJECT_DEADLINE,
    slots=(_CASE_REF, Slot("due_date", "date"), Slot("what", "text", max_chars=120)),
    describe="A filing or limitation date. Always needs confirmation.",
))


def get(event_type: str) -> EventType:
    """The event type, or `ValueError`. Producers never invent a key."""
    try:
        return REGISTRY[event_type]
    except KeyError:
        raise ValueError(f"unknown event type {event_type!r}") from None


def known(event_type: str) -> bool:
    return event_type in REGISTRY


def validate_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The declared slots, and nothing else.

    Returns the payload reduced to its declared slots. Raises on a missing
    required slot. **Undeclared keys are dropped rather than rejected**: a
    producer that learns a new fact should not start failing, and the point of
    the closed set is that the extra fact cannot reach a recipient. Dropping it
    here is what guarantees that.
    """
    event = get(event_type)
    out: dict[str, Any] = {}
    missing: list[str] = []
    for slot in event.slots:
        value = payload.get(slot.key)
        if value is None or (isinstance(value, str) and not value.strip()):
            if slot.required:
                missing.append(slot.key)
            continue
        text = str(value).strip()
        out[slot.key] = text[: slot.max_chars]
    if missing:
        raise ValueError(f"{event_type}: missing required slot(s) {', '.join(sorted(missing))}")
    return out


def types_for_subject(subject: str) -> tuple[str, ...]:
    """Every event type that states this subject, sorted for a stable query.

    Derived from `REGISTRY` rather than listed separately, so a new event type
    joins the supersede guard by declaring its subject and nothing else.
    """
    return tuple(sorted(e.key for e in REGISTRY.values() if e.subject == subject))


def needs_confirmation(event_type: str) -> bool:
    return get(event_type).dispatch == CONFIRM


def describe_all() -> list[dict[str, Any]]:
    """The registry as data, for the firm's settings screen and the API."""
    return [
        {
            "event_type": e.key,
            "category": e.category,
            "subject": e.subject,
            "priority": e.priority,
            "client_channels": list(e.client_channels),
            "dispatch": e.dispatch,
            "needs_confirmation": e.dispatch == CONFIRM,
            "max_classification": e.max_classification,
            "describe": e.describe,
            "slots": [{"key": s.key, "type": s.type, "required": s.required} for s in e.slots],
            "reminder_offsets": list(e.reminder_offsets),
        }
        for e in sorted(REGISTRY.values(), key=lambda x: (x.category, x.key))
    ]
