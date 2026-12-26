"""The client's own particulars, and the clauses that swear to them.

Why this module exists
----------------------
An advocate generated all 28 document types on 23 December 2026 and read every
one. Each ended in a verification saying the contents were "true and correct to
my personal knowledge". **Not one of the particulars in those verifications had
been typed into the form.** The model supplied:

    regular bail        "software engineer", ten years' residence, married, two
                        minor children
    quashing            father "Late Shri Ramesh Arora", aged 35
    affidavit           the same father, alive this time, aged 35
    injunction          father "Late Thomas K. Thomas", aged 35
    maintenance         father "Late Shri Ramesh Wankhede" -- the husband's surname
    civil appeal        father "S. Selvam", aged 35

Four different clients across five drafts were "aged thirty-five": the model
fills a gap with the same guess every time. A false particular in a verification
is a false statement on oath, which exposes the client and the advocate.

The prompt already forbade this twice -- "Do not invent ... procedural facts,
FIR details, dates" and "use [SQUARE_BRACKET_PLACEHOLDERS] for every value not
provided" -- and the model did it anyway, because two stronger instructions pull
the other way: the document must be "COMPLETE, COURT-READY ... filed as-is" and
every mandatory section must be finished, verification included. A verification
cannot be finished without a parent and an age. Given a rule and a shape that
contradict it, the shape wins.

So the answer is not an eleventh rule. **The clause is built here, from the form,
and handed to the model finished.** Reproducing a given line is something a model
does reliably; remembering a prohibition sixty lines later is not.

What a blank looks like, and why it is a sentence
-------------------------------------------------
A missing particular becomes ``[AGE NOT PROVIDED]``, not ``[AGE]``. Two reasons,
both learned here:

* ``[AGE]`` is indistinguishable from the template's own example, so a reader
  skims past it; ``[AGE NOT PROVIDED]`` says what happened.
* ``analyzer.py``'s blanks check matches ``[<letters spaces . _ ->]`` of 3 to 40
  characters, so both forms reach the checks panel -- but only one of them
  reads, in the panel, as a thing the lawyer has to go and find out.

⚠️ Keep placeholders to capital letters and spaces. The analyzer's character
class excludes digits, colons and dashes other than ``-``, so a placeholder
written ``[AGE — NOT PROVIDED]`` would silently stop being flagged.
"""

from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Iterable, Optional, Protocol


class _Field(Protocol):
    """Structural type of `drafting_router.DraftInputField`.

    Named structurally so this module does not import the router, which imports
    this one.
    """

    id: str
    label: str
    answered: bool


#: Suffix on a person section's field id -> the particular it carries.
#: The frontend builds every person block from one helper
#: (`lib/drafting-schema.ts::personSection`), so these five are the whole set.
PARTICULARS: tuple[tuple[str, str], ...] = (
    ("name", "NAME"),
    ("parent", "FATHER OR MOTHER NAME"),
    ("age", "AGE"),
    ("address", "ADDRESS"),
    ("occupation", "OCCUPATION"),
)

#: What the model may never supply for itself. The list is the one the drafts
#: were actually caught inventing, which is why it is longer than "dates and
#: section numbers" -- those were already forbidden and these were not.
NEVER_INVENT: tuple[str, ...] = (
    "a parent's name",
    "an age",
    "an address or how long anybody has lived there",
    "an occupation or employer",
    "marital status, a spouse, or children and their ages",
    "a date of birth",
    "whether a person is living or deceased",
)


def blank(kind: str) -> str:
    """The visible stand-in for a particular nobody supplied."""
    return f"[{kind} NOT PROVIDED]"


@dataclass
class Particulars:
    """One person, as the form knows them. Every field may be absent."""

    name: str = ""
    parent: str = ""
    age: str = ""
    address: str = ""
    occupation: str = ""
    #: Which of `PARTICULARS` the form did not carry, in declaration order.
    missing: list[str] = dc_field(default_factory=list)

    def text(self, attr: str, kind: str) -> str:
        return getattr(self, attr) or blank(kind)


def read(fields: Optional[Iterable[_Field]]) -> Particulars:
    """Collect a person's particulars from the form block the frontend sent.

    An unanswered field counts as absent: `answered` is False only for a Yes/No
    nobody pressed, and a particular that is not there is exactly what the blank
    is for.
    """
    by_suffix: dict[str, str] = {}
    for f in fields or []:
        if not getattr(f, "answered", True):
            continue
        value = getattr(f, "value", "")
        if isinstance(value, bool) or isinstance(value, list):
            continue
        text = str(value or "").strip()
        if not text:
            continue
        # `husband_parent` -> `parent`; a bare `name` works too.
        suffix = f.id.rsplit("_", 1)[-1] if "_" in f.id else f.id
        by_suffix[suffix] = text

    out = Particulars()
    for suffix, kind in PARTICULARS:
        value = by_suffix.get(suffix, "")
        setattr(out, suffix, value)
        if not value:
            out.missing.append(kind)
    return out


def describe(p: Particulars, *, role: str) -> str:
    """The party's description for the cause title.

    Occupation is included only when it was given. An Indian cause title names
    an occupation often enough that its absence reads as an omission rather than
    an invention, so there is nothing to hold a place for.
    """
    parts = [
        f"{role}: {p.text('name', 'NAME')}",
        f"son / daughter of {p.text('parent', 'FATHER OR MOTHER NAME')}",
        f"aged {p.text('age', 'AGE')} years",
    ]
    if p.occupation:
        parts.append(f"occupation {p.occupation}")
    parts.append(f"resident of {p.text('address', 'ADDRESS')}")
    return ", ".join(parts)


def verification(p: Particulars) -> str:
    """The verification clause, in the house form of words.

    ⚠️ The wording matches `templates_registry.py`'s formatting rules and
    `Frontend/lib/editor-vocab.ts`'s insertable clause. If one changes, all three
    change -- a verification a lawyer inserts by hand and one Madhav writes must
    not be two different undertakings.

    The paragraph range stays a placeholder on purpose: which paragraphs are
    sworn to of personal knowledge and which on information and belief is the
    advocate's call, and it is not a thing a form can answer.
    """
    return (
        f"VERIFICATION: I, {p.text('name', 'NAME')}, "
        f"[SON OR DAUGHTER] of {p.text('parent', 'FATHER OR MOTHER NAME')}, "
        f"aged {p.text('age', 'AGE')} years, "
        f"resident of {p.text('address', 'ADDRESS')}, "
        "do hereby solemnly verify that the contents of paragraphs "
        "[FIRST PARAGRAPH] to [LAST PARAGRAPH] above are true and correct to my "
        "personal knowledge, and that nothing material has been concealed "
        "therefrom."
    )


def block(fields: Optional[Iterable[_Field]], *, role: str = "PETITIONER") -> str:
    """The prompt block: the client's particulars and the clause that swears them.

    Returns "" when the form carried no client block at all, so a caller that
    predates the client question (or a template with no party section) sends the
    prompt it always sent.
    """
    if not fields:
        return ""
    p = read(fields)
    if not p.name and len(p.missing) == len(PARTICULARS):
        return ""

    lines = [
        "THE CLIENT'S PARTICULARS -- THESE ARE EVERY ONE THE FORM CARRIES:",
        f"  {describe(p, role=role)}",
    ]
    if p.missing:
        lines += [
            "",
            "NOT PROVIDED, and NOT to be supplied by you: "
            + ", ".join(w.lower() for w in p.missing)
            + ".",
        ]
    lines += [
        "",
        "VERIFICATION -- reproduce this clause EXACTLY as written, including every",
        "square-bracket placeholder. Do not complete it, do not tidy it, and do not",
        "replace a placeholder with a likely value:",
        f"  {verification(p)}",
    ]
    return "\n".join(lines)
