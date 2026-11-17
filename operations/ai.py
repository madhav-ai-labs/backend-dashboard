"""The model layer: how it is configured, and what it actually did.

    ai.configuration()    what this deployment is set up with
    ai.behaviour(days=7)  what the models actually produced
    ai.routing()          the rules that decide where a prompt goes

## Read-only, and the reason is worth stating

The plan for this stage named `ai_providers`, `ai_models` and versioned
`ai_routing_policies`. Inspection says the model layer is configured from
**deployment settings**, not from the database:
`orchestration/control_plane.py::local_models`, `model_vram_gb` and
`model_cost_per_1k` all read `get_settings()`, which reads the environment, and
`llm/governance.py` decides routing from the same place plus the
organization's own authorization record.

So a Command Center control that changed the model would have to put a database
override in front of `get_settings()` on the generation path. That is a real
change to how every prompt is resolved, it needs its own verification, and a
half-built version of it is the worst outcome available: a screen that looks
like it switched models and did not.

`platform.ai.change` therefore has **no route**, and `authz/PERMISSIONS.md`
reports it as having none. `product/catalog.py` registers the reason. What this
module does instead is tell the truth about the configuration that is in force
and measure what it produced — which is most of what the question "is the AI all
right" actually wants.

## No customer content

`ai_provenance` carries `source_documents`, `source_chunks` and
`source_paragraphs` — arrays of the customer's own document and paragraph
references. None of them is read here. What is read is the model, the
validation status, the degradation level and the counts, which is the shape of
the behaviour rather than the work.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.db import fetch_all, fetch_one, table_exists

log = logging.getLogger(__name__)


def configuration() -> dict[str, Any]:
    """What this deployment is configured with, read from the real sources.

    Every value here comes from the place the model layer itself reads, so it
    cannot drift from what is in force. Nothing is editable, and the response
    says so rather than leaving a screen to guess.
    """
    from Backend.config import get_settings
    from Backend.orchestration import control_plane

    settings = get_settings()
    models = control_plane.local_models()
    return {
        "editable": False,
        "editable_note": "Model configuration is read from deployment settings, not the database. "
                         "Changing it is a deployment change; there is deliberately no control "
                         "here that would appear to change it and not.",
        "local_models": [
            {"model": model,
             "primary": bool(models and model == models[0]),
             "vram_gb": control_plane.model_vram_gb(model),
             "cost_per_1k": list(control_plane.model_cost_per_1k(model))}
            for model in models],
        "embeddings": {
            "enabled": bool(getattr(settings, "enable_embeddings", False)),
            # Worth surfacing because it is a known trap: the configured name
            # is stamped onto every chunk as provenance while the loader loads
            # a fixed model, so setting one without the other makes the stored
            # label wrong.
            "configured_model": getattr(settings, "embedding_model", None),
            "note": "The retrieval embedder loads a fixed model by name regardless of this "
                    "setting; the setting is what gets stamped onto a chunk as provenance.",
        },
        "external": _external(),
        "dependencies": _model_dependencies(),
    }


def _external() -> dict[str, Any]:
    """The external provider rung, said as the governance layer says it.

    Through `llm/governance.py::status`, so this reports exactly the reasons a
    transfer would be refused with — rather than a second opinion assembled
    from the same settings.
    """
    try:
        from Backend.llm import governance

        platform = governance.status(None)  # type: ignore[arg-type]
        return {"platform_enabled": platform.platform_enabled,
                "provider_configured": platform.configured,
                "provider": platform.provider,
                "reasons": platform.reasons,
                "note": "An organization additionally has to authorize sending its own case data, "
                        "which is per workspace and recorded with who approved it."}
    except Exception as exc:  # noqa: BLE001 - a status page must not fail on settings
        log.debug("external model status unavailable: %s", exc)
        return {"platform_enabled": False, "provider_configured": False, "provider": None,
                "reasons": ["the external model status could not be read"]}


def _model_dependencies() -> list[dict[str, Any]]:
    """The probe state of the model service and anything it needs.

    Read from the recorded state, not probed: probing from a status page would
    make the page the heaviest thing in the system, and a probe nobody has run
    is reported as unmeasured rather than defaulted to healthy.
    """
    if not table_exists("dependency_health"):
        return []
    return fetch_all(
        """
        SELECT dependency, state, breaker_state, detail, checked_at, changed_at
          FROM dependency_health
         WHERE dependency = ANY(%s) OR dependency ~ '^model:'
         ORDER BY dependency
        """,
        [["ollama", "embeddings", "pgvector", "external_llm"]])


def routing() -> dict[str, Any]:
    """The rules that decide where a prompt may go.

    Read from `llm/governance.py`'s own constants rather than described again
    here, so the Command Center cannot state a rule the code does not keep.
    """
    try:
        from Backend.llm import governance

        return {
            # Read from the module's own constants, so the Command Center
            # cannot state a class the code does not know.
            "data_classes": sorted(set(governance._DATA_CLASS_BY_CLASSIFICATION.values())),
            "classification_to_data_class": dict(governance._DATA_CLASS_BY_CLASSIFICATION),
            "processing_modes": list(governance.PROCESSING_MODES),
            "never_external": sorted(governance.NEVER_EXTERNAL),
            "redaction_default": True,
            "note": "A matter's privileged work product never leaves this deployment, whatever a "
                    "workspace has authorized. That is not a setting.",
        }
    except Exception as exc:  # noqa: BLE001
        log.debug("routing rules unavailable: %s", exc)
        return {"data_classes": [], "never_external": [], "redaction_default": True,
                "note": "The routing rules could not be read."}


def behaviour(*, days: int = 7) -> dict[str, Any]:
    """What the models actually produced, which is the measure that matters.

    Counts and classes only. `ai_provenance` holds the customer's own document
    and paragraph references and none of them is read.
    """
    days = max(1, min(int(days), 90))
    by_model = fetch_all(
        """
        SELECT COALESCE(model_name, 'none') AS model, count(*) AS jobs,
               count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               count(*) FILTER (WHERE status = 'degraded') AS degraded,
               count(*) FILTER (WHERE status = 'validation_failed') AS validation_failed,
               count(*) FILTER (WHERE status IN ('failed', 'dead_letter', 'timed_out'))
                   AS unsuccessful,
               COALESCE(sum(tokens_input + tokens_output), 0) AS tokens,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY llm_latency_ms)
                   FILTER (WHERE llm_latency_ms > 0) AS latency_p50_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY llm_latency_ms)
                   FILTER (WHERE llm_latency_ms > 0) AS latency_p95_ms
          FROM orch_jobs
         WHERE queue_class = 'ai' AND created_at > NOW() - make_interval(days => %s)
         GROUP BY model_name ORDER BY jobs DESC
        """,
        [days])
    validation = fetch_all(
        """
        SELECT COALESCE(validation_status, 'none') AS validation_status, count(*) AS n
          FROM orch_jobs
         WHERE queue_class = 'ai' AND created_at > NOW() - make_interval(days => %s)
         GROUP BY 1 ORDER BY n DESC
        """,
        [days])
    # `degradation` is jsonb holding {name, level, reason}. Only the two
    # structural fields are read: `reason` is an operational sentence today and
    # nothing guarantees it stays one, so grouping by the whole blob would be
    # taking a column's good behaviour on trust.
    degradation = fetch_all(
        """
        SELECT COALESCE(degradation->>'name', 'none') AS degradation,
               degradation->>'level' AS level, count(*) AS n
          FROM orch_jobs
         WHERE queue_class = 'ai' AND created_at > NOW() - make_interval(days => %s)
         GROUP BY 1, 2 ORDER BY n DESC
        """,
        [days])
    provenance: dict[str, Any] = {"recorded": False}
    if table_exists("ai_provenance"):
        rows = fetch_all(
            """
            SELECT COALESCE(model, 'none') AS model, COALESCE(retrieval_method, 'none') AS retrieval,
                   COALESCE(validation_status, 'none') AS validation_status, count(*) AS n
              FROM ai_provenance WHERE generated_at > NOW() - make_interval(days => %s)
             GROUP BY 1, 2, 3 ORDER BY n DESC LIMIT 40
            """,
            [days])
        total = fetch_one(
            "SELECT count(*) AS n FROM ai_provenance "
            "WHERE generated_at > NOW() - make_interval(days => %s)", [days])
        provenance = {"recorded": True, "results": int((total or {}).get("n") or 0),
                      "by_shape": [dict(r) for r in rows]}
    transfers = _external_transfers(days)
    return {
        "window_days": days,
        "by_model": [dict(r) for r in by_model],
        "validation": [dict(r) for r in validation],
        "degradation": [dict(r) for r in degradation],
        "provenance": provenance,
        "external_transfers": transfers,
    }


def _external_transfers(days: int) -> dict[str, Any]:
    """How often anything was sent to a model outside this deployment.

    From the audit stream, which is where a transfer is recorded — the one
    number on this page that somebody will be asked about by a customer.
    """
    if not table_exists("audit_events"):
        return {"recorded": False}
    row = fetch_one(
        "SELECT count(*) AS n, count(DISTINCT organization_id) AS organizations "
        "FROM audit_events WHERE event_type = 'EXTERNAL_LLM_TRANSFER' "
        "AND created_at > NOW() - make_interval(days => %s)", [days])
    return {"recorded": True, "transfers": int((row or {}).get("n") or 0),
            "organizations": int((row or {}).get("organizations") or 0),
            "note": "Each one is in the workspace's own audit log too, where its owners can see it."}
