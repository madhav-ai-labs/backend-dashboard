"""Carrying research into the rest of the matter: an argument, a draft, the matter's details.

    to_argument(matter_uid, item_uid, argument_uid, acknowledge=...)
    for_draft(matter_uid, item_uids, acknowledge=...)
    to_context(matter_uid, kind, value, question_uid=...)

Research becomes part of a matter only when a lawyer carries it there, and
only what a lawyer chose: a saved authority, the proposition and the note they
wrote on it, a passage that was verified in its paragraph. Nothing Madhav
wrote about an authority travels as if it were the authority.

**The verification gate.** An authority whose verification is incomplete (its
treatment not checked, a passage not verified) can still be carried: the
lawyer may have read it themselves. But not silently. The first call answers
`409 verification_required` naming what is unverified, in the specification's
words; the lawyer acknowledges, and the acknowledgement is recorded in the
trail with their name. That is the "human verification gate" (§81), and it
cannot be passed by a default.

* **To an argument**: the saved authority becomes an authority of the matter
  (`matter_records`), linked to the argument as supporting or opposing as the
  lawyer marked it.
* **For a draft**: the citations and the lawyer's propositions, as the text
  the drafting request's "case citations" field takes. Set-aside authorities
  are refused.
* **To the matter's details**: a provision the research identified is offered
  as a proposal (origin `research`), which a lawyer accepts or rejects like any
  other. A research question may become an issue. Research findings are never
  written into the matter's facts directly.
"""
from __future__ import annotations

from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace import engine, facts, links, records
from Backend.casespace.facts import Candidate, ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, items, questions
from Backend.db import db_cursor, fetch_one, to_jsonable

CONTEXT_KINDS: tuple[str, ...] = ("provision", "issue")


def _gate(views: list[dict[str, Any]], acknowledge: bool) -> list[dict[str, Any]]:
    """What is unverified among the things about to be carried."""
    open_ = []
    for view in views:
        parts = (view.get("verification") or {}).get("parts") or {}
        missing = [k for k in ("identity", "citation", "passage", "treatment") if parts.get(k, "verified") not in
                   ("verified", "checked")]
        if missing:
            open_.append({"item_uid": view["item_uid"], "title": view["title"], "unverified": missing})
    if open_ and not acknowledge:
        raise ContextError(
            "verification_required",
            "Verification incomplete — review original source before relying on this authority. "
            + "; ".join(f"{o['title']}: {', '.join(o['unverified'])} not verified" for o in open_[:4])
            + ". Confirm that you have reviewed it to continue.")
    return open_


def _authority(matter_uid: str, item_uid: str, who: Principal) -> dict[str, Any]:
    view = items.get(matter_uid, item_uid, who=who)
    if view["kind"] not in ("authority", "passage") or not view.get("case_uid"):
        raise FieldError("Only a saved authority or passage can be carried.")
    if view["state"] != "saved":
        raise ContextError("not_current", "That authority was set aside. Restore it to rely on it.")
    return view


def to_argument(matter_uid: str, item_uid: str, argument_uid: str, *, acknowledge: bool = False,
                who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    view = _authority(matter_uid, item_uid, p)
    argument = records.get(matter_uid, argument_uid, who=p)
    if argument["kind"] != "argument":
        raise FieldError("That is not an argument.")
    reviewed = _gate([view], acknowledge)
    existing = fetch_one("SELECT record_uid::text AS record_uid FROM matter_records WHERE matter_id = %s "
                         "AND kind = 'authority' AND dedupe_key = %s", [matter.id, f"research:{view['case_uid']}"])
    if existing is None:
        with db_cursor(commit=True) as cur:
            facts._lock(cur, matter)
            made = records.insert(
                cur, matter, "authority", view["title"], state="to_review", status="user_provided", origin="research",
                source_type="research", source_uid=view["item_uid"], source_label="Saved in this matter's research",
                dedupe_key=f"research:{view['case_uid']}", actor=p,
                data={"case_uid": view["case_uid"], "citation": view.get("citation"), "court": view.get("court"),
                      "decision_date": str(view["year"]) if view.get("year") else None,
                      "paragraphs": [str(view["paragraph_number"])] if view.get("paragraph_number") is not None else [],
                      # The lawyer's own proposition, and the passage they kept. Not Madhav's analysis.
                      "proposition": view.get("proposition"), "passage": view.get("passage"),
                      "stance": view["stance"] if view["stance"] in ("supporting", "opposing", "neutral") else None})
        record_uid = made["record_uid"] if made else None
    else:
        record_uid = existing["record_uid"]
    relation = {"supporting": "supports", "opposing": "opposes"}.get(view["stance"], "related")
    try:
        linked = links.create(matter_uid, "record", record_uid, "record", argument["record_uid"], relation, who=p)
    except ContextError as exc:
        if exc.code != "duplicate":
            raise
        linked = None
    with db_cursor(commit=True) as cur:
        row = fetch_one("SELECT id, question_id FROM matter_research_items WHERE item_uid::text = %s", [item_uid])
        access.record(cur, matter, p, "transferred", question_id=row.get("question_id"), item_id=row["id"],
                      case_uid=view["case_uid"],
                      detail={"to": "argument", "relation": relation, "acknowledged_unverified": bool(reviewed),
                              "unverified": [u for r in reviewed for u in r["unverified"]]})
    return to_jsonable({"authority_record_uid": record_uid, "argument_uid": argument["record_uid"],
                        "relation": relation, "already_linked": linked is None,
                        "acknowledged": reviewed,
                        "note": "The authority is linked to the argument. Whether to adopt the argument is yours."})


def for_draft(matter_uid: str, item_uids: list[str], *, acknowledge: bool = False, who: Principal | None = None
              ) -> dict[str, Any]:
    """Saved authorities as what a drafting request takes. Nothing is drafted here."""
    matter, p = access.writer(matter_uid, who)
    if not item_uids:
        raise FieldError("Choose the authorities to carry into the draft.")
    views = [_authority(matter_uid, uid, p) for uid in dict.fromkeys(item_uids)][:20]
    reviewed = _gate(views, acknowledge)
    lines, sources = [], []
    for view in views:
        line = view["title"] + (f", {view['citation']}" if view.get("citation") else "")
        if view.get("paragraph_number") is not None:
            line += f", para {view['paragraph_number']}"
        if view.get("proposition"):
            line += f" — for the proposition (counsel's): {view['proposition']}"
        if view["stance"] == "opposing":
            line += " [contrary authority: to be distinguished or disclosed]"
        lines.append(line)
        sources.append({"item_uid": view["item_uid"], "case_uid": view["case_uid"], "title": view["title"],
                        "citation": view.get("citation"), "stance": view["stance"],
                        "passage_verified": ((view.get("verification") or {}).get("parts") or {}).get("passage")
                        == "verified"})
    with db_cursor(commit=True) as cur:
        access.record(cur, matter, p, "transferred",
                      detail={"to": "draft", "authorities": len(views), "acknowledged_unverified": bool(reviewed)})
    return to_jsonable({
        # Goes in the drafting request's `case_citations`. The drafting rules already say:
        # use only the authorities supplied, and explain the principle of each.
        "case_citations": "\n".join(f"- {line}" for line in lines),
        "authorities": sources, "acknowledged": reviewed,
        "note": "Only what you saved travels: each authority's citation, and the proposition you wrote for it. "
                "Madhav's analysis of a judgment is not carried as if the judgment said it.",
    })


def to_context(matter_uid: str, kind: str, value: str, *, question_uid: str | None = None,
               who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    if kind not in CONTEXT_KINDS:
        raise FieldError(f"Research cannot be carried into the matter as a '{kind}'.")
    text = " ".join(str(value or "").split())
    if len(text) < 3:
        raise FieldError("Say what to carry.")
    question_id = None
    if question_uid:
        from Backend.casespace.research.search import _question_id

        question_id = _question_id(matter, question_uid)
    if kind == "provision":
        # Offered, not recorded: a provision research turned up is the matter's
        # only when a lawyer accepts it from the review queue.
        outcome = engine.submit(matter, [Candidate(
            field_key="provisions", value=text, status="user_provided", origin="research", method="user",
            source_type="research", source_uid=str(question_uid or ""),
            source_label="Identified in this matter's research")], actor=p)
        result = {"proposed": outcome["proposed"], "skipped": outcome["skipped"],
                  "note": "Offered for review. It is recorded on the matter only if a lawyer accepts it."
                  if outcome["proposed"] else "The matter already records this, or it is already waiting for review."}
    else:
        made = records.create(matter_uid, "issue", text if text.endswith("?") else f"{text.rstrip('.')}?",
                              data={"issue_type": "legal"}, source={"label": "Raised by this matter's research"},
                              who=p)
        result = {"issue_record_uid": made["record_uid"], "note": "Added to the matter's issues as yours."}
    with db_cursor(commit=True) as cur:
        access.record(cur, matter, p, "transferred", question_id=question_id, detail={"to": kind})
    return to_jsonable({"kind": kind, **result})


def question_from_suggestion(matter_uid: str, question: str, source: dict[str, Any], *, who: Principal | None = None
                             ) -> dict[str, Any]:
    """A lawyer took up a suggested research question. It is theirs now, and
    remembers what it was asked about."""
    return questions.create(matter_uid, question, origin="suggested", source=source, who=who)
