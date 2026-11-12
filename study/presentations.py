"""The forms a study answer can take, and what the model is asked to write for each.

A presentation is a short list of headings. The model writes Markdown under
them; `study/blocks.py` turns what it wrote into typed blocks by looking at
which heading each part is under. So the structure of an answer is decided
here, by us, and the model fills it in: it is never asked to emit a layout,
and it cannot invent one.

Markdown under fixed headings, rather than JSON, because that is what a small
local model does reliably, because it can be read while it streams, and
because when the model ignores the headings what is left is still a readable
answer in paragraphs.

`kind` on a section says what it becomes:

    short        the answer in a sentence or two, shown first
    prose        paragraphs (and any lists or table the model wrote in them)
    bullets      a list
    steps        a numbered sequence
    table        a comparison table
    timeline     dated entries
    definitions  term and meaning, one per item
    relations    "A — relation — B: why", one per item
    example      a labelled hypothetical
    note         a qualification, limit or caution
    question / answer / why   the three parts of one practice question
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Section:
    heading: str
    kind: str
    #: One line telling the model what goes under the heading.
    guidance: str


@dataclass(frozen=True)
class Presentation:
    id: str
    label: str
    #: The task, in a sentence or two.
    instruction: str
    sections: tuple[Section, ...] = ()
    #: False: assembled from search results and records. No model writes it.
    generated: bool = True


_LIMITS = Section("Limits", "note", "What this does not cover, or where the position is unsettled or depends on facts. "
                                    "Leave it out if there is nothing to say.")

PRESENTATIONS: tuple[Presentation, ...] = (
    Presentation("concept", "Explanation",
                 "Explain the idea so that someone meeting it for the first time understands it and someone who "
                 "knows it can check their understanding.", (
                     Section("In short", "short", "The core idea in one or two sentences."),
                     Section("What it means", "prose", "The idea in full, defining any legal term the first time it is used."),
                     Section("Why it matters", "prose", "What turns on it in practice."),
                     Section("How the courts apply it", "prose", "What the sources show about how it is applied."),
                     Section("Example", "example", "One short invented illustration. Say plainly that the facts are made up."),
                     _LIMITS)),
    Presentation("plain", "In plain words",
                 "Explain this in everyday language for someone with no legal training, without changing what it means in law.", (
                     Section("In short", "short", "One sentence a non-lawyer would understand."),
                     Section("In plain words", "prose", "The explanation, in short sentences and ordinary words."),
                     Section("Example", "example", "One everyday illustration. Say that the facts are made up."),
                     Section("What this leaves out", "note", "What the simple version does not capture, if it matters."))),
    Presentation("concise", "Short answer",
                 "Answer directly and briefly. Keep any qualification that would change the meaning.", (
                     Section("Answer", "short", "The answer, in as few sentences as the question allows."),
                     Section("Qualification", "note", "Only if leaving it out would mislead."))),
    Presentation("provision", "Provision",
                 "Explain the provision asked about from what the sources say about it. Do not reproduce its wording: "
                 "the text of the statute is not among the sources.", (
                     Section("In short", "short", "What the provision does, in one or two sentences."),
                     Section("What it covers", "prose", "Its subject and purpose."),
                     Section("Conditions", "bullets", "What has to be shown for it to apply."),
                     Section("Exceptions", "bullets", "When it does not apply."),
                     Section("How the courts have read it", "prose", "What the sources hold about its meaning."),
                     Section("Example", "example", "One short invented illustration. Say that the facts are made up."),
                     _LIMITS)),
    Presentation("case_analysis", "Judgment",
                 "Explain the judgment from its own passages. Keep what the parties argued apart from what the court "
                 "reasoned, and a dissent apart from the majority. If the sources do not state something, say that they do not.", (
                     Section("In short", "short", "What the court decided, in one or two sentences."),
                     Section("Facts", "prose", "The facts that mattered."),
                     Section("Issues", "bullets", "The questions the court had to answer."),
                     Section("Reasoning", "prose", "How the court reasoned."),
                     Section("What was decided", "prose", "The holding and the order made."),
                     Section("Significance and limits", "note", "Why it matters, and what it does not decide."))),
    Presentation("comparison", "Comparison",
                 "Compare the things asked about, point by point, using what the sources say about each. Where the "
                 "sources cover only one side of a point, say which side is missing.", (
                     Section("In short", "short", "The main difference in one or two sentences."),
                     Section("Comparison", "table", "A Markdown table. First column: the point compared. One column for "
                                                    "each thing compared. One row for each point."),
                     Section("What they share", "bullets", "What is common to them."),
                     Section("Why the differences matter", "prose", "What turns on the differences."),
                     _LIMITS)),
    Presentation("contrast", "Distinction",
                 "Distinguish the terms asked about. Do not force a clean line where they overlap.", (
                     Section("In short", "short", "The decisive difference in one sentence."),
                     Section("The terms", "definitions", "One item for each term, written as: - **Term**: what it means."),
                     Section("The decisive difference", "prose", "What separates them."),
                     Section("Example", "example", "One short invented illustration showing each. Say that the facts are made up."),
                     Section("Where they overlap", "note", "Where the line is not clean."))),
    Presentation("process", "Steps",
                 "Set out the procedure as steps in order. Give a time limit only if a source states it; never supply one.", (
                     Section("In short", "short", "What the procedure achieves, in one sentence."),
                     Section("Steps", "steps", "A numbered list, one step each: who does what, and what is needed."),
                     Section("Variations", "bullets", "Where the steps differ by court, stage or kind of case."),
                     _LIMITS)),
    Presentation("timeline", "Development",
                 "Trace how the position developed, in date order, using the dates the sources give. Order in time is "
                 "not proof that one thing caused another.", (
                     Section("In short", "short", "Where the position started and where it stands, in two sentences."),
                     Section("Timeline", "timeline", "A list, one entry each, written as: - 1978 — what happened and why it mattered."),
                     Section("Where it stands", "prose", "The position as the latest source states it."),
                     _LIMITS)),
    Presentation("rule_exceptions", "Rule and exceptions",
                 "State the general rule, then each exception with its own conditions. Do not bury an exception that "
                 "changes the result.", (
                     Section("The rule", "short", "The general rule."),
                     Section("Conditions", "bullets", "What must be present for the rule to apply."),
                     Section("Exceptions", "bullets", "Each exception, with what it requires."),
                     _LIMITS)),
    Presentation("interpretations", "Competing views",
                 "Set out each view fairly, with what supports it. Do not treat a weak view as equal to a strong one, "
                 "and do not pick a winner the sources do not pick.", (
                     Section("In short", "short", "What the disagreement is about."),
                     Section("One view", "prose", "The first view and what supports it."),
                     Section("The other view", "prose", "The second view and what supports it."),
                     Section("Where they agree", "bullets", "Common ground."),
                     Section("What decides between them", "prose", "What a court would have to settle."),
                     Section("Unresolved", "note", "What the sources leave open."))),
    Presentation("hypothetical", "Worked example",
                 "Work one invented example through. Keep the made-up facts, the assumptions, the rule and its "
                 "application apart.", (
                     Section("Hypothetical facts", "example", "A short invented situation. Say that it is made up."),
                     Section("Assumptions", "bullets", "What is being taken for granted."),
                     Section("The rule", "prose", "The rule that applies."),
                     Section("Applying it", "steps", "The application, step by step."),
                     Section("What could change the result", "bullets", "Facts that would lead to a different answer."))),
    Presentation("what_if", "What if",
                 "Compare the position before and after the change in facts. Say what would follow, not what a court will do.", (
                     Section("The starting position", "prose", "The position before the change."),
                     Section("The change", "example", "The changed fact, stated as a supposition."),
                     Section("What changes", "bullets", "What in the analysis is affected."),
                     Section("What stays the same", "bullets", "What is not affected."),
                     _LIMITS)),
    Presentation("document", "Your material",
                 "Explain the material the person supplied. Say what it says, and keep that apart from anything it "
                 "does not establish. Nothing in it has been authenticated.", (
                     Section("In short", "short", "What the material is and what it says, in two sentences."),
                     Section("What it says", "prose", "The substance, in order."),
                     Section("Key points", "bullets", "The points that matter."),
                     Section("What it does not show", "note", "What is missing, unclear or not established by the material."))),
    Presentation("relationships", "How they connect",
                 "Show how the ideas relate. State a relationship only where it can be explained; similarity is not a relationship.", (
                     Section("In short", "short", "How the ideas fit together, in one or two sentences."),
                     Section("Connections", "relations", "A list, one each, written as: - First idea — how it relates — Second idea: why."),
                     _LIMITS)),
    Presentation("learning_path", "Where to start",
                 "Suggest an order in which to learn the topic. Give no time estimate and no measure of mastery.", (
                     Section("In short", "short", "What the topic is and the best place to begin."),
                     Section("Before you start", "bullets", "What it helps to know first."),
                     Section("Core ideas", "steps", "The ideas to learn, in order, one line each on why."),
                     Section("Then", "bullets", "What to take up after the core."),
                     Section("Check yourself", "bullets", "Questions you should be able to answer."))),
    Presentation("verify", "How sure is this",
                 "Say how far the answer can be relied on. Keep apart what a source states, what is interpretation, "
                 "and what could not be verified here. Do not claim more certainty than the sources give.", (
                     Section("What the sources say", "prose", "Only what the sources state, each with its label."),
                     Section("What is interpretation", "prose", "What goes beyond the words of the sources."),
                     Section("What could not be verified", "note", "What these sources do not establish."))),
    Presentation("practice", "Practice question",
                 "Ask one question that tests understanding of the topic, not memory of a phrase. Make it unambiguous.", (
                     Section("Question", "question", "One question."),
                     Section("Answer", "answer", "The answer, briefly."),
                     Section("Why", "why", "Why that is the answer."))),
    # The two that produce something made rather than written. The fenced block
    # each one asks for is read by `study/artifacts.py`, which decides what
    # becomes of it; neither the shape of the drawing nor the sandbox the
    # interactive piece runs in is anything the model is trusted to get right.
    Presentation("diagram", "As a diagram",
                 "Answer in a sentence or two, then draw the answer as one figure.\n"
                 "The figure is data, never markup. Write it in a fenced block exactly like this, and put nothing "
                 "in it that is not already in your answer:\n"
                 "```madhav-figure\n"
                 '{"kind": "timeline", "title": "A short title", "items": [{"label": "1973", "text": "What happened"}]}\n'
                 "```\n"
                 "`kind` is one of:\n"
                 "  timeline — items are {label: when, text: what}. At least two.\n"
                 "  flow     — items are {label, text}, the steps in order. At least two.\n"
                 "  bars     — items are {label, value: a number, note}. At least two.\n"
                 "  tree     — items are {label, text, children: [...]}, nested at most twice.\n"
                 "  compare  — columns: [\"A\", \"B\"] and items: [{label, cells: [\"...\", \"...\"]}].\n"
                 "  cycle    — items are {label}, stages that come back to the start. At least three.\n"
                 "Choose the one kind that fits what you said. Write one figure, not several.", (
                     Section("In short", "short", "What the figure shows, in one or two sentences."),
                     Section("The figure", "prose", "The fenced block, and nothing else under this heading."),
                     _LIMITS)),
    Presentation("interactive", "Something to try",
                 "Answer briefly, then build one small thing the reader can use to practise or check "
                 "the point: a checklist, a set of cards to turn over, a short self-test, a calculator for a "
                 "threshold or a period.\n"
                 "Write it in a fenced block exactly like this, with the title on the fence line:\n"
                 "```madhav-canvas A title for it\n"
                 "<div>…</div>\n<style>…</style>\n<script>…</script>\n"
                 "```\n"
                 "It runs sealed off from everything: it cannot load a file, a font or a script from any other site, "
                 "it cannot reach any server, and `eval` and `new Function` are refused. `alert`, `confirm` and "
                 "`prompt` do nothing, so write what you want to say into the page instead of raising one. "
                 "Everything it needs goes inside the block. Keep it under 120 lines, make every control reachable "
                 "by keyboard, and put no legal claim in it that is not in your answer above.", (
                     Section("In short", "short", "What it is and what to do with it, in one or two sentences."),
                     Section("Try it", "prose", "The fenced block, and nothing else under this heading."),
                     _LIMITS)),
    Presentation("authorities", "Judgments", "", generated=False),
    Presentation("recent", "Recent judgments", "", generated=False),
    Presentation("status", "Later treatment", "", generated=False),
    Presentation("clarify", "A question first", "", generated=False),
)

_BY_ID = {p.id: p for p in PRESENTATIONS}
IDS: tuple[str, ...] = tuple(_BY_ID)
NOT_GENERATED: frozenset[str] = frozenset(p.id for p in PRESENTATIONS if not p.generated)
#: The presentations a person may ask an answer to be redone as.
SELECTABLE: tuple[str, ...] = ("concept", "plain", "concise", "comparison", "timeline", "process", "rule_exceptions",
                               "hypothetical", "diagram", "interactive", "authorities")
SECTION_KINDS: tuple[str, ...] = ("short", "prose", "bullets", "steps", "table", "timeline", "definitions",
                                  "relations", "example", "note", "question", "answer", "why")


def get(presentation_id: str) -> Presentation:
    return _BY_ID.get(presentation_id) or _BY_ID["concept"]


_DEPTH = {
    "concise": "Be brief: the first heading, and at most one more if it is needed. Under 120 words in all.",
    "standard": "",
    "deep": "Go further under each heading: the reasoning, the conditions and exceptions, and where the sources "
            "differ from one another.",
}
_PLAIN = ("Use everyday words and short sentences. Where a legal term cannot be avoided, say what it means in the same "
          "sentence. Do not change the legal meaning to make it simpler.")


def brief(presentation: Presentation, *, depth: str = "standard", plain: bool = False) -> str:
    """What the model is told about the form of its answer."""
    lines = [presentation.instruction]
    if plain and presentation.id != "plain":
        lines.append(_PLAIN)
    if _DEPTH.get(depth):
        lines.append(_DEPTH[depth])
    lines += ["", "Write in Markdown under these headings, in this order, each on its own line starting with ##. "
                  "Leave a heading out if you have nothing true to put under it. Add no other heading."]
    lines += [f"## {s.heading} — {s.guidance}" for s in presentation.sections]
    return "\n".join(lines)
