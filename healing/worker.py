"""The healing check itself: one case, one source version.

Run by the `metadata.*` operations (`orchestration/operations/healing.py`) on the
AI pool, which only takes this work once the model gate has been idle for the
cooldown — so healing still uses the gaps. The dedicated worker loop that lived
here (claim, lease, pause, release) is now the orchestration layer's job.

Three kinds of "this did not finish", kept deliberately apart because they call
for different things:

* **Yielded** — a user wanted the model (`ModelYielded`). The job goes back to the
  queue with its attempt refunded. The scheduler working as designed.
* **Model unavailable** — Ollama is down or not configured (`ModelUnavailable`).
  Deferred without spending an attempt; otherwise an outage would march the whole
  40,000-case backlog into the dead-letter queue in minutes.
* **Failed** — the job itself went wrong. Retried with backoff, then dead-lettered
  with the error kept for diagnosis.
"""
from __future__ import annotations

import logging
import socket
from typing import Any, Callable

import httpx

from Backend.config import get_settings
from Backend.healing import corrections, detector, queue
from Backend.llm.adapter import ModelYielded, generate_background_completion
from Backend.research import archive, source_version

log = logging.getLogger("madhav.healing.worker")

#: How long an unreachable model defers a check.
MODEL_DOWN_PAUSE_SECONDS = 120
#: How far to push a check that needs a model that is not configured.
MODEL_DISABLED_DEFER_SECONDS = 1800


class ModelUnavailable(RuntimeError):
    """The check needs the model and there is no model to ask."""


def _is_connection_failure(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError, socket.gaierror)):
        return True
    text = str(exc).lower()
    return "connection refused" in text or "failed to establish" in text or "all connection attempts failed" in text


def _current_values(case_uid: str) -> dict[str, Any]:
    """What readers see now — corrections included — for the healable fields."""
    from Backend.services.resolved_case_service import get_case_by_uid

    resolved = get_case_by_uid(case_uid) or {}
    return {f: resolved.get(f) for f in source_version.HEALABLE_FIELDS}


def run_heal_job(
    job: dict[str, Any],
    *,
    generate: Callable[..., str] = generate_background_completion,
    settings: Any = None,
    eligible_fields: Any = None,
    before_commit: Callable[[], None] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Check one case. Returns (completed | skipped, result).

    `before_commit` runs immediately before the first correction is written —
    the orchestration commit point (stale check + compare-and-set).
    """
    settings = settings or get_settings()
    case_uid = job["case_uid"]
    source = source_version.current_source_version(case_uid)
    if source is None:
        return "skipped", {"outcome": "case_missing"}

    if queue.heal_dedupe_key(case_uid, source) != job["dedupe_key"]:
        # The case changed after this was queued. The version this job names no
        # longer exists, so checking it would be checking the wrong thing: queue
        # the current version instead, at the same priority.
        queue.enqueue_heal(case_uid, source, priority=int(job["priority"]), reason="source_changed")
        return "skipped", {"outcome": "superseded_by_new_version", "source_version_no": source["version_no"]}

    try:
        found = detector.detect(
            case_uid,
            _current_values(case_uid),
            priority=int(job["priority"]),
            generate=generate,
            llm_enabled=bool(settings.enable_llm),
        )
    except ModelYielded:
        raise
    except Exception as exc:
        if _is_connection_failure(exc):
            raise ModelUnavailable(f"model unreachable: {exc}") from exc
        raise

    if found.outcome == "model_unavailable":
        raise ModelUnavailable("the check needs the model and ENABLE_LLM is off")

    created = []
    if found.proposals and before_commit is not None:
        before_commit()
    for proposal in found.proposals:
        row = corrections.propose(
            proposal,
            case_id=source["case_id"],
            case_uid=case_uid,
            source=source,
            model_version=archive.model_version(),
            job_uid=str(job["job_uid"]),
            settings=settings,
            eligible_fields=eligible_fields,
        )
        if row:
            created.append({"correction_uid": str(row["correction_uid"]), "field": row["field_name"],
                            "status": row["status"]})

    result = {**found.summary(), "corrections": created, "source_version_no": source["version_no"]}
    return ("skipped" if found.outcome == "already_valid" else "completed"), result
