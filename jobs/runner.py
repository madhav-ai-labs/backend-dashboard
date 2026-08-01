from __future__ import annotations

from fastapi import BackgroundTasks

from Backend.jobs.service import create_job, update_job
from Backend.jobs.tasks import TASK_REGISTRY, run_noop_job


def enqueue_local(job_type: str, payload: dict | None, background_tasks: BackgroundTasks):
    normalized_type = (job_type or "noop").strip().lower()
    task = TASK_REGISTRY.get(normalized_type)
    job = create_job(normalized_type, payload)

    if task is None:
        update_job(
            job["job_uid"],
            status="rejected",
            error=f"Unsupported job_type '{normalized_type}'. Supported: {sorted(TASK_REGISTRY)}",
        )
        return job

    background_tasks.add_task(task, job["job_uid"], payload or {})
    return job
