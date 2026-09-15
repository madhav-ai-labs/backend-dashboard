"""§35 — orchestration metrics, straight from the durable record.

No separate metrics store: `orch_requests`, `orch_jobs` and `orch_workflows`
already hold every timestamp that matters, so the numbers here are exactly what
happened — per organisation (always scoped to the caller's), and broken down by
operation, user and model.

    throughput        requests per second over the window
    queues            depth per class, wait p50/p95 per class
    execution         p50/p95 per operation
    outcomes          failure, retry, timeout, degraded, dead-letter rates
    cost              tokens and cost by operation, user and model
    slo               attainment per SLO class: started within its max queue wait
    workflows         running, and stalled (no job progress for 15 minutes)
    dependencies      the health registry's current view
"""
from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, fetch_one
from Backend.orchestration.contracts import SLO_TARGETS, SLOClass

STALLED_AFTER_MIN = 15


def snapshot(organization_id: int, *, window_minutes: int = 60) -> dict[str, Any]:
    params = [organization_id, window_minutes]
    window = "organization_id = %s AND created_at > NOW() - make_interval(mins => %s)"

    requests = fetch_one(f"SELECT count(*) AS n FROM orch_requests WHERE {window}", params) or {}
    queues = fetch_all(
        f"""
        SELECT queue_class,
               count(*) FILTER (WHERE status IN ('queued', 'retrying')) AS depth,
               count(*) FILTER (WHERE status IN ('running', 'committing')) AS running,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at))))
                   FILTER (WHERE started_at IS NOT NULL) AS wait_p50_s,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at))))
                   FILTER (WHERE started_at IS NOT NULL) AS wait_p95_s
        FROM orch_jobs WHERE {window} OR (organization_id = %s AND status IN ('queued', 'retrying', 'running', 'committing'))
        GROUP BY queue_class ORDER BY queue_class
        """,
        [*params, organization_id],
    )
    operations = fetch_all(
        f"""
        SELECT operation, count(*) AS jobs,
               count(*) FILTER (WHERE status IN ('succeeded')) AS succeeded,
               count(*) FILTER (WHERE status = 'degraded') AS degraded,
               count(*) FILTER (WHERE status IN ('failed', 'validation_failed')) AS failed,
               count(*) FILTER (WHERE status = 'dead_letter') AS dead_letter,
               count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
               count(*) FILTER (WHERE error_code = 'timeout') AS timeouts,
               count(*) FILTER (WHERE attempts > 1) AS retried,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (finished_at - started_at)))
                   FILTER (WHERE finished_at IS NOT NULL AND started_at IS NOT NULL) AS exec_p50_s,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (finished_at - started_at)))
                   FILTER (WHERE finished_at IS NOT NULL AND started_at IS NOT NULL) AS exec_p95_s,
               COALESCE(SUM(tokens_input), 0) AS tokens_input, COALESCE(SUM(tokens_output), 0) AS tokens_output,
               COALESCE(SUM(cost_actual), 0) AS cost
        FROM orch_jobs WHERE {window}
        GROUP BY operation ORDER BY jobs DESC
        """,
        params,
    )
    by_user = fetch_all(
        f"""
        SELECT user_id, count(*) AS jobs, COALESCE(SUM(tokens_input + tokens_output), 0) AS tokens,
               COALESCE(SUM(cost_actual), 0) AS cost
        FROM orch_jobs WHERE {window} GROUP BY user_id ORDER BY jobs DESC LIMIT 20
        """,
        params,
    )
    by_model = fetch_all(
        f"""
        SELECT model_name AS model, count(*) AS jobs, COALESCE(SUM(tokens_input), 0) AS tokens_input,
               COALESCE(SUM(tokens_output), 0) AS tokens_output, COALESCE(SUM(cost_actual), 0) AS cost,
               COALESCE(AVG(NULLIF(llm_latency_ms, 0)), 0) AS avg_latency_ms
        FROM orch_jobs WHERE {window} AND model_name IS NOT NULL GROUP BY model_name
        """,
        params,
    )
    slo_rows = fetch_all(
        f"""
        SELECT slo_class, count(*) AS started,
               array_agg(EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at)))) AS waits
        FROM orch_jobs WHERE {window} AND started_at IS NOT NULL GROUP BY slo_class
        """,
        params,
    )
    slo = []
    for row in slo_rows:
        try:
            target = SLO_TARGETS[SLOClass(row["slo_class"])]
        except ValueError:
            continue
        waits = [float(w) for w in (row["waits"] or []) if w is not None]
        within = sum(1 for w in waits if w <= target.max_queue_wait_s)
        slo.append({"slo_class": row["slo_class"], "target_wait_s": target.max_queue_wait_s,
                    "started": len(waits), "within_target": within,
                    "attainment": round(within / len(waits), 4) if waits else None})
    workflows = fetch_one(
        f"""
        SELECT count(*) FILTER (WHERE w.status = 'running') AS running,
               count(*) FILTER (WHERE w.status = 'running' AND w.updated_at < NOW() - make_interval(mins => %s)
                                AND NOT EXISTS (SELECT 1 FROM orch_jobs j WHERE j.workflow_id = w.id
                                                AND j.updated_at > NOW() - make_interval(mins => %s))) AS stalled,
               count(*) FILTER (WHERE w.status = 'partially_failed') AS partially_failed
        FROM orch_workflows w WHERE w.organization_id = %s
        """,
        [STALLED_AFTER_MIN, STALLED_AFTER_MIN, organization_id],
    ) or {}
    try:
        from Backend.orchestration.health import get_health

        dependencies = get_health().snapshot()
    except Exception:
        dependencies = []
    total = int(requests.get("n") or 0)
    return {
        "window_minutes": window_minutes,
        "requests": total,
        "requests_per_second": round(total / (window_minutes * 60.0), 4),
        "queues": queues,
        "operations": operations,
        "by_user": by_user,
        "by_model": by_model,
        "slo": slo,
        "workflows": workflows,
        "dependencies": dependencies,
    }
