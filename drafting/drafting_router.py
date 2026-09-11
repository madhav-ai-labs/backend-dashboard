from __future__ import annotations

import logging
import re
from typing import Any, Literal, Optional, Union
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from Backend.artifacts.service import create_artifact, get_artifact, update_artifact_content_json
from Backend.config import get_settings
from Backend.llm.adapter import generate_llm_completion
from Backend.drafting import format_spec, statutory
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
    taxonomy,
)
from Backend.drafting.pdf_export import export_draft_pdf
from Backend.rag.evidence_builder import build_evidence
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
    """One answered field. Mirrors `DraftInputField` in lib/drafting-data.ts."""

    id: str
    label: str
    value: Union[str, list[str], bool] = ""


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


def _flatten_inputs(inputs: DraftInputs) -> dict[str, Union[str, list[str], bool]]:
    flat: dict[str, Union[str, list[str], bool]] = {}
    for section in inputs.sections:
        for field_ in section.fields:
            flat[field_.id] = field_.value
    for field_ in inputs.advocate or []:
        flat[field_.id] = field_.value
    return flat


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


def _inputs_block(inputs: DraftInputs) -> str:
    """The structured answers, as labelled sections for the prompt."""
    lines: list[str] = []
    for section in inputs.sections:
        rendered = [f"- {f.label}: {_value_text(f.value)}"
                    for f in section.fields if _value_text(f.value).strip()]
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
    return f"\nRETRIEVED SUPPORTING MATERIAL (weave in with real citations, explain the principle for each):\n{lines}"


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
) -> str:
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

    return f"""You are Madhav -- the drafting intelligence of Madhav.ai -- modelled on a Senior Advocate with 25+ years of court experience across district courts, High Courts, and the Supreme Court of India.

Your task is to generate a COMPLETE, COURT-READY {tmpl['title']} that could be filed as-is (after filling placeholders).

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
{_advocate_block(req)}

FACTS AND INSTRUCTIONS (use as the factual core -- expand with legal framing):
{facts}

RELIEF SOUGHT:
{req.relief_sought or '[TO BE SPECIFIED BASED ON THE FACTS ABOVE]'}
{acts_block}
{citations_block}
{_evidence_block(evidence)}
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
NON-NEGOTIABLE COMPLETION AND AUTHORITY RULES:
1. Finish every mandatory section, including the final prayer and verification; never stop at a heading.
2. Use a clear markdown `##` heading for each mandatory section.
3. Do not invent, paraphrase, or name any case authority. Use only authorities supplied above in CASE CITATIONS or RETRIEVED SUPPORTING MATERIAL. If none are supplied, state that verified authorities are to be inserted by counsel.
4. Do not invent statutes, section numbers, procedural facts, FIR details, dates, or evidentiary claims.
5. Start the pleading with the cause title, then `MOST RESPECTFULLY SHOWETH:`. This is a lawyer-reviewed draft, not a representation that the document is ready to file.
================================================
{formatting_rules(req.court, tmpl['title'])}
================================================
BEGIN THE DOCUMENT NOW. START DIRECTLY WITH THE COURT HEADER:
================================================
{language_instr}"""


def build_refine_prompt(previous_content: str, instruction: str, template_title: str | None) -> str:
    tmpl_hint = f"\nDocument type: {template_title}" if template_title else ""
    return f"""You are Madhav -- an expert Indian legal document refiner.{tmpl_hint}

REFINEMENT INSTRUCTION:
"{instruction}"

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

ORIGINAL DRAFT:
{previous_content}

OUTPUT THE FULLY REFINED DOCUMENT (COMPLETE AND COURT-READY -- NO PREAMBLE):"""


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


@router.post("/generate")
def generate_draft(payload: DraftRequest):
    template_match = _resolve_or_400(payload.draft_type)
    template_key = template_match.template_key
    tmpl = TEMPLATES[template_key]

    payload = _absorb_inputs(payload)
    regime = statutory.resolve_regime(statutory.parse_date(payload.fir_date))

    evidence: list[dict[str, Any]] = []
    if payload.use_evidence:
        try:
            evidence = build_evidence(payload.instructions, limit=8).get("evidence", [])
        except Exception:
            evidence = []

    settings = get_settings()
    if not settings.enable_llm:
        raise HTTPException(status_code=503, detail={"code": "llm_disabled", "message": "Draft generation is disabled."})

    try:
        prompt = build_draft_prompt(payload, evidence, template_key, regime)
        generated = generate_llm_completion(prompt, style="drafting")
        if not generated or not generated.strip():
            raise RuntimeError("Ollama returned an empty draft")
        content = generated.strip()
    except Exception as exc:
        log.exception("Live drafting generation failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "draft_generation_failed",
                "message": "Ollama could not generate this draft. The existing document was not changed.",
                "reason": str(exc),
            },
        ) from exc

    # ── Checks. `content` is not reassigned past this point, by design. ──
    statutory_validation = statutory.validate(
        content, template_key=template_key, regime=regime, forum=payload.court
    )
    findings = [
        *_completeness_findings(content, template_key),
        *_court_findings(content, payload.court),
    ]
    format_resolution = format_spec.resolve_format(
        document_family=tmpl["family"],
        document_type=tmpl["document_type"],
        court_name=payload.court,
        state=payload.jurisdiction,
        law_version="current" if regime != statutory.LEGACY else "legacy",
    )

    notes = ["Draft generated through the live LLM drafting pipeline; legal review remains required."]
    if (statutory_note := statutory.summarise(statutory_validation)):
        notes.append(statutory_note)
    if findings:
        notes.append(findings[0]["message"])
    if format_resolution.confidence == format_spec.LOW:
        notes.append(format_spec.NO_COURT_FORMAT_WARNING)

    artifact = create_artifact(
        payload.title,
        content,
        payload.draft_type,
        payload.matter_uid,
        payload.session_uid,
        {
            "evidence": evidence,
            "template_key": template_key,
            "tone": payload.tone,
            "language": payload.language,
            "legal_regime": regime,
            "statutory_validation": statutory_validation.as_dict(),
            "format_spec_id": format_resolution.spec.format_spec_id,
            "taxonomy": taxonomy(template_key),
        },
        payload.metadata,
    )
    return {
        "artifact": artifact,
        "evidence": evidence,
        "verification_note": " ".join(notes),
        # Retained for response-shape compatibility. Always empty now: nothing
        # in this pipeline repairs a draft in place any more.
        "completion_repairs": [],
        "template_match": {
            "resolved": template_match.template_key,
            "title": template_match.title,
            "confidence": template_match.confidence,
            "method": template_match.method,
        },
        "taxonomy": taxonomy(template_key),
        "legal_regime": regime,
        "statutory_validation": statutory_validation.as_dict(),
        "format_match": format_resolution.as_dict(),
        "validation": {"completeness": findings},
    }


@router.post("/refine")
def refine_draft(payload: RefineRequest):
    artifact = get_artifact(payload.artifact_uid)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")

    previous_content = artifact.get("content") or ""
    if not previous_content.strip():
        raise HTTPException(status_code=400, detail="Artifact has no content to refine.")

    template_key = (artifact.get("content_json") or {}).get("template_key")
    template_title = TEMPLATES.get(template_key, {}).get("title") if template_key else None

    settings = get_settings()
    if not settings.enable_llm:
        raise HTTPException(status_code=503, detail="LLM generation is disabled on this deployment.")

    prompt = build_refine_prompt(previous_content, payload.instruction, template_title)
    try:
        refined = generate_llm_completion(prompt, style="drafting")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Refinement generation failed: {exc}")

    if not refined or not refined.strip():
        raise HTTPException(status_code=502, detail="Refinement produced no content.")

    from Backend.artifacts.service import update_artifact
    updated = update_artifact(payload.artifact_uid, content=refined.strip())
    return {"artifact": updated, "instruction": payload.instruction}


@router.post("/export-pdf")
def export_pdf(payload: ExportPdfRequest):
    draft_text = payload.draft
    title = payload.title
    party_name = payload.party_name or ""
    opposite_party = payload.opposite_party or ""
    court = payload.court or ""
    format_resolution = None

    if payload.artifact_uid:
        artifact = get_artifact(payload.artifact_uid)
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

    if result["status"] == "ok":
        return FileResponse(
            path=result["path"],
            filename=result["filename"],
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{result["filename"]}"'},
        )
    if result["status"] == "fallback":
        return result
    raise HTTPException(status_code=500, detail=result.get("message", "PDF generation failed."))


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

    insights = analyze_draft(draft or "", draft_type)

    if draft and draft_type:
        match = resolve_template(draft_type)
        if is_acceptable(match):
            validation = statutory.validate(
                draft, template_key=match.template_key, regime=regime, forum=court
            )
            insights = [*validation.as_insights(), *insights]

    return {"insights": insights}


@router.post("/statutory/{artifact_uid}/decision")
def record_statutory_decision(artifact_uid: str, payload: StatutoryDecisionRequest):
    """Record that a lawyer accepted or rejected a suggested correction.

    The audit trail the statutory brief asks for (points 7 and 9): the original
    reference is retained either way, so "why does this document say what it
    says" stays answerable. Applying the text itself happens in the editor,
    under the lawyer's hand -- this endpoint only witnesses the decision.
    """
    artifact = get_artifact(artifact_uid)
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
