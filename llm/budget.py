"""Does this request fit the model's context window, and if not, what goes?

    estimate_tokens(text)                  -> roughly how many tokens this is
    floor_tokens(text)                     -> the fewest it could possibly be
    prompt_budget(window, reserve)         -> how much of the window a prompt may use
    shorten(system_prompt, user_prompt, ...) -> a Fit: the prompt to send, and what went
    was_cut(prompt_eval_count, *prompts)   -> the runtime cut it anyway

Until 24 December 2026 nothing here counted anything. `_ollama_options` set no
`num_ctx`, so Ollama used its own default of 4,096 and, when a request did not
fit, **cut it and answered anyway**. Nobody was told. Seven requests were cut on
one day of a lawyer's testing; the worst was a bail application inside a matter,
where 8,815 tokens became 2,050 and 77% of the papers went. The application had
prepared 45 recorded facts and 7 passages from that matter. The draft came back
addressed to "PETITIONER: [NAME]".

That is the defect this module exists for, and it has three parts, because
fixing any one of them alone leaves the others:

1. **Say how big the window is.** `LLM_NUM_CTX` now sets `num_ctx`. Measured on
   the test machine (RTX 4060, 8 GB) on 24 December 2026, window against the
   share of the model that stays in VRAM and the generation rate:

       4,096   5.58 GB   100% on GPU   41.2 tok/s
       8,192   6.19 GB   100% on GPU   38.2 tok/s   <- the largest that still fits
      12,288   7.23 GB    87% on GPU   30.0 tok/s
      16,384   7.85 GB    80% on GPU   23.9 tok/s
      32,768  10.40 GB    62% on GPU   16.4 tok/s

   8,192 is therefore the default, confirming report 3's own measurement and
   giving the reason for it: it is the last rung before the model starts
   spilling to system memory, which costs a fifth of the speed and then more.
   The setting exists so a larger machine can raise it; `qwen3:8b` itself
   accepts 40,960.

2. **Count before sending.** A window is no use if a request still exceeds it,
   and the 8,815-token request would exceed 8,192 as well.

3. **A request the runtime cut is a failure, not an answer.** The estimate in
   (2) is an estimate. When it is wrong, `was_cut` reads Ollama's own
   `prompt_eval_count` and the caller fails visibly instead of returning a
   draft built on a quarter of the papers.

## Counting, when there is no tokenizer

Ollama 0.40.25 serves no tokenize endpoint (`/api/tokenize` is 404), and the
one tokenizer in the tree belongs to the embedder -- a different vocabulary
with a 256-token window. The exact count is available only *after* a request,
as `prompt_eval_count`. So the constants below were measured rather than
assumed: `scratchpad/token_calibration.py` sends known text with
`num_predict: 1` and reads the count the model reports.

**Four characters to a token is the number everyone quotes, and for this
product it is wrong in the dangerous direction.** Measured on `qwen3:8b`:

    plain English prose                  5.08 characters a token
    Indian legal prose with citations     3.31
    all-caps cause titles and headings    2.30
    recorded facts, JSON-shaped           2.35
    reporter citations alone              1.35
    dates, amounts and weights            1.24
    Devanagari                            1.05
    Tamil                                 0.94

A petition is made of the bottom six rows, not the first. Counting a cause
title, a string of citations or a date-heavy fact table at four characters a
token under-states it by two to three times, and Devanagari by five. Hence four
character classes rather than one divisor: digits and punctuation, capitals,
anything outside ASCII, and the rest.

⚠️ **`estimate_tokens` aims at the truth, not at a worst case, and that is
deliberate.** A worst-case estimator is safe in the sense that it never
under-counts, but every token it over-counts is a passage thrown out of a
petition that would have fitted. Over the eleven samples it runs 0.78 to 1.42
of the real count, mean 1.02. `PROMPT_SHARE` carries the margin instead, and
`was_cut` catches what gets through -- one conservative constant and one exact
check after the fact, rather than pessimism spread through every count.
"""
from __future__ import annotations

import re
import string
from dataclasses import dataclass, field

from Backend.llm import prompt_safety

# ---------------------------------------------------------------------------
# Counting
# ---------------------------------------------------------------------------

#: Digits and ASCII punctuation. A reporter citation, a date or an amount comes
#: out near one token a character, which is where a single divisor fails worst.
_TIGHT = frozenset(string.digits) | frozenset(string.punctuation)


def _classes(text: str) -> tuple[int, int, int, int]:
    """(tight, upper, wide, loose) characters -- see the measurement table above."""
    tight = upper = wide = 0
    for ch in text:
        if ch >= "\x80":
            wide += 1
        elif ch in _TIGHT:
            tight += 1
        elif "A" <= ch <= "Z":
            upper += 1
    return tight, upper, wide, len(text) - tight - upper - wide


#: What one message costs on top of its text, for the chat template's own
#: markers. Measured at 17 tokens around a one-character message; 32 covers the
#: system and user messages together with room to spare.
ENVELOPE_TOKENS = 32


def estimate_tokens(text: str) -> int:
    """Roughly how many tokens `text` is, for deciding whether to trim.

    Accurate rather than cautious, on purpose: see the module docstring. Do not
    use it to conclude that something fitted -- that is `was_cut`'s job.
    """
    tight, upper, wide, loose = _classes(text or "")
    return int(tight * 0.80 + upper / 2.1 + wide * 0.95 + loose / 3.8)


def floor_tokens(text: str) -> int:
    """The fewest tokens `text` could possibly be.

    Used in one direction only: to conclude that a prompt was cut by the
    runtime. It must never exceed a real count, because that would report a
    request that went through whole as truncated -- so it divides by 8.0,
    where the most compressible text measured here was 5.08 characters a token.
    """
    return int(len(text or "") / 8.0)


def was_cut(prompt_eval_count: int | None, *prompts: str) -> bool:
    """Did the runtime cut this prompt before reading it?

    `prompt_eval_count` is what Ollama reports it actually evaluated. When that
    is below what the text could possibly be, tokens went missing on the way
    in, whatever the estimate said. Ollama keeps roughly the last half of the
    window and discards the rest, so a cut shows up as a count far below the
    floor rather than as an error: the reported case evaluated 2,050 tokens of
    a prompt that could not have been fewer than about 2,750.
    """
    if not prompt_eval_count or prompt_eval_count <= 0:
        return False                      # nothing reported: a fake transport, or a stream
    return prompt_eval_count < floor_tokens("".join(prompts))


# ---------------------------------------------------------------------------
# The budget
# ---------------------------------------------------------------------------

#: How much of what is left after generation a prompt may be estimated to use.
#: The estimator's own worst under-count over the measured samples is 0.78, so
#: a prompt estimated at 0.75 of the allowance is at most about 0.96 of it in
#: truth. This is where the caution lives.
PROMPT_SHARE = 0.75


def prompt_budget(window: int, reserve: int) -> int:
    """Estimated tokens a prompt may use, given the window and what generation needs.

    ⚠️ `num_ctx` holds the prompt **and** everything generated from it. A window
    of 8,192 with `num_predict` 2,200 for drafting leaves under 6,000 for the
    prompt, which is why raising `num_ctx` alone does not settle this.
    """
    left = int(window) - int(reserve) - ENVELOPE_TOKENS
    return max(0, int(left * PROMPT_SHARE))


# ---------------------------------------------------------------------------
# What goes, and in what order
# ---------------------------------------------------------------------------

#: The kinds of fenced material, in the order they are given up. Earlier is
#: given up first.
#:
#: - `evidence` -- retrieved judgments, ordered by relevance, so the tail is
#:   the least relevant thing in the prompt.
#: - `conversation` -- the earlier turn of a Study Mode exchange. The question
#:   being asked now is not in here.
#: - `supplied` -- what the person attached or pasted. Later than retrieved
#:   material because they chose it themselves.
#: - `matter` -- the matter's own recorded facts and document passages. Last,
#:   and it is last for the defect that started this: the party names are in
#:   here, and a petition without them is the "PETITIONER: [NAME]" draft.
#:
#: ⛔ `draft` is absent and must stay absent. A refine or a review without the
#: document it is about is not a smaller task, it is a different one, and its
#: answer would be about nothing. A draft that does not fit is a failure.
TRIM_ORDER: tuple[str, ...] = ("evidence", "conversation", "supplied", "matter")

#: Every builder of fenced material labels each item `[E3]`, `[F12]`, `[p4]` on
#: its own line, and the item runs to the next such line (`research/context.py`,
#: `study/service.py::_passage_lines`, `casespace/context.py`,
#: `llm/adapter.py::_format_evidence_block`). That makes a labelled item the
#: unit to drop: never half a passage, and never a passage separated from the
#: citation that says where it came from.
#:
#: The label itself is deliberately narrow. `_compact_evidence_text` puts
#: `[… middle of source paragraph omitted for length …]` inside an item, and an
#: ellipsis is not in this character set, so that line cannot be read as the
#: start of a new one.
_ITEM = re.compile(r"(?m)^\[[A-Za-z0-9_.:\-][A-Za-z0-9_.:\- ]{0,39}\][ \t]")


def _block(kind: str) -> re.Pattern[str]:
    name = re.escape(prompt_safety.KINDS[kind])
    return re.compile(r"(?s)(^|\n)([ \t]*<<<" + name + r"[^\n]*>>>\n)(.*?)(\n[ \t]*<<<END " + name + r">>>)")


def _items(body: str) -> tuple[str, list[str]]:
    """A block's unlabelled preamble, then one string per labelled item.

    The preamble is everything before the first label -- the `MATTER` heading
    and its court, case number and parties in a matter pack, for instance. It
    is never dropped.
    """
    starts = [m.start() for m in _ITEM.finditer(body)]
    if not starts:
        return body, []
    bounds = starts + [len(body)]
    return body[:starts[0]], [body[bounds[i]:bounds[i + 1]] for i in range(len(starts))]


@dataclass
class Fit:
    """What to send, and what was given up to make it send."""

    system_prompt: str
    user_prompt: str
    #: Estimated prompt tokens after trimming.
    estimated: int
    #: What `estimated` had to come under.
    budget: int
    #: One sentence per kind trimmed, for the log and for the person.
    dropped: list[str] = field(default_factory=list)
    #: Items dropped per kind, for an assertion to read.
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def fits(self) -> bool:
        return self.estimated <= self.budget

    @property
    def trimmed(self) -> bool:
        return bool(self.dropped)

    @property
    def reason(self) -> str:
        """Why it still does not fit, in words a lawyer reads."""
        over = self.estimated - self.budget
        detail = (" " + " ".join(self.dropped)) if self.dropped else ""
        return (f"This request is about {over:,} tokens larger than the model on this deployment "
                f"can read at once ({self.estimated:,} against {self.budget:,})." + detail)


def _note(gone: int) -> str:
    """What stands in the block where the dropped items were.

    It is inside the fence, where the model reads it, so a shortened list is
    not read as the whole of what was found; and it is one line, so it costs
    back almost nothing of what was saved.
    """
    return (f"[{gone} further item{'' if gone == 1 else 's'} omitted: this request was longer than "
            f"the model on this deployment can read at once.]\n")


def shorten(system_prompt: str, user_prompt: str, *, window: int, reserve: int) -> Fit:
    """Shorten `user_prompt` to the budget by dropping whole labelled items.

    Instructions are never touched: everything outside a fenced block is ours,
    and a petition assembled without its format rules is worse than one
    assembled from fewer authorities. Inside a block, items go from the end,
    because every builder orders them best first.

    The result may still not fit -- a draft being refined cannot be shortened
    at all, and neither can a prompt that is all instruction. `Fit.fits` says
    which, and the caller decides what a lawyer then sees.

    ⚠️ Named `shorten` and not `fit`, which would read better, because
    `prompt_safety_check.py` scans every file under `Backend/` for `fit` called
    as a method, which is how code that trains a model is written, and nothing
    here may look like that. It is a bare substring scan over the whole file,
    prose included, so this note cannot spell the pattern out either. Honour the
    scan rather than adding an exception to it.
    """
    budget = prompt_budget(window, reserve)
    fixed = estimate_tokens(system_prompt)
    text = user_prompt
    dropped: list[str] = []
    counts: dict[str, int] = {}

    for kind in TRIM_ORDER:
        excess = fixed + estimate_tokens(text) - budget
        if excess <= 0:
            break
        match = _block(kind).search(text)
        if match is None:
            continue
        head, open_marker, body, end_marker = match.groups()
        preamble, items = _items(body)
        if not items:
            continue

        keep = list(items)
        saved = 0
        # The note replaces what goes, so it has to be paid for out of the saving.
        while keep and saved - estimate_tokens(_note(len(items) - len(keep) + 1)) < excess:
            saved += estimate_tokens(keep.pop())
        gone = len(items) - len(keep)
        if not gone:
            continue

        rebuilt = head + open_marker + preamble + "".join(keep) + _note(gone) + end_marker.lstrip("\n")
        text = text[:match.start()] + rebuilt + text[match.end():]
        counts[kind] = gone
        dropped.append(f"{gone} of {len(items)} {prompt_safety.KINDS[kind].lower()} items were left out.")

    return Fit(system_prompt=system_prompt, user_prompt=text,
               estimated=fixed + estimate_tokens(text), budget=budget,
               dropped=dropped, counts=counts)
