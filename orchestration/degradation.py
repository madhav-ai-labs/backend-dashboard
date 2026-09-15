"""§23 — the graceful degradation ladder, as deliberate code paths.

    LEVEL 1  full intelligence      retrieval + primary local model + validation
    LEVEL 2  fallback model         another configured local model (or, only if the
                                    organisation authorized it, an external one)
    LEVEL 3  cached result          a previously validated result, labelled as such
    LEVEL 4  core non-AI function   what still works without a model — evidence
                                    without an answer, the editor without a draft
    LEVEL 5  controlled failure     an honest "temporarily unable", never a crash

Levels 1 and 2 happen inside a single model call (`llm/adapter.py` routes through
`JobContext.model_targets()`). Levels 3–5 are rungs an executor declares with
`run_ladder`: each rung is tried only if the rungs above it produced nothing, a
rung whose dependencies are known-unavailable is skipped without being tried, and
whichever rung answers stamps its level onto the result — so a degraded answer
always says it is one.

A rung never fabricates. Drafting has no level 3 and its level 4 produces no text:
a pleading the model did not write is not a fallback, it is a fabrication.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from Backend.orchestration.contracts import DegradationLevel, DependencyState, OrchestrationError

NON_RECOVERABLE = frozenset({"invalid_input", "permission_denied", "not_found", "stale_input", "cancelled",
                             "conflict", "quota_exceeded", "validation_failed"})


@dataclass
class Rung:
    level: DegradationLevel
    name: str
    run: Callable[[], object]
    requires: tuple[str, ...] = field(default_factory=tuple)


def run_ladder(ctx, rungs: list[Rung]):
    """Try each rung in order. Returns the first result; raises the last error at the bottom."""
    from Backend.orchestration.health import get_health
    from Backend.orchestration.runtime import JobCancelled

    health = get_health()
    reasons: list[str] = []
    last_error: OrchestrationError | None = None
    for rung in rungs:
        down = [d for d in rung.requires if health.state(d) is DependencyState.UNAVAILABLE]
        if down:
            reasons.append(f"{rung.name} skipped: {', '.join(down)} unavailable")
            continue
        try:
            result = rung.run()
        except JobCancelled:
            raise
        except OrchestrationError as exc:
            if exc.code in NON_RECOVERABLE:
                raise
            last_error = exc
            reasons.append(f"{rung.name} failed: {exc.detail}")
            continue
        except Exception as exc:  # classified, recorded, and the next rung tried
            from Backend.orchestration.contracts import classify_exception

            err = classify_exception(exc)
            if err.code in NON_RECOVERABLE:
                raise err
            last_error = err
            reasons.append(f"{rung.name} failed: {err.detail}")
            continue
        if result is None:
            reasons.append(f"{rung.name} had nothing to offer")
            continue
        if rung.level is not DegradationLevel.FULL and ctx is not None:
            ctx.degrade(rung.level, "; ".join(reasons) or rung.name)
        return result

    if ctx is not None:
        ctx.degrade(DegradationLevel.CONTROLLED_FAILURE, "; ".join(reasons) or "no rung could answer")
    raise last_error or OrchestrationError("dependency_unavailable", "This analysis is temporarily unavailable.")
