"""§26 — the evidence-grounded execution contract.

Research and RAG answers are not merely generated; they are

    retrieve evidence → generate → validate against the evidence → check citations

and the job's final status says how that went — never just "the model returned":

    SUCCEEDED          verified: every marker, named authority, citation and
                       quotation in the answer is in the retrieved passages
    DEGRADED           usable, with a caveat the reader sees — partially verified
                       (something named is real but not in the passages),
                       unverified (something could not be found, or nothing is
                       cited), or evidence-only because the model was unavailable
                       (ladder level 4)
    VALIDATION_FAILED  the model answered and the guard rejected it. Never recorded
                       as success; the archive commits nothing

"No passages were retrieved" is an honest, successful answer that the material is
insufficient — the pipeline worked. It is SUCCEEDED with validation status
`insufficient_evidence`, so it is never mistaken for a verified answer either.

The guards themselves (`rag/hallucination_guard.py`, `rag/citation_verifier.py`,
`rag/verification_report.py`) decide the label; this module only turns their
verdict into the contract. It never upgrades one: a status it does not
recognise is recorded as `unverified`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from Backend.orchestration.contracts import DegradationLevel, JobStatus

VERIFIED = "verified"
PARTIAL = "partially_verified"
UNVERIFIED = "unverified"
#: The pre-verifier name for "not verified". Analyses archived under it keep it.
WEAK = "weak"
INSUFFICIENT = "insufficient_evidence"
REJECTED = "rejected"
EVIDENCE_ONLY = "evidence_only"


@dataclass
class Verdict:
    status: JobStatus
    validation_status: str | None
    degradation: tuple[DegradationLevel, str] | None = None


def grounded(result: dict[str, Any]) -> Verdict:
    """Classify a research / RAG result dict (the shape `run_research` returns)."""
    status = result.get("status")
    verification = result.get("verification") or {}
    diagnostics = result.get("diagnostics") or {}

    if status == "needs_case_selection":
        return Verdict(JobStatus.SUCCEEDED, None)

    if status == "ok":
        if diagnostics.get("archive") == "refresh_failed":
            return Verdict(JobStatus.DEGRADED, verification.get("verification_status") or VERIFIED,
                           (DegradationLevel.CACHED_RESULT,
                            "The refresh did not produce a supported analysis; the last validated analysis is shown."))
        if (result.get("archive") or {}).get("hit") and diagnostics.get("archive") in ("hit", "waited"):
            # A stored analysis was validated when it was generated.
            return Verdict(JobStatus.SUCCEEDED, verification.get("verification_status") or VERIFIED)
        level = verification.get("verification_status")
        if level == VERIFIED:
            return Verdict(JobStatus.SUCCEEDED, VERIFIED)
        return Verdict(JobStatus.DEGRADED, level if level in (PARTIAL, UNVERIFIED, WEAK) else UNVERIFIED)

    if diagnostics.get("llm_error"):
        if result.get("evidence"):
            return Verdict(JobStatus.DEGRADED, EVIDENCE_ONLY,
                           (DegradationLevel.CORE_NON_AI, "The model was unavailable; the retrieved evidence is shown without a generated answer."))
        return Verdict(JobStatus.DEGRADED, INSUFFICIENT,
                       (DegradationLevel.CONTROLLED_FAILURE, "The model was unavailable and no evidence was retrieved."))

    if status == "insufficient_evidence" and (result.get("answer") or "").strip() and \
            verification.get("answer_allowed") is False:
        return Verdict(JobStatus.VALIDATION_FAILED, REJECTED)

    if status == "insufficient_evidence":
        unsupported = " ".join(verification.get("unsupported_claims") or [])
        if result.get("evidence") and "model" not in unsupported.lower():
            return Verdict(JobStatus.VALIDATION_FAILED, REJECTED)
        return Verdict(JobStatus.SUCCEEDED, INSUFFICIENT)

    return Verdict(JobStatus.SUCCEEDED, verification.get("verification_status"))


def citations(result: dict[str, Any]) -> list[dict[str, Any]]:
    """The evidence labels an answer relies on, for provenance."""
    import re

    answer = result.get("answer") or ""
    used = set(re.findall(r"\[((?:E|S)\d+)\]", answer))
    out = []
    for item in result.get("evidence") or []:
        label = item.get("evidence_id")
        if label and label in used:
            out.append({"label": label, "paragraph_number": item.get("paragraph_number"),
                        "chunk_uid": item.get("chunk_uid"), "paragraph_uid": item.get("paragraph_uid")})
    return out


def sources(result: dict[str, Any]) -> dict[str, list[str]]:
    chunks, paragraphs, documents = [], [], []
    for item in result.get("evidence") or []:
        if item.get("chunk_uid"):
            chunks.append(str(item["chunk_uid"]))
        if item.get("paragraph_uid"):
            paragraphs.append(str(item["paragraph_uid"]))
        if item.get("case_uid") and str(item["case_uid"]) not in documents:
            documents.append(str(item["case_uid"]))
    return {"source_chunks": chunks, "source_paragraphs": paragraphs, "source_documents": documents}
