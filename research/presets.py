"""The nine Research Mode presets, as data.

Architecture doc section 12: the presets share ONE retrieval infrastructure.
A preset changes the research objective and the retrieval strategy -- it never
gets its own database, its own endpoint or its own prompt pipeline.

Keys are the ids the frontend already uses (`lib/research-data.ts` INSIGHT_TABS)
and that `/rag/answer` accepted as `facet`, so this registry is a contract with
the UI: renaming a key here breaks a tab there.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Preset:
    """One analytical lens over a single judgment."""

    id: str
    label: str

    #: Section 13 -- the retrieval vocabulary. These terms are OR-ed into the
    #: full-text query and appended to the semantic query, so the SAME case
    #: yields different evidence per preset. Without this every preset
    #: retrieves identical passages and only the prompt differs, which is the
    #: failure mode this registry exists to remove.
    expansion: tuple[str, ...]

    #: The analytical task handed to the model.
    objective: str

    #: Section 20. A `source` preset reports what the judgment says; an
    #: `analysis` preset reasons beyond it and must say so. Nothing an
    #: `analysis` preset infers may be presented as a finding of the court.
    grounding: str = "source"

    #: Extra rules folded into the prompt for presets with a distinction the
    #: model reliably blurs (majority vs dissent, party argument vs court finding).
    guardrails: tuple[str, ...] = field(default_factory=tuple)


_PRESETS: tuple[Preset, ...] = (
    Preset(
        id="key-points",
        label="Key Points",
        expansion=(
            "holding", "held", "finding", "constitutional", "procedural",
            "history", "significant", "principle", "conclusion",
        ),
        objective=(
            "State the major holdings, constitutional points, important findings, "
            "procedural history and significant legal developments. At most four "
            "bullets and 110 words."
        ),
        guardrails=(
            "Where you note a wider significance rather than something the judgment "
            "states, mark that sentence as analysis.",
        ),
    ),
    Preset(
        id="judgements",
        label="Judgements",
        # Doc section 13, verbatim.
        expansion=(
            "held", "therefore", "conclude", "finding", "majority", "dissent",
            "dissenting", "concurring", "order", "decree", "allowed", "dismissed",
        ),
        objective=(
            "State the actual ruling: the court's holding, its order, and the reasons "
            "expressly recorded. At most three bullets and 100 words."
        ),
        guardrails=(
            "Where the judgment records separate opinions, report the majority, "
            "concurring and dissenting opinions separately and label each. Never "
            "merge a dissent into the majority holding.",
            "Do not construct a ratio the judgment does not state.",
        ),
    ),
    Preset(
        id="quick-brief",
        label="Quick Brief",
        expansion=(
            "facts", "issue", "question", "decision", "reasoning", "held", "order",
        ),
        objective=(
            "Give a concise overview as short labelled lines: Facts, Issue, Decision, "
            "Core reasoning, Overall implication. At most 110 words -- this must be "
            "substantially shorter than the other views."
        ),
        guardrails=(
            "Overall implication is your reading, not the court's. Mark it as analysis.",
        ),
    ),
    Preset(
        id="legal-test",
        label="Legal Test",
        # Doc section 13, verbatim.
        expansion=(
            "test", "doctrine", "principle", "standard", "framework", "elements",
            "requirements", "application", "satisfied", "criteria",
        ),
        objective=(
            "Identify the legal test, doctrine, framework or standard the court applied. "
            "Explain what the test is, how the court applied it, and what conclusion "
            "followed. At most 90 words. If no test is expressly stated, say so."
        ),
    ),
    Preset(
        id="arguments",
        label="Arguments",
        # Doc section 13, verbatim.
        expansion=(
            "petitioner", "appellant", "respondent", "counsel", "submitted",
            "contended", "argued", "urged", "submission", "contention",
        ),
        objective=(
            "Separate the parties' positions: the petitioner's or appellant's arguments "
            "and the respondent's arguments. At most four bullets and 110 words."
        ),
        guardrails=(
            "Report only submissions the judgment records as made by a party. A party's "
            "argument is not a finding of the court -- never present one as the other.",
        ),
    ),
    Preset(
        id="weakness",
        label="Weakness",
        expansion=(
            "however", "although", "insufficient", "failed", "rejected",
            "unsupported", "cannot", "limitation", "doubt", "absence",
        ),
        objective=(
            "Identify vulnerabilities in the arguments, evidentiary gaps, unsupported "
            "claims, logical weaknesses and limitations. At most three bullets and 90 words."
        ),
        grounding="analysis",
        guardrails=(
            "Distinguish a weakness the court expressly identified from your own "
            "analytical observation, and label which is which on every bullet.",
            "Where the supplied material is itself insufficient to judge, say that "
            "rather than inferring a weakness.",
        ),
    ),
    Preset(
        id="strategy",
        label="Strategy",
        expansion=(
            "held", "reasoning", "accepted", "rejected", "succeeded", "failed",
            "distinguished", "relied", "procedure", "remedy",
        ),
        objective=(
            "State the litigation and research implications: how an argument was framed, "
            "how the opposing argument was met, what reasoning succeeded and what failed. "
            "At most three bullets and 100 words."
        ),
        grounding="analysis",
        guardrails=(
            "This is analysis drawn from the judgment. Do not suggest the court itself "
            "recommended a litigation strategy unless it expressly did.",
        ),
    ),
    Preset(
        id="fact-vs-law",
        label="Fact vs Law",
        expansion=(
            "question of law", "question of fact", "issue", "finding", "evidence",
            "record", "interpretation", "construction", "whether",
        ),
        objective=(
            "Separate questions of fact from questions of law, and note mixed questions "
            "where useful. At most 110 words. Mark an absent category as not stated."
        ),
    ),
    Preset(
        id="citations",
        label="Citations",
        # Doc section 13, verbatim.
        expansion=(
            "precedent", "relied upon", "relied", "followed", "distinguished",
            "overruled", "approved", "criticized", "referred", "cited",
        ),
        objective=(
            "List the previous cases cited in this judgment and how this court treated "
            "each one -- followed, relied upon, distinguished, criticized or overruled. "
            "At most six bullets and 100 words."
        ),
        guardrails=(
            "State the treatment only where the judgment makes it explicit. If a case is "
            "merely mentioned, say it was referred to rather than guessing a relationship.",
            "List only authorities actually cited in the supplied paragraphs.",
        ),
    ),
)

PRESETS: dict[str, Preset] = {p.id: p for p in _PRESETS}

#: Stable display order, matching the frontend's tab order.
PRESET_IDS: tuple[str, ...] = tuple(p.id for p in _PRESETS)

#: `/rag/answer` used hyphenated facet keys; the architecture doc writes the same
#: presets with underscores. Accept both so neither caller has to change.
_ALIASES: dict[str, str] = {p.id.replace("-", "_"): p.id for p in _PRESETS}
_ALIASES["judgement"] = "judgements"
_ALIASES["judgment"] = "judgements"
_ALIASES["judgments"] = "judgements"
_ALIASES["brief"] = "quick-brief"


def resolve(preset_id: str | None) -> Preset | None:
    """Look a preset up by id, tolerating the underscore spelling. None if unknown."""
    if not preset_id:
        return None
    key = preset_id.strip().lower()
    if key in PRESETS:
        return PRESETS[key]
    aliased = _ALIASES.get(key)
    return PRESETS.get(aliased) if aliased else None
