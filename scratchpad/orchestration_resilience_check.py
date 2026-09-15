"""Orchestration resilience — breakers, dependency health, the degradation ladder,
and external-LLM governance.

  * the circuit breaker's CLOSED → OPEN → HALF_OPEN → CLOSED machine, with one
    trial call at a time, and its transitions reaching the health registry;
  * the AI breakers: cost velocity per organisation, repeated prompts, runaway context;
  * the health registry: probes, an open breaker outranking a passing probe,
    persistence and restore;
  * the ladder: level 2 (a second local model, only when configured) inside a
    model call; levels 3–5 as rungs; a rung whose dependency is down is skipped;
    a non-recoverable error is never laddered; research answers evidence-only when
    the model is down;
  * external LLM: configured is not authorized; an unauthorized organisation's
    prompt never leaves, even when every local model fails; an authorized one is
    redacted and audited before it leaves.

Self-cleaning. No real model, no real external provider.

    python Backend/scratchpad/orchestration_resilience_check.py
"""
from __future__ import annotations

import httpx

from orchestration_fixture import Suite, collect

suite = Suite("resilience")

from Backend.config import get_settings  # noqa: E402
from Backend.db import execute, fetch_one  # noqa: E402
from Backend.llm import adapter, governance  # noqa: E402
from Backend.orchestration import cache, request_manager as rm  # noqa: E402
from Backend.orchestration.breakers import (  # noqa: E402
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
    ContextGrowthBreaker,
    CostVelocityBreaker,
    RepeatedPromptBreaker,
    get_breaker,
    reset_breakers,
)
from Backend.orchestration.contracts import DegradationLevel, DependencyState, OrchestrationError  # noqa: E402
from Backend.orchestration.degradation import Rung, run_ladder  # noqa: E402
from Backend.orchestration.health import HealthRegistry, get_health  # noqa: E402

settings = get_settings()
original = {k: getattr(settings, k) for k in ("llm_local_models", "external_llm_enabled", "llm_fallback_provider",
                                               "llm_fallback_url", "llm_fallback_api_key", "llm_fallback_model")}
org_meta = fetch_one("SELECT metadata FROM organizations WHERE id = %s", [suite.org])["metadata"]
primary = settings.ollama_model


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeCtx:
    def __init__(self):
        self.degradation = None

    def degrade(self, level, reason):
        if self.degradation is None or int(level) > self.degradation["level"]:
            self.degradation = {"level": int(level), "reason": reason}


def set_authorization(value: dict | None) -> None:
    meta = dict(org_meta or {})
    if value is None:
        meta.pop("external_llm", None)
    else:
        meta["external_llm"] = value
    from Backend.db import as_jsonb

    execute("UPDATE organizations SET metadata = %s WHERE id = %s", [as_jsonb(meta), suite.org])
    cache.invalidate("external_llm")


try:
    # ------------------------------------------------------------------
    suite.section("[1] The circuit breaker")
    clock = Clock()
    transitions: list[tuple] = []
    b = CircuitBreaker("resilience-probe", failure_threshold=3, window_s=60, cooldown_s=30, clock=clock)
    from Backend.orchestration import breakers as breakers_mod

    listener = lambda name, prev, state, detail: transitions.append((name, prev, state))  # noqa: E731
    breakers_mod.on_transition(listener)
    for _ in range(2):
        b.record_failure("x")
    suite.check("below the threshold it stays closed", b.state == CLOSED)
    b.record_failure("x")
    suite.check("at the threshold it opens and fails fast", b.state == OPEN and not b.would_allow() and not b.allow())
    clock.t += 31
    suite.check("after the cooldown it is half-open", b.state == HALF_OPEN)
    suite.check("and lets exactly one trial call through", b.allow() and not b.allow())
    b.record_failure("still down")
    suite.check("a failed trial reopens it", b.state == OPEN)
    clock.t += 31
    b.allow()
    b.record_success()
    suite.check("a successful trial closes it", b.state == CLOSED)
    clock.t += 1
    b.record_failure("a")
    clock.t += 61
    b.record_failure("b")
    b.record_failure("c")
    suite.check("failures outside the window do not count", b.state == CLOSED)
    suite.check("every transition is published", [state for name, _prev, state in transitions if name == "resilience-probe"] ==
                [OPEN, HALF_OPEN, OPEN, HALF_OPEN, CLOSED], transitions)
    breakers_mod._listeners.remove(listener)

    registry = HealthRegistry(persist=False)
    registry.on_breaker("model:probe", CLOSED, OPEN, "3 failures")
    suite.check("an opened breaker marks its dependency UNAVAILABLE", registry.state("model:probe") is DependencyState.UNAVAILABLE)
    registry.on_breaker("model:probe", OPEN, HALF_OPEN, None)
    suite.check("half-open is DEGRADED", registry.state("model:probe") is DependencyState.DEGRADED)

    # ------------------------------------------------------------------
    suite.section("[2] Runaway-AI breakers")
    cv = CostVelocityBreaker(max_cost=1.0, window_s=60, clock=clock)
    cv.record(7, 0.6)
    cv.check(7)
    cv.record(7, 0.6)
    err = suite.raises(cv.check, 7)
    suite.check("spend past the velocity limit pauses paid calls for that organisation",
                isinstance(err, OrchestrationError) and err.data.get("breaker") == "cost_velocity")
    suite.check("another organisation is unaffected", suite.raises(cv.check, 8) is None)
    clock.t += 61
    suite.check("and it recovers as the window passes", suite.raises(cv.check, 7) is None)
    rp = RepeatedPromptBreaker(max_repeats=3, window_s=60, clock=clock)
    for _ in range(3):
        rp.check_and_record("user:1", "Summarise  the judgment")
    err = suite.raises(rp.check_and_record, "user:1", "Summarise the judgment")
    suite.check("the same prompt again and again is paused (whitespace does not disguise it)",
                isinstance(err, OrchestrationError) and err.data.get("breaker") == "repeated_prompt")
    suite.check("a different caller is unaffected", suite.raises(rp.check_and_record, "user:2", "Summarise the judgment") is None)
    cg = ContextGrowthBreaker(max_chars=1000, consecutive_growth=3)
    for size in (400, 800, 1200):
        cg.check_and_record("session", size)
    err = suite.raises(cg.check_and_record, "session", 1600)
    suite.check("a context that grows on every call past the limit is stopped", isinstance(err, OrchestrationError))

    # And they are live on the real model path, not just classes.
    real_stream = adapter._stream_ollama
    adapter._stream_ollama = lambda *a, **k: iter(["ok"])
    breakers_mod._repeat = RepeatedPromptBreaker(max_repeats=2, window_s=60)
    try:
        statuses = []
        for _ in range(3):
            h = rm.submit("system.attached", {"tokens": 1, "use_model": True, "prompt": "the same prompt, in a loop"},
                          suite.tenant)
            collect(rm.stream(h))
            statuses.append(suite.wait_status(h.job["id"], {"succeeded", "failed"}))
    finally:
        adapter._stream_ollama = real_stream
        breakers_mod._repeat = RepeatedPromptBreaker()
    suite.check("on the model path, the third identical prompt in a minute is stopped before the model",
                [r["status"] for r in statuses] == ["succeeded", "succeeded", "failed"]
                and statuses[-1]["error_code"] == "admission_rejected", [(r["status"], r["error_code"]) for r in statuses])

    # ------------------------------------------------------------------
    suite.section("[3] The dependency health registry")
    probes = HealthRegistry(persist=True)
    probes.register_probe("resilience:ok", lambda: (DependencyState.AVAILABLE, None))
    probes.register_probe("resilience:broken", lambda: (_ for _ in ()).throw(RuntimeError("no route")))
    snapshot = {r["dependency"]: r for r in probes.probe_all()}
    suite.check("a passing probe is AVAILABLE", snapshot["resilience:ok"]["state"] == "available")
    suite.check("a probe that raises is UNAVAILABLE with the reason",
                snapshot["resilience:broken"]["state"] == "unavailable" and "no route" in snapshot["resilience:broken"]["detail"])
    probes.on_breaker("resilience:ok", CLOSED, OPEN, "failing in real calls")
    probes.probe_all()
    suite.check("an open breaker outranks a probe that happens to pass", probes.state("resilience:ok") is DependencyState.DEGRADED)
    restored = HealthRegistry(persist=False)
    restored.restore()
    suite.check("state is persisted and restored by a new process", restored.state("resilience:broken") is DependencyState.UNAVAILABLE)
    execute("DELETE FROM dependency_health WHERE dependency LIKE %s", ["resilience:%"])
    execute("DELETE FROM dependency_health_events WHERE dependency LIKE %s", ["resilience:%"])

    # ------------------------------------------------------------------
    suite.section("[4] The degradation ladder")
    health = get_health()
    ctx = FakeCtx()
    suite.check("level 1 answers when it can",
                run_ladder(ctx, [Rung(DegradationLevel.FULL, "model", lambda: "full"),
                                 Rung(DegradationLevel.CACHED_RESULT, "cache", lambda: "cached")]) == "full"
                and ctx.degradation is None)

    def model_down():
        raise OrchestrationError("dependency_unavailable", "model refused")

    ctx = FakeCtx()
    answer = run_ladder(ctx, [Rung(DegradationLevel.FULL, "model", model_down),
                              Rung(DegradationLevel.CACHED_RESULT, "cache", lambda: "cached")])
    suite.check("a model failure falls to the cached rung, labelled level 3",
                answer == "cached" and ctx.degradation["level"] == 3 and "model refused" in ctx.degradation["reason"])
    health.set("resilience:embeddings", DependencyState.UNAVAILABLE, "resilience check")
    ctx = FakeCtx()
    called = []
    answer = run_ladder(ctx, [Rung(DegradationLevel.FULL, "semantic", lambda: called.append("semantic") or "x",
                                   requires=("resilience:embeddings",)),
                              Rung(DegradationLevel.CORE_NON_AI, "lexical", lambda: "evidence only")])
    suite.check("a rung whose dependency is known down is skipped without being tried",
                answer == "evidence only" and not called and ctx.degradation["level"] == 4)
    execute("DELETE FROM dependency_health WHERE dependency = %s", ["resilience:embeddings"])
    execute("DELETE FROM dependency_health_events WHERE dependency = %s", ["resilience:embeddings"])
    ctx = FakeCtx()
    err = suite.raises(run_ladder, ctx, [Rung(DegradationLevel.FULL, "model", model_down),
                                         Rung(DegradationLevel.CACHED_RESULT, "cache", lambda: None)])
    suite.check("when no rung can answer: a controlled failure, recorded as level 5",
                isinstance(err, OrchestrationError) and ctx.degradation["level"] == 5)

    def bad_input():
        raise OrchestrationError("invalid_input", "no")

    err = suite.raises(run_ladder, FakeCtx(), [Rung(DegradationLevel.FULL, "model", bad_input),
                                               Rung(DegradationLevel.CACHED_RESULT, "cache", lambda: "cached")])
    suite.check("a non-recoverable error is never papered over by a lower rung",
                isinstance(err, OrchestrationError) and err.code == "invalid_input")

    # Level 2 inside a real model call: a second local model, only if configured.
    reset_breakers()
    seen_models: list[str] = []
    real_stream = adapter._stream_ollama

    def primary_down(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        model = adapter._model_override.get() or settings_.ollama_model
        seen_models.append(model)
        if model == primary:
            raise httpx.ConnectError("Connection refused")
        yield "from "
        yield "the second model"

    adapter._stream_ollama = primary_down
    try:
        settings.llm_local_models = f"{primary},resilience-second:3b"
        h = rm.submit("system.attached", {"tokens": 2, "use_model": True}, suite.tenant)
        collect(rm.stream(h))
        row = suite.wait_status(h.job["id"], {"succeeded", "degraded", "failed"})
        suite.check("with a second local model configured, the call falls to it: DEGRADED at level 2",
                    row["status"] == "degraded" and (row["degradation"] or {}).get("level") == 2
                    and row["result"]["text"] == "from the second model", f"{row['status']} {row['degradation']}")
        suite.check("tried in ladder order", seen_models[:2] == [primary, "resilience-second:3b"], seen_models)
        suite.check("the failure fed the primary model's breaker", len(get_breaker(f"model:{primary}")._failures) >= 1)

        settings.llm_local_models = ""
        reset_breakers()
        seen_models.clear()
        h = rm.submit("system.attached", {"tokens": 2, "use_model": True}, suite.tenant)
        collect(rm.stream(h))
        row = suite.wait_status(h.job["id"], {"succeeded", "degraded", "failed"})
        suite.check("with one model and it down, a classified failure — no second model is assumed",
                    row["status"] == "failed" and row["error_code"] == "dependency_unavailable" and seen_models == [primary],
                    f"{row['status']} {row['error_code']} {seen_models}")
    finally:
        adapter._stream_ollama = real_stream
        settings.llm_local_models = original["llm_local_models"]
        reset_breakers()

    # Research, model down: the evidence without an answer (level 4), never an invented one.
    from Backend.research import service

    case = fetch_one(
        "SELECT s.case_uid FROM legal_semantic_chunks s GROUP BY s.case_uid HAVING count(*) BETWEEN 8 AND 40 "
        "ORDER BY s.case_uid LIMIT 1")["case_uid"]
    real_generate = service._generate
    service._generate = lambda prompt, preset, priority: ("", "model unreachable")
    try:
        _, outcome = rm.run("rag.answer", {"query": "Key Points", "case_uid": case, "facet": "key-points"}, suite.tenant)
    finally:
        service._generate = real_generate
    suite.check("research with the model down answers evidence-only, labelled level 4",
                outcome.get("status") == "degraded" and (outcome.get("degradation") or {}).get("level") == 4
                and not (outcome["result"].get("answer") or "").strip() and outcome["result"].get("evidence"),
                f"{outcome.get('status')} {outcome.get('degradation')}")
    execute("DELETE FROM case_source_versions WHERE case_uid = %s AND created_at > NOW() - INTERVAL '10 minutes' "
            "AND NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.case_uid = %s)", [case, case])

    # ------------------------------------------------------------------
    suite.section("[5] External LLM: configured is never authorized")
    settings.llm_fallback_provider = "groq"
    settings.llm_fallback_url = "https://external.invalid/v1/chat/completions"
    settings.llm_fallback_api_key = "not-a-real-key"
    settings.llm_fallback_model = "external-model"
    settings.external_llm_enabled = False
    set_authorization(None)
    st = governance.status(suite.org)
    suite.check("configured but disabled on the platform: not authorized", st.configured and not st.authorized)
    settings.external_llm_enabled = True
    st = governance.status(suite.org)
    suite.check("platform enabled, but the organisation never authorized it: still not authorized",
                not st.authorized and any("has not authorized" in r for r in st.reasons), st.reasons)
    set_authorization({"enabled": True, "approved_providers": ["groq"], "allowed_data_classes": ["case_data"]})
    suite.check("an authorization that does not say who approved it is not accepted", not governance.status(suite.org).authorized)
    set_authorization({"enabled": True, "approved_providers": ["together"], "allowed_data_classes": ["case_data"],
                       "approved_by": suite.tenant.user_id})
    suite.check("a provider the organisation did not approve is not used", not governance.status(suite.org).authorized)

    sent: list[tuple[str, str]] = []
    real_fallback = adapter._stream_fallback

    def external(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        sent.append((system_prompt, user_prompt))
        yield "external answer"

    def local_down(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        raise httpx.ConnectError("Connection refused")
        yield  # pragma: no cover

    adapter._stream_fallback = external
    adapter._stream_ollama = local_down
    secret_prompt = "Client Ramesh, ramesh@example.com, +91 9876543210, PAN ABCDE1234F, asks about the bail."
    try:
        set_authorization(None)
        reset_breakers()
        h = rm.submit("system.attached", {"tokens": 1, "use_model": True, "prompt": secret_prompt}, suite.tenant)
        collect(rm.stream(h))
        row = suite.wait_status(h.job["id"], {"succeeded", "degraded", "failed"})
        suite.check("local model down, organisation unauthorized: the job fails and NOTHING is sent externally",
                    row["status"] == "failed" and not sent, f"{row['status']} sent={len(sent)}")

        set_authorization({"enabled": True, "approved_providers": ["groq"], "allowed_data_classes": ["case_data"],
                           "redaction_required": True, "approved_by": suite.tenant.user_id,
                           "approved_at": "2026-09-01T00:00:00Z"})
        reset_breakers()
        h = rm.submit("system.attached", {"tokens": 1, "use_model": True, "prompt": secret_prompt + " (authorized)"},
                      suite.tenant)
        collect(rm.stream(h))
        row = suite.wait_status(h.job["id"], {"succeeded", "degraded", "failed"})
        suite.check("authorized: the external rung answers, labelled as a fallback", row["status"] == "degraded"
                    and (row["degradation"] or {}).get("level") == 2 and len(sent) == 1, f"{row['status']} {row['degradation']}")
        outgoing = sent[0][1] if sent else ""
        suite.check("personal identifiers were redacted before the prompt left",
                    "ramesh@example.com" not in outgoing and "9876543210" not in outgoing and "ABCDE1234F" not in outgoing
                    and "[REDACTED_EMAIL]" in outgoing, outgoing)
        transfer = fetch_one("SELECT metadata FROM audit_events WHERE job_id = %s AND event_type = 'EXTERNAL_LLM_TRANSFER'",
                             [h.job["id"]])
        suite.check("and the transfer was audited: provider, data class, redactions, content hash",
                    transfer and transfer["metadata"]["provider"] == "groq" and transfer["metadata"]["redactions"].get("email")
                    and len(transfer["metadata"]["content_sha256"]) == 64, transfer)
    finally:
        adapter._stream_fallback = real_fallback
        adapter._stream_ollama = real_stream
        reset_breakers()

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    for key, value in original.items():
        setattr(settings, key, value)
    from Backend.db import as_jsonb

    execute("UPDATE organizations SET metadata = %s WHERE id = %s", [as_jsonb(org_meta or {}), suite.org])
    cache.invalidate("")
    execute("DELETE FROM dependency_health WHERE dependency LIKE %s OR dependency = %s",
            ["resilience%", "external_llm"])
    suite.finish()
