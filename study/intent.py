"""What a study question is asking for, by rules.

    plan(question, ...) -> Plan: which presentation suits it, what has to be
                           retrieved, and what was assumed

Study Mode answers in the form the question needs: a comparison as a table, a
development as a timeline, a judgment as its parts. Which form is decided here,
before anything is retrieved or generated, from the words of the question, the
template it was started from, an explicit request for a format, and (for a
follow-up) what the person pressed.

It is rules, not a model. A second generation to classify the first would
double the wait on a local model, and a rule can be read, tested and corrected.
The cost is that an unusual phrasing falls through to the default, a plain
explanation, which is never wrong, only less shaped. Whatever was decided is
returned with the answer (`intent`, `presentation`, `assumptions`), so a reader
can see it and ask for another format.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from Backend.rag import citation_verifier

#: Recorded with every answer, so a change to these rules is visible in provenance.
INTENT_VERSION = "study-intent-1"

DEPTHS: tuple[str, ...] = ("concise", "standard", "deep")
#: What a person can press on an answer.
FOLLOW_UPS: tuple[str, ...] = ("simpler", "deeper", "shorter", "example", "authority", "challenge", "practice",
                               # Ask for the answer again as something made: drawn, or built to be used.
                               "diagram", "build")

# What a named judgment's question needs before anything may be written about it.
CASE_BOUND: frozenset[str] = frozenset({"case_analysis", "status"})

#: Presentations that are assembled from search results and records, with no generation.
NO_MODEL: frozenset[str] = frozenset({"authorities", "recent", "status", "clarify"})

_FOLLOW_UP_FORM = {"simpler": "plain", "shorter": "concise", "example": "hypothetical", "authority": "authorities",
                   "challenge": "verify", "practice": "practice", "diagram": "diagram", "build": "interactive"}
_OVERRIDES_TEMPLATE = frozenset({"practice", "verify", "concise", "plain", "hypothetical", "what_if"})
_TEMPLATE_FORM = {"explain-judgment": "case_analysis", "compare-procedures": "comparison",
                  "check-citations": "status", "understand-doctrine": "concept",
                  "summarize-case-law": "concept", "constitutional-validity": "concept"}

# Ordered: the first that matches decides. More specific shapes come first.
_CUES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((name, re.compile(pattern, re.IGNORECASE)) for name, pattern in (
    # Asked for in so many words. These come first because they name the shape
    # of the answer, which is more specific than what the answer is about.
    ("diagram", r"\b(draw (?:me |this|it|out)|as a (?:diagram|chart|figure|flow ?chart|timeline chart)|"
                r"diagram (?:of|this|it)|flow ?chart|infographic|visuali[sz]e (?:this|it)|chart (?:this|it)|"
                r"show (?:me )?(?:this|it) (?:as|in) a (?:diagram|chart|figure))\b"),
    ("interactive", r"\b(build (?:me )?(?:a|an|something)|make (?:me )?(?:a|an) (?:quiz|tool|calculator|checklist|"
                    r"flash ?cards?|widget|game)|interactive|something (?:i can|to) (?:try|use|play with)|"
                    r"let me (?:try|practise|practice) (?:it|this)|flash ?cards?)\b"),
    ("practice", r"\b(test (?:me|my understanding)|quiz me|practice question|ask me (?:a|some) questions?)\b"),
    ("verify", r"\b(is (?:this|that|it) (?:definitely|really|actually|certainly)|are you sure|is (?:this|that) correct|"
               r"definitely the law|how (?:sure|certain) (?:are you|is this))\b"),
    ("status", r"\b(still good law|(?:been |was |is )?overruled|still (?:valid|binding|be relied|relied)|later treatment|"
               r"citation history|subsequently (?:followed|overruled|distinguished))\b"),
    ("what_if", r"\bwhat if\b|\bsuppose (?:that )?\b|\bif the facts? (?:were|was|had been|changed?)\b|\bwould it (?:change|matter) if\b"),
    ("hypothetical", r"\b(hypothetical|worked example|give (?:me )?an? (?:example|illustration)|illustrate (?:this|it|with)|"
                     r"show (?:me )?an example)\b"),
    ("learning_path", r"\b(what should i (?:learn|study|read) first|where (?:do|should) i (?:start|begin)|learning path|"
                      r"roadmap|study plan|how (?:do|should) i (?:study|approach|learn))\b"),
    ("relationships", r"\b(how (?:are|is) .{2,80}? (?:connected|related|linked)|relationship between|connection between|"
                      r"concept map|how do(?:es)? .{2,60}? (?:relate|fit) (?:to|with|together))\b"),
    ("interpretations", r"\b(both sides|competing (?:views|interpretations)|arguments? for and against|pros and cons|"
                        r"conflicting (?:views|decisions|judgments)|two views|divergent views)\b"),
    ("contrast", r"\b(difference between|differences between|distinguish(?:ing)? between|distinction between|"
                 r"how (?:is|does) .{2,60}? differ(?:ent)? from)\b|\b\w[\w ]{1,40}? (?:vs\.?|versus) \w"),
    ("comparison", r"\b(compare|comparison of|contrast|side by side)\b"),
    ("timeline", r"\b(how (?:did|has) .{2,80}? (?:develop|evolve|change)d?|evolution of|history of|development of|"
                 r"trace the|timeline|over the years|chronolog)\w*\b"),
    ("process", r"\b(procedure (?:for|of|to)|process (?:for|of|to)|steps? (?:to|for|in|involved)|stages? of|"
                r"how (?:do|does|can|to) .{2,80}? (?:work|file|apply|proceed|obtain|get)|how is .{2,60}? (?:filed|obtained|granted))\b"),
    ("rule_exceptions", r"\b(exceptions? to|what are the exceptions|when (?:does|is) .{2,60}? not (?:apply|available|applicable)|"
                        r"limit(?:s|ations)? (?:of|on|to)|carve[- ]outs?)\b"),
    ("recent", r"\b(recent(?:ly)?|latest|what(?:'s| is| has) (?:new|changed)|what changed|new developments?|"
               r"current position|this year|last year|as of (?:today|now))\b"),
    ("authorities", r"\b(which (?:cases|judgments|authorities)|find (?:me )?(?:cases|judgments|authorities)|"
                    r"(?:cases|judgments|authorities) (?:on|that|where|which|discuss\w*|dealing)|leading (?:cases|authorities)|"
                    r"case law on|list (?:of )?(?:the )?(?:cases|judgments))\b"),
    ("concise", r"\b(in (?:one|a single|a) (?:sentence|line|word)|briefly|in brief|in short|tl;?dr|"
                r"in (?:\d+|two|three|four|five|six|ten) (?:points|bullets|lines|sentences)|quick(?:ly)? (?:answer|summary))\b"),
    ("plain", r"\b(simpl(?:y|er|e terms|e words|ify)|like i'?m (?:five|5|a child|new)|eli5|plain (?:language|english|words)|"
              r"layman|i (?:do not|don'?t|still don'?t) understand|in easy (?:words|language))\b"),
))
_CASE_WORDS = re.compile(r"\b(judgment|judgement|decision|ruling|case)\b", re.IGNORECASE)
_CASE_ASK = re.compile(r"\b(explain|summari[sz]e|analy[sz]e|break down|what (?:was|did|were)|holding|ratio|held|decided?)\b",
                       re.IGNORECASE)
_PROVISION = re.compile(r"\b(?:section|sec\.?|s\.|article|art\.?|order|rule|clause|schedule)\s*\d+[A-Za-z]*(?:\s*\(\w+\))*",
                        re.IGNORECASE)
_DEICTIC = re.compile(r"^\W*(?:explain|summari[sz]e|analy[sz]e|compare|what about|tell me about)?\W*"
                      r"(?:this|that|the|these|those|it)\b[\w\s]{0,24}$", re.IGNORECASE)
_ANAPHORA = re.compile(r"\b(this|that|it|these|those|the above|the same|here|there|them|its)\b", re.IGNORECASE)
_REAL_WORLD = re.compile(r"\b(my (?:case|client|landlord|tenant|employer|employee|husband|wife|father|mother|brother|son|"
                         r"daughter|company|property|bail)|should i\b|can i (?:sue|file|get|claim|appeal|challenge)|"
                         r"i (?:was|am|have been|got) (?:arrested|charged|served|sued|dismissed|evicted|summoned)|"
                         r"what should (?:i|we) do)\b", re.IGNORECASE)
_ELSEWHERE = re.compile(r"\b(united states|u\.?s\.?a?\.?|american|england|english law|united kingdom|u\.?k\.?|british|"
                        r"australia\w*|canad\w+|pakistan\w*|bangladesh\w*|singapore\w*|european|south africa\w*|"
                        r"other (?:countries|jurisdictions)|across jurisdictions|comparative law)\b", re.IGNORECASE)
_STATISTICS = re.compile(r"\b(how many|statistics?|percentage|per ?cent|conviction rate|pendency|success rate|"
                         r"how often|number of (?:cases|judgments|convictions))\b", re.IGNORECASE)
_YEAR = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")
_SINCE = re.compile(r"\b(?:since|after|from|post)\s+(1[89]\d{2}|20\d{2})\b", re.IGNORECASE)
_UNTIL = re.compile(r"\b(?:before|until|up ?to|till|pre)\s+(1[89]\d{2}|20\d{2})\b", re.IGNORECASE)
_BETWEEN = re.compile(r"\b(?:between|from)\s+(1[89]\d{2}|20\d{2})\s+(?:and|to|-|–)\s+(1[89]\d{2}|20\d{2})\b", re.IGNORECASE)
_BOOLEAN = re.compile(r"\b(?:AND|OR|NOT|NEAR/\d+|W/\d+)\b")
_STOP = frozenset("a an the of to in on for and or is are was were be been being it its this that these those with by as "
                  "at from what which who whom how why when where do does did can could should would will shall may might "
                  "me my i we you your explain tell about please give show more".split())


_FRAMING = re.compile(
    r"^(?:(?:please|kindly|can you|could you|i want to (?:know|understand)|help me understand)\s+)*"
    r"(?:explain|describe|define|discuss|summari[sz]e|analy[sz]e|compare|contrast|distinguish(?: between)?|trace|outline|"
    r"tell me about|"
    r"what(?:'s| is| has)? (?:new|changed)(?: recently)?(?: (?:on|in|about|with|regarding))?(?: the law (?:of|on))?|"
    r"(?:what (?:is|are) )?(?:the )?(?:recent|latest|new|current) (?:developments?|changes?|judgments?|cases?|position|law)"
    r"(?: (?:on|in|about|regarding))?|"
    r"what (?:is|are|was|were)(?: the)?(?: (?:meaning of|differences? between|distinction between|exceptions? to|"
    r"procedure for|process (?:for|of)|relationship between|connection between))?|"
    r"what (?:does|do|did|has|have)|how (?:did|does|do|is|are|has|have|can|to)|"
    r"which (?:cases|judgments|authorities)(?: (?:discuss|deal with|are on|say about|talk about|consider|concern))?|"
    r"find (?:me )?(?:cases|judgments|authorities)(?: (?:on|about|that|where|for))?(?: the proposition that)?|"
    r"give (?:me )?an? (?:hypothetical|example|illustration|worked example)(?: (?:on|of|about|for))?|"
    r"test (?:me on|my understanding of)|quiz me on|is|are|does|do)\s+", re.IGNORECASE)
_TRAILING = re.compile(
    r"\s+(?:in (?:simple|plain|easy|everyday) (?:terms|words|language|english)|simply|briefly|in brief|in short|"
    r"in (?:one|a|a single) (?:sentence|line)|in \w+ (?:points|bullets|lines|sentences)|in a way .*|"
    r"for (?:a|the) (?:law )?(?:student|beginner|layman).*|in india|in indian law|"
    r"works?|develop(?:ed)?|evolved?|changed?|still good law|connected|related|linked|means?|apply|applies|operates?)\s*$",
    re.IGNORECASE)
_SIDES = re.compile(r"\s+(?:and|vs\.?|versus|v/s|with|from|&)\s+", re.IGNORECASE)


def topic(text: str) -> str:
    """What a question is about, without the words that only frame it.

    "How did the right to privacy develop in India?" is about the right to
    privacy. The corpus search matches words, so searching for the whole
    sentence finds little; what is searched is the topic, and what the model is
    asked is still the person's own question.
    """
    out = " ".join(str(text or "").split()).rstrip(" ?.!")
    for _ in range(3):
        cut = _TRAILING.sub("", _FRAMING.sub("", out, count=1)).strip(" ,;:")
        if cut == out or not content_words(cut):
            break
        out = cut
    return out or " ".join(str(text or "").split())


def sides(subject: str) -> list[str]:
    """The two things a comparison is between, when the question names two."""
    parts = [p.strip(" ,;:") for p in _SIDES.split(subject, maxsplit=1)]
    if len(parts) == 2 and all(content_words(p) and len(p.split()) <= 9 for p in parts):
        return parts
    return []


@dataclass(frozen=True)
class Plan:
    """What a question is taken to ask, and how it will be answered."""

    intent: str
    presentation: str
    depth: str = "standard"
    plain: bool = False
    source_first: bool = False
    #: What to look up: the question without its opening and its framing words.
    subject: str = ""
    #: The question is about one named judgment. Nothing is written about it
    #: unless that judgment is identified beyond doubt.
    names_judgment: bool = False
    year_from: int | None = None
    year_to: int | None = None
    #: The question is written as a boolean query (AND / OR / NOT).
    boolean: bool = False
    #: The person asks what they themselves should do. One note, not a refusal.
    real_world: bool = False
    #: What was taken for granted to answer at all. Shown to the reader.
    assumptions: tuple[str, ...] = ()
    #: Limits of this deployment that bear on this question in particular.
    limits: tuple[str, ...] = ()
    follow_up: str | None = None
    #: A question to put back instead of answering, when answering would be a guess.
    clarify: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def needs_model(self) -> bool:
        return self.presentation not in NO_MODEL

    def as_diagnostics(self) -> dict[str, Any]:
        return {"intent": self.intent, "presentation": self.presentation, "intent_version": INTENT_VERSION,
                "depth": self.depth, "follow_up": self.follow_up}


def content_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", (text or "").casefold()) if w not in _STOP and len(w) > 1]


def continues(question: str) -> bool:
    """Does this question lean on the one before it, or stand as a new topic?

    A follow-up inherits its topic; a new question must not inherit the last
    one's assumptions. Short, or pointing back with "this" / "that" / "it".
    """
    words = content_words(question)
    return len(words) <= 3 or bool(_ANAPHORA.search(question)) and len(words) <= 9


def names_a_judgment(text: str) -> bool:
    return bool(citation_verifier.authorities_in(text) or citation_verifier.citations_in(text))


def _years(question: str, year_from: int | None, year_to: int | None) -> tuple[int | None, int | None]:
    if year_from or year_to:
        return year_from, year_to
    if m := _BETWEEN.search(question):
        a, b = sorted((int(m.group(1)), int(m.group(2))))
        return a, b
    since = _SINCE.search(question)
    until = _UNTIL.search(question)
    return (int(since.group(1)) if since else None), (int(until.group(1)) if until else None)


def _shape(question: str) -> str | None:
    for name, pattern in _CUES:
        if pattern.search(question):
            return name
    return None


def plan(question: str, *, template=None, form: str | None = None, depth: str | None = None,
         plain_language: bool = False, source_first: bool = False, year_from: int | None = None,
         year_to: int | None = None, follow_up: str | None = None, has_material: bool = False,
         earlier: dict[str, Any] | None = None) -> Plan:
    """Decide how to answer. `earlier` is the previous turn of the same
    conversation (its question, presentation and subject), when there is one."""
    from Backend.study import presentations

    text = " ".join((question or "").split())
    subject = topic(template.subject_of(text) if template is not None else text)
    shape = _shape(text)
    assumptions: list[str] = []
    limits: list[str] = []
    redo = follow_up is not None or (form is not None and bool(earlier))
    inherits = bool(earlier) and (redo or continues(text))
    if inherits and earlier.get("subject"):
        # The topic is the earlier one. What was just typed (or pressed: a
        # follow-up, or "show it as a timeline") says what to do with it.
        subject = earlier["subject"] if redo else f"{earlier['subject']} {subject}".strip()

    if form and form in presentations.IDS:
        presentation, intent = form, form
    elif follow_up in _FOLLOW_UP_FORM:
        presentation = intent = _FOLLOW_UP_FORM[follow_up]
    elif follow_up == "deeper" and earlier:
        presentation = intent = earlier.get("presentation") if earlier.get("presentation") in presentations.IDS else "concept"
    elif has_material and shape in (None, "plain", "concise", "case_analysis"):
        presentation, intent = "document", shape or "document"
    elif template is not None and template.id in _TEMPLATE_FORM and shape not in _OVERRIDES_TEMPLATE:
        # A template is a choice the person made; only an explicit request for
        # another kind of answer ("…in one sentence", "test me") overrides it.
        presentation = intent = _TEMPLATE_FORM[template.id]
    elif shape is not None:
        presentation = intent = shape
    elif _CASE_WORDS.search(text) and _CASE_ASK.search(text) or names_a_judgment(text):
        presentation = intent = "case_analysis"
    elif _PROVISION.search(text):
        presentation = intent = "provision"
    else:
        presentation = intent = "concept"
    if presentation in presentations.NOT_GENERATED and presentation not in NO_MODEL:
        presentation = "concept"

    if depth not in DEPTHS:
        depth = "concise" if presentation == "concise" else ("deep" if follow_up == "deeper" else "standard")
    plain = plain_language or presentation == "plain" or follow_up == "simpler"

    judgment = (template is not None and template.case_first) or names_a_judgment(text)
    clarify = None
    bare = subject.rstrip(" ?.!")
    if presentation in CASE_BOUND and not has_material and not names_a_judgment(subject) \
            and (not content_words(bare) or _DEICTIC.match(bare)) and not inherits:
        # "Explain this judgment", with no judgment in sight. Which one is not a guess to make.
        clarify = ("Which judgment do you mean? Give its name or citation, or paste or attach the judgment "
                   "and I will explain that.")
    year_from, year_to = _years(text, year_from, year_to)
    if year_from or year_to:
        assumptions.append("Only judgments " + (f"from {year_from} " if year_from else "")
                           + (f"up to {year_to}" if year_to else "onwards").strip() + " were searched.")
    if _ELSEWHERE.search(text):
        limits.append("Madhav's database holds judgments of the Supreme Court of India only. Anything said here about "
                      "another country's law is general knowledge and was not checked against a source.")
    if _STATISTICS.search(text):
        limits.append("Madhav holds no statistics on outcomes, pendency or conviction rates, so no figure is given. "
                      "A number here would have to come from an official source.")
    if presentation == "provision":
        limits.append("Madhav's database does not hold the text of statutes. The provision's wording is not "
                      "reproduced here; read it from an official source.")
    if presentation in ("recent", "status") or shape == "recent":
        limits.append("Only the judgments held in Madhav's database were looked at. The web and official sources "
                      "were not searched, so a later development would not appear here.")
    if inherits and follow_up is None:
        assumptions.append("This was read as a follow-up to your previous question.")
    return Plan(
        intent=intent, presentation="clarify" if clarify else presentation, depth=depth, plain=plain,
        source_first=bool(source_first), subject=subject.rstrip(" ?.") or text, names_judgment=bool(judgment),
        year_from=year_from, year_to=year_to, boolean=bool(_BOOLEAN.search(question or "")),
        real_world=bool(_REAL_WORLD.search(text)), assumptions=tuple(assumptions), limits=tuple(limits),
        follow_up=follow_up, clarify=clarify,
        extra={"today": date.today().isoformat(), "inherits": inherits,
               "sides": sides(subject) if presentation in ("comparison", "contrast") else []},
    )
