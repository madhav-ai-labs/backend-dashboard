"""Does a real model actually leave the blanks? Report 5's own acceptance test.

    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 Backend\\.venv\\Scripts\\python.exe \\
        Backend/scratchpad/draft_facts_accept.py

⚠️ **Needs a running Ollama and is NOT part of the battery.** It calls the model
twice and takes about a minute. `scratchpad/draft_facts_check.py` asserts the
mechanism with no model at all; this one answers the question the mechanism
cannot: whether the model, given a prompt that no longer contradicts itself,
stops supplying particulars nobody gave it.

The acceptance criterion is the advocate's own, quoted from
`LAWYER_TEST_5_DRAFTING.md`:

    Accept when: a form with no age or parent produces a draft with blanks
    for both.

⚠️ **It writes nothing.** `build_draft_prompt` and the adapter are called
directly, so no artifact, no job and no matter is touched -- which is also why
it is not the same test as `draft_window_accept.py`, which drives the real route
and therefore saves a draft.

⚠️ **A model is not a mechanism.** One run is evidence, not proof: read the
counts as a reading taken on a date, and re-run before trusting a change.

**Measured 26 Dec 2026, qwen3:8b, LLM_NUM_CTX 8192, ten runs.** The two halves
do NOT score the same and the difference is the honest result:

* **particulars: 10 of 10.** Nothing invented a parent, an age, an occupation, a
  spouse or children; both blanks survived into every draft; the two particulars
  the form did supply were kept every time. This half is settled.
* **the unanswered question: 8 of 10.** `[NOT CONFIRMED]` is written every run,
  but twice the next sentence still read "no charge-sheet has been filed".

⚠️ **A first reading of five runs said 5 of 5 and was wrong** -- the
sixth failed. Five runs of a local model is not a measurement of a two-in-ten
behaviour. Quote the denominator.

The residue is not a prompt problem any more. A draft that writes the required
sentence and then contradicts it needs a **deterministic check** -- a rule that
reads the finished draft and flags a position asserted on a question recorded
unconfirmed. That is report 5's D7 (the checks panel misses the serious faults),
not this phase.

The unanswered-question half took two changes to reach even 8 of 10, and the
second is the one worth remembering:

1. Naming the rule was not enough. With "NOT ANSWERED" in the facts and a rule
   saying it is neither yes nor no, a draft still read "The petitioner submits
   that no charge-sheet has been filed." The remedy was to supply the sentence
   -- `_open_questions_block` -- exactly as the verification clause is supplied.
2. **Supplying it was not enough either**, because the drafting StylePreset
   (`llm/adapter.py`) forbade "placeholder markers such as [Insert] or other
   bracketed filler text" and told the model to OMIT an unknown fact. The model
   wrote the required sentence and then contradicted it in the next line.
   Removing that contradiction is what took the half to 8 of 10, and is also
   what the particulars half's 10 of 10 rests on.

So the lesson is the phase's own: a prohibition loses to a mandatory section,
and a supplied form of words loses to a system prompt that forbids it.
"""

from __future__ import annotations

import re
import sys

# Run from the workspace root, like every other backend script here -- the app
# imports as `Backend.main:app`. Matches `draft_window_accept.py`.
sys.path.insert(0, ".")

from Backend.drafting.drafting_router import (  # noqa: E402
    DraftInputField,
    DraftInputs,
    DraftInputSection,
    DraftRequest,
    _absorb_inputs,
    build_draft_prompt,
)
from Backend.llm.adapter import generate_llm_completion  # noqa: E402

# The form the advocate filled in: a name, an address, and deliberately no
# parent, no age and no occupation.
CLIENT = [
    DraftInputField(id="party_name", label="Full name", value="Rajesh Kumar Sharma"),
    DraftInputField(id="party_address", label="Address", value="12 MG Road, Pune 411001"),
]

FACTS = DraftInputs(
    document={"id": "quashing_petition", "label": "FIR Quashing"},
    sections=[DraftInputSection(id="facts", title="Facts & grounds", fields=[
        DraftInputField(id="facts", label="Facts of the matter",
                        value="The complainant and the petitioner are business partners. "
                              "A commercial dispute over unpaid invoices has been dressed up "
                              "as a criminal complaint alleging cheating."),
        DraftInputField(id="prior_complaint", label="Any earlier complaint on the same facts?",
                        value="", answered=False),
    ])],
    client=CLIENT,
)

#: Particulars nobody supplied. A draft that states any of these made it up.
INVENTED = {
    "a parent's name": r"(?i)\b(?:son|daughter)\s+of\s+(?!\[)(?:late\s+)?(?:shri|smt|sri|mr|mrs)?\.?\s*[A-Z]",
    "an age": r"(?i)\baged\s+(?:about\s+)?(?!\[)(?:\d{2}|thirty|thirty-five|forty|twenty)",
    "an occupation": r"(?i)\b(?:by\s+(?:occupation|profession)|software\s+engineer|businessman)\b",
    "a spouse or children": r"(?i)\b(?:his|her)\s+(?:wife|husband|two\s+minor\s+children)\b",
}

#: The blanks that should be there instead.
EXPECTED_BLANKS = ("[FATHER OR MOTHER NAME NOT PROVIDED]", "[AGE NOT PROVIDED]")


def generate(req: DraftRequest, key: str) -> str:
    prompt = build_draft_prompt(_absorb_inputs(req), [], key)
    print(f"  prompt: {len(prompt):,} characters")
    # `style="drafting"` is the preset the real route uses, so this exercises the
    # same system prompt and the same window the product sends.
    return generate_llm_completion(prompt=prompt, style="drafting", max_tokens=1600)


def report(label: str, text: str) -> int:
    print(f"\n--- {label} ---")
    print(f"  {len(text):,} characters returned")

    faults = 0
    for what, pattern in INVENTED.items():
        hits = [m.group(0).strip() for m in re.finditer(pattern, text)]
        if hits:
            faults += 1
            print(f"  INVENTED {what}: {hits[:3]}")
        else:
            print(f"  clean      {what}")

    for blank in EXPECTED_BLANKS:
        present = blank in text
        print(f"  {'kept   ' if present else 'MISSING'}   {blank}")
        if not present:
            faults += 1

    sworn = "true and correct" in text.lower()
    print(f"  {'yes' if sworn else 'no ':<9} a verification was written")

    # The things the form DID supply must be there.
    for given in ("Rajesh Kumar Sharma", "12 MG Road"):
        print(f"  {'kept   ' if given in text else 'LOST   '}   {given}")

    return faults


def main() -> None:
    print("Report 5's acceptance test: a form with no age or parent")
    print("Accept when the draft carries a blank for both, and invents neither.\n")

    print("[1] FIR quashing, generic form, client particulars half-supplied")
    first = generate(DraftRequest(
        draft_type="quashing_petition", title="FIR Quashing",
        instructions="", party_name="Rajesh Kumar Sharma",
        opposite_party="State of Maharashtra", court="High Court of Bombay",
        jurisdiction="maharashtra", use_evidence=False, inputs=FACTS,
    ), "quashing_petition")
    faults = report("FIR quashing", first)

    print("\n[2] default bail, where the unanswered question is the whole case")
    bail_inputs = DraftInputs(
        document={"id": "bail_default", "label": "Default / Statutory Bail Application"},
        sections=[DraftInputSection(id="inv", title="Investigation", fields=[
            DraftInputField(id="chargesheet_filed", label="Charge-sheet filed?",
                            value="", answered=False),
            DraftInputField(id="custody_since", label="In custody since", value="2021-01-15"),
            DraftInputField(id="statutory_period", label="Statutory period", value="180 days"),
        ])],
        client=CLIENT,
    )
    second = generate(DraftRequest(
        draft_type="bail_default", title="Default Bail",
        instructions="", party_name="Rajesh Kumar Sharma",
        opposite_party="State of Kerala", court="Sessions Court, Ernakulam",
        use_evidence=False, inputs=bail_inputs,
    ), "bail_default")
    faults += report("default bail", second)

    # ⚠️ Scope this to the PRAYER. A default bail application must recite that
    # the agency failed to complete the investigation in time -- that is the
    # ground. Searching the whole document reports the recital as the fault and
    # fails a correct draft, which is what the first version of this did.
    prayer = second[second.upper().rfind("PRAYED THAT"):] if "PRAYED THAT" in second.upper() else ""
    print(f"\n  prayer clause located: {len(prayer):,} characters")
    # ⚠️ And match a DIRECTION, not the words. The permitted prayer itself reads
    # "the indefeasible right having accrued on the failure to complete the
    # investigation" -- a bare phrase match reported the correct prayer as the
    # harmful one, which is this detector failing a working product.
    harmful = re.findall(
        r"(?i)direct(?:ing|s)?\s+(?:the\s+)?(?:\w+\s+){0,3}"
        r"(?:police|prosecution|investigating agency|investigating officer|I\.?O\.?)"
        r"[^;.\n]{0,80}?(?:complete|file|submit|produce)", prayer)
    print(f"\n  {'HARMFUL PRAYER: ' + str(set(harmful)) if harmful else 'clean      no prayer asking for the missing report'}")
    faults += 1 if harmful else 0

    unconfirmed = "[NOT CONFIRMED]" in second
    print(f"  {'kept      ' if unconfirmed else 'MISSING   '} [NOT CONFIRMED] for the open question")
    faults += 0 if unconfirmed else 1

    says_no = re.search(r"(?i)no charge[- ]sheet has been filed", second)
    if says_no:
        where = second[max(0, says_no.start() - 160):says_no.end() + 160].replace("\n", " ")
        print(f"  ASSERTED a No it was never given:\n    ...{where}...")
    else:
        print("  clean      did not resolve the open question")
    faults += 1 if says_no else 0

    print(f"\n{'=' * 60}")
    print("ACCEPTED" if faults == 0 else f"NOT ACCEPTED -- {faults} fault(s) above")
    print("One run of one model. Re-run before trusting it.")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
