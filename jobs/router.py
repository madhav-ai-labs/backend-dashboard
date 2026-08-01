from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from Backend.jobs.runner import enqueue_local
from Backend.jobs.service import get_job, list_jobs

router = APIRouter(prefix="/jobs", tags=["Background Jobs"])


class JobCreate(BaseModel):
    job_type: str = "noop"
    payload: dict = Field(default_factory=dict)


@router.post("")
def create(payload: JobCreate, background_tasks: BackgroundTasks):
    return enqueue_local(payload.job_type, payload.payload, background_tasks)


@router.get("")
def list_():
    return {"results": list_jobs()}


@router.get("/{job_uid}")
def get(job_uid: str):
    job = get_job(job_uid)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job
