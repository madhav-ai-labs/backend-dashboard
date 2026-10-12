"""What each task may be given.

A task is something done with a matter's content: reading one document to
record what it says, comparing two passages, drafting. Its profile is the most
it may receive. `context.assemble` builds a pack from the profile and nothing
else, so adding a task means deciding, here, in the open, what it needs.

Two rules hold for every profile:

* a task that does not need a person's contact details or identity numbers does
  not get them (`identifiers`), and the framing of a research question gets no
  document text and no party names at all;
* `routing` says where the task may run. `local_only` is never sent to an
  external model whatever a firm has approved; `policy` leaves it to
  `llm/governance.route`.
"""
from __future__ import annotations

from dataclasses import dataclass

from Backend.llm.governance import MATTER_BY_POLICY, MATTER_LOCAL_ONLY

#: The matter record's own columns a profile may name.
MATTER_FIELDS: tuple[str, ...] = ("title", "court_name", "case_number", "client_name", "description", "status")


@dataclass(frozen=True)
class TaskProfile:
    name: str
    #: One line saying what the task is for. Recorded with every assembly.
    purpose: str
    routing: str
    #: (resource type, feature) the person must be able to view in the matter.
    requires: tuple[tuple[str, str], ...]
    #: Document kinds whose text may be included. Empty: no document text.
    document_features: tuple[str, ...] = ()
    #: Whether recorded facts may be included.
    facts: bool = False
    matter_fields: tuple[str, ...] = ()
    #: Keep phone numbers, addresses of email and identity numbers in the text.
    identifiers: bool = False
    max_passages: int = 12
    max_chars: int = 12_000

    @property
    def passages(self) -> bool:
        return bool(self.document_features)

    @property
    def local_only(self) -> bool:
        return self.routing == MATTER_LOCAL_ONLY


_PROFILES: dict[str, TaskProfile] = {p.name: p for p in (
    TaskProfile(
        name="extract",
        purpose="Read one document and record what it says, with the page it says it on.",
        routing=MATTER_LOCAL_ONLY,
        requires=(("document", "documents"),),
        document_features=("documents", "evidence"),
        # A window of a document at a time (`extraction.WINDOW`): what a local
        # model can read and still answer about.
        max_passages=3, max_chars=12_000,
    ),
    TaskProfile(
        name="scan",
        purpose="Read a whole document with fixed patterns (an FIR number, the sections charged). No model.",
        routing=MATTER_LOCAL_ONLY,
        requires=(("document", "documents"),),
        document_features=("documents", "evidence"),
        max_passages=4_000, max_chars=20_000_000,
    ),
    TaskProfile(
        name="index",
        purpose="Index a document's text so it can be found within its matter.",
        routing=MATTER_LOCAL_ONLY,
        requires=(("document", "documents"),),
        document_features=("documents", "evidence", "strategy"),
        max_passages=10_000, max_chars=50_000_000,
    ),
    TaskProfile(
        name="search",
        purpose="Find words or meaning within this matter's own documents. Nothing is sent to a model.",
        routing=MATTER_LOCAL_ONLY,
        requires=(("document", "documents"),),
        document_features=("documents", "evidence", "strategy"),
        max_passages=50, max_chars=200_000,
    ),
    TaskProfile(
        name="contradictions",
        purpose="Compare what two sources in the matter say about the same thing.",
        routing=MATTER_BY_POLICY,
        requires=(("document", "documents"), ("document", "evidence")),
        document_features=("documents", "evidence"),
        facts=True,
        max_passages=8, max_chars=10_000,
    ),
    TaskProfile(
        name="draft",
        purpose="Draft a document for this matter from what is already recorded about it.",
        routing=MATTER_BY_POLICY,
        requires=(("artifact", "drafting"), ("document", "documents")),
        document_features=("documents", "evidence"),
        facts=True,
        matter_fields=("title", "court_name", "case_number", "client_name"),
        max_passages=8, max_chars=12_000,
    ),
    TaskProfile(
        name="draft_facts",
        purpose="Draft a document for this matter for someone who may draft in it and may not read its papers: "
                "the recorded details they may see, and no document text.",
        routing=MATTER_BY_POLICY,
        requires=(("artifact", "drafting"),),
        facts=True,
        matter_fields=("title", "court_name", "case_number", "client_name"),
        max_chars=6_000,
    ),
    TaskProfile(
        name="research_frame",
        purpose="Frame a legal research question for this matter: forum, stage, provisions, issues.",
        routing=MATTER_BY_POLICY,
        requires=(("session", "research"),),
        # No document text and no names: a question put to the corpus (or,
        # one day, to a search provider) is about the law, not about the client.
        facts=True,
        matter_fields=("court_name",),
        max_chars=4_000,
    ),
    TaskProfile(
        name="compare",
        purpose="Compare a judgment with the facts recorded for this matter.",
        routing=MATTER_BY_POLICY,
        requires=(("session", "research"), ("document", "documents")),
        document_features=("documents", "evidence"),
        facts=True,
        matter_fields=("court_name",),
        max_passages=6, max_chars=8_000,
    ),
)}


def get(name: str) -> TaskProfile:
    try:
        return _PROFILES[name]
    except KeyError:
        raise ValueError(f"Unknown task '{name}'.") from None


def names() -> tuple[str, ...]:
    return tuple(_PROFILES)
