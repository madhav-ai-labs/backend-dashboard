"""§20 — AI cost and token accounting.

Every model call reports what it actually used — Ollama's `prompt_eval_count`,
`eval_count` and durations, or an external provider's `usage` block — into the
running job's `UsageAccumulator`. When the job finishes, `persist` writes:

* the totals onto the job row (`orch_jobs.tokens_* / cost_* / llm_latency_ms`),
  which is what the daily token quota sums;
* one `usage_events` row per model used — the cost ledger;
* the actual cost into the cost-velocity breaker.

A call outside any job (a script, a check) records nothing: accounting belongs to
work the platform admitted.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from Backend.orchestration import control_plane


@dataclass
class ModelUsage:
    model: str
    provider: str = "ollama"
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0


@dataclass
class UsageAccumulator:
    by_model: dict[str, ModelUsage] = field(default_factory=dict)
    persisted: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, *, model: str, provider: str = "ollama", tokens_in: int = 0, tokens_out: int = 0,
            latency_ms: int = 0) -> None:
        with self._lock:
            entry = self.by_model.setdefault(model, ModelUsage(model, provider))
            entry.calls += 1
            entry.tokens_in += max(0, int(tokens_in or 0))
            entry.tokens_out += max(0, int(tokens_out or 0))
            entry.latency_ms += max(0, int(latency_ms or 0))

    @property
    def tokens_in(self) -> int:
        return sum(u.tokens_in for u in self.by_model.values())

    @property
    def tokens_out(self) -> int:
        return sum(u.tokens_out for u in self.by_model.values())

    @property
    def latency_ms(self) -> int:
        return sum(u.latency_ms for u in self.by_model.values())

    def cost(self) -> float:
        total = 0.0
        for u in self.by_model.values():
            rate_in, rate_out = control_plane.model_cost_per_1k(u.model)
            total += u.tokens_in / 1000.0 * rate_in + u.tokens_out / 1000.0 * rate_out
        return round(total, 6)

    def primary_model(self) -> str | None:
        if not self.by_model:
            return None
        return max(self.by_model.values(), key=lambda u: u.tokens_in + u.tokens_out).model


def estimate_cost(model: str | None, tokens_est: int) -> float:
    if not model or not tokens_est:
        return 0.0
    rate_in, rate_out = control_plane.model_cost_per_1k(model)
    # Without history, assume the estimate splits roughly evenly.
    return round(tokens_est / 2000.0 * (rate_in + rate_out), 6)


def record_call(*, model: str, provider: str = "ollama", tokens_in: int = 0, tokens_out: int = 0,
                latency_ms: int = 0) -> None:
    """Called by the LLM adapter after every model call."""
    from Backend.orchestration.runtime import current

    ctx = current()
    if ctx is None:
        return
    ctx.usage.add(model=model, provider=provider, tokens_in=tokens_in, tokens_out=tokens_out, latency_ms=latency_ms)
    ctx.model_used = ctx.model_used or model


def from_ollama(body: dict[str, Any]) -> tuple[int, int, int]:
    """(tokens_in, tokens_out, latency_ms) from an Ollama response or final stream chunk."""
    tokens_in = int(body.get("prompt_eval_count") or 0)
    tokens_out = int(body.get("eval_count") or 0)
    latency_ms = int((body.get("total_duration") or 0) / 1_000_000)
    return tokens_in, tokens_out, latency_ms


def persist(ctx) -> None:
    """Write a finished job's usage. Idempotent per execution; never raises."""
    usage: UsageAccumulator = ctx.usage
    if usage.persisted or not usage.by_model:
        return
    usage.persisted = True
    try:
        from Backend.db import as_jsonb, execute
        from Backend.orchestration import store
        from Backend.orchestration.breakers import cost_velocity

        actual = usage.cost()
        estimate = estimate_cost(usage.primary_model(), ctx.profile.llm_tokens_est)
        store.record_cost(ctx.job["id"], model=usage.primary_model(), tokens_in=usage.tokens_in,
                          tokens_out=usage.tokens_out, latency_ms=usage.latency_ms,
                          cost_estimate=estimate, cost_actual=actual)
        for u in usage.by_model.values():
            rate_in, rate_out = control_plane.model_cost_per_1k(u.model)
            execute(
                """
                INSERT INTO usage_events (organization_id, user_id, event_type, units, cost_estimate, model_name,
                                          tokens_input, tokens_output, metadata)
                VALUES (%s, %s, 'model_call', %s, %s, %s, %s, %s, %s)
                """,
                [ctx.tenant.organization_id, ctx.tenant.user_id, u.calls,
                 round(u.tokens_in / 1000.0 * rate_in + u.tokens_out / 1000.0 * rate_out, 6), u.model,
                 u.tokens_in, u.tokens_out,
                 as_jsonb({"operation": ctx.op.name, "job_uid": ctx.job_uid, "provider": u.provider,
                           "latency_ms": u.latency_ms, "estimated_tokens": ctx.profile.llm_tokens_est})],
            )
        cost_velocity().record(ctx.tenant.organization_id, actual)
    except Exception:
        pass
