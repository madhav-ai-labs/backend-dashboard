"""The six openings Study Mode offers, and what each asks the model to do.

A template is the start of a question the person finishes: the frontend seeds
`opening` into the bar ("Explain the doctrine of ") and the person types the
rest. So the id says which kind of explanation was asked for, and what follows
the opening is the *subject* — the thing to go and find in the judgments.

The ids and openings are a contract with `Frontend/lib/study-data.ts`
(`contract-check.mjs` compares them). The instructions are this side's alone.
"""
from __future__ import annotations

from dataclasses import dataclass

#: Recorded with every answer, so a change to an instruction is visible in provenance.
VERSION = "study-2"


@dataclass(frozen=True)
class Template:
    id: str
    label: str
    #: What the bar is seeded with. Ends in a space.
    opening: str
    #: The task handed to the model.
    instruction: str
    #: The question names one judgment. When that judgment can be identified
    #: beyond doubt the answer is drawn from it alone; otherwise from whatever
    #: the corpus holds on the subject, like any other template.
    case_first: bool = False

    def subject_of(self, question: str) -> str:
        """The question without the opening it was started from."""
        text = (question or "").strip()
        if text.lower().startswith(self.opening.strip().lower()):
            text = text[len(self.opening.strip()):].strip()
        return text.rstrip(" ?.") or (question or "").strip()


TEMPLATES: tuple[Template, ...] = (
    Template(
        id="constitutional-validity",
        label="Analyze Constitutional Validity",
        opening="Analyze the constitutional validity of ",
        instruction=(
            "Explain how the courts have treated the constitutional validity of the provision or measure "
            "asked about: which constitutional provisions it was tested against, the test the court applied, "
            "and what was held. Keep what was argued apart from what was decided."
        ),
    ),
    Template(
        id="compare-procedures",
        label="Compare Criminal Procedures",
        opening="Compare the criminal procedure for ",
        instruction=(
            "Compare the procedures asked about, point by point, using only what the sources state about "
            "each. Where the sources describe only one side of the comparison, say which side is missing "
            "rather than supplying it."
        ),
    ),
    Template(
        id="summarize-case-law",
        label="Summarize Case Law",
        opening="Summarize the case law on ",
        instruction=(
            "Summarise what the sources hold on the subject: the principle, the judgments that state it, "
            "and any qualification or disagreement between them. Name each judgment as the sources name it."
        ),
    ),
    Template(
        id="check-citations",
        label="Check Citations",
        opening="Check the citation history of ",
        instruction=(
            "Report what the sources show about the judgment or citation asked about: what it decided and "
            "how it is referred to in the material supplied. Do not state that a judgment has been followed, "
            "distinguished or overruled unless a source says so in terms."
        ),
        case_first=True,
    ),
    Template(
        id="explain-judgment",
        label="Explain a Judgment",
        opening="Explain the judgment in ",
        instruction=(
            "Explain the judgment in plain language under these headings: Facts, Issues, Reasoning, "
            "What was decided. Keep the parties' arguments apart from the court's own reasoning, and a "
            "dissent apart from the majority."
        ),
        case_first=True,
    ),
    Template(
        id="understand-doctrine",
        label="Understand a Doctrine",
        opening="Explain the doctrine of ",
        instruction=(
            "Explain the doctrine in plain language: what it means, where the sources say it comes from, "
            "and how the courts in the sources have applied it. Define any legal term the first time it is used."
        ),
    ),
)

TEMPLATE_IDS: tuple[str, ...] = tuple(t.id for t in TEMPLATES)
_BY_ID = {t.id: t for t in TEMPLATES}

#: A question asked in the person's own words, with no template picked.
DEFAULT_INSTRUCTION = (
    "Answer the question in plain language, as a tutor would to a law student: explain the reasoning, "
    "not only the outcome, and define any legal term the first time it is used."
)


def resolve(template_id: str | None) -> Template | None:
    return _BY_ID.get((template_id or "").strip().lower()) if template_id else None
