"""Corpus search as HEAVY attached operations.

    search.normal    POST /search, /search/normal
    search.research  POST /search/research (and /search in research mode)
    search.boolean   POST /boolean/search

A search holds a heavy database slot (`HEAVY_DB_SLOTS` of them run at once) and
runs under a statement timeout, so a pathological query ends as a classified
`timeout` instead of pinning a pooled connection. The attached-heavy SLO refuses
a search that would wait more than a minute for a slot, with a Retry-After.
No model, no grounding: a search returns what the database returns.
"""
from __future__ import annotations

from Backend.orchestration import registry
from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
)
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobContext

_PROFILE = ResourceProfile(cpu=1.0, ram_gb=0.5, db_connections=2, heavy_db_slots=1, estimated_duration_s=20.0)


def _authorize_for(allowance: str):
    """The corpus is public; the heavy database slot a search holds is not.

    An inactive account, a suspended seat or a lapsed membership does not get
    to spend one, and neither does a context whose plan does not include this
    kind of search (`allowance`).
    """

    def _authorize(tenant, payload: dict) -> None:
        from Backend.authz import entitlements, guard
        from Backend.orchestration import control_plane

        if tenant.system:
            return
        principal = control_plane.principal_for(tenant)
        guard.require_active_principal(principal)
        entitlements.require_allowance(allowance, who=principal)

    return _authorize


def _search(ctx: JobContext) -> ExecutorResult:
    from Backend.models import SearchRequest
    from Backend.search.search_router import perform_search

    # `ctx.stage` is the reporter: it emits a durable frame naming the strategy
    # AND calls `ctx.checkpoint()`, so a search now renews its lease and honours
    # a cancel at every strategy boundary instead of running blind to the end.
    return ExecutorResult(result=perform_search(SearchRequest(**ctx.payload), on_phase=ctx.stage),
                          emit_done=False)


def _boolean(ctx: JobContext) -> ExecutorResult:
    from Backend.boolean.router import perform_boolean_search
    from Backend.models import BooleanSearchRequest

    # Only three boundaries here, and the middle phase is the whole statement.
    return ExecutorResult(
        result=perform_boolean_search(BooleanSearchRequest(**ctx.payload), on_phase=ctx.stage),
        emit_done=False)


def _chat(ctx: JobContext) -> ExecutorResult:
    import time

    from Backend.models import SearchFilters
    from Backend.retrieval.router import route_query

    ctx.stage("searching")
    started = time.time()
    p = ctx.payload
    filters = SearchFilters(**p["filters"]) if p.get("filters") else None
    result = route_query(p.get("mode") or "normal", p["query"], filters=filters, limit=20)
    result["latency_ms"] = round((time.time() - started) * 1000, 2)
    return ExecutorResult(result=result, emit_done=False)


#: Which plan allowance each search spends.
_ALLOWANCE = {"search.normal": "corpus_search", "search.research": "corpus_search", "search.chat": "corpus_search",
              "search.boolean": "boolean_search"}

for _name, _executor in (("search.normal", _search), ("search.research", _search), ("search.boolean", _boolean),
                         ("search.chat", _chat)):
    registry.register(Operation(
        name=_name, feature="search", queue_class=QueueClass.HEAVY, mode=ExecutionMode.ATTACHED,
        slo_class=SLOClass.ATTACHED_HEAVY, priority_class=PriorityClass.NORMAL,
        resource_profile=_PROFILE, timeout_s=300.0, max_attempts=1, hard_requires=("postgres",),
        ladder=(DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE),
        authorize=_authorize_for(_ALLOWANCE[_name]), executor=_executor,
    ))
