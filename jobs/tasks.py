from __future__ import annotations

from typing import Any, Callable

from Backend.jobs.service import update_job


def _complete(job_uid: str, result: dict[str, Any]) -> None:
    update_job(job_uid, status="completed", result=result, error=None)


def _fail(job_uid: str, exc: Exception) -> None:
    update_job(job_uid, status="failed", error=str(exc))


def run_noop_job(job_uid: str, payload: dict[str, Any] | None = None) -> None:
    update_job(job_uid, status="running")
    try:
        _complete(job_uid, {"message": "Local job runner is working.", "payload": payload or {}})
    except Exception as exc:  # defensive, keeps job state honest
        _fail(job_uid, exc)


def run_enrich_case_job(job_uid: str, payload: dict[str, Any] | None = None) -> None:
    """Local/free placeholder for case enrichment jobs.

    Real LLM work is intentionally disabled unless ENABLE_LLM is wired later.
    This typed job exists so the frontend/job API behaves like production now.
    """
    update_job(job_uid, status="running")
    try:
        from Backend.services.case_enrichment_service import get_case_enrichments

        case_uid = (payload or {}).get("case_uid")
        if not case_uid:
            raise ValueError("case_uid is required for enrich_case jobs")
        _complete(job_uid, {"case_uid": case_uid, "enrichments": get_case_enrichments(case_uid), "llm_generation": "disabled_or_cached_only"})
    except Exception as exc:
        _fail(job_uid, exc)


def run_precedent_analysis_job(job_uid: str, payload: dict[str, Any] | None = None) -> None:
    update_job(job_uid, status="running")
    try:
        from Backend.precedent.treatment_analyzer import analyze_treatment

        case_uid = (payload or {}).get("case_uid")
        if not case_uid:
            raise ValueError("case_uid is required for precedent_analysis jobs")
        _complete(job_uid, analyze_treatment(case_uid))
    except Exception as exc:
        _fail(job_uid, exc)


def run_workspace_analysis_job(job_uid: str, payload: dict[str, Any] | None = None) -> None:
    update_job(job_uid, status="running")
    try:
        matter_uid = (payload or {}).get("matter_uid")
        if not matter_uid:
            raise ValueError("matter_uid is required for workspace_analysis jobs")
        # Placeholder is explicit and typed. The heavy workflow can be wired to this same job name later.
        _complete(job_uid, {"matter_uid": matter_uid, "status": "queued_analysis_placeholder", "message": "Workspace analysis hook is ready for local testing."})
    except Exception as exc:
        _fail(job_uid, exc)


def run_document_parse_job(job_uid: str, payload: dict[str, Any] | None = None) -> None:
    update_job(job_uid, status="running")
    try:
        document_uid = (payload or {}).get("document_uid")
        if not document_uid:
            raise ValueError("document_uid is required for document_parse jobs")
        _complete(job_uid, {"document_uid": document_uid, "status": "document_parse_already_handled_by_upload_route"})
    except Exception as exc:
        _fail(job_uid, exc)


TaskCallable = Callable[[str, dict[str, Any] | None], None]

TASK_REGISTRY: dict[str, TaskCallable] = {
    "noop": run_noop_job,
    "enrich_case": run_enrich_case_job,
    "precedent_analysis": run_precedent_analysis_job,
    "workspace_analysis": run_workspace_analysis_job,
    "document_parse": run_document_parse_job,
}
