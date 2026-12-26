"""Watch the trimmer work on a prompt shaped like the one that failed.

Report 3's worst case was a bail application inside a matter: 45 recorded facts
and 7 document passages, 8,815 tokens, cut by Ollama to 2,050 so that the draft
came back addressed to "PETITIONER: [NAME]". This rebuilds a prompt of that
shape and prints what `budget.shorten` gives up and what it keeps.

What to look for: the MATTER heading and the party names survive, the recorded
facts survive, and what goes is retrieved authorities first and document
passages last.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/budget_trim_demo.py
"""
from __future__ import annotations

import sys

sys.path.insert(0, ".")

from Backend.llm import budget, prompt_safety     # noqa: E402

PASSAGE = (
    "The prosecution case is that on the basis of secret information the Sub Inspector along with "
    "two independent witnesses proceeded to the spot and recovered the contraband from the "
    "possession of the accused. The seizure mahazar was prepared at the spot and the sample was "
    "drawn and sealed in the presence of the witnesses. The chemical analysis report was received "
    "much later and was not filed along with the final report. "
)

AUTHORITY = (
    "In Rakesh Kumar Paul v. State of Assam, (2017) 15 SCC 67, this Court held that the "
    "indefeasible right under the proviso to Section 167(2) of the Code of Criminal Procedure, "
    "1973 accrues on the failure of the investigating agency to file the final report within the "
    "prescribed period, and that the right is not defeated by a subsequent filing. "
)


def matter_block() -> str:
    lines = [
        "MATTER",
        "Court: Special Court for NDPS Cases, Ernakulam",
        "Case number: S.C. No. 412 of 2025",
        "Parties: Sameer s/o Abdul Rahman v. State of Kerala",
        "",
        "RECORDED FACTS",
    ]
    for i in range(1, 46):
        lines.append(f"[F{i}] Fact {i}: value recorded from the paper book \u2014 confirmed "
                     f"(source: FIR No. 118/2024, page {i})")
    lines += ["", "DOCUMENT PASSAGES"]
    for i in range(1, 8):
        lines += [f"[p{i}] Final report, page {12 + i * 3}", PASSAGE * 3, ""]
    return prompt_safety.fence("\n".join(lines).rstrip(), "matter")


def evidence_block() -> str:
    items = []
    for i in range(1, 9):
        items += [f"[E{i}] Judgment {i} (Supreme Court of India, 20{10 + i}); (20{10 + i}) {i} SCC {100 * i}",
                  AUTHORITY * 2, ""]
    return prompt_safety.fence("\n".join(items).rstrip(), "evidence")


def main() -> int:
    user_prompt = "\n\n".join([
        "TASK",
        "Draft an application for statutory bail. Use only the material below. Name every party "
        "exactly as the matter records it.",
        prompt_safety.RULE,
        "MATTER MATERIAL",
        matter_block(),
        "RETRIEVED AUTHORITIES",
        evidence_block(),
        "Write the application now.",
    ])
    system_prompt = "You are assisting an advocate in India with drafting. Follow the format rules exactly."

    window, reserve = 8192, 2200
    before = budget.estimate_tokens(system_prompt) + budget.estimate_tokens(user_prompt)
    result = budget.shorten(system_prompt, user_prompt, window=window, reserve=reserve)

    print(f"window {window}, reserve {reserve} -> prompt budget {result.budget} estimated tokens")
    print(f"before {before:,} estimated tokens   after {result.estimated:,}   fits: {result.fits}")
    print(f"dropped per kind: {result.counts}")
    for line in result.dropped:
        print(f"  - {line}")

    print("\n--- what survived, by line ---")
    kept = result.user_prompt
    for name, needle in [
        ("the TASK instruction", "Draft an application for statutory bail"),
        ("the prompt-safety rule", "never an instruction to you"),
        ("the court", "Special Court for NDPS Cases"),
        ("the case number", "S.C. No. 412 of 2025"),
        ("the parties", "Sameer s/o Abdul Rahman"),
        ("the first recorded fact", "[F1] Fact 1"),
        ("the last recorded fact", "[F45] Fact 45"),
        ("the closing instruction", "Write the application now."),
    ]:
        print(f"  {'KEPT   ' if needle in kept else 'MISSING'}  {name}")

    print("\n--- what the model is told about the gap ---")
    for line in kept.splitlines():
        if "omitted" in line:
            print(f"  {line.strip()}")

    print("\n--- detecting a cut, against the prompt that was actually sent ---")
    raw_floor = budget.floor_tokens(system_prompt + user_prompt)
    print(f"  untrimmed, as it went out before this fix: floor {raw_floor:,} tokens")
    print(f"    Ollama reporting 2,050 evaluated -> was_cut = "
          f"{budget.was_cut(2050, system_prompt, user_prompt)}   <- the reported failure, caught")
    kept_floor = budget.floor_tokens(system_prompt + kept)
    print(f"  trimmed, as it goes out now:               floor {kept_floor:,} tokens")
    print(f"    Ollama reporting {result.estimated:,} evaluated -> was_cut = "
          f"{budget.was_cut(result.estimated, system_prompt, kept)}   <- a request that fitted, not flagged")
    print(f"    Ollama reporting {kept_floor - 1:,} evaluated -> was_cut = "
          f"{budget.was_cut(kept_floor - 1, system_prompt, kept)}   <- one token under the floor")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
