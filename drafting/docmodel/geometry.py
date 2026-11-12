"""Lengths: one internal unit, converted only at the edges.

### The unit

Every length in a format profile is held as **twips** — twentieths of a point,
1/1440 inch. That is not an arbitrary choice: it is OOXML's own unit, so a
margin reaches Word without arithmetic (`docx.shared.Twips(n)`), and
`Mm(210).twips` is `11906`, the integer Word itself writes for A4. Converting at
the edges and never in the middle is what makes "unit consistency" a property of
the design rather than something to test for.

### Why a bare number is refused

The profile this module serves is read by three consumers — the editor's CSS,
the DOCX writer and the PDF renderer — and the bug class it exists to prevent is
a number arriving in one unit and being read as another. `Length.parse` therefore
accepts a value that *says what it is* ("1.25in", `{"value": 12, "unit": "pt"}`)
and refuses a naked `12`. If you genuinely have twips, say so:
`Length.from_twips(1800)`.

### Why the source unit is remembered

`1.25in` and `1800twip` are the same length, but only one of them is what a
person wrote and only one of them reads well in a stylesheet. A profile that
declared margins in inches should hand the browser `1.25in`, not `90pt`, so the
value in `globals.css` is recognisably the value in the profile. `css` re-emits
in the unit the length was parsed from.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Union

#: Twips per unit. CSS defines `px` as 1/96 inch, which is why it is exact here.
TWIPS_PER_INCH = 1440.0
TWIPS_PER_POINT = 20.0
TWIPS_PER_PICA = 240.0
TWIPS_PER_MM = TWIPS_PER_INCH / 25.4
TWIPS_PER_CM = TWIPS_PER_INCH / 2.54
TWIPS_PER_PX = TWIPS_PER_INCH / 96.0

_PER_UNIT: dict[str, float] = {
    "twip": 1.0,
    "in": TWIPS_PER_INCH,
    "pt": TWIPS_PER_POINT,
    "pc": TWIPS_PER_PICA,
    "mm": TWIPS_PER_MM,
    "cm": TWIPS_PER_CM,
    "px": TWIPS_PER_PX,
}

#: What a unit is called in CSS. `twip` has no CSS spelling, so a length parsed
#: from twips is emitted in points — the nearest unit that is exact for it
#: (1pt = 20twip), so no rounding is introduced by the choice.
_CSS_UNIT = {"twip": "pt", "in": "in", "pt": "pt", "pc": "pc", "mm": "mm", "cm": "cm", "px": "px"}

_VALUE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(twip|in|pt|pc|mm|cm|px)\s*$", re.IGNORECASE)

LengthLike = Union["Length", str, dict]


class UnitError(ValueError):
    """A length that did not say what unit it was in."""


@dataclass(frozen=True)
class Length:
    """A length in twips, remembering the unit and amount it was written in.

    `amount` is kept because twips are integers and most units do not divide
    into them evenly. A4 is 210mm exactly, but 210mm is 11905.51 twips; rounding
    to the 11906 Word writes and converting back gives 210.0086mm. Emitting that
    into a stylesheet would put a number in `globals.css` that appears nowhere in
    the profile. So: `twips` is what Word gets, `amount` is what CSS gets, and
    neither is derived from the other.
    """

    twips: int
    unit: str = "twip"
    amount: float | None = None

    # -- construction ------------------------------------------------------

    @classmethod
    def from_twips(cls, twips: float, unit: str = "twip") -> "Length":
        """A length that genuinely starts as twips, so there is no original amount."""
        return cls(int(round(twips)), unit if unit in _PER_UNIT else "twip")

    @classmethod
    def parse(cls, value: LengthLike) -> "Length":
        """A length from a string (`"1.25in"`), a dict, or another Length.

        Refuses a bare number: see the module docstring.
        """
        if isinstance(value, Length):
            return value
        if isinstance(value, dict):
            if "twips" in value and "value" not in value:
                return cls.from_twips(value["twips"], str(value.get("unit") or "twip"))
            try:
                amount, unit = value["value"], str(value["unit"]).lower()
            except (KeyError, TypeError) as exc:
                raise UnitError(f"A length needs a value and a unit: {value!r}") from exc
            if unit not in _PER_UNIT:
                raise UnitError(f"Unknown unit {unit!r}. Known: {', '.join(sorted(_PER_UNIT))}.")
            return cls._exact(float(amount), unit)
        if isinstance(value, str):
            found = _VALUE.match(value)
            if not found:
                raise UnitError(
                    f"{value!r} does not name a unit. Write it as '1.25in', '12pt' or '210mm'."
                )
            return cls._exact(float(found.group(1)), found.group(2).lower())
        raise UnitError(
            f"A length must say its unit; got the bare {type(value).__name__} {value!r}. "
            "Use Length.from_twips() if the number really is twips."
        )

    @classmethod
    def _exact(cls, amount: float, unit: str) -> "Length":
        """A length written by a person: keep both what they wrote and what Word needs."""
        return cls(int(round(amount * _PER_UNIT[unit])), unit, amount)

    # -- reading out -------------------------------------------------------

    @property
    def inches(self) -> float:
        return self.twips / TWIPS_PER_INCH

    @property
    def points(self) -> float:
        return self.twips / TWIPS_PER_POINT

    @property
    def mm(self) -> float:
        return self.twips / TWIPS_PER_MM

    @property
    def cm(self) -> float:
        return self.twips / TWIPS_PER_CM

    @property
    def px(self) -> float:
        return self.twips / TWIPS_PER_PX

    @property
    def css(self) -> str:
        """The length as a stylesheet should carry it, in its own unit.

        Uses the amount as written where there is one, so `210mm` stays `210mm`.
        """
        unit = _CSS_UNIT[self.unit]
        amount = (
            self.amount
            if self.amount is not None
            else self.twips / _PER_UNIT["pt" if self.unit == "twip" else self.unit]
        )
        # Trim a trailing `.0` so a whole number reads as one.
        text = f"{amount:.4f}".rstrip("0").rstrip(".")
        return f"{text or '0'}{unit}"

    def as_dict(self) -> dict[str, Any]:
        """What the API serves: the exact unit for Word, the string for CSS."""
        return {"twips": self.twips, "css": self.css}

    # -- arithmetic the profile actually needs -----------------------------

    def __add__(self, other: "Length") -> "Length":
        return Length.from_twips(self.twips + other.twips, self.unit)

    def __sub__(self, other: "Length") -> "Length":
        return Length.from_twips(self.twips - other.twips, self.unit)

    def __str__(self) -> str:
        return self.css


#: Paper a profile may name, as (width, height) in portrait. `LEGAL` and
#: `FOOLSCAP` are here because Indian district registries still use them; a
#: profile that names one is not exotic.
PAGE_SIZES: dict[str, tuple[str, str]] = {
    "A4": ("210mm", "297mm"),
    "A5": ("148mm", "210mm"),
    "A3": ("297mm", "420mm"),
    "LETTER": ("8.5in", "11in"),
    "LEGAL": ("8.5in", "14in"),
    "FOOLSCAP": ("8.27in", "13in"),
}

ORIENTATIONS = ("portrait", "landscape")


class PaperError(ValueError):
    """Paper this module does not know. Never silently substituted."""


def page_dimensions(size: str, orientation: str = "portrait") -> tuple[Length, Length]:
    """The width and height of a named paper, swapped for landscape.

    Raises rather than falling back, because the failure this prevents is a
    profile asking for A4 and a document coming out US Letter — which is what
    `python-docx`'s default template did for every export this app ever made.
    """
    key = (size or "").strip().upper()
    if key not in PAGE_SIZES:
        raise PaperError(f"Unknown paper {size!r}. Known: {', '.join(sorted(PAGE_SIZES))}.")
    facing = (orientation or "portrait").strip().lower()
    if facing not in ORIENTATIONS:
        raise PaperError(f"Unknown orientation {orientation!r}. Known: {', '.join(ORIENTATIONS)}.")
    width, height = (Length.parse(one) for one in PAGE_SIZES[key])
    return (height, width) if facing == "landscape" else (width, height)


def to_docx(value: Length):
    """A `Length` as python-docx wants it. The one bridge into OOXML."""
    from docx.shared import Twips

    return Twips(value.twips)


def length_dict(value: LengthLike) -> dict[str, Any]:
    """Parse and serve in one step, for building a profile response."""
    return Length.parse(value).as_dict()
