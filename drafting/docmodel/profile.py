"""Resolving a document's format: five rungs, merged, each field saying where it came from.

### Why this is not `format_spec.resolve_format`

`format_spec.resolve_format` **picks one rung and stops**. That is right for the
question it answers — "which court's prescribed format applies?" — and it is
pinned by two suites (`drafting_check.py` and `statutory_check.py` both assert
that no parameter of it names a draft, content or text, which is the structural
guarantee that a format can never change legal content). It is not touched here.

This module answers a different question: "what is the complete set of rules for
*this* document?" That one **layers**, because a firm's template overrides a
house default without restating it:

    1. system defaults        every field present, no sentinels
    2. generic Indian profile GENERIC_INDIA_v2026
    3. document-type profile  whatever `resolve_format` found, if it found one
    4. firm template          extracted from a firm's own .docx
    5. document overrides     what this lawyer changed for this document

So `resolve_document_format` calls `resolve_format` for rung 3 and merges around
it. Lowest authority first; a later rung only replaces the leaves it names.

### Why every field carries its source

A lawyer who changes a margin and sees it ignored has no way to tell which rung
won. `sources` maps each leaf's dotted path to the rung that set it, so a screen
can say "margins: from your firm's template; page size: house default". It costs
one dict and is the difference between a trustworthy setting and a mystery.

### Why lengths come out twice

Each length is served as `{"twips": …, "css": …}`. The DOCX writer needs the
integer OOXML unit; the stylesheet needs a string in the unit a person wrote. See
`geometry.py` — emitting one and deriving the other introduces rounding that
would put a number in `globals.css` appearing nowhere in the profile.
"""

from __future__ import annotations

import copy
from typing import Any, Iterable

from Backend.drafting import format_spec
from Backend.drafting.docmodel.geometry import Length, page_dimensions

#: The contract version the frontend checks. Bump when a consumer must change.
FORMAT_CONTRACT_VERSION = 1
#: The profile schema version, for stored firm profiles and their migrations.
FORMAT_SCHEMA_VERSION = 1

RUNGS = ("system_defaults", "generic_india", "document_type", "firm_template", "document")

#: Leaves that are lengths, as dotted paths. `*` matches one key or list index.
#:
#: Declared rather than sniffed: `page.size` is "A4", a paper name, and would be
#: mistaken for a length by any rule keyed on the leaf name `size` alone — which
#: `styles.*.size` genuinely is. Being explicit is what keeps those two apart.
_LENGTH_PATHS = (
    "margins.*",
    "typography.body_size",
    "typography.heading_size",
    "typography.footnote_size",
    "paragraph.space_before",
    "paragraph.space_after",
    "paragraph.first_line_indent",
    "header.height",
    "footer.height",
    "styles.*.size",
    "styles.*.indent",
    "numbering.schemes.*.levels.*.indent",
    "numbering.schemes.*.levels.*.hanging",
)


def _matches(path: str, pattern: str) -> bool:
    here, want = path.split("."), pattern.split(".")
    if len(here) != len(want):
        return False
    return all(w == "*" or w == h for h, w in zip(here, want))


def is_length_path(path: str) -> bool:
    return any(_matches(path, pattern) for pattern in _LENGTH_PATHS)


# ---------------------------------------------------------------------------
# Rung 1: system defaults
# ---------------------------------------------------------------------------
#
# Every field the contract names, with a real value. This is what makes
# "explicit defaults" true rather than aspirational: no `REQUIRES_VERIFICATION`,
# no `None` standing in for a number, so a consumer never has to guess. It is
# deliberately plainer than the house profile — A4 because that is what Indian
# courts use, and otherwise the least opinionated thing that renders.

SYSTEM_DEFAULTS: dict[str, Any] = {
    "page": {"size": "A4", "orientation": "portrait"},
    "margins": {"top": "1in", "bottom": "1in", "left": "1in", "right": "1in"},
    "typography": {
        "body_font": "serif",
        "body_size": "12pt",
        "heading_size": "12pt",
        "footnote_size": "10pt",
        "line_spacing": "1.5",
        "webfonts": [],
    },
    "paragraph": {
        "numbering": False,
        "alignment": "left",
        "space_before": "0pt",
        "space_after": "8pt",
        "first_line_indent": "0in",
    },
    "page_number": {"position": "bottom-center", "skip_first_page": False,
                    "format": "N", "start_at": 1},
    "header": {"enabled": False, "height": "0.5in", "content": []},
    "footer": {"enabled": False, "height": "0.5in", "content": []},
    "styles": [
        {"name": "body", "label": "Body", "html": "p.mv-body", "docx_style": "MV Body",
         "numbering": None, "align": "left", "transform": "none", "weight": "400",
         "size": "12pt", "break_inside_avoid": False},
    ],
    "numbering": {"schemes": {}},
    "pagination": {"widows": 1, "orphans": 1, "keep_with_next": [], "break_inside_avoid": []},
}


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------

def _merge(base: Any, over: Any, rung: str, sources: dict[str, str], path: str = "") -> Any:
    """Deep-merge `over` onto `base`, recording the rung for each leaf it sets.

    A dict merges key by key. **Anything else replaces wholesale** — including a
    list. A firm template that supplies a style table supplies all of it; half a
    style table merged positionally onto another would produce styles that are
    partly one profile and partly another, which is worse than either.
    """
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            here = f"{path}.{key}" if path else key
            out[key] = _merge(base.get(key), value, rung, sources, here)
        return out
    if over is None:
        return base
    _mark(path, rung, sources, over)
    return copy.deepcopy(over)


def _mark(path: str, rung: str, sources: dict[str, str], value: Any) -> None:
    """Record the rung against each leaf the merge just set.

    Two rules, both following from how `_merge` works:

    * **A dict is a container, not a leaf.** It gets no entry of its own, because
      a rung that supplies `margins.left` has not set "margins" — and recording
      both would have `sources["margins"]` and `sources["margins.left"]` name
      different rungs for the same thing.
    * **A list is one leaf, whatever it holds.** `_merge` replaces a list
      wholesale, so every element always comes from the same rung and per-index
      entries could never disagree. One entry says it once.
    """
    if not path:
        return
    if isinstance(value, dict):
        for key, inner in value.items():
            _mark(f"{path}.{key}", rung, sources, inner)
        return
    sources[path] = rung


def _serve(value: Any, path: str = "") -> Any:
    """Render a resolved profile for the wire: lengths become {twips, css}."""
    if isinstance(value, dict):
        return {key: _serve(inner, f"{path}.{key}" if path else key) for key, inner in value.items()}
    if isinstance(value, list):
        return [_serve(item, f"{path}.{index}") for index, item in enumerate(value)]
    if isinstance(value, str) and is_length_path(path):
        return Length.parse(value).as_dict()
    return value


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------

class ProfileError(ValueError):
    """A profile that cannot be resolved. Never silently replaced with a default."""


def resolve_document_format(
    *,
    document_family: str,
    document_type: str,
    forum: str | None = None,
    court_name: str | None = None,
    state: str | None = None,
    district: str | None = None,
    law_version: str = "current",
    type_profile: dict[str, Any] | None = None,
    firm_profile: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The complete, resolved format for one document.

    Note the parameter names: nothing here names a draft, its content or its
    text, and nothing needs to. A format profile cannot be a reason to change
    what a document says, and the only way to keep that true is to never hand
    this function the words — the same structural guarantee `format_spec`
    carries, which two suites assert.
    """
    sources: dict[str, str] = {}
    chain: list[dict[str, Any]] = []

    resolved: dict[str, Any] = {}
    resolved = _merge(resolved, SYSTEM_DEFAULTS, "system_defaults", sources)
    chain.append({"rung": "system_defaults", "id": f"SYSTEM_v{FORMAT_SCHEMA_VERSION}",
                  "confidence": format_spec.UNKNOWN})

    house = format_spec.GENERIC_INDIA
    resolved = _merge(resolved, house.formatting, "generic_india", sources)
    chain.append({"rung": "generic_india", "id": house.format_spec_id,
                  "confidence": format_spec._CONFIDENCE_BY_SOURCE.get(house.source_priority,
                                                                      format_spec.LOW)})

    # Rung 3 is whatever the existing ladder found. Today it always lands back on
    # the house profile, so it is only recorded when it is genuinely something
    # else — a chain that listed the same profile twice would read as if a court
    # profile had been applied.
    found = format_spec.resolve_format(
        document_family=document_family, document_type=document_type, forum=forum,
        court_name=court_name, state=state, district=district, law_version=law_version,
    )
    if found.spec.format_spec_id != house.format_spec_id:
        resolved = _merge(resolved, found.spec.formatting, "document_type", sources)
        chain.append({"rung": "document_type", "id": found.spec.format_spec_id,
                      "confidence": found.confidence})

    # …and a stored profile for this kind of pleading, which is the same rung
    # reached a different way: `resolve_format` answers "which court's format",
    # this answers "how this firm lays out a bail application". Applied after,
    # so a firm's own choice about its own document types wins over a registry
    # entry that is about courts.
    if type_profile:
        formatting = type_profile.get("formatting")
        if not isinstance(formatting, dict):
            raise ProfileError("A document-type profile must carry a `formatting` object.")
        resolved = _merge(resolved, formatting, "document_type", sources)
        chain.append({"rung": "document_type",
                      "id": type_profile.get("format_profile_uid") or "document_type",
                      "confidence": format_spec.LOW})

    if firm_profile:
        formatting = firm_profile.get("formatting")
        if not isinstance(formatting, dict):
            raise ProfileError("A firm template profile must carry a `formatting` object.")
        resolved = _merge(resolved, formatting, "firm_template", sources)
        chain.append({"rung": "firm_template",
                      "id": firm_profile.get("format_profile_uid") or "firm_template",
                      "confidence": format_spec.LOW})

    if overrides:
        resolved = _merge(resolved, overrides, "document", sources)
        chain.append({"rung": "document", "id": "document_overrides",
                      "confidence": format_spec.UNKNOWN})

    served = _serve(resolved)
    served["content_box"] = _content_box(resolved)
    return {
        "contract_version": FORMAT_CONTRACT_VERSION,
        "schema_version": FORMAT_SCHEMA_VERSION,
        "profile_chain": chain,
        # The confidence of the highest rung that actually applied, so adding a
        # firm template never dresses an unverified format as a court's.
        "confidence": found.confidence,
        "fallback_level": found.fallback_level,
        "warnings": list(found.warnings),
        "requested": found.requested,
        "formatting": served,
        "sources": sources,
    }


def _content_box(resolved: dict[str, Any]) -> dict[str, Any]:
    """The usable area, derived once here so three consumers cannot each derive it.

    The paginator measures against this, the stylesheet sizes the page from it,
    and the DOCX writer does not need it because Word computes its own — which is
    exactly why it must be computed from the same margins Word is given.
    """
    page = resolved.get("page") or {}
    margins = resolved.get("margins") or {}
    width, height = page_dimensions(page.get("size") or "A4", page.get("orientation") or "portrait")
    inner_w = width - Length.parse(margins["left"]) - Length.parse(margins["right"])
    inner_h = height - Length.parse(margins["top"]) - Length.parse(margins["bottom"])
    return {
        "page_width": width.as_dict(),
        "page_height": height.as_dict(),
        "width": inner_w.as_dict(),
        "height": inner_h.as_dict(),
    }


def style_names(resolved_formatting: dict[str, Any]) -> list[str]:
    """Every style name in a resolved profile, for validating `class` on a block."""
    return [str(one.get("name")) for one in (resolved_formatting.get("styles") or [])
            if one.get("name")]


def numbering_scheme_names(resolved_formatting: dict[str, Any]) -> Iterable[str]:
    return ((resolved_formatting.get("numbering") or {}).get("schemes") or {}).keys()
