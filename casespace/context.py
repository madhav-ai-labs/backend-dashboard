"""The context pack: exactly what one task is given about one matter.

    pack = assemble(scope, document_uids=[uid])
    prompt = TASK_TEXT + "\\n\\n" + pack.render()

`assemble` reads through the scope and keeps to the task's profile: only the
kinds of document it names, only the matter fields it names, no more passages
or characters than it allows, and contact details and identity numbers removed
unless the task needs them. What was left out is counted on the pack, so a
caller can say so rather than imply it read everything.

`render` is the only way to get a pack's text, and it does two things besides
returning it. It puts the text inside a marked block under the standing rule
(`llm/prompt_safety.py`) — a sentence in an uploaded document that reads like an
instruction is material, not an instruction. And it marks the job
(`llm/governance.mark_matter_content`), which is how the model adapter knows the
prompt carries a matter's content and decides where it may go. A caller cannot
send a pack's text and forget to say what it is.

Every assembly is recorded (`MATTER_CONTEXT_ASSEMBLED`): which matter, which
task, how many documents and passages, how many characters, the classification.
Never the content. If that record cannot be written, there is no pack.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from Backend.authz import registry
from Backend.casespace.scope import MatterScope, ScopeError
from Backend.llm import governance, prompt_safety

_FIELD_LABELS = {"title": "Matter", "court_name": "Court", "case_number": "Case number",
                 "client_name": "Client", "description": "Description", "status": "Status"}


@dataclass
class ContextPack:
    matter_id: int
    matter_uid: str
    task: str
    local_only: bool
    #: The highest classification of anything inside.
    classification: str
    matter: dict[str, Any] = field(default_factory=dict)
    #: Each: label, document_uid, title, document_type, page, chunk_index, text.
    passages: list[dict[str, Any]] = field(default_factory=list)
    #: Recorded facts the task may use (`casespace/facts.py`).
    facts: list[dict[str, Any]] = field(default_factory=list)
    #: What the profile's limits kept out: {"passages": n, "characters": n}.
    omitted: dict[str, int] = field(default_factory=dict)
    #: Personal identifiers removed, by kind.
    redactions: dict[str, int] = field(default_factory=dict)
    #: Instruction-shaped phrases found in the material. A count for
    #: diagnostics; nothing is refused because of one.
    flagged: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.passages or self.facts or self.matter)

    def sources(self) -> list[dict[str, Any]]:
        """Where each labelled passage is from — what a citation in an answer
        resolves to. No text."""
        return [{"label": p["label"], "document_uid": p["document_uid"], "title": p.get("title"),
                 "document_type": p.get("document_type"), "page": p.get("page"),
                 "chunk_index": p.get("chunk_index")} for p in self.passages]

    def render(self, *, rule: bool = True) -> str:
        """The pack as prompt text, fenced. Marks the job as carrying it."""
        governance.mark_matter_content(self.matter_id, self.task, classification=self.classification,
                                       local_only=self.local_only)
        lines: list[str] = []
        if self.matter:
            lines.append("MATTER")
            lines += [f"{_FIELD_LABELS.get(k, k)}: {v}" for k, v in self.matter.items()]
            lines.append("")
        if self.facts:
            lines.append("RECORDED FACTS")
            for fact in self.facts:
                source = f" (source: {fact['source']})" if fact.get("source") else ""
                lines.append(f"[{fact['label']}] {fact['name']}: {fact['value']} — {fact['status']}{source}")
            lines.append("")
        if self.passages:
            lines.append("DOCUMENT PASSAGES")
            for p in self.passages:
                where = f", page {p['page']}" if p.get("page") else ""
                lines += [f"[{p['label']}] {p.get('title') or 'Document'}{where}", p["text"], ""]
        body = "\n".join(lines).rstrip() or "(Nothing is recorded for this matter yet.)"
        block = prompt_safety.fence(body, "matter")
        return f"{prompt_safety.RULE}\n\n{block}" if rule else block


def _worst(*tiers: str | None) -> str:
    known = [t for t in tiers if t]
    return max(known, key=registry.class_rank) if known else "internal"


def assemble(scope: MatterScope, *, document_uids: Sequence[str] | None = None,
             facts: Sequence[dict[str, Any]] | None = None, offset: int = 0,
             picks: Sequence[tuple[str, int]] | None = None) -> ContextPack:
    """Build the pack for the scope's task.

    `document_uids` narrows which of the matter's documents are read; it cannot
    reach outside the matter or past what the person may see. `facts` are
    recorded facts already read through the scope by the caller; they are
    included only if the task's profile allows facts. `offset` starts further
    into the passages, for a task that takes a document a window at a time;
    `omitted["passages"]` says whether more follow. `picks` names the passages
    to include, best first (`MatterScope.passages`); an empty list means none.
    """
    profile = scope.profile
    matter = scope.matter_record()
    budget = profile.max_chars
    redactions: dict[str, int] = {}
    flagged: set[str] = set()

    def clean(text: str) -> str:
        text = " ".join(str(text or "").split())
        flagged.update(prompt_safety.flagged(text))
        if profile.identifiers:
            return text
        text, counts = governance.redact(text)
        for kind, n in counts.items():
            redactions[kind] = redactions.get(kind, 0) + n
        return text

    kept_facts: list[dict[str, Any]] = []
    for i, fact in enumerate(list(facts or []) if profile.facts else [], start=1):
        value = clean(fact.get("value"))
        if not value or len(value) > budget:
            continue
        budget -= len(value)
        kept_facts.append({"label": f"F{i}", "name": fact.get("name") or fact.get("field_key"),
                           "field_key": fact.get("field_key"),
                           "value": value, "status": fact.get("status") or "recorded",
                           "source": fact.get("source"), "fact_uid": fact.get("fact_uid")})

    rows = scope.passages(document_uids=document_uids, limit=profile.max_passages + 1,
                          offset=offset, picks=picks) if profile.passages else []
    omitted = {"passages": max(0, len(rows) - profile.max_passages), "characters": 0}
    passages: list[dict[str, Any]] = []
    tiers: list[str] = [scope.matter.classification]
    for row in rows[:profile.max_passages]:
        text = clean(row.get("text"))
        if not text:
            continue
        if len(text) > budget:
            # Out of room. Count what is left out rather than cut a passage
            # mid-sentence and present the stump as what the document says.
            omitted["passages"] += 1
            omitted["characters"] += len(text)
            continue
        budget -= len(text)
        tiers.append(row.get("classification"))
        passages.append({"label": f"D{len(passages) + 1}", "document_uid": row["document_uid"],
                         "document_id": row.get("document_id"),
                         "title": row.get("title"), "document_type": row.get("document_type"),
                         "page": row.get("page_number"), "chunk_index": row.get("chunk_index"),
                         "chunk_id": row.get("chunk_id"), "text": text})

    pack = ContextPack(
        matter_id=scope.matter_id, matter_uid=scope.matter_uid, task=scope.task,
        local_only=profile.local_only, classification=_worst(*tiers), matter=matter,
        passages=passages, facts=kept_facts,
        omitted={k: v for k, v in omitted.items() if v}, redactions=redactions, flagged=sorted(flagged),
    )
    _record(scope, pack)
    return pack


def _record(scope: MatterScope, pack: ContextPack) -> None:
    from Backend.orchestration import audit
    from Backend.orchestration.contracts import AuditEventType
    from Backend.orchestration.runtime import current

    job = current()
    written = audit.record(
        AuditEventType.MATTER_CONTEXT_ASSEMBLED,
        organization_id=scope.org_id, actor_id=scope.principal.user_id,
        resource_type="matter", resource_id=scope.matter_uid,
        job_id=(job.job.get("id") if job is not None else None),
        matter_id=scope.matter_id, action=f"context.{pack.task}", decision="ALLOW",
        actor_type=scope.principal.actor_type,
        metadata={
            "task": pack.task, "purpose": scope.profile.purpose, "routing": scope.profile.routing,
            "classification": pack.classification,
            "documents": len({p["document_uid"] for p in pack.passages}),
            "passages": len(pack.passages), "facts": len(pack.facts),
            "matter_fields": sorted(pack.matter),
            "characters": sum(len(p["text"]) for p in pack.passages) + sum(len(f["value"]) for f in pack.facts),
            "omitted": pack.omitted, "redactions": pack.redactions,
            "instruction_shaped": len(pack.flagged),
        },
    )
    if written is None:
        # No record, no content: the same rule an external transfer follows.
        raise ScopeError("audit_unavailable",
                         "This matter's content could not be read just now: the record of doing so "
                         "could not be written. Try again shortly.", status=503)
