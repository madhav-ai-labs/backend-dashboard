"""Reading one document into its matter: the two passes, and where each stops.

    scan(matter_uid, document_uid, tenant=...)   the rules pass: at once, no model
    read(scope, document_uid, ...)               the model pass: later, a window at a time

`scan` runs as the last step of an upload, as soon as the text exists. It needs
no model, so a lawyer who uploads an FIR sees its number and the sections
charged a moment later, labelled as extracted, each with its page. An uploaded
order becomes an order of the matter here too (`hearings.order_from_document`).

`read` is background work on the model, which is slow and shared. It takes the
document a few passages at a time. After each window it hands what the model
said — already checked against the passage (`casespace/extraction.py`) — on:
details to the update engine, dated events to the timeline, named people to the
people of the matter. It then writes down how far it got on the document
itself. So:

* a lawyer's own request pre-empts it between tokens, and it resumes at the
  window it was on rather than starting again;
* a crash or a restart loses at most the window in flight;
* reading the same window twice changes nothing: the engine skips what a source
  has already said, and an event or a person is recorded once.

A long document is read up to `extraction.MAX_WINDOWS` windows and then says it
stopped: `complete` is false and `pages_read` says how far. It never reports a
document as read when it was not.

Nothing here decides what a matter says. Details go to `engine.submit`, which
records, proposes or skips. Events and people are recorded as Madhav's
suggestions, to be confirmed, corrected or rejected. What a model read is
recorded as Madhav's work: no person is named as having entered it.
"""
from __future__ import annotations

import hashlib
import uuid
from typing import Any, Callable

from Backend.casespace import (context as cs_context, contradictions, engine, entities, extraction, facts, hearings,
                               records, scope as cs_scope)
from Backend.casespace.scope import MatterScope
from Backend.db import db_cursor

READ_VERSION = extraction.PROMPT_VERSION


class DocumentGone(LookupError):
    """The document is no longer in the matter, or no longer readable by the
    person this work is for. The job stops; nothing more is recorded."""


def batch_for(document_uid: str) -> str:
    """One batch per document, so everything proposed from it can be reviewed
    and decided together however many runs it took to read."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"madhav:read:{document_uid}"))


def _document(scope: MatterScope, document_uid: str) -> dict[str, Any]:
    found = scope.documents(uids=[document_uid])
    if not found:
        raise DocumentGone(f"Document {document_uid} is not readable in this matter")
    return found[0]


def _tally(total: dict[str, Any], outcome: dict[str, Any], dropped: list[dict[str, str]] | None = None) -> None:
    total["recorded"] += len(outcome["recorded"])
    total["proposed"] += len(outcome["proposed"])
    total["skipped"] += len(outcome["skipped"])
    total["conflicting"] = sorted(set(total["conflicting"]) | set(outcome["conflicting"]))
    total["affects"] = sorted(set(total["affects"]) | set(outcome["affects"]))
    for item in dropped or []:
        total["dropped"][item["reason"]] = total["dropped"].get(item["reason"], 0) + 1


def _empty() -> dict[str, Any]:
    return {"recorded": 0, "proposed": 0, "skipped": 0, "conflicting": [], "affects": [], "dropped": {},
            "events": 0, "people": 0}


def _people_from(cur, matter, candidates) -> int:
    """A detail that names a party (the accused, the complainant) also names a
    person of the matter."""
    made = 0
    for cand in candidates:
        role = entities.FIELD_ROLES.get(cand.field_key)
        if role is None:
            continue
        _row, outcome = entities.ensure(cur, matter, str(cand.value), role, status="suggested", origin="document",
                                        method=cand.method, document_id=cand.document_id,
                                        page_number=cand.page_number, quote=cand.quote)
        made += outcome == "created"
    return made


def scan(matter_uid: str, document_uid: str, *, tenant) -> dict[str, Any]:
    """The rules pass over the whole document. One pack, never sent to a model."""
    scope = cs_scope.for_job(tenant, {"matter_uid": matter_uid}, "scan")
    document = _document(scope, document_uid)
    pack = cs_context.assemble(scope, document_uids=[document_uid])
    total = _empty()
    candidates = extraction.rule_candidates(pack.passages)
    order = None
    with db_cursor(commit=True) as cur:
        facts._lock(cur, scope.matter)
        found = hearings.order_from_document(cur, scope.matter, pack.passages)
        order = found["order"]
        candidates += found["candidates"]
        total["people"] += _people_from(cur, scope.matter, candidates)
        authorities = _authorities_from(cur, scope.matter, document_uid, pack.passages)
        listed = _listed_from(cur, scope.matter, document_uid, document.get("id"))
    outcome = engine.submit(scope.matter, candidates, actor=None, batch_uid=batch_for(document_uid))
    _tally(total, outcome)
    found_now = contradictions.detect(scope.matter)
    return {**total, "passages": len(pack.passages), "batch_uid": outcome["batch_uid"],
            "order": order["record_uid"] if order else None, "contradictions": found_now["contradictions"],
            "gaps": found_now["gaps"], "authorities": authorities, **listed}


def _listed_from(cur, matter, document_uid: str, document_id: int | None) -> dict[str, int]:
    """Evidence and issues a paper lists under its own headings.

    ### Why these are records and not proposals

    `matter_proposals` holds one kind, `fact`, and Review & Fixing is a queue of
    *field values*. Every document-derived **record** — a timeline event, a
    contradiction, a gap, an order — is written to `matter_records` with a
    `status` saying how far it is to be trusted, and `RecordList` already draws
    "This is right" / reject on anything `extracted` or `suggested`. So the
    record store *is* the provisional store, with review already built, and
    these go there: a second mechanism would make two document-derived kinds
    behave unlike the other seven.

    ### What `suggested` claims, and what it does not

    ⚠️ **`suggested`, never `extracted`.** An order's date is in the paper's own
    words; "that a line under this heading is a piece of evidence in this case"
    is Madhav's reading of a list, and the lawyer may disagree with the reading
    itself rather than only with the words. The same distinction
    `_record_extras` already draws for a timeline event Madhav worded itself.

    ⛔ **An issue is only ever one the paper states under its own heading.**
    Nothing here reads the facts and frames a question; see `ISSUE_HEADINGS`.

    ⚠️ **It reads the document's own text, not the pack, because a heading is a
    line and the stored passages have none** — see `extraction.listed_under`. It
    goes through `scope.document_text`, which is the one door a matter's papers
    reach code by (`authz_leakage_check`); `_document` has already proved this
    one readable in this matter, so nothing is widened.
    """
    counts = {"evidence": 0, "issues": 0}
    if document_id is None:
        return counts
    text = cs_scope.document_text(matter, document_id)
    if not text:
        return counts
    peers = extraction.EVIDENCE_HEADINGS + extraction.ISSUE_HEADINGS
    for kind, headings, key, state in (
            ("evidence", extraction.EVIDENCE_HEADINGS, "evidence", None),
            ("issue", extraction.ISSUE_HEADINGS, "issues", "open"),
    ):
        for item in extraction.listed_under(text, headings, all_headings=peers):
            mark = hashlib.sha256(f"{document_uid}|{kind}|{item['text'].casefold()}".encode("utf-8")).hexdigest()[:24]
            row = records.insert(
                cur, matter, kind, item["text"][:300], state=state,
                # The paper's own heading, kept so a lawyer can see what Madhav
                # read this off rather than only what it concluded.
                body=f"Listed under \u201c{item['heading']}\u201d in this document.",
                status="suggested", origin="document", method="rule",
                # No page: `extracted_text` carries no page boundaries, and a
                # page number guessed from a character offset would be a figure
                # nothing measured. The quote is what locates it.
                document_id=document_id, quote=item.get("quote"),
                source_type="document", source_label=f"Listed under \u201c{item['heading']}\u201d",
                dedupe_key=f"listed:{mark}", actor=None)
            counts[key] += row is not None
    return counts


def _authorities_from(cur, matter, document_uid: str, passages) -> int:
    """Record the authorities a paper prints. "Cited in the papers", and no more.

    ⚠️ **`state="to_review"` and `status="extracted"` together are the whole
    claim being made.** The paper printed this name; nobody has said it is
    relied on, binding, good law, or relevant to anything. The kind's own
    default state is already `to_review`, which is why no screen has to be told
    to distrust these.

    ⚠️ **`origin="document"` is what separates these from saved research.**
    `research/transfer.py` writes an `authority` the lawyer *kept*, as
    `user_provided`/`research`, and the two must stay tellable apart — one is a
    lawyer's decision and the other is a regular expression's reading.

    ⚠️ **The dedupe key is scoped to the document**, not to the matter, so two
    papers that both cite one judgment each record it. That is deliberate: a
    lawyer asking "where did this come from" gets an answer per paper, and
    `records.insert` returns None for a repeat within one document.
    """
    written = 0
    for cite in extraction.citations_from(passages):
        title = cite["name"] if not cite["citation"] else f"{cite['name']}, {cite['citation']}"
        row = records.insert(
            cur, matter, "authority", title[:300], state="to_review",
            status="extracted", origin="document", method="rule",
            document_id=cite.get("document_id"), page_number=cite.get("page"), quote=cite.get("quote"),
            source_type="document", source_label="Cited in this document",
            dedupe_key=f"cited:{document_uid}:{cite['key']}"[:200], actor=None,
            data={"citation": cite["citation"], "passage": cite.get("quote"),
                  # Deliberately no `case_uid`: nothing here looked the judgment
                  # up, and a uid would claim it had been found in the corpus.
                  "source": "Cited in this document"})
        written += row is not None
    return written


def _record_extras(scope: MatterScope, document_uid: str, got: dict[str, Any], model_name: str | None,
                   job_id: int | None) -> tuple[int, int]:
    """Put the events and people one window yielded where they belong."""
    events = people = 0
    with db_cursor(commit=True) as cur:
        facts._lock(cur, scope.matter)
        for ev in got["events"]:
            key = hashlib.sha256(f"{document_uid}|{ev['date_iso']}|{ev['key']}".encode("utf-8")).hexdigest()[:24]
            row = records.insert(
                cur, scope.matter, "timeline_event", ev["what"], date=ev["date"],
                data={"time": ev["time"]} if ev["time"] else {},
                # Words taken straight from the passage are an extraction;
                # Madhav's own wording of them is a suggestion.
                status="extracted" if ev["verbatim"] else "suggested", origin="document", method="model",
                model_name=model_name, job_id=job_id, document_id=ev["document_id"], page_number=ev["page"],
                quote=ev["quote"], dedupe_key=f"event:{key}", actor=None)
            events += row is not None
        for person in got["people"]:
            _row, outcome = entities.ensure(cur, scope.matter, person["name"], person["role"], status="suggested",
                                            origin="document", method="model", document_id=person["document_id"],
                                            page_number=person["page"], quote=person["quote"])
            people += outcome == "created"
        people += _people_from(cur, scope.matter, got["candidates"])
    return events, people


def read(scope: MatterScope, document_uid: str, *, generate: Callable[[str], str], start: int = 0,
         model_name: str | None = None, job_id: int | None = None,
         between: Callable[[], None] | None = None,
         progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """The model pass, from window `start`. `between` is called before each
    window (cancellation, re-authorization); `progress` after each, with how
    far the reading has got, so a later run can pick up there."""
    batch = batch_for(document_uid)
    total = _empty()
    window = max(0, int(start))
    # `MAX_WINDOWS` budgets *this run*, counted from where the last one stopped,
    # so a document longer than one run's budget finishes across several runs
    # instead of stalling forever at the cap. See `extraction.MAX_WINDOWS`.
    limit = window + extraction.MAX_WINDOWS
    complete = False
    last_page: int | None = None
    while window < limit:
        if between is not None:
            between()
        _document(scope, document_uid)
        pack = cs_context.assemble(scope, document_uids=[document_uid], offset=window * extraction.WINDOW)
        if not pack.passages:
            complete = True
            break
        document_id = pack.passages[0].get("document_id")
        covered = facts.read_by_rule(scope.matter_id, int(document_id)) if document_id is not None else set()
        got = extraction.read_passages(pack, generate, model_name=model_name, job_id=job_id, covered=covered)
        outcome = engine.submit(scope.matter, got["candidates"], actor=None, batch_uid=batch)
        _tally(total, outcome, got["dropped"])
        events, people = _record_extras(scope, document_uid, got, model_name, job_id)
        total["events"] += events
        total["people"] += people
        pages = [p["page"] for p in pack.passages if p.get("page")]
        last_page = max(pages) if pages else last_page
        window += 1
        more = bool(pack.omitted.get("passages"))
        if progress is not None:
            progress({"windows_done": window, "pages_read": last_page, "complete": not more})
        if not more:
            complete = True
            break
    found = contradictions.detect(scope.matter)
    return {**total, "windows": window, "pages_read": last_page, "complete": complete, "batch_uid": batch,
            "version": READ_VERSION, "contradictions": found["contradictions"], "gaps": found["gaps"]}
