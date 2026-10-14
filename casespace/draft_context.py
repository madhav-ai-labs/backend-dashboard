"""Drafting for a matter: what is already known goes in, and only what is
missing is asked.

    readiness(matter_uid, draft_type)        what is known, what is missing, what disagrees
    apply(request)                           inside a generation job: the matter's context for this draft
    after_generate(artifact, context)        what the lawyer said while asking, offered back for review
    offer(artifact, text)                    the same, for something said while editing
    drafts(matter_uid) / built_on(...)       what a draft was built on, and what has changed since
    duplicate / compare / delete             the rest of a draft's life inside its matter

Drafting inside a matter is the same drafting as everywhere else
(`drafting/drafting_router.py`): the same templates, the same checks, the same
artifact. What changes is where the facts come from. Outside a matter the
lawyer types them. Inside one, what the matter already records is put in front
of the model, each fact with how it is known and where it came from, with the
passages of the matter's own documents that bear on the request.

Four rules:

* **One matter.** The context is the matter named on the request, read as the
  person the draft is for, through a scope (`casespace/scope.py`). There is no
  way to name a second matter, and a job that has read one refuses another.
* **A detail whose sources disagree is not chosen for the lawyer.** It is left
  out, the model is told to leave a placeholder, and the answer says which.
* **Nothing said while drafting changes the matter.** A new fact in an
  instruction ("the accused was actually arrested on 16 March") is offered as a
  proposal to review. It is recorded only when a lawyer accepts it.
* **A draft remembers what it was built on.** `metadata.context_used` names the
  facts and passages it was given; when one of those facts later changes, the
  draft says so when it is next listed or opened. It is not rewritten.

Where a matter's content may be processed is decided for the job, not here
(`llm/governance.route`): the pack marks the job when it is rendered.
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field as dc_field
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import context as cs_context, engine, extraction, facts, fields, scope as cs_scope
from Backend.casespace.facts import Candidate, ContextError
from Backend.casespace.fields import FieldError
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.llm import prompt_safety

log = logging.getLogger("madhav.casespace.drafting")


# ---------------------------------------------------------------------------
# What a draft needs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Need:
    key: str
    label: str
    #: Asked only when none of `fields` is known.
    question: str
    #: The context fields that answer it, most specific first.
    fields: tuple[str, ...]
    #: The request slot it fills (`drafting_router.DraftRequest`), if it has one.
    slot: str | None = None


_PARTY = Need("party", "Petitioner / applicant", "Who is the petitioner or applicant?", ("petitioner", "client"),
              "party_name")
_APPLICANT = Need("party", "Applicant", "Who is the applicant?", ("petitioner", "accused", "client"), "party_name")
_COMPLAINANT = Need("party", "Complainant", "Who is the complainant?", ("complainant", "petitioner", "client"),
                    "party_name")
_OPPOSITE = Need("opposite_party", "Respondent", "Who is the respondent or opposite party?",
                 ("respondent", "opposing_party"), "opposite_party")
_COURT = Need("court", "Court", "Which court is this for?", ("court",), "court")
_FIR = Need("fir_number", "FIR number", "What is the FIR number?", ("fir_number",), "fir_number")
_STATION = Need("police_station", "Police station", "Which police station registered the FIR?",
                ("police_station",), "police_station")
_PROVISIONS = Need("provisions", "Sections", "Which sections or provisions is this under?", ("provisions",),
                   "act_sections")
# An arrest date does not answer this: someone arrested may since have been released.
_CUSTODY = Need("custody", "Custody", "Is the applicant in custody, and since when?",
                ("custody_since", "custody_status"), "custody_since")

# Before arrest the question is whether there has been one: "No arrest yet;
# notice under Section 41A was issued" answers it.
_ARREST_STATUS = Need("custody", "Custody / arrest status", "What is the current custody or arrest status?",
                      ("custody_status", "custody_since"), None)

#: Used when known, never asked for.
_WHEN_KNOWN: tuple[tuple[str, str], ...] = (("fir_date", "fir_date"), ("relief_sought", "relief_sought"))
#: Families of document that are not addressed to a court.
_NO_COURT = frozenset({"notice", "commercial", "general"})
#: Bail applications made by someone in custody.
_CUSTODY_VARIANTS = frozenset({"regular", "interim", "default", "medical", "temporary", "pending_appeal"})


def needs_for(template: dict[str, Any]) -> tuple[Need, ...]:
    """What this kind of document cannot be drafted without."""
    family, doc_type, variant = template.get("family"), template.get("document_type"), template.get("variant")
    if doc_type == "research_memo":
        return ()
    party = _APPLICANT if doc_type == "bail" else _COMPLAINANT if doc_type in ("private_complaint",
                                                                                 "consumer_complaint") else _PARTY
    out: list[Need] = [party]
    if doc_type != "affidavit":
        out.append(_OPPOSITE)
    if family not in _NO_COURT:
        out.append(_COURT)
    if family == "criminal" and doc_type != "private_complaint":
        out += [_FIR, _STATION, _PROVISIONS]
    if doc_type == "bail":
        out.append(_CUSTODY if variant in _CUSTODY_VARIANTS else _ARREST_STATUS)
    return tuple(out)


def _template(draft_type: str) -> tuple[str, dict[str, Any]]:
    from Backend.drafting.template_matcher import is_acceptable, resolve_template
    from Backend.drafting.templates_registry import TEMPLATES

    match = resolve_template(draft_type)
    if not is_acceptable(match):
        raise FieldError(f"'{draft_type}' is not a kind of document Madhav drafts.")
    return match.template_key, TEMPLATES[match.template_key]


def _lc(label: str) -> str:
    """A label as it reads inside a sentence: "Court" becomes "court", and
    "FIR number" stays as it is."""
    first = label.split(" ", 1)[0]
    return label if first.isupper() and len(first) > 1 else label[:1].lower() + label[1:]


def _join(names: list[str]) -> str:
    names = [n for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------

def _field_views(matter_uid: str, who: Principal) -> dict[str, dict[str, Any]] | None:
    """The matter's fields as this person may see them, or None when they may
    not read what is recorded about it."""
    try:
        view = facts.context(matter_uid, who=who)
    except guard.AccessDenied:
        return None
    return {f["key"]: f for group in view["groups"] for f in group["fields"]}


def _values(view: dict[str, Any]) -> list[dict[str, Any]]:
    value = view.get("value")
    return value if isinstance(value, list) else [value] if value else []


def readiness(matter_uid: str, draft_type: str, *, who: Principal | None = None) -> dict[str, Any]:
    """What Madhav already has for this kind of document, and what it would
    have to ask. Nothing is generated and nothing is sent to a model."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require("artifact.create", res.in_matter(matter, "artifact", feature="drafting"), who=p, not_found=False)
    template_key, template = _template(draft_type)
    views = _field_views(matter_uid, p)
    pending: dict[str, dict[str, Any]] = {}
    if views is not None:
        from Backend.casespace import proposals

        for item in proposals.listing(matter_uid, status="pending", kind="fact", limit=100, who=p)["results"]:
            pending.setdefault(str(item["payload"].get("field_key")), item)

    known, missing, conflicting, awaiting = [], [], [], []
    asked: set[str] = set()
    for need in needs_for(template):
        asked.update(need.fields)
        have = next((views[k] for k in need.fields if views and k in views and views[k]["state"] == "known"), None)
        split = next((views[k] for k in need.fields if views and k in views and views[k]["state"] == "conflicting"),
                     None)
        waiting = next((pending[k] for k in need.fields if k in pending), None)
        if have is not None:
            values = _values(have)
            known.append({
                "need": need.key, "label": need.label, "field_key": have["key"],
                "values": [{"value": v["value"], "status": v["status"], "status_label": v["status_label"],
                            "source": v["source"]} for v in values],
                # Read by Madhav and not yet confirmed by anyone: used, and said to be.
                "unconfirmed": any(v["status"] in ("extracted", "suggested") for v in values),
            })
        elif split is not None:
            conflicting.append({"need": need.key, "label": need.label, "field_key": split["key"],
                                "values": [{"value": v["value"], "status_label": v["status_label"],
                                            "source": v["source"]} for v in split["values"]]})
        elif waiting is not None:
            awaiting.append({"need": need.key, "label": need.label,
                             "field_key": waiting["payload"].get("field_key"),
                             "value": waiting["payload"].get("value"), "proposal_uid": waiting["proposal_uid"]})
        else:
            f = fields.REGISTRY[need.fields[0]]
            missing.append({"need": need.key, "label": need.label, "question": need.question,
                            "field_key": f.key, "value_type": f.type})

    also = [v["label"] for k, v in (views or {}).items()
            if k not in asked and v["state"] == "known" and "drafting" in (v.get("affects") or [])]
    have_names = [_lc(k["label"]) for k in known] + [_lc(a) for a in also]
    parts = []
    if have_names:
        parts.append(f"I have the {_join(have_names)}.")
    if missing:
        names = _join([_lc(m["label"]) for m in missing])
        parts.append(f"I'm missing the {names}, which {'is' if len(missing) == 1 else 'are'} needed for this draft.")
    if conflicting:
        names = _join([_lc(c["label"]) for c in conflicting])
        parts.append(f"The sources disagree about the {names}. Settle {'it' if len(conflicting) == 1 else 'them'} "
                     "first, or the draft will leave a placeholder there.")
    if awaiting:
        names = _join([_lc(a["label"]) for a in awaiting])
        parts.append(f"The {names} {'was' if len(awaiting) == 1 else 'were'} given earlier and "
                     f"{'is' if len(awaiting) == 1 else 'are'} waiting for review.")
    if views is None:
        parts = ["You may draft in this matter, and may not read what is recorded about it. "
                 "The draft will use only what you type."]
    elif not parts:
        parts = ["Nothing more is needed to start this draft."]
    documents = None
    try:
        documents = len(cs_scope.open_scope(matter_uid, "draft", who=p).documents())
    except (guard.AccessDenied, cs_scope.ScopeError):
        pass
    return to_jsonable({
        "matter_uid": matter.uid, "draft_type": draft_type,
        "template": {"key": template_key, "title": template["title"], "family": template["family"]},
        "known": known, "also_known": also, "missing": missing, "conflicting": conflicting,
        "awaiting_review": awaiting,
        # True when nothing has to be asked. A draft can still be started
        # when it is false: what is missing becomes a placeholder.
        "ready": not missing and not conflicting,
        "summary": " ".join(parts),
        # How many of the matter's documents this person's draft could draw on.
        "documents": documents,
        "context_readable": views is not None,
    })


# ---------------------------------------------------------------------------
# The context for one generation
# ---------------------------------------------------------------------------

GUIDANCE = (
    "THIS MATTER\n"
    "The block below is what this matter's CaseSpace records, and passages from its own documents. Use it as\n"
    "the facts of this matter:\n"
    "- Where a line above says [TO BE SPECIFIED], take the detail from RECORDED FACTS if it is recorded there.\n"
    "- A fact marked Extracted or Suggested was read from a document and has not been confirmed by the lawyer.\n"
    "  Use it as recorded. Do not strengthen it, and do not add detail it does not give.\n"
    "- Do not state anything about this matter that is not in the instructions, the recorded facts or the\n"
    "  passages. Where a needed fact is not there, leave a bracketed placeholder for the lawyer.\n"
    "- When you rely on a passage, you may refer to the document by its name and page. Do not quote the labels\n"
    "  (F1, D1) in the document."
)
_UNSURE = "Do not choose between them. Leave a bracketed placeholder for each, to be confirmed by the lawyer."

#: How an edit is told to use the same block. It is material for the
#: instruction, never a second instruction: the draft changes only where asked.
REFINE_GUIDANCE = (
    "THIS MATTER\n"
    "The block below is what this draft's matter records, and passages from its own documents. It is material\n"
    "for the refinement instruction, not a second instruction:\n"
    "- Use a recorded fact or a passage only where the instruction asks for a change it bears on. Leave every\n"
    "  other part of the draft exactly as it is, even where it differs from what is recorded.\n"
    "- A fact marked Extracted or Suggested was read from a document and has not been confirmed by the lawyer.\n"
    "  Use it as recorded. Do not strengthen it, and do not add detail it does not give.\n"
    "- Do not quote the labels (F1, D1) in the document."
)
_UNSURE_REFINE = ("Where the instruction bears on one of them, do not choose between the sources: leave a bracketed "
                  "placeholder, to be confirmed by the lawyer.")


@dataclass
class DraftContext:
    """What one generation was given about its matter."""

    used: bool = False
    #: Why not, when `used` is false: `outside_job`, `no_access`, `not_installed`.
    reason: str | None = None
    matter_uid: str | None = None
    matter_id: int | None = None
    task: str | None = None
    block: str = ""
    facts: list[dict[str, Any]] = dc_field(default_factory=list)
    passages: list[dict[str, Any]] = dc_field(default_factory=list)
    conflicting: list[str] = dc_field(default_factory=list)
    #: request slot -> the field it was filled from.
    filled: dict[str, str] = dc_field(default_factory=dict)
    omitted: dict[str, int] = dc_field(default_factory=dict)
    #: What the lawyer themselves supplied on the request, before anything was filled in.
    supplied: dict[str, str] = dc_field(default_factory=dict)
    instructions: str = ""

    def as_metadata(self) -> dict[str, Any]:
        """What the artifact keeps: which facts and passages, never their text
        beyond the value a fact had (needed to say later that it changed)."""
        return {"used": self.used, "reason": self.reason, "task": self.task,
                "facts": [{"field_key": f["field_key"], "label": f["name"], "fact_uid": f.get("fact_uid"),
                           "value": f["value"], "status": f["status"]} for f in self.facts],
                "passages": self.passages, "conflicting": self.conflicting, "filled": self.filled,
                "omitted": self.omitted}

    def summary(self) -> dict[str, Any]:
        return {"used": self.used, "reason": self.reason, "facts": len(self.facts),
                "documents": len({p["document_uid"] for p in self.passages}), "passages": len(self.passages),
                "conflicting": [fields.get(k).label for k in self.conflicting], "filled": sorted(self.filled),
                "omitted": self.omitted}


#: Request slots a lawyer may type, and the field each one states.
_SLOT_FIELDS: dict[str, str] = {"party_name": "petitioner", "opposite_party": "respondent", "court": "court",
                                "fir_number": "fir_number", "fir_date": "fir_date",
                                "police_station": "police_station", "custody_since": "custody_since"}
_SLOT_ONLY: dict[str, tuple[str, ...]] = {"custody_since": ("custody_since",)}
_STOP = frozenset("""the and for with that this from have has been will shall into under upon which their there
draft application petition please make write prepare court case matter against section sections""".split())
_WORD = re.compile(r"[a-z][a-z0-9]{3,}")


def safe_for_slot(value: str, status: str) -> bool:
    """Whether a recorded value may be written into the prompt outside the
    marked block. A lawyer's own statement may. Something read from a paper may
    only if it is short and reads like a value, not like a sentence addressed
    to the model; otherwise it stays inside the block, where it is material."""
    if status in ("User-confirmed", "User-provided"):
        return len(value) <= 600
    return len(value) <= 120 and "\n" not in value and not prompt_safety.flagged(value)


def _query(text: str) -> str:
    words = []
    for w in _WORD.findall(str(text or "").casefold()):
        if w not in _STOP and w not in words:
            words.append(w)
    return " OR ".join(words[:12])


def _picks(scope: cs_scope.MatterScope, request) -> list[tuple[str, int]]:
    """The passages of the matter's documents that bear on this request: the
    ones that share its words, then the ones closest to it in meaning."""
    return _picks_for(scope, " ".join(str(x or "") for x in (request.title, request.instructions,
                                                              request.relief_sought)))


def _picks_for(scope: cs_scope.MatterScope, asked: str) -> list[tuple[str, int]]:
    """`_picks` for any text: a generation's request, or an editing instruction."""
    if not scope.profile.passages:
        return []
    exact =cs_scope.search_passages(scope, _query(asked), limit=scope.profile.max_passages) if _query(asked) else []
    near: list[dict[str, Any]] = []
    from Backend.config import get_settings

    if get_settings().enable_embeddings and asked.strip():
        try:
            from Backend.retrieval.embedder import embed_query

            vector = embed_query(asked[:600])
            if vector is not None:
                near = cs_scope.semantic_passages(scope, vector, limit=scope.profile.max_passages)
        except Exception:  # noqa: BLE001 - the embedding model is optional; a draft does not wait on it
            log.info("draft context: passages by meaning were not available")
    picks: list[tuple[str, int]] = []
    for pair in zip(exact + [None] * len(near), near + [None] * len(exact)):
        for hit in pair:
            if hit is not None and (hit["document_uid"], hit["chunk_index"]) not in picks:
                picks.append((hit["document_uid"], int(hit["chunk_index"])))
    return picks[:scope.profile.max_passages]


def _job_scope(job, matter_uid: str) -> cs_scope.MatterScope | None:
    """The matter's scope for this job's drafting task, as the person the job
    is for. None when they may not read the matter for drafting."""
    for task in ("draft", "draft_facts"):
        try:
            return cs_scope.for_job(job.tenant, {"matter_uid": matter_uid}, task)
        except guard.AccessDenied:
            continue
        except cs_scope.ScopeError as exc:
            # The matter can be seen and cannot be worked on now (it is
            # scheduled for deletion): say so, in the job's own terms.
            from Backend.orchestration.contracts import OrchestrationError

            raise OrchestrationError("conflict", exc.message, data={"code": exc.code}) from None
    return None


def _pack(scope: cs_scope.MatterScope, picks: list[tuple[str, int]]):
    """The matter's context pack for a drafting task: its recorded facts (when
    the person may read them) and the chosen passages. Returns the pack and the
    keys whose sources disagree."""
    known: list[dict[str, Any]] = []
    conflicting: list[str] = []
    if guard.check("section.view", res.section(scope.matter, facts.SECTION), who=scope.principal).allowed:
        known, conflicting = facts.for_task(scope)
        # What drafting uses first, so a tight budget drops the least relevant.
        known.sort(key=lambda f: 0 if "drafting" in fields.get(f["field_key"]).affects else 1)
    pack = cs_context.assemble(scope, facts=known, picks=picks)
    # The matter's own row holds one value for a few details (its court, its
    # case number). Where the sources now disagree about one of them, that
    # value is one side of the disagreement, and it is left out like the rest.
    for key in conflicting:
        column = fields.get(key).column
        if column:
            pack.matter.pop(column, None)
    return pack, conflicting


def _block(guidance: str, pack, conflicting: list[str], unsure: str) -> str:
    lines = [guidance]
    if conflicting:
        lines.append(f"- The matter's sources disagree about: {_join([fields.get(k).label for k in conflicting])}. "
                     f"{unsure}")
    if pack.omitted:
        lines.append("- Not everything in the matter is shown here. Do not assume that what is absent does not exist.")
    return "\n" + "\n".join(lines) + "\n\n" + pack.render(rule=True)


def apply(request):
    """The matter's context for one generation. Returns the request with its
    empty slots filled from what is recorded, and what was used.

    Called inside the generation job. Outside one (the pre-orchestration path)
    nothing of the matter is read: a matter's content reaches a model only
    inside a job, where its routing is decided and recorded.
    """
    from Backend.orchestration.runtime import current

    supplied = {slot: str(getattr(request, slot)) for slot in (*_SLOT_FIELDS, "act_sections")
                if getattr(request, slot, None)}
    base = DraftContext(supplied=supplied, instructions=request.instructions or "", matter_uid=request.matter_uid)
    if not request.matter_uid:
        return request, base
    if not facts.available():
        base.reason = "not_installed"
        return request, base
    job = current()
    if job is None:
        base.reason = "outside_job"
        return request, base

    scope = _job_scope(job, request.matter_uid)
    if scope is None:
        base.reason = "no_access"
        return request, base

    pack, conflicting = _pack(scope, _picks(scope, request))

    by_key: dict[str, list[dict[str, Any]]] = {}
    for fact in pack.facts:
        by_key.setdefault(fact["field_key"], []).append(fact)
    _key, template = _template(request.draft_type)
    update: dict[str, Any] = {}
    filled: dict[str, str] = {}
    slots = [(n.slot, n.fields) for n in needs_for(template) if n.slot] + [(s, (k,)) for k, s in _WHEN_KNOWN]
    for slot, keys in slots:
        if getattr(request, slot, None):
            continue                                 # what the lawyer typed always wins
        # A slot that holds one particular thing is filled only from the field
        # that is that thing: an arrest date is not the day custody began.
        for key in _SLOT_ONLY.get(slot, keys):
            values = [f for f in by_key.get(key, []) if safe_for_slot(f["value"], f["status"])]
            if not values or (fields.get(key).type == "date" and len(values) > 1):
                continue
            update[slot] = ", ".join(f["value"] for f in values)
            filled[slot] = key
            break

    block = _block(GUIDANCE, pack, conflicting, _UNSURE)
    ctx = DraftContext(
        used=True, matter_uid=scope.matter_uid, matter_id=scope.matter_id, task=scope.task, block=block,
        facts=[{**f} for f in pack.facts], passages=pack.sources(), conflicting=conflicting, filled=filled,
        omitted=pack.omitted, supplied=supplied, instructions=request.instructions or "")
    return (request.model_copy(update=update) if update else request), ctx


def for_refine(artifact: dict[str, Any], instruction: str) -> DraftContext:
    """The matter's context for one edit of one of its drafts.

    The same pack generation is given, chosen for the instruction instead of a
    request, and with nothing filled in: a refine changes the draft only where
    it is asked to. Like `apply` it runs only inside the job. Assembling the
    pack is also what marks the job as this matter's content (it is marked
    anyway: `orchestration/operations/drafting._mark_matter_draft`).
    """
    from Backend.orchestration.runtime import current

    base = DraftContext(instructions=instruction or "")
    if not artifact.get("matter_id"):
        return base
    matter = res.matter(id=int(artifact["matter_id"]))
    if matter is None:
        base.reason = "no_access"
        return base
    base.matter_uid, base.matter_id = matter.uid, matter.id
    if not facts.available():
        base.reason = "not_installed"
        return base
    job = current()
    if job is None:
        base.reason = "outside_job"
        return base
    scope = _job_scope(job, matter.uid)
    if scope is None:
        base.reason = "no_access"
        return base
    pack, conflicting = _pack(scope, _picks_for(scope, instruction or ""))
    return DraftContext(
        used=True, matter_uid=scope.matter_uid, matter_id=scope.matter_id, task=scope.task,
        block=_block(REFINE_GUIDANCE, pack, conflicting, _UNSURE_REFINE),
        facts=[{**f} for f in pack.facts], passages=pack.sources(), conflicting=conflicting,
        omitted=pack.omitted, instructions=instruction or "")


# ---------------------------------------------------------------------------
# Something said while drafting
# ---------------------------------------------------------------------------

_YEARLESS = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(January|February|March|April|May|June|July|August|September|"
                       r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b\.?(?!\s*,?\s*\d{4})",
                       re.IGNORECASE)
_NEGATED = re.compile(r"(?i)\b(?:not|instead of|rather than|and not|was not|wasn't)\s+(?:on\s+|from\s+)?$")
_DATE_FIELDS = tuple(k for k, f in fields.REGISTRY.items() if f.type == "date" and k in extraction.CUES
                     and k not in ("last_hearing_date", "next_hearing_date"))
#: A sentence that says where the person stands with arrest or custody.
_CUSTODY_SAID = re.compile(r"(?i)\b(?:no arrest (?:yet|so far|has been made)|not (?:yet )?(?:been )?arrested|"
                           r"in (?:judicial|police) custody|released on (?:interim |regular |anticipatory )?bail|"
                           r"on interim bail|is absconding|has surrendered)\b")


def said(text: str, held: dict[str, str]) -> list[dict[str, Any]]:
    """What a lawyer's own sentences state about the matter, by fixed patterns.

    A date in a sentence that names exactly one dated detail ("arrested on 16
    March 2026" names the arrest date and nothing else); an FIR number; a
    police station; sections under a named Act. `held` gives the date each
    field has now (ISO), which lends its year to a correction written without
    one ("16 March, not 14 March"). When in doubt, nothing: a sentence naming
    two details, or giving two dates, is not read.
    """
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(key: str, value: str, sentence: str) -> None:
        _text, norm = fields.normalise(fields.get(key).type, value)
        if (key, norm) not in seen:
            seen.add((key, norm))
            out.append({"field_key": key, "value": value, "quote": sentence[:600]})

    body = str(text or "")
    for cand in extraction.rule_candidates([{"text": body}]):
        if cand.field_key != "court":
            add(cand.field_key, str(cand.value), cand.quote or body[:300])
    for sentence in extraction._sentences(body):
        low = sentence.casefold()
        if _CUSTODY_SAID.search(sentence) and not extraction._DATE_TEXT.search(sentence) and len(sentence) <= 240:
            # "No arrest yet." is the custody status, in the lawyer's own words.
            add("custody_status", sentence.rstrip(" ."), sentence)
            continue
        named = [k for k in _DATE_FIELDS if any(p.search(low) for p in extraction._CUE_PATTERNS[k])]
        if len(named) != 1:
            continue
        key = named[0]
        dates: list[str] = []
        for m in extraction._DATE_TEXT.finditer(sentence):
            if not _NEGATED.search(sentence[:m.start()]) and fields.parse_date(m.group(1)):
                dates.append(m.group(1))
        if not dates and held.get(key):
            for m in _YEARLESS.finditer(sentence):
                if _NEGATED.search(sentence[:m.start()]):
                    continue
                guess = f"{m.group(1)} {m.group(2)} {held[key][:4]}"
                if fields.parse_date(guess):
                    dates.append(guess)
        if len({fields.parse_date(d) for d in dates}) == 1:
            add(key, dates[0], sentence)
    return out


def _held(matter: Resource, who: Principal) -> dict[str, dict[str, Any]]:
    """Each field's current values as this person may see them: the comparable
    forms, and one to show."""
    grouped, _docs = facts._current(matter, who)
    out: dict[str, dict[str, Any]] = {}
    for key, rows in grouped.items():
        out[key] = {"norms": {r["value_norm"] for r in rows}, "show": rows[-1]["value_text"],
                    "iso": next((r["value_norm"] for r in rows if re.fullmatch(r"\d{4}-\d{2}-\d{2}",
                                                                              str(r["value_norm"] or ""))), None)}
    return out


def _propose(matter: Resource, who: Principal, artifact_uid: str, items: list[dict[str, Any]],
             held: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Offer what was said for review. Nothing is recorded here."""
    candidates = []
    for item in items:
        f = fields.get(item["field_key"])
        _text, norm = fields.normalise(f.type, item["value"])
        if norm in (held.get(f.key) or {}).get("norms", set()):
            continue                                 # the matter already says this
        candidates.append(Candidate(
            field_key=f.key, value=item["value"], status="user_provided", origin="draft",
            method=item.get("method", "rule"), source_type="artifact", source_uid=artifact_uid,
            source_label="Said while drafting", quote=item.get("quote")))
    if not candidates:
        return []
    outcome = engine.submit(matter, candidates, actor=who,
                            batch_uid=str(uuid.uuid5(uuid.NAMESPACE_URL, f"madhav:draft:{artifact_uid}")))
    out = []
    said_by_uid = {r["proposal_uid"]: (r["payload"] or {}).get("value") for r in fetch_all(
        "SELECT proposal_uid::text AS proposal_uid, payload FROM matter_proposals WHERE matter_id = %s "
        "AND proposal_uid::text = ANY(%s)", [matter.id, [m["proposal_uid"] for m in outcome["proposed"]]])}
    for made in outcome["proposed"]:
        f = fields.get(made["field_key"])
        now = (held.get(f.key) or {}).get("show")
        value = said_by_uid.get(made["proposal_uid"])
        if made["relation"] == "conflicts" and now:
            message = (f"This appears to update “{f.label}” in the CaseSpace. "
                       f"Update it from {now} to {value}?")
        elif made["relation"] == "adds":
            message = f"This appears to add to “{f.label}” in the CaseSpace: {value}. Record it?"
        else:
            message = f"This appears to be new for the CaseSpace: “{f.label}”, {value}. Record it?"
        out.append({"proposal_uid": made["proposal_uid"], "field_key": f.key, "label": f.label, "value": value,
                    "current": now, "relation": made["relation"], "message": message})
    return out


def _matter_for(artifact: dict[str, Any]) -> Resource | None:
    return res.matter(id=int(artifact["matter_id"])) if artifact.get("matter_id") else None


def _history(matter: Resource, who: Principal, artifact_uid: str, action: str, **meta: Any) -> None:
    """A draft of this matter was made: one row for Case History. Its text and
    its title are the draft's own; neither is written here."""
    from Backend.authz import audit as authz_audit

    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, who, "MATTER_DRAFT_CHANGED", organization_id=matter.org_id, resource_type="artifact",
                           resource_id=artifact_uid, action=action, matter_id=matter.id, feature="drafting",
                           metadata={"artifact_uid": artifact_uid, **meta})


def after_generate(artifact: dict[str, Any], ctx: DraftContext) -> list[dict[str, Any]]:
    """After a draft is saved in a matter: what the lawyer typed that the
    matter does not record, offered back as proposals."""
    matter = _matter_for(artifact)
    if matter is None or not facts.available():
        return []
    who = guard.principal()
    _history(matter, who, artifact["artifact_uid"], "draft.create", context_used=bool(ctx.used))
    if not guard.check("section.view", res.section(matter, facts.SECTION), who=who).allowed:
        return []
    held = _held(matter, who)
    items = [{"field_key": _SLOT_FIELDS[slot], "value": value, "method": "user",
              "quote": f"{fields.get(_SLOT_FIELDS[slot]).label}: {value}"}
             for slot, value in ctx.supplied.items() if slot in _SLOT_FIELDS and slot not in ctx.filled]
    # The sections field is read by the same pattern as a sentence: "Sections
    # 302 and 34 IPC" is two provisions; "302/34" with no Act named is not read.
    typed = ". ".join(x for x in (ctx.instructions, ctx.supplied.get("act_sections")) if x)
    items += said(typed, {k: v["iso"] for k, v in held.items() if v["iso"]})
    return _propose(matter, who, artifact["artifact_uid"], items, held)


def offer(artifact: dict[str, Any], text: str) -> list[dict[str, Any]]:
    """A lawyer said something while editing a draft of a matter. If it states
    a detail the matter does not record, or records differently, offer it."""
    matter = _matter_for(artifact)
    if matter is None or not facts.available() or not str(text or "").strip():
        return []
    who = guard.principal()
    if not guard.check("section.view", res.section(matter, facts.SECTION), who=who).allowed:
        return []
    held = _held(matter, who)
    return _propose(matter, who, artifact["artifact_uid"],
                    said(text, {k: v["iso"] for k, v in held.items() if v["iso"]}), held)


# ---------------------------------------------------------------------------
# A matter's drafts, and what each was built on
# ---------------------------------------------------------------------------

def _artifact(matter: Resource, artifact_uid: str, who: Principal, verb: str = "view") -> dict[str, Any]:
    target = res.artifact(str(artifact_uid))
    if target is None or target.matter_id != matter.id or not guard.check("artifact.view", target, who=who).allowed:
        raise ContextError("not_found", "That draft is not in this matter.", status=404)
    if verb != "view":
        guard.require(f"artifact.{verb}", target, who=who, not_found=False)
    row = fetch_one("SELECT id, artifact_uid::text AS artifact_uid, title, artifact_type, content, content_json, "
                    "metadata, workflow_state, classification, created_at, updated_at FROM workspace_artifacts "
                    "WHERE id = %s", [target.id])
    return dict(row)


def _changes(used: dict[str, Any] | None, held: dict[str, dict[str, Any]], readable: bool) -> list[dict[str, Any]]:
    """Which of the facts a draft was given are no longer what the matter says."""
    out = []
    if not used or not used.get("used") or not readable:
        return out
    seen: set[str] = set()
    for item in used.get("facts") or []:
        key = str(item.get("field_key") or "")
        if not key or key in seen:
            continue
        try:
            f = fields.get(key, label=item.get("label"))
            _text, norm = fields.normalise(f.type, item.get("value"))
        except FieldError:
            continue
        now = held.get(key)
        # A field that holds several values at once changed if this one left it.
        if now is not None and norm in now["norms"]:
            continue
        seen.add(key)
        out.append({"field_key": key, "label": f.label, "was": item.get("value"),
                    "now": now["show"] if now else None,
                    "change": "changed" if now else "no_longer_recorded"})
    return out


def _stale_message(changes: list[dict[str, Any]]) -> str | None:
    if not changes:
        return None
    names = _join([f"“{c['label']}”" for c in changes])
    return (f"{names} {'has' if len(changes) == 1 else 'have'} changed in this CaseSpace since this draft "
            "was written. The draft has not been altered. Check it against the current details.")


def drafts(matter_uid: str, *, limit: int = 50, offset: int = 0, who: Principal | None = None) -> dict[str, Any]:
    """The matter's drafts, each saying whether it was built from the matter's
    context and whether that context has moved on since."""
    from Backend.retention.service import listed

    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require("artifact.view", res.in_matter(matter, "artifact", feature="drafting"), who=p)
    where, params = guard.scope("artifact", "view", "a", who=p)
    rows = fetch_all(
        f"SELECT a.artifact_uid::text AS artifact_uid, a.title, a.artifact_type, a.workflow_state, a.classification, "
        f"a.metadata -> 'context_used' AS context_used, a.metadata ->> 'duplicated_from' AS duplicated_from, "
        f"a.created_at, a.updated_at, u.full_name AS created_by FROM workspace_artifacts a "
        f"LEFT JOIN app_users u ON u.id = a.created_by_user_id WHERE {where} AND a.matter_id = %s AND {listed('a')} "
        f"ORDER BY a.updated_at DESC, a.id DESC", [*params, matter.id])
    readable = guard.check("section.view", res.section(matter, facts.SECTION), who=p).allowed
    held = _held(matter, p) if readable else {}
    out = []
    for row in rows[offset:offset + limit]:
        used = row.pop("context_used") or None
        changes = _changes(used, held, readable)
        out.append({**row, "context": {
            "used": bool(used and used.get("used")), "facts": len((used or {}).get("facts") or []),
            "passages": len((used or {}).get("passages") or []), "stale": bool(changes),
            "changed": [c["label"] for c in changes]}})
    return to_jsonable({"results": out, "total": len(rows), "has_more": offset + len(out) < len(rows),
                        "may_create": guard.check("artifact.create", res.in_matter(matter, "artifact",
                                                                                   feature="drafting"), who=p).allowed})


def in_matter(matter_uid: str, artifact_uid: str, *, who: Principal | None = None) -> None:
    """Whether this draft is one of this matter's, for the matter's own draft
    routes. Not found — for a draft of another matter, of no matter, of another
    firm, or one the reader may not see — is the only answer otherwise. What
    the route then does is checked again by the route it hands over to."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    _artifact(matter, artifact_uid, p)


def built_on(matter_uid: str, artifact_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """What one draft was given about its matter, and what has changed since."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    art = _artifact(matter, artifact_uid, p)
    used = (art.get("metadata") or {}).get("context_used") or None
    readable = guard.check("section.view", res.section(matter, facts.SECTION), who=p).allowed
    held = _held(matter, p) if readable else {}
    changes = _changes(used, held, readable)
    out: dict[str, Any] = {"artifact_uid": art["artifact_uid"], "title": art["title"],
                           "used": bool(used and used.get("used")), "changed": changes, "stale": bool(changes),
                           "message": _stale_message(changes)}
    if not out["used"]:
        reason = (used or {}).get("reason")
        out["note"] = {
            None: "This draft was not written from the CaseSpace's recorded details.",
            "no_access": "This draft was written without the CaseSpace's recorded details: the person who "
                         "asked for it could not read them.",
            "outside_job": "This draft was written without the CaseSpace's recorded details.",
            "not_installed": "This draft was written without the CaseSpace's recorded details.",
        }.get(reason, "This draft was not written from the CaseSpace's recorded details.")
        return to_jsonable(out)
    # What it was given, as far as this reader may see the same things now.
    out["facts"] = [{"field_key": f["field_key"], "label": f.get("label"), "status_then": f.get("status"),
                     # The value it had is shown only where the reader can see the field at all.
                     "value_then": f.get("value") if readable and (f["field_key"] in held or any(
                         c["field_key"] == f["field_key"] for c in changes)) else None}
                    for f in used.get("facts") or []] if readable else []
    sources = used.get("passages") or []
    ids = sorted({str(s["document_uid"]) for s in sources if s.get("document_uid")})
    seen_docs = {uid: cs_scope.visible_document(matter, p, uid) for uid in ids}
    out["documents"] = [{"document_uid": uid, "title": doc["title"],
                         "pages": sorted({s["page"] for s in sources if s.get("document_uid") == uid and s.get("page")})}
                        for uid, doc in seen_docs.items() if doc is not None]
    out["documents_unavailable"] = sum(1 for doc in seen_docs.values() if doc is None)
    out["conflicting_then"] = [fields.get(k).label for k in used.get("conflicting") or []]
    out["filled"] = used.get("filled") or {}
    return to_jsonable(out)


def duplicate(matter_uid: str, artifact_uid: str, *, title: str | None = None, who: Principal | None = None
              ) -> dict[str, Any]:
    """A copy of a draft, in the same matter, to work on separately. It keeps
    what the original was built on, and none of its earlier versions."""
    from Backend.artifacts.service import create_artifact

    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    art = _artifact(matter, artifact_uid, p)
    keep = {k: v for k, v in (art.get("metadata") or {}).items() if k in ("context_used",)}
    name = " ".join(str(title or "").split()) or f"{art['title']} (copy)"
    made = create_artifact(name[:300], art.get("content") or "", art.get("artifact_type") or "draft", matter.uid,
                           None, art.get("content_json") or {}, {**keep, "duplicated_from": art["artifact_uid"]})
    _history(matter, p, made["artifact_uid"], "draft.duplicate", duplicated_from=art["artifact_uid"])
    return to_jsonable({"artifact_uid": made["artifact_uid"], "title": made["title"],
                        "duplicated_from": art["artifact_uid"]})


def compare(matter_uid: str, artifact_uid: str, version_id: str, *, against: str | None = None,
            who: Principal | None = None) -> dict[str, Any]:
    """What changed between an earlier version of a draft and a later one (the
    current text unless `against` names another version)."""
    from Backend.drafting import refine

    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    art = _artifact(matter, artifact_uid, p)
    versions = {str(v.get("version_id")): v for v in (art.get("metadata") or {}).get("versions") or []
                if v.get("version_id")}
    if version_id not in versions or (against is not None and against not in versions):
        raise ContextError("not_found", "This draft has no such version.", status=404)
    before = versions[version_id].get("content") or ""
    after = versions[against].get("content") or "" if against else art.get("content") or ""
    changes = refine.diff_blocks(before, after)
    return to_jsonable({
        "artifact_uid": art["artifact_uid"], "from": version_id, "to": against or "current",
        "changes": [c.as_dict() for c in changes], "changed_paragraphs": len(changes),
        "affected_sections": refine.affected_sections(changes),
        "identical": not changes,
    })


def delete(matter_uid: str, artifact_uid: str, *, reason: str = "", who: Principal | None = None) -> dict[str, Any]:
    """Schedule a draft for deletion, like a document: hidden at once,
    restorable until it is purged. A legal hold refuses it."""
    from Backend.retention import deletion

    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    art = _artifact(matter, artifact_uid, p)
    return deletion.request(p, "artifact", art["artifact_uid"], reason=reason)


def purge_artifact(artifact_uid: str) -> dict[str, int]:
    """A draft that is purged takes what was quoted from it: an undecided
    proposal that came from it goes; a decided one, and a value a lawyer
    accepted from it, keep the decision and lose the sentence. Links to it go."""
    out: dict[str, int] = {}
    if not facts.available():
        return out
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM matter_proposals WHERE source_type = 'artifact' AND source_uid = %s "
                    "AND status = 'pending' RETURNING id", [artifact_uid])
        out["proposals_removed"] = len(cur.fetchall())
        cur.execute("UPDATE matter_proposals SET quote = NULL WHERE source_type = 'artifact' AND source_uid = %s "
                    "RETURNING id", [artifact_uid])
        out["proposals_unlinked"] = len(cur.fetchall())
        cur.execute("UPDATE matter_facts SET quote = NULL WHERE source_type = 'artifact' AND source_uid = %s "
                    "RETURNING id", [artifact_uid])
        out["values_unlinked"] = len(cur.fetchall())
        cur.execute("DELETE FROM matter_links WHERE (from_type = 'artifact' AND from_uid = %s) "
                    "OR (to_type = 'artifact' AND to_uid = %s) RETURNING id", [artifact_uid, artifact_uid])
        out["links_removed"] = len(cur.fetchall())
    return out
