from __future__ import annotations

import json
import logging
from typing import Any, Iterator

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
5. Added an optional OpenAI-compatible fallback provider (Groq / Together /
   Fireworks / etc.). Disabled by default — only activates if
   LLM_FALLBACK_PROVIDER is configured in settings. This ports the *capability*
   of failover from the MVP backend without hardcoding a specific vendor.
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
    "drafting": StylePreset(
        "You are drafting a court-ready Indian legal pleading intended for judicial presentation. "
        "Return only the final pleading text in plain, professional legal form. Do not include "
        "preambles, AI commentary, or explanation. Do not use placeholder markers such as "
        "[Insert] or other bracketed filler text. If a fact is not known, omit it rather than "
        "inventing it.",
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
    return (
        "Answer the query using only the evidence provided below. Do not invent facts or make "
        "claims not supported by the evidence.\n\n"
        "Evidence:\n"
        f"{_format_evidence_block(evidence)}\n\n"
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


def _ollama_options(settings: Any, preset: StylePreset, max_tokens: int | None) -> dict[str, Any]:
    num_predict = max_tokens if max_tokens is not None else getattr(settings, preset.num_predict_attr, settings.llm_num_predict_default)
    return {
        "temperature": settings.llm_temperature,
        "top_p": settings.llm_top_p,
        "repeat_penalty": settings.llm_repeat_penalty,
        "num_predict": num_predict,
    }


def _ollama_payload(settings: Any, system_prompt: str, user_prompt: str, *, stream: bool, preset: StylePreset, max_tokens: int | None) -> dict[str, Any]:
    model = settings.ollama_model.strip()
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
            return _parse_ollama_response(response.json())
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
                    break


# ---------------------------------------------------------------------------
# Optional OpenAI-compatible fallback (Groq / Together / Fireworks / etc.)
# Only used if settings.llm_fallback_provider is configured.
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
# Provider dispatch (primary + optional fallback)
# ---------------------------------------------------------------------------

def _generate_text(system_prompt: str, user_prompt: str, *, style: str, max_tokens: int | None, priority: int = P0) -> str:
    settings = get_settings()
    preset = _preset(style)
    provider = (settings.llm_provider or "ollama").strip().lower()
    if provider != "ollama":
        raise RuntimeError(f"Unsupported primary LLM provider: {settings.llm_provider}")

    # One slot for the whole call, fallback included: the scheduler exists so
    # that nothing reaches the model without going through it.
    with get_gate().acquire(priority, label=style):
        try:
            return _call_ollama_blocking(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)
        except Exception as exc:
            if _fallback_configured(settings):
                log.warning("Primary LLM provider failed (%s); trying configured fallback provider.", exc)
                return _call_fallback_blocking(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)
            raise


def _stream_text(system_prompt: str, user_prompt: str, *, style: str, max_tokens: int | None, priority: int = P0) -> Iterator[str]:
    settings = get_settings()
    preset = _preset(style)
    provider = (settings.llm_provider or "ollama").strip().lower()
    if provider != "ollama":
        raise RuntimeError(f"Unsupported primary LLM provider: {settings.llm_provider}")

    # ⚠️ The slot is held for as long as the stream is open, and released in the
    # context manager's `finally` — which runs when the generator finishes, when
    # the consumer closes it (an SSE client disconnecting), or when it is
    # garbage-collected. An abandoned stream therefore cannot pin the model.
    # Nothing is acquired until the first token is requested, because a
    # generator body does not start until then.
    with get_gate().acquire(priority, label=style):
        yield from _stream_text_unlocked(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)


def _stream_text_unlocked(settings: Any, system_prompt: str, user_prompt: str, *, preset: StylePreset, max_tokens: int | None) -> Iterator[str]:
    yielded_any = False
    try:
        for token in _stream_ollama(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens):
            yielded_any = True
            yield token
    except Exception as exc:
        if yielded_any:
            # Primary already sent partial output to the caller — don't restart
            # a fallback stream on top of it (would duplicate content). Surface
            # the error as a final inline notice instead.
            log.warning("Primary LLM stream failed mid-stream: %s", exc)
            yield f"\n\n[generation interrupted: {exc}]"
            return
        if _fallback_configured(settings):
            log.warning("Primary LLM stream failed before first token (%s); trying fallback provider.", exc)
            yield from _stream_fallback(settings, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens)
            return
        raise


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_llm_answer(query: str, evidence: list[dict[str, Any]], *, style: str = "research", priority: int = P0) -> str:
    """Evidence-grounded answer generation. Backward-compatible entry point."""
    preset = _preset(style)
    user_prompt = _build_evidence_prompt(query, evidence)
    return _generate_text(preset.system_prompt, user_prompt, style=style, max_tokens=None, priority=priority)


def stream_llm_answer(query: str, evidence: list[dict[str, Any]], *, style: str = "research", priority: int = P0) -> Iterator[str]:
    """Evidence-grounded answer generation, streamed token-by-token."""
    preset = _preset(style)
    user_prompt = _build_evidence_prompt(query, evidence)
    yield from _stream_text(preset.system_prompt, user_prompt, style=style, max_tokens=None, priority=priority)


def generate_llm_completion(prompt: str, *, style: str = "drafting", max_tokens: int | None = None, priority: int = P0) -> str:
    """Raw completion for callers that build their own complete prompt (e.g. drafting).

    Unlike generate_llm_answer(), this does NOT re-wrap the prompt in evidence
    formatting or a "Query: ..." template — it sends exactly what you give it,
    under the given style's system prompt.

    `priority` defaults to P0: every existing caller is a person waiting on the
    answer. Pass a lower one only for work nobody is waiting on.
    """
    preset = _preset(style)
    return _generate_text(preset.system_prompt, prompt, style=style, max_tokens=max_tokens, priority=priority)


def stream_llm_completion(prompt: str, *, style: str = "drafting", max_tokens: int | None = None, priority: int = P0) -> Iterator[str]:
    """Raw completion, streamed token-by-token. See generate_llm_completion()."""
    preset = _preset(style)
    yield from _stream_text(preset.system_prompt, prompt, style=style, max_tokens=max_tokens, priority=priority)


class ModelYielded(RuntimeError):
    """Background generation stopped to let a more important request run.

    Not a failure. The caller should put its job back in the queue without
    counting an attempt: the work was interrupted by the scheduler doing its
    job, and will be retried whole when the model is free again.
    """


def generate_background_completion(prompt: str, *, style: str, priority: int, max_tokens: int | None = None) -> str:
    """A complete answer for work nobody is waiting on — one that gets out of the way.

    Ollama cannot be pre-empted mid-generation, so this streams and checks the
    scheduler between tokens. The moment a better-priority request is waiting,
    it closes the stream — releasing the slot — and raises `ModelYielded`. So a
    lawyer's request waits behind a healing check only until its next token (or,
    at the very start, until the model has read the prompt), never for a whole
    generation.

    Partial output is discarded, never returned: half a verification verdict is
    worse than none.
    """
    gate = get_gate()
    stream = stream_llm_completion(prompt, style=style, max_tokens=max_tokens, priority=priority)
    parts: list[str] = []
    try:
        for token in stream:
            if gate.should_yield(priority):
                raise ModelYielded(f"yielded to a higher-priority request after {len(parts)} tokens")
            parts.append(token)
    finally:
        # Closing runs the stream's `finally`, which is what releases the slot.
        stream.close()
    return "".join(parts)
