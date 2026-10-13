"""Research as a document: a memo for one question, or the list of saved authorities.

    memo(matter_uid, question_uid)         -> a draft in the matter (artifact), ready for the existing exporters
    authority_list(matter_uid, ...)        -> the same for the saved authorities

A memo is assembled from what the matter's research holds. Nothing is
generated for it. It says, in this order: the question; the position and
whose it is (a lawyer's adopted note, or a provisional working position,
never unlabelled); the authorities by the lawyer's own marking, each with its
citation, the lawyer's proposition for it and any verified passage; what was
set aside and why; what is unresolved; what was and was not searched; and how
the research was done.

It is created as an ordinary draft of the matter, so opening, editing and
exporting it (DOCX, Markdown, PDF) are the existing artifact routes, with
their own permissions. Creating it needs the right to create drafts in the
matter as well as to read its research, and is recorded in the trail.
"""
from __future__ import annotations

import html
from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.research import access, coverage, items, questions
from Backend.db import db_cursor, fetch_one, to_jsonable

_STANCES = (("supporting", "Supporting authorities"), ("opposing", "Contrary authorities"),
            ("neutral", "Other authorities"), ("unassessed", "Authorities not yet assessed"))
_POSITION = {"user_confirmed": "Research position (adopted by {who} on {when})",
             "provisional": "Provisional research position (not adopted)", "none": "Research position"}


def _e(text: Any) -> str:
    return html.escape(str(text or ""))


def _authority(view: dict[str, Any]) -> str:
    head = _e(view["title"]) + (f", {_e(view['citation'])}" if view.get("citation") else "")
    if view.get("court") or view.get("year"):
        head += f" ({_e(', '.join(str(x) for x in (view.get('court'), view.get('year')) if x))})"
    out = [f"<p><strong>{head}</strong></p>"]
    if view.get("proposition"):
        out.append(f"<p>Proposition (counsel's): {_e(view['proposition'])}</p>")
    parts = (view.get("verification") or {}).get("parts") or {}
    if view.get("passage") and parts.get("passage") == "verified":
        where = f"para {view['paragraph_number']}" if view.get("paragraph_number") is not None else "the judgment"
        out.append(f"<blockquote>{_e(view['passage'])}</blockquote><p>(From {where}; verified against the "
                   "judgment's text.)</p>")
    if view.get("note"):
        out.append(f"<p>Note: {_e(view['note'])}</p>")
    unverified = [k for k in ("citation", "passage", "treatment") if parts.get(k) not in (None, "verified", "checked")]
    if unverified:
        out.append(f"<p><em>Not verified: {_e(', '.join(unverified))}. Review the original source before relying "
                   "on this authority.</em></p>")
    return "\n".join(out)


def _coverage_html(block: dict[str, Any]) -> str:
    out = ["<h2>Research coverage</h2>", "<p>Searched: "
           + _e(", ".join(x["label"] for x in block["searched"]) or "nothing yet") + ".</p>", "<p>Not searched:</p><ul>"]
    out += [f"<li>{_e(n['label'])}: {_e(n['reason'])}</li>" for n in block["not_searched"]]
    out.append("</ul>")
    out += [f"<p>{_e(x)}</p>" for x in block["limits"]]
    return "\n".join(out)


def _create(matter, p: Principal, title: str, body: str, kind: str, question_id: int | None, detail: dict) -> dict:
    from Backend.artifacts.service import create_artifact

    made = create_artifact(title[:300], body, kind, matter.uid, None, {"source": "casespace.research"},
                           {"research_export": detail})
    with db_cursor(commit=True) as cur:
        access.record(cur, matter, p, "exported", question_id=question_id, detail={**detail, "as": kind})
    return {"artifact_uid": made["artifact_uid"], "title": made["title"], "artifact_type": kind,
            "export": {fmt: f"/artifacts/{made['artifact_uid']}/export/{fmt}" for fmt in ("docx", "md")},
            "note": "Created as a draft in this matter. It can be edited, and exported like any draft."}


def memo(matter_uid: str, question_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    view = questions.get(matter_uid, question_uid, who=p)
    row = fetch_one("SELECT id FROM matter_research_questions WHERE question_uid::text = %s AND matter_id = %s",
                    [str(question_uid), matter.id])
    block = coverage.build(["supreme_court_judgments"] + (["citation_treatment"] if any(
        c["key"] == "treatment" and c["state"] == "done" for c in view["completeness"]["checks"]) else []))
    heading = _POSITION[view["conclusion_status"]].format(
        who=view.get("conclusion_by") or "a lawyer", when=str(view.get("conclusion_at") or "")[:10])
    body = [f"<h1>Research memo</h1>", f"<h2>Question</h2><p>{_e(view['question'])}</p>", f"<h2>{_e(heading)}</h2>"]
    body.append("".join(f"<p>{_e(par)}</p>" for par in str(view.get("conclusion") or "").split("\n") if par.strip())
                or "<p>No position has been written.</p>")
    for stance, title in _STANCES:
        group = view["authorities"][stance]
        if group:
            body.append(f"<h2>{title}</h2>" + "\n".join(_authority(a) for a in group))
    passages = [s for s in view["saved"] if s["kind"] == "passage"]
    if passages:
        body.append("<h2>Saved passages</h2>" + "\n".join(_authority(a) for a in passages))
    if view["set_aside"]:
        body.append("<h2>Considered and set aside</h2><ul>" + "".join(
            f"<li>{_e(a['title'])}" + (f", {_e(a['citation'])}" if a.get("citation") else "")
            + (f": {_e(a['rejection_reason'])}" if a.get("rejection_reason") else "") + "</li>"
            for a in view["set_aside"]) + "</ul>")
    if view["unresolved"]:
        body.append("<h2>Unresolved</h2><ul>" + "".join(f"<li>{_e(u)}</li>" for u in view["unresolved"]) + "</ul>")
    body.append("<h2>What was checked</h2><ul>" + "".join(
        f"<li>{_e(c['label'])}: " + {"done": "done", "checked_by_lawyer": f"checked by {_e(c.get('by') or 'a lawyer')}",
                                     "not_done": "not done", "not_available": "not available on this deployment"}[
            c["state"]] + "</li>" for c in view["completeness"]["checks"]) + "</ul>")
    body.append(_coverage_html(block))
    body.append("<h2>How this research was done</h2><ul>" + "".join(
        f"<li>{_e(str(r['created_at'])[:10])}: {_e(r['kind'])}" + (f" — {_e(r['query'])}" if r.get("query") else "")
        + "</li>" for r in view["runs"][:20]) + "</ul>")
    body.append("<p><em>Assembled by Madhav from this matter's saved research. The authorities and propositions "
                "are those a lawyer saved; verify each against its source before relying on it.</em></p>")
    return to_jsonable(_create(matter, p, f"Research memo: {view['question']}", "\n".join(body), "research_memo",
                               int(row["id"]), {"what": "memo", "question_uid": question_uid,
                                                "authorities": sum(len(view["authorities"][s]) for s, _t in _STANCES)}))


def authority_list(matter_uid: str, *, question_uid: str | None = None, collection_uid: str | None = None,
                   who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    saved = items.listing(matter_uid, kind="authority", state="saved", question_uid=question_uid,
                          collection_uid=collection_uid, limit=100, who=p)["results"]
    body = ["<h1>List of authorities</h1>"]
    for stance, title in _STANCES:
        group = [a for a in saved if a["stance"] == stance]
        if group:
            body.append(f"<h2>{title}</h2><ol>" + "".join(
                f"<li>{_e(a['title'])}" + (f", {_e(a['citation'])}" if a.get("citation") else "")
                + (f" ({_e(a['year'])})" if a.get("year") else "") + "</li>" for a in group) + "</ol>")
    if not saved:
        body.append("<p>No authorities have been saved.</p>")
    body.append(_coverage_html(coverage.build(["supreme_court_judgments"])))
    question_id = None
    if question_uid:
        from Backend.casespace.research.search import _question_id

        question_id = _question_id(matter, question_uid)
    return to_jsonable(_create(matter, p, "List of authorities", "\n".join(body), "authority_list", question_id,
                               {"what": "authority_list", "authorities": len(saved)}))
