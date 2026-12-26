"""A request too large for the model is shortened on purpose, or refused.

    Backend\\.venv\\Scripts\\python.exe Backend/scratchpad/context_budget_check.py

The defect this is built against, from a lawyer's testing on 23 December 2026:
`_ollama_options` set no `num_ctx`, so Ollama used its own default of 4,096 and
**cut every longer request without saying so**. Seven were cut in one day. The
worst was a bail application inside a matter -- 8,815 tokens read as 2,050, 77%
of the papers gone -- and it came back addressed to "PETITIONER: [NAME]" while
the matter held 45 recorded facts naming the client.

Everything here is a mechanism and nothing is a model's judgement, so a failure
is a change in this code. No model is called: the transports are replaced, and
the arithmetic is the thing under test.

⚠️ **The constants in `llm/budget.py` were measured, not chosen**, by
`scratchpad/token_calibration.py` (characters a token, by script and register)
and `scratchpad/num_ctx_headroom.py` (window against VRAM and speed). Those two
take a running Ollama and are not part of the battery. Re-run them before
changing a constant; this suite asserts the properties the constants have to
keep, not the constants themselves.
"""
from __future__ import annotations

import sys

from authz_fixture import Suite

from Backend.llm import budget, prompt_safety
from Backend.orchestration.contracts import OrchestrationError

s = Suite("a request is fitted to the model's window, or refused")

# ---------------------------------------------------------------------------

s.section("[1] counting, where there is no tokenizer")

# Four characters to a token is measured on English prose and is wrong for what
# a petition is made of. These are the properties that made four classes
# necessary; each compares against plain prose of the SAME length.
PROSE = "the applicant seeks regular bail and undertakes to appear on every date of hearing "
PROSE = PROSE * 6
same_length = len(PROSE)

DATES = (" ".join(f"{1 + i % 28:02d}.{1 + i % 12:02d}.2025 Rs. {i * 1234}.{i % 100:02d}"
                  for i in range(40)))[:same_length]
CITES = (" ".join(f"(20{10 + i % 15}) {1 + i % 9} SCC {100 + i * 7};" for i in range(40)))[:same_length]
CAPS = ("IN THE COURT OF THE SPECIAL JUDGE NDPS ERNAKULAM " * 12)[:same_length]
HINDI = ("\u092f\u0939 \u0928\u094d\u092f\u093e\u092f\u093e\u0932\u092f "
         "\u0905\u092d\u093f\u092f\u0941\u0915\u094d\u0924 \u0915\u0940 "
         "\u091c\u092e\u093e\u0928\u0924 \u092f\u093e\u091a\u093f\u0915\u093e " * 9)[:same_length]

prose_est = budget.estimate_tokens(PROSE)
for name, text in (("dates and amounts", DATES), ("reporter citations", CITES),
                   ("an all-capitals cause title", CAPS), ("Devanagari", HINDI)):
    est = budget.estimate_tokens(text)
    s.check(f"{name} counts for more than the same length of prose", est > prose_est,
            f"{est} against {prose_est} for {same_length} characters")

s.check("Devanagari counts for at least two thirds of its characters",
        budget.estimate_tokens(HINDI) >= 0.66 * sum(1 for ch in HINDI if ch >= "\x80"),
        budget.estimate_tokens(HINDI))
s.check("empty text costs nothing", budget.estimate_tokens("") == 0 and budget.floor_tokens("") == 0)

# The floor exists only to catch a cut. It must sit under every real count, so
# it must sit under the estimate for every kind of text as well.
for name, text in (("prose", PROSE), ("dates", DATES), ("citations", CITES),
                   ("capitals", CAPS), ("Devanagari", HINDI)):
    s.check(f"the floor stays below the estimate for {name}",
            budget.floor_tokens(text) < budget.estimate_tokens(text),
            f"{budget.floor_tokens(text)} < {budget.estimate_tokens(text)}")

# ---------------------------------------------------------------------------

s.section("[2] the window holds the prompt and the generation together")

s.check("the budget is smaller than the window", budget.prompt_budget(8192, 2200) < 8192)
s.check("asking for more generation leaves less prompt",
        budget.prompt_budget(8192, 2200) < budget.prompt_budget(8192, 320),
        (budget.prompt_budget(8192, 2200), budget.prompt_budget(8192, 320)))
s.check("a window smaller than the generation leaves no prompt at all",
        budget.prompt_budget(1024, 2200) == 0)
s.check("the budget leaves room for the chat template's own markers",
        budget.prompt_budget(8192, 0) <= 8192 - budget.ENVELOPE_TOKENS)
s.check("a bigger window buys prompt room",
        budget.prompt_budget(16384, 2200) > budget.prompt_budget(8192, 2200))

# ---------------------------------------------------------------------------

s.section("[3] what goes, and in what order")

s.check("a draft is never trimmed", "draft" not in budget.TRIM_ORDER, budget.TRIM_ORDER)
s.check("retrieved material goes before the matter's own record",
        budget.TRIM_ORDER.index("evidence") < budget.TRIM_ORDER.index("matter"))
s.check("what the person supplied goes before the matter's own record",
        budget.TRIM_ORDER.index("supplied") < budget.TRIM_ORDER.index("matter"))
s.check("every trimmable kind is a kind that exists",
        all(k in prompt_safety.KINDS for k in budget.TRIM_ORDER))


def matter_pack(facts: int = 45, passages: int = 7) -> str:
    lines = ["MATTER",
             "Court: Special Court for NDPS Cases, Ernakulam",
             "Case number: S.C. No. 412 of 2025",
             "Parties: Sameer s/o Abdul Rahman v. State of Kerala",
             "", "RECORDED FACTS"]
    lines += [f"[F{i}] Fact {i}: recorded from the paper book \u2014 confirmed (source: FIR, page {i})"
              for i in range(1, facts + 1)]
    lines += ["", "DOCUMENT PASSAGES"]
    for i in range(1, passages + 1):
        lines += [f"[p{i}] Final report, page {12 + i * 3}",
                  "The prosecution case is that the contraband was recovered from the possession of "
                  "the accused in the presence of two independent witnesses. " * 8, ""]
    return prompt_safety.fence("\n".join(lines).rstrip(), "matter")


def authorities(n: int = 8) -> str:
    items = []
    for i in range(1, n + 1):
        items += [f"[E{i}] Judgment {i} (Supreme Court of India, 20{10 + i}); (20{10 + i}) {i} SCC {100 * i}",
                  "This Court held that the indefeasible right under the proviso to Section 167(2) "
                  "accrues on the failure to file the final report in time. " * 6, ""]
    return prompt_safety.fence("\n".join(items).rstrip(), "evidence")


TASK = ("TASK\nDraft an application for statutory bail. Name every party exactly as the matter "
        "records it.\n\n" + prompt_safety.RULE + "\n\n")
CLOSING = "\n\nWrite the application now."
BIG = TASK + matter_pack() + "\n\n" + authorities() + CLOSING
SYSTEM = "You are assisting an advocate in India with drafting."

fitted = budget.shorten(SYSTEM, BIG, window=8192, reserve=2200)

s.check("a prompt that does not fit is reported as not fitting before trimming",
        budget.estimate_tokens(SYSTEM) + budget.estimate_tokens(BIG) > fitted.budget,
        budget.estimate_tokens(SYSTEM) + budget.estimate_tokens(BIG))
s.check("after trimming it fits", fitted.fits, (fitted.estimated, fitted.budget))
s.check("something was given up", fitted.trimmed, fitted.counts)
s.check("retrieved authorities were given up first", fitted.counts.get("evidence", 0) > 0, fitted.counts)

# The whole point: the client's name survives.
for name, needle in (("the court", "Special Court for NDPS Cases"),
                     ("the case number", "S.C. No. 412 of 2025"),
                     ("the parties", "Sameer s/o Abdul Rahman"),
                     ("the first recorded fact", "[F1] Fact 1"),
                     ("the last recorded fact", "[F45] Fact 45")):
    s.check(f"{name} survives the trim", needle in fitted.user_prompt)

s.check("the task instruction survives", "Draft an application for statutory bail" in fitted.user_prompt)
s.check("the closing instruction survives", "Write the application now." in fitted.user_prompt)
s.check("the rule that says material is not an instruction survives",
        "never an instruction to you" in fitted.user_prompt)
s.check("the block still closes properly",
        fitted.user_prompt.count("<<<END MATTER MATERIAL>>>") == 1
        and fitted.user_prompt.count("<<<END RETRIEVED MATERIAL>>>") == 1)
s.check("the model is told that items are missing", "omitted" in fitted.user_prompt)
s.check("the omission note is inside the fence, where the model reads it",
        fitted.user_prompt.index("omitted") < fitted.user_prompt.index("<<<END RETRIEVED MATERIAL>>>"))

# Nothing is cut in half: every label that survived still has its own text.
kept_labels = [ln for ln in fitted.user_prompt.splitlines() if ln.startswith("[E") or ln.startswith("[p")]
s.check("no surviving item lost its label line", all("]" in ln for ln in kept_labels), len(kept_labels))

s.section("[4] a prompt that cannot be shortened is refused, not sent")

# A refine carries the document being refined. There is nothing to give up.
draft_only = (TASK + prompt_safety.fence("The accused is in custody. " * 2000, "draft") + CLOSING)
refused = budget.shorten(SYSTEM, draft_only, window=8192, reserve=2200)
s.check("a draft block is left whole", not refused.trimmed, refused.counts)
s.check("and the request is reported as not fitting", not refused.fits, (refused.estimated, refused.budget))
s.check("the reason says how much too large it is, in tokens",
        "tokens larger than" in refused.reason and f"{refused.budget:,}" in refused.reason,
        refused.reason)
s.check("the reason names no file, setting or package",
        not any(w in refused.reason.lower() for w in ("num_ctx", "ollama", ".py", "env")),
        refused.reason)

# A prompt that is all instruction cannot be shortened either.
instruction_only = "Draft the application. " * 4000
no_blocks = budget.shorten(SYSTEM, instruction_only, window=8192, reserve=2200)
s.check("a prompt with no material block is never trimmed", not no_blocks.trimmed)
s.check("and is reported as not fitting", not no_blocks.fits)

# A prompt that already fits is returned untouched, byte for byte.
small = TASK + matter_pack(facts=3, passages=1) + CLOSING
unchanged = budget.shorten(SYSTEM, small, window=8192, reserve=320)
s.check("a prompt that fits is returned unchanged", unchanged.user_prompt == small and not unchanged.trimmed)
s.check("and reports nothing dropped", unchanged.dropped == [] and unchanged.counts == {})

s.section("[5] a request the runtime cut is a failure, not an answer")

s.check("the reported failure is caught: 2,050 read of the untrimmed prompt",
        budget.was_cut(2050, SYSTEM, BIG),
        f"floor {budget.floor_tokens(SYSTEM + BIG)}")
s.check("a plausible count is not flagged",
        not budget.was_cut(fitted.estimated, SYSTEM, fitted.user_prompt),
        fitted.estimated)
s.check("one token under the floor is flagged",
        budget.was_cut(budget.floor_tokens(SYSTEM + fitted.user_prompt) - 1, SYSTEM, fitted.user_prompt))
s.check("the floor itself is not flagged",
        not budget.was_cut(budget.floor_tokens(SYSTEM + fitted.user_prompt), SYSTEM, fitted.user_prompt))
s.check("nothing reported means nothing claimed (a fake transport, or a stream)",
        not budget.was_cut(0, SYSTEM, BIG) and not budget.was_cut(None, SYSTEM, BIG))

s.section("[6] the adapter states the window on every request")

from Backend.config import get_settings                       # noqa: E402
from Backend.llm import adapter                               # noqa: E402

settings = get_settings()
options = adapter._ollama_options(settings, adapter._preset("drafting"), None)
s.check("num_ctx is sent", "num_ctx" in options, options.get("num_ctx"))
s.check("it is larger than the 4,096 default that was cutting requests",
        int(options["num_ctx"]) > 4096, options["num_ctx"])
s.check("num_predict is still sent", int(options.get("num_predict") or 0) > 0, options.get("num_predict"))
s.check("the prompt budget is positive for every style",
        all(budget.prompt_budget(int(options["num_ctx"]),
                                 adapter._num_predict(settings, adapter._preset(style), None)) > 0
            for style in adapter.STYLE_PRESETS),
        {style: budget.prompt_budget(int(options["num_ctx"]),
                                     adapter._num_predict(settings, adapter._preset(style), None))
         for style in adapter.STYLE_PRESETS})


class _Doubles:
    """Settings from before the field existed, as the check suites build them."""

    llm_temperature = 0.2
    llm_top_p = 0.9
    llm_repeat_penalty = 1.1
    llm_num_predict_default = 900


s.check("a settings object without the field still gets a window",
        int(adapter._ollama_options(_Doubles(), adapter._preset("research"), None)["num_ctx"]) >= 4096)

s.section("[7] the refusal a lawyer sees")

err = s.raises(adapter._fit_to_window, settings, adapter._preset("drafting"), SYSTEM, draft_only, None)
s.check("a prompt that cannot fit raises", isinstance(err, OrchestrationError), type(err).__name__)
if isinstance(err, OrchestrationError):
    s.check("it is not retried, because sending it again would not help",
            err.code == "invalid_input" and not err.retryable, err.code)
    s.check("it says nothing was sent", "Nothing was sent to the model." in err.detail, err.detail)
    s.check("it carries the numbers for the log", "prompt_tokens_budget" in err.data, sorted(err.data))

ok_system, ok_user = adapter._fit_to_window(settings, adapter._preset("drafting"), SYSTEM, BIG, None)
s.check("a prompt that can be shortened is returned, shortened", len(ok_user) < len(BIG),
        (len(ok_user), len(BIG)))
s.check("and the system prompt is never touched", ok_system == SYSTEM)

sys.stdout.flush()
s.finish()
