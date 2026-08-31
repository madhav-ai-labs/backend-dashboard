from __future__ import annotations

import logging
import re
from typing import Any, Literal, Optional
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from Backend.artifacts.service import create_artifact, get_artifact
from Backend.config import get_settings
from Backend.llm.adapter import generate_llm_completion
from Backend.drafting.analyzer import analyze_draft
from Backend.drafting.template_matcher import resolve_template
from Backend.drafting.templates_registry import (
    BNS_NOTE,
    CRIMINAL_TEMPLATE_KEYS,
    FORMATTING_RULES,
    JURISDICTION_RULES,
    LANGUAGE_PROMPTS,
    TEMPLATES,
    TONE_INSTRUCTIONS,
)
from Backend.drafting.pdf_export import export_draft_pdf
from Backend.rag.evidence_builder import build_evidence
from Backend.services.case_identity_resolver import resolve_case_identity

router = APIRouter(prefix="/drafting", tags=["Drafting"])
log = logging.getLogger("madhav.drafting")

"""
Full production drafting engine for Backend-main.

Real gaps closed vs the original Backend-main drafting module (which had a
stub template_matcher and a single /generate endpoint with a thin prompt):

1. 20-type template registry with real section lists + act hints (ported from
   Backend-mvp's TEMPLATES dict — see templates_registry.py).
2. Tone (formal / aggressive / concise / consumer_friendly) and multilingual
   output (English/Hindi/Marathi/Tamil/Telugu/Bengali), validated at the
   request level, not just accepted as free text.
3. Jurisdiction-specific formatting rules for all major High Courts + Supreme
   Court.
4. BNS/BNSS/BSA (post-1 July 2024 criminal code) awareness for criminal
   template types.
5. `/drafting/refine` — targeted rewrite of an existing artifact, instead of
   forcing a full regeneration for small changes.
6. `/drafting/export-pdf` — court-formatted PDF export (soft-fails to a clear
   message if weasyprint isn't installed on the deployment, rather than 500).
7. `/drafting/prefill/{identifier}` — pulls real case metadata via
   Backend-main's own `resolve_case_identity()` (case_uid, citation, or
   alias/fuzzy title — all already built into Backend-main) instead of
   MVP's raw exact-case_id-only SQL lookup.
8. `/drafting/templates` and `/drafting/templates/{key}` — template discovery
   endpoints for the frontend to build a picker from, instead of the type
   list being invisible to the client.

All generation still goes through Backend-main's own LLM adapter
(generate_llm_completion — tuned options, capped output length, optional
fallback provider) and Backend-main's own artifact persistence
(create_artifact / get_artifact) — none of MVP's Ollama/Groq-specific HTTP
code or its separate router prefix (/api/draft/...) is reused.
"""


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

_VALID_TONES = {"formal", "persuasive", "aggressive", "concise", "consumer_friendly"}
_VALID_LANGUAGES = {"english", "hindi", "kannada", "marathi", "tamil", "telugu", "bengali"}


class DraftRequest(BaseModel):
    draft_type: str = "research_memo"
    title: str
    instructions: str
    matter_uid: Optional[str] = None
    session_uid: Optional[str] = None
    use_evidence: bool = True
    bail_kind: Literal["regular", "anticipatory"] = "regular"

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


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------

def _criminal_extras(req: DraftRequest) -> str:
    parts = []
    if req.fir_number:
        parts.append(f"FIR Number: {req.fir_number}")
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


def _bail_law_instruction(req: DraftRequest, template_key: str) -> str:
    """Keep the model away from obsolete or unrelated BNSS bail provisions."""
    if template_key != "bail_application":
        return ""
    if req.bail_kind == "anticipatory":
        return (
            "\nBAIL-LAW SAFETY RULES:\n"
            "- This is an anticipatory-bail application. Use section 482 BNSS 2023 (formerly section 438 CrPC) only.\n"
            "- Do not describe it as a regular-bail application.\n"
        )
    court = (req.court or "").lower()
    if "high court" in court or "session" in court:
        forum_rule = "For this High Court / Court of Session application, use section 483 BNSS 2023 only if it fits the supplied facts."
    else:
        forum_rule = "Identify the competent court from the supplied facts before stating the bail provision; section 480 BNSS is the non-bailable-offence provision before a Magistrate."
    return (
        "\nBAIL-LAW SAFETY RULES:\n"
        f"- {forum_rule}\n"
        "- Never describe BNSS sections 436 or 437 as bail provisions.\n"
        "- Never use section 482 BNSS for this regular-bail application.\n"
        "- Do not make a statutory assertion unless it is supported by supplied facts or a verified authority.\n"
    )


def _sanitize_regular_bail_content(content: str, req: DraftRequest) -> tuple[str, list[str]]:
    """Apply non-negotiable legal and citation safeguards after generation."""
    if req.bail_kind != "regular":
        return content, []

    court = (req.court or "").lower()
    provision = "section 483 BNSS 2023 (formerly section 439 CrPC)" if (
        "high court" in court or "session" in court
    ) else "section 480 BNSS 2023 (formerly section 437 CrPC)"
    repairs: list[str] = []
    cleaned = re.sub(
        r"(?i)section\s+482\s+BNSS(?:\s*2023)?\s*\[?\s*erstwhile\s+section\s+437\s+CrPC\s*\]?",
        provision,
        content,
    )
    cleaned = re.sub(r"(?i)section\s+482\s+BNSS(?:\s*2023)?", provision, cleaned)
    cleaned = re.sub(r"(?i)section\s+436\s+BNSS(?:\s*2023)?(?:\s*\[?\s*or\s+CrPC\s*\]?)?", provision, cleaned)
    cleaned = re.sub(r"(?i)section\s+480\s+BNSS\s*\[?\s*erstwhile\s+section\s+420\s+CrPC\s*\]?", "section 480 BNSS 2023 (formerly section 437 CrPC)", cleaned)
    if cleaned != content:
        repairs.append("corrected bail-provision mapping")

    # A made-up precedent is not an acceptable fallback. Remove model-created
    # placeholder authorities and retain a clear instruction for counsel.
    placeholder_lines = [line for line in cleaned.splitlines() if re.search(r"\[Case Name\]|\[\(Year\)\]", line, re.I)]
    if placeholder_lines:
        cleaned = "\n".join(line for line in cleaned.splitlines() if line not in placeholder_lines)
        cleaned += "\n\n## AUTHORITIES\nNo verified authority was supplied for this draft. Counsel must insert only checked authorities before use."
        repairs.append("removed unverified precedent placeholders")
    return cleaned, repairs


def _has_substantive_section(content: str, label: str) -> bool:
    """Return whether a labelled section has text before the next section heading."""
    match = re.search(rf"(?im)^\s*(?:#+\s*)?(?:\d+[.)]\s*)?{re.escape(label)}[^\n]*\n", content)
    if not match:
        return False
    following = content[match.end():]
    next_heading = re.search(r"(?im)^\s*(?:#+\s*)?(?:\d+[.)]\s+)?[A-Z][A-Z &/-]{4,}\s*$", following)
    body = following[: next_heading.start() if next_heading else len(following)]
    return len(re.sub(r"\s+", "", body)) >= 80


def _complete_bail_end_matter(content: str) -> tuple[str, list[str]]:
    """Add only missing filing end matter when local generation is truncated.

    This is intentionally deterministic: the model cannot be allowed to return
    a document that ends at a heading without its prayer and verification.
    """
    required = [
        (
            "CONDITIONS OFFERED",
            """## CONDITIONS OFFERED BY THE PETITIONER

The petitioner undertakes to cooperate with the investigation and trial, to appear before the investigating officer or the Court whenever required, not to contact or influence any prosecution witness, not to tamper with evidence, and not to leave India without prior permission of this Hon'ble Court. The petitioner further undertakes to comply with any additional condition that this Hon'ble Court may impose.""",
        ),
        (
            "PRAYER",
            """## PRAYER

In the circumstances stated above, it is most respectfully prayed that this Hon'ble Court may be pleased to enlarge the petitioner on regular bail in the above matter, on such terms and conditions as this Hon'ble Court considers fit and proper in the interests of justice.

Any other or further order that this Hon'ble Court considers just and proper may also be passed.""",
        ),
        (
            "VERIFICATION",
            """## VERIFICATION

I, the petitioner above named, do hereby verify that the statements made in this application are true and correct to my knowledge and belief, based on the records available to me, and that nothing material has been concealed.

Place: [PLACE]

Date: [DATE]

Petitioner

Through Counsel

[ADVOCATE NAME AND ENROLMENT NUMBER]""",
        ),
    ]
    appended: list[str] = []
    completed = content.rstrip()
    for label, section in required:
        if not _has_substantive_section(completed, label):
            completed += f"\n\n{section}"
            appended.append(label.lower())
    return completed, appended


def build_draft_prompt(req: DraftRequest, evidence: list[dict[str, Any]], template_key: str) -> str:
    tmpl = TEMPLATES[template_key]
    tone_instr = TONE_INSTRUCTIONS.get(req.tone, TONE_INSTRUCTIONS["formal"])
    sections_list = "\n".join(f"  {i + 1}. {s}" for i, s in enumerate(tmpl["sections"]))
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
{req.instructions}

RELIEF SOUGHT:
{req.relief_sought or '[TO BE SPECIFIED BASED ON THE FACTS ABOVE]'}
{acts_block}
{citations_block}
{_evidence_block(evidence)}
{_criminal_extras(req)}
{_civil_extras(req)}
{_contract_extras(req)}
{jurisdiction_block}
{bns_block}
{bail_law_block}

================================================
MANDATORY STRUCTURE -- generate EXACTLY these sections in this order:
{sections_list}
================================================
NON-NEGOTIABLE COMPLETION AND AUTHORITY RULES:
1. Finish every mandatory section, including the final prayer and verification; never stop at a heading.
2. Use a clear markdown `##` heading for each mandatory section.
3. Do not invent, paraphrase, or name any case authority. Use only authorities supplied above in CASE CITATIONS or RETRIEVED SUPPORTING MATERIAL. If none are supplied, state that verified authorities are to be inserted by counsel.
4. Do not invent statutes, section numbers, procedural facts, FIR details, dates, or evidentiary claims.
5. Start the pleading with the cause title, then `MOST RESPECTFULLY SHOWETH:`. This is a lawyer-reviewed draft, not a representation that the document is ready to file.
================================================
{FORMATTING_RULES}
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
# Endpoints
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    """Analyse a draft. Supply the text, an artifact to read it from, or both."""

    draft: Optional[str] = None
    artifact_uid: Optional[str] = None
    draft_type: Optional[str] = None


@router.post("/generate")
def generate_draft(payload: DraftRequest):
    template_match = resolve_template(payload.draft_type)
    if not template_match.template_key:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown draft_type '{payload.draft_type}'. Try one of: {', '.join(sorted(TEMPLATES.keys()))}",
        )
    template_key = template_match.template_key
    template_title = template_match.title or template_key

    evidence: list[dict[str, Any]] = []
    if payload.use_evidence:
        try:
            evidence = build_evidence(payload.instructions, limit=8).get("evidence", [])
        except Exception:
            evidence = []

    settings = get_settings()
    content = ""
    verification_note = "Draft is generated from retrieved evidence where available; lawyer review is required."

    if settings.enable_llm:
        try:
            prompt = build_draft_prompt(payload, evidence, template_key)
            generated = generate_llm_completion(prompt, style="drafting")
            if generated and generated.strip():
                content = generated.strip()
                verification_note = "Draft generated through the live LLM drafting pipeline; legal review remains required."
            else:
                raise RuntimeError("Ollama returned an empty draft")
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
    else:
        raise HTTPException(status_code=503, detail={"code": "llm_disabled", "message": "Draft generation is disabled."})

    if not content:
        raise HTTPException(status_code=503, detail={"code": "empty_draft", "message": "Ollama returned no draft content."})

    completion_repairs: list[str] = []
    if template_key == "bail_application":
        content, legal_repairs = _sanitize_regular_bail_content(content, payload)
        content, completion_repairs = _complete_bail_end_matter(content)
        completion_repairs = [*legal_repairs, *completion_repairs]
        if completion_repairs:
            verification_note = (
                "The local model ended before all mandatory bail-application end matter; "
                f"the backend added: {', '.join(completion_repairs)}. Legal review remains required."
            )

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
            "completion_repairs": completion_repairs,
        },
        payload.metadata,
    )
    return {
        "artifact": artifact,
        "evidence": evidence,
        "verification_note": verification_note,
        "completion_repairs": completion_repairs,
        "template_match": {
            "resolved": template_match.template_key,
            "title": template_match.title,
            "confidence": template_match.confidence,
            "method": template_match.method,
        },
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

    if payload.artifact_uid:
        artifact = get_artifact(payload.artifact_uid)
        if not artifact:
            raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")
        draft_text = artifact.get("content") or draft_text
        title = artifact.get("title") or title

    if not draft_text or not draft_text.strip():
        raise HTTPException(status_code=400, detail="No draft text available to export (provide 'draft' or a valid 'artifact_uid').")

    result = export_draft_pdf(title=title, draft_text=draft_text, party_name=party_name, opposite_party=opposite_party, court=court)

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
    Resolves the template from `artifact_uid` when the draft came from one.
    """
    draft = payload.draft
    draft_type = payload.draft_type
    if payload.artifact_uid:
        artifact = get_artifact(payload.artifact_uid)
        if not artifact:
            raise HTTPException(status_code=404, detail=f"Artifact '{payload.artifact_uid}' not found.")
        draft = draft or artifact.get("content") or ""
        draft_type = draft_type or (artifact.get("content_json") or {}).get("template_key") or artifact.get("artifact_type")

    return {"insights": analyze_draft(draft or "", draft_type)}


@router.get("/templates")
def list_templates():
    return {
        key: {"title": tmpl["title"], "act_hint": tmpl["act_hint"], "sections": tmpl["sections"]}
        for key, tmpl in TEMPLATES.items()
    }


@router.get("/templates/{template_key}")
def get_template_detail(template_key: str):
    match = resolve_template(template_key)
    if not match.template_key:
        raise HTTPException(status_code=404, detail=f"No template match for '{template_key}'.")
    tmpl = TEMPLATES[match.template_key]
    return {"key": match.template_key, "resolution": {"confidence": match.confidence, "method": match.method}, **tmpl}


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
