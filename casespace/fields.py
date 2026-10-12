"""The fields a matter can have, and how two values of one are compared.

A field is a thing that can be known about a matter: the arrest date, the FIR
number, the bench. `REGISTRY` names the ones Madhav understands — their label,
the kind of value, whether several values can be true at once, which screens a
change touches — and a lawyer can add their own (`custom:<slug>`).

Nothing here is required. A matter is created with a title and enriched later;
a field with no value is simply not known yet.

`normalise` is what makes a conflict mean something. "14 March 2026",
"14.03.2026" and "14/3/26" are one date, and a matter that holds all three does
not have a conflict. A date that cannot be read is compared as written, so it
conflicts with everything it is not spelled like, which is the safe direction.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

VALUE_TYPES: tuple[str, ...] = ("text", "date", "datetime", "time", "number")

#: Order of the groups in a context view.
GROUPS: tuple[tuple[str, str], ...] = (
    ("identity", "Matter"),
    ("court", "Court"),
    ("parties", "Parties"),
    ("criminal", "Offence and investigation"),
    ("incident", "Incident"),
    ("procedure", "Procedure"),
    ("custom", "Other"),
)


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    group: str
    type: str = "text"
    #: Several values can be true together (the sections charged, the accused).
    #: Two current values of such a field are not a conflict.
    many: bool = False
    #: Kept on the matter row itself, where every existing screen reads it.
    column: str | None = None
    #: Which parts of the matter a change to this field touches.
    affects: tuple[str, ...] = ("overview",)
    #: Whether Madhav may read this field out of a document, and how
    #: (`casespace/extraction.py`). `verbatim`: the value must be in the
    #: passage as written (a date, a number, a name). `summary`: Madhav words
    #: it from the passage, so it is recorded as a suggestion. None: never read
    #: by a model (the lawyer's own reference, the priority they give it).
    read: str | None = None


_FIELDS: tuple[Field, ...] = (
    # -- the matter ---------------------------------------------------------
    Field("title", "Case title", "identity", column="title", affects=("overview", "drafting")),
    Field("client", "Client", "identity", column="client_name", affects=("overview", "drafting")),
    Field("client_reference", "Client reference", "identity"),
    Field("internal_reference", "Internal reference", "identity"),
    Field("case_type", "Case type", "identity", affects=("overview", "research", "drafting"), read="summary"),
    Field("case_sub_type", "Sub-type", "identity", affects=("overview", "research")),
    Field("priority", "Priority", "identity"),
    Field("description", "Description", "identity", column="description"),
    # -- the court ----------------------------------------------------------
    Field("court", "Court", "court", column="court_name", affects=("overview", "research", "drafting"), read="verbatim"),
    Field("court_level", "Court level", "court", affects=("research",)),
    Field("bench", "Bench", "court", affects=("overview", "research"), read="verbatim"),
    Field("judges", "Judge(s)", "court", many=True, affects=("overview", "research"), read="verbatim"),
    Field("jurisdiction", "Jurisdiction", "court", affects=("research", "drafting")),
    Field("state", "State", "court", affects=("drafting",), read="verbatim"),
    Field("district", "District", "court", affects=("drafting",), read="verbatim"),
    Field("case_number", "Case number", "court", column="case_number", affects=("overview", "drafting"), read="verbatim"),
    Field("filing_number", "Filing number", "court", affects=("drafting",), read="verbatim"),
    Field("registration_number", "Registration number", "court", affects=("drafting",), read="verbatim"),
    # -- the parties --------------------------------------------------------
    Field("petitioner", "Petitioner / applicant", "parties", many=True, affects=("overview", "people", "drafting"), read="verbatim"),
    Field("respondent", "Respondent", "parties", many=True, affects=("overview", "people", "drafting"), read="verbatim"),
    Field("opposing_party", "Opposing party", "parties", many=True, affects=("overview", "people", "drafting")),
    Field("opposing_counsel", "Opposing counsel", "parties", many=True, affects=("people",), read="verbatim"),
    Field("assigned_lawyer", "Assigned lawyer", "parties", affects=("overview",)),
    Field("complainant", "Complainant", "parties", many=True, affects=("people", "drafting"), read="verbatim"),
    Field("accused", "Accused", "parties", many=True, affects=("people", "drafting"), read="verbatim"),
    # -- the offence and its investigation -----------------------------------
    Field("fir_number", "FIR number", "criminal", affects=("overview", "drafting"), read="verbatim"),
    Field("fir_date", "FIR date", "criminal", type="date", affects=("timeline", "drafting"), read="verbatim"),
    Field("police_station", "Police station", "criminal", affects=("drafting",), read="verbatim"),
    Field("provisions", "Sections / provisions", "criminal", many=True,
          affects=("overview", "research", "drafting"), read="verbatim"),
    Field("allegations", "Allegations", "criminal", affects=("research", "drafting"), read="summary"),
    Field("arrest_date", "Arrest date", "criminal", type="date", affects=("timeline", "drafting"), read="verbatim"),
    Field("custody_status", "Custody status", "criminal", affects=("overview", "drafting"), read="summary"),
    Field("custody_since", "In custody since", "criminal", type="date", affects=("timeline", "drafting"), read="verbatim"),
    # -- the incident -------------------------------------------------------
    Field("incident_date", "Incident date", "incident", type="date", affects=("timeline", "drafting"), read="verbatim"),
    Field("incident_time", "Incident time", "incident", type="time", affects=("timeline",), read="verbatim"),
    Field("incident_place", "Incident place", "incident", affects=("timeline", "drafting"), read="verbatim"),
    # -- procedure ----------------------------------------------------------
    Field("case_stage", "Stage", "procedure", affects=("overview", "research", "drafting"), read="summary"),
    Field("filing_date", "Filing date", "procedure", type="date", affects=("timeline",), read="verbatim"),
    Field("registration_date", "Registration date", "procedure", type="date", affects=("timeline",), read="verbatim"),
    Field("relief_sought", "Relief sought", "procedure", affects=("research", "drafting"), read="summary"),
    Field("last_hearing_date", "Last hearing", "procedure", type="date", affects=("overview", "hearings"), read="verbatim"),
    Field("next_hearing_date", "Next hearing", "procedure", type="date",
          affects=("overview", "hearings", "calendar", "tasks"), read="verbatim"),
)

REGISTRY: dict[str, Field] = {f.key: f for f in _FIELDS}
#: field key -> the matter column that holds it.
COLUMNS: dict[str, str] = {f.key: f.column for f in _FIELDS if f.column}

CUSTOM_PREFIX = "custom:"
_SLUG = re.compile(r"[^a-z0-9]+")


class FieldError(ValueError):
    """A field or a value that cannot be recorded. Answers 422."""


def custom_key(label: str) -> str:
    slug = _SLUG.sub("_", (label or "").strip().lower()).strip("_")[:60]
    if not slug:
        raise FieldError("A field needs a name.")
    return f"{CUSTOM_PREFIX}{slug}"


def get(key: str, *, label: str | None = None, value_type: str | None = None) -> Field:
    """The field for a key. A `custom:` key is made up on the spot from the
    label and type it is used with; any other unknown key is refused."""
    known = REGISTRY.get(key)
    if known is not None:
        return known
    if not key.startswith(CUSTOM_PREFIX) or key != custom_key(key[len(CUSTOM_PREFIX):]):
        raise FieldError(f"Unknown field '{key}'.")
    if value_type is not None and value_type not in VALUE_TYPES:
        raise FieldError(f"Unknown value type '{value_type}'.")
    name = (label or "").strip() or key[len(CUSTOM_PREFIX):].replace("_", " ").capitalize()
    return Field(key, name[:120], "custom", type=value_type or "text")


def catalogue() -> list[dict]:
    """The registry as a screen needs it: groups in order, fields in order."""
    return [{"group": group, "label": label,
             "fields": [{"key": f.key, "label": f.label, "type": f.type, "many": f.many, "affects": list(f.affects)}
                        for f in _FIELDS if f.group == group]}
            for group, label in GROUPS if group != "custom"]


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

_MONTHS = {name: i for i, names in enumerate((
    ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
    ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"),
    ("nov", "november"), ("dec", "december")), start=1) for name in names}

_NUMERIC_DATE = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2}|\d{4})$")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DAY_FIRST = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?[\s,.-]+([a-z]{3,9})\.?[\s,.-]+(\d{4})$")
_MONTH_FIRST = re.compile(r"^([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$")
_TIME = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(a\.?m\.?|p\.?m\.?|hrs|hours)?$")
_MILITARY = re.compile(r"^(\d{2})(\d{2})\s*(?:hrs|hours)$")
_TRAILING_TIME = re.compile(
    r"(?i)[\s,]+(?:at\s+)?(\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?|hrs|hours)?|\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?)"
    r"|\d{4}\s*(?:hrs|hours))$")


def _year(text: str) -> int:
    value = int(text)
    if len(text) == 4:
        return value
    # Two digits, as a court's registry writes them: 26 is 2026, 98 is 1998.
    return 2000 + value if value <= (date.today().year % 100) + 5 else 1900 + value


def parse_date(text: str) -> str | None:
    """An ISO date for the ways a date is written in Indian court papers, day
    first. None when it cannot be read as one."""
    s = " ".join(str(text or "").strip().lower().split())
    try:
        if m := _ISO_DATE.match(s):
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        if m := _NUMERIC_DATE.match(s):
            return date(_year(m[3]), int(m[2]), int(m[1])).isoformat()
        if (m := _DAY_FIRST.match(s)) and m[2] in _MONTHS:
            return date(int(m[3]), _MONTHS[m[2]], int(m[1])).isoformat()
        if (m := _MONTH_FIRST.match(s)) and m[1] in _MONTHS:
            return date(int(m[3]), _MONTHS[m[1]], int(m[2])).isoformat()
    except ValueError:
        return None
    return None


def parse_time(text: str) -> str | None:
    s = " ".join(str(text or "").strip().lower().split())
    if m := _MILITARY.match(s):
        hour, minute = int(m[1]), int(m[2])
    elif m := _TIME.match(s):
        hour, minute, suffix = int(m[1]), int(m[2] or 0), (m[3] or "").replace(".", "")
        if suffix in ("am", "pm"):
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if suffix == "pm" else 0)
        elif m[2] is None and not suffix:
            return None            # a bare number is not a time
    else:
        return None
    return f"{hour:02d}:{minute:02d}" if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def _fold(text: str) -> str:
    return re.sub(r"[\s.,;:]+", " ", str(text or "").casefold()).strip()


def normalise(value_type: str, value) -> tuple[str, str]:
    """(the value as it is kept, its comparable form). Raises FieldError for
    nothing at all; never for a value it merely cannot parse."""
    text = " ".join(str(value if value is not None else "").split())
    if not text:
        raise FieldError("A value cannot be empty.")
    if len(text) > 4000:
        raise FieldError("A value is at most 4,000 characters. Keep longer text in a note or a document.")
    if value_type == "date":
        return text, parse_date(text) or _fold(text)
    if value_type == "time":
        return text, parse_time(text) or _fold(text)
    if value_type == "datetime":
        # A date with a time after it: "14 March 2026, 8:30 PM", "14.03.2026 at 2030 hrs".
        if m := _TRAILING_TIME.search(text):
            day, clock = parse_date(text[:m.start()].rstrip(" ,at")), parse_time(m.group(1))
            if day and clock:
                return text, f"{day}T{clock}"
        return text, parse_date(text) or _fold(text)
    if value_type == "number":
        digits = re.sub(r"[,\s]", "", text)
        return text, digits if re.fullmatch(r"-?\d+(\.\d+)?", digits) else _fold(text)
    return text, _fold(text)


def parsed(value_type: str, value_norm: str) -> bool:
    """Whether the comparable form is a real date / time / number, or only the
    text as written. A screen can say "could not be read as a date"."""
    if value_type == "date":
        return bool(_ISO_DATE.match(value_norm or ""))
    if value_type == "time":
        return bool(re.fullmatch(r"\d{2}:\d{2}", value_norm or ""))
    if value_type == "number":
        return bool(re.fullmatch(r"-?\d+(\.\d+)?", value_norm or ""))
    return True
