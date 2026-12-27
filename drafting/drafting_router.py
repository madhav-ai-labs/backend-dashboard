from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Generator, Literal, Optional, Union
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from Backend.artifacts.service import (
    create_artifact,
    get_artifact,
    new_version_id,
    update_artifact_content_json,
)
from Backend.config import get_settings
from Backend.llm import prompt_safety
from Backend.orchestration.versions import rule_versions
from Backend.llm.adapter import generate_llm_completion, stream_llm_completion
from Backend.llm.scheduler import P1
from Backend.drafting import (
    content as content_layer, format_spec, particulars, refine, review, statutory,
)
from Backend.drafting.analyzer import analyze_draft
from Backend.drafting.template_matcher import get_suggestions, is_acceptable, resolve_template
from Backend.drafting.templates_registry import (
    BNS_NOTE,
    CRIMINAL_TEMPLATE_KEYS,
    JURISDICTION_RULES,
    LANGUAGE_PROMPTS,
    TEMPLATES,
    TONE_INSTRUCTIONS,
    formatting_rules,
    prayer_plan,
    taxonomy,
)
from Backend.drafting.pdf_export import export_draft_pdf
from Backend.rag.evidence_builder import build_evidence
from Backend.security.errors import reference as error_reference, safe_message
from Backend.services.case_identity_resolver import resolve_case_identity

router = APIRouter(prefix="/drafting", tags=["Drafting"])
log = logging.getLogger("madhav.drafting")

"""
The drafting engine, keyed to the frontend's document catalogue.

`draft_type` is a `DRAFTING_CATALOGUE` id from
`Frontend/lib/drafting-schema.ts` -- that file declares itself authoritative and
the backend is adapted to it. `templates_registry.py` holds an entry for every
one of those ids; a request naming anything else is now refused rather than
fuzzy-matched into a different document.

Four layers meet here and are kept apart on purpose:

    templates_registry   what the document must say
    statutory            whether the law cited is right -- flags, never rewrites
    format_spec          how it must be presented
    (filing)             what must accompany it                      -- not built

The layering is not decoration. Two of the defects this module used to have came
from mixing them: a fuzzy content-template match silently changed the document,
and a formatting-time regex silently changed the law.
"""


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

_VALID_TONES = {"formal", "persuasive", "aggressive", "concise", "consumer_friendly"}
_VALID_LANGUAGES = {"english", "hindi", "kannada", "marathi", "tamil", "telugu", "bengali"}


class DraftInputField(BaseModel):
    """One collected field. Mirrors `DraftInputField` in lib/drafting-data.ts.

    `answered` is False only for a Yes/No the lawyer never pressed, and it
    defaults to True so an older client is read exactly as before.

    ⛔ Do not collapse this back into `value`. A bool has two states and the
    question has three, and the missing one is the dangerous one: an unpressed
    "Any previous bail application?" used to arrive as False and the draft swore
    on oath that none had been made, where there had been four.
    """

    id: str
    label: str
    value: Union[str, list[str], bool] = ""
    answered: bool = True


class DraftInputSection(BaseModel):
    id: str
    title: str
    fields: list[DraftInputField] = Field(default_factory=list)


class DraftInputs(BaseModel):
    """The case-adaptive form's structured answers.

    Previously dropped on the floor: `DraftRequest` had no such field, and
    Pydantic's default `extra="ignore"` discarded it without a word, so every
    document-specific answer reached the model only as prose inside
    `instructions`.
    """

    document: dict[str, Any] = Field(default_factory=dict)
    sections: list[DraftInputSection] = Field(default_factory=list)
    advocate: Optional[list[DraftInputField]] = None
    #: The client's own particulars, lifted out of whichever person section the
    #: lawyer identified as their client. Shaped like `advocate` for the same
    #: reason: the backend cannot tell which person block is the client, and
    #: guessing it from a name match is how the parties came to be swapped.
    client: Optional[list[DraftInputField]] = None


class DraftRequest(BaseModel):
    draft_type: str = "research_memo"
    title: str
    instructions: str
    matter_uid: Optional[str] = None
    session_uid: Optional[str] = None
    use_evidence: bool = True

    # Superseded by `draft_type`: the catalogue distinguishes regular from
    # anticipatory bail at the document level. Kept so an older client does not
    # 422, and no longer read anywhere.
    bail_kind: Literal["regular", "anticipatory"] = "regular"

    inputs: Optional[DraftInputs] = None

    party_name: Optional[str] = None
    opposite_party: Optional[str] = None
    relief_sought: Optional[str] = None
    tone: str = "formal"
    language: str = "english"
    court: Optional[str] = None
    jurisdiction: Optional[str] = None  # key into JURISDICTION_RULES, e.g. "delhi", "maharashtra"
    act_sections: Optional[str] = None
    case_citations: Optional[str] = None
    advocate_name: Optional[str] = None
    advocate_enroll: Optional[str] = None

    # Criminal-matter extras
    fir_number: Optional[str] = None
    fir_date: Optional[str] = None
    police_station: Optional[str] = None
    custody_since: Optional[str] = None
    charge_sheet_filed: Optional[bool] = None
    # Civil-matter extras
    suit_number: Optional[str] = None
    valuation: Optional[str] = None
    # Contract extras
    contract_date: Optional[str] = None
    consideration: Optional[str] = None

    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("tone")
    @classmethod
    def _validate_tone(cls, v: str) -> str:
        if v not in _VALID_TONES:
            raise ValueError(f"tone must be one of: {', '.join(sorted(_VALID_TONES))}")
        return v

    @field_validator("language")
    @classmethod
    def _validate_language(cls, v: str) -> str:
        v = (v or "english").lower()
        if v not in _VALID_LANGUAGES:
            raise ValueError(f"language must be one of: {', '.join(sorted(_VALID_LANGUAGES))}")
        return v


class RefineRequest(BaseModel):
    artifact_uid: str
    instruction: str
    #: Set by the matter's own routes (`/casespace/{uid}/drafts/{a}/…`): the
    #: draft must be this matter's, checked wherever it is loaded, including
    #: inside the job. Absent, the draft is reached as it always was. Its own
    #: key on purpose: `matter_uid` in a job's payload already means "record
    #: this matter if it checks out" (`orchestration/control_plane`), and that
    #: is unchanged.
    draft_of_matter: Optional[str] = None


def in_named_matter(artifact: dict[str, Any], matter_uid: str | None) -> None:
    """Refuse a draft that is not in the matter a request names (404, as for
    any draft one cannot reach). Nothing to check when no matter is named."""
    if matter_uid and str(artifact.get("matter_uid") or "") != str(matter_uid):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "That draft is not in this matter."})


class ExportPdfRequest(BaseModel):
    artifact_uid: Optional[str] = None
    draft: Optional[str] = None
    title: str = "Legal Draft"
    party_name: Optional[str] = None
    opposite_party: Optional[str] = None
    court: Optional[str] = None


class StatutoryDecisionRequest(BaseModel):
    """A lawyer accepting or rejecting one suggested statutory correction."""

    original: str
    decision: Literal["ACCEPTED", "REJECTED"]


# ---------------------------------------------------------------------------
# Reading the structured inputs
# ---------------------------------------------------------------------------

# Schema field id -> the DraftRequest slot it fills. The prompt builder already
# renders every one of these; nothing was mapping them, so `_criminal_extras()`
# and `_advocate_block()` emitted nothing however carefully the form was filled.
_FIELD_TO_SLOT: dict[str, str] = {
    "fir_number": "fir_number",
    "fir_date": "fir_date",
    "police_station": "police_station",
    "sections": "act_sections",
    "custody_since": "custody_since",
    "adv_name": "advocate_name",
    "adv_enrolment": "advocate_enroll",
}

# Several fields together make up the prayer.
_RELIEF_FIELDS = ("relief_text", "conditions", "relief_other")


def _value_text(value: Union[str, list[str], bool, None]) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return "" if value is None else str(value)


#: What the prompt says about a question the lawyer did not answer. A sentence,
#: not a blank, because a blank is the thing the model fills in.
NOT_ANSWERED = "NOT ANSWERED"


def _flatten_inputs(inputs: DraftInputs) -> dict[str, Union[str, list[str], bool]]:
    """The answers, by field id.

    ⚠️ An unanswered field is left OUT rather than carried with a placeholder.
    This feeds `_absorb_inputs`, which fills `party_name`, `fir_number` and the
    rest of the request's own slots -- so a sentinel value here would be written
    into those slots and reach the draft as though it were the answer.
    """
    flat: dict[str, Union[str, list[str], bool]] = {}
    for section in inputs.sections:
        for field_ in section.fields:
            if field_.answered:
                flat[field_.id] = field_.value
    for field_ in inputs.advocate or []:
        if field_.answered:
            flat[field_.id] = field_.value
    return flat



def _statutory_facts(payload: DraftRequest) -> dict[str, Any]:
    """What the form collected that decides WHICH LAW governs the document.

    ⚠️ `jurisdiction` has been on this request since long before any of this and
    was never passed to a statutory check. An eviction petition therefore knew
    which State it was in the whole time, while the checker, which cannot say
    anything about rent control without it, was never told. It defaults to
    `pan_india` in the studio, which `tenancy.py` reports as what it is: not an
    answer rent control can have, because no central Act governs the eviction of
    a tenant.
    """
    flat = _flatten_inputs(payload.inputs) if payload.inputs else {}
    # ⚠️ `court_state` comes FIRST, and it is the better answer: the court
    # section asks for the State as a REQUIRED field, while `jurisdiction`
    # defaults to `pan_india` and offers five options. A Rent Controller sits
    # where the property is, so for an eviction the two agree; where only one is
    # recorded, this takes whichever can be placed.
    from Backend.drafting import tenancy as _tenancy

    typed_state = _value_text(flat.get("court_state")).strip()
    # Fall back where what was typed cannot be placed -- a court's name in the
    # State box, or a misspelling. `normalise_state` answers None rather than
    # guessing, so this asks it instead of testing the string here.
    state = typed_state if _tenancy.normalise_state(typed_state) else (payload.jurisdiction or "")
    facts: dict[str, Any] = {
        "property_state": state,
        "property_class": _value_text(flat.get("premises_type")) or None,
        "eviction_ground": _value_text(flat.get("eviction_ground")) or None,
        "eviction_regime": _value_text(flat.get("eviction_regime")) or None,
        "exemption_facts": _value_text(flat.get("exemption_facts")),
        "notice_category": _value_text(flat.get("notice_kind")) or None,
    }
    basis = _notice_basis(flat)
    if basis:
        facts["notice_bases"] = basis
    return facts


def _notice_basis(flat: dict[str, Any]) -> list[dict[str, Any]]:
    """The grounds the lawyer stated a notice rests on.

    A notice may rest on several at once, and on no statutory provision at all;
    both are complete answers. Returned as plain dicts so the audit record is
    JSON from end to end -- `notices.assess` accepts either.
    """
    statute = _value_text(flat.get("notice_statute")).strip()
    section = _value_text(flat.get("notice_section")).strip()
    contract = _value_text(flat.get("notice_contract")).strip()
    clause = _value_text(flat.get("notice_clause")).strip()
    obligation = _value_text(flat.get("notice_obligation")).strip()
    from Backend.drafting import notices

    # ⚠️ "None -- this notice rests on no statute" is a stated ANSWER and
    # arrives as a real value, so it must not be read as the name of an Act.
    declared_none = statute == notices.NO_STATUTE
    if declared_none:
        statute = ""
    if not any((statute, section, contract, clause, obligation)) and not declared_none:
        return []
    mandatory = flat.get("notice_mandatory")
    if statute and section:
        kind = "statute"
    elif contract or clause:
        kind = "contract"
    elif declared_none:
        kind = notices.NO_STATUTE
    else:
        kind = "common_law"
    return [{
        "kind": kind,
        "statute": statute, "section": section,
        "contract": contract, "clause": clause,
        "obligation": obligation, "cause_of_action": "", "facts": "",
        "mandatory_claimed": bool(mandatory is True),
        "verification": "UNVERIFIED",
    }]


def _stored_facts(artifact: dict[str, Any] | None) -> Optional[dict[str, Any]]:
    """The facts a draft was generated under, for a re-check after an edit.

    Stored for the same reason `court` already is: without them a statutory
    check after a refine would fall back to "jurisdiction unknown" and stop
    saying anything about an eviction petition it had already assessed.
    """
    return ((artifact or {}).get("content_json") or {}).get("statutory_facts") or None

def _absorb_inputs(payload: DraftRequest) -> DraftRequest:
    """Fill empty request slots from the structured form.

    An explicitly supplied top-level field always wins, so a caller that sets
    `fir_number` directly is unaffected and this stays backward compatible.
    """
    if not payload.inputs:
        return payload

    flat = _flatten_inputs(payload.inputs)
    update: dict[str, Any] = {}

    for field_id, slot in _FIELD_TO_SLOT.items():
        if getattr(payload, slot, None):
            continue
        text = _value_text(flat.get(field_id)).strip()
        if text:
            update[slot] = text

    if payload.charge_sheet_filed is None and "chargesheet_filed" in flat:
        value = flat["chargesheet_filed"]
        update["charge_sheet_filed"] = value if isinstance(value, bool) else None

    if not payload.relief_sought:
        parts = [_value_text(flat.get(k)).strip() for k in _RELIEF_FIELDS]
        joined = " ".join(p for p in parts if p).strip()
        if joined:
            update["relief_sought"] = joined

    return payload.model_copy(update=update) if update else payload


def _never_invent() -> str:
    """Rule 5's list, read from `particulars` so there is one copy of it."""
    kinds = particulars.NEVER_INVENT
    return ", ".join(kinds[:-1]) + f", or {kinds[-1]}"


#: What the client is called, by document class. A bail applicant is not a
#: petitioner and a plaintiff is neither, and getting the word wrong in the one
#: block that states the particulars reads as carelessness about the
#: particulars. "CLIENT" is the honest answer for the documents with no court
#: and therefore no procedural role -- a legal notice names no petitioner.
_ROLE_BY_CLASS: dict[str, str] = {
    "application": "APPLICANT",
    "petition": "PETITIONER",
    "writ": "PETITIONER",
    "revision": "PETITIONER",
    "appeal": "APPELLANT",
    "complaint": "COMPLAINANT",
    "affidavit": "DEPONENT",
    "notice": "CLIENT",
    "reply": "CLIENT",
    "agreement": "CLIENT",
    "memorandum": "CLIENT",
}

#: Where the class cannot settle it. `pleading` covers a plaint and a written
#: statement, whose clients are on opposite sides of the cause title.
_ROLE_BY_KEY: dict[str, str] = {
    "plaint": "PLAINTIFF",
    "written_statement": "DEFENDANT",
    "counter_claim": "DEFENDANT",
}


def _party_role(tmpl: dict[str, Any], template_key: str = "") -> str:
    by_key = _ROLE_BY_KEY.get(template_key)
    if by_key:
        return by_key
    return _ROLE_BY_CLASS.get(str(tmpl.get("document_class") or ""), "PETITIONER")


def _field_text(field_: DraftInputField) -> str:
    """What one collected field says, including that it says nothing."""
    return NOT_ANSWERED if not field_.answered else _value_text(field_.value)


#: What an unanswered question becomes in the finished draft.
#:
#: ⚠️ Keep it to capital letters and spaces. `analyzer.py`'s blanks check matches
#: `[<letters spaces . _ ->]` of 3 to 40 characters, so this reaches the checks
#: panel -- and a placeholder carrying a colon or a question mark silently would
#: not. That is why the question is named in the sentence AROUND the bracket
#: rather than inside it.
UNCONFIRMED = "[NOT CONFIRMED]"


def _open_questions(inputs: Optional[DraftInputs]) -> list[str]:
    """The labels of every question the lawyer left unanswered."""
    if not inputs:
        return []
    return [f.label for section in inputs.sections for f in section.fields if not f.answered]


def _open_questions_block(inputs: Optional[DraftInputs]) -> str:
    """Tell the model what to WRITE where a question has no answer.

    ⛔ Naming the rule was not enough, and this is measured rather than assumed.
    With "NOT ANSWERED" in the facts and a rule saying it is neither a yes nor a
    no, a real generation still produced "The petitioner submits that no
    charge-sheet has been filed as of the date of this application." The reason
    is the same one that defeated the no-invention rules: the template makes
    "Investigation Status and Charge-Sheet Position" a mandatory section, so the
    model must write something there, and with no fact to write it wrote the one
    that helps the application.

    So the sentence is supplied, exactly as the verification clause is. A model
    reproduces a given form of words; it does not reliably obey a prohibition
    about a section it is simultaneously required to fill.
    """
    labels = _open_questions(inputs)
    if not labels:
        return ""
    lines = [
        f"QUESTIONS THE LAWYER HAS NOT ANSWERED -- {len(labels)} of them:",
        *(f"  - {label}" for label in labels),
        "",
        "For each of these the document MUST record that the position is unconfirmed,",
        "and MUST NOT state it either way -- not as a fact, not as a submission, and not",
        "as an inference. Name the question in a sentence of your own and end that",
        f"sentence with {UNCONFIRMED}, exactly so, for example:",
        f'  "The position as to whether a charge-sheet has been filed is {UNCONFIRMED}."',
        "Do not argue from the gap in either direction. Do not omit the point: a section",
        "the lawyer must come back to is the only honest thing a draft can say here.",
        "",
        "THIS OVERRIDES THE MANDATORY STRUCTURE BELOW. Where a mandatory section's own",
        "subject is one of the questions above, that section consists of the unconfirmed",
        "sentence and NOTHING ELSE -- no submission, no argument built on it, and no",
        "second sentence stating the position after all. A short section is correct here.",
        "Any argument elsewhere in the document that depends on the answer must be written",
        "conditionally, in terms of what follows IF the position is confirmed.",
    ]
    return "\n".join(lines)


def _inputs_block(inputs: DraftInputs) -> str:
    """The structured answers, as labelled sections for the prompt.

    An unanswered question is carried, not dropped. Dropping it leaves the model
    to decide the point from nothing, and the rules below tell it to finish every
    section -- which is how a blank "charge-sheet filed?" became "No charge-sheet
    has been filed" in one paragraph and a final report dated 31 March 2021 in
    the next.
    """
    lines: list[str] = []
    for section in inputs.sections:
        rendered = [f"- {f.label}: {_field_text(f)}"
                    for f in section.fields if _field_text(f).strip()]
        if rendered:
            lines.append(section.title.upper())
            lines.extend(rendered)
            lines.append("")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------

def _criminal_extras(req: DraftRequest) -> str:
    parts = []
    if req.fir_number:
        parts.append(f"FIR Number: {req.fir_number}")
    if req.fir_date:
        parts.append(f"FIR Date: {req.fir_date}")
    if req.police_station:
        parts.append(f"Police Station: {req.police_station}")
    if req.custody_since:
        parts.append(f"Petitioner in custody since: {req.custody_since}")
    if req.charge_sheet_filed is not None:
        parts.append(f"Charge sheet status: {'filed' if req.charge_sheet_filed else 'NOT yet filed'}")
    return ("\nCRIMINAL MATTER DETAILS:\n" + "\n".join(parts)) if parts else ""


def _civil_extras(req: DraftRequest) -> str:
    parts = []
    if req.suit_number:
        parts.append(f"Suit / Case Number: {req.suit_number}")
    if req.valuation:
        parts.append(f"Suit Valuation / Court Fees: {req.valuation}")
    return ("\nCIVIL MATTER DETAILS:\n" + "\n".join(parts)) if parts else ""


def _contract_extras(req: DraftRequest) -> str:
    parts = []
    if req.contract_date:
        parts.append(f"Contract Date: {req.contract_date}")
    if req.consideration:
        parts.append(f"Consideration / Amount: {req.consideration}")
    return ("\nCONTRACT DETAILS:\n" + "\n".join(parts)) if parts else ""


def _advocate_block(req: DraftRequest) -> str:
    if req.advocate_name:
        enroll = f" (Enrolment No. {req.advocate_enroll})" if req.advocate_enroll else ""
        return f"\nADVOCATE ON RECORD:\n{req.advocate_name}{enroll}"
    return ""


def _evidence_block(evidence: list[dict[str, Any]]) -> str:
    if not evidence:
        return ""
    lines = "\n".join(
        f"[{item.get('evidence_id', idx + 1)}] {item.get('case_title') or item.get('case_uid') or 'Unknown'} "
        f"({item.get('court_name') or 'Unknown court'}, {item.get('judgment_year') or 'Unknown year'}): "
        f"{item.get('text') or item.get('para_text') or ''}"
        for idx, item in enumerate(evidence[:8])
    )
    return ("\nRETRIEVED SUPPORTING MATERIAL (weave in with real citations, explain the principle for each):\n"
            f"{prompt_safety.RULE}\n{prompt_safety.fence(lines, 'evidence')}")


def _regime_block(regime: str) -> str:
    """Tell the model which body of law governs, rather than letting it assume.

    The engine used to assume BNS/BNSS/BSA unconditionally. Format spec §35 is
    clear that a proceeding arising before 1 July 2024 stays under the IPC/CrPC/
    Evidence Act, and that the conversion must never be made silently.
    """
    if regime == statutory.CURRENT:
        return (
            "\nAPPLICABLE LEGAL REGIME: CURRENT.\n"
            "- The offence date supplied is on or after 1 July 2024. Cite BNS / BNSS / BSA "
            "provisions, cross-referencing the erstwhile IPC / CrPC / Evidence Act provision "
            "on first mention.\n"
        )
    if regime == statutory.LEGACY:
        return (
            "\nAPPLICABLE LEGAL REGIME: LEGACY.\n"
            "- The offence date supplied is before 1 July 2024, so this proceeding is governed "
            "by the IPC / CrPC / Indian Evidence Act. Cite those provisions. Do NOT convert them "
            "to BNS / BNSS / BSA.\n"
        )
    return (
        "\nAPPLICABLE LEGAL REGIME: NOT ESTABLISHED.\n"
        "- No offence or FIR date was supplied, so it cannot be determined whether this "
        "proceeding is governed by the current codes or by the IPC / CrPC / Evidence Act. "
        "State the provision you rely on together with the assumption you have made, and flag "
        "that counsel must confirm the applicable regime.\n"
    )


def _bail_law_instruction(req: DraftRequest, template_key: str) -> str:
    """Name the provision this document type is founded on, where it is known.

    Table-driven off `statutory.expected_for()` now, rather than a hardcoded
    branch on `bail_kind` -- which the frontend never sent, so it always read
    "regular" and applied regular-bail rules to every bail document.
    """
    tmpl = TEMPLATES.get(template_key, {})
    if tmpl.get("document_type") != "bail":
        return ""

    expected = statutory.expected_for(template_key, req.court)
    lines = ["\nBAIL-LAW SAFETY RULES:"]
    if expected:
        lines.append(
            f"- On the forum supplied, this application is understood to lie under section "
            f"{expected['section']} {expected['statute']}. Use it only if it fits the supplied "
            f"facts, and say so if it does not."
        )
    else:
        lines.append(
            "- Identify the competent court and the governing provision from the supplied facts "
            "before stating any bail provision."
        )
    lines.append(
        "- Do not make a statutory assertion unless it is supported by the supplied facts or a "
        "verified authority. Every provision you cite is checked after generation and shown to "
        "counsel for confirmation."
    )
    return "\n".join(lines) + "\n"


def _humanise(slug: str) -> str:
    return slug.replace("_", " ")


def _section_plan(tmpl: dict[str, Any]) -> str:
    """Mandatory / conditional / optional / prohibited (format spec §7, §34)."""
    blocks = [
        "MANDATORY STRUCTURE -- generate EXACTLY these sections, in this order:\n"
        + "\n".join(f"  {i + 1}. {s}" for i, s in enumerate(tmpl["sections"]))
    ]
    if tmpl.get("conditional_sections"):
        blocks.append(
            "INCLUDE THESE ONLY IF THE SUPPLIED FACTS SUPPORT THEM (omit silently otherwise):\n"
            + "\n".join(f"  - {s}" for s in tmpl["conditional_sections"])
        )
    if tmpl.get("optional_sections"):
        blocks.append(
            "OPTIONAL, include only if useful:\n"
            + "\n".join(f"  - {s}" for s in tmpl["optional_sections"])
        )
    if tmpl.get("prohibited"):
        blocks.append(
            "MUST NOT APPEAR IN THIS DOCUMENT:\n"
            + "\n".join(f"  - {_humanise(p)}" for p in tmpl["prohibited"])
        )
    return "\n\n".join(blocks)


def build_draft_prompt(
    req: DraftRequest,
    evidence: list[dict[str, Any]],
    template_key: str,
    regime: str = statutory.REGIME_UNKNOWN,
    matter_block: str = "",
) -> str:
    """`matter_block` is what a matter's CaseSpace records, already fenced
    (`casespace/draft_context.apply`). Empty outside a matter, where this
    prompt is exactly what it was before a matter could supply anything."""
    tmpl = TEMPLATES[template_key]
    tone_instr = TONE_INSTRUCTIONS.get(req.tone, TONE_INSTRUCTIONS["formal"])
    language_instr = LANGUAGE_PROMPTS.get(req.language, "")
    jurisdiction_key = (req.jurisdiction or "").lower().replace(" ", "_")
    jurisdiction_rule = JURISDICTION_RULES.get(jurisdiction_key, "")

    citations_block = (
        f"\nCASE CITATIONS TO WEAVE IN (explain principle for each -- do not merely name-drop):\n{req.case_citations}"
        if req.case_citations else ""
    )
    acts_block = (
        f"\nAPPLICABLE LEGISLATION / SECTIONS (introduce fully on first mention; abbreviate thereafter):\n{req.act_sections}"
        if req.act_sections else ""
    )
    jurisdiction_block = f"\nJURISDICTION-SPECIFIC RULES:\n{jurisdiction_rule}" if jurisdiction_rule else ""
    bns_block = BNS_NOTE if template_key in CRIMINAL_TEMPLATE_KEYS else ""
    bail_law_block = _bail_law_instruction(req, template_key)

    # The structured form is richer than the prose blob it used to be flattened
    # into, so it replaces `instructions` when present rather than sitting
    # alongside it and saying everything twice.
    facts = _inputs_block(req.inputs) if req.inputs else ""
    facts = facts or req.instructions

    # The client's own particulars, and the verification clause already built
    # from them. See `particulars.py` for why the clause arrives finished rather
    # than as a rule the model is asked to obey.
    particulars_block = (
        "\n" + particulars.block(req.inputs.client, role=_party_role(tmpl, template_key))
        if req.inputs and req.inputs.client else ""
    )
    open_block = _open_questions_block(req.inputs)
    open_block = f"\n{open_block}\n" if open_block else ""

    return f"""You are Madhav -- the drafting intelligence of Madhav.ai -- modelled on a Senior Advocate with 25+ years of court experience across district courts, High Courts, and the Supreme Court of India.

Your task is to generate a complete, properly structured {tmpl['title']} for an advocate to read, settle and file.

Two different things are called "complete", and only one of them is yours. Every
section must be WRITTEN OUT IN FULL -- that is yours. Every particular must be
SUPPLIED -- that is not, and where the form is silent the placeholder is the
finished answer. A draft carrying visible blanks is done. A draft carrying
plausible particulars nobody gave you is worse than an unfinished one, because
the blank would have been noticed.

================================================
DOCUMENT TYPE: {tmpl['title']}
RELEVANT LAW HINT: {tmpl['act_hint']}
================================================

TONE & STYLE:
{tone_instr}

PARTIES:
- Petitioner / Applicant / Plaintiff / Claimant: {req.party_name or '[TO BE SPECIFIED]'}
- Respondent / Opposite Party / Defendant: {req.opposite_party or '[TO BE SPECIFIED]'}
- Court: {req.court or '[TO BE SPECIFIED]'}
- Jurisdiction / State: {req.jurisdiction or 'India'}
{_advocate_block(req)}{particulars_block}

FACTS AND INSTRUCTIONS (use as the factual core -- expand with legal framing):
{facts}
{open_block}

RELIEF SOUGHT:
{req.relief_sought or '[TO BE SPECIFIED BASED ON THE FACTS ABOVE]'}
{acts_block}
{citations_block}
{_evidence_block(evidence)}{matter_block}
{_criminal_extras(req)}
{_civil_extras(req)}
{_contract_extras(req)}
{jurisdiction_block}
{_regime_block(regime)}
{bns_block}
{bail_law_block}

================================================
{_section_plan(tmpl)}
================================================
{prayer_plan(template_key)}
================================================
NON-NEGOTIABLE COMPLETION AND AUTHORITY RULES:
1. Finish every mandatory section, including the final prayer and verification; never stop at a heading.
2. Use a clear markdown `##` heading for each mandatory section.
3. Do not invent, paraphrase, or name any case authority. Use only authorities supplied above in CASE CITATIONS or RETRIEVED SUPPORTING MATERIAL. If none are supplied, state that verified authorities are to be inserted by counsel.
4. Do not invent statutes, section numbers, procedural facts, FIR details, dates, or evidentiary claims.
5. Do not invent any personal particular. Specifically, never supply {_never_invent()}. Every one of these is sworn to in the verification, so a plausible guess is a false statement on oath. Where the form is silent, write the placeholder.
6. "{NOT_ANSWERED}" beside a question means the lawyer has not answered it. It is NOT a "no" and NOT a "yes". Do not resolve it, do not argue from it in either direction, and do not leave the point out: say in the relevant section that the position is to be confirmed, and write it so a reader cannot mistake it for a fact either way.
7. Start the pleading with the cause title, then `MOST RESPECTFULLY SHOWETH:`. This is a draft for an advocate to settle, and it is not a representation about its fitness for filing.
================================================
{formatting_rules(req.court, tmpl['title'], verification_supplied=bool(particulars_block))}
================================================
BEGIN THE DOCUMENT NOW. START DIRECTLY WITH THE COURT HEADER:
================================================
{language_instr}"""


def _scope_instruction(scope: refine.EditScope) -> str:
    """Tell the model exactly how far it is allowed to reach.

    "Be surgical" is advice; naming the target is a constraint. Everything
    outside it must come back verbatim, which is also what makes the diff
    downstream meaningful -- if the model reflows untouched paragraphs, every
    one of them reads as a change and the summary drowns the real edit.
    """
    if scope.kind == refine.DOCUMENT:
        return (
            "SCOPE: the whole document. The instruction names no particular field, "
            "paragraph or section, so a broad revision is what was asked for."
        )
    where = {
        refine.FIELD: f"the field(s) {', '.join(scope.targets)}",
        refine.PHRASE: f"the text {', '.join(repr(t) for t in scope.targets)}",
        refine.PARAGRAPH: "paragraph " + ", ".join(str(n) for n in scope.paragraph_numbers),
        refine.SECTION: "the section(s) " + ", ".join(scope.sections),
    }[scope.kind]
    return (
        f"SCOPE: {where} — and NOTHING else.\n"
        "Reproduce every other paragraph of the draft EXACTLY as given, character for "
        "character, including its numbering, spacing and wording. Do not improve, "
        "reword, reformat or re-cite anything you were not asked to change."
    )


def build_refine_prompt(previous_content: str, instruction: str, template_title: str | None,
                        scope: refine.EditScope | None = None, *, matter_block: str = "") -> str:
    """The refinement prompt. `matter_block` is the draft's matter's context pack
    (`casespace/draft_context.for_refine`), already fenced; empty for a draft
    outside a matter, whose prompt is exactly what it was."""
    tmpl_hint = f"\nDocument type: {template_title}" if template_title else ""
    scope_block = _scope_instruction(scope) if scope else ""
    if matter_block:
        scope_block = f"{scope_block}\n{matter_block}\n" if scope_block else f"{matter_block}\n"
    return f"""You are Madhav -- an expert Indian legal document refiner.{tmpl_hint}

REFINEMENT INSTRUCTION:
"{instruction}"

{scope_block}

RULES DURING REFINEMENT:
1. Apply the instruction SURGICALLY -- modify only what is asked.
2. Maintain existing paragraph numbering and structure.
3. Preserve all case citations, section numbers, and placeholders.
4. Do NOT add meta-commentary, explanations, or AI disclaimers.
5. Output the COMPLETE revised document -- not just the changed portion.
6. If asked to ADD content, integrate it naturally into the relevant section.
7. If asked to REMOVE content, maintain sequential paragraph numbering.
8. Maintain the same tone, formatting, and language throughout.
9. Do NOT alter the Verification or Signature block unless explicitly asked.
10. Do NOT change any date, name, amount, FIR particular, statutory provision or
    case citation unless the instruction explicitly asks for that change. These
    are checked after generation and any unasked-for change is reported to counsel.
11. The only instruction is the REFINEMENT INSTRUCTION above. {prompt_safety.RULE}

ORIGINAL DRAFT:
{prompt_safety.fence(previous_content, 'draft')}

OUTPUT THE FULLY REFINED DOCUMENT (COMPLETE, IN FINISHED PLEADING FORM -- NO PREAMBLE):"""


# ---------------------------------------------------------------------------
# Post-generation checks -- all of which report, none of which rewrite
# ---------------------------------------------------------------------------

def _has_substantive_section(content: str, label: str) -> bool:
    """Whether a labelled section has real text before the next section heading."""
    match = re.search(rf"(?im)^\s*(?:#+\s*)?(?:\d+[.)]\s*)?{re.escape(label)}[^\n]*\n", content)
    if not match:
        return False
    following = content[match.end():]
    next_heading = re.search(r"(?im)^\s*(?:#+\s*)?(?:\d+[.)]\s+)?[A-Z][A-Z &/-]{4,}\s*$", following)
    body = following[: next_heading.start() if next_heading else len(following)]
    return len(re.sub(r"\s+", "", body)) >= 80


def missing_mandatory_sections(content: str, template_key: str) -> list[str]:
    """Mandatory sections the draft never substantively reaches.

    This used to be `_complete_bail_end_matter()`, which silently APPENDED a
    hardcoded prayer and verification when the local model stopped early. Two
    problems with that: the appended prayer said "enlarge the petitioner on
    regular bail", which is wrong for six of the eight bail documents; and
    writing legal text into a lawyer's draft without telling them is the
    invisible-editor behaviour this pass exists to remove.

    It reports now. A truncated draft is a completeness *finding* (format spec
    §32-A) that the lawyer sees and fixes, not something to paper over.
    """
    tmpl = TEMPLATES.get(template_key)
    if not tmpl or not content:
        return []
    return [s for s in tmpl["sections"] if not _has_substantive_section(content, s)]


def _completeness_findings(content: str, template_key: str) -> list[dict[str, Any]]:
    missing = missing_mandatory_sections(content, template_key)
    if not missing:
        return []
    return [{
        "code": "incomplete_draft",
        "severity": "warning",
        "message": (
            f"{len(missing)} mandatory section(s) are missing or empty: "
            + ", ".join(missing[:6]) + ("…" if len(missing) > 6 else "")
            + ". The draft was not auto-completed — add them before filing."
        ),
        "items": missing,
    }]


# How much of the draft counts as the cause title. Kept short on purpose: a
# pleading legitimately mentions other courts further down (the order appealed
# from, an authority's forum), and matching those would be a false alarm.
_CAUSE_TITLE_CHARS = 400


def _court_findings(content: str, court: str | None) -> list[dict[str, Any]]:
    """Is the draft headed for the forum it was asked to be filed in?

    Found by the live-model spot check, not by reasoning: asked for "Sessions
    Court, Pune", the model produced "IN THE HIGH COURT OF MAHARASHTRA AT PUNE".
    That is `wrong_court_name`, first in the prohibited list of format spec §34,
    and it survives every other check because the document is otherwise
    well-formed — it is simply worthless filed in the wrong forum.

    Compares **forum level**, not words. A first attempt matched any token from
    the court name and passed this very case, because "Pune" appears in both;
    the place was right and the court was wrong, which is the whole problem.

    Reported, never corrected. Rewriting a cause title is the same class of
    invisible edit as rewriting a statutory reference.
    """
    if not court or not content:
        return []
    expected = format_spec.infer_forum(court)
    drafted = format_spec.infer_forum(content[:_CAUSE_TITLE_CHARS])
    # Either being unrecognisable means we cannot tell, which is not a finding.
    if not expected or not drafted or expected == drafted:
        return []
    return [{
        "code": "court_mismatch",
        "severity": "warning",
        "message": (
            f"The draft is headed for a {drafted.replace('_', ' ')}, but it was "
            f"prepared for {court}. Check the cause title before filing — a "
            "pleading headed for the wrong forum cannot be filed. The heading was "
            "left exactly as drafted."
        ),
        "items": [court, drafted],
    }]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    """Analyse a draft. Supply the text, an artifact to read it from, or both."""

    draft: Optional[str] = None
    artifact_uid: Optional[str] = None
    draft_type: Optional[str] = None


def _resolve_or_400(draft_type: str):
    """Resolve a template, refusing a match too weak to draft from.

    The threshold existed before and was never consulted: `generate_draft`
    checked only that *some* key came back, so `bail_interim` quietly became a
    Counter-Claim at 0.48 confidence. A confidently wrong legal document is a
    far worse outcome than a 400 naming the alternatives.
    """
    match = resolve_template(draft_type)
    if not is_acceptable(match):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "unknown_draft_type",
                "message": f"Unknown draft_type '{draft_type}'.",
                "best_guess": match.template_key,
                "confidence": match.confidence,
                "suggestions": get_suggestions(draft_type),
                "available": sorted(TEMPLATES.keys()),
            },
        )
    if match.method not in {"exact", "alias"}:
        log.warning(
            "draft_type %r resolved by %s to %s at %.2f -- the caller and the registry "
            "may have drifted", draft_type, match.method, match.template_key, match.confidence,
        )
    return match


@dataclass
class _GeneratePrep:
    """Everything decided before the model runs."""

    payload: DraftRequest
    template_match: Any
    template_key: str
    tmpl: dict[str, Any]
    regime: str
    evidence: list[dict[str, Any]]
    prompt: str
    #: What the draft's matter supplied (`casespace.draft_context.DraftContext`).
    #: None for a draft that is not in a matter.
    matter: Any = None


def _matter_context(payload: DraftRequest):
    """A draft in a matter starts from what that matter already records.

    This is the one place drafting meets a matter's content, and it does not
    read any of it itself: `casespace/draft_context.py` opens the scope as the
    person the draft is for, fills the request's empty slots, and hands back a
    fenced block. A draft with no matter never reaches it.
    """
    if not payload.matter_uid:
        return payload, None
    from Backend.casespace import draft_context

    return draft_context.apply(payload)


def _prepare_generate(payload: DraftRequest) -> _GeneratePrep:
    """Resolve the template, absorb the form, gather evidence, build the prompt.

    Split out so the blocking and streaming endpoints cannot drift: both run
    exactly this, then exactly `_finalise_generate`, and differ only in how the
    model is called in between.
    """
    template_match = _resolve_or_400(payload.draft_type)
    template_key = template_match.template_key
    payload = _absorb_inputs(payload)
    # Before the regime is resolved: an FIR date the matter records decides
    # which criminal code applies, exactly as one typed into the form does.
    payload, matter = _matter_context(payload)
    regime = statutory.resolve_regime(statutory.parse_date(payload.fir_date))

    evidence: list[dict[str, Any]] = []
    if payload.use_evidence:
        try:
            evidence = build_evidence(payload.instructions, limit=8).get("evidence", [])
        except Exception:
            evidence = []

    if not get_settings().enable_llm:
        raise HTTPException(
            status_code=503,
            detail={"code": "llm_disabled", "message": "Draft generation is disabled."},
        )

    return _GeneratePrep(
        payload=payload,
        template_match=template_match,
        template_key=template_key,
        tmpl=TEMPLATES[template_key],
        regime=regime,
        evidence=evidence,
        prompt=build_draft_prompt(payload, evidence, template_key, regime,
                                  matter_block=matter.block if matter is not None else ""),
        matter=matter,
    )


def _matter_result(prep: _GeneratePrep, artifact: dict[str, Any]) -> dict[str, Any]:
    """For a draft in a matter: what it was given, and anything the lawyer
    typed that the matter does not record, offered back for review. Nothing
    for a draft outside one, whose response is unchanged."""
    if prep.matter is None:
        return {}
    updates: list[dict[str, Any]] = []
    try:
        from Backend.casespace import draft_context

        updates = draft_context.after_generate(artifact, prep.matter)
    except Exception:  # noqa: BLE001 - the draft is saved; an offer that could not be made does not undo it
        log.exception("Could not offer what was said while drafting to the matter")
    return {"matter_context": prep.matter.summary(), "context_updates": updates}


def _said_while_editing(artifact: dict[str, Any], instruction: str) -> dict[str, Any]:
    """A fact stated in an editing instruction ("custody started on 16 March,
    not 14 March") is offered to the draft's matter as a proposal. It changes
    nothing there until a lawyer accepts it. A draft outside a matter adds
    nothing to the response."""
    if not artifact.get("matter_id"):
        return {}
    try:
        from Backend.casespace import draft_context

        return {"context_updates": draft_context.offer(artifact, instruction)}
    except Exception:  # noqa: BLE001 - an edit is never refused because an offer could not be made
        log.exception("Could not offer what was said while editing to the matter")
        return {"context_updates": []}


def _finalise_generate(prep: _GeneratePrep, content: str) -> dict[str, Any]:
    """Check the generated draft, persist it, and build the response.

    Every check here was hard-won — a wrong forum in the cause title, a
    statutory provision that does not match the document type, a draft that
    stops at a heading. There is one copy of them on purpose: a second endpoint
    with its own copy is how a check quietly stops running on one path.

    A prompt's material markers (`llm/prompt_safety.py`) are removed first, in
    case the model copied one into the document.

    `content` is not reassigned anywhere below. Nothing in this pipeline edits a
    draft in place.
    """
    payload, template_key = prep.payload, prep.template_key
    # Canonical HTML at the boundary, so the artifact never receives raw
    # markdown. The model emits `**bold**` and `---`; converted here they become
    # real markup, converted nowhere they arrive in the editor as punctuation.
    content = content_layer.ensure_html(prompt_safety.strip_markers(content))

    facts = _statutory_facts(payload)
    statutory_validation = statutory.validate(
        content, template_key=template_key, regime=prep.regime, forum=payload.court,
        facts=facts,
    )
    findings = [
        *_completeness_findings(content, template_key),
        *_court_findings(content, payload.court),
    ]
    format_resolution = format_spec.resolve_format(
        document_family=prep.tmpl["family"],
        document_type=prep.tmpl["document_type"],
        court_name=payload.court,
        state=payload.jurisdiction,
        law_version="current" if prep.regime != statutory.LEGACY else "legacy",
    )

    notes = ["Draft generated through the live LLM drafting pipeline; legal review remains required."]
    if (statutory_note := statutory.summarise(statutory_validation)):
        notes.append(statutory_note)
    if findings:
        notes.append(findings[0]["message"])
    if format_resolution.confidence == format_spec.LOW:
        notes.append(format_spec.NO_COURT_FORMAT_WARNING)

    # The orchestration commit point (a no-op outside a job): a Stop pressed
    # before this line means no artifact is ever created.
    from Backend.orchestration.runtime import call_on_job

    call_on_job(lambda ctx: ctx.before_commit())
    artifact = create_artifact(
        payload.title,
        content,
        payload.draft_type,
        payload.matter_uid,
        payload.session_uid,
        {
            "evidence": prep.evidence,
            "template_key": template_key,
            "tone": payload.tone,
            "language": payload.language,
            "legal_regime": prep.regime,
            # Kept so a later refine can re-validate against the same forum.
            # Without it, statutory checks after an edit would fall back to
            # "forum unknown" and assert nothing.
            "court": payload.court,
            "statutory_validation": statutory_validation.as_dict(),
            # The answers the check was run against, so a re-check after an edit
            # asks the same questions of the same facts.
            "statutory_facts": facts,
            "format_spec_id": format_resolution.spec.format_spec_id,
            "taxonomy": taxonomy(template_key),
            # Which version of the template, the statutory tables and the
            # drafting rules this draft was generated and checked under.
            "rule_versions": rule_versions(),
        },
        # A draft in a matter remembers which recorded facts and which
        # passages it was given, so it can say later that one has changed.
        {**payload.metadata, "context_used": prep.matter.as_metadata()} if prep.matter is not None
        else payload.metadata,
    )
    return {
        **_matter_result(prep, artifact),
        "artifact": artifact,
        "evidence": prep.evidence,
        "verification_note": " ".join(notes),
        # Retained for response-shape compatibility. Always empty now: nothing
        # in this pipeline repairs a draft in place any more.
        "completion_repairs": [],
        "template_match": {
            "resolved": prep.template_match.template_key,
            "title": prep.template_match.title,
            "confidence": prep.template_match.confidence,
            "method": prep.template_match.method,
        },
        "taxonomy": taxonomy(template_key),
        "legal_regime": prep.regime,
        "statutory_validation": statutory_validation.as_dict(),
        "format_match": format_resolution.as_dict(),
        "validation": {"completeness": findings},
    }


def _http_error(err) -> HTTPException:
    """A classified orchestration error, in the `detail: {code, message}` shape the
    studio's blocking calls already read."""
    headers = {"Retry-After": str(max(1, int(round(err.retry_after_s))))} if err.retry_after_s else None
    data = {k: v for k, v in err.data.items() if k != "http_status"}
    return HTTPException(status_code=int(err.data.get("http_status", err.spec.http_status)), headers=headers,
                         detail={**data, "code": data.get("code", err.code), "message": err.detail})


def _run_blocking(operation: str, payload: dict[str, Any], request: Request | None) -> dict[str, Any]:
    from Backend.orchestration import request_manager as rm
    from Backend.orchestration.contracts import OrchestrationError

    try:
        _, outcome = rm.run(operation, payload, idempotency_key=rm.idempotency_key_from(request))
    except OrchestrationError as err:
        raise _http_error(err) from None
    return outcome.get("result") if outcome.get("result") is not None else outcome


def _stream_job(operation: str, payload: dict[str, Any], request: Request | None):
    """Submit an attached job and answer with a live view of it.

    Closing the response closes the view only: the job runs on and commits, and
    `GET /jobs/{job_id}/events` reattaches. The first `stage` frame carries the
    `job_id`; `POST /jobs/{job_id}/cancel` is the Stop button.
    """
    from Backend.orchestration import request_manager as rm

    handle = rm.submit(operation, payload, idempotency_key=rm.idempotency_key_from(request))
    return rm.sse_response(rm.stream(handle))


@router.post("/generate")
def generate_draft(payload: DraftRequest, request: Request = None):
    """Generate a draft in one shot. The fallback for callers that cannot stream."""
    from Backend.orchestration import request_manager as rm

    if rm.enforced():
        return _run_blocking("drafting.generate", {**payload.model_dump(mode="json"), "transport": "blocking"}, request)
    return _legacy_generate(payload)


def _legacy_generate(payload: DraftRequest):
    """ORCHESTRATION_ENFORCED=false only: the pre-orchestration direct path."""
    prep = _prepare_generate(payload)
    try:
        generated = generate_llm_completion(prep.prompt, style="drafting")
        if not generated or not generated.strip():
            raise RuntimeError("Ollama returned an empty draft")
    except Exception as exc:
        log.exception("Live drafting generation failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "draft_generation_failed",
                "message": "The model could not generate this draft. The existing document was not changed.",
                "reference": error_reference(),
            },
        ) from exc

    return _finalise_generate(prep, generated)


# `llm/adapter._stream_text` reports a mid-stream provider failure by yielding
# this INTO the token stream, so a caller that is already printing sees it. Passed
# through blindly it is typed into the canvas and then saved as a paragraph of a
# legal document, which is how a generation failure would end up filed in court.
_INTERRUPTED_MARKER = "[generation interrupted:"


@router.post("/generate/stream")
def generate_draft_stream(payload: DraftRequest, request: Request = None):
    """The same generation, streamed token by token, as a durable job.

    Why it exists: a draft takes two to four minutes on a local model, and
    `POST /generate` returns nothing until it is finished — so the studio sat
    empty and then filled instantly. Streaming lets the document type itself
    across the whole wait.

    ⚠️ **Tokens are provisional.** The artifact is created exactly once, after the
    full buffer has arrived and been checked. **Stop** (`POST /jobs/{id}/cancel`)
    creates nothing. A dropped connection is not a Stop: the draft is still
    finished and saved, and the studio can resume watching it.
    """
    from Backend.orchestration import request_manager as rm

    if rm.enforced():
        return _stream_job("drafting.generate", payload.model_dump(mode="json"), request)
    return _legacy_generate_stream(payload)


def _legacy_generate_stream(payload: DraftRequest):
    """The same generation, streamed token by token.

    Why it exists: a draft takes two to four minutes on a local model, and
    `POST /generate` returns nothing until it is finished — so the studio sat
    empty and then filled instantly. Streaming lets the document type itself
    across the whole wait.

    ⚠️ **Tokens are provisional.** They accumulate in memory; the artifact is
    created exactly once, after the full buffer has arrived and been checked. A
    cancelled or dropped stream creates **nothing** — no orphan row to clean up.
    """
    prep = _prepare_generate(payload)

    def sse(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    def event_stream() -> Generator[str, None, None]:
        created = False
        try:
            yield sse("stage", {"stage": "preparing"})

            buffer = ""
            streaming = False
            interrupted: str | None = None
            for token in stream_llm_completion(prep.prompt, style="drafting"):
                if _INTERRUPTED_MARKER in token:
                    interrupted = token.strip()
                    break
                if not streaming:
                    streaming = True
                    yield sse("stage", {"stage": "generating"})
                buffer += token
                yield sse("token", {"content": token})

            if interrupted:
                # Report it; never let it reach the document.
                yield sse("error", {
                    "code": "generation_interrupted",
                    "message": f"The model stopped part-way through. Nothing was saved. {interrupted}",
                })
                return

            yield sse("stage", {"stage": "validating"})
            if not buffer.strip():
                yield sse("error", {
                    "code": "empty_draft",
                    "message": "The model returned nothing. No draft was created.",
                })
                return

            yield sse("stage", {"stage": "saving"})
            result = _finalise_generate(prep, buffer)
            created = True
            yield sse("done", result)
        except Exception as exc:  # noqa: BLE001 — the stream must report, not 500
            log.exception("Streaming draft generation failed")
            yield sse("error", {"code": "draft_generation_failed",
                                "message": safe_message(exc, "The draft could not be generated.")})
        finally:
            # Reached on client disconnect too (GeneratorExit). Nothing is
            # written here by design: if the artifact had not been created yet,
            # it never is, and the lawyer is left with no half-saved draft.
            if not created:
                log.info("Draft generation stream ended without creating an artifact")

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        # Proxies that buffer would defeat the point of streaming.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@dataclass
class _RefinePrep:
    """Everything decided before a model is involved."""

    artifact: dict[str, Any]
    previous: str
    template_key: Optional[str]
    template_title: Optional[str]
    scope: refine.EditScope
    deterministic: Optional[refine.DeterministicEdit]
    regime: str
    court: Optional[str]


def _prepare_refine(payload: RefineRequest) -> _RefinePrep:
    artifact = get_artifact(payload.artifact_uid, "edit")
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")
    in_named_matter(artifact, payload.draft_of_matter)

    previous = artifact.get("content") or ""
    if not previous.strip():
        raise HTTPException(status_code=400, detail="Artifact has no content to refine.")
    if not (payload.instruction or "").strip():
        raise HTTPException(status_code=400, detail="An instruction is required.")

    content_json = artifact.get("content_json") or {}
    template_key = content_json.get("template_key")
    return _RefinePrep(
        artifact=artifact,
        previous=previous,
        template_key=template_key,
        template_title=TEMPLATES.get(template_key, {}).get("title") if template_key else None,
        scope=refine.intended_scope(payload.instruction, template_key, previous),
        deterministic=refine.try_deterministic(previous, payload.instruction),
        regime=content_json.get("legal_regime") or statutory.REGIME_UNKNOWN,
        court=content_json.get("court"),
    )


def _commit_refine(prep: _RefinePrep, instruction: str, new_content: str,
                   *, rule: str | None = None) -> dict[str, Any]:
    """Measure the edit, then write it — in that order, and only if it is real.

    This is the function that makes the assistant honest. It returns what
    actually happened, measured from the two documents, and there is no branch
    that reports success without a change to point at. The panel used to answer
    every call with "Done — I've updated the draft", which was true only by
    coincidence.
    """
    uid = prep.artifact["artifact_uid"]
    previous = prep.previous
    # The draft went to the model inside a marked block; a marker line it
    # copied back is not part of the document.
    new_content = content_layer.ensure_html(prompt_safety.strip_markers(new_content))

    # Whitespace-only differences are not an edit. Returning `changed` for a
    # reflow would train the lawyer to ignore the summary.
    if not new_content or refine.normalise(new_content) == refine.normalise(previous):
        return {
            **_said_while_editing(prep.artifact, instruction),
            "status": refine.NO_CHANGE,
            "changes": [],
            "summary": refine.build_summary(refine.NO_CHANGE, [], []),
            "affected_sections": [],
            "version_id": None,
            "drift": None,
            "statutory_validation": None,
            "artifact": prep.artifact,
            "instruction": instruction,
        }

    changes = refine.diff_blocks(previous, new_content)
    sections = refine.affected_sections(changes)
    drift = refine.assess_drift(previous, new_content, instruction, changes, prep.scope)

    # Re-validated after every edit, not only at generation. A refine can
    # introduce a provision that was never checked — that gap was real until now.
    validation = statutory.validate(
        new_content,
        template_key=prep.template_key or "",
        regime=prep.regime,
        forum=prep.court,
        facts=_stored_facts(prep.artifact),
    )

    version_id = new_version_id()
    from Backend.artifacts.service import ArtifactChanged, update_artifact
    from Backend.orchestration.contracts import OrchestrationError
    from Backend.orchestration.runtime import call_on_job

    # The commit point: stale check against the admitted version, then
    # compare-and-set to COMMITTING — a Stop pressed before this wins.
    call_on_job(lambda ctx: ctx.before_commit())
    try:
        updated = update_artifact(
            uid,
            content=new_content,
            origin="refine",
            version_id=version_id,
            metadata={"last_refine": {
                "instruction": instruction,
                "version_id": version_id,
                "rule": rule,
                "scope": prep.scope.kind,
                "changed_paragraphs": len(changes),
            }},
            # Compare-and-set on the text this edit was computed from: an edit the
            # lawyer made while the model ran is never overwritten.
            expected_content=previous,
        )
    except ArtifactChanged:
        raise OrchestrationError(
            "stale_input",
            "The draft was edited while this refinement was running, so it was not applied over the newer text.",
            data={"code": "stale_input"},
        ) from None
    update_artifact_content_json(uid, {"statutory_validation": validation.as_dict()})

    return {
        **_said_while_editing(prep.artifact, instruction),
        "status": refine.CHANGED,
        "changes": [c.as_dict() for c in changes],
        "summary": refine.build_summary(refine.CHANGED, changes, sections, drift, rule),
        "affected_sections": sections,
        # The restore point this edit can be undone to.
        "version_id": version_id,
        "drift": drift.as_dict(),
        "statutory_validation": validation.as_dict(),
        "artifact": updated,
        "instruction": instruction,
    }


@router.post("/refine")
def refine_draft(payload: RefineRequest, request: Request = None):
    """Apply an instruction to a draft and report exactly what changed."""
    from Backend.orchestration import request_manager as rm

    if rm.enforced():
        return _run_blocking("drafting.refine", {**payload.model_dump(mode="json"), "transport": "blocking"}, request)
    return _legacy_refine(payload)


def _matter_draft_needs_job(artifact: dict[str, Any]) -> None:
    """Fail closed on the rollback path (ORCHESTRATION_ENFORCED=false).

    A draft inside a matter is that matter's content, and a matter's content
    reaches a model only inside a job, where the matter's processing setting is
    applied and recorded (`orchestration/operations/drafting._mark_matter_draft`).
    The rollback path has no job, so it does not edit or review such a draft at
    all rather than route it as if it belonged to no matter. A draft outside a
    matter is unaffected.
    """
    if artifact.get("matter_id"):
        raise HTTPException(status_code=503, detail={
            "code": "matter_requires_job",
            "message": "A draft in a matter is edited and reviewed only as a tracked job, so the matter's "
                       "processing rules apply, and that is switched off on this deployment. Nothing was sent.",
        })


def _legacy_refine(payload: RefineRequest):
    """ORCHESTRATION_ENFORCED=false only."""
    prep = _prepare_refine(payload)
    if not prep.deterministic:
        _matter_draft_needs_job(prep.artifact)

    # A recognisable directive is applied verbatim: instant, free, and incapable
    # of drifting, because the substitution is the only thing that can move.
    if prep.deterministic:
        return _commit_refine(prep, payload.instruction, prep.deterministic.content,
                              rule=prep.deterministic.rule)

    if not get_settings().enable_llm:
        raise HTTPException(status_code=503, detail="LLM generation is disabled on this deployment.")

    prompt = build_refine_prompt(prep.previous, payload.instruction, prep.template_title, prep.scope)
    try:
        refined = generate_llm_completion(prompt, style="drafting")
    except Exception as exc:
        log.exception("Refinement generation failed")
        raise HTTPException(status_code=502,
                            detail=safe_message(exc, "The refinement could not be generated."))

    return _commit_refine(prep, payload.instruction, refined or "")


@router.post("/refine/stream")
def refine_draft_stream(payload: RefineRequest, request: Request = None):
    """The same refinement, streamed, as a durable job.

    ⚠️ **Tokens are provisional**: shown as progress, never written to the draft.
    The artifact is touched exactly once, after the full output has arrived and
    been measured, and only if its text is still the text the edit was computed
    from. **Stop** leaves the document untouched; a dropped connection does not
    stop the job. The `done` event carries the same result as `POST /refine`.
    """
    from Backend.orchestration import request_manager as rm

    if rm.enforced():
        return _stream_job("drafting.refine", payload.model_dump(mode="json"), request)
    return _legacy_refine_stream(payload)


def _legacy_refine_stream(payload: RefineRequest):
    """The same refinement, streamed.

    ⚠️ **Tokens are provisional.** They are accumulated in memory and shown to
    the lawyer as progress, never written to the draft. The artifact is touched
    exactly once, after the full output has arrived and been measured — so a
    cancelled or dropped stream leaves the document untouched, with no partial
    revision to clean up.

    The `done` event carries the same authoritative result as `POST /refine`.
    """
    prep = _prepare_refine(payload)
    if not prep.deterministic:
        _matter_draft_needs_job(prep.artifact)
    settings = get_settings()

    def sse(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    def event_stream() -> Generator[str, None, None]:
        committed = False
        try:
            yield sse("stage", {"stage": "connecting"})
            yield sse("stage", {"stage": "reading", "scope": prep.scope.as_dict()})

            if prep.deterministic:
                # Nothing to stream: the edit is a substitution, already computed.
                yield sse("stage", {"stage": "applying"})
                result = _commit_refine(prep, payload.instruction, prep.deterministic.content,
                                        rule=prep.deterministic.rule)
                committed = True
                yield sse("done", result)
                return

            if not settings.enable_llm:
                yield sse("error", {"code": "llm_disabled",
                                    "message": "Draft refinement is disabled on this deployment."})
                return

            yield sse("stage", {"stage": "locating"})
            prompt = build_refine_prompt(prep.previous, payload.instruction,
                                         prep.template_title, prep.scope)
            buffer = ""
            streaming = False
            for token in stream_llm_completion(prompt, style="drafting"):
                if not streaming:
                    streaming = True
                    yield sse("stage", {"stage": "applying"})
                buffer += token
                yield sse("token", {"content": token})

            yield sse("stage", {"stage": "validating"})
            if not buffer.strip():
                yield sse("error", {"code": "empty_refinement",
                                    "message": "The model returned nothing. The draft is unchanged."})
                return

            yield sse("stage", {"stage": "committing"})
            result = _commit_refine(prep, payload.instruction, buffer)
            committed = True
            yield sse("done", result)
        except Exception as exc:  # noqa: BLE001 — the stream must report, not 500
            log.exception("Streaming refinement failed")
            yield sse("error", {"code": "refine_failed",
                                "message": safe_message(exc, "The refinement could not be completed.")})
        finally:
            # Reached on client disconnect too (GeneratorExit). Nothing is
            # written here by design: if the commit had not happened yet, it
            # never happens, and the draft is exactly as the lawyer left it.
            if not committed:
                log.info("Refine stream for %s ended without committing",
                         prep.artifact.get("artifact_uid"))

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        # Proxies that buffer would defeat the point of streaming.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/export-pdf")
def export_pdf(payload: ExportPdfRequest, request: Request = None):
    """Render a draft to PDF — HEAVY work, run as an attached job."""
    from Backend.orchestration import request_manager as rm

    from starlette.background import BackgroundTask

    result = (_run_blocking("drafting.export_pdf", payload.model_dump(mode="json"), request) if rm.enforced()
              else render_pdf(payload))
    if result["status"] == "ok":
        # The rendered PDF is a temporary file: removed once it has been sent.
        return FileResponse(
            path=result["path"],
            filename=result["filename"],
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{result["filename"]}"',
                     "Cache-Control": "no-store"},
            background=BackgroundTask(_remove_file, result["path"]),
        )
    if result["status"] == "fallback":
        return result
    raise HTTPException(status_code=500, detail=result.get("message", "PDF generation failed."))


def _remove_file(path: str) -> None:
    import os

    try:
        os.unlink(path)
    except OSError:
        pass


def authorize_export(payload: dict[str, Any]) -> None:
    """Exporting a saved draft needs `export` on it; exporting text the caller
    sent needs `export` on their own drafting work here (and the
    organization's export policy either way)."""
    from Backend.authz import guard, resources as res

    if payload.get("artifact_uid"):
        guard.require("artifact.export", res.artifact(payload["artifact_uid"]))
    else:
        guard.require_in_context("artifact", "export", feature="drafting")


def render_pdf(payload: ExportPdfRequest) -> dict[str, Any]:
    """Resolve the draft and its format profile, and render. What `drafting.export_pdf` runs."""
    authorize_export(payload.model_dump())
    draft_text = payload.draft
    title = payload.title
    party_name = payload.party_name or ""
    opposite_party = payload.opposite_party or ""
    court = payload.court or ""
    format_resolution = None

    if payload.artifact_uid:
        artifact = get_artifact(payload.artifact_uid, "export")
        if not artifact:
            raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")
        draft_text = artifact.get("content") or draft_text
        title = artifact.get("title") or title
        # Render with the profile the draft was generated against, so a document
        # exported later looks like the document that was reviewed.
        content_json = artifact.get("content_json") or {}
        spec = format_spec.PROFILES.get(content_json.get("format_spec_id") or "")
        if spec:
            format_resolution = spec

    if not draft_text or not draft_text.strip():
        raise HTTPException(status_code=400, detail="No draft text available to export (provide 'draft' or a valid 'artifact_uid').")

    result = export_draft_pdf(
        title=title, draft_text=draft_text, party_name=party_name,
        opposite_party=opposite_party, court=court, spec=format_resolution,
    )
    return {**result, "path": str(result["path"]) if result.get("path") else result.get("path")}


@router.post("/analyze")
def analyze(payload: AnalyzeRequest):
    """
    Review the current draft and return the Drafting Studio's insight cards.

    Rules-based and model-free, so the panel works before any LLM is installed.
    Statutory findings are folded in here too, so re-opening an existing draft
    surfaces the same suggestions the generation response carried -- they are
    suggestions until the lawyer applies one, and they should not expire.
    """
    draft = payload.draft
    draft_type = payload.draft_type
    regime = statutory.REGIME_UNKNOWN
    court = None

    if payload.artifact_uid:
        artifact = get_artifact(payload.artifact_uid)
        if not artifact:
            raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")
        content_json = artifact.get("content_json") or {}
        draft = draft or artifact.get("content") or ""
        draft_type = draft_type or content_json.get("template_key") or artifact.get("artifact_type")
        regime = content_json.get("legal_regime") or regime

    insights = analyze_draft(draft or "", draft_type, verify_authorities=True)

    if draft and draft_type:
        match = resolve_template(draft_type)
        if is_acceptable(match):
            validation = statutory.validate(
                draft, template_key=match.template_key, regime=regime, forum=court,
                facts=_stored_facts(artifact if payload.artifact_uid else None),
            )
            insights = [*validation.as_insights(), *insights]

    # A previously completed AI review, if one is on record. Served from here so
    # reopening a draft does not throw away a review that already ran -- and
    # marked stale when the document has moved on, because its findings quote
    # sentences the lawyer may already have changed.
    stored = review.stale_marker(
        (artifact.get("content_json") or {}).get("ai_review") if payload.artifact_uid else None,
        content_layer.content_version(draft or ""),
    )
    return {
        "insights": insights,
        "brief": (stored or {}).get("brief") or "",
        "ai_review": {
            "status": (stored or {}).get("status", "not_run"),
            "stale": bool((stored or {}).get("stale")),
        },
        "ai_insights": (stored or {}).get("findings", []),
    }


@router.post("/statutory/{artifact_uid}/decision")
def record_statutory_decision(artifact_uid: str, payload: StatutoryDecisionRequest):
    """Record that a lawyer accepted or rejected a suggested correction.

    The audit trail the statutory brief asks for (points 7 and 9): the original
    reference is retained either way, so "why does this document say what it
    says" stays answerable. Applying the text itself happens in the editor,
    under the lawyer's hand -- this endpoint only witnesses the decision.
    """
    artifact = get_artifact(artifact_uid, "edit")
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact '{artifact_uid}' not found.")

    content_json = artifact.get("content_json") or {}
    audit = content_json.get("statutory_validation")
    if not audit:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact '{artifact_uid}' carries no statutory validation record.",
        )

    updated_audit = statutory.record_decision(audit, payload.original, payload.decision)
    updated = update_artifact_content_json(artifact_uid, {"statutory_validation": updated_audit})
    return {
        "artifact_uid": artifact_uid,
        "statutory_validation": (updated or {}).get("content_json", {}).get("statutory_validation", updated_audit),
    }


class ReviewRequest(BaseModel):
    artifact_uid: str
    #: As on `RefineRequest`: set by the matter's own route, checked in the job too.
    draft_of_matter: Optional[str] = None


@router.post("/review/stream")
def review_draft_stream(payload: ReviewRequest, request: Request = None):
    """Stream an LLM review of a saved draft, as a durable job at background (P1) priority.

    Deliberately its own endpoint, opened by the client AFTER the draft is
    saved -- never chained onto generation. Findings are emitted as they parse,
    persisted when the review completes, and keyed to the text they reviewed.
    """
    from Backend.orchestration import request_manager as rm

    if rm.enforced():
        return _stream_job("drafting.review", payload.model_dump(mode="json"), request)
    return _legacy_review_stream(payload)


def _legacy_review_stream(payload: ReviewRequest):
    """Stream an LLM review of a saved draft.

    Deliberately its own endpoint, opened by the client AFTER the draft is
    saved -- never chained onto generation. A review is a second model run of a
    minute or two, and making the lawyer wait for it before seeing their
    document would undo the streaming work entirely. Deterministic findings are
    already on screen from `/analyze` by the time this starts.

    Findings are emitted as they parse, persisted when the review completes, and
    keyed to the text they reviewed.
    """
    artifact = get_artifact(payload.artifact_uid, ("review", "suggest"))
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")
    _matter_draft_needs_job(artifact)

    draft = artifact.get("content") or ""
    # Checked on the TEXT, not the markup: `<p></p>` is a non-empty string and a
    # completely empty document, and reviewing one would spend a model run to
    # say nothing about nothing.
    if not content_layer.to_plain_text(draft).strip():
        raise HTTPException(status_code=400, detail="Artifact has no content to review.")

    content_json = artifact.get("content_json") or {}
    template_key = content_json.get("template_key") or artifact.get("artifact_type")
    version = content_layer.content_version(draft)
    match = resolve_template(template_key) if template_key else None
    resolved_key = match.template_key if (match and is_acceptable(match)) else None

    def sse(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    def event_stream() -> Generator[str, None, None]:
        saved = False
        try:
            yield sse("stage", {"stage": "reading", "version": version})
            if not get_settings().enable_llm:
                yield sse("error", {
                    "code": "llm_disabled",
                    "message": "AI review is unavailable — no model is configured. "
                               "The deterministic checks above are unaffected.",
                })
                return

            rule_findings = analyze_draft(draft, resolved_key, verify_authorities=True)
            prompt = review.build_review_prompt(
                content_layer.to_plain_text(draft),
                TEMPLATES.get(resolved_key or "", {}),
                review.rule_fingerprints(rule_findings),
            )

            yield sse("stage", {"stage": "reviewing"})
            result = review.ReviewResult()
            index = 0
            for kind, payload_item in review.review_stream(
                draft, resolved_key, rule_findings,
                # P1: the lawyer started this, but is not waiting on it — their
                # document is already on screen and editable. So their next
                # generate or refine (P0) goes first if both want the model.
                stream_llm_completion(prompt, style="brief", priority=P1),
            ):
                if kind == review.BRIEF:
                    result.brief = payload_item
                    yield sse("brief", {"text": payload_item})
                else:
                    result.findings.append(payload_item)
                    yield sse("finding", payload_item.as_insight(index))
                    index += 1

            # Persisted only once the review has actually finished, and stamped
            # with the version it read -- a cancelled review records nothing.
            stored = result.as_dict(version)
            update_artifact_content_json(payload.artifact_uid, {"ai_review": stored}, ("review", "suggest"))
            saved = True
            yield sse("done", {"status": "complete", "version": version,
                               "brief": result.brief, "count": len(result.findings)})
        except Exception as exc:  # noqa: BLE001 — the stream reports, never 500s
            log.exception("Draft review failed")
            yield sse("error", {"code": "review_failed",
                                "message": safe_message(exc, "The review could not be completed.")})
        finally:
            if not saved:
                log.info("Review stream for %s ended without persisting", payload.artifact_uid)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/templates")
def list_templates():
    """Every template, for a picker or a drift check.

    `title` / `act_hint` / `sections` are unchanged, so existing consumers keep
    working; the taxonomy and section classes are additive.
    """
    return {
        key: {
            "title": tmpl["title"],
            "act_hint": tmpl["act_hint"],
            "sections": tmpl["sections"],
            "conditional_sections": tmpl["conditional_sections"],
            "optional_sections": tmpl["optional_sections"],
            "annexures": tmpl["annexures"],
            "family": tmpl["family"],
            "document_class": tmpl["document_class"],
            "document_type": tmpl["document_type"],
            "variant": tmpl["variant"],
        }
        for key, tmpl in TEMPLATES.items()
    }


@router.get("/vocabulary")
def drafting_vocabulary():
    """The closed value sets the form collects for the two resolvers.

    ⚠️ These are **values**, not labels. The frontend writes the wording and the
    backend owns the keys, which is this product's existing rule for languages,
    tones and jurisdictions -- and the reason it exists is that an unknown value
    is silently dropped from `facts`, so a drifted key does not 422, it just
    stops the statutory check having an answer. Served so
    `contract-check.mjs` can fail on drift instead of a lawyer finding it.

    ⛔ Not the statutory tables. A section number, a forum mapping and a State's
    rent-control Act stay in `provisions.py`, `notices.py` and `tenancy.py` and
    are never copied into the frontend.
    """
    from Backend.drafting import notices as _notices
    from Backend.drafting import tenancy as _tenancy

    return {
        "notice_categories": [
            _notices.STATUTORY_DEMAND, _notices.STATUTORY_PRE_LITIGATION,
            _notices.CONTRACTUAL, _notices.TERMINATION, _notices.PAYMENT_DEMAND,
            _notices.CIVIL_RIGHTS_ASSERTION, _notices.REPLY, _notices.OTHER_NOTICE,
        ],
        "notice_statutes": sorted({s for s, _ in _notices.NOTICE_PROVISIONS}),
        "property_classes": [
            _tenancy.RESIDENTIAL, _tenancy.COMMERCIAL, _tenancy.INDUSTRIAL,
            _tenancy.OTHER_PREMISES,
        ],
        "eviction_grounds": [
            _tenancy.BONA_FIDE_REQUIREMENT, _tenancy.NON_PAYMENT, _tenancy.SUBLETTING,
            _tenancy.CHANGE_OF_USE, _tenancy.STRUCTURAL_ALTERATION,
            _tenancy.TENANCY_DETERMINED, _tenancy.DEMOLITION, _tenancy.OTHER_GROUND,
        ],
        # The States a rent-control Act is held for. ⛔ A State absent from this
        # list has one; this product does not hold it. The form must not present
        # the list as the States where an eviction petition can be drafted.
        "rent_control_states": sorted(_tenancy.RENT_REGIMES),
        # How a jurisdiction key becomes a State, and the two keys that are not a
        # State at all. Served so the two halves can be checked for agreeing
        # about what `jurisdiction` MEANS, not merely about its spelling.
        "jurisdiction_states": dict(_tenancy.JURISDICTION_TO_STATE),
        "jurisdictions_without_a_state": sorted(_tenancy.NOT_A_STATE),
    }


@router.get("/templates/{template_key}")
def get_template_detail(template_key: str):
    match = resolve_template(template_key)
    if not is_acceptable(match):
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"No template match for '{template_key}'.",
                "suggestions": get_suggestions(template_key),
            },
        )
    tmpl = TEMPLATES[match.template_key]
    return {
        "key": match.template_key,
        "resolution": {"confidence": match.confidence, "method": match.method},
        **tmpl,
    }


# Rough High Court -> jurisdiction-rule-key mapping, used only to pre-fill the
# `jurisdiction` field from a resolved case's court_name. Not exhaustive --
# falls back to no jurisdiction hint if the court isn't in this map, which is
# safe (the drafting prompt treats an empty jurisdiction rule as optional).
_COURT_TO_JURISDICTION = {
    "bombay": "maharashtra", "delhi": "delhi", "karnataka": "karnataka",
    "madras": "tamil_nadu", "allahabad": "uttar_pradesh", "calcutta": "west_bengal",
    "rajasthan": "rajasthan", "gujarat": "gujarat", "madhya pradesh": "madhya_pradesh",
    "andhra pradesh": "andhra_pradesh", "telangana": "telangana", "kerala": "kerala",
    "punjab": "punjab_haryana", "haryana": "punjab_haryana", "supreme court": "supreme_court",
}


def _jurisdiction_from_court(court_name: str | None) -> str | None:
    if not court_name:
        return None
    lowered = court_name.lower()
    for needle, key in _COURT_TO_JURISDICTION.items():
        if needle in lowered:
            return key
    return None


@router.get("/prefill/{identifier}")
def get_draft_prefill(identifier: str):
    """Pre-fill drafting form fields from a resolved case (by case_uid, citation, or fuzzy title)."""
    case = resolve_case_identity(identifier)
    if not case:
        raise HTTPException(status_code=404, detail=f"No case found for '{identifier}'.")

    acts = case.get("acts")
    acts_str = ", ".join(acts) if isinstance(acts, list) else (acts or "")
    sections = case.get("sections")
    sections_str = ", ".join(sections) if isinstance(sections, list) else (sections or "")
    act_sections = ", ".join(filter(None, [acts_str, sections_str]))

    return {
        "party_name": case.get("petitioner") or "",
        "opposite_party": case.get("respondent") or "",
        "court": case.get("court_name") or "",
        "jurisdiction": _jurisdiction_from_court(case.get("court_name")) or "",
        "act_sections": act_sections,
        "case_citations": case.get("primary_citation") or case.get("neutral_citation") or "",
        "facts_hint": (case.get("summary") or case.get("case_title") or "")[:600],
        "resolution_method": case.get("resolution_method"),
    }
