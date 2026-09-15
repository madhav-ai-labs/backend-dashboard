"""The review API behind `/research/review`, plus the per-case status chip.

The screen talks only to these endpoints, never to the detector or the policy,
so the review interface can change without touching the healing pipeline.

Reading is open to anyone who can use Research Mode. Changing what a judgment's
metadata says — approve, reject, investigate, revert, requeue — is limited to an
organisation's owners and admins.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.config import get_settings
from Backend.db import fetch_one
from Backend.healing import corrections, queue
from Backend.llm.scheduler import P1, get_gate
from Backend.research import source_version

router = APIRouter(prefix="/healing", tags=["Metadata Healing"])

REVIEWER_ROLES = ("owner", "admin")


def _reviewer() -> int | None:
    """The acting reviewer's user id. 403 for anyone not allowed to review."""
    from Backend.auth.context import get_current_context

    ctx = get_current_context()
    user_id = ctx.get("user_id")
    row = fetch_one(
        """
        SELECT role FROM organization_members
        WHERE organization_id = %s AND user_id = %s AND COALESCE(status, 'active') = 'active'
        """,
        [ctx.get("organization_id"), user_id],
    )
    if not row or row.get("role") not in REVIEWER_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Only an organisation owner or admin can change a judgment's metadata.",
        )
    return user_id


class ReviewAction(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


class RequeueRequest(BaseModel):
    status: Literal["permanently_failed", "retryable", "completed", "skipped"] | None = None
    job_uids: list[str] | None = None
    case_uid: str | None = None


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------

@router.get("/corrections")
def list_corrections(
    status: str | None = Query(default="pending"),
    field: str | None = None,
    correction_class: str | None = None,
    source_version_no: int | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    try:
        return corrections.list_corrections(
            status=status or None, field=field, correction_class=correction_class,
            source_version_no=source_version_no, limit=limit, offset=offset,
        )
    except corrections.CorrectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/corrections/{correction_uid}")
def get_correction(correction_uid: str):
    found = corrections.get(correction_uid)
    if not found:
        raise HTTPException(status_code=404, detail="Correction not found.")
    return found


def _act(action, correction_uid: str, payload: ReviewAction):
    reviewer = _reviewer()
    try:
        if action is corrections.approve or action is corrections.investigate:
            return action(correction_uid, reviewer_id=reviewer, note=payload.note)
        return action(correction_uid, reviewer_id=reviewer, reason=payload.note)
    except LookupError:
        raise HTTPException(status_code=404, detail="Correction not found.")
    except corrections.CorrectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/corrections/{correction_uid}/approve")
def approve(correction_uid: str, payload: ReviewAction | None = None):
    return _act(corrections.approve, correction_uid, payload or ReviewAction())


@router.post("/corrections/{correction_uid}/reject")
def reject(correction_uid: str, payload: ReviewAction | None = None):
    return _act(corrections.reject, correction_uid, payload or ReviewAction())


@router.post("/corrections/{correction_uid}/investigate")
def investigate(correction_uid: str, payload: ReviewAction | None = None):
    return _act(corrections.investigate, correction_uid, payload or ReviewAction())


@router.post("/corrections/{correction_uid}/revert")
def revert(correction_uid: str, payload: ReviewAction | None = None):
    return _act(corrections.revert, correction_uid, payload or ReviewAction())


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------

@router.get("/cases/{case_uid}")
def case_health(case_uid: str):
    """The status chip beside a judgment in Research Mode. No model is called."""
    return corrections.case_health(case_uid)


@router.post("/cases/{case_uid}/verify")
def verify_case(case_uid: str):
    """Re-check a case now, at user-triggered priority (P1).

    Re-runs even a check that already completed for this version — that is what
    asking for it means — but still waits for the model to be free of the
    requests people are waiting on.
    """
    _reviewer()
    source = source_version.current_source_version(case_uid)
    if source is None:
        raise HTTPException(status_code=404, detail="Case not found.")
    job = queue.enqueue_heal(case_uid, source, priority=P1, reason="user_verify", requeue_finished=True)
    return {"case_uid": case_uid, "job": job}


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

@router.get("/queue/stats")
def queue_stats():
    from Backend.orchestration.workers import get_supervisor

    settings = get_settings()
    pools = get_supervisor().stats()
    return {
        **queue.stats(),
        # Healing runs on the orchestration AI pool now; this is that pool.
        "worker": {"running": pools["started"], "enabled": settings.orchestration_workers_enabled,
                   "pool": pools["pools"].get("ai")},
        "scheduler": get_gate().stats(),
        "auto_apply_enabled": settings.healing_auto_apply,
    }


@router.post("/queue/requeue")
def requeue(payload: RequeueRequest):
    _reviewer()
    try:
        rows = queue.requeue(status=payload.status, job_uids=payload.job_uids, case_uid=payload.case_uid)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"requeued": len(rows)}
