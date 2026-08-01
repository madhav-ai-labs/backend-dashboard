from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

JOBS: dict[str, dict[str, Any]] = {}


def create_job(job_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    job_uid = str(uuid4())
    job = {
        "job_uid": job_uid,
        "job_type": job_type,
        "payload": payload or {},
        "status": "queued",
        "result": None,
        "error": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    JOBS[job_uid] = job
    return job


def update_job(job_uid: str, **patch: Any) -> dict[str, Any] | None:
    job = JOBS.get(job_uid)
    if not job:
        return None
    job.update(patch)
    job["updated_at"] = datetime.now(timezone.utc).isoformat()
    return job


def list_jobs() -> list[dict[str, Any]]:
    return sorted(JOBS.values(), key=lambda j: j["created_at"], reverse=True)


def get_job(job_uid: str) -> dict[str, Any] | None:
    return JOBS.get(job_uid)
