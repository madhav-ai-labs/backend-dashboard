from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

import httpx

from Backend.config import get_settings
from Backend.llm.scheduler import P0, get_gate

log = logging.getLogger("madhav.llm")

"""
LLM adapter — Research / Drafting / general completion entry point.

CHANGES vs original:
1. Generation options (temperature/top_p/num_predict/repeat_penalty) are now
   actually sent to Ollama. Previously none were set, so Ollama ran on its own
   defaults — typically unbounded output length and a higher temperature than
   you want for factual legal answers. This was a real, silent cause of slow
   + inconsistent generations.
2. System prompt is now style-specific (research / study / case_answer /
   drafting / simplify / notes / summary / brief) instead of a single
   "You are a legal research assistant" framing being reused for every mode,
   including drafting. That framing actively fought against the drafting
   prompt's instructions in the old code path.
3. Added `generate_llm_completion()` / `stream_llm_completion()` — raw
   completion entry points that take a fully-built prompt and do NOT re-wrap
   it in evidence formatting. This fixes the drafting bug where
   `drafting_router.py` passed its own fully-built prompt into
   `generate_llm_answer(query=prompt, evidence=evidence, ...)`, which then
   wrapped that prompt AGAIN inside "Query: {prompt}" and re-appended the
   evidence block a second time — doubling tokens and diluting the drafting
   instructions with generic research-assistant framing.
4. Added real token-level streaming (`stream_llm_answer` / `stream_llm_completion`)
   using Ollama's native `stream: true`, instead of the old pattern of making N
   separate full blocking calls (one per output section).
5. An OpenAI-compatible external provider (Groq / Together / Fireworks / etc.)
   sits behind the same interface. It is NEVER used just because it is
   configured: since request orchestration v3 it is one rung of the model
   ladder, offered only to an organisation that explicitly authorized sending
   case data externally (`llm/governance.py`), with redaction and an audit event
   before anything leaves.
6. Connect timeout is now separate from the read timeout, so an unreachable
   Ollama instance fails in ~10s instead of hanging for the full
   LLM_TIMEOUT_SECONDS.

Public API (backward compatible):
    generate_llm_answer(query, evidence, *, style="research") -> str

New:
    generate_llm_completion(prompt, *, style="drafting", max_tokens=None) -> str
    stream_llm_answer(query, evidence, *, style="research") -> Iterator[str]
    stream_llm_completion(prompt, *, style="drafting", max_tokens=None) -> Iterator[str]
"""


# ---------------------------------------------------------------------------
# Style presets: system prompt + generation defaults per task type.
# ---------------------------------------------------------------------------

class StylePreset:
    __slots__ = ("system_prompt", "num_predict_attr")

    def __init__(self, system_prompt: str, num_predict_attr: str = "llm_num_predict_default"):
        self.system_prompt = system_prompt
        self.num_predict_attr = num_predict_attr


STYLE_PRESETS: dict[str, StylePreset] = {
    "research": StylePreset(
        "You are Madhav, an expert Indian legal research assistant. Answer using ONLY the "
        "evidence provided. Cite evidence items by their bracketed labels (e.g. [E1]). "
        "Do not invent facts, cases, or legal principles that are not present in the evidence.",
        "llm_num_predict_default",
    ),
    "study": StylePreset(
        "You are Madhav, a legal tutor helping a law student understand case law. Explain the "
        "reasoning behind the court's decision, not just the outcome, using only the evidence "
        "provided. Cite specific case labels.",
        "llm_num_predict_default",
    ),
    "study_tutor": StylePreset(
        # Study Mode (study/service.py). Unlike "study" above, this one may explain
        # from what the model knows in general: an explanation of a concept cannot
        # always be built from judgment passages alone. What keeps that honest is
        # not this prompt but the check after it (study/provenance.py): a sentence
        # with no source label is shown to the reader as unverified, and one that
        # names a judgment, cites or quotes without a label is removed.
        "You are Madhav, a careful tutor of Indian law. Explain clearly and accurately, for "
        "understanding. Where a numbered source supports a sentence, end that sentence with the "
        "source's label, such as [E1]. A sentence you write from general knowledge carries no "
        "label and will be shown to the reader as unverified: in such a sentence never name a "
        "judgment, never give a citation, and never put words in quotation marks. Never invent a "
        "case, a citation, a quotation, a date, a section number or the wording of a statute. If "
        "you do not know, or the sources do not say, say so plainly.",
        "llm_num_predict_default",
    ),
    "case_answer": StylePreset(
        "You are Madhav, an expert Indian legal case explainer. The user is asking about a "
        "specific case. Ground your answer ONLY in that case's facts, judgment, and order as "
        "given in the evidence. Explain what happened, what was decided, and why.",
        "llm_num_predict_default",
    ),
    "case_analysis": StylePreset(
        "You are Madhav, preparing a case-intelligence note for an Indian advocate. "
        "Use ONLY the supplied paragraphs from the selected case. Do not use legal knowledge, "
        "other cases, or assumptions to fill gaps. Every factual or legal proposition must end "
        "with one or more supplied evidence labels such as [E1]. If the requested point is not "
        "stated or cannot fairly be inferred from the supplied paragraphs, say exactly: "
        "'Not stated in the available case material.' Do not mention internal IDs. Be concise, "
        "precise, professionally neutral, and source-near: do not add explanatory labels or "
        "characterisations that the source does not use.",
        "llm_num_predict_case_analysis",
    ),
    "research_preset": StylePreset(
        # Architecture doc section 17, plus the section 20 grounding rule. Used
        # by Research Mode, which hands over a fully-built evidence package --
        # so this goes through generate_llm_completion, not generate_llm_answer.
        "You are Madhav, an Indian legal research assistant analysing ONE identified "
        "judgment. Use the supplied judgment evidence as the primary factual source. "
        "Do not invent facts, holdings, citations, quotations, page numbers or "
        "procedural history. Do not attribute an argument to the Court: keep party "
        "arguments, the court's reasoning, the majority opinion, any concurring or "
        "dissenting opinion, and the final holding clearly distinct from one another. "
        "Where you offer analysis that goes beyond what the judgment expressly states, "
        "label it as analysis so it cannot be read as a judicial finding. End every "
        "proposition with the label of the evidence supporting it, such as [E1]. If the "
        "evidence is insufficient, say so explicitly rather than filling the gap.",
        "llm_num_predict_case_analysis",
    ),
    "metadata_verification": StylePreset(
        # Research Mode Phase 2 self-healing (healing/detector.py). Asked only
        # about fields the deterministic checks could not settle, and every value
        # it returns is re-checked against the judgment text before it can
        # become even a proposal -- so the prompt's job is to make the model
        # quote, not to make it trustworthy.
        "You verify the metadata recorded for ONE Indian court judgment against the "
        "judgment's own opening and closing text. Use ONLY the supplied evidence. "
        "Never guess, never use outside knowledge, and never repair a value the "
        "evidence does not state. For every field you are asked about, copy the exact "
        "words from the evidence that support your verdict. If the evidence does not "
        "settle a field, say cannot_determine. Respond with a single JSON object and "
        "nothing else.",
        "llm_num_predict_default",
    ),
    "matter_reading": StylePreset(
        # CaseSpace (casespace/extraction.py). Like metadata verification, the
        # prompt's job is to make the model quote: every line it returns is
        # checked against the passage it names before anything is recorded.
        "You read ONE document from a lawyer's case file and report only what it expressly "
        "states. Use ONLY the supplied passages. Never guess, never infer, never use outside "
        "knowledge, and never complete something the document leaves out. For everything you "
        "report, copy the exact words from the passage that state it. If the document does not "
        "state something, leave it out. Answer only in the line format you are asked for, with "
        "no explanation before or after.",
        "llm_num_predict_default",
    ),
    "simplify": StylePreset(
        "You are Madhav, explaining Indian law to someone with no legal background. Use plain, "
        "simple language. If you must use a legal term, explain it immediately. Keep it short "
        "and practical, grounded only in the evidence provided.",
        "llm_num_predict_default",
    ),
    "notes": StylePreset(
        "You are Madhav, creating structured study notes from the evidence provided. Format with "
        "`##` headings per concept: key principle, which case established it, why it matters. "
        "Be concise.",
        "llm_num_predict_default",
    ),
    "brief": StylePreset(
        "You are a senior legal analyst writing a structured case intelligence brief. Use the "
        "exact section headings requested, refer to paragraph numbers where helpful, and stay "
        "grounded only in the material provided.",
        "llm_num_predict_brief",
    ),
    # ⚠️ Three of this prompt's sentences used to contradict the drafting
    # prompt the product builds around it, and the model was left to choose.
    #
    # It said "court-ready", which is on the claims register's forbidden list --
    # the product instructing the model to aim at the one claim the product may
    # not make. The register's scan never caught it because that scan covers
    # text a user sees, and this is an instruction to a model.
    #
    # Worse, it forbade "placeholder markers such as [Insert] or other bracketed
    # filler text" and told the model to OMIT an unknown fact. Phase 18 does the
    # opposite on purpose: `drafting/particulars.py` hands over a verification
    # clause reading "[AGE NOT PROVIDED]", and an unanswered question must come
    # back as "[NOT CONFIRMED]". A blank is the finished answer, because the
    # lawyer will see it; an omission is silent, and a verification clause with
    # the age left out is malformed rather than honest. Whichever instruction a
    # model obeyed, the other was being disobeyed.
    "drafting": StylePreset(
        "You are drafting an Indian legal pleading for an advocate to read, settle and file. "
        "Return only the final pleading text in plain, professional legal form. Do not include "
        "preambles, AI commentary, or explanation. Where the request supplies a bracketed "
        "placeholder, reproduce it exactly: it marks a particular nobody has given you and it is "
        "the finished answer, not filler to replace. Do not invent a value to fill one, and do not "
        "invent a bracketed marker the request did not give you. If a fact is not known and no "
        "placeholder is supplied for it, leave the point out rather than inventing it.",
        "llm_num_predict_drafting",
    ),
}

_DEFAULT_STYLE = "research"


def _preset(style: str) -> StylePreset:
    return STYLE_PRESETS.get((style or "").strip().lower(), STYLE_PRESETS[_DEFAULT_STYLE])


# ---------------------------------------------------------------------------
# Evidence formatting (used by generate_llm_answer / stream_llm_answer only —
# NOT used for raw completions, which take an already-built prompt).
# ---------------------------------------------------------------------------

def _format_evidence_block(evidence: list[dict[str, Any]]) -> str:
    if not evidence:
        return "<no evidence provided>"
    lines = []
    for idx, item in enumerate(evidence[:8], start=1):
        label = item.get("evidence_id") or f"item_{idx}"
        title = item.get("case_title") or item.get("case_uid") or "Unknown case"
        court = item.get("court_name") or "Unknown court"
        year = item.get("judgment_year") or "Unknown year"
        citation = item.get("citation") or "No citation available"
        paragraph = item.get("paragraph_number")
        para_label = f", para {paragraph}" if paragraph else ""
        text = _compact_evidence_text(item.get("text") or item.get("para_text") or "")
        lines.append(f"[{label}] {title} ({court}, {year}{para_label}; {citation}): {text}")
    return "\n".join(lines)


def _compact_evidence_text(text: str, *, limit: int = 3_200) -> str:
    """Fit OCR mega-paragraphs into a useful local-model context window.

    Court PDFs are sometimes ingested as a single paragraph spanning many
    pages.  The opening identifies the matter; the closing usually contains
    the finding or operative order.  Keeping both is more useful than feeding
    pages of appearances and avoids multi-minute local inference.
    """
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    marker = "\n[… middle of source paragraph omitted for length …]\n"
    content_budget = max(2, limit - len(marker))
    opening_length = min(700, max(1, content_budget // 3))
    closing_length = content_budget - opening_length
    opening = cleaned[:opening_length]
    closing = cleaned[-closing_length:] if closing_length else ""
    return f"{opening}{marker}{closing}"


def _build_evidence_prompt(query: str, evidence: list[dict[str, Any]]) -> str:
    from Backend.llm import prompt_safety

    return (
        "Answer the query using only the evidence provided below. Do not invent facts or make "
        "claims not supported by the evidence.\n\n"
        f"{prompt_safety.RULE}\n\n"
        "Evidence:\n"
        f"{prompt_safety.fence(_format_evidence_block(evidence), 'evidence')}\n\n"
        f"Query: {query}\n\n"
        "Provide a concise answer and cite evidence items by their labels if relevant."
    )


# ---------------------------------------------------------------------------
# Ollama transport
# ---------------------------------------------------------------------------

def _ollama_timeout(settings: Any, *, read_override: int | None = None) -> httpx.Timeout:
    read = read_override if read_override is not None else settings.llm_timeout_seconds
    connect = settings.llm_connect_timeout_seconds
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _num_predict(settings: Any, preset: StylePreset, max_tokens: int | None) -> int:
    if max_tokens is not None:
        return int(max_tokens)
    return int(getattr(settings, preset.num_predict_attr, settings.llm_num_predict_default))


def _num_ctx(settings: Any) -> int:
    """The window this request may use. ⚠️ Without it Ollama applies its own
    default of 4,096 and cuts anything longer without saying so -- which is the
    whole of report 3's M1. `getattr` because the check suites pass settings
    doubles that predate the field."""
    return int(getattr(settings, "llm_num_ctx", 8192) or 8192)


def _ollama_options(settings: Any, preset: StylePreset, max_tokens: int | None) -> dict[str, Any]:
    return {
        "temperature": settings.llm_temperature,
        "top_p": settings.llm_top_p,
        "repeat_penalty": settings.llm_repeat_penalty,
        "num_predict": _num_predict(settings, preset, max_tokens),
        # The window, stated. Everything in `llm/budget.py` is about fitting
        # inside it rather than letting the runtime decide what to discard.
        "num_ctx": _num_ctx(settings),
    }


#: The local model a routed call targets (orchestration's model ladder). A
#: contextvar rather than a parameter so the transport signatures — which the
#: check suites replace with fakes — stay exactly as they were.
_model_override: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_model_override", default=None)

#: Usage reported by the last Ollama response on this thread:
#: (prompt_eval_count, eval_count, total_duration_ms).
_usage = threading.local()


def _set_usage(body: Any) -> None:
    if isinstance(body, dict) and ("eval_count" in body or "prompt_eval_count" in body):
        _usage.last = (int(body.get("prompt_eval_count") or 0), int(body.get("eval_count") or 0),
                       int((body.get("total_duration") or 0) / 1_000_000))


def _take_usage() -> tuple[int, int, int] | None:
    last = getattr(_usage, "last", None)
    _usage.last = None
    return last


def _peek_usage() -> tuple[int, int, int] | None:
    """The same reading, left in place for `_record` to bill."""
    return getattr(_usage, "last", None)


@contextmanager
def _using_model(model: str | None) -> Iterator[None]:
    token = _model_override.set(model)
    try:
        yield
    finally:
        _model_override.reset(token)


def _ollama_payload(settings: Any, system_prompt: str, user_prompt: str, *, stream: bool, preset: StylePreset, max_tokens: int | None) -> dict[str, Any]:
    model = (_model_override.get() or settings.ollama_model).strip()
    if not model:
        raise RuntimeError("OLLAMA_MODEL is required when using the Ollama provider")
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": stream,
        # Qwen3 enables a separate reasoning channel by default.  When that
        # channel consumes the generation budget, `message.content` can be
        # empty even though Ollama reports a successful request.  The API
        # supports this flag for Qwen3 and safely ignores it for models that
        # do not expose thinking mode.
        "think": False,
        "options": _ollama_options(settings, preset, max_tokens),
    }


def _parse_ollama_response(data: Any) -> str:
    if isinstance(data, dict):
        native_text = data.get("response")
        if isinstance(native_text, str) and native_text.strip():
            return native_text.strip()

        message = data.get("message")
        if isinstance(message, dict):
            text = message.get("content") or message.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()

        results = data.get("results") or data.get("output") or data.get("outputs")
        if isinstance(results, list) and results:
            first = results[0]
            if isinstance(first, dict):
                value = first.get("value") or first.get("output")
                if isinstance(value, dict):
                    text = value.get("text") or value.get("content")
                    if isinstance(text, str):
                        return text.strip()
                if isinstance(first.get("text"), str):
                    return first["text"].strip()
                if isinstance(first.get("content"), str):
                    return first["content"].strip()
            elif isinstance(first, str):
                return first.strip()

        if isinstance(data.get("choices"), list) and data["choices"]:
            choice = data["choices"][0]
            if isinstance(choice, dict):
                message = choice.get("message") or choice.get("delta")
                if isinstance(message, dict):
                    text = message.get("content") or message.get("text") or message.get("reasoning")
                    if isinstance(text, str) and text.strip():
                        return text.strip()
                if isinstance(choice.get("text"), str) and choice["text"].strip():
                    return choice["text"].strip()

        if isinstance(data.get("text"), str) and data["text"].strip():
            return data["text"].strip()

    raise RuntimeError("Unexpected Ollama response format")


def _call_ollama_blocking(settings: Any, system_prompt: str, user_prompt: str, *, preset: StylePreset, max_tokens: int | None) -> str:
    base_url = settings.ollama_url.rstrip("/")
    payload = _ollama_payload(settings, system_prompt, user_prompt, stream=False, preset=preset, max_tokens=max_tokens)
    try:
        with httpx.Client(timeout=_ollama_timeout(settings)) as client:
            response = client.post(f"{base_url}/api/chat", json=payload)
            response.raise_for_status()
            body = response.json()
            _set_usage(body)
            return _parse_ollama_response(body)
    except httpx.HTTPError:
        log.exception("Ollama /api/chat request failed")
        raise


def _stream_ollama(settings: Any, system_prompt: str, user_prompt: str, *, preset: StylePreset, max_tokens: int | None) -> Iterator[str]:
    base_url = settings.ollama_url.rstrip("/")
    payload = _ollama_payload(settings, system_prompt, user_prompt, stream=True, preset=preset, max_tokens=max_tokens)
    with httpx.Client(timeout=_ollama_timeout(settings)) as client:
        with client.stream("POST", f"{base_url}/api/chat", json=payload) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                message = chunk.get("message") if isinstance(chunk, dict) else None
                token = ""
                if isinstance(message, dict):
                    token = message.get("content") or ""
                elif isinstance(chunk, dict):
                    token = chunk.get("response") or ""
                if token:
                    yield token
                if isinstance(chunk, dict) and chunk.get("done"):
                    _set_usage(chunk)
                    break


# ---------------------------------------------------------------------------
# OpenAI-compatible external provider (Groq / Together / Fireworks / etc.)
# Reached only through the orchestration ladder, and only for an organisation
# whose authorization `llm/governance.py` verifies on every call.
# ---------------------------------------------------------------------------

def _fallback_configured(settings: Any) -> bool:
    return bool(settings.llm_fallback_provider and settings.llm_fallback_url and settings.llm_fallback_api_key and settings.llm_fallback_model)


def _fallback_timeout(settings: Any) -> httpx.Timeout:
    read = settings.llm_fallback_timeout_seconds
    return httpx.Timeout(connect=min(10, read), read=read, write=read, pool=min(10, read))


def _fallback_headers(settings: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.llm_fallback_api_key}", "Content-Type": "application/json"}


def _call_fallback_blocking(settings: Any, system_prompt: str, user_prompt: str, *, preset: StylePreset, max_tokens: int | None) -> str:
    num_predict = max_tokens if max_tokens is not None else getattr(settings, preset.num_predict_attr, settings.llm_num_predict_default)
    payload = {
        "model": settings.llm_fallback_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": num_predict,
        "temperature": settings.llm_temperature,
        "stream": False,
    }
    with httpx.Client(timeout=_fallback_timeout(settings)) as client:
        response = client.post(settings.llm_fallback_url, headers=_fallback_headers(settings), json=payload)
        response.raise_for_status()
        data = response.json()
        choices = data.get("choices") or []
        if choices:
            return (choices[0].get("message", {}) or {}).get("content", "").strip()
    raise RuntimeError("Unexpected fallback provider response format")


def _stream_fallback(settings: Any, system_prompt: str, user_prompt: str, *, preset: StylePreset, max_tokens: int | None) -> Iterator[str]:
    num_predict = max_tokens if max_tokens is not None else getattr(settings, preset.num_predict_attr, settings.llm_num_predict_default)
    payload = {
        "model": settings.llm_fallback_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": num_predict,
        "temperature": settings.llm_temperature,
        "stream": True,
    }
    with httpx.Client(timeout=_fallback_timeout(settings)) as client:
        with client.stream("POST", settings.llm_fallback_url, headers=_fallback_headers(settings), json=payload) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line or not line.startswith("data: "):
                    continue
                raw = line[len("data: "):]
                if raw.strip() == "[DONE]":
                    break
                try:
                    evt = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                choices = evt.get("choices") or []
                if choices:
                    token = (choices[0].get("delta") or {}).get("content") or ""
                    if token:
                        yield token


# ---------------------------------------------------------------------------
# Provider dispatch — the one place the gate is taken and a model is chosen
# ---------------------------------------------------------------------------

def _job():
    """The orchestration job this call belongs to, if any."""
    try:
        from Backend.orchestration.runtime import current
    except Exception:  # pragma: no cover - orchestration unavailable
        return None
    return current()


class _Route:
    __slots__ = ("provider", "model", "dependency", "level")

    def __init__(self, provider: str, model: str, dependency: str, level: int = 1):
        self.provider = provider
        self.model = model
        self.dependency = dependency
        self.level = level


def _routes(settings: Any, ctx: Any) -> list[Any]:
    provider = (settings.llm_provider or "ollama").strip().lower()
    if provider != "ollama":
        raise RuntimeError(f"Unsupported primary LLM provider: {settings.llm_provider}")
    from Backend.llm import governance

    if ctx is None:
        if governance.matter_marker(None) is not None:
            # A matter's content was rendered into a prompt with no job around
            # it: nothing authorized the work, nothing would record it.
            raise PermissionError("A matter's content is sent to a model only inside a job.")
        # Outside a job (a script, a check): the configured local model, nothing
        # else. No external provider is ever reachable from here.
        model = settings.ollama_model.strip()
        return [_Route("ollama", model, f"model:{model}")]
    targets = ctx.model_targets()
    marker = governance.matter_marker(ctx)
    if marker is not None or getattr(ctx.op, "matter_content", governance.MATTER_NONE) != governance.MATTER_NONE:
        # This job carries a matter's content. Decide where it may go before any
        # external rung is offered, rather than relying on the transfer refusing.
        routing = governance.route(ctx.tenant, ctx.payload, operation=ctx.op, marker=marker)
        ctx.matter_routing = routing
        if routing.local_only:
            local = [t for t in targets if t.provider != "external"]
            if not local:
                raise _matter_refusal(ctx)
            targets = local
    if not targets:
        from Backend.orchestration.contracts import OrchestrationError

        raise OrchestrationError(
            "dependency_unavailable",
            "No AI model is available right now (the local model is down or unhealthy).",
            retry_after_s=30.0, data={"dependency": "ollama"},
        )
    return targets


@contextmanager
def _slot(ctx: Any, priority: int | None, style: str) -> Iterator[None]:
    """The model gate, ordered by the job's priority, rank and fair-share tags."""
    gate = get_gate()
    if ctx is None:
        with gate.acquire(P0 if priority is None else priority, label=style):
            yield
        return
    from Backend.orchestration import control_plane
    from Backend.orchestration.fairness import get_fair_share

    tenant = ctx.tenant
    fair = get_fair_share()
    tags = fair.tag("gate", organization_id=tenant.organization_id, user_key=tenant.user_key,
                    cost=ctx.profile.work_units, weight=control_plane.plan_weight(tenant.plan_type))
    with gate.acquire(ctx.gate_priority, label=f"{ctx.op.name}:{style}", rank=ctx.gate_rank,
                      fair_tags=(tags.org_tag, tags.user_tag), organization_id=tenant.organization_id,
                      owner=ctx.job_uid):
        fair.served("gate", tags, organization_id=tenant.organization_id)
        yield


def _breaker(ctx: Any, route: Any):
    if ctx is None:
        return None
    from Backend.orchestration.breakers import get_breaker

    return get_breaker(route.dependency)


def _record(ctx: Any, route: Any, started: float, *, provider: str) -> None:
    usage = _take_usage()
    if ctx is None:
        return
    from Backend.orchestration import cost

    elapsed_ms = int((time.monotonic() - started) * 1000)
    tokens_in, tokens_out, latency = usage or (0, 0, elapsed_ms)
    cost.record_call(model=route.model, provider=provider, tokens_in=tokens_in, tokens_out=tokens_out,
                     latency_ms=latency or elapsed_ms)


def _degrade_for(ctx: Any, route: Any, reasons: list[str]) -> None:
    if ctx is None or int(route.level) <= 1:
        return
    ctx.degrade(route.level, "; ".join(reasons) or f"answered by {route.model}")


def _guard_runaway(ctx: Any, user_prompt: str) -> None:
    """§20: stop a loop before it spends the model — the same prompt hammered by one
    caller, or a session whose prompt keeps growing. Platform work (healing) is
    exempt: its retries are the queue's business, with backoff."""
    if ctx is None or ctx.tenant.system:
        return
    from Backend.orchestration.breakers import context_growth, repeated_prompts

    repeated_prompts().check_and_record(ctx.tenant.user_key, user_prompt)
    context_growth().check_and_record(f"{ctx.tenant.user_key}:{ctx.op.name}", len(user_prompt))


def _external_prompts(ctx: Any, system_prompt: str, user_prompt: str) -> tuple[str, str]:
    from Backend.llm import governance
    from Backend.orchestration.breakers import cost_velocity

    cost_velocity().check(ctx.tenant.organization_id)  # paid calls only

    # The data class comes from the resource this job is working on, resolved
    # from the database — so a confidential or privileged draft is governed as
    # what it is, not as ordinary case data.
    marker = governance.matter_marker(ctx)
    if marker is not None or getattr(ctx.op, "matter_content", governance.MATTER_NONE) != governance.MATTER_NONE:
        # Decided again here, at the moment of sending: access or policy may
        # have changed since the ladder was built.
        routing = governance.route(ctx.tenant, ctx.payload, operation=ctx.op, marker=marker)
        return governance.prepare_transfer(ctx.tenant, system_prompt, user_prompt, operation=ctx.op.name,
                                           job_id=ctx.job.get("id"), routing=routing)
    return governance.prepare_transfer(ctx.tenant, system_prompt, user_prompt, operation=ctx.op.name,
                                       job_id=ctx.job.get("id"),
                                       data_class=governance.data_class_for_job(ctx.payload))


def _fit_to_window(settings: Any, preset: StylePreset, system_prompt: str, user_prompt: str,
                   max_tokens: int | None) -> tuple[str, str]:
    """Shorten the prompt to what the local model can read, or refuse to send it.

    ⚠️ This runs ONCE, before the ladder, and the trimmed prompt then goes to
    every route including an external one. That is deliberate on this
    deployment: the local model is always the first rung, matter content may
    reach no other, and one prompt per request is one thing to reason about
    rather than a different prompt per model. A deployment that routinely
    answers from a large external window would want this per route instead.

    The refusal is `invalid_input` and not `dependency_unavailable`: nothing is
    wrong with the model, and sending the same request again will not help.
    """
    from Backend.llm import budget
    from Backend.orchestration.contracts import OrchestrationError

    result = budget.shorten(system_prompt, user_prompt,
                        window=_num_ctx(settings), reserve=_num_predict(settings, preset, max_tokens))
    if result.trimmed:
        log.warning("Prompt trimmed to fit %s tokens: %s", result.budget, " ".join(result.dropped))
    if not result.fits:
        raise OrchestrationError("invalid_input", result.reason + " Nothing was sent to the model.",
                                 data={"prompt_tokens_estimated": result.estimated,
                                       "prompt_tokens_budget": result.budget,
                                       "dropped": list(result.dropped)})
    return result.system_prompt, result.user_prompt


def _refuse_if_cut(system_prompt: str, user_prompt: str) -> None:
    """A request the runtime cut is a failure, not an answer (report 3, M1 fix 3).

    The estimate that let this prompt through is an estimate. Ollama reports
    what it really read, so when that is below what the text could possibly be,
    material went missing on the way in and the answer rests on a fraction of
    the papers -- the "PETITIONER: [NAME]" draft was produced exactly this way,
    and was returned as an ordinary success.

    ⛔ Do not soften this into a warning beside the answer. An answer built on a
    quarter of a matter's documents, with no way to say which quarter, is not a
    worse answer; it is one whose relationship to the papers is unknown.
    """
    from Backend.llm import budget
    from Backend.orchestration.contracts import OrchestrationError

    usage = _peek_usage()
    if usage is None or not budget.was_cut(usage[0], system_prompt, user_prompt):
        return
    # Two numbers, named here rather than computed inside the calls below.
    # `logging_check` scans for a logger handed anything called a prompt and
    # cannot see that `floor_tokens` returns a count -- and it is right not to
    # trust the call site, because the next edit to this line might not.
    read, least = usage[0], budget.floor_tokens(system_prompt + user_prompt)
    log.error("The model read %s tokens of a request that cannot be fewer than %s: it was cut.",
              read, least)
    raise OrchestrationError(
        "invalid_input",
        "The model read only part of this request, so the result would not have rested on all of "
        "the material. It was discarded rather than returned. Narrowing what the request covers "
        "will let it through.",
        data={"prompt_tokens_read": read, "prompt_tokens_minimum": least})


def _no_model(reasons: list[str]) -> Exception:
    from Backend.orchestration.contracts import OrchestrationError

    return OrchestrationError("dependency_unavailable", "No AI model is available right now. " + "; ".join(reasons),
                              retry_after_s=30.0, data={"dependency": "ollama"})


def _matter_refusal(ctx: Any) -> Exception | None:
    """The failure for a job whose matter content could only be processed here,
    once every local model has been tried. It says what happened and what did
    not: a bare "service unavailable" would leave a lawyer wondering whether
    their client's documents had gone somewhere else instead."""
    routing = getattr(ctx, "matter_routing", None) if ctx is not None else None
    if routing is None or not routing.local_only:
        return None
    from Backend.orchestration.contracts import OrchestrationError

    # A matter's content, or (with no matter behind it) what a person supplied themselves.
    what = "this matter's content" if routing.matter_id is not None else "what you supplied"
    return OrchestrationError(
        "dependency_unavailable",
        f"The model on this deployment is not available right now, and {what} is not sent to an "
        "external one (" + "; ".join(routing.reasons) + "). Nothing was sent. Try again shortly.",
        retry_after_s=30.0, data={"dependency": "ollama", "matter_content": True, "reasons": list(routing.reasons)},
    )


def _is_job_control(exc: BaseException) -> bool:
    """Cancellation and deadlines stop the ladder; they are not model failures."""
    return type(exc).__name__ == "JobCancelled" or getattr(exc, "code", None) in ("timeout", "cancelled")


def _generate_text(system_prompt: str, user_prompt: str, *, style: str, max_tokens: int | None, priority: int | None = None) -> str:
    settings = get_settings()
    preset = _preset(style)
    ctx = _job()
    routes = _routes(settings, ctx)
    # The growth breaker reads what the caller built, before any trimming of ours.
    _guard_runaway(ctx, user_prompt)
    system_prompt, user_prompt = _fit_to_window(settings, preset, system_prompt, user_prompt, max_tokens)
    reasons: list[str] = []
    last_error: Exception | None = None

    # One slot for the whole ladder: nothing reaches any model without the gate.
    with _slot(ctx, priority, style):
        for route in routes:
            breaker = _breaker(ctx, route)
            if breaker is not None and not breaker.allow():
                reasons.append(f"{route.model} skipped: circuit open")
                continue
            started = time.monotonic()
            _take_usage()
            try:
                if route.provider == "external":
                    ext_system, ext_user = _external_prompts(ctx, system_prompt, user_prompt)
                    text = _call_fallback_blocking(settings, ext_system, ext_user, preset=preset, max_tokens=max_tokens)
                else:
                    with _using_model(route.model if ctx is not None else None):
                        text = _call_ollama_blocking(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)
            except PermissionError as exc:
                reasons.append(str(exc))
                last_error = exc
                continue
            except Exception as exc:
                if ctx is None or _is_job_control(exc):
                    raise
                if breaker is not None:
                    breaker.record_failure(f"{type(exc).__name__}: {exc}"[:300])
                reasons.append(f"{route.model} failed: {type(exc).__name__}")
                last_error = exc
                log.warning("Model %s failed (%s); trying the next configured model if any.", route.model, exc)
                continue
            # ⚠️ Outside the try on purpose. A cut prompt is not this model
            # failing -- the breaker must not record it, and the next model
            # down the ladder would be given the same prompt and cut it too.
            _refuse_if_cut(system_prompt, user_prompt)
            if breaker is not None:
                breaker.record_success()
            _record(ctx, route, started, provider=route.provider)
            _degrade_for(ctx, route, reasons)
            return text
    refusal = _matter_refusal(ctx)
    if refusal is not None:
        raise refusal from last_error
    if last_error is not None and not isinstance(last_error, PermissionError):
        raise last_error
    raise _no_model(reasons)


def _stream_text(system_prompt: str, user_prompt: str, *, style: str, max_tokens: int | None, priority: int | None = None) -> Iterator[str]:
    settings = get_settings()
    preset = _preset(style)
    ctx = _job()
    routes = _routes(settings, ctx)
    _guard_runaway(ctx, user_prompt)
    system_prompt, user_prompt = _fit_to_window(settings, preset, system_prompt, user_prompt, max_tokens)

    # ⚠️ The slot is held for as long as the stream is open, and released in the
    # context manager's `finally` — which runs when the generator finishes, when
    # the consumer closes it, or when it is garbage-collected. An abandoned stream
    # therefore cannot pin the model. Nothing is acquired until the first token
    # is requested, because a generator body does not start until then.
    with _slot(ctx, priority, style):
        yield from _stream_routes(settings, ctx, routes, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)


def _stream_routes(settings: Any, ctx: Any, routes: list[Any], system_prompt: str, user_prompt: str, *, preset: StylePreset, max_tokens: int | None) -> Iterator[str]:
    reasons: list[str] = []
    last_error: Exception | None = None
    for route in routes:
        breaker = _breaker(ctx, route)
        if breaker is not None and not breaker.allow():
            reasons.append(f"{route.model} skipped: circuit open")
            continue
        started = time.monotonic()
        _take_usage()
        yielded_any = False
        try:
            if route.provider == "external":
                ext_system, ext_user = _external_prompts(ctx, system_prompt, user_prompt)
                source = _stream_fallback(settings, ext_system, ext_user, preset=preset, max_tokens=max_tokens)
                override = None
            else:
                source = _stream_ollama(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)
                override = route.model if ctx is not None else None
            try:
                while True:
                    # The override must be in force while the transport runs,
                    # which for a generator is each time it is resumed.
                    with _using_model(override):
                        token = next(source, None)
                    if token is None:
                        break
                    if ctx is not None:
                        # An explicit cancel stops generation between tokens, and
                        # closing the stream stops Ollama spending the GPU on it.
                        ctx.checkpoint(heartbeat_only=True)
                    if not yielded_any:
                        yielded_any = True
                        _degrade_for(ctx, route, reasons)
                    yield token
            finally:
                close = getattr(source, "close", None)
                if close:
                    close()
        except PermissionError as exc:
            reasons.append(str(exc))
            last_error = exc
            continue
        except Exception as exc:
            if ctx is not None and _is_job_control(exc):
                raise
            if breaker is not None:
                breaker.record_failure(f"{type(exc).__name__}: {exc}"[:300])
            if yielded_any:
                # Output already reached the caller — never restart another model
                # on top of it (it would duplicate content). Surface it inline.
                log.warning("LLM stream failed mid-stream: %s: %s", type(exc).__name__, exc)
                # The marker is what callers look for; the words after it are
                # shown to the user, so they are ours and not the provider's.
                yield "\n\n[generation interrupted: the model stopped responding]"
                return
            if ctx is None:
                raise
            reasons.append(f"{route.model} failed: {type(exc).__name__}")
            last_error = exc
            log.warning("Model %s failed before its first token (%s); trying the next configured model if any.", route.model, exc)
            continue
        # ⚠️ The stream is finished and its tokens have already reached the
        # caller, so this raises after the fact rather than instead. That is
        # still right: the job fails, and a draft assembled from a cut prompt is
        # not saved. The alternative -- the inline "[generation interrupted]"
        # marker above -- would leave it saved with a note beside it.
        _refuse_if_cut(system_prompt, user_prompt)
        if breaker is not None:
            breaker.record_success()
        _record(ctx, route, started, provider=route.provider)
        return
    refusal = _matter_refusal(ctx)
    if refusal is not None:
        raise refusal from last_error
    if last_error is not None and not isinstance(last_error, PermissionError):
        raise last_error
    raise _no_model(reasons)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_llm_answer(query: str, evidence: list[dict[str, Any]], *, style: str = "research", priority: int | None = None) -> str:
    """Evidence-grounded answer generation. Backward-compatible entry point."""
    preset = _preset(style)
    user_prompt = _build_evidence_prompt(query, evidence)
    return _generate_text(preset.system_prompt, user_prompt, style=style, max_tokens=None, priority=priority)


def stream_llm_answer(query: str, evidence: list[dict[str, Any]], *, style: str = "research", priority: int | None = None) -> Iterator[str]:
    """Evidence-grounded answer generation, streamed token-by-token."""
    preset = _preset(style)
    user_prompt = _build_evidence_prompt(query, evidence)
    yield from _stream_text(preset.system_prompt, user_prompt, style=style, max_tokens=None, priority=priority)


def generate_llm_completion(prompt: str, *, style: str = "drafting", max_tokens: int | None = None, priority: int | None = None) -> str:
    """Raw completion for callers that build their own complete prompt (e.g. drafting).

    Unlike generate_llm_answer(), this does NOT re-wrap the prompt in evidence
    formatting or a "Query: ..." template — it sends exactly what you give it,
    under the given style's system prompt.

    Inside an orchestration job the gate priority is the job's, computed by the
    platform (§14), and a `priority` passed here is ignored. Outside one it
    defaults to P0.
    """
    preset = _preset(style)
    return _generate_text(preset.system_prompt, prompt, style=style, max_tokens=max_tokens, priority=priority)


def stream_llm_completion(prompt: str, *, style: str = "drafting", max_tokens: int | None = None, priority: int | None = None) -> Iterator[str]:
    """Raw completion, streamed token-by-token. See generate_llm_completion()."""
    preset = _preset(style)
    yield from _stream_text(preset.system_prompt, prompt, style=style, max_tokens=max_tokens, priority=priority)


class ModelYielded(RuntimeError):
    """Background generation stopped to let a more important request run.

    Not a failure. The caller should put its job back in the queue without
    counting an attempt: the work was interrupted by the scheduler doing its
    job, and will be retried whole when the model is free again.
    """


def generate_background_completion(prompt: str, *, style: str, priority: int | Callable[[], int],
                                   max_tokens: int | None = None) -> str:
    """A complete answer for work nobody is waiting on — one that gets out of the way.

    Ollama cannot be pre-empted mid-generation, so this streams and checks the
    scheduler between tokens. The moment a better-priority request is waiting,
    it closes the stream — releasing the slot — and raises `ModelYielded`. So a
    lawyer's request waits behind a healing check only until its next token (or,
    at the very start, until the model has read the prompt), never for a whole
    generation.

    `priority` may be a callable, read at every token: background work a lawyer
    has since asked for is promoted while it runs, and from then on it no longer
    yields to the requests it now outranks.

    Partial output is discarded, never returned: half a verification verdict is
    worse than none.
    """
    gate = get_gate()
    current = priority if callable(priority) else (lambda: priority)
    stream = stream_llm_completion(prompt, style=style, max_tokens=max_tokens, priority=current())
    parts: list[str] = []
    try:
        for token in stream:
            if gate.should_yield(current()):
                raise ModelYielded(f"yielded to a higher-priority request after {len(parts)} tokens")
            parts.append(token)
    finally:
        # Closing runs the stream's `finally`, which is what releases the slot.
        stream.close()
    return "".join(parts)
